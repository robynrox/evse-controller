"""Passive battery telemetry for later calibration.

The controller already sees three things that are useful for improving the
planner's battery model:

* the reported SoC;
* the DC power flowing into or out of the pack; and
* the commanded AC current setpoint.

This module records them locally, without InfluxDB and without changing any
control decision.  Two datasets are kept:

``YYYY-MM-DD.power_segments.jsonl``
    One settled operating-point record each time a charge or discharge run
    ends at a stable SoC and current setpoint.  The first 30 seconds are
    discarded so the Wallbox startup knee and state transitions do not pull
    the average down.  The remaining samples are integrated over time.

``YYYY-MM-DD.soc_steps.jsonl``
    One record each time the reported SoC changes, with the integrated DC
    energy over that interval.  Directly observed adjacent transitions give an
    empirical "Wh per SoC point" table, which can replace the current linear
    fraction of pack capacity.  Multi-point jumps and intervals spanning a
    connection or direction change stay in the raw log but are excluded from
    the one-point table.  A SoC change while charging/discharging was dormant
    is excluded and arms exclusion of the next transition regardless of its
    direction.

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


POWER_SUFFIX = ".power_segments.jsonl"
SOC_STEP_SUFFIX = ".soc_steps.jsonl"

#: Discard this much of the start of every charge/discharge run.
DEFAULT_SETTLE_SECONDS = 30.0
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
#: A power segment must have at least this much settled data.
MIN_SETTLED_DURATION_S = 1.0
#: Treat very small currents as idle rather than as a direction.
MIN_ACTIVE_CURRENT_A = 0.5
#: Treat very small power as idle rather than as a charge/discharge segment.
MIN_ACTIVE_POWER_W = 50.0


@dataclass(frozen=True)
class PowerSegment:
    """A time-weighted operating point at one SoC and current setpoint."""

    ts: str
    started_ts: str
    soc: int
    direction: str
    setpoint_a: float
    desired_a: float
    duration_s: float
    settle_s: float
    samples: int
    ac_power_w: float
    dc_power_w: float
    ac_current_a: float
    dc_current_a: float
    ac_voltage_v: float
    dc_voltage_v: float
    efficiency_pct: float
    ac_energy_wh: float
    dc_energy_wh: float
    state: str
    ac_power_min_w: float = 0.0
    ac_power_max_w: float = 0.0
    dc_power_min_w: float = 0.0
    dc_power_max_w: float = 0.0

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
    #: Why this transition is excluded from the one-point table, if any.
    skip_reason: Optional[str] = None

    @property
    def delta_soc(self) -> int:
        return self.end_soc - self.start_soc

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Stat:
    """Mean and spread for one aggregated SoC-step cell."""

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


@dataclass(frozen=True)
class WeightedStat:
    """Time-weighted mean for one power cell."""

    segments: int
    duration_s: float
    mean: float
    minimum: float
    maximum: float

    def as_dict(self) -> dict:
        return {
            "segments": self.segments,
            "duration_s": self.duration_s,
            "mean": self.mean,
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


def _weighted_stat(pairs: Iterable[tuple[float, float]]) -> Optional[WeightedStat]:
    """Mean of values weighted by seconds; each pair is (value, weight)."""
    data = [
        (float(value), float(weight))
        for value, weight in pairs
        if weight > 0 and math.isfinite(float(value))
    ]
    if not data:
        return None
    duration = sum(weight for _value, weight in data)
    if duration <= 0:
        return None
    values = [value for value, _weight in data]
    return WeightedStat(
        segments=len(data),
        duration_s=duration,
        mean=sum(value * weight for value, weight in data) / duration,
        minimum=min(values),
        maximum=max(values),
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

    def record_power_segment(self, segment: PowerSegment) -> None:
        self._append(POWER_SUFFIX, segment.ts, segment.as_dict())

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

    def power_segments(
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
    """Record settled power segments and integrated SoC-step energy."""

    def __init__(
        self,
        store: Optional[BatteryTelemetryStore] = None,
        *,
        settle_seconds: float = DEFAULT_SETTLE_SECONDS,
        max_gap_s: float = MAX_INTEGRATION_GAP_S,
    ):
        self.store = store or BatteryTelemetryStore()
        self.settle_seconds = max(0.0, float(settle_seconds))
        self.max_gap_s = max(1.0, float(max_gap_s))
        self._lock = threading.Lock()
        self._last_ts: Optional[float] = None

        # Accumulators for the SoC-step table.  These run independently of
        # the 30-second power-settling window.
        self._soc_started: Optional[float] = None
        self._soc_value: Optional[int] = None
        self._soc_energy_wh = 0.0
        self._soc_ac_energy_wh = 0.0
        self._soc_dc_power_dt = 0.0
        self._soc_ac_power_dt = 0.0
        self._soc_setpoint_dt = 0.0
        self._soc_duration_s = 0.0
        self._soc_samples = 0
        self._soc_direction: Optional[str] = None
        self._soc_skip_reason: Optional[str] = None

        # Current settled power segment.
        self._run_key: Optional[tuple[str, int]] = None
        self._run_started: Optional[float] = None
        self._settle_until: Optional[float] = None
        self._segment_soc: Optional[int] = None
        self._segment_started: Optional[float] = None
        self._segment_direction: Optional[str] = None
        self._segment_setpoint = 0.0
        self._segment_desired = 0.0
        self._segment_duration_s = 0.0
        self._segment_samples = 0
        self._segment_ac_energy_wh = 0.0
        self._segment_dc_energy_wh = 0.0
        self._segment_ac_power_dt = 0.0
        self._segment_dc_power_dt = 0.0
        self._segment_ac_current_dt = 0.0
        self._segment_dc_current_dt = 0.0
        self._segment_ac_voltage_dt = 0.0
        self._segment_dc_voltage_dt = 0.0
        self._segment_efficiency_dt = 0.0
        self._segment_setpoint_dt = 0.0
        self._segment_desired_dt = 0.0
        self._segment_ac_min: Optional[float] = None
        self._segment_ac_max: Optional[float] = None
        self._segment_dc_min: Optional[float] = None
        self._segment_dc_max: Optional[float] = None

        # The observation at the start of the current interval.  A step change
        # is observed at the end of an interval, so the interval belongs to
        # the previous setpoint/Soc, not the new one.
        self._last_ac_power = 0.0
        self._last_dc_power = 0.0
        self._last_ac_current = 0.0
        self._last_dc_current = 0.0
        self._last_ac_voltage = 0.0
        self._last_dc_voltage = 0.0
        self._last_efficiency = 0.0
        self._last_setpoint = 0.0
        self._last_desired = 0.0

    def reset(self) -> None:
        """Forget the current intervals, e.g. after a disconnect or restart."""
        with self._lock:
            self._flush_power_segment(self._last_ts)
            self._reset_all_locked()

    def _reset_all_locked(self) -> None:
        self._last_ts = None
        self._last_ac_power = 0.0
        self._last_dc_power = 0.0
        self._last_ac_current = 0.0
        self._last_dc_current = 0.0
        self._last_ac_voltage = 0.0
        self._last_dc_voltage = 0.0
        self._last_efficiency = 0.0
        self._last_setpoint = 0.0
        self._last_desired = 0.0
        self._soc_direction = None
        self._soc_skip_reason = None
        self._reset_soc_interval_locked(None, None)
        self._reset_power_run_locked()

    def _remember_locked(
        self,
        *,
        ac_power: float,
        dc_power: float,
        ac_current: float,
        dc_current: float,
        ac_voltage: float,
        dc_voltage: float,
        efficiency: float,
        setpoint: float,
        desired: float,
    ) -> None:
        self._last_ac_power = ac_power
        self._last_dc_power = dc_power
        self._last_ac_current = ac_current
        self._last_dc_current = dc_current
        self._last_ac_voltage = ac_voltage
        self._last_dc_voltage = dc_voltage
        self._last_efficiency = efficiency
        self._last_setpoint = setpoint
        self._last_desired = desired

    def _reset_soc_interval_locked(
        self,
        timestamp: Optional[float],
        soc: Optional[int],
        *,
        skip_reason: Optional[str] = None,
    ) -> None:
        self._soc_started = timestamp
        self._soc_value = soc
        self._soc_energy_wh = 0.0
        self._soc_ac_energy_wh = 0.0
        self._soc_dc_power_dt = 0.0
        self._soc_ac_power_dt = 0.0
        self._soc_setpoint_dt = 0.0
        self._soc_duration_s = 0.0
        self._soc_samples = 0
        self._soc_skip_reason = skip_reason

    def _reset_power_accumulators_locked(self) -> None:
        self._segment_duration_s = 0.0
        self._segment_samples = 0
        self._segment_ac_energy_wh = 0.0
        self._segment_dc_energy_wh = 0.0
        self._segment_ac_power_dt = 0.0
        self._segment_dc_power_dt = 0.0
        self._segment_ac_current_dt = 0.0
        self._segment_dc_current_dt = 0.0
        self._segment_ac_voltage_dt = 0.0
        self._segment_dc_voltage_dt = 0.0
        self._segment_efficiency_dt = 0.0
        self._segment_setpoint_dt = 0.0
        self._segment_desired_dt = 0.0
        self._segment_ac_min = None
        self._segment_ac_max = None
        self._segment_dc_min = None
        self._segment_dc_max = None

    def _reset_power_run_locked(self) -> None:
        self._run_key = None
        self._run_started = None
        self._settle_until = None
        self._segment_soc = None
        self._segment_started = None
        self._segment_direction = None
        self._segment_setpoint = 0.0
        self._segment_desired = 0.0
        self._reset_power_accumulators_locked()

    def _start_power_run_locked(
        self,
        timestamp: float,
        soc: int,
        direction: str,
        setpoint: float,
        desired: float,
    ) -> None:
        self._run_key = (direction, int(round(abs(setpoint))))
        self._run_started = timestamp
        self._settle_until = timestamp + self.settle_seconds
        self._start_power_segment_locked(
            timestamp, soc, direction, setpoint, desired
        )

    def _start_power_segment_locked(
        self,
        timestamp: float,
        soc: int,
        direction: str,
        setpoint: float,
        desired: float,
    ) -> None:
        self._reset_power_accumulators_locked()
        self._segment_soc = soc
        self._segment_started = timestamp
        self._segment_direction = direction
        self._segment_setpoint = setpoint
        self._segment_desired = desired

    def _accumulate_soc_interval_locked(
        self,
        dt: float,
        *,
        ac_power: float,
        dc_power: float,
        setpoint: float,
    ) -> None:
        self._soc_energy_wh += dc_power * dt / 3600.0
        self._soc_ac_energy_wh += ac_power * dt / 3600.0
        self._soc_dc_power_dt += dc_power * dt
        self._soc_ac_power_dt += ac_power * dt
        self._soc_setpoint_dt += setpoint * dt
        self._soc_duration_s += dt
        self._soc_samples += 1

    def _accumulate_power_locked(
        self,
        timestamp: float,
        *,
        ac_power: float,
        dc_power: float,
        ac_current: float,
        dc_current: float,
        ac_voltage: float,
        dc_voltage: float,
        efficiency: float,
        setpoint: float,
        desired: float,
    ) -> None:
        if (
            self._segment_soc is None
            or self._settle_until is None
            or self._last_ts is None
        ):
            return
        start = max(self._last_ts, self._settle_until)
        if timestamp <= start:
            return
        dt = timestamp - start
        self._segment_duration_s += dt
        self._segment_samples += 1
        self._segment_ac_energy_wh += ac_power * dt / 3600.0
        self._segment_dc_energy_wh += dc_power * dt / 3600.0
        self._segment_ac_power_dt += ac_power * dt
        self._segment_dc_power_dt += dc_power * dt
        self._segment_ac_current_dt += ac_current * dt
        self._segment_dc_current_dt += dc_current * dt
        self._segment_ac_voltage_dt += ac_voltage * dt
        self._segment_dc_voltage_dt += dc_voltage * dt
        self._segment_efficiency_dt += efficiency * dt
        self._segment_setpoint_dt += setpoint * dt
        self._segment_desired_dt += desired * dt
        self._segment_ac_min = (
            ac_power
            if self._segment_ac_min is None
            else min(self._segment_ac_min, ac_power)
        )
        self._segment_ac_max = (
            ac_power
            if self._segment_ac_max is None
            else max(self._segment_ac_max, ac_power)
        )
        self._segment_dc_min = (
            dc_power
            if self._segment_dc_min is None
            else min(self._segment_dc_min, dc_power)
        )
        self._segment_dc_max = (
            dc_power
            if self._segment_dc_max is None
            else max(self._segment_dc_max, dc_power)
        )

    def _flush_power_segment(self, timestamp: Optional[float]) -> None:
        duration = self._segment_duration_s
        if (
            self._segment_soc is None
            or self._segment_started is None
            or duration < MIN_SETTLED_DURATION_S
        ):
            self._reset_power_accumulators_locked()
            self._segment_soc = None
            self._segment_started = None
            return
        ended = timestamp if timestamp is not None else self._segment_started
        ac_power = self._segment_ac_power_dt / duration
        dc_power = self._segment_dc_power_dt / duration
        if self._segment_ac_energy_wh > 0 and self._segment_dc_energy_wh > 0:
            efficiency = (
                self._segment_dc_energy_wh
                / self._segment_ac_energy_wh
                * 100.0
            )
        elif (
            self._segment_ac_energy_wh < 0
            and self._segment_dc_energy_wh < 0
        ):
            efficiency = (
                abs(self._segment_ac_energy_wh)
                / abs(self._segment_dc_energy_wh)
                * 100.0
            )
        else:
            efficiency = self._segment_efficiency_dt / duration
        segment = PowerSegment(
            ts=_iso(datetime.fromtimestamp(ended)),
            started_ts=_iso(
                datetime.fromtimestamp(self._segment_started)
            ),
            soc=int(self._segment_soc),
            direction=str(self._segment_direction or ""),
            setpoint_a=self._segment_setpoint_dt / duration,
            desired_a=self._segment_desired_dt / duration,
            duration_s=duration,
            settle_s=max(
                0.0,
                max(
                    self._segment_started,
                    self._settle_until or self._segment_started,
                )
                - self._segment_started,
            ),
            samples=self._segment_samples,
            ac_power_w=ac_power,
            dc_power_w=dc_power,
            ac_current_a=self._segment_ac_current_dt / duration,
            dc_current_a=self._segment_dc_current_dt / duration,
            ac_voltage_v=self._segment_ac_voltage_dt / duration,
            dc_voltage_v=self._segment_dc_voltage_dt / duration,
            efficiency_pct=efficiency,
            ac_energy_wh=self._segment_ac_energy_wh,
            dc_energy_wh=self._segment_dc_energy_wh,
            state=str(self._segment_direction or ""),
            ac_power_min_w=self._segment_ac_min or 0.0,
            ac_power_max_w=self._segment_ac_max or 0.0,
            dc_power_min_w=self._segment_dc_min or 0.0,
            dc_power_max_w=self._segment_dc_max or 0.0,
        )
        self.store.record_power_segment(segment)
        self._reset_power_accumulators_locked()
        self._segment_soc = None
        self._segment_started = None

    def _record_soc_transition(
        self,
        timestamp: float,
        end_soc: int,
        *,
        skip_reason: Optional[str] = None,
    ) -> None:
        if (
            self._soc_value is None
            or self._soc_started is None
            or self._soc_duration_s <= 0
        ):
            return
        transition = SocTransition(
            ts=_iso(datetime.fromtimestamp(timestamp)),
            started_ts=_iso(
                datetime.fromtimestamp(self._soc_started)
            ),
            start_soc=int(self._soc_value),
            end_soc=int(end_soc),
            energy_wh=self._soc_energy_wh,
            ac_energy_wh=self._soc_ac_energy_wh,
            duration_s=self._soc_duration_s,
            avg_dc_power_w=(
                self._soc_dc_power_dt / self._soc_duration_s
            ),
            avg_ac_power_w=(
                self._soc_ac_power_dt / self._soc_duration_s
            ),
            avg_setpoint_a=(
                self._soc_setpoint_dt / self._soc_duration_s
            ),
            samples=self._soc_samples,
            skip_reason=skip_reason,
        )
        self.store.record_soc_transition(transition)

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
            with self._lock:
                self._flush_power_segment(self._last_ts)
                self._reset_all_locked()
            return
        soc_int = int(round(soc_value))
        if soc_int < 0 or soc_int > 100:
            with self._lock:
                self._flush_power_segment(self._last_ts)
                self._reset_all_locked()
            return

        setpoint = _number(setpoint_a) or 0.0
        desired = _number(desired_a) or 0.0
        ac_current = _number(ac_current_a) or 0.0
        ac_power = _number(ac_power_w) or 0.0
        dc_power = _number(dc_power_w) or 0.0
        ac_voltage = _number(ac_voltage_v) or 0.0
        dc_voltage = _number(dc_voltage_v) or 0.0
        dc_current = _number(dc_current_a) or 0.0
        efficiency = _number(efficiency_pct) or 0.0
        direction = (
            "charge"
            if setpoint > MIN_ACTIVE_CURRENT_A
            else "discharge"
            if setpoint < -MIN_ACTIVE_CURRENT_A
            else None
        )
        active = direction is not None and (
            abs(ac_power) >= MIN_ACTIVE_POWER_W
            or abs(dc_power) >= MIN_ACTIVE_POWER_W
        )

        with self._lock:
            if self._last_ts is None:
                self._last_ts = timestamp
                self._remember_locked(
                    ac_power=ac_power,
                    dc_power=dc_power,
                    ac_current=ac_current,
                    dc_current=dc_current,
                    ac_voltage=ac_voltage,
                    dc_voltage=dc_voltage,
                    efficiency=efficiency,
                    setpoint=setpoint,
                    desired=desired,
                )
                self._reset_soc_interval_locked(
                    timestamp,
                    soc_int,
                    skip_reason="first_after_connect",
                )
                self._soc_direction = direction
                if active:
                    self._start_power_run_locked(
                        timestamp, soc_int, direction, setpoint, desired
                    )
                else:
                    self._reset_power_run_locked()
                return

            dt = timestamp - self._last_ts
            if dt <= 0:
                return
            if dt > self.max_gap_s:
                self._flush_power_segment(self._last_ts)
                self._reset_all_locked()
                self._last_ts = timestamp
                self._remember_locked(
                    ac_power=ac_power,
                    dc_power=dc_power,
                    ac_current=ac_current,
                    dc_current=dc_current,
                    ac_voltage=ac_voltage,
                    dc_voltage=dc_voltage,
                    efficiency=efficiency,
                    setpoint=setpoint,
                    desired=desired,
                )
                self._reset_soc_interval_locked(
                    timestamp, soc_int, skip_reason="after_gap"
                )
                self._soc_direction = direction
                if active:
                    self._start_power_run_locked(
                        timestamp, soc_int, direction, setpoint, desired
                    )
                return

            # SoC-step energy uses the whole interval, including the startup
            # knee; the power table alone uses the settled portion.
            self._accumulate_soc_interval_locked(
                dt,
                ac_power=self._last_ac_power,
                dc_power=self._last_dc_power,
                setpoint=self._last_setpoint,
            )
            self._accumulate_power_locked(
                timestamp,
                ac_power=self._last_ac_power,
                dc_power=self._last_dc_power,
                ac_current=self._last_ac_current,
                dc_current=self._last_dc_current,
                ac_voltage=self._last_ac_voltage,
                dc_voltage=self._last_dc_voltage,
                efficiency=self._last_efficiency,
                setpoint=self._last_setpoint,
                desired=self._last_desired,
            )

            # The interval just closed used the previous observation's
            # direction and power.  A SoC change while that interval was not
            # actively charging or discharging is a BMS recalibration or a
            # missed trip, not usable battery data: exclude it and also arm
            # the next transition to be skipped regardless of direction.
            previous_direction = (
                "charge"
                if self._last_setpoint > MIN_ACTIVE_CURRENT_A
                else "discharge"
                if self._last_setpoint < -MIN_ACTIVE_CURRENT_A
                else None
            )
            previous_active = previous_direction is not None and (
                abs(self._last_ac_power) >= MIN_ACTIVE_POWER_W
                or abs(self._last_dc_power) >= MIN_ACTIVE_POWER_W
            )
            dormant_change = not previous_active

            if direction is not None and self._soc_direction is None:
                self._soc_direction = direction
            direction_changed = (
                direction is not None
                and self._soc_direction is not None
                and direction != self._soc_direction
            )
            if soc_int != self._soc_value:
                skip_reason = self._soc_skip_reason
                if direction_changed:
                    skip_reason = "after_direction_change"
                elif skip_reason is None and dormant_change:
                    skip_reason = "dormant_soc_change"
                self._record_soc_transition(
                    timestamp, soc_int, skip_reason=skip_reason
                )
                self._reset_soc_interval_locked(
                    timestamp,
                    soc_int,
                    skip_reason=(
                        "after_dormant_soc_change"
                        if dormant_change
                        else None
                    ),
                )
                if direction is not None:
                    self._soc_direction = direction
                # If direction changed on the same observation as the SoC
                # change, that transition was the skipped one.  Do not skip
                # the following transition as well, unless the interval was
                # dormant, in which case the dormant-change flag stays armed.
                direction_changed = False
            if direction_changed:
                self._reset_soc_interval_locked(
                    timestamp,
                    soc_int,
                    skip_reason="after_direction_change",
                )
                self._soc_direction = direction

            if not active or direction is None:
                self._flush_power_segment(timestamp)
                self._reset_power_run_locked()
                self._remember_locked(
                    ac_power=ac_power,
                    dc_power=dc_power,
                    ac_current=ac_current,
                    dc_current=dc_current,
                    ac_voltage=ac_voltage,
                    dc_voltage=dc_voltage,
                    efficiency=efficiency,
                    setpoint=setpoint,
                    desired=desired,
                )
                self._last_ts = timestamp
                return

            key = (direction, int(round(abs(setpoint))))
            if self._run_key is None:
                self._start_power_run_locked(
                    timestamp, soc_int, direction, setpoint, desired
                )
            elif key != self._run_key:
                self._flush_power_segment(timestamp)
                self._start_power_run_locked(
                    timestamp, soc_int, direction, setpoint, desired
                )
            elif soc_int != self._segment_soc:
                self._flush_power_segment(timestamp)
                self._start_power_segment_locked(
                    timestamp, soc_int, direction, setpoint, desired
                )
            self._remember_locked(
                ac_power=ac_power,
                dc_power=dc_power,
                ac_current=ac_current,
                dc_current=dc_current,
                ac_voltage=ac_voltage,
                dc_voltage=dc_voltage,
                efficiency=efficiency,
                setpoint=setpoint,
                desired=desired,
            )
            self._last_ts = timestamp


def aggregate_soc_steps(
    transitions: Iterable[dict],
    *,
    min_duration_s: float = MIN_TRANSITION_DURATION_S,
    max_delta_soc: int = MAX_TRANSITION_DELTA_SOC,
    min_wh_per_step: float = MIN_WH_PER_STEP,
    min_abs_dc_power_w: float = MIN_ABS_DC_POWER_W,
) -> dict:
    """Average directly observed adjacent one-point SoC transitions.

    Returns ``{"charge": {soc: Stat}, "discharge": {soc: Stat}}``.  For a
    charge step, the key is the lower SoC; for a discharge step, the key is
    the higher SoC.  That matches the table row wording "SoC → next".

    Multi-point jumps are retained in the raw transition log but are not
    split into invented intermediate one-point rows: we did not observe those
    intermediate SoC levels.  Transitions marked with a ``skip_reason`` (for
    example the first transition after connection or a direction change) are
    also excluded.  An SoC change during a dormant interval arms the skip of
    the next transition regardless of direction; this also covers older raw
    rows that predate the skip_reason tag.
    """
    charge: dict[int, list[float]] = defaultdict(list)
    discharge: dict[int, list[float]] = defaultdict(list)
    skip_next = False

    for item in transitions:
        start = _number(item.get("start_soc"))
        end = _number(item.get("end_soc"))
        energy = _number(item.get("energy_wh"))
        duration = _number(item.get("duration_s"))
        avg_dc = _number(item.get("avg_dc_power_w"))
        if None in (start, end, energy, duration, avg_dc):
            continue
        if skip_next:
            skip_next = False
            continue
        avg_setpoint = _number(item.get("avg_setpoint_a"))
        dormant_change = abs(avg_dc) < min_abs_dc_power_w or (
            avg_setpoint is not None
            and abs(avg_setpoint) <= MIN_ACTIVE_CURRENT_A
        )
        if dormant_change:
            # A reported SoC change with no active charge/discharge is a
            # recalibration or missed trip.  Its own record is unusable and
            # the first transition after it is excluded regardless of
            # direction.
            skip_next = True
            continue
        if item.get("skip_reason"):
            continue
        start_int = int(round(start))
        end_int = int(round(end))
        delta = end_int - start_int
        if abs(delta) != 1 or abs(delta) > max_delta_soc:
            continue
        if duration < min_duration_s:
            continue
        if abs(avg_dc) < min_abs_dc_power_w:
            continue
        per_step = abs(energy)
        if per_step < min_wh_per_step:
            continue
        if delta > 0 and energy > 0:
            charge[start_int].append(per_step)
        elif delta < 0 and energy < 0:
            discharge[start_int].append(per_step)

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


def _weighted_median(pairs: Iterable[tuple[float, float]]) -> Optional[float]:
    ordered = sorted(
        (float(value), float(weight))
        for value, weight in pairs
        if float(weight) > 0 and math.isfinite(float(value))
    )
    total = sum(weight for _value, weight in ordered)
    if total <= 0:
        return None
    accumulated = 0.0
    for value, weight in ordered:
        accumulated += weight
        if accumulated >= total / 2.0:
            return value
    return ordered[-1][0]


def estimate_capacity_from_transitions(
    transitions: Iterable[dict],
    *,
    direction: str = "charge",
    min_duration_s: float = MIN_TRANSITION_DURATION_S,
    min_abs_dc_power_w: float = MIN_ABS_DC_POWER_W,
    min_wh_per_step: float = MIN_WH_PER_STEP,
    max_delta_soc: int = MAX_TRANSITION_DELTA_SOC,
    min_session_delta_soc: int = 3,
    max_gap_s: float = MAX_INTEGRATION_GAP_S,
) -> Optional[dict]:
    """Estimate effective dashboard capacity from cumulative charge sessions.

    Individual 1% BMS steps are noisy and can be paired with a 2% jump on the
    next interval.  Grouping contiguous same-direction transitions lets those
    pairs cancel before taking the energy-per-SoC-point slope.  The returned
    estimate is the weighted median of the session slopes, so one unusual
    session does not dominate.  Charge is the default because raw discharge
    intervals include the vehicle's auxiliary load and need a separate
    correction before they are comparable.
    """
    if direction not in ("charge", "discharge"):
        raise ValueError("direction must be 'charge' or 'discharge'")
    items = sorted(
        list(transitions),
        key=lambda item: str(item.get("ts") or ""),
    )
    groups: list[dict] = []
    current: Optional[dict] = None
    skip_next = False

    def flush() -> None:
        nonlocal current
        if current is not None and current["delta_soc"] > 0:
            groups.append(current)
        current = None

    for item in items:
        start = _number(item.get("start_soc"))
        end = _number(item.get("end_soc"))
        energy = _number(item.get("energy_wh"))
        duration = _number(item.get("duration_s"))
        avg_dc = _number(item.get("avg_dc_power_w"))
        if None in (start, end, energy, duration, avg_dc):
            flush()
            continue
        avg_setpoint = _number(item.get("avg_setpoint_a"))
        dormant_change = abs(avg_dc) < min_abs_dc_power_w or (
            avg_setpoint is not None
            and abs(avg_setpoint) <= MIN_ACTIVE_CURRENT_A
        )
        if skip_next:
            skip_next = False
            flush()
            continue
        if dormant_change:
            skip_next = True
            flush()
            continue
        if item.get("skip_reason"):
            flush()
            continue
        start_int = int(round(start))
        end_int = int(round(end))
        delta = end_int - start_int
        if delta == 0 or abs(delta) > max_delta_soc:
            flush()
            continue
        row_direction = (
            "charge" if delta > 0 and energy > 0
            else "discharge" if delta < 0 and energy < 0
            else None
        )
        if row_direction != direction:
            flush()
            continue
        if duration < min_duration_s or abs(avg_dc) < min_abs_dc_power_w:
            flush()
            continue
        if abs(energy) < min_wh_per_step:
            flush()
            continue
        if avg_setpoint is not None and abs(avg_setpoint) <= MIN_ACTIVE_CURRENT_A:
            flush()
            continue

        try:
            started = datetime.fromisoformat(str(item.get("started_ts")))
            ended = datetime.fromisoformat(str(item.get("ts")))
        except (TypeError, ValueError):
            started = ended = None
        contiguous = (
            current is not None
            and current["end"] == start_int
            and current["last_ts"] is not None
            and started is not None
            and (started - current["last_ts"]).total_seconds() <= max_gap_s
        )
        if contiguous:
            current["energy_wh"] += abs(energy)
            current["delta_soc"] += abs(delta)
            current["transitions"] += 1
            current["end"] = end_int
            current["last_ts"] = ended
            continue
        flush()
        current = {
            "start": start_int,
            "end": end_int,
            "energy_wh": abs(energy),
            "delta_soc": abs(delta),
            "transitions": 1,
            "last_ts": ended,
        }
    flush()

    sessions = [
        group for group in groups
        if group["delta_soc"] >= min_session_delta_soc
    ]
    if not sessions:
        return None
    wh_per_percent = _weighted_median(
        (group["energy_wh"] / group["delta_soc"], group["delta_soc"])
        for group in sessions
    )
    if wh_per_percent is None:
        return None
    return {
        "direction": direction,
        "kwh": round(wh_per_percent / 10.0, 3),
        "wh_per_percent": round(wh_per_percent, 1),
        "energy_kwh": round(
            sum(group["energy_wh"] for group in sessions) / 1000.0, 3
        ),
        "delta_soc": sum(group["delta_soc"] for group in sessions),
        "sessions": len(sessions),
        "transitions": sum(group["transitions"] for group in sessions),
    }


def _segment_direction(item: dict) -> Optional[str]:
    direction = str(item.get("direction") or "")
    if direction in ("charge", "discharge"):
        return direction
    setpoint = _number(item.get("setpoint_a"))
    if setpoint is None:
        return None
    if setpoint > MIN_ACTIVE_CURRENT_A:
        return "charge"
    if setpoint < -MIN_ACTIVE_CURRENT_A:
        return "discharge"
    return None


def aggregate_power(
    segments: Iterable[dict],
    direction: str,
    *,
    min_abs_setpoint_a: float = MIN_ACTIVE_CURRENT_A,
) -> dict:
    """Time-weighted power by integer SoC and integer current setpoint."""
    if direction not in ("charge", "discharge"):
        raise ValueError("direction must be 'charge' or 'discharge'")
    cells: dict[tuple[int, int], dict[str, list[tuple[float, float]]]] = (
        defaultdict(
            lambda: {
                "ac_w": [],
                "dc_w": [],
                "efficiency": [],
                "w_per_a": [],
            }
        )
    )
    for item in segments:
        soc = _number(item.get("soc"))
        setpoint = _number(item.get("setpoint_a"))
        duration = _number(item.get("duration_s"))
        if (
            soc is None
            or setpoint is None
            or duration is None
            or duration <= 0
        ):
            continue
        if abs(setpoint) < min_abs_setpoint_a:
            continue
        if _segment_direction(item) != direction:
            continue
        soc_bin = int(round(soc))
        current_bin = int(round(abs(setpoint)))
        if soc_bin < 0 or soc_bin > 100 or current_bin < 1:
            continue
        ac_power = abs(_number(item.get("ac_power_w")) or 0.0)
        dc_power = abs(_number(item.get("dc_power_w")) or 0.0)
        efficiency = _number(item.get("efficiency_pct"))
        entry = cells[(soc_bin, current_bin)]
        entry["ac_w"].append((ac_power, duration))
        entry["dc_w"].append((dc_power, duration))
        if efficiency is not None and efficiency > 0:
            entry["efficiency"].append((efficiency, duration))
        entry["w_per_a"].append(
            (ac_power / abs(setpoint), duration)
        )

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
                    "ac_w": _weighted_stat(entry["ac_w"]),
                    "dc_w": _weighted_stat(entry["dc_w"]),
                    "efficiency": _weighted_stat(
                        entry["efficiency"]
                    ),
                    "w_per_a": _weighted_stat(entry["w_per_a"]),
                }
            )
        rows.append(row)
    return {"currents": currents, "rows": rows}


def aggregate_power_by_current(
    segments: Iterable[dict],
    direction: str,
    *,
    min_abs_setpoint_a: float = MIN_ACTIVE_CURRENT_A,
) -> list[dict]:
    """Time-weighted power by current setpoint, ignoring SoC."""
    if direction not in ("charge", "discharge"):
        raise ValueError("direction must be 'charge' or 'discharge'")
    buckets: dict[int, dict[str, list[tuple[float, float]]]] = defaultdict(
        lambda: {
            "ac_w": [],
            "dc_w": [],
            "efficiency": [],
            "w_per_a": [],
        }
    )
    for item in segments:
        setpoint = _number(item.get("setpoint_a"))
        duration = _number(item.get("duration_s"))
        if (
            setpoint is None
            or duration is None
            or duration <= 0
            or abs(setpoint) < min_abs_setpoint_a
        ):
            continue
        if _segment_direction(item) != direction:
            continue
        current = int(round(abs(setpoint)))
        ac_power = abs(_number(item.get("ac_power_w")) or 0.0)
        dc_power = abs(_number(item.get("dc_power_w")) or 0.0)
        efficiency = _number(item.get("efficiency_pct"))
        bucket = buckets[current]
        bucket["ac_w"].append((ac_power, duration))
        bucket["dc_w"].append((dc_power, duration))
        if efficiency is not None and efficiency > 0:
            bucket["efficiency"].append((efficiency, duration))
        bucket["w_per_a"].append(
            (ac_power / abs(setpoint), duration)
        )

    rows = []
    for current in sorted(buckets):
        bucket = buckets[current]
        rows.append(
            {
                "current_a": current,
                "ac_w": _weighted_stat(bucket["ac_w"]),
                "dc_w": _weighted_stat(bucket["dc_w"]),
                "efficiency": _weighted_stat(bucket["efficiency"]),
                "w_per_a": _weighted_stat(bucket["w_per_a"]),
            }
        )
    return rows
