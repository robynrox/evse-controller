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
    estimate_capacity_from_transitions,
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
    assert transition["skip_reason"] == "first_after_connect"
    assert aggregate_soc_steps(transitions)["charge"] == {}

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


def test_soc_steps_only_use_adjacent_transitions_and_reject_implausible_energy():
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

    assert result["charge"] == {}
    assert 60 not in result["charge"]
    assert result["discharge"][70].mean == pytest.approx(480.0)


def test_two_point_soc_jump_is_not_split_into_one_point_steps():
    result = aggregate_soc_steps(
        [
            {
                "start_soc": 22,
                "end_soc": 24,
                "energy_wh": 65.6,
                "duration_s": 151.0,
                "avg_dc_power_w": 1564.0,
            },
            {
                "start_soc": 26,
                "end_soc": 28,
                "energy_wh": 578.0,
                "duration_s": 749.0,
                "avg_dc_power_w": 2777.0,
            },
        ]
    )

    assert result["charge"] == {}


def test_soc_steps_exclude_marked_transitions():
    result = aggregate_soc_steps(
        [
            {
                "start_soc": 50,
                "end_soc": 51,
                "energy_wh": 280.0,
                "duration_s": 600.0,
                "avg_dc_power_w": 2000.0,
                "skip_reason": "after_direction_change",
            },
            {
                "start_soc": 51,
                "end_soc": 52,
                "energy_wh": 282.0,
                "duration_s": 600.0,
                "avg_dc_power_w": 2000.0,
                "skip_reason": None,
            },
        ]
    )

    assert 50 not in result["charge"]
    assert result["charge"][51].mean == pytest.approx(282.0)


def test_aggregate_soc_steps_skips_the_transition_after_a_dormant_change():
    result = aggregate_soc_steps(
        [
            {
                "start_soc": 69,
                "end_soc": 62,
                "energy_wh": 0.0,
                "duration_s": 18.9,
                "avg_dc_power_w": 0.0,
                "avg_setpoint_a": 0.0,
                "skip_reason": "first_after_connect",
            },
            {
                "start_soc": 62,
                "end_soc": 61,
                "energy_wh": -480.0,
                "duration_s": 600.0,
                "avg_dc_power_w": -2880.0,
                "avg_setpoint_a": -11.0,
            },
            {
                "start_soc": 61,
                "end_soc": 60,
                "energy_wh": -470.0,
                "duration_s": 600.0,
                "avg_dc_power_w": -2820.0,
                "avg_setpoint_a": -11.0,
            },
        ]
    )

    assert 62 not in result["discharge"]
    assert result["discharge"][61].mean == pytest.approx(470.0)


def test_recorder_skips_connect_direction_and_reconnect_transitions(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)
    base = BASE

    def observe(second, soc, setpoint):
        active = setpoint != 0
        direction = "CHARGING" if setpoint > 0 else "DISCHARGING"
        recorder.observe(
            now=base + float(second),
            soc=soc,
            setpoint_a=setpoint,
            ac_power_w=setpoint * 300.0 if active else 0.0,
            dc_power_w=setpoint * 280.0 if active else 0.0,
            state=direction if active else "PAUSED",
        )

    # Plug in at 25%, charge to 27%: the first 25 -> 26 transition is skipped.
    observe(0, 25, 10.0)
    observe(60, 25, 10.0)
    observe(120, 26, 10.0)
    observe(180, 26, 10.0)
    observe(240, 27, 10.0)

    # Direction change at 27%: the first 27 -> 26 transition is skipped.
    observe(270, 27, -10.0)
    observe(330, 27, -10.0)
    observe(390, 26, -10.0)
    observe(450, 25, -10.0)

    # Direction change back at 25%: the next 25 -> 26 charge is skipped.
    observe(480, 25, 10.0)
    observe(540, 25, 10.0)
    observe(600, 26, 10.0)
    observe(660, 27, 10.0)

    # Disconnect and reconnect at 20%, then discharge to 18%: the first
    # reconnect transition 20 -> 19 is skipped.
    recorder.observe(
        now=base + 700.0,
        soc=20,
        setpoint_a=0.0,
        connected=False,
        state="DISCONNECTED",
    )
    observe(800, 20, -10.0)
    observe(860, 20, -10.0)
    observe(920, 19, -10.0)
    observe(980, 18, -10.0)

    transitions = store.soc_transitions(days=7, today=DAY)
    assert [
        (item["start_soc"], item["end_soc"], item["skip_reason"])
        for item in transitions
    ] == [
        (25, 26, "first_after_connect"),
        (26, 27, None),
        (27, 26, "after_direction_change"),
        (26, 25, None),
        (25, 26, "after_direction_change"),
        (26, 27, None),
        (20, 19, "first_after_connect"),
        (19, 18, None),
    ]

    steps = aggregate_soc_steps(transitions)
    assert sorted(steps["charge"]) == [26]
    assert steps["charge"][26].samples == 2
    assert sorted(steps["discharge"]) == [19, 26]
    assert steps["discharge"][26].samples == 1
    assert steps["discharge"][19].samples == 1


