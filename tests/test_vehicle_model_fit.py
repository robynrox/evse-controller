"""Tests for smooth vehicle-model fitting and out-of-sample validation."""

from datetime import date, datetime, timedelta

import pytest

from evse_controller.vehicle_model_fit import (
    CURRENT_KNOTS,
    SOC_KNOTS,
    ac_power_kw,
    DayObservations,
    SegmentObservation,
    TransitionObservation,
    VehicleModelStore,
    adaptive_alpha,
    blend_models,
    copy_model,
    efficiency,
    energy_step_wh,
    extract_day_observations,
    fit_daily_model,
    initial_model_from_profile,
    last_processed_day,
    metrics_from_scores,
    new_model_state,
    process_day,
    score_model,
)
from evse_controller.vehicle_profiles import VehicleProfileStore


def _profile(tmp_path=None):
    if tmp_path is None:
        return VehicleProfileStore().current_profile()
    return VehicleProfileStore(tmp_path / "vehicles.json").current_profile()


def _ts(day: date, seconds: int) -> str:
    return (datetime.combine(day, datetime.min.time()) + timedelta(seconds=seconds)).isoformat()


def _model_from_legacy(profile, capacity_wh=None, aux=None):
    model = initial_model_from_profile(profile)
    if capacity_wh is not None:
        model["capacity_wh_per_percent"] = [capacity_wh] * len(SOC_KNOTS)
    if aux is not None:
        model["active_load_kw"] = aux
    return model


def _synthetic_day(day, ground_truth, *, socs=range(20, 40), currents=(6.0, 10.0, 16.0)):
    transitions = []
    segments = []
    for index, soc in enumerate(socs):
        current = currents[index % len(currents)]
        duration_hours = 0.10 + 0.02 * (index % 3)
        duration = duration_hours * 3600.0
        for direction in ("charge", "discharge"):
            start, end = (soc, soc + 1) if direction == "charge" else (soc + 1, soc)
            stored = energy_step_wh(ground_truth, start, end)
            aux_wh = ground_truth["active_load_kw"] * 1000.0 * duration_hours
            eta = efficiency(ground_truth, direction, current)
            if direction == "charge":
                dc_abs = stored + aux_wh
                ac_abs = dc_abs / eta
            else:
                dc_abs = stored - aux_wh
                ac_abs = dc_abs * eta
            transitions.append(
                TransitionObservation(
                    day=day,
                    start_soc=start,
                    end_soc=end,
                    direction=direction,
                    energy_wh=dc_abs if direction == "charge" else -dc_abs,
                    ac_energy_wh=ac_abs if direction == "charge" else -ac_abs,
                    duration_s=duration,
                    current_a=current,
                )
            )
            segments.append(
                SegmentObservation(
                    day=day,
                    direction=direction,
                    current_a=current,
                    efficiency=eta,
                    ac_power_kw=ac_power_kw(
                        ground_truth, direction, current
                    ),
                    duration_s=duration,
                )
            )
    return DayObservations(
        day=day,
        transitions=tuple(transitions),
        segments=tuple(segments),
    )


def test_last_processed_day_falls_back_to_existing_state_fields():
    assert last_processed_day({}) is None
    assert last_processed_day(
        {
            "last_fit_day": "2026-12-20",
            "validation_days": [
                {"day": "2026-12-21"},
                {"day": "2026-12-19"},
            ],
            "promotions": [{"day": "2026-12-18"}],
        }
    ) == date(2026, 12, 21)
    assert last_processed_day(
        {"last_processed_day": "2026-12-22"}
    ) == date(2026, 12, 22)


def test_initial_model_reflects_profile_capacity_and_efficiency():
    profile = _profile()
    model = initial_model_from_profile(profile)

    assert len(model["capacity_wh_per_percent"]) == 11
    assert model["capacity_wh_per_percent"][0] == pytest.approx(482.92)
    assert model["capacity_wh_per_percent"][-1] == pytest.approx(482.92)
    assert model["active_load_kw"] == pytest.approx(0.1395)
    assert energy_step_wh(model, 25, 26) == pytest.approx(482.92, abs=0.01)
    assert efficiency(model, "charge", 16.0) == pytest.approx(0.883)
    assert efficiency(model, "discharge", 3.0) == pytest.approx(0.734)


def test_adaptive_low_pass_starts_coarse_and_has_a_floor():
    assert adaptive_alpha(1) == pytest.approx(0.20)
    assert adaptive_alpha(2) == pytest.approx(1 / 6)
    assert adaptive_alpha(16) == pytest.approx(0.05)
    assert adaptive_alpha(100) == pytest.approx(0.05)
    assert adaptive_alpha(100, alpha_floor=0.02) == pytest.approx(0.02)


