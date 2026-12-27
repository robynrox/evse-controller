# Heat-pump histogram forecast: research close-out and integration design

Status: design proposal, 2026-12-27.  The research harness is on
`feature/heatpump-histogram-research` (commit `131dfc1`); no live-control
behaviour has changed yet.

## 1. Research conclusion

Forecasting a **probability distribution** over half-hour-slot power is
substantially better than forecasting a scalar for the DP's purposes.  The
forecast primitive should be a sparse 25 W-bin histogram per half-hour slot,
not a mean or a single P50/P90 pair.

The best-performing configuration on the 13-month single-site dataset was:

- 25 W power bins, matching the existing load-profile representation.
- Space-heating kernel bandwidth `h = 1.0 °C`.
- Trailing outdoor temperature: mean over the previous 24 hours, kernel
  bandwidth `2.0 °C`.
- Uniform recency within the selected history window.
- Causal adaptive history-window selection over `{28, 90, 180, 365}` days,
  scoring candidate windows by mean CRPS over the preceding 28 days.
- Schedule-aware regime mixture for daily DHW and weekly legionella slots;
  a half-hour slot that spans a schedule boundary mixes the regime-specific
  histograms in proportion to the time in each regime.
- Optional causal per-slot active-probability recalibration from validation
  residuals; it gave small CRPS gains in transition months and was neutral in
  quiet months.  It is a useful later refinement, not required for the first
  integration.

Forecast-weather results with the adaptive window selector:

| Holdout (60 days) | Adaptive CRPS | Fixed 365-day CRPS |
|---|---:|---:|
| Feb 2026 | 0.0842 | 0.0842 |
| May 2026 | 0.0717 | 0.1044 |
| Aug 2026 | 0.0055 | 0.0059 |
| Oct 2026 | 0.0373 | 0.0378 |
| Nov–Dec 2026 | 0.0813 | 0.0818 |

The adaptive selector chooses short windows in dormant/shoulder seasons and
365 days in the main heating season.  Solar irradiance and 48/72-hour
trailing temperature did not add consistent skill over the above
configuration.  The remaining weakness is shoulder-period active-probability
calibration; slot-level causal calibration reduces it modestly.  Forecast
accuracy is the objective; DP value changes should be validated afterwards as
a downstream check, not used to tune the model.

### Schedule facts for this site

The historical research used the actual historical schedule:

- daily DHW: `23:40-00:10` (to 48 °C);
- weekly legionella boost: Friday `00:00-00:30` (to 60 °C), overlapping the
  daily cycle at `00:00-00:10`; legionella takes precedence on overlap;
- space heating otherwise.

The user may move the daily start to `23:30` after research.  **Historical
schedule changes require effective-dated schedule entries or older days get
misclassified by the new window.**  The schedule config must therefore allow
a start date (or a small versioned list) and the training builder must use
the schedule effective on each historical day.

## 2. Proposed architecture

### 2.1 New forecast model module

Add `src/evse_controller/forecasting/heatpump_histogram.py`:

- `ScheduleWindow` with weekday mask, start/end, and effective-from date;
  parsing/validation and `classify(time, schedule) -> regime/fractions`.
- `HistogramObservation` / feature helpers for current temperature, trailing
  24-hour temperature, and valid-time regime.
- `HeatPumpHistogramModel` holding:
  - fitted configuration and active history window;
  - per-slot historical source day/slot records (temperature, trailing
    temperature, weekday, regime, sparse 25 W bin weights);
  - optional per-slot active-probability calibration deltas;
  - validation metrics for the selected window and candidate windows.
- `fit_heatpump_histogram(...)`: builds observations, evaluates candidate
  windows causally on a validation period, selects the best window (with the
  research selector), optionally fits calibration deltas, and returns the
  model.
- `predict_distribution(when, temperature_c, trailing_temperature_c) ->
  tuple[tuple[float, float], ...]` returning sparse `(power_kw, weight)`
  samples on the 25 W grid.  For scheduled mixed slots the prediction is the
  time-fraction mixture of the regime histograms.
- `predict_quantile(...)`, `predict_mean(...)`, `active_probability(...)` for
  summaries and diagnostics.  All predictions are cached by
  `(slot, rounded temperature, rounded trailing temperature, weekday/schedule
  mixture)` if needed for planner refresh cost.
