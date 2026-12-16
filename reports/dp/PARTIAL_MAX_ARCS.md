# Partial-slot maximum-power charge and discharge arcs

**Status:** proposed, not implemented. This is a post-1.1.0 planner change.

## Why

The planner works in half-hour slots and currently chooses a **constant
current for the whole slot**.  When the required SoC gain is less than a full
slot at maximum current, it approximates a partial slot by choosing a lower
current for the full slot.

That approximation is visible in the 2026-12-13 overnight plan for a 97%
target.  At 23:30 the selected arc was 14 A from 62.3% to 65.1%; the next
slots used 16 A.  The 14 A and 16 A options were an exact cost tie:

```text
14 A: immediate 17.636p + future 226.341p = 243.978p
16 A: immediate 18.050p + future 225.928p = 243.978p
```

Charge currents are generated in ascending order, so the 14 A arc won the
tie.  At higher states the same effect is stronger because a full-power slot
would cross the charge cap:

```text
90% -> 12 A -> 92.7%
92% -> 10 A -> 94.2%
94% -> 16 A -> 96.9%
```

At 90% the 12 A and 16 A totals were also exactly tied.  At 92% the 10 A and
12 A totals tied, while 16 A was about 0.37p worse over the horizon.  These
are state-grid/rounding effects, not an efficiency judgement.

The soft SoC band is **not** the cause.  During a readiness target the
high-side penalty is deliberately zero, and the low-side band starts below
35%.  The run recorded:

```text
soft_soc_enabled: true
soft_soc_floor: 35%
soft_soc_ceiling: 87%
target: 97%
```

The real issue is that the DP cannot express:

> charge at maximum until the desired SoC endpoint or limit is reached, then
> idle for the rest of the slot.

A lower constant current is the current workaround.

## Actual charge-current observation

The measured charge history at the time of writing contains only 3 A, 4 A and
16 A charging.  That matches the two real modes: minimum solar harvest at
3–4 A and maximum grid charging at 16 A.  It does **not** mean the controller
has charged at 5–15 A, even though the policy surface contains many such
cells.

The policy graph is a counterfactual decision surface: it shows the best
action from every SoC state, including states that are never visited.  The
plan history does contain lower-current charge paths, but many of those are
future-slot actions that are replaced before execution, or paths that differ
from the live policy lookup.

This observation supports two things:

1. the lower constant-current charge arcs are mostly a partial-slot
   approximation or a near-tie, not a normal operating mode;
2. the plan report should distinguish **planned**, **slot-start selected**
   and **actually executed** behaviour.

See [`reports/plan/PLAN_DAY_VIEW.md`](../plan/PLAN_DAY_VIEW.md) for the
proposed day-view and visited-cell work.

## Desired behaviour

For a grid-charge slot with no useful solar to follow:

- charge at the maximum commandable current;
- stop when the modelled SoC reaches the selected endpoint, target or charge
  cap;
- idle for the remainder of the slot.

The duration is only an estimate used to calculate energy and cost.  Execution
should stop on SoC, not on a timer.

Lower constant currents must remain available for:

- solar harvesting and load following;
- import/current limits;
- cases where a lower current is genuinely required to avoid crossing a
  limit;
- future model refinements.

Solar should not need a special case: the DP can choose a partial maximum arc
when it is efficient and a follow-solar or lower-current arc when it is not.

## Implementation options

### Option A: fixed-fraction maximum arcs

Create a family of maximum-current arcs at fixed fractions of the slot, for
example 5, 10, 15, 20, 25 and 30 minutes.  Each has fixed energy, SoC gain and
cost calculated with the maximum-current efficiency.  The DP chooses the
fraction that lands nearest the desired state.

Advantages:

- simple to add alongside the existing integer-current templates;
- no state-dependent transition code;
- predictable cost and runtime.

Disadvantages:

