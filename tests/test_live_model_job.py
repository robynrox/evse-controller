"""Tests for the daily live-model fit worker."""

import gzip
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from evse_controller.tools import live_model_job
from evse_controller.tools.evaluate_net_grid_forecast import Record


def _job(tmp_path, *, min_days=14, source="influx"):
    return {
        "job_id": "live-model-test",
        "status": "queued",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "min_days": min_days,
        "history_days": 400,
        "source": source,
        "daily_report_dir": str(tmp_path / "daily"),
        "battery_telemetry_dir": str(tmp_path / "battery_telemetry"),
        "vehicle_models_dir": str(tmp_path / "vehicle_models"),
        "vehicles_file": str(tmp_path / "vehicles.json"),
        "influx_path": str(tmp_path / "influx.csv.gz"),
        "weather_path": str(tmp_path / "weather.csv.gz"),
        "archive_weather_path": str(tmp_path / "weather_history.csv.gz"),
        "model_path": str(tmp_path / "live_model.json"),
        "kwp": 4.7,
        "inverter_limit_kw": 3.6,
        "latitude": 51.5,
        "longitude": -3.2,
        "panel_azimuth": 180.0,
        "panel_tilt": 35.0,
        "forecast_model": "ecmwf_aifs025_single",
        "solar_shading_model": "direct_diffuse",
        "timezone": "Europe/London",
        "min_samples": 5,
        "min_gti": 100.0,
        "pr_min_gti": 700.0,
        "temperature_bin_c": 2.0,
    }


def _records(days):
    base = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    return [
        Record(
            when=base + timedelta(days=index),
            slot=24,
            temperature_c=15.0,
            gti_wm2=500.0,
            house_kw=0.5,
            solar_kw=2.0,
            heat_kw=0.1,
            baseload_kw=2.4,
        )
        for index in range(days)
    ]


def _fake_refresh(argv):
    output = Path(argv[argv.index("--output") + 1])
    output.write_bytes(b"data")
    return 0


def _patch_tools(monkeypatch, *, days=14, fetch_code=0, fit_error=None):
    import evse_controller.tools.export_influxdb_range as export_tool
    import evse_controller.tools.evaluate_net_grid_forecast as forecast_tool
    import evse_controller.tools.fetch_weather_history as fetch_tool

    def fake_fetch(argv):
        if fetch_code != 0:
            return fetch_code
        return _fake_refresh(argv)

    def fake_build_records(influx_path, weather_path, zone):
        return _records(days)

    def fake_fit_all(records, **kwargs):
        if fit_error is not None:
            raise fit_error
        path = Path(kwargs["output_dir"]) / kwargs["model_name"]
        path.write_text(json.dumps({"fit_mode": "all"}))
        return {"fit_mode": "all", "model_path": str(path)}

    monkeypatch.setattr(fetch_tool, "main", fake_fetch)
    monkeypatch.setattr(export_tool, "main", _fake_refresh)
    monkeypatch.setattr(
        forecast_tool, "build_records", fake_build_records
    )
    monkeypatch.setattr(forecast_tool, "fit_all", fake_fit_all)


def _run(tmp_path, job):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "job.json").write_text(json.dumps(job))
    return job_dir, live_model_job.run_job(job_dir)


def test_worker_writes_the_live_model(tmp_path, monkeypatch):
    _patch_tools(monkeypatch, days=14)
    job_dir, code = _run(tmp_path, _job(tmp_path))

    assert code == 0
    job = json.loads((job_dir / "job.json").read_text())
    assert job["status"] == "complete"
    assert job["summary"]["measured_days"] == 14
    assert (tmp_path / "live_model.json").exists()
    assert (tmp_path / "influx.csv.gz").exists()
    assert (tmp_path / "weather.csv.gz").exists()
    assert (tmp_path / "weather_history.csv.gz").exists()
    assert job["summary"]["vehicle_model_fit"]["status"] == "skipped"


def test_worker_survives_a_vehicle_model_fit_failure(
    tmp_path, monkeypatch
):
    _patch_tools(monkeypatch, days=14)

    def boom(*args, **kwargs):
        raise RuntimeError("vehicle fit failed")

    monkeypatch.setattr(live_model_job, "_fit_vehicle_model", boom)
    job_dir, code = _run(tmp_path, _job(tmp_path))

    assert code == 0
    job = json.loads((job_dir / "job.json").read_text())
    assert job["status"] == "complete"
    fit = job["summary"]["vehicle_model_fit"]
    assert fit["status"] == "failed"
    assert "vehicle fit failed" in fit["error"]
    assert (tmp_path / "live_model.json").exists()