- Serialization/deserialization with a schema version; old model files
  without this section remain valid.

Keep the existing scalar `HeatPumpModel` intact as the fallback and for
backward compatibility.  The daily fit writes both: the scalar model is the
safe fallback; the histogram model is used when present, valid and enabled.

### 2.2 Data source abstraction

Add a history-source module (for example
`src/evse_controller/forecasting/histogram_history.py`) shared by the live job
and the research tool:

- **Influx source** (when `INFLUXDB_ENABLED` and the analysis export is
  available): parse the existing 5-minute tidy CSV (power series
  `heatpump`, weather series) into per-day/slot histogram observations.
  This is what the research harness currently does; move/reuse that parsing
  rather than duplicate it in `tools/`.
- **Local profile source** (the no-InfluxDB path): read
  `data/state/load_profile/YYYY-MM-DD.json` for the configured heat-pump
  series.  Each slot's `bins_s` already contains time-weighted 25 W bin
  seconds; these can be used directly as weighted observations at bin
  centres.  Resolve the series key through the same configured-series
  mapping used by `daily_report.py` (`Heatpump` label / configured Shelly
  channel), not by hard-coded labels.
- **Weather/trailing-feature source**: join hourly temperatures from the
  observed/reanalysis archive and historical-forecast CSV for training.
  At runtime the trailing 24-hour temperature must come from the live
  snapshot's past hours plus current/recent cache/archive.  Check that the
  Open-Meteo fetch covers enough past hours (`past_days` may need raising
  from 1 to 2) or stitch with the local weather archive; never silently
  assume a missing trailing value is zero.  If trailing temperature is
  unavailable at prediction time, fall back to the current-temperature-only
  kernel (and expose that in diagnostics), or fall back to the scalar model.

The local profile files are the long-term site archive and must not be
pruned below the maximum history window (currently 365 days plus a margin);
the existing daily files are unpruned, but this should be documented and
covered by retention tests.  The daily job should tolerate missing days and
short histories; the histogram model is only enabled once enough local
history exists.

### 2.3 Schedule configuration

Add a site-configuration section (name to be settled, e.g.
`heatpump_schedule`) with effective-dated recurring windows:

```yaml
heatpump_schedule:
  dhw_windows:
    - from: "2026-01-01"
      windows: ["23:40-00:10"]
    - from: "2026-12-27"
      windows: ["23:30-00:10"]
  legionella_windows:
    - from: "2026-01-01"
      weekday: Fri
      window: "00:00-00:30"
```

The exact YAML shape can be simplified; the requirements are:

- repeatable daily windows and optional weekday-specific windows;
- midnight crossings anchored to the start weekday for weekly cycles;
- overlap precedence: legionella over daily DHW over space heating;
- effective from dates, so changing a schedule does not relabel history;
- validated on save and visible in diagnostics/config, with a clear warning
  when no schedule is configured.

For sites without a configured DHW schedule, the safe first behaviour is to
keep the scalar forecast fallback rather than train a space-heating model on
unclassified DHW bursts.  Auto-inference of windows can be a later feature.
This keeps site-specific facts in configuration, never hard-coded.

### 2.4 Component model and DP integration

Update `src/evse_controller/forecasting/component.py`:

- `ComponentLoadModel.from_dict` accepts an optional `heatpump_histogram`
  section; `predict()` and `samples()` keep working with old model files.
- Add a distribution path used by `samples()` when available:
  1. get heat-pump weighted histogram samples for the slot from the
     histogram model (temperature + trailing temperature + schedule);
  2. add deterministic baseload and subtract deterministic solar;
  3. combine with residual uncertainty in a way that does not double-count
     the heat-pump variance.
- **Residual convolution must be resolved by validation before enabling.**
  The existing `residual_quantiles_kw` were fitted around the scalar
  heat-pump P50 and already include heat-pump error.  Convolving the new
  heat histogram with those residuals would overstate spread.  Preferred
  approach: refit residual quantiles against a component prediction whose
  heat term is the histogram mean, and validate net-grid distribution
  calibration; compare (a) histogram + refitted residuals, (b) histogram
  with deterministic residual median only, and (c) a discounted residual
  spread.  Choose the scheme with the best net-grid CRPS/calibration and no
  regression in DP shadow cost.
