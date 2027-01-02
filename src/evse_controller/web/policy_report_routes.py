"""DP policy map: what the planner would do at every slot and SoC.

The page replays a recorded shadow run from its stored inputs and shows the
optimal action for every SoC state.  The policy is independent of the run's
starting SoC, so one heatmap covers the whole day's decision surface.  The
run's own path is drawn over it, together with the estimated SoC samples.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Iterable, Optional

from flask import abort, render_template, request

from evse_controller.agile_tail_value import load_tail_value_model
from evse_controller.energy_sessions import floor_to_slot
from evse_controller.planner.dp import (
    DpPlanner,
    PlannerSlot,
    PolicyCell,
    PolicyResult,
)
from evse_controller.planner.history import PlannerHistory, planner_history
from evse_controller.tariffs.octopus.battery_efficiency import (
    BatteryEfficiencyModel,
    DASHBOARD_SOC_CAPACITY_KWH,
)
from evse_controller.utils.config import config


SLOTS_PER_DAY = 48
DEFAULT_STEP = 1.0
DEFAULT_VIEW = "mode"
VIEWS = ("mode", "advantage", "current")
VIEW_LABELS = {
    "mode": "Mode",
    "advantage": "Decision margin",
    "current": "Current",
}


def _number(value, default=None):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if result == result else default


def _fmt_pct(value) -> str:
    return "—" if value is None else f"{value:.1f}%"


def _fmt_time(value) -> str:
    try:
        return datetime.fromisoformat(str(value)).strftime("%H:%M")
    except (TypeError, ValueError):
        return "—"


def _fmt_current(value) -> str:
    return "—" if value is None else f"{value:.0f} A"


def _min_current_magnitude(*values) -> Optional[float]:
    candidates = [
        abs(float(value))
        for value in values
        if value is not None
    ]
    positive = [value for value in candidates if value > 0]
    return min(positive) if positive else None


def _fmt_action_current(
    kind, value, minimum=None, maximum=None, stop_soc=None
) -> str:
    if kind in (
        "general_charge",
        "general_discharge",
        "general_bidirectional",
    ):
        if minimum is not None and maximum is not None:
            if minimum != maximum:
                if kind == "general_bidirectional" and minimum < 0 < maximum:
                    return f"{minimum:.0f}/{maximum:+.0f} A"
                if minimum < 0 < maximum:
                    return f"{minimum:.0f} to {maximum:+.0f} A"
                return f"{minimum:.0f} to {maximum:.0f} A"
            return f"{minimum:.0f} A"
        if value is not None:
            return f"{abs(float(value)):.0f} A"
        return "—"
    if kind in (
        "follow_house_conservative",
        "follow_house_aggressive",
        "follow_house_floor_conservative",
        "follow_house_floor_aggressive",
        "follow_house_floor_balanced",
        "follow_solar",
    ):
        start = _min_current_magnitude(minimum, maximum, value)
        return "—" if start is None else f"≥{start:.0f} A"
    if minimum is not None and maximum is not None and minimum != maximum:
        if minimum < 0 < maximum:
            return f"{minimum:+.0f}…{maximum:+.0f} A"
        return f"{minimum:.0f}–{maximum:.0f} A"
    current = _fmt_current(value)
    if kind == "charge" and stop_soc is not None:
        return f"{current} → {float(stop_soc):.0f}%"
    return current


def _mode_label(kind: Optional[str]) -> str:
    return {
        "general_charge": "general harvest follow",
        "general_discharge": "general house follow",
        "general_bidirectional": "general bidirectional follow",
        "follow_house_conservative": "follow house (conservative)",
        "follow_house_aggressive": "follow house (aggressive)",
        "follow_house_floor_conservative": (
            "discharge follow (conservative)"
        ),
        "follow_house_floor_aggressive": "discharge follow",
        "follow_house_floor_balanced": (
            "discharge follow (balanced)"
        ),
        "follow_bidirectional_conservative": (
            "follow bidirectional (conservative)"
        ),
        "follow_bidirectional_aggressive": (
            "follow bidirectional (aggressive)"
        ),
        "follow_solar": "follow solar",
    }.get(kind or "", kind or "—")


def _fmt_pence(value) -> str:
    if value is None:
        return "—"
    sign = "−" if value < 0 else ""
    return f"{sign}{abs(value):,.1f}p"


def _fmt_price(
    value, *, known: bool = True, digits: int = 1, unit: str = "p"
) -> str:
    """A slot price, or ? when the source had no price for the slot."""
    if not known:
        return "?"
    return f"{float(value):.{digits}f}{unit}"


def _fmt_gate(value) -> str:
    """Format a follow arc's activation gate."""
    if value is None or value >= 1e8:
        return "—"
    if value <= 0:
        return "any import"
    return f"{value:.0f} W"


def _general_threshold_text(action) -> str:
    """Describe a general arc's floor and activation threshold for a tooltip.

    General arcs select a floor current and a load/surplus gate per state.
    The compact current column shows the resulting current range but hides
    those two control settings, so include them explicitly in the hover
    title, with separate thresholds for a bidirectional arc.
    """
    def field(name: str):
        if isinstance(action, Mapping):
            return action.get(name)
        return getattr(action, name, None)

    kind = str(field("kind") or "")

    def number(name: str):
        return _number(field(name))

    def floor_text(value) -> str:
        if value is None or value >= 1e8:
            return ""
        return f"floor {abs(float(value)):.0f} A"

    def gate_text(value, side: str) -> str:
        if value is None or value >= 1e8:
            return ""
        if side == "charge":
            target = (
                "any surplus"
                if value <= 0
                else f"surplus ≥{value:.0f} W"
            )
        else:
            target = (
                "any import"
                if value <= 0
                else f"house import ≥{value:.0f} W"
            )
        return f"activates at {target}"

    if kind == "general_discharge":
        gate = number("discharge_gate_w")
        if gate is None:
            gate = number("gate_w")
        parts = [
            floor_text(number("discharge_floor_current_a")),
            gate_text(gate, "discharge"),
        ]
        return " · ".join(part for part in parts if part)

    if kind == "general_charge":
        gate = number("charge_gate_w")
        if gate is None:
            gate = number("gate_w")
        parts = [
            floor_text(number("charge_floor_current_a")),
            gate_text(gate, "charge"),
        ]
        return " · ".join(part for part in parts if part)

    if kind == "general_bidirectional":
        segments = []
        charge_parts = [
            floor_text(number("charge_floor_current_a")),
            gate_text(number("charge_gate_w"), "charge"),
        ]
        charge_text = " · ".join(
            part for part in charge_parts if part
        )
        if charge_text:
            segments.append(f"charge {charge_text}")
        discharge_parts = [
            floor_text(number("discharge_floor_current_a")),
            gate_text(number("discharge_gate_w"), "discharge"),
        ]
        discharge_text = " · ".join(
            part for part in discharge_parts if part
        )
        if discharge_text:
            segments.append(f"discharge {discharge_text}")
        return " · ".join(segments)

    return ""


def _fmt_money_from_pence(value) -> str:
    if value is None:
        return "—"
    sign = "−" if value < 0 else ""
    return f"{sign}£{abs(value) / 100:,.2f}"


def _parse_date(value: Optional[str]) -> date:
    if not value:
        return datetime.now().date()
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        abort(404)


def _selected_step(value: Optional[str]) -> float:
    try:
        step = float(value)
    except (TypeError, ValueError):
        return DEFAULT_STEP
    return 0.5 if step == 0.5 else 1.0


def _selected_view(value: Optional[str]) -> str:
    return value if value in VIEWS else DEFAULT_VIEW


def _sorted_runs(runs: list[dict]) -> list[dict]:
    return sorted(
        [run for run in runs if run.get("inputs") and run.get("actions")],
        key=lambda run: (
            int(run.get("slot") or 0),
            str(run.get("ts") or ""),
        ),
    )


def _select_run(
    runs: list[dict],
    requested_ts: Optional[str],
    day: date,
) -> Optional[dict]:
    if not runs:
        return None
    if requested_ts:
        for run in runs:
            if str(run.get("ts")) == requested_ts:
                return run
    if day == datetime.now().date():
        return runs[-1]
    return runs[0]


