"""Tests for the net-grid component-forecast comparison."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from evse_controller.tools.evaluate_net_grid_forecast import (
    Record,
    _metrics,
    _profile,
    build_records_from_daily_reports,
    fit_all,
)


def _record(slot, house, baseload):
    return Record(
        when=datetime(2026, 1, 1, tzinfo=timezone.utc),
        slot=slot,
        temperature_c=5.0,
        gti_wm2=100.0,
        house_kw=house,
        solar_kw=0.5,
        heat_kw=0.5,
        baseload_kw=baseload,
    )


def test_metrics_report_mae_rmse_and_bias():
    result = _metrics([(1.0, 1.5), (2.0, 1.0)])

    assert result["n"] == 2
    assert result["mae_kw"] == pytest.approx(0.75)
    assert result["bias_kw"] == pytest.approx(-0.25)


def test_profile_is_per_slot_median():
    profile, overall = _profile(
        [
            _record(24, 1.0, 1.0),
            _record(24, 3.0, 3.0),
            _record(25, 5.0, 5.0),
        ],
        lambda record: record.baseload_kw,
    )

    assert profile[24] == pytest.approx(2.0)
    assert profile[25] == pytest.approx(5.0)
    assert overall == pytest.approx(3.0)


def test_fit_all_writes_a_live_model_without_a_holdout(tmp_path):
    base = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    records = [
        Record(
            when=base + timedelta(days=index),
            slot=24,
            temperature_c=15.0 + index,
            gti_wm2=500.0,
            house_kw=0.5,
            solar_kw=2.0,
            heat_kw=0.1,
            baseload_kw=2.4,
        )
        for index in range(6)
    ]

    summary = fit_all(
        records,
        kwp=4.7,
        inverter_limit_kw=3.6,
        latitude=51.5,
        longitude=-3.2,
        timezone="Europe/London",
        min_samples=1,
        min_gti=100.0,
        pr_min_gti=700.0,
        temperature_bin_c=2.0,
        output_dir=tmp_path,
        model_name="live_model.json",
        quiet=True,
    )

    path = tmp_path / "live_model.json"
    payload = json.loads(path.read_text())
    assert payload["fit_mode"] == "all"
    assert payload["test_start"] is None
    assert payload["training_end"] == records[-1].when.isoformat()
    assert payload["residual_quantiles_kw"]
    assert summary["model_path"] == str(path)


def test_daily_reports_can_supply_component_records(tmp_path):
    daily = tmp_path / "daily"
    daily.mkdir()
    report = {
        "date": "2026-07-01",
        "timezone": "Europe/London",
        "series": {
            "grid": {"label": "Grid"},
            "evse": {"label": "EVSE"},
            "shelly.secondary.channel1": {"label": "Heatpump"},
            "shelly.secondary.channel2": {"label": "Solar"},
        },
        "slots": [
            {
                "index": 24,
                "start": "2026-07-01T12:00:00",
                "energy": {
                    "grid": {"in": 0.5, "out": 0.0},
                    "evse": {"in": 0.1, "out": 0.0},
                    "shelly.secondary.channel1": {
                        "in": 0.2,
                        "out": 0.0,
                    },
                    "shelly.secondary.channel2": {
                        "in": 0.0,
                        "out": 1.0,
                    },
                },
            }
        ],
    }
    (daily / "2026-07-01.json").write_text(json.dumps(report))
    weather = tmp_path / "weather.csv"
    weather.write_text(
        "timestamp,series,value\n"
        "2026-07-01T12:00:00,temperature_c,18.0\n"
        "2026-07-01T12:00:00,tilted_irradiance_wm2,500.0\n"
    )

    records = build_records_from_daily_reports(
        daily,
        weather,
        ZoneInfo("Europe/London"),
        solar_available=True,
        heatpump_available=True,
    )

    assert len(records) == 1
    record = records[0]
    assert record.slot == 24
    assert record.when == datetime(
        2026, 7, 1, 11, 0, tzinfo=timezone.utc
    )
    assert record.temperature_c == pytest.approx(18.0)
    assert record.gti_wm2 == pytest.approx(500.0)
    assert record.house_kw == pytest.approx(0.8)
    assert record.solar_kw == pytest.approx(2.0)
    assert record.heat_kw == pytest.approx(0.4)
    assert record.baseload_kw == pytest.approx(2.4)


def test_daily_reports_can_omit_unavailable_components(tmp_path):
    daily = tmp_path / "daily"
    daily.mkdir()
    report = {
        "date": "2026-07-01",
        "timezone": "Europe/London",
        "series": {
            "grid": {"label": "Grid"},
            "evse": {"label": "EVSE"},
        },
        "slots": [
            {
                "index": 24,
                "start": "2026-07-01T12:00:00",
                "energy": {
                    "grid": {"in": 0.5, "out": 0.0},
                    "evse": {"in": 0.1, "out": 0.0},
                },
            }
        ],
    }
    (daily / "2026-07-01.json").write_text(json.dumps(report))
    weather = tmp_path / "weather.csv"
    weather.write_text(
        "timestamp,series,value\n"
        "2026-07-01T12:00:00,temperature_c,18.0\n"
        "2026-07-01T12:00:00,tilted_irradiance_wm2,500.0\n"
    )

    records = build_records_from_daily_reports(
        daily,
        weather,
        ZoneInfo("Europe/London"),
        solar_available=False,
        heatpump_available=False,
    )

    assert len(records) == 1
    assert records[0].solar_kw == pytest.approx(0.0)
    assert records[0].heat_kw == pytest.approx(0.0)
    assert records[0].baseload_kw == pytest.approx(0.8)


def test_daily_reports_require_solar_and_heat_series(tmp_path):
    daily = tmp_path / "daily"
    daily.mkdir()
    (daily / "2026-07-01.json").write_text(
        json.dumps(
            {
                "date": "2026-07-01",
                "series": {
                    "grid": {"label": "Grid"},
                    "evse": {"label": "EVSE"},
                },
                "slots": [],
            }
        )
    )
    weather = tmp_path / "weather.csv"
    weather.write_text("timestamp,series,value\n")

    with pytest.raises(ValueError, match="solar series"):
        build_records_from_daily_reports(
            daily,
            weather,
            ZoneInfo("Europe/London"),
            solar_available=True,
            heatpump_available=True,
        )


def test_fit_all_direct_diffuse_solar_shading(tmp_path):
    base = datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc)
    records = [
        Record(
            when=base + timedelta(days=index),
            slot=24,
            temperature_c=15.0 + index,
            gti_wm2=500.0,
            house_kw=0.5,
            solar_kw=1.0,
            heat_kw=0.1,
            baseload_kw=1.4,
            dni_wm2=700.0,
            ghi_wm2=550.0,
            dhi_wm2=120.0,
        )
        for index in range(8)
    ]

    summary = fit_all(
        records,
        kwp=4.7,
        inverter_limit_kw=3.6,
        latitude=51.5,
        longitude=-3.2,
        timezone="Europe/London",
        min_samples=1,
        min_gti=100.0,
        pr_min_gti=700.0,
        temperature_bin_c=2.0,
        output_dir=tmp_path,
        model_name="live_model.json",
        panel_azimuth=180.0,
        panel_tilt=35.0,
        solar_shading_model="direct_diffuse",
        quiet=True,
    )

    payload = json.loads((tmp_path / "live_model.json").read_text())
    solar = payload["solar_model"]
    assert summary["shading_model"] == "direct_diffuse"
    assert solar["shading_model"] == "direct_diffuse"
    assert solar["component_performance_ratio"] is not None
    assert solar["direct_shading"]
    assert solar["diffuse_shading"]
    assert solar["shading"]


def test_fit_all_learns_recent_solar_slot_bias(tmp_path):
    base = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    records = [
        Record(
            when=base + timedelta(days=index),
            slot=24,
            temperature_c=15.0,
            gti_wm2=500.0,
            house_kw=0.5,
            solar_kw=(2.0 if index < 5 else 0.5),
            heat_kw=0.1,
            baseload_kw=2.4,
        )
        for index in range(10)
    ]

    summary = fit_all(
        records,
        kwp=4.7,
        inverter_limit_kw=3.6,
        latitude=51.5,
        longitude=-3.2,
        timezone="Europe/London",
        min_samples=1,
        min_gti=100.0,
        pr_min_gti=700.0,
        temperature_bin_c=2.0,
        output_dir=tmp_path,
        model_name="live_model.json",
        solar_bias_window_days=5,
        solar_bias_regularization_kw=0.05,
        solar_bias_min_days=3,
        quiet=True,
    )

    payload = json.loads((tmp_path / "live_model.json").read_text())
    bias = payload["solar_model"]["bias_correction"]
    assert summary["solar_bias"]["status"] == "complete"
    assert summary["solar_bias"]["days_used"] == 5
    assert bias["method"] == "slot_factor"
    assert bias["window_days"] == 5
    assert bias["fitted_start"] == "2026-01-06"
    assert bias["fitted_end"] == "2026-01-10"
    assert bias["factors"]["24"] < 1.0
