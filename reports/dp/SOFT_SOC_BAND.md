# Soft SoC band / goldilocks penalty

**Status:** implemented behind `planner.soft_soc.enabled` (off by default).
Linear penalties only; the configurable exponent and stateful urgency were
deliberately left out. The backtest is complete and a live trial is in
progress.

## Why

The DP has no end-of-horizon SoC target unless a readiness target is active. It
optimises import/export cost, degradation and terminal energy value, subject to
the hard floor and charge cap. That is fine economically, but it does not
express a preference for keeping the pack in a comfortable middle range.

The proposed feature is a **soft band**: inside the band the planner is free to
optimise normally; outside it, the decision must earn progressively more to
justify moving further away and for longer.

## Two ways to use it

### 1. In place of the discretionary floor

Keep only the hardware protection floor as a hard constraint. The user sets a
soft floor and a soft ceiling; the planner may cross them when the economics
are strong enough, paying the configured penalty. This is the most flexible
version and the one that could replace the current buffer/bulk floors as the
main "keep it comfortable" policy.

### 2. Alongside the existing floors

The hard floors and cap remain exactly as they are. A separate goldilocks band
sits inside them as a preference, not a constraint. This is safer for existing
users and is the natural first experiment.

If the user keeps a soft floor rather than a hard one, the natural target is
the exact midpoint of the soft floor and ceiling:

```text
target = (soft_floor + soft_ceiling) / 2
```

and the goldilocks band is a narrower no-penalty zone centred on that target.
For example, a 25-97 range gives 61%, and a 50-point band gives 36-86.

## Penalty shape

Outside the goldilocks band:

```text
distance = max(0, band_low - soc, soc - band_high)
penalty_p = scale * distance ** exponent
```

with a configurable cap. The penalty is charged **per slot**, so a long
excursion accumulates cost naturally and the planner prefers to return sooner.
That is the main reason to prefer a per-slot penalty over a terminal-only
penalty.

If the user wants "the longer it has already been outside, the harder it should
try to return", that is a stateful urgency rule across replans. It needs an
extra DP state dimension (or an adaptive multiplier) and is a later
refinement; the per-slot penalty already handles planned duration.

## Configuration

Proposed `planner.soft_soc` (or `learning.soft_soc`) section:

```text
enabled
mode                  # "preference" or "replace_discretionary_floor"
soft_floor_percent
soft_ceiling_percent
band_low_percent
band_high_percent
penalty_p_per_percent_per_slot
exponent
max_penalty_p_per_slot
low_penalty_scale      # optional separate low/high
high_penalty_scale
```

The config page should expose these only when a DP control mode is selected, or
at least explain that they affect the DP only.

## Precedence

Hard constraints and requirements must still win:

1. hardware protection floor and charge cap;
2. readiness targets (a trip requirement);
3. supplier sessions and forced actions (free import, grid support, EV away);
4. the soft SoC preference;
5. pure economic optimisation.

A readiness target should not become unaffordable merely because it crosses the
soft band. The target penalty is intentionally enormous; the comfort penalty
must be much smaller, and the policy map should say why the target still wins.

## Calibration and economics

The penalty must be small relative to the arbitrage spread. For scale:

- `0.1p per % per half-hour` means 10% outside costs 1p per slot, about
  48p/day;
- 20% outside costs 2p per slot, about 96p/day;
- `1p per % per slot` would cost about £9.60/day for a sustained 20% excursion
  and would dominate most arbitrage.

A 50-point band centred on 61 is wide. With the current buffer/bulk floors, the
low edge (36) is usually below the hard floor, so the band mainly binds on the
high side. If the goal is battery longevity, a soft ceiling around 80-85% is
more defensible than a symmetric band; if the goal is reserve/optionality, the
low side matters more. These are policy choices, not proven electrochemical
optima.

## Evaluation before enabling

Add the feature behind a toggle and use the existing DP backtest:

- off;
- 40-85, 36-86, 55-85 and narrower bands;
- several penalty scales.

Compare net earnings, time spent outside the band, SoC distribution, readiness
success and the number of blocked profitable cycles. The policy map should show
the comfort cost so a surprising decision can be explained.

Always read the grid result together with the comfort cost. The backtest's
grid improvement does not include the soft-band penalty, so a stronger penalty
can appear cheaper simply because it trades comfort for a different dispatch.
The backtest page now reports the re-solved plan's comfort cost and a
comfort-adjusted improvement. It also reports the planned share of slots
outside the band, the maximum low/high excursion, and the longest consecutive
run outside. Those are the direct measures of whether the band actually keeps
the plan from lingering at the extremes.

A reasonable first live trial is a 35-87 band at 0.1p with the existing 30-92
hard envelope. That gives only 5pp of paid excursion on each side, so it is a
mild preference rather than a wall; the 3p cap cannot bind unless the plan
goes 30pp outside the band.

### First-plan result, 2 Dec 2026

26 paired days, band 50-80, cap `3p/slot`, equal low/high scales:

| Variant | Grid improvement | Comfort cost | Comfort-adjusted |
| --- | ---: | ---: | ---: |
| off | £16.33 | £0.00 | £16.33 |
| 0.05p | £16.29 | £2.06 | £14.23 |
| 0.1p | £16.02 | £3.98 | £12.04 |
| 0.2p | £17.17 | £6.86 | £10.31 |

The 0.2p case initially looked best on grid cost. Almost all of its advantage
came from two days: 23 Nov saved about £0.68 and 2 Dec about £0.18; most other
days were slightly worse. The stronger penalty changed the dispatch towards
more discharge and less time above 80%, which happened to earn more on those
days, but the plan paid more comfort cost. Once comfort is deducted the result
is monotonic and the case for a large penalty is much weaker.

### Live trial, December 2026

The first live trial uses a 35-87 band at 0.1p per percentage point per slot,
with the existing 30-92 hard envelope and the 3p per-slot cap.

On 7 December the pack was held at 31%, four points below the soft floor, and
the plan reported a 0.4p comfort deduction for each slot until charging
resumed. That is the expected linear low-side result:

```text
(35 - 31) * 0.1p = 0.4p per slot
```

This confirms the low-side linear penalty and per-slot accounting in live
control. Still to observe are the high-side penalty, the readiness-target and
forced/session exemptions, and whether a short economically justified
excursion below 35% appears. The 3p cap cannot be reached with the current
5pp maximum excursion on either side of the band.



## Non-goals

- no claim that mid-SoC is universally best for battery health;
- no replacement for the hardware protection floor or charge cap;
- no stateful "time already outside" urgency in the first version;
- no change to the readiness target semantics.

The soft band is a preference layer above the existing planner, not a new
constraint system.
