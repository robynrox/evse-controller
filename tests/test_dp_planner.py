"""Synthetic optima for the pure-Python DP planner."""

from dataclasses import replace
from datetime import datetime, time, timedelta

import pytest

from evse_controller.planner.dp import DpPlanner, PlannerSlot


DAY = datetime(2026, 11, 7)


class LinearModel:
    """A deliberately simple model with analytically convenient numbers."""

    min_current_a = 3.0
    max_current_a = 10.0

    def __init__(self, efficiency: float = 0.9, voltage: float = 240.0):
        self.efficiency = efficiency
        self.voltage = voltage

    def charge_ac_power_kw(self, current_a: float) -> float:
        return current_a * self.voltage / 1000.0

    def discharge_ac_power_kw(self, current_a: float) -> float:
        return current_a * self.voltage / 1000.0

    def charge_efficiency(self, current_a: float) -> float:
        return self.efficiency

    def discharge_efficiency(self, current_a: float) -> float:
        return self.efficiency


def slot(
    index: int,
    *,
    import_p: float = 20.0,
    export_p: float = 5.0,
    load_kw: float = 1.0,
    max_charge: float = 10.0,
    max_discharge: float = 10.0,
    forced: str | None = None,
    session: str | None = None,
    exogenous_soc_delta_percent: float = 0.0,
) -> PlannerSlot:
    return PlannerSlot(
        start=DAY + timedelta(minutes=30 * index),
        slot=index,
        import_p=import_p,
        export_p=export_p,
        load_kw=load_kw,
        max_charge_current_a=max_charge,
        max_discharge_current_a=max_discharge,
        forced=forced,
        session=session,
        exogenous_soc_delta_percent=exogenous_soc_delta_percent,
    )


def planner(**kwargs) -> DpPlanner:
    params = dict(
        efficiency_model=LinearModel(),
        capacity_kwh=36.0,
        soc_step_percent=0.5,
        min_current_a=3.0,
        charge_cap_percent=97.0,
        protection_floor_percent=25.0,
        target_soc_percent=50.0,
    )
    params.update(kwargs)
    return DpPlanner(**params)


def test_actions_keep_absolute_slots_when_the_horizon_starts_mid_day():
    result = planner().plan(
        [slot(24), slot(25)],
        initial_soc_percent=50,
    )

    assert [action.slot for action in result.actions] == [24, 25]
    assert [action.start.hour for action in result.actions] == [12, 12]


def test_policy_exposes_a_cell_for_every_slot_and_soC():
    p = planner()
    slots = [
        slot(0, import_p=10.0, export_p=0.0, load_kw=0.0),
        slot(1, import_p=10.0, export_p=50.0, load_kw=0.0),
    ]
    policy = p.policy(slots, 50.0)

    assert len(policy.cells) == 2
    assert len(policy.cells[0]) == p._state_count + 1
    assert len(policy.energy_values) == 3
    assert len(policy.policy_values) == 3
    cell = policy.cells[0][100]  # 50%
    assert cell.action is not None
    assert cell.soc_percent == pytest.approx(50.0)
    assert cell.target_reachable is True
    assert cell.cost_to_go_p is not None
    assert cell.advantage_p is not None


def test_policy_options_match_the_chosen_cell_action():
    p = planner()
    slots = [
        slot(0, import_p=10.0, export_p=0.0, load_kw=0.0),
        slot(1, import_p=10.0, export_p=50.0, load_kw=0.0),
    ]
    policy = p.policy(slots, 50.0)
    cell = policy.cells[0][100]
    options = p.options(policy, 0, 100)

    assert options
    assert options[0].kind == cell.action.kind
    assert options[0].current_a == pytest.approx(cell.action.current_a)
    assert {option.kind for option in options} >= {"idle", "charge"}
    costs = [option.policy_cost_p for option in options]
    assert costs == sorted(costs)


def test_policy_cost_matches_the_forward_plan():
    p = planner()
    slots = [
        slot(0, import_p=10.0, export_p=0.0, load_kw=0.0),
        slot(1, import_p=10.0, export_p=50.0, load_kw=0.0),
    ]
    plan = p.plan(slots, 50.0)
    policy = p.policy(slots, 50.0)

    assert policy.total_cost_p == pytest.approx(plan.total_cost_p)
    assert policy.final_soc == pytest.approx(plan.final_soc)


def test_policy_marks_an_unreachable_target():
    p = planner(target_soc_percent=95.0)
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    policy = p.policy(slots, 40.0)

    assert policy.relaxed is True
    cell = policy.cells[0][80]
    assert cell.target_reachable is False
    # Surety: an unreachable target uses the maximum charge arc.
    assert cell.action.kind == "charge"
    assert cell.action.current_a == pytest.approx(10.0)


@pytest.mark.parametrize("limit", [16, 32])
def test_policy_only_uses_integer_currents_within_the_wallbox_limit(limit):
    p = planner()
    slots = [
        slot(
            0,
            import_p=10.0,
            export_p=50.0,
            load_kw=0.0,
            max_charge=limit,
            max_discharge=limit,
        )
    ]
    policy = p.policy(slots, 50.0)
    options = p.options(policy, 0, 100)

    charge_options = [
        option for option in options if option.kind == "charge"
    ]
    charge = [option.current_a for option in charge_options]
    discharge = [
        option.current_a
        for option in options
        if option.kind == "discharge"
    ]

    # Pure charging is full current with integer stop targets, not a set of
    # intermediate fixed-current arcs.
    assert charge
    assert set(charge) == {float(limit)}
    stop_targets = sorted(
        option.stop_soc_percent
        for option in charge_options
        if option.stop_soc_percent is not None
    )
    assert stop_targets
    assert all(target.is_integer() for target in stop_targets)
    assert stop_targets == list(
        range(51, 51 + len(stop_targets))
    )
    assert any(
        option.stop_soc_percent is None for option in charge_options
    )
    assert len(charge_options) < limit

    expected = [float(value) for value in range(3, limit + 1)]
    assert sorted(discharge) == expected
    assert all(value.is_integer() for value in charge + discharge)


def test_fixed_discharge_respects_the_export_floor():
    p = planner(
        protection_floor_percent=25.0,
        discharge_floor_percent=40.0,
        target_soc_percent=None,
    )
    slots = [
        slot(index, import_p=10.0, export_p=100.0, load_kw=0.0)
        for index in range(4)
    ]

    policy = p.policy(slots, 60.0)

    for action in policy.actions:
        if action.kind == "discharge":
            assert action.soc_after >= 40.0 - 1e-9
    for row in policy.cells:
        for cell in row:
            if cell.action is not None and cell.action.kind == "discharge":
                assert cell.action.soc_after >= 40.0 - 1e-9