def test_blend_models_interpolates_all_curves_and_keeps_monotonicity():
    profile = _profile()
    old = _model_from_legacy(profile, capacity_wh=400.0, aux=0.1)
    new = _model_from_legacy(profile, capacity_wh=500.0, aux=0.2)
    new["charge"]["efficiency"] = [
        max(value, old["charge"]["efficiency"][i] - 0.05 * (i >= 2))
        for i, value in enumerate(new["charge"]["efficiency"])
    ]
    # Ensure a decreasing input is repaired to monotonic output.
    new["charge"]["efficiency"][3] = 0.5

    blended = blend_models(old, new, 0.2)

    assert blended["capacity_wh_per_percent"][0] == pytest.approx(420.0)
    assert blended["active_load_kw"] == pytest.approx(0.12)
    assert all(
        later >= earlier
        for later, earlier in zip(
            blended["charge"]["efficiency"][1:],
            blended["charge"]["efficiency"],
        )
    )


def test_daily_fit_recovers_capacity_efficiency_and_auxiliary_load():
    profile = _profile()
    ground_truth = _model_from_legacy(profile, capacity_wh=460.0, aux=0.18)
    day = _synthetic_day(date(2026, 12, 20), ground_truth)
    prior = _model_from_legacy(profile, capacity_wh=400.0, aux=0.10)

    fitted = fit_daily_model(day, prior, nominal_capacity_kwh=59.0)

    assert fitted is not None
    assert sum(fitted["capacity_wh_per_percent"][2:5]) / 3 == pytest.approx(
        460.0, rel=0.04
    )
    assert fitted["active_load_kw"] == pytest.approx(0.18, abs=0.10)
    assert efficiency(fitted, "charge", 16.0) == pytest.approx(
        efficiency(ground_truth, "charge", 16.0), abs=0.02
    )
    assert efficiency(fitted, "discharge", 6.0) == pytest.approx(
        efficiency(ground_truth, "discharge", 6.0), abs=0.02
    )


def test_daily_fit_is_guarded_against_extreme_outliers():
    profile = _profile()
    prior = _model_from_legacy(profile, capacity_wh=400.0, aux=0.10)
    crazy = _model_from_legacy(profile, capacity_wh=5000.0, aux=2.0)
    day = _synthetic_day(date(2026, 12, 20), crazy, socs=range(20, 25))

    fitted = fit_daily_model(day, prior, nominal_capacity_kwh=59.0)

    assert fitted is not None
    for value in fitted["capacity_wh_per_percent"]:
        assert value == pytest.approx(400.0, abs=400.0 * 0.251)
    assert fitted["active_load_kw"] <= 0.10 + 0.251
    assert fitted["active_load_kw"] <= 1.0


def test_scoring_prefers_the_model_closer_to_observations():
    profile = _profile()
    truth = _model_from_legacy(profile, capacity_wh=480.0, aux=0.14)
    wrong = _model_from_legacy(profile, capacity_wh=360.0, aux=0.14)
    day = _synthetic_day(date(2026, 12, 20), truth)

    truth_metrics = metrics_from_scores([score_model(truth, day)])
    wrong_metrics = metrics_from_scores([score_model(wrong, day)])

    assert truth_metrics["combined"] < wrong_metrics["combined"] * 0.1
    assert truth_metrics["transitions"] == len(day.transitions)
    assert truth_metrics["segments"] == len(day.segments)


def test_candidate_is_promoted_only_after_it_beats_active_out_of_sample():
    profile = _profile()
    truth = _model_from_legacy(profile, capacity_wh=482.92, aux=0.14)
    # Start from a deliberately low provisional capacity.
    state = new_model_state(profile)
    initial_capacity = 380.0
    for key in ("active", "candidate"):
        state[key]["capacity_wh_per_percent"] = [initial_capacity] * len(SOC_KNOTS)
    start = date(2026, 12, 1)
    promoted = False
    for offset in range(12):
        day = _synthetic_day(
            start + timedelta(days=offset), truth, socs=range(20, 32)
        )
        state, result = process_day(state, profile, day)
        promoted = promoted or result.get("promoted", False)
        if promoted:
            break

    assert promoted is True
    assert state["updates"] >= 1
    assert sum(state["active"]["capacity_wh_per_percent"][2:5]) / 3 > initial_capacity
    assert state["promotions"][-1]["day"] == result["day"]
    assert state["validation_days"] == []


def test_model_store_round_trips_and_ignores_corrupt_files(tmp_path):
    store = VehicleModelStore(tmp_path)
    state = new_model_state(_profile())
    store.save(state)
    loaded = store.load(state["vehicle_id"])
    assert loaded["active"] == state["active"]
    store.path(state["vehicle_id"]).write_text("not json")
    assert store.load(state["vehicle_id"]) is None


