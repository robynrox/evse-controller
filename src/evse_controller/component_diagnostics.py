"""Diagnostics for the solar and heat-pump component forecasts.

The report starts from what the current component predictor actually does:

* the measured 28-day power histogram for a clock hour gives the baseline
  distribution of observed component power;
* rerunning the same deterministic component model over those historical
  days with observed weather gives a *model-replay* distribution, showing how
  the predictor behaves against that history;
* the selected day's measured histogram is the actual outcome;
* archived Open-Meteo forecast snapshots are translated through the same
  predictor and shown as markers at their true forecast ages.

No filtered/forecast-conditioned histogram is invented here.  The heat-pump
model already returns P50/P90 from its slot and temperature response, while
the solar model returns one AC power value from GTI, sun-position shading
and the inverter cap.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from evse_controller.forecasting.component import ComponentLoadModel
from evse_controller.load_profile import LoadProfile
from evse_controller.local_weather import local_weather_store
from evse_controller.solar_position import solar_position
from evse_controller.tools.analyse_weather_components import load_weather
from evse_controller.utils.config import config
from evse_controller.utils.logging_config import warning
from evse_controller.weather import forecast_archive


DEFAULT_LOOKBACK_DAYS = 28
#: 25 W bins match the load-profile and heat-pump histogram resolution.
DEFAULT_BIN_WIDTH_KW = 0.025
SOLAR_CIVIL_ELEVATION_DEG = -6.0
FORECAST_LEAD_TARGETS_HOURS = (24.0, 18.0, 12.0, 6.0, 3.0)
FORECAST_LEAD_MATCH_WINDOW_HOURS = 3.0
DEFAULT_SOLAR_X_MIN_KW = -0.5
DEFAULT_X_MAX_KW = 4.0
DEFAULT_TIMEZONE = "Europe/London"
COMPONENT_LABELS = {
    "solar": "Solar",
    "heatpump": "Heat pump",
}


@dataclass(frozen=True)
class HistogramLayer:
    """Normalised power distribution for one hour and source."""

    probabilities: tuple[float, ...]
    total_weight_s: float
    days: int

    @property
    def available(self) -> bool:
        return self.total_weight_s > 0


@dataclass(frozen=True)
class ForecastPoint:
    """One archived forecast snapshot translated into component power."""

    target_lead_hours: float
    fetched_at: datetime
    lead_hours: float
    temperature_c: Optional[float]
    gti_wm2: Optional[float]
    cloud_cover_pct: Optional[float]
    predicted_kw: Optional[float]
    p90_kw: Optional[float] = None


@dataclass(frozen=True)
class HourDiagnostic:
    """All diagnostic layers for one local clock hour."""

    hour: int
    start: datetime
    baseline: HistogramLayer
    replay: HistogramLayer
    actual: HistogramLayer
    forecasts: Mapping[float, ForecastPoint]
    actual_temperature_c: Optional[float] = None
    actual_gti_wm2: Optional[float] = None
    actual_cloud_cover_pct: Optional[float] = None
    actual_mean_kw: Optional[float] = None
    actual_coverage_s: float = 0.0


@dataclass(frozen=True)
class ComponentDiagnostics:
    """Complete diagnostic view for one component and selected local day."""

    component: str
    title: str
    day: date
    timezone: str
    x_min_kw: float
    x_max_kw: float
    bin_width_kw: float
    bin_count: int
    hours: tuple[HourDiagnostic, ...]
    lead_targets: tuple[float, ...]
    lookback_days: int
    baseline_days: int
    model_path: Optional[str]
    model_error: Optional[str]
    profile_error: Optional[str]
    archive_snapshot_count: int
    weather_note: str
    replay_archive_days: int = 0
    replay_forecast_days: int = 0
    civil_dawn: Optional[datetime] = None
    civil_dusk: Optional[datetime] = None
    omitted_night_hours: tuple[int, ...] = ()
    notes: tuple[str, ...] = field(default_factory=tuple)


def _zone(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or DEFAULT_TIMEZONE))
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def _zone_name(model: Optional[ComponentLoadModel]) -> str:
    if model is not None:
        try:
            return ZoneInfo(model.timezone).key
        except (ZoneInfoNotFoundError, TypeError, ValueError):
            pass
    return DEFAULT_TIMEZONE


def _component_key(component: str) -> str:
    if component not in COMPONENT_LABELS:
        raise ValueError(f"Unknown component: {component!r}")
    return component


def component_series_key(component: str) -> Optional[str]:
    """The configured daily-report/load-profile series for a component."""
    needle = "solar" if component == "solar" else "heat"
    try:
        from evse_controller.daily_report import configured_series

        for spec in configured_series():
            text = f"{spec.label} {spec.key}".lower()
            if needle in text:
                return str(spec.key)
    except Exception:
        pass
    return None


def _load_model() -> tuple[
    Optional[ComponentLoadModel], Optional[str], Optional[str]
]:
    """Load the live component model, falling back to the holdout model."""
    paths = (
        Path(config.LIVE_COMPONENT_MODEL_FILE),
        Path(config.NET_GRID_MODEL_FILE),
    )
    errors = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return (
                ComponentLoadModel.from_dict(
                    payload,
                    enable_histogram=config.LIVE_MODEL_HISTOGRAM_ENABLED,
                    solar_shading_model=(
                        config.WEATHER_SOLAR_SHADING_MODEL
                    ),
                ),
                str(path),
                None,
            )
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    if errors:
        return None, None, "; ".join(errors)
    return (
        None,
        None,
        "No component model found (checked live_model.json and model.json).",
    )


def _hour_utc(when: datetime) -> datetime:
    return when.astimezone(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )


def _weather_tables(
    path: str | Path,
    zone: ZoneInfo,
    label: str,
) -> dict[str, dict[datetime, float]]:
    try:
        weather, _ = load_weather(path, zone)
        return weather
    except (OSError, TypeError, ValueError) as exc:
        warning(f"COMPONENT_DIAGNOSTICS: Could not read {label}: {exc}")
        return {}


def _local_weather_by_hour(
    day: date, zone: ZoneInfo
) -> dict[int, tuple[Optional[float], Optional[float], Optional[float]]]:
    grouped: dict[int, dict[str, list[float]]] = {}
    try:
        rows = local_weather_store.records_for_day(day)
    except Exception:
        rows = []
    for row in rows:
        try:
            when = datetime.fromisoformat(
                str(row.get("timestamp_utc")).replace("Z", "+00:00")
            )
        except (KeyError, TypeError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        local = when.astimezone(zone)
        hour = local.hour
        target = grouped.setdefault(
            hour, {"temp": [], "gti": [], "cloud": []}
        )
        for key, source in (
            ("temp", "temperature_c"),
            ("gti", "gti_wm2"),
            ("cloud", "cloud_cover_pct"),
        ):
            try:
                value = float(row.get(source))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                target[key].append(value)
    result = {}
    for hour, values in grouped.items():
        result[hour] = tuple(
            sum(items) / len(items) if items else None
            for items in (
                values["temp"],
                values["gti"],
                values["cloud"],
            )
        )
    return result


def _civil_daylight(
    day: date, zone: ZoneInfo, latitude: float, longitude: float
) -> tuple[Optional[datetime], Optional[datetime], set[int]]:
    """Return civil dawn/dusk (sun elevation > -6°) and overlapping hours.

    Any hour touching civil twilight/daylight is retained, so inverter
    morning/evening activity and parasitic drain are not discarded.
    """
    base = datetime.combine(day, time.min, tzinfo=zone)
    daylight_hours: set[int] = set()
    first_minute: Optional[int] = None
    last_minute: Optional[int] = None
    for minute in range(1440):
        when = base + timedelta(minutes=minute)
        elevation, _azimuth = solar_position(when, latitude, longitude)
        if elevation > SOLAR_CIVIL_ELEVATION_DEG:
            daylight_hours.add(minute // 60)
            if first_minute is None:
                first_minute = minute
            last_minute = minute
    dawn = (
        base + timedelta(minutes=first_minute)
        if first_minute is not None
        else None
    )
    dusk = (
        base + timedelta(minutes=int(last_minute) + 1)
        if last_minute is not None
        else None
    )
    return dawn, dusk, daylight_hours


def _component_kw(component: str, raw_watts: float) -> float:
    """Convert profile/daily-report watts into component output in kW.

    Solar meters record generation as negative watts (export) and inverter
    draw as positive; flip that so generation is positive and standby drain
    appears as a small negative power on the solar page.
    """
    if component == "solar":
        return -float(raw_watts) / 1000.0
    return float(raw_watts) / 1000.0


def _profile_pairs_for_hour(
    slots: Sequence[Any],
    component: str,
    hour: int,
    day_weight: float,
) -> tuple[list[tuple[float, float]], float, int]:
    pairs: list[tuple[float, float]] = []
    coverage = 0.0
    days = 0
    for slot_index in (hour * 2, hour * 2 + 1):
        if not (0 <= slot_index < len(slots)):
            continue
        slot = slots[slot_index]
        covariance = float(getattr(slot, "coverage_s", 0.0) or 0.0)
        if covariance <= 0:
            continue
        coverage += covariance
        contributed = False
        for raw_watts, fraction in getattr(slot, "samples", ()) or ():
            if fraction <= 0:
                continue
            pairs.append(
                (
                    _component_kw(component, raw_watts),
                    day_weight * covariance * fraction,
                )
            )
            contributed = True
        if contributed:
            days += 1
    return pairs, coverage, (1 if days else 0)


def _model_prediction(
    model: ComponentLoadModel,
    component: str,
    when: datetime,
    temperature_c: Optional[float],
    gti_wm2: Optional[float],
    *,
    quantile: str = "p50",
    trailing_temperature_c: Optional[float] = None,
    dni_wm2: Optional[float] = None,
    ghi_wm2: Optional[float] = None,
    dhi_wm2: Optional[float] = None,
) -> Optional[float]:
    if component == "solar":
        if gti_wm2 is None:
            return None
        try:
            if (
                dni_wm2 is None
                or ghi_wm2 is None
                or dhi_wm2 is None
            ):
                return float(
                    model.solar_model.predict(when, gti_wm2)
                )
            return float(
                model.solar_model.predict(
                    when,
                    gti_wm2,
                    dni_wm2=dni_wm2,
                    ghi_wm2=ghi_wm2,
                    dhi_wm2=dhi_wm2,
                )
            )
        except Exception:
            return None
    if temperature_c is None:
        return None
    try:
        if model.uses_histogram:
            q = 0.9 if str(quantile).lower() in ("p90", "0.9") else 0.5
            return model.heatpump_histogram_model.predict_quantile(
                when,
                float(temperature_c),
                trailing_temperature_c,
                quantile=q,
            )
        return float(
            model.heatpump_model.predict(
                when, temperature_c, quantile=quantile
            )
            / 1000.0
        )
    except Exception:
        return None


def _trailing_from_table(
    table: Mapping[datetime, float],
    hour_utc: datetime,
    hours: int,
) -> Optional[float]:
    if hours <= 0:
        return None
    values = []
    for offset in range(hours):
        value = table.get(hour_utc - timedelta(hours=offset))
        if value is None:
            return None
        values.append(float(value))
    return sum(values) / len(values)


def _snapshot_trailing_temperature(
    snapshot: Any, target: datetime, hours: int
) -> Optional[float]:
    if hours <= 0:
        return None
    target_naive = target.replace(tzinfo=None, second=0, microsecond=0)
    values = []
    for offset in range(hours):
        wanted = target_naive - timedelta(hours=offset)
        found = None
        for row in getattr(snapshot, "hours", ()) or ():
            stamp = getattr(row, "time", None)
            if stamp is None:
                continue
            stamp_naive = stamp.replace(
                tzinfo=None, second=0, microsecond=0
            )
            if stamp_naive == wanted:
                found = getattr(row, "temperature_c", None)
                break
        if found is None:
            return None
        values.append(float(found))
    return sum(values) / len(values)


def _forecast_snapshots(
    day: date,
) -> list[Any]:
    try:
        return forecast_archive.snapshots_for_day(day, lookback_days=7)
    except Exception as exc:
        warning(f"COMPONENT_DIAGNOSTICS: Could not read forecast archive: {exc}")
        return []


def _matching_hour(snapshot: Any, target: datetime):
    target_naive = target.replace(tzinfo=None, second=0, microsecond=0)
    for hour in getattr(snapshot, "hours", ()) or ():
        try:
            stamp = hour.time.replace(tzinfo=None)
        except Exception:
            continue
        if stamp == target_naive:
            return hour
    return None


def _forecast_cell(
    model: Optional[ComponentLoadModel],
    component: str,
    target: datetime,
    snapshot: Any,
    hour: Any,
    target_lead: float,
    lead_hours: float,
) -> ForecastPoint:
    who = hour
    temperature = getattr(who, "temperature_c", None)
    gti = getattr(who, "tilted_irradiance_wm2", None)
    dni = getattr(who, "direct_normal_irradiance_wm2", None)
    ghi = getattr(who, "shortwave_radiation_wm2", None)
    dhi = getattr(who, "diffuse_radiation_wm2", None)
    cloud = getattr(who, "cloud_cover_pct", None)
    trailing = None
    if (
        model is not None
        and component == "heatpump"
        and model.uses_histogram
    ):
        trailing = _snapshot_trailing_temperature(
            snapshot,
            target,
            model.heatpump_histogram_model.params.trailing_hours,
        )
    predicted = (
        _model_prediction(
            model,
            component,
            target,
            temperature,
            gti,
            trailing_temperature_c=trailing,
            dni_wm2=dni,
            ghi_wm2=ghi,
            dhi_wm2=dhi,
        )
        if model is not None
        else None
    )
    p90 = None
    if model is not None and component == "heatpump":
        p90 = _model_prediction(
            model,
            component,
            target,
            temperature,
            gti,
            quantile="p90",
            trailing_temperature_c=trailing,
            dni_wm2=dni,
            ghi_wm2=ghi,
            dhi_wm2=dhi,
        )
    return ForecastPoint(
        target_lead_hours=target_lead,
        fetched_at=snapshot.fetched_at,
        lead_hours=lead_hours,
        temperature_c=temperature,
        gti_wm2=gti,
        cloud_cover_pct=cloud,
        predicted_kw=predicted,
        p90_kw=p90,
    )


def _select_forecasts(
    model: Optional[ComponentLoadModel],
    component: str,
    day: date,
    hour: int,
    zone: ZoneInfo,
    snapshots: Sequence[Any],
    lead_targets: Sequence[float],
) -> dict[float, ForecastPoint]:
    start = datetime.combine(day, time(hour, 0), tzinfo=zone)
    target_naive = start.replace(tzinfo=None)
    candidates = []
    for snapshot in snapshots:
        fetched = snapshot.fetched_at
        if fetched.tzinfo is not None:
            fetched = fetched.astimezone(zone).replace(tzinfo=None)
        if fetched >= target_naive:
            continue
        hour_row = _matching_hour(snapshot, target_naive)
        if hour_row is None:
            continue
        lead = (target_naive - fetched).total_seconds() / 3600.0
        if lead <= 0:
            continue
        candidates.append((lead, fetched, snapshot, hour_row))
    if not candidates:
        return {}
    result: dict[float, ForecastPoint] = {}
    used: set[str] = set()
    for target_lead in lead_targets:
        ordered = sorted(
            candidates,
            key=lambda item: abs(item[0] - target_lead),
        )
        for lead, _fetched, snapshot, hour_row in ordered:
            if abs(lead - target_lead) > FORECAST_LEAD_MATCH_WINDOW_HOURS:
                continue
            key = snapshot.fetched_at.isoformat()
            if key in used:
                continue
            used.add(key)
            result[float(target_lead)] = _forecast_cell(
                model,
                component,
                start,
                snapshot,
                hour_row,
                float(target_lead),
                lead,
            )
            break
    return result


def _histogram_layer(
    pairs: Sequence[tuple[float, float]],
    *,
    x_min_kw: float,
    bin_width_kw: float,
    bin_count: int,
    days: int,
) -> HistogramLayer:
    counts = [0.0] * bin_count
    total = 0.0
    for value_kw, weight in pairs:
        if weight <= 0 or not math.isfinite(weight):
            continue
        if not math.isfinite(value_kw):
            continue
        index = int(math.floor((value_kw - x_min_kw) / bin_width_kw))
        index = max(0, min(bin_count - 1, index))
        counts[index] += weight
        total += weight
    probabilities = (
        tuple(value / total for value in counts) if total > 0 else tuple()
    )
    return HistogramLayer(
        probabilities=probabilities,
        total_weight_s=total,
        days=int(days),
    )


def build_component_diagnostics(
    component: str,
    day: date,
    *,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    series_key: Optional[str] = None,
    lead_targets: Sequence[float] = FORECAST_LEAD_TARGETS_HOURS,
) -> ComponentDiagnostics:
    """Build the diagnostic view for *component* on local *day*."""
    component = _component_key(component)
    title = COMPONENT_LABELS[component]
    lookback_days = max(1, int(lookback_days))
    model, model_path, model_error = _load_model()
    zone_name = _zone_name(model)
    zone = _zone(zone_name)

    key = series_key or component_series_key(component)
    profile_error = None
    profile = LoadProfile(directory=Path(config.LOAD_PROFILE_DIR))
    profile_cache: dict[date, list[Any]] = {}

    def slots_for(profile_day: date) -> list[Any]:
        nonlocal profile_error
        if profile_day not in profile_cache:
            try:
                values = profile.day_stats(profile_day, key or "")
            except Exception as exc:
                profile_error = str(exc)
                values = []
            profile_cache[profile_day] = values
        return profile_cache[profile_day]

    weather = _weather_tables(
        config.WEATHER_ARCHIVE_FILE, zone, "weather archive"
    )
    forecast_weather = _weather_tables(
        config.WEATHER_FORECAST_HISTORY_FILE,
        zone,
        "historical forecast weather",
    )
    temperature_table = weather.get("temperature_c") or {}
    gti_table = weather.get("tilted_irradiance_wm2") or {}
    dni_table = weather.get("dni_wm2") or {}
    ghi_table = weather.get("ghi_wm2") or {}
    dhi_table = weather.get("dhi_wm2") or {}
    cloud_table = weather.get("cloud_cover_pct") or {}
    forecast_temperature = (
        forecast_weather.get("temperature_c") or {}
    )
    forecast_gti = forecast_weather.get("tilted_irradiance_wm2") or {}
    forecast_dni = forecast_weather.get("dni_wm2") or {}
    forecast_ghi = forecast_weather.get("ghi_wm2") or {}
    forecast_dhi = forecast_weather.get("dhi_wm2") or {}
    replay_archive_days: set[date] = set()
    replay_forecast_days: set[date] = set()
    local_weather = _local_weather_by_hour(day, zone)
    snapshots = _forecast_snapshots(day)

    hours_range = list(range(24))
    baseline_pairs: dict[int, list[tuple[float, float]]] = {
        hour: [] for hour in hours_range
    }
    baseline_days: dict[int, set[date]] = {
        hour: set() for hour in hours_range
    }
    replay_pairs: dict[int, list[tuple[float, float]]] = {
        hour: [] for hour in hours_range
    }
    replay_days: dict[int, set[date]] = {
        hour: set() for hour in hours_range
    }
    actual_pairs: dict[int, list[tuple[float, float]]] = {
        hour: [] for hour in hours_range
    }
    actual_coverage: dict[int, float] = {hour: 0.0 for hour in hours_range}

    if key is not None:
        for offset in range(1, lookback_days + 1):
            hist_day = day - timedelta(days=offset)
            weight = (lookback_days - offset + 1) / float(lookback_days)
            slots = slots_for(hist_day)
            if not slots:
                continue
            for hour in hours_range:
                pairs, _coverage, contributes = _profile_pairs_for_hour(
                    slots, component, hour, weight
                )
                if contributes:
                    baseline_pairs[hour].extend(pairs)
                    baseline_days[hour].add(hist_day)
                if model is None:
                    continue
                for slot_index in (hour * 2, hour * 2 + 1):
                    slot = (
                        slots[slot_index]
                        if 0 <= slot_index < len(slots)
                        else None
                    )
                    if slot is None or not getattr(slot, "samples", ()):
                        continue
                    coverage = float(
                        getattr(slot, "coverage_s", 0.0) or 0.0
                    )
                    if coverage <= 0:
                        continue
                    slot_start = datetime.combine(
                        hist_day, time.min, tzinfo=zone
                    ) + timedelta(minutes=30 * slot_index)
                    hour_utc = _hour_utc(slot_start)
                    source = "archive"
                    dni = ghi = dhi = None
                    if component == "solar":
                        gti = gti_table.get(hour_utc)
                        dni = dni_table.get(hour_utc)
                        ghi = ghi_table.get(hour_utc)
                        dhi = dhi_table.get(hour_utc)
                        if gti is None:
                            gti = forecast_gti.get(hour_utc)
                            dni = forecast_dni.get(hour_utc)
                            ghi = forecast_ghi.get(hour_utc)
                            dhi = forecast_dhi.get(hour_utc)
                            source = "forecast"
                        temperature = temperature_table.get(hour_utc)
                    else:
                        temperature = temperature_table.get(hour_utc)
                        if temperature is None:
                            temperature = forecast_temperature.get(
                                hour_utc
                            )
                            source = "forecast"
                        gti = gti_table.get(hour_utc)
                    if (
                        component == "heatpump"
                        and model.uses_histogram
                        and temperature is not None
                    ):
                        trailing_table = (
                            temperature_table
                            if source == "archive"
                            else forecast_temperature
                        )
                        trailing = _trailing_from_table(
                            trailing_table,
                            hour_utc,
                            model.heatpump_histogram_model.params.trailing_hours,
                        )
                        distribution = (
                            model.heatpump_histogram_model.predict_distribution(
                                slot_start,
                                float(temperature),
                                trailing,
                            )
                        )
                        if not distribution:
                            continue
                        for value_kw, probability in distribution:
                            replay_pairs[hour].append(
                                (
                                    value_kw,
                                    weight * coverage * probability,
                                )
                            )
                    else:
                        predicted = _model_prediction(
                            model,
                            component,
                            slot_start,
                            temperature,
                            gti,
                            dni_wm2=dni,
                            ghi_wm2=ghi,
                            dhi_wm2=dhi,
                        )
                        if predicted is None:
                            continue
                        replay_pairs[hour].append(
                            (predicted, weight * coverage)
                        )
                    replay_days[hour].add(hist_day)
                    if source == "archive":
                        replay_archive_days.add(hist_day)
                    else:
                        replay_forecast_days.add(hist_day)

        actual_slots = slots_for(day)
        for hour in hours_range:
            pairs, coverage, contributes = _profile_pairs_for_hour(
                actual_slots, component, hour, 1.0
            )
            if contributes:
                actual_pairs[hour].extend(pairs)
            actual_coverage[hour] = coverage

    # Forecast values feed the shared x range so markers are never clipped.
    forecast_marks: dict[int, dict[float, ForecastPoint]] = {}
    for hour in hours_range:
        forecast_marks[hour] = _select_forecasts(
            model,
            component,
            day,
            hour,
            zone,
            snapshots,
            lead_targets,
        )

    all_values: list[float] = []
    for hour in hours_range:
        all_values.extend(value for value, _weight in baseline_pairs[hour])
        all_values.extend(value for value, _weight in replay_pairs[hour])
        all_values.extend(value for value, _weight in actual_pairs[hour])
        for point in forecast_marks[hour].values():
            for value in (point.predicted_kw, point.p90_kw):
                if value is not None:
                    all_values.append(float(value))

    x_min_kw = 0.0
    if component == "solar":
        x_min_kw = DEFAULT_SOLAR_X_MIN_KW
    if all_values:
        x_min_kw = min(
            x_min_kw,
            math.floor(min(all_values) / 0.5) * 0.5,
        )
    x_max_kw = DEFAULT_X_MAX_KW
    if all_values:
        x_max_kw = max(
            x_max_kw,
            math.ceil(max(all_values) / 0.5) * 0.5,
        )
    if x_max_kw <= x_min_kw:
        x_max_kw = x_min_kw + 1.0
    bin_width_kw = DEFAULT_BIN_WIDTH_KW
    bin_count = int(round((x_max_kw - x_min_kw) / bin_width_kw))

    civil_dawn = civil_dusk = None
    omitted_night_hours: list[int] = []
    visible_hours = hours_range
    latitude = longitude = None
    if model is not None:
        latitude = model.solar_model.latitude
        longitude = model.solar_model.longitude
    else:
        try:
            latitude = float(config.WEATHER_LATITUDE)
            longitude = float(config.WEATHER_LONGITUDE)
        except (TypeError, ValueError):
            latitude = longitude = None
    if component == "solar" and latitude is not None and longitude is not None:
        civil_dawn, civil_dusk, daylight_hours = _civil_daylight(
            day, zone, latitude, longitude
        )
        if daylight_hours:
            omitted_night_hours = [
                hour for hour in hours_range if hour not in daylight_hours
            ]
            visible_hours = [
                hour for hour in hours_range if hour in daylight_hours
            ]
        else:
            civil_dawn = civil_dusk = None

    if key is None:
        profile_note = (
            f"No {title.lower()} monitoring channel is configured, so "
            "measured/replay histograms are unavailable."
        )
        profile_error = profile_note if profile_error is None else profile_error

    baseline_day_count = len(
        set().union(*baseline_days.values()) if baseline_days else set()
    )
    if key is not None and baseline_day_count == 0 and profile_error is None:
        profile_error = (
            "No measured load-profile days were found in the lookback "
            "window; baseline and actual histograms are empty."
        )

    hourly: list[HourDiagnostic] = []
    any_local_weather = False
    any_archive_weather = False
    for hour in visible_hours:
        start = datetime.combine(day, time(hour, 0), tzinfo=zone)
        hour_utc = _hour_utc(start)
        local_temp, local_gti, local_cloud = local_weather.get(
            hour, (None, None, None)
        )
        if any(
            item is not None
            for item in (local_temp, local_gti, local_cloud)
        ):
            any_local_weather = True
        archive_temp = temperature_table.get(hour_utc)
        archive_gti = gti_table.get(hour_utc)
        archive_cloud = cloud_table.get(hour_utc)
        if any(
            item is not None
            for item in (archive_temp, archive_gti, archive_cloud)
        ):
            any_archive_weather = True
        actual_temp = local_temp if local_temp is not None else archive_temp
        actual_gti = local_gti if local_gti is not None else archive_gti
        actual_cloud = (
            local_cloud if local_cloud is not None else archive_cloud
        )
        baseline = _histogram_layer(
            baseline_pairs[hour],
            x_min_kw=x_min_kw,
            bin_width_kw=bin_width_kw,
            bin_count=bin_count,
            days=len(baseline_days[hour]),
        )
        replay = _histogram_layer(
            replay_pairs[hour],
            x_min_kw=x_min_kw,
            bin_width_kw=bin_width_kw,
            bin_count=bin_count,
            days=len(replay_days[hour]),
        )
        actual = _histogram_layer(
            actual_pairs[hour],
            x_min_kw=x_min_kw,
            bin_width_kw=bin_width_kw,
            bin_count=bin_count,
            days=1 if actual_coverage[hour] > 0 else 0,
        )
        actual_total = sum(
            weight for _value, weight in actual_pairs[hour]
        )
        actual_mean = (
            sum(
                value * weight
                for value, weight in actual_pairs[hour]
            )
            / actual_total
            if actual_total > 0
            else None
        )
        hourly.append(
            HourDiagnostic(
                hour=hour,
                start=start,
                baseline=baseline,
                replay=replay,
                actual=actual,
                forecasts=forecast_marks[hour],
                actual_temperature_c=actual_temp,
                actual_gti_wm2=actual_gti,
                actual_cloud_cover_pct=actual_cloud,
                actual_mean_kw=actual_mean,
                actual_coverage_s=actual_coverage[hour],
            )
        )

    weather_note = (
        "local weather + archive/reanalysis"
        if any_local_weather and any_archive_weather
        else "local weather"
        if any_local_weather
        else "archive/reanalysis"
        if any_archive_weather
        else "no observed weather available"
    )
    notes = []
    if not snapshots:
        notes.append(
            "No archived forecast snapshots exist for this day yet. "
            "Forecast markers will appear after the snapshot archive has "
            "collected live fetches covering the selected hours."
        )
    elif all(not hour.forecasts for hour in hourly):
        notes.append(
            "Archived forecast snapshots did not match the requested lead "
            "windows for these hours."
        )

    return ComponentDiagnostics(
        component=component,
        title=title,
        day=day,
        timezone=zone_name,
        x_min_kw=x_min_kw,
        x_max_kw=x_max_kw,
        bin_width_kw=bin_width_kw,
        bin_count=bin_count,
        hours=tuple(hourly),
        lead_targets=tuple(float(value) for value in lead_targets),
        lookback_days=lookback_days,
        baseline_days=baseline_day_count,
        model_path=model_path,
        model_error=model_error,
        profile_error=profile_error,
        archive_snapshot_count=len(snapshots),
        weather_note=weather_note,
        replay_archive_days=len(replay_archive_days),
        replay_forecast_days=len(replay_forecast_days),
        civil_dawn=civil_dawn,
        civil_dusk=civil_dusk,
        omitted_night_hours=tuple(omitted_night_hours),
        notes=tuple(notes),
    )
