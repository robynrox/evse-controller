#!/usr/bin/env python3
"""Offline research harness for heat-pump histogram forecasting.

The first experiment asks a narrow question: on held-out days, does a
temperature-weighted mixture of historical power histograms beat the current
slot/temperature-bin heat-pump model for space-heating slots?  It also
summarises user-declared DHW/legionella windows and tests simple same-slot
weekday weighting for those scheduled classes.

It reads the exported InfluxDB CSV (normally
``data/analysis/influx_analysis.csv.gz``) and an observed or historical
forecast weather CSV.  Nothing here changes live control or the component
model.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from evse_controller.forecasting.heatpump import (
    HeatPumpSample,
    fit_heatpump_model,
)
from evse_controller.tools.analyse_weather_components import (
    load_influx,
    load_weather,
)


WEEKDAYS = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}
DEFAULT_WINDOWS = "28,90,365"
DEFAULT_BANDWIDTHS = "1.0,1.5,2.0"
DEFAULT_BIN_WIDTH_W = 25.0
ACTIVE_THRESHOLD_W = 100.0
PINBALL_QUANTILES = (0.1, 0.5, 0.9)
INTERVAL_QUANTILES = (0.1, 0.9)
CALIBRATION_MIN_SLOT_SAMPLES = 5
DEFAULT_TEST_DAYS = 60
DEFAULT_CURRENT_HISTORY_DAYS = 400


@dataclass(frozen=True)
class ScheduleWindow:
    """A recurring daily or weekly local-time window."""

    label: str
    weekday: Optional[int]
    start_minute: int
    duration_minutes: int


@dataclass(frozen=True)
class Observation:
    """One heat-pump power sample with local time and weather context."""

    when: datetime
    day: date
    slot: int
    weekday: int
    power_w: float
    temperature_c: float
    regime: str
    trailing_temperature_c: Optional[float] = None
    solar_irradiance_wm2: Optional[float] = None


def _parse_clock(text: str) -> int:
    parts = text.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid clock time {text!r}; expected HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid clock time {text!r}")
    return hour * 60 + minute


def parse_window(text: str) -> ScheduleWindow:
    """Parse ``HH:MM-HH:MM`` or ``Mon HH:MM-HH:MM``."""
    raw = str(text).strip()
    tokens = raw.split()
    weekday = None
    if len(tokens) == 2:
        key = tokens[0].lower()[:3]
        if key not in WEEKDAYS:
            raise ValueError(
                f"Unknown weekday {tokens[0]!r} in window {text!r}"
            )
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


def window_contains(window: ScheduleWindow, when: datetime) -> bool:
    """Whether local-aware *when* falls inside a recurring *window*."""
    if window.weekday is None:
        local_minute = when.hour * 60 + when.minute
        return (
            (local_minute - window.start_minute) % 1440
            < window.duration_minutes
        )
    days = int(math.ceil(window.duration_minutes / 1440.0)) + 1
    for offset in range(days + 1):
        anchor_date = when.date() - timedelta(days=offset)
        if anchor_date.weekday() != window.weekday:
            continue
        anchor = datetime.combine(
            anchor_date, time.min, tzinfo=when.tzinfo
        ) + timedelta(minutes=window.start_minute)
        if anchor <= when < anchor + timedelta(
            minutes=window.duration_minutes
        ):
            return True
    return False


def classify_window(
    when: datetime,
    dhw_windows: Sequence[ScheduleWindow],
    legionella_windows: Sequence[ScheduleWindow],
) -> str:
    """Return ``legionella``, ``dhw`` or ``space`` for a local sample time."""
    if any(window_contains(window, when) for window in legionella_windows):
        return "legionella"
    if any(window_contains(window, when) for window in dhw_windows):
        return "dhw"
    return "space"


def load_observations(
    influx_path: str | Path,
    weather_path: str | Path,
    zone: ZoneInfo,
    *,
    dhw_windows: Sequence[ScheduleWindow] = (),
    legionella_windows: Sequence[ScheduleWindow] = (),
    sample_minutes: int = 5,
    trailing_hours: int = 0,
    solar_series: Optional[str] = None,
    solar_hours: int = 1,
) -> list[Observation]:
    """Load 5-minute heat-pump power and join hourly weather temperature."""
    if trailing_hours < 0:
        raise ValueError("trailing_hours must be non-negative")
    if solar_hours < 1:
        raise ValueError("solar_hours must be positive")
    influx, _ = load_influx(influx_path, slot_minutes=sample_minutes)
    heatpump = influx.get("heatpump") or {}
    if not heatpump:
        raise ValueError(f"No heatpump series found in {influx_path}")
    weather, _ = load_weather(weather_path, zone)
    temperatures = weather.get("temperature_c") or {}
    solar_values: dict[datetime, float] = {}
    if solar_series:
        solar_values = weather.get(solar_series) or {}
        if not solar_values:
            raise ValueError(
                f"Weather series {solar_series!r} not found in "
                f"{weather_path}"
            )
    trailing_cache: dict[datetime, Optional[float]] = {}

    def trailing_for(hour_key: datetime) -> Optional[float]:
        if trailing_hours <= 0:
            return None
        if hour_key in trailing_cache:
            return trailing_cache[hour_key]
        values = []
        for offset in range(trailing_hours):
            value = temperatures.get(
                hour_key - timedelta(hours=offset)
            )
            if value is None:
                trailing_cache[hour_key] = None
                return None
            values.append(float(value))
        result = sum(values) / len(values)
        trailing_cache[hour_key] = result
        return result

    solar_cache: dict[datetime, Optional[float]] = {}

    def solar_for(hour_key: datetime) -> Optional[float]:
        if not solar_series:
            return None
        if hour_key in solar_cache:
            return solar_cache[hour_key]
        values = []
        for offset in range(solar_hours):
            value = solar_values.get(
                hour_key - timedelta(hours=offset)
            )
            if value is None:
                solar_cache[hour_key] = None
                return None
            values.append(float(value))
        result = sum(values) / len(values)
        solar_cache[hour_key] = result
        return result

    observations: list[Observation] = []
    for utc, raw_power in sorted(heatpump.items()):
        try:
            power = float(raw_power)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(power):
            continue
        local = utc.astimezone(zone)
        hour_key = utc.astimezone(timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        temperature = temperatures.get(hour_key)
        if temperature is None:
            continue
        observations.append(
            Observation(
                when=local,
                day=local.date(),
                slot=local.hour * 2 + (1 if local.minute >= 30 else 0),
                weekday=local.weekday(),
                power_w=max(0.0, power),
                temperature_c=float(temperature),
                regime=classify_window(
                    local, dhw_windows, legionella_windows
                ),
                trailing_temperature_c=trailing_for(hour_key),
                solar_irradiance_wm2=solar_for(hour_key),
            )
        )
    return observations


def _bin_index(power_w: float, bin_width_w: float, bin_count: int) -> int:
    return max(
        0, min(bin_count - 1, int(math.floor(power_w / bin_width_w)))
    )


def weighted_histogram(
    samples: Sequence[Observation],
    *,
    target_day: date,
    target_temp: Optional[float],
    regime: str,
    window_days: int,
    bin_width_w: float,
    bin_count: int,
    bandwidth_c: Optional[float] = None,
    weekday_mode: str = "uniform",
    weekday_other_weight: float = 0.25,
    recency_mode: str = "linear",
    recency_half_life_days: float = 180.0,
    target_trailing_temp: Optional[float] = None,
    trailing_bandwidth_c: Optional[float] = None,
    target_solar_wm2: Optional[float] = None,
    solar_bandwidth_wm2: Optional[float] = None,
) -> Optional[dict]:
    """Build a recency-weighted historical power distribution.

    For ``space`` observations the weight also includes a Gaussian
    temperature-similarity kernel around *target_temp* when *bandwidth_c* is
    given; ``bandwidth_c=None`` builds an unconditioned slot baseline.  When
    *trailing_bandwidth_c* is given, a second Gaussian kernel compares the
    trailing mean temperature.  For scheduled DHW classes the weekday mode can
    favour the same weekday.  ``recency_mode`` is ``linear`` (newest day weight
    1 down to ``1/window_days`` for the oldest), ``uniform`` or ``exp``
    (half-life in days).
    """
    if recency_mode not in ("linear", "uniform", "exp"):
        raise ValueError(f"Unknown recency_mode {recency_mode!r}")
    if recency_mode == "exp" and recency_half_life_days <= 0:
        raise ValueError("recency_half_life_days must be positive")
    weights = [0.0] * bin_count
    weighted_powers: list[tuple[float, float]] = []
    day_weights: dict[date, float] = defaultdict(float)
    for sample in samples:
        if sample.regime != regime:
            continue
        age = (target_day - sample.day).days
        if age <= 0 or age > window_days:
            continue
        if recency_mode == "uniform":
            recency = 1.0
        elif recency_mode == "exp":
            recency = 0.5 ** (age / recency_half_life_days)
        else:
            recency = (window_days - age + 1) / float(window_days)
        weight = recency
        if regime == "space" and bandwidth_c is not None:
            if bandwidth_c <= 0 or target_temp is None:
                continue
            delta = (sample.temperature_c - target_temp) / bandwidth_c
            weight *= math.exp(-0.5 * delta * delta)
        if regime == "space" and trailing_bandwidth_c is not None:
            if (
                trailing_bandwidth_c <= 0
                or target_trailing_temp is None
                or sample.trailing_temperature_c is None
            ):
                continue
            delta = (
                sample.trailing_temperature_c - target_trailing_temp
            ) / trailing_bandwidth_c
            weight *= math.exp(-0.5 * delta * delta)
        if regime == "space" and solar_bandwidth_wm2 is not None:
            if (
                solar_bandwidth_wm2 <= 0
                or target_solar_wm2 is None
                or sample.solar_irradiance_wm2 is None
            ):
                continue
            delta = (
                sample.solar_irradiance_wm2 - target_solar_wm2
            ) / solar_bandwidth_wm2
            weight *= math.exp(-0.5 * delta * delta)
        if regime != "space" and weekday_mode == "weekly":
            if sample.weekday != target_day.weekday():
                weight *= weekday_other_weight
        if weight <= 0:
            continue
        power_w = max(0.0, sample.power_w)
        index = _bin_index(power_w, bin_width_w, bin_count)
        weights[index] += weight
        weighted_powers.append((power_w, weight))
        day_weights[sample.day] += weight
    total = sum(weights)
    if total <= 0 or not day_weights:
        return None
    probabilities = tuple(value / total for value in weights)
    # Compute the mean and median from the unbinned weighted samples so a
    # low-power pile-up in bin 0 is not shifted toward the bin centre.
    mean_w = sum(power * weight for power, weight in weighted_powers) / total
    weighted_powers.sort(key=lambda pair: pair[0])
    cumulative = 0.0
    median_w = weighted_powers[-1][0]
    for power, weight in weighted_powers:
        cumulative += weight
        if cumulative >= 0.5 * total:
            median_w = power
            break
    sum_sq = sum(value * value for value in day_weights.values())
    effective_days = (
        sum(day_weights.values()) ** 2 / sum_sq if sum_sq > 0 else 0.0
    )
    return {
        "probabilities": probabilities,
        "mean_kw": mean_w / 1000.0,
        "median_kw": median_w / 1000.0,
        "effective_days": effective_days,
        "matched_samples": len(weighted_powers),
        "total_weight": total,
    }


def mixed_weighted_histogram(
    samples: Sequence[Observation],
    *,
    target_day: date,
    target_temp: Optional[float],
    regime_fractions: Mapping[str, float],
    window_days: int,
    bin_width_w: float,
    bin_count: int,
    bandwidth_c: Optional[float] = None,
    weekday_mode: str = "uniform",
    weekday_other_weight: float = 0.25,
    recency_mode: str = "linear",
    recency_half_life_days: float = 180.0,
    target_trailing_temp: Optional[float] = None,
    trailing_bandwidth_c: Optional[float] = None,
    target_solar_wm2: Optional[float] = None,
    solar_bandwidth_wm2: Optional[float] = None,
) -> Optional[dict]:
    """Mix regime-conditional histograms for a partly scheduled slot.

    A 30-minute slot can straddle a user schedule window (for example a
    23:40–00:10 DHW cycle spans parts of two half-hour slots).  The target
    slot's expected power distribution is the time-fraction mixture of the
    historical distributions for each regime present in that slot.
    """
    total_fraction = sum(
        float(value)
        for value in regime_fractions.values()
        if value > 0
    )
    if total_fraction <= 0:
        return None
    weights = [0.0] * bin_count
    contributions: list[tuple[float, dict]] = []
    matched_samples = 0
    effective_days = 0.0
    for regime, raw_fraction in regime_fractions.items():
        fraction = float(raw_fraction) / total_fraction
        if fraction <= 0:
            continue
        candidate = weighted_histogram(
            samples,
            target_day=target_day,
            target_temp=target_temp if regime == "space" else None,
            regime=regime,
            window_days=window_days,
            bin_width_w=bin_width_w,
            bin_count=bin_count,
            bandwidth_c=bandwidth_c if regime == "space" else None,
            weekday_mode=weekday_mode,
            weekday_other_weight=weekday_other_weight,
            recency_mode=recency_mode,
            recency_half_life_days=recency_half_life_days,
            target_trailing_temp=target_trailing_temp,
            trailing_bandwidth_c=trailing_bandwidth_c,
            target_solar_wm2=target_solar_wm2,
            solar_bandwidth_wm2=solar_bandwidth_wm2,
        )
        if candidate is None:
            return None
        contributions.append((fraction, candidate))
        for index, probability in enumerate(candidate["probabilities"]):
            weights[index] += fraction * probability
        matched_samples += int(candidate["matched_samples"])
        effective_days += fraction * float(candidate["effective_days"])
    total = sum(weights)
    if total <= 0 or not contributions:
        return None
    probabilities = tuple(weight / total for weight in weights)
    mean_kw = sum(
        fraction * float(candidate["mean_kw"])
        for fraction, candidate in contributions
    )
    if len(contributions) == 1:
        return {
            **contributions[0][1],
            "probabilities": probabilities,
            "mean_kw": mean_kw,
            "matched_samples": matched_samples,
            "effective_days": effective_days,
        }
    cumulative = 0.0
    median_kw = contributions[-1][1]["median_kw"]
    for index, probability in enumerate(probabilities):
        cumulative += probability
        if cumulative >= 0.5:
            median_kw = (index + 0.5) * bin_width_w / 1000.0
            break
    return {
        "probabilities": probabilities,
        "mean_kw": mean_kw,
        "median_kw": median_kw,
        "effective_days": effective_days,
        "matched_samples": matched_samples,
        "total_weight": total,
    }


def histogram_crps_kw(
    probabilities: Sequence[float],
    samples_w: Sequence[float],
    bin_width_w: float,
) -> Optional[float]:
    """CRPS of a binned distribution against sample values, in kW.

    Bin probabilities are treated as point masses at bin centres.  The score
    uses the energy form ``E|X - y| - 0.5 E|X - X'|``, so within-bin sample
    positions still count rather than being rounded to the bin centre.
    """
    if not probabilities or not samples_w:
        return None
    if abs(sum(probabilities) - 1.0) > 1e-6:
        return None
    centers = [
        (index + 0.5) * bin_width_w
        for index in range(len(probabilities))
    ]
    # Half the expected distance between two independent draws from the
    # predicted distribution, accumulated in sorted bin order.
    cum_probability = 0.0
    cum_weighted_center = 0.0
    spread = 0.0
    for center, probability in zip(centers, probabilities):
        if probability <= 0:
            continue
        spread += probability * (
            center * cum_probability - cum_weighted_center
        )
        cum_probability += probability
        cum_weighted_center += probability * center
    total = 0.0
    for sample in samples_w:
        expected_distance = sum(
            probability * abs(center - sample)
            for center, probability in zip(centers, probabilities)
            if probability > 0
        )
        total += expected_distance - spread
    return total / len(samples_w) / 1000.0


def histogram_quantile_kw(
    probabilities: Sequence[float],
    quantile: float,
    bin_width_w: float,
) -> float:
    """Lower quantile of a binned distribution using bin centres, in kW."""
    if not probabilities:
        return 0.0
    if quantile <= 0:
        return 0.5 * bin_width_w / 1000.0
    if quantile >= 1:
        return (len(probabilities) - 0.5) * bin_width_w / 1000.0
    cumulative = 0.0
    for index, probability in enumerate(probabilities):
        cumulative += float(probability)
        if cumulative >= quantile:
            return (index + 0.5) * bin_width_w / 1000.0
    return (len(probabilities) - 0.5) * bin_width_w / 1000.0


def pinball_loss_kw(
    prediction_kw: float,
    samples_w: Sequence[float],
    quantile: float,
) -> Optional[float]:
    """Average pinball loss for a predicted quantile, in kW."""
    if not samples_w:
        return None
    total = 0.0
    for sample in samples_w:
        actual_kw = float(sample) / 1000.0
        difference = actual_kw - float(prediction_kw)
        if difference >= 0:
            total += quantile * difference
        else:
            total += (quantile - 1.0) * difference
    return total / len(samples_w)


def histogram_interval_bounds_w(
    probabilities: Sequence[float],
    low_quantile: float,
    high_quantile: float,
    bin_width_w: float,
) -> tuple[float, float]:
    """Outer bin edges enclosing the requested central predictive interval."""
    if not probabilities:
        return 0.0, 0.0
    low_index = len(probabilities) - 1
    high_index = len(probabilities) - 1
    cumulative = 0.0
    found_low = False
    found_high = False
    for index, probability in enumerate(probabilities):
        cumulative += float(probability)
        if not found_low and cumulative >= low_quantile:
            low_index = index
            found_low = True
        if not found_high and cumulative >= high_quantile:
            high_index = index
            found_high = True
            break
    return (
        low_index * bin_width_w,
        (high_index + 1) * bin_width_w,
    )


def histogram_active_probability(
    probabilities: Sequence[float],
    bin_width_w: float,
    threshold_w: float = ACTIVE_THRESHOLD_W,
) -> float:
    """Probability mass above the active-power threshold."""
    return sum(
        float(probability)
        for index, probability in enumerate(probabilities)
        if (index + 0.5) * bin_width_w >= threshold_w
    )


def classify_active_power(
    power_w: float, threshold_w: float = ACTIVE_THRESHOLD_W
) -> bool:
    return float(power_w) >= threshold_w


def _slot_groups(
    observations: Sequence[Observation],
) -> dict[tuple[date, int], list[Observation]]:
    groups: dict[tuple[date, int], list[Observation]] = defaultdict(list)
    for item in observations:
        groups[(item.day, item.slot)].append(item)
    return groups


def _current_predictions(
    observations: Sequence[Observation],
    test_days: Sequence[date],
    zone: ZoneInfo,
    *,
    history_days: int,
    temperature_bin_c: float,
    min_samples: int,
) -> dict[tuple[date, int], float]:
    """Walk-forward P50 predictions from the current HeatPumpModel."""
    by_day_slot: dict[tuple[date, int], list[Observation]] = defaultdict(
        list
    )
    for item in observations:
        by_day_slot[(item.day, item.slot)].append(item)
    slot_samples: dict[date, list[HeatPumpSample]] = defaultdict(list)
    for (day, slot), items in by_day_slot.items():
        power = sum(item.power_w for item in items) / len(items)
        temp = sum(item.temperature_c for item in items) / len(items)
        when = datetime.combine(day, time.min, tzinfo=zone) + timedelta(
            minutes=30 * slot
        )
        slot_samples[day].append(
            HeatPumpSample(
                when=when,
                temperature_c=temp,
                power_w=power,
            )
        )
    all_days = sorted(slot_samples)
    predictions: dict[tuple[date, int], float] = {}
    for target_day in test_days:
        train: list[HeatPumpSample] = []
        earliest = target_day - timedelta(days=history_days)
        for day in all_days:
            if day < target_day and day >= earliest:
                train.extend(slot_samples[day])
        if not train:
            continue
        model = fit_heatpump_model(
            train,
            timezone=zone.key,
            temperature_bin_c=temperature_bin_c,
            min_samples=min_samples,
        )
        for slot in range(48):
            items = by_day_slot.get((target_day, slot))
            if not items:
                continue
            temp = sum(item.temperature_c for item in items) / len(items)
            when = datetime.combine(
                target_day, time.min, tzinfo=zone
            ) + timedelta(minutes=30 * slot)
            predictions[(target_day, slot)] = (
                model.predict(when, temp, quantile="p50") / 1000.0
            )
    return predictions


class _Accumulator:
    def __init__(self):
        self.n = 0
        self.candidate_mean_abs = 0.0
        self.candidate_mean_bias = 0.0
        self.candidate_median_abs = 0.0
        self.crps_sum = 0.0
        self.pinball_sums = {q: 0.0 for q in PINBALL_QUANTILES}
        self.coverage_sum = 0.0
        self.below_interval_sum = 0.0
        self.above_interval_sum = 0.0
        self.active_probability_abs = 0.0
        self.active_probability_bias = 0.0
        self.current_abs = 0.0
        self.current_bias = 0.0
        self.effective_days = 0.0

    def add(
        self,
        *,
        actual_power_w: Sequence[float],
        candidate: dict,
        current_p50: Optional[float],
        crps: Optional[float],
        bin_width_w: float,
    ) -> None:
        if not actual_power_w:
            return
        self.n += 1
        actual_mean = (
            sum(float(value) for value in actual_power_w)
            / len(actual_power_w)
            / 1000.0
        )
        mean_kw = float(candidate["mean_kw"])
        self.candidate_mean_abs += abs(mean_kw - actual_mean)
        self.candidate_mean_bias += mean_kw - actual_mean
        self.candidate_median_abs += abs(
            float(candidate["median_kw"]) - actual_mean
        )
        probabilities = candidate["probabilities"]
        if crps is not None:
            self.crps_sum += float(crps)
        for quantile in PINBALL_QUANTILES:
            predicted = histogram_quantile_kw(
                probabilities, quantile, bin_width_w
            )
            loss = pinball_loss_kw(
                predicted, actual_power_w, quantile
            )
            if loss is not None:
                self.pinball_sums[quantile] += loss
        low_w, high_w = histogram_interval_bounds_w(
            probabilities,
            INTERVAL_QUANTILES[0],
            INTERVAL_QUANTILES[1],
            bin_width_w,
        )
        below = sum(
            1.0 for value in actual_power_w if float(value) < low_w
        )
        above = sum(
            1.0 for value in actual_power_w if float(value) > high_w
        )
        self.below_interval_sum += below / len(actual_power_w)
        self.above_interval_sum += above / len(actual_power_w)
        self.coverage_sum += sum(
            1.0
            for value in actual_power_w
            if low_w <= float(value) <= high_w
        ) / len(actual_power_w)
        predicted_active = histogram_active_probability(
            probabilities, bin_width_w
        )
        actual_active = sum(
            1.0
            for value in actual_power_w
            if classify_active_power(value)
        ) / len(actual_power_w)
        self.active_probability_abs += abs(
            predicted_active - actual_active
        )
        self.active_probability_bias += predicted_active - actual_active
        self.effective_days += float(candidate["effective_days"])
        if current_p50 is not None:
            self.current_abs += abs(current_p50 - actual_mean)
            self.current_bias += current_p50 - actual_mean

    def row(self) -> dict:
        if not self.n:
            return {
                "slots": 0,
                "candidate_mean_mae_kw": None,
                "candidate_mean_bias_kw": None,
                "candidate_median_mae_kw": None,
                "crps_kw": None,
                "pinball_10_kw": None,
                "pinball_50_kw": None,
                "pinball_90_kw": None,
                "interval_80_coverage": None,
                "below_interval_80_rate": None,
                "above_interval_80_rate": None,
                "active_probability_mae": None,
                "active_probability_bias": None,
                "current_p50_mae_kw": None,
                "current_p50_bias_kw": None,
                "mean_effective_days": None,
            }
        return {
            "slots": self.n,
            "candidate_mean_mae_kw": self.candidate_mean_abs / self.n,
            "candidate_mean_bias_kw": self.candidate_mean_bias / self.n,
            "candidate_median_mae_kw": self.candidate_median_abs / self.n,
            "crps_kw": self.crps_sum / self.n,
            "pinball_10_kw": self.pinball_sums[0.1] / self.n,
            "pinball_50_kw": self.pinball_sums[0.5] / self.n,
            "pinball_90_kw": self.pinball_sums[0.9] / self.n,
            "interval_80_coverage": self.coverage_sum / self.n,
            "below_interval_80_rate": self.below_interval_sum / self.n,
            "above_interval_80_rate": self.above_interval_sum / self.n,
            "active_probability_mae": (
                self.active_probability_abs / self.n
            ),
            "active_probability_bias": (
                self.active_probability_bias / self.n
            ),
            "current_p50_mae_kw": self.current_abs / self.n,
            "current_p50_bias_kw": self.current_bias / self.n,
            "mean_effective_days": self.effective_days / self.n,
        }


def _schedule_summary(observations: Sequence[Observation]) -> dict:
    counts = defaultdict(int)
    days = defaultdict(set)
    by_weekday = defaultdict(list)
    by_hour = defaultdict(list)
    for item in observations:
        counts[item.regime] += 1
        days[item.regime].add(item.day)
        by_weekday[(item.regime, item.weekday)].append(item.power_w)
        by_hour[(item.regime, item.when.hour)].append(item.power_w)
    weekday_rows = []
    for (regime, weekday), values in sorted(by_weekday.items()):
        weekday_rows.append(
            {
                "regime": regime,
                "weekday": weekday,
                "weekday_name": (
                    "Mon Tue Wed Thu Fri Sat Sun".split()[weekday]
                ),
                "samples": len(values),
                "mean_power_kw": sum(values) / len(values) / 1000.0,
            }
        )
    hour_rows = []
    for (regime, hour), values in sorted(by_hour.items()):
        hour_rows.append(
            {
                "regime": regime,
                "hour": hour,
                "samples": len(values),
                "mean_power_kw": sum(values) / len(values) / 1000.0,
            }
        )
    return {
        "counts": {
            regime: {
                "samples": count,
                "days": len(days[regime]),
            }
            for regime, count in sorted(counts.items())
        },
        "by_weekday": weekday_rows,
        "by_hour": hour_rows,
    }


def _regime_fractions(items: Sequence[Observation]) -> dict[str, float]:
    counts: dict[str, int] = defaultdict(int)
    for item in items:
        counts[item.regime] += 1
    total = len(items)
    if total <= 0:
        return {}
    return {
        regime: count / float(total)
        for regime, count in sorted(counts.items())
    }


def _slot_category(items: Sequence[Observation]) -> str:
    """Classify a target slot for reporting from its sample composition."""
    regimes = {item.regime for item in items}
    if "legionella" in regimes:
        return "legionella"
    if "dhw" in regimes:
        return "dhw"
    return "space"


def _parse_list(text: str, cast):
    values = []
    for part in str(text).split(","):
        part = part.strip()
        if part:
            values.append(cast(part))
    if not values:
        raise ValueError("Expected at least one comma-separated value")
    return values


def _evaluate_mode(
    mode: str,
    observations: Sequence[Observation],
    *,
    zone: ZoneInfo,
    test_start: date,
    test_end: date,
    windows: Sequence[int],
    bandwidths: Sequence[float],
    bin_width_w: float,
    weekday_other_weight: float,
    recency_mode: str,
    recency_half_life_days: float,
    trailing_bandwidth_c: Optional[float],
    solar_bandwidth_wm2: Optional[float],
    temperature_bin_c: float,
    min_samples: int,
    current_history_days: int,
) -> tuple[list[dict], dict]:
    groups = _slot_groups(observations)
    test_groups = {
        key: items
        for key, items in groups.items()
        if test_start <= key[0] <= test_end
    }
    test_days = sorted({key[0] for key in test_groups})
    if not test_days:
        raise ValueError("No test observations in the selected period")
    max_power = max(item.power_w for item in observations)
    bin_count = max(
        1, int(math.floor(max_power / bin_width_w)) + 1
    )
    current = _current_predictions(
        observations,
        test_days,
        zone,
        history_days=current_history_days,
        temperature_bin_c=temperature_bin_c,
        min_samples=min_samples,
    )
    by_regime_samples: dict[int, list[Observation]] = defaultdict(list)
    for item in observations:
        by_regime_samples[item.slot].append(item)
    groups_by_category: dict[
        str, list[tuple[tuple[date, int], list[Observation]]]
    ] = defaultdict(list)
    for key, items in test_groups.items():
        groups_by_category[_slot_category(items)].append((key, items))

    rows: list[dict] = []
    for regime in ("space", "dhw", "legionella"):
        regime_groups = groups_by_category.get(regime, [])
        if not regime_groups:
            continue
        if regime == "space":
            for window_days in windows:
                baseline_acc = _Accumulator()
                for (day, slot), items in regime_groups:
                    target_temp = sum(
                        item.temperature_c for item in items
                    ) / len(items)
                    baseline_candidate = weighted_histogram(
                        by_regime_samples[slot],
                        target_day=day,
                        target_temp=target_temp,
                        regime=regime,
                        window_days=window_days,
                        bin_width_w=bin_width_w,
                        bin_count=bin_count,
                        bandwidth_c=None,
                        recency_mode=recency_mode,
                        recency_half_life_days=recency_half_life_days,
                    )
                    if baseline_candidate is None:
                        continue
                    actual = [item.power_w for item in items]
                    crps = histogram_crps_kw(
                        baseline_candidate["probabilities"],
                        actual,
                        bin_width_w,
                    )
                    baseline_acc.add(
                        actual_power_w=actual,
                        candidate=baseline_candidate,
                        current_p50=current.get((day, slot)),
                        crps=crps,
                        bin_width_w=bin_width_w,
                    )
                baseline_row = baseline_acc.row()
                for bandwidth in bandwidths:
                    acc = _Accumulator()
                    for (day, slot), items in regime_groups:
                        target_temp = sum(
                            item.temperature_c for item in items
                        ) / len(items)
                        trailing_values = [
                            item.trailing_temperature_c
                            for item in items
                            if item.trailing_temperature_c is not None
                        ]
                        target_trailing = (
                            sum(trailing_values) / len(trailing_values)
                            if trailing_values
                            else None
                        )
                        solar_samples = [
                            item.solar_irradiance_wm2
                            for item in items
                            if item.solar_irradiance_wm2 is not None
                        ]
                        target_solar = (
                            sum(solar_samples) / len(solar_samples)
                            if solar_samples
                            else None
                        )
                        candidate = weighted_histogram(
                            by_regime_samples[slot],
                            target_day=day,
                            target_temp=target_temp,
                            regime=regime,
                            window_days=window_days,
                            bin_width_w=bin_width_w,
                            bin_count=bin_count,
                            bandwidth_c=bandwidth,
                            recency_mode=recency_mode,
                            recency_half_life_days=recency_half_life_days,
                            target_trailing_temp=target_trailing,
                            trailing_bandwidth_c=trailing_bandwidth_c,
                            target_solar_wm2=target_solar,
                            solar_bandwidth_wm2=solar_bandwidth_wm2,
                        )
                        if candidate is None:
                            continue
                        actual = [item.power_w for item in items]
                        crps = histogram_crps_kw(
                            candidate["probabilities"],
                            actual,
                            bin_width_w,
                        )
                        acc.add(
                            actual_power_w=actual,
                            candidate=candidate,
                            current_p50=current.get((day, slot)),
                            crps=crps,
                            bin_width_w=bin_width_w,
                        )
                    row = {
                        "weather": mode,
                        "regime": regime,
                        "window_days": window_days,
                        "bandwidth_c": bandwidth,
                        "weekday_mode": "uniform",
                        "weekday_other_weight": None,
                        "recency_mode": recency_mode,
                        "recency_half_life_days": (
                            recency_half_life_days
                            if recency_mode == "exp"
                            else None
                        ),
                        "trailing_bandwidth_c": trailing_bandwidth_c,
                        "solar_bandwidth_wm2": solar_bandwidth_wm2,
                        "test_start": test_start.isoformat(),
                        "test_end": test_end.isoformat(),
                        **acc.row(),
                    }
                    for key, value in baseline_row.items():
                        if key in (
                            "slots",
                            "current_p50_mae_kw",
                            "current_p50_bias_kw",
                        ):
                            continue
                        row[f"baseline_{key}"] = value
                    if acc.n:
                        rows.append(row)
        else:
            for window_days in windows:
                for weekday_mode in ("uniform", "weekly"):
                    for bandwidth in bandwidths:
                        acc = _Accumulator()
                        for (day, slot), items in regime_groups:
                            target_temp = sum(
                                item.temperature_c for item in items
                            ) / len(items)
                            trailing_values = [
                                item.trailing_temperature_c
                                for item in items
                                if item.trailing_temperature_c is not None
                            ]
                            target_trailing = (
                                sum(trailing_values) / len(trailing_values)
                                if trailing_values
                                else None
                            )
                            solar_samples = [
                                item.solar_irradiance_wm2
                                for item in items
                                if item.solar_irradiance_wm2 is not None
                            ]
                            target_solar = (
                                sum(solar_samples) / len(solar_samples)
                                if solar_samples
                                else None
                            )
                            candidate = mixed_weighted_histogram(
                                by_regime_samples[slot],
                                target_day=day,
                                target_temp=target_temp,
                                regime_fractions=_regime_fractions(items),
                                window_days=window_days,
                                bin_width_w=bin_width_w,
                                bin_count=bin_count,
                                bandwidth_c=bandwidth,
                                weekday_mode=weekday_mode,
                                weekday_other_weight=weekday_other_weight,
                                recency_mode=recency_mode,
                                recency_half_life_days=recency_half_life_days,
                                target_trailing_temp=target_trailing,
                                trailing_bandwidth_c=trailing_bandwidth_c,
                                target_solar_wm2=target_solar,
                                solar_bandwidth_wm2=solar_bandwidth_wm2,
                            )
                            if candidate is None:
                                continue
                            actual = [item.power_w for item in items]
                            crps = histogram_crps_kw(
                                candidate["probabilities"],
                                actual,
                                bin_width_w,
                            )
                            acc.add(
                                actual_power_w=actual,
                                candidate=candidate,
                                current_p50=current.get((day, slot)),
                                crps=crps,
                                bin_width_w=bin_width_w,
                            )
                        row = {
                            "weather": mode,
                            "regime": regime,
                            "window_days": window_days,
                            "bandwidth_c": bandwidth,
                            "weekday_mode": weekday_mode,
                            "weekday_other_weight": (
                                weekday_other_weight
                                if weekday_mode == "weekly"
                                else None
                            ),
                            "recency_mode": recency_mode,
                            "recency_half_life_days": (
                                recency_half_life_days
                                if recency_mode == "exp"
                                else None
                            ),
                            "trailing_bandwidth_c": trailing_bandwidth_c,
                            "solar_bandwidth_wm2": solar_bandwidth_wm2,
                            "test_start": test_start.isoformat(),
                            "test_end": test_end.isoformat(),
                            **acc.row(),
                        }
                        if acc.n:
                            rows.append(row)
    return rows, {
        "test_days": [day.isoformat() for day in test_days],
        "test_slots": len(test_groups),
    }


def _trailing_mean(
    items: Sequence[Observation], attribute: str
) -> Optional[float]:
    values = [
        getattr(item, attribute)
        for item in items
        if getattr(item, attribute) is not None
    ]
    if not values:
        return None
    return sum(values) / len(values)


def _blend_histogram_candidates(
    weighted_candidates: Sequence[tuple[float, dict]],
    *,
    bin_width_w: float,
) -> Optional[dict]:
    """Mix full histograms from several candidate models by weight."""
    total_weight = sum(float(weight) for weight, _ in weighted_candidates)
    if total_weight <= 0:
        return None
    probabilities_by_bin: Optional[list[float]] = None
    mean_kw = 0.0
    effective_days = 0.0
    matched_samples = 0.0
    for weight, candidate in weighted_candidates:
        fraction = float(weight) / total_weight
        probabilities = candidate["probabilities"]
        if probabilities_by_bin is None:
            probabilities_by_bin = [0.0] * len(probabilities)
        for index, probability in enumerate(probabilities):
            if index < len(probabilities_by_bin):
                probabilities_by_bin[index] += fraction * float(probability)
        mean_kw += fraction * float(candidate["mean_kw"])
        effective_days += fraction * float(candidate["effective_days"])
        matched_samples += fraction * float(candidate["matched_samples"])
    if not probabilities_by_bin:
        return None
    probabilities_tuple = tuple(probabilities_by_bin)
    median_kw = 0.0
    cumulative = 0.0
    for index, probability in enumerate(probabilities_tuple):
        cumulative += probability
        if cumulative >= 0.5:
            median_kw = (index + 0.5) * bin_width_w / 1000.0
            break
    return {
        "probabilities": probabilities_tuple,
        "mean_kw": mean_kw,
        "median_kw": median_kw,
        "effective_days": effective_days,
        "matched_samples": int(round(matched_samples)),
        "total_weight": sum(probabilities_tuple),
    }


def _candidate_from_probabilities(
    probabilities: Sequence[float],
    base: Mapping,
    *,
    bin_width_w: float,
) -> dict:
    normalized = list(float(value) for value in probabilities)
    total = sum(normalized)
    if total <= 0:
        return dict(base)
    normalized = [value / total for value in normalized]
    mean_kw = sum(
        (index + 0.5) * bin_width_w / 1000.0 * probability
        for index, probability in enumerate(normalized)
    )
    cumulative = 0.0
    median_kw = 0.0
    for index, probability in enumerate(normalized):
        cumulative += probability
        if cumulative >= 0.5:
            median_kw = (index + 0.5) * bin_width_w / 1000.0
            break
    return {
        **base,
        "probabilities": tuple(normalized),
        "mean_kw": mean_kw,
        "median_kw": median_kw,
    }


def _calibrate_active_probability(
    candidate: Mapping,
    delta: float,
    *,
    bin_width_w: float,
) -> dict:
    """Shift active-bin probability mass by *delta* while keeping shape."""
    probabilities = candidate["probabilities"]
    current_active = histogram_active_probability(
        probabilities, bin_width_w
    )
    if current_active <= 1e-9 or current_active >= 1.0 - 1e-9:
        return dict(candidate)
    target_active = min(1.0, max(0.0, current_active + delta))
    if abs(target_active - current_active) <= 1e-12:
        return dict(candidate)
    active_scale = target_active / current_active
    inactive_scale = (1.0 - target_active) / (1.0 - current_active)
    adjusted = []
    for index, probability in enumerate(probabilities):
        center = (index + 0.5) * bin_width_w
        scale = (
            active_scale
            if center >= ACTIVE_THRESHOLD_W
            else inactive_scale
        )
        adjusted.append(float(probability) * scale)
    return _candidate_from_probabilities(
        adjusted, candidate, bin_width_w=bin_width_w
    )


def _evaluate_adaptive_windows(
    mode: str,
    observations: Sequence[Observation],
    *,
    zone: ZoneInfo,
    test_start: date,
    test_end: date,
    window_days_list: Sequence[int],
    selection_days: int,
    min_hold_days: int,
    switch_margin: float,
    weighting: str,
    blend_temperature: float,
    calibration_scope: str,
    calibration_days: int,
    bandwidth: float,
    bin_width_w: float,
    recency_mode: str,
    recency_half_life_days: float,
    trailing_bandwidth_c: Optional[float],
    solar_bandwidth_wm2: Optional[float],
    temperature_bin_c: float,
    min_samples: int,
    current_history_days: int,
) -> tuple[list[dict], list[dict]]:
    """Walk-forward window selection using only prior validation days.

    For each test day, score each candidate history window on the previous
    ``selection_days`` of space-heating slots using that day's own causal
    forecast, then use the best-scoring window for the test day.
    """
    groups = _slot_groups(observations)
    by_slot: dict[int, list[Observation]] = defaultdict(list)
    for item in observations:
        by_slot[item.slot].append(item)
    validation_start = test_start - timedelta(
        days=max(selection_days, calibration_days)
    )
    day_slots: dict[
        date, list[tuple[int, list[Observation]]]
    ] = defaultdict(list)
    for (day, slot), items in groups.items():
        if day < validation_start or day > test_end:
            continue
        if _slot_category(items) != "space":
            continue
        day_slots[day].append((slot, items))
    all_days = sorted(day_slots)
    test_days = [day for day in all_days if test_start <= day <= test_end]
    if not test_days:
        raise ValueError("No adaptive test slots in the selected period")
    max_power = max(item.power_w for item in observations)
    bin_count = max(1, int(math.floor(max_power / bin_width_w)) + 1)
    current = _current_predictions(
        observations,
        test_days,
        zone,
        history_days=current_history_days,
        temperature_bin_c=temperature_bin_c,
        min_samples=min_samples,
    )
    target_features: dict[
        tuple[date, int], tuple[Optional[float], Optional[float], Optional[float]]
    ] = {}
    for day in all_days:
        for slot, items in day_slots[day]:
            target_features[(day, slot)] = (
                sum(item.temperature_c for item in items) / len(items),
                _trailing_mean(items, "trailing_temperature_c"),
                _trailing_mean(items, "solar_irradiance_wm2"),
            )
    daily_crps: dict[int, dict[date, float]] = {}
    active_history: dict[
        int, dict[tuple[date, int], tuple[float, float]]
    ] = {}
    test_predictions: dict[int, dict[tuple[date, int], tuple[dict, list[float]]]] = {}
    for window_days in window_days_list:
        scores: dict[date, float] = {}
        predictions: dict[tuple[date, int], tuple[dict, list[float]]] = {}
        active_for_window: dict[
            tuple[date, int], tuple[float, float]
        ] = {}
        for day in all_days:
            total = 0.0
            count = 0
            for slot, items in day_slots[day]:
                target_temp, target_trailing, target_solar = (
                    target_features[(day, slot)]
                )
                candidate = weighted_histogram(
                    by_slot[slot],
                    target_day=day,
                    target_temp=target_temp,
                    regime="space",
                    window_days=window_days,
                    bin_width_w=bin_width_w,
                    bin_count=bin_count,
                    bandwidth_c=bandwidth,
                    recency_mode=recency_mode,
                    recency_half_life_days=recency_half_life_days,
                    target_trailing_temp=target_trailing,
                    trailing_bandwidth_c=trailing_bandwidth_c,
                    target_solar_wm2=target_solar,
                    solar_bandwidth_wm2=solar_bandwidth_wm2,
                )
                if candidate is None:
                    continue
                actual = [item.power_w for item in items]
                crps = histogram_crps_kw(
                    candidate["probabilities"], actual, bin_width_w
                )
                if crps is not None:
                    total += float(crps)
                    count += 1
                predicted_active = histogram_active_probability(
                    candidate["probabilities"], bin_width_w
                )
                actual_active = sum(
                    1.0
                    for value in actual
                    if classify_active_power(value)
                ) / len(actual)
                active_for_window[(day, slot)] = (
                    predicted_active,
                    actual_active,
                )
                if day >= test_start:
                    predictions[(day, slot)] = (candidate, actual)
            if count:
                scores[day] = total / count
        daily_crps[window_days] = scores
        active_history[window_days] = active_for_window
        test_predictions[window_days] = predictions

    choices: list[dict] = []
    adaptive_acc = _Accumulator()
    fixed_accs = {window: _Accumulator() for window in window_days_list}
    previous_selected: Optional[int] = None
    days_on_current = 0
    for day in test_days:
        validation_days = [
            candidate_day
            for candidate_day in all_days
            if day - timedelta(days=selection_days)
            <= candidate_day
            < day
        ]
        calibration_validation_days = [
            candidate_day
            for candidate_day in all_days
            if day - timedelta(days=calibration_days)
            <= candidate_day
            < day
        ]
        window_scores: dict[int, float] = {}
        for window_days in window_days_list:
            values = [
                daily_crps[window_days][candidate_day]
                for candidate_day in validation_days
                if candidate_day in daily_crps[window_days]
            ]
            if values:
                window_scores[window_days] = sum(values) / len(values)
        if window_scores:
            best_window = min(
                window_scores,
                key=lambda window: (window_scores[window], window),
            )
        else:
            best_window = None
        calibration_global: dict[int, float] = {}
        calibration_by_slot: dict[
            int, dict[int, float]
        ] = {}
        if calibration_scope != "none":
            for window_days in window_days_list:
                total_p = 0.0
                total_a = 0.0
                total_count = 0
                slot_p: dict[int, float] = defaultdict(float)
                slot_a: dict[int, float] = defaultdict(float)
                slot_count: dict[int, int] = defaultdict(int)
                for validation_day in calibration_validation_days:
                    for slot, _slot_items in day_slots.get(
                        validation_day, []
                    ):
                        entry = active_history[window_days].get(
                            (validation_day, slot)
                        )
                        if entry is None:
                            continue
                        predicted_active, actual_active = entry
                        total_p += predicted_active
                        total_a += actual_active
                        total_count += 1
                        slot_p[slot] += predicted_active
                        slot_a[slot] += actual_active
                        slot_count[slot] += 1
                if total_count > 0:
                    calibration_global[window_days] = (
                        total_a - total_p
                    ) / total_count
                slot_deltas: dict[int, float] = {}
                for slot, count in slot_count.items():
                    if count >= CALIBRATION_MIN_SLOT_SAMPLES:
                        slot_deltas[slot] = (
                            slot_a[slot] - slot_p[slot]
                        ) / count
                calibration_by_slot[window_days] = slot_deltas
        if weighting == "soft" and window_scores:
            best_score = min(window_scores.values())
            raw_weights = {
                window: math.exp(
                    -(score - best_score) / blend_temperature
                )
                for window, score in window_scores.items()
            }
            raw_total = sum(raw_weights.values())
            window_weights = {
                int(window): weight / raw_total
                for window, weight in raw_weights.items()
            }
            selected = None
            selected_label = "blend"
        else:
            if previous_selected is None:
                selected = (
                    best_window
                    if best_window is not None
                    else window_days_list[-1]
                )
            else:
                selected = previous_selected
                if best_window is not None:
                    current_score = window_scores.get(previous_selected)
                    best_score = window_scores[best_window]
                    can_switch = days_on_current >= min_hold_days
                    much_better = (
                        current_score is None
                        or best_score
                        < current_score * (1.0 - switch_margin)
                    )
                    if can_switch and much_better:
                        selected = best_window
            if previous_selected is None or selected == previous_selected:
                days_on_current += 1
            else:
                days_on_current = 1
            previous_selected = selected
            window_weights = {int(selected): 1.0}
            selected_label = str(selected)
        choice = {
            "weather": mode,
            "date": day.isoformat(),
            "selected_window_days": selected_label,
            "selection_days": selection_days,
            "min_hold_days": min_hold_days,
            "switch_margin": switch_margin,
            "weighting": weighting,
            "blend_temperature": (
                blend_temperature if weighting == "soft" else None
            ),
            "calibration_scope": calibration_scope,
            "calibration_days": (
                calibration_days if calibration_scope != "none" else None
            ),
        }
        for window_days in window_days_list:
            choice[f"score_{window_days}d"] = window_scores.get(window_days)
            if weighting == "soft":
                choice[f"weight_{window_days}d"] = window_weights.get(
                    window_days, 0.0
                )
        choices.append(choice)
        for slot, _items in day_slots[day]:
            weighted_candidates: list[tuple[float, dict]] = []
            actual: Optional[list[float]] = None
            for window_days, weight in window_weights.items():
                prediction = test_predictions[window_days].get((day, slot))
                if prediction is None:
                    continue
                candidate, slot_actual = prediction
                if calibration_scope != "none":
                    delta = (
                        calibration_by_slot[window_days].get(slot)
                        if calibration_scope == "slot"
                        else None
                    )
                    if delta is None:
                        delta = calibration_global.get(window_days, 0.0)
                    candidate = _calibrate_active_probability(
                        candidate, delta, bin_width_w=bin_width_w
                    )
                weighted_candidates.append((weight, candidate))
                if actual is None:
                    actual = slot_actual
            if not weighted_candidates or actual is None:
                continue
            if len(weighted_candidates) == 1:
                candidate = weighted_candidates[0][1]
            else:
                combined = _blend_histogram_candidates(
                    weighted_candidates, bin_width_w=bin_width_w
                )
                if combined is None:
                    continue
                candidate = combined
            crps = histogram_crps_kw(
                candidate["probabilities"], actual, bin_width_w
            )
            adaptive_acc.add(
                actual_power_w=actual,
                candidate=candidate,
                current_p50=current.get((day, slot)),
                crps=crps,
                bin_width_w=bin_width_w,
            )
            for window_days in window_days_list:
                fixed_pred = test_predictions[window_days].get((day, slot))
                if fixed_pred is None:
                    continue
                candidate, actual = fixed_pred
                crps = histogram_crps_kw(
                    candidate["probabilities"], actual, bin_width_w
                )
                fixed_accs[window_days].add(
                    actual_power_w=actual,
                    candidate=candidate,
                    current_p50=current.get((day, slot)),
                    crps=crps,
                    bin_width_w=bin_width_w,
                )

    common = {
        "weather": mode,
        "regime": "space",
        "bandwidth_c": bandwidth,
        "weekday_mode": "uniform",
        "weekday_other_weight": None,
        "recency_mode": recency_mode,
        "recency_half_life_days": (
            recency_half_life_days if recency_mode == "exp" else None
        ),
        "trailing_bandwidth_c": trailing_bandwidth_c,
        "solar_bandwidth_wm2": solar_bandwidth_wm2,
        "test_start": test_start.isoformat(),
        "test_end": test_end.isoformat(),
        "selection_days": selection_days,
        "min_hold_days": min_hold_days,
        "switch_margin": switch_margin,
        "weighting": weighting,
        "blend_temperature": (
            blend_temperature if weighting == "soft" else None
        ),
        "calibration_scope": calibration_scope,
        "calibration_days": (
            calibration_days if calibration_scope != "none" else None
        ),
    }
    rows: list[dict] = []
    adaptive_row = {
        **common,
        "strategy": "adaptive",
        "window_days": "adaptive",
        **adaptive_acc.row(),
    }
    rows.append(adaptive_row)
    for window_days in window_days_list:
        rows.append(
            {
                **common,
                "strategy": "fixed",
                "window_days": window_days,
                **fixed_accs[window_days].row(),
            }
        )
    return rows, choices


def _write_csv(path: Path, rows: Sequence[dict]) -> None:
    if not rows:
        return
    fields = list(rows[0].keys())
    for row in rows[1:]:
        for key in row:
            if key not in fields:
                fields.append(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline research harness for temperature-filtered heat-pump "
            "power histograms and scheduled DHW/legionella windows."
        )
    )
    parser.add_argument(
        "--influx",
        default="data/analysis/influx_analysis.csv.gz",
        help="Tidy Influx export containing the heatpump series",
    )
    parser.add_argument(
        "--weather",
        default="data/analysis/weather_history.csv.gz",
        help="Observed/reanalysis weather CSV",
    )
    parser.add_argument(
        "--forecast-weather",
        default=None,
        help=(
            "Optional historical forecast weather CSV; evaluates a second "
            "weather-input mode"
        ),
    )
    parser.add_argument(
        "--timezone", default="Europe/London"
    )
    parser.add_argument(
        "--sample-minutes",
        type=int,
        default=5,
        choices=(1, 5, 10, 15, 30),
        help="Influx aggregation interval (default 5 minutes)",
    )
    parser.add_argument(
        "--dhw-window",
        action="append",
        default=[],
        help=(
            "Recurring daily DHW window HH:MM-HH:MM; repeatable. "
            "Example: --dhw-window 23:30-00:30"
        ),
    )
    parser.add_argument(
        "--legionella-window",
        action="append",
        default=[],
        help=(
            "Recurring weekly legionella window 'Mon HH:MM-HH:MM'; "
            "repeatable"
        ),
    )
    parser.add_argument(
        "--test-days", type=int, default=DEFAULT_TEST_DAYS
    )
    parser.add_argument(
        "--test-end",
        default=None,
        help=(
            "Last test local date YYYY-MM-DD; defaults to the latest "
            "available day"
        ),
    )
    parser.add_argument(
        "--window-days",
        default=DEFAULT_WINDOWS,
        help=f"Comma-separated training windows (default {DEFAULT_WINDOWS})",
    )
    parser.add_argument(
        "--bandwidths",
        default=DEFAULT_BANDWIDTHS,
        help=(
            "Comma-separated temperature kernel bandwidths in °C "
            f"(default {DEFAULT_BANDWIDTHS})"
        ),
    )
    parser.add_argument(
        "--bin-width-w",
        type=float,
        default=DEFAULT_BIN_WIDTH_W,
    )
    parser.add_argument(
        "--weekday-other-weight",
        type=float,
        default=0.25,
        help=(
            "Weight for non-matching weekdays in weekly DHW mode "
            "(default 0.25)"
        ),
    )
    parser.add_argument(
        "--recency-mode",
        choices=("linear", "uniform", "exp"),
        default="linear",
        help=(
            "Within-window recency weighting: linear (newest weight 1 down "
            "to 1/window), uniform, or exp (half-life; default: linear)"
        ),
    )
    parser.add_argument(
        "--recency-half-life-days",
        type=float,
        default=180.0,
        help="Half-life for --recency-mode exp (default: 180 days)",
    )
    parser.add_argument(
        "--trailing-hours",
        type=int,
        default=0,
        help=(
            "Add a kernel feature for the mean outdoor temperature over "
            "this many preceding hours (0 disables; try 6 or 24)"
        ),
    )
    parser.add_argument(
        "--trailing-bandwidth-c",
        type=float,
        default=2.0,
        help="Kernel bandwidth for the trailing-temperature feature",
    )
    parser.add_argument(
        "--solar-series",
        choices=(
            "none",
            "ghi_wm2",
            "tilted_irradiance_wm2",
            "dni_wm2",
            "dhi_wm2",
        ),
        default="none",
        help=(
            "Weather series used as a solar-gain kernel feature for space "
            "heating (default: none)"
        ),
    )
    parser.add_argument(
        "--solar-hours",
        type=int,
        default=1,
        help="Average the solar feature over this many hours incl. current",
    )
    parser.add_argument(
        "--solar-bandwidth-wm2",
        type=float,
        default=150.0,
        help="Kernel bandwidth for the solar-gain feature (W/m2)",
    )
    parser.add_argument(
        "--temperature-bin-c",
        type=float,
        default=2.0,
        help="Current HeatPumpModel temperature bin width",
    )
    parser.add_argument(
        "--current-min-samples",
        type=int,
        default=5,
    )
    parser.add_argument(
        "--current-history-days",
        type=int,
        default=DEFAULT_CURRENT_HISTORY_DAYS,
    )
    parser.add_argument(
        "--adaptive-window-days",
        default="",
        help=(
            "Comma-separated history windows for causal walk-forward "
            "selection (e.g. 28,90,180,365). Uses the first --bandwidths "
            "value and writes adaptive_metrics.csv and adaptive_choices.csv"
        ),
    )
    parser.add_argument(
        "--adaptive-selection-days",
        type=int,
        default=28,
        help=(
            "Prior days scored when selecting an adaptive window "
            "(default: 28)"
        ),
    )
    parser.add_argument(
        "--adaptive-min-hold-days",
        type=int,
        default=1,
        help=(
            "Minimum days before the adaptive selector may switch window "
            "(default: 1)"
        ),
    )
    parser.add_argument(
        "--adaptive-switch-margin",
        type=float,
        default=0.0,
        help=(
            "Relative CRPS improvement required before switching adaptive "
            "window, e.g. 0.02 for 2% (default: 0)"
        ),
    )
    parser.add_argument(
        "--adaptive-weighting",
        choices=("hard", "soft"),
        default="hard",
        help=(
            "Use one selected window or a softmax blend of window "
            "histograms weighted by validation CRPS (default: hard)"
        ),
    )
    parser.add_argument(
        "--adaptive-blend-temperature",
        type=float,
        default=0.005,
        help=(
            "Softmax temperature in CRPS kW for --adaptive-weighting soft "
            "(default: 0.005)"
        ),
    )
    parser.add_argument(
        "--adaptive-calibration-scope",
        choices=("none", "global", "slot"),
        default="none",
        help=(
            "Recalibrate active probability using validation active bias, "
            "globally or per slot (default: none)"
        ),
    )
    parser.add_argument(
        "--adaptive-calibration-days",
        type=int,
        default=0,
        help=(
            "Prior days used for active-probability calibration; 0 uses "
            "--adaptive-selection-days"
        ),
    )
    parser.add_argument(
        "--output-dir",
        default="data/analysis/heatpump_histogram_research",
    )
    parser.add_argument("--quiet", action="store_true")
    return parser


def run(args: argparse.Namespace) -> dict:
    try:
        zone = ZoneInfo(args.timezone)
    except ZoneInfoNotFoundError:
        raise ValueError(f"Unknown timezone {args.timezone!r}") from None
    dhw_windows = [parse_window(text) for text in args.dhw_window]
    legionella_windows = [
        parse_window(text) for text in args.legionella_window
    ]
    windows = _parse_list(args.window_days, int)
    bandwidths = _parse_list(args.bandwidths, float)
    adaptive_text = getattr(args, "adaptive_window_days", "") or ""
    adaptive_windows = (
        _parse_list(adaptive_text, int) if adaptive_text.strip() else []
    )
    adaptive_selection_days = int(
        getattr(args, "adaptive_selection_days", 28)
    )
    adaptive_min_hold_days = int(
        getattr(args, "adaptive_min_hold_days", 1)
    )
    adaptive_switch_margin = float(
        getattr(args, "adaptive_switch_margin", 0.0)
    )
    adaptive_weighting = str(
        getattr(args, "adaptive_weighting", "hard")
    )
    adaptive_blend_temperature = float(
        getattr(args, "adaptive_blend_temperature", 0.005)
    )
    adaptive_calibration_scope = str(
        getattr(args, "adaptive_calibration_scope", "none")
    )
    adaptive_calibration_days_raw = int(
        getattr(args, "adaptive_calibration_days", 0)
    )
    adaptive_calibration_days = (
        adaptive_calibration_days_raw
        if adaptive_calibration_days_raw > 0
        else adaptive_selection_days
    )
    if any(value <= 0 for value in windows):
        raise ValueError("window-days must be positive")
    if any(value <= 0 for value in adaptive_windows):
        raise ValueError("adaptive-window-days must be positive")
    if adaptive_windows and adaptive_selection_days <= 0:
        raise ValueError("adaptive-selection-days must be positive")
    if adaptive_min_hold_days <= 0:
        raise ValueError("adaptive-min-hold-days must be positive")
    if adaptive_switch_margin < 0:
        raise ValueError("adaptive-switch-margin must be non-negative")
    if adaptive_weighting not in ("hard", "soft"):
        raise ValueError(f"Unknown adaptive-weighting {adaptive_weighting!r}")
    if adaptive_blend_temperature <= 0:
        raise ValueError("adaptive-blend-temperature must be positive")
    if adaptive_calibration_scope not in ("none", "global", "slot"):
        raise ValueError(
            f"Unknown adaptive-calibration-scope "
            f"{adaptive_calibration_scope!r}"
        )
    if adaptive_calibration_days_raw < 0:
        raise ValueError("adaptive-calibration-days must be non-negative")
    if any(value <= 0 for value in bandwidths):
        raise ValueError("bandwidths must be positive")
    if args.bin_width_w <= 0:
        raise ValueError("bin-width-w must be positive")
    if args.recency_half_life_days <= 0:
        raise ValueError("recency-half-life-days must be positive")
    if args.trailing_hours < 0:
        raise ValueError("trailing-hours must be non-negative")
    if args.trailing_bandwidth_c <= 0:
        raise ValueError("trailing-bandwidth-c must be positive")
    if args.solar_hours < 1:
        raise ValueError("solar-hours must be positive")
    if args.solar_bandwidth_wm2 <= 0:
        raise ValueError("solar-bandwidth-wm2 must be positive")
    if not (0.0 <= args.weekday_other_weight <= 1.0):
        raise ValueError("weekday-other-weight must be between 0 and 1")

    modes = [("observed", args.weather)]
    if args.forecast_weather:
        modes.append(("forecast", args.forecast_weather))
    all_rows: list[dict] = []
    adaptive_rows: list[dict] = []
    adaptive_choices: list[dict] = []
    mode_meta: dict[str, dict] = {}
    schedule: dict = {}
    trailing_bandwidth_c = (
        args.trailing_bandwidth_c if args.trailing_hours > 0 else None
    )
    solar_bandwidth_wm2 = (
        args.solar_bandwidth_wm2 if args.solar_series != "none" else None
    )
    for mode, weather_path in modes:
        observations = load_observations(
            args.influx,
            weather_path,
            zone,
            dhw_windows=dhw_windows,
            legionella_windows=legionella_windows,
            sample_minutes=args.sample_minutes,
            trailing_hours=args.trailing_hours,
            solar_series=(
                None
                if args.solar_series == "none"
                else args.solar_series
            ),
            solar_hours=args.solar_hours,
        )
        if not observations:
            raise ValueError(
                f"No overlapping heat-pump/weather observations for {mode}"
            )
        latest_day = max(item.day for item in observations)
        if args.test_end:
            test_end = date.fromisoformat(args.test_end)
        else:
            test_end = latest_day
        test_start = test_end - timedelta(days=max(1, args.test_days) - 1)
        schedule = _schedule_summary(observations)
        rows, meta = _evaluate_mode(
            mode,
            observations,
            zone=zone,
            test_start=test_start,
            test_end=test_end,
            windows=windows,
            bandwidths=bandwidths,
            bin_width_w=args.bin_width_w,
            weekday_other_weight=args.weekday_other_weight,
            recency_mode=args.recency_mode,
            recency_half_life_days=args.recency_half_life_days,
            trailing_bandwidth_c=trailing_bandwidth_c,
            solar_bandwidth_wm2=solar_bandwidth_wm2,
            temperature_bin_c=args.temperature_bin_c,
            min_samples=args.current_min_samples,
            current_history_days=args.current_history_days,
        )
        all_rows.extend(rows)
        if adaptive_windows:
            adaptive_mode_rows, mode_choices = _evaluate_adaptive_windows(
                mode,
                observations,
                zone=zone,
                test_start=test_start,
                test_end=test_end,
                window_days_list=adaptive_windows,
                selection_days=adaptive_selection_days,
                min_hold_days=adaptive_min_hold_days,
                switch_margin=adaptive_switch_margin,
                weighting=adaptive_weighting,
                blend_temperature=adaptive_blend_temperature,
                calibration_scope=adaptive_calibration_scope,
                calibration_days=adaptive_calibration_days,
                bandwidth=bandwidths[0],
                bin_width_w=args.bin_width_w,
                recency_mode=args.recency_mode,
                recency_half_life_days=args.recency_half_life_days,
                trailing_bandwidth_c=trailing_bandwidth_c,
                solar_bandwidth_wm2=solar_bandwidth_wm2,
                temperature_bin_c=args.temperature_bin_c,
                min_samples=args.current_min_samples,
                current_history_days=args.current_history_days,
            )
            adaptive_rows.extend(adaptive_mode_rows)
            adaptive_choices.extend(mode_choices)
        mode_meta[mode] = {
            **meta,
            "weather_path": str(weather_path),
            "observation_days": (
                min(item.day for item in observations).isoformat(),
                latest_day.isoformat(),
            ),
            "observations": len(observations),
        }
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(output_dir / "metrics.csv", all_rows)
    _write_csv(
        output_dir / "schedule_by_weekday.csv",
        schedule.get("by_weekday", []),
    )
    _write_csv(
        output_dir / "schedule_by_hour.csv",
        schedule.get("by_hour", []),
    )
    if adaptive_rows:
        _write_csv(output_dir / "adaptive_metrics.csv", adaptive_rows)
        _write_csv(output_dir / "adaptive_choices.csv", adaptive_choices)
    summary = {
        "settings": {
            "test_days": args.test_days,
            "test_end": args.test_end,
            "window_days": windows,
            "bandwidths_c": bandwidths,
            "bin_width_w": args.bin_width_w,
            "active_threshold_w": ACTIVE_THRESHOLD_W,
            "weekday_other_weight": args.weekday_other_weight,
            "recency_mode": args.recency_mode,
            "recency_half_life_days": (
                args.recency_half_life_days
                if args.recency_mode == "exp"
                else None
            ),
            "trailing_hours": args.trailing_hours,
            "trailing_bandwidth_c": (
                args.trailing_bandwidth_c
                if args.trailing_hours > 0
                else None
            ),
            "solar_series": (
                args.solar_series
                if args.solar_series != "none"
                else None
            ),
            "solar_hours": (
                args.solar_hours if args.solar_series != "none" else None
            ),
            "solar_bandwidth_wm2": (
                args.solar_bandwidth_wm2
                if args.solar_series != "none"
                else None
            ),
            "adaptive_window_days": adaptive_windows or None,
            "adaptive_selection_days": (
                adaptive_selection_days if adaptive_windows else None
            ),
            "adaptive_min_hold_days": (
                adaptive_min_hold_days if adaptive_windows else None
            ),
            "adaptive_switch_margin": (
                adaptive_switch_margin if adaptive_windows else None
            ),
            "adaptive_weighting": (
                adaptive_weighting if adaptive_windows else None
            ),
            "adaptive_blend_temperature": (
                adaptive_blend_temperature
                if adaptive_windows and adaptive_weighting == "soft"
                else None
            ),
            "adaptive_calibration_scope": (
                adaptive_calibration_scope
                if adaptive_windows and adaptive_calibration_scope != "none"
                else None
            ),
            "adaptive_calibration_days": (
                adaptive_calibration_days
                if adaptive_windows and adaptive_calibration_scope != "none"
                else None
            ),
            "dhw_windows": [window.label for window in dhw_windows],
            "legionella_windows": [
                window.label for window in legionella_windows
            ],
        },
        "modes": mode_meta,
        "schedule": schedule.get("counts", {}),
        "metrics": all_rows,
        "adaptive_metrics": adaptive_rows,
        "adaptive_choices": adaptive_choices,
    }
    (output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if not args.quiet:
        print(
            f"Wrote {len(all_rows)} metric rows to {output_dir / 'metrics.csv'}"
        )
        for mode, meta in mode_meta.items():
            print(
                f"{mode}: {meta['test_slots']} test slots "
                f"{meta['test_days'][0]}..{meta['test_days'][-1]}"
            )
        space = [
            row
            for row in all_rows
            if row["regime"] == "space" and row["slots"]
        ]
        space.sort(key=lambda row: (row["crps_kw"], row["weather"]))
        for row in space[:8]:
            baseline_crps = row.get("baseline_crps_kw")
            baseline_text = (
                f" baseCRPS={baseline_crps:.3f}"
                if baseline_crps is not None
                else ""
            )
            print(
                f"space {row['weather']} win={row['window_days']} "
                f"h={row['bandwidth_c']} CRPS={row['crps_kw']:.3f}"
                f"{baseline_text} "
                f"pin50={row['pinball_50_kw']:.3f} "
                f"activeErr={row['active_probability_mae']:.3f} "
                f"currMAE={row['current_p50_mae_kw']:.3f} "
                f"effDays={row['mean_effective_days']:.1f}"
            )
        for row in adaptive_rows:
            print(
                f"adaptive {row['weather']} {row['strategy']} "
                f"win={row['window_days']} CRPS={row['crps_kw']:.3f} "
                f"pin50={row['pinball_50_kw']:.3f} "
                f"actErr={row['active_probability_mae']:.3f}"
            )
        print("schedule counts:", summary["schedule"])
        weekday_dhw = [
            row
            for row in schedule.get("by_weekday", [])
            if row["regime"] in ("dhw", "legionella")
        ]
        for row in weekday_dhw:
            print(
                f"  {row['regime']} {row['weekday_name']} "
                f"{row['mean_power_kw']:.3f} kW "
                f"({row['samples']} samples)"
            )
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        run(args)
    except (OSError, ValueError) as error:
        print(f"error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
