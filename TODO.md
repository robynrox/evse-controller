# TODO List

## High Priority
- [ ] Investigate the 23:30 control-loop stall when it recurs; the
      `CONTROL LOOP STALLED` watchdog dump should name the blocked frame.
- [ ] Increase unit test coverage (ongoing)

## Medium Priority
- [ ] Soft SoC / goldilocks band: the backtest is complete, but keep it
      disabled by default. Decide whether to run the 35-87%, 0.1p trial and
      review the comfort-adjusted and rolling results before enabling it.
      The implementation is present behind `planner.soft_soc.enabled`:
      linear penalties, separate low/high scales, forced-session exemption
      and a zero high-side penalty while a readiness target is active. Design
      note: [`reports/dp/SOFT_SOC_BAND.md`](reports/dp/SOFT_SOC_BAND.md)
- [ ] Make InfluxDB configuration changes take effect without a restart.
      The client and `write_api` are created once in `EvseController.__init__`
      with the URL, token, org and bucket captured at startup, so changing
      them through the config page appears to do nothing until the process is
      restarted. Recreate the client when those settings change, or create it
      lazily per write.
- [ ] Document the "external controller / backend" setup path (learning mode
      off, MQTT/REST command contract, and what the scheduler may still do)
- [ ] Add partial-slot maximum-power charge and discharge arcs so the DP can
      charge/discharge at maximum until a target, cap or floor and then idle,
      instead of approximating a partial slot with a lower constant current.
      Design note: [`reports/dp/PARTIAL_MAX_ARCS.md`](reports/dp/PARTIAL_MAX_ARCS.md)
- [ ] Plan-versus-actual day view: add a plan-basis selector for the midnight
      run, latest-in-force plan and slot-start live decision; overlay actual
      SoC, commanded current and measured current, and add a visited-cell
      overlay to the policy graph. Design note:
      [`reports/plan/PLAN_DAY_VIEW.md`](reports/plan/PLAN_DAY_VIEW.md)
- [ ] Record a compact live DP action history (`live.jsonl`) so the day view
      can show the action actually selected at each slot and distinguish
      commanded current from measured current.
- [ ] Add a per-slot EVSE current summary (average/maximum) to the daily report
      or a companion history for the actual-current track.

## Low Priority
- [ ] Daily graph/data export at the end of each day (HTML, PNG or CSV;
      choose the format before implementing)
- [ ] Add the `evse` CT clamp as an independent AC channel in the efficiency
      analysis and use long-session integrals for a seasonal AC↔pack
      cross-check; trial a max-current anchor correction for the lower-current
      curves (with held-out-day validation and a monotonicity guard); keep the
      current-based model for max charge/discharge and avoid a dense SoC
      surface until pack temperature is available
- [ ] Charge-acceptance / daily-balance SoC study: a 10–30 s max-current probe
      is not enough; test a 2–5 minute stable sample, the relative voltage delta
      between trips, and a seasonal-efficiency daily energy balance on
      one-session days. Report:
      [`reports/efficiency/CHARGE_ACCEPTANCE_SOC.md`](reports/efficiency/CHARGE_ACCEPTANCE_SOC.md)
- [ ] Add authentication to web interface for remote access security
- [ ] Improve accessibility features in web interface
- [ ] Migrate from pyModbusTCP to pymodbus for consistency and better maintainability
- [ ] Add support for additional EVSE devices beyond Wallbox Quasar
- [ ] Add support for power monitoring devices beyond Shelly EM

## Completed
- [x] Absolute SoC limits are now `charging.min_discharge_percent` and
      `charging.max_charge_percent`, with migration from
      `tariffs.ioctgo.hard_floor_soc`. The buffer and bulk bands have paired
      floors/ceilings, and the config page and setup wizard show the nested
      envelopes
- [x] Soft goldilocks SoC band implemented for the DP behind an off-by-default
      toggle: linear low/high penalties, per-slot cap, forced-session
      exemption, zero high-side penalty during an active readiness target, and
      comfort-cost reporting in plans and the policy map
