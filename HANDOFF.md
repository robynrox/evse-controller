# Handoff: Wallbox efficiency model and generalised DP tariff manager

> **Update 2026-10-28 — read `reports/efficiency/REVIEW.md` first.**
> The second 180-day report has been reviewed, and the calibration and
> data-driven efficiency model have been refined from it.
>
> - Report commits: `504ede0` (first run), `54fa671` (second run); tool commit
>   `308d606` (schema 2). Branch `efficiency-analysis`.
> - `reports/efficiency/REVIEW.md` is the human-readable conclusion: measured
>   AC↔DC efficiencies, the **~48.3 kWh** effective dashboard-SoC capacity, the
>   **~0.1395 kW** vehicle active load, corrected round trips, and the remaining
>   caveats. It supersedes the older speculative parts of this file.
> - **Scope:** the measurements come from one specific system — a 2022 Nissan
>   Leaf E+ Tekna and a Wallbox Quasar derated to 16 A. They are an indication
>   of the shape and magnitude of losses, not a universal calibration. Other
>   Leaf variants, chargers, firmware, climates and deratings will differ.
> - The analysis tool emits schema **2** with a `calibration` section and a
>   corrected model table (`charge_stored_efficiency`,
>   `discharge_stored_efficiency`, `stored_round_trip_efficiency`,
>   `price_ratio_required`). New CLI options:
>   `--active-load-kw`, `--calibration-min-soc-delta`,
>   `--calibration-min-duration-minutes`, `--calibration-taper-soc`.
> - `src/evse_controller/tariffs/octopus/battery_efficiency.py` holds the
>   measured current-dependent model. `IOCTGO + Agile Outgoing` now uses it:
>   grid charge → export = 0.833, pack → AC at export = 0.943, effective
>   capacity 48.3 kWh. Export power is
>   `min(MAX_EXPORT_POWER_KW, model AC power at the configured current)`:
>   **3.534 kW at 16 A** (the derated test unit) and **~7.07 kW at 32 A** (the
>   non-derated default). Above 16 A efficiency is held at the last measured
>   point and AC power scales linearly with current. `MAX_EXPORT_POWER_KW`
>   stays at the non-derated **7.2 kW** default; set the wallbox max currents
>   to the real derating (16 A here) to plan 3.534 kW.
> - **The harvest current is a decision, not a fixed 3 A.** The manager
>   estimates the current the load-following loop will use from the live grid
>   surplus (`EvseController.current_grid_power`), rounds **up** to a measured
>   efficiency point, and costs the store/export comparison there. Rounding up
>   matters because efficiency improves with current: with the -0.5 A charge
>   bias a 6 A surplus is 5.5 A, which the loop commands as 6 A, and rounding
>   down would have costed it at 5 A (69.7% round trip) and rejected a store
>   that pays at 6 A (73.4%). A 6 A harvest is 0.734 solar → export rather
>   than 0.547 at 3 A, so a strong surplus is stored where a 3 A trickle would
>   be exported. Falls back to 3 A when there is no measurement.
> - **A strong harvest does not always store, because Tier 3 is marginal.** The
>   export plan already commits the pack's spare SoC to the best slots, so extra
>   solar stored now is sold in the next *unused* slot. At 90% SoC with 30.5p
>   already planned, the next unused slot pays 5p, so the surplus is exported at
>   21.4p. The dashboard reason names the committed slot; `Do not charge` is not
>   a claim that no higher price exists.
> - Discharge to cover the house load is assumed at **3 A** (~0.72 kW, the base
>   load), giving a self-use threshold of
>   `(IMPORT_HIGH − margin) × η_chg(I) × η_dis(3 A)` = **12.6p at 3 A**,
>   **17.0p at 6 A** with the default 0.3p margin. Grid-charge arbitrage and
>   export stay at the configured maximum current.
> - **The wear/hurdle term is explicit, not an efficiency haircut.**
>   `IOCTGO_MIN_PROFIT_MARGIN_P_PER_KWH` defaults to **0.3p/kWh delivered**
>   (set 0 to disable). It is a **policy margin**, not a measured degradation
>   figure: it covers marginal wear plus unmodelled actuation/forecast
>   overheads and gives the controller hysteresis. It reduces the Tier 2
>   avoided-import value, is subtracted from the future rate in Tier 3, and is
>   added to the export planner's minimum rate (`IMPORT_LOW / 0.833 + 0.3p` =
>   **12.3p**). The DP will carry it as a provision in its arc cost; if a
>   physical wear term is added later, keep the two distinct.
> - **Missing rates mean 0p, not a special mode.** If the Octopus API has not
>   supplied prices (or only stale prices from a previous day), all current and
>   future export prices are 0p. Tier 1 then stores and the export planner finds
>   no profitable slots. Date-filtered lookups ignore yesterday's prices.
> - The 3 A floor stays for the Tier 2 self-use branch (export now is below
>   the self-use value). Raising it there only affects the 0.7–1.0 kW surplus
>   band, where a 4 A command draws from the grid; a higher floor is a grid
>   top-up decision, not an efficiency gain. The Tier 3 no-store branch derives
>   its own floor from the efficiency curve instead.
> - **The charge floor is derived per case, not fixed, and it gates
>   activation.** When Tier 3 decides not to store for a later sale, the
>   controller stays `LOAD_FOLLOW_BIDIRECTIONAL` so the house can still
>   discharge while a surplus charges. Charging may pay off either by keeping
>   the solar for the house or by storing it for the best unused slot, so the
>   onset is the lower of two break-evens: the smallest measured current whose
>   self-use value `(IMPORT_HIGH − margin) × η_chg(I) × η_dis(3 A)` beats the
>   export price now, and the smallest whose later sale beats it. With a 32.26p
>   peak, 0.3p margin, 19.8p now and 30.4p later the self-use floor is 9 A but
>   the store break-even is 5 A, so charging starts at 5 A. If neither floor
>   exists the charge range is explicitly set to 0 A and the mode reads
>   `Do not charge — no solar current beats the export price`. When a floor is
>   armed but the live surplus cannot reach it, the mode reads `Do not charge
>   yet — will charge from ≥N A surplus`: the floor is conditional, not a
>   claim that the car is charging now. Below the floor exporting pays more; at the floor the
>   round trip (or the later sale) clears the export price. Because the charge
>   minimum is a floor that tops up from the grid, the activation power is
>   `floor × 240 W`, not the fixed 720 W: a 3 A surplus cannot start a 5 A
>   charge and import the other 2 A at the peak price. The two directions are
>   independent, and the previous mode's charge range can no longer persist.
>   6 A was an illustrative break-even point, not a constant.
> - Round trips are **separable products of the two per-direction curves**
>   (`η_chg(I_chg) × η_dis(I_dis)`), not measured matched-current pairs. Do not
>   build a 2D table; carry the actual charge and discharge current per slot.
>   The common cases are asymmetric: 3–12 A solar → max export, max → low
>   self-use, and max → max.
> - The old 0.50 bidirectional and 0.90 discharge constants are gone.
> - Local full test suite: **291 passed, 4 skipped, 10 subtests passed**.
> - Next step: start the DP using the corrected table. The DP should carry the
>   actual charge/discharge power per slot rather than a single round-trip
>   constant, and keep the low-SoC reserve as a separate constraint. See
>   sections 5–7.
> - Deferred future enhancement: online/self-measured efficiency refinement
>   with recency weighting, so the model tracks degradation. Not implemented.
>
> Where the older design brief below conflicts with `REVIEW.md`, `REVIEW.md`
> wins.

This file is a starting point for a fresh session. It records the current state,
the decisions already made, and the plan. It deliberately omits the history of
completed fixes.

## 1. Where we are

- Branch: `efficiency-analysis`, based on `main` at `8a373ab`.
- Recent commits: `98c483c` (analysis tool), `504ede0` (first report),
  `308d606` (measured model, schema-2 tool, tariff-manager integration),
  `54fa671` (second report), `86773b0` (efficiency refinement),
  `6a00577` (cost solar at the actual harvest current),
  `0ef1e5f` (explicit wear cost and 0p missing rates),
  `9f46498` (rename wear to minimum profit margin),
  `7bda518` (dashboard decision line and charge cap),
  `e90647c` (saved-today as a stored-energy spread),
  `c01be8e` (zero and negative export price coverage),
  `2a9b081` (when a zero export price is a loss),
  `a217efd` (explain a negative saved-today figure),
  `693b284` (dynamic discharge activation threshold), `65f4f58` (activation
  docs), `0de721f` (normalised Shelly channels), `46d907d` (house-load floor),
  `319c443` (aggressive activation explanation), `b404816` (finer saved-today
  display), `44a7ca3` (ledger noise guard), `69446a8` (Wallbox transition
  settling), `14e1769` (drop the redundant zero-activation chip),
  `8c5a973` (in-pack and delivered cost bases), `09345b5` (delivered-cost
  range), `7909cad` (INFO decision line once per minute), `ab948af` (Pylance
  narrowing), `7df8cdf` (show the configured margin as `min gain`),
  `18e0f6d` (round the harvest estimate up), `125d451` (name the committed
  slot), `f42f93f` (restore the strip and name the plan in words), `5ecad04`
  (Pylance slot narrowing), `3b1976a` (value the higher unused slot), the
  self-use bidirectional charge floor, the effective charge onset described
  below, `b311c32` (supplier energy sessions: free import and grid support),
  `033e88f` (sessions page and JSON API), `ff5776e` (session markers on the
  strip), `1b1fc94` (wrap the session strip instead of clipping it), the
  forecast/DP roadmap (`53f8bfa`, `f051dcf`), `2d23873` (fixed modes
  reassert their current range), `fa2d5f0` (say "not yet" when the armed
  charge floor is above the live surplus), `58d10a2` (ledger and efficiency
  details on the explanation page), `5ca9e14` (persist the ledger across
  restarts and tariff switches), `7daec77` (daily half-hour energy report),
  and `2177cbd` (extract the report routes so they test without the controller).
- The dashboard links to a separate **Why this decision?** page (`/decision`),
  from both the decision line (`Explanation →`) and the navigation. It
  deep-copies the latest decision snapshot when rendered and deliberately
  does not auto-refresh, so the reader can study it. It states the state at
  decision time, then walks through the shortfall, export-worth, self-use,
  later-sale, break-even, reachability and discharge-activation checks with the
  exact numbers, and gives a plain-language answer for both charging and
  discharging. The snapshot carries the context needed for this
  (`decision_tier`, `store_decision`, `shortfall`, `import_rate_p`,
  `house_floor_soc`, `charge_cap_percent`, `stored_cost_p`, `voltage_v`). The
  page avoids internal tier names. `get_decision_explanation()` on the tariff
  builds it from the same helpers as the control loop. The ledger and
  efficiency table follow the checks, before the closing assumptions. It also
  shows the
  stored-energy ledger captured in the snapshot (DC energy, booked cost,
  in-pack and delivered cost, basis, seed, saved today) with a plain-language
  breakdown of how charging and discharging update it, plus a two-dimensional
  efficiency table: charge current × discharge current, header cells for the
  single-direction efficiencies, and a round-trip percentage in every cell.
  The table follows the configured current limits; above the 16 A measured
  ceiling the model holds the last measured efficiency, which the page states.
- The tariff's stored-energy ledger and today's saving persist in
  `data/state/ioctgo_agile_outgoing_state.json`. `save_state()` writes them on
  a clean shutdown (through `TariffManager.save_state()`) and `cleanup()`
  writes them when switching away; the constructor restores them. The ledger
  crosses midnight and restarts; the daily saving and exported-slot markers
  are kept only when the saved day is today. The interval baseline is not
  restored, so the inactive gap cannot be booked as a saving. Invalid or
  unreadable files fall back to the off-peak price and a fresh SoC seed.
- Two 180-day reports have been generated on the production machine and
  reviewed in `reports/efficiency/REVIEW.md`. The static model in
  `battery_efficiency.py` matches the second run (48.292 kWh / 0.1395 kW).
