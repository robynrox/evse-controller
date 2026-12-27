"""Tests for the heat-pump histogram research harness."""

import gzip
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from evse_controller.tools import heatpump_histogram_research as research


def test_daily_window_wraps_across_midnight():
    window = research.parse_window("23:30-00:30")
    zone = ZoneInfo("Europe/London")

    def at(day, hour, minute):
        return datetime(2026, 1, day, hour, minute, tzinfo=zone)

    assert research.window_contains(window, at(1, 23, 30))
    assert research.window_contains(window, at(1, 23, 55))
    assert research.window_contains(window, at(2, 0, 0))
    assert research.window_contains(window, at(2, 0, 29))
    assert not research.window_contains(window, at(2, 0, 30))
    assert not research.window_contains(window, at(1, 23, 29))


def test_weekly_legionella_window_uses_start_weekday_across_midnight():
    # 2026-01-04 is a Sunday.
    window = research.parse_window("Sun 23:30-00:30")
    zone = ZoneInfo("Europe/London")

    def at(day, hour, minute):
        return datetime(2026, 1, day, hour, minute, tzinfo=zone)

    assert research.window_contains(window, at(4, 23, 45))
    assert research.window_contains(window, at(5, 0, 15))
    assert not research.window_contains(window, at(5, 23, 45))
    assert not research.window_contains(window, at(4, 23, 0))
    # A Monday midnight belongs to Sunday's weekly cycle, not a Monday one.
    monday = research.parse_window("Mon 23:30-00:30")
    assert not research.window_contains(monday, at(5, 0, 15))


def test_classify_window_prefers_legionella_then_dhw():
    zone = ZoneInfo("Europe/London")
    when = datetime(2026, 1, 4, 23, 45, tzinfo=zone)
    dhw = [research.parse_window("23:30-00:30")]
    leg = [research.parse_window("Sun 23:30-00:30")]

    assert research.classify_window(when, dhw, leg) == "legionella"
    assert research.classify_window(when, dhw, []) == "dhw"
    other = datetime(2026, 1, 5, 12, 0, tzinfo=zone)
    assert research.classify_window(other, dhw, leg) == "space"


def _obs(
    day, slot, power_w, temp, regime="space", trailing=None, solar=None
):
    local = datetime(2026, 1, day, slot // 2, 30 * (slot % 2),
                     tzinfo=ZoneInfo("Europe/London"))
    return research.Observation(
        when=local,
        day=local.date(),
        slot=slot,
        weekday=local.weekday(),
        power_w=power_w,
        temperature_c=temp,
        regime=regime,
        trailing_temperature_c=trailing,
        solar_irradiance_wm2=solar,
    )


def test_weighted_histogram_uses_temperature_and_recency_weights():
    samples = [
        _obs(1, 24, 1000.0, 10.0),
        _obs(2, 24, 2000.0, 12.0),
        _obs(3, 24, 3000.0, 10.0),
    ]

    result = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 4),
        target_temp=10.0,
        regime="space",
        window_days=3,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=1.0,
    )

    assert result is not None
    probs = result["probabilities"]
    # Day 3 has weight 1 and temp match (3.0 kW); day 2 has weight
    # 2/3 * exp(-2) (2.0 kW); day 1 has age 3, weight 1/3 and temp match
    # (1.0 kW).
    newest = probs[30]     # 3.0 kW, day 3
    warm = probs[20]       # 2.0 kW, day 2
    oldest = probs[10]     # 1.0 kW, day 1
    assert newest > oldest > warm
    assert result["mean_kw"] == pytest.approx(
        3.0 * newest + 2.0 * warm + 1.0 * oldest
    )
    assert 1.0 < result["effective_days"] < 3.0
    assert result["median_kw"] == 3.0


def test_weighted_histogram_uniform_recency_ignores_day_age():
    samples = [
        _obs(1, 24, 1000.0, 10.0),
        _obs(3, 24, 3000.0, 10.0),
    ]
    linear = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 4),
        target_temp=10.0,
        regime="space",
        window_days=3,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=10.0,
    )
    uniform = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 4),
        target_temp=10.0,
        regime="space",
        window_days=3,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=10.0,
        recency_mode="uniform",
    )
    assert linear is not None and uniform is not None
    assert linear["mean_kw"] > uniform["mean_kw"]
    assert uniform["mean_kw"] == pytest.approx(2.0, abs=1e-9)


