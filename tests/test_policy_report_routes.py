"""Web routes for the DP policy map."""

from datetime import date, datetime
from pathlib import Path

from flask import Flask
import pytest

from evse_controller.planner.history import PlannerHistory
from evse_controller.tariffs.octopus.battery_efficiency import (
    BatteryEfficiencyModel,
)
from evse_controller.web.policy_report_routes import (
    _build_context,
    _current_color,
    _fmt_action_current,
    _fmt_gate,
    _fmt_price,
    _general_threshold_text,
    _hedge_note,
    _mode_color,
    _path_rows,
    _sample_lookup,
    register_policy_report_routes,
)


DAY = date(2026, 11, 8)
TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "evse_controller"
    / "templates"
)


def test_path_rows_include_soc_decision_prices_and_value():
    ctx = _build_context(_run())

    rows = _path_rows(ctx)

    assert len(rows) == 1
    row = rows[0]
    assert row["soc_before"] == 55.0
    assert row["kind"] == "idle"
    assert row["import_p"] == 10.0
    assert row["export_p"] == 0.0
    assert row["import_price_known"] is True
    assert row["export_price_known"] is True
    assert row["value_p"] == 0.0
    assert row["comfort_p"] == 0.0
    assert row["stop_soc_percent"] is None


def test_unknown_price_shows_question_mark_and_known_zero_stays_zero(tmp_path):
    run = _run(with_params=True)
    second = dict(run["actions"][0])
    second["slot"] = 1
    run["actions"].append(second)
    run["inputs"][0]["export_p"] = 0.0
    run["inputs"][0]["export_price_known"] = False
    run["inputs"][1]["export_p"] = 0.0
    run["inputs"][1]["export_price_known"] = True

    store = PlannerHistory(tmp_path / "unknown-prices")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "<td>?</td>" in body
    assert "<td>0.00p</td>" in body
    assert "00:00 · import 10.0p · export ?</title>" in body
    assert "00:30 · import 10.0p · export 0.0p</title>" in body
    assert "export is ?," in body
    assert _fmt_price(0.0, known=False) == "?"
    assert _fmt_price(0.0, known=True) == "0.0p"
    assert (
        _fmt_price(0.0, known=True, unit="p/kWh") == "0.0p/kWh"
    )


def test_sample_lookup_does_not_collide_across_midnight():
    lookup = _sample_lookup(
        [
            {
                "ts": "2026-11-15T07:00:00",
                "slot": 14,
                "estimate": 80.0,
            },
            {
                "ts": "2026-11-16T07:00:00",
                "slot": 14,
                "estimate": 20.0,
            },
        ]
    )

    assert lookup[(date(2026, 11, 15), 14)] == 80.0
    assert lookup[(date(2026, 11, 16), 14)] == 20.0


def _inputs(count=4):
    return [
        {
            "slot": index,
            "start": f"2026-11-08T{index // 2:02d}:{(index % 2) * 30:02d}:00",
            "import_p": 10.0,
            "export_p": 50.0 if index == 1 else 0.0,
            "load_kw": 0.5,
            "session": None,
            "forced": None,
        }
        for index in range(count)
    ]


def _run(*, with_params=True):
    run = {
        "ts": "2026-11-08T00:00:00",
        "day": DAY.isoformat(),
        "slot": 0,
        "reported_soc": 55,
        "estimate_soc": 55.0,
        "target_soc": 50.0,
        "forecast_days": 14,
        "source": "test",
        "success": True,
        "relaxed": False,
        "final_soc": 50.0,
        "total_cost_p": 0.0,
        "actions": [
            {
                "slot": 0,
                "kind": "idle",
                "current_a": 0.0,
                "commanded_current_a": 0,
                "ac_power_kw": 0.0,
                "soc_before": 55.0,
                "soc_after": 55.0,
                "cost_p": 0.0,
                "session": None,
            }
        ],
        "inputs": _inputs(),
    }
    if with_params:
        run["planner"] = {
            "capacity_kwh": 48.292,
            "soc_step_percent": 0.5,
            "min_current_a": 3.0,
            "charge_cap_percent": 90.0,
            "protection_floor_percent": 25.0,
            "target_soc_percent": 50.0,
            "degradation_p_per_kwh": 0.0,
            "max_charge_current_a": 16.0,
            "max_discharge_current_a": 16.0,
            "efficiency_model": BatteryEfficiencyModel(
                capacity_kwh=48.292
            ).as_dict(),
        }
    return run


