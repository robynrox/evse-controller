"""Tests for the walk-forward Agile price predictor comparison tool."""

from datetime import date, timedelta
import json
from pathlib import Path

import pytest

from evse_controller.tools import compare_agile_price_predictors as compare
from evse_controller.tools.fetch_agile_history import day_path, write_day


def _write_day(cache_dir, series, region, day, rates):
    rows = []
    for slot, rate in sorted(rates.items()):
        hour = slot // 2
        minute = 30 if slot % 2 else 0
        start = (
            f"{day.isoformat()}T{hour:02d}:{minute:02d}:00+00:00"
        )
        end_hour = hour
        end_minute = minute + 30
        end_day = day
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


def test_previous_day_predictor_scores_one_day_ahead(tmp_path):
    root = tmp_path / "cache"
    start = date(2026, 12, 1)
    for offset in range(10):
        day = start + timedelta(days=offset)
        _write_day(
            root,
            "export",
            "K",
            day,
            {0: 10.0 + offset, 1: 20.0 + 2 * offset},
        )
    loaded = compare.read_series_days(root, "export", "K")
    previous = next(
        predictor
        for predictor in compare.build_predictors()
        if predictor.name == "previous_day"
    )
    accumulators, evaluated_days = compare.evaluate_series(
        loaded, [previous], min_history_days=7
    )

    assert evaluated_days == 3
    metrics = accumulators["previous_day"].as_dict()
    assert metrics["samples"] == 6
    assert metrics["mae_p"] == pytest.approx(1.5)
    assert metrics["bias_p"] == pytest.approx(-1.5)


def test_custom_fir_weights_are_normalised():
    predictor = next(
        predictor
        for predictor in compare.build_predictors(["1,1"])
        if predictor.name == "fir_custom_1"
    )
    target = date(2026, 12, 10)
    history = [
        (date(2026, 12, 9), 10.0),
        (date(2026, 12, 8), 20.0),
    ]

    assert predictor.function(history, target) == pytest.approx(15.0)


def test_cli_writes_summary_and_evaluation_csv(tmp_path):
    cache_dir = tmp_path / "cache"
    start = date(2026, 12, 1)
    for offset in range(4):
        day = start + timedelta(days=offset)
        _write_day(
            cache_dir,
            "export",
            "K",
            day,
            {0: 10.0 + offset, 1: 20.0 + offset},
        )

    code = compare.main(
        [
            "--cache-dir",
            str(cache_dir),
            "--series",
            "export",
            "--regions",
            "K",
            "--min-history-days",
            "2",
            "--fir-weights",
            "0.6,0.3,0.1",
            "--output-dir",
            str(tmp_path / "out"),
            "--quiet",
        ]
    )

    assert code == 0
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    aggregate = summary["series"]["export"]["aggregate"]
    assert aggregate["previous_day"]["samples"] > 0
    assert "fir_custom_1" in aggregate
    assert (
        summary["series"]["export"]["regions"]["K"]["evaluated_days"] == 2
    )
    csv_text = (tmp_path / "out" / "evaluation.csv").read_text()
    assert "previous_day" in csv_text
