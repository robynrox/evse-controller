# Plan-versus-actual day view

**Status:** phases 1–3 implemented on `feature/plan-day-view`
(latest-in-force and midnight plan bases, `live.jsonl` commanded-action
history, and per-slot measured EVSE current in the daily report). The proposed
slot-start basis was dropped after 1.2.0 stopped unnecessary per-slot DP
re-solves: most slots have no new run at their boundary, so that view was
mostly blank. Phase 4 (policy-graph visited cells/selected-action overlays)
remains proposed.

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

### Slot-start decision (dropped)

Originally this view took the controlling run calculated at the start of each
sampled slot and showed only its action for that slot. After 1.2.0 changed the
planner to re-solve only when its inputs change, most slots no longer have a
run at their boundary, leaving plan fields and costs blank. The live action
history now supplies the exact commanded policy action instead, so the basis
was removed; `/reports/plan` offers Latest in force and Midnight run only.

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
- **actual current per slot**.  The daily report now records a signed
  time-weighted average and maximum absolute EVSE AC current per slot under
  `slot["current"]["evse"]` (from the Wallbox state's `ac_current`); older
  reports without this field remain readable and simply show a dash.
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

1. **UI-only:** add the midnight/latest basis selector using the existing
   `runs.jsonl`.  No planner or history changes. **Done** (slot-start basis
   dropped after the 1.2.0 trigger changes).
2. **Live action history:** add `live.jsonl` and show commanded current.
   **Done.**
3. **Measured current:** add a per-slot average/maximum EVSE current summary.
   **Done** — `/reports/plan` shows the measured average/maximum current from
   the daily report beside the planned and live currents.
4. **Policy graph:** add visited-cell and selected-action overlays.

The first phase can be done without touching the DP, readiness or 1.1.0
policy code.  The later phases need small history additions.

## Open questions

- Should “midnight run” mean the first run at slot 0, or the last run before
  00:00 that plans into the day?  I would use the first slot-0 run and label
  a restart fallback.
- How should baseline and component runs be filtered?  Use the learning mode
  that actually controlled the actuator, not simply the latest timestamp.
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