def test_no_terminal_target_optimises_within_the_config_limits():
    p = planner(target_soc_percent=None)
    slots = [
        slot(0, import_p=10.0, export_p=50.0, load_kw=0.0),
    ]

    plan = p.plan(slots, 60.0)
    policy = p.policy(slots, 60.0)

    assert plan.success is True
    assert plan.relaxed is False
    assert policy.relaxed is False
    assert all(
        cell.target_reachable
        for row in policy.cells
        for cell in row
    )
    assert plan.final_soc >= p.protection_floor_percent


def test_grid_cost_uses_the_load_distribution():
    p = planner()
    sample_slot = replace(
        slot(0, import_p=20.0, export_p=0.0, load_kw=0.1),
        load_samples=((0.1, 0.5), (0.9, 0.5)),
    )

    # Mean load is 0.5 kW for half an hour at 20p.
    assert p._grid_cost(sample_slot, 0.0, 0.0) == pytest.approx(5.0)


def test_follow_house_arcs_use_gates_and_load_samples():
    p = planner()
    sample_slot = replace(
        slot(0, import_p=20.0, export_p=5.0, load_kw=0.3),
        load_samples=((0.3, 0.5), (1.0, 0.5)),
        follow_conservative_gate_w=0.0,
        follow_aggressive_gate_w=0.0,
        follow_conservative_floor_percent=45.0,
        follow_aggressive_floor_percent=50.0,
    )
    policy = p.policy([sample_slot], 60.0)
    options = p.options(policy, 0, 120)

    by_kind = {option.kind: option for option in options}
    assert "follow_house_conservative" in by_kind
    assert "follow_house_aggressive" in by_kind
    conservative = by_kind["follow_house_conservative"]
    aggressive = by_kind["follow_house_aggressive"]
    assert conservative.current_min_a == pytest.approx(3.0)
    assert conservative.current_max_a == pytest.approx(4.0)
    assert aggressive.current_min_a == pytest.approx(3.0)
    assert aggressive.current_max_a == pytest.approx(5.0)
    assert conservative.follow and aggressive.follow


def test_house_follow_threshold_variants_gate_the_load_current():
    p = planner(
        target_soc_percent=None,
        house_follow_thresholds=True,
    )
    sample_slot = replace(
        slot(0, import_p=30.0, export_p=0.0, load_kw=0.8, max_discharge=10.0),
        load_samples=((0.5, 0.4), (0.8, 0.3), (1.1, 0.3)),
        follow_conservative_gate_w=0.0,
        follow_aggressive_gate_w=0.0,
        follow_conservative_floor_percent=25.0,
        follow_aggressive_floor_percent=25.0,
    )
    templates = p._cached_action_templates(sample_slot)
    conservative = {
        round(float(t.gate_w), 3): t
        for t in templates
        if t.kind == "follow_house_conservative"
    }

    assert {720.0, 960.0} <= set(conservative)
    # Gate 720 W admits the 0.8 kW sample (3 A); gate 960 W skips it.
    assert conservative[720.0].current_min_a == pytest.approx(3.0)
    assert conservative[960.0].current_min_a == pytest.approx(4.0)
    assert conservative[960.0].current_max_a == pytest.approx(4.0)


def test_threshold_gated_house_follow_skips_low_load_outcomes():
    p = planner(
        target_soc_percent=None,
        house_follow_thresholds=True,
        terminal_energy_value_p_per_kwh=20.0,
        fixed_discharge_max_only=True,
    )
    sample_slot = replace(
        slot(0, import_p=30.0, export_p=0.0, load_kw=0.3, max_discharge=4.0),
        load_samples=((0.3, 0.9), (1.2, 0.1)),
        follow_conservative_gate_w=0.0,
        follow_aggressive_gate_w=0.0,
        follow_conservative_floor_percent=25.0,
        follow_aggressive_floor_percent=25.0,
    )
    policy = p.policy([sample_slot], 60.0)
    result = p.plan([sample_slot], 60.0)

    chosen = policy.cells[0][120].action
    assert chosen.kind == "follow_house_conservative"
    assert chosen.current_min_a == pytest.approx(4.0)
    assert chosen.gate_w == pytest.approx(720.0)
    options = p.options(policy, 0, 120)
    assert options[0].kind == chosen.kind
    assert options[0].gate_w == pytest.approx(chosen.gate_w)
    assert options[0].policy_cost_p == pytest.approx(
        chosen.policy_cost_p
    )
    # The ungated 3 A arc loses on the low-load outcome; the threshold arc
    # starts only when the load reaches the modelled current.
    ungated = next(
        option
        for option in options
        if option.kind == "follow_house_conservative"
        and option.gate_w == 0.0
    )
    assert ungated.policy_cost_p > chosen.policy_cost_p
    assert result.actions[0].kind == chosen.kind
    assert result.actions[0].gate_w == pytest.approx(chosen.gate_w)


def test_general_arc_skips_low_surplus_and_picks_profitable_threshold():
    p = planner(
        target_soc_percent=None,
        general_arcs=True,
        terminal_energy_value_p_per_kwh=20.0,
    )
    sample_slot = replace(
        slot(
            0,
            import_p=30.0,
            export_p=0.0,
            load_kw=-0.5,
            max_charge=10.0,
        ),
        load_samples=((-0.2, 0.9), (-1.5, 0.1)),
        follow_conservative_gate_w=0.0,
        follow_aggressive_gate_w=0.0,
    )
    policy = p.policy([sample_slot], 50.0)
    action = policy.cells[0][100].action

    assert action.kind == "general_charge"
    assert action.current_min_a == pytest.approx(6.0)
    assert action.current_max_a == pytest.approx(6.0)
    assert action.charge_gate_w == pytest.approx(720.0)
    assert action.charge_floor_current_a == pytest.approx(3.0)
    assert action.discharge_gate_w is None
    result = p.plan([sample_slot], 50.0)
    assert result.actions[0].kind == action.kind
    assert result.actions[0].charge_gate_w == pytest.approx(720.0)
    assert p.options(policy, 0, 100)[0].charge_gate_w == pytest.approx(
        720.0
    )


def test_general_arc_combines_charge_and_discharge_thresholds():
    p = planner(
        target_soc_percent=None,
        general_arcs=True,
        terminal_energy_value_p_per_kwh=20.0,
        fixed_discharge_max_only=True,
    )
    sample_slot = replace(
        slot(
            0,
            import_p=30.0,
            export_p=0.0,
            load_kw=0.2,
            max_charge=10.0,
            max_discharge=10.0,
        ),
        load_samples=((-1.5, 0.3), (1.2, 0.4), (0.2, 0.3)),
        follow_conservative_gate_w=0.0,
        follow_aggressive_gate_w=0.0,
    )
    policy = p.policy([sample_slot], 50.0)
    action = policy.cells[0][100].action

    assert action.kind == "general_bidirectional"
    assert action.charge_gate_w == pytest.approx(720.0)
    assert action.discharge_gate_w == pytest.approx(720.0)
    assert action.charge_floor_current_a == pytest.approx(3.0)
    assert action.discharge_floor_current_a == pytest.approx(3.0)
    assert action.current_min_a < 0 < action.current_max_a
    assert action.charge_gate_w is not None
    assert action.discharge_gate_w is not None