@dataclass(frozen=True)
class RunContext:
    run: dict
    planner: DpPlanner
    policy: PolicyResult
    slots: tuple[PlannerSlot, ...]
    capacity_kwh: float
    step: float
    floor: float
    discharge_floor: float
    cap: float
    target: Optional[float]
    min_current_a: float
    max_charge_a: float
    max_discharge_a: float
    params_recorded: bool
    max_charge_below: Optional[float] = None
    deadline_index: Optional[int] = None
    policy_phases: tuple[
        tuple[int, DpPlanner, PolicyResult], ...
    ] = ()
    tail_model: Optional[dict] = None
    samples: tuple[dict, ...] = ()


def _build_context(run: dict) -> RunContext:
    params = run.get("planner") or {}
    capacity = _number(
        params.get("capacity_kwh"), DASHBOARD_SOC_CAPACITY_KWH
    )
    # Match the current shadow planner if an older run did not record its
    # step.  The page already warns that such a run is a recomputation.
    step = _number(params.get("soc_step_percent"), 0.1) or 0.1
    min_current = _number(
        params.get("min_current_a"),
        float(config.WALLBOX_MIN_DISCHARGE_CURRENT),
    )
    cap = _number(
        params.get("charge_cap_percent"),
        min(float(config.MAX_CHARGE_PERCENT), 97.0),
    )
    floor = _number(
        params.get("protection_floor_percent"),
        float(config.HARD_FLOOR_SOC),
    )
    discharge_floor = _number(
        params.get("discharge_floor_percent"),
        max(floor, float(config.BUFFER_FLOOR_SOC)),
    )
    readiness = run.get("readiness") or {}
    raw_target = params.get(
        "target_soc_percent", run.get("target_soc")
    )
    if raw_target is None:
        raw_target = readiness.get(
            "checkpoint_target", readiness.get("target_soc")
        )
    target = (
        None if raw_target is None else _number(raw_target)
    )
    degradation = _number(params.get("degradation_p_per_kwh"), 0.0)
    terminal_value = _number(
        params.get("terminal_energy_value_p_per_kwh"), 0.0
    )
    max_charge = _number(
        params.get("max_charge_current_a"),
        float(config.WALLBOX_MAX_CHARGE_CURRENT),
    )
    max_discharge = _number(
        params.get("max_discharge_current_a"),
        float(config.WALLBOX_MAX_DISCHARGE_CURRENT),
    )
    max_charge_below = _number(
        params.get("max_charge_below_percent")
    )
    soft_floor = _number(params.get("soft_soc_floor_percent"))
    soft_ceiling = _number(params.get("soft_soc_ceiling_percent"))
    soft_low = _number(
        params.get("soft_soc_low_penalty_p_per_percent"), 0.0
    ) or 0.0
    soft_high = _number(
        params.get("soft_soc_high_penalty_p_per_percent"), 0.0
    ) or 0.0
    soft_max = _number(
        params.get("soft_soc_max_penalty_p_per_slot"), 0.0
    ) or 0.0
    if target is not None:
        # The live plan disables the high-side comfort penalty while a
        # readiness target is active.
        soft_high = 0.0

    efficiency_payload = params.get("efficiency_model")
    if isinstance(efficiency_payload, dict):
        efficiency_model = BatteryEfficiencyModel.from_dict(
            efficiency_payload
        )
    else:
        efficiency_model = BatteryEfficiencyModel(
            capacity_kwh=capacity
        )

    slots = []
    for item in run.get("inputs") or []:
        try:
            start = datetime.fromisoformat(str(item["start"]))
            slot = int(item["slot"])
            import_p = float(item["import_p"])
            export_p = float(item["export_p"])
            import_price_known = bool(
                item.get("import_price_known", True)
            )
            export_price_known = bool(
                item.get("export_price_known", True)
            )
        except (KeyError, TypeError, ValueError):
            continue
        load_kw = _number(item.get("load_kw"), 0.0) or 0.0
        load_samples = tuple(
            (float(pair[0]), float(pair[1]))
            for pair in item.get("load_samples") or []
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        )
        if not load_samples:
            load_samples = ((load_kw, 1.0),)
        slots.append(
            PlannerSlot(
                start=start,
                slot=slot,
                import_p=import_p,
                export_p=export_p,
                import_price_known=import_price_known,
                export_price_known=export_price_known,
                load_kw=load_kw,
                max_charge_current_a=max_charge,
                max_discharge_current_a=max_discharge,
                forced=item.get("forced"),
                session=item.get("session"),
                exogenous_soc_delta_percent=_number(
                    item.get("exogenous_soc_delta_percent")
                ) or 0.0,
                load_samples=load_samples,
                load_source=item.get("load_source") or "",
                load_days=int(item.get("load_days", 0) or 0),
                load_hedge=tuple(
                    (float(entry[0]), float(entry[1]))
                    for entry in (item.get("load_hedge") or [])
                    if isinstance(entry, (list, tuple))
                    and len(entry) == 2
                ),
                follow_conservative_gate_w=_number(
                    item.get("follow_conservative_gate_w")
                ),
                follow_aggressive_gate_w=_number(
                    item.get("follow_aggressive_gate_w")
                ),
                follow_conservative_floor_percent=_number(
                    item.get("follow_conservative_floor_percent")
                ),
                follow_aggressive_floor_percent=_number(
                    item.get("follow_aggressive_floor_percent")
                ),
                follow_hybrid_floors=tuple(
                    (
                        float(entry[0]),
                        _number(entry[1]),
                        _number(entry[2]),
                    )
                    for entry in (item.get("follow_hybrid_floors") or [])
                    if entry
                ),
                follow_hybrid_balanced_floors=tuple(
                    (float(entry[0]), _number(entry[1]))
                    for entry in (
                        item.get("follow_hybrid_balanced_floors") or []
                    )
                    if entry
                ),
                horizon_index=int(
                    item.get("horizon_index", len(slots))
                ),
            )
        )
    if not slots:
        raise ValueError("The run has no usable input rows")

    tail_spec = params.get("tail_value_model")
    tail_model = None
    tail_curve = None
    if isinstance(tail_spec, dict):
        model_id = str(tail_spec.get("model_id") or "")
        loaded_model = (
            load_tail_value_model(config.AGILE_TAIL_VALUE_DIR, model_id)
            if model_id
            else None
        )
        tail_model = {
            "spec": dict(tail_spec),
            "model": loaded_model,
            "loaded": loaded_model is not None,
            "model_id": model_id,
            "error": None,
        }
        if loaded_model is not None:
            candidate = loaded_model.get("terminal_credit_p")
            try:
                model_step = float(
                    loaded_model.get("output_soc_step_percent")
                )
            except (TypeError, ValueError):
                model_step = -1.0
            expected_count = int(round(100.0 / step)) + 1
            if (
                isinstance(candidate, list)
                and len(candidate) == expected_count
                and abs(model_step - step) <= 1e-9
            ):
                tail_curve = candidate
            else:
                tail_model["error"] = (
                    "cached curve does not match this run's SoC grid"
                )
        else:
            tail_model["error"] = "cached tail model not found"

    def make_planner(
        *,
        target_soc_percent: Optional[float],
        max_charge_below_percent: Optional[float],
        phase_floor: float,
    ) -> DpPlanner:
        return DpPlanner(
            efficiency_model=efficiency_model,
            vehicle_model=params.get("vehicle_model"),
            capacity_kwh=capacity,
            soc_step_percent=step,
            min_current_a=min_current,
            charge_cap_percent=cap,
            protection_floor_percent=floor,
            discharge_floor_percent=phase_floor,
            target_soc_percent=target_soc_percent,
            max_charge_below_percent=max_charge_below_percent,
            degradation_p_per_kwh=degradation,
            terminal_energy_value_p_per_kwh=terminal_value,
            voltage_v=_number(params.get("voltage_v"), 240.0),
            hybrid_unconditional=bool(
                params.get("hybrid_unconditional", False)
            ),
            fixed_discharge_max_only=bool(
                params.get("fixed_discharge_max_only", False)
            ),
            house_follow_thresholds=bool(
                params.get("house_follow_thresholds", False)
            ),
            general_arcs=bool(params.get("general_arcs", False)),
            charge_to_integer_targets=bool(
                params.get("charge_to_integer_targets", True)
            ),
            terminal_credit_curve=tail_curve,
            soft_soc_floor_percent=soft_floor,
            soft_soc_ceiling_percent=soft_ceiling,
            soft_soc_low_penalty_p_per_percent=soft_low,
            soft_soc_high_penalty_p_per_percent=soft_high,
            soft_soc_max_penalty_p_per_slot=soft_max,
        )

    initial_soc = _number(
        run.get("estimate_soc"),
        _number(run.get("reported_soc"), 50.0),
    )
    initial_soc = initial_soc or 0.0

    # A readiness target splits the recorded horizon at the ready-by slot.
    # Before it the target is terminal; after it the target is a one-way
    # surety threshold and a discharge floor.  Reconstruct both phases so the
    # heatmap matches the recorded plan instead of treating the readiness
    # deadline as the end of the whole horizon.
    deadline = None
    ready_by = readiness.get("ready_by")
    if ready_by:
        try:
            deadline = floor_to_slot(datetime.fromisoformat(str(ready_by)))
        except (TypeError, ValueError):
            deadline = None
    guard_split = None
    guard_floor = discharge_floor
    if (
        deadline is not None
        and target is not None
        and readiness.get("checkpoint_target") is None
    ):
        guard_text = readiness.get("guard_start")
        guard_start = None
        if guard_text:
            try:
                guard_start = datetime.fromisoformat(str(guard_text))
            except (TypeError, ValueError):
                guard_start = None
        if guard_start is None:
            guard_start = deadline
        guard_floor = _number(
            readiness.get("floor"),
            max(discharge_floor, target + 0.5),
        )
        guard_floor = max(discharge_floor, guard_floor or 0.0)
        guard_split = len(slots)
        for index, slot in enumerate(slots):
            if slot.start >= guard_start:
                guard_split = index
                break

    if deadline is None or target is None or readiness.get(
        "checkpoint_target"
    ) is not None:
        planner = make_planner(
            target_soc_percent=(
                None if max_charge_below is not None else target
            ),
            max_charge_below_percent=max_charge_below,
            phase_floor=discharge_floor,
        )
        policy = planner.policy(slots, initial_soc)
        phases = ((0, planner, policy),)
        deadline_index = 0 if max_charge_below is not None else None
        effective_max_charge_below = max_charge_below
    else:
        deadline_split = len(slots)
        for index, slot in enumerate(slots):
            if slot.start >= deadline:
                deadline_split = index
                break
        if guard_split is None:
            guard_split = deadline_split
        guard_split = max(0, min(deadline_split, guard_split))

        phases_list = []
        current_soc = initial_soc
        if guard_split > 0:
            planner_one = make_planner(
                target_soc_percent=target,
                max_charge_below_percent=None,
                phase_floor=discharge_floor,
            )
            policy_one = planner_one.policy(
                slots[:guard_split], current_soc
            )
            phases_list.append((0, planner_one, policy_one))
            current_soc = policy_one.final_soc
        if deadline_split > guard_split:
            planner_guard = make_planner(
                target_soc_percent=target,
                max_charge_below_percent=None,
                phase_floor=guard_floor,
            )
            policy_guard = planner_guard.policy(
                slots[guard_split:deadline_split], current_soc
            )
            phases_list.append(
                (guard_split, planner_guard, policy_guard)
            )
            current_soc = policy_guard.final_soc
        if deadline_split < len(slots):
            planner_two = make_planner(
                target_soc_percent=None,
                max_charge_below_percent=target,
                phase_floor=guard_floor,
            )
            policy_two = planner_two.policy(
                slots[deadline_split:], current_soc
            )
            phases_list.append(
                (deadline_split, planner_two, policy_two)
            )

        phases = tuple(phases_list)
        planner = phases[0][1]
        if len(phases) == 1:
            policy = phases[0][2]
        else:
            policy = _combine_policies(phases, initial_soc, readiness)
        if deadline_split < len(slots):
            deadline_index = deadline_split
            effective_max_charge_below = target
        else:
            deadline_index = None
            effective_max_charge_below = None

    return RunContext(
        run=run,
        planner=planner,
        policy=policy,
        slots=tuple(slots),
        capacity_kwh=capacity,
        step=step,
        floor=floor,
        discharge_floor=discharge_floor,
        cap=cap,
        target=target,
        min_current_a=min_current,
        max_charge_a=max_charge,
        max_discharge_a=max_discharge,
        params_recorded=bool(params.get("efficiency_model")),
        max_charge_below=effective_max_charge_below,
        deadline_index=deadline_index,
        policy_phases=phases,
        samples=(),
        tail_model=tail_model,
    )