- `IOCTGO + Agile Outgoing` now uses the measured current-dependent model.
- The tariff dashboard has a compact decision line above the 48-slot strip:
  mode, reason, efficiency actually used, the configured minimum profit gain,
  discharge activation threshold, and the money saved today by cycling stored
  energy
  (charge cost booked on entry, avoided import/export value booked on
  discharge, round-trip loss included). The strip is 40px: the earlier 28px
  compression left the orange `EX` bulk-export badge overlapping the rate
  digits, so it was reverted and the dashboard area's `min-height` raised to
  90px. Planned slots are also named in words under the strip
  (`Export plan: 16:00–16:30 @ 30.5p …`, or `none planned`), because a
  48-cell strip is only ~7px per cell on a phone. Detailed SoC/slot analysis
  stays in the text log. The heuristic's mode line shows the **armed solar
  floor and house gate**, not the live waiting state, so it stays stable
  within a slot; the detailed answer still reports whether the live surplus
  has reached the floor. The line changes when the plan is recomputed. The
  off-peak charge
  ceiling is `min(config.MAX_CHARGE_PERCENT, 97)` and the same ceiling zeroes
  the charge range outside off-peak, so solar cannot overfill the pack.
- Discharge activation is no longer the hard-coded 1 W (aggressive) or 720 W
  (conservative). Aggressive mode scans the house load and evaluates the
  integer current the Wallbox would actually choose at each point, so the
  4 A/5 A efficiency step is included. The stored energy is valued at the
  higher of its ledger cost and the best *uncommitted* export price
  (converted to DC); the hurdle applies the delivery loss at that current
  plus the profit margin. A better unplanned slot therefore raises the gate,
  while planned sales do not. Once a discharge is already running, the live
  gate is recomputed with a zero margin, so the controller holds until the
  trade falls to break-even rather than chattering around the margin. The
  controller also applies `wallbox.start_stop_hysteresis_enabled` /
  `start_stop_hysteresis_a` (default on, 0.2 A at the measured voltage) to
  every load-following 0 A decision: charge and discharge start at the
  tariff's threshold plus the band and stop at the unmodified threshold. In
  signed house power the directions are opposite: discharge starts at more
  positive import, charge starts at more negative export/surplus. This is
  start/stop hysteresis only; neither mechanism changes the chosen current
  level.
  Conservative mode keeps the closed-form
  break-even at the minimum output
  `G* = P_min × (H − P_export) / (P_import − P_export)` and floors the
  activation at `P_min`; when `H ≥ P_import` the controller never starts a
  discharge.
- The three SoC floors are explicit percentages, always ordered
  `hard <= buffer <= bulk`. `hard_floor_soc` (default 25%) is the protection
  floor. `buffer_floor_soc` (default 45%) is the lower discretionary floor:
  house and grid-load coverage may spend down to it with either conservative
  or aggressive discharge, and the DP uses it as its single discretionary
  floor. `bulk_floor_soc` (default 50%) is the higher discretionary floor:
  planned bulk and priority exports stop there. Old
  `absolute_min_soc_percent`, `conservative_soc_lower_limit`,
  `aggressive_soc_lower_limit`, `min_agile_discharge_soc` and
  `house_load_margin_percent` values migrate automatically when the new keys
  are absent; the retired `bulk_discharge_soc_lower_limit` is ignored.
- Priority exports (price above the house-offset break-even) get first claim
  and stop at `bulk_floor_soc`. While one is still ahead, an energy shortfall
  pauses house discharge so the pack is not spent at 3 A first; surplus solar
  may still charge.
- The plan order is priority exports, conservative house coverage, surplus
  exports, then aggressive discharge. Conservative and aggressive coverage
  may both use the buffer; planned exports stop at the bulk floor. Conservative
  coverage wins where the forecast expects it to activate, and aggressive
  slots use only headroom above the buffer that conservative does not need.
- The rolling grid-load profile lives in
  `data/state/load_profile/YYYY-MM-DD.json`. Each file holds sparse 25 W
  time-weighted histograms per half-hour slot for every CT clamp and a derived
  `house` series (`grid − Wallbox AC`, labelled **Grid load (excl. Wallbox)**).
  The planner uses the 90th percentile for conservative coverage and the
  median for aggressive, over the last 28 measured days. Missing days are not
  synthesised; a short window is used directly as lower confidence, and the
  flat configured constants apply only when there is no history at all.  A graceful SIGINT/SIGTERM
  flushes the daily report and the open profile slot; the next run reloads
  both and continues the same half-hour.
- Weather is an optional reporting/research input, never a control
  dependency. `weather.py` wraps Open-Meteo (temperature, GHI, DNI, DHI,
  tilted irradiance and cloud cover), converts the configured compass panel
  azimuth to Open-Meteo's south-zero convention, and caches the normalised
  snapshot at `data/state/weather_cache.json`. There are no default
  coordinates or panel geometry: all four values must be configured before a
  request is made. `WeatherRefresher` checks about every ten minutes, refreshes
  a snapshot older than three hours, and retries failures after fifteen
  minutes. The controller loop and the load-profile report both trigger it in
  the background; weather is never a control dependency.
  `tools/fetch_weather_history.py` uses the archive API for retrospective work,
  caches one JSON file per day under `data/state/weather_history/`, skips
  already-cached days, and writes tidy `timestamp,series,value` CSV. It uses
  the same configured geometry as the live client.  With
  `--source historical-forecast` it uses Open-Meteo's archived forecast runs
  and the `data/state/weather_forecast_history/` cache instead.  The component
  net-grid forecast beat slot persistence in all four seasonal holdouts using
  the historical forecast weather; the winter gain was modest and the
  spring/summer gains were large.
- Local weather observations are an optional, vendor-neutral evaluation and
  fitting input, never a control dependency.  `local_weather.py` stores
  append-only daily JSONL under `data/state/local_weather/`; the HTTP route
  `POST /api/local-weather` and the MQTT topic
  `<MQTT_CLIENT_ID>/local_weather` accept one object or a list with
  `timestamp`, `temperature_c`, `gti_wm2`, `cloud_cover_pct` and `source`.
  With no ingest token configured, only loopback HTTP requests are accepted.
  The forecast remains the control input; local observations are for the
  future forecast-skill overlay and optional model refits.
- `forecast_skill.py` and `web/forecast_skill_routes.py` serve
  `/reports/forecast-skill`.  The page shows weather forecast vs actual/local,
  the historic per-slot solar/heat-pump distribution, the weather-driven
  forecast (P50 and heat-pump P90), actual power, and an error decomposition.
  The decomposition reruns the model with observed weather: forecast vs
  actual is total, forecast vs actual-weather model is weather input error,
  and actual-weather model vs actual is model error.  It uses the holdout
  `model.json` and flags days at or before its training cutoff as in-sample.
- `component_diagnostics.py` and
  `web/component_diagnostics_routes.py` serve the selected-day
  `/reports/solar` and `/reports/heatpump` diagnostic pages.  Each row is one
  clock hour (two half-hour slots) with three normalised power histograms:
  the recency-weighted 28-day measured baseline from
  `data/state/load_profile/*.json`, the current predictor's replay over those
  historical days using observed weather (archive/reanalysis, falling back to
  the historical-forecast weather file when the archive lacks recent days),
  and the selected day's actual distribution.  Archived forecast snapshots
  are translated through the same predictor into markers at their actual
  forecast age, matched near the `T-24/18/12/6/3h` targets.  Solar flips the
  meter sign to generation-positive so inverter standby/drain is a negative
  power, uses `solar_position` elevation `> -6°` (civil twilight) to retain
  boundary hours and omit fully dark hours, and reports civil dawn/dusk.
  Heat pump retains all 24 hours and includes P90 markers.  No
  forecast-conditioned histogram is computed; that awaits a future model
  change.  `weather.py`'s `WeatherForecastArchive` appends every live
  Open-Meteo `fetch()` snapshot with `fetched_at` to
  `data/state/weather_forecast_snapshots/YYYY-MM-DD.jsonl` (cache still keeps
  only the latest), starting from deployment; fixed-lead historical backfill
  via Previous Runs API is a follow-up.  Tests:
  `tests/test_component_diagnostics.py`,
  `tests/test_component_diagnostics_routes.py` and `tests/test_weather.py`.
- `web/load_profile_routes.py` serves `/reports/load-profile`: a p10/p50/p90
  forecast-versus-actual fan chart with a rounded min-to-max axis that includes
  negative solar/export values, a 14-day heatmap with blue positive and green
  negative cells, MAE/bias/p90 coverage, per-slot detail, CSV, and cached
  weather when configured. It is the first report built on the sparse
  histograms and is read-only.
- Grid and EVSE power are resolved from `shelly.grid`/`shelly.evse` into one
  normalised ch1=grid, ch2=EVSE view. The current calculation and the savings
  ledger both read that view, so a non-default CT assignment no longer inverts
  the home power or mis-books energy.
- Supplier energy sessions are a whole-slot overlay on the ordinary price
  logic, stored in `data/state/sessions.json` and shared by the web app and
  the running tariff through the `energy_sessions.session_store` singleton.
  `free_import` makes import 0p for the window, so the same
  `_current_import_rate_p()` prices both the decision and the ledger;
  `grid_support` forces maximum export down to the 25% protection reserve and
  deliberately books no supplier reward. Both are selected on `/sessions` by
  click/drag across half-hour cells. Sessions only apply in smart mode and a
  manual command still outranks them; overlapping windows are rejected.
  Free-import slots are excluded from the export plan. The tariff strip marks
  each session slot with a coloured bar and a legend entry. `ev_away` forces
  those slots idle and can carry an expected distance or direct energy figure.
  The estimate is stored on the session (`miles`, `energy_kwh`,
  `miles_per_kwh`, `margin_percent`), distributed as an exogenous SoC loss in
  the DP and subtracted from the 23:30 projection. The DP rejects a transition
  whose post-away SoC would fall below the configured discharge/export floor,
  so it must reserve the trip energy before the run instead of spending down to
  the hard protection floor. Config keys are
  `ev.miles_per_kwh` (default 3.5) and `ev.away_margin_percent` (default 10);
  the margin covers climate and other unknowns rather than asking for a
  temperature. Reconnect events record the measured `soc_delta` together with
  the session estimate for later learning, and replay drops the forward
  estimate once a measured delta is applied. A confirmed return anywhere in
  the away window - the likely return in the last slot or an earlier
  appointment finish - trims the window to the start of the current slot and
  forces a fresh export plan and DP run from the measured SoC. Design and
  limits are in [`reports/dp/EV_AWAY_ENERGY.md`](reports/dp/EV_AWAY_ENERGY.md).
- **Tariffs observe behind temporary overrides.** Dashboard and schedule
  commands no longer call `stop_tariff()`; they arm a `ControlOverride` above
  the tariff. The configured tariff keeps running its decision path, so SoC
  estimates, planner runs and decision history continue while the car is
  paused, solar-only, bidirectional, OCPP-driven or held until unplugged.
  `stop_tariff()` is reserved for a real tariff switch or shutdown. A manual
  command outranks a scheduled control session. Pause-until-disconnect is a
  button/override, not a session. A one-second transition watcher releases it
  as soon as the cable leaves, records that the car is disconnected, and
  starts a maximum-charge SoC probe when the car returns; the probe ends when
  the reported SoC changes or after 90 seconds, or keeps charging while the
  reading is still below the 5% valid floor or unknown (with a 30-minute
  safety cap). A new high in the raw invalid SoC below 5% restarts that cap,
  so a genuinely rising pack continues to charge. The driver interface exposes
  the raw SoC separately from the filtered value for this test. A reconnect
  is only trusted
  after the connected state has remained stable for 30 seconds, so a flapping
  Wallbox state register cannot start a probe every few polls. If OCPP was
  active when the
  unplug button was pressed, the watcher first ignores transitional Wallbox
  states for one minute; it resumes SMART only if the car is still
  disconnected when that settle expires, otherwise it keeps waiting for the
  unplug. The dashboard names every
  override, including "waiting for car to disconnect" and the probe.
  The pure ownership rules live in `execution_state.py` so they are testable
  without starting MQTT, OCPP or hardware threads.
