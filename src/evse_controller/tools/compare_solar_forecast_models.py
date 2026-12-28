#!/usr/bin/env python3
"""Compare Open-Meteo solar forecast models at fixed lead times.

The tool fetches cached fixed-lead forecasts from Open-Meteo's Previous Runs
API for one or more models, optionally averages blends of those models, and
evaluates them against measured solar generation and observed archive weather.

Solar calibration mirrors the component model: for each candidate and lead,
the model is fitted leave-one-month-out with the selected solar shading mode
(scalar or direct_diffuse) and evaluated on the held-out month.  Multi-model
candidates average available hourly fields in the same way as the live
multi-model weather client.

Example::

    python -m evse_controller.tools.compare_solar_forecast_models \\
        --candidate best_match \\
        --candidate ecmwf_aifs025_single \\
        --candidate ecmwf_aifs025_single+ecmwf_ifs025+icon_seamless \\
        --output-dir data/analysis/solar_forecast_model_comparison
"""

from __future__ import annotations

import argparse
import calendar
import csv
import json
import math
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

from evse_controller.forecasting.solar import SolarSample, fit_solar_model
from evse_controller.tools.analyse_weather_components import (
    load_influx,
    load_weather,
    parse_day,
)
from evse_controller.utils.config import config


PREVIOUS_RUNS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
DEFAULT_INFLUX = "data/analysis/influx_analysis.csv.gz"
DEFAULT_OBSERVED_WEATHER = "data/analysis/weather_history.csv.gz"
DEFAULT_OUTPUT = "data/analysis/solar_forecast_model_comparison"
DEFAULT_CANDIDATES = (
    "best_match",
    "ecmwf_aifs025_single",
    "ecmwf_ifs025",
    "icon_seamless",
    "ecmwf_aifs025_single+ecmwf_ifs025+icon_seamless",
)
DEFAULT_LEADS = (1, 2)
FIELDS = {
    "gti_wm2": "global_tilted_irradiance",
    "dni_wm2": "direct_normal_irradiance",
    "ghi_wm2": "shortwave_radiation",
    "dhi_wm2": "diffuse_radiation",
}
CACHE_VERSION = 1


def _api_azimuth(compass_azimuth: float) -> float:
    value = float(compass_azimuth) - 180.0
    while value < -180.0:
        value += 360.0
    while value > 180.0:
        value -= 360.0
    return value


def parse_leads(value: Optional[str]) -> tuple[int, ...]:
    """Parse ``1,2`` or ``day1,previous_day2`` into previous-run days."""
    if value is None or not str(value).strip():
        return DEFAULT_LEADS
    leads = []
    for token in str(value).split(","):
        text = token.strip().lower()
        if not text:
            continue
        for prefix in ("previous_day", "day"):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        try:
            lead = int(text)
        except ValueError:
            raise ValueError(
                f"Invalid lead {token!r}; expected 1, 2, day1 or previous_day1"
            ) from None
        if lead <= 0:
            raise ValueError(f"Lead must be positive: {token!r}")
        if lead not in leads:
            leads.append(lead)
    if not leads:
        raise ValueError("At least one lead is required")
    return tuple(sorted(leads))


def parse_candidates(
    values: Optional[Sequence[str]],
) -> tuple[tuple[str, ...], ...]:
    """Parse repeated candidate specs; ``+`` separates a model blend."""
    raw = list(DEFAULT_CANDIDATES if values is None else values)
    candidates = []
    seen = set()
    for item in raw:
        parts = tuple(
            sorted(
                {
                    part.strip()
                    for part in str(item).replace(",", "+").split("+")
                    if part.strip()
                }
            )
        )
        if not parts:
            continue
        display = "+".join(parts)
        if display in seen:
            continue
        seen.add(display)
        candidates.append(parts)
    if not candidates:
        raise ValueError("At least one candidate model is required")
    return tuple(candidates)