def _combine_policies(
    phases: tuple[tuple[int, DpPlanner, PolicyResult], ...],
    initial_soc: float,
    readiness: dict,
) -> PolicyResult:
    """Stitch phase policies into one surface for the page.

    Each phase is solved over its own slice of the horizon.  The first phase's
    full value layers are kept; each later phase contributes layers ``1:``
    because its layer 0 is the boundary already represented by the previous
    phase's terminal layer.
    """
    if len(phases) == 1:
        return phases[0][2]
    slots = tuple(
        slot
        for _start, _planner, policy in phases
        for slot in policy.slots
    )
    cells = []
    for start, _planner, policy in phases:
        for row_index, row in enumerate(policy.cells):
            cells.append(
                tuple(
                    replace(cell, slot=start + row_index)
                    for cell in row
                )
            )
    energy_values = tuple(phases[0][2].energy_values)
    policy_values = tuple(phases[0][2].policy_values)
    reachable_values = tuple(phases[0][2].reachable_values)
    actions = []
    for _start, _planner, policy in phases[1:]:
        energy_values += tuple(policy.energy_values[1:])
        policy_values += tuple(policy.policy_values[1:])
        reachable_values += tuple(policy.reachable_values[1:])
    for _start, _planner, policy in phases:
        actions.extend(policy.actions)
    last = phases[-1][2]
    relaxed = readiness.get("relaxed")
    if relaxed is None:
        relaxed = any(policy.relaxed for _s, _p, policy in phases)
    return PolicyResult(
        slots=slots,
        cells=tuple(cells),
        energy_values=energy_values,
        policy_values=policy_values,
        reachable_values=reachable_values,
        terminal_state=last.terminal_state,
        relaxed=bool(relaxed),
        initial_soc_percent=float(initial_soc),
        actions=tuple(actions),
        final_soc=last.final_soc,
        total_cost_p=sum(
            policy.total_cost_p for _s, _p, policy in phases
        ),
        comfort_cost_p=sum(
            policy.comfort_cost_p for _s, _p, policy in phases
        ),
    )


def _options_for_cell(
    ctx: RunContext, slot_index: int, state_index: int
):
    """Options from the phase planner that owns this heatmap column."""
    for start, planner, policy in reversed(ctx.policy_phases):
        if slot_index >= start:
            return planner.options(
                policy, slot_index - start, state_index
            )
    return ctx.planner.options(ctx.policy, slot_index, state_index)


def _state_values(
    ctx: RunContext, display_step: float
) -> list[tuple[int, float]]:
    """State indices and SoC labels for the requested display resolution."""
    start = max(0.0, ctx.floor)
    end = min(100.0, ctx.cap)
    count = int(round((end - start) / display_step)) + 1
    values = []
    seen = set()
    for index in range(count):
        soc = min(end, start + index * display_step)
        state = ctx.planner._clamp_state(
            int(round(soc / ctx.step))
        )
        if state in seen:
            continue
        seen.add(state)
        values.append((state, state * ctx.step))
    return values


def _slot_index_for_absolute(ctx: RunContext, absolute_slot: int) -> int:
    for index, slot in enumerate(ctx.slots):
        if slot.slot == absolute_slot:
            return index
    return 0


def _slot_index_for_action(ctx: RunContext, action) -> int:
    for index, slot in enumerate(ctx.slots):
        if slot.start == action.start:
            return index
    if action.horizon_index >= 0:
        return min(action.horizon_index, len(ctx.slots) - 1)
    return _slot_index_for_absolute(ctx, action.slot)