def test_dormant_soc_change_without_disconnect_arms_the_next_skip(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)
    base = BASE

    def observe(second, soc, setpoint):
        active = setpoint != 0
        recorder.observe(
            now=base + float(second),
            soc=soc,
            setpoint_a=setpoint,
            ac_power_w=setpoint * 300.0 if active else 0.0,
            dc_power_w=setpoint * 280.0 if active else 0.0,
            state="CHARGING" if active else "PAUSED",
        )

    # One normal transition consumes the initial first_after_connect skip.
    observe(0, 50, 10.0)
    observe(60, 50, 10.0)
    observe(120, 51, 10.0)

    # The car stays connected but the charger is dormant; the SoC falls.
    observe(180, 51, 0.0)
    observe(240, 50, 0.0)

    # Charging starts again; the change itself and the next transition are
    # ignored, regardless of the new transition's direction.
    observe(300, 50, -10.0)
    observe(360, 49, -10.0)
    observe(420, 48, -10.0)

    transitions = store.soc_transitions(days=7, today=DAY)
    assert [
        (item["start_soc"], item["end_soc"], item["skip_reason"])
        for item in transitions
    ] == [
        (50, 51, "first_after_connect"),
        (51, 50, "dormant_soc_change"),
        (50, 49, "after_direction_change"),
        (49, 48, None),
    ]
    steps = aggregate_soc_steps(transitions)
    assert sorted(steps["charge"]) == []
    assert sorted(steps["discharge"]) == [49]


def test_reconnect_dormant_soc_jump_skips_next_active_transition(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)
    base = BASE

    def observe(second, soc, setpoint):
        active = setpoint != 0
        recorder.observe(
            now=base + float(second),
            soc=soc,
            setpoint_a=setpoint,
            ac_power_w=setpoint * 240.0 if active else 0.0,
            dc_power_w=setpoint * 220.0 if active else 0.0,
            state="DISCHARGING" if active else "PAUSED",
        )

    # Reconnect with a cached SoC, then a dormant jump before discharge.
    observe(0, 69, 0.0)
    observe(20, 62, -11.0)
    observe(100, 62, -11.0)
    observe(153, 61, -11.0)
    observe(400, 60, -11.0)

    transitions = store.soc_transitions(days=7, today=DAY)
    assert [
        (item["start_soc"], item["end_soc"], item["skip_reason"])
        for item in transitions
    ] == [
        (69, 62, "first_after_connect"),
        (62, 61, "after_dormant_soc_change"),
        (61, 60, None),
    ]
    steps = aggregate_soc_steps(transitions)
    assert 62 not in steps["discharge"]
    assert steps["discharge"][61].mean == pytest.approx(
        2420.0 * 247.0 / 3600.0
    )


def test_ocpp_charging_with_active_power_is_recorded(tmp_path):
    store = BatteryTelemetryStore(tmp_path)
    recorder = BatteryTelemetryRecorder(store)
    base = BASE

    def observe(second, soc):
        recorder.observe(
            now=base + float(second),
            soc=soc,
            setpoint_a=10.0,
            ac_power_w=3000.0,
            dc_power_w=2500.0,
            state="FREERUN",
        )

    observe(0, 50)
    observe(60, 50)
    observe(120, 51)
    observe(180, 51)
    observe(240, 52)

    transitions = store.soc_transitions(days=7, today=DAY)
    assert [
        (item["start_soc"], item["end_soc"], item["skip_reason"])
        for item in transitions
    ] == [
        (50, 51, "first_after_connect"),
        (51, 52, None),
    ]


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
    assert "max-width: none" in body
    assert "No SoC-step data yet" in body
    assert "No settled charge power segments yet" in body
    assert "needs a charge session spanning at least 3 SoC points" in body


