# Plan-versus-actual day view

**Status:** phases 1–2 implemented on `feature/plan-day-view` (plan-basis
selector and `live.jsonl` commanded-action history). Phases 3–4 (measured
per-slot current and policy-graph visited cells) remain proposed.

## Purpose

The existing `/reports/plan` page already joins the planner history, SoC
estimator and daily energy log.  It shows planned, estimated and reported SoC,
actual charge/discharge energy and cost, and the controller mode history.

The next step is to make the **plan basis** explicit.  A single “planned” line
currently stitches the latest run that was in force for each slot.  That is
useful, but it is neither the plan made at midnight nor a record of what the
controller calculated at the start of each half-hour.

The page should offer:

```text
Plan basis:
  Midnight run
  Latest in force
  Slot-start decision
```

and overlay the actual SoC and current paths.

## Views

### Midnight run

Select the first controlling DP run at or after local 00:00 and draw its full
path for the day.

This is the “what the planner thought the day would look like at midnight”
view.  The horizon usually ends at 23:00 or 23:30.

If there is no 00:00 run because of a restart, fall back to the earliest
controlling run of the day and label the fallback.

### Latest in force

Keep the existing behaviour: for each slot, use the latest run that had
started by that slot.  This shows the plan that was in force, including
re-plans during the day.

### Slot-start decision

For each half-hour, take the controlling run calculated at the start of that
slot and show only its action for that slot.

Joined together, this is a stepped day view of what the DP was saying at every
half-hour boundary.  It is the historical “live updates” view: how the plan
changed as prices, SoC and forecasts arrived.

This is intentionally a staircase, not a continuous line.  It should not
pretend that the midnight plan was still in force later in the day.

### Actual track

Overlay the measured day:

- estimated SoC (`soc.jsonl`);
- reported BMS SoC;
- actual charge/discharge energy and cost from the daily report;
- commanded DP current, if recorded;
- measured EVSE current, if a per-slot summary is available.

Commanded current and measured current should be separate series.  They can
differ because of the actuator limit, car demand, or a mid-slot stop.

## Data sources

Available now:

- `runs.jsonl` — plan timestamp, current slot, full action path, solver mode,
  trigger, readiness information and inputs;
- `soc.jsonl` — estimated, reported and variance/sigma per slot;
- `decisions.jsonl` — heuristic mode changes and reasons;
- daily report — actual energy, cost and slot coverage;
- battery telemetry — measured current and power by SoC/current, but not
  necessarily aligned to a half-hour slot.

Missing or ambiguous:

- **the exact live DP action**.  `runs.jsonl` records the planned path, while
  the live controller may look up a different policy cell at the current SoC.
  The current `decisions.jsonl` is the heuristic decision, not the DP action.
- **actual current per slot**.  The daily report records energy, not current.
  A per-slot average or maximum EVSE current would be needed for a precise
  current track.
- **which run controlled the actuator** when both baseline and component runs
  were recorded in the same slot.

## Proposed live-action history

Add a compact per-day file:

```text
data/state/planner_history/YYYY-MM-DD.live.jsonl
```

Record a line when the selected DP action changes, not on every control tick:

```text
ts, day, slot, kind, current_a, current_min_a, current_max_a,
soc, target_soc, readiness_phase, reason
```

A half-hour slot normally needs one line, perhaps a few more if the policy
changes mode within the slot.  This is low-volume and gives the day view the
exact commanded action without reconstructing it from `runs.jsonl`.

The daily report could also add a per-slot EVSE current summary (average and
maximum) without changing its energy accounting.

## Policy graph

The policy graph should mark **visited cells**:

- the currently displayed policy surface;
- the cells actually visited by the estimated SoC path;
- the selected action at each slot.

This distinguishes a valid action from an unvisited state from an action the
controller actually chose.  For example, a 5 A charge cell may be a
counterfactual state, not a mode the battery has ever used.

A related view is a planned-versus-executed charge-current histogram.  The
observed charge currents are currently dominated by 3–4 A solar harvest and
16 A grid charging; lower-current policy cells are often not executed.  That
is useful evidence when judging whether a policy surface is plausible.

## Implementation order

1. **UI-only:** add the midnight/latest/slot-start basis selector using the
   existing `runs.jsonl`.  No planner or history changes. **Done.**
2. **Live action history:** add `live.jsonl` and show commanded current.
   **Done.**
3. **Measured current:** add a per-slot average/maximum EVSE current summary.
4. **Policy graph:** add visited-cell and selected-action overlays.

The first phase can be done without touching the DP, readiness or 1.1.0
policy code.  The later phases need small history additions.

## Open questions

- Should “midnight run” mean the first run at slot 0, or the last run before
  00:00 that plans into the day?  I would use the first slot-0 run and label
  a restart fallback.
- For “slot-start decision”, should a run triggered just after the boundary
  count, or only a run created at the boundary?  I would take the first
  controlling run whose `slot` equals the target slot, with the earliest
  timestamp.
- How should baseline and component runs be filtered?  Use the learning mode
  that actually controlled the actuator, not simply the latest timestamp.
- Should the slot-start view show the action for the current slot from the
  run path, or the live policy lookup action?  The latter needs `live.jsonl`.
- Should actual current be average, maximum, or both?  I would show average
  for energy comparison and maximum for actuator behaviour.

## Non-goals

- no change to DP behaviour;
- no change to readiness semantics;
- no attempt to reconstruct measured current from logs if a proper per-slot
  summary is unavailable;
- not part of 1.1.0.

## Code references

- `src/evse_controller/web/plan_report_routes.py`
- `src/evse_controller/templates/plan_report.html`
- `src/evse_controller/web/policy_report_routes.py`
- `src/evse_controller/planner/history.py`
- `src/evse_controller/daily_report.py`
- `src/evse_controller/planner/soc_estimator.py`