- **Control sessions.** `home_only`, `bidirectional`, `solar_only`, `pause` and
  `ocpp` are temporary overrides stored alongside the supplier windows in
  `data/state/sessions.json`. `TariffManager.observe(dayMinute)` runs the
  active tariff without applying its actuator tuple. OCPP slots are flagged in
  the daily report and booked at the tariff's off-peak import price only when
  OCPP is on and the Wallbox has actually charged for at least 60 seconds in
  the slot; the handoff alone is not enough.  The timing rule lives in
  `ocpp_slot.py` so it is testable without hardware threads.  An OCPP override
  or session supplies the handoff state directly, so the flag no longer waits
  for the Wallbox API to confirm `ocpp_manager`; and the report's pricing pass
  treats an OCPP session with measured EVSE/DC charging or a rising SoC as
  qualifying even if the live flag was missed.  Loading an older day with a
  tariff source active re-prices those slots and writes the missing flag.
- **Automatic OCPP handoff.** `ocpp_auto.py` chooses the cheapest contiguous
  block in a preferred window, skips overlaps and adds a normal OCPP session
  marked `auto`. The interval is measured from the last handoff's start date
  and clamped to 30 days; manual OCPP sessions count towards it. The schedule
  is re-evaluated on the 20-second control tick and only does work when due.
- **Idle OCPP handoff.** `ocpp_timing.py` supplies a randomised switch window
  (0–120 s in, 60–180 s out). The tariff's `idle_ocpp_window()` finds the
  current contiguous planned-idle run: the DP run's actions under
  `control_hist`/`control_comp`, or the heuristic export plan under
  `off`/`preview`. In DP mode a missing, failed or non-covering run returns
  no window, so a heuristic fallback never hands the car to OCPP.
  Free-import, grid-support, EV-away, off-peak and any planned
  charge/export/follow action break the run, and a control- or hybrid-mode
  change holds the handoff off for five minutes. The one-second controller
  watcher arms an `idle_ocpp` override inside that window and releases it at
  switch-out; an automatic OCPP session adopts an existing idle handoff
  instead of toggling OCPP again. While an active idle handoff owns the
  Wallbox, `/api/learning-mode` and the config form refuse a control-mode or
  hybrid-discharge change until the user cancels it (the dashboard's
  **Return to smart** button); a planned switch is cancelled by the mode
  change instead. Any dashboard command immediately dismisses the current
  idle run, so a manual override is not followed by the same handoff
  re-arming when it ends. `/api/ext_status` publishes the planned
  switch-in/out and its source; the dashboard shows them with a button that
  cancels a planned switch or leaves an active one early. The optional
  `ocpp.auto_randomise` switch applies the same timing to automatic sessions
  independently.
- **Control-loop watchdog.** `control_watchdog.py` is a daemon thread that
  receives a heartbeat from every main-loop pass. If no pass completes for
  120 s it logs an error containing every live thread's stack, so a blocked
  lock, a stalled I/O call or an accidental unbounded loop is diagnosed in
  the log instead of presenting as "the controller is running but the plan is
  stale and overrides are ignored". It repeats every five minutes while the
  stall persists. The 1 s transition/idle watchers and the scheduled-event
  and session-sync calls are also isolated so an exception in one of them
  cannot stop the loop.
- **Link health.** `poll_health.py` keeps a bounded rolling history of
  successful/failed polls for each Shelly and the Wallbox. `/api/ext_status`
  returns 1/5/60-minute success rates and the age of the last success, so the
  existing one-second dashboard poll renders a compact status row without any
  extra device traffic. A poll is one complete read; internal retries are not
  counted separately.
- **Wallbox transition labels.** `OCPPManager.transition_status()` reports
  "To OCPP" or "From OCPP" for at least 60 s after a request (3-minute
  timeout, cleared early on persistent API failure).
  `WallboxThread.restart_status()` reports "Restarting" from a successful
  reset request until the first successful Modbus read after a 90-second
  minimum, with a 10-minute timeout. `EvseController.get_wallbox_state_label()`
  puts these in the measurements' Wallbox State row; reset takes priority.
  `get_transition_status()` returns the latest event's label, age and active
  flag; a line to the right of Help shows `OCPP On 30s ago`,
  `OCPP Off 40s ago` or `Restart 326s ago`, keeping the timer for 10 minutes
  after the label clears. `/api/ext_status` recomputes all of this on each
  poll so elapsed seconds keep moving. The command row has a red **RESET**
  SVG button left of Help, shown only when the Wallbox credentials and serial
  are configured; manual resets start the label immediately, and automatic
  resets are suppressed while a reboot is in progress. Dashboard command
  buttons use the supplied icons by default; `ui.use_icon_buttons: false`
  switches them to the text abbreviations (UNPLUG, SOLAR CHG, MAX CHG, …).
- **Three-tier prices and presets.** `price_tiers.py` resolves a
  standard/cheap/peak table with multiple wrap-aware windows and rejects
  cheap/peak overlap. `tariffs.preset` carries the windows (`iog_agile`,
  `iog_outgoing`, `iog_prime`, `iog_no_export`, `octopus_go`, `cosy`,
  `flux`, `agile_import`); the six `prices` values are what users normally
  edit. The IOctGo variants, standard Octopus Go, Cosy Octopus and Flux use
  the same controller, so they differ only in import/export pricing and
  timing, not control logic. Standard Go uses the 00:30–05:30 cheap window
  and does not auto-trigger OCPP; the Intelligent variants use 23:30–05:30.
  Cosy uses three cheap windows (04:00–07:00, 13:00–16:00, 22:00–24:00) and a
  16:00–19:00 peak window; its starter prices are the current South Wales
  values (14.10/28.75/43.13p) and remain editable.
  `charging.solar_period_max_charge` is Cosy-only: it caps the 13:00–16:00
  charge so the afternoon grid charge leaves room for solar. Flux is coupled:
  cheap 02:00–05:00, peak 16:00–19:00, and its own export prices
  (16.14/26.73/37.33p import and 4.71/11.10/30.26p export for
  cheap/standard/peak, editable). It always uses its own import and export
  windows and ignores `export_source`. `agile_import` fetches the Agile
  import half-hour series and is DP-first: use EV Readiness for planned
  charging and let the DP cherry-pick cheap or negative-price slots. Its
  minimal fallback charges from solar, covers the house on price, and charges
  at maximum only for negative import prices. The readiness planner extends
  to the target deadline when prices are available; when tomorrow’s Agile
  import series is not published, it sets a checkpoint SoC at the end of the
  known horizon based on the maximum charge gain, so the target stays
  reachable. Only Intelligent Octopus Go uses OCPP; standard Go, Cosy, Flux
  and Agile import do not auto-trigger it. `export_source` is independent of
  the import preset for the others: `agile` uses the fetched series, `tiers`
  uses the fixed export prices (Outgoing, Prime or Flat Rate), `zero` is a
  real 0p export, and `none` is an unknown/no export tariff. A mismatched
  preset leaves a tariff on its legacy bands rather than applying another
  product's prices.
- **Network discovery and connection tests.** `discovery_service.py` runs the
  `evse_discovery` proof-of-concept scanner once at a time in a background
  thread and exposes `/api/discovery/start` and `/api/discovery/status` for
  the config page. The scanner is imported from
  `src/evse_discovery/evse_discovery`; the service puts that directory on
  `sys.path` so the flat development layout works without a package install.
  Scans are capped at 1024 hosts per interface. `check_wallbox` reads a
  Wallbox Modbus status register and `check_shelly` fetches the Shelly
  `/status` endpoint; `/api/connection-test` dispatches to them. The config
  page fills the address fields from discovery results and tests unsaved
  values before the form is submitted. `start()` accepts an explicit
  `extra_networks` list and always adds /24s derived from the configured
  Wallbox and Shelly addresses. This is what makes discovery work in a dev
  container: the process only sees the Docker bridge, but the configured
  Shelly hostnames resolve to the real LAN and seed that subnet. The config
  page also exposes an **Extra networks** field for a fresh install or a
  VLAN. The scanner still skips any network with more than 1024 hosts. The
  Wallbox probe first checks TCP 502 and retries a host that accepts it, so a
  busy controller or a transient Modbus close does not make the Wallbox
  disappear from the results. Shelly results include each meter channel's
  power, rounded to the nearest watt, and an integer total; the config page
  shows them in a separate Power column.
- **Dashboard quick-start checklist.** `web/setup_checklist.py` inspects the
  config and returns the Wallbox address, Shelly address, grid/EVSE monitor
  assignments, tariff/prices, SoC floors, vehicle profile and control mode as
  status items. The four hardware items always block the dashboard card; a
  review item blocks when its value is invalid, and the vehicle profile item
  blocks until the first vehicle is explicitly configured. The card
  disappears when everything blocking is ready. `index()` wraps the check so a
  configuration error can never stop the dashboard rendering. The config page
  embeds a sticky live version in its right-hand column: the browser
  re-evaluates the form on every input/change, uses the Wallbox/Shelly
  connection-test state, and turns each item red or green with a summary
  count. The config page anchors are `#wallbox`, `#shelly`,
  `#device-assignment`, `#soc-floors`, `#vehicle-profile`, `#tariff-prices`
  and `#learning-mode`.
- **Guided first-run setup wizard.** `web/setup_routes.py` serves `/setup` and
  the six-step `templates/setup.html` form: hardware (discovery, connection
  tests, monitor assignments), tariff/prices, battery floors, first vehicle
  profile, control mode and review. It reads the current settings as defaults,
  validates each step in the browser, repeats the validation on POST
  (including `hard ≤ buffer ≤ bulk`, the charge cap and the monitor/address
  pairing), and saves through the normal `Config` properties and
  `config.save()`. The vehicle step asks for label, nominal capacity, optional
  LeafSpy SOH and notes only while `vehicle_profiles.first_vehicle_configured()`
  is false; it updates the legacy profile in place via
  `configure_first_vehicle()` and leaves an already configured profile
  read-only. It writes only the fields it presents. `simulator` in the
  Wallbox field is stored as `wallbox.use_simulator` with an empty URL, so the
  driver really uses the simulator. The wizard deliberately defaults to
  Preview and treats the EVSE monitor as required, matching the dashboard
  checklist. The completion page links to the dashboard, configuration and EV
  Readiness; the running controller may need a restart to use the new
  addresses, learning mode and vehicle capacity. Tests:
  `tests/test_setup_routes.py`.
- **Dashboard power history.** `history_store.py` keeps a one-hour raw ring
  and a 24-hour 10-second bucket ring. The dashboard's **Graph period**
  selector covers 5 min–24 h; the server downsamples each request to roughly
  240–360 points with per-channel min/max, and the browser keeps a fixed
  wall-clock x-axis so a poll gap is visible. The first request returns the
  whole window; later polls pass the last bucket timestamp as `since` and
  receive only updated/new buckets. `/api/status/history` keeps its original
  last-300-point response when called without parameters. On shutdown the
  store is written to `data/state/history_graph.json.gz` and restored on the
  next start, dropping samples outside the retention windows.
- **Dual device addressing.** `device_address.py` keeps the last known IP in
  the legacy URL fields and a stable hostname beside it. Shelly and Wallbox
  pollers resolve the hostname only after a failure threshold, verify the
  Wallbox `WBxxxxxx` serial or Shelly MAC against the stored identity and
  device response, then update and persist the new IP. The
  `FallbackThrottle` prevents a DNS lookup on every failed poll; IP-only
  installs do no DNS. The configuration page exposes the fallback hostname,
  identity and prefer-IP control, and discovery fills them from reverse DNS.
  Design and limits are in
  [`reports/onboarding/ADDRESSING.md`](reports/onboarding/ADDRESSING.md).
