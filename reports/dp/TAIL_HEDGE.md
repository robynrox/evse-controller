# Extreme-tail load hedge for fixed versus follow arcs

**Branch:** `feature/dp-tail-hedge`

## Motivation

On a low-load slot, a high-floor discharge-follow arc can be identical to a
fixed discharge arc because every observed load sample clamps to the floor.
For the 2026-12-17 16:10 `control_comp` run at 16:30 and 57.0% SoC, fixed
14 A discharge and floor-14 discharge-follow both had immediate −27.165p,
future 79.810p and policy score −75.185p. The five component samples only
reached 3–6 A before the floor clamp, so there was no modelled high-load event
on which follow could use its headroom.

The existing direction hedge is not an extreme-tail hedge. It adds a single
sample at the minimum viable surplus or at the house-follow gate only when a
direction is missing. In aggressive hybrid mode the gate is 0 W, so an import
sample is never added; at night or outside configured solar, no surplus hedge
is added either.

## Change

Keep the existing direction hedge, and add extreme tail samples to every
eligible measured slot:

- **maximum import:** `+max_discharge_current × voltage` at 1% weight;
- **maximum surplus:** `−max_charge_current × voltage` at 1% weight, only when
  solar is configured/available and the sun is up.

Existing sample weights are scaled down so total weight remains one. The
samples are stored in runs as `load_tail` (separate from `load_hedge`) and the
policy report reports their weight. The direction hedge is unchanged.

This lets the DP compare fixed and follow arcs at the configured output limits:
the follow arc can reach the maximum current on the tail sample and the
optimiser decides whether the extra SoC use is worthwhile. It also removes
the exact fixed/follow tie where a high-floor follow arc previously had no
headroom.

## Quick backtest

Data: copied production history, 31 complete days 2026-11-16 to 2026-12-16.
For each day the first `control_comp` run (slot 0) was re-solved twice with
the same recorded inputs and current planner code: once with the old samples
and once with the tail samples. Both action sequences were evaluated against
the measured daily house load and frozen prices using the first-order
load-follow simulation, with a SoC-aware cost including the planner's terminal
energy credit.

At 1% per tail:

- action plans changed on 28/31 days, 444 slot-actions in total;
- grid-only cost: 16 days better, 6 unchanged, 9 worse; total −75.7p over
  31 days (mean −2.4p/day, stdev 18.8p/day);
- SoC-aware cost: 12 better, 6 unchanged, 13 worse; total −43.0p over 31 days
  (mean −1.4p/day, stdev 5.9p/day).

Sensitivity:

| Tail weight | SoC-aware better/equal/worse | SoC-aware total | Mean/day | Median/day |
|---|---:|---:|---:|---:|
| 0.25% | 16/8/7 | +11.8p | +0.4p | +0.1p |
| 0.5% | 14/7/10 | −21.4p | −0.7p | 0.0p |
| 1.0% | 12/6/13 | −43.0p | −1.4p | 0.0p |

The daily standard deviation is much larger than the mean effect at every
weight (the standard error on the 31-day total is roughly 33p), so this
first-plan replay cannot distinguish a real gain from noise. It shows no
clear benefit and no clear harm at 1%, but it does confirm the intended
behaviour: the 16:30 57% cell now distinguishes floor-14 follow from fixed
14 A, with follow ahead by about 0.055p.

Status: implementation and tests are on the feature branch only; not merged
into `release/v1.2.0`.