def _run_action_slot_index(ctx: RunContext, action: dict) -> int:
    """Map a recorded run action to its heatmap column."""
    start = action.get("start")
    if start:
        try:
            start_dt = datetime.fromisoformat(str(start))
        except (TypeError, ValueError):
            start_dt = None
        if start_dt is not None:
            for index, slot in enumerate(ctx.slots):
                if slot.start == start_dt:
                    return index
    try:
        absolute = int(action.get("slot"))
    except (TypeError, ValueError):
        absolute = 0
    return _slot_index_for_absolute(ctx, absolute)


def _path_rows(ctx: RunContext) -> list[dict]:
    """One row per slot in the recorded plan, with decision and value."""
    rows: list[dict] = []
    recorded = ctx.run.get("actions") or []
    if recorded:
        for action in recorded:
            index = _run_action_slot_index(ctx, action)
            if index >= len(ctx.slots):
                continue
            slot = ctx.slots[index]
            soc_after = _number(
                action.get("soc_after"),
                _number(action.get("soc_before"), 0.0),
            )
            cost = _number(action.get("cost_p"), 0.0)
            state = ctx.planner._clamp_state(
                int(round(soc_after / ctx.step))
            )
            rows.append(
                {
                    "start": slot.start,
                    "slot": slot.slot,
                    "soc_before": _number(action.get("soc_before"), 0.0),
                    "soc_after": soc_after,
                    "kind": action.get("kind") or "idle",
                    "current_a": _number(action.get("current_a"), 0.0),
                    "current_min_a": _number(
                        action.get("current_min_a")
                    ),
                    "current_max_a": _number(
                        action.get("current_max_a")
                    ),
                    "stop_soc_percent": _number(
                        action.get("stop_soc_percent")
                    ),
                    "threshold_text": _general_threshold_text(action),
                    "import_p": slot.import_p,
                    "export_p": slot.export_p,
                    "import_price_known": slot.import_price_known,
                    "export_price_known": slot.export_price_known,
                    "load_kw": slot.load_kw,
                    "cost_p": cost,
                    "value_p": -cost,
                    "comfort_p": ctx.planner._soft_soc_penalty(
                        state, slot
                    ),
                    "session": slot.session,
                    "forced": slot.forced,
                }
            )
        return rows

    for action in ctx.policy.actions:
        index = _slot_index_for_action(ctx, action)
        if index >= len(ctx.slots):
            continue
        slot = ctx.slots[index]
        rows.append(
            {
                "start": action.start,
                "slot": action.slot,
                "soc_before": action.soc_before,
                "soc_after": action.soc_after,
                "kind": action.kind,
                "current_a": action.current_a,
                "current_min_a": action.current_min_a,
                "current_max_a": action.current_max_a,
                "stop_soc_percent": getattr(
                    action, "stop_soc_percent", None
                ),
                "threshold_text": _general_threshold_text(action),
                "import_p": slot.import_p,
                "export_p": slot.export_p,
                "import_price_known": slot.import_price_known,
                "export_price_known": slot.export_price_known,
                "load_kw": slot.load_kw,
                "cost_p": action.cost_p,
                "value_p": -action.cost_p,
                "comfort_p": ctx.planner._soft_soc_penalty(
                    int(round(action.soc_after / ctx.step)), slot
                ),
                "session": slot.session,
                "forced": slot.forced,
            }
        )
    return rows


def _selected_slot(ctx: RunContext, requested: Optional[str]) -> int:
    try:
        absolute = int(requested)
    except (TypeError, ValueError):
        absolute = None
    if absolute is not None:
        return _slot_index_for_absolute(ctx, absolute)
    if ctx.slots and ctx.slots[0].slot <= datetime.now().hour * 2 + (
        1 if datetime.now().minute >= 30 else 0
    ) <= ctx.slots[-1].slot:
        return _slot_index_for_absolute(
            ctx,
            datetime.now().hour * 2
            + (1 if datetime.now().minute >= 30 else 0),
        )
    return 0


_BIDIR_FILLS = {
    "follow_bidirectional_conservative": (
        "url(#policy-bidir-conservative)"
    ),
    "follow_bidirectional_aggressive": "url(#policy-bidir-aggressive)",
    "general_bidirectional": "url(#policy-bidir-conservative)",
}


def _is_discharge_follow(kind: str) -> bool:
    return (kind or "").startswith("follow_house_floor")


def _mode_color(
    kind: str,
    current: float,
    max_current: float,
    *,
    charge_fraction: Optional[float] = None,
    floor_current_a: Optional[float] = None,
) -> str:
    kind = kind or ""
    if kind in _BIDIR_FILLS:
        return _BIDIR_FILLS[kind]
    strength = 0.35
    if max_current > 0:
        strength = max(0.35, min(1.0, abs(current) / max_current))
    if _is_discharge_follow(kind):
        # The discharge-follow arc commands at least the floor current, so
        # its shade reflects the floor as a proportion of full current.
        basis = floor_current_a if floor_current_a is not None else current
        strength = max(
            0.12,
            min(1.0, abs(float(basis)) / max(max_current, 1.0)),
        )
    elif kind == "charge" and charge_fraction is not None:
        # Pure charging now uses full current and an optional integer stop
        # target, so shade by the amount of energy added instead of current.
        strength = max(0.15, min(1.0, float(charge_fraction)))
    if kind == "charge":
        low = (207, 227, 247)
        high = (11, 92, 173)
    elif kind == "discharge":
        low = (251, 224, 208)
        high = (216, 67, 21)
    elif _is_discharge_follow(kind):
        low = (254, 224, 220)
        high = (183, 28, 28)
    elif kind in (
        "follow_house_conservative",
        "general_discharge",
    ):
        low = (232, 245, 233)
        high = (76, 175, 80)
    elif kind == "follow_house_aggressive":
        low = (200, 230, 201)
        high = (27, 94, 32)
    elif kind in ("follow_solar", "general_charge"):
        low = (255, 253, 231)
        high = (251, 192, 45)
    else:
        return "#e6e9ed"
    rgb = tuple(
        int(round(low[i] + (high[i] - low[i]) * strength))
        for i in range(3)
    )
    return "#%02x%02x%02x" % rgb


def _advantage_color(advantage: Optional[float], reachable: bool) -> str:
    if not reachable:
        return "#f4d6d6"
    if advantage is None:
        return "#eef1f4"
    strength = max(0.0, min(1.0, advantage / 20.0))
    low = (245, 248, 251)
    high = (13, 71, 131)
    rgb = tuple(
        int(round(low[i] + (high[i] - low[i]) * strength))
        for i in range(3)
    )
    return "#%02x%02x%02x" % rgb


def _current_color(
    kind: str,
    current: float,
    max_current: float,
    *,
    charge_fraction: Optional[float] = None,
    floor_current_a: Optional[float] = None,
) -> str:
    kind = kind or ""
    if kind == "idle":
        return "#e6e9ed"
    if kind in _BIDIR_FILLS:
        return _BIDIR_FILLS[kind]
    strength = max(0.0, min(1.0, abs(current) / max(max_current, 1.0)))
    if _is_discharge_follow(kind):
        basis = floor_current_a if floor_current_a is not None else current
        strength = max(
            0.12,
            min(1.0, abs(float(basis)) / max(max_current, 1.0)),
        )
    elif kind == "charge" and charge_fraction is not None:
        strength = max(0.15, min(1.0, float(charge_fraction)))
    if kind == "charge":
        low, high = (213, 231, 248), (8, 69, 130)
    elif _is_discharge_follow(kind):
        low, high = (254, 224, 220), (183, 28, 28)
    elif kind in (
        "follow_house_conservative",
        "general_discharge",
    ):
        low, high = (232, 245, 233), (76, 175, 80)
    elif kind == "follow_house_aggressive":
        low, high = (200, 230, 201), (27, 94, 32)
    elif kind in ("follow_solar", "general_charge"):
        low, high = (255, 253, 231), (251, 192, 45)
    else:
        low, high = (253, 232, 220), (178, 48, 12)
    rgb = tuple(
        int(round(low[i] + (high[i] - low[i]) * strength))
        for i in range(3)
    )
    return "#%02x%02x%02x" % rgb