- **Daily half-hour energy report.** `daily_report.py` keeps one JSON file per
  local day in `data/reports/daily/`, fed from `EvseController.update()` on
  every Shelly sample so it runs in SMART, FREERUN, PAUSE and OCPP alike. It
  integrates instantaneous power (never the reset-prone Shelly counters),
  splits intervals at slot boundaries, caps a gap at 300 s and records
  per-series coverage. `grid`, `evse`, `solar` and `heatpump` are semantic
  roles when configured; the daily report labels the assigned solar and
  heat-pump channels accordingly. Every other in-use channel is a named in/out
  meter, and `battery_dc` comes from Wallbox `dc_voltage × dc_current`.
  Missing data is `null`, never zero. The config page assigns each role to a
  single `Shelly 1`/`Shelly 2` channel and marks whether solar and a heat pump
  are present at the property; the internal keys remain `primary`/`secondary`
  for history continuity. The assignment dropdowns, setup wizard and setup
  checklist use each channel's configured name and abbreviation rather than
  the generic Shelly/channel numbers, a channel can be named even when it is
  not marked in use, and empty labels fall back to `Channel N`/`ChN`.
  Each Shelly channel also has an advanced `power_scale` calibration factor
  (default 1.0) applied in the Shelly driver to reported watts and accumulated
  energy, for correcting a wrong-size CT clamp.
  Import and export prices are frozen into each slot when it closes; the
  shared `slot_prices.price_book` reads or fetches the Agile cache in
  `data/state/agile_rates/YYYY-MM-DD.json`. `slot_prices` replicates the
  tariff's 23:30–05:30 band and free-import override. The tariff fetches
  today's and tomorrow's Agile series in one request and publishes both to
  the price book; a 46-slot day is complete at 23:00 and a 48-slot day at
  23:30.  New rates set a shadow re-plan flag so the policy surface updates
  in the same slot rather than waiting for the next one.  The tariff exposes
  `saved_for_slot(day, slot)`
  from a persisted `[48]` array whose sum always equals `saved_today_gbp`;
  `TariffManager` registers that provider only while a suitable tariff is
  active, so the report shows `—` rather than £0 when no tariff is running.
  The page is `/reports/daily` (today and earlier days), with JSON at
  `/api/reports/daily/<date>` and CSV at `/reports/daily/<date>.csv`.
  Today's page refreshes once a minute; historical pages are static. Clock
  change days keep 48 local rows and are flagged. The controller saving is a
  separate attribution and is never folded into net cost. The routes live in
  `web/daily_report_routes.py`, so they are tested with a plain Flask client
  without starting the controller or its meter threads.
- **Fixed modes own their current range.** `setControlState(CHARGE)` and
  `setControlState(DISCHARGE)` reassert `min = max` on every call, not only
  when the state changes, and every max-rate decision returns its range
  explicitly. This is load-bearing: the SoC-unknown branch enters CHARGE at
  3 A, and without the reassert a later free-session or off-peak decision
  stayed at 3 A while the dashboard correctly reported the maximum
  (`2d23873`). Load-following ranges are still applied on transition only,
  because `set_home_demand_levels()` refines them immediately afterwards.
- Deferred: prefer the Wallbox Modbus `ac_power` as the EVSE term (guard on a
  fresh `last_update` and exclude `COMMS_FAILURE`), with the configured Shelly
  channel and power model as fallbacks. Not implemented for control. The daily
  report already uses the configured Shelly EVSE channel when present and the
  fresh Wallbox `ac_power` otherwise.
- The DP is implemented in `planner/dp.py` (pure Python, integer currents,
  measured current-dependent efficiency) with the input builder in
  `planner/inputs.py`. It is running in **shadow mode** from
  `IOctGoWithAgileOutgoingTariff.get_control_state`: it re-solves only when
  its inputs change or the recorded plan no longer covers the current slot,
  then looks up the policy surface for the current estimated SoC. It does
  not re-solve merely because a new half-hour slot starts or because SoC
  moved. Input changes that trigger a solve are: first plan; learning or
  hybrid mode change; fetched import/export rates actually changing; the
  live component model or weather forecast changing when the component
  forecast is used (Learn forecast and its preview); an enabled free-import,
  grid-support or EV-away session changing; an EV readiness target being
  declared, replaced, completed or cancelled; vehicle departure/return; and
  the DP solver version changing (`SOLVER_VERSION` differs from the recorded
  run). Control sessions remain overrides and do not trigger a DP solve. A
  plan is trusted while it covers the slot; age alone no longer discards it.
  A forced replan (including a learning/hybrid mode change or an EV return)
  keeps the previous run and policy surface in force until the replacement
  succeeds; only a real EV departure clears them. It never changes the
  heuristic's control decision.
  `ENABLE_SHADOW_PLANNER` turns it off globally; tests disable it and enable
  it per instance.
- **Vehicle profiles and guarded vehicle change (branch
  `feature/vehicle-profiles`).** `vehicle_profiles.py` stores a persistent
  `state/vehicles.json` timeline. Existing history belongs to the `legacy`
  profile (`Vehicle 1`, nominal 59 kWh, measured 48.292 kWh effective). The
  configuration page has the only change control: a confirmed form with a
  typed safety guard, labelled notes, nominal pack size and optional LeafSpy
  SOH percentage. Leaf/e-NV200 nominal sizes map 30 -> 30, 39/40 -> 39 and
  59/60/62 -> 59; other sizes are accepted directly. New profiles start at
  80% of normalized nominal (30 -> 24.0, 39/40 -> 31.2, 59/62 -> 47.2 kWh)
  without SOH, or at normalized x 0.8846 x SOH when SOH is supplied (for
  example 59 kWh at 90.56% -> 47.26 kWh), and copy the previous efficiency
  points with the new capacity for later recalibration. The card can also
  update the active profile's capacity from a new SOH reading while
  preserving the stored-energy ledger. The old
  `tariffs.ioctgo.battery_capacity_kwh` field was removed from the
  web config; its value feeds the legacy profile. If connected, the change is
  persisted as pending and completed when the new car's reconnect is
  confirmed; if disconnected it applies immediately. Completion archives the
  old profile/ledger snapshot, cancels any active one-off readiness target,
  resets the SoC estimator/retained DP/policy caches/ledger/savings and saves
  a fresh state file. Site data is untouched. The active Agile tariff loads
  its effective capacity and efficiency model from the current profile.
  Merged with `release/v1.2.0` on 2026-12-21; the vehicle profile card sits
  in the **Battery & SoC** category and is included in category search.
  The first-run wizard's **Vehicle** step now sets up the first vehicle in
  place when the legacy profile has not been explicitly configured (marker
  `configured_at`, or a non-legacy id / SOH / pending change for old files),
  and otherwise shows the profile read-only. The setup checklist includes a
  blocking **Vehicle profile** item until it is configured.
- **Smooth vehicle-model fitting and validation (branch
  `feature/vehicle-model-fit`, observational).** `vehicle_model_fit.py` fits a
  smooth 10%-knot capacity curve (Wh per 1% SoC), monotonic efficiency and
  AC-power curves over current (3,4,6,8,10,12,16,24,32 A knots), and a lumped
  active/thermal load `P_aux` jointly from clean adjacent transitions and
  settled segments. Robust Huber regression, data-presence guards and bounded
  daily changes protect against outliers. A candidate model updates daily by
  `alpha_n = max(0.05, 1/(n+4))`; the active model stays fixed until a rolling
  7-day out-of-sample comparison (energy-weighted transition AC prediction,
  efficiency and AC-power loss; requires >=3 scored days, >=4 transitions,
  >=2 segments, combined loss >=5% better and components within 1.05x+0.01)
  promotes it. Last 3 active revisions are retained. `tools/fit_vehicle_model.py`
  runs the offline fitter/validator; `state/vehicle_models/<vehicle_id>.json`
  stores active/candidate state. On the copied 15-day production telemetry:
  541 transitions, 1549 segments; candidate combined 0.1209 vs active 0.1245
  (2.9% better, below 5% margin; efficiency improved 0.059 -> 0.038 but power
  degraded 0.021 -> 0.035), so no promotion. Planner/SoC estimator are not
  switched to the fitted curve model yet.
- Passive battery telemetry (`battery_telemetry.py`) records settled power
  segments and SoC-step transitions. The one-point energy table uses only
  directly observed adjacent SoC transitions: multi-point jumps stay in the
  raw log but are not split across missing levels, and transitions tagged
  after connection, reconnection, a telemetry gap or a true direction change
  are excluded. Mixed-direction intervals are discarded rather than netted.
  An SoC change while charging or discharging was dormant is marked and
  excluded, and arms exclusion of the next transition regardless of
  direction. The raw record keeps the skip reason for audit and future
  analysis. The battery telemetry page filters rows to the active profile
  timeline and displays a robust charge-session capacity estimate alongside
  the active profile's effective capacity; the estimate groups contiguous
  same-direction transitions so paired BMS reporting jumps cancel.
- The continuous SoC estimator (`planner/soc_estimator.py`) integrates the
  measured Wallbox AC power through the efficiency model and anchors to the
  coarse Wallbox report with a capped Kalman correction. It and the last
  reported SoC are saved in the tariff state at shutdown and restored across
  a quick restart (within 60 seconds, same vehicle/capacity); stale restarts
  or a vehicle/capacity change discard them, and the first valid report seeds
  the filter. During the restart gap before the BMS reports a valid SoC, the
  restored estimate stands in for the unknown reported value so the
  heuristic/DP do not fall into the unknown-SoC charge branch and the
  restored idle OCPP handoff stays stable. An unplug clears it, a confirmed
  reconnect anchors to the freshest raw/valid report, and a 10 pp or larger
  report jump while connected re-anchors it without forcing a DP re-solve;
  the policy lookup uses the re-anchored estimate. Verified on the 1.2.0
  production soak (2026-12-16): after an unplug and about half an hour away,
  reconnecting showed the Kalman model at 36% matching the BMS report of 36%.
- OCPP keeps the Wallbox in FREERUN, and its raw Modbus state register reads
  DISCONNECTED (0) for the whole handoff, not only for the short
  switch-blanking window. Disconnected readings are therefore masked while
  OCPP is switching or owns the charger. Without this the 1.2.0 soak cycled
  OCPP every ~90 seconds: blanking expiry was mistaken for an EV departure,
  clearing the SoC estimate and the retained DP run, falling back to the
  heuristic and releasing the idle OCPP handoff.
- `planner/history.py` appends what the planner saw and chose, one SoC sample
  per slot, the heuristic mode in force, and the selected live DP action, to
  `data/state/planner_history/YYYY-MM-DD.{runs,soc,decisions,vehicle,live}.jsonl`.
  JSONL was chosen over SQLite for the first slice so files stay inspectable
  and need no migration. Runs now store the planner parameters and the
  efficiency model table so the policy can be replayed exactly; decision
  records store the actual returned `ControlState` and message. Live actions
  are appended when the selected DP action changes or a new slot begins, so
  the plan report shows commanded policy actions separately from the recorded
  path.
- **Planner-history compression (branch
  `feature/planner-history-compression`).** Completed history through the day
  before yesterday is compressed with xz preset 6 to
  `YYYY-MM-DD.<kind>.jsonl.xz`; yesterday and today remain plain append-only.
  `PlannerHistory` transparently reads either form, merges a late plain
  companion after an archived day, and checks the compressed content hash
  before atomically replacing the original. The controller starts one
  background archive pass at startup and once per local day, outside the
  control loop. The manual tool
  `evse_controller.tools.archive_planner_history` archives existing files
  immediately (`--directory` and `--through` supported). Benchmarked on
  production `2026-12-15.runs.jsonl`: 16.9 MB raw -> 0.16 MB xz (105x), with
  negligible report-read decode time. The copied production history directory
  was 206 MB across 162 JSONL files before archiving.
- The plan report shows the last decision in each slot and deliberately does
  not carry it into future slots. This matters because the controller has not
  reached those slots yet; showing the previous mode there described the
  future with hindsight the system did not have.
