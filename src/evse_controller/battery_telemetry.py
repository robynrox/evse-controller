"""Passive battery telemetry for later calibration.

The controller already sees three things that are useful for improving the
planner's battery model:

* the reported SoC;
* the DC power flowing into or out of the pack; and
* the commanded AC current setpoint.

This module records them locally, without InfluxDB and without changing any
control decision.  Two datasets are kept:

``YYYY-MM-DD.power.jsonl``
    Periodic samples of SoC, setpoint, AC/DC power and efficiency.  They are
    used to build a power-vs-SoC-vs-current table and to spot unexplained
    power loss (for example, thermal throttling).

``YYYY-MM-DD.soc_steps.jsonl``
    One record each time the reported SoC changes, with the integrated DC
    energy over that interval.  Splitting a transition into one-percent steps
    later gives an empirical "Wh per SoC point" table, which can replace the
    current linear fraction of pack capacity.

The files are append-only JSONL by local day, matching the planner history.
The recorder is deliberately best-effort: a failed write must never affect
charging or discharging.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import statistics
import threading
import time
from typing import Iterable, Optional

from evse_controller.utils.config import config
from evse_controller.utils.logging_config import warning


POWER_SUFFIX = ".power.jsonl"
SOC_STEP_SUFFIX = ".soc_steps.jsonl"

#: A sample is written at most this often while the charger is active.
DEFAULT_SAMPLE_INTERVAL_S = 30.0
#: A gap longer than this is treated as a restart and is not integrated.
MAX_INTEGRATION_GAP_S = 300.0
#: Transitions shorter than this are more likely to be a BMS artefact.
MIN_TRANSITION_DURATION_S = 30.0
#: Ignore implausibly large jumps (recalibration, reconnect, missed samples).
MAX_TRANSITION_DELTA_SOC = 5
#: A one-percent step is normally hundreds of Wh; reject tiny noise.
MIN_WH_PER_STEP = 20.0
#: Ignore transitions that happened with almost no DC power.
MIN_ABS_DC_POWER_W = 50.0


@dataclass(frozen=True)
class PowerSample:
    """One periodic operating-point sample."""

    ts: str
    soc: int
    setpoint_a: float
    desired_a: float
    state_current_a: float
    ac_current_a: float
    ac_power_w: float
    dc_power_w: float
    ac_voltage_v: float
    dc_voltage_v: float
    dc_current_a: float
    efficiency_pct: float
    state: str
    interval_s: float = 0.0

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SocTransition:
    """The energy observed while the reported SoC moved."""

    ts: str
    started_ts: str
    start_soc: int
    end_soc: int
    energy_wh: float
    ac_energy_wh: float
    duration_s: float
    avg_dc_power_w: float
    avg_ac_power_w: float
    avg_setpoint_a: float
    samples: int

    @property
    def delta_soc(self) -> int:
        return self.end_soc - self.start_soc

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Stat:
    """Mean and spread for one aggregated cell."""

    samples: int
    mean: float
    stdev: Optional[float]
    minimum: float
    maximum: float

    def as_dict(self) -> dict:
        return {
            "samples": self.samples,
            "mean": self.mean,
            "stdev": self.stdev,
            "minimum": self.minimum,
            "maximum": self.maximum,
        }


def _stats(values: Iterable[float]) -> Optional[Stat]:
    data = [float(value) for value in values]
    if not data:
        return None
    return Stat(
        samples=len(data),
        mean=statistics.fmean(data),
        stdev=statistics.stdev(data) if len(data) > 1 else None,
        minimum=min(data),
        maximum=max(data),
    )


def _number(value) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _iso(value: Optional[datetime] = None) -> str:
    return (value or datetime.now()).isoformat(timespec="seconds")


def _day_from_ts(value) -> date:
    try:
        return datetime.fromisoformat(str(value)).date()
    except (TypeError, ValueError):
        return date.today()


class BatteryTelemetryStore:
    """Append-only daily telemetry files."""

    def __init__(self, directory: Path | str | None = None):
        self._dir_override = Path(directory) if directory else None
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        if self._dir_override is not None:
            return self._dir_override
        return Path(config.BATTERY_TELEMETRY_DIR)

    def set_directory(self, directory) -> None:
        self._dir_override = Path(directory) if directory else None

    def record_power(self, sample: PowerSample) -> None:
        self._append(POWER_SUFFIX, sample.ts, sample.as_dict())

    def record_soc_transition(self, transition: SocTransition) -> None:
        self._append(
            SOC_STEP_SUFFIX,
            transition.ts,
            transition.as_dict(),
        )

    def available_days(self) -> list[date]:
        days: set[date] = set()
        try:
            for path in self.directory.glob(f"*{POWER_SUFFIX}"):
                day = self._day_from_name(path.name, POWER_SUFFIX)
                if day is not None:
                    days.add(day)
            for path in self.directory.glob(f"*{SOC_STEP_SUFFIX}"):
                day = self._day_from_name(path.name, SOC_STEP_SUFFIX)
                if day is not None:
                    days.add(day)
        except OSError:
            return []
        return sorted(days, reverse=True)

    def power_samples(
        self,
        days: Optional[int] = 30,
        *,
        today: Optional[date] = None,
    ) -> list[dict]:
        return self._read(POWER_SUFFIX, days, today)

    def soc_transitions(
        self,
        days: Optional[int] = 30,
        *,
        today: Optional[date] = None,
    ) -> list[dict]:
        return self._read(SOC_STEP_SUFFIX, days, today)

    def _append(self, suffix: str, timestamp: str, payload: dict) -> None:
        day = _day_from_ts(timestamp)
        path = self.directory / f"{day.isoformat()}{suffix}"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(
                payload, default=str, separators=(",", ":")
            )
            with self._lock:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        except (OSError, TypeError, ValueError) as exc:
            warning(f"BATTERY_TELEMETRY: Could not append to {path}: {exc}")

    def _read(
        self,
        suffix: str,
        days: Optional[int],
        today: Optional[date],
    ) -> list[dict]:
        end = today or date.today()
        start = None
        if days is not None and days > 0:
            start = end - timedelta(days=days - 1)
        rows: list[dict] = []
        try:
            paths = sorted(self.directory.glob(f"*{suffix}"))
        except OSError:
            return rows
        for path in paths:
            day = self._day_from_name(path.name, suffix)
            if day is None:
                continue
            if start is not None and day < start:
                continue
            if day > end:
                continue
            try:
                with path.open("r", encoding="utf-8") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            value = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(value, dict):
                            rows.append(value)
            except OSError as exc:
                warning(
                    f"BATTERY_TELEMETRY: Could not read {path}: {exc}"
                )
        return rows

    @staticmethod
    def _day_from_name(name: str, suffix: str) -> Optional[date]:
        if not name.endswith(suffix):
            return None
        try:
            return date.fromisoformat(name[: -len(suffix)])
        except ValueError:
            return None


class BatteryTelemetryRecorder:
    """Integrate DC energy between SoC changes and write periodic samples."""

    def __init__(
        self,
        store: Optional[BatteryTelemetryStore] = None,
        *,
        sample_interval_s: float = DEFAULT_SAMPLE_INTERVAL_S,
        max_gap_s: float = MAX_INTEGRATION_GAP_S,
    ):
        self.store = store or BatteryTelemetryStore()
        self.sample_interval_s = max(1.0, float(sample_interval_s))
        self.max_gap_s = max(1.0, float(max_gap_s))
        self._lock = threading.Lock()
        self._last_ts: Optional[float] = None
        self._last_soc: Optional[int] = None
        self._transition_started: Optional[float] = None
        self._dc_energy_wh = 0.0
        self._ac_energy_wh = 0.0
        self._dc_power_dt = 0.0
        self._ac_power_dt = 0.0
        self._setpoint_dt = 0.0
        self._duration_s = 0.0
        self._samples = 0
        self._last_power_sample: Optional[float] = None

    def reset(self) -> None:
        """Forget the current interval, e.g. after a disconnect or restart."""
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self._last_ts = None
        self._last_soc = None
        self._transition_started = None
        self._dc_energy_wh = 0.0
        self._ac_energy_wh = 0.0
        self._dc_power_dt = 0.0
        self._ac_power_dt = 0.0
        self._setpoint_dt = 0.0
        self._duration_s = 0.0
        self._samples = 0

    def observe(
        self,
        *,
        now: Optional[float] = None,
        soc,
        setpoint_a=0.0,
        desired_a=0.0,
        state_current_a=0.0,
        ac_current_a=0.0,
        ac_power_w=0.0,
        dc_power_w=0.0,
        ac_voltage_v=0.0,
        dc_voltage_v=0.0,
        dc_current_a=0.0,
        efficiency_pct=0.0,
        state: str = "",
        connected: bool = True,
    ) -> None:
        """Record one controller observation.

        ``setpoint_a`` is signed: positive for charge, negative for
        discharge.  ``dc_power_w`` is likewise signed.  The call is cheap and
        must be safe to make once per grid-monitor update.
        """
        timestamp = float(now if now is not None else time.time())
        soc_value = _number(soc)
        if not connected or soc_value is None:
            self.reset()
            return
        soc_int = int(round(soc_value))
        if soc_int < 0 or soc_int > 100:
            self.reset()
            return

        setpoint = _number(setpoint_a) or 0.0
        desired = _number(desired_a) or 0.0
        state_current = _number(state_current_a) or 0.0
        ac_current = _number(ac_current_a) or 0.0
        ac_power = _number(ac_power_w) or 0.0
        dc_power = _number(dc_power_w) or 0.0
        ac_voltage = _number(ac_voltage_v) or 0.0
        dc_voltage = _number(dc_voltage_v) or 0.0
        dc_current = _number(dc_current_a) or 0.0
        efficiency = _number(efficiency_pct) or 0.0

        with self._lock:
            if self._last_ts is None:
                self._last_ts = timestamp
                self._last_soc = soc_int
                self._transition_started = timestamp
                self._maybe_power_sample(
                    timestamp,
                    soc_int,
                    setpoint,
                    desired,
                    state_current,
                    ac_current,
                    ac_power,
                    dc_power,
                    ac_voltage,
                    dc_voltage,
                    dc_current,
                    efficiency,
                    state,
                )
                return

            dt = timestamp - self._last_ts
            if dt <= 0:
                return
            if dt > self.max_gap_s:
                self._reset_locked()
                self._last_ts = timestamp
                self._last_soc = soc_int
                self._transition_started = timestamp
                self._maybe_power_sample(
                    timestamp,
                    soc_int,
                    setpoint,
                    desired,
                    state_current,
                    ac_current,
                    ac_power,
                    dc_power,
                    ac_voltage,
                    dc_voltage,
                    dc_current,
                    efficiency,
                    state,
                )
                return

            self._dc_energy_wh += dc_power * dt / 3600.0
            self._ac_energy_wh += ac_power * dt / 3600.0
            self._dc_power_dt += dc_power * dt
            self._ac_power_dt += ac_power * dt
            self._setpoint_dt += setpoint * dt
            self._duration_s += dt
            self._samples += 1

            if soc_int != self._last_soc:
                self._record_transition_locked(timestamp, soc_int)
                self._last_soc = soc_int
                self._transition_started = timestamp
                self._dc_energy_wh = 0.0
                self._ac_energy_wh = 0.0
                self._dc_power_dt = 0.0
                self._ac_power_dt = 0.0
                self._setpoint_dt = 0.0
                self._duration_s = 0.0
                self._samples = 0

            self._maybe_power_sample(
                timestamp,
                soc_int,
                setpoint,
                desired,
                state_current,
                ac_current,
                ac_power,
                dc_power,
                ac_voltage,
                dc_voltage,
                dc_current,
                efficiency,
                state,
            )
            self._last_ts = timestamp

    def _record_transition_locked(
        self, timestamp: float, end_soc: int
    ) -> None:
        if (
            self._last_soc is None
            or self._transition_started is None
            or self._duration_s <= 0
        ):
            return
        transition = SocTransition(
            ts=_iso(datetime.fromtimestamp(timestamp)),
            started_ts=_iso(
                datetime.fromtimestamp(self._transition_started)
            ),
            start_soc=int(self._last_soc),
            end_soc=int(end_soc),
            energy_wh=self._dc_energy_wh,
            ac_energy_wh=self._ac_energy_wh,
            duration_s=self._duration_s,
            avg_dc_power_w=(
                self._dc_power_dt / self._duration_s
                if self._duration_s
                else 0.0
            ),
            avg_ac_power_w=(
                self._ac_power_dt / self._duration_s
                if self._duration_s
                else 0.0
            ),
            avg_setpoint_a=(
                self._setpoint_dt / self._duration_s
                if self._duration_s
                else 0.0
            ),
            samples=self._samples,
        )
        self.store.record_soc_transition(transition)

    def _maybe_power_sample(
        self,
        timestamp: float,
        soc: int,
        setpoint: float,
        desired: float,
        state_current: float,
        ac_current: float,
        ac_power: float,
        dc_power: float,
        ac_voltage: float,
        dc_voltage: float,
        dc_current: float,
        efficiency: float,
        state: str,
    ) -> None:
        if (
            self._last_power_sample is not None
            and timestamp - self._last_power_sample < self.sample_interval_s
        ):
            return
        active = (
            abs(setpoint) >= 0.5
            or abs(ac_power) >= 50.0
            or abs(dc_power) >= 50.0
        )
        if not active:
            return
        interval = (
            0.0
            if self._last_power_sample is None
            else timestamp - self._last_power_sample
        )
        self.store.record_power(
            PowerSample(
                ts=_iso(datetime.fromtimestamp(timestamp)),
                soc=soc,
                setpoint_a=setpoint,
                desired_a=desired,
                state_current_a=state_current,
                ac_current_a=ac_current,
                ac_power_w=ac_power,
                dc_power_w=dc_power,
                ac_voltage_v=ac_voltage,
                dc_voltage_v=dc_voltage,
                dc_current_a=dc_current,
                efficiency_pct=efficiency,
                state=state,
                interval_s=interval,
            )
        )
        self._last_power_sample = timestamp


def aggregate_soc_steps(
    transitions: Iterable[dict],
    *,
    min_duration_s: float = MIN_TRANSITION_DURATION_S,
    max_delta_soc: int = MAX_TRANSITION_DELTA_SOC,
    min_wh_per_step: float = MIN_WH_PER_STEP,
    min_abs_dc_power_w: float = MIN_ABS_DC_POWER_W,
) -> dict:
    """Split transitions into one-point steps and average them.

    Returns ``{"charge": {soc: Stat}, "discharge": {soc: Stat}}``.  For a
    charge step, the key is the lower SoC; for a discharge step, the key is
    the higher SoC.  That matches the table row wording "SoC → next".
    """
    charge: dict[int, list[float]] = defaultdict(list)
    discharge: dict[int, list[float]] = defaultdict(list)

    for item in transitions:
        start = _number(item.get("start_soc"))
        end = _number(item.get("end_soc"))
        energy = _number(item.get("energy_wh"))
        duration = _number(item.get("duration_s"))
        avg_dc = _number(item.get("avg_dc_power_w"))
        if None in (start, end, energy, duration, avg_dc):
            continue
        start_int = int(round(start))
        end_int = int(round(end))
        delta = end_int - start_int
        if delta == 0 or abs(delta) > max_delta_soc:
            continue
        if duration < min_duration_s:
            continue
        if abs(avg_dc) < min_abs_dc_power_w:
            continue
        per_step = abs(energy) / abs(delta)
        if per_step < min_wh_per_step:
            continue
        if delta > 0 and energy > 0:
            for soc in range(start_int, end_int):
                charge[soc].append(per_step)
        elif delta < 0 and energy < 0:
            for soc in range(start_int, end_int, -1):
                discharge[soc].append(per_step)

    return {
        "charge": {
            soc: _stats(values)
            for soc, values in sorted(charge.items())
        },
        "discharge": {
            soc: _stats(values)
            for soc, values in sorted(discharge.items())
        },
    }


def aggregate_power(
    samples: Iterable[dict],
    direction: str,
    *,
    min_abs_setpoint_a: float = 0.5,
) -> dict:
    """Average power by integer SoC and integer current setpoint."""
    if direction not in ("charge", "discharge"):
        raise ValueError("direction must be 'charge' or 'discharge'")
    cells: dict[tuple[int, int], dict[str, list[float]]] = defaultdict(
        lambda: {
            "ac_w": [],
            "dc_w": [],
            "efficiency": [],
            "w_per_a": [],
        }
    )
    for item in samples:
        soc = _number(item.get("soc"))
        setpoint = _number(item.get("setpoint_a"))
        if soc is None or setpoint is None:
            continue
        if abs(setpoint) < min_abs_setpoint_a:
            continue
        sample_direction = "charge" if setpoint > 0 else "discharge"
        if sample_direction != direction:
            continue
        soc_bin = int(round(soc))
        current_bin = int(round(abs(setpoint)))
        if soc_bin < 0 or soc_bin > 100 or current_bin < 1:
            continue
        ac_power = abs(_number(item.get("ac_power_w")) or 0.0)
        dc_power = abs(_number(item.get("dc_power_w")) or 0.0)
        efficiency = _number(item.get("efficiency_pct"))
        entry = cells[(soc_bin, current_bin)]
        entry["ac_w"].append(ac_power)
        entry["dc_w"].append(dc_power)
        if efficiency is not None and efficiency > 0:
            entry["efficiency"].append(efficiency)
        entry["w_per_a"].append(ac_power / abs(setpoint))

    currents = sorted({current for _soc, current in cells})
    rows = []
    for soc in sorted({soc for soc, _current in cells}):
        row = {"soc": soc, "cells": []}
        for current in currents:
            entry = cells.get((soc, current))
            if entry is None:
                row["cells"].append(None)
                continue
            row["cells"].append(
                {
                    "ac_w": _stats(entry["ac_w"]),
                    "dc_w": _stats(entry["dc_w"]),
                    "efficiency": _stats(entry["efficiency"]),
                    "w_per_a": _stats(entry["w_per_a"]),
                }
            )
        rows.append(row)
    return {"currents": currents, "rows": rows}


def aggregate_power_by_current(
    samples: Iterable[dict],
    direction: str,
    *,
    min_abs_setpoint_a: float = 0.5,
) -> list[dict]:
    """Average power by current setpoint, ignoring SoC."""
    if direction not in ("charge", "discharge"):
        raise ValueError("direction must be 'charge' or 'discharge'")
    buckets: dict[int, dict[str, list[float]]] = defaultdict(
        lambda: {
            "ac_w": [],
            "dc_w": [],
            "efficiency": [],
            "w_per_a": [],
        }
    )
    for item in samples:
        setpoint = _number(item.get("setpoint_a"))
        if setpoint is None or abs(setpoint) < min_abs_setpoint_a:
            continue
        sample_direction = "charge" if setpoint > 0 else "discharge"
        if sample_direction != direction:
            continue
        current = int(round(abs(setpoint)))
        ac_power = abs(_number(item.get("ac_power_w")) or 0.0)
        dc_power = abs(_number(item.get("dc_power_w")) or 0.0)
        efficiency = _number(item.get("efficiency_pct"))
        bucket = buckets[current]
        bucket["ac_w"].append(ac_power)
        bucket["dc_w"].append(dc_power)
        if efficiency is not None and efficiency > 0:
            bucket["efficiency"].append(efficiency)
        bucket["w_per_a"].append(ac_power / abs(setpoint))

    rows = []
    for current in sorted(buckets):
        bucket = buckets[current]
        rows.append(
            {
                "current_a": current,
                "ac_w": _stats(bucket["ac_w"]),
                "dc_w": _stats(bucket["dc_w"]),
                "efficiency": _stats(bucket["efficiency"]),
                "w_per_a": _stats(bucket["w_per_a"]),
            }
        )
    return rows