def test_weighted_histogram_weekday_weighting_for_dhw():
    # 2026-01-11 is Sunday; Jan 4 Sun, Jan 1 Thu.
    samples = [
        _obs(1, 47, 500.0, 5.0, regime="dhw"),   # Thursday
        _obs(4, 47, 3000.0, 5.0, regime="dhw"),  # Sunday
    ]
    uniform = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 11),
        target_temp=None,
        regime="dhw",
        window_days=10,
        bin_width_w=100.0,
        bin_count=40,
        weekday_mode="uniform",
    )
    weekly = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 11),
        target_temp=None,
        regime="dhw",
        window_days=10,
        bin_width_w=100.0,
        bin_count=40,
        weekday_mode="weekly",
        weekday_other_weight=0.25,
    )

    assert uniform is not None and weekly is not None
    assert weekly["probabilities"][30] > uniform["probabilities"][30]
    assert weekly["probabilities"][5] < uniform["probabilities"][5]


def test_mixed_histogram_weights_partially_scheduled_slot():
    # 23:30 slot is 2/3 DHW at 3 kW and 1/3 space heating at 0.5 kW.
    samples = []
    for day in range(1, 4):
        samples.append(_obs(day, 47, 3000.0, 10.0, regime="dhw"))
        samples.append(_obs(day, 47, 500.0, 10.0, regime="space"))
    items = [
        _obs(4, 47, 3000.0, 10.0, regime="dhw"),
        _obs(4, 47, 3000.0, 10.0, regime="dhw"),
        _obs(4, 47, 500.0, 10.0, regime="space"),
    ]
    assert research._regime_fractions(items) == pytest.approx(
        {"dhw": 2 / 3, "space": 1 / 3}
    )
    assert research._slot_category(items) == "dhw"
    result = research.mixed_weighted_histogram(
        samples,
        target_day=date(2026, 1, 4),
        target_temp=10.0,
        regime_fractions=research._regime_fractions(items),
        window_days=3,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=1.0,
        weekday_mode="uniform",
    )
    assert result is not None
    assert result["mean_kw"] == pytest.approx(2 / 3 * 3.0 + 1 / 3 * 0.5)
    assert result["probabilities"][30] == pytest.approx(2 / 3)
    assert result["probabilities"][5] == pytest.approx(1 / 3)


def test_unconditioned_space_histogram_ignores_temperature():
    samples = [
        _obs(1, 24, 1000.0, 0.0),
        _obs(2, 24, 2000.0, 20.0),
    ]
    baseline = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 3),
        target_temp=0.0,
        regime="space",
        window_days=2,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=None,
        recency_mode="uniform",
    )
    conditioned = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 3),
        target_temp=0.0,
        regime="space",
        window_days=2,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=1.0,
        recency_mode="uniform",
    )
    assert baseline is not None and conditioned is not None
    assert baseline["probabilities"][10] == pytest.approx(0.5)
    assert baseline["probabilities"][20] == pytest.approx(0.5)
    assert conditioned["probabilities"][10] > 0.99


def test_trailing_temperature_kernel_conditions_the_histogram():
    samples = [
        _obs(1, 24, 1000.0, 5.0, trailing=5.0),
        _obs(2, 24, 2000.0, 5.0, trailing=15.0),
    ]
    result = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 3),
        target_temp=5.0,
        regime="space",
        window_days=2,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=10.0,
        recency_mode="uniform",
        target_trailing_temp=5.0,
        trailing_bandwidth_c=1.0,
    )
    assert result is not None
    assert result["probabilities"][10] > 0.999


def test_active_probability_calibration_moves_probability_mass():
    probabilities = [0.8, 0.0, 0.0, 0.2]  # 0.2 active at >=100 W
    candidate = {
        "probabilities": tuple(probabilities),
        "mean_kw": 0.08,
        "median_kw": 0.05,
        "effective_days": 1.0,
        "matched_samples": 1,
    }
    calibrated = research._calibrate_active_probability(
        candidate, 0.2, bin_width_w=100.0
    )
    assert research.histogram_active_probability(
        calibrated["probabilities"], 100.0
    ) == pytest.approx(0.4)
    assert calibrated["probabilities"][0] == pytest.approx(0.6)
    assert calibrated["probabilities"][3] == pytest.approx(0.4)