- `web/plan_report_routes.py` serves `/reports/plan`: planned versus estimated
  versus reported SoC, actual EVSE energy, heuristic mode, prices and sessions,
  SoC MAE/bias/worst error, planned versus actual cost and energy, CSV and JSON.
  The plan-basis selector supports latest-in-force (default) and midnight run;
  baseline comparison runs are filtered out of control_comp and the live DP
  action is shown in separate columns from `live.jsonl`. The earlier
  slot-start decision basis was dropped because 1.2.0 no longer solves at
  every slot boundary, leaving most slots blank. The daily report now records
  signed time-weighted EVSE AC current and peak magnitude per slot (`current.evse`);
  `/reports/plan` shows the measured average/maximum beside planned and live
  current, API and CSV. Remaining visited-cell/selected-action policy overlays
  are recorded in [`reports/plan/PLAN_DAY_VIEW.md`](reports/plan/PLAN_DAY_VIEW.md).
- `web/value_report_routes.py` serves `/reports/value`: measured battery
  throughput, equivalent full cycles, charge/discharge/round-trip efficiency,
  SoC range, money and saving per cycle over 7/30/90 days, with CSV and JSON.
  It aggregates the daily energy reports and does not rebuild the saving.
- `web/component_report_routes.py` serves `/reports/component`: one configured
  series per day, half-hour in/out bars, 14-day history, slot detail and the
  cached temperature/tilted-irradiance overlay. It never fetches weather on a
  page load and falls back to the first configured series if the query is
  unknown.
- `web/export_report_routes.py` serves `/reports/export`: achieved versus day
  average/best export price, top-quartile energy share, zero-price export and a
  capacity-limited perfect-foresight ceiling over 7/30/90 days. The ceiling is
  explicitly hindsight, not a control target.
- `web/data_quality_routes.py` serves `/reports/data-quality`: daily report,
  slot, price, SoC, load-profile, plan, estimator, decision and weather-cache
  coverage over 7/30/90 days. A completed day is good only when all 48 slots
  have measured data, a grid reading and a frozen price; today is not scored.
- While Learning mode is in `preview`, the shadow planner also computes a
  second in-memory DP plan with the live component load forecast when
  `data/analysis/net_grid_model/model.json` and a recent weather snapshot are
  available.  The dashboard shows both actions, e.g.
  `Would: Charge 11A · Component: Charge 12A`.  The component plan is not
  written to planner history, so it does not replace the recorded-load
  baseline used by the backtest.  If the model or weather is missing or stale,
  only the recorded-load preview is shown; weather is never a control
  dependency.  The live preview prefers
  `data/analysis/net_grid_model/live_model.json`, fitted on all recent data
  with `evaluate_net_grid_forecast --fit-all`, and falls back to the holdout
  `model.json` used by the backtest.
- `live_model_fit.py` and `tools/live_model_job.py` run the live-model fit
  once per local day after the configured hour.  The scheduler starts one
  low-priority worker, tracks `job.json` under `data/state/live_model_fit/`
  and marks a dead worker `interrupted`.  The worker refreshes the Influx
  analysis export when InfluxDB is enabled, or builds records from
  `data/reports/daily/*.json` when it is not, and refreshes the historical
  forecast weather. It also runs the archive/reanalysis weather refresh for
  `data/analysis/weather_history.csv.gz` through yesterday (best effort: a
  failed archive refresh is stored as `archive_weather_error` on the job and
  leaves the old archive and model fit intact).  The daily-report path needs labelled solar and heat-pump
  series (matched case-insensitively).  It fits on complete historic days
  only, and atomically replaces `live_model.json`.  A skip or failure leaves
  the old model in place and is retried the next day.  The config page shows
  the latest job status and source.  The default minimum is 14 measured days;
  the array kWp and weather geometry must be configured before the job will
  start.
- `planner/backtest.py` and `tools/dp_backtest.py` replay the first Learning
  mode preview plan of each day against the measured grid load and frozen
  prices. The tool compares DP grid cost with the heuristic's actual cost, SoC
  MAE/bias and the planned-versus-actual action match rate. It is first-order:
  it does not re-solve battery constraints or supplier rewards. This freezes
  the start-of-day plan, so it is a sanity check rather than a rolling
  simulation; a rolling re-solver is the next confidence step. Each row
  carries `solver_version` and `solver_mode` so legacy and current planner
  generations can be separated.
- The backtest page can start a re-solve job with scope `first_plan` or
  `rolling`.  The web process writes a job spec, launches
  `tools/backtest_job.py` as a separate low-priority process, and polls
  `job.json`; one job runs at a time.  `first_plan` re-solves the first
  recorded plan of each day.  `rolling` re-solves at every slot using the
  latest recorded plan available at that time and carries the SoC forward;
  the state source can be the simulated path or the recorded estimate.  The
  baseline can be the first plan or the plan in force at each slot.  Vehicle
  disconnect/reconnect events live under
  `planner_history/YYYY-MM-DD.vehicle.jsonl`; rolling leaves fully
  disconnected slots idle and applies the measured reconnect SoC delta,
  clamped to 10–97%.  Results live under `data/state/backtest_jobs/<job_id>/`
  (`job.json`, `days.jsonl`, `summary.json`) and never modify the recorded
  planner history.  A stale `running` job whose PID has gone is marked
  `interrupted` on the next listing or start.  The A/B summary separates
  baseline-vs-heuristic, re-solved-vs-heuristic and solver improvement; the
  per-day table shows vehicle-event and away-slot counts.  The A/B page also
  shows planned end-of-day SoC and a terminal-value adjustment: the raw
  improvement is grid cost only, while the SoC-adjusted improvement adds the
  value of the difference in stored energy using the planner's capacity and
  terminal energy value.  This prevents a plan that ends with more energy from
  looking worse on grid cost alone.
- The re-solve job also has a `load_source` of `recorded` or `component`.
  `component` replaces only the re-solved run's load inputs with the fitted
  `ComponentLoadModel` forecast (baseload + heat pump − solar), using the
  historical forecast weather CSV.  Prices, sessions, follow gates and the
  initial SoC stay recorded, and the baseline always keeps the recorded load.
  The model defaults to `data/analysis/net_grid_model/model.json` and the
  weather to `data/analysis/weather_forecast_history.csv.gz`; a day with
  missing forecast weather is skipped and listed on the A/B page, never
  filled with a synthetic zero.
  The model records `training_end`, and the route refuses a backtest whose
  first day with recorded runs is on or before it, so a component comparison
  cannot score days the model was fitted on.  Empty leading days in the
  requested window are skipped and do not trigger that check.  Job rows and
  `job.json` record the load source.
- `web/backtest_routes.py` serves `/reports/backtest`: the same comparison over
  7/30/90 days as cards, a daily delta chart, a day table, CSV and JSON. It
  shows an explanation rather than a score before any shadow plan exists.
- `planner/dp.py` exposes `policy()`, a backward DP over slot × SoC. It returns
  the chosen action, real energy cost-to-go, a target-penalised ranking value,
  target reachability and per-cell decision margin, plus `options()` for every
  feasible current at a selected cell. Actions are strictly integer currents
  (0 A idle, then the configured minimum through the configured maximum in
  each direction); the measured efficiency/AC-power curve is still evaluated
  at each integer point. `web/policy_report_routes.py` serves `/reports/policy`
  with a mode/margin/current heatmap, price and session strips, planned and
  estimated SoC paths, selected-slot bands, an action options table and an
  explanation. High SoC is at the top; labels are every 10% at 1% resolution
  and every 5% at 0.5%, repeated on the right edge with faint horizontal
  guides. Cells within 1p of the next-best mode are hatched as near-ties.
  Policies are replayed from recorded run inputs; old runs without planner
  parameters show a caveat, and a run with no load profile shows a prominent
  no-load warning. A run with a readiness target is rebuilt in the same
  approach, guard and post-deadline phases as the live plan, so the heatmap
  matches the recorded plan rather than treating the deadline as the horizon
  end.