def test_general_arc_discharge_skips_low_load_outcomes():
    p = planner(
        target_soc_percent=None,
        general_arcs=True,
        terminal_energy_value_p_per_kwh=20.0,
        fixed_discharge_max_only=True,
    )
    sample_slot = replace(
        slot(
            0,
            import_p=30.0,
            export_p=0.0,
            load_kw=0.3,
            max_discharge=4.0,
        ),
        load_samples=((0.3, 0.9), (1.2, 0.1)),
        follow_conservative_gate_w=0.0,
        follow_aggressive_gate_w=0.0,
    )
    result = p.plan([sample_slot], 60.0)
    action = result.actions[0]

    assert action.kind == "general_discharge"
    assert action.discharge_gate_w == pytest.approx(720.0)
    assert action.discharge_floor_current_a == pytest.approx(3.0)
    assert action.charge_gate_w is None
    assert action.current_min_a == pytest.approx(-4.0)
    assert action.current_max_a == pytest.approx(-4.0)


def test_discharge_stop_target_stops_part_way_through_a_slot():
    p = planner(
        target_soc_percent=None,
        general_arcs=True,
        fixed_discharge_max_only=True,
        discharge_floor_percent=40.0,
    )
    sample_slot = replace(
        slot(
            0,
            import_p=30.0,
            export_p=30.0,
            load_kw=0.0,
            max_discharge=10.0,
        ),
        load_samples=((0.0, 1.0),),
    )
    result = p.plan([sample_slot], 42.0)
    action = result.actions[0]

    assert action.kind == "discharge"
    assert action.stop_soc_percent == pytest.approx(40.0)
    assert action.soc_after == pytest.approx(40.0)
    assert action.current_a == pytest.approx(10.0)
    assert 0.0 < action.charge_fraction < 1.0
    policy = p.policy([sample_slot], 42.0)
    option = policy.cells[0][84].action
    assert option.kind == "discharge"
    assert option.stop_soc_percent == pytest.approx(40.0)


def test_general_arc_floor_can_force_an_intermediate_current():
    """A floor above the load-required current can beat both min and max."""
    from datetime import datetime

    from evse_controller.tariffs.octopus.battery_efficiency import (
        BatteryEfficiencyModel,
    )

    p = DpPlanner(
        efficiency_model=BatteryEfficiencyModel(),
        capacity_kwh=47.265,
        soc_step_percent=0.1,
        min_current_a=3.0,
        charge_cap_percent=97.0,
        protection_floor_percent=25.0,
        discharge_floor_percent=25.0,
        target_soc_percent=None,
        terminal_energy_value_p_per_kwh=20.0,
        voltage_v=240.0,
        general_arcs=True,
        fixed_discharge_max_only=True,
    )
    sample_slot = PlannerSlot(
        start=datetime(2027, 1, 1, 12),
        slot=24,
        import_p=32.26,
        export_p=10.0,
        load_kw=0.95,
        load_samples=((0.95, 1.0),),
        max_charge_current_a=16.0,
        max_discharge_current_a=16.0,
        follow_conservative_gate_w=0.0,
        follow_aggressive_gate_w=0.0,
    )
    policy = p.policy([sample_slot], 55.0)
    action = policy.cells[0][550].action

    assert action.kind == "general_discharge"
    assert action.discharge_floor_current_a == pytest.approx(4.0)
    assert action.discharge_gate_w == pytest.approx(720.0)
    assert action.current_min_a == pytest.approx(-4.0)
    assert action.current_max_a == pytest.approx(-4.0)


def test_planner_voltage_scales_the_follow_current():
    sample_slot = replace(
        slot(0, import_p=20.0, export_p=5.0, load_kw=0.95),
        load_samples=((0.95, 1.0),),
        follow_conservative_gate_w=0.0,
        follow_conservative_floor_percent=45.0,
    )

    def conservative_max(voltage_v):
        p = planner(voltage_v=voltage_v)
        policy = p.policy([sample_slot], 60.0)
        options = p.options(policy, 0, 120)
        return next(
            option.current_max_a
            for option in options
            if option.kind == "follow_house_conservative"
        )

    assert conservative_max(240.0) == pytest.approx(3.0)
    assert conservative_max(230.0) == pytest.approx(4.0)


def test_follow_solar_charges_only_from_negative_load():
    p = planner()
    sample_slot = replace(
        slot(0, import_p=20.0, export_p=5.0, load_kw=-0.5),
        load_samples=((-0.8, 0.5), (0.2, 0.5)),
    )
    policy = p.policy([sample_slot], 50.0)
    options = p.options(policy, 0, 100)

    solar = next(
        option for option in options if option.kind == "follow_solar"
    )
    assert solar.follow
    assert solar.current_min_a == pytest.approx(3.0)
    assert solar.current_max_a == pytest.approx(3.0)


def test_fixed_templates_are_unique_per_soc_step():
    templates = planner()._plan_templates(slot(0))
    keys = [
        (template.kind, template.delta_steps)
        for template in templates
        if template.kind in ("charge", "discharge")
    ]

    assert len(keys) == len(set(keys))


def test_pure_charge_arcs_use_full_current_and_integer_stop_targets():
    p = planner()  # 10 A max, 36 kWh, LinearModel at 0.9 efficiency
    slots = [slot(0, import_p=10.0, export_p=50.0, load_kw=0.0)]
    policy = p.policy(slots, 50.0)
    options = p.options(policy, 0, 100)
    charges = [option for option in options if option.kind == "charge"]

    # 10 A adds 3.0% in half an hour, so the pure charge options are stop at
    # 51%, stop at 52%, or the full-slot charge to 53%.
    assert [option.stop_soc_percent for option in charges] == [
        51.0,
        52.0,
        None,
    ]
    assert all(option.current_a == pytest.approx(10.0) for option in charges)
    by_stop = {option.stop_soc_percent: option for option in charges}
    assert by_stop[51.0].soc_after == pytest.approx(51.0)
    assert by_stop[52.0].soc_after == pytest.approx(52.0)
    assert by_stop[None].soc_after == pytest.approx(53.0)
    # Partial-slot energy and cost scale with the amount added.
    assert by_stop[51.0].immediate_cost_p == pytest.approx(
        by_stop[None].immediate_cost_p / 3.0
    )
    assert by_stop[52.0].immediate_cost_p == pytest.approx(
        2.0 * by_stop[None].immediate_cost_p / 3.0
    )
    assert by_stop[51.0].charge_fraction == pytest.approx(1.0 / 3.0)
    assert by_stop[52.0].charge_fraction == pytest.approx(2.0 / 3.0)
    assert by_stop[None].charge_fraction == pytest.approx(1.0)


