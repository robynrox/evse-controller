#!/usr/bin/env python3
"""Worker process for the daily live component-model fit.

The scheduler writes a job spec, then launches this module at low OS priority.
The worker refreshes the analysis data, checks the minimum measured history,
fits the component model on every record and atomically replaces
``live_model.json``.  A failure leaves the previous model untouched.
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfo

from evse_controller.utils.logging_config import warning


JOB_FILE = "job.json"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _temp_csv(path: Path) -> Path:
    """A gzip-compatible temporary path next to *path*."""
    return path.with_suffix(path.suffix + ".tmp.gz")


def _fit_histogram_model(
    job: dict,
    source: str,
    influx_path: Path,
    weather_path: Path,
):
    """Build the optional heat-pump histogram payload and status."""
    if not bool(job.get("heatpump_histogram_enabled", False)):
        return None, {"status": "disabled"}
    if not bool(job.get("heatpump_available", True)):
        return None, {
            "status": "skipped",
            "reason": "heat pump monitoring is not enabled",
        }
    from evse_controller.forecasting.heatpump_histogram import (
        HeatPumpSchedule,
        HistogramForecastParams,
        fit_heatpump_histogram,
    )
    from evse_controller.forecasting.histogram_history import (
        load_influx_observations,
        load_profile_observations,
    )

    schedule = HeatPumpSchedule.from_config(
        job.get("heatpump_schedule") or {}
    )
    if not schedule.configured:
        return None, {
            "status": "skipped",
            "reason": "no heat-pump schedule windows configured",
        }
    timezone_name = str(job.get("timezone", "Europe/London"))
    trailing_hours = 24
    if source == "influx":
        observations = load_influx_observations(
            influx_path,
            weather_path,
            schedule,
            timezone_name=timezone_name,
            trailing_hours=trailing_hours,
        )
        regime_mode = "sample"
    elif source == "daily_reports":
        profile_dir = job.get("load_profile_dir")
        if not profile_dir:
            from evse_controller.utils.config import config

            profile_dir = str(config.LOAD_PROFILE_DIR)
        observations = load_profile_observations(
            profile_dir,
            weather_path,
            schedule,
            series_key=job.get("heatpump_series_key"),
            timezone_name=timezone_name,
            trailing_hours=trailing_hours,
            regime_mode="dominant",
        )
        regime_mode = "dominant"
    else:
        return None, {
            "status": "skipped",
            "reason": f"unsupported source {source!r}",
        }
    local_zone = ZoneInfo(timezone_name)
    today = datetime.now(local_zone).date()
    observations = [
        observation
        for observation in observations
        if observation.when.astimezone(local_zone).date() < today
    ]
    if not observations:
        return None, {
            "status": "skipped",
            "reason": "no complete heat-pump history days",
        }
    params = HistogramForecastParams(regime_mode=regime_mode)
    model = fit_heatpump_histogram(
        observations,
        schedule,
        timezone=timezone_name,
        params=params,
    )
    payload = model.to_dict()
    status = {
        "status": "complete",
        "selected_window_days": model.selected_window_days,
        "scheduled_window_days": model.scheduled_window_days,
        "validation": model.validation,
        "observations": len(observations),
        "source_entries": sum(
            len(entries) for entries in model.sources.values()
        ),
        "payload_bytes": len(
            json.dumps(payload, separators=(",", ":"))
        ),
        "regime_mode": regime_mode,
    }
    return payload, status


def _refresh_observed_weather_archive(
    job: dict,
    fetch_main,
    start: date,
    end: date,
) -> Optional[str]:
    """Refresh the observed/reanalysis weather CSV used by reports.

    This is a best-effort companion to the forecast refresh: the diagnostics
    pages use the archive for model replay and observed weather, but a failed
    archive download must not fail the live-model fit or discard the previous
    archive.  Returns an error message when it was not refreshed.
    """
    raw_path = job.get("archive_weather_path")
    if not raw_path:
        return None
    path = Path(str(raw_path)).expanduser()
    temporary = _temp_csv(path)
    if end < start:
        return None
    try:
        code = fetch_main(
            [
                "--source",
                "archive",
                "--start",
                start.isoformat(),
                "--end",
                end.isoformat(),
                "--latitude",
                str(job["latitude"]),
                "--longitude",
                str(job["longitude"]),
                "--panel-azimuth",
                str(job["panel_azimuth"]),
                "--panel-tilt",
                str(job["panel_tilt"]),
                "--output",
                str(temporary),
                "--quiet",
            ]
        )
        if temporary.exists() and temporary.stat().st_size > 0:
            os.replace(temporary, path)
        elif code == 0:
            return "archive weather refresh wrote no output"
        if code != 0:
            # fetch_weather_history returns 1 when some days are still missing
            # even though it wrote the available days; keep any good output.
            return f"archive weather refresh exit code {code}"
        return None
    except Exception as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        return f"{type(exc).__name__}: {exc}"


def _fit_vehicle_model(job: dict, today: Optional[date] = None) -> dict:
    """Incrementally fit the active vehicle's SoC/energy model.

    Battery telemetry is independent of the solar/heat-pump history, so a
    failure here is reported in the job summary without failing the component
    model update.
    """
    if not bool(job.get("vehicle_model_fit_enabled", True)):
        return {"status": "disabled"}
    from evse_controller.utils.config import config
    from evse_controller.vehicle_model_fit import (
        VehicleModelStore,
        initial_model_from_profile,
        last_processed_day,
        load_telemetry_days,
        new_model_state,
        process_day,
    )
    from evse_controller.vehicle_profiles import VehicleProfileStore

    telemetry_dir = Path(
        job.get("battery_telemetry_dir")
        or config.BATTERY_TELEMETRY_DIR
    ).expanduser()
    models_dir = Path(
        job.get("vehicle_models_dir")
        or config.VEHICLE_MODELS_DIR
    ).expanduser()
    vehicles_file = job.get("vehicles_file") or config.VEHICLE_PROFILES_FILE
    profile_store = VehicleProfileStore(Path(vehicles_file).expanduser())
    profile = profile_store.current_profile()
    vehicle_id = str(profile.get("id") or "legacy")
    store = VehicleModelStore(models_dir)
    state = store.load(vehicle_id)
    if not isinstance(state, dict) or not isinstance(
        state.get("active"), dict
    ):
        state = new_model_state(profile)
    elif not isinstance(state.get("candidate"), dict):
        state["candidate"] = initial_model_from_profile(profile)
    state["vehicle_id"] = vehicle_id

    if today is None:
        local_zone = ZoneInfo(str(job.get("timezone", "Europe/London")))
        today = datetime.now(local_zone).date()
    end_day = today - timedelta(days=1)
    days = load_telemetry_days(
        telemetry_dir,
        profile,
        end_day=end_day,
    )
    previous_day = last_processed_day(state)
    new_days = [
        day
        for day in days
        if previous_day is None or day.day > previous_day
    ]
    if not new_days:
        return {
            "status": "skipped",
            "vehicle_id": vehicle_id,
            "reason": "no new complete battery telemetry days",
            "days_available": len(days),
            "last_processed_day": (
                previous_day.isoformat() if previous_day else None
            ),
        }

    events = []
    for day in new_days:
        state, result = process_day(state, profile, day)
        events.append(result)
    store.save(state)
    last_day = last_processed_day(state)
    return {
        "status": "complete",
        "vehicle_id": vehicle_id,
        "days_available": len(days),
        "days_processed": len(new_days),
        "transitions": sum(len(day.transitions) for day in new_days),
        "segments": sum(len(day.segments) for day in new_days),
        "candidate_updates": int(state.get("updates", 0)),
        "last_fit_day": state.get("last_fit_day"),
        "last_processed_day": (
            last_day.isoformat() if last_day else None
        ),
        "promotions": len(state.get("promotions") or []),
        "promoted_days": [
            event.get("day")
            for event in events
            if event.get("promoted")
        ],
        "active_capacity_wh_per_percent": list(
            (state.get("active") or {}).get("capacity_wh_per_percent")
            or []
        ),
    }


def run_job(job_dir: Path) -> int:
    job_path = job_dir / JOB_FILE
    job = _read_json(job_path)
    job["status"] = "running"
    job["started_at"] = datetime.now(timezone.utc).isoformat()
    job["pid"] = os.getpid()
    job["error"] = None
    _write_json(job_path, job)

    started = time.perf_counter()
    influx_path = Path(job["influx_path"]).expanduser()
    weather_path = Path(job["weather_path"]).expanduser()
    model_path = Path(job["model_path"]).expanduser()
    influx_tmp = _temp_csv(influx_path)
    weather_tmp = _temp_csv(weather_path)
    model_tmp = model_path.with_suffix(model_path.suffix + ".tmp")
    today = date.today()
    start = today - timedelta(days=int(job["history_days"]))
    source = str(job.get("source") or "influx")
    job["source"] = source
    forecast_model = str(
        job.get("forecast_model") or "best_match"
    ).strip() or "best_match"
    job["forecast_model"] = forecast_model
    solar_shading_model = str(
        job.get("solar_shading_model") or "scalar"
    ).strip().lower()
    if solar_shading_model not in ("scalar", "direct_diffuse"):
        solar_shading_model = "scalar"
    job["solar_shading_model"] = solar_shading_model
    solar_available = bool(job.get("solar_available", True))
    heatpump_available = bool(job.get("heatpump_available", True))

    try:
        from evse_controller.tools.fetch_weather_history import main as fetch_main
        from evse_controller.tools.evaluate_net_grid_forecast import (
            build_records,
            build_records_from_daily_reports,
            fit_all,
        )

        weather_code = fetch_main(
            [
                "--source",
                "historical-forecast",
                "--start",
                start.isoformat(),
                "--end",
                today.isoformat(),
                "--latitude",
                str(job["latitude"]),
                "--longitude",
                str(job["longitude"]),
                "--panel-azimuth",
                str(job["panel_azimuth"]),
                "--panel-tilt",
                str(job["panel_tilt"]),
                "--model",
                forecast_model,
                "--output",
                str(weather_tmp),
                "--quiet",
            ]
        )
        if weather_code != 0:
            raise RuntimeError(
                f"weather refresh failed with exit code {weather_code}"
            )
        job["archive_weather_error"] = _refresh_observed_weather_archive(
            job,
            fetch_main,
            start,
            today - timedelta(days=1),
        )
        if job["archive_weather_error"]:
            warning(
                "LIVE MODEL: Observed weather archive was not refreshed: "
                f"{job['archive_weather_error']}"
            )

        local_zone = ZoneInfo(str(job["timezone"]))
        if source == "influx":
            from evse_controller.tools.export_influxdb_range import (
                main as export_main,
            )

            influx_code = export_main(
                [
                    "--start",
                    start.isoformat(),
                    "--end",
                    today.isoformat(),
                    "--resolution",
                    "5m",
                    "--fields",
                    "solar,heatpump,grid,evse",
                    "--output",
                    str(influx_tmp),
                    "--quiet",
                ]
            )
            if influx_code != 0:
                raise RuntimeError(
                    f"Influx refresh failed with exit code {influx_code}"
                )
            records = build_records(influx_tmp, weather_tmp, local_zone)
        elif source == "daily_reports":
            records = build_records_from_daily_reports(
                job["daily_report_dir"],
                weather_tmp,
                local_zone,
                solar_available=solar_available,
                heatpump_available=heatpump_available,
            )
        else:
            raise ValueError(f"Unknown live-model source: {source!r}")
        # The current local day is incomplete; fit only on complete historic
        # days so a partial morning cannot count towards the minimum history.
        records = [
            record
            for record in records
            if record.when.astimezone(local_zone).date() < today
        ]
        # The refreshed data is valid even if there is not enough history to
        # fit a model yet, so keep it for the next attempt.
        if source == "influx":
            os.replace(influx_tmp, influx_path)
        os.replace(weather_tmp, weather_path)
        measured_days = {
            record.when.astimezone(local_zone).date()
            for record in records
        }
        min_days = max(1, int(job["min_days"]))
        if len(measured_days) < min_days:
            job["status"] = "skipped"
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            job["error"] = (
                f"Only {len(measured_days)} measured day(s); need at least "
                f"{min_days}"
            )
            job["summary"] = {
                "source": source,
                "measured_days": len(measured_days),
                "min_days": min_days,
            }
            _write_json(job_path, job)
            return 0

        histogram_payload = None
        histogram_status: dict = {"status": "disabled"}
        if bool(job.get("heatpump_histogram_enabled", False)):
            try:
                histogram_payload, histogram_status = (
                    _fit_histogram_model(
                        job,
                        source,
                        influx_path,
                        weather_path,
                    )
                )
            except Exception as exc:
                histogram_status = {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
        try:
            solar_bias_window_days = int(
                job.get("solar_bias_window_days", 14)
            )
        except (TypeError, ValueError):
            solar_bias_window_days = 14
        try:
            solar_bias_regularization_kw = float(
                job.get("solar_bias_regularization_kw", 0.05)
            )
        except (TypeError, ValueError):
            solar_bias_regularization_kw = 0.05
        try:
            solar_bias_min_days = int(
                job.get("solar_bias_min_days", 3)
            )
        except (TypeError, ValueError):
            solar_bias_min_days = 3
        summary = fit_all(
            records,
            kwp=float(job["kwp"]),
            inverter_limit_kw=(
                None
                if job.get("inverter_limit_kw") is None
                else float(job["inverter_limit_kw"])
            ),
            latitude=float(job["latitude"]),
            longitude=float(job["longitude"]),
            panel_azimuth=float(job["panel_azimuth"]),
            panel_tilt=float(job["panel_tilt"]),
            solar_shading_model=solar_shading_model,
            solar_bias_window_days=solar_bias_window_days,
            solar_bias_regularization_kw=(
                solar_bias_regularization_kw
            ),
            solar_bias_min_days=solar_bias_min_days,
            timezone=str(job["timezone"]),
            min_samples=int(job["min_samples"]),
            min_gti=float(job["min_gti"]),
            pr_min_gti=float(job["pr_min_gti"]),
            temperature_bin_c=float(job["temperature_bin_c"]),
            output_dir=model_path.parent,
            model_name=model_tmp.name,
            min_days=min_days,
            solar_available=solar_available,
            heatpump_available=heatpump_available,
            heatpump_histogram_model=histogram_payload,
            quiet=True,
        )
        os.replace(model_tmp, model_path)
        try:
            vehicle_status = _fit_vehicle_model(
                job, datetime.now(local_zone).date()
            )
        except Exception as exc:
            vehicle_status = {
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        summary["model_path"] = str(model_path)
        summary["source"] = source
        summary["forecast_model"] = forecast_model
        summary["solar_shading_model_requested"] = solar_shading_model
        summary["solar_shading_model"] = summary.get(
            "shading_model", solar_shading_model
        )
        summary["measured_days"] = len(measured_days)
        summary["runtime_seconds"] = round(
            time.perf_counter() - started, 2
        )
        summary["heatpump_histogram"] = histogram_status
        summary["vehicle_model_fit"] = vehicle_status
        job["status"] = "complete"
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        job["summary"] = summary
        _write_json(job_path, job)
        return 0
    except Exception as error:
        for path in (influx_tmp, weather_tmp, model_tmp):
            try:
                path.unlink()
            except OSError:
                pass
        job["status"] = "failed"
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        job["error"] = f"{type(error).__name__}: {error}"
        job["traceback"] = traceback.format_exc()[-4000:]
        _write_json(job_path, job)
        return 1


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: live_model_job.py JOB_DIRECTORY", file=sys.stderr)
        return 2
    return run_job(Path(args[0]).expanduser())


if __name__ == "__main__":
    raise SystemExit(main())