def test_extract_day_observations_filters_unclean_transitions():
    profile = _profile()
    day = date(2026, 12, 20)
    base = _ts(day, 3600)
    transitions = [
        {
            "ts": base,
            "start_soc": 50,
            "end_soc": 51,
            "energy_wh": 300.0,
            "ac_energy_wh": 340.0,
            "duration_s": 600.0,
            "avg_dc_power_w": 1800.0,
            "avg_setpoint_a": 10.0,
        },
        {
            "ts": base,
            "start_soc": 50,
            "end_soc": 52,
            "energy_wh": 600.0,
            "ac_energy_wh": 680.0,
            "duration_s": 600.0,
            "avg_dc_power_w": 3600.0,
            "avg_setpoint_a": 10.0,
        },
        {
            "ts": base,
            "start_soc": 53,
            "end_soc": 54,
            "energy_wh": 300.0,
            "ac_energy_wh": 340.0,
            "duration_s": 600.0,
            "avg_dc_power_w": 1800.0,
            "avg_setpoint_a": 10.0,
            "skip_reason": "after_direction_change",
        },
    ]
    segments = [
        {
            "ts": base,
            "direction": "charge",
            "setpoint_a": 10.0,
            "duration_s": 600.0,
            "ac_power_w": 3400.0,
            "dc_power_w": 3000.0,
            "ac_energy_wh": 566.7,
            "dc_energy_wh": 500.0,
            "efficiency_pct": 88.2,
        }
    ]

    days = extract_day_observations(segments, transitions)

    assert len(days) == 1
    assert len(days[0].transitions) == 1
    assert days[0].transitions[0].start_soc == 50
    assert len(days[0].segments) == 1


def test_fit_tool_reports_json_and_writes_model_state(tmp_path, capsys):
    import json
    from evse_controller.battery_telemetry import BatteryTelemetryStore
    from evse_controller.tools.fit_vehicle_model import main

    profile = _profile()
    truth = _model_from_legacy(profile, capacity_wh=460.0, aux=0.18)
    fixture_day = date(2026, 12, 10)
    day = _synthetic_day(
        fixture_day, truth, socs=range(20, 25)
    )
    telemetry_dir = tmp_path / "telemetry"
    store = BatteryTelemetryStore(telemetry_dir)
    timestamp = _ts(fixture_day, 3600)
    for transition in day.transitions:
        store._append(
            ".soc_steps.jsonl",
            timestamp,
            {
                "ts": timestamp,
                "start_soc": transition.start_soc,
                "end_soc": transition.end_soc,
                "energy_wh": transition.energy_wh,
                "ac_energy_wh": transition.ac_energy_wh,
                "duration_s": transition.duration_s,
                "avg_dc_power_w": transition.energy_wh / (transition.duration_s / 3600.0),
                "avg_ac_power_w": transition.ac_energy_wh / (transition.duration_s / 3600.0),
                "avg_setpoint_a": transition.current_a,
                "samples": 10,
            },
        )
    for segment in day.segments:
        ac_energy = segment.ac_power_kw * 1000.0 * segment.duration_s / 3600.0
        if segment.direction == "charge":
            dc_energy = ac_energy * segment.efficiency
        else:
            dc_energy = ac_energy / segment.efficiency
            ac_energy = -ac_energy
            dc_energy = -dc_energy
        store._append(
            ".power_segments.jsonl",
            timestamp,
            {
                "ts": timestamp,
                "started_ts": timestamp,
                "soc": 25,
                "direction": segment.direction,
                "setpoint_a": segment.current_a if segment.direction == "charge" else -segment.current_a,
                "desired_a": segment.current_a if segment.direction == "charge" else -segment.current_a,
                "duration_s": segment.duration_s,
                "settle_s": 30.0,
                "samples": 10,
                "ac_power_w": segment.ac_power_kw * 1000.0 * (1 if segment.direction == "charge" else -1),
                "dc_power_w": abs(dc_energy) / (segment.duration_s / 3600.0) * (1 if segment.direction == "charge" else -1),
                "ac_current_a": segment.current_a,
                "dc_current_a": segment.current_a,
                "ac_voltage_v": 240.0,
                "dc_voltage_v": 380.0,
                "efficiency_pct": segment.efficiency * 100.0,
                "ac_energy_wh": ac_energy,
                "dc_energy_wh": dc_energy,
            },
        )

    models_dir = tmp_path / "models"
    code = main(
        [
            "--fresh",
            "--telemetry-dir",
            str(telemetry_dir),
            "--vehicles-file",
            str(tmp_path / "vehicles.json"),
            "--models-dir",
            str(models_dir),
            "--write",
            "--json",
        ]
    )
    summary = json.loads(capsys.readouterr().out)
    assert code == 0
    assert summary["days_processed"] == 1
    assert summary["transitions"] == len(day.transitions)
    assert summary["segments"] == len(day.segments)
    assert summary["candidate_updates"] == 1
    saved = VehicleModelStore(models_dir).load(summary["vehicle_id"])
    assert saved is not None and saved["updates"] == 1