def test_pure_charge_arcs_stop_at_the_charge_cap_near_full():
    p = planner(target_soc_percent=None)
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]
    policy = p.policy(slots, 96.0)
    charge_options = [
        option
        for option in p.options(policy, 0, 192)
        if option.kind == "charge"
    ]
    stop = {option.stop_soc_percent: option for option in charge_options}
    assert 97.0 in stop
    assert stop[97.0].soc_after == pytest.approx(97.0)
    assert stop[97.0].current_a == pytest.approx(10.0)
    # The full-slot arc would cross the cap and is rejected; the 97% target
    # remains reachable as a partial-slot charge.
    assert None not in stop


def _nonlinear_capacity_model():
    return {
        "capacity_soc_percent": [0.0, 25.0, 50.0, 75.0, 100.0],
        "capacity_wh_per_percent": [300.0, 300.0, 400.0, 500.0, 600.0],
        "active_load_kw": 0.1,
        "current_a": [3.0, 10.0],
        "charge": {
            "efficiency": [0.9, 0.9],
            "ac_power_kw": [0.72, 2.4],
        },
        "discharge": {
            "efficiency": [0.9, 0.9],
            "ac_power_kw": [0.72, 2.4],
        },
    }


def test_policy_path_matches_forward_plan_with_nonlinear_capacity():
    model = _nonlinear_capacity_model()
    p = planner(
        target_soc_percent=None,
        vehicle_model=model,
        capacity_kwh=40.0,
    )
    slots = [
        slot(0, import_p=5.0, export_p=0.0, load_kw=0.5),
        slot(1, import_p=30.0, export_p=5.0, load_kw=0.5),
        slot(2, import_p=10.0, export_p=50.0, load_kw=0.5),
    ]
    plan = p.plan(slots, initial_soc_percent=25.0)
    policy = p.policy(slots, initial_soc_percent=25.0)

    assert policy.total_cost_p == pytest.approx(plan.total_cost_p)
    assert policy.final_soc == pytest.approx(plan.final_soc)
    assert policy.relaxed == plan.relaxed
    assert len(policy.actions) == len(plan.actions)
    for expected, actual in zip(plan.actions, policy.actions):
        assert actual.slot == expected.slot
        assert actual.kind == expected.kind
        assert actual.current_a == pytest.approx(expected.current_a)
        assert actual.soc_before == pytest.approx(expected.soc_before)
        assert actual.soc_after == pytest.approx(expected.soc_after)
        assert actual.stop_soc_percent == expected.stop_soc_percent
        assert actual.cost_p == pytest.approx(expected.cost_p)


def test_fractional_vehicle_capacity_transition_interpolates_values():
    p = planner(
        target_soc_percent=None,
        vehicle_model=_nonlinear_capacity_model(),
        capacity_kwh=40.0,
    )
    state = 50  # 25% on the 0.5% grid
    energies = p._state_energy_kwh
    assert energies is not None
    step_energy = energies[state + 1] - energies[state]
    position = p._fractional_position_for_delta(
        state, step_energy * 0.25
    )
    assert position == pytest.approx(state + 0.25)
    layer = [float(index) for index in range(p._state_count + 1)]
    assert p._value_at_position(layer, state + 0.25) == (
        pytest.approx(state + 0.25)
    )


def test_follow_arc_future_value_is_a_probability_mixture():
    p = planner(
        target_soc_percent=None,
        vehicle_model=_nonlinear_capacity_model(),
        capacity_kwh=40.0,
    )
    template = next(
        template
        for template in p._action_templates(_bidirectional_slot())
        if template.kind == "follow_bidirectional_conservative"
    )
    state = 100  # 50%
    next_state = p._feasible_next_state(state, template)
    assert next_state is not None
    assert template.outcomes
    layer = [float(index) for index in range(p._state_count + 1)]
    expected_position = sum(
        weight * p._transition_position(state, template, delta)
        for weight, delta in template.outcomes
    ) / sum(weight for weight, _delta in template.outcomes)

    policy_value, energy_value = p._future_values(
        state, template, next_state, layer, layer
    )

    assert policy_value == pytest.approx(expected_position)
    assert energy_value == pytest.approx(layer[next_state])


def test_fitted_capacity_curve_changes_soc_landing_and_target_energy():
    from evse_controller.vehicle_model_fit import energy_step_wh

    model = _nonlinear_capacity_model()
    p = planner(target_soc_percent=None, vehicle_model=model)
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]
    policy = p.policy(slots, 25.0)

    low = [
        option
        for option in p.options(policy, 0, 50)  # 25% SoC
        if option.kind == "charge"
    ]
    high = [
        option
        for option in p.options(policy, 0, 150)  # 75% SoC
        if option.kind == "charge"
    ]
    low_full = next(option for option in low if option.stop_soc_percent is None)
    high_full = next(option for option in high if option.stop_soc_percent is None)

    # The same 1.08 kWh full-slot charge adds more dashboard percentage at
    # lower SoC, where each point is cheaper in energy terms.
    assert low_full.soc_after == pytest.approx(28.5)
    assert high_full.soc_after == pytest.approx(77.0)
    assert (low_full.soc_after - 25.0) > (high_full.soc_after - 75.0)

    stop_27 = next(option for option in low if option.stop_soc_percent == 27.0)
    expected_stored_kwh = energy_step_wh(model, 25.0, 27.0) / 1000.0
    expected_fraction = expected_stored_kwh / 1.08
    assert stop_27.charge_fraction == pytest.approx(expected_fraction)
    assert stop_27.immediate_cost_p == pytest.approx(
        low_full.immediate_cost_p * expected_fraction
    )


def test_charge_targets_do_not_grid_charge_into_free_solar_headroom():
    p = planner(
        target_soc_percent=None,
        charge_cap_percent=97.0,
        terminal_energy_value_p_per_kwh=30.0,
    )
    slots = [slot(0, import_p=5.0, export_p=0.0, load_kw=0.5, max_charge=16.0)]
    for index in range(1, 5):
        slots.append(
            slot(
                index,
                import_p=5.0,
                export_p=0.0,
                load_kw=-3.0,
                max_charge=16.0,
            )
        )

    result = p.plan(slots, 92.0)

    assert result.final_soc == pytest.approx(97.0)
    assert result.actions[0].kind != "charge"
    assert any(action.kind == "follow_solar" for action in result.actions)