@pytest.fixture
def history(tmp_path):
    store = PlannerHistory(tmp_path / "history")
    store.record_run(DAY, _run())
    store.record_soc_sample(
        DAY,
        {
            "ts": "2026-11-08T00:05:00",
            "slot": 0,
            "estimate": 55.0,
            "reported": 55,
        },
    )
    return store


@pytest.fixture
def client(history):
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=history)
    app.config.update(TESTING=True)
    return app.test_client()


def test_follow_arcs_show_the_starting_current_only():
    assert (
        _fmt_action_current(
            "follow_house_conservative", 7.5, 3.0, 12.0
        )
        == "≥3 A"
    )
    assert (
        _fmt_action_current(
            "follow_house_aggressive", 7.5, 3.0, 16.0
        )
        == "≥3 A"
    )
    assert (
        _fmt_action_current("follow_solar", 5.0, 4.0, 9.0)
        == "≥4 A"
    )
    assert (
        _fmt_action_current(
            "follow_bidirectional_conservative", 0.0, -3.0, 6.0
        )
        == "-3…+6 A"
    )
    assert _fmt_action_current("charge", 7.0, 7.0, 7.0) == "7 A"
    assert (
        _fmt_action_current("charge", 16.0, 16.0, 16.0, 90.0)
        == "16 A → 90%"
    )
    assert (
        _fmt_action_current(
            "general_charge", 6.0, 6.0, 6.0
        )
        == "6 A"
    )
    assert (
        _fmt_action_current(
            "general_discharge", -5.7, -8.0, -5.0
        )
        == "-8 to -5 A"
    )
    assert (
        _fmt_action_current(
            "general_bidirectional", -0.3, -8.0, 5.0
        )
        == "-8/+5 A"
    )


def test_charge_shading_uses_energy_fraction_not_current():
    full = _mode_color(
        "charge", 16.0, 16.0, charge_fraction=1.0
    )
    small = _mode_color(
        "charge", 16.0, 16.0, charge_fraction=0.1
    )

    assert full != small
    # Faint top-up is lighter than a full-slot charge at the same current.
    assert sum(int(full[i : i + 2], 16) for i in (1, 3, 5)) < sum(
        int(small[i : i + 2], 16) for i in (1, 3, 5)
    )


def test_discharge_follow_uses_floor_current_red_shade():
    low = _mode_color(
        "follow_house_floor_aggressive",
        5.0,
        16.0,
        floor_current_a=3.0,
    )
    high = _mode_color(
        "follow_house_floor_aggressive",
        5.0,
        16.0,
        floor_current_a=15.0,
    )
    idle = _mode_color("idle", 0.0, 16.0)

    assert low != idle
    assert low != "#e6e9ed"
    # A higher minimum current is a deeper red; a lower one is paler.
    assert sum(int(low[i : i + 2], 16) for i in (1, 3, 5)) > sum(
        int(high[i : i + 2], 16) for i in (1, 3, 5)
    )
    # Re and green dominate blue in the red-shaded follow colour.
    red, green, blue = (
        int(low[i : i + 2], 16) for i in (1, 3, 5)
    )
    assert red > green > blue


