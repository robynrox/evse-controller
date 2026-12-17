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
design and preceded the empirical peak / 0 W / solar-capability change above;
a targeted 5-minute InfluxDB replay is still needed to calibrate and validate
the new tails properly.

Status: implementation and tests are on the feature branch only; not merged
into `release/v1.2.0`.
