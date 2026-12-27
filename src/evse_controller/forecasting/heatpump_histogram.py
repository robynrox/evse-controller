"""Site-adaptive heat-pump power histogram forecast.

The forecast primitive is a probability distribution over half-hour-slot
power, represented as sparse 25 W-bin samples.  It is not a scalar mean or
P50.  Historical observations are weighted by outdoor temperature (and a
trailing-temperature proxy for building thermal inertia), schedule class,
and an adaptively selected history window.  Scheduled DHW and weekly
legionella windows are modelled as their own classes and mixed by time
fraction for slots that straddle a schedule boundary.

This module is deliberately independent of InfluxDB and the planner: the
history-source layer prepares :class:`HistogramObservation` values from
either the Influx export or the local load-profile archive.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
import math
import re
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


WEEKDAYS = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}
DEFAULT_BIN_WIDTH_W = 25.0
DEFAULT_TEMPERATURE_BANDWIDTH_C = 1.0
DEFAULT_TRAILING_HOURS = 24
DEFAULT_TRAILING_BANDWIDTH_C = 2.0
DEFAULT_WINDOW_CANDIDATES = (28, 90, 180, 365)
DEFAULT_SELECTION_DAYS = 28
DEFAULT_SCHEDULED_WINDOW_DAYS = 28
DEFAULT_CALIBRATION_DAYS = 28
DEFAULT_CALIBRATION_MIN_SLOT_SAMPLES = 5
DEFAULT_WEEKDAY_OTHER_WEIGHT = 0.25
DEFAULT_ACTIVE_THRESHOLD_W = 100.0
SCHEMA_VERSION = 1
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*:\s*(.*)$")


@dataclass(frozen=True)
class ScheduleWindow:
    """A recurring local-time window."""

    label: str
    weekday: Optional[int]
    start_minute: int
    duration_minutes: int

    def contains(self, when: datetime) -> bool:
        local_minute = when.hour * 60 + when.minute
        if self.weekday is None:
            return (
                (local_minute - self.start_minute) % 1440
                < self.duration_minutes
            )
        days = int(math.ceil(self.duration_minutes / 1440.0)) + 1
        for offset in range(days + 1):
            anchor_date = when.date() - timedelta(days=offset)
            if anchor_date.weekday() != self.weekday:
                continue
            anchor = datetime.combine(
                anchor_date, time.min, tzinfo=when.tzinfo
            ) + timedelta(minutes=self.start_minute)
            if anchor <= when < anchor + timedelta(
                minutes=self.duration_minutes
            ):
                return True
        return False


@dataclass(frozen=True)
class _WindowSet:
    effective_from: Optional[date]
    windows: tuple[ScheduleWindow, ...]


def _parse_clock(text: str) -> int:
    parts = text.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid clock time {text!r}; expected HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid clock time {text!r}")
    return hour * 60 + minute


def parse_schedule_window(text: str) -> ScheduleWindow:
    """Parse ``HH:MM-HH:MM`` or ``Mon HH:MM-HH:MM``."""
    raw = str(text).strip()
    tokens = raw.split()
    weekday = None
    if len(tokens) == 2:
        key = tokens[0].lower()[:3]
        if key not in WEEKDAYS:
            raise ValueError(f"Unknown weekday {tokens[0]!r} in {text!r}")
        weekday = WEEKDAYS[key]
        time_part = tokens[1]
    elif len(tokens) == 1:
        time_part = tokens[0]
    else:
        raise ValueError(
            f"Invalid window {text!r}; use HH:MM-HH:MM or Mon HH:MM-HH:MM"
        )
    if "-" not in time_part:
        raise ValueError(f"Invalid window time range {time_part!r}")
    start_text, end_text = time_part.split("-", 1)
    start = _parse_clock(start_text)
    end = _parse_clock(end_text)
    duration = (end - start) % 1440
    if duration == 0:
        duration = 1440
    return ScheduleWindow(
        label=raw,
        weekday=weekday,
        start_minute=start,
        duration_minutes=duration,
    )


def _normalise_schedule_lines(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if isinstance(value, Mapping):
        return [
            line.strip()
            for line in str(value.get("text", "")).splitlines()
            if line.strip()
        ]
    lines: list[str] = []
    for item in value:
        if isinstance(item, str):
            lines.extend(
                line.strip()
                for line in item.splitlines()
                if line.strip()
            )
    return lines


def _parse_window_sets(lines: Sequence[str]) -> tuple[_WindowSet, ...]:
    grouped: dict[Optional[date], dict[str, ScheduleWindow]] = defaultdict(
        dict
    )
    for raw in lines:
        text = str(raw).strip()
        if not text or text.startswith("#"):
            continue
        effective = None
        match = _DATE_PREFIX.match(text)
        if match:
            effective = date.fromisoformat(match.group(1))
            text = match.group(2).strip()
        if not text:
            raise ValueError(f"Missing window in schedule line {raw!r}")
        window = parse_schedule_window(text)
        grouped[effective][window.label] = window
    ordered = sorted(
        grouped.items(),
        key=lambda item: (
            item[0] is not None,
            item[0] or date.min,
        ),
    )
    return tuple(
        _WindowSet(effective_from=effective, windows=tuple(windows.values()))
        for effective, windows in ordered
    )


@dataclass(frozen=True)
class HeatPumpSchedule:
    """Effective-dated daily DHW and weekly legionella schedule."""

    dhw: tuple[_WindowSet, ...] = ()
    legionella: tuple[_WindowSet, ...] = ()
    raw_config: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def from_config(cls, payload: Optional[Mapping[str, Any]]) -> "HeatPumpSchedule":
        payload = payload or {}
        dhw_lines = _normalise_schedule_lines(
            payload.get("dhw_windows")
        )
        legionella_lines = _normalise_schedule_lines(
            payload.get("legionella_windows")
        )
        return cls(
            dhw=_parse_window_sets(dhw_lines),
            legionella=_parse_window_sets(legionella_lines),
            raw_config={
                "dhw_windows": tuple(dhw_lines),
                "legionella_windows": tuple(legionella_lines),
            },
        )

    @classmethod
    def from_text(
        cls,
        dhw_lines: Sequence[str] = (),
        legionella_lines: Sequence[str] = (),
    ) -> "HeatPumpSchedule":
        return cls.from_config(
            {
                "dhw_windows": list(dhw_lines),
                "legionella_windows": list(legionella_lines),
            }
        )

    @property
    def configured(self) -> bool:
        return bool(self.dhw or self.legionella)

    def configured_classes(self) -> set[str]:
        classes = {"space"}
        if self.dhw:
            classes.add("dhw")
        if self.legionella:
            classes.add("legionella")
        return classes

    @staticmethod
    def _windows_for_sets(
        sets: Sequence[_WindowSet], day: date
    ) -> tuple[ScheduleWindow, ...]:
        selected: Optional[_WindowSet] = None
        selected_key: Optional[tuple[bool, date]] = None
        for entry in sets:
            if entry.effective_from is not None and entry.effective_from > day:
                continue
            key = (
                entry.effective_from is not None,
                entry.effective_from or date.min,
            )
            if selected_key is None or key >= selected_key:
                selected = entry
                selected_key = key
        return selected.windows if selected is not None else ()

    def windows_for(self, kind: str, day: date) -> tuple[ScheduleWindow, ...]:
        if kind == "dhw":
            return self._windows_for_sets(self.dhw, day)
        if kind == "legionella":
            return self._windows_for_sets(self.legionella, day)
        raise ValueError(f"Unknown schedule kind {kind!r}")

    def classify(self, when: datetime) -> str:
        day = when.date()
        if any(
            window.contains(when)
            for window in self.windows_for("legionella", day)
        ):
            return "legionella"
        if any(
            window.contains(when)
            for window in self.windows_for("dhw", day)
        ):
            return "dhw"
        return "space"

    def regime_fractions(
        self,
        day: date,
        slot: int,
        *,
        zone: ZoneInfo,
        regime_mode: str = "sample",
    ) -> dict[str, float]:
        """Fractions of five-minute points in a local half-hour slot."""
        base = datetime.combine(day, time.min, tzinfo=zone) + timedelta(
            minutes=30 * slot
        )
        counts: dict[str, int] = defaultdict(int)
        for offset in range(0, 30, 5):
            counts[self.classify(base + timedelta(minutes=offset))] += 1
        total = sum(counts.values())
        if regime_mode == "dominant":
            if not counts:
                return {"space": 1.0}
            priority = {"legionella": 0, "dhw": 1, "space": 2}
            dominant = max(
                counts,
                key=lambda regime: (
                    counts[regime],
                    -priority.get(regime, 3),
                ),
            )
            return {dominant: 1.0}
        return {
            regime: count / total
            for regime, count in sorted(counts.items())
        }

    def to_config(self) -> dict[str, list[str]]:
        return {
            "dhw_windows": list(
                self.raw_config.get("dhw_windows", ())
            ),
            "legionella_windows": list(
                self.raw_config.get("legionella_windows", ())
            ),
        }


@dataclass(frozen=True)
class HistogramObservation:
    """One measured power sample/weight with local time and weather."""

    when: datetime
    power_w: float
    weight: float = 1.0
    temperature_c: Optional[float] = None
    trailing_temperature_c: Optional[float] = None
    regime: Optional[str] = None


@dataclass(frozen=True)
class SourceSample:
    """Aggregated power bins for one historical day/slot/regime."""

    day: date
    weekday: int
    temperature_c: Optional[float]
    trailing_temperature_c: Optional[float]
    regime: str
    #: Sparse ``(bin_index, weight)`` pairs; zero-mass bins are omitted.
    bins: tuple[tuple[int, float], ...]


@dataclass(frozen=True)
class HistogramForecastParams:
    bin_width_w: float = DEFAULT_BIN_WIDTH_W
    temperature_bandwidth_c: float = DEFAULT_TEMPERATURE_BANDWIDTH_C
    trailing_hours: int = DEFAULT_TRAILING_HOURS
    trailing_bandwidth_c: float = DEFAULT_TRAILING_BANDWIDTH_C
    candidate_windows: tuple[int, ...] = DEFAULT_WINDOW_CANDIDATES
    selection_days: int = DEFAULT_SELECTION_DAYS
    scheduled_window_days: int = DEFAULT_SCHEDULED_WINDOW_DAYS
    weekday_other_weight: float = DEFAULT_WEEKDAY_OTHER_WEIGHT
    active_threshold_w: float = DEFAULT_ACTIVE_THRESHOLD_W
    regime_mode: str = "sample"

    def to_dict(self) -> dict:
        return {
            "bin_width_w": self.bin_width_w,
            "temperature_bandwidth_c": self.temperature_bandwidth_c,
            "trailing_hours": self.trailing_hours,
            "trailing_bandwidth_c": self.trailing_bandwidth_c,
            "candidate_windows": list(self.candidate_windows),
            "selection_days": self.selection_days,
            "scheduled_window_days": self.scheduled_window_days,
            "weekday_other_weight": self.weekday_other_weight,
            "active_threshold_w": self.active_threshold_w,
            "regime_mode": self.regime_mode,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "HistogramForecastParams":
        return cls(
            bin_width_w=float(
                payload.get("bin_width_w", DEFAULT_BIN_WIDTH_W)
            ),
            temperature_bandwidth_c=float(
                payload.get(
                    "temperature_bandwidth_c",
                    DEFAULT_TEMPERATURE_BANDWIDTH_C,
                )
            ),
            trailing_hours=int(
                payload.get("trailing_hours", DEFAULT_TRAILING_HOURS)
            ),
            trailing_bandwidth_c=float(
                payload.get(
                    "trailing_bandwidth_c",
                    DEFAULT_TRAILING_BANDWIDTH_C,
                )
            ),
            candidate_windows=tuple(
                int(value)
                for value in payload.get(
                    "candidate_windows", DEFAULT_WINDOW_CANDIDATES
                )
            ),
            selection_days=int(
                payload.get("selection_days", DEFAULT_SELECTION_DAYS)
            ),
            scheduled_window_days=int(
                payload.get(
                    "scheduled_window_days",
                    DEFAULT_SCHEDULED_WINDOW_DAYS,
                )
            ),
            weekday_other_weight=float(
                payload.get(
                    "weekday_other_weight",
                    DEFAULT_WEEKDAY_OTHER_WEIGHT,
                )
            ),
            active_threshold_w=float(
                payload.get(
                    "active_threshold_w", DEFAULT_ACTIVE_THRESHOLD_W
                )
            ),
            regime_mode=str(payload.get("regime_mode", "sample")),
        )


def _zone_for(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _observation_regime(
    observation: HistogramObservation,
    schedule: Optional[HeatPumpSchedule],
) -> str:
    if observation.regime in ("space", "dhw", "legionella"):
        return str(observation.regime)
    if schedule is None:
        return "space"
    return schedule.classify(observation.when)


def _observation_slot(
    observation: HistogramObservation, zone: ZoneInfo
) -> tuple[date, int, int]:
    local = observation.when.astimezone(zone)
    day = local.date()
    slot = local.hour * 2 + (1 if local.minute >= 30 else 0)
    return day, slot, local.weekday()


def _append_power(
    bins: dict[float, float], power_w: float, weight: float
) -> None:
    if weight <= 0 or not math.isfinite(weight):
        return
    bins[power_w] = bins.get(power_w, 0.0) + float(weight)


def _build_sources(
    observations: Iterable[HistogramObservation],
    schedule: Optional[HeatPumpSchedule],
    *,
    timezone_name: str,
    bin_width_w: float,
) -> dict[int, tuple[SourceSample, ...]]:
    zone = _zone_for(timezone_name)
    grouped: dict[
        tuple[int, date, str],
        dict[str, Any],
    ] = {}
    for observation in observations:
        if not math.isfinite(observation.power_w):
            continue
        if observation.power_w < 0:
            continue
        day, slot, weekday = _observation_slot(observation, zone)
        regime = _observation_regime(observation, schedule)
        key = (slot, day, regime)
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "weekday": weekday,
                "bins": {},
                "temp_sum": 0.0,
                "temp_weight": 0.0,
                "trailing_sum": 0.0,
                "trailing_weight": 0.0,
            }
            grouped[key] = entry
        bin_index = int(
            math.floor(max(0.0, float(observation.power_w)) / bin_width_w)
        )
        _append_power(
            entry["bins"],
            float(bin_index),
            float(observation.weight),
        )
        if observation.temperature_c is not None:
            entry["temp_sum"] += (
                float(observation.temperature_c)
                * float(observation.weight)
            )
            entry["temp_weight"] += float(observation.weight)
        if observation.trailing_temperature_c is not None:
            entry["trailing_sum"] += (
                float(observation.trailing_temperature_c)
                * float(observation.weight)
            )
            entry["trailing_weight"] += float(observation.weight)
    by_slot: dict[int, list[SourceSample]] = defaultdict(list)
    for (slot, day, regime), entry in grouped.items():
        temp = (
            entry["temp_sum"] / entry["temp_weight"]
            if entry["temp_weight"] > 0
            else None
        )
        trailing = (
            entry["trailing_sum"] / entry["trailing_weight"]
            if entry["trailing_weight"] > 0
            else None
        )
        by_slot[slot].append(
            SourceSample(
                day=day,
                weekday=entry["weekday"],
                temperature_c=temp,
                trailing_temperature_c=trailing,
                regime=regime,
                bins=tuple(
                    (int(index), round(weight, 6))
                    for index, weight in sorted(entry["bins"].items())
                    if weight > 0
                ),
            )
        )
    return {
        slot: tuple(
            sorted(
                entries,
                key=lambda item: (item.day, item.regime),
            )
        )
        for slot, entries in by_slot.items()
    }


def _distribution_from_sources(
    entries: Sequence[SourceSample],
    *,
    target_day: date,
    target_slot: int,
    target_weekday: int,
    regime_fractions: Mapping[str, float],
    temperature_c: Optional[float],
    trailing_temperature_c: Optional[float],
    params: HistogramForecastParams,
    space_window_days: int,
    scheduled_window_days: int,
    calibration_delta: Optional[float] = None,
) -> tuple[tuple[float, float], ...]:
    """Compute sparse weighted histogram samples from source entries."""
    if not entries:
        return ()
    bin_weights: dict[int, float] = defaultdict(float)
    total_bin_weight = 0.0
    for regime, fraction in regime_fractions.items():
        if fraction <= 0:
            continue
        if regime == "space":
            window_days = space_window_days
        elif regime in ("dhw", "legionella"):
            window_days = scheduled_window_days
        else:
            continue
        regime_bins: dict[int, float] = defaultdict(float)
        regime_total = 0.0
        for entry in entries:
            if entry.regime != regime:
                continue
            age = (target_day - entry.day).days
            if age <= 0 or age > window_days:
                continue
            weight = 1.0
            if regime == "space":
                if temperature_c is None:
                    continue
                if entry.temperature_c is None:
                    continue
                if params.temperature_bandwidth_c <= 0:
                    continue
                delta = (
                    entry.temperature_c - float(temperature_c)
                ) / params.temperature_bandwidth_c
                weight *= math.exp(-0.5 * delta * delta)
                if (
                    trailing_temperature_c is not None
                    and params.trailing_bandwidth_c > 0
                ):
                    if entry.trailing_temperature_c is None:
                        continue
                    delta_t = (
                        entry.trailing_temperature_c
                        - float(trailing_temperature_c)
                    ) / params.trailing_bandwidth_c
                    weight *= math.exp(-0.5 * delta_t * delta_t)
            else:
                if entry.weekday != target_weekday:
                    weight *= params.weekday_other_weight
                if weight <= 0:
                    continue
            if weight <= 0:
                continue
            for index, sample_weight in entry.bins:
                contribution = weight * float(sample_weight)
                regime_bins[int(index)] += contribution
                regime_total += contribution
        if regime_total <= 0:
            continue
        for index, contribution in regime_bins.items():
            bin_weights[index] += fraction * contribution / regime_total
        total_bin_weight += fraction
    if total_bin_weight <= 0 or not bin_weights:
        return ()
    probabilities = {
        index: weight / total_bin_weight
        for index, weight in bin_weights.items()
    }
    total_probability = sum(probabilities.values())
    if total_probability <= 0:
        return ()
    probabilities = {
        index: weight / total_probability
        for index, weight in probabilities.items()
    }
    if calibration_delta is not None:
        threshold_w = params.active_threshold_w
        active_mass = sum(
            weight
            for index, weight in probabilities.items()
            if (index + 0.5) * params.bin_width_w >= threshold_w
        )
        if 0.0 < active_mass < 1.0:
            target_active = min(
                1.0, max(0.0, active_mass + float(calibration_delta))
            )
            active_scale = target_active / active_mass
            inactive_scale = (
                (1.0 - target_active) / (1.0 - active_mass)
            )
            probabilities = {
                index: weight
                * (
                    active_scale
                    if (index + 0.5) * params.bin_width_w >= threshold_w
                    else inactive_scale
                )
                for index, weight in probabilities.items()
            }
    samples = tuple(
        (
            (index + 0.5) * params.bin_width_w / 1000.0,
            weight,
        )
        for index, weight in sorted(probabilities.items())
    )
    return samples


def samples_mean(samples: Sequence[tuple[float, float]]) -> float:
    total = sum(weight for _, weight in samples)
    if total <= 0:
        return 0.0
    return sum(kw * weight for kw, weight in samples) / total


def samples_quantile(
    samples: Sequence[tuple[float, float]], quantile: float
) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples, key=lambda item: item[0])
    total = sum(weight for _, weight in ordered)
    if total <= 0:
        return 0.0
    target = max(0.0, min(1.0, float(quantile))) * total
    cumulative = 0.0
    for index, (kw, weight) in enumerate(ordered):
        cumulative += weight
        if cumulative >= target:
            if index == 0:
                lower = kw
            else:
                lower = ordered[index - 1][0]
            return kw if quantile >= 0.5 else lower
    return ordered[-1][0]


def samples_active_probability(
    samples: Sequence[tuple[float, float]],
    threshold_kw: float,
) -> float:
    total = sum(weight for _, weight in samples)
    if total <= 0:
        return 0.0
    return sum(
        weight for kw, weight in samples if kw >= threshold_kw
    ) / total


def samples_crps_kw(
    distribution: Sequence[tuple[float, float]],
    actual: Sequence[tuple[float, float]],
) -> Optional[float]:
    """CRPS of a discrete weighted distribution against weighted samples."""
    if not distribution or not actual:
        return None
    distribution_total = sum(weight for _, weight in distribution)
    actual_total = sum(weight for _, weight in actual)
    if distribution_total <= 0 or actual_total <= 0:
        return None
    ordered = sorted(distribution, key=lambda item: item[0])
    spread = 0.0
    cumulative_probability = 0.0
    cumulative_weighted = 0.0
    for value, weight in ordered:
        probability = weight / distribution_total
        spread += probability * (
            value * cumulative_probability - cumulative_weighted
        )
        cumulative_probability += probability
        cumulative_weighted += probability * value
    term = 0.0
    for actual_value, actual_weight in actual:
        expected_distance = sum(
            weight / distribution_total * abs(value - actual_value)
            for value, weight in ordered
        )
        term += (actual_weight / actual_total) * (
            expected_distance - spread
        )
    return term


def _weighted_quantile_pairs(
    pairs: Sequence[tuple[float, float]], quantile: float
) -> float:
    if not pairs:
        return 0.0
    ordered = sorted(pairs, key=lambda item: item[0])
    total = sum(weight for _, weight in ordered)
    target = max(0.0, min(1.0, quantile)) * total
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative >= target:
            return value
    return ordered[-1][0]


@dataclass
class HeatPumpHistogramModel:
    timezone: str = "Europe/London"
    params: HistogramForecastParams = field(
        default_factory=HistogramForecastParams
    )
    schedule_config: Mapping[str, Any] = field(default_factory=dict)
    selected_window_days: int = DEFAULT_WINDOW_CANDIDATES[-1]
    scheduled_window_days: int = DEFAULT_SCHEDULED_WINDOW_DAYS
    history_cutoff: Optional[date] = None
    sources: Mapping[int, tuple[SourceSample, ...]] = field(
        default_factory=dict
    )
    calibration_by_slot: Mapping[int, float] = field(default_factory=dict)
    validation: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self._zone = _zone_for(self.timezone)
        self.schedule = HeatPumpSchedule.from_config(self.schedule_config)

    def predict_distribution(
        self,
        when: datetime,
        temperature_c: Optional[float],
        trailing_temperature_c: Optional[float] = None,
    ) -> tuple[tuple[float, float], ...]:
        local = when.astimezone(self._zone)
        day = local.date()
        slot = local.hour * 2 + (1 if local.minute >= 30 else 0)
        weekday = local.weekday()
        fractions = self.schedule.regime_fractions(
            day,
            slot,
            zone=self._zone,
            regime_mode=self.params.regime_mode,
        )
        return _distribution_from_sources(
            self.sources.get(slot, ()),
            target_day=day,
            target_slot=slot,
            target_weekday=weekday,
            regime_fractions=fractions,
            temperature_c=temperature_c,
            trailing_temperature_c=trailing_temperature_c,
            params=self.params,
            space_window_days=self.selected_window_days,
            scheduled_window_days=self.scheduled_window_days,
            calibration_delta=self.calibration_by_slot.get(slot),
        )

    def predict_mean(
        self,
        when: datetime,
        temperature_c: Optional[float],
        trailing_temperature_c: Optional[float] = None,
    ) -> Optional[float]:
        samples = self.predict_distribution(
            when, temperature_c, trailing_temperature_c
        )
        return samples_mean(samples) if samples else None

    def predict_quantile(
        self,
        when: datetime,
        temperature_c: Optional[float],
        trailing_temperature_c: Optional[float] = None,
        *,
        quantile: float = 0.5,
    ) -> Optional[float]:
        samples = self.predict_distribution(
            when, temperature_c, trailing_temperature_c
        )
        return (
            samples_quantile(samples, quantile) if samples else None
        )

    def predict_active_probability(
        self,
        when: datetime,
        temperature_c: Optional[float],
        trailing_temperature_c: Optional[float] = None,
    ) -> Optional[float]:
        samples = self.predict_distribution(
            when, temperature_c, trailing_temperature_c
        )
        if not samples:
            return None
        return samples_active_probability(
            samples, self.params.active_threshold_w / 1000.0
        )

    def with_calibration(
        self, deltas: Mapping[int, float]
    ) -> "HeatPumpHistogramModel":
        clone = replace(
            self,
            calibration_by_slot={
                int(slot): float(delta)
                for slot, delta in deltas.items()
            },
        )
        return clone

    def to_dict(self) -> dict:
        return {
            "version": SCHEMA_VERSION,
            "timezone": self.timezone,
            "params": self.params.to_dict(),
            "schedule": self.schedule.to_config(),
            "selected_window_days": self.selected_window_days,
            "scheduled_window_days": self.scheduled_window_days,
            "history_cutoff": (
                self.history_cutoff.isoformat()
                if self.history_cutoff is not None
                else None
            ),
            "calibration_by_slot": {
                str(slot): float(delta)
                for slot, delta in sorted(
                    self.calibration_by_slot.items()
                )
            },
            "validation": dict(self.validation),
            "sources": {
                str(slot): [
                    {
                        "day": sample.day.isoformat(),
                        "weekday": sample.weekday,
                        "temperature_c": sample.temperature_c,
                        "trailing_temperature_c": (
                            sample.trailing_temperature_c
                        ),
                        "regime": sample.regime,
                        "bins": [
                            [index, weight]
                            for index, weight in sample.bins
                        ],
                    }
                    for sample in entries
                ]
                for slot, entries in sorted(self.sources.items())
            },
        }

    @classmethod
    def from_dict(
        cls, payload: Mapping[str, Any]
    ) -> "HeatPumpHistogramModel":
        version = int(payload.get("version", 0))
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported heat-pump histogram model version {version}"
            )
        raw_sources = payload.get("sources") or {}
        sources: dict[int, tuple[SourceSample, ...]] = {}
        for slot_text, entries in raw_sources.items():
            slot = int(slot_text)
            parsed = []
            for entry in entries or []:
                if not isinstance(entry, Mapping):
                    continue
                try:
                    day = date.fromisoformat(str(entry["day"]))
                    raw_bins = entry.get("bins")
                    if raw_bins is None:
                        raw_bins = []
                    bins = tuple(
                        (int(index), float(weight))
                        for index, weight in raw_bins
                        if float(weight) > 0
                    )
                    parsed.append(
                        SourceSample(
                            day=day,
                            weekday=int(entry["weekday"]),
                            temperature_c=(
                                None
                                if entry.get("temperature_c") is None
                                else float(entry["temperature_c"])
                            ),
                            trailing_temperature_c=(
                                None
                                if entry.get(
                                    "trailing_temperature_c"
                                )
                                is None
                                else float(
                                    entry["trailing_temperature_c"]
                                )
                            ),
                            regime=str(entry.get("regime") or "space"),
                            bins=bins,
                        )
                    )
                except (KeyError, TypeError, ValueError):
                    continue
            sources[slot] = tuple(parsed)
        cutoff_text = payload.get("history_cutoff")
        return cls(
            timezone=str(payload.get("timezone", "Europe/London")),
            params=HistogramForecastParams.from_dict(
                payload.get("params") or {}
            ),
            schedule_config=payload.get("schedule") or {},
            selected_window_days=int(
                payload.get(
                    "selected_window_days",
                    DEFAULT_WINDOW_CANDIDATES[-1],
                )
            ),
            scheduled_window_days=int(
                payload.get(
                    "scheduled_window_days",
                    DEFAULT_SCHEDULED_WINDOW_DAYS,
                )
            ),
            history_cutoff=(
                date.fromisoformat(cutoff_text)
                if cutoff_text
                else None
            ),
            sources=sources,
            calibration_by_slot={
                int(slot): float(delta)
                for slot, delta in (
                    payload.get("calibration_by_slot") or {}
                ).items()
            },
            validation=payload.get("validation") or {},
        )


def _build_validation_data(
    observation_list: Sequence[HistogramObservation],
    schedule: HeatPumpSchedule,
    *,
    zone: ZoneInfo,
) -> tuple[
    list[tuple[date, int, Optional[float], Optional[float], tuple[tuple[float, float], ...], dict[str, float]]],
    list[date],
]:
    grouped_actual: dict[
        tuple[date, int, str], dict[float, float]
    ] = defaultdict(dict)
    temp_sums: dict[tuple[date, int, str], list[float]] = defaultdict(
        lambda: [0.0, 0.0]
    )
    trailing_sums: dict[tuple[date, int, str], list[float]] = defaultdict(
        lambda: [0.0, 0.0]
    )
    days_set: set[date] = set()
    for observation in observation_list:
        day, slot, _weekday = _observation_slot(observation, zone)
        regime = _observation_regime(observation, schedule)
        days_set.add(day)
        bounds = grouped_actual[(day, slot, regime)]
        power = round(float(observation.power_w), 3)
        bounds[power] = bounds.get(power, 0.0) + float(observation.weight)
        weight = float(observation.weight)
        if observation.temperature_c is not None:
            temp_sums[(day, slot, regime)][0] += (
                float(observation.temperature_c) * weight
            )
            temp_sums[(day, slot, regime)][1] += weight
        if observation.trailing_temperature_c is not None:
            trailing_sums[(day, slot, regime)][0] += (
                float(observation.trailing_temperature_c) * weight
            )
            trailing_sums[(day, slot, regime)][1] += weight
    targets = []
    for (day, slot, regime), bins in grouped_actual.items():
        if regime != "space" or not bins:
            continue
        divisible = temp_sums.get((day, slot, regime), [0.0, 0.0])
        if divisible[1] <= 0:
            continue
        target_temp = divisible[0] / divisible[1]
        trailing = trailing_sums.get((day, slot, regime), [0.0, 0.0])
        target_trailing = (
            trailing[0] / trailing[1] if trailing[1] > 0 else None
        )
        targets.append(
            (
                day,
                slot,
                target_temp,
                target_trailing,
                tuple(bins.items()),
                {},
            )
        )
    return targets, sorted(days_set)


def _fit_calibration_deltas(
    sources: Mapping[int, tuple[SourceSample, ...]],
    targets: Sequence[tuple[Any, ...]],
    schedule: HeatPumpSchedule,
    zone: ZoneInfo,
    params: HistogramForecastParams,
    selected_window: int,
    scheduled_window: int,
    *,
    calibration_days: int,
    min_slot_samples: int,
) -> dict[int, float]:
    if calibration_days <= 0:
        return {}
    eligible_days = sorted({target[0] for target in targets})
    calibration_set = set(
        eligible_days[-max(1, int(calibration_days)):]
    )
    slot_totals: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for day, slot, target_temp, target_trailing, actual, _ in targets:
        if day not in calibration_set:
            continue
        fractions = schedule.regime_fractions(
            day, slot, zone=zone, regime_mode=params.regime_mode
        )
        if fractions.get("space", 0.0) < 0.999999:
            continue
        distribution = _distribution_from_sources(
            sources.get(slot, ()),
            target_day=day,
            target_slot=slot,
            target_weekday=day.weekday(),
            regime_fractions=fractions,
            temperature_c=target_temp,
            trailing_temperature_c=target_trailing,
            params=params,
            space_window_days=selected_window,
            scheduled_window_days=scheduled_window,
        )
        if not distribution:
            continue
        actual_weight = sum(weight for _, weight in actual)
        if actual_weight <= 0:
            continue
        actual_active = sum(
            weight
            for value, weight in actual
            if value >= params.active_threshold_w
        ) / actual_weight
        predicted_active = samples_active_probability(
            distribution, params.active_threshold_w / 1000.0
        )
        slot_totals[slot].append((actual_active, predicted_active))
    deltas: dict[int, float] = {}
    for slot, pairs in slot_totals.items():
        if len(pairs) < int(min_slot_samples):
            continue
        actual_mean = sum(actual for actual, _ in pairs) / len(pairs)
        predicted_mean = sum(
            predicted for _, predicted in pairs
        ) / len(pairs)
        deltas[slot] = actual_mean - predicted_mean
    return deltas


def fit_heatpump_histogram(
    observations: Iterable[HistogramObservation],
    schedule: Optional[HeatPumpSchedule] = None,
    *,
    timezone: str = "Europe/London",
    params: Optional[HistogramForecastParams] = None,
    calibration_days: int = 0,
    calibration_min_slot_samples: int = (
        DEFAULT_CALIBRATION_MIN_SLOT_SAMPLES
    ),
) -> HeatPumpHistogramModel:
    """Fit the adaptive histogram model from historical observations.

    Candidate history windows are scored causally against the most recent
    ``params.selection_days`` days of complete space-heating observations.
    """
    params = params or HistogramForecastParams()
    if params.bin_width_w <= 0:
        raise ValueError("bin_width_w must be positive")
    if params.temperature_bandwidth_c <= 0:
        raise ValueError("temperature_bandwidth_c must be positive")
    if params.trailing_bandwidth_c <= 0:
        raise ValueError("trailing_bandwidth_c must be positive")
    if not params.candidate_windows:
        raise ValueError("candidate_windows must not be empty")
    if any(window <= 0 for window in params.candidate_windows):
        raise ValueError("candidate_windows must be positive")
    if params.regime_mode not in ("sample", "dominant"):
        raise ValueError(
            f"Unknown regime_mode {params.regime_mode!r}; expected "
            "'sample' or 'dominant'"
        )
    schedule = schedule or HeatPumpSchedule.from_config(None)
    zone = _zone_for(timezone)
    observation_list = [
        observation
        for observation in observations
        if math.isfinite(observation.power_w)
        and observation.power_w >= 0
        and observation.weight > 0
    ]
    if not observation_list:
        raise ValueError("No heat-pump histogram observations to fit")
    sources = _build_sources(
        observation_list,
        schedule,
        timezone_name=timezone,
        bin_width_w=params.bin_width_w,
    )
    latest_day = max(
        _observation_slot(observation, zone)[0]
        for observation in observation_list
    )
    all_targets, days = _build_validation_data(
        observation_list, schedule, zone=zone
    )
    validation_days = set(
        days[-max(1, int(params.selection_days)):]
    )
    targets = [
        target for target in all_targets if target[0] in validation_days
    ]
    candidate_scores: dict[int, float] = {}
    candidate_counts: dict[int, int] = {}
    for window_days in params.candidate_windows:
        total_crps = 0.0
        count = 0
        for day, slot, target_temp, target_trailing, actual, _ in targets:
            fractions = schedule.regime_fractions(
                day, slot, zone=zone, regime_mode=params.regime_mode
            )
            if fractions.get("space", 0.0) < 0.999999:
                continue
            distribution = _distribution_from_sources(
                sources.get(slot, ()),
                target_day=day,
                target_slot=slot,
                target_weekday=day.weekday(),
                regime_fractions=fractions,
                temperature_c=target_temp,
                trailing_temperature_c=target_trailing,
                params=params,
                space_window_days=window_days,
                scheduled_window_days=params.scheduled_window_days,
            )
            if not distribution:
                continue
            actual_kw = tuple(
                (value / 1000.0, weight)
                for value, weight in actual
            )
            crps = samples_crps_kw(distribution, actual_kw)
            if crps is None:
                continue
            total_crps += crps
            count += 1
        if count:
            candidate_scores[window_days] = total_crps / count
            candidate_counts[window_days] = count
    if not candidate_scores:
        raise ValueError(
            "Not enough history to validate a heat-pump histogram window"
        )
    selected_window = min(
        candidate_scores,
        key=lambda window: (candidate_scores[window], window),
    )
    calibration_deltas = _fit_calibration_deltas(
        sources,
        all_targets,
        schedule,
        zone,
        params,
        selected_window,
        int(params.scheduled_window_days),
        calibration_days=calibration_days,
        min_slot_samples=calibration_min_slot_samples,
    )
    max_window = max(
        int(selected_window), int(params.scheduled_window_days)
    )
    retained: dict[int, list[SourceSample]] = defaultdict(list)
    for slot, entries in sources.items():
        for entry in entries:
            age_from_cutoff = (latest_day - entry.day).days
            if 0 <= age_from_cutoff < max_window:
                retained[slot].append(entry)
    validation = {
        "selected_window_days": selected_window,
        "space_window_crps": {
            str(window): round(value, 6)
            for window, value in sorted(candidate_scores.items())
        },
        "selection_days": params.selection_days,
        "validation_days": len(validation_days),
        "validation_slots": candidate_counts.get(selected_window, 0),
    }
    model = HeatPumpHistogramModel(
        timezone=timezone,
        params=params,
        schedule_config=schedule.to_config(),
        selected_window_days=int(selected_window),
        scheduled_window_days=int(params.scheduled_window_days),
        history_cutoff=latest_day,
        sources={
            slot: tuple(entries)
            for slot, entries in retained.items()
        },
        validation=validation,
    )
    if calibration_deltas:
        model = model.with_calibration(calibration_deltas)
    return model