def test_follow_palette_distinguishes_solar_house_and_bidirectional():
    solar = _mode_color("follow_solar", 8.0, 16.0)
    house_cons = _mode_color(
        "follow_house_conservative", 8.0, 16.0
    )
    house_aggr = _mode_color(
        "follow_house_aggressive", 8.0, 16.0
    )
    bidir_cons = _mode_color(
        "follow_bidirectional_conservative", 0.0, 16.0
    )
    bidir_aggr = _mode_color(
        "follow_bidirectional_aggressive", 0.0, 16.0
    )
    assert solar != house_cons
    assert house_cons != house_aggr
    assert abs(
        sum(int(house_cons[i : i + 2], 16) for i in (1, 3, 5))
        - sum(int(house_aggr[i : i + 2], 16) for i in (1, 3, 5))
    ) > 0
    assert bidir_cons == "url(#policy-bidir-conservative)"
    assert bidir_aggr == "url(#policy-bidir-aggressive)"
    assert _mode_color(
        "general_discharge", 8.0, 16.0
    ) == _mode_color("follow_house_conservative", 8.0, 16.0)
    assert _mode_color(
        "general_charge", 8.0, 16.0
    ) == _mode_color("follow_solar", 8.0, 16.0)
    assert (
        _mode_color("general_bidirectional", 0.0, 16.0)
        == "url(#policy-bidir-conservative)"
    )
    assert _current_color(
        "general_discharge", 8.0, 16.0
    ) == _current_color("follow_house_conservative", 8.0, 16.0)
    assert _current_color(
        "general_charge", 8.0, 16.0
    ) == _current_color("follow_solar", 8.0, 16.0)


def test_page_renders_charge_stop_targets_and_supports_them(tmp_path):
    run = _run(with_params=True)
    run["actions"][0].update(
        {
            "kind": "charge",
            "current_a": 16.0,
            "commanded_current_a": 16,
            "stop_soc_percent": 60.0,
            "soc_after": 60.0,
        }
    )
    store = PlannerHistory(tmp_path / "stop-target")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Stops at" in body
    assert "16 A → 60%" in body
    assert "charge, small top-up" in body
    assert "charge, full-slot / large top-up" in body


def test_page_renders_policy_map_and_tables(client):
    response = client.get(f"/reports/policy?date={DAY.isoformat()}")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "DP policy map" in body
    assert 'class="policy-map"' in body
    assert "policy bands" in body
    assert "Why this action?" in body
    assert "Option" in body
    assert "data-chart-zoom" in body
    assert "soc-grid-line" in body
    assert "policy-marginal" not in body
    assert "discharge follow" in body
    assert "follow bidirectional conservative" in body
    assert "max-width: none" in body
    assert "predates planner-parameter capture" not in body


def test_heatmap_puts_high_soc_at_the_top(client):
    import re

    body = client.get(
        f"/reports/policy?date={DAY.isoformat()}"
    ).get_data(as_text=True)
    labels = {
        int(percent): float(y)
        for y, percent in re.findall(
            r'<text x="[^"]*" y="([0-9.]+)" text-anchor="end" '
            r'class="axis">(\d+)%</text>',
            body,
        )
    }

    assert labels[90] < labels[80] < labels[70] < labels[30]
    assert 85 not in labels


def test_half_step_view_labels_every_five_percent(client):
    import re

    body = client.get(
        f"/reports/policy?date={DAY.isoformat()}&step=0.5"
    ).get_data(as_text=True)
    labels = {
        int(percent)
        for _, percent in re.findall(
            r'<text x="[^"]*" y="([0-9.]+)" text-anchor="end" '
            r'class="axis">(\d+)%</text>',
            body,
        )
    }

    assert {85, 80, 75, 30, 25}.issubset(labels)


