"""Tests for the production heat-pump histogram forecast."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import gzip
import json

import pytest

from evse_controller.forecasting.heatpump_histogram import (
    DEFAULT_ACTIVE_THRESHOLD_W,
    HeatPumpHistogramModel,
    HeatPumpSchedule,
    HistogramForecastParams,
    HistogramObservation,
    SourceSample,
    fit_heatpump_histogram,
    samples_active_probability,
    samples_crps_kw,
    samples_mean,
    samples_quantile,
)
from evse_controller.forecasting.histogram_history import (
    load_influx_observations,
    load_profile_observations,
)


def test_schedule_parse_midnight_and_effective_dates():
    schedule = HeatPumpSchedule.from_text(
        ["2026-01-01: 23:40-00:10", "2026-02-01: 23:30-00:10"],
        ["Fri 00:00-00:30"],
    )
    zone = ZoneInfo("Europe/London")
    january = datetime(2026, 1, 2, 23, 35, tzinfo=zone)
    february = datetime(2026, 2, 2, 23, 35, tzinfo=zone)
    assert schedule.classify(january) == "space"
    assert schedule.classify(february) == "dhw"
    assert schedule.classify(
        datetime(2026, 2, 3, 0, 5, tzinfo=zone)
    ) == "dhw"
    assert schedule.classify(
        datetime(2026, 2, 6, 0, 10, tzinfo=zone)
    ) == "legionella"
    assert schedule.classify(
        datetime(2026, 2, 7, 0, 10, tzinfo=zone)
    ) == "space"
    fractions = schedule.regime_fractions(
        date(2026, 2, 6), 0, zone=zone
    )
    assert fractions["legionella"] == pytest.approx(1.0)


def test_schedule_dominant_regime_for_boundary_slot():
    schedule = HeatPumpSchedule.from_text(
        ["23:30-00:10"], ["Fri 00:00-00:30"]
    )
    zone = ZoneInfo("Europe/London")
    # Slot 47 = 23:30-23:59: 20 min DHW, 10 min space.
    assert schedule.regime_fractions(
        date(2026, 1, 1), 47, zone=zone, regime_mode="dominant"
    ) == {"dhw": 1.0}
    # Slot 0 = 00:00-00:29: 10 min DHW, 20 min space.
    assert schedule.regime_fractions(
        date(2026, 1, 1), 0, zone=zone, regime_mode="dominant"
    ) == {"space": 1.0}
    # Friday's legionella override covers 00:00-00:30.
    assert schedule.regime_fractions(
        date(2026, 1, 2), 0, zone=zone, regime_mode="dominant"
    ) == {"legionella": 1.0}


def test_schedule_mixture_forecast_preserves_bimodal_histogram():
    zone = ZoneInfo("Europe/London")
    schedule = HeatPumpSchedule.from_text(["23:40-00:10"], [])
    sources = {
        47: (
            SourceSample(
                day=date(2026, 1, 1),
                weekday=3,
                temperature_c=10.0,
                trailing_temperature_c=10.0,
                regime="space",
                powers_w=((50.0, 1.0),),
            ),
            SourceSample(
                day=date(2026, 1, 1),
                weekday=3,
                temperature_c=10.0,
                trailing_temperature_c=10.0,
                regime="dhw",
                powers_w=((3000.0, 1.0),),
            ),
        )
    }
    model = HeatPumpHistogramModel(
        timezone="Europe/London",
        schedule_config=schedule.to_config(),
        sources=sources,
    )
    samples = model.predict_distribution(
        datetime(2026, 1, 2, 23, 30, tzinfo=zone),
        temperature_c=10.0,
        trailing_temperature_c=10.0,
    )
    assert sum(weight for _, weight in samples) == pytest.approx(1.0)
    assert len(samples) == 2
    assert samples_active_probability(
        samples, DEFAULT_ACTIVE_THRESHOLD_W / 1000.0
    ) == pytest.approx(2 / 3)
    assert samples_mean(samples) == pytest.approx(
        2 / 3 * 3.0125 + 1 / 3 * 0.0625, abs=0.001
    )


def test_histogram_sample_statistics():
    samples = ((0.0125, 0.5), (3.0125, 0.5))
    assert samples_mean(samples) == pytest.approx(1.5125)
    assert samples_quantile(samples, 0.1) == pytest.approx(0.0125)
    assert samples_quantile(samples, 0.9) == pytest.approx(3.0125)
    assert samples_active_probability(samples, 0.1) == pytest.approx(0.5)
    assert samples_crps_kw(
        ((3.0, 1.0),), ((3.0, 1.0),)
    ) == pytest.approx(0.0, abs=1e-12)
    assert samples_crps_kw(samples, samples) == pytest.approx(0.75)


def _synthetic_observations(days: int = 12):
    observations = []
    start = date(2026, 1, 1)
    for offset in range(days):
        day = start + timedelta(days=offset)
        temp = 2.0 + (offset % 5)
        for minute in (0, 5, 10, 15, 20, 25):
            when = datetime.combine(
                day, datetime.min.time(), tzinfo=timezone.utc
            ) + timedelta(hours=12, minutes=minute)
            power = 100.0 + max(0.0, 15.0 - temp) * 120.0
            if offset % 3 == 0:
                power += 250.0
            observations.append(
                HistogramObservation(
                    when=when,
                    power_w=power,
                    weight=1.0,
                    temperature_c=temp,
                    trailing_temperature_c=temp - 0.5,
                    regime="space",
                )
            )
    return observations


def test_fit_selects_window_and_round_trips_model():
    observations = _synthetic_observations()
    params = HistogramForecastParams(
        candidate_windows=(2, 5),
        selection_days=4,
        scheduled_window_days=2,
        regime_mode="sample",
    )
    model = fit_heatpump_histogram(
        observations,
        HeatPumpSchedule.from_config(None),
        timezone="UTC",
        params=params,
    )
    assert model.selected_window_days in (2, 5)
    assert model.validation["validation_slots"] > 0
    assert model.sources

    when = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    samples = model.predict_distribution(
        when, temperature_c=4.0, trailing_temperature_c=3.5
    )
    assert samples
    assert sum(weight for _, weight in samples) == pytest.approx(1.0)
    assert samples_mean(samples) > 0.0

    restored = HeatPumpHistogramModel.from_dict(model.to_dict())
    assert restored.selected_window_days == model.selected_window_days
    restored_samples = restored.predict_distribution(
        when, temperature_c=4.0, trailing_temperature_c=3.5
    )
    assert len(restored_samples) == len(samples)
    for (kw_a, weight_a), (kw_b, weight_b) in zip(
        samples, restored_samples
    ):
        assert kw_a == pytest.approx(kw_b)
        assert weight_a == pytest.approx(weight_b)


def _write_weather(path, rows):
    with path.open("w", encoding="utf-8") as handle:
        handle.write("timestamp,series,value\n")
        for stamp, value in rows:
            handle.write(f"{stamp},temperature_c,{value}\n")


def test_profile_loader_reads_25w_bins_and_weather(tmp_path):
    profile_dir = tmp_path / "load_profile"
    profile_dir.mkdir()
    payload = {
        "version": 1,
        "date": "2026-01-01",
        "bin_width_w": 25.0,
        "slots": [
            {
                "index": index,
                "closed": True,
                "coverage_s": {},
                "bins_s": {},
            }
            for index in range(48)
        ],
    }
    payload["slots"][24]["bins_s"] = {
        "heatpump": {"10": 100.0, "20": 50.0}
    }
    (profile_dir / "2026-01-01.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    weather = tmp_path / "weather.csv"
    _write_weather(weather, [("2026-01-01T12:00:00", "7.0")])
    observations = load_profile_observations(
        profile_dir,
        weather,
        HeatPumpSchedule.from_config(None),
        series_key="heatpump",
        timezone_name="UTC",
        trailing_hours=0,
    )
    assert len(observations) == 2
    assert observations[0].power_w == pytest.approx(262.5)
    assert observations[0].weight == pytest.approx(100.0)
    assert observations[1].power_w == pytest.approx(512.5)
    assert observations[0].temperature_c == pytest.approx(7.0)
    assert observations[0].regime == "space"


def test_influx_loader_averages_five_minute_bins(tmp_path):
    influx = tmp_path / "influx.csv.gz"
    rows = [
        "timestamp,series,value",
        "2026-01-01T12:00:00+00:00,heatpump,1000",
        "2026-01-01T12:00:00+00:00,heatpump,1200",
        "2026-01-01T12:05:00+00:00,heatpump,2000",
    ]
    with gzip.open(influx, "wt", encoding="utf-8") as handle:
        handle.write("\n".join(rows) + "\n")
    weather = tmp_path / "weather.csv"
    _write_weather(
        weather,
        [
            ("2026-01-01T11:00:00", "5.0"),
            ("2026-01-01T12:00:00", "6.0"),
        ],
    )
    observations = load_influx_observations(
        influx,
        weather,
        HeatPumpSchedule.from_config(None),
        timezone_name="UTC",
        trailing_hours=2,
    )
    assert len(observations) == 2
    assert observations[0].power_w == pytest.approx(1100.0)
    assert observations[0].temperature_c == pytest.approx(6.0)
    assert observations[0].trailing_temperature_c == pytest.approx(5.5)