- **Learning mode** is the user-facing name for the DP planner.
  `learning.mode` accepts `preview` (default), `control_hist`, `control_comp`
  or `off`; `control` is an alias for `control_hist`. Preview is
  **Heuristic**: the heuristic stays in control while Learning mode records
  plans, SoC estimates and decisions. `control_hist` (**Learn history**) hands
  the actuator to the DP using the recorded load profile; `control_comp`
  (**Learn forecast**) uses the weather-driven component forecast. Off is the
  heuristic-only mode and stops the observer history.
  The dashboard has a persistent three-button selector — **HEURISTIC**,
  **LEARN HISTORY**, **LEARN FORECAST** — backed by
  `POST /api/learning-mode`; the config page offers the same modes plus Off.
  The choice is saved in `learning.mode`. The heuristic always runs first in
  a control mode so its observer history, SoC samples and export plan stay
  warm, then the DP action replaces the actuator tuple. If the selected run is
  missing, does not cover the current slot, or the solver fails, that slot
  falls back to the heuristic and the dashboard says `heuristic fallback`. The heuristic's
  priority branches (off-peak, free energy, unknown SoC, protection) are still
  evaluated and recorded first. A valid DP action replaces the actuator tuple,
  except when SoC is unknown or the solver fails, where the heuristic result
  stands; the DP has its own protection and discharge floors.
  Follow actions use the DP's modelled minimum current as the floor but the
  Wallbox maximum as the ceiling: the modelled maximum is not an actuator cap,
  so a higher actual house load or solar surplus is still followed.
  Bidirectional actions use the Wallbox minimum in both directions and the
  DP's gate; the dashboard label says `solar up to +XA house cons from YW
  (~ZA)`, not `>=XA`, because the DP's discharge current is a modelled maximum
  rather than a floor. When the gate is at or below the minimum output, the
  label shows the discharge floor instead — `house cons ≥3A` — rather than a
  misleading `0W (~0A)`. The conservative gate is the minimum discharge current
  (3A) converted at the measured grid voltage: about 720W at 240V and 690W at
  230V. Aggressive load-following is an economic power break-even, also
  evaluated at the measured voltage. Solar charge activation follows the same
  rule: the charge-floor current times the measured voltage, so a 3A floor
  starts at about 690W at 230V rather than a fixed 720W. The planner's
  internal load-to-current model uses `wallbox.nominal_voltage` (default
  240V), while live activation uses the measured voltage. A DP action that
  would discharge past the absolute floor or charge past the cap falls back to
  the heuristic for that slot.
  Each run stores `solver_version`, `solver_mode` and `load_source`
  (`recorded` or `component`). `control_comp` records the component run as
  well as the recorded baseline; the policy map shows the latest run, so it
  shows the component plan in that mode and the recorded baseline otherwise.
  Backtests filter out `load_source="component"` runs so the recorded-load
  baseline stays clean. `SOLVER_VERSION` in `planner/version.py` must be
  bumped whenever a planner change can alter an action or its cost. The
  policy and backtest pages show the version.
- The shadow planner uses a configurable **0.1%, 0.5% or 1% SoC grid**
  (`planner.soc_step_percent`, default 0.1% = 1001 states per slot; 0.5% =
  201; 1% = 101) to trade solve time against transition granularity.  The
  default remains 0.1% because production solves can take many seconds and
  rounding artefacts are worse on coarser grids.  The policy report displays
  1% and 0.5% resolutions.  Watch for sawtooth current choices or perverse
  adjacent fixed discharge/charge slots when using coarser grids.  A 31-day
  production replay at 0.1/0.5/1% found immediate-loss adjacent fixed action
  pairs at 0.5% (5) and 1% (17) but none at 0.1%; the remaining
  opposite-direction pairs were profitable off-peak export/import arbitrage.
  Forecasts use measured days only, up to 28 days; missing days are not
  synthesised as zero or as a base-load prior. One measured day is used
  directly, and the measured-day count is the confidence signal: fourteen or
  more days are the confident window, fewer are low confidence. The DP input
  is the net grid load before the Wallbox (`grid − Wallbox`), stored under the
  legacy profile key `house` so existing files keep working; the user-facing
  label is **Grid load (excl. Wallbox)**. New inputs record
  `load_source="profile"` or `"fallback"`; historical runs with `"blended"` or
  `"prior"` remain labelled as such. The DP-control switch must stay disabled
  until at least one measured day exists, with a warning that very short
  history may make decisions unreasonable. The DP prunes only arcs that cannot
  be feasible or are dominated: unidirectional follows when a bidirectional
  arc is feasible, direction arcs at the cap/floor, and fixed currents that
  round to the same SoC step.  For fixed charging the highest current in a
  collision is retained, because it delivers more actual energy at no worse
  charging efficiency; fixed discharging retains the cheapest current.  The
  filtered list is cached per SoC band; the plan and policy costs are
  unchanged against the unpruned filter.
- **Whole sparse load histograms (branch `feature/dp-histogram-input`).**
  Every non-empty bin in the merged profile becomes one time-weighted sample
  at its bin centre; the former 24-group condensation cap is removed, so the
  observed shape and tails reach the expected-cost arcs unchanged.
  `SOLVER_VERSION` is `dp-2026.12.18a` (bumped from `dp-2026.12.17b`), which
  forces one fresh plan on deployment.  The current 28-day production
  profiles have 52–215 bins per slot (average about 105) versus at most 24
  groups before, so persisted `load_samples` in run JSONL grow roughly in
  proportion (earlier estimate 4–6×) and solve time may rise slightly.  Tests
  cover the ungrouped profile output and pass-through into the planner input.
- **Experimental hybrid discharge arcs.** `PlannerSlot.follow_hybrid_floors`
  holds `(floor current, conservative gate, aggressive gate)` entries and adds
  floor-plus-follow arcs alongside the normal fixed and pure-follow arcs. The
  offline harness `tools/hybrid_arc_experiment.py` compares the three arc
  classes on synthetic and recorded days. Production results: on the load-only
  replay aggressive had the highest net saving; on the SoC-aware replay
  aggressive was also the best variant (207 improved, 48 worse, net 759p,
  average gain 4.47p, average loss 3.45p, worst −11.99p, gain/loss 5.58).
  Those figures predate the limit-floor prune below. The local recorded
  history is now too small to reproduce the full 207-case replay; the
  synthetic SoC-aware aggressive case still improved 5/0 (15.4p) after the
  prune.
  Conservative and balanced had worse tails and lower net. The live feature is
  `learning.hybrid_discharge`, default `off`; `aggressive` runs a two-pass
  plan (normal plan, then a re-plan with the selected fixed currents plus
  neighbours and a 5/8/11/14A fallback). The aggressive variant is now
  **unconditional**: the floor always discharges and the current follows above
  it with the +0.5A bias, with no activation gate. The actuator stays in
  `LOAD_FOLLOW_DISCHARGE` with minimum floor and maximum Wallbox current,
  using a negative always-on discharge activation threshold so the floor
  keeps discharging even during solar export and the current rises
  continuously with positive house import above the floor. Default off means
  existing control is unchanged.
  A hybrid floor at the slot's discharge limit is pruned: there is no follow
  headroom, so it is identical to the fixed discharge arc. This is enforced
  both when recording hybrid entries and when building action templates, so
  old runs replay without the duplicate. The conditional variant is retained
  only for historical replay.
  In aggressive hybrid mode the final live planner also records
  `fixed_discharge_max_only`: the baseline discovery pass still uses fixed
  currents to choose candidate floors, but the final policy offers only
  maximum fixed discharge (for export/grid-support) alongside the follow
  arcs. Intermediate fixed currents no longer compete with floor-follow
  actions in live control.
  A paired 732-case SoC-aware replay on the copied prod history (conditional
  vs unconditional, baseline-selected floors) gave 157.537p net for
  conditional (102/552/78, loss 195.482p, worst −10.767p) and 283.507p net for
  unconditional (96/593/43, loss 65.199p, worst −4.277p). Unconditional is
  the live variant.
  An **all-floors** unconditional experiment (a follow at every integer
  current below the maximum) was worse: 175.358p net, 102/557/73, loss
  106.583p, worst −6.511p. Keep the baseline-selected candidate floors; the
  extra arcs add poor options. The fixed arcs remain available at every
  integer current.
  A **per-slot** candidate set (each slot's baseline fixed current plus
  neighbours) was much cheaper but gave up most of the saving: 88.516p net,
  84/627/21, loss 35.414p, worst −6.676p. Adding the 5/8/11/14A fallback in
  slots with no fixed candidate made little difference (88.473p net, 37
  worse). The global candidate set shares floors across the horizon and is
  retained: a floor that is good in one slot is often useful in similar
  slots, and the per-slot set misses follow opportunities where the baseline
  chose idle or a pure follow.
- **EV readiness targets.** `ev_readiness.py` stores one-off targets
  (`target_soc_percent`, `ready_by`, status) in
  `data/state/ev_readiness.json`. `/ev-readiness` sets, cancels and completes
  them; the dashboard only reports the active target and links to the page.
  The shadow planner uses an approach phase, a guard window and a
  post-deadline phase. The approach may discharge below the target if it can
  still recharge by the start of the guard. The guard window is one half-hour
  slot by default (`planner.readiness.guard_slots`, an integer of at least 1,
  hidden in the advanced configuration); it keeps the target as the terminal
  target but raises the discharge floor to target + 0.5 pp, so charging stops
  at the target while discharge stops 0.5 pp above it. The heuristic fallback
  forces charge when the target is due or at risk and blocks discharge at the
  floor. An explicit **Trip complete / UNPLUG** action completes the target
  and pauses until disconnect; a physical unplug after ready-by also completes
  it. Targets above the charge cap are clamped; unreachable targets charge at
  maximum in every feasible slot before the deadline, prioritising surety over
  cost, and report the shortfall. After the deadline the target becomes a
  floor with a one-way surety rule: below it only maximum charge is allowed,
  at it discharge is excluded, and above it normal optimisation resumes with
  discharge stopping at target + 0.5 pp. A full-power slot that would cross
  the charge cap is clamped to the cap in the model, so the plan keeps the
  maximum current instead of choosing a weaker one to land just underneath
  it. The recorded planner path is for reporting; live control looks up the
  current SoC in the DP policy surface within the slot and only re-solves at
  slot boundaries or flagged events. The recurring weekly schedule is
  implemented in `ev_readiness_schedule.py`: events select weekdays, a
  target time on the hour/half hour, a target SoC and a hold in 30-minute
  steps. The control loop materialises the next occurrence inside a 24-hour
  lead window, keeps the target as a floor until `target_time + hold`, then
  completes it automatically even if the SoC was missed. Per-event
  enable/disable, a schedule-wide pause-through date, manual-target
  precedence and per-occurrence cancellation are supported. The design note
  and edge cases are in
  [`reports/readiness/SCHEDULE.md`](reports/readiness/SCHEDULE.md).
- For dynamic-export tariffs the moving horizon ends at the last contiguous
  slot with a published export price. If today's series reaches midnight and
  tomorrow's prices are already published, tomorrow's series is appended and
  the horizon crosses midnight; otherwise it stops at midnight. Fixed-export
  tariffs still run to the end of day. The shadow DP has no fixed end-of-day
  SoC target: it optimises within the configured protection floor, bulk/export
  discharge floor, follow floors and charge cap. Energy left at the horizon end
  carries a continuation value of the cheap replacement cost per DC kWh plus
  the policy margin, so the final cheap charging slots are not left half-used.
  The reported cost remains real grid cost; the credit only chooses the
  terminal state. Runs store `horizon_end_slot`, `horizon_end_date`,
  `horizon_limited_by_export`, a null `target_soc`, the
  `terminal_energy_value_p_per_kwh` and per-input `horizon_index` values for
  cross-day actions. A proposed soft SoC comfort band (a configurable,
  convex per-slot penalty outside a goldilocks range) is sketched in
  [`reports/dp/SOFT_SOC_BAND.md`](reports/dp/SOFT_SOC_BAND.md); it is not
  implemented and should be backtested before becoming a default.
- Fixed actions are scored by expected grid cost over the per-slot load
  histogram (`load_samples`), not just the median. The sparse histograms are
  passed through the input builder unchanged: every non-empty bin becomes one
  time-weighted sample at its bin centre, with no grouping cap, so the
  observed shape and tails reach the planner. An experimental extreme-tail
  hedge (two synthetic 0.1% peak-import/lower-tail samples) was rejected and
  its branch deleted; rationale, replay results and caveats are retained in
  [`reports/dp/TAIL_HEDGE.md`](reports/dp/TAIL_HEDGE.md). The live planner
  uses follow-first discharge in aggressive mode instead.
- The DP now adds follow arcs when the heuristic's follow gates are present:
  `follow_house_conservative`, `follow_house_aggressive`, `follow_solar` and
  two bidirectional variants. A bidirectional arc charges on negative load
  samples, discharges on positive samples above the chosen gate, and idles
  elsewhere; the samples are folded into one expected transition. It is only
  offered when both directions occur in the slot. This adds arcs, not SoC
  states, and does not enumerate charge × discharge current pairs.
  Where a bidirectional arc is feasible from a SoC it suppresses the matching
  one-direction follow arc (solar, conservative house or aggressive house) in
  the forward pass, backward pass, cell margins and option list. The
  one-direction arc remains as a fallback when its bidirectional counterpart
  cannot reach that SoC's floor or cap.
  Gates come from the same `discharge_activation_threshold_w` calculation as
  the live heuristic and are stored per input row with their floors. The
  **live heuristic gate** uses the worst remaining planned export: the
  20-second control tick consumes far less than one export slot. The **DP
  follow gates** use the energy-weighted marginal planned export because
  their actions are half-hour slots; a larger action reaches the next planned
  slot. This keeps the heuristic independent of DP valuations. If no current
  clears the marginal, the follow arc is omitted. The gate's power equivalent
  is the house load at which the Wallbox would choose that current. Follow
  arcs use expected cost, expected net SoC change and gross throughput for
  degradation.
- Net grid load keeps its sign: the `house` series is `grid − Wallbox`, so
  negative values are export and are passed through to the DP instead of being
  clipped. This makes observed solar surplus visible to the follow arcs.
- A slot with no sample in a physically possible direction gets a small
  synthetic hedge sample before planning: half a pseudo-day
  (`0.5 / (measured_days + 1)`) split between the missing directions, at the
  minimum viable surplus (`-min_current × voltage`) or the house-follow gate.
  Existing sample weights are scaled down to keep the total at one. The hedge
  is skipped for forced/session slots and for surplus outside daylight or
  without configured solar. Runs store `load_days` and the hedge samples so
  the policy page can show the assumed probability; the hedge is a priced
  option, not a forced bidirectional arc.
- The live heuristic now plans **import/charge** slots as well as exports:
  off-peak charge is included in the 23:30 projection, and high-value priority
  exports can trigger peak-rate recharge before their deadline. The recharge
  is just-in-time: it works backwards from the export, using the latest
  eligible slots first so solar harvest and later session choices are
  preserved, and leaves a 1% SoC buffer above the bulk floor
  (`EXPORT_RECHARGE_BUFFER_SOC`). It only uses slots where
  `export price × round trip > import price + margin`, never charges in an
  export slot or supplier session, and is gated by
  `ENABLE_EXPORT_RECHARGE`. The dashboard marks planned imports with a blue
  `IM` badge and lists them in the import plan; off-peak slots are normally
  marked IM anyway.
- The live heuristic still executes every command. Do not switch it over
  until the shadow plans have been backtested against both the heuristic and
  the outcomes (sections 5–7).
- Live spike override: when a control-mode DP action is `idle`, a live house
  load above the Wallbox minimum triggers a temporary load-following
  discharge if the import avoided now beats the **worst remaining planned
  export**; a live solar surplus above the solar charge floor triggers a
  temporary charge. The marginal stored energy comes first from the
  worst-priced planned export slot, so that is the opportunity cost. The
  helper scans the plan's remaining export actions, which already respect the
  SoC floor; priced slots the plan does not intend to reach are ignored. The
  decision is a pure helper (`control_overrides.py`), recomputed each cycle,
  so the next cycle returns to the DP plan. The dashboard preview says
  `Live: …`. The dashboard's **Idle load override** toggle persists
  `control.live_load_spike_override` and disables only the load half; the
  solar-spike override remains active. Tests cover the load/solar decisions,
  the tariff wiring, the worst-planned-export selection and the return to DP.
  The arc-scoring test also shows a 5% high-load sample makes the follow arc
  cheaper than idling.
- Config cleanup: the **tariff preset is now the single tariff selector**.
  `charging.startup_mode` is `SMART` or `FREERUN`, and `config.SMART_TARIFF`
  derives the controller from the preset. The old `charging.startup_state`
  tariff dropdown is gone from the config page; a legacy config with no
  preset keeps its old tariff until it is saved. Splitting the preset into
  separate import and export selectors is the next step.
- Config page audit: the three SoC floors now sit under **Battery and SoC
  floors** with explicit labels, and the page hides sections that do not apply
  to the selected tariff (OCPP only for Intelligent Octopus Go, the Cosy
  afternoon cap only for Cosy, Agile settings only for Agile import/export,
  and fixed price/window fields only when the outgoing tariff uses them). The
  legacy bulk-discharge, strategy and grid-import threshold fields are hidden
  and retained only for old controllers. Unused `target_soc_at_cheap_start`
  and `tariffs.ioctgo.min_discharge_current` settings were removed.
- **Config category navigation and search (branch
  `feature/config-panel-layout`, based on `release/v1.2.0`).** The config
  page now has a sticky left-hand category navigator (Wallbox, Shelly &
  monitors, EV & charging, Battery & SoC, Tariff & pricing, Learning & DP,
  OCPP handoff, Integrations, Dashboard & logs) with only the selected
  category's sections shown in the form on the right. A client-side **Find a
  setting** search filters form groups across all categories, shows per-tab
  match counts, opens matching `<details>` disclosures, and restores the
  selected category view when cleared. Hidden inputs stay enabled and are
  still submitted; browser `invalid` events switch to the category containing
  the invalid field. Existing setup-checklist anchors reveal the containing
  category before scrolling. All 18 server-rendered sections carry a
  `data-config-group`; sections absent for a tariff hide their empty category
  tab. The page is wider (up to 1440px) with responsive collapse to two columns
  and then one. The selected category is stored in `localStorage` under
  `evse-config-active-tab` so a form save/reload keeps the user on the same
  setting set. The hybrid-arc field is labelled **Floor-plus-follow discharge
  arcs** and explains that fixed and gated follow arcs are always available;
  the switch only adds the extra unconditional floor-plus-follow family.
  Tests: `tests/test_config_page_visibility.py` covers the navigation/search
  markup and category mapping.
- **Explicit Wallbox simulator configuration.** The Wallbox config card and
  setup wizard now expose a dedicated `wallbox[use_simulator]` /
  `use_wallbox_simulator` checkbox instead of overloading the address string.
  Selecting it disables and dims the live address, fallback hostname,
  identity, credentials, serial and hardware-limit override while retaining
  their stored values; the config card also exposes simulator initial battery
  level, capacity and speed (`simulator[*]`; the POST handler validates
  bounds). `Config.as_dict()` now includes `wallbox.use_simulator` and
  `wallbox.simulator`, and the setup checklist marks an explicit simulator as
  a ready Wallbox (`Simulator (testing)`). The setup wizard preserves a stored
  live address while simulator mode is checked, and supports the legacy
  literal `simulator` address. Tests cover both pages, config serialization
  and checklist behaviour. Also clarified the container helper's
  `build`/`restart`/`update` distinction: after `build`, use `update` (or
  `--force-recreate`) to run the new image; `restart` reuses the existing
  image.
- **Discovery default scan network for containers.** Fresh container installs
  have no configured LAN addresses, so the scanner previously saw only
  Docker's bridge. Both the setup wizard and config page now pre-fill
  **Scan networks** with `192.168.1.0/24`; if no explicit or configured
  networks are supplied, `discovery_service.default_scan_networks()` also
  falls back to that subnet. `EVSE_SCAN_NETWORKS` overrides the default (passed
  through Compose from `.env`), and multiple space/comma-separated networks
  are accepted. Tests cover fallback, override and UI prefill. Discovery
  still scans port 502 for a Wallbox regardless of the saved simulator flag.
- Local full test suite: **1193 passed, 1 skipped, 24 subtests passed**.
- No PR: `gh` is not authenticated on this machine (`HTTP 401`).

Production command that works (prod uses Poetry):

```bash
poetry run python -m evse_controller.tools.analyse_efficiency \
    --days 180 --downsample 10 --batch-days 7 \
    --battery-capacity-kwh 59