def test_vehicle_model_fit_is_incremental_and_persisted(
    tmp_path, monkeypatch
):
    from evse_controller import vehicle_model_fit as vmf
    from evse_controller.vehicle_profiles import VehicleProfileStore

    profile = VehicleProfileStore(
        tmp_path / "vehicles.json"
    ).current_profile()
    observations = [
        vmf.DayObservations(
            day=date(2026, 12, 20),
            transitions=(
                vmf.TransitionObservation(
                    day=date(2026, 12, 20),
                    start_soc=50,
                    end_soc=51,
                    direction="charge",
                    energy_wh=450.0,
                    ac_energy_wh=510.0,
                    duration_s=1800.0,
                    current_a=6.0,
                ),
            ),
            segments=(
                vmf.SegmentObservation(
                    day=date(2026, 12, 20),
                    direction="charge",
                    current_a=6.0,
                    efficiency=0.88,
                    ac_power_kw=1.45,
                    duration_s=1800.0,
                ),
            ),
        ),
        vmf.DayObservations(
            day=date(2026, 12, 21),
            transitions=(
                vmf.TransitionObservation(
                    day=date(2026, 12, 21),
                    start_soc=51,
                    end_soc=52,
                    direction="charge",
                    energy_wh=455.0,
                    ac_energy_wh=515.0,
                    duration_s=1800.0,
                    current_a=6.0,
                ),
            ),
            segments=(
                vmf.SegmentObservation(
                    day=date(2026, 12, 21),
                    direction="charge",
                    current_a=6.0,
                    efficiency=0.88,
                    ac_power_kw=1.45,
                    duration_s=1800.0,
                ),
            ),
        ),
    ]
    monkeypatch.setattr(
        vmf,
        "load_telemetry_days",
        lambda directory, profile, **kwargs: list(observations),
    )
    job = _job(tmp_path)

    status = live_model_job._fit_vehicle_model(
        job, today=date(2026, 12, 22)
    )

    assert status["status"] == "complete"
    assert status["vehicle_id"] == profile.get("id", "legacy")
    assert status["days_processed"] == 2
    assert status["last_processed_day"] == "2026-12-21"
    store = vmf.VehicleModelStore(tmp_path / "vehicle_models")
    state = store.load(status["vehicle_id"])
    assert state["last_processed_day"] == "2026-12-21"
    validation_count = len(state["validation_days"])
    assert validation_count == 2

    again = live_model_job._fit_vehicle_model(
        job, today=date(2026, 12, 22)
    )

    assert again["status"] == "skipped"
    assert again["last_processed_day"] == "2026-12-21"
    reloaded = store.load(status["vehicle_id"])
    assert len(reloaded["validation_days"]) == validation_count


def test_worker_refreshes_the_observed_weather_archive(
    tmp_path, monkeypatch
):
    import evse_controller.tools.fetch_weather_history as fetch_tool

    calls = []

    def fake_fetch(argv):
        calls.append(list(argv))
        return _fake_refresh(argv)

    _patch_tools(monkeypatch, days=14)
    monkeypatch.setattr(fetch_tool, "main", fake_fetch)

    job_dir, code = _run(tmp_path, _job(tmp_path))

    assert code == 0
    assert len(calls) == 2
    assert calls[0][calls[0].index("--source") + 1] == (
        "historical-forecast"
    )
    assert calls[0][calls[0].index("--model") + 1] == (
        "ecmwf_aifs025_single"
    )
    archive_call = calls[1]
    assert archive_call[archive_call.index("--source") + 1] == "archive"
    assert "--model" not in archive_call
    assert "--end" in archive_call
    job = json.loads((job_dir / "job.json").read_text())
    assert job["archive_weather_error"] is None
    assert job["summary"]["forecast_model"] == "ecmwf_aifs025_single"
    assert job["summary"]["solar_shading_model"] == "direct_diffuse"


def test_worker_keeps_fitting_when_the_archive_refresh_fails(
    tmp_path, monkeypatch
):
    import evse_controller.tools.fetch_weather_history as fetch_tool

    archive_path = tmp_path / "weather_history.csv.gz"
    archive_path.write_bytes(b"old archive")

    def fake_fetch(argv):
        if "--source" in argv and argv[argv.index("--source") + 1] == (
            "archive"
        ):
            return 1
        return _fake_refresh(argv)

    _patch_tools(monkeypatch, days=14)
    monkeypatch.setattr(fetch_tool, "main", fake_fetch)

    job_dir, code = _run(tmp_path, _job(tmp_path))

    assert code == 0
    job = json.loads((job_dir / "job.json").read_text())
    assert job["status"] == "complete"
    assert "archive weather refresh exit code 1" in (
        job["archive_weather_error"]
    )
    assert archive_path.read_bytes() == b"old archive"
    assert (tmp_path / "live_model.json").exists()