def test_blend_histogram_candidates_mixes_probabilities():
    first = {
        "probabilities": tuple(
            1.0 if index == 10 else 0.0 for index in range(40)
        ),
        "mean_kw": 1.0,
        "median_kw": 1.0,
        "effective_days": 10.0,
        "matched_samples": 100,
    }
    second = {
        "probabilities": tuple(
            1.0 if index == 20 else 0.0 for index in range(40)
        ),
        "mean_kw": 2.0,
        "median_kw": 2.0,
        "effective_days": 20.0,
        "matched_samples": 200,
    }
    blended = research._blend_histogram_candidates(
        [(0.75, first), (0.25, second)], bin_width_w=100.0
    )
    assert blended is not None
    assert blended["probabilities"][10] == pytest.approx(0.75)
    assert blended["probabilities"][20] == pytest.approx(0.25)
    assert blended["mean_kw"] == pytest.approx(1.25)
    assert blended["effective_days"] == pytest.approx(12.5)


def test_solar_kernel_conditions_the_histogram():
    samples = [
        _obs(1, 24, 1000.0, 5.0, solar=0.0),
        _obs(2, 24, 2000.0, 5.0, solar=600.0),
    ]
    result = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 3),
        target_temp=5.0,
        regime="space",
        window_days=2,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=10.0,
        recency_mode="uniform",
        target_solar_wm2=0.0,
        solar_bandwidth_wm2=100.0,
    )
    assert result is not None
    assert result["probabilities"][10] > 0.999


def test_exponential_recency_weights_recent_days():
    samples = [
        _obs(1, 24, 1000.0, 10.0),
        _obs(3, 24, 3000.0, 10.0),
    ]
    exponential = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 4),
        target_temp=10.0,
        regime="space",
        window_days=3,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=10.0,
        recency_mode="exp",
        recency_half_life_days=1.0,
    )
    linear = research.weighted_histogram(
        samples,
        target_day=date(2026, 1, 4),
        target_temp=10.0,
        regime="space",
        window_days=3,
        bin_width_w=100.0,
        bin_count=40,
        bandwidth_c=10.0,
        recency_mode="linear",
    )
    assert exponential is not None and linear is not None
    # Exponential half-life 1 gives 4:1 recent:old; linear gives 3:1.
    assert exponential["probabilities"][30] > linear["probabilities"][30]


def test_distribution_metrics_on_bimodal_histogram():
    probs = [0.5, 0.0, 0.0, 0.5]  # 50 W dormant / 350 W active
    assert research.histogram_quantile_kw(probs, 0.1, 100.0) == pytest.approx(
        0.05
    )
    assert research.histogram_quantile_kw(probs, 0.9, 100.0) == pytest.approx(
        0.35
    )
    assert research.histogram_interval_bounds_w(
        probs, 0.1, 0.9, 100.0
    ) == pytest.approx((0.0, 400.0))
    assert research.histogram_active_probability(probs, 100.0) == pytest.approx(
        0.5
    )
    assert research.pinball_loss_kw(
        0.2, [300.0], 0.5
    ) == pytest.approx(0.05)
    assert research.pinball_loss_kw(
        0.4, [300.0], 0.5
    ) == pytest.approx(0.05)


def test_histogram_crps_is_zero_at_centre_and_counts_within_bin_error():
    probs = [0.0] * 10
    probs[5] = 1.0  # 500-600 W bin, centre 550 W

    assert research.histogram_crps_kw(
        probs, [550.0, 550.0], 100.0
    ) == pytest.approx(0.0, abs=1e-12)
    assert research.histogram_crps_kw(
        probs, [560.0], 100.0
    ) == pytest.approx(0.010, abs=1e-12)