- [x] Hardware limits are validation limits from the EVSE driver, not user
      preferences: Wallbox discharge floor 25%, charge ceiling 97%, valid
      reported SoC floor 5% (lower readings are invalid, not empty). Config
      may only make them stricter; planner, session and actuator requests are
      clamped. Modbus 0x200 (maximum current) and 0x202 (maximum power) are
      read once at startup, with a guarded override for a wrong register. The
      config page shows the detected limits read-only
- [x] Container packaging: `./install.sh` pulls a multi-arch GHCR image (with a
      local-build fallback), persistent named volume or bind-mounted data,
      host/bridge networking, restart policy and `/healthz` control-loop
      healthcheck. `update` backs up, pulls and rolls back if unhealthy;
      backup/restore, NAS caveats and a manual warm-standby pattern are
      documented. Validated headless with a fresh volume and healthy container
- [x] Channel-name audit: configured names and abbreviations now appear in
      the config assignment dropdowns, setup wizard and setup checklist;
      channels can be named even when not marked in use, and empty labels
      fall back to "Channel N"/"ChN" instead of blanking the graph or report
- [x] Max-charge SoC probe on reconnect; keeps charging while the reported
      SoC is invalid (<5%) or unknown, with a 30-minute safety cap that
      restarts whenever the raw invalid SoC reaches a new high, and returns
      to SMART once a valid reading is available
- [x] Idle OCPP source follows the control selection: the selected DP run in
      Learn history/forecast, the export plan in Heuristic; no handoff when
      the DP falls back to the heuristic; five-minute settle after a mode
      change; dashboard switch times and cancel/early-exit button; control
      and hybrid mode changes refused while an active idle handoff owns OCPP;
      dashboard commands dismiss the current idle run
- [x] UNPLUG after OCPP waits one minute for the Wallbox transition before
      trusting a disconnect reading, then resumes SMART only if the car is
      still absent
- [x] Reconnect guard: require 30 s of stable connected state before probing,
      and end an EV Away window at the current slot on a confirmed return
      (early or last-slot) with a forced replan from the measured SoC
- [x] Control-loop stall watchdog that dumps every thread's stack after 120 s
      without a tick, plus isolation of the 1 s watchers and session/scheduler
      calls so one failure cannot stop control
- [x] Idle OCPP handoff with randomised switch-in/out timings, replacing the
      old SoC/time Smart OCPP trigger; automatic handoff timing is separately
      configurable
- [x] Dual device addressing: IP plus verified hostname fallback for the
      Wallbox and both Shelly devices, with identity checks and persistence
- [x] Ignore updates from unconfigured Shelly devices, avoiding duplicate
      update work and phantom secondary Influx fields when only the primary
     Shelly is used
- [x] Cover the unmonitored-EVSE power model in the controller tests
- [x] Dashboard graph: selectable 5 min–24 h windows, server-side
      downsampling, a fixed time axis for comms gaps, incremental polling and
      a Ctrl-C snapshot of the in-memory history
- [x] Octopus Agile import and Agile Outgoing export presets, including
      region/product selection and per-slot prices
- [x] EV Away energy estimate: miles/kWh plus per-session miles or direct
      kWh, applied as an exogenous SoC loss to the DP and the 23:30 projection,
      with reconnect data captured for later learning
- [x] Guided first-run setup wizard: hardware discovery/tests, tariff and
      prices, SoC floors, control mode and review
- [x] Dashboard quick-start checklist for missing hardware and review links
- [x] Network discovery and Wallbox/Shelly connection tests on the config page
- [x] Recurring EV readiness schedule: weekday timer, automatic release after
      the ready-by hold, per-event enable/disable and a schedule-wide pause.
      Design note: [`reports/readiness/SCHEDULE.md`](reports/readiness/SCHEDULE.md)
- [x] Basic scheduling functionality
- [x] V2G and S2V capabilities
- [x] Web interface prototype
- [x] Add comprehensive API documentation (I'm considering this done because the Swagger UI is available)
- [x] Add more unit tests for edge cases
- [x] Fix schedule not being persisted
- [x] Fix log location, config location, and other files that need to be persisted
- [x] Move to new thread-based Wallbox driver which will reduce modbus errors

## Notes
- Priority levels are suggestions and may change based on user needs (please get in touch if you need something)
- Items may be moved to GitHub Issues for more detailed tracking
- See also: Roadmap section in README.md for user-facing features
