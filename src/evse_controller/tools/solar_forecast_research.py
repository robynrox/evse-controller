#!/usr/bin/env python3
"""Offline research harness for solar forecast inputs and models.

This tool joins hourly measured solar generation with the Open-Meteo
forecast/reanalysis series (including the extended cloud-layer,
terrestrial-radiation and sunshine-duration fields) and evaluates the
current :class:`~evse_controller.forecasting.solar.SolarModel` against:

* a normal held-out period using historical forecast weather;
* the same period using observed/archive weather (an upper bound on weather
  input quality);
* residual correlations with clear-sky index, direct/diffuse fraction,
  cloud layers, terrestrial radiation and sunshine duration.

It does not change live control.  Outputs ``summary.json`` and a tidy
``evaluation.csv`` row per test hour.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from evse_controller.forecasting.solar import SolarSample, fit_solar_model
from evse_controller.solar_position import solar_position
from evse_controller.tools.analyse_weather_components import (
    load_influx,
    load_weather,
)
from evse_controller.utils.config import config


DEFAULT_INFLUX = "data/analysis/influx_analysis.csv.gz"
DEFAULT_WEATHER = "data/analysis/weather_forecast_history.csv.gz"
DEFAULT_OBSERVED_WEATHER = "data/analysis/weather_history.csv.gz"
DEFAULT_OUTPUT = "data/analysis/solar_research"


def _open_output(path: Path, *, mode: str = "w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open(mode, newline="", encoding="utf-8")


def _metrics(
    pairs: Sequence[tuple[float, float]],
) -> dict:
    if not pairs:
        return {"n": 0, "mae_kw": None, "bias_kw": None, "rmse_kw": None}
    errors = [predicted - actual for actual, predicted in pairs]
    return {
        "n": len(errors),
        "mae_kw": round(
            sum(abs(error) for error in errors) / len(errors), 4
        ),
        "bias_kw": round(sum(errors) / len(errors), 4),
        "rmse_kw": round(
            math.sqrt(
                sum(error * error for error in errors) / len(errors)
            ),
            4,
        ),
    }


def _optional(value) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def derive_solar_features(
    when: datetime,
    weather: dict[str, dict[datetime, float]],
    *,
    latitude: float,
    longitude: float,
    panel_azimuth: float,
    panel_tilt: float,
) -> Optional[dict]:
    """Compute geometry, transposition and clear-sky feature values."""
    gti = _optional(
        (weather.get("tilted_irradiance_wm2") or {}).get(when)
    )
    if gti is None:
        return None
    elevation, azimuth = solar_position(when, latitude, longitude)
    ghi = _optional((weather.get("ghi_wm2") or {}).get(when))
    dni = _optional((weather.get("dni_wm2") or {}).get(when))
    dhi = _optional((weather.get("dhi_wm2") or {}).get(when))
    cloud = _optional((weather.get("cloud_cover_pct") or {}).get(when))
    low = _optional(
        (weather.get("cloud_cover_low_pct") or {}).get(when)
    )
    mid = _optional(
        (weather.get("cloud_cover_mid_pct") or {}).get(when)
    )
    high = _optional(
        (weather.get("cloud_cover_high_pct") or {}).get(when)
    )
    terrestrial = _optional(
        (weather.get("terrestrial_radiation_wm2") or {}).get(when)
    )
    sunshine = _optional(
        (weather.get("sunshine_duration_s") or {}).get(when)
    )
    wind = _optional((weather.get("wind_speed_10m_kmh") or {}).get(when))
    temperature = _optional((weather.get("temperature_c") or {}).get(when))
    row = {
        "when": when,
        "elevation_deg": elevation,
        "azimuth_deg": azimuth,
        "gti_wm2": gti,
        "ghi_wm2": ghi,
        "dni_wm2": dni,
        "dhi_wm2": dhi,
        "cloud_cover_pct": cloud,
        "cloud_cover_low_pct": low,
        "cloud_cover_mid_pct": mid,
        "cloud_cover_high_pct": high,
        "terrestrial_radiation_wm2": terrestrial,
        "sunshine_duration_s": sunshine,
        "wind_speed_10m_kmh": wind,
        "temperature_c": temperature,
        "direct_tilted_wm2": None,
        "diffuse_tilted_wm2": None,
        "computed_tilted_wm2": None,
        "clear_sky_ghi_wm2": None,
        "clear_sky_index": None,
        "terrestrial_ratio": None,
        "direct_fraction": None,
        "sunshine_fraction": None,
    }
    if elevation > 0:
        elevation_rad = math.radians(elevation)
        tilt_rad = math.radians(panel_tilt)
        cos_incidence = max(
            0.0,
            math.sin(elevation_rad) * math.cos(tilt_rad)
            + math.cos(elevation_rad)
            * math.sin(tilt_rad)
            * math.cos(math.radians(azimuth - panel_azimuth)),
        )
        if dni is not None and dhi is not None and ghi is not None:
            direct = max(0.0, dni * cos_incidence)
            diffuse = (
                dhi * (1.0 + math.cos(tilt_rad)) / 2.0
                + ghi * 0.2 * (1.0 - math.cos(tilt_rad)) / 2.0
            )
            row["direct_tilted_wm2"] = direct
            row["diffuse_tilted_wm2"] = diffuse
            row["computed_tilted_wm2"] = direct + diffuse
            total = direct + diffuse
            row["direct_fraction"] = (
                direct / total if total > 0 else 0.0
            )
        cos_zenith = math.sin(elevation_rad)
        if cos_zenith > 0:
            clear_ghi = (
                1098.0
                * cos_zenith
                * math.exp(-0.057 / cos_zenith)
            )
            row["clear_sky_ghi_wm2"] = clear_ghi
            if ghi is not None and clear_ghi > 0:
                row["clear_sky_index"] = ghi / clear_ghi
        if terrestrial is not None and terrestrial > 0:
            row["terrestrial_ratio"] = gti / terrestrial
        if sunshine is not None:
            row["sunshine_fraction"] = max(
                0.0, min(1.0, sunshine / 3600.0)
            )
    return row


def build_solar_records(
    influx_path: str | Path,
    weather_path: str | Path,
    local_zone: ZoneInfo,
    *,
    latitude: float,
    longitude: float,
    panel_azimuth: float,
    panel_tilt: float,
) -> list[dict]:
    influx, _ = load_influx(influx_path, slot_minutes=60)
    weather, _ = load_weather(weather_path, local_zone)
    solar = {
        hour: max(0.0, -value) / 1000.0
        for hour, value in (influx.get("solar") or {}).items()
    }
    gti = weather.get("tilted_irradiance_wm2") or {}
    records = []
    for when in sorted(set(solar) & set(gti)):
        features = derive_solar_features(
            when,
            weather,
            latitude=latitude,
            longitude=longitude,
            panel_azimuth=panel_azimuth,
            panel_tilt=panel_tilt,
        )
        if features is None:
            continue
        features["actual_kw"] = solar[when]
        records.append(features)
    return records


def _test_subset(rows: Sequence[dict]) -> dict[str, list[dict]]:
    return {
        "all": list(rows),
        "daytime": [
            row for row in rows if row["elevation_deg"] > 0
        ],
        "gti_ge_100": [
            row
            for row in rows
            if row["gti_wm2"] is not None and row["gti_wm2"] >= 100
        ],
        "gti_ge_300": [
            row
            for row in rows
            if row["gti_wm2"] is not None and row["gti_wm2"] >= 300
        ],
    }


def _metrics_for_rows(
    rows: Sequence[dict],
    model,
    *,
    gti_key: str = "gti_wm2",
) -> dict:
    pairs = [
        (row["actual_kw"], model.predict(row["when"], row[gti_key]))
        for row in rows
        if row.get(gti_key) is not None
    ]
    return _metrics(pairs)


def _residual_correlations(
    rows: Sequence[dict], model
) -> dict:
    daytime = [
        row
        for row in rows
        if row.get("gti_wm2") is not None
        and row["gti_wm2"] >= 100
        and row["actual_kw"] > 0
    ]
    if not daytime:
        return {}
    residuals = [
        row["actual_kw"] - model.predict(row["when"], row["gti_wm2"])
        for row in daytime
    ]
    keys = (
        "clear_sky_index",
        "clear_sky_ghi_wm2",
        "direct_fraction",
        "direct_tilted_wm2",
        "diffuse_tilted_wm2",
        "gti_wm2",
        "ghi_wm2",
        "dni_wm2",
        "cloud_cover_pct",
        "cloud_cover_low_pct",
        "cloud_cover_mid_pct",
        "cloud_cover_high_pct",
        "terrestrial_radiation_wm2",
        "terrestrial_ratio",
        "sunshine_fraction",
        "wind_speed_10m_kmh",
        "temperature_c",
        "elevation_deg",
    )
    correlations = {}
    for key in keys:
        pairs = [
            (row[key], residual)
            for row, residual in zip(daytime, residuals)
            if row.get(key) is not None
        ]
        if len(pairs) < 3:
            correlations[key] = None
            continue
        xs = [pair[0] for pair in pairs]
        ys = [pair[1] for pair in pairs]
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        denominator = math.sqrt(
            sum((value - mean_x) ** 2 for value in xs)
            * sum((value - mean_y) ** 2 for value in ys)
        )
        correlations[key] = (
            round(
                sum(
                    (x - mean_x) * (y - mean_y)
                    for x, y in zip(xs, ys)
                )
                / denominator,
                4,
            )
            if denominator > 0
            else None
        )
    return correlations


def _fit_and_evaluate(
    train_rows: Sequence[dict],
    test_rows: Sequence[dict],
    *,
    kwp: float,
    latitude: float,
    longitude: float,
    inverter_limit_kw: Optional[float],
    min_samples: int,
    min_gti: float,
    pr_min_gti: float,
    performance_percentile: float,
    gti_key: str = "gti_wm2",
) -> dict:
    train = [
        SolarSample(
            when=row["when"],
            gti_wm2=row[gti_key],
            actual_kw=row["actual_kw"],
        )
        for row in train_rows
        if row.get(gti_key) is not None
    ]
    if not train:
        raise ValueError("No training solar samples")
    model = fit_solar_model(
        train,
        kwp=kwp,
        latitude=latitude,
        longitude=longitude,
        inverter_limit_kw=inverter_limit_kw,
        min_samples=min_samples,
        min_gti=min_gti,
        pr_min_gti=pr_min_gti,
        performance_percentile=performance_percentile,
    )
    subsets = _test_subset(test_rows)
    result = {
        "performance_ratio": model.performance_ratio,
        "shading_bins": len(model.shading),
        "samples": len(train),
        "metrics": {
            name: _metrics_for_rows(rows, model, gti_key=gti_key)
            for name, rows in subsets.items()
        },
        "residual_correlations": _residual_correlations(
            test_rows, model
        ),
    }
    return result, model


def run_research(
    influx_path: str | Path,
    forecast_weather_path: str | Path,
    observed_weather_path: Optional[str | Path],
    output_dir: str | Path,
    *,
    local_zone: ZoneInfo,
    kwp: float,
    latitude: float,
    longitude: float,
    panel_azimuth: float,
    panel_tilt: float,
    inverter_limit_kw: Optional[float],
    test_days: int,
    min_samples: int,
    min_gti: float,
    pr_min_gti: float,
    performance_percentile: float,
    quiet: bool = False,
) -> dict:
    forecast = build_solar_records(
        influx_path,
        forecast_weather_path,
        local_zone,
        latitude=latitude,
        longitude=longitude,
        panel_azimuth=panel_azimuth,
        panel_tilt=panel_tilt,
    )
    if not forecast:
        raise ValueError("No overlapping solar/weather records")
    latest = max(row["when"] for row in forecast)
    test_end = latest
    test_start = test_end - timedelta(days=max(1, test_days) - 1)
    train_rows = [row for row in forecast if row["when"] < test_start]
    test_rows = [
        row for row in forecast if test_start <= row["when"] <= test_end
    ]
    if not train_rows or not test_rows:
        raise ValueError("Not enough solar records for the chosen holdout")
    models: dict[str, dict] = {}
    forecast_result, forecast_model = _fit_and_evaluate(
        train_rows,
        test_rows,
        kwp=kwp,
        latitude=latitude,
        longitude=longitude,
        inverter_limit_kw=inverter_limit_kw,
        min_samples=min_samples,
        min_gti=min_gti,
        pr_min_gti=pr_min_gti,
        performance_percentile=performance_percentile,
    )
    models["forecast_weather"] = forecast_result
    observed_result = None
    observed_model = None
    if observed_weather_path:
        observed = build_solar_records(
            influx_path,
            observed_weather_path,
            local_zone,
            latitude=latitude,
            longitude=longitude,
            panel_azimuth=panel_azimuth,
            panel_tilt=panel_tilt,
        )
        obs_by_time = {row["when"]: row for row in observed}
        observed_test_rows = []
        for row in test_rows:
            other = obs_by_time.get(row["when"])
            if other is None:
                continue
            merged = dict(row)
            merged["observed_gti_wm2"] = other["gti_wm2"]
            observed_test_rows.append(merged)
        observed_train_rows = []
        for row in train_rows:
            other = obs_by_time.get(row["when"])
            if other is None:
                continue
            merged = dict(row)
            merged["observed_gti_wm2"] = other["gti_wm2"]
            observed_train_rows.append(merged)
        if observed_test_rows and observed_train_rows:
            observed_result, observed_model = _fit_and_evaluate(
                observed_train_rows,
                observed_test_rows,
                kwp=kwp,
                latitude=latitude,
                longitude=longitude,
                inverter_limit_kw=inverter_limit_kw,
                min_samples=min_samples,
                min_gti=min_gti,
                pr_min_gti=pr_min_gti,
                performance_percentile=performance_percentile,
                gti_key="observed_gti_wm2",
            )
            models["observed_weather"] = observed_result
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    summary = {
        "settings": {
            "timezone": getattr(local_zone, "key", str(local_zone)),
            "kwp": kwp,
            "inverter_limit_kw": inverter_limit_kw,
            "latitude": latitude,
            "longitude": longitude,
            "panel_azimuth": panel_azimuth,
            "panel_tilt": panel_tilt,
            "test_days": test_days,
            "test_start": test_start.isoformat(),
            "test_end": test_end.isoformat(),
            "performance_percentile": performance_percentile,
        },
        "records": len(forecast),
        "train_records": len(train_rows),
        "test_records": len(test_rows),
        "models": models,
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    with _open_output(output / "evaluation.csv") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "timestamp",
                "actual_kw",
                "forecast_gti_wm2",
                "forecast_kw",
                "observed_gti_wm2",
                "observed_kw",
                "elevation_deg",
                "direct_fraction",
                "clear_sky_index",
                "cloud_cover_pct",
                "cloud_cover_low_pct",
                "cloud_cover_high_pct",
            ]
        )
        for row in test_rows:
            observed_gti = row.get("observed_gti_wm2")
            observed_kw = (
                observed_model.predict(row["when"], observed_gti)
                if observed_model is not None
                and observed_gti is not None
                else None
            )
            writer.writerow(
                [
                    row["when"].isoformat(),
                    round(row["actual_kw"], 5),
                    row["gti_wm2"],
                    round(
                        forecast_model.predict(
                            row["when"], row["gti_wm2"]
                        ),
                        5,
                    ),
                    observed_gti,
                    None if observed_kw is None else round(observed_kw, 5),
                    round(row["elevation_deg"], 2),
                    (
                        None
                        if row["direct_fraction"] is None
                        else round(row["direct_fraction"], 4)
                    ),
                    (
                        None
                        if row["clear_sky_index"] is None
                        else round(row["clear_sky_index"], 4)
                    ),
                    row["cloud_cover_pct"],
                    row["cloud_cover_low_pct"],
                    row["cloud_cover_high_pct"],
                ]
            )
    if not quiet:
        for name, result in models.items():
            print(name, json.dumps(result["metrics"], sort_keys=True))
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Evaluate solar forecast accuracy with forecast versus "
            "observed weather and solar-feature diagnostics."
        )
    )
    parser.add_argument("--influx", default=DEFAULT_INFLUX)
    parser.add_argument("--weather", default=DEFAULT_WEATHER)
    parser.add_argument(
        "--observed-weather", default=DEFAULT_OBSERVED_WEATHER
    )
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT)
    parser.add_argument("--timezone", default="Europe/London")
    parser.add_argument("--test-days", type=int, default=60)
    parser.add_argument("--kwp", type=float, default=None)
    parser.add_argument(
        "--inverter-limit-kw", type=float, default=None
    )
    parser.add_argument("--latitude", type=float, default=None)
    parser.add_argument("--longitude", type=float, default=None)
    parser.add_argument("--panel-azimuth", type=float, default=None)
    parser.add_argument("--panel-tilt", type=float, default=None)
    parser.add_argument("--min-samples", type=int, default=5)
    parser.add_argument("--min-gti", type=float, default=100.0)
    parser.add_argument("--pr-min-gti", type=float, default=700.0)
    parser.add_argument(
        "--performance-percentile", type=float, default=0.9
    )
    parser.add_argument("--quiet", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        zone = ZoneInfo(args.timezone)
    except ZoneInfoNotFoundError:
        print(
            f"error: unknown timezone {args.timezone!r}", file=sys.stderr
        )
        return 2
    kwp = args.kwp if args.kwp is not None else config.WEATHER_ARRAY_KWP
    latitude = (
        args.latitude
        if args.latitude is not None
        else config.WEATHER_LATITUDE
    )
    longitude = (
        args.longitude
        if args.longitude is not None
        else config.WEATHER_LONGITUDE
    )
    azimuth = (
        args.panel_azimuth
        if args.panel_azimuth is not None
        else config.WEATHER_PANEL_AZIMUTH
    )
    tilt = (
        args.panel_tilt
        if args.panel_tilt is not None
        else config.WEATHER_PANEL_TILT
    )
    inverter_limit = (
        args.inverter_limit_kw
        if args.inverter_limit_kw is not None
        else config.WEATHER_INVERTER_LIMIT_KW
    )
    missing = [
        name
        for name, value in (
            ("kwp", kwp),
            ("latitude", latitude),
            ("longitude", longitude),
            ("panel-azimuth", azimuth),
            ("panel-tilt", tilt),
        )
        if value is None
    ]
    if missing:
        print(
            "error: missing geometry/size values: " + ", ".join(missing),
            file=sys.stderr,
        )
        return 2
    try:
        run_research(
            args.influx,
            args.weather,
            args.observed_weather,
            args.output_dir,
            local_zone=zone,
            kwp=float(kwp),
            latitude=float(latitude),
            longitude=float(longitude),
            panel_azimuth=float(azimuth),
            panel_tilt=float(tilt),
            inverter_limit_kw=(
                None
                if inverter_limit is None
                else float(inverter_limit)
            ),
            test_days=args.test_days,
            min_samples=args.min_samples,
            min_gti=args.min_gti,
            pr_min_gti=args.pr_min_gti,
            performance_percentile=args.performance_percentile,
            quiet=args.quiet,
        )
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