def test_worker_uses_daily_reports_without_influx(
    tmp_path, monkeypatch
):
    import evse_controller.tools.export_influxdb_range as export_tool
    import evse_controller.tools.evaluate_net_grid_forecast as forecast_tool
    import evse_controller.tools.fetch_weather_history as fetch_tool

    calls = {"export": 0, "fit_kwargs": None}

    def fake_export(argv):
        calls["export"] += 1
        return 0

    def fake_daily_records(directory, weather_path, zone, **kwargs):
        return _records(14)

    def fake_fit_all(records, **kwargs):
        calls["fit_kwargs"] = dict(kwargs)
        path = Path(kwargs["output_dir"]) / kwargs["model_name"]
        path.write_text(json.dumps({"fit_mode": "all"}))
        return {"fit_mode": "all", "model_path": str(path)}

    monkeypatch.setattr(fetch_tool, "main", _fake_refresh)
    monkeypatch.setattr(export_tool, "main", fake_export)
    monkeypatch.setattr(
        forecast_tool,
        "build_records_from_daily_reports",
        fake_daily_records,
    )
    monkeypatch.setattr(forecast_tool, "fit_all", fake_fit_all)

    job_dir, code = _run(
        tmp_path, _job(tmp_path, source="daily_reports")
    )

    assert code == 0
    assert calls["export"] == 0
    job = json.loads((job_dir / "job.json").read_text())
    assert job["status"] == "complete"
    assert job["summary"]["source"] == "daily_reports"
    assert calls["fit_kwargs"]["solar_bias_window_days"] == 14
    assert calls["fit_kwargs"]["solar_bias_regularization_kw"] == 0.05
    assert calls["fit_kwargs"]["solar_bias_min_days"] == 3
    assert (tmp_path / "live_model.json").exists()
    assert (tmp_path / "weather.csv.gz").exists()
    assert not (tmp_path / "influx.csv.gz").exists()


def test_histogram_fit_helper_reads_influx_and_schedule(tmp_path):
    from evse_controller.forecasting.heatpump_histogram import (
        HeatPumpHistogramModel,
    )

    influx = tmp_path / "influx.csv.gz"
    weather = tmp_path / "weather.csv"
    start = date(2026, 1, 1)
    influx_rows = ["timestamp,series,value"]
    weather_rows = ["timestamp,series,value"]
    for offset in range(10):
        day = start + timedelta(days=offset)
        for hour, minute in ((12, 0), (12, 5), (23, 45)):
            stamp = (
                f"{day.isoformat()}T{hour:02d}:{minute:02d}:00+00:00"
            )
            power = 300.0 + (offset % 3) * 100.0
            influx_rows.append(f"{stamp},heatpump,{power}")
        for hour in (0, 12, 23):
            weather_rows.append(
                f"{day.isoformat()}T{hour:02d}:00:00,temperature_c,5.0"
            )
    with gzip.open(influx, "wt", encoding="utf-8") as handle:
        handle.write("\n".join(influx_rows) + "\n")
    weather.write_text("\n".join(weather_rows) + "\n", encoding="utf-8")
    job = {
        "heatpump_histogram_enabled": True,
        "heatpump_available": True,
        "heatpump_schedule": {
            "dhw_windows": ["23:40-00:10"],
            "legionella_windows": ["Fri 00:00-00:30"],
        },
        "timezone": "UTC",
    }
    payload, status = live_model_job._fit_histogram_model(
        job, "influx", influx, weather
    )
    assert status["status"] == "complete"
    assert status["regime_mode"] == "sample"
    assert status["observations"] > 0
    assert payload is not None
    model = HeatPumpHistogramModel.from_dict(payload)
    assert model.selected_window_days in model.params.candidate_windows


def test_histogram_fit_helper_skips_without_schedule(tmp_path):
    payload, status = live_model_job._fit_histogram_model(
        {
            "heatpump_histogram_enabled": True,
            "heatpump_available": True,
            "heatpump_schedule": {},
        },
        "influx",
        tmp_path / "influx.csv.gz",
        tmp_path / "weather.csv",
    )
    assert payload is None
    assert status["status"] == "skipped"
    assert "schedule" in status["reason"]


def test_worker_skips_when_there_are_too_few_days(
    tmp_path, monkeypatch
):
    _patch_tools(monkeypatch, days=2)
    job_dir, code = _run(tmp_path, _job(tmp_path, min_days=14))

    assert code == 0
    job = json.loads((job_dir / "job.json").read_text())
    assert job["status"] == "skipped"
    assert "Only 2 measured day(s)" in job["error"]
    assert not (tmp_path / "live_model.json").exists()
    # The refreshed data is still kept for the next attempt.
    assert (tmp_path / "influx.csv.gz").exists()
    assert (tmp_path / "weather.csv.gz").exists()


def test_worker_fails_when_the_weather_refresh_fails(
    tmp_path, monkeypatch
):
    _patch_tools(monkeypatch, fetch_code=1)
    job_dir, code = _run(tmp_path, _job(tmp_path))

    assert code == 1
    job = json.loads((job_dir / "job.json").read_text())
    assert job["status"] == "failed"
    assert "weather refresh failed" in job["error"]
    assert not (tmp_path / "live_model.json").exists()


def test_worker_keeps_the_old_model_when_the_fit_fails(
    tmp_path, monkeypatch
):
    _patch_tools(
        monkeypatch, days=14, fit_error=RuntimeError("fit failed")
    )
    model = tmp_path / "live_model.json"
    model.write_text('{"old": true}')

    job_dir, code = _run(tmp_path, _job(tmp_path))

    assert code == 1
    job = json.loads((job_dir / "job.json").read_text())
    assert job["status"] == "failed"
    assert model.read_text() == '{"old": true}'