def _heatmap(ctx: RunContext, states, view: str) -> str:
    cell_w = 17
    cell_h = 12
    left = 64
    right = 46
    price_h = 34
    session_h = 8
    top = 24 + price_h + session_h + 6
    bottom = 28
    n_cols = len(ctx.slots)
    width = left + n_cols * cell_w + right
    height = top + len(states) * cell_h + bottom
    max_import = max((slot.import_p for slot in ctx.slots), default=1.0)
    max_export = max((slot.export_p for slot in ctx.slots), default=1.0)
    max_import = max(max_import, 1.0)
    max_export = max(max_export, 1.0)
    # Higher SoC is at the top of the chart, matching the axis labels and
    # the SoC lines.  ``states`` is kept ascending for the data tables.
    state_rows = {
        state: len(states) - 1 - index
        for index, (state, _) in enumerate(states)
    }

    svg = [
        f'<svg class="policy-map" viewBox="0 0 {width} {height}" '
        'role="img" aria-label="DP action by slot and state of charge">',
        '<defs>'
        '<linearGradient id="policy-bidir-conservative" '
        'x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#fdd835"/>'
        '<stop offset="100%" stop-color="#81c784"/>'
        '</linearGradient>'
        '<linearGradient id="policy-bidir-aggressive" '
        'x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#f9a825"/>'
        '<stop offset="100%" stop-color="#2e7d32"/>'
        '</linearGradient>'
        '</defs>',
    ]

    # Price strip: import bars and export dots.  Units are shown in the
    # caption, not repeated on every column.
    price_base = 24 + price_h
    svg.append(
        f'<text x="{left - 6}" y="{price_base - price_h + 10}" '
        f'text-anchor="end" class="axis-unit">p/kWh</text>'
    )
    for index, slot in enumerate(ctx.slots):
        x = left + index * cell_w
        import_height = (
            max(0.0, slot.import_p) / max_import
        ) * (price_h - 4)
        parts = [
            f'<g><title>{slot.start.strftime("%H:%M")} · import '
            f'{_fmt_price(slot.import_p, known=slot.import_price_known)} '
            f'· export '
            f'{_fmt_price(slot.export_p, known=slot.export_price_known)}'
            '</title>',
            f'<rect x="{x + 1:.1f}" y="{price_base - import_height:.1f}" '
            f'width="{cell_w - 2}" height="{import_height:.1f}" '
            'class="price-import"/>',
        ]
        if slot.export_p > 0:
            export_y = price_base - (
                slot.export_p / max_export
            ) * (price_h - 4)
            parts.append(
                f'<circle cx="{x + cell_w / 2:.1f}" '
                f'cy="{export_y:.1f}" r="1.6" class="price-export"/>'
            )
        parts.append("</g>")
        svg.append("".join(parts))

    # Session strip.
    session_y = 24 + price_h + 1
    for index, slot in enumerate(ctx.slots):
        if not slot.forced and not slot.session:
            continue
        css = "session-forced" if slot.forced else "session-kind"
        svg.append(
            f'<rect x="{left + index * cell_w}" y="{session_y}" '
            f'width="{cell_w}" height="{session_h}" class="{css}">'
            f'<title>{slot.start.strftime("%H:%M")} · '
            f'{slot.session or slot.forced}</title></rect>'
        )

    # SoC labels: every 10% at the 1% view, every 5% at 0.5%.
    display_step = (
        round(states[1][1] - states[0][1], 6)
        if len(states) > 1
        else 1.0
    )
    label_step = 5.0 if display_step <= 0.5 + 1e-9 else 10.0
    label_value = (
        math.floor(states[-1][1] / label_step) * label_step
    )
    grid_rows: list[tuple[int, float]] = []
    while label_value >= states[0][1] - 1e-9:
        state = ctx.planner._clamp_state(
            int(round(label_value / ctx.step))
        )
        row_index = state_rows.get(state)
        if row_index is not None:
            y = top + (row_index + 0.5) * cell_h
            grid_rows.append((row_index, label_value))
            svg.append(
                f'<text x="{left - 6}" y="{y + 3:.1f}" '
                f'text-anchor="end" class="axis">{label_value:.0f}%</text>'
            )
            svg.append(
                f'<text x="{width - right + 6}" y="{y + 3:.1f}" '
                f'class="axis axis-right">{label_value:.0f}%</text>'
            )
        label_value -= label_step

    # Heat cells.
    for state, soc in states:
        row_index = state_rows[state]
        for column, slot in enumerate(ctx.slots):
            if column >= len(ctx.policy.cells):
                continue
            cell = ctx.policy.cells[column][state]
            action = cell.action
            if action is None:
                fill = "#f1f3f5"
                title = f"{slot.start.strftime('%H:%M')} · {soc:.1f}% · no action"
            else:
                charge_fraction = None
                if action.kind == "charge":
                    stored_fraction = _number(
                        getattr(action, "charge_fraction", None)
                    )
                    if stored_fraction is not None:
                        charge_fraction = max(
                            0.0, min(1.0, stored_fraction)
                        )
                    else:
                        max_gain = ctx.planner.max_charge_gain_percent(slot)
                        if max_gain > 0:
                            added = max(
                                0.0, action.soc_after - cell.soc_percent
                            )
                            charge_fraction = max(
                                0.0, min(1.0, added / max_gain)
                            )
                floor_current = getattr(
                    action, "floor_current_a", None
                )
                if floor_current is None and _is_discharge_follow(
                    action.kind
                ):
                    floor_current = action.current_min_a
                stop_soc = getattr(action, "stop_soc_percent", None)
                if view == "advantage":
                    fill = _advantage_color(
                        cell.advantage_p, cell.target_reachable
                    )
                elif view == "current":
                    fill = _current_color(
                        action.kind,
                        action.current_a,
                        ctx.max_charge_a
                        if action.kind in ("charge", "follow_solar")
                        else ctx.max_discharge_a,
                        charge_fraction=charge_fraction,
                        floor_current_a=floor_current,
                    )
                else:
                    fill = _mode_color(
                        action.kind,
                        action.current_a,
                        ctx.max_charge_a
                        if action.kind in ("charge", "follow_solar")
                        else ctx.max_discharge_a,
                        charge_fraction=charge_fraction,
                        floor_current_a=floor_current,
                    )
                if slot.forced:
                    fill = {
                        "charge_max": "#7b1fa2",
                        "discharge_max": "#00796b",
                        "idle": "#b0bec5",
                    }.get(slot.forced, fill)
                margin = (
                    f" · margin {cell.advantage_p:.1f}p"
                    if cell.advantage_p is not None
                    else ""
                )
                target = (
                    "" if cell.target_reachable else " · target unreachable"
                )
                stop_text = ""
                if stop_soc is not None:
                    added = max(
                        0.0, action.soc_after - cell.soc_percent
                    )
                    minutes = (
                        f" ({charge_fraction * 30:.0f} min)"
                        if charge_fraction is not None
                        else ""
                    )
                    stop_text = f" · +{added:.1f}%{minutes}"
                threshold_text = _general_threshold_text(action)
                threshold_suffix = (
                    f" · {threshold_text}" if threshold_text else ""
                )
                title = (
                    f"{slot.start.strftime('%H:%M')} · {soc:.1f}% · "
                    f"{_mode_label(action.kind)} "
                    f"{_fmt_action_current(action.kind, action.current_a, action.current_min_a, action.current_max_a, stop_soc)}"
                    f"{threshold_suffix}{stop_text} · "
                    f"immediate {action.immediate_cost_p:.1f}p · "
                    f"future {action.future_cost_p:.1f}p · "
                    f"total {action.total_cost_p:.1f}p · "
                    f"comfort {action.comfort_cost_p:.1f}p{margin}{target}"
                )
            x = left + column * cell_w
            y = top + row_index * cell_h
            near_tie = (
                view != "advantage"
                and action is not None
                and cell.advantage_p is not None
                and cell.advantage_p < 1.0
                and cell.target_reachable
            )
            if near_tie:
                title += " · near-tie"
            svg.append(
                f'<rect x="{x}" y="{y}" width="{cell_w}" '
                f'height="{cell_h}" fill="{fill}" class="policy-cell">'
                f'<title>{title}</title></rect>'
            )

    # Faint horizontal guides at the labelled SoC values, so the axis remains
    # readable after scrolling away from the left-hand labels.
    for row_index, _value in grid_rows:
        y = top + row_index * cell_h
        svg.append(
            f'<line x1="{left}" y1="{y}" x2="{width - right}" '
            f'y2="{y}" class="soc-grid-line"/>'
        )

    # Session/price strip labels.
    svg.append(
        f'<text x="{left - 6}" y="{session_y + 7}" text-anchor="end" '
        'class="axis-unit">session</text>'
    )

    # Planned and actual SoC paths.
    # Step line: each action holds the SoC at the start of its slot and
    # changes at the slot boundary, so the end-of-slot point sits on the
    # right edge of the column rather than half a cell early.
    planned_points = []
    recorded_actions = ctx.run.get("actions") or []
    if recorded_actions:
        for action in recorded_actions:
            column = _run_action_slot_index(ctx, action)
            if column >= n_cols:
                continue
            x_start = left + column * cell_w
            x_end = left + (column + 1) * cell_w
            soc_before = _number(action.get("soc_before"), 0.0)
            soc_after = _number(action.get("soc_after"), soc_before)
            if not planned_points:
                planned_points.append((x_start, soc_before))
            planned_points.append((x_end, soc_before))
            planned_points.append((x_end, soc_after))
    else:
        for action in ctx.policy.actions:
            column = _slot_index_for_action(ctx, action)
            if column >= n_cols:
                continue
            x_start = left + column * cell_w
            x_end = left + (column + 1) * cell_w
            if not planned_points:
                planned_points.append((x_start, action.soc_before))
            planned_points.append((x_end, action.soc_before))
            planned_points.append((x_end, action.soc_after))
    if planned_points:
        path = " ".join(
            f"{x:.1f},{_soc_y(ctx, states, soc, top, cell_h):.1f}"
            for x, soc in planned_points
        )
        svg.append(
            f'<polyline points="{path}" class="planned-soc-line"/>'
        )

    # Estimated SoC samples.
    samples = _sample_lookup(_samples_for_context(ctx))
    sample_points = []
    for index, slot in enumerate(ctx.slots):
        value = samples.get((slot.start.date(), slot.slot))
        if value is None:
            continue
        # A sample is recorded at the start of its slot.
        x = left + index * cell_w
        sample_points.append(
            f"{x:.1f},{_soc_y(ctx, states, value, top, cell_h):.1f}"
        )
    if sample_points:
        svg.append(
            f'<polyline points="{" ".join(sample_points)}" '
            'class="estimated-soc-line"/>'
        )

    # Time labels, with a day boundary when the horizon crosses midnight.
    for index, slot in enumerate(ctx.slots):
        if slot.slot == 0 and index > 0:
            x = left + index * cell_w
            svg.append(
                f'<line x1="{x}" y1="{top}" x2="{x}" '
                f'y2="{top + len(states) * cell_h}" class="day-line"/>'
            )
        if slot.slot % 4 == 0 or index == n_cols - 1:
            x = left + index * cell_w + cell_w / 2
            label = slot.start.strftime("%H:%M")
            if slot.slot == 0:
                label = slot.start.strftime("%d %b %H:%M")
            svg.append(
                f'<text x="{x:.1f}" y="{height - 10}" '
                f'text-anchor="middle" class="axis">{label}</text>'
            )

    # Target and protection lines.
    guide_lines = [
        (ctx.floor, "floor-line", "floor"),
        (ctx.cap, "cap-line", "cap"),
    ]
    if abs(ctx.discharge_floor - ctx.floor) > 1e-9:
        guide_lines.append(
            (ctx.discharge_floor, "export-floor-line", "export floor")
        )
    if ctx.target is not None:
        guide_lines.append((ctx.target, "target-line", "target"))
    for value, css, label in guide_lines:
        if not (states[0][1] <= value <= states[-1][1]):
            continue
        state = ctx.planner._clamp_state(int(round(value / ctx.step)))
        if state not in state_rows:
            continue
        y = top + state_rows[state] * cell_h
        svg.append(
            f'<line x1="{left}" y1="{y}" x2="{width - right}" '
            f'y2="{y}" class="{css}"/>'
        )
        svg.append(
            f'<text x="{left + 4}" y="{y - 2}" class="axis-unit">'
            f"{label} {value:.0f}%</text>"
        )

    svg.append("</svg>")
    return "".join(svg)