def test_fixed_discharge_max_only_keeps_the_maximum_fixed_current():
    sample_slot = replace(
        slot(0, import_p=25.0, export_p=10.0, load_kw=0.5),
        load_samples=((0.5, 1.0),),
        follow_hybrid_floors=((5.0, None, 0.0),),
        max_discharge_current_a=10.0,
    )

    default_fixed = [
        template.current_a
        for template in planner()._action_templates(sample_slot)
        if template.kind == "discharge"
    ]
    follow_first = planner(
        fixed_discharge_max_only=True,
        hybrid_unconditional=True,
    )._action_templates(sample_slot)
    fixed = [
        template.current_a
        for template in follow_first
        if template.kind == "discharge"
    ]
    hybrids = [
        template.floor_current_a
        for template in follow_first
        if template.kind == "follow_house_floor_aggressive"
    ]

    assert default_fixed == [3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    assert fixed == [10.0]
    assert hybrids == [5.0]


def test_hybrid_floor_arc_follows_above_the_floor():
    sample_slot = replace(
        slot(0, import_p=25.0, export_p=10.0, load_kw=0.5),
        load_samples=((0.5, 0.5), (3.8, 0.5)),
        follow_hybrid_floors=((5.0, 0.0, None),),
    )

    templates = planner()._action_templates(sample_slot)
    hybrid = next(
        template
        for template in templates
        if template.kind == "follow_house_floor_conservative"
    )

    assert hybrid.floor_current_a == 5.0
    assert hybrid.current_min_a == 5.0
    assert hybrid.current_max_a == 10.0
    assert hybrid.follow


def test_options_expose_follow_gates():
    sample_slot = replace(
        slot(0, import_p=25.0, export_p=10.0, load_kw=0.5),
        load_samples=((0.5, 0.5), (3.8, 0.5)),
        follow_aggressive_gate_w=240.0,
        follow_aggressive_floor_percent=50.0,
        follow_hybrid_floors=((5.0, None, 480.0),),
    )
    p = planner(target_soc_percent=None)
    policy = p.policy([sample_slot], initial_soc_percent=60.0)

    options = {
        option.kind: option for option in p.options(policy, 0, 120)
    }

    assert options["follow_house_aggressive"].gate_w == 240.0
    assert options["follow_house_floor_aggressive"].gate_w == 480.0
    assert options["idle"].gate_w is None


def test_hybrid_floor_at_the_discharge_limit_is_not_offered():
    sample_slot = replace(
        slot(
            0,
            import_p=25.0,
            export_p=10.0,
            load_kw=0.5,
            max_discharge=16.0,
        ),
        load_samples=((0.5, 0.5), (3.8, 0.5)),
        follow_hybrid_floors=(
            (16.0, 0.0, 480.0),
            (15.0, 0.0, 480.0),
        ),
        follow_hybrid_balanced_floors=((16.0, 480.0),),
    )

    templates = planner()._action_templates(sample_slot)

    hybrid_floors = [
        template.floor_current_a
        for template in templates
        if template.kind.startswith("follow_house_floor")
    ]
    assert hybrid_floors == [15.0, 15.0]


def test_idle_beats_follow_when_the_future_export_is_more_valuable():
    p = planner(
        target_soc_percent=None,
        discharge_floor_percent=40.0,
    )
    current = replace(
        slot(0, import_p=15.0, export_p=15.0, load_kw=0.3),
        load_samples=((0.3, 0.95), (3.5, 0.05)),
        follow_aggressive_gate_w=720.0,
        follow_aggressive_floor_percent=40.0,
    )
    future = replace(
        slot(1, import_p=15.0, export_p=27.4, load_kw=0.3),
        follow_aggressive_gate_w=720.0,
        follow_aggressive_floor_percent=40.0,
    )

    result = p.plan([current, future], 41.0)

    assert result.actions[0].kind in ("idle", "charge")
    assert result.actions[1].kind == "discharge"


def test_flat_price_seven_slot_plan_does_not_over_discharge():
    p = planner(
        target_soc_percent=None,
        discharge_floor_percent=40.0,
    )
    slots = [
        replace(
            slot(index, import_p=20.0, export_p=20.0, load_kw=0.3),
            load_samples=(
                ((0.3, 0.95), (3.5, 0.05))
                if index == 0
                else ((0.3, 1.0),)
            ),
            follow_aggressive_gate_w=720.0,
            follow_aggressive_floor_percent=40.0,
        )
        for index in range(8)
    ]
    without_follow = [
        replace(
            item,
            follow_aggressive_gate_w=None,
            follow_conservative_gate_w=None,
        )
        for item in slots
    ]

    with_follow = p.plan(slots, 45.0)
    fixed_only = p.plan(without_follow, 45.0)

    assert with_follow.final_soc >= 40.0
    assert with_follow.total_cost_p <= fixed_only.total_cost_p + 1e-6


def test_unlikely_load_spike_is_priced_in_the_follow_arc():
    sample_slot = replace(
        slot(
            0,
            import_p=32.26,
            export_p=18.0,
            load_kw=0.3,
            max_discharge=16.0,
        ),
        load_samples=((0.3, 0.95), (3.5, 0.05)),
        follow_aggressive_gate_w=720.0,
        follow_aggressive_floor_percent=40.0,
    )

    templates = planner()._action_templates(sample_slot)
    idle = next(t for t in templates if t.kind == "idle")
    follow = next(
        t for t in templates if t.kind == "follow_house_aggressive"
    )

    assert follow.cost_p < idle.cost_p
    assert follow.current_max_a >= 14.0
    assert follow.delta_steps < 0

    without_spike = replace(
        sample_slot, load_samples=((0.3, 1.0),)
    )
    kinds = {
        t.kind for t in planner()._action_templates(without_spike)
    }
    assert "follow_house_aggressive" not in kinds


def test_unconditional_hybrid_floor_ignores_the_gate():
    sample_slot = replace(
        slot(0, import_p=25.0, export_p=10.0, load_kw=0.5),
        load_samples=((0.2, 0.5), (0.8, 0.5)),
        follow_hybrid_floors=((5.0, None, 5000.0),),
    )

    conditional = planner()._action_templates(sample_slot)
    assert not any(
        template.kind == "follow_house_floor_aggressive"
        for template in conditional
    )

    templates = planner(
        hybrid_unconditional=True
    )._action_templates(sample_slot)
    hybrid = next(
        template
        for template in templates
        if template.kind == "follow_house_floor_aggressive"
    )
    fixed = next(
        template
        for template in templates
        if template.kind == "discharge"
        and template.current_a == 5.0
    )

    assert hybrid.gate_w is None
    assert hybrid.current_min_a == 5.0
    assert hybrid.current_max_a == 5.0
    assert hybrid.cost_p == pytest.approx(fixed.cost_p)
    assert hybrid.delta_steps == fixed.delta_steps


def test_balanced_hybrid_floor_uses_zero_bias():
    sample_slot = replace(
        slot(0, import_p=25.0, export_p=10.0, load_kw=0.5),
        load_samples=((0.5, 0.5), (3.8, 0.5)),
        follow_hybrid_balanced_floors=((5.0, 0.0),),
    )

    template = next(
        template
        for template in planner()._action_templates(sample_slot)
        if template.kind == "follow_house_floor_balanced"
    )

    assert template.floor_current_a == 5.0
    assert template.current_min_a == 5.0
    assert template.current_max_a == 10.0


def test_hybrid_penalty_raises_the_hybrid_cost():
    sample_slot = replace(
        slot(0, import_p=25.0, export_p=10.0, load_kw=0.5),
        load_samples=((0.5, 0.5), (3.8, 0.5)),
        follow_hybrid_floors=((5.0, 0.0, None),),
    )

    free = next(
        template
        for template in planner()._action_templates(sample_slot)
        if template.kind == "follow_house_floor_conservative"
    )
    penalised = next(
        template
        for template in planner(hybrid_penalty_p=1.0)._action_templates(
            sample_slot
        )
        if template.kind == "follow_house_floor_conservative"
    )

    assert penalised.cost_p == pytest.approx(free.cost_p + 1.0)


def test_hybrid_floor_can_beat_a_fixed_only_plan():
    slots = [
        replace(
            slot(
                index,
                import_p=25.0,
                export_p=10.0,
                load_kw=0.5,
            ),
            load_samples=((0.5, 0.8), (3.8, 0.2)),
            follow_conservative_floor_percent=40.0,
            follow_aggressive_floor_percent=50.0,
        )
        for index in range(6)
    ]
    baseline = planner().plan(slots, 60.0)
    hybrid_slots = [
        replace(sample, follow_hybrid_floors=((5.0, 0.0, None),))
        for sample in slots
    ]
    hybrid = planner().plan(hybrid_slots, 60.0)

    assert hybrid.total_cost_p < baseline.total_cost_p
    assert any(
        action.kind.startswith("follow_house_floor")
        for action in hybrid.actions
    )


def test_flat_prices_leave_the_pack_alone():
    result = planner().plan(
        [slot(0), slot(1)],
        initial_soc_percent=50,
    )

    assert result.success
    assert result.final_soc == pytest.approx(50.0)
    assert all(action.kind == "idle" for action in result.actions)
    # Two slots of 1 kW import at 20p for half an hour each.
    assert result.total_cost_p == pytest.approx(20.0)


def test_charge_cheap_discharge_expensive():
    result = planner().plan(
        [
            slot(0, import_p=10.0, export_p=0.0, load_kw=0.0),
            slot(1, import_p=10.0, export_p=50.0, load_kw=0.0),
        ],
        initial_soc_percent=50,
    )

    assert result.success
    assert result.final_soc >= 50.0
    assert result.total_cost_p < 0.0
    assert result.actions[0].kind == "charge"
    assert result.actions[0].current_a == pytest.approx(10.0)
    assert result.actions[1].kind == "discharge"


def test_target_requires_charging_when_reachable():
    result = planner().plan(
        [slot(i, import_p=10.0, export_p=0.0, load_kw=0.0) for i in range(4)],
        initial_soc_percent=40,
    )

    assert result.success
    assert not result.relaxed
    assert result.final_soc >= 50.0
    assert any(action.kind == "charge" for action in result.actions)


def test_unreachable_target_relaxes_to_the_highest_soc():
    result = planner().plan(
        [slot(i, import_p=10.0, export_p=0.0, load_kw=0.0) for i in range(2)],
        initial_soc_percent=40,
    )

    assert not result.success
    assert result.relaxed
    assert result.final_soc == pytest.approx(46.0)
    assert "unreachable" in result.message
    charge_actions = [
        action for action in result.actions if action.kind == "charge"
    ]
    assert charge_actions
    assert all(
        action.current_a == pytest.approx(10.0)
        for action in charge_actions
    )


def test_unreachable_target_uses_the_full_current_when_steps_collide():
    # A 100 kWh pack makes 7-10 A round to the same 0.5% SoC step.
    # The normal charge dedupe keeps the highest current, and surety also
    # requires the maximum 10 A rather than a cheaper lower current.
    p = planner(capacity_kwh=100.0, target_soc_percent=95.0)
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    result = p.plan(slots, initial_soc_percent=40.0)
    policy = p.policy(slots, initial_soc_percent=40.0)

    assert result.relaxed
    charge = [action for action in result.actions if action.kind == "charge"]
    assert charge and charge[0].current_a == pytest.approx(10.0)
    cell = policy.cells[0][80]  # 40%
    assert cell.action is not None
    assert cell.action.current_a == pytest.approx(10.0)


def test_post_deadline_below_target_uses_maximum_charge():
    # Below the target after the deadline the only arc is maximum charge.
    p = planner(
        capacity_kwh=100.0,
        target_soc_percent=None,
        max_charge_below_percent=60.0,
    )
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    result = p.plan(slots, 40.0)

    assert [action.kind for action in result.actions] == ["charge"]
    assert result.actions[0].current_a == pytest.approx(10.0)


def test_post_deadline_target_has_no_discharge_arc():
    p = planner(
        target_soc_percent=None,
        max_charge_below_percent=60.0,
    )
    # A high export price makes discharge attractive everywhere else.
    slots = [slot(0, import_p=10.0, export_p=100.0, load_kw=0.0)]

    policy = p.policy(slots, 60.0)

    at_target = policy.cells[0][120]  # 60%
    assert at_target.action is not None
    assert at_target.action.kind != "discharge"

    above_target = policy.cells[0][122]  # 61%
    assert above_target.action is not None
    assert above_target.action.kind == "discharge"
    assert above_target.action.soc_after >= 60.0 - 1e-9


def test_post_deadline_surety_uses_full_current_near_the_cap():
    p = planner(
        capacity_kwh=100.0,
        target_soc_percent=None,
        max_charge_below_percent=95.0,
        charge_cap_percent=95.0,
    )
    slots = [slot(0, import_p=10.0, export_p=100.0, load_kw=0.0)]

    policy = p.policy(slots, 40.0)

    # Every state below the target charges at the full current.  The cache
    # must not reuse the action chosen one state further from the cap.
    for soc in (93.5, 94.0, 94.5):
        state = int(round(soc / p.soc_step_percent))
        cell = policy.cells[0][state]
        assert cell.action is not None, soc
        assert cell.action.kind == "charge", soc
        assert cell.action.current_a == pytest.approx(10.0), soc
        assert cell.action.soc_after > soc, soc
        assert cell.action.soc_after <= 95.0 + 1e-9, soc

    # The state just below the cap is clamped to the cap rather than being
    # rejected or using a weaker current.
    just_below = policy.cells[0][189]  # 94.5%
    assert just_below.action is not None
    assert just_below.action.current_a == pytest.approx(10.0)
    assert just_below.action.soc_after == pytest.approx(95.0)

    at_target = policy.cells[0][190]  # 95%
    assert at_target.action is not None
    assert at_target.action.kind == "idle"


def test_hard_floor_blocks_discharge():
    result = planner(target_soc_percent=25.0).plan(
        [
            slot(
                0,
                import_p=10.0,
                export_p=100.0,
                load_kw=0.0,
            )
        ],
        initial_soc_percent=25,
    )

    assert result.success
    assert result.final_soc == pytest.approx(25.0)
    assert all(action.kind == "idle" for action in result.actions)


def test_negative_import_price_charges_above_target():
    result = planner().plan(
        [
            slot(
                0,
                import_p=-10.0,
                export_p=0.0,
                load_kw=0.0,
            )
        ],
        initial_soc_percent=50,
    )

    assert result.success
    assert result.final_soc > 50.0
    assert result.actions[0].kind == "charge"


def test_degradation_cost_suppresses_a_marginal_cycle():
    result = planner(
        degradation_p_per_kwh=100.0,
    ).plan(
        [
            slot(0, import_p=10.0, export_p=15.0, load_kw=0.0),
            slot(1, import_p=10.0, export_p=15.0, load_kw=0.0),
        ],
        initial_soc_percent=50,
    )

    assert result.success
    assert all(action.kind == "idle" for action in result.actions)


def test_forced_idle_wins_over_a_good_export_price():
    result = planner().plan(
        [
            slot(
                0,
                import_p=10.0,
                export_p=100.0,
                load_kw=0.0,
                forced="idle",
                session="ev_away",
            )
        ],
        initial_soc_percent=60,
    )

    assert result.actions[0].kind == "idle"
    assert result.actions[0].session == "ev_away"


def test_ev_away_exogenous_loss_reduces_the_return_soc():
    result = planner().plan(
        [
            slot(
                0,
                forced="idle",
                session="ev_away",
                exogenous_soc_delta_percent=-2.0,
            ),
            slot(
                1,
                forced="idle",
                session="ev_away",
                exogenous_soc_delta_percent=-3.0,
            ),
        ],
        initial_soc_percent=60,
    )

    assert result.success
    assert [action.kind for action in result.actions] == ["idle", "idle"]
    assert result.final_soc == pytest.approx(55.0)
    assert result.actions[-1].soc_after == pytest.approx(55.0)


def test_ev_away_loss_reserves_the_discharge_floor():
    result = planner(
        target_soc_percent=None,
        discharge_floor_percent=30.0,
    ).plan(
        [
            slot(0, import_p=10.0, export_p=5.0, load_kw=0.0),
            slot(
                1,
                forced="idle",
                session="ev_away",
                exogenous_soc_delta_percent=-2.0,
            ),
        ],
        initial_soc_percent=30,
    )

    assert result.success
    assert result.actions[0].kind == "charge"
    assert result.final_soc >= 30.0


def test_forced_max_discharge_uses_the_maximum_current():
    result = planner().plan(
        [
            slot(
                0,
                import_p=10.0,
                export_p=20.0,
                load_kw=0.0,
                forced="discharge_max",
                session="grid_support",
            )
        ],
        initial_soc_percent=60,
    )

    assert result.actions[0].kind == "discharge"
    assert result.actions[0].current_a == pytest.approx(10.0)


def test_real_efficiency_model_plans_a_day():
    """The measured model and a full 48-slot horizon solve in milliseconds."""
    result = planner(
        efficiency_model=None,
        capacity_kwh=48.292,
        soc_step_percent=0.5,
        target_soc_percent=50.0,
    ).plan(
        [
            slot(
                i,
                import_p=10.0 if i < 12 else 30.0,
                export_p=20.0 if 32 <= i < 38 else 5.0,
                load_kw=0.8,
                max_charge=32,
                max_discharge=32,
            )
            for i in range(48)
        ],
        initial_soc_percent=60,
    )

    assert result.success
    assert result.final_soc >= 50.0
    assert any(action.kind == "charge" for action in result.actions)
    assert any(action.kind == "discharge" for action in result.actions)
    assert all(
        action.commanded_current_a >= 3
        for action in result.actions
        if action.kind != "idle"
    )


def test_no_terminal_value_leaves_energy_unbought_at_the_horizon_end():
    p = planner(target_soc_percent=None)
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    result = p.plan(slots, initial_soc_percent=50.0)

    assert all(action.kind != "charge" for action in result.actions)


def test_terminal_value_fills_a_cheap_slot_at_maximum_current():
    p = planner(
        target_soc_percent=None,
        terminal_energy_value_p_per_kwh=20.0,
    )
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    result = p.plan(slots, initial_soc_percent=50.0)

    charge = [action for action in result.actions if action.kind == "charge"]
    assert charge
    assert charge[0].current_a == pytest.approx(10.0)
    assert result.final_soc > 50.0


def test_terminal_value_does_not_justify_an_unprofitable_charge():
    p = planner(
        target_soc_percent=None,
        terminal_energy_value_p_per_kwh=12.0,
    )
    slots = [slot(0, import_p=50.0, export_p=0.0, load_kw=0.0)]

    result = p.plan(slots, initial_soc_percent=50.0)

    assert all(action.kind != "charge" for action in result.actions)


def test_terminal_value_is_a_continuation_value_not_a_cost_discount():
    p = planner(
        target_soc_percent=None,
        terminal_energy_value_p_per_kwh=20.0,
    )
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    result = p.plan(slots, initial_soc_percent=50.0)

    # The reported cost is real grid cost; the terminal credit only decides
    # which terminal state is preferred.
    assert result.total_cost_p == pytest.approx(
        sum(action.cost_p for action in result.actions)
    )
    assert result.total_cost_p > 0.0


def test_terminal_credit_curve_overrides_the_scalar_energy_value():
    step = 0.5
    count = int(round(100.0 / step)) + 1
    curve = [index * 10.0 for index in range(count)]
    p = planner(
        target_soc_percent=None,
        terminal_energy_value_p_per_kwh=0.0,
        terminal_credit_curve=curve,
    )
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    result = p.plan(slots, initial_soc_percent=50.0)

    assert p._terminal_credit(112) == pytest.approx(curve[112])
    assert result.actions[0].kind == "charge"
    with pytest.raises(ValueError):
        planner(terminal_credit_curve=[0.0, 1.0])


def test_terminal_value_is_visible_in_the_policy_surface():
    p = planner(
        target_soc_percent=None,
        terminal_energy_value_p_per_kwh=20.0,
    )
    slots = [slot(0, import_p=10.0, export_p=0.0, load_kw=0.0)]

    policy = p.policy(slots, initial_soc_percent=50.0)

    charge = [action for action in policy.actions if action.kind == "charge"]
    assert charge
    assert charge[0].current_a == pytest.approx(10.0)


def _bidirectional_slot():
    return replace(
        slot(0, import_p=20.0, export_p=5.0, load_kw=0.0),
        load_samples=((-3.0, 0.5), (1.0, 0.5)),
        follow_conservative_gate_w=800.0,
        follow_aggressive_gate_w=900.0,
        follow_conservative_floor_percent=45.0,
        follow_aggressive_floor_percent=50.0,
    )


def test_bidirectional_follow_arc_charges_and_discharges_from_samples():
    p = planner(target_soc_percent=None)
    policy = p.policy([_bidirectional_slot()], initial_soc_percent=70.0)

    kinds = {
        option.kind for option in p.options(policy, 0, 140)
    }

    assert "follow_bidirectional_conservative" in kinds
    assert "follow_bidirectional_aggressive" in kinds
    options = {
        option.kind: option for option in p.options(policy, 0, 140)
    }
    conservative = options["follow_bidirectional_conservative"]
    assert conservative.current_min_a < 0 < conservative.current_max_a


def test_bidirectional_arc_needs_both_surplus_and_house_demand():
    p = planner(target_soc_percent=None)
    surplus_only = replace(
        _bidirectional_slot(),
        load_samples=((-3.0, 1.0),),
    )
    house_only = replace(
        _bidirectional_slot(),
        load_samples=((1.0, 1.0),),
    )

    surplus_policy = p.policy([surplus_only], initial_soc_percent=70.0)
    house_policy = p.policy([house_only], initial_soc_percent=70.0)

    surplus_kinds = {
        option.kind for option in p.options(surplus_policy, 0, 140)
    }
    house_kinds = {
        option.kind for option in p.options(house_policy, 0, 140)
    }

    assert not {
        kind for kind in surplus_kinds if "bidirectional" in kind
    }
    assert not {
        kind for kind in house_kinds if "bidirectional" in kind
    }


UNIDIRECTIONAL_FOLLOWS = {
    "follow_solar",
    "follow_house_conservative",
    "follow_house_aggressive",
}


def test_bidirectional_follows_keep_unidirectional_arcs_when_feasible():
    p = planner(target_soc_percent=None)
    policy = p.policy([_bidirectional_slot()], initial_soc_percent=70.0)

    kinds = {option.kind for option in p.options(policy, 0, 140)}

    assert "follow_bidirectional_conservative" in kinds
    assert "follow_bidirectional_aggressive" in kinds
    assert UNIDIRECTIONAL_FOLLOWS <= kinds


def test_unidirectional_follows_return_when_no_bidirectional_arc_fits():
    p = planner(target_soc_percent=None)
    policy = p.policy([_bidirectional_slot()], initial_soc_percent=97.0)

    kinds = {option.kind for option in p.options(policy, 0, 194)}

    assert not {kind for kind in kinds if "bidirectional" in kind}
    assert "follow_house_conservative" in kinds
    assert "follow_house_aggressive" in kinds


def test_unidirectional_house_follow_can_win_over_bidirectional():
    # High degradation makes the narrow house-follow arc cheaper than the
    # bidirectional arc; it must remain eligible to win rather than being
    # suppressed merely because the bidirectional arc is feasible.
    p = planner(target_soc_percent=None, degradation_p_per_kwh=10.0)
    policy = p.policy([_bidirectional_slot()], initial_soc_percent=70.0)

    chosen = {
        cell.action.kind
        for cell in policy.cells[0]
        if cell.action is not None
    }
    result = p.plan([_bidirectional_slot()], initial_soc_percent=70.0)

    assert "follow_house_conservative" in chosen
    assert result.actions
    assert result.actions[0].kind == "follow_house_conservative"


def test_follow_templates_keep_weighted_load_outcomes():
    p = planner(target_soc_percent=None)
    templates = p._action_templates(_bidirectional_slot())
    bidir = next(
        template
        for template in templates
        if template.kind == "follow_bidirectional_conservative"
    )

    assert bidir.outcomes
    assert sum(weight for weight, _delta in bidir.outcomes) == (
        pytest.approx(1.0)
    )
    assert any(delta > 0 for _weight, delta in bidir.outcomes)
    assert any(delta < 0 for _weight, delta in bidir.outcomes)


class TestSoftSocBand:
    def test_penalty_is_linear_and_capped(self):
        p = planner(
            target_soc_percent=None,
            soft_soc_floor_percent=40.0,
            soft_soc_ceiling_percent=60.0,
            soft_soc_low_penalty_p_per_percent=0.1,
            soft_soc_high_penalty_p_per_percent=0.1,
            soft_soc_max_penalty_p_per_slot=1.0,
        )

        assert p._soft_soc_penalty(int(round(50 / 0.5))) == 0.0
        assert p._soft_soc_penalty(
            int(round(35 / 0.5))
        ) == pytest.approx(0.5)
        assert p._soft_soc_penalty(
            int(round(20 / 0.5))
        ) == pytest.approx(1.0)
        assert p._soft_soc_penalty(
            int(round(65 / 0.5))
        ) == pytest.approx(0.5)

    def test_soft_band_limits_a_high_value_discharge(self):
        slots = [
            slot(index, import_p=30.0, export_p=80.0, load_kw=0.0)
            for index in range(2)
        ]
        without_band = planner(target_soc_percent=None).plan(
            slots, 45.0
        )
        with_band = planner(
            target_soc_percent=None,
            soft_soc_floor_percent=40.0,
            soft_soc_ceiling_percent=90.0,
            soft_soc_low_penalty_p_per_percent=100.0,
            soft_soc_high_penalty_p_per_percent=0.0,
            soft_soc_max_penalty_p_per_slot=1000.0,
        ).plan(slots, 45.0)

        assert with_band.final_soc == pytest.approx(40.0)
        assert with_band.final_soc > without_band.final_soc

    def test_forced_slots_are_exempt_from_the_soft_penalty(self):
        slots = [
            slot(index, forced="discharge_max", export_p=80.0)
            for index in range(4)
        ]
        p = planner(
            target_soc_percent=None,
            soft_soc_floor_percent=50.0,
            soft_soc_ceiling_percent=90.0,
            soft_soc_low_penalty_p_per_percent=1.0,
            soft_soc_high_penalty_p_per_percent=1.0,
            soft_soc_max_penalty_p_per_slot=10.0,
        )

        result = p.plan(slots, 60.0)

        assert result.final_soc < 50.0
        assert result.comfort_cost_p == 0.0


@pytest.mark.parametrize(
    "soc_step,state_count",
    [(0.1, 1001), (0.5, 201), (1.0, 101)],
)
def test_supported_soc_grid_resolutions(soc_step, state_count):
    p = planner(soc_step_percent=soc_step, target_soc_percent=None)
    slots = [
        slot(0, import_p=10.0, export_p=0.0, load_kw=0.0),
        slot(1, import_p=10.0, export_p=50.0, load_kw=0.0),
    ]

    policy = p.policy(slots, 50.0)
    result = p.plan(slots, 50.0)

    assert p._state_count + 1 == state_count
    assert len(policy.cells) == len(slots)
    assert all(len(row) == state_count for row in policy.cells)
    assert result.actions
    for action in result.actions:
        for soc in (action.soc_before, action.soc_after):
            index = soc / soc_step
            assert index == pytest.approx(round(index), abs=1e-6)
