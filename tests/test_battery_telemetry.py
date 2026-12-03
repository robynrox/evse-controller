"""Passive battery telemetry recording, aggregation and report page."""

from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Flask
import pytest

from evse_controller.battery_telemetry import (
    BatteryTelemetryRecorder,
    BatteryTelemetryStore,
    PowerSample,
    SocTransition,
    aggregate_power,
    aggregate_power_by_current,
    aggregate_soc_steps,
)
from evse_controller.web.battery_telemetry_routes import (
    register_battery_telemetry_routes,
)


DAY = date(2026, 12, 3)
TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "evse_controller"
    / "templates"
)


def _ts(seconds: float) -> str:
    return (
        datetime(2026, 12, 3, 0, 0) + timedelta(seconds=seconds)
    ).isoformat()


def test_store_round_trips_power_and_soc_records(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    store.record_power(
        PowerSample(
            ts=_ts(0),
            soc=50,
            setpoint_a=10.0,
            desired_a=10.0,
            state_current_a=10.0,
            ac_current_a=9.8,
            ac_power_w=2350.0,
            dc_power_w=2200.0,
            ac_voltage_v=240.0,
            dc_voltage_v=380.0,
            dc_current_a=5.8,
            efficiency_pct=93.6,
            state="CHARGING",
        )
    )
    store.record_soc_transition(
        SocTransition(
            ts=_ts(600),
            started_ts=_ts(0),
            start_soc=50,
            end_soc=51,
            energy_wh=500.0,
            ac_energy_wh=535.0,
            duration_s=600.0,
            avg_dc_power_w=3000.0,
            avg_ac_power_w=3210.0,
            avg_setpoint_a=10.0,
            samples=10,
        )
    )

    assert store.available_days() == [DAY]
    assert store.power_samples(days=7, today=DAY)[0]["soc"] == 50
    assert store.soc_transitions(days=7, today=DAY)[0]["energy_wh"] == 500.0
    assert store.power_samples(days=1, today=date(2026, 12, 2)) == []


def test_recorder_integrates_dc_energy_between_soc_changes(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(
        store, sample_interval_s=30.0
    )
    base = datetime(2026, 12, 3, 0, 0).timestamp()

    # 10 minutes at 3 kW from 50% to 51% = 500 Wh for that step.
    for second in range(0, 601, 60):
        recorder.observe(
            now=base + float(second),
            soc=50 if second < 600 else 51,
            setpoint_a=10.0,
            desired_a=10.0,
            state_current_a=10.0,
            ac_current_a=9.8,
            ac_power_w=3210.0,
            dc_power_w=3000.0,
            ac_voltage_v=240.0,
            dc_voltage_v=380.0,
            dc_current_a=7.9,
            efficiency_pct=93.5,
            state="CHARGING",
        )

    transitions = store.soc_transitions(days=7, today=DAY)
    assert len(transitions) == 1
    transition = transitions[0]
    assert transition["start_soc"] == 50
    assert transition["end_soc"] == 51
    assert transition["energy_wh"] == pytest.approx(500.0)
    assert transition["avg_dc_power_w"] == pytest.approx(3000.0)
    assert transition["duration_s"] == pytest.approx(600.0)

    samples = store.power_samples(days=7, today=DAY)
    assert len(samples) == 11
    assert samples[0]["setpoint_a"] == 10.0


def test_recorder_resets_across_a_disconnect(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store, sample_interval_s=30.0)

    recorder.observe(
        now=0.0,
        soc=50,
        setpoint_a=10.0,
        dc_power_w=3000.0,
        state="CHARGING",
    )
    recorder.observe(
        now=60.0,
        soc=50,
        setpoint_a=0.0,
        dc_power_w=0.0,
        state="DISCONNECTED",
        connected=False,
    )
    recorder.observe(
        now=120.0,
        soc=51,
        setpoint_a=10.0,
        dc_power_w=3000.0,
        state="CHARGING",
    )

    # The reconnect starts a new interval; it must not attribute the gap to a
    # 50 -> 51 transition.
    assert store.soc_transitions(days=7, today=DAY) == []


def test_soc_steps_split_jumps_and_reject_implausible_energy():
    transitions = [
        {
            "start_soc": 50,
            "end_soc": 53,
            "energy_wh": 1500.0,
            "duration_s": 900.0,
            "avg_dc_power_w": 1666.0,
        },
        {
            "start_soc": 60,
            "end_soc": 61,
            "energy_wh": 5.0,
            "duration_s": 600.0,
            "avg_dc_power_w": 3000.0,
        },
        {
            "start_soc": 70,
            "end_soc": 69,
            "energy_wh": -480.0,
            "duration_s": 600.0,
            "avg_dc_power_w": -2880.0,
        },
    ]

    result = aggregate_soc_steps(transitions)

    assert result["charge"][50].mean == pytest.approx(500.0)
    assert result["charge"][51].mean == pytest.approx(500.0)
    assert result["charge"][52].mean == pytest.approx(500.0)
    assert 60 not in result["charge"]
    assert result["discharge"][70].mean == pytest.approx(480.0)


def test_two_point_soc_jump_is_split_across_both_steps():
    result = aggregate_soc_steps(
        [
            {
                "start_soc": 50,
                "end_soc": 52,
                "energy_wh": 1000.0,
                "duration_s": 600.0,
                "avg_dc_power_w": 6000.0,
            }
        ]
    )

    assert result["charge"][50].mean == pytest.approx(500.0)
    assert result["charge"][51].mean == pytest.approx(500.0)
    assert result["charge"][50].samples == 1
    assert result["charge"][51].samples == 1


def test_power_aggregation_splits_direction_and_setpoint():
    samples = [
        {
            "soc": 50,
            "setpoint_a": 10.0,
            "ac_power_w": 2400.0,
            "dc_power_w": 2200.0,
            "efficiency_pct": 92.0,
        },
        {
            "soc": 50,
            "setpoint_a": 10.0,
            "ac_power_w": 2300.0,
            "dc_power_w": 2100.0,
            "efficiency_pct": 91.0,
        },
        {
            "soc": 51,
            "setpoint_a": -8.0,
            "ac_power_w": -1900.0,
            "dc_power_w": -2000.0,
            "efficiency_pct": 95.0,
        },
    ]

    charge = aggregate_power(samples, "charge")
    assert charge["currents"] == [10]
    assert charge["rows"][0]["soc"] == 50
    cell = charge["rows"][0]["cells"][0]
    assert cell["ac_w"].mean == pytest.approx(2350.0)
    assert cell["w_per_a"].mean == pytest.approx(235.0)
    assert cell["efficiency"].mean == pytest.approx(91.5)

    discharge = aggregate_power(samples, "discharge")
    assert discharge["currents"] == [8]
    assert discharge["rows"][0]["soc"] == 51
    assert discharge["rows"][0]["cells"][0]["ac_w"].mean == pytest.approx(
        1900.0
    )

    by_current = aggregate_power_by_current(samples, "charge")
    assert by_current[0]["current_a"] == 10
    assert by_current[0]["ac_w"].samples == 2


def _client(store):
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_battery_telemetry_routes(app, store=store)
    return app.test_client()


def test_page_renders_empty_state(tmp_path):
    response = _client(BatteryTelemetryStore(tmp_path)).get(
        "/reports/battery-telemetry"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Battery telemetry" in body
    assert "No SoC-step data yet" in body
    assert "No charge power samples yet" in body


def test_page_renders_the_tables(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    store.record_soc_transition(
        SocTransition(
            ts=_ts(600),
            started_ts=_ts(0),
            start_soc=50,
            end_soc=51,
            energy_wh=500.0,
            ac_energy_wh=535.0,
            duration_s=600.0,
            avg_dc_power_w=3000.0,
            avg_ac_power_w=3210.0,
            avg_setpoint_a=10.0,
            samples=10,
        )
    )
    store.record_power(
        PowerSample(
            ts=_ts(0),
            soc=50,
            setpoint_a=10.0,
            desired_a=10.0,
            state_current_a=10.0,
            ac_current_a=9.8,
            ac_power_w=2350.0,
            dc_power_w=2200.0,
            ac_voltage_v=240.0,
            dc_voltage_v=380.0,
            dc_current_a=5.8,
            efficiency_pct=93.6,
            state="CHARGING",
        )
    )

    response = _client(store).get("/reports/battery-telemetry?days=all")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "500 Wh" in body
    assert "2,350 W" in body
    assert "10 A" in body
    assert "93.6%" in body