def _soc_y(ctx, states, soc, top, cell_h) -> float:
    values = [value for _, value in states]
    if len(values) == 1:
        return top + cell_h / 2
    low, high = values[0], values[-1]
    if high <= low:
        return top + cell_h / 2
    ratio = (soc - low) / (high - low)
    ratio = max(0.0, min(1.0, ratio))
    return top + (len(values) - 1 - ratio * (len(values) - 1)) * cell_h + cell_h / 2


def _sample_lookup(samples: Iterable[dict]) -> dict:
    """Map SoC samples by ``(day, absolute slot)``.

    A policy run can cross midnight, so the absolute slot index alone is not
    unique.  Keying by the sample timestamp's date stops a today-only session
    from drawing its charge on tomorrow's slots.
    """
    lookup = {}
    for sample in samples:
        slot = sample.get("slot")
        estimate = _number(sample.get("estimate"))
        if not isinstance(slot, int) or estimate is None:
            continue
        try:
            sample_day = datetime.fromisoformat(
                str(sample.get("ts"))
            ).date()
        except (TypeError, ValueError):
            continue
        lookup[(sample_day, slot)] = estimate
    return lookup


def _samples_for_context(ctx: RunContext) -> tuple[dict, ...]:
    return ctx.samples


def _bands(ctx: RunContext, slot_index: int, states) -> list[dict]:
    bands = []
    current_key = None
    start_state = None
    start_soc = None
    last_soc = None
    for state, soc in states:
        cell = ctx.policy.cells[slot_index][state]
        action = cell.action
        key = (
            action.kind if action else "none",
            round(action.current_a, 2) if action else None,
            (
                None
                if action is None or action.stop_soc_percent is None
                else round(action.stop_soc_percent, 2)
            ),
            cell.target_reachable,
        )
        if key != current_key:
            if current_key is not None:
                bands.append(
                    _band(
                        ctx, slot_index, start_state, start_soc,
                        last_soc, states
                    )
                )
            current_key = key
            start_state = state
            start_soc = soc
        last_soc = soc
    if current_key is not None:
        bands.append(
            _band(
                ctx, slot_index, start_state, start_soc, last_soc, states
            )
        )
    return bands


def _band(ctx, slot_index, state, start_soc, end_soc, states):
    cell = ctx.policy.cells[slot_index][state]
    return {
        "soc_from": start_soc,
        "soc_to": end_soc,
        "cell": cell,
        "action": cell.action,
    }


def _selected_state(ctx: RunContext, states, requested_soc) -> int:
    soc = _number(requested_soc)
    if soc is None:
        soc = _number(ctx.run.get("estimate_soc"))
    if soc is None:
        soc = ctx.target if ctx.target is not None else 50.0
    state = ctx.planner._clamp_state(int(round(soc / ctx.step)))
    available = [item for item, _ in states]
    if state in available:
        return state
    return min(available, key=lambda item: abs(item - state))


def _hedge_note(slot) -> str:
    """Explain the synthetic direction samples in a slot, if any."""
    if slot is None or not slot.load_hedge:
        return ""
    labels = [
        "surplus" if load_kw < 0 else "import"
        for load_kw, _ in slot.load_hedge
    ]
    weights = {round(weight, 6) for _, weight in slot.load_hedge}
    weight = max(weights)
    each = " each" if len(labels) > 1 else ""
    return (
        "The forecast for this slot has no "
        + " or ".join(labels)
        + f" sample. A small hedge sample ({weight:.1%}{each}) is "
        "included so a bidirectional arc remains available without "
        "assuming the event is certain."
    )