class PreviousRunsClient:
    """Minimal Open-Meteo Previous Runs API client."""

    def __init__(
        self,
        *,
        url: str = PREVIOUS_RUNS_URL,
        session=None,
        timeout: float = 60.0,
    ):
        self.url = url
        self._session = session or requests.Session()
        self.timeout = float(timeout)

    def fetch_range(
        self,
        start: date,
        end: date,
        *,
        model: str,
        leads: Sequence[int],
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        panel_azimuth: Optional[float] = None,
        panel_tilt: Optional[float] = None,
    ) -> dict:
        if start > end:
            raise ValueError("start must not be after end")
        variable_names = []
        for lead in leads:
            suffix = f"_previous_day{int(lead)}"
            variable_names.extend(
                f"{variable}{suffix}" for variable in FIELDS.values()
            )
        resolved_latitude = (
            config.WEATHER_LATITUDE if latitude is None else latitude
        )
        resolved_longitude = (
            config.WEATHER_LONGITUDE if longitude is None else longitude
        )
        resolved_azimuth = (
            config.WEATHER_PANEL_AZIMUTH
            if panel_azimuth is None
            else panel_azimuth
        )
        resolved_tilt = (
            config.WEATHER_PANEL_TILT if panel_tilt is None else panel_tilt
        )
        params = {
            "latitude": resolved_latitude,
            "longitude": resolved_longitude,
            "hourly": ",".join(variable_names),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "timezone": "auto",
            "tilt": resolved_tilt,
            "azimuth": _api_azimuth(resolved_azimuth),
            "models": model,
        }
        response = self._session.get(
            self.url, params=params, timeout=self.timeout
        )
        response.raise_for_status()
        payload = response.json()
        hourly = payload.get("hourly") or {}
        if not isinstance(hourly, dict) or not hourly.get("time"):
            raise ValueError(
                f"Previous Runs API returned no hourly data for {model}"
            )
        missing = [
            name for name in variable_names if name not in hourly
        ]
        if missing:
            raise ValueError(
                "Previous Runs API response is missing variables for "
                f"{model}: {', '.join(missing)}"
            )
        return hourly


def cache_path(cache_dir: str | Path, model: str) -> Path:
    return Path(cache_dir).expanduser() / f"{model}.json"


def _cache_geometry(
    latitude: float,
    longitude: float,
    panel_azimuth: float,
    panel_tilt: float,
) -> dict:
    return {
        "latitude": float(latitude),
        "longitude": float(longitude),
        "panel_azimuth": float(panel_azimuth),
        "panel_tilt": float(panel_tilt),
    }


def _geometry_matches(payload: Mapping, geometry: Mapping) -> bool:
    try:
        for key, expected in geometry.items():
            if abs(float(payload[key]) - float(expected)) > 1e-6:
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def _month_ranges(start: date, end: date):
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        last_day = calendar.monthrange(cursor.year, cursor.month)[1]
        month_end = date(cursor.year, cursor.month, last_day)
        yield (
            f"{cursor.year:04d}-{cursor.month:02d}",
            max(start, cursor),
            min(end, month_end),
        )
        if cursor.month == 12:
            cursor = date(cursor.year + 1, 1, 1)
        else:
            cursor = date(cursor.year, cursor.month + 1, 1)


def _required_hourly_keys(leads: Sequence[int]) -> list[str]:
    return [
        f"{variable}_previous_day{int(lead)}"
        for lead in leads
        for variable in FIELDS.values()
    ]


def _chunk_covers(chunk: Mapping, start: date, end: date) -> bool:
    try:
        cached_start = date.fromisoformat(str(chunk["start"]))
        cached_end = date.fromisoformat(str(chunk["end"]))
    except (KeyError, TypeError, ValueError):
        return False
    return cached_start <= start and cached_end >= end


def _chunk_has_keys(chunk: Mapping, required: Sequence[str]) -> bool:
    hourly = chunk.get("hourly")
    if not isinstance(hourly, dict) or not hourly.get("time"):
        return False
    return all(key in hourly for key in required)