def test_page_supports_resolution_and_view_switch(client):
    response = client.get(
        f"/reports/policy?date={DAY.isoformat()}&step=0.5&view=advantage"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Decision margin" in body
    assert "0.5%" in body


def test_page_warns_when_planner_params_are_missing(tmp_path):
    store = PlannerHistory(tmp_path / "old")
    store.record_run(DAY, _run(with_params=False))
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(f"/reports/policy?date={DAY.isoformat()}")

    assert response.status_code == 200
    assert "predates planner-parameter capture" in response.get_data(
        as_text=True
    )


def test_fmt_gate_distinguishes_absent_and_zero_gates():
    assert _fmt_gate(None) == "—"
    assert _fmt_gate(0) == "any import"
    assert _fmt_gate(480) == "480 W"


def test_decision_path_shows_general_arc_thresholds(tmp_path):
    run = _run(with_params=True)
    run["actions"][0].update(
        {
            "kind": "general_discharge",
            "current_a": -7.0,
            "current_min_a": -7.0,
            "current_max_a": -7.0,
            "discharge_floor_current_a": 7.0,
            "discharge_gate_w": 480.0,
            "gate_w": 480.0,
        }
    )

    rows = _path_rows(_build_context(run))
    assert rows[0]["threshold_text"] == (
        "floor 7 A · activates at house import ≥480 W"
    )

    store = PlannerHistory(tmp_path / "path-thresholds")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)
    body = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}"
    ).get_data(as_text=True)

    assert "<th>Threshold</th>" in body
    assert "floor 7 A · activates at house import ≥480 W" in body


def test_general_hover_thresholds_show_floor_and_activation_gate():
    from types import SimpleNamespace

    assert _general_threshold_text(
        SimpleNamespace(
            kind="general_discharge",
            discharge_floor_current_a=7.0,
            discharge_gate_w=480.0,
            gate_w=480.0,
        )
    ) == "floor 7 A · activates at house import ≥480 W"
    assert _general_threshold_text(
        SimpleNamespace(
            kind="general_charge",
            charge_floor_current_a=3.0,
            charge_gate_w=720.0,
            gate_w=720.0,
        )
    ) == "floor 3 A · activates at surplus ≥720 W"
    assert _general_threshold_text(
        SimpleNamespace(
            kind="general_bidirectional",
            charge_floor_current_a=3.0,
            charge_gate_w=720.0,
            discharge_floor_current_a=5.0,
            discharge_gate_w=480.0,
        )
    ) == (
        "charge floor 3 A · activates at surplus ≥720 W · "
        "discharge floor 5 A · activates at house import ≥480 W"
    )
    assert _general_threshold_text(
        SimpleNamespace(kind="idle")
    ) == ""


def test_policy_map_hover_includes_general_arc_activation_threshold(tmp_path):
    run = _run(with_params=True)
    run["planner"]["general_arcs"] = True
    run["planner"]["fixed_discharge_max_only"] = True
    run["planner"]["target_soc_percent"] = None
    run["target_soc"] = None
    for item in run["inputs"]:
        item["load_samples"] = [[0.5, 1.0]]
        item["load_kw"] = 0.5
    store = PlannerHistory(tmp_path / "general-hover")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "general house follow" in body
    assert "activates at house import ≥480 W" in body


def test_general_arcs_hide_legacy_follow_gates_and_notes(tmp_path):
    run = _run(with_params=True)
    run["planner"]["general_arcs"] = True
    run["planner"]["fixed_discharge_max_only"] = True
    run["planner"]["target_soc_percent"] = None
    run["target_soc"] = None
    for item in run["inputs"]:
        item["load_samples"] = [[0.5, 1.0]]
        item["load_kw"] = 0.5
        item["follow_conservative_gate_w"] = 480.0
        item["follow_aggressive_gate_w"] = 720.0
        item["follow_conservative_floor_percent"] = 25.0
        item["follow_aggressive_floor_percent"] = 25.0
    store = PlannerHistory(tmp_path / "general-legacy-notes")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    body = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}"
    ).get_data(as_text=True)

    assert "Follow gates for this slot" not in body
    assert "Starts at house import" not in body
    assert "Why some arcs are absent here" not in body


def test_hedge_note_reports_the_assumed_direction_probability():
    from evse_controller.planner.dp import PlannerSlot

    slot = PlannerSlot(
        start=datetime(2026, 6, 21, 12, 0),
        import_p=20.0,
        export_p=5.0,
        load_hedge=((-0.72, 0.0167), (0.5, 0.0167)),
    )

    note = _hedge_note(slot)

    assert "no surplus or import sample" in note
    assert "1.7% each" in note
    assert _hedge_note(None) == ""