def _follow_notes(slot, options) -> list[str]:
    """Explain follow arcs that are absent from this slot's option list."""
    if slot is None:
        return []
    kinds = {option.kind for option in options}
    bidirectional_kinds = {
        "follow_bidirectional_conservative",
        "follow_bidirectional_aggressive",
    }
    offered_bidirectional = kinds & bidirectional_kinds
    samples = slot.load_samples or ((slot.load_kw, 1.0),)
    surplus_w = max(
        0.0,
        max((-float(load_kw) * 1000.0 for load_kw, _ in samples), default=0.0),
    )
    minimum_w = float(config.WALLBOX_MIN_DISCHARGE_CURRENT) * 240.0
    max_import_w = max(
        (max(0.0, float(load_kw)) * 1000.0 for load_kw, _ in samples),
        default=0.0,
    )
    notes = []

    if "follow_solar" not in kinds:
        if offered_bidirectional:
            notes.append(
                "Solar follow is folded into the bidirectional follow arc "
                "at this SoC."
            )
        elif surplus_w <= 0:
            notes.append(
                "Solar follow is absent because the grid-load forecast has "
                "no surplus in this slot."
            )
        elif surplus_w < minimum_w:
            notes.append(
                f"Solar follow is absent because the forecast surplus "
                f"({surplus_w:.0f} W) is below the 3 A / {minimum_w:.0f} W "
                "minimum."
            )

    for kind, suppressing_kind, label, gate in (
        (
            "follow_house_conservative",
            "follow_bidirectional_conservative",
            "Conservative house follow",
            slot.follow_conservative_gate_w,
        ),
        (
            "follow_house_aggressive",
            "follow_bidirectional_aggressive",
            "Aggressive house follow",
            slot.follow_aggressive_gate_w,
        ),
    ):
        if kind in kinds:
            continue
        if suppressing_kind in kinds:
            notes.append(
                f"{label} is folded into the bidirectional follow arc "
                "at this SoC."
            )
            continue
        if gate is None:
            notes.append(
                f"{label} is absent because its economic gate is never "
                "reached at this slot's prices."
            )
        elif max_import_w < float(gate):
            notes.append(
                f"{label} is absent because the forecast house import "
                f"({max_import_w:.0f} W) never reaches its "
                f"{float(gate):.0f} W gate."
            )

    if not offered_bidirectional:
        missing = []
        if (
            surplus_w < minimum_w
            or slot.max_charge_current_a < float(
                config.WALLBOX_MIN_DISCHARGE_CURRENT
            )
        ):
            missing.append("a usable solar surplus")
        has_house = any(
            gate is not None
            and max_import_w >= float(gate)
            and slot.max_discharge_current_a
            >= float(config.WALLBOX_MIN_DISCHARGE_CURRENT)
            for gate in (
                slot.follow_conservative_gate_w,
                slot.follow_aggressive_gate_w,
            )
        )
        if not has_house:
            missing.append("a reachable house-follow gate")
        if missing:
            notes.append(
                "Bidirectional follow is absent because the slot lacks "
                + " and ".join(missing)
                + "."
            )
    return notes


def _why_text(ctx, slot_index, cell, options) -> str:
    if cell.action is None or not options:
        return "No feasible action at this state."
    slot = ctx.slots[slot_index]
    best = cell.action
    if not cell.target_reachable:
        comparison = "selected for surety by charging at the maximum current"
    else:
        others = [option for option in options if option.kind != best.kind]
        if others:
            next_best = min(others, key=lambda option: option.policy_cost_p)
            margin = next_best.policy_cost_p - best.policy_cost_p
            comparison = (
                f"{margin:.1f}p better than the best {next_best.kind} option"
            )
        else:
            comparison = "the only feasible mode"
    if (
        ctx.max_charge_below is not None
        and (
            ctx.deadline_index is None
            or slot_index >= ctx.deadline_index
        )
    ):
        if cell.soc_percent < ctx.max_charge_below - 1e-9:
            target = (
                "The readiness deadline has passed; below the target the "
                "planner charges at maximum."
            )
        elif cell.soc_percent <= ctx.max_charge_below + 1e-9:
            target = (
                "The readiness target has been reached; discharge is held "
                "at the target to avoid cycling."
            )
        else:
            target = (
                "Above the readiness target normal operation applies; "
                "discharge stops at the target."
            )
    elif ctx.target is None:
        target = (
            "There is no fixed end-of-day target; the planner optimises the "
            "remaining priced slots within the configured floor and cap."
        )
    else:
        target = (
            "It can still reach the end-of-day target."
            if cell.target_reachable
            else "The end-of-day target is not reachable from this state; "
            "the planner charges at maximum to maximise the chance of "
            "reaching it."
        )
    tail_note = ""
    tail_model = getattr(ctx, "tail_model", None)
    if (
        isinstance(tail_model, dict)
        and tail_model.get("loaded")
        and ctx.target is None
    ):
        model = tail_model.get("model") or {}
        tail_note = (
            " The horizon end uses the representative-tail continuation "
            f"curve ({int(model.get('tail_days') or 0)} days, "
            f"{model.get('predictor', 'tail predictor')})."
        )
    return (
        f"At {slot.start.strftime('%H:%M')} and {cell.soc_percent:.1f}% SoC, "
        f"{_mode_label(best.kind)} at "
        f"{_fmt_action_current(best.kind, best.current_a, best.current_min_a, best.current_max_a, getattr(best, 'stop_soc_percent', None))} "
        f"is best: {comparison}. Import is "
        f"{_fmt_price(slot.import_p, known=slot.import_price_known, unit='p/kWh')}, "
        f"export is "
        f"{_fmt_price(slot.export_p, known=slot.export_price_known, unit='p/kWh')}, "
        f"load is "
        f"{slot.load_kw:.2f} kW. {target}{tail_note}"
    )


