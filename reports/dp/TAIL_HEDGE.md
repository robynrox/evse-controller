# Extreme-tail load hedge experiment (abandoned)

**Status:** historical experiment, not implemented in `release/v1.2.0`.
The feature branch was deleted after the follow-first discharge change removed
intermediate fixed discharge arcs from live control, which eliminated the
fixed-versus-follow ambiguity this hedge was meant to address. The replay
results below were also negative.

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

Keep the existing direction hedge, and add two extreme tail samples to every
eligible measured slot, each at 0.1% weight (`TAIL_HEDGE_WEIGHT`):

- **peak import:** the slot's empirical maximum house load from the rolling
  load profile (or the largest existing positive sample if higher). Until
  measured history exists, fall back to
  `max_discharge_current × nominal voltage`;
- **lower tail:** 0 W outside solar-capable daylight; during solar-capable
  daylight, the negative of the site's maximum solar capability from the
  fitted solar model's array kWp, performance ratio, shading and inverter
  limit (with configured array/inverter limits as fallback, and the charge
  current limit only if neither is available).

Existing sample weights are scaled down so total weight remains one. The
samples are stored in runs as `load_tail` (separate from `load_hedge`) and the
policy report reports their weight.

This lets the DP compare fixed and follow arcs at the extremes of the
observed/possible load distribution: the follow arc can reach the maximum
current on a peak-import sample and the optimiser decides whether the extra
SoC use is worthwhile (including when full output is above the Wallbox limit
and residual import remains), while 0 W and maximum-solar tails exercise the
idle/low-load and charge-follow behaviour without tying the input magnitude to
the Wallbox current limit.

## Backtest status

The earlier provisional 1% test used synthetic tails tied to the configured
Wallbox current limits. It showed the fixed/follow distinction works but was
inconclusive economically and suggested 1% was too high: on 31 complete days
(2026-11-16 to 2026-12-16, first `control_comp` plan re-solved twice against
measured daily load and frozen prices), SoC-aware cost was 12 days better,
6 unchanged and 13 worse at 1%, total −43.0p (stdev 5.9p/day), while 0.1%
was 17/8/6 and +25.0p. Those numbers are historical for the current-limit tail
design and preceded the empirical peak / 0 W / solar-capability change below.

A targeted replay of the **current empirical/zero/solar-capability design**
was run on 2026-12-20 against the exported 5-minute InfluxDB history
(`influx_5m_recent.csv.gz`, 2026-08-22 to 2026-12-20) and the copied production
planner history. Coverage was limited to the 22 complete 5-minute days that
also had a slot-0 baseline run: 2026-11-16 to 2026-11-28, 2026-12-03 to
2026-12-04, and 2026-12-13 to 2026-12-19. Incomplete days around the 30
Nov–2 Dec gaps, the 6–12 Dec InfluxDB gap (21:15 6 Dec to 14:50 12 Dec UTC,
though controller daily reports and planner history continued), and the
partial current day were excluded. Each day's first baseline run was rebuilt
causally with the current whole-histogram rolling profile (profile files
strictly before the plan day), re-solved with and without the 0.1% tails, and
executed against the measured 5-minute house load (`grid − evse`) with the
recorded planner efficiency model, SoC limits and terminal value.

At 0.1% per tail:

- SoC-aware/adjusted cost: **3031.245p without tails vs 3039.117p with
  tails**, a saving of **−7.872p** over 22 days;
- grid-only cost: 2397.933p vs 2406.724p, saving −8.791p;
- day outcomes: **3 better, 14 unchanged, 5 worse**, mean −0.358p/day,
  stdev 1.714p/day, worst −7.473p (19 Dec, four changed slots), best
  +1.475p (15 Dec);
- 37 slot-actions changed across the 22 days, mostly switches between fixed,
  pure-follow and floor-follow arcs around the tail scenarios.

Tail-weight sensitivity was also noisy and showed no reliable direction:

| Tail weight | SoC-aware saving | Better/equal/worse | stdev/day | Changed actions |
|---|---:|---:|---:|---:|
| 0.02% | −9.597p | 0/19/3 | 1.605p | 18 |
| 0.05% | −11.239p | 2/16/4 | 1.798p | 26 |
| **0.10%** | **−7.872p** | **3/14/5** | **1.714p** | **37** |
| 0.20% | +0.241p | 6/11/5 | 6.303p | 58 |
| 0.50% | +0.279p | 7/8/7 | 5.798p | 140 |

Caveats: the 5-minute means smooth sub-5-minute peaks (comparison with the old
1-second daily backups showed daily peak house import attenuated by roughly
1–36%, typically ~10%), so sharp-tail effects are understated; the replay uses
the first daily plan rather than receding-horizon re-solves; and recorded
follow gates/hybrid floors come from the historical runs while profile samples
are rebuilt with the current histogram. The result gives no evidence that the
current 0.1% tail hedge improves realised cost, and it is not recommended for
promotion into `release/v1.2.0` without further evidence or a redesign.

Status: abandoned. The implementation was never merged; the feature branch
was later deleted after follow-first discharge removed the intermediate fixed
discharge arcs it was designed to compare against follow arcs.
