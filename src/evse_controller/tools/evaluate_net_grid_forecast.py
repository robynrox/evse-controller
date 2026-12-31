#!/usr/bin/env python3
"""Compare a component-based net-grid forecast with slot persistence.

The component forecast is::

    net_grid = baseload(slot) + heat_pump(T) - solar(GTI)

where the baseload profile, solar model and heat-pump model are all fitted on
the training period.  The baseline is the per-slot median of the measured net
grid, which is the persistence forecast the DP currently uses.

Example::

    python -m evse_controller.tools.evaluate_net_grid_forecast \
        --kwp 4.7 --inverter-limit-kw 3.6 \
        --latitude 51.5 --longitude -3.2 --test-days 60

Use ``--fit-all`` to fit on every record and write a live model without a
holdout evaluation::

    python -m evse_controller.tools.evaluate_net_grid_forecast \
        --fit-all --model-name live_model.json \
        --kwp 4.7 --inverter-limit-kw 3.6 \
        --latitude 51.5 --longitude -3.2
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from evse_controller.forecasting.heatpump import (
    DEFAULT_TEMPERATURE_BIN_C,
    HeatPumpModel,
    HeatPumpSample,
    fit_heatpump_model,
)
from evse_controller.forecasting.solar import (
    DEFAULT_BIAS_MIN_DAYS,
    DEFAULT_BIAS_REGULARIZATION_KW,
    DEFAULT_BIAS_WINDOW_DAYS,
    SolarModel,
    SolarSample,
    fit_solar_bias_correction,
    fit_solar_model,
)
from evse_controller.tools.analyse_weather_components import (
    load_influx,
    load_weather,
    parse_day,
)
from evse_controller.utils.config import config


DEFAULT_INFLUX = "data/analysis/influx_2026.csv.gz"
DEFAULT_WEATHER = "data/analysis/weather_history.csv.gz"
DEFAULT_OUTPUT = "data/analysis/net_grid_model"


@dataclass(frozen=True)
class Record:
    when: datetime
    slot: int
    temperature_c: float
    gti_wm2: float
    house_kw: float
    solar_kw: float
    heat_kw: float
    baseload_kw: float
    dni_wm2: Optional[float] = None
    ghi_wm2: Optional[float] = None
    dhi_wm2: Optional[float] = None


def _solar_predict(
    model: SolarModel,
    when: datetime,
    gti_wm2: float,
    dni_wm2: Optional[float],
    ghi_wm2: Optional[float],
    dhi_wm2: Optional[float],
) -> float:
    if dni_wm2 is None or ghi_wm2 is None or dhi_wm2 is None:
        return model.predict(when, gti_wm2)
    return model.predict(
        when,
        gti_wm2,
        dni_wm2=dni_wm2,
        ghi_wm2=ghi_wm2,
        dhi_wm2=dhi_wm2,
    )


@dataclass(frozen=True)
class FittedComponents:
    solar_model: SolarModel
    heat_model: HeatPumpModel
    baseload_profile: dict[int, float]
    baseload_overall: float
    house_profile: dict[int, float]
    house_overall: float
    residual_quantiles: dict[str, float]
    non_heat_residual_quantiles: dict[str, float] = field(
        default_factory=dict
    )


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(
        0,
        min(
            len(ordered) - 1,
            int(round(fraction * (len(ordered) - 1))),
        ),
    )
    return ordered[index]


def _metrics(pairs: Sequence[tuple[float, float]]) -> dict:
    if not pairs:
        return {"n": 0, "mae_kw": None, "rmse_kw": None, "bias_kw": None}
    errors = [predicted - actual for actual, predicted in pairs]
    mae = sum(abs(error) for error in errors) / len(errors)
    rmse = math.sqrt(
        sum(error * error for error in errors) / len(errors)
    )
    bias = sum(errors) / len(errors)
    return {
        "n": len(pairs),
        "mae_kw": round(mae, 4),
        "rmse_kw": round(rmse, 4),
        "bias_kw": round(bias, 4),
    }


def _slot(when: datetime, zone: ZoneInfo) -> int:
    local = when.astimezone(zone)
    return local.hour * 2 + (1 if local.minute >= 30 else 0)


def build_records(
    influx_path: str | Path,
    weather_path: str | Path,
    local_zone: ZoneInfo,
    *,
    start: Optional[date] = None,
    end: Optional[date] = None,
) -> list[Record]:
    influx, _ = load_influx(influx_path, slot_minutes=30)
    weather, _ = load_weather(weather_path, local_zone)
    grid = influx.get("grid", {})
    evse = influx.get("evse", {})
    solar = influx.get("solar", {})
    heatpump = influx.get("heatpump", {})
    temperature = weather.get("temperature_c", {})
    gti = weather.get("tilted_irradiance_wm2", {})
    dni = weather.get("dni_wm2", {})
    ghi = weather.get("ghi_wm2", {})
    dhi = weather.get("dhi_wm2", {})
    records = []
    for when in sorted(set(grid) & set(evse) & set(solar) & set(heatpump)):
        hour = when.replace(minute=0, second=0, microsecond=0)
        if hour not in temperature or hour not in gti:
            continue
        local_date = when.astimezone(local_zone).date()
        if start is not None and local_date < start:
            continue
        if end is not None and local_date > end:
            continue
        house_kw = (grid[when] - evse[when]) / 1000.0
        solar_kw = max(0.0, -solar[when]) / 1000.0
        heat_kw = heatpump[when] / 1000.0
        records.append(
            Record(
                when=when,
                slot=_slot(when, local_zone),
                temperature_c=temperature[hour],
                gti_wm2=gti[hour],
                house_kw=house_kw,
                solar_kw=solar_kw,
                heat_kw=heat_kw,
                baseload_kw=house_kw - heat_kw + solar_kw,
                dni_wm2=dni.get(hour),
                ghi_wm2=ghi.get(hour),
                dhi_wm2=dhi.get(hour),
            )
        )
    return records


def _profile(
    records: Sequence[Record],
    value,
) -> tuple[dict[int, float], float]:
    grouped: dict[int, list[float]] = {}
    for record in records:
        grouped.setdefault(record.slot, []).append(float(value(record)))
    profile = {
        slot: statistics.median(values)
        for slot, values in grouped.items()
        if values
    }
    overall = (
        statistics.median(
            [float(value(record)) for record in records]
        )
        if records
        else 0.0
    )
    return profile, overall


def _signed_energy_kw(energy) -> Optional[float]:
    """Signed average kW from a daily-report in/out energy pair."""
    if not isinstance(energy, dict):
        return None
    in_kwh = energy.get("in")
    out_kwh = energy.get("out")
    if in_kwh is None and out_kwh is None:
        return None
    try:
        return (float(in_kwh or 0.0) - float(out_kwh or 0.0)) / 0.5
    except (TypeError, ValueError):
        return None


def _series_key(series, needle: str) -> Optional[str]:
    """Find a daily-report series key by its label or key name."""
    for key, meta in (series or {}).items():
        label = str((meta or {}).get("label") or "").lower()
        if needle in str(key).lower() or needle in label:
            return str(key)
    return None


def build_records_from_daily_reports(
    daily_report_dir: str | Path,
    weather_path: str | Path,
    local_zone: ZoneInfo,
    *,
    start: Optional[date] = None,
    end: Optional[date] = None,
    solar_available: Optional[bool] = None,
    heatpump_available: Optional[bool] = None,
) -> list[Record]:
    """Build component records from the controller's daily report files.

    This is the no-InfluxDB path.  It needs the daily reports to include a
    solar series and a heat-pump series when those components are available;
    the labels are matched case-insensitively ("solar", "heat").
    """
    if solar_available is None:
        solar_available = config.SOLAR_MONITORED
    if heatpump_available is None:
        heatpump_available = config.HEATPUMP_MONITORED
    weather, _ = load_weather(weather_path, local_zone)
    temperature = weather.get("temperature_c", {})
    gti = weather.get("tilted_irradiance_wm2", {})
    dni = weather.get("dni_wm2", {})
    ghi = weather.get("ghi_wm2", {})
    dhi = weather.get("dhi_wm2", {})
    directory = Path(daily_report_dir).expanduser()
    records: list[Record] = []
    for path in sorted(directory.glob("*.json")):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        try:
            day = date.fromisoformat(str(report["date"]))
        except (KeyError, TypeError, ValueError):
            continue
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        series = report.get("series") or {}
        solar_key = _series_key(series, "solar") if solar_available else None
        heat_key = _series_key(series, "heat") if heatpump_available else None
        if solar_available and solar_key is None:
            raise ValueError(
                "Daily reports must include a solar series because solar is "
                "marked available"
            )
        if heatpump_available and heat_key is None:
            raise ValueError(
                "Daily reports must include a heat-pump series because a "
                "heat pump is marked available"
            )
        for index, slot in enumerate(report.get("slots") or []):
            if not isinstance(slot, dict):
                continue
            energy = slot.get("energy") or {}
            grid = _signed_energy_kw(energy.get("grid"))
            evse = _signed_energy_kw(energy.get("evse"))
            solar = (
                0.0
                if solar_key is None
                else _signed_energy_kw(energy.get(solar_key))
            )
            heat = (
                0.0
                if heat_key is None
                else _signed_energy_kw(energy.get(heat_key))
            )
            if (
                grid is None
                or evse is None
                or solar is None
                or heat is None
            ):
                continue
            try:
                when = datetime.fromisoformat(str(slot["start"]))
            except (KeyError, TypeError, ValueError):
                when = datetime.combine(
                    day, datetime.min.time()
                ) + timedelta(minutes=30 * index)
            if when.tzinfo is None:
                when = when.replace(tzinfo=local_zone)
            utc = when.astimezone(timezone.utc)
            hour = utc.replace(minute=0, second=0, microsecond=0)
            temperature_c = temperature.get(hour)
            gti_wm2 = gti.get(hour)
            if temperature_c is None or gti_wm2 is None:
                continue
            house_kw = grid - evse
            solar_kw = max(0.0, -solar)
            heat_kw = max(0.0, heat)
            records.append(
                Record(
                    when=utc,
                    slot=int(slot.get("index", index)),
                    temperature_c=float(temperature_c),
                    gti_wm2=float(gti_wm2),
                    house_kw=house_kw,
                    solar_kw=solar_kw,
                    heat_kw=heat_kw,
                    baseload_kw=house_kw - heat_kw + solar_kw,
                    dni_wm2=dni.get(hour),
                    ghi_wm2=ghi.get(hour),
                    dhi_wm2=dhi.get(hour),
                )
            )
    return records


def fit_components(
    records: Sequence[Record],
    *,
    kwp: float,
    inverter_limit_kw: Optional[float],
    latitude: float,
    longitude: float,
    timezone: str,
    min_samples: int,
    min_gti: float,
    pr_min_gti: float,
    temperature_bin_c: float,
    solar_available: bool = True,
    heatpump_available: bool = True,
    panel_azimuth: Optional[float] = None,
    panel_tilt: Optional[float] = None,
    solar_shading_model: str = "scalar",
) -> FittedComponents:
    """Fit the solar, heat-pump and baseload components on *records*."""
    if not records:
        raise ValueError("No records to fit")
    if solar_available:
        solar_model = fit_solar_model(
            [
                SolarSample(
                    when=record.when,
                    gti_wm2=record.gti_wm2,
                    actual_kw=record.solar_kw,
                    dni_wm2=record.dni_wm2,
                    ghi_wm2=record.ghi_wm2,
                    dhi_wm2=record.dhi_wm2,
                )
                for record in records
            ],
            kwp=kwp,
            latitude=latitude,
            longitude=longitude,
            inverter_limit_kw=inverter_limit_kw,
            min_samples=min_samples,
            min_gti=min_gti,
            pr_min_gti=pr_min_gti,
            shading_model=solar_shading_model,
            panel_azimuth=panel_azimuth,
            panel_tilt=panel_tilt,
        )
    else:
        # A zero-PR model predicts no solar without needing daylight samples.
        solar_model = SolarModel(
            kwp=max(1.0, float(kwp)),
            latitude=latitude,
            longitude=longitude,
            performance_ratio=0.0,
            inverter_limit_kw=inverter_limit_kw,
            panel_azimuth=panel_azimuth,
            panel_tilt=panel_tilt,
        )
    if heatpump_available:
        heat_model = fit_heatpump_model(
            [
                HeatPumpSample(
                    when=record.when,
                    temperature_c=record.temperature_c,
                    power_w=record.heat_kw * 1000.0,
                )
                for record in records
            ],
            timezone=timezone,
            temperature_bin_c=temperature_bin_c,
            min_samples=min_samples,
        )
    else:
        heat_model = HeatPumpModel(
            timezone=timezone,
            temperature_bin_c=temperature_bin_c,
        )
    baseload_profile, baseload_overall = _profile(
        records, lambda record: record.baseload_kw
    )
    house_profile, house_overall = _profile(
        records, lambda record: record.house_kw
    )
    residuals = []
    non_heat_residuals = []
    for record in records:
        solar_pred = _solar_predict(
            solar_model,
            record.when,
            record.gti_wm2,
            record.dni_wm2,
            record.ghi_wm2,
            record.dhi_wm2,
        )
        heat_pred = (
            heat_model.predict(
                record.when, record.temperature_c, quantile="p50"
            )
            / 1000.0
        )
        baseload_pred = baseload_profile.get(
            record.slot, baseload_overall
        )
        residuals.append(
            record.house_kw
            - (baseload_pred + heat_pred - solar_pred)
        )
        non_heat_residuals.append(
            (record.baseload_kw - record.solar_kw)
            - (baseload_pred - solar_pred)
        )
    residual_quantiles = {
        str(fraction): _percentile(residuals, fraction)
        for fraction in (0.1, 0.3, 0.5, 0.7, 0.9)
    }
    non_heat_residual_quantiles = {
        str(fraction): _percentile(non_heat_residuals, fraction)
        for fraction in (0.1, 0.3, 0.5, 0.7, 0.9)
    }
    return FittedComponents(
        solar_model=solar_model,
        heat_model=heat_model,
        baseload_profile=baseload_profile,
        baseload_overall=baseload_overall,
        house_profile=house_profile,
        house_overall=house_overall,
        residual_quantiles=residual_quantiles,
        non_heat_residual_quantiles=non_heat_residual_quantiles,
    )


def component_model_dict(
    fitted: FittedComponents,
    *,
    timezone: str,
    kwp: float,
    inverter_limit_kw: Optional[float],
    training_end: str,
    test_start: Optional[str],
    fit_mode: str,
    heatpump_histogram_model: Optional[dict] = None,
) -> dict:
    """Serialise a fitted component model for the live planner or backtest."""
    payload = {
        "timezone": timezone,
        "kwp": kwp,
        "inverter_limit_kw": inverter_limit_kw,
        "baseload_profile_kw": {
            str(slot): value
            for slot, value in sorted(fitted.baseload_profile.items())
        },
        "baseload_overall_kw": fitted.baseload_overall,
        "residual_quantiles_kw": fitted.residual_quantiles,
        "non_heat_residual_quantiles_kw": (
            fitted.non_heat_residual_quantiles
        ),
        "training_end": training_end,
        "test_start": test_start,
        "fit_mode": fit_mode,
        "solar_model": fitted.solar_model.to_dict(),
        "heatpump_model": fitted.heat_model.to_dict(),
    }
    if heatpump_histogram_model is not None:
        payload["heatpump_histogram_model"] = heatpump_histogram_model
        payload["heatpump_histogram_enabled"] = True
        payload["heatpump_histogram_residual_mode"] = "non_heat"
    return payload


def fit_and_evaluate(
    records: Sequence[Record],
    *,
    kwp: float,
    inverter_limit_kw: Optional[float],
    latitude: float,
    longitude: float,
    timezone: str,
    test_days: int,
    min_samples: int,
    min_gti: float,
    pr_min_gti: float,
    temperature_bin_c: float,
    output_dir: str | Path,
    solar_available: bool = True,
    heatpump_available: bool = True,
    panel_azimuth: Optional[float] = None,
    panel_tilt: Optional[float] = None,
    solar_shading_model: str = "scalar",
    quiet: bool = False,
) -> dict:
    if not records:
        raise ValueError("No aligned net-grid records found")
    local_zone = ZoneInfo(timezone)
    last = records[-1].when
    test_start = last - timedelta(days=max(1, int(test_days)))
    train = [record for record in records if record.when < test_start]
    test = [record for record in records if record.when >= test_start]
    if not train:
        raise ValueError("No training records before the test period")
    if not test:
        raise ValueError("No test records in the selected period")

    fitted = fit_components(
        train,
        kwp=kwp,
        inverter_limit_kw=inverter_limit_kw,
        latitude=latitude,
        longitude=longitude,
        timezone=timezone,
        min_samples=min_samples,
        min_gti=min_gti,
        pr_min_gti=pr_min_gti,
        temperature_bin_c=temperature_bin_c,
        solar_available=solar_available,
        heatpump_available=heatpump_available,
        panel_azimuth=panel_azimuth,
        panel_tilt=panel_tilt,
        solar_shading_model=solar_shading_model,
    )
    solar_model = fitted.solar_model
    heat_model = fitted.heat_model
    baseload_profile = fitted.baseload_profile
    baseload_overall = fitted.baseload_overall
    house_profile = fitted.house_profile
    house_overall = fitted.house_overall
    residual_quantiles = fitted.residual_quantiles

    component_pairs = []
    persistence_pairs = []
    solar_pairs = []
    heat_pairs = []
    rows = []
    for record in test:
        solar_pred = _solar_predict(
            solar_model,
            record.when,
            record.gti_wm2,
            record.dni_wm2,
            record.ghi_wm2,
            record.dhi_wm2,
        )
        heat_pred = (
            heat_model.predict(
                record.when, record.temperature_c, quantile="p50"
            )
            / 1000.0
        )
        baseload_pred = baseload_profile.get(
            record.slot, baseload_overall
        )
        net_pred = baseload_pred + heat_pred - solar_pred
        persistence = house_profile.get(record.slot, house_overall)
        component_pairs.append((record.house_kw, net_pred))
        persistence_pairs.append((record.house_kw, persistence))
        solar_pairs.append((record.solar_kw, solar_pred))
        heat_pairs.append((record.heat_kw, heat_pred))
        rows.append(
            [
                record.when.isoformat(),
                record.slot,
                round(record.temperature_c, 2),
                round(record.gti_wm2, 2),
                round(record.house_kw, 4),
                round(net_pred, 4),
                round(persistence, 4),
                round(record.solar_kw, 4),
                round(solar_pred, 4),
                round(record.heat_kw, 4),
                round(heat_pred, 4),
                round(baseload_pred, 4),
            ]
        )

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    with (output / "evaluation.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "timestamp",
                "slot",
                "temperature_c",
                "gti_wm2",
                "actual_house_kw",
                "component_forecast_kw",
                "persistence_kw",
                "actual_solar_kw",
                "predicted_solar_kw",
                "actual_heat_kw",
                "predicted_heat_kw",
                "baseload_kw",
            ]
        )
        writer.writerows(rows)

    model = component_model_dict(
        fitted,
        timezone=timezone,
        kwp=kwp,
        inverter_limit_kw=inverter_limit_kw,
        training_end=train[-1].when.isoformat(),
        test_start=test_start.isoformat(),
        fit_mode="holdout",
    )
    (output / "model.json").write_text(
        json.dumps(model, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    summary = {
        "training_records": len(train),
        "test_records": len(test),
        "test_start": test_start.isoformat(),
        "test_end": last.isoformat(),
        "actual_mean_house_kw": round(
            statistics.mean(record.house_kw for record in test), 4
        ),
        "component_forecast": _metrics(component_pairs),
        "slot_persistence": _metrics(persistence_pairs),
        "solar_component": _metrics(solar_pairs),
        "heatpump_component": _metrics(heat_pairs),
        "performance_ratio": solar_model.performance_ratio,
        "shading_bins": len(solar_model.shading),
        "shading_model": solar_model.shading_model,
        "component_performance_ratio": (
            solar_model.component_performance_ratio
        ),
        "direct_shading_bins": len(solar_model.direct_shading),
        "diffuse_shading_bins": len(solar_model.diffuse_shading),
        "residual_quantiles_kw": residual_quantiles,
        "heatpump_temperature_bins": len(heat_model.bins),
        "heatpump_slot_profiles": len(heat_model.slot_profiles),
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if not quiet:
        print(json.dumps(summary, indent=2, sort_keys=True))
        print(f"Wrote evaluation and model to {output}")
    return summary


def fit_all(
    records: Sequence[Record],
    *,
    kwp: float,
    inverter_limit_kw: Optional[float],
    latitude: float,
    longitude: float,
    timezone: str,
    min_samples: int,
    min_gti: float,
    pr_min_gti: float,
    temperature_bin_c: float,
    output_dir: str | Path,
    model_name: str = "model.json",
    min_days: int = 1,
    solar_available: bool = True,
    heatpump_available: bool = True,
    heatpump_histogram_model: Optional[dict] = None,
    panel_azimuth: Optional[float] = None,
    panel_tilt: Optional[float] = None,
    solar_shading_model: str = "scalar",
    solar_bias_window_days: int = DEFAULT_BIAS_WINDOW_DAYS,
    solar_bias_regularization_kw: float = (
        DEFAULT_BIAS_REGULARIZATION_KW
    ),
    solar_bias_min_days: int = DEFAULT_BIAS_MIN_DAYS,
    quiet: bool = False,
) -> dict:
    """Fit the component model on every record and write a live model."""
    if not records:
        raise ValueError("No aligned net-grid records found")
    local_zone = ZoneInfo(timezone)
    measured_days = {
        record.when.astimezone(local_zone).date()
        for record in records
    }
    required_days = max(1, int(min_days))
    if len(measured_days) < required_days:
        raise ValueError(
            f"Only {len(measured_days)} measured day(s); need at least "
            f"{required_days}"
        )
    fitted = fit_components(
        records,
        kwp=kwp,
        inverter_limit_kw=inverter_limit_kw,
        latitude=latitude,
        longitude=longitude,
        timezone=timezone,
        min_samples=min_samples,
        min_gti=min_gti,
        pr_min_gti=pr_min_gti,
        temperature_bin_c=temperature_bin_c,
        solar_available=solar_available,
        heatpump_available=heatpump_available,
        panel_azimuth=panel_azimuth,
        panel_tilt=panel_tilt,
        solar_shading_model=solar_shading_model,
    )
    solar_bias_status: dict = {"status": "disabled"}
    if solar_available and solar_bias_window_days > 0:
        try:
            bias = fit_solar_bias_correction(
                records,
                fitted.solar_model,
                timezone=timezone,
                window_days=int(solar_bias_window_days),
                regularization_kw=float(
                    solar_bias_regularization_kw
                ),
                min_days=int(solar_bias_min_days),
            )
        except Exception as exc:
            bias = None
            solar_bias_status = {
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        if bias is not None:
            fitted.solar_model.bias_correction = bias
            values = list(bias.factors.values()) or [1.0]
            solar_bias_status = {
                "status": "complete",
                "window_days": bias.window_days,
                "regularization_kw": bias.regularization_kw,
                "min_days": bias.min_days,
                "fitted_start": bias.fitted_start,
                "fitted_end": bias.fitted_end,
                "days_used": bias.days_used,
                "slots": len(bias.factors),
                "factor_min": round(min(values), 4),
                "factor_max": round(max(values), 4),
            }
        elif solar_bias_status.get("status") != "failed":
            solar_bias_status = {
                "status": "skipped",
                "reason": "not enough recent measured days",
            }
    model = component_model_dict(
        fitted,
        timezone=timezone,
        kwp=kwp,
        inverter_limit_kw=inverter_limit_kw,
        training_end=records[-1].when.isoformat(),
        test_start=None,
        fit_mode="all",
        heatpump_histogram_model=heatpump_histogram_model,
    )
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    path = output / model_name
    path.write_text(
        json.dumps(model, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    summary = {
        "fit_mode": "all",
        "training_records": len(records),
        "training_start": records[0].when.isoformat(),
        "training_end": records[-1].when.isoformat(),
        "model_path": str(path),
        "performance_ratio": fitted.solar_model.performance_ratio,
        "shading_bins": len(fitted.solar_model.shading),
        "shading_model": fitted.solar_model.shading_model,
        "component_performance_ratio": (
            fitted.solar_model.component_performance_ratio
        ),
        "direct_shading_bins": len(
            fitted.solar_model.direct_shading
        ),
        "diffuse_shading_bins": len(
            fitted.solar_model.diffuse_shading
        ),
        "residual_quantiles_kw": fitted.residual_quantiles,
        "heatpump_temperature_bins": len(fitted.heat_model.bins),
        "heatpump_slot_profiles": len(fitted.heat_model.slot_profiles),
        "heatpump_histogram_enabled": (
            heatpump_histogram_model is not None
        ),
        "solar_bias": solar_bias_status,
    }
    if not quiet:
        print(json.dumps(summary, indent=2, sort_keys=True))
        print(f"Wrote live component model to {path}")
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compare a solar/heat-pump component forecast with net-grid "
            "persistence."
        )
    )
    parser.add_argument("--influx", default=DEFAULT_INFLUX)
    parser.add_argument("--weather", default=DEFAULT_WEATHER)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT)
    parser.add_argument("--start", help="First date (YYYY-MM-DD)")
    parser.add_argument("--end", help="Last date (YYYY-MM-DD)")
    parser.add_argument("--kwp", type=float, required=True)
    parser.add_argument("--inverter-limit-kw", type=float, default=None)
    parser.add_argument("--latitude", type=float, default=config.WEATHER_LATITUDE)
    parser.add_argument("--longitude", type=float, default=config.WEATHER_LONGITUDE)
    parser.add_argument(
        "--panel-azimuth",
        type=float,
        default=config.WEATHER_PANEL_AZIMUTH,
    )
    parser.add_argument(
        "--panel-tilt",
        type=float,
        default=config.WEATHER_PANEL_TILT,
    )
    parser.add_argument(
        "--solar-shading-model",
        choices=("scalar", "direct_diffuse"),
        default=config.WEATHER_SOLAR_SHADING_MODEL,
    )
    parser.add_argument("--timezone", default="Europe/London")
    parser.add_argument("--test-days", type=int, default=60)
    parser.add_argument(
        "--fit-all",
        action="store_true",
        help=(
            "Fit on every record and write a live model without a holdout "
            "evaluation"
        ),
    )
    parser.add_argument(
        "--model-name",
        default="model.json",
        help="Model filename in --fit-all mode (default: model.json)",
    )
    parser.add_argument(
        "--min-days",
        type=int,
        default=1,
        help="Minimum distinct measured days in --fit-all mode (default: 1)",
    )
    parser.add_argument(
        "--no-solar",
        action="store_true",
        help="Fit a zero solar component for a property without solar",
    )
    parser.add_argument(
        "--no-heatpump",
        action="store_true",
        help="Fit a zero heat-pump component for a property without one",
    )
    parser.add_argument("--min-samples", type=int, default=5)
    parser.add_argument("--min-gti", type=float, default=100.0)
    parser.add_argument("--pr-min-gti", type=float, default=700.0)
    parser.add_argument(
        "--temperature-bin",
        type=float,
        default=DEFAULT_TEMPERATURE_BIN_C,
    )
    parser.add_argument("--quiet", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.latitude is None or args.longitude is None:
        print(
            "error: latitude and longitude are required; configure weather "
            "or pass --latitude/--longitude",
            file=sys.stderr,
        )
        return 2
    try:
        local_zone = ZoneInfo(args.timezone)
    except ZoneInfoNotFoundError:
        print(f"error: unknown timezone {args.timezone!r}", file=sys.stderr)
        return 2
    try:
        start = parse_day(args.start) if args.start else None
        end = parse_day(args.end) if args.end else None
        records = build_records(
            args.influx,
            args.weather,
            local_zone,
            start=start,
            end=end,
        )
        if args.fit_all:
            fit_all(
                records,
                kwp=args.kwp,
                inverter_limit_kw=args.inverter_limit_kw,
                latitude=float(args.latitude),
                longitude=float(args.longitude),
                timezone=args.timezone,
                min_samples=args.min_samples,
                min_gti=args.min_gti,
                pr_min_gti=args.pr_min_gti,
                temperature_bin_c=args.temperature_bin,
                output_dir=args.output_dir,
                model_name=args.model_name,
                min_days=args.min_days,
                solar_available=not args.no_solar,
                heatpump_available=not args.no_heatpump,
                panel_azimuth=args.panel_azimuth,
                panel_tilt=args.panel_tilt,
                solar_shading_model=args.solar_shading_model,
                quiet=args.quiet,
            )
        else:
            fit_and_evaluate(
                records,
                kwp=args.kwp,
                inverter_limit_kw=args.inverter_limit_kw,
                latitude=float(args.latitude),
                longitude=float(args.longitude),
                timezone=args.timezone,
                test_days=args.test_days,
                min_samples=args.min_samples,
                min_gti=args.min_gti,
                pr_min_gti=args.pr_min_gti,
                temperature_bin_c=args.temperature_bin,
                output_dir=args.output_dir,
                solar_available=not args.no_solar,
                heatpump_available=not args.no_heatpump,
                panel_azimuth=args.panel_azimuth,
                panel_tilt=args.panel_tilt,
                solar_shading_model=args.solar_shading_model,
                quiet=args.quiet,
            )
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
