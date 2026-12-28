"""Tests for the solar and heat-pump diagnostic data layer."""

from datetime import date, datetime
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from evse_controller.component_diagnostics import (
    build_component_diagnostics,
)
from evse_controller.utils.config import Config, config
from evse_controller.weather import forecast_archive, parse_weather_payload


DAY = date(2026, 7, 1)
HISTORY_DAYS = (date(2026, 6, 29), date(2026, 6, 30))


def _model_payload():
    return {
        "timezone": "Europe/London",
        "baseload_profile_kw": {"24": 0.3},
        "baseload_overall_kw": 0.3,
        "residual_quantiles_kw": {"0.5": 0.0},
        "solar_model": {
            "kwp": 4.7,
            "latitude": 51.5,
            "longitude": -3.2,
            "performance_ratio": 0.8,
            "inverter_limit_kw": 3.6,
            "shading": {},
        },
        "heatpump_model": {
            "timezone": "Europe/London",
            "bins": {},
            "slot_profiles": {},
            "overall": {"n": 10, "p50": 800.0, "p90": 1200.0},
        },
    }


def _write_profile_day(
    directory: Path,
    day: date,
    series_bins: dict[str, dict[int, dict[int, float]]],
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    slots = []
    for index in range(48):
        slot = {
            "index": index,
            "closed": True,
            "coverage_s": {},
            "bins_s": {},
        }
        for series, by_slot in series_bins.items():
            bins = by_slot.get(index)
            if not bins:
                continue
            slot["coverage_s"][series] = float(sum(bins.values()))
            slot["bins_s"][series] = {
                str(bin_index): float(seconds)
                for bin_index, seconds in bins.items()
            }
        slots.append(slot)
    (directory / f"{day.isoformat()}.json").write_text(
        json.dumps(
            {
                "version": 1,
                "date": day.isoformat(),
                "bin_width_w": 25.0,
                "slots": slots,
            }
        )
    )


def _write_weather_csv(path: Path, days) -> None:
    lines = ["timestamp,series,value"]
    for day in days:
        stamp = f"{day.isoformat()}T12:00:00"
        lines.extend(
            [
                f"{stamp},temperature_c,15.0",
                f"{stamp},tilted_irradiance_wm2,500.0",
                f"{stamp},dni_wm2,700.0",
                f"{stamp},ghi_wm2,550.0",
                f"{stamp},dhi_wm2,120.0",
                f"{stamp},cloud_cover_pct,40.0",
            ]
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _snapshot(fetched_at: datetime, *, temperature: float, gti: float, cloud: float):
    return parse_weather_payload(
        {
            "latitude": 51.5,
            "longitude": -3.2,
            "timezone": "Europe/London",
            "model": "best_match",
            "hourly": {
                "time": ["2026-07-01T12:00"],
                "temperature_2m": [temperature],
                "shortwave_radiation": [gti],
                "direct_normal_irradiance": [gti],
                "diffuse_radiation": [0.0],
                "global_tilted_irradiance": [gti],
                "cloud_cover": [cloud],
            },
        },
        fetched_at=fetched_at,
        source="open-meteo",
    )


def _setup_paths(tmp_path: Path, monkeypatch) -> None:
    model = tmp_path / "model.json"
    model.write_text(json.dumps(_model_payload()), encoding="utf-8")
    profile = tmp_path / "load_profile"
    _write_profile_day(
        profile,
        date(2026, 6, 30),
        {
            "solar": {
                24: {-100: 1800.0},
                25: {-100: 1800.0},
            },
            "heatpump": {
                24: {32: 1800.0},
                25: {32: 1800.0},
            },
        },
    )
    _write_profile_day(
        profile,
        date(2026, 6, 29),
        {
            "solar": {
                24: {-40: 1800.0},
                25: {-40: 1800.0},
            },
        },
    )
    _write_profile_day(
        profile,
        DAY,
        {
            "solar": {
                24: {-80: 1800.0},
                25: {-80: 1800.0},
                42: {4: 1800.0},
                43: {4: 1800.0},
            },
            "heatpump": {
                24: {32: 1800.0},
                25: {32: 1800.0},
            },
        },
    )
    weather = tmp_path / "weather_archive.csv"
    _write_weather_csv(weather, (*HISTORY_DAYS, DAY))
    snap_dir = tmp_path / "weather_forecast_snapshots"
    monkeypatch.setattr(
        Config, "LIVE_COMPONENT_MODEL_FILE",
        property(lambda self: tmp_path / "missing_live_model.json"),
    )
    monkeypatch.setattr(
        Config, "NET_GRID_MODEL_FILE", property(lambda self: model)
    )
    monkeypatch.setattr(
        Config, "LOAD_PROFILE_DIR", property(lambda self: profile)
    )
    monkeypatch.setattr(
        Config, "WEATHER_ARCHIVE_FILE", property(lambda self: weather)
    )
    monkeypatch.setattr(
        Config,
        "WEATHER_FORECAST_HISTORY_FILE",
        property(lambda self: tmp_path / "missing_forecast_weather.csv.gz"),
    )
    monkeypatch.setattr(
        Config,
        "WEATHER_FORECAST_SNAPSHOT_DIR",
        property(lambda self: snap_dir),
    )
    monkeypatch.setattr(
        Config, "LOCAL_WEATHER_DIR",
        property(lambda self: tmp_path / "local_weather"),
    )
    monkeypatch.setattr(config, "WEATHER_PANEL_AZIMUTH", 180.0)
    monkeypatch.setattr(config, "WEATHER_PANEL_TILT", 35.0)
    forecast_archive.record(
        _snapshot(
            datetime(2026, 6, 30, 12, 0),
            temperature=7.0,
            gti=365.0,
            cloud=70.0,
        )
    )
    forecast_archive.record(
        _snapshot(
            datetime(2026, 7, 1, 0, 0),
            temperature=10.0,
            gti=250.0,
            cloud=20.0,
        )
    )


def _bin_index(diagnostics, value_kw: float) -> int:
    return int(
        math.floor(
            (value_kw - diagnostics.x_min_kw) / diagnostics.bin_width_kw
        )
    )


def test_solar_diagnostics_histograms_replay_and_forecast_age(
    tmp_path, monkeypatch
):
    _setup_paths(tmp_path, monkeypatch)

    diag = build_component_diagnostics("solar", DAY, series_key="solar")

    assert diag.model_error is None
    assert diag.profile_error is None
    assert diag.title == "Solar"
    assert diag.bin_width_kw == pytest.approx(0.025)
    assert diag.weather_note == "archive/reanalysis"
    assert diag.archive_snapshot_count == 2
    assert diag.civil_dawn is not None
    assert diag.civil_dusk is not None
    by_hour = {item.hour: item for item in diag.hours}
    assert 0 not in by_hour
    assert 0 in diag.omitted_night_hours
    assert 12 in by_hour
    assert 21 in by_hour

    noon = by_hour[12]
    assert noon.baseline.days == 2
    assert noon.replay.days == 2
    assert diag.replay_archive_days == 2
    assert diag.replay_forecast_days == 0
    assert noon.actual.days == 1
    assert noon.actual_coverage_s == pytest.approx(3600.0)
    assert noon.actual.total_weight_s == pytest.approx(3600.0)

    # The measured baseline gets 28/28 weight for yesterday and 27/28 for
    # the day before; the raw solar profile sign is flipped to generation.
    yesterday_bin = _bin_index(diag, 2.4875)
    older_bin = _bin_index(diag, 0.9875)
    assert noon.baseline.probabilities[yesterday_bin] == pytest.approx(
        28.0 / 27.0 * noon.baseline.probabilities[older_bin]
    )
    # Replay runs the current solar model on archive weather:
    # 4.7 kWp * 0.500 * 0.8 = 1.88 kW.
    replay_bin = _bin_index(diag, 1.88)
    assert noon.replay.probabilities[replay_bin] == pytest.approx(1.0)
    # Actual solar profile raw bin -80 -> 1.9875 kW generation.
    actual_bin = _bin_index(diag, 1.9875)
    assert noon.actual.probabilities[actual_bin] == pytest.approx(1.0)
    assert noon.actual_mean_kw == pytest.approx(1.9875)

    # Evening standby/parasitic drain stays negative on the solar page.
    dusk_hour = by_hour[21]
    negative_share = sum(
        probability
        for index, probability in enumerate(
            dusk_hour.actual.probabilities
        )
        if diag.x_min_kw
        + (index + 0.5) * diag.bin_width_kw
        < 0.0
    )
    assert negative_share == pytest.approx(1.0)

    point = noon.forecasts[24.0]
    assert point.lead_hours == pytest.approx(24.0)
    assert point.temperature_c == pytest.approx(7.0)
    assert point.gti_wm2 == pytest.approx(365.0)
    assert point.cloud_cover_pct == pytest.approx(70.0)
    assert point.predicted_kw == pytest.approx(4.7 * 0.365 * 0.8)
    shorter = noon.forecasts[12.0]
    assert shorter.lead_hours == pytest.approx(12.0)
    assert shorter.predicted_kw == pytest.approx(4.7 * 0.250 * 0.8)


def test_heatpump_diagnostics_cover_all_hours_and_p50_p90(
    tmp_path, monkeypatch
):
    _setup_paths(tmp_path, monkeypatch)

    diag = build_component_diagnostics(
        "heatpump", DAY, series_key="heatpump"
    )

    assert len(diag.hours) == 24
    assert diag.omitted_night_hours == ()
    assert diag.civil_dawn is None
    by_hour = {item.hour: item for item in diag.hours}
    assert 0 in by_hour
    noon = by_hour[12]
    assert noon.actual_mean_kw == pytest.approx(0.8125)
    point = noon.forecasts[24.0]
    assert point.predicted_kw == pytest.approx(0.8)
    assert point.p90_kw == pytest.approx(1.2)
    assert point.temperature_c == pytest.approx(7.0)


def test_replay_falls_back_to_historical_forecast_weather(
    tmp_path, monkeypatch
):
    _setup_paths(tmp_path, monkeypatch)
    archive = tmp_path / "weather_archive.csv"
    _write_weather_csv(archive, (DAY,))
    fallback = tmp_path / "forecast_weather.csv"
    _write_weather_csv(fallback, HISTORY_DAYS)
    monkeypatch.setattr(
        Config, "WEATHER_ARCHIVE_FILE", property(lambda self: archive)
    )
    monkeypatch.setattr(
        Config,
        "WEATHER_FORECAST_HISTORY_FILE",
        property(lambda self: fallback),
    )

    diag = build_component_diagnostics("solar", DAY, series_key="solar")

    assert diag.replay_archive_days == 0
    assert diag.replay_forecast_days == 2
    noon = next(item for item in diag.hours if item.hour == 12)
    assert noon.replay.days == 2
    assert noon.replay.available is True


def test_diagnostics_explain_missing_model_and_snapshot_archive(
    tmp_path, monkeypatch
):
    _setup_paths(tmp_path, monkeypatch)
    monkeypatch.setattr(
        Config,
        "WEATHER_FORECAST_SNAPSHOT_DIR",
        property(lambda self: tmp_path / "empty_snapshots"),
    )

    # With no model the measured baseline/actual still load.
    monkeypatch.setattr(
        Config,
        "NET_GRID_MODEL_FILE",
        property(lambda self: tmp_path / "missing_model.json"),
    )
    diag = build_component_diagnostics(
        "solar", DAY, series_key="solar", lead_targets=(24.0,)
    )

    assert diag.model_error is not None
    assert diag.model_path is None
    assert diag.archive_snapshot_count == 0
    assert diag.notes
    noon = next(item for item in diag.hours if item.hour == 12)
    assert noon.actual.available
    assert noon.replay.available is False
    assert noon.forecasts == {}


def test_solar_diagnostics_uses_direct_diffuse_model(
    tmp_path, monkeypatch
):
    from evse_controller.forecasting.solar import (
        tilted_irradiance_components,
    )

    _setup_paths(tmp_path, monkeypatch)
    model_path = tmp_path / "model.json"
    payload = json.loads(model_path.read_text())
    payload["solar_model"] = {
        "kwp": 4.7,
        "latitude": 51.5,
        "longitude": -3.2,
        "performance_ratio": 0.8,
        "inverter_limit_kw": 3.6,
        "shading": {},
        "shading_model": "direct_diffuse",
        "panel_azimuth": 180.0,
        "panel_tilt": 35.0,
        "component_performance_ratio": 1.0,
        "direct_shading": {},
        "diffuse_shading": {},
    }
    model_path.write_text(json.dumps(payload))
    monkeypatch.setattr(
        Config,
        "WEATHER_SOLAR_SHADING_MODEL",
        property(lambda self: "direct_diffuse"),
    )

    diag = build_component_diagnostics(
        "solar", DAY, series_key="solar"
    )

    zone = ZoneInfo("Europe/London")
    noon = next(item for item in diag.hours if item.hour == 12)
    archive_direct, archive_diffuse = tilted_irradiance_components(
        datetime(2026, 6, 30, 12, tzinfo=zone),
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
        dni_wm2=700.0,
        ghi_wm2=550.0,
        dhi_wm2=120.0,
    )
    archive_expected = min(
        3.6, 4.7 * (archive_direct + archive_diffuse) / 1000.0
    )
    replay_bin = _bin_index(diag, archive_expected)
    assert noon.replay.probabilities[replay_bin] == pytest.approx(1.0)

    point = noon.forecasts[24.0]
    snapshot_direct, snapshot_diffuse = tilted_irradiance_components(
        datetime(2026, 7, 1, 12, tzinfo=zone),
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=35.0,
        dni_wm2=365.0,
        ghi_wm2=365.0,
        dhi_wm2=0.0,
    )
    snapshot_expected = min(
        3.6, 4.7 * (snapshot_direct + snapshot_diffuse) / 1000.0
    )
    assert point.predicted_kw == pytest.approx(snapshot_expected)
