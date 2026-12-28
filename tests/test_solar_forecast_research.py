"""Tests for the solar forecast research harness."""

from datetime import date, datetime, timedelta, timezone
import gzip
import json

from evse_controller.tools.solar_forecast_research import (
    build_solar_records,
    derive_solar_features,
    run_research,
)


def _write_weather(path):
    series = {
        "temperature_c": 12.0,
        "ghi_wm2": 450.0,
        "dni_wm2": 500.0,
        "dhi_wm2": 150.0,
        "tilted_irradiance_wm2": 500.0,
        "cloud_cover_pct": 20.0,
        "cloud_cover_low_pct": 5.0,
        "cloud_cover_mid_pct": 10.0,
        "cloud_cover_high_pct": 15.0,
        "terrestrial_radiation_wm2": 800.0,
        "sunshine_duration_s": 3000.0,
        "wind_speed_10m_kmh": 10.0,
    }
    with path.open("w", encoding="utf-8") as handle:
        handle.write("timestamp,series,value\n")
        start = date(2026, 6, 1)
        for day_offset in range(8):
            day = start + timedelta(days=day_offset)
            for hour in (10, 11, 12, 13):
                stamp = f"{day.isoformat()}T{hour:02d}:00:00"
                for name, value in series.items():
                    handle.write(f"{stamp},{name},{value}\n")


def _write_influx(path):
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("timestamp,series,value\n")
        start = date(2026, 6, 1)
        for day_offset in range(8):
            day = start + timedelta(days=day_offset)
            for hour in (10, 11, 12, 13):
                stamp = (
                    f"{day.isoformat()}T{hour:02d}:00:00+00:00"
                )
                handle.write(f"{stamp},solar,-1200\n")


def test_derive_solar_features_includes_clear_sky_and_tilt_terms():
    when = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
    weather = {
        "tilted_irradiance_wm2": {when: 500.0},
        "ghi_wm2": {when: 450.0},
        "dni_wm2": {when: 500.0},
        "dhi_wm2": {when: 150.0},
        "cloud_cover_pct": {when: 20.0},
        "cloud_cover_low_pct": {when: 5.0},
        "cloud_cover_mid_pct": {when: 10.0},
        "cloud_cover_high_pct": {when: 15.0},
        "terrestrial_radiation_wm2": {when: 800.0},
        "sunshine_duration_s": {when: 3000.0},
        "wind_speed_10m_kmh": {when: 10.0},
        "temperature_c": {when: 12.0},
    }
    features = derive_solar_features(
        when,
        weather,
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
    )
    assert features is not None
    assert features["elevation_deg"] > 0
    assert features["direct_tilted_wm2"] is not None
    assert features["diffuse_tilted_wm2"] is not None
    assert features["clear_sky_ghi_wm2"] > 0
    assert features["clear_sky_index"] > 0
    assert features["terrestrial_ratio"] == 500.0 / 800.0
    assert features["sunshine_fraction"] == 3000.0 / 3600.0


def test_solar_research_harness_runs_end_to_end(tmp_path):
    influx = tmp_path / "influx.csv.gz"
    weather = tmp_path / "weather.csv"
    output = tmp_path / "research"
    _write_influx(influx)
    _write_weather(weather)

    records = build_solar_records(
        influx,
        weather,
        timezone.utc,
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
    )
    assert records
    assert records[0]["clear_sky_ghi_wm2"] is not None

    summary = run_research(
        influx,
        weather,
        None,
        output,
        local_zone=timezone.utc,
        kwp=4.7,
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
        inverter_limit_kw=3.6,
        test_days=2,
        min_samples=1,
        min_gti=100.0,
        pr_min_gti=300.0,
        performance_percentile=0.9,
        quiet=True,
    )
    assert summary["records"] == len(records)
    assert summary["models"]["forecast_weather"]["metrics"]["all"]["n"] > 0
    assert (output / "summary.json").exists()
    assert (output / "evaluation.csv").exists()
    payload = json.loads((output / "summary.json").read_text())
    assert "residual_correlations" in payload["models"]["forecast_weather"]