def test_options_table_labels_discharge_follow_and_shows_gate(tmp_path):
    run = _run(with_params=True)
    for item in run["inputs"]:
        item["load_samples"] = [[0.5, 1.0]]
        item["load_source"] = "profile"
        item["follow_aggressive_gate_w"] = 240.0
        item["follow_aggressive_floor_percent"] = 50.0
        item["follow_hybrid_floors"] = [[5.0, None, 480.0]]
    store = PlannerHistory(tmp_path / "hybrid")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}&slot=0&soc=60"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "<th>Gate</th>" in body
    assert "discharge follow" in body
    assert "480 W" in body
    assert "follow house floor" not in body


def test_policy_report_uses_the_recorded_vehicle_model():
    run = _run(with_params=True)
    model = {
        "capacity_soc_percent": [0.0, 50.0, 100.0],
        "capacity_wh_per_percent": [300.0, 400.0, 500.0],
        "active_load_kw": 0.1,
        "current_a": [3.0, 16.0],
        "charge": {
            "efficiency": [0.6, 0.88],
            "ac_power_kw": [0.74, 3.15],
        },
        "discharge": {
            "efficiency": [0.73, 0.94],
            "ac_power_kw": [0.72, 3.53],
        },
    }
    run["planner"]["vehicle_model"] = model

    ctx = _build_context(run)

    assert ctx.planner.vehicle_model == model
    assert ctx.planner._state_energy_kwh is not None


def test_policy_page_renders_recorded_tail_value_model(tmp_path):
    from evse_controller.agile_tail_value import save_tail_value_model
    from evse_controller.utils.config import config

    count = 201
    curve = [index * 0.5 for index in range(count)]
    model_id = "tail-test-model"
    save_tail_value_model(
        config.AGILE_TAIL_VALUE_DIR,
        {
            "version": 1,
            "model_id": model_id,
            "generated_at": "2026-12-31T09:00:00+00:00",
            "predictor": "blend_prev_median7_0.50",
            "region": "K",
            "anchor_date": "2026-12-30",
            "tail_dates": ["2026-12-31", "2027-01-01"],
            "tail_days": 2,
            "tail_soc_step_percent": 1.0,
            "output_soc_step_percent": 0.5,
            "planner_settings": {
                "vehicle_id": "legacy",
                "load_source": "fallback",
            },
            "tail_import_price_p": [[10.0] * 48 for _ in range(2)],
            "tail_export_price_p": [[5.0] * 48 for _ in range(2)],
            "terminal_credit_p": curve,
            "marginal_value_p_per_percent": [
                curve[i + 1] - curve[i] for i in range(count - 1)
            ],
        },
    )
    run = _run(with_params=True)
    run["planner"]["tail_value_model"] = {
        "model_id": model_id,
        "tail_days": 2,
        "predictor": "blend_prev_median7_0.50",
        "anchor_date": "2026-12-30",
        "generated_at": "2026-12-31T09:09:09+00:00",
        "planner_settings": {
            "vehicle_id": "legacy",
            "load_source": "fallback",
        },
    }
    ctx = _build_context(run)
    assert ctx.tail_model["loaded"] is True
    assert ctx.planner._terminal_credit_curve is not None

    store = PlannerHistory(tmp_path / "tail-report")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    body = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}"
    ).get_data(as_text=True)

    assert "Tail continuation value" in body
    assert model_id in body
    assert "Marginal tail continuation value" in body


def test_policy_report_uses_the_run_fixed_discharge_max_only_flag():
    run = _run(with_params=True)
    run["planner"]["fixed_discharge_max_only"] = True
    ctx = _build_context(run)

    assert ctx.planner.fixed_discharge_max_only is True