- Keep `load_samples` weighted samples on the 25 W grid.  Merge equal/shifted
  bins from residual combination and bound the sample count if needed;
  preserve tails rather than collapsing to a mean.  The DP already consumes
  weighted samples and exposes them in `PlannerSlot.load_samples`.
- `load_kw` remains the weighted mean of the samples for DP fallback and
  reporting; `predict()` semantics (P50 vs expected value) should be made
  explicit and consistent in forecast skill/diagnostics.
- Planner-history payloads store `load_samples`; histogram-derived samples
  can be much larger than the current five residual samples.  Benchmark the
  JSONL growth and DP runtime on a copied production snapshot; prune
  negligible bins or cap stored samples if necessary without destroying the
  probability shape.

### 2.5 Daily fit worker

Extend `tools/evaluate_net_grid_forecast.py` / `tools/live_model_job.py`:

- Build the histogram model from the same refreshed history/weather already
  used by the daily job when available; fall back to local profile history
  when InfluxDB is disabled.
- Fit the scalar model first as today; fit the histogram model best-effort
  (or fail only the histogram section) with explicit `histogram_error` in
  the job summary.  A histogram failure must not overwrite the previous good
  live model and must not break the scalar fallback.
- Store the selected window, validation metrics, calibration deltas,
  source history/features and schema version in the model payload (or a
  sibling compressed history file referenced by it, if payload size makes
  embedding impractical; choose after measuring size on the production
  snapshot).
- Write atomically as today.  Keep the scalar section untouched so rollback
  is immediate if the histogram path is disabled.
- Add config defaults for enabling/disabling the histogram path and, if
  desired, advanced tuning overrides; the normal user should only need to
  provide the schedule.  Internal defaults should encode the research
  configuration above.

### 2.6 Diagnostics, skill and backtest surfaces

Update the existing diagnostics work from
`feature/component-forecast-diagnostics` rather than creating a second
forecast-diagnostic stack:

- show the **actual live predictor** histogram (not an invented
  forecast-conditioned histogram) alongside baseline/replay/actual, with
  the chosen window, effective days, trailing feature availability and
  calibration state;
- forecast markers should use histogram mean/P50/P90/active probability from
  the same predictor; forecast-snapshot archive must carry enough past
  hours for trailing temperature or label the fallback;
- forecast skill pages and component backtests should score the full
  distribution (CRPS/pinball/coverage where available) and use histogram
  samples in component DP backtests;
- keep selected-day solar/heatpump diagnostic pages working when the scalar
  fallback is active and make the fallback reason visible.

## 3. Rollout and validation gates

1. Implement the pure histogram model and history-source modules with unit
   tests; refactor the research tool to import shared code so research and
   production cannot diverge.
2. Fit on a copied production snapshot (Influx history + local profile
   history) and compare against the research harness numbers.
3. Integrate into `ComponentLoadModel` behind a disabled-by-default config
   flag; run component net-grid backtests and shadow DP runs.  Check
   distribution calibration, DP runtime and planner-history size.
4. Fit the histogram section in the daily live job alongside the scalar
   model; verify failure leaves the previous model and scalar fallback in
   place.
5. Enable on this site only after shadow evidence; keep a one-switch
   rollback to the scalar `HeatPumpModel`.
6. Only after the model is stable, apply the DHW schedule change to `23:30`
   using effective-dated schedule config so historical labels remain valid.

## 4. Open design decisions for confirmation

1. **Data source priority**: prefer local `load_profile` history long-term
   with Influx export used as a historical seed when enabled, or the reverse?
   Recommendation: use Influx when enabled and available, otherwise local
   profile; once local profile retention has >=365 days it can become the
   primary site archive.
2. **Schedule config UI/shape**: config-file effective-dated windows first,
   or also expose schedule editing in the web config page at the same time?
3. **Residual treatment**: confirm the preferred validation path for
   combining heat-pump histograms with `residual_quantiles_kw` so we do not
   double-count heat-pump uncertainty.
4. **Calibration default**: enable slot active-probability calibration by
   default (28-day or 14-day horizon) after more seasonal validation;
   recommendation is to include the code path but leave it off until the
   component backtest confirms the small CRPS gain carries into net-grid
   skill.
5. **No-schedule sites**: keep scalar fallback until user declares DHW
   windows, or allow an unconfigured histogram space-only model with a
   warning?  Recommendation: scalar fallback until windows are configured.