def load_or_fetch_previous_runs(
    cache_dir: str | Path,
    model: str,
    *,
    start: date,
    end: date,
    latitude: float,
    longitude: float,
    panel_azimuth: float,
    panel_tilt: float,
    leads: Sequence[int],
    client: PreviousRunsClient,
    refresh: bool = False,
) -> dict:
    """Return cached chunks for *model*, fetching any missing month ranges."""
    path = cache_path(cache_dir, model)
    geometry = _cache_geometry(
        latitude, longitude, panel_azimuth, panel_tilt
    )
    chunks: dict = {}
    if path.exists() and not refresh:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            payload = {}
        if (
            isinstance(payload, dict)
            and payload.get("version") == CACHE_VERSION
            and _geometry_matches(payload, geometry)
        ):
            cached_chunks = payload.get("chunks")
            if isinstance(cached_chunks, dict):
                chunks = cached_chunks

    required = _required_hourly_keys(leads)
    changed = False
    for key, month_start, month_end in _month_ranges(start, end):
        chunk = chunks.get(key)
        if (
            not refresh
            and isinstance(chunk, dict)
            and _chunk_covers(chunk, month_start, month_end)
            and _chunk_has_keys(chunk, required)
        ):
            continue
        hourly = client.fetch_range(
            month_start,
            month_end,
            model=model,
            leads=tuple(leads),
            latitude=float(latitude),
            longitude=float(longitude),
            panel_azimuth=float(panel_azimuth),
            panel_tilt=float(panel_tilt),
        )
        chunks[key] = {
            "start": month_start.isoformat(),
            "end": month_end.isoformat(),
            "hourly": hourly,
        }
        changed = True

    if changed or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_VERSION,
            "model": model,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            **geometry,
            "chunks": chunks,
        }
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    return chunks


def parse_previous_runs_maps(
    chunks: Mapping,
    leads: Sequence[int],
    local_zone: ZoneInfo,
) -> dict[int, dict[str, dict[datetime, float]]]:
    """Convert cached raw hourly chunks into UTC maps per lead and field."""
    maps = {
        int(lead): {field: {} for field in FIELDS} for lead in leads
    }
    for chunk in chunks.values():
        hourly = chunk.get("hourly") or {}
        times = hourly.get("time") or []
        for index, text in enumerate(times):
            try:
                when = datetime.fromisoformat(str(text))
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=local_zone)
            utc = when.astimezone(timezone.utc).replace(
                minute=0, second=0, microsecond=0
            )
            for lead in leads:
                suffix = f"_previous_day{int(lead)}"
                for field, variable in FIELDS.items():
                    values = hourly.get(f"{variable}{suffix}")
                    if not isinstance(values, list) or index >= len(values):
                        continue
                    try:
                        value = float(values[index])
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(value):
                        maps[int(lead)][field][utc] = value
    return maps


def combine_candidate_maps(
    base_maps: Mapping[str, dict[int, dict[str, dict[datetime, float]]]],
    parts: Sequence[str],
    leads: Sequence[int],
) -> dict[int, dict[str, dict[datetime, float]]]:
    """Average available model fields for a candidate or blend."""
    if len(parts) == 1:
        return base_maps[parts[0]]
    combined = {
        int(lead): {field: {} for field in FIELDS} for lead in leads
    }
    for lead in leads:
        for field in FIELDS:
            grouped = {}
            for model in parts:
                for when, value in base_maps[model][int(lead)][field].items():
                    grouped.setdefault(when, []).append(value)
            combined[int(lead)][field] = {
                when: sum(values) / len(values)
                for when, values in grouped.items()
            }
    return combined