def test_page_shows_follow_modes_and_their_gates(tmp_path):
    run = _run(with_params=True)
    run["forecast_days"] = 1
    for item in run["inputs"]:
        item["load_samples"] = [[0.1, 0.5], [0.8, 0.5]]
        item["load_source"] = "profile"
        item["follow_conservative_gate_w"] = 0.0
        item["follow_aggressive_gate_w"] = 0.0
        item["follow_conservative_floor_percent"] = 45.0
        item["follow_aggressive_floor_percent"] = 50.0
    store = PlannerHistory(tmp_path / "follow")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}&slot=0&soc=60"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Follow gates for this slot" in body
    assert "follow house conservative" in body
    assert "follow house aggressive" in body
    assert "Starts at house import" in body


def test_page_shows_config_limits_only_when_there_is_no_target(tmp_path):
    run = _run(with_params=True)
    run["target_soc"] = None
    run["planner"]["target_soc_percent"] = None
    run["planner"]["discharge_floor_percent"] = 40.0
    store = PlannerHistory(tmp_path / "no-target")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(f"/reports/policy?date={DAY.isoformat()}")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "config limits only" in body
    assert "export floor 40.0%" in body


def test_context_uses_the_readiness_target_when_not_in_planner_params():
    run = _run(with_params=True)
    run["target_soc"] = None
    run["planner"]["target_soc_percent"] = None
    run["readiness"] = {
        "target_soc": 97.0,
        "ready_by": "2026-11-09T09:00:00",
        "status": "active",
    }

    ctx = _build_context(run)

    assert ctx.target == pytest.approx(97.0)


def test_context_prefers_a_checkpoint_target():
    run = _run(with_params=True)
    run["target_soc"] = None
    run["planner"]["target_soc_percent"] = None
    run["readiness"] = {
        "target_soc": 97.0,
        "checkpoint_target": 70.0,
        "ready_by": "2026-11-09T09:00:00",
        "status": "active",
    }

    ctx = _build_context(run)

    assert ctx.target == pytest.approx(70.0)


def test_context_reconstructs_the_readiness_phase_split():
    run = _run(with_params=True)
    run["target_soc"] = 60.0
    run["planner"]["target_soc_percent"] = 60.0
    run["planner"]["charge_cap_percent"] = 90.0
    run["inputs"][2]["export_p"] = 100.0
    run["readiness"] = {
        "target_soc": 60.0,
        "ready_by": "2026-11-08T01:00:00",
        "status": "active",
    }

    ctx = _build_context(run)

    assert ctx.deadline_index == 2
    assert ctx.max_charge_below == pytest.approx(60.0)
    assert len(ctx.policy_phases) == 2
    assert ctx.policy_phases[1][0] == 2

    # After the deadline, below the target, maximum charge wins even though
    # the slot has a very attractive export price.
    below = ctx.policy.cells[2][100]  # 50%
    assert below.action is not None
    assert below.action.kind == "charge"
    assert below.action.current_a == pytest.approx(16.0)

    # At the target discharge is blocked; above it discharge is allowed but
    # cannot cross the target.
    at_target = ctx.policy.cells[2][120]  # 60%
    above_target = ctx.policy.cells[2][130]  # 65%
    assert at_target.action is not None
    assert at_target.action.kind != "discharge"
    assert above_target.action is not None
    assert above_target.action.kind == "discharge"
    assert above_target.action.soc_after >= 60.5 - 1e-9


def test_context_reconstructs_the_guard_phase():
    run = _run(with_params=True)
    run["target_soc"] = 60.0
    run["planner"]["target_soc_percent"] = 60.0
    run["readiness"] = {
        "target_soc": 60.0,
        "ready_by": "2026-11-08T01:00:00",
        "guard_start": "2026-11-08T00:30:00",
        "guard_slots": 1,
        "floor": 60.5,
        "status": "active",
    }

    ctx = _build_context(run)

    assert len(ctx.policy_phases) == 3
    assert [phase[0] for phase in ctx.policy_phases] == [0, 1, 2]
    assert ctx.policy_phases[1][1].discharge_floor_percent == pytest.approx(
        60.5
    )
    assert ctx.policy_phases[2][1].discharge_floor_percent == pytest.approx(
        60.5
    )
    assert ctx.deadline_index == 2
    assert ctx.max_charge_below == pytest.approx(60.0)


