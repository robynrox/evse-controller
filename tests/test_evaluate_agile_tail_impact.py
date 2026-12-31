"""Tests for the Agile-tail DP sensitivity tool."""

from datetime import date, timedelta
import json

import pytest

from evse_controller.tools import compare_agile_price_predictors as compare
from evse_controller.tools import evaluate_agile_tail_impact as tail
from evse_controller.tools.fetch_agile_history import day_path, write_day


def _write_day(cache_dir, series, region, day, rates):
    rows = []
    for slot, rate in sorted(rates.items()):
        hour = slot // 2
        minute = 30 if slot % 2 else 0
        start = f"{day.isoformat()}T{hour:02d}:{minute:02d}:00+00:00"
        end_day = day
        end_hour = hour
        end_minute = minute + 30
        if end_minute >= 60:
            end_minute -= 60
            end_hour += 1
        if end_hour >= 24:
            end_hour -= 24
            end_day = day + timedelta(days=1)
        end = (
            f"{end_day.isoformat()}T{end_hour:02d}:{end_minute:02d}:00+00:00"
        )
        rows.append({"start": start, "end": end, "rate": float(rate)})
    write_day(
        day_path(cache_dir, series, region, day),
        {
            "version": 1,
            "series": series,
            "region": region,
            "product_code": "TEST",
            "date": day.isoformat(),
            "fetched_at": "2026-12-31T00:00:00+00:00",
            "rates": rows,
        },
    )


def test_predict_tail_profile_uses_known_prices_and_carries_prediction():
    days = {
        date(2026, 12, 16): {slot: 10.0 for slot in range(48)},
        date(2026, 12, 17): {slot: 11.0 for slot in range(48)},
        date(2026, 12, 18): {slot: 999.0 for slot in range(48)},
    }
    previous = next(
        p for p in compare.build_predictors() if p.name == "previous_day"
    )
    known_day = date(2026, 12, 17)

    first = tail.predict_tail_profile(
        previous, days, known_day, date(2026, 12, 18)
    )
    # Even though the actual future day is present in ``days``, prediction
    # only uses history through the known horizon.
    assert first[0] == 11.0

    cache = {
        slot: [(date(2026, 12, 17), 11.0)]
        for slot in range(48)
    }
    first = tail.predict_tail_profile(
        previous,
        days,
        known_day,
        date(2026, 12, 18),
        history_cache=cache,
    )
    second = tail.predict_tail_profile(
        previous,
        days,
        known_day,
        date(2026, 12, 19),
        history_cache=cache,
    )
    assert first[0] == 11.0
    assert second[0] == 11.0


def test_select_sample_days_requires_complete_horizon_and_history():
    start = date(2026, 12, 1)
    days = [start + timedelta(days=offset) for offset in range(24)]
    # Remove one tail day so days whose horizon crosses the gap are skipped.
    complete = [day for day in days if day != date(2026, 12, 18)]

    samples = tail.select_sample_days(
        complete, sample_every=2, max_samples=10, history_days=14
    )
    long_samples = tail.select_sample_days(
        days,
        sample_every=2,
        max_samples=10,
        history_days=14,
        tail_days=3,
    )

    assert samples
    assert all(day + timedelta(days=3) != date(2026, 12, 18) for day in samples)
    assert all(day - timedelta(days=13) in complete for day in samples)
    assert long_samples
    assert all(day + timedelta(days=4) in days for day in long_samples)


def test_main_scores_exact_predictor_against_oracle_with_near_zero_regret(
    tmp_path,
):
    cache = tmp_path / "cache"
    start = date(2026, 12, 1)
    import_profile = {
        slot: 5.0 + 4.0 * (1 if 32 <= slot < 40 else 0) + 0.2 * (slot % 5)
        for slot in range(48)
    }
    export_profile = {
        slot: 2.0 + 3.0 * (1 if 32 <= slot < 40 else 0) + 0.1 * (slot % 4)
        for slot in range(48)
    }
    for offset in range(20):
        day = start + timedelta(days=offset)
        _write_day(cache, "import", "K", day, import_profile)
        _write_day(cache, "export", "K", day, export_profile)

    code = tail.main(
        [
            "--cache-dir",
            str(cache),
            "--target-series",
            "both",
            "--regions",
            "K",
            "--start",
            "2026-12-16",
            "--end",
            "2026-12-16",
            "--sample-every",
            "1",
            "--max-samples",
            "1",
            "--predictors",
            "previous_day",
            "--soc-step",
            "1.0",
            "--load-profile-dir",
            str(tmp_path / "no_profile"),
            "--vehicles-file",
            str(tmp_path / "vehicles.json"),
            "--vehicle-models-dir",
            str(tmp_path / "vehicle_models"),
            "--output-dir",
            str(tmp_path / "out"),
            "--quiet",
        ]
    )

    assert code == 0
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    metrics = summary["aggregate"]["predictor:previous_day"]
    assert metrics["samples"] == 1
    assert metrics["kind_match_pct"] == pytest.approx(100.0)
    assert metrics["exact_match_pct"] == pytest.approx(100.0)
    assert metrics["mean_regret_p"] == pytest.approx(0.0, abs=1e-6)
    assert (tmp_path / "out" / "samples.csv").exists()


def test_sensitivity_scenarios_cover_bias_and_scale():
    names = {scenario.name for scenario in tail.sensitivity_scenarios()}
    assert {"bias+1p", "bias-2p", "scale+10", "noise1p", "shift+30m"} <= names