def _tail_price_svg(model: dict) -> str:
    """Small SVG chart of the average representative tail import/export day."""
    import_profiles = model.get("tail_import_price_p") or []
    export_profiles = model.get("tail_export_price_p") or []
    if not import_profiles or not export_profiles:
        return ""
    days = min(len(import_profiles), len(export_profiles))
    if days <= 0:
        return ""
    imports = [
        statistics.fmean(
            float(import_profiles[d][slot]) for d in range(days)
        )
        for slot in range(SLOTS_PER_DAY)
    ]
    exports = [
        statistics.fmean(
            float(export_profiles[d][slot]) for d in range(days)
        )
        for slot in range(SLOTS_PER_DAY)
    ]
    width, height = 620, 190
    left, right, top, bottom = 48, 12, 30, 30
    plot_w = width - left - right
    plot_h = height - top - bottom
    lo = min(min(imports), min(exports), 0.0)
    hi = max(max(imports), max(exports), 1.0)
    if hi <= lo:
        hi = lo + 1.0

    def points(values):
        out = []
        for index, value in enumerate(values):
            x = left + plot_w * index / max(1, len(values) - 1)
            y = top + plot_h * (1.0 - (value - lo) / (hi - lo))
            out.append(f"{x:.1f},{y:.1f}")
        return " ".join(out)

    def y_label(value):
        return f"{value:.0f}p"

    parts = [
        f'<svg viewBox="0 0 {width} {height}" class="policy-map" '
        'role="img" aria-label="Representative tail price profile">',
        f'<text x="{left}" y="17" class="axis-unit">'
        'Representative tail prices (average of tail days)</text>',
        f'<line x1="{left}" y1="{top + plot_h}" '
        f'x2="{left + plot_w}" y2="{top + plot_h}" '
        'stroke="#c9d2dc"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" '
        f'y2="{top + plot_h}" stroke="#c9d2dc"/>',
        f'<text x="{left - 5}" y="{top + 4}" text-anchor="end" '
        f'class="axis">{y_label(hi)}</text>',
        f'<text x="{left - 5}" y="{top + plot_h + 4}" '
        f'text-anchor="end" class="axis">{y_label(lo)}</text>',
        f'<polyline points="{points(imports)}" fill="none" '
        'stroke="#0b5cad" stroke-width="2"/>',
        f'<polyline points="{points(exports)}" fill="none" '
        'stroke="#d84315" stroke-width="2"/>',
    ]
    for index, label in ((0, "00:00"), (12, "06:00"), (24, "12:00"),
                         (36, "18:00"), (47, "24:00")):
        x = left + plot_w * index / max(1, SLOTS_PER_DAY - 1)
        parts.append(
            f'<text x="{x:.1f}" y="{height - 10}" text-anchor="middle" '
            f'class="axis">{label}</text>'
        )
    parts.append(
        f'<text x="{left + 8}" y="{top + 14}" class="axis">'
        f'<tspan fill="#0b5cad">— import</tspan>'
        f'<tspan fill="#d84315">  — export</tspan></text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def _tail_value_svg(model: dict) -> str:
    """Small SVG chart of marginal tail continuation value versus SoC."""
    marginal = model.get("marginal_value_p_per_percent") or []
    if not marginal:
        return ""
    step = _number(model.get("output_soc_step_percent"), 0.1) or 0.1
    # Downsample to 101 points for a compact SVG; the table shows key values.
    stride = max(1, int(round(len(marginal) / 100.0)))
    points_data = [
        (index * step, float(value))
        for index, value in enumerate(marginal)
        if index % stride == 0
    ]
    if len(points_data) < 2:
        return ""
    width, height = 620, 190
    left, right, top, bottom = 48, 12, 30, 30
    plot_w = width - left - right
    plot_h = height - top - bottom
    lo = min(0.0, min(value for _soc, value in points_data))
    hi = max(value for _soc, value in points_data)
    if hi <= lo:
        hi = lo + 1.0

    coords = []
    for soc, value in points_data:
        x = left + plot_w * soc / 100.0
        y = top + plot_h * (1.0 - (value - lo) / (hi - lo))
        coords.append(f"{x:.1f},{y:.1f}")
    parts = [
        f'<svg viewBox="0 0 {width} {height}" class="policy-map" '
        'role="img" aria-label="Tail continuation marginal value">',
        f'<text x="{left}" y="17" class="axis-unit">'
        'Marginal tail continuation value (p per SoC point)</text>',
        f'<line x1="{left}" y1="{top + plot_h}" '
        f'x2="{left + plot_w}" y2="{top + plot_h}" '
        'stroke="#c9d2dc"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" '
        f'y2="{top + plot_h}" stroke="#c9d2dc"/>',
        f'<text x="{left - 5}" y="{top + 4}" text-anchor="end" '
        f'class="axis">{hi:.2f}p</text>',
        f'<text x="{left - 5}" y="{top + plot_h + 4}" '
        f'text-anchor="end" class="axis">{lo:.2f}p</text>',
        f'<polyline points="{" ".join(coords)}" fill="none" '
        'stroke="#00695c" stroke-width="2"/>',
    ]
    for soc in (0, 25, 50, 75, 100):
        x = left + plot_w * soc / 100.0
        parts.append(
            f'<text x="{x:.1f}" y="{height - 10}" text-anchor="middle" '
            f'class="axis">{soc}%</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _tail_value_rows(model: dict) -> list[dict]:
    credit = model.get("terminal_credit_p") or []
    marginal = model.get("marginal_value_p_per_percent") or []
    step = _number(model.get("output_soc_step_percent"), 0.1) or 0.1
    if not credit:
        return []
    rows = []
    for soc in range(0, 101, 10):
        index = int(round(soc / step))
        index = max(0, min(len(credit) - 1, index))
        marginal_value = (
            marginal[min(index, len(marginal) - 1)]
            if marginal
            else None
        )
        rows.append(
            {
                "soc": soc,
                "credit_p": float(credit[index]),
                "marginal_p": (
                    None if marginal_value is None else float(marginal_value)
                ),
            }
        )
    return rows


def _render(history: PlannerHistory):
    day = _parse_date(request.args.get("date"))
    runs = _sorted_runs(history.runs_for_day(day))
    run = _select_run(runs, request.args.get("run"), day)
    step = _selected_step(request.args.get("step"))
    view = _selected_view(request.args.get("view"))

    if run is None:
        return render_template(
            "policy_report.html",
            selected_date=day,
            available_days=history.available_days(),
            runs=[],
            run=None,
            context=None,
            step=step,
            view=view,
            views=VIEW_LABELS,
            heatmap="",
            bands=[],
            options=[],
            path_rows=[],
            follow_notes=[],
            hedge_note="",
            selected_slot=None,
            selected_state=None,
            why="",
            samples=[],
            no_load_forecast=False,
            load_prior_used=False,
            load_fallback_kw=0.0,
            fmt_pct=_fmt_pct,
            fmt_time=_fmt_time,
            fmt_current=_fmt_current,
            fmt_action_current=_fmt_action_current,
            mode_label=_mode_label,
            fmt_gate=_fmt_gate,
            fmt_pence=_fmt_pence,
            fmt_money=_fmt_money_from_pence,
            tail_chart="",
            tail_price_chart="",
            tail_rows=[],
        )

    try:
        ctx = _build_context(run)
    except (ValueError, KeyError, TypeError) as exc:
        return render_template(
            "policy_report.html",
            selected_date=day,
            available_days=history.available_days(),
            runs=runs,
            run=run,
            context=None,
            error=str(exc),
            step=step,
            view=view,
            views=VIEW_LABELS,
            heatmap="",
            bands=[],
            options=[],
            path_rows=[],
            follow_notes=[],
            hedge_note="",
            selected_slot=None,
            selected_state=None,
            why="",
            samples=[],
            no_load_forecast=False,
            load_prior_used=False,
            load_fallback_kw=0.0,
            fmt_pct=_fmt_pct,
            fmt_time=_fmt_time,
            fmt_current=_fmt_current,
            fmt_action_current=_fmt_action_current,
            mode_label=_mode_label,
            fmt_gate=_fmt_gate,
            fmt_pence=_fmt_pence,
            fmt_money=_fmt_money_from_pence,
            tail_chart="",
            tail_price_chart="",
            tail_rows=[],
        )

    # Attach samples so the heatmap can draw the observed path.
    samples = history.soc_samples_for_day(day)
    ctx = replace(ctx, samples=tuple(samples))

    states = _state_values(ctx, step)
    slot_index = _selected_slot(ctx, request.args.get("slot"))
    state_index = _selected_state(
        ctx, states, request.args.get("soc")
    )
    cell = ctx.policy.cells[slot_index][state_index]
    options = _options_for_cell(ctx, slot_index, state_index)
    follow_notes = (
        []
        if ctx.planner.general_arcs
        else _follow_notes(ctx.slots[slot_index], options)
    )
    bands = _bands(ctx, slot_index, states)
    forecast_days = int(run.get("forecast_days") or 0)
    fallback_kw = _number(
        (run.get("planner") or {}).get("load_fallback_kw"), 0.0
    )
    load_prior_used = any(
        (item.get("load_source") in ("prior", "blended"))
        for item in run.get("inputs") or []
    )
    tail_chart = ""
    tail_price_chart = ""
    tail_rows = []
    if (
        isinstance(ctx.tail_model, dict)
        and ctx.tail_model.get("loaded")
        and isinstance(ctx.tail_model.get("model"), dict)
    ):
        tail_model_payload = ctx.tail_model["model"]
        tail_chart = _tail_value_svg(tail_model_payload)
        tail_price_chart = _tail_price_svg(tail_model_payload)
        tail_rows = _tail_value_rows(tail_model_payload)
    return render_template(
        "policy_report.html",
        selected_date=day,
        available_days=history.available_days(),
        runs=runs,
        run=run,
        context=ctx,
        error=None,
        step=step,
        view=view,
        views=VIEW_LABELS,
        heatmap=_heatmap(ctx, states, view),
        bands=bands,
        options=options,
        path_rows=_path_rows(ctx),
        follow_notes=follow_notes,
        hedge_note=_hedge_note(ctx.slots[slot_index]),
        selected_slot=ctx.slots[slot_index],
        selected_cell=cell,
        selected_state=state_index,
        why=_why_text(ctx, slot_index, cell, options),
        samples=samples,
        no_load_forecast=forecast_days <= 0,
        load_prior_used=load_prior_used,
        load_fallback_kw=fallback_kw or 0.0,
        fmt_pct=_fmt_pct,
        fmt_time=_fmt_time,
        fmt_current=_fmt_current,
        fmt_action_current=_fmt_action_current,
        mode_label=_mode_label,
        fmt_gate=_fmt_gate,
        fmt_pence=_fmt_pence,
        fmt_money=_fmt_money_from_pence,
        tail_chart=tail_chart,
        tail_price_chart=tail_price_chart,
        tail_rows=tail_rows,
    )


def register_policy_report_routes(
    app,
    history: PlannerHistory = planner_history,
) -> None:
    @app.route("/reports/policy")
    def policy_report_page():
        return _render(history)