def _write_tiny_inputs(tmp_path):
    influx = tmp_path / "influx.csv.gz"
    weather = tmp_path / "weather.csv"
    rows = ["timestamp,series,value"]
    weather_rows = ["timestamp,series,value"]
    start = date(2026, 1, 1)
    for offset in range(10):
        day = start + timedelta(days=offset)
        # A noon sample and a late-evening DHW sample.
        for hour, minute, power in (
            (12, 0, 1000.0 + 100.0 * offset),
            (23, 35, 2500.0 if offset % 2 else 500.0),
        ):
            stamp = f"{day.isoformat()}T{hour:02d}:{minute:02d}:00+00:00"
            rows.append(f"{stamp},heatpump,{power}")
        for hour in (12, 23):
            stamp = f"{day.isoformat()}T{hour:02d}:00:00"
            weather_rows.append(f"{stamp},temperature_c,10.0")
    with gzip.open(influx, "wt", encoding="utf-8") as handle:
        handle.write("\n".join(rows) + "\n")
    weather.write_text("\n".join(weather_rows) + "\n", encoding="utf-8")
    return influx, weather


def test_research_harness_runs_end_to_end(tmp_path):
    influx, weather = _write_tiny_inputs(tmp_path)
    out = tmp_path / "research"
    args = SimpleNamespace(
        influx=str(influx),
        weather=str(weather),
        forecast_weather=None,
        timezone="Europe/London",
        sample_minutes=5,
        dhw_window=["23:30-00:30"],
        legionella_window=[],
        test_days=2,
        test_end=None,
        window_days="3",
        bandwidths="1.0",
        bin_width_w=100.0,
        weekday_other_weight=0.25,
        recency_mode="linear",
        recency_half_life_days=180.0,
        trailing_hours=0,
        trailing_bandwidth_c=2.0,
        solar_series="none",
        solar_hours=1,
        solar_bandwidth_wm2=150.0,
        temperature_bin_c=2.0,
        current_min_samples=1,
        current_history_days=30,
        adaptive_window_days="2,3",
        adaptive_selection_days=2,
        adaptive_min_hold_days=1,
        adaptive_switch_margin=0.0,
        adaptive_weighting="hard",
        adaptive_blend_temperature=0.005,
        adaptive_calibration_scope="none",
        adaptive_calibration_days=0,
        output_dir=str(out),
        quiet=True,
    )

    summary = research.run(args)

    assert (out / "metrics.csv").exists()
    assert (out / "summary.json").exists()
    assert (out / "schedule_by_weekday.csv").exists()
    assert (out / "adaptive_metrics.csv").exists()
    assert (out / "adaptive_choices.csv").exists()
    adaptive = summary["adaptive_metrics"]
    assert {row["strategy"] for row in adaptive} == {"adaptive", "fixed"}
    assert summary["adaptive_choices"]
    assert summary["schedule"]["space"]["samples"] > 0
    assert summary["schedule"]["dhw"]["samples"] > 0
    rows = summary["metrics"]
    space = [row for row in rows if row["regime"] == "space"]
    dhw = [row for row in rows if row["regime"] == "dhw"]
    assert space and space[0]["slots"] == 2
    assert space[0]["current_p50_mae_kw"] is not None
    assert space[0]["crps_kw"] is not None
    assert space[0]["baseline_crps_kw"] is not None
    assert space[0]["pinball_50_kw"] is not None
    assert space[0]["interval_80_coverage"] is not None
    assert space[0]["active_probability_mae"] is not None
    assert space[0]["active_probability_bias"] is not None
    assert space[0]["below_interval_80_rate"] is not None
    assert space[0]["above_interval_80_rate"] is not None
    assert dhw and dhw[0]["bandwidth_c"] == 1.0
    weekday = [
        row for row in rows if row["weekday_mode"] == "weekly"
    ]
    assert weekday


def test_research_parser_supports_expected_arguments():
    parser = research.build_parser()
    args = parser.parse_args(
        [
            "--dhw-window",
            "23:30-00:30",
            "--legionella-window",
            "Sun 23:30-00:30",
            "--test-days",
            "60",
        ]
    )
    assert args.dhw_window == ["23:30-00:30"]
    assert args.legionella_window == ["Sun 23:30-00:30"]
    assert args.adaptive_window_days == ""
    assert args.adaptive_selection_days == 28