```

The generated `windows.csv` is large and is the only file not worth committing;
the JSON plus `model_table.csv`, `by_current.csv`, `by_soc.csv` and
`calibration_by_current.csv` are the essential ones.

## 2. Measurement boundary and what the data means

InfluxDB is written by `EvseController` to measurement `measurement` in the
configured bucket (normally `powerlog`). Relevant fields:

| Field | Meaning |
| --- | --- |
| `ac_power` | Signed AC power at the Wallbox boundary, watts; + charging, − discharging |
| `ac_voltage` | AC volts |
| `dc_voltage` | Charger DC output volts |
| `dc_current` | Signed charger DC output amps; + charging, − discharging |
| `dc_power` | Signed `dc_voltage * dc_current` |
| `efficiency` | Percentage; derived by the Wallbox from its own registers |
| `batteryChargeLevel` | SoC percent; `-1` means unknown |
| `evseTargetCurrent` | Signed EVSE current setpoint, amps |

Key boundary facts:

- The Wallbox DC measurement is at the **charger output**, so it excludes cable,
  contactor and cell internal resistance. It measures converter + whatever the
  charger supplies to the car.
- The earlier manual table was measured with **LeafSpy**, with the car powered
  up. Pack-side current can include the 12 V DC-DC converter, pumps, fans and
  BMS. That biases AC↔pack efficiency down, especially at low current. Treat
  that table as a **lower bound**, not converter efficiency.
- The manual table was taken at ~94% SoC and ~15°C ambient. Low-SoC and cold
  data are still scarce.
- The database data is from normal operation, so it is the better basis for the
  planner. The tool reports AC↔DC efficiency and a separate SoC-based
  cross-check; do not mix the two.

The tool's `soc_based` section reports both `efficiency` (AC↔stored, using
assumed capacity) and `ac_dc_efficiency` (AC↔charger DC). Their difference is an
estimate of vehicle auxiliary + BMS + cell loss + capacity error. Do not
attribute all of it to auxiliaries.

## 3. Efficiency tool: intended interpretation

The tool is at:

- `src/evse_controller/tools/efficiency_analysis.py` — pure analysis helpers
- `src/evse_controller/tools/analyse_efficiency.py` — CLI, InfluxDB/CSV I/O
- `tests/test_efficiency_analysis.py` — tests
- `reports/efficiency/README.md` — usage and caveats

It segments steady direction/setpoint runs, splits them into 60 s windows,
filters unstable or implausible windows, and reports:

- `summary.charge` / `summary.discharge` — energy-weighted efficiency and loss
- `by_current` — efficiency/loss binned by commanded current, per direction
- `by_dc_power` — same by DC power
- `by_soc` — same by SoC
- `loss_fit.<direction>.power` — weighted fit `loss_kw = a + b*P_dc_kw²`
- `loss_fit.<direction>.current` — same with `I_dc²`
- `round_trip` — charge η × discharge η at matching currents (a table
  artefact: the real cases are asymmetric, see REVIEW.md §3)
- `model_table` — flat current → efficiency/loss table for the DP, including
  the corrected `*_stored_efficiency` and `price_ratio_required` columns
- `calibration` — effective dashboard-SoC capacity, vehicle active load, the
  per-current segment counts that produced them, and a joint fit
- `calibration_by_current` — the charge/discharge capacity pairs per current bin
- `standby` — idle AC power (the separate ~20 W standby)
- `soc_based` — SoC-based cross-check when `--battery-capacity-kwh` is supplied
- `summary.rejected_windows` — why windows were discarded

**The committed model is one specific system:** a 2022 Leaf E+ Tekna and a
Wallbox Quasar derated to 16 A. Treat it as an indication for other hardware,
not a calibration. See the scope note at the top of REVIEW.md and of
`battery_efficiency.py`.

Important: the measured active efficiency already includes the charger's fixed
overhead. The `*_stored_efficiency` columns add the *vehicle-side* load (which
the Wallbox cannot see) on top; do **not** add it twice. The only separate term
is standby when dormant.

## 4. What the two reports settled

These are no longer open questions; the remainder of the old checklist is in
section 9.

1. **Low-current efficiency is much better than the old LeafSpy table** at the
   Wallbox boundary (3 A charge 76.8% vs 56.9%), but the pack-boundary picture
   still shows a real fixed overhead. The LeafSpy table is a lower bound, not a
   converter curve.
2. **The charge loss fit is usable** (`0.168 + 0.00713·P_dc²`, t = 140); the
   discharge slope is negative and is an amortisation artefact, not I²R. Use
   the current table, not the quadratic.
3. **Cell I²R is not the dominant term** at the currents measured. Keep it out
   of DP v1 and revisit at low SoC and low temperature.
4. **Efficiency is flat with SoC in 15–100%**, so `η(I)` is sufficient. The
   SoC dependence only matters through the 2–3 kWh low-SoC reserve.
5. **Capacity**: 48.3 kWh per 100% dashboard SoC is an effective slope, not a
   degradation figure. 59 kWh stays the nominal prior; the reserve and the 25%
   discharge floor stay separate constraints.
6. **The round trip is separable** into `η_chg(I_chg) × η_dis(I_dis)`. Do not
   collapse it to a matched-current diagonal; the common cases are asymmetric.

Still unchecked: `V(s)` and current-limited `P_max(s)`, low-SoC behaviour and
cold-temperature behaviour. None of these block DP v1.

## 5. Decisions already made for the DP

- Use dynamic programming over a directed acyclic graph: layers are half-hour
  slots, nodes are integer SoC values (0–100; lower/upper regions are
  charge-only/discharge-only by action masking).
- Index arcs by **successor SoC**, not by a fixed set of six actions. For each
  `(s_t, s_{t+1})`, derive the required battery power, check limits, and cost it.
  This makes a target SoC reachable at 1% granularity.
- The six execution modes map to the existing `ControlState` values:
  `CHARGE`, `DISCHARGE`, `LOAD_FOLLOW_CHARGE`, `LOAD_FOLLOW_DISCHARGE`,
  `LOAD_FOLLOW_BIDIRECTIONAL`, `DORMANT`. The planner chooses power; the
  existing modes remain the actuator layer.
- Efficiency is asymmetric, charge vs discharge, and current dependent. Use
  `battery_efficiency.py` (interpolated) and carry the **actual** charge and
  discharge current per slot. Do not use a single round-trip constant: the
  common pairs are 3 A→max, max→3 A and max→max.
- Index by AC/commanded current, not by power: the hardware limits current, and
  the measured model is a function of current. AC power follows from the model
  (`P ∝ I` above the measured 16 A range).
- Include an explicit degradation cost per kWh throughput (or per full-cycle
  equivalent) so the planner does not cycle for tiny price spreads. Do not
  encode wear by inflating the efficiency loss — that double-counts and makes
  the price threshold wrong.
- Terminal value matters: leftover SoC at the end of the horizon looks free, so
  the planner will dump it. Either extend the horizon through the cheap window,
  constrain the target as a waypoint and keep planning, or add a credit for SoC
  above target.
- Target SoC is a hard constraint at the target layer where possible
  (`s_T >= target`). If infeasible, relax explicitly (maximise SoC or use a soft
  penalty), do not return no plan.
- Run as receding-horizon MPC: replan every slot (or every few minutes), execute
  only the first action, feed back actual SoC. Add a 2–3% reserve, derate PV and
  boost load rather than trusting a single forecast.
- Keep the current heuristic as a fallback and benchmark. The DP should beat it
  in backtests before replacing it.

### Arc cost

For a slot of duration `dt`, with the slot's chosen currents `I_chg` and
`I_dis` and the stored-energy change `E_batt` (positive = charging):

```text
E_batt = (s_{t+1} - s_t)/100 * E_cap       # E_cap = 48.3 kWh effective slope

