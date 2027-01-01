"""Pure-Python DP planner for the Wallbox.

The planner works on half-hour slots and an integer grid of SoC states.  For
each slot it evaluates three action classes:

* idle;
* charge at full current, optionally stopping at an integer SoC target;
* discharge at an integer commanded current.

The AC power and efficiency at each current come from the measured
:class:`BatteryEfficiencyModel`.  A transition is costed from the resulting
AC power, the net house load, the slot's import/export price and an explicit
degradation charge per kWh throughput.

The state grid is deliberately small enough to solve in pure Python.  It is
*successor-indexed* in the sense that the DP table is keyed by the SoC reached
at the end of each slot, and the action that produced each state is retained
for path reconstruction.  The state resolution is configurable; 0.5% keeps a
3 A charge (about 0.45% in half an hour on the measured pack) from collapsing
to a no-op.

The planner is intentionally not wired into the live controller yet.  It
returns a full plan so it can be backtested and explained before it replaces
the heuristic.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import bisect
import math
from datetime import datetime
from typing import Optional, Sequence

SLOT_HOURS = 0.5
VOLTAGE_V = 240.0
AGGRESSIVE_DISCHARGE_BIAS_A = 0.5

#: Ranking penalty for ending below the target SoC.  It is not a real cost;
#: it makes the backward policy prefer a feasible target over a cheaper path
#: that misses it, and prefer the highest reachable SoC when the target itself
#: is unreachable — the same behaviour as the forward planner's relaxation.
TARGET_SHORTFALL_PENALTY_P_PER_STEP = 1_000_000.0


def _finite_or_none(value: float) -> Optional[float]:
    return float(value) if math.isfinite(value) else None


@dataclass(frozen=True)
class PlannerSlot:
    """One half-hour input row.

    ``load_kw`` is the net grid load *before* the Wallbox: positive is grid
    import, negative is surplus solar/export.  The Wallbox action is added to
    it to get the grid balance.

    ``forced`` is used by supplier sessions: ``idle`` for an EV-away window,
    ``charge_max`` for a free-import window, ``discharge_max`` for a
    grid-support window.  ``None`` leaves the DP free to choose.
    """

    start: datetime
    import_p: float
    export_p: float
    load_kw: float = 0.0
    #: Absolute half-hour slot within the local day (0-47).  The DP may be
    #: given only the remaining horizon, but its actions still refer to the
    #: real slot so history and reports can line them up with the day.
    slot: int = -1
    max_charge_current_a: float = 32.0
    max_discharge_current_a: float = 32.0
    forced: Optional[str] = None
    session: Optional[str] = None
    #: Time-weighted net grid-load samples as ``(load_kw, weight)``.  Empty
    #: means the planner uses ``load_kw`` alone.
    load_samples: tuple[tuple[float, float], ...] = ()
    load_source: str = ""
    #: Number of measured days behind ``load_samples``.  Used to size the
    #: direction-uncertainty hedge; 0 means no measured history.
    load_days: int = 0
    #: Synthetic hedge samples added to ``load_samples`` for a direction the
    #: measured history has never seen, as ``(load_kw, weight)``.  Empty when
    #: no hedge was needed.
    load_hedge: tuple[tuple[float, float], ...] = ()
    #: House-import gates from the heuristic's conservative/aggressive
    #: discharge calculation.  ``None`` disables that follow arc.
    follow_conservative_gate_w: Optional[float] = None
    follow_aggressive_gate_w: Optional[float] = None
    follow_conservative_floor_percent: Optional[float] = None
    follow_aggressive_floor_percent: Optional[float] = None
    #: Experimental floor-plus-follow arcs: (floor current, conservative
    #: gate, aggressive gate).  Empty keeps the normal fixed and pure-follow
    #: arcs only.  Each gate may be None to disable that variant.
    follow_hybrid_floors: tuple[
        tuple[float, Optional[float], Optional[float]], ...
    ] = ()
    #: Balanced floor-plus-follow arcs: (floor current, gate).  Empty keeps
    #: the normal fixed, pure-follow and conservative/aggressive hybrid arcs.
    follow_hybrid_balanced_floors: tuple[
        tuple[float, Optional[float]], ...
    ] = ()
    #: Unique position in the planning horizon.  Day slots repeat across a
    #: midnight crossing, so reports use this key for multi-day runs.
    horizon_index: int = -1
    #: Expected SoC change for reasons outside the Wallbox action, in
    #: percentage points.  Negative for an EV Away trip.  Applied to the next
    #: state for every action in the slot, including forced idle.
    exogenous_soc_delta_percent: float = 0.0
    #: False when the tariff source had no price and a fallback was used for
    #: the DP.  Reports show "?" instead of presenting the fallback as a known
    #: price; a real zero price remains known.
    import_price_known: bool = True
    export_price_known: bool = True


@dataclass(frozen=True)
class PlannerAction:
    """One chosen slot action."""

    slot: int
    start: datetime
    kind: str  # "idle", "charge" or "discharge"
    current_a: float
    ac_power_kw: float
    stored_kwh: float
    soc_before: float
    soc_after: float
    cost_p: float
    session: Optional[str] = None
    current_min_a: Optional[float] = None
    current_max_a: Optional[float] = None
    follow: bool = False
    floor_current_a: Optional[float] = None
    horizon_index: int = -1
    #: For a pure charge arc, the integer SoC at which to stop charging.
    #: ``None`` charges for the whole slot.
    stop_soc_percent: Optional[float] = None
    #: Fraction of the half-hour slot spent charging (1.0 for a full slot).
    charge_fraction: float = 1.0
    #: Activation gate carried by the chosen follow arc, when it differs
    #: from the slot default (for example a higher-current threshold arc).
    gate_w: Optional[float] = None
    #: Separate general-arc thresholds, for the charge and discharge sides.
    charge_gate_w: Optional[float] = None
    discharge_gate_w: Optional[float] = None
    charge_floor_current_a: Optional[float] = None
    discharge_floor_current_a: Optional[float] = None

    @property
    def commanded_current_a(self) -> Optional[int]:
        """The nearest whole-amp command for the Wallbox.

        ``current_a`` is the continuous optimum from the measured curve.  The
        actuator is integer-current, so the executor should use this rounded
        value and let the next receding-horizon pass correct the small SoC
        difference.
        """
        if self.kind == "idle":
            return 0
        if self.follow:
            return None
        return max(0, int(round(self.current_a)))


@dataclass(frozen=True)
class PlanResult:
    """The complete plan, including the terminal relaxation state."""

    actions: tuple[PlannerAction, ...]
    final_soc: float
    total_cost_p: float
    success: bool
    relaxed: bool = False
    message: str = ""
    comfort_cost_p: float = 0.0


@dataclass(frozen=True)
class PolicyOption:
    """One action considered at a slot and starting SoC."""

    kind: str
    current_a: float
    ac_power_kw: float
    soc_after: float
    immediate_cost_p: float
    future_cost_p: float
    total_cost_p: float
    policy_cost_p: float
    current_min_a: Optional[float] = None
    current_max_a: Optional[float] = None
    follow: bool = False
    floor_current_a: Optional[float] = None
    gate_w: Optional[float] = None
    feasible: bool = True
    reason: str = ""
    comfort_cost_p: float = 0.0
    stop_soc_percent: Optional[float] = None
    charge_fraction: float = 1.0
    charge_gate_w: Optional[float] = None
    discharge_gate_w: Optional[float] = None
    charge_floor_current_a: Optional[float] = None
    discharge_floor_current_a: Optional[float] = None


@dataclass(frozen=True)
class PolicyCell:
    """The best action and its margin at one slot/SoC point."""

    slot: int
    state_index: int
    soc_percent: float
    action: Optional[PolicyOption]
    cost_to_go_p: Optional[float]
    advantage_p: Optional[float]
    second_best_p: Optional[float]
    target_reachable: bool


@dataclass(frozen=True)
class PolicyResult:
    """A complete optimal policy over a horizon.

    ``cells[slot][state]`` is the best action from that state.  The value
    layers are indexed by slot and then state, with one extra final layer:
    ``energy_values[n][state]`` is zero (the real energy cost ends there) while
    ``policy_values[n][state]`` carries the terminal target penalty.
    ``energy_values`` is the real cost of following the chosen policy; it is
    not the unconstrained minimum, because the policy may pay to meet the
    target.
    """

    slots: tuple[PlannerSlot, ...]
    cells: tuple[tuple[PolicyCell, ...], ...]
    energy_values: tuple[tuple[float, ...], ...]
    policy_values: tuple[tuple[float, ...], ...]
    reachable_values: tuple[tuple[bool, ...], ...]
    terminal_state: int
    relaxed: bool
    initial_soc_percent: float
    actions: tuple[PlannerAction, ...]
    final_soc: float
    total_cost_p: float
    comfort_cost_p: float = 0.0


@dataclass(frozen=True)
class _ActionTemplate:
    kind: str
    current_a: float
    ac_power_kw: float
    stored_kwh: float
    delta_soc: float
    delta_steps: int
    cost_p: float
    session: Optional[str]
    current_min_a: Optional[float] = None
    current_max_a: Optional[float] = None
    floor_percent: Optional[float] = None
    follow: bool = False
    floor_current_a: Optional[float] = None
    gate_w: Optional[float] = None
    #: For a pure charge arc, the integer SoC at which charging stops.
    stop_soc_percent: Optional[float] = None
    #: Fraction of the half-hour slot spent charging (1.0 for a full slot).
    charge_fraction: float = 1.0
    #: SoC steps lost or gained outside the Wallbox action in this slot.
    exogenous_steps: int = 0
    #: Optional probability mixture for a weighted-load follow arc:
    #: ``(weight, signed_energy_delta_kwh)`` per distinct sample outcome.
    outcomes: tuple[tuple[float, float], ...] = ()
    #: Separate side thresholds for the combined general arc.
    charge_gate_w: Optional[float] = None
    discharge_gate_w: Optional[float] = None
    charge_floor_current_a: Optional[float] = None
    discharge_floor_current_a: Optional[float] = None
    #: When true, the slot's immediate comfort penalty is averaged over the
    #: weighted outcomes rather than applied only to the rounded mean state.
    comfort_from_outcomes: bool = False


@dataclass(frozen=True)
class _GeneralBin:
    """One load/surplus current bin for the general conditional arc."""

    key: int
    weight: float
    grid_delta_p: float
    delta_kwh: float
    signed_current_a: float
    signed_ac_kw: float


class DpPlanner:
    """Dynamic-programming planner for a finite half-hour horizon.

    ``max_charge_below_percent`` models a passed readiness deadline.  Below
    that SoC the only action is maximum charge; the same value also raises the
    discharge floor, so at the target the plan may idle or charge but cannot
    discharge.  At and above it the normal cost-optimal policy applies.
    """

    def __init__(
        self,
        *,
        efficiency_model: Optional[object] = None,
        vehicle_model: Optional[dict] = None,
        capacity_kwh: Optional[float] = None,
        soc_step_percent: float = 0.5,
        min_current_a: float = 3.0,
        charge_cap_percent: float = 97.0,
        protection_floor_percent: float = 25.0,
        discharge_floor_percent: Optional[float] = None,
        target_soc_percent: Optional[float] = 50.0,
        max_charge_below_percent: Optional[float] = None,
        degradation_p_per_kwh: float = 0.0,
        terminal_energy_value_p_per_kwh: float = 0.0,
        terminal_credit_curve: Optional[Sequence[float]] = None,
        horizon_slots: Optional[int] = None,
        voltage_v: float = VOLTAGE_V,
        hybrid_penalty_p: float = 0.0,
        hybrid_unconditional: bool = False,
        fixed_discharge_max_only: bool = False,
        house_follow_thresholds: bool = False,
        general_arcs: bool = False,
        charge_to_integer_targets: bool = True,
        soft_soc_floor_percent: Optional[float] = None,
        soft_soc_ceiling_percent: Optional[float] = None,
        soft_soc_low_penalty_p_per_percent: float = 0.0,
        soft_soc_high_penalty_p_per_percent: float = 0.0,
        soft_soc_max_penalty_p_per_slot: float = 0.0,
    ):
        if capacity_kwh is None:
            # Imported lazily: the octopus package imports the planner, so a
            # module-level import here would create a cycle.
            from evse_controller.tariffs.octopus.battery_efficiency import (
                DASHBOARD_SOC_CAPACITY_KWH,
            )

            capacity_kwh = DASHBOARD_SOC_CAPACITY_KWH
        capacity_kwh = float(capacity_kwh)
        if capacity_kwh <= 0:
            raise ValueError("capacity_kwh must be positive")
        if soc_step_percent <= 0 or soc_step_percent > 100:
            raise ValueError("soc_step_percent must be in (0, 100]")
        if min_current_a <= 0:
            raise ValueError("min_current_a must be positive")
        if voltage_v <= 0:
            raise ValueError("voltage_v must be positive")
        if target_soc_percent is not None and not (
            0.0 <= float(target_soc_percent) <= 100.0
        ):
            raise ValueError("target_soc_percent must be in [0, 100] or None")
        if max_charge_below_percent is not None and not (
            0.0 <= float(max_charge_below_percent) <= 100.0
        ):
            raise ValueError(
                "max_charge_below_percent must be in [0, 100] or None"
            )

        if efficiency_model is None:
            from evse_controller.tariffs.octopus.battery_efficiency import (
                BatteryEfficiencyModel,
            )

            efficiency_model = BatteryEfficiencyModel(
                capacity_kwh=capacity_kwh
            )
        self.efficiency_model = efficiency_model
        self.vehicle_model = (
            dict(vehicle_model) if isinstance(vehicle_model, dict) else None
        )
        self.capacity_kwh = float(capacity_kwh)
        self.soc_step_percent = float(soc_step_percent)
        self.min_current_a = float(min_current_a)
        self.voltage_v = float(voltage_v)
        self.charge_cap_percent = float(charge_cap_percent)
        self.protection_floor_percent = float(protection_floor_percent)
        self.max_charge_below_percent = (
            None
            if max_charge_below_percent is None
            else float(max_charge_below_percent)
        )
        floor = max(
            self.protection_floor_percent,
            self.protection_floor_percent
            if discharge_floor_percent is None
            else float(discharge_floor_percent),
        )
        if self.max_charge_below_percent is not None:
            # Never discharge below the target either: at the target SoC the
            # policy may idle or charge, but a discharge would immediately
            # drop back below it and start the ping-pong.
            floor = max(floor, self.max_charge_below_percent)
        self.discharge_floor_percent = floor
        self.target_soc_percent = (
            None
            if target_soc_percent is None
            else float(target_soc_percent)
        )
        self.degradation_p_per_kwh = max(0.0, float(degradation_p_per_kwh))
        if terminal_energy_value_p_per_kwh < 0:
            raise ValueError(
                "terminal_energy_value_p_per_kwh cannot be negative"
            )
        self.terminal_energy_value_p_per_kwh = float(
            terminal_energy_value_p_per_kwh
        )
        self._terminal_credit_curve: Optional[tuple[float, ...]] = None
        if terminal_credit_curve is not None:
            curve = tuple(float(value) for value in terminal_credit_curve)
            if not all(math.isfinite(value) for value in curve):
                raise ValueError(
                    "terminal_credit_curve values must be finite"
                )
            self._terminal_credit_curve = curve
        if hybrid_penalty_p < 0:
            raise ValueError("hybrid_penalty_p cannot be negative")
        self.hybrid_penalty_p = float(hybrid_penalty_p)
        self.hybrid_unconditional = bool(hybrid_unconditional)
        # In follow-first operation only the maximum fixed discharge remains
        # alongside the follow arcs.  Intermediate fixed currents are useful
        # for controlled export candidates but create near-tied duplicates of
        # floor-follow actions and cannot represent sub-slot load spikes.
        self.fixed_discharge_max_only = bool(fixed_discharge_max_only)
        # Add threshold-gated house-follow arcs alongside the base arc.  These
        # let the DP skip low-load outcomes that force the minimum current and
        # start covering the house only when the load requires a higher,
        # more efficient current.
        self.house_follow_thresholds = bool(house_follow_thresholds)
        # Use the unified single conditional arc with optimised charge and
        # discharge thresholds instead of the legacy follow-arc families.
        self.general_arcs = bool(general_arcs)
        self._general_slot_cache: dict = {}
        # Pure grid charging uses full current and can stop at an integer SoC.
        # Intermediate fixed charge currents are replaced by those stop
        # targets; solar and bidirectional follow arcs remain separate.
        self.charge_to_integer_targets = bool(charge_to_integer_targets)
        self._charge_to_slot_cache: dict = {}
        self._charge_to_state_cache: dict = {}
        self._discharge_to_slot_cache: dict = {}
        self._discharge_to_state_cache: dict = {}
        self._action_template_cache: dict = {}
        self._plan_template_cache: dict = {}
        self._current_curve_cache: dict = {}
        if soft_soc_floor_percent is not None and not (
            0.0 <= float(soft_soc_floor_percent) <= 100.0
        ):
            raise ValueError("soft_soc_floor_percent must be in [0, 100]")
        if soft_soc_ceiling_percent is not None and not (
            0.0 <= float(soft_soc_ceiling_percent) <= 100.0
        ):
            raise ValueError("soft_soc_ceiling_percent must be in [0, 100]")
        if (
            soft_soc_floor_percent is not None
            and soft_soc_ceiling_percent is not None
            and float(soft_soc_floor_percent)
            >= float(soft_soc_ceiling_percent)
        ):
            raise ValueError(
                "soft_soc_floor_percent must be below "
                "soft_soc_ceiling_percent"
            )
        self.soft_soc_floor_percent = (
            None
            if soft_soc_floor_percent is None
            else float(soft_soc_floor_percent)
        )
        self.soft_soc_ceiling_percent = (
            None
            if soft_soc_ceiling_percent is None
            else float(soft_soc_ceiling_percent)
        )
        self.soft_soc_low_penalty_p_per_percent = max(
            0.0, float(soft_soc_low_penalty_p_per_percent)
        )
        self.soft_soc_high_penalty_p_per_percent = max(
            0.0, float(soft_soc_high_penalty_p_per_percent)
        )
        self.soft_soc_max_penalty_p_per_slot = max(
            0.0, float(soft_soc_max_penalty_p_per_slot)
        )
        self.horizon_slots = (
            None if horizon_slots is None else max(0, int(horizon_slots))
        )

        steps = 100.0 / self.soc_step_percent
        if abs(steps - round(steps)) > 1e-9:
            raise ValueError("soc_step_percent must divide 100 exactly")
        self._state_count = int(round(steps))
        if self._terminal_credit_curve is not None and len(
            self._terminal_credit_curve
        ) != self._state_count + 1:
            raise ValueError(
                "terminal_credit_curve must contain one value per SoC state"
            )
        self._state_energy_kwh = self._build_state_energy_curve()

    def _build_state_energy_curve(self) -> Optional[list[float]]:
        """Cumulative pack energy at each SoC state from the fitted model."""
        model = self.vehicle_model
        if not isinstance(model, dict):
            return None
        if not model.get("capacity_wh_per_percent"):
            return None
        if not model.get("capacity_soc_percent"):
            return None
        try:
            from evse_controller.vehicle_model_fit import energy_step_wh
        except Exception:
            return None
        energies = [0.0]
        try:
            for state in range(1, self._state_count + 1):
                soc = state * self.soc_step_percent
                energy_kwh = energy_step_wh(model, 0.0, soc) / 1000.0
                if not math.isfinite(energy_kwh):
                    return None
                if energy_kwh <= energies[-1] + 1e-12:
                    # A flat/inverted capacity curve is unusable; fall back
                    # to the legacy linear capacity model.
                    return None
                energies.append(energy_kwh)
        except Exception:
            return None
        return energies

    def _energy_for_state(self, state: int) -> float:
        if self._state_energy_kwh is not None:
            return self._state_energy_kwh[state]
        return (
            state
            * self.soc_step_percent
            / 100.0
            * self.capacity_kwh
        )

    def _state_for_energy(self, energy_kwh: float) -> int:
        if self._state_energy_kwh is None:
            return self._clamp_state(
                int(
                    round(
                        energy_kwh
                        / self.capacity_kwh
                        * 100.0
                        / self.soc_step_percent
                    )
                )
            )
        values = self._state_energy_kwh
        if energy_kwh <= values[0]:
            return 0
        if energy_kwh >= values[-1]:
            return self._state_count
        index = bisect.bisect_left(values, energy_kwh)
        if index <= 0:
            return 0
        if index >= len(values):
            return self._state_count
        lower = values[index - 1]
        upper = values[index]
        if abs(upper - energy_kwh) < abs(energy_kwh - lower):
            return index
        return index - 1

    def _state_after_stored_energy(
        self, state: int, stored_kwh: float, direction: int
    ) -> int:
        energy = self._energy_for_state(state)
        energy += stored_kwh if direction > 0 else -stored_kwh
        return self._state_for_energy(energy)

    def _fractional_position_for_delta(
        self, state: int, delta_kwh: float
    ) -> float:
        """Fractional SoC-state index after adding signed energy."""
        if self._state_energy_kwh is None:
            per_state = (
                self.capacity_kwh * self.soc_step_percent / 100.0
            )
            if per_state <= 0:
                return float(state)
            position = state + float(delta_kwh) / per_state
            return max(0.0, min(float(self._state_count), position))
        values = self._state_energy_kwh
        energy = values[state] + float(delta_kwh)
        if energy <= values[0]:
            return 0.0
        if energy >= values[-1]:
            return float(self._state_count)
        index = bisect.bisect_left(values, energy)
        if index <= 0:
            return 0.0
        lower = values[index - 1]
        upper = values[index]
        span = upper - lower
        fraction = 0.0 if span <= 1e-12 else (energy - lower) / span
        return max(0.0, min(1.0, fraction)) + (index - 1)

    def _transition_position(
        self,
        state: int,
        template: _ActionTemplate,
        delta_kwh: Optional[float] = None,
    ) -> float:
        if delta_kwh is None:
            if self._state_energy_kwh is None:
                position = float(
                    self._clamp_state(state + template.delta_steps)
                )
            else:
                if template.delta_steps > 0:
                    delta = abs(template.stored_kwh)
                elif template.delta_steps < 0:
                    delta = -abs(template.stored_kwh)
                else:
                    delta = 0.0
                position = self._fractional_position_for_delta(
                    state, delta
                )
        else:
            position = self._fractional_position_for_delta(
                state, delta_kwh
            )
        if template.exogenous_steps:
            position = max(
                0.0,
                min(
                    float(self._state_count),
                    position + template.exogenous_steps,
                ),
            )
        return position

    def _value_at_position(
        self, layer: Sequence[float], position: float
    ) -> float:
        if position <= 0:
            return float(layer[0])
        if position >= self._state_count:
            return float(layer[self._state_count])
        lower = int(math.floor(position))
        upper = lower + 1
        fraction = position - lower
        return (
            float(layer[lower]) * (1.0 - fraction)
            + float(layer[upper]) * fraction
        )

    def _future_values(
        self,
        state: int,
        template: _ActionTemplate,
        next_state: int,
        policy_next: Sequence[float],
        energy_next: Sequence[float],
    ) -> tuple[float, float]:
        if template.outcomes:
            total_weight = sum(
                weight for weight, _delta in template.outcomes
            )
            if total_weight > 0:
                policy_value = 0.0
                for weight, delta in template.outcomes:
                    position = self._transition_position(
                        state, template, delta
                    )
                    policy_value += weight * self._value_at_position(
                        policy_next, position
                    )
                return (
                    policy_value / total_weight,
                    float(energy_next[next_state]),
                )
        if self._state_energy_kwh is not None:
            position = self._transition_position(state, template)
            return (
                self._value_at_position(policy_next, position),
                float(energy_next[next_state]),
            )
        return (
            float(policy_next[next_state]),
            float(energy_next[next_state]),
        )

    # -- public API -----------------------------------------------------

    def plan(
        self,
        slots: Sequence[PlannerSlot],
        initial_soc_percent: float,
    ) -> PlanResult:
        """Return the minimum-cost action for every slot in *slots*."""
        if self.general_arcs:
            policy = self.policy(slots, initial_soc_percent)
            relaxed = bool(policy.relaxed)
            if relaxed and self.target_soc_percent is not None:
                message = (
                    f"Target {self.target_soc_percent:.1f}% unreachable; "
                    "charged at maximum to maximise the chance of reaching it"
                )
            elif relaxed:
                message = "Target unreachable; kept the highest reachable SoC"
            else:
                message = "Optimal plan"
            return PlanResult(
                actions=policy.actions,
                final_soc=policy.final_soc,
                total_cost_p=policy.total_cost_p,
                success=not relaxed,
                relaxed=relaxed,
                message=message,
                comfort_cost_p=policy.comfort_cost_p,
            )
        if not slots:
            return PlanResult(
                actions=(),
                final_soc=float(initial_soc_percent),
                total_cost_p=0.0,
                success=False,
                message="No slots to plan",
            )

        horizon = list(slots)
        if self.horizon_slots is not None:
            horizon = horizon[: self.horizon_slots]
        if not horizon:
            return PlanResult(
                actions=(),
                final_soc=float(initial_soc_percent),
                total_cost_p=0.0,
                success=False,
                message="Empty planning horizon",
            )

        n_slots = len(horizon)
        n_states = self._state_count + 1
        initial = self._clamp_state(
            int(round(initial_soc_percent / self.soc_step_percent))
        )

        # dp[state] = minimum cumulative cost to be in *state* at the start of
        # the current slot.  prev/choice are keyed by the state *reached* at
        # the end of the slot, so reconstruction is a simple walk backwards.
        dp = [float("inf")] * n_states
        dp[initial] = 0.0
        prev: list[list[int]] = [
            [-1] * n_states for _ in range(n_slots)
        ]
        choice: list[list[Optional[_ActionTemplate]]] = [
            [None] * n_states for _ in range(n_slots)
        ]

        for index, slot in enumerate(horizon):
            templates = self._cached_plan_templates(slot)
            lower, upper = self._state_band_thresholds(templates)
            state_cache: dict = {}
            next_dp = [float("inf")] * n_states
            next_prev = [-1] * n_states
            next_choice: list[Optional[_ActionTemplate]] = [None] * n_states

            for state, base_cost in enumerate(dp):
                if not math.isfinite(base_cost):
                    continue
                for template in self._state_candidates_cached(
                    templates, slot, state, lower, upper, state_cache
                ):
                    next_state = self._feasible_next_state(
                        state, template
                    )
                    if next_state is None:
                        continue

                    candidate = (
                        base_cost
                        + template.cost_p
                        + self._soft_soc_penalty(next_state, slot)
                    )
                    current_best = next_dp[next_state]
                    # On an exact tie prefer idling in place.  Without this,
                    # a degenerate flat-price day can look like a cheap
                    # discharge/charge cycle because of the order in which
                    # states are visited.
                    idle_tie = (
                        abs(candidate - current_best) <= 1e-9
                        and template.kind == "idle"
                        and state == next_state
                    )
                    if candidate < current_best - 1e-12 or idle_tie:
                        next_dp[next_state] = candidate
                        next_prev[next_state] = state
                        next_choice[next_state] = template

            dp = next_dp
            prev[index] = next_prev
            choice[index] = next_choice

        terminal_state, relaxed = self._choose_terminal(dp)
        if terminal_state is None:
            return PlanResult(
                actions=(),
                final_soc=float(initial_soc_percent),
                total_cost_p=0.0,
                success=False,
                message="No reachable state at the end of the horizon",
            )

        if relaxed and self.target_soc_percent is not None:
            # The target cannot be met.  Rather than merely finding the
            # cheapest path to the highest reachable state, use maximum
            # charge wherever possible: this maximises the real chance of
            # reaching the target if the model is slightly optimistic.
            surety = self._max_soc_actions(horizon, initial)
            if surety is not None:
                surety_actions, surety_state, surety_cost = surety
                return PlanResult(
                    actions=tuple(surety_actions),
                    final_soc=surety_state * self.soc_step_percent,
                    total_cost_p=float(surety_cost),
                    success=False,
                    relaxed=True,
                    message=(
                        f"Target {self.target_soc_percent:.1f}% unreachable; "
                        "charged at maximum to maximise the chance of "
                        "reaching it"
                    ),
                    comfort_cost_p=sum(
                        self._soft_soc_penalty(
                            int(
                                round(
                                    a.soc_after / self.soc_step_percent
                                )
                            ),
                            horizon[index],
                        )
                        for index, a in enumerate(surety_actions)
                        if index < len(horizon)
                    ),
                )

        actions = self._reconstruct(
            terminal_state, prev, choice, horizon
        )
        total_cost = dp[terminal_state]
        final_soc = terminal_state * self.soc_step_percent
        comfort_cost = sum(
            self._soft_soc_penalty(
                int(round(action.soc_after / self.soc_step_percent)),
                horizon[index],
            )
            for index, action in enumerate(actions)
            if index < len(horizon)
        )
        return PlanResult(
            actions=tuple(actions),
            final_soc=final_soc,
            total_cost_p=float(total_cost),
            success=not relaxed,
            relaxed=relaxed,
            message=(
                "Optimal plan"
                if not relaxed
                else f"Target {self.target_soc_percent:.1f}% unreachable; "
                "kept the highest reachable SoC"
            ),
            comfort_cost_p=comfort_cost,
        )

    def policy(
        self,
        slots: Sequence[PlannerSlot],
        initial_soc_percent: float = 0.0,
    ) -> PolicyResult:
        """Return the optimal action for every slot and starting SoC.

        The backward pass is independent of the starting SoC, so one call gives
        the whole policy surface for a run.  ``policy_values`` carries the
        terminal-target penalty used for ranking; ``energy_values`` is the
        real energy cost of following the chosen policy.
        """
        horizon = list(slots)
        if self.horizon_slots is not None:
            horizon = horizon[: self.horizon_slots]
        n_slots = len(horizon)
        n_states = self._state_count + 1

        if n_slots == 0:
            state = self._clamp_state(
                int(round(initial_soc_percent / self.soc_step_percent))
            )
            return PolicyResult(
                slots=(),
                cells=(),
                energy_values=((0.0,) * n_states,),
                policy_values=(
                    tuple(
                        self._terminal_penalty(s)
                        - self._terminal_credit(s)
                        for s in range(n_states)
                    ),
                ),
                reachable_values=(
                    tuple(
                        True
                        if self.target_soc_percent is None
                        else (
                            s * self.soc_step_percent
                            >= self.target_soc_percent - 1e-9
                        )
                        for s in range(n_states)
                    ),
                ),
                terminal_state=state,
                relaxed=(
                    False
                    if self.target_soc_percent is None
                    else (
                        state * self.soc_step_percent
                        < self.target_soc_percent - 1e-9
                    )
                ),
                initial_soc_percent=float(initial_soc_percent),
                actions=(),
                final_soc=state * self.soc_step_percent,
                total_cost_p=0.0,
            )

        target_state = self._target_state()
        energy_next: list[float] = [0.0] * n_states
        policy_next: list[float] = [
            self._terminal_penalty(state) - self._terminal_credit(state)
            for state in range(n_states)
        ]
        reachable_next: list[bool] = [
            state >= target_state for state in range(n_states)
        ]

        energy_layers: list[Optional[tuple[float, ...]]] = [
            None
        ] * (n_slots + 1)
        policy_layers: list[Optional[tuple[float, ...]]] = [
            None
        ] * (n_slots + 1)
        reachable_layers: list[Optional[tuple[bool, ...]]] = [
            None
        ] * (n_slots + 1)
        energy_layers[n_slots] = tuple(energy_next)
        policy_layers[n_slots] = tuple(policy_next)
        reachable_layers[n_slots] = tuple(reachable_next)

        choices: list[Optional[list[Optional[tuple[_ActionTemplate, int]]]]] = [
            None
        ] * n_slots
        advantages: list[Optional[list[Optional[float]]]] = [
            None
        ] * n_slots
        second_bests: list[Optional[list[Optional[float]]]] = [
            None
        ] * n_slots

        for index in range(n_slots - 1, -1, -1):
            templates = self._cached_plan_templates(horizon[index])
            lower, upper = self._state_band_thresholds(templates)
            state_cache: dict = {}
            energy_cur: list[float] = [float("inf")] * n_states
            policy_cur: list[float] = [float("inf")] * n_states
            reachable_cur: list[bool] = [False] * n_states
            choice_cur: list[Optional[tuple[_ActionTemplate, int]]] = [
                None
            ] * n_states
            adv_cur: list[Optional[float]] = [None] * n_states
            second_cur: list[Optional[float]] = [None] * n_states

            for state in range(n_states):
                best_policy = float("inf")
                best_energy = float("inf")
                best_template = None
                best_next = None
                state_reachable = False
                mode_best: dict[str, float] = {}
                candidates = self._state_candidates_cached(
                    templates, horizon[index], state, lower, upper,
                    state_cache,
                )
                if self.general_arcs:
                    general_template = self._best_general_arc(
                        horizon[index],
                        state,
                        policy_next,
                        energy_next,
                    )
                    if general_template is not None:
                        candidates = list(candidates) + [
                            general_template
                        ]
                for template in candidates:
                    next_state = self._feasible_next_state(
                        state, template
                    )
                    if next_state is None:
                        continue
                    if reachable_next[next_state]:
                        state_reachable = True
                    future_policy_value, future_energy_value = (
                        self._future_values(
                            state,
                            template,
                            next_state,
                            policy_next,
                            energy_next,
                        )
                    )
                    policy_cost = (
                        template.cost_p
                        + self._template_comfort(
                            template,
                            state,
                            next_state,
                            horizon[index],
                        )
                        + future_policy_value
                    )
                    mode_cost = template.cost_p + future_policy_value
                    kind_best = mode_best.get(template.kind)
                    if kind_best is None or mode_cost < kind_best:
                        mode_best[template.kind] = mode_cost
                    energy_cost = template.cost_p + future_energy_value
                    if policy_cost < best_policy - 1e-12 or (
                        abs(policy_cost - best_policy) <= 1e-12
                        and energy_cost < best_energy - 1e-12
                    ):
                        best_policy = policy_cost
                        best_energy = energy_cost
                        best_template = template
                        best_next = next_state
                if best_template is None:
                    continue
                policy_cur[state] = best_policy
                energy_cur[state] = best_energy
                if mode_best:
                    mode_costs = sorted(mode_best.values())
                    second_best = (
                        mode_costs[1] if len(mode_costs) > 1 else None
                    )
                    second_cur[state] = second_best
                    if second_best is not None:
                        adv_cur[state] = second_best - mode_costs[0]
                # Reachability is whether *any* feasible action can still
                # reach the target, not whether the cheapest action happens
                # to lead to a reachable state.  Using the chosen action alone
                # could mark a state unreachable even when a valid charge arc
                # exists, which then made the displayed/live policy use the
                # maximum-charge surety action by mistake.
                reachable_cur[state] = state_reachable
                choice_cur[state] = (best_template, best_next)

            energy_next = energy_cur
            policy_next = policy_cur
            reachable_next = reachable_cur
            choices[index] = choice_cur
            advantages[index] = adv_cur
            second_bests[index] = second_cur
            energy_layers[index] = tuple(energy_cur)
            policy_layers[index] = tuple(policy_cur)
            reachable_layers[index] = tuple(reachable_cur)

        cells: list[tuple[PolicyCell, ...]] = []
        for index in range(n_slots):
            choice_cur = choices[index] or []
            adv_layer = advantages[index] or [None] * n_states
            second_layer = second_bests[index] or [None] * n_states
            row = []
            surety_templates: Optional[list[_ActionTemplate]] = None
            surety_lower: tuple[float, ...] = ()
            surety_upper: tuple[float, ...] = ()
            surety_cache: dict = {}
            for state in range(n_states):
                entry = choice_cur[state]
                if not bool(reachable_layers[index][state]):  # type: ignore[index]
                    # Target unreachable from this state: show the surety
                    # action (maximum charge) rather than the cheapest path to
                    # an equally unreachable final state.
                    if surety_templates is None:
                        surety_templates = self._cached_action_templates(
                            horizon[index]
                        )
                        surety_lower, surety_upper = (
                            self._state_band_thresholds(surety_templates)
                        )
                    candidates = []
                    for candidate in self._state_candidates_cached(
                        surety_templates,
                        horizon[index],
                        state,
                        surety_lower,
                        surety_upper,
                        surety_cache,
                    ):
                        candidate_next = self._feasible_next_state(
                            state, candidate
                        )
                        if candidate_next is None:
                            continue
                        candidates.append((candidate_next, candidate))
                    if candidates:
                        highest = max(
                            next_state for next_state, _ in candidates
                        )
                        best = max(
                            (
                                candidate
                                for next_state, candidate in candidates
                                if next_state == highest
                            ),
                            key=lambda candidate: (
                                candidate.current_a
                                if candidate.kind == "charge"
                                else -1.0,
                                -candidate.cost_p,
                            ),
                        )
                        entry = (best, highest)
                if entry is None:
                    row.append(
                        PolicyCell(
                            slot=index,
                            state_index=state,
                            soc_percent=state * self.soc_step_percent,
                            action=None,
                            cost_to_go_p=_finite_or_none(
                                energy_layers[index][state]  # type: ignore[index]
                            ),
                            advantage_p=None,
                            second_best_p=None,
                            target_reachable=bool(
                                reachable_layers[index][state]  # type: ignore[index]
                            ),
                        )
                    )
                    continue

                template, next_state = entry
                future_policy, future_energy = self._future_values(
                    state,
                    template,
                    next_state,
                    policy_layers[index + 1],  # type: ignore[index]
                    energy_layers[index + 1],  # type: ignore[index]
                )
                comfort = self._template_comfort(
                    template,
                    state,
                    next_state,
                    horizon[index],
                )
                action = PolicyOption(
                    kind=template.kind,
                    current_a=template.current_a,
                    ac_power_kw=template.ac_power_kw,
                    soc_after=next_state * self.soc_step_percent,
                    immediate_cost_p=template.cost_p,
                    future_cost_p=future_energy,
                    total_cost_p=template.cost_p + future_energy,
                    policy_cost_p=(
                        template.cost_p
                        + comfort
                        + future_policy
                    ),
                    comfort_cost_p=comfort,
                    current_min_a=template.current_min_a,
                    current_max_a=template.current_max_a,
                    follow=template.follow,
                    floor_current_a=template.floor_current_a,
                    gate_w=template.gate_w,
                    stop_soc_percent=template.stop_soc_percent,
                    charge_fraction=template.charge_fraction,
                    charge_gate_w=template.charge_gate_w,
                    discharge_gate_w=template.discharge_gate_w,
                    charge_floor_current_a=template.charge_floor_current_a,
                    discharge_floor_current_a=template.discharge_floor_current_a,
                )

                second_best = second_layer[state]
                advantage = adv_layer[state]

                row.append(
                    PolicyCell(
                        slot=index,
                        state_index=state,
                        soc_percent=state * self.soc_step_percent,
                        action=action,
                        cost_to_go_p=_finite_or_none(
                            energy_layers[index][state]  # type: ignore[index]
                        ),
                        advantage_p=advantage,
                        second_best_p=second_best,
                        target_reachable=bool(
                            reachable_layers[index][state]  # type: ignore[index]
                        ),
                    )
                )
            cells.append(tuple(row))

        initial = self._clamp_state(
            int(round(initial_soc_percent / self.soc_step_percent))
        )
        relaxed_initial = not bool(reachable_layers[0][initial])  # type: ignore[index]
        total = energy_layers[0][initial]  # type: ignore[index]
        state = initial
        actions = []
        surety = (
            self._max_soc_actions(horizon, initial)
            if relaxed_initial and self.target_soc_percent is not None
            else None
        )
        if surety is not None:
            actions, state, total_cost = surety
            total = total_cost
        else:
            for index, slot in enumerate(horizon):
                entry = (choices[index] or [])[state]
                if entry is None:
                    break
                template, next_state = entry
                actions.append(
                    PlannerAction(
                        slot=(
                            slot.slot if slot.slot >= 0 else index
                        ),
                        start=slot.start,
                        kind=template.kind,
                        current_a=template.current_a,
                        ac_power_kw=template.ac_power_kw,
                        stored_kwh=template.stored_kwh,
                        soc_before=state * self.soc_step_percent,
                        soc_after=next_state * self.soc_step_percent,
                        cost_p=template.cost_p,
                        session=template.session,
                        current_min_a=template.current_min_a,
                        current_max_a=template.current_max_a,
                        follow=template.follow,
                        floor_current_a=template.floor_current_a,
                        horizon_index=slot.horizon_index,
                        stop_soc_percent=template.stop_soc_percent,
                        charge_fraction=template.charge_fraction,
                        gate_w=template.gate_w,
                        charge_gate_w=template.charge_gate_w,
                        discharge_gate_w=template.discharge_gate_w,
                        charge_floor_current_a=template.charge_floor_current_a,
                        discharge_floor_current_a=template.discharge_floor_current_a,
                    )
                )
                state = next_state

        comfort_cost = sum(
            self._soft_soc_penalty(
                int(round(action.soc_after / self.soc_step_percent)),
                horizon[index],
            )
            for index, action in enumerate(actions)
            if index < len(horizon)
        )
        return PolicyResult(
            slots=tuple(horizon),
            cells=tuple(cells),
            energy_values=tuple(
                layer for layer in energy_layers if layer is not None
            ),
            policy_values=tuple(
                layer for layer in policy_layers if layer is not None
            ),
            reachable_values=tuple(
                layer for layer in reachable_layers if layer is not None
            ),
            terminal_state=state,
            relaxed=relaxed_initial,
            initial_soc_percent=float(initial_soc_percent),
            actions=tuple(actions),
            final_soc=state * self.soc_step_percent,
            total_cost_p=(
                (float(total) if math.isfinite(total) else 0.0)
                + comfort_cost
            ),
            comfort_cost_p=comfort_cost,
        )

    def options(
        self,
        policy: PolicyResult,
        slot_index: int,
        state_index: int,
    ) -> tuple[PolicyOption, ...]:
        """Every feasible action at one policy cell, best first."""
        if not (0 <= slot_index < len(policy.slots)):
            return ()
        if not (0 <= state_index <= self._state_count):
            return ()
        slot = policy.slots[slot_index]
        raw_templates = self._cached_action_templates(slot)
        base_templates = self._templates_for_state(
            raw_templates, state_index
        )
        templates = self._with_charge_to(
            raw_templates, slot, state_index, base_templates
        )
        templates = self._with_discharge_to(
            slot, state_index, templates
        )
        if self.general_arcs:
            general_template = self._best_general_arc(
                slot,
                state_index,
                policy.policy_values[slot_index + 1],
                policy.energy_values[slot_index + 1],
            )
            if general_template is not None:
                templates = list(templates) + [general_template]
        options = []
        for template in templates:
            next_state = self._feasible_next_state(
                state_index, template
            )
            if next_state is None:
                continue
            future_policy, future_energy = self._future_values(
                state_index,
                template,
                next_state,
                policy.policy_values[slot_index + 1],
                policy.energy_values[slot_index + 1],
            )
            comfort = self._template_comfort(
                template,
                state_index,
                next_state,
                policy.slots[slot_index],
            )
            options.append(
                PolicyOption(
                    kind=template.kind,
                    current_a=template.current_a,
                    ac_power_kw=template.ac_power_kw,
                    soc_after=next_state * self.soc_step_percent,
                    immediate_cost_p=template.cost_p,
                    future_cost_p=future_energy,
                    total_cost_p=template.cost_p + future_energy,
                    policy_cost_p=(
                        template.cost_p + comfort + future_policy
                    ),
                    comfort_cost_p=comfort,
                    current_min_a=template.current_min_a,
                    current_max_a=template.current_max_a,
                    follow=template.follow,
                    floor_current_a=template.floor_current_a,
                    gate_w=template.gate_w,
                    stop_soc_percent=template.stop_soc_percent,
                    charge_fraction=template.charge_fraction,
                    charge_gate_w=template.charge_gate_w,
                    discharge_gate_w=template.discharge_gate_w,
                    charge_floor_current_a=template.charge_floor_current_a,
                    discharge_floor_current_a=template.discharge_floor_current_a,
                )
            )
        options.sort(key=lambda option: option.policy_cost_p)
        return tuple(options)

    def _target_state(self) -> int:
        if self.target_soc_percent is None:
            return 0
        return self._clamp_state(
            int(
                math.ceil(
                    self.target_soc_percent / self.soc_step_percent
                    - 1e-9
                )
            )
        )

    def _terminal_penalty(self, state: int) -> float:
        if self.target_soc_percent is None:
            return 0.0
        target = self._target_state()
        if state >= target:
            return 0.0
        return (
            target - state
        ) * TARGET_SHORTFALL_PENALTY_P_PER_STEP

    def _soft_soc_penalty(
        self, state: int, slot: Optional[PlannerSlot] = None
    ) -> float:
        """Linear comfort cost for ending a slot at *state*.

        The band is a preference, not a constraint.  Forced/session slots are
        exempt: an explicit energy session is allowed to use the hard limits.
        """
        if (
            self.soft_soc_floor_percent is None
            or self.soft_soc_ceiling_percent is None
        ):
            return 0.0
        if slot is not None and (
            slot.forced is not None or slot.session is not None
        ):
            return 0.0
        soc = state * self.soc_step_percent
        if soc < self.soft_soc_floor_percent:
            distance = self.soft_soc_floor_percent - soc
            penalty = self.soft_soc_low_penalty_p_per_percent * distance
        elif soc > self.soft_soc_ceiling_percent:
            distance = soc - self.soft_soc_ceiling_percent
            penalty = self.soft_soc_high_penalty_p_per_percent * distance
        else:
            return 0.0
        return min(penalty, self.soft_soc_max_penalty_p_per_slot)

    def _state_kwh(self, state: int) -> float:
        return (
            state * self.soc_step_percent / 100.0 * self.capacity_kwh
        )

    def _terminal_credit(self, state: int) -> float:
        """Value of energy left in the pack at the end of the horizon."""
        if self._terminal_credit_curve is not None:
            return self._terminal_credit_curve[state]
        if self.terminal_energy_value_p_per_kwh <= 0:
            return 0.0
        return self.terminal_energy_value_p_per_kwh * self._state_kwh(state)

    def _feasible_next_state(
        self, state: int, template: _ActionTemplate
    ) -> Optional[int]:
        """Apply the action masks and end-state bounds to one transition."""
        soc = state * self.soc_step_percent
        if (
            template.kind in ("charge", "general_charge")
            and soc >= self.charge_cap_percent - 1e-9
        ):
            return None
        if (
            template.kind in ("discharge", "general_discharge")
            and soc <= self.protection_floor_percent + 1e-9
        ):
            return None

        if self._state_energy_kwh is None:
            next_state = self._clamp_state(state + template.delta_steps)
        elif template.delta_steps > 0:
            next_state = self._state_after_stored_energy(
                state, abs(template.stored_kwh), 1
            )
        elif template.delta_steps < 0:
            next_state = self._state_after_stored_energy(
                state, abs(template.stored_kwh), -1
            )
        else:
            next_state = state
        next_soc = next_state * self.soc_step_percent
        if template.kind == "discharge":
            action_floor = (
                self.discharge_floor_percent
                if template.floor_percent is None
                else float(template.floor_percent)
            )
            if next_soc < action_floor - 1e-9:
                return None
        elif template.kind in (
            "follow_house_conservative",
            "follow_house_aggressive",
            "follow_house_floor_conservative",
            "follow_house_floor_aggressive",
            "follow_house_floor_balanced",
            "follow_bidirectional_conservative",
            "follow_bidirectional_aggressive",
            "general_charge",
            "general_discharge",
            "general_bidirectional",
        ):
            action_floor = self.discharge_floor_percent
            if template.floor_percent is not None:
                action_floor = max(
                    action_floor, float(template.floor_percent)
                )
            if next_soc < action_floor - 1e-9:
                return None
        if (
            template.kind in ("charge", "general_charge")
            and next_soc > self.charge_cap_percent + 1e-9
        ):
            if (
                self.max_charge_below_percent is None
                or soc >= self.max_charge_below_percent - 1e-9
            ):
                return None
            # Below the post-deadline target, charge at full power even if the
            # modelled slot would cross the cap.  The pack stops at the cap;
            # the plan should not select a weaker current merely to land just
            # underneath it.
            next_state = self._clamp_state(
                int(
                    math.floor(
                        self.charge_cap_percent
                        / self.soc_step_percent
                        + 1e-9
                    )
                )
            )
            next_soc = next_state * self.soc_step_percent
        if template.follow:
            if template.delta_steps > 0 and (
                next_soc > self.charge_cap_percent + 1e-9
            ):
                return None
        if (
            next_state == state
            and template.kind != "idle"
            and not template.follow
        ):
            return None
        if template.exogenous_steps:
            # The EV can be driven below the normal protection floor while it
            # is away, but the plan must still return with the pack at or above
            # the configured export/buffer floor.  Otherwise a discharge before
            # the trip could reserve nothing for the expected away energy.
            next_state = self._clamp_state(
                next_state + template.exogenous_steps
            )
            next_soc = next_state * self.soc_step_percent
            if next_soc < self.discharge_floor_percent - 1e-9:
                return None
        return next_state

    # -- action construction -------------------------------------------

    def _cached_action_templates(
        self, slot: PlannerSlot
    ) -> list[_ActionTemplate]:
        key = id(slot)
        entry = self._action_template_cache.get(key)
        if entry is not None and entry[0] is slot:
            return entry[1]
        templates = self._action_templates(slot)
        self._action_template_cache[key] = (slot, templates)
        return templates

    def _cached_plan_templates(
        self, slot: PlannerSlot
    ) -> list[_ActionTemplate]:
        key = id(slot)
        entry = self._plan_template_cache.get(key)
        if entry is not None and entry[0] is slot:
            return entry[1]
        templates = self._plan_templates(slot)
        self._plan_template_cache[key] = (slot, templates)
        return templates

    def _action_templates(self, slot: PlannerSlot) -> list[_ActionTemplate]:
        """Every action for a slot, carrying the slot's exogenous SoC change."""
        templates = self._base_action_templates(slot)
        steps = self._exogenous_steps(slot)
        if steps == 0:
            return templates
        return [
            replace(template, exogenous_steps=steps)
            for template in templates
        ]

    def _exogenous_steps(self, slot: PlannerSlot) -> int:
        """Whole SoC steps consumed by non-Wallbox activity in this slot."""
        delta = float(slot.exogenous_soc_delta_percent or 0.0)
        if delta == 0.0:
            return 0
        return int(round(delta / self.soc_step_percent))

    def _base_action_templates(
        self, slot: PlannerSlot
    ) -> list[_ActionTemplate]:
        idle = _ActionTemplate(
            kind="idle",
            current_a=0.0,
            ac_power_kw=0.0,
            stored_kwh=0.0,
            delta_soc=0.0,
            delta_steps=0,
            cost_p=self._grid_cost(slot, 0.0, 0.0),
            session=slot.session,
        )

        forced = (slot.forced or "").lower()
        if forced == "idle":
            return [idle]
        if forced == "charge_max":
            current = self._max_integer_current(slot.max_charge_current_a)
            if current is None:
                return [idle]
            return [self._template_for_current(slot, current, charge=True)]
        if forced == "discharge_max":
            current = self._max_integer_current(
                slot.max_discharge_current_a
            )
            if current is None:
                return [idle]
            template = self._template_for_current(
                slot, current, charge=False
            )
            # Supplier grid-support sessions may use the hard protection
            # floor; ordinary fixed discharge stops at the export floor.
            return [
                replace(
                    template,
                    floor_percent=self.protection_floor_percent,
                )
            ]
        if forced:
            raise ValueError(f"Unknown forced action: {slot.forced}")

        templates = [idle] + self._integer_templates(slot)
        if self.general_arcs:
            # The unified conditional arc is built per state in the Bellman
            # pass, where the next-layer SoC gradient is known.
            return templates
        if slot.follow_conservative_gate_w is not None:
            template = self._follow_house_template(
                slot,
                gate_w=slot.follow_conservative_gate_w,
                aggressive=False,
                floor_percent=slot.follow_conservative_floor_percent,
                kind="follow_house_conservative",
            )
            if template is not None:
                templates.append(template)
        if slot.follow_aggressive_gate_w is not None:
            template = self._follow_house_template(
                slot,
                gate_w=slot.follow_aggressive_gate_w,
                aggressive=True,
                floor_percent=slot.follow_aggressive_floor_percent,
                kind="follow_house_aggressive",
            )
            if template is not None:
                templates.append(template)
        for floor_a, cons_gate, aggr_gate in slot.follow_hybrid_floors:
            # A floor at the discharge limit has no follow headroom: it is
            # just a fixed discharge, which the DP already has.  Generating
            # the hybrid arc would add a conditional duplicate with a
            # meaningless gate.
            if float(floor_a) >= float(slot.max_discharge_current_a) - 1e-9:
                continue
            if cons_gate is not None:
                template = self._follow_house_template(
                    slot,
                    gate_w=cons_gate,
                    aggressive=False,
                    floor_percent=slot.follow_conservative_floor_percent,
                    kind="follow_house_floor_conservative",
                    floor_current_a=floor_a,
                )
                if template is not None:
                    templates.append(template)
            if aggr_gate is not None:
                template = self._follow_house_template(
                    slot,
                    gate_w=aggr_gate,
                    aggressive=True,
                    floor_percent=slot.follow_aggressive_floor_percent,
                    kind="follow_house_floor_aggressive",
                    floor_current_a=floor_a,
                )
                if template is not None:
                    templates.append(template)
        for floor_a, balanced_gate in slot.follow_hybrid_balanced_floors:
            if float(floor_a) >= float(slot.max_discharge_current_a) - 1e-9:
                continue
            if balanced_gate is not None:
                template = self._follow_house_template(
                    slot,
                    gate_w=balanced_gate,
                    aggressive=False,
                    floor_percent=slot.follow_conservative_floor_percent,
                    kind="follow_house_floor_balanced",
                    floor_current_a=floor_a,
                    bias_a=0.0,
                )
                if template is not None:
                    templates.append(template)
        for kind, aggressive in (
            ("follow_bidirectional_conservative", False),
            ("follow_bidirectional_aggressive", True),
        ):
            template = self._follow_bidirectional_template(
                slot,
                aggressive=aggressive,
                kind=kind,
            )
            if template is not None:
                templates.append(template)
        solar = self._follow_solar_template(slot)
        if solar is not None:
            templates.append(solar)
        if self.house_follow_thresholds:
            templates.extend(
                self._house_follow_threshold_templates(slot)
            )
        return templates

    def _house_follow_threshold_templates(
        self, slot: PlannerSlot
    ) -> list[_ActionTemplate]:
        """Threshold-gated house-follow arcs for each reachable integer current.

        The base follow arc starts at the minimum current as soon as the gate
        is crossed, which forces that minimum output even when the actual
        house import is smaller.  These variants set the gate at each whole
        amp threshold instead, so the DP can choose to idle below (say) 4 A
        and cover only the higher-load outcomes.  Each variant still follows
        the load above its gate, so one arc covers every higher current up to
        the slot maximum.
        """
        if slot.forced:
            return []
        samples = slot.load_samples or ((slot.load_kw, 1.0),)
        max_load_w = max(
            (
                max(0.0, float(load_kw)) * 1000.0
                for load_kw, weight in samples
                if weight > 0
            ),
            default=0.0,
        )
        if max_load_w <= 0:
            return []
        minimum = int(math.ceil(self.min_current_a - 1e-9))
        maximum = min(
            int(math.floor(float(slot.max_discharge_current_a) + 1e-9)),
            int(math.floor(max_load_w / self.voltage_v + 1e-9)),
        )
        if maximum < minimum:
            return []
        variants: list[_ActionTemplate] = []
        for kind, aggressive, base_gate, floor_percent in (
            (
                "follow_house_conservative",
                False,
                slot.follow_conservative_gate_w,
                slot.follow_conservative_floor_percent,
            ),
            (
                "follow_house_aggressive",
                True,
                slot.follow_aggressive_gate_w,
                slot.follow_aggressive_floor_percent,
            ),
        ):
            if base_gate is None or float(base_gate) >= 1e8:
                continue
            for current in range(minimum, maximum + 1):
                gate_w = float(current) * self.voltage_v
                if gate_w <= float(base_gate) + 1e-6:
                    continue
                template = self._follow_house_template(
                    slot,
                    gate_w=gate_w,
                    aggressive=aggressive,
                    floor_percent=floor_percent,
                    kind=kind,
                )
                if template is not None:
                    variants.append(template)
        for kind, aggressive, base_gate in (
            (
                "follow_bidirectional_conservative",
                False,
                slot.follow_conservative_gate_w,
            ),
            (
                "follow_bidirectional_aggressive",
                True,
                slot.follow_aggressive_gate_w,
            ),
        ):
            if base_gate is None or float(base_gate) >= 1e8:
                continue
            for current in range(minimum, maximum + 1):
                gate_w = float(current) * self.voltage_v
                if gate_w <= float(base_gate) + 1e-6:
                    continue
                template = self._follow_bidirectional_template(
                    slot,
                    aggressive=aggressive,
                    kind=kind,
                    gate_w=gate_w,
                )
                if template is not None:
                    variants.append(template)
        return variants

    def _position_after_delta(
        self,
        state: int,
        delta_kwh: float,
        exogenous_steps: int = 0,
    ) -> float:
        """Fractional post-slot state after a signed DC energy change."""
        position = self._fractional_position_for_delta(state, delta_kwh)
        if exogenous_steps:
            position = max(
                0.0,
                min(
                    float(self._state_count),
                    position + float(exogenous_steps),
                ),
            )
        return position

    def _soft_soc_penalty_at_position(
        self,
        position: float,
        slot: Optional[PlannerSlot] = None,
    ) -> float:
        """Interpolated comfort penalty at a fractional SoC position."""
        if position <= 0.0:
            return self._soft_soc_penalty(0, slot)
        if position >= float(self._state_count):
            return self._soft_soc_penalty(self._state_count, slot)
        lower = int(math.floor(position))
        upper = lower + 1
        fraction = position - lower
        return (
            self._soft_soc_penalty(lower, slot) * (1.0 - fraction)
            + self._soft_soc_penalty(upper, slot) * fraction
        )

    def _template_comfort(
        self,
        template: _ActionTemplate,
        state: int,
        next_state: int,
        slot: PlannerSlot,
    ) -> float:
        """Immediate comfort penalty for *template* ending the slot."""
        if template.comfort_from_outcomes and template.outcomes:
            total_weight = sum(
                weight for weight, _delta in template.outcomes
            )
            if total_weight > 0.0:
                return sum(
                    weight
                    * self._soft_soc_penalty_at_position(
                        self._position_after_delta(
                            state,
                            delta,
                            template.exogenous_steps,
                        ),
                        slot,
                    )
                    for weight, delta in template.outcomes
                ) / total_weight
        return self._soft_soc_penalty(next_state, slot)

    def _general_slot_data(self, slot: PlannerSlot):
        """Precompute current-bin contributions for the general arc.

        For each side, bins are grouped by the integer current required by
        the load/surplus.  The data also precomputes, for every possible floor
        current, the grid-cost delta of forcing that floor on each lower bin.
        That lets the Bellman pass evaluate gate/floor combinations without
        rebuilding sample costs.
        """
        key = id(slot)
        entry = self._general_slot_cache.get(key)
        if entry is not None and entry[0] is slot:
            return entry[1]
        samples = slot.load_samples or ((slot.load_kw, 1.0),)
        total_weight = sum(float(weight) for _kw, weight in samples)
        idle_cost = self._grid_cost(slot, 0.0, 0.0)
        minimum = int(math.ceil(self.min_current_a - 1e-9))

        def build_side(charge: bool) -> dict:
            maximum = int(
                math.floor(
                    float(
                        slot.max_charge_current_a
                        if charge
                        else slot.max_discharge_current_a
                    )
                    + 1e-9
                )
            )
            if maximum < minimum:
                return {
                    "bins": {},
                    "floors": {},
                    "minimum": minimum,
                    "maximum": maximum,
                }

            def current_terms(current: int):
                ac_kw, efficiency = self._current_curve(
                    float(current), charge=charge
                )
                signed_ac = ac_kw if charge else -ac_kw
                stored = (
                    ac_kw * SLOT_HOURS * efficiency
                    if charge
                    else ac_kw * SLOT_HOURS / max(efficiency, 1e-9)
                )
                delta = stored if charge else -stored
                signed_current = (
                    float(current) if charge else -float(current)
                )
                return signed_ac, delta, signed_current

            grouped: dict[int, list[tuple[float, float]]] = {}
            for load_kw, weight in samples:
                weight = float(weight)
                if weight <= 0.0:
                    continue
                load_kw = float(load_kw)
                if charge:
                    if load_kw >= 0.0:
                        continue
                    source_w = -load_kw * 1000.0
                else:
                    if load_kw <= 0.0:
                        continue
                    source_w = load_kw * 1000.0
                raw = int(
                    math.floor(max(0.0, source_w) / self.voltage_v)
                )
                bin_key = min(raw, maximum)
                grouped.setdefault(bin_key, []).append(
                    (load_kw, weight)
                )

            bins: dict[int, _GeneralBin] = {}
            for bin_key, group in grouped.items():
                current = max(minimum, min(maximum, bin_key))
                signed_ac, delta, signed_current = current_terms(current)
                weight_sum = sum(weight for _load, weight in group)
                grid_delta = sum(
                    weight
                    * (
                        self._grid_energy_cost_at(
                            slot, load_kw, signed_ac
                        )
                        - self._grid_energy_cost_at(
                            slot, load_kw, 0.0
                        )
                    )
                    for load_kw, weight in group
                )
                bins[bin_key] = _GeneralBin(
                    key=bin_key,
                    weight=weight_sum,
                    grid_delta_p=grid_delta,
                    delta_kwh=delta,
                    signed_current_a=signed_current,
                    signed_ac_kw=signed_ac,
                )

            floors: dict[int, dict] = {}
            for floor in range(minimum, maximum + 1):
                signed_ac, delta, signed_current = current_terms(floor)
                forced_grid: dict[int, float] = {}
                for bin_key, group in grouped.items():
                    if bin_key >= floor:
                        continue
                    forced_grid[bin_key] = sum(
                        weight
                        * (
                            self._grid_energy_cost_at(
                                slot, load_kw, signed_ac
                            )
                            - self._grid_energy_cost_at(
                                slot, load_kw, 0.0
                            )
                        )
                        for load_kw, weight in group
                    )
                floors[floor] = {
                    "delta_kwh": delta,
                    "signed_current_a": signed_current,
                    "signed_ac_kw": signed_ac,
                    "forced_grid": forced_grid,
                }
            return {
                "bins": bins,
                "floors": floors,
                "minimum": minimum,
                "maximum": maximum,
            }

        data = (
            build_side(True),
            build_side(False),
            idle_cost,
            total_weight,
        )
        self._general_slot_cache[key] = (slot, data)
        return data

    def _best_general_arc(
        self,
        slot: PlannerSlot,
        state: int,
        policy_next: Sequence[float],
        energy_next: Sequence[float],
    ) -> Optional[_ActionTemplate]:
        """Best threshold/floor-gated charge/discharge arc at one state.

        For each side the solver evaluates both the activation threshold and
        the integer current floor.  A floor higher than the load-required
        current forces a partial export (or import) and is useful when the
        future value gradient makes a higher-efficiency intermediate current
        optimal.  Each floor/threshold combination is scored exactly from its
        resulting fractional states.
        """
        if slot.forced:
            return None
        soc = state * self.soc_step_percent
        if (
            self.max_charge_below_percent is not None
            and soc < self.max_charge_below_percent - 1e-9
        ):
            return None
        (
            charge_data,
            discharge_data,
            idle_cost,
            total_weight,
        ) = self._general_slot_data(slot)
        if total_weight <= 0.0:
            return None
        charge_allowed = soc < self.charge_cap_percent - 1e-9
        discharge_allowed = soc > self.discharge_floor_percent + 1e-9
        if not charge_allowed and not discharge_allowed:
            return None
        exogenous_steps = self._exogenous_steps(slot)
        value_state = float(policy_next[state])
        soft_state = self._soft_soc_penalty(state, slot)

        def choose(side_data: dict, allowed: bool):
            bins = side_data["bins"]
            floors = side_data["floors"]
            if not allowed or not bins or not floors:
                return None
            minimum = int(side_data["minimum"])
            maximum = int(side_data["maximum"])

            def contribution(
                grid_delta: float,
                delta_kwh: float,
                weight: float,
                *,
                position: Optional[float] = None,
            ) -> float:
                if position is None:
                    position = self._position_after_delta(
                        state, delta_kwh, exogenous_steps
                    )
                future_value = self._value_at_position(
                    policy_next, position
                )
                future_soft = self._soft_soc_penalty_at_position(
                    position, slot
                )
                degradation = (
                    weight
                    * abs(delta_kwh)
                    * self.degradation_p_per_kwh
                )
                return (
                    grid_delta
                    + degradation
                    + weight * (future_value - value_state)
                    + weight * (future_soft - soft_state)
                )

            base_contribution: dict[int, float] = {}
            for bin_key, item in bins.items():
                base_contribution[bin_key] = contribution(
                    item.grid_delta_p,
                    item.delta_kwh,
                    item.weight,
                )
            base_suffix = [0.0] * (maximum + 2)
            running = 0.0
            for threshold in range(maximum, -1, -1):
                running += base_contribution.get(threshold, 0.0)
                base_suffix[threshold] = running

            best_delta = 0.0
            best_floor: Optional[int] = None
            best_gate: Optional[int] = None
            present_low = sorted(bins)
            for floor in range(minimum, maximum + 1):
                floor_info = floors.get(floor)
                if floor_info is None:
                    continue
                delta_floor = floor_info["delta_kwh"]
                floor_position = self._position_after_delta(
                    state, delta_floor, exogenous_steps
                )
                floor_future = self._value_at_position(
                    policy_next, floor_position
                )
                floor_soft = self._soft_soc_penalty_at_position(
                    floor_position, slot
                )
                floor_constant = (
                    abs(delta_floor)
                    * self.degradation_p_per_kwh
                    + (floor_future - value_state)
                    + (floor_soft - soft_state)
                )
                running = (
                    base_suffix[floor] if floor <= maximum else 0.0
                )
                if running < best_delta - 1e-12:
                    best_delta = running
                    best_floor = floor
                    best_gate = floor
                for bin_key in reversed(present_low):
                    if bin_key >= floor:
                        continue
                    item = bins[bin_key]
                    forced_grid = floor_info["forced_grid"].get(
                        bin_key, 0.0
                    )
                    running += forced_grid + (
                        item.weight * floor_constant
                    )
                    if running < best_delta - 1e-12:
                        best_delta = running
                        best_floor = floor
                        best_gate = bin_key
            if best_floor is None or best_gate is None:
                return None
            floor_info = floors[best_floor]
            active: list[dict] = []
            for bin_key in sorted(bins):
                if bin_key >= best_floor:
                    item = bins[bin_key]
                    active.append(
                        {
                            "weight": item.weight,
                            "delta_kwh": item.delta_kwh,
                            "grid_delta_p": item.grid_delta_p,
                            "signed_current_a": item.signed_current_a,
                            "signed_ac_kw": item.signed_ac_kw,
                        }
                    )
            low_keys = [
                bin_key
                for bin_key in bins
                if best_gate <= bin_key < best_floor
            ]
            if low_keys:
                low_weight = sum(
                    bins[bin_key].weight for bin_key in low_keys
                )
                low_grid = sum(
                    floor_info["forced_grid"].get(bin_key, 0.0)
                    for bin_key in low_keys
                )
                active.append(
                    {
                        "weight": low_weight,
                        "delta_kwh": floor_info["delta_kwh"],
                        "grid_delta_p": low_grid,
                        "signed_current_a": floor_info[
                            "signed_current_a"
                        ],
                        "signed_ac_kw": floor_info["signed_ac_kw"],
                    }
                )
            return {
                "gate_key": best_gate,
                "floor_current_a": float(best_floor),
                "active": active,
            }

        charge_pick = choose(charge_data, charge_allowed)
        discharge_pick = choose(discharge_data, discharge_allowed)
        if charge_pick is None and discharge_pick is None:
            return None
        active: list[dict] = []
        if charge_pick is not None:
            active.extend(charge_pick["active"])
        if discharge_pick is not None:
            active.extend(discharge_pick["active"])
        if not active:
            return None
        active_weight = sum(item["weight"] for item in active)
        net_stored = sum(
            item["weight"] * item["delta_kwh"] for item in active
        )
        delta_soc = net_stored / self.capacity_kwh * 100.0
        steps = int(round(delta_soc / self.soc_step_percent))
        degradation = (
            sum(
                item["weight"] * abs(item["delta_kwh"])
                for item in active
            )
            * self.degradation_p_per_kwh
        )
        cost_p = (
            idle_cost
            + sum(item["grid_delta_p"] for item in active)
            + degradation
        )
        outcomes = [
            (item["weight"], item["delta_kwh"]) for item in active
        ]
        remaining_weight = total_weight - active_weight
        if remaining_weight > 1e-12:
            outcomes.append((remaining_weight, 0.0))
        if charge_pick is not None and discharge_pick is not None:
            kind = "general_bidirectional"
        elif charge_pick is not None:
            kind = "general_charge"
        else:
            kind = "general_discharge"
        charge_gate_w = (
            None
            if charge_pick is None
            else float(charge_pick["gate_key"]) * self.voltage_v
        )
        discharge_gate_w = (
            None
            if discharge_pick is None
            else float(discharge_pick["gate_key"]) * self.voltage_v
        )
        charge_floor = (
            None
            if charge_pick is None
            else float(charge_pick["floor_current_a"])
        )
        discharge_floor = (
            None
            if discharge_pick is None
            else float(discharge_pick["floor_current_a"])
        )
        average_current = (
            sum(
                item["weight"] * item["signed_current_a"]
                for item in active
            )
            / active_weight
        )
        average_ac = (
            sum(
                item["weight"] * item["signed_ac_kw"]
                for item in active
            )
            / total_weight
        )
        legacy_gate = (
            discharge_gate_w
            if kind == "general_discharge"
            else (
                charge_gate_w
                if kind == "general_charge"
                else None
            )
        )
        return _ActionTemplate(
            kind=kind,
            current_a=average_current,
            ac_power_kw=average_ac,
            stored_kwh=net_stored,
            delta_soc=steps * self.soc_step_percent,
            delta_steps=steps,
            cost_p=cost_p,
            session=slot.session,
            current_min_a=min(
                item["signed_current_a"] for item in active
            ),
            current_max_a=max(
                item["signed_current_a"] for item in active
            ),
            follow=True,
            gate_w=legacy_gate,
            outcomes=tuple(outcomes),
            charge_gate_w=charge_gate_w,
            discharge_gate_w=discharge_gate_w,
            charge_floor_current_a=charge_floor,
            discharge_floor_current_a=discharge_floor,
            comfort_from_outcomes=True,
            exogenous_steps=exogenous_steps,
        )

    def _plan_templates(self, slot: PlannerSlot) -> list[_ActionTemplate]:
        """Templates used by the DP passes, with dominated fixed currents gone."""
        templates = self._cached_action_templates(slot)
        if self.max_charge_below_percent is not None:
            # Surety below the target needs the full current even when a
            # cheaper action lands on the same SoC step.  Do not dedupe here;
            # above the target the extra options are still dominated because
            # they reach the same state at a higher cost.
            return templates
        return self._dedupe_fixed_templates(templates)

    @staticmethod
    def _dedupe_fixed_templates(
        templates: list[_ActionTemplate],
    ) -> list[_ActionTemplate]:
        """Keep one fixed current for each SoC step.

        Two integer currents can round to the same state-grid step.  For
        charging, keep the highest current: it delivers more actual energy at
        at least as good efficiency while reaching the same modelled state.
        For discharging, keep the cheapest current.  Follow arcs are left
        alone: their kind and floor are part of the action, not just the
        resulting SoC.
        """
        seen: dict[tuple[str, int], int] = {}
        result: list[_ActionTemplate] = []
        for template in templates:
            if template.kind not in ("charge", "discharge"):
                result.append(template)
                continue
            key = (template.kind, template.delta_steps)
            index = seen.get(key)
            if index is None:
                seen[key] = len(result)
                result.append(template)
                continue
            existing = result[index]
            if template.kind == "charge":
                better = (
                    template.current_a > existing.current_a + 1e-12
                    or (
                        abs(template.current_a - existing.current_a)
                        <= 1e-12
                        and template.cost_p < existing.cost_p - 1e-12
                    )
                )
            else:
                better = template.cost_p < existing.cost_p - 1e-12
            if better:
                result[index] = template
        return result

    def _state_band_thresholds(
        self, templates: list[_ActionTemplate]
    ) -> tuple[tuple[float, ...], tuple[float, ...]]:
        """Thresholds where the state-dependent template mask can change.

        The filtered list only changes when the state crosses a charge cap,
        a discharge floor, or the next-state bound of a bidirectional arc.
        Splitting on those points lets the caller cache the list per band
        instead of re-filtering all templates for every SoC.
        """
        lower = {
            float(self.discharge_floor_percent),
            float(self.protection_floor_percent),
        }
        upper = {float(self.charge_cap_percent)}
        for template in templates:
            if template.floor_percent is not None:
                lower.add(float(template.floor_percent))
            if template.kind.startswith("follow_bidirectional"):
                action_floor = float(self.discharge_floor_percent)
                if template.floor_percent is not None:
                    action_floor = max(
                        action_floor, float(template.floor_percent)
                    )
                lower.add(action_floor - template.delta_soc)
                upper.add(
                    float(self.charge_cap_percent) - template.delta_soc
                )
        return tuple(sorted(lower)), tuple(sorted(upper))

    @staticmethod
    def _state_band_key(
        soc_percent: float,
        lower: tuple[float, ...],
        upper: tuple[float, ...],
    ) -> tuple[tuple[bool, ...], tuple[bool, ...]]:
        return (
            tuple(
                soc_percent <= threshold + 1e-9 for threshold in lower
            ),
            tuple(
                soc_percent >= threshold - 1e-9 for threshold in upper
            ),
        )

    def _templates_for_state_cached(
        self,
        templates: list[_ActionTemplate],
        state: int,
        lower: tuple[float, ...],
        upper: tuple[float, ...],
        cache: dict,
    ) -> list[_ActionTemplate]:
        key = self._state_band_key(
            state * self.soc_step_percent, lower, upper
        )
        if self.max_charge_below_percent is not None:
            # The surety mask chooses the highest feasible current, which
            # changes as the state approaches the charge cap.  Cache each
            # below-target state separately; the normal bands are still safe
            # at and above the target.
            below_target = (
                state * self.soc_step_percent
                < self.max_charge_below_percent - 1e-9
            )
            key = (
                key,
                below_target,
                state if below_target else None,
            )
        if self._state_energy_kwh is not None:
            # Nonlinear capacity makes the next state state-dependent, so a
            # band's filtered template list is no longer reusable.
            key = (key, state)
        cached = cache.get(key)
        if cached is None:
            cached = self._templates_for_state(templates, state)
            cache[key] = cached
        return cached

    def _state_candidates_cached(
        self,
        templates: list[_ActionTemplate],
        slot: PlannerSlot,
        state: int,
        lower: tuple[float, ...],
        upper: tuple[float, ...],
        cache: dict,
    ) -> list[_ActionTemplate]:
        base = self._templates_for_state_cached(
            templates, state, lower, upper, cache
        )
        base = self._with_charge_to(templates, slot, state, base)
        return self._with_discharge_to(slot, state, base)

    def max_charge_gain_percent(self, slot: PlannerSlot) -> float:
        """Full-slot SoC gain at the maximum commandable charge current."""
        currents = self._currents(slot.max_charge_current_a)
        if not currents:
            return 0.0
        template = self._template_for_current(
            slot, float(currents[-1]), charge=True
        )
        return max(0.0, template.delta_soc)

    def _charge_to_slot_context(self, slot: PlannerSlot):
        """Cached per-slot constants for stop-at-SoC charge arcs."""
        key = id(slot)
        entry = self._charge_to_slot_cache.get(key)
        if entry is not None and entry[0] is slot:
            return entry[1]
        context = None
        if slot.forced is None:
            currents = self._currents(slot.max_charge_current_a)
            if currents:
                max_template = self._template_for_current(
                    slot, float(currents[-1]), charge=True
                )
                if (
                    max_template.delta_steps > 0
                    and max_template.stored_kwh > 0
                ):
                    samples = slot.load_samples or (
                        (slot.load_kw, 1.0),
                    )
                    ac_kw = float(max_template.ac_power_kw)
                    idle_cost = sum(
                        weight * self._grid_energy_cost_at(
                            slot, load_kw, 0.0
                        )
                        for load_kw, weight in samples
                    )
                    incremental_cost = sum(
                        weight * (
                            self._grid_energy_cost_at(
                                slot, load_kw, ac_kw
                            )
                            - self._grid_energy_cost_at(
                                slot, load_kw, 0.0
                            )
                        )
                        for load_kw, weight in samples
                    )
                    context = (
                        max_template,
                        idle_cost,
                        incremental_cost,
                    )
        self._charge_to_slot_cache[key] = (slot, context)
        return context

    def _charge_to_extras(
        self, slot: PlannerSlot, state: int
    ) -> list[_ActionTemplate]:
        """Cached stop-at-integer-SoC charge arcs for one slot/state."""
        slot_key = id(slot)
        entry = self._charge_to_state_cache.get(slot_key)
        if entry is None or entry[0] is not slot:
            states: dict = {}
            self._charge_to_state_cache[slot_key] = (slot, states)
        else:
            states = entry[1]
        if state in states:
            extras = states[state]
        else:
            context = self._charge_to_slot_context(slot)
            extras: list[_ActionTemplate] = []
            if context is not None:
                max_template, idle_cost, incremental_cost = context
                state_soc = state * self.soc_step_percent
                if state_soc < self.charge_cap_percent - 1e-9 and not (
                    self.max_charge_below_percent is not None
                    and state_soc < self.max_charge_below_percent - 1e-9
                ):
                    if self._state_energy_kwh is not None:
                        reachable_state = self._state_after_stored_energy(
                            state, max_template.stored_kwh, 1
                        )
                        max_reachable = (
                            reachable_state * self.soc_step_percent
                        )
                    else:
                        max_reachable = (
                            state_soc + max_template.delta_soc
                        )
                    first = int(math.floor(state_soc + 1e-9)) + 1
                    last = min(
                        int(self.charge_cap_percent + 1e-9),
                        int(math.ceil(max_reachable - 1e-9)) - 1,
                    )
                    for target in range(first, last + 1):
                        target_state = self._clamp_state(
                            int(round(target / self.soc_step_percent))
                        )
                        if target_state <= state:
                            continue
                        delta_soc = (
                            target_state * self.soc_step_percent
                            - state_soc
                        )
                        if delta_soc <= 1e-9:
                            continue
                        if self._state_energy_kwh is not None:
                            stored_kwh = (
                                self._energy_for_state(target_state)
                                - self._energy_for_state(state)
                            )
                        else:
                            stored_kwh = (
                                delta_soc / 100.0 * self.capacity_kwh
                            )
                        if stored_kwh <= 1e-9:
                            continue
                        fraction = (
                            stored_kwh / max_template.stored_kwh
                        )
                        if fraction <= 1e-9:
                            continue
                        fraction = min(1.0, fraction)
                        cost_p = (
                            idle_cost
                            + fraction * incremental_cost
                            + self.degradation_p_per_kwh * stored_kwh
                        )
                        extras.append(
                            _ActionTemplate(
                                kind="charge",
                                current_a=max_template.current_a,
                                ac_power_kw=max_template.ac_power_kw,
                                stored_kwh=stored_kwh,
                                delta_soc=delta_soc,
                                delta_steps=target_state - state,
                                cost_p=cost_p,
                                session=slot.session,
                                stop_soc_percent=float(target),
                                charge_fraction=fraction,
                            )
                        )
            states[state] = extras
        return extras

    def _with_charge_to(
        self,
        templates: list[_ActionTemplate],
        slot: PlannerSlot,
        state: int,
        base: list[_ActionTemplate],
    ) -> list[_ActionTemplate]:
        """Add stop-at-integer-SoC full-current charge arcs for one state.

        The arc charges at the slot's maximum current and stops once the
        target SoC is reached, possibly part-way through the slot.  Cost and
        stored energy are scaled by the fraction of the slot needed; the
        remaining part is idle.  A full-slot max-current arc is kept
        separately so a slot is never left partly unused merely because the
        next integer target is beyond its reach.
        """
        if not self.charge_to_integer_targets or slot.forced is not None:
            return base
        if not any(template.kind == "charge" for template in base):
            return base
        extras = self._charge_to_extras(slot, state)
        return base + extras if extras else base

    def _discharge_to_slot_context(self, slot: PlannerSlot):
        """Cached per-slot constants for stop-at-SoC discharge arcs."""
        key = id(slot)
        entry = self._discharge_to_slot_cache.get(key)
        if entry is not None and entry[0] is slot:
            return entry[1]
        context = None
        if slot.forced is None:
            currents = self._currents(slot.max_discharge_current_a)
            if currents:
                max_template = self._template_for_current(
                    slot, float(currents[-1]), charge=False
                )
                if (
                    max_template.delta_steps < 0
                    and max_template.stored_kwh > 0
                ):
                    samples = slot.load_samples or (
                        (slot.load_kw, 1.0),
                    )
                    idle_cost = sum(
                        weight * self._grid_energy_cost_at(
                            slot, load_kw, 0.0
                        )
                        for load_kw, weight in samples
                    )
                    incremental_cost = sum(
                        weight * (
                            self._grid_energy_cost_at(
                                slot,
                                load_kw,
                                max_template.ac_power_kw,
                            )
                            - self._grid_energy_cost_at(
                                slot, load_kw, 0.0
                            )
                        )
                        for load_kw, weight in samples
                    )
                    context = (
                        max_template,
                        idle_cost,
                        incremental_cost,
                    )
        self._discharge_to_slot_cache[key] = (slot, context)
        return context

    def _discharge_to_extras(
        self, slot: PlannerSlot, state: int
    ) -> list[_ActionTemplate]:
        """Stop-at-integer-SoC partial discharge arcs for one slot/state.

        Mirrors the charge stop targets: a full-current discharge can stop
        part-way through the slot at an integer SoC state above the discharge
        floor.  That gives the DP a partial final step instead of forcing it
        to choose between a full high-current slot and a lower full-slot
        current.
        """
        if not self.general_arcs:
            return []
        slot_key = id(slot)
        entry = self._discharge_to_state_cache.get(slot_key)
        if entry is None or entry[0] is not slot:
            states: dict = {}
            self._discharge_to_state_cache[slot_key] = (slot, states)
        else:
            states = entry[1]
        if state in states:
            return states[state]
        context = self._discharge_to_slot_context(slot)
        extras: list[_ActionTemplate] = []
        if context is not None:
            max_template, idle_cost, incremental_cost = context
            state_soc = state * self.soc_step_percent
            floor_soc = self.discharge_floor_percent
            if state_soc > floor_soc + 1e-9:
                if self._state_energy_kwh is not None:
                    reachable_state = self._state_after_stored_energy(
                        state, max_template.stored_kwh, -1
                    )
                    max_reachable = (
                        reachable_state * self.soc_step_percent
                    )
                else:
                    max_reachable = (
                        state_soc - abs(max_template.delta_soc)
                    )
                first = int(math.ceil(state_soc - 1e-9)) - 1
                last = max(
                    int(math.ceil(floor_soc - 1e-9)),
                    int(math.floor(max_reachable + 1e-9)),
                )
                for target in range(first, last - 1, -1):
                    target_soc = float(target)
                    if target_soc >= state_soc - 1e-9:
                        continue
                    if target_soc < floor_soc - 1e-9:
                        continue
                    if target_soc < max_reachable - 1e-9:
                        continue
                    target_state = self._clamp_state(
                        int(round(target_soc / self.soc_step_percent))
                    )
                    if target_state >= state:
                        continue
                    if self._state_energy_kwh is not None:
                        removed_kwh = (
                            self._energy_for_state(state)
                            - self._energy_for_state(target_state)
                        )
                    else:
                        removed_kwh = (
                            (state_soc - target_soc)
                            / 100.0
                            * self.capacity_kwh
                        )
                    if removed_kwh <= 1e-9:
                        continue
                    fraction = (
                        removed_kwh / max_template.stored_kwh
                    )
                    if fraction <= 1e-9 or fraction >= 1.0 - 1e-9:
                        continue
                    cost_p = (
                        idle_cost
                        + fraction * incremental_cost
                        + self.degradation_p_per_kwh * removed_kwh
                    )
                    extras.append(
                        _ActionTemplate(
                            kind="discharge",
                            current_a=max_template.current_a,
                            ac_power_kw=max_template.ac_power_kw,
                            stored_kwh=removed_kwh,
                            delta_soc=target_soc - state_soc,
                            delta_steps=target_state - state,
                            cost_p=cost_p,
                            session=slot.session,
                            stop_soc_percent=target_soc,
                            charge_fraction=fraction,
                        )
                    )
        states[state] = extras
        return extras

    def _with_discharge_to(
        self,
        slot: PlannerSlot,
        state: int,
        base: list[_ActionTemplate],
    ) -> list[_ActionTemplate]:
        if not self.general_arcs or slot.forced is not None:
            return base
        extras = self._discharge_to_extras(slot, state)
        return base + extras if extras else base

    def _templates_for_state(
        self,
        templates: list[_ActionTemplate],
        state: int,
    ) -> list[_ActionTemplate]:
        """Remove arcs that cannot move in their own direction at this SoC.

        Unidirectional and bidirectional follow arcs are kept together: a
        feasible bidirectional arc may exist only because of a tiny hedge
        probability and does not necessarily dominate the one-direction arc.
        The DP compares their full expected values instead.

        Charging at the cap and discharging at or below the floor are
        impossible by construction.
        """
        soc = state * self.soc_step_percent
        if (
            self.max_charge_below_percent is not None
            and soc < self.max_charge_below_percent - 1e-9
        ):
            # Below the target, surety is the only objective: use the highest
            # current that is actually feasible from this state.  Forced
            # idle/discharge sessions have no charge template and fall
            # through to their normal handling.
            charges = [
                template
                for template in templates
                if template.kind == "charge"
                and self._feasible_next_state(state, template) is not None
            ]
            if charges:
                max_current = max(
                    template.current_a for template in charges
                )
                return [
                    template
                    for template in charges
                    if abs(template.current_a - max_current) <= 1e-9
                ]
        charge_blocked = soc >= self.charge_cap_percent - 1e-9
        masked: list[_ActionTemplate] = []
        for template in templates:
            kind = template.kind
            if charge_blocked:
                if kind in ("charge", "follow_solar"):
                    continue
                if (
                    kind.startswith("follow_bidirectional")
                    and template.delta_steps > 0
                ):
                    continue
            if template.delta_steps <= 0:
                if kind == "discharge":
                    action_floor = (
                        self.discharge_floor_percent
                        if template.floor_percent is None
                        else float(template.floor_percent)
                    )
                elif kind.startswith(
                    ("follow_house", "follow_bidirectional")
                ):
                    action_floor = self.discharge_floor_percent
                    if template.floor_percent is not None:
                        action_floor = max(
                            action_floor, float(template.floor_percent)
                        )
                else:
                    action_floor = None
                if action_floor is not None and soc <= action_floor + 1e-9:
                    continue
            masked.append(template)
        templates = masked

        # Keep unidirectional follow arcs alongside a feasible bidirectional
        # arc.  A tiny synthetic hedge can make the bidirectional arc exist
        # without making it dominant, and the DP should compare every
        # feasible arc rather than discarding one by kind alone.
        return masked

    def _follow_house_template(
        self,
        slot: PlannerSlot,
        *,
        gate_w: Optional[float],
        aggressive: bool,
        floor_percent: Optional[float],
        kind: str,
        floor_current_a: Optional[float] = None,
        bias_a: Optional[float] = None,
    ) -> Optional[_ActionTemplate]:
        samples = slot.load_samples or ((slot.load_kw, 1.0),)
        # A hybrid floor is unconditional when the caller asks for the
        # fixed-floor-plus-follow variant: the floor always discharges, and
        # the current only rises above it as the house load rises.  Pure
        # follow arcs still need an activation gate.
        unconditional = bool(
            self.hybrid_unconditional and floor_current_a is not None
        )
        if not unconditional and (gate_w is None or gate_w >= 1e8):
            return None
        floor_a = (
            self.min_current_a
            if floor_current_a is None
            else float(floor_current_a)
        )
        minimum = int(
            math.ceil(max(self.min_current_a, floor_a) - 1e-9)
        )
        maximum = int(math.floor(slot.max_discharge_current_a + 1e-9))
        if maximum < minimum:
            return None

        expected_cost = 0.0
        net_stored = 0.0
        gross_stored = 0.0
        signed_ac = 0.0
        currents = []
        outcome_weights: dict[float, float] = {}
        for load_kw, weight in samples:
            load_w = float(load_kw) * 1000.0
            if not unconditional:
                load_w = max(0.0, load_w)
                if load_w <= 0 or load_w + 1e-9 < gate_w:
                    expected_cost += weight * self._grid_energy_cost_at(
                        slot, load_kw, 0.0
                    )
                    outcome_weights[0.0] = (
                        outcome_weights.get(0.0, 0.0) + weight
                    )
                    continue
            raw = load_w / self.voltage_v
            if bias_a is not None and abs(float(bias_a)) < 1e-9:
                current = int(round(raw))
            elif aggressive:
                raw += AGGRESSIVE_DISCHARGE_BIAS_A
                current = int(round(raw))
            else:
                current = int(math.floor(raw))
            current = max(minimum, min(maximum, current))
            ac_kw, efficiency = self._current_curve(
                current, charge=False
            )
            stored = ac_kw * SLOT_HOURS / max(efficiency, 1e-9)
            expected_cost += weight * self._grid_energy_cost_at(
                slot, load_kw, -ac_kw
            )
            net_stored += weight * stored
            gross_stored += weight * stored
            signed_ac -= weight * ac_kw
            currents.append(current)
            delta = -stored
            outcome_weights[delta] = (
                outcome_weights.get(delta, 0.0) + weight
            )

        if not currents:
            return None
        delta_soc = -net_stored / self.capacity_kwh * 100.0
        steps = int(round(delta_soc / self.soc_step_percent))
        return _ActionTemplate(
            kind=kind,
            current_a=sum(currents) / len(currents),
            ac_power_kw=signed_ac,
            stored_kwh=net_stored,
            delta_soc=steps * self.soc_step_percent,
            delta_steps=steps,
            cost_p=(
                expected_cost
                + self.degradation_p_per_kwh * gross_stored
                + (
                    self.hybrid_penalty_p
                    if floor_current_a is not None
                    else 0.0
                )
            ),
            session=slot.session,
            current_min_a=float(min(currents)),
            current_max_a=float(max(currents)),
            floor_percent=floor_percent,
            follow=True,
            floor_current_a=floor_current_a,
            gate_w=None if unconditional else gate_w,
            outcomes=tuple(
                (float(weight), float(delta))
                for delta, weight in sorted(outcome_weights.items())
            ),
        )

    def _follow_bidirectional_template(
        self,
        slot: PlannerSlot,
        *,
        aggressive: bool,
        kind: str,
        gate_w: Optional[float] = None,
    ) -> Optional[_ActionTemplate]:
        """One arc that follows both solar surplus and house demand.

        Each load sample is handled independently: charge when it has a
        usable surplus, discharge when it reaches the house gate, otherwise
        idle.  The weighted outcomes are retained so the DP can average the
        future value at each resulting SoC rather than at a single rounded
        mean transition.
        """
        samples = slot.load_samples or ((slot.load_kw, 1.0),)
        minimum = int(math.ceil(self.min_current_a - 1e-9))
        max_charge = int(math.floor(slot.max_charge_current_a + 1e-9))
        max_discharge = int(math.floor(slot.max_discharge_current_a + 1e-9))
        if gate_w is None:
            gate_w = (
                slot.follow_aggressive_gate_w
                if aggressive
                else slot.follow_conservative_gate_w
            )
        floor_percent = (
            slot.follow_aggressive_floor_percent
            if aggressive
            else slot.follow_conservative_floor_percent
        )

        expected_cost = 0.0
        net_stored = 0.0
        gross_stored = 0.0
        signed_ac = 0.0
        currents: list[int] = []
        charged = False
        discharged = False
        outcome_weights: dict[float, float] = {}

        for load_kw, weight in samples:
            load_kw = float(load_kw)
            if load_kw < 0:
                surplus_w = -load_kw * 1000.0
                current = int(math.floor(surplus_w / self.voltage_v))
                if current < minimum or max_charge < minimum:
                    expected_cost += weight * self._grid_energy_cost_at(
                        slot, load_kw, 0.0
                    )
                    outcome_weights[0.0] = (
                        outcome_weights.get(0.0, 0.0) + weight
                    )
                    continue
                current = min(max_charge, current)
                ac_kw, efficiency = self._current_curve(
                    current, charge=True
                )
                stored = ac_kw * SLOT_HOURS * efficiency
                expected_cost += weight * self._grid_energy_cost_at(
                    slot, load_kw, ac_kw
                )
                net_stored += weight * stored
                gross_stored += weight * stored
                signed_ac += weight * ac_kw
                currents.append(current)
                charged = True
                outcome_weights[stored] = (
                    outcome_weights.get(stored, 0.0) + weight
                )
                continue

            load_w = max(0.0, load_kw * 1000.0)
            if (
                gate_w is None
                or gate_w >= 1e8
                or load_w + 1e-9 < gate_w
                or max_discharge < minimum
            ):
                expected_cost += weight * self._grid_energy_cost_at(
                    slot, load_kw, 0.0
                )
                outcome_weights[0.0] = (
                    outcome_weights.get(0.0, 0.0) + weight
                )
                continue

            raw = load_w / self.voltage_v
            if aggressive:
                raw += AGGRESSIVE_DISCHARGE_BIAS_A
                current = int(round(raw))
            else:
                current = int(math.floor(raw))
            current = max(minimum, min(max_discharge, current))
            ac_kw, efficiency = self._current_curve(
                current, charge=False
            )
            stored = ac_kw * SLOT_HOURS / max(efficiency, 1e-9)
            expected_cost += weight * self._grid_energy_cost_at(
                slot, load_kw, -ac_kw
            )
            net_stored -= weight * stored
            gross_stored += weight * stored
            signed_ac -= weight * ac_kw
            currents.append(-current)
            discharged = True
            delta = -stored
            outcome_weights[delta] = (
                outcome_weights.get(delta, 0.0) + weight
            )

        if not (charged and discharged):
            return None

        delta_soc = net_stored / self.capacity_kwh * 100.0
        steps = int(round(delta_soc / self.soc_step_percent))
        return _ActionTemplate(
            kind=kind,
            current_a=sum(currents) / len(currents),
            ac_power_kw=signed_ac,
            stored_kwh=net_stored,
            delta_soc=steps * self.soc_step_percent,
            delta_steps=steps,
            cost_p=(
                expected_cost
                + self.degradation_p_per_kwh * gross_stored
            ),
            session=slot.session,
            current_min_a=float(min(currents)),
            current_max_a=float(max(currents)),
            floor_percent=floor_percent,
            follow=True,
            gate_w=gate_w,
            outcomes=tuple(
                (float(weight), float(delta))
                for delta, weight in sorted(outcome_weights.items())
            ),
        )

    def _follow_solar_template(
        self, slot: PlannerSlot
    ) -> Optional[_ActionTemplate]:
        samples = slot.load_samples or ((slot.load_kw, 1.0),)
        minimum = int(math.ceil(self.min_current_a - 1e-9))
        maximum = int(math.floor(slot.max_charge_current_a + 1e-9))
        if maximum < minimum:
            return None

        expected_cost = 0.0
        net_stored = 0.0
        gross_stored = 0.0
        signed_ac = 0.0
        currents = []
        outcome_weights: dict[float, float] = {}
        for load_kw, weight in samples:
            if load_kw >= 0:
                expected_cost += weight * self._grid_energy_cost_at(
                    slot, load_kw, 0.0
                )
                outcome_weights[0.0] = (
                    outcome_weights.get(0.0, 0.0) + weight
                )
                continue
            surplus_w = -float(load_kw) * 1000.0
            current = int(math.floor(surplus_w / self.voltage_v))
            if current < minimum:
                expected_cost += weight * self._grid_energy_cost_at(
                    slot, load_kw, 0.0
                )
                outcome_weights[0.0] = (
                    outcome_weights.get(0.0, 0.0) + weight
                )
                continue
            current = min(maximum, current)
            ac_kw, efficiency = self._current_curve(
                current, charge=True
            )
            stored = ac_kw * SLOT_HOURS * efficiency
            expected_cost += weight * self._grid_energy_cost_at(
                slot, load_kw, ac_kw
            )
            net_stored += weight * stored
            gross_stored += weight * stored
            signed_ac += weight * ac_kw
            currents.append(current)
            outcome_weights[stored] = (
                outcome_weights.get(stored, 0.0) + weight
            )

        if not currents:
            return None
        delta_soc = net_stored / self.capacity_kwh * 100.0
        steps = int(round(delta_soc / self.soc_step_percent))
        return _ActionTemplate(
            kind="follow_solar",
            current_a=sum(currents) / len(currents),
            ac_power_kw=signed_ac,
            stored_kwh=net_stored,
            delta_soc=steps * self.soc_step_percent,
            delta_steps=steps,
            cost_p=(
                expected_cost
                + self.degradation_p_per_kwh * gross_stored
            ),
            session=slot.session,
            current_min_a=float(min(currents)),
            current_max_a=float(max(currents)),
            follow=True,
            outcomes=tuple(
                (float(weight), float(delta))
                for delta, weight in sorted(outcome_weights.items())
            ),
        )

    def _integer_templates(
        self, slot: PlannerSlot
    ) -> list[_ActionTemplate]:
        """Every commandable integer current in each direction.

        The Wallbox commands integer amps, so the planner must not invent
        fractional currents.  The measured current → SoC curve is still used
        for the efficiency and AC power at each integer point; the SoC step is
        rounded to the state grid, exactly as the executor sees it.
        """
        templates: list[_ActionTemplate] = []
        charge_currents = self._currents(slot.max_charge_current_a)
        if self.charge_to_integer_targets and charge_currents:
            # Full-slot charging is the only fixed charge arc; partial charge
            # targets are generated per state by _with_charge_to().
            charge_currents = [charge_currents[-1]]
        for current in charge_currents:
            templates.append(
                self._template_for_current(
                    slot, float(current), charge=True
                )
            )
        discharge_currents = self._currents(slot.max_discharge_current_a)
        if self.fixed_discharge_max_only and discharge_currents:
            discharge_currents = [discharge_currents[-1]]
        for current in discharge_currents:
            templates.append(
                self._template_for_current(
                    slot, float(current), charge=False
                )
            )
        return templates

    def _current_curve(
        self, current_a: float, *, charge: bool
    ) -> tuple[float, float]:
        """Cached AC power and efficiency at an integer current."""
        key = (bool(charge), float(current_a))
        cached = self._current_curve_cache.get(key)
        if cached is None:
            if charge:
                ac_kw = float(
                    self.efficiency_model.charge_ac_power_kw(current_a)
                )
                efficiency = float(
                    self.efficiency_model.charge_efficiency(current_a)
                )
            else:
                ac_kw = float(
                    self.efficiency_model.discharge_ac_power_kw(current_a)
                )
                efficiency = float(
                    self.efficiency_model.discharge_efficiency(current_a)
                )
            cached = (ac_kw, efficiency)
            self._current_curve_cache[key] = cached
        return cached

    def _template_for_current(
        self, slot: PlannerSlot, current_a: float, *, charge: bool
    ) -> _ActionTemplate:
        """A forced action at a specific integer current."""
        if charge:
            ac_kw, efficiency = self._current_curve(
                current_a, charge=True
            )
            stored_kwh = ac_kw * SLOT_HOURS * efficiency
            delta = stored_kwh / self.capacity_kwh * 100.0
            signed_ac = ac_kw
            kind = "charge"
        else:
            ac_kw, efficiency = self._current_curve(
                current_a, charge=False
            )
            stored_kwh = ac_kw * SLOT_HOURS / max(efficiency, 1e-9)
            delta = -stored_kwh / self.capacity_kwh * 100.0
            signed_ac = -ac_kw
            kind = "discharge"
        steps = int(round(delta / self.soc_step_percent))
        return _ActionTemplate(
            kind=kind,
            current_a=float(current_a),
            ac_power_kw=signed_ac,
            stored_kwh=stored_kwh,
            delta_soc=steps * self.soc_step_percent,
            delta_steps=steps,
            cost_p=self._grid_cost(slot, signed_ac, stored_kwh),
            session=slot.session,
        )

    @staticmethod
    def _grid_energy_cost_at(
        slot: PlannerSlot,
        load_kw: float,
        wallbox_ac_kw: float,
    ) -> float:
        net_kw = float(load_kw) + wallbox_ac_kw
        import_kw = max(net_kw, 0.0)
        export_kw = max(-net_kw, 0.0)
        return (
            float(slot.import_p) * import_kw * SLOT_HOURS
            - float(slot.export_p) * export_kw * SLOT_HOURS
        )

    def _grid_cost(
        self,
        slot: PlannerSlot,
        wallbox_ac_kw: float,
        stored_kwh: float,
    ) -> float:
        samples = slot.load_samples or ((slot.load_kw, 1.0),)
        expected = sum(
            weight
            * self._grid_energy_cost_at(slot, load_kw, wallbox_ac_kw)
            for load_kw, weight in samples
        )
        return (
            expected
            + self.degradation_p_per_kwh * abs(stored_kwh)
        )

    # -- state and terminal helpers ------------------------------------

    def _choose_terminal(
        self, dp: list[float]
    ) -> tuple[Optional[int], bool]:
        reachable = [
            (state, cost)
            for state, cost in enumerate(dp)
            if math.isfinite(cost)
        ]
        if not reachable:
            return None, False
        if self.target_soc_percent is None:
            # No fixed end-of-day SoC target: choose the state with the best
            # cost after crediting energy left in the pack.  The credit is a
            # continuation value, so the plan does not stop charging merely
            # because the horizon has ended.
            return min(
                reachable,
                key=lambda item: item[1] - self._terminal_credit(item[0]),
            )[0], False
        target_state = self._clamp_state(
            int(
                math.ceil(
                    self.target_soc_percent / self.soc_step_percent
                    - 1e-9
                )
            )
        )
        meeting = [
            (state, cost) for state, cost in reachable if state >= target_state
        ]
        if meeting:
            return min(
                meeting,
                key=lambda item: item[1] - self._terminal_credit(item[0]),
            )[0], False
        # Relax explicitly: keep the highest reachable SoC, then the cheapest
        # path to it.  This is preferable to returning no plan.
        highest = max(state for state, _ in reachable)
        best = min(
            (cost for state, cost in reachable if state == highest)
        )
        return highest, True

    def _max_soc_actions(
        self,
        slots: Sequence[PlannerSlot],
        initial_state: int,
    ) -> Optional[tuple[list[PlannerAction], int, float]]:
        """Maximise SoC at every slot when a target cannot be reached.

        The normal DP minimises cost after relaxing an unreachable target.
        That can still choose a lower charge current when it reaches the same
        final state.  For a readiness target, surety matters more: every
        feasible slot charges at the highest current that keeps the action
        legal.  Forced idle/discharge sessions are respected because the
        highest feasible next state is always selected.
        """
        state = initial_state
        actions: list[PlannerAction] = []
        total_cost = 0.0
        for index, slot in enumerate(slots):
            # Use the undeduped actions: the DP drops a higher current that
            # lands on the same SoC step in favour of a cheaper one, but
            # surety wants the full current even when the modelled step is
            # identical.
            templates = self._cached_action_templates(slot)
            lower, upper = self._state_band_thresholds(templates)
            state_cache: dict = {}
            candidates = []
            for template in self._state_candidates_cached(
                templates, slot, state, lower, upper, state_cache
            ):
                next_state = self._feasible_next_state(state, template)
                if next_state is None:
                    continue
                candidates.append((next_state, template))
            if not candidates:
                return None
            highest = max(next_state for next_state, _ in candidates)
            best_template = max(
                (
                    template
                    for next_state, template in candidates
                    if next_state == highest
                ),
                key=lambda template: (
                    template.current_a
                    if template.kind == "charge"
                    else -1.0,
                    -template.cost_p,
                ),
            )
            next_state = highest
            soc_before = state * self.soc_step_percent
            soc_after = next_state * self.soc_step_percent
            actions.append(
                PlannerAction(
                    slot=slot.slot if slot.slot >= 0 else index,
                    start=slot.start,
                    kind=best_template.kind,
                    current_a=best_template.current_a,
                    ac_power_kw=best_template.ac_power_kw,
                    stored_kwh=best_template.stored_kwh,
                    soc_before=soc_before,
                    soc_after=soc_after,
                    cost_p=best_template.cost_p,
                    session=best_template.session,
                    current_min_a=best_template.current_min_a,
                    current_max_a=best_template.current_max_a,
                    follow=best_template.follow,
                    floor_current_a=best_template.floor_current_a,
                    horizon_index=slot.horizon_index,
                    stop_soc_percent=best_template.stop_soc_percent,
                    charge_fraction=best_template.charge_fraction,
                    gate_w=best_template.gate_w,
                )
            )
            total_cost += best_template.cost_p
            state = next_state
        return actions, state, total_cost

    def _reconstruct(
        self,
        terminal_state: int,
        prev: list[list[int]],
        choice: list[list[Optional[_ActionTemplate]]],
        slots: Sequence[PlannerSlot],
    ) -> list[PlannerAction]:
        actions: list[PlannerAction] = []
        state = terminal_state
        for index in range(len(slots) - 1, -1, -1):
            template = choice[index][state]
            previous = prev[index][state]
            if template is None or previous < 0:
                return []
            actions.append(
                PlannerAction(
                    slot=(
                        slots[index].slot
                        if slots[index].slot >= 0
                        else index
                    ),
                    start=slots[index].start,
                    kind=template.kind,
                    current_a=template.current_a,
                    ac_power_kw=template.ac_power_kw,
                    stored_kwh=template.stored_kwh,
                    soc_before=previous * self.soc_step_percent,
                    soc_after=state * self.soc_step_percent,
                    cost_p=template.cost_p,
                    session=template.session,
                    current_min_a=template.current_min_a,
                    current_max_a=template.current_max_a,
                    follow=template.follow,
                    floor_current_a=template.floor_current_a,
                    horizon_index=slots[index].horizon_index,
                    stop_soc_percent=template.stop_soc_percent,
                    charge_fraction=template.charge_fraction,
                    gate_w=template.gate_w,
                )
            )
            state = previous
        actions.reverse()
        return actions

    def _currents(self, max_current_a: float) -> list[int]:
        start = int(math.ceil(self.min_current_a - 1e-9))
        end = int(math.floor(float(max_current_a) + 1e-9))
        if end < start:
            return []
        return list(range(start, end + 1))

    def _max_integer_current(
        self, max_current_a: float
    ) -> Optional[float]:
        currents = self._currents(max_current_a)
        return float(currents[-1]) if currents else None

    def _clamp_state(self, state: int) -> int:
        return max(0, min(self._state_count, state))
