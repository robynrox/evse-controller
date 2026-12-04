"""Passive battery telemetry recording, aggregation and report page."""

from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Flask
import pytest

from evse_controller.battery_telemetry import (
    BatteryTelemetryRecorder,
    BatteryTelemetryStore,
    PowerSegment,
    SocTransition,
    aggregate_power,
    aggregate_power_by_current,
    aggregate_soc_steps,
)
from evse_controller.web.battery_telemetry_routes import (
    register_battery_telemetry_routes,
)


DAY = date(2026, 12, 3)
BASE = datetime(2026, 12, 3, 0, 0).timestamp()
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


def _segment(**overrides) -> PowerSegment:
    values = {
        "ts": _ts(600),
        "started_ts": _ts(0),
        "soc": 50,
        "direction": "charge",
        "setpoint_a": 10.0,
        "desired_a": 10.0,
        "duration_s": 600.0,
        "settle_s": 0.0,
        "samples": 600,
        "ac_power_w": 2350.0,
        "dc_power_w": 2200.0,
        "ac_current_a": 9.8,
        "dc_current_a": 5.8,
        "ac_voltage_v": 240.0,
        "dc_voltage_v": 380.0,
        "efficiency_pct": 93.6,
        "ac_energy_wh": 391.7,
        "dc_energy_wh": 366.7,
        "state": "CHARGING",
    }
    values.update(overrides)
    return PowerSegment(**values)


def test_store_round_trips_power_segment_and_soc_records(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    store.record_power_segment(_segment())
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
    assert store.power_segments(days=7, today=DAY)[0]["soc"] == 50
    assert store.soc_transitions(days=7, today=DAY)[0]["energy_wh"] == 500.0
    assert store.power_segments(days=1, today=date(2026, 12, 2)) == []


def test_recorder_integrates_dc_energy_and_records_a_settled_segment(
    tmp_path,
):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)
    base = BASE

    # 10 minutes at 3 kW from 50% to 51% = 500 Wh for that step.  The first
    # 30 seconds are excluded from the power segment.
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

    segments = store.power_segments(days=7, today=DAY)
    assert len(segments) == 1
    segment = segments[0]
    assert segment["soc"] == 50
    assert segment["direction"] == "charge"
    assert segment["setpoint_a"] == pytest.approx(10.0)
    assert segment["duration_s"] == pytest.approx(570.0)
    assert segment["settle_s"] == pytest.approx(30.0)
    assert segment["ac_power_w"] == pytest.approx(3210.0)
    assert segment["dc_power_w"] == pytest.approx(3000.0)
    assert segment["samples"] == 10


def test_a_setpoint_change_closes_the_segment_and_restarts_settling(
    tmp_path,
):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)
    base = BASE

    def observe(second, setpoint):
        recorder.observe(
            now=base + second,
            soc=50,
            setpoint_a=setpoint,
            ac_power_w=setpoint * 240.0,
            dc_power_w=setpoint * 220.0,
            state="CHARGING" if setpoint else "PAUSED",
        )

    for second in (0, 30, 60, 90, 120):
        observe(second, 10.0)
    for second in (150, 180, 210, 240):
        observe(second, 8.0)
    recorder.reset()

    segments = store.power_segments(days=7, today=DAY)
    assert [round(item["setpoint_a"]) for item in segments] == [10, 8]
    assert segments[0]["duration_s"] == pytest.approx(120.0)
    assert segments[1]["duration_s"] == pytest.approx(60.0)


def test_a_soc_change_splits_the_segment_without_restarting_settling(
    tmp_path,
):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)
    base = BASE

    def observe(second, soc):
        recorder.observe(
            now=base + second,
            soc=soc,
            setpoint_a=10.0,
            ac_power_w=2400.0,
            dc_power_w=2200.0,
            state="CHARGING",
        )

    for second in (0, 30, 60, 90, 120):
        observe(second, 50)
    for second in (150, 180, 210, 240):
        observe(second, 51)
    recorder.reset()

    segments = store.power_segments(days=7, today=DAY)
    assert [item["soc"] for item in segments] == [50, 51]
    assert segments[0]["duration_s"] == pytest.approx(120.0)
    # The new SoC starts already settled; it does not lose another 30 s.
    assert segments[1]["duration_s"] == pytest.approx(90.0)


def test_a_segment_shorter_than_the_settle_window_is_not_recorded(
    tmp_path,
):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)

    recorder.observe(
        now=BASE,
        soc=50,
        setpoint_a=10.0,
        ac_power_w=2400.0,
        dc_power_w=2200.0,
        state="CHARGING",
    )
    recorder.observe(
        now=BASE + 20.0,
        soc=50,
        setpoint_a=10.0,
        ac_power_w=2400.0,
        dc_power_w=2200.0,
        state="CHARGING",
    )
    recorder.reset()

    assert store.power_segments(days=7, today=DAY) == []


def test_recorder_does_not_carry_soc_energy_across_a_disconnect(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)

    recorder.observe(
        now=BASE,
        soc=50,
        setpoint_a=10.0,
        dc_power_w=3000.0,
        state="CHARGING",
    )
    recorder.observe(
        now=BASE + 60.0,
        soc=50,
        setpoint_a=0.0,
        dc_power_w=0.0,
        state="DISCONNECTED",
        connected=False,
    )
    recorder.observe(
        now=BASE + 120.0,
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


def test_power_aggregation_is_weighted_by_segment_duration():
    segments = [
        {
            "soc": 50,
            "direction": "charge",
            "setpoint_a": 10.0,
            "duration_s": 100.0,
            "ac_power_w": 2400.0,
            "dc_power_w": 2200.0,
            "efficiency_pct": 92.0,
        },
        {
            "soc": 50,
            "direction": "charge",
            "setpoint_a": 10.0,
            "duration_s": 300.0,
            "ac_power_w": 2200.0,
            "dc_power_w": 2000.0,
            "efficiency_pct": 91.0,
        },
        {
            "soc": 51,
            "direction": "discharge",
            "setpoint_a": -8.0,
            "duration_s": 200.0,
            "ac_power_w": -1900.0,
            "dc_power_w": -2000.0,
            "efficiency_pct": 95.0,
        },
    ]

    charge = aggregate_power(segments, "charge")
    assert charge["currents"] == [10]
    assert charge["rows"][0]["soc"] == 50
    cell = charge["rows"][0]["cells"][0]
    assert cell["ac_w"].mean == pytest.approx(2250.0)
    assert cell["ac_w"].duration_s == pytest.approx(400.0)
    assert cell["ac_w"].segments == 2
    assert cell["w_per_a"].mean == pytest.approx(225.0)
    assert cell["efficiency"].mean == pytest.approx(91.25)

    discharge = aggregate_power(segments, "discharge")
    assert discharge["currents"] == [8]
    assert discharge["rows"][0]["soc"] == 51
    assert discharge["rows"][0]["cells"][0]["ac_w"].mean == pytest.approx(
        1900.0
    )

    by_current = aggregate_power_by_current(segments, "charge")
    assert by_current[0]["current_a"] == 10
    assert by_current[0]["ac_w"].segments == 2
    assert by_current[0]["ac_w"].duration_s == pytest.approx(400.0)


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
    assert "No settled charge power segments yet" in body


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
    store.record_power_segment(_segment())

    response = _client(store).get("/reports/battery-telemetry?days=all")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "500 Wh" in body
    assert "2,350 W" in body
    assert "10 A" in body
    assert "93.6%" in body
    assert "10 min" in body