- coarse resolution: 5-minute steps are about 0.5 pp at maximum rate;
- 1-minute steps would need up to 30 charge templates per slot;
- an arbitrary endpoint may not be hit exactly.

### Option B: limit-based maximum arcs

Add stateful maximum-current actions with a known limit:

```text
max_charge_to_cap
max_charge_to_readiness_target
max_discharge_to_floor
max_discharge_to_target
```

For a charge from state `s`:

```text
gain_steps = max charge gain in this slot, in SoC-grid steps
next_state = min(s + gain_steps, limit_state)
fraction   = (next_state - s) / gain_steps
stored_kwh = fraction * full_slot_max_stored_kwh
ac_kwh     = fraction * full_slot_max_ac_kwh
cost       = full-slot house load + fraction * maximum-current grid cost
```

The discharge version is symmetric, with `max(s - gain_steps, limit_state)`
and the discharge efficiency.

Advantages:

- exact for the important global limits (charge cap, ready-by target,
  discharge floor);
- the duration is derived from the actual SoC gain;
- maximum-current efficiency is used for the energy actually delivered;
- a small number of new actions rather than 30 fractions.

Disadvantages:

- the transition and cost are **state-dependent**, unlike the current fixed
  `_ActionTemplate` charge arcs;
- the DP transition/cost code needs a new action kind or an effective-template
  mechanism;
- the limit must be enforceable at execution time.

I would start with Option B for the global limits and consider Option A later
if arbitrary intermediate endpoints become important.

## Execution and policy lookup

The live controller currently looks up the policy cell for the current slot
and SoC.  A policy is memoryless: reaching the endpoint does not, by itself,
commit the controller to stop for the rest of the slot.

For global limits this is safe:

- **charge cap**: the hardware stops at the cap;
- **ready-by target**: the readiness guard and target logic stop the charge;
- **discharge floor**: the floor guard blocks further discharge.

For an arbitrary endpoint such as "61% to 62%, then stop", the controller
needs either:

- a per-slot SoC cap from the recorded plan, or
- a committed partial action for that slot.

Without that, the policy at 62% may recommend continuing to charge.

This is the main reason to start with cap/target/floor arcs rather than
arbitrary state endpoints.

## Symmetrical discharge

The same idea applies to discharge:

- maximum discharge until the export or readiness floor;
- maximum discharge until a post-deadline target;
- then idle for the rest of the slot.

Discharge efficiency is also better at higher current.  The lower discharge
currents remain useful for house-load following and for avoiding unnecessary
export at low prices.  The existing follow-house arcs cover load following;
partial maximum discharge covers the "export at maximum until the floor" case.

## Tests and evidence

A future implementation should cover:

- the 23:30 62.3% / 60% / 90% / 92% / 94% states from the 2026-12-13 plan;
- a constant cheap price with a 97% target;
- a maximum charge that would cross the charge cap;
- a maximum discharge that would cross the floor;
- a solar/follow slot where a lower current or follow arc still wins;
- policy/replay consistency and the recorded path;
- execution: the controller stops at the cap/target/floor rather than running
  to the end of the slot.

Battery telemetry can refine the measured maximum-current efficiency and the
SoC-gain estimate, but the arc design does not depend on that data.

## Non-goals

- not part of 1.1.0;
- not a replacement for the lower constant-current arcs;
- no solar special case;
- no attempt to model arbitrary sub-slot solar or load shapes in the first
  version;
- no change to the readiness target semantics beyond the stop-at-target
  behaviour.

## Code references

- `src/evse_controller/planner/dp.py`
  - `_ActionTemplate`
  - `_integer_templates`
  - `_template_for_current`
  - `_feasible_next_state`
  - `options`
- `src/evse_controller/tariffs/octopus/ioctgo_with_agile_outgoing.py`
  - `_make_shadow_planner`
  - `_readiness_plan`
  - `_dp_control_result`
- `tests/test_dp_planner.py`
- `reports/dp/SOFT_SOC_BAND.md`