def _metrics(pairs: Sequence[tuple[float, float]], unit: str) -> dict:
    if not pairs:
        return {
            "n": 0,
            f"mae_{unit}": None,
            f"bias_{unit}": None,
            f"rmse_{unit}": None,
        }
    errors = [predicted - actual for actual, predicted in pairs]
    return {
        "n": len(errors),
        f"mae_{unit}": round(
            sum(abs(error) for error in errors) / len(errors), 4
        ),
        f"bias_{unit}": round(sum(errors) / len(errors), 4),
        f"rmse_{unit}": round(
            math.sqrt(
                sum(error * error for error in errors) / len(errors)
            ),
            4,
        ),
    }


def run_comparison(
    influx_path: str | Path,
    observed_weather_path: str | Path,
    output_dir: str | Path,
    *,
    local_zone: ZoneInfo,
    candidates: Sequence[Sequence[str]],
    leads: Sequence[int],
    cache_dir: str | Path,
    start: Optional[date] = None,
    end: Optional[date] = None,
    latitude: float,
    longitude: float,
    panel_azimuth: float,
    panel_tilt: float,
    kwp: float,
    inverter_limit_kw: Optional[float],
    shading_model: str = "scalar",
    min_samples: int = 5,
    min_gti: float = 100.0,
    pr_min_gti: float = 700.0,
    performance_percentile: float = 0.9,
    high_gti: float = 100.0,
    client: Optional[PreviousRunsClient] = None,
    refresh: bool = False,
    quiet: bool = False,
) -> dict:
    influx, _ = load_influx(influx_path, slot_minutes=60)
    observed, _ = load_weather(observed_weather_path, local_zone)
    solar = {
        when: max(0.0, -value) / 1000.0
        for when, value in (influx.get("solar") or {}).items()
    }
    observed_gti = observed.get("tilted_irradiance_wm2") or {}
    times = sorted(
        when
        for when in solar
        if observed_gti.get(when) is not None
        and (
            (start is None or when.astimezone(local_zone).date() >= start)
            and (end is None or when.astimezone(local_zone).date() <= end)
        )
    )
    if not times:
        raise ValueError("No overlapping solar and observed weather hours")
    fetch_start = times[0].astimezone(local_zone).date()
    fetch_end = times[-1].astimezone(local_zone).date()
    base_models = sorted({model for parts in candidates for model in parts})
    client = client or PreviousRunsClient()
    base_maps = {}
    for model in base_models:
        chunks = load_or_fetch_previous_runs(
            cache_dir,
            model,
            start=fetch_start,
            end=fetch_end,
            latitude=latitude,
            longitude=longitude,
            panel_azimuth=panel_azimuth,
            panel_tilt=panel_tilt,
            leads=leads,
            client=client,
            refresh=refresh,
        )
        base_maps[model] = parse_previous_runs_maps(
            chunks, leads, local_zone
        )

    results: dict[str, dict] = {}
    evaluation_rows = []
    for parts in candidates:
        display = "+".join(parts)
        candidate_maps = combine_candidate_maps(
            base_maps, parts, leads
        )
        results[display] = {}
        for lead in leads:
            lead_maps = candidate_maps[int(lead)]
            gti_map = lead_maps["gti_wm2"]
            entries = []
            by_month: dict[str, list[SolarSample]] = {}
            for when in times:
                forecast_gti = gti_map.get(when)
                if forecast_gti is None:
                    continue
                sample = SolarSample(
                    when=when,
                    gti_wm2=forecast_gti,
                    actual_kw=solar[when],
                    dni_wm2=lead_maps["dni_wm2"].get(when),
                    ghi_wm2=lead_maps["ghi_wm2"].get(when),
                    dhi_wm2=lead_maps["dhi_wm2"].get(when),
                )
                month = when.astimezone(local_zone).strftime("%Y-%m")
                by_month.setdefault(month, []).append(sample)
                entries.append(
                    (when, solar[when], observed_gti[when], sample, month)
                )
            if not entries:
                results[display][f"day{int(lead)}"] = {
                    "gti": {
                        "all": _metrics([], "wm2"),
                        "high_gti": _metrics([], "wm2"),
                    },
                    "solar": {
                        "all": _metrics([], "kw"),
                        "high_gti": _metrics([], "kw"),
                    },
                    "samples": 0,
                }
                continue
            months = sorted(by_month)
            if len(months) < 2:
                raise ValueError(
                    "Leave-one-month-out calibration needs at least two "
                    f"months of data for {display} day{lead}"
                )
            fits = {}
            for month in months:
                train = [
                    sample
                    for other in months
                    if other != month
                    for sample in by_month[other]
                ]
                fits[month] = fit_solar_model(
                    train,
                    kwp=kwp,
                    latitude=latitude,
                    longitude=longitude,
                    inverter_limit_kw=inverter_limit_kw,
                    min_samples=min_samples,
                    min_gti=min_gti,
                    pr_min_gti=pr_min_gti,
                    performance_percentile=performance_percentile,
                    shading_model=shading_model,
                    panel_azimuth=panel_azimuth,
                    panel_tilt=panel_tilt,
                )
            gti_all = []
            gti_high = []
            solar_all = []
            solar_high = []
            for when, actual_kw, obs_gti, sample, month in entries:
                model = fits[month]
                predicted = model.predict(
                    when,
                    sample.gti_wm2,
                    dni_wm2=sample.dni_wm2,
                    ghi_wm2=sample.ghi_wm2,
                    dhi_wm2=sample.dhi_wm2,
                )
                gti_all.append((obs_gti, sample.gti_wm2))
                solar_all.append((actual_kw, predicted))
                if obs_gti >= high_gti:
                    gti_high.append((obs_gti, sample.gti_wm2))
                    solar_high.append((actual_kw, predicted))
                evaluation_rows.append(
                    [
                        f"day{int(lead)}",
                        display,
                        when.isoformat(),
                        round(obs_gti, 2),
                        round(sample.gti_wm2, 2),
                        round(actual_kw, 5),
                        round(predicted, 5),
                    ]
                )
            results[display][f"day{int(lead)}"] = {
                "gti": {
                    "all": _metrics(gti_all, "wm2"),
                    "high_gti": _metrics(gti_high, "wm2"),
                },
                "solar": {
                    "all": _metrics(solar_all, "kw"),
                    "high_gti": _metrics(solar_high, "kw"),
                },
                "samples": len(entries),
            }

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    summary = {
        "settings": {
            "timezone": getattr(local_zone, "key", str(local_zone)),
            "start": fetch_start.isoformat(),
            "end": fetch_end.isoformat(),
            "base_models": base_models,
            "candidates": ["+".join(parts) for parts in candidates],
            "leads": [int(lead) for lead in leads],
            "kwp": kwp,
            "inverter_limit_kw": inverter_limit_kw,
            "latitude": latitude,
            "longitude": longitude,
            "panel_azimuth": panel_azimuth,
            "panel_tilt": panel_tilt,
            "shading_model": shading_model,
            "min_samples": min_samples,
            "min_gti": min_gti,
            "pr_min_gti": pr_min_gti,
            "performance_percentile": performance_percentile,
            "high_gti": high_gti,
            "calibration": "leave-one-month-out",
        },
        "results": results,
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    with (output / "evaluation.csv").open(
        "w", newline="", encoding="utf-8"
    ) as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "lead",
                "candidate",
                "timestamp",
                "observed_gti_wm2",
                "forecast_gti_wm2",
                "actual_solar_kw",
                "predicted_solar_kw",
            ]
        )
        writer.writerows(evaluation_rows)

    def fmt(value):
        return "-" if value is None else f"{value:.4f}"

    if not quiet:
        for lead in leads:
            key = f"day{int(lead)}"
            print(f"\nLead {key}:")
            print(
                f"{'candidate':45s} {'GTI MAE':>9s} "
                f"{'Solar MAE':>10s} {'Solar RMSE':>11s} "
                f"{'High-GTI MAE':>13s}"
            )
            for parts in candidates:
                display = "+".join(parts)
                item = results[display][key]
                gti_mae = item["gti"]["all"]["mae_wm2"]
                solar_mae = item["solar"]["all"]["mae_kw"]
                solar_rmse = item["solar"]["all"]["rmse_kw"]
                high_mae = item["solar"]["high_gti"]["mae_kw"]
                print(
                    f"{display:45s} {fmt(gti_mae):>9s} "
                    f"{fmt(solar_mae):>10s} {fmt(solar_rmse):>11s} "
                    f"{fmt(high_mae):>13s}"
                )
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compare Open-Meteo solar forecast models at fixed lead times."
        )
    )
    parser.add_argument("--influx", default=DEFAULT_INFLUX)
    parser.add_argument(
        "--observed-weather", default=DEFAULT_OBSERVED_WEATHER
    )
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT)
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--start", help="First date (YYYY-MM-DD)")
    parser.add_argument("--end", help="Last date (YYYY-MM-DD)")
    parser.add_argument("--timezone", default="Europe/London")
    parser.add_argument(
        "--candidate",
        action="append",
        help=(
            "Model or '+' blend, repeatable. Defaults include best_match, "
            "key ECMWF/ICON models and their three-model blend."
        ),
    )
    parser.add_argument(
        "--leads",
        default="1,2",
        help="Comma-separated previous-run day leads (default: 1,2)",
    )
    parser.add_argument("--kwp", type=float, default=None)
    parser.add_argument("--inverter-limit-kw", type=float, default=None)
    parser.add_argument("--latitude", type=float, default=None)
    parser.add_argument("--longitude", type=float, default=None)
    parser.add_argument("--panel-azimuth", type=float, default=None)
    parser.add_argument("--panel-tilt", type=float, default=None)
    parser.add_argument(
        "--shading-model",
        choices=("scalar", "direct_diffuse"),
        default=None,
    )
    parser.add_argument("--min-samples", type=int, default=5)
    parser.add_argument("--min-gti", type=float, default=100.0)
    parser.add_argument("--pr-min-gti", type=float, default=700.0)
    parser.add_argument(
        "--performance-percentile", type=float, default=0.9
    )
    parser.add_argument("--high-gti", type=float, default=100.0)
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Refetch cached previous-run months",
    )
    parser.add_argument("--quiet", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        zone = ZoneInfo(args.timezone)
        leads = parse_leads(args.leads)
        candidates = parse_candidates(args.candidate)
        start = parse_day(args.start) if args.start else None
        end = parse_day(args.end) if args.end else None
        if start is not None and end is not None and start > end:
            raise ValueError("start must not be after end")
    except (ValueError, ZoneInfoNotFoundError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    kwp = (
        args.kwp if args.kwp is not None else config.WEATHER_ARRAY_KWP
    )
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
    shading_model = (
        args.shading_model
        if args.shading_model is not None
        else config.WEATHER_SOLAR_SHADING_MODEL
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
    cache_dir = args.cache_dir or str(config.WEATHER_PREVIOUS_RUNS_DIR)
    try:
        run_comparison(
            args.influx,
            args.observed_weather,
            args.output_dir,
            local_zone=zone,
            candidates=candidates,
            leads=leads,
            cache_dir=cache_dir,
            start=start,
            end=end,
            latitude=float(latitude),
            longitude=float(longitude),
            panel_azimuth=float(azimuth),
            panel_tilt=float(tilt),
            kwp=float(kwp),
            inverter_limit_kw=(
                None
                if inverter_limit is None
                else float(inverter_limit)
            ),
            shading_model=shading_model,
            min_samples=args.min_samples,
            min_gti=args.min_gti,
            pr_min_gti=args.pr_min_gti,
            performance_percentile=args.performance_percentile,
            high_gti=args.high_gti,
            refresh=args.refresh,
            quiet=args.quiet,
        )
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
