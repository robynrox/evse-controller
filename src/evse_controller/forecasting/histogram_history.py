"""History-source adapters for the heat-pump histogram forecast.

The forecast model should not depend on InfluxDB.  This module keeps the
source-specific parsing behind two simple loaders:

* :func:`load_influx_observations` reads the tidy 5-minute export used when
  InfluxDB logging is enabled;
* :func:`load_profile_observations` reads the local daily 25 W load-profile
  archive, which is the no-InfluxDB path and the eventual long-term site
  archive.

Both loaders join hourly weather temperatures and calculate the trailing
mean temperature used by the histogram model.  They return
:class:`HistogramObservation` values with an explicit schedule regime.
"""

from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
import gzip
import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from evse_controller.forecasting.heatpump_histogram import (
    DEFAULT_BIN_WIDTH_W,
    DEFAULT_TRAILING_HOURS,
    HeatPumpSchedule,
    HistogramObservation,
)


def _open_text(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("r", encoding="utf-8", errors="replace")


def load_weather_temperatures(
    weather_path: str | Path, zone: ZoneInfo
) -> dict[datetime, float]:
    """Read hourly ``temperature_c`` keyed by UTC hour."""
    temperatures: dict[datetime, float] = {}
    path = Path(weather_path)
    with _open_text(path) as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if str(row.get("series", "")).strip() != "temperature_c":
                continue
            try:
                value = float(row.get("value", ""))
                stamp = datetime.fromisoformat(str(row["timestamp"]))
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(value):
                continue
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=zone)
            hour = stamp.astimezone(timezone.utc).replace(
                minute=0, second=0, microsecond=0
            )
            temperatures[hour] = value
    return temperatures


def _utc_hour(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )


def _trailing_temperature(
    temperatures: Mapping[datetime, float],
    hour: datetime,
    hours: int,
    cache: dict[datetime, Optional[float]],
) -> Optional[float]:
    if hours <= 0:
        return None
    if hour in cache:
        return cache[hour]
    values = []
    for offset in range(hours):
        value = temperatures.get(hour - timedelta(hours=offset))
        if value is None:
            cache[hour] = None
            return None
        values.append(float(value))
    result = sum(values) / len(values)
    cache[hour] = result
    return result


def load_influx_observations(
    influx_path: str | Path,
    weather_path: str | Path,
    schedule: Optional[HeatPumpSchedule] = None,
    *,
    timezone_name: str = "Europe/London",
    trailing_hours: int = DEFAULT_TRAILING_HOURS,
    sample_minutes: int = 5,
    series: str = "heatpump",
) -> list[HistogramObservation]:
    """Build observations from the tidy Influx CSV.

    Rows are averaged into ``sample_minutes`` UTC bins, matching the
    research harness.  Weather temperature is looked up by UTC hour.
    """
    if sample_minutes <= 0:
        raise ValueError("sample_minutes must be positive")
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    temperatures = load_weather_temperatures(weather_path, zone)
    trailing_cache: dict[datetime, Optional[float]] = {}
    sums: dict[datetime, list[float]] = {}
    with _open_text(Path(influx_path)) as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if str(row.get("series", "")).strip() != series:
                continue
            try:
                when = datetime.fromisoformat(str(row["timestamp"]))
                power = float(row["value"])
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(power):
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            utc = when.astimezone(timezone.utc)
            minute = (utc.minute // sample_minutes) * sample_minutes
            key = utc.replace(minute=minute, second=0, microsecond=0)
            bucket = sums.setdefault(key, [0.0, 0.0])
            bucket[0] += power
            bucket[1] += 1.0
    schedule = schedule or HeatPumpSchedule.from_config(None)
    observations: list[HistogramObservation] = []
    for utc, (total, count) in sorted(sums.items()):
        power = total / count
        hour = _utc_hour(utc)
        temperature = temperatures.get(hour)
        if temperature is None:
            continue
        local = utc.astimezone(zone)
        observations.append(
            HistogramObservation(
                when=local,
                power_w=max(0.0, power),
                weight=1.0,
                temperature_c=float(temperature),
                trailing_temperature_c=_trailing_temperature(
                    temperatures,
                    hour,
                    trailing_hours,
                    trailing_cache,
                ),
                regime=schedule.classify(local),
            )
        )
    return observations


def resolve_heatpump_profile_series_key() -> Optional[str]:
    """Resolve the configured heat-pump series key used by load_profile."""
    try:
        from evse_controller.daily_report import configured_series

        for spec in configured_series():
            if str(spec.label).strip().lower() in (
                "heatpump",
                "heat pump",
            ):
                return spec.key
    except Exception:
        pass
    return None


def load_profile_observations(
    profile_dir: str | Path,
    weather_path: str | Path,
    schedule: Optional[HeatPumpSchedule] = None,
    *,
    series_key: Optional[str] = None,
    timezone_name: str = "Europe/London",
    trailing_hours: int = DEFAULT_TRAILING_HOURS,
    regime_mode: str = "dominant",
) -> list[HistogramObservation]:
    """Build histogram observations from local daily load-profile files.

    Each absorbed 25 W bin second-weight becomes a weighted observation at
    its bin centre.  Local profile files store time weights over the whole
    half-hour, so the default ``dominant`` regime mode labels each slot by
    the majority schedule class because the exact within-slot timing has
    already been collapsed by load_profile.
    """
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    temperatures = load_weather_temperatures(weather_path, zone)
    schedule = schedule or HeatPumpSchedule.from_config(None)
    if series_key is None:
        series_key = resolve_heatpump_profile_series_key()
    if not series_key:
        raise ValueError(
            "No heat-pump series key configured for load-profile history"
        )
    trailing_cache: dict[datetime, Optional[float]] = {}
    observations: list[HistogramObservation] = []
    for path in sorted(Path(profile_dir).glob("*.json")):
        try:
            day = date.fromisoformat(path.stem)
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        try:
            bin_width_w = float(
                payload.get("bin_width_w", DEFAULT_BIN_WIDTH_W)
            )
        except (TypeError, ValueError):
            bin_width_w = DEFAULT_BIN_WIDTH_W
        if bin_width_w <= 0:
            continue
        slots = payload.get("slots")
        if not isinstance(slots, list):
            continue
        for slot_index, slot in enumerate(slots[:48]):
            if not isinstance(slot, Mapping):
                continue
            bins = (slot.get("bins_s") or {}).get(series_key) or {}
            if not isinstance(bins, Mapping) or not bins:
                continue
            local = datetime.combine(
                day, datetime.min.time(), tzinfo=zone
            ) + timedelta(minutes=30 * slot_index)
            hour = _utc_hour(local.astimezone(timezone.utc))
            temperature = temperatures.get(hour)
            if temperature is None:
                continue
            trailing = _trailing_temperature(
                temperatures,
                hour,
                trailing_hours,
                trailing_cache,
            )
            fractions = schedule.regime_fractions(
                day,
                slot_index,
                zone=zone,
                regime_mode=regime_mode,
            )
            regime = next(iter(fractions), "space")
            for raw_index, raw_seconds in bins.items():
                try:
                    index = int(raw_index)
                    seconds = float(raw_seconds)
                except (TypeError, ValueError):
                    continue
                if seconds <= 0 or index < 0:
                    continue
                observations.append(
                    HistogramObservation(
                        when=local,
                        power_w=(index + 0.5) * bin_width_w,
                        weight=seconds,
                        temperature_c=float(temperature),
                        trailing_temperature_c=trailing,
                        regime=regime,
                    )
                )
    return observations