def _transition_dict(
    *,
    started_s: float,
    ended_s: float,
    start_soc: int,
    end_soc: int,
    energy_wh: float,
    duration_s: float = 600.0,
    avg_dc_power_w: float = 3000.0,
    avg_setpoint_a: float = 10.0,
    skip_reason=None,
) -> dict:
    return {
        "ts": _ts(ended_s),
        "started_ts": _ts(started_s),
        "start_soc": start_soc,
        "end_soc": end_soc,
        "energy_wh": energy_wh,
        "duration_s": duration_s,
        "avg_dc_power_w": avg_dc_power_w,
        "avg_setpoint_a": avg_setpoint_a,
        "skip_reason": skip_reason,
    }


def test_capacity_estimate_groups_contiguous_charge_steps():
    transitions = [
        _transition_dict(
            started_s=0,
            ended_s=600,
            start_soc=50,
            end_soc=51,
            energy_wh=1000.0,
        ),
        _transition_dict(
            started_s=600,
            ended_s=1200,
            start_soc=51,
            end_soc=53,
            energy_wh=450.0,
        ),
        _transition_dict(
            started_s=1200,
            ended_s=1800,
            start_soc=53,
            end_soc=54,
            energy_wh=550.0,
        ),
    ]

    estimate = estimate_capacity_from_transitions(transitions)

    assert estimate is not None
    assert estimate["kwh"] == pytest.approx(50.0)
    assert estimate["wh_per_percent"] == pytest.approx(500.0)
    assert estimate["energy_kwh"] == pytest.approx(2.0)
    assert estimate["delta_soc"] == 4
    assert estimate["sessions"] == 1
    assert estimate["transitions"] == 3


def test_capacity_estimate_ignores_skipped_and_short_sessions():
    transitions = [
        _transition_dict(
            started_s=0,
            ended_s=600,
            start_soc=50,
            end_soc=52,
            energy_wh=1000.0,
            skip_reason="first_after_connect",
        ),
        _transition_dict(
            started_s=600,
            ended_s=1200,
            start_soc=52,
            end_soc=53,
            energy_wh=500.0,
        ),
        _transition_dict(
            started_s=1200,
            ended_s=1800,
            start_soc=53,
            end_soc=55,
            energy_wh=1000.0,
            avg_dc_power_w=0.0,
            avg_setpoint_a=0.0,
        ),
    ]

    assert estimate_capacity_from_transitions(transitions) is None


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
    assert "Estimated capacity (charge)" in body
    assert "Profile capacity" in body
    assert "needs a charge session spanning at least 3 SoC points" in body


def test_page_filters_telemetry_to_the_active_vehicle_profile(
    tmp_path, monkeypatch
):
    from evse_controller.vehicle_profiles import vehicle_profiles

    store = BatteryTelemetryStore(tmp_path)
    old = _transition_dict(
        started_s=0,
        ended_s=600,
        start_soc=40,
        end_soc=41,
        energy_wh=400.0,
    )
    old["ts"] = "2026-12-03T00:10:00"
    old["started_ts"] = "2026-12-03T00:00:00"
    new = [
        _transition_dict(
            started_s=1200,
            ended_s=1800,
            start_soc=50,
            end_soc=51,
            energy_wh=500.0,
        ),
        _transition_dict(
            started_s=1800,
            ended_s=2400,
            start_soc=51,
            end_soc=52,
            energy_wh=500.0,
        ),
        _transition_dict(
            started_s=2400,
            ended_s=3000,
            start_soc=52,
            end_soc=53,
            energy_wh=500.0,
        ),
    ]
    for row in [old, *new]:
        store.record_soc_transition(SocTransition(
            ts=row["ts"],
            started_ts=row["started_ts"],
            start_soc=row["start_soc"],
            end_soc=row["end_soc"],
            energy_wh=row["energy_wh"],
            ac_energy_wh=row["energy_wh"] / 0.9,
            duration_s=row["duration_s"],
            avg_dc_power_w=row["avg_dc_power_w"],
            avg_ac_power_w=row["avg_dc_power_w"] / 0.9,
            avg_setpoint_a=row["avg_setpoint_a"],
            samples=10,
        ))
    monkeypatch.setattr(
        vehicle_profiles,
        "current_profile",
        lambda: {
            "id": "new-car",
            "label": "New Leaf",
            "started_at": "2026-12-03T00:15:00",
            "ended_at": None,
            "effective_soc_capacity_kwh": 47.26,
            "soh_percent": 90.56,
        },
    )

    response = _client(store).get("/reports/battery-telemetry?days=all")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "New Leaf" in body
    assert "47.26 kWh" in body
    assert "50.0 kWh" in body
    assert "3 SoC points" in body
    assert "400 Wh" not in body