def test_context_reconstructs_the_post_deadline_surety_mode():
    run = _run(with_params=True)
    run["target_soc"] = 80.0
    run["planner"]["target_soc_percent"] = 80.0
    run["planner"]["max_charge_below_percent"] = 80.0
    run["readiness"] = {
        "target_soc": 80.0,
        "ready_by": "2026-11-08T00:00:00",
        "status": "active",
        "post_deadline": True,
    }

    ctx = _build_context(run)

    assert ctx.target == pytest.approx(80.0)
    assert ctx.max_charge_below == pytest.approx(80.0)
    assert ctx.planner.target_soc_percent is None
    assert ctx.planner.max_charge_below_percent == pytest.approx(80.0)
    assert ctx.planner.discharge_floor_percent == pytest.approx(80.5)
    cell = ctx.policy.cells[0][110]  # 55%
    assert cell.action is not None
    assert cell.action.kind == "charge"
    assert cell.action.current_a == pytest.approx(16.0)


def test_policy_page_draws_the_readiness_target(tmp_path):
    run = _run(with_params=True)
    run["target_soc"] = None
    run["planner"]["target_soc_percent"] = None
    run["planner"]["charge_cap_percent"] = 100.0
    run["readiness"] = {
        "target_soc": 97.0,
        "ready_by": "2026-11-09T09:00:00",
        "status": "active",
    }
    store = PlannerHistory(tmp_path / "readiness-target")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    body = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}"
    ).get_data(as_text=True)

    assert "target 97%" in body
    assert "97.0%" in body


def test_policy_page_renders_a_split_readiness_run(tmp_path):
    run = _run(with_params=True)
    run["target_soc"] = 60.0
    run["planner"]["target_soc_percent"] = 60.0
    run["planner"]["charge_cap_percent"] = 90.0
    run["inputs"][2]["export_p"] = 100.0
    run["readiness"] = {
        "target_soc": 60.0,
        "ready_by": "2026-11-08T01:00:00",
        "status": "active",
    }
    store = PlannerHistory(tmp_path / "readiness-split")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(
        f"/reports/policy?date={DAY.isoformat()}&slot=2&soc=50"
    )

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "60.0%" in body
    assert "charges at maximum" in body
    assert "01:00 · 50.0% · charge" in body


def test_page_labels_a_prior_as_a_prior(tmp_path):
    run = _run(with_params=True)
    run["forecast_days"] = 0
    for item in run["inputs"]:
        item["load_samples"] = [[0.0125 + 0.025 * i, 1 / 16] for i in range(16)]
        item["load_source"] = "prior"
        item["load_kw"] = 0.2
    store = PlannerHistory(tmp_path / "prior")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(f"/reports/policy?date={DAY.isoformat()}")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "0–400 W prior" in body


def test_page_warns_when_the_run_had_no_load_forecast(tmp_path):
    run = _run(with_params=True)
    run["forecast_days"] = 0
    for item in run["inputs"]:
        item["load_kw"] = 0.0
    run["planner"]["load_fallback_kw"] = 0.72
    store = PlannerHistory(tmp_path / "no-load")
    store.record_run(DAY, run)
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(f"/reports/policy?date={DAY.isoformat()}")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "no grid-load forecast" in body
    assert "0.72 kW fallback" in body


def test_empty_history_shows_an_explanation(tmp_path):
    store = PlannerHistory(tmp_path / "empty")
    app = Flask(__name__, template_folder=str(TEMPLATES))
    register_policy_report_routes(app, history=store)
    app.config.update(TESTING=True)

    response = app.test_client().get(f"/reports/policy?date={DAY.isoformat()}")

    assert response.status_code == 200
    assert "No Learning mode preview plans are recorded" in response.get_data(
        as_text=True
    )


def test_invalid_date_is_a_404(client):
    assert client.get("/reports/policy?date=not-a-date").status_code == 404