charge:    E_ac = E_batt / eta_chg(I_chg)  # > 0, drawn from the grid/PV
discharge: E_ac = E_batt * eta_dis(I_dis)  # > 0, delivered to the house/grid
           (sign convention: +E_batt charging, −E_batt discharging)

p_ac   = E_ac / dt        # signed AC power at the Wallbox boundary

cost = c_imp * max(P_load - P_pv + p_ac, 0) * dt
     - c_exp * max(P_pv - P_load - p_ac, 0) * dt
     + c_deg * |E_batt|
```

The grid balance must use **AC** power, not stored power: charging draws
`E_batt/η_chg` from the supply and discharging delivers only `E_batt·η_dis`.
Using `E_batt` in the balance would understate charge cost and overstate export
revenue.

`E_ac` also has to respect the AC power available at that current
(`min(MAX_EXPORT_POWER_KW, P_model(I))` for discharge, and the charge cap for
charge). The house-load baseline is constant across actions, so it does not
affect the argmin but is useful for expected-cost reporting. Negative import
prices need no special case; maximum charge simply becomes optimal.

### Feasibility

- Wallbox cannot discharge below ~25% SoC and cannot charge above ~97%; model
  this as per-state action masks, but keep nodes across 0–100 so the planner can
  recover from an unusual SoC.
- Three separate SoC numbers, not one "reserve": a fixed **protection floor**
  (25%, masks the discharge action), a user-controllable **planning reserve**
  (clamped to ≥ the floor, soft constraint), and the **terminal target**. SoC may
  legitimately sit below the floor (after a drive); that is charge-only, not
  infeasible. Grid-support sessions may cross the reserve down to the floor.
- The planner's SoC input is a continuous estimate, not the raw Wallbox
  integer.  Wallbox reports often step by 2–3%, so the estimator integrates AC
  power through the measured efficiency and applies a capped scalar Kalman
  correction when a report changes.  It carries a variance and exposes
  lower/upper bounds for discharge/charge decisions.  The state and reported
  SoC are persisted and restored across quick restarts (within 60 seconds,
  same vehicle/capacity) so a brief restart does not look like unknown SoC;
  stale restarts or vehicle changes leave them unset.  An unplug clears it; a
  reconnect anchors to the freshest raw/valid report; a 10 pp or larger jump
  while connected re-anchors it.  The DP starts from the estimate, while the
  reported value remains the anchor.
- Minimum sustained AC current is about 3 A (~0.7 kW). Model allowed power as
  `0 ∪ [P_min, P_max]`, or allow fractional average power and cost the
  efficiency penalty.
- `P_max` is a current limit and a power cap:
  `P_max(s) = min(I_max * V(s), P_cap)`. This needs `V(s)`.

## 6. Tariffs, forecasts, uncertainty

- Normalise all tariff sources into `(start, end, import_price, export_price)`
  half-hour series. The planner should not depend on the source.
- IOCTGO + Agile Outgoing is already two independent series, which is the
  general case.
- Octopus public product rates do not need an API key; account-specific dispatch
  slots (IOG) and consumption do. The key is needed for the general case, not
  plain Agile.
- Unknown future rates (before the ~16:00 publication) should be handled with a
  terminal value, not invented prices.
- PV forecast: Open-Meteo tilted irradiance × a per-slot calibration learned from
  the measured solar channel; a PV service (Solcast / Forecast.Solar) is an
  optional cross-check, not the primary input.
- Load forecast: start with time-of-day/day-of-week persistence plus a
  temperature/degree-day term for the heat pump. Do not start with ML.
- History for training comes from the controller's own local store
  (`data/state/history.sqlite`, 30-minute slot means). InfluxDB is optional; do
  not require it.
- Later: scenario-based DP (sample PV/load scenarios, minimise expected cost) or
  chance constraints, so the reserve becomes principled rather than arbitrary.

## 7. Plan / next actions

The efficiency work is done; steps 1–2 below are the remaining design decisions
to settle before writing DP code, then the implementation and validation. The
forecast layer and the DP's input contract are designed in
[`reports/dp/ROADMAP.md`](reports/dp/ROADMAP.md); that document is the working
plan for steps 6–8 and supersedes the sketch in section 6 where they differ.

The price/session side is starting first, because the planner must not depend on
the tariff class. The normalised contract, its adapter and the deprecation
sequence are in [`reports/smart-tariff/SPEC.md`](reports/smart-tariff/SPEC.md).
Phase 0 (contract plus golden tests against all five tariffs) and Phase 1 (the
daily report priced through the contract, with a price-book fallback while no
tariff is running) are implemented; the tariff control logic is deliberately
unchanged.

1. Decide the one remaining modelling approximation, or accept it
   explicitly:
   - **Minimum export rate.** The tariff manager uses the max→max pair for the
     minimum export rate, which is optimistic for solar-charged energy. In the
     DP this disappears, because the pair is chosen per slot. Until then, treat
     the threshold as a heuristic.
   - **Self-use threshold** is no longer an approximation in the same sense: it
     now uses `η_chg(I_harvest) × η_dis(3 A)`, with the harvest current taken
     from the live surplus. The DP still replaces the single threshold with an
     opportunity cost, because the heuristic cannot tag stored energy with its
     acquisition cost.
2. Recommended: leave the minimum export rate heuristic until the DP replaces
   it, note the error direction, and let the DP supersede it.
3. Implement the DP core in pure Python:
   - layers/slots, SoC nodes, successor-indexed arcs, action masks
   - tariff series, PV/load arrays, `battery_efficiency` lookup by current
   - backward DP with target constraint and terminal value
   - path reconstruction and expected cost
4. Test the DP on synthetic cases with known optima:
   - one cheap/one expensive slot
   - efficiency threshold below which arbitrage is not worth it (check that the
     3 A/3 A, 3 A→max and max→max thresholds match REVIEW.md §5)
   - binding target constraint
   - negative import price
   - infeasible target (relaxation path)
   - degradation cost large enough to suppress a marginal cycle
5. Backtest deterministic DP against recorded rates and actual PV/load. Compare
   with the existing heuristic.
6. Add real PV/load forecasts.
7. Add receding-horizon execution and reserve tuning.
8. Add uncertainty refinements and a dashboard showing planned SoC trajectory
   and expected cost.
9. Only then consider wiring it into the live controller.

If a third efficiency report is ever needed, regenerate with the command in
section 1 and re-run the static-model update described in REVIEW.md §8.

## 8. Environment and repo notes

- Python: local `.venv` is Python 3.12; run tests with
  `./.venv/bin/python -m pytest`.
- `pandas` is **not** installed locally; the efficiency tool deliberately avoids
  it and uses the standard library plus `influxdb-client` only for live queries.
- Project dependencies are in `pyproject.toml` / `poetry.lock`, and Poetry is the
  only install path for the controller. The discovery subproject is a separate
  Poetry project with its own lock, installed by its helper scripts.
  `influxdb-client ~= 1.36.0`.
- `data/` is gitignored (config, logs, state). `reports/` is not ignored.
- Tariff tests use a deterministic local clock: `_build_tariff()` in
  `tests/test_octopus_ioctgo_agile_outgoing.py` sets the tariff's datetime
  function to 12:00 today, and the rest of that module uses `_fixed_test_now()`
  instead of the wall clock. Values such as the self-use threshold and export
  plan depend on the prices still ahead today, so an un-frozen clock made them
  change after the 23:30 cheap window opened. Tariff code must use
  `self.get_current_datetime()` rather than `datetime.now()` so the same
  function controls production and tests.
- Production uses Poetry. The working invocation is
  `poetry run python -m evse_controller.tools.analyse_efficiency ...`.
- `gh` is not authenticated locally (`HTTP 401`), so PRs must be created in the
  browser or after re-authenticating.
- Existing relevant files:
  - `src/evse_controller/drivers/EvseController.py` — writes InfluxDB fields;
    `ControlState` enum near the top.
  - `src/evse_controller/tariffs/octopus/battery_efficiency.py` — measured
    current-dependent model used by the tariff manager; the DP should use it
    too.
  - `src/evse_controller/drivers/evse/wallbox/efficiency_model.py` — old manual
    LeafSpy-table fits, superseded; keep only as historical reference.
  - `src/evse_controller/utils/config.py` — InfluxDB and tariff config
    properties.
  - `src/evse_controller/tariffs/base.py` — tariff rate/cost contract, £/kWh.
  - `src/evse_controller/tariffs/octopus/ioctgo.py` and
    `ioctgo_with_agile_outgoing.py` — current heuristic and shortfall logic.
  - `src/evse_controller/tools/export_influxdb.py` — daily gzipped backup
    export (requires pandas).
  - `src/evse_controller/tools/export_influxdb_range.py` — analysis export of
    an arbitrary range as tidy `timestamp,series,value` CSV, with field
    discovery, resolution/aggregation and without pandas.
  - `src/evse_controller/tools/fetch_weather_history.py` — Open-Meteo archive
    fetch with per-day JSON caching and tidy CSV output.
  - `src/evse_controller/tools/analyse_weather_components.py` — UTC-aligned
    solar/heat-pump audit, including solar position with the equation of time.
  - `src/evse_controller/tools/fit_solar_forecast.py` and
    `forecasting/solar.py` — capped solar model with a learned sun-position
    shading mask, fitted and evaluated on a holdout period.
  - `src/evse_controller/tools/fit_heatpump_forecast.py` and
    `forecasting/heatpump.py` — per-slot temperature response with learned
    daily/DHW profiles and P50/P90 output.
  - `src/evse_controller/tools/evaluate_net_grid_forecast.py` — combined
    baseload + heat − solar forecast versus slot persistence, with residual
    quantiles for the DP.  Use the historical forecast weather for realistic
    skill; the component forecast beat persistence in all four seasonal
    holdouts.
  - `src/evse_controller/tools/heatpump_histogram_research.py` — offline
    temperature-weighted/scheduled heat-pump histogram research harness
    against the exported Influx CSV; walk-forward comparison with the live
    slot/temperature-bin model, including weekly legionella and daily DHW
    windows.
  - `forecasting/component.py` — loads the combined model and replaces a
    recorded run's load inputs with component samples for the shadow backtest.
    The re-solve job's `load_source=component` uses it; the baseline stays on
    the recorded load.
- InfluxDB config lives in `data/config/config.yaml` on prod; the tool takes
  `--config`, `INFLUXDB_*` environment variables, or CLI flags, in that order of
  precedence (CLI > env > file).
- `--print-config-template` prints the expected YAML without exposing a token.

## 9. Open questions

- **DC voltage + current as a SoC source.** The Wallbox reports `dc_voltage`
  and `dc_current` every 5 s. Could `V_oc`-corrected or coulomb-counted SoC be
  more accurate than the 1% dashboard step, and would that materially improve
  the planner? Not yet answered. The dashboard's 1% quantisation is the main
  limit on the capacity calibration, so the answer probably matters more for
  measurement than for control.
- Does `V(s)` vary enough to need an explicit voltage lookup for `P_max(s)`?
  The measured 16 A powers imply ~371 V pack voltage; check the spread before
  adding a table.
- How much do the measured curves transfer to another Leaf/Wallbox? One car and
  one derated charger cannot establish a universal model.
- Does the vehicle active load (~0.14 kW) grow with HVAC/battery conditioning or
  at low temperature? The 3 A quantisation-limited data cannot answer this.
- Is the 35–45% SoC band really ~12% less energy per SoC point? More long
  low-SoC discharges would confirm or refute it. Relevant to the 25% floor.
- How much of the 48.3 vs 59 kWh difference is dashboard nonlinearity, top
  taper and real degradation? LeafSpy or a controlled full-pack measurement
  would answer it, but it does not block the planner.
- Is the 2–3 kWh low-SoC reserve better modelled as a SoC offset, a hard floor,
  or a reduced effective capacity below ~5%? Currently a hard floor plus the
  effective slope.
