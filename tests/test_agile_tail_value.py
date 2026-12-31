"""Tests for representative Agile tails and continuation value curves."""

from datetime import date, datetime, timedelta, time, timezone
from pathlib import Path

import pytest

from evse_controller.agile_tail_value import (
    build_tail_value_model,
    load_price_series,
    load_tail_value_model,
    predict_tail_profiles,
    record_price_rates,
    save_tail_value_model,
)
from evse_controller.planner.dp import DpPlanner, PlannerSlot
from evse_controller.tariffs.octopus.battery_efficiency import (
    BatteryEfficiencyModel,
)


def _rate_rows(day, base):
    rows = []
    for slot in range(48):
        start = datetime.combine(day, time.min) + timedelta(
            minutes=30 * slot
        )
        end = start + timedelta(minutes=30)
        rows.append(
            {
                "start": start.replace(tzinfo=timezone.utc),
                "end": end.replace(tzinfo=timezone.utc),
                "rate": base + slot * 0.1,
            }
        )
    return rows


def test_record_and_load_price_history_by_day(tmp_path):
    day = date(2026, 12, 30)
    written = record_price_rates(
        tmp_path,
        series="import",
        region="K",
        product_code="P",
        rates=_rate_rows(day, 10.0),
    )
    loaded = load_price_series(
        tmp_path, series="import", region="K"
    )

    assert written == 1
    assert set(loaded) == {day}
    assert loaded[day][0] == pytest.approx(10.0)
    assert loaded[day][47] == pytest.approx(14.7)


def test_predict_tail_profiles_uses_blend_and_does_not_read_future(tmp_path):
    known = date(2026, 12, 20)
    for lag in range(7):
        day = known - timedelta(days=lag)
        record_price_rates(
            tmp_path,
            series="export",
            region="K",
            product_code="P",
            rates=_rate_rows(day, float(7 - lag)),
        )
    # Future actual data present in the cache must be ignored.
    future = known + timedelta(days=1)
    record_price_rates(
        tmp_path,
        series="export",
        region="K",
        product_code="P",
        rates=_rate_rows(future, 999.0),
    )

    predicted = predict_tail_profiles(
        tmp_path,
        series="export",
        region="K",
        known_day=known,
        future_days=[future, future + timedelta(days=1)],
    )

    assert predicted is not None
    # known day base is 7.0; previous seven values are 1..7, median 4.0,
    # so the next day blends 7 and 4 to 5.5.
    assert predicted[future][0] == pytest.approx(5.5)
    assert predicted[future][47] == pytest.approx(5.5 + 4.7)
    # The second predicted day uses the first prediction as its previous day;
    # the seven-day window now includes that prediction and excludes day -7.
    assert predicted[future + timedelta(days=1)][0] == pytest.approx(
        5.25
    )


def test_build_and_round_trip_tail_value_model(tmp_path):
    planner = DpPlanner(
        efficiency_model=BatteryEfficiencyModel(capacity_kwh=48.292),
        capacity_kwh=48.292,
        soc_step_percent=1.0,
        min_current_a=3.0,
        charge_cap_percent=90.0,
        protection_floor_percent=20.0,
        discharge_floor_percent=25.0,
        target_soc_percent=None,
        terminal_energy_value_p_per_kwh=0.0,
        voltage_v=240.0,
    )
    tail_dates = [date(2026, 12, 29), date(2026, 12, 30)]
    import_rows = [
        [5.0 + (slot % 8) for slot in range(48)]
        for _ in tail_dates
    ]
    export_rows = [
        [2.0 + (slot % 4) for slot in range(48)]
        for _ in tail_dates
    ]
    load_rows = [(0.5, ((0.5, 1.0),)) for _ in range(48)]

    model = build_tail_value_model(
        region="K",
        anchor_date=date(2026, 12, 28),
        tail_dates=tail_dates,
        import_rows=import_rows,
        export_rows=export_rows,
        load_rows=load_rows,
        planner=planner,
        output_soc_step_percent=0.5,
        max_charge_current_a=16.0,
        max_discharge_current_a=16.0,
        metadata={"region": "K", "tail_days": 2},
        model_id="fixed-test-id",
    )

    assert model is not None
    curve = model["terminal_credit_p"]
    assert len(curve) == 201
    assert curve[0] == pytest.approx(0.0)
    assert curve[-1] >= curve[0]
    assert len(model["marginal_value_p_per_percent"]) == 200
    save_tail_value_model(tmp_path, model)
    loaded = load_tail_value_model(tmp_path, "fixed-test-id")
    assert loaded is not None
    assert loaded["terminal_credit_p"] == curve
    assert loaded["tail_days"] == 2
