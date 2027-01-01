from ..base import Tariff
from .agile_rates import fetch_import_rates, fetch_rates
from .battery_efficiency import BatteryEfficiencyModel, DASHBOARD_SOC_CAPACITY_KWH
from evse_controller.drivers.EvseController import ControlState
from evse_controller.utils.config import config
from evse_controller.energy_sessions import (
    EV_AWAY,
    FREE_IMPORT,
    GRID_SUPPORT,
    SLOT_MINUTES,
    floor_to_slot,
    session_store,
)
from evse_controller.ev_readiness import ev_readiness_store
from evse_controller.drivers.evse.async_interface import (
    DISCONNECTED_STATES,
    EvseAsyncState,
    EvseState,
)
from evse_controller.control_overrides import (
    LiveOverride,
    energy_weighted_export_price,
    load_spike_override,
    solar_spike_override,
    worst_planned_export_price,
)
from evse_controller.execution_state import ocpp_masks_disconnect
from evse_controller.agile_tail_value import (
    DEFAULT_TAIL_DAYS,
    DEFAULT_TAIL_SOC_STEP_PERCENT,
    backfill_price_history,
    build_tail_value_model,
    load_price_series,
    load_tail_value_model,
    predict_tail_profiles,
    record_price_rates,
    save_tail_value_model,
)
from evse_controller.forecasting.component import (
    ComponentLoadModel,
    MissingForecastWeather,
    apply_component_load_to_slots,
    weather_from_snapshot,
)
from evse_controller.load_profile import LoadProfile, SlotLoad
from evse_controller.planner.dp import DpPlanner, PlanResult
from evse_controller.planner.history import PlannerHistory
from evse_controller.planner.labels import action_label
from evse_controller.planner.inputs import (
    build_planner_input,
    uniform_load_prior,
)
from evse_controller.planner.soc_estimator import SocEstimator
from evse_controller.planner.version import SOLVER_VERSION
from evse_controller.price_tiers import IOG_PRESETS
from evse_controller.solar_position import solar_position
from evse_controller.tariffs.source import TariffSourceAdapter
from evse_controller.utils.logging_config import debug, info, warning, error
from evse_controller.weather import weather_refresher
from evse_controller.vehicle_profiles import (
    model_for_profile,
    vehicle_profiles,
)
import threading
import queue
import math
import time as time_module
import copy
from collections import deque
from typing import Any, Iterable, Mapping, Optional
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
import html as html_module


def _ocpp_transition_blanking() -> bool:
    """Whether an OCPP on/off switch is still inside its blanking window."""
    try:
        from evse_controller.drivers.evse.ocpp_manager import (
            ocpp_switch_blanking,
        )

        return ocpp_switch_blanking()
    except Exception:
        return False


def _ocpp_handoff_active() -> bool:
    """Whether OCPP owns the Wallbox or is still switching it.

    The Wallbox reports DISCONNECTED (raw 0) throughout an OCPP handoff,
    not only during the short switch-blanking window, so a FREERUN reading
    is phantom while either is true.
    """
    if _ocpp_transition_blanking():
        return True
    try:
        from evse_controller.drivers.evse.ocpp_manager import ocpp_manager

        return ocpp_manager.get_state() is True
    except Exception:
        return False


@dataclass
class StorageDecision:
    """Structured result of the three-tier store/export evaluation.

    ``_should_use_bidirectional_mode()`` keeps returning a bool for existing
    callers; this object carries the reasoning the dashboard needs without
    recomputing the decision.
    """

    use_bidirectional: bool
    tier: str
    reason: str
    current_rate_p: float
    future_rate_p: Optional[float] = None
    target_slot: Optional[int] = None
    round_trip: Optional[float] = None
    efficiency_label: str = ""


@dataclass
class DecisionSnapshot:
    """Dashboard-facing record of the last control decision.

    Written by the control-loop thread in ``get_control_state()`` and
    ``set_home_demand_levels()``, read by Flask when it renders the dashboard.
    A single reference assignment is atomic in CPython, and the dashboard
    tolerates a snapshot that is up to one control cycle (~20 s) old.
    """

    updated_at: datetime
    mode: str
    reason: str
    detail: str = ""
    soc_percent: int = -1
    target_soc_percent: Optional[float] = None
    projected_soc_at_2330: Optional[float] = None
    planned_export_slots: Optional[list] = None
    planned_slot_actions: Optional[dict] = None
    current_rate_p: Optional[float] = None
    target_rate_p: Optional[float] = None
    target_slot: Optional[int] = None
    harvest_current_a: Optional[float] = None
    surplus_w: Optional[float] = None
    efficiency_pct: Optional[float] = None
    efficiency_label: str = ""
    min_gain_p: Optional[float] = None
    charge_min_a: Optional[float] = None
    charge_max_a: Optional[float] = None
    discharge_min_a: Optional[float] = None
    discharge_max_a: Optional[float] = None
    discharge_aggressive: bool = True
    charge_activation_w: Optional[float] = None
    discharge_activation_w: Optional[float] = None
    # Extra context for the "why this decision?" page.  Defaults keep the
    # snapshot useful for branches that do not need them.
    decision_tier: str = ""
    store_decision: bool = False
    shortfall: bool = False
    import_rate_p: Optional[float] = None
    # The buffer floor at decision time.  Kept under the historical field
    # name; it is the lower discretionary floor, not the hard floor.
    house_floor_soc: Optional[float] = None
    charge_cap_percent: Optional[float] = None
    stored_cost_p: Optional[float] = None
    voltage_v: Optional[float] = None
    # Ledger at decision time.  Captured automatically by _record_decision so
    # the explanation page can show what produced stored_cost_p.
    ledger_dc_kwh: Optional[float] = None
    ledger_cost_gbp: Optional[float] = None
    ledger_stored_cost_p: Optional[float] = None
    ledger_delivered_cost_p: Optional[float] = None
    ledger_basis: str = ""
    ledger_seeded: bool = False
    ledger_saved_today_gbp: Optional[float] = None


class IOctGoWithAgileOutgoingTariff(Tariff):
    """Smart Octopus Go tariff with Agile Outgoing or fixed export display.

    This tariff combines:
    - Intelligent Octopus Go import (cheap rate 23:30-05:30) or standard
      Octopus Go import (cheap rate 00:30-05:30)
    - Agile Outgoing or fixed-tier export display on the dashboard
    - Intelligent bidirectional load-following for solar charging

    Standard Octopus Go is a special case of the same controller: only the
    import window and the automatic OCPP handoff differ.  The dashboard shows
    a 48-cell visual strip of today's export rates, allowing users to see peak
    export periods at a glance.

    The tariff intelligently chooses between:
    - LOAD_FOLLOW_DISCHARGE: Export when current rates are favorable
    - LOAD_FOLLOW_BIDIRECTIONAL: Store solar energy based on three-tier logic:

    **Energy Shortfall Mode:**

    Before applying the storage/export logic, the tariff projects the SoC at
    23:30 slot by slot.  Conservative coverage uses the rolling house-load
    forecast where available; otherwise ordinary slots lose
    NON_EXPORT_SLOT_SOC_LOSS_PERCENT.  Free-import session slots gain the
    full-charge rate, grid-support session slots lose the bulk-export rate and
    planned EV-away slots are left out entirely.

    The three SoC floors are explicit percentages, always ordered
    ``hard <= buffer <= bulk``.  ``hard_floor_soc`` is the protection floor.
    ``buffer_floor_soc`` is the lower discretionary floor: house and grid-load
    coverage may spend down to it with either conservative or aggressive
    discharge, and the DP uses it as its single discretionary floor.
    ``bulk_floor_soc`` is the higher discretionary floor: planned bulk and
    priority exports stop there, while ordinary house coverage may still use
    the buffer below it.  Priority exports whose price beats offsetting the
    house load get first claim.  Exports are planned before lower-value house
    use: conservative coverage comes next, then surplus exports and aggressive
    discharge, which use the buffer.

    If the projection is below the buffer floor, the day is treated as an
    energy shortfall.  High-value exports already planned are still
    protected:

    - Planned exports may still run down to the bulk floor, because their
      sale value beats covering the house at 3 A.
    - While such a slot is still ahead, house discharge is paused so the pack
      is not spent before the export.  Surplus solar may still charge it.
    - In the buffer zone (between the buffer and bulk floors), discharge may
      cover the house or grid load with either conservative or aggressive
      bias; the per-slot price gate chooses.  Conservative coverage leaves a
      small import (activation floored at the 3 A minimum, -0.5 A bias) so it
      does not intentionally export.
    - Below the buffer floor, discretionary house discharge stops; the house
      imports and surplus solar may still charge.  Planned exports can still
      run down to the bulk floor.
    - At or above the bulk floor, aggressive load-following is allowed and
      planned bulk/priority exports may run down to the bulk floor.
    - The shortfall state is recalculated whenever the export plan is
      recalculated (slot boundaries, significant SoC changes, and rate
      refreshes), keeping the plan and discharge mode consistent.

    **Three-Tier Storage Decision:**

    Tier 1 - Storage Floor (< STORAGE_FLOOR_THRESHOLD_P p/kWh):
      Always store - rate is too trivial to justify exporting

    Tier 2 - Self-Use Value (STORAGE_FLOOR_THRESHOLD_P p-SELF_USE_VALUE_THRESHOLD_P p/kWh, low SoC):
      Store for self-consumption when SoC is below threshold
      (avoids importing at the peak rate later; the effective value is the
      peak import price less the minimum profit margin, times the measured
      harvest -> self-use round trip, i.e. charge at the actual solar current
      and discharge at ~3 A)

    Tier 3 - Future Export Optimization (all other cases):
      Store if: (best_future_rate - margin) × solar round trip > current_rate
      Export otherwise

    Decision summary:
        if current_rate < STORAGE_FLOOR_THRESHOLD_P:
            STORE (rate too trivial)
        elif current_rate < self_use_value and SoC < threshold:
            STORE (self-use value)
        elif (future_rate - margin) × solar_round_trip > current_rate:
            STORE (better future value)
        else:
            EXPORT now

    **Missing rate data is 0p, not a mode.**  If Octopus has not supplied
    prices, every current and future export price is treated as 0p.  The tier
    logic then stores (Tier 1) and the export planner finds no profitable
    slots.  There is no separate "no rates" branch, and stale prices from a
    previous day are ignored.

    **The solar current is not fixed at 3 A.**  In bidirectional mode the
    load-following loop charges at whatever current the solar surplus supports
    (from the Wallbox minimum up to the configured maximum).  The efficiency
    therefore depends on the surplus, and the same store/export comparison must
    use the current that will actually be used:

    - 3 A harvest -> export at the configured current: 0.580 × 0.943 = 0.547
    - 6 A harvest -> export: 0.778 × 0.943 = 0.734
    - 12 A harvest -> export: 0.880 × 0.943 = 0.830
    - grid charge at max -> export at max: 0.883 × 0.943 = 0.833
    - 3 A harvest -> self-use discharge at 3 A: 0.580 × 0.734 = 0.426

    Using 3 A for every solar decision is pessimistic on a sunny day: it can
    export when storing at 6–12 A would have paid.  The tariff estimates the
    current from the live grid surplus, rounds up to a measured point, and
    uses that for the threshold.  Rounding up is deliberate: efficiency
    improves with current, so rounding down understates the round trip and can
    reject a profitable store.  A grid charge for arbitrage still runs at the
    maximum current, and a self-use discharge is assumed to run at the Wallbox
    minimum (~3 A, which is enough to cover the house base load).

    Attributes:
        time_of_use (dict): IOCTGO time periods and rates
        agile_rates (list): Today's Agile Outgoing rates (p/kWh)
        agile_rates_fetched_at (datetime): When rates were last fetched
        STORAGE_FLOOR_THRESHOLD_P (float): Rate below which always store (=off peak import price)
        SELF_USE_VALUE_THRESHOLD_P (float): Effective self-use value at the minimum
            harvest current (peak import price times the 3 A/3 A round trip).
            The live decision uses the actual harvest current instead.
        BATTERY_ROUND_TRIP_EFFICIENCY_BIDIRECTIONAL (float): Solar-harvest
            round trip at the minimum current (3 A charge → export current
            discharge); a floor/reference value, not the live threshold
        BATTERY_ROUND_TRIP_EFFICIENCY (float): Grid-charge → export round trip
        STORED_TO_AC_EFFICIENCY (float): Pack → AC efficiency at export current
        SOC_CAPACITY_KWH (float): Effective kWh per 100% dashboard SoC
        EFFICIENCY_MODEL (BatteryEfficiencyModel): Measured current-dependent model
        SOLAR_CHARGE_REFERENCE_CURRENT (float): Minimum harvest current, used
            when the solar surplus is unknown
        SELF_USE_DISCHARGE_REFERENCE_CURRENT (float): Discharge current assumed
            for self-consumption (~3 A, the house base load)
        EXPORT_REFERENCE_CURRENT (float): Discharge current used for export
        MIN_PROFIT_MARGIN_P_PER_KWH (float): Minimum profit margin, p/kWh
            delivered, required before cycling the battery or exporting
    """

    #: Export prices come from the fetched Agile Outgoing series, not the
    #: fixed ``time_of_use`` bands.  ``export_source: tiers`` switches this off
    #: per instance so Outgoing/Prime can use the price table.
    dynamic_export = True

    #: Use the configured standard/cheap/peak import and export tiers.
    uses_price_tiers = True

    #: The outgoing-product presets all share this controller.
    price_presets = IOG_PRESETS

    #: Allow the planner to run at all.  The user-facing setting is
    #: ``LEARNING_MODE``; ``preview`` records plans without changing control.
    #: Tests disable this class-level switch by default.
    ENABLE_SHADOW_PLANNER = True

    #: Keep idle OCPP out of the way for this long after a control-mode or
    #: hybrid-mode change, so the new plan can settle before a handoff arms.
    IDLE_OCPP_SETTLE_SECONDS = 5 * 60.0

    #: Activation sentinel for an unconditional hybrid floor-plus-follow arc.
    #: Negative means the discharge calculation always commands at least the
    #: floor, even while solar is exporting, and follows positive house import
    #: above it continuously without waiting for a control tick.
    HYBRID_FLOOR_ALWAYS_DISCHARGE_ACTIVATION_W = -999999.0

    #: A BMS SoC report older than this is treated as stale for readiness
    #: discharge decisions.  The estimator keeps integrating measured power,
    #: but without a report it is not safe to keep exporting near the target.
    READINESS_STALE_SOC_SECONDS = 15 * 60.0

    #: A reported SoC jump larger than this is a real state change (for
    #: example the car was driven while unplugged), not filter noise.  Re-anchor
    #: instead of applying the small per-report correction cap repeatedly.
    LARGE_SOC_JUMP_PERCENT = 10.0

    #: While the estimate is within this distance of a repeated report, do not
    #: feed the same value into the filter on every control tick.  If it is
    #: further away, keep observing until it converges.
    REPEAT_REPORT_CONVERGE_PERCENT = 0.5

    #: Allow peak-rate grid charging to meet later high-value exports.  The
    #: off-peak/session charging paths are unaffected; this only gates the
    #: extra pre-export top-up.
    ENABLE_EXPORT_RECHARGE = True

    #: Extra SoC to leave above the export floor when buying pre-export
    #: energy.  The floor is a hard operating limit, so a small buffer absorbs
    #: forecast and efficiency error without materially oversizing the buy.
    EXPORT_RECHARGE_BUFFER_SOC = 1.0

    #: Default/fallback SoC resolution for the shadow planner.  The active
    #: resolution comes from ``planner.soc_step_percent`` (0.5% or 1.0%),
    #: matching the policy report's display resolutions.
    SHADOW_SOC_STEP_PERCENT = 0.5

    @staticmethod
    def _general_arcs_enabled() -> bool:
        return bool(
            getattr(config, "PLANNER_GENERAL_ARCS_ENABLED", False)
        )

    def _soc_step_percent(self) -> float:
        """Active DP SoC grid resolution in percentage points."""
        try:
            return float(config.PLANNER_SOC_STEP_PERCENT)
        except Exception:
            return float(self.SHADOW_SOC_STEP_PERCENT)

    #: House load assumed when the profile has no forecast for a slot.  A
    #: zero would make exports look free and is not a safe planning default.
    SHADOW_LOAD_FALLBACK_KW = 0.72

    # Agile Outgoing tariff codes by region
    AGILE_TARIFF_CODES = {
        'A': 'AGILE-OUTGOING-19-05-13',
        'B': 'AGILE-OUTGOING-19-05-13',
        'C': 'AGILE-OUTGOING-19-05-13',
        'D': 'AGILE-OUTGOING-19-05-13',
        'E': 'AGILE-OUTGOING-19-05-13',
        'F': 'AGILE-OUTGOING-19-05-13',
        'G': 'AGILE-OUTGOING-19-05-13',
        'H': 'AGILE-OUTGOING-19-05-13',
        'J': 'AGILE-OUTGOING-19-05-13',
        'K': 'AGILE-OUTGOING-19-05-13',  # Southern Wales (default)
        'L': 'AGILE-OUTGOING-19-05-13',
        'M': 'AGILE-OUTGOING-19-05-13',
        'N': 'AGILE-OUTGOING-19-05-13',
        'P': 'AGILE-OUTGOING-19-05-13',
    }

    # SoC at or below which the pack is never discharged.
    BATTERY_PROTECTION_RESERVE_SOC = 25

    # Activation power that no house load will reach.  Used when even the
    # minimum discharge output cannot repay the stored energy, so a discharge
    # must never start rather than exporting at a loss.
    NEVER_DISCHARGE_ACTIVATION_W = 1_000_000.0

    # Window used to estimate the recent rate of change of "saved today".
    SAVINGS_RATE_WINDOW_SECONDS = 120

    # Smallest ledger that is trusted as a cost basis.  A few watt-seconds of
    # meter noise must not price the whole pack; below this the fallback cost
    # is used instead.
    MIN_LEDGER_BASIS_KWH = 0.05

    # Version of the on-disk state.  Bump when a field changes meaning so a
    # future loader can migrate rather than silently misread old data.
    STATE_VERSION = 1

    # Restore the continuous and reported SoC across a quick restart only.
    # Production restarts complete in about 4-5 seconds (roughly 7-8 seconds
    # after the state save); the pack cannot have been driven during that gap.
    SOC_RESTORE_MAX_AGE_SECONDS = 60.0

    # Test hook: point persistence at a temporary file.  Production uses
    # config.IOCTGO_AGILE_STATE_FILE.
    STATE_PATH = None

    # Ledger settling after a direction change.  The Wallbox powers up or down
    # before it reaches the commanded current and draws roughly 200 W while it
    # does so.  These are the delays already used by the Wallbox thread
    # (``start_charging`` and ``large_change``); ignore the ledger for the same
    # time so that transient is not booked at the import price.  Current
    # changes within an active direction are not delayed.
    LEDGER_STARTUP_SETTLE_SECONDS = 21.9
    LEDGER_SHUTDOWN_SETTLE_SECONDS = 10.9
    LEDGER_DIRECTION_DEADBAND_W = 50.0

    # Load-following discharge biases.  Positive exports the excess, negative
    # deliberately leaves a small import.
    AGGRESSIVE_DISCHARGE_BIAS_A = 0.5
    CONSERVATIVE_DISCHARGE_BIAS_A = -0.5

    # Styles for the compact decision line.  Kept separate from the rate-strip
    # CSS so the line is styled even while the rates are still loading.
    DECISION_LINE_CSS = """
    <style>
    .ioctgo-decision-line {
        display: flex;
        flex-wrap: wrap;
        align-items: baseline;
        gap: 2px 10px;
        font-size: 12px;
        line-height: 1.35;
        color: #444;
        margin: 8px 0 0;
        padding: 0 2px;
    }
    .ioctgo-decision-line .ioctgo-mode {
        color: #111;
        font-weight: 600;
        white-space: nowrap;
    }
    .ioctgo-decision-line .ioctgo-reason { color: #555; }
    .ioctgo-decision-line .ioctgo-metric {
        color: #666;
        white-space: nowrap;
    }
    .ioctgo-decision-line .ioctgo-saved {
        color: #2e7d32;
        font-weight: 600;
        white-space: nowrap;
    }
    .ioctgo-decision-line .ioctgo-lost {
        color: #c62828;
        font-weight: 600;
        white-space: nowrap;
    }
    .ioctgo-decision-line .ioctgo-rate {
        color: #777;
        font-weight: 400;
        font-variant-numeric: tabular-nums;
        white-space: nowrap;
    }
    .ioctgo-decision-line .ioctgo-explain {
        color: #0b5cad;
        font-weight: 600;
        text-decoration: none;
        white-space: nowrap;
    }
    .ioctgo-decision-line .ioctgo-explain:hover { text-decoration: underline; }
    @media (max-width: 700px) {
        .ioctgo-decision-line { font-size: 11px; gap: 2px 8px; }
    }
    </style>
    """

    def __init__(self, command_queue: Optional[queue.Queue] = None, battery_capacity_kwh=None,
                 bulk_discharge_start_time=None, bulk_discharge_end_time=None, enable_bulk_discharge=None,
                 state_path=None):
        """Initialize tariff with IOCTGO logic and Agile Outgoing rate fetching."""
        super().__init__(command_queue=command_queue)

        # Resolve the configured standard/cheap/peak table once.  The Agile
        # preset keeps the dynamic export series; Outgoing/Prime/no-export
        # presets use the fixed tiers instead.  A preset for another product
        # (e.g. Cosy) leaves this controller on its legacy bands so a tariff
        # switch cannot silently apply someone else's prices.
        if self.price_preset_accepted():
            self._resolved_price_table = config.build_price_table()
        else:
            self._resolved_price_table = None
        self.dynamic_export = (
            self._resolved_price_table.dynamic_export
            if self._resolved_price_table is not None
            else True
        )
        self.dynamic_import = config.TARIFF_PRESET == "agile_import"
        # Agile import storage must exist before the initial self-use value is
        # computed below.
        self.agile_import_rates = []
        self.agile_import_rates_fetched_at = None

        # Where the ledger and today's saving are kept between runs.  Tests
        # pass a temporary file; production uses config.IOCTGO_AGILE_STATE_FILE.
        self._state_path_override = Path(state_path) if state_path else None

        # Supplier-requested half-hour windows.  The shared store means the web
        # UI can add one and this running tariff sees it immediately.  Tests
        # replace the attribute with an isolated store.
        self.session_store = session_store
        
        # Measured, current-dependent AC <-> pack model and effective
        # dashboard capacity come from the active vehicle profile.  See
        # reports/efficiency/REVIEW.md, battery_efficiency.py and
        # vehicle_profiles.py.  Legacy installations use the measured 48.292
        # kWh Leaf calibration until an explicit vehicle change.
        profile = vehicle_profiles.current_profile()
        self.VEHICLE_ID = str(profile.get("id") or "legacy")
        self.VEHICLE_PROFILE = dict(profile)
        self.EFFICIENCY_MODEL = model_for_profile(profile)
        self.SOC_CAPACITY_KWH = float(
            profile.get("effective_soc_capacity_kwh")
            or DASHBOARD_SOC_CAPACITY_KWH
        )
        self.VEHICLE_MODEL = None
        self._vehicle_model_path = None
        self._vehicle_model_mtime = None
        self._refresh_vehicle_model()

        # Minimum profit margin, p/kWh delivered.  The old blanket 0.50
        # constant carried an implicit wear margin; the measured model is pure
        # efficiency, so make the hurdle explicit instead of hiding it in the
        # efficiency numbers.  It covers marginal wear plus unmodelled
        # actuation/forecast overheads and is deliberately a policy value, not
        # a degradation measurement.  The DP will use the same value as a
        # provision in its arc cost.
        self.MIN_PROFIT_MARGIN_P_PER_KWH = (
            config.IOCTGO_MIN_PROFIT_MARGIN_P_PER_KWH
        )

        # Reference currents.  The solar harvest current is not fixed: in
        # bidirectional mode the load-following loop charges at whatever the
        # surplus supports, from the Wallbox minimum up to the configured
        # maximum.  SOLAR_CHARGE_REFERENCE_CURRENT is the fallback when the
        # surplus is unknown, and the worst-case value for logging.  A grid
        # charge for arbitrage runs at the maximum.  A self-use discharge is
        # assumed to run at the Wallbox minimum (~3 A), because that is what
        # covers the house base load.
        #
        # Use the configured currents directly: the model clamps efficiency at
        # the last measured point (16 A) but extrapolates AC power above it, so
        # a non-derated 32 A unit plans proportionally more export than the
        # derated test unit.  If your Wallbox is physically derated, set
        # WALLBOX_MAX_CHARGE_CURRENT / WALLBOX_MAX_DISCHARGE_CURRENT to the
        # derated value (e.g. 16 A).
        # Clamp the configured references to the EVSE's detected capability.
        # The config can only make the limits stricter unless the explicit
        # override flag is set for a register that is known to be wrong.
        self._apply_hardware_limits()

        # Worst-case solar round trip, at the minimum harvest current.  The
        # live decision uses the surplus-derived current instead; this is the
        # floor used when the surplus is unknown and for logging.
        self.BATTERY_ROUND_TRIP_EFFICIENCY_BIDIRECTIONAL = (
            self.solar_export_round_trip()
        )

        # Storage decision thresholds - TODO: move to config.yaml
        # Below this rate, always store solar energy regardless of other factors
        # This prevents exporting at trivial rates when energy may be needed later
        self.STORAGE_FLOOR_THRESHOLD_P = self._import_cheap_p()

        # Self-use value threshold at the minimum harvest current.  The live
        # decision recomputes this from the actual harvest current.
        self.SELF_USE_VALUE_THRESHOLD_P = self.self_use_value_threshold_p()
        
        self.time_of_use = {
            "low":  {"start": "23:30", "end": "05:30", "import_rate": self._import_cheap_p() / 100, "export_rate": self._export_standard_p()},
            "high": {"start": "05:30", "end": "23:30", "import_rate": self._import_standard_p() / 100, "export_rate": self._export_standard_p()}
        }
        # The resolved table is authoritative for the cheap window.  Standard
        # Octopus Go uses 00:30-05:30; Intelligent Octopus Go uses 23:30-05:30.
        table = self.resolved_price_table()
        if table is not None:
            cheap_windows = table.import_windows.get("cheap", ())
            if cheap_windows:
                cheap_start, cheap_end = cheap_windows[0].text.split("-")
                self.time_of_use = {
                    "low": {
                        "start": cheap_start,
                        "end": cheap_end,
                        "import_rate": self._import_cheap_p() / 100,
                        "export_rate": self._export_standard_p(),
                    },
                    "high": {
                        "start": cheap_end,
                        "end": cheap_start,
                        "import_rate": self._import_standard_p() / 100,
                        "export_rate": self._export_standard_p(),
                    },
                }
        
        if self.dynamic_import:
            self.time_of_use = {
                "dynamic": {
                    "start": "00:00",
                    "end": "24:00",
                    "import_rate": self._import_standard_p() / 100,
                    "export_rate": self._export_standard_p(),
                }
            }

        # Agile Outgoing rate storage
        self.agile_rates = []  # List of {start, end, rate} dicts
        self.agile_rates_fetched_at = None
        self._rates_lock = threading.Lock()
        
        # Get region from config
        self.region = getattr(config, 'OCTOPUS_REGION', 'K')
        self.tariff_code = self.AGILE_TARIFF_CODES.get(self.region, 'AGILE-OUTGOING-19-05-13')
        
        # === IOCTGO CONFIGURABLE PARAMETERS ===
        self.BATTERY_CAPACITY_KWH = (
            battery_capacity_kwh
            if battery_capacity_kwh is not None
            else float(
                profile.get("normalized_capacity_kwh")
                or config.IOCTGO_BATTERY_CAPACITY_KWH
            )
        )
        self.ENABLE_BULK_DISCHARGE = enable_bulk_discharge if enable_bulk_discharge is not None else config.IOCTGO_ENABLE_BULK_DISCHARGE
        
        bulk_discharge_start_time = bulk_discharge_start_time if bulk_discharge_start_time is not None else config.IOCTGO_BULK_DISCHARGE_START_TIME
        self.BULK_DISCHARGE_START_TIME_STR = bulk_discharge_start_time
        self.BULK_DISCHARGE_START_TIME = self._time_to_minutes(bulk_discharge_start_time)
        
        bulk_discharge_end_time = bulk_discharge_end_time if bulk_discharge_end_time is not None else config.IOCTGO_BULK_DISCHARGE_END_TIME
        self.BULK_DISCHARGE_END_TIME_STR = bulk_discharge_end_time
        self.BULK_DISCHARGE_END_TIME = self._time_to_minutes(bulk_discharge_end_time)
        
        self.TARGET_SOC_AT_BULK_DISCHARGE_END = config.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END
        self.MIN_DISCHARGE_CURRENT = config.WALLBOX_MIN_DISCHARGE_CURRENT
        self.GRID_IMPORT_THRESHOLD_HIGH_SOC = config.IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC
        self.GRID_IMPORT_THRESHOLD_LOW_SOC = config.IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC
        
        # OCPP parameters.  Standard Octopus Go has no supplier-scheduled
        # OCPP charging, so it must not auto-trigger OCPP even when the
        # Intelligent Octopus Go setting is enabled.
        self.AUTO_OCPP_SUPPORTED = config.AUTO_OCPP_SUPPORTED
        self.SMART_OCPP_OPERATION = (
            config.IOCTGO_SMART_OCPP_OPERATION and self.AUTO_OCPP_SUPPORTED
        )
        self._state_lock = threading.Lock()
        self.OCPP_ENABLE_TIME_STR = config.IOCTGO_OCPP_ENABLE_TIME
        self.OCPP_DISABLE_TIME_STR = config.IOCTGO_OCPP_DISABLE_TIME
        self.OCPP_ENABLE_TIME = self._time_to_minutes(config.IOCTGO_OCPP_ENABLE_TIME)
        self.OCPP_DISABLE_TIME = self._time_to_minutes(config.IOCTGO_OCPP_DISABLE_TIME)
        self.OCPP_ENABLE_SOC_THRESHOLD = config.IOCTGO_OCPP_ENABLE_SOC_THRESHOLD
        self.OCPP_DISABLE_SOC_THRESHOLD = config.IOCTGO_OCPP_DISABLE_SOC_THRESHOLD
        
        # Export power, round-trip efficiency and stored-to-AC efficiency are
        # derived from the current references in _apply_hardware_limits().

        # SoC change percentages per slot (configured by user).  A zero
        # export loss or full-charge gain means "calculate from the measured
        # power model"; the non-export loss is always an explicit rate.
        self.EXPORT_SLOT_SOC_LOSS_PERCENT = config.IOCTGO_EXPORT_SLOT_SOC_LOSS_PERCENT
        self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = config.IOCTGO_NON_EXPORT_SLOT_SOC_LOSS_PERCENT
        self.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = (
            config.IOCTGO_FULL_CHARGE_SLOT_SOC_GAIN_PERCENT
        )
        
        # Planned export slots (calculated dynamically)
        self._planned_export_slots = []
        # Planned grid-charge slots: off-peak charging plus any peak-rate
        # top-up needed to serve high-value exports.
        self._planned_import_slots = []
        # Per-slot stage-1 actions behind the plan: export, conservative or
        # idle.  The 23:30 projection and the explanation table replay this
        # map, so they cannot drift from the planner's own feasibility check.
        self._planned_slot_actions = {}
        # Break-even house-load gate for each planned aggressive slot.  The
        # plan is conditional on the live load reaching this threshold, so
        # the explanation shows it instead of promising a full slot of export.
        self._aggressive_slot_gates = {}
        self._exported_slots = []  # Track slots where export actually occurred

        # Rate fetching state.  _last_fetch_date is read by
        # _have_complete_rates_for_date() before the first successful fetch,
        # so it must exist from construction rather than only after a fetch
        # that stored new data.
        self._rate_fetch_timer = None
        self._import_rate_fetch_timer = None
        self._last_fetch_attempt = None
        self._last_fetch_date = None
        self._last_rate_fetch_key = None
        
        # Cache for export plan calculation
        self._last_plan_soc = -1
        self._last_plan_slot = -1
        self._plan_cache = []
        self._prev_battery_level = -1

        # Rolling house-load profile used to estimate the SoC cost of
        # conservative and aggressive house coverage.  It falls back to the
        # flat configured constants when there is not enough history.
        self._load_profile = LoadProfile()
        self._profile_day = None
        self._profile_slots = None

        # Shadow DP and estimator history.  The planner never changes the
        # heuristic's control decision; it records what it would have chosen so
        # the plan-versus-actual report can build confidence before a switch.
        self._history = PlannerHistory()
        self._soc_estimator = None
        self._last_reported_soc = None
        self._last_estimator_at = None
        self._last_soc_history_slot = -1
        self._last_decision_history_key = None
        self._last_live_action_key = None
        self._last_shadow_slot = -1
        self._last_shadow_soc = None
        self._last_shadow_run = None
        self._restored_plan_attempted_day = None
        self._shadow_force_replan = False
        self._last_component_shadow_run = None
        self._live_policy_cells = None
        self._component_live_policy_cells = None
        self._live_policy_at = None
        self._last_plan_policy_cells = None
        self._plan_policy_seconds = 0.0
        self._last_target_signature = None
        self._last_plan_signature = None
        self._last_session_signature = None
        self._last_forecast_signature = None
        self._last_dp_action = None
        self._dp_slot_key = None
        self._dp_slot_action = None
        self._dp_slot_plan_revision = None
        self._dp_plan_revision = 0
        self._dp_control_context = None
        self._dp_requirements_signature = None
        self._dp_slot_stop_reached = False
        self._last_dp_blocked = False
        self._last_dp_blocked_reason = None
        self._dp_plan_building = False
        self._last_live_override = None
        self._tail_value_model = None
        self._active_tail_model = None
        self._tail_value_failed_id = None
        self._agile_backfill_lock = threading.Lock()
        self._agile_backfill_thread = None
        self._agile_backfill_last_attempt = None
        self._follow_gate_voltage = 240.0
        self._component_model = None
        self._component_model_path = None
        self._component_model_mtime = None
        self._component_model_histogram_enabled = None
        self._component_model_solar_shading_model = None
        self._learning_mode = self._resolve_learning_mode()
        self._mode_changed_at: Optional[datetime] = None
        self._hybrid_discharge_mode = (
            self._resolve_hybrid_discharge_mode()
        )
        self._shadow_enabled = (
            self.ENABLE_SHADOW_PLANNER
            and self._learning_mode
            in ("preview", "control_hist", "control_comp")
        )

        # House-load discharge policy, derived from the projected 23:30 SoC:
        # ``aggressive`` at or above the bulk floor, ``buffer`` between the
        # buffer and bulk floors (house/grid coverage with either bias),
        # ``idle`` below the buffer floor (no discretionary house discharge;
        # planned exports may still run down to the bulk floor), and
        # ``inhibited`` below the hard protection floor.  Updated whenever the
        # export plan is recalculated so the projection and the configured
        # demand levels stay in step.
        self._energy_shortfall = False
        self._discharge_policy = "aggressive"
        self._discharge_inhibited = False
        self._house_discharge_inhibited = False
        self._projected_soc_at_2330 = None

        # Dashboard snapshot of the last control decision.  Written by the
        # control loop; the dashboard only reads it.
        self._decision_snapshot = None
        # Last minute whose decision summary was written at INFO, so the log
        # gets one readable line per minute rather than one per control cycle.
        self._last_info_log_minute = None

        # Ledger of stored energy and what it cost, so a discharge can be
        # priced against the import it avoids.  Energy is carried in DC-side
        # kWh: AC input is multiplied by the measured charge efficiency on the
        # way in, and discharge AC output is divided by the measured discharge
        # efficiency on the way out, so the round-trip loss is charged to the
        # energy that actually comes back out.  The ledger survives midnight;
        # only the daily total resets.
        self._bank_dc_kwh = 0.0
        self._bank_cost_gbp = 0.0
        # Whether the charge already in the pack has been valued at the
        # fallback cost.  Without this, the first tiny sample booked after a
        # restart would become the entire cost basis for the pack.
        self._bank_seeded = False

        # Last measured EVSE direction (+1 charging, -1 discharging, 0 idle)
        # and the end of any settling window after a direction change.
        self._ledger_direction = 0
        self._ledger_settle_until = None

        # Estimated saving realised today by discharging stored energy, in
        # GBP, reset at local midnight.
        self._savings_day = None
        self._saved_today_gbp = 0.0
        # The same saving split by local half-hour slot.  It exists so the
        # daily report can attribute the saving to the slot it happened in;
        # sum(_saved_by_slot_gbp) always equals _saved_today_gbp.
        self._saved_by_slot_gbp = [0.0] * 48
        self._savings_last_time = None
        self._savings_last_baseline_w = 0.0
        self._savings_last_evse_w = 0.0
        # Recent (time, saved-today) samples, used to show the rate at which
        # the daily total is moving.  Only the control thread mutates this.
        self._savings_rate_history = deque(maxlen=240)
        self._savings_rate_gbp_per_hour = 0.0

        # Bring back the ledger, today's saving and the export markers from a
        # previous run.  Interval tracking is deliberately not restored: the
        # first sample after a switch or restart establishes a new baseline,
        # so the time spent away cannot be booked as if it had just happened.
        self._load_persisted_state()

        # Recompute the threshold values that depend on the current/power
        # references now that the whole object is initialised.
        self.refresh_configuration()

        # Ensure OCPP is off
        from evse_controller.drivers.evse.ocpp_manager import ocpp_manager
        ocpp_manager.initialize()
        ocpp_manager.set_state(False)

        # Fetch rates at startup (async). Keep this last so the fetch thread
        # cannot run before the instance attributes it needs are initialised.
        self._fetch_rates_async()
        self._fetch_import_rates_async()

    @staticmethod
    def _resolve_learning_mode() -> str:
        """Return the configured Learning mode.

        ``off`` is heuristic-only and stops the observer.  ``preview`` keeps
        the heuristic in control while recording the DP plan.  ``control_hist``
        and ``control_comp`` put the DP in control using the recorded or
        component load input respectively.
        """
        mode = str(config.LEARNING_MODE or "preview").strip().lower()
        if mode == "control":
            mode = "control_hist"
        if mode not in ("off", "preview", "control_hist", "control_comp"):
            warning(
                f"IOCTGO_AGILEOUT: Unknown Learning mode '{mode}'; "
                "using preview."
            )
            return "preview"
        return mode

    @staticmethod
    def _resolve_hybrid_discharge_mode() -> str:
        """Return the configured hybrid discharge mode.

        ``off`` keeps the normal fixed and pure-follow arcs.  ``aggressive``
        adds floor-plus-follow discharge arcs with the +0.5 A aggressive bias.
        """
        mode = str(
            config.LEARNING_HYBRID_DISCHARGE or "off"
        ).strip().lower()
        if mode not in ("off", "aggressive"):
            warning(
                f"IOCTGO_AGILEOUT: Unknown hybrid discharge mode '{mode}'; "
                "using off."
            )
            return "off"
        return mode

    def set_hybrid_discharge_mode(self, mode: str) -> str:
        """Change the hybrid discharge mode and reset the next plan."""
        value = str(mode or "").strip().lower()
        if value not in ("off", "aggressive"):
            raise ValueError(f"Unknown hybrid discharge mode: {mode!r}")
        changed = value != self._hybrid_discharge_mode
        self._hybrid_discharge_mode = value
        if changed:
            self._last_shadow_slot = -1
            self._last_shadow_soc = None
            self._shadow_force_replan = True
            # Keep the previous run and policy surface in force until the
            # next solve succeeds.  The plan signature mismatch forces a new
            # solve; it must not leave a heuristic-fallback gap meanwhile.
            self._last_dp_action = None
            self._clear_dp_slot_action()
            self._last_dp_blocked = False
            self._last_dp_blocked_reason = None
            # A changed arc set changes the selected plan.  Give the control
            # loop time to rebuild it before an idle OCPP handoff can arm.
            self._mode_changed_at = self.get_current_datetime()
        info(f"IOCTGO_AGILEOUT: Hybrid discharge mode set to {value}")
        return value

    @property
    def _dp_control_enabled(self) -> bool:
        return self._learning_mode in ("control_hist", "control_comp")

    @property
    def _uses_component_forecast(self) -> bool:
        """Whether the component forecast is displayed or used for control."""
        return self._learning_mode in ("preview", "control_comp")

    @property
    def learning_mode(self) -> str:
        """The active control selection."""
        return self._learning_mode

    @property
    def hybrid_discharge_mode(self) -> str:
        """The active hybrid discharge setting."""
        return self._hybrid_discharge_mode

    def set_learning_mode(self, mode: str) -> str:
        """Change the Learning mode at runtime and reset the next plan."""
        value = str(mode or "").strip().lower()
        if value == "control":
            value = "control_hist"
        if value not in ("off", "preview", "control_hist", "control_comp"):
            raise ValueError(f"Unknown Learning mode: {mode!r}")
        changed = value != self._learning_mode
        self._learning_mode = value
        if changed:
            # The idle-OCPP source changes with the control selection, and
            # the new plan needs a pass to replace the old one.  Hold off so
            # a handoff cannot arm on a half-switched plan.
            self._mode_changed_at = self.get_current_datetime()
        self._shadow_enabled = (
            self.ENABLE_SHADOW_PLANNER
            and value in ("preview", "control_hist", "control_comp")
        )
        if changed:
            self._last_shadow_slot = -1
            self._last_shadow_soc = None
            self._shadow_force_replan = True
            # Retain the previous runs and policy cells until the new mode's
            # solve succeeds, rather than falling back to the heuristic while
            # the replacement is being computed.
            self._clear_dp_slot_action()
        self._last_dp_action = None
        self._last_dp_blocked = False
        self._last_dp_blocked_reason = None
        self._last_live_override = None
        info(f"IOCTGO_AGILEOUT: Learning mode set to {value}")
        return value

    def vehicle_state_snapshot(self) -> dict:
        """Snapshot persisted ledger/savings state before a vehicle change."""
        return self._persisted_state()

    def _clear_vehicle_runtime_state(self) -> bool:
        """Forget the SoC estimate and retained DP state, returning if any."""
        had_estimate = self._soc_estimator is not None
        self._shadow_force_replan = True
        self._last_shadow_slot = -1
        self._last_shadow_soc = None
        self._last_plan_slot = -1
        self._last_plan_soc = -1
        self._prev_battery_level = -1
        self._last_dp_action = None
        self._clear_dp_slot_action()
        self._dp_control_context = None
        self._dp_requirements_signature = None
        self._last_dp_blocked = False
        self._last_dp_blocked_reason = None
        self._soc_estimator = None
        self._last_reported_soc = None
        self._last_estimator_at = None
        self._last_soc_history_slot = -1
        self._last_shadow_run = None
        self._last_component_shadow_run = None
        self._live_policy_cells = None
        self._component_live_policy_cells = None
        self._last_plan_policy_cells = None
        self._plan_policy_seconds = 0.0
        return had_estimate

    def _reset_vehicle_ledger_state(self) -> None:
        """Start a fresh stored-energy ledger for a different vehicle."""
        self._bank_dc_kwh = 0.0
        self._bank_cost_gbp = 0.0
        self._bank_seeded = False
        self._ledger_direction = 0
        self._ledger_settle_until = None
        self._savings_day = None
        self._saved_today_gbp = 0.0
        self._saved_by_slot_gbp = [0.0] * 48
        self._savings_last_time = None
        self._savings_last_baseline_w = 0.0
        self._savings_last_evse_w = 0.0
        self._savings_rate_history.clear()
        self._savings_rate_gbp_per_hour = 0.0
        self._exported_slots = []
        self._planned_export_slots = []
        self._planned_import_slots = []
        self._planned_slot_actions = {}
        self._aggressive_slot_gates = {}
        self._plan_cache = []
        self._projected_soc_at_2330 = None

    def apply_vehicle_profile(self, profile: Mapping[str, Any]) -> None:
        """Switch live vehicle capacity/model and reset vehicle-only state."""
        self.VEHICLE_PROFILE = dict(profile)
        self.VEHICLE_ID = str(profile.get("id") or "legacy")
        self.BATTERY_CAPACITY_KWH = float(
            profile.get("normalized_capacity_kwh")
            or config.IOCTGO_BATTERY_CAPACITY_KWH
        )
        self.SOC_CAPACITY_KWH = float(
            profile.get("effective_soc_capacity_kwh")
            or DASHBOARD_SOC_CAPACITY_KWH
        )
        self.EFFICIENCY_MODEL = model_for_profile(self.VEHICLE_PROFILE)
        self._clear_vehicle_runtime_state()
        self._reset_vehicle_ledger_state()
        self._refresh_vehicle_model(force=True)
        self.save_state()
        info(
            "IOCTGO_AGILEOUT: Applied vehicle profile "
            f"{self.VEHICLE_ID} ({profile.get('label', 'Vehicle')}), "
            f"nominal {self.BATTERY_CAPACITY_KWH:.1f} kWh, "
            f"effective {self.SOC_CAPACITY_KWH:.3f} kWh"
        )

    def apply_vehicle_calibration(self, profile: Mapping[str, Any]) -> None:
        """Apply a capacity recalibration without resetting the ledger."""
        self.VEHICLE_PROFILE = dict(profile)
        self.VEHICLE_ID = str(profile.get("id") or "legacy")
        self.BATTERY_CAPACITY_KWH = float(
            profile.get("normalized_capacity_kwh")
            or config.IOCTGO_BATTERY_CAPACITY_KWH
        )
        self.SOC_CAPACITY_KWH = float(
            profile.get("effective_soc_capacity_kwh")
            or DASHBOARD_SOC_CAPACITY_KWH
        )
        self.EFFICIENCY_MODEL = model_for_profile(self.VEHICLE_PROFILE)
        self._clear_vehicle_runtime_state()
        self._refresh_vehicle_model(force=True)
        self.save_state()
        info(
            "IOCTGO_AGILEOUT: Applied vehicle calibration "
            f"{self.VEHICLE_ID} ({profile.get('label', 'Vehicle')}), "
            f"effective {self.SOC_CAPACITY_KWH:.3f} kWh"
        )

    def note_vehicle_departed(self) -> None:
        """Forget the pack estimate when the car leaves the charger.

        The car may be driven for many miles while unplugged, so the
        pre-departure Kalman estimate is not a valid starting SoC when it
        returns.  Clear it and force the next plan from the measured reconnect
        report.
        """
        had_estimate = self._clear_vehicle_runtime_state()
        if had_estimate:
            info("IOCTGO_AGILEOUT: EV departed; cleared the SoC estimate")

    def note_vehicle_returned(
        self, soc: Optional[float] = None
    ) -> None:
        """Rebuild the plan for a car that has come back before its window ends.

        The measured reconnect SoC is the new anchor, so the next control pass
        must replace the old export plan and shadow run rather than spend the
        remaining away estimate or plan against the pre-trip starting SoC.
        Keep any previous DP run in force until that replacement succeeds; the
        policy surface is keyed by SoC, so the new anchor selects the right
        cell in the meantime.
        """
        self._shadow_force_replan = True
        self._last_shadow_slot = -1
        self._last_shadow_soc = None
        self._last_plan_slot = -1
        self._last_plan_soc = -1
        self._prev_battery_level = -1
        self._last_dp_action = None
        self._clear_dp_slot_action()
        self._last_dp_blocked = False
        self._last_dp_blocked_reason = None
        # Re-anchor the estimator to the measured return SoC; do not plan
        # from a pre-trip estimate.
        self._soc_estimator = None
        self._last_reported_soc = None
        self._last_estimator_at = None
        self._last_soc_history_slot = -1
        if soc is not None:
            try:
                value = float(soc)
            except (TypeError, ValueError):
                value = None
            if value is not None and 0.0 <= value <= 100.0:
                now = self.get_current_datetime()
                self._soc_estimator = SocEstimator(
                    initial_soc_percent=value,
                    capacity_kwh=self.SOC_CAPACITY_KWH,
                    at=now,
                )
                self._last_reported_soc = value
                self._last_estimator_at = now
        info("IOCTGO_AGILEOUT: EV returned; rebuilding the plan")

    def _selected_dp_run(self) -> Optional[dict]:
        if self._learning_mode == "control_comp":
            return self._last_component_shadow_run
        return self._last_shadow_run

    def _selected_policy(self):
        """The live policy cells for the active learning mode, if any."""
        if self._learning_mode == "control_comp":
            return self._component_live_policy_cells
        return self._live_policy_cells

    @staticmethod
    def _dp_action_for_slot(
        run: Optional[dict], slot: int, day
    ) -> Optional[dict]:
        """Return the run's action for *slot* on *day*.

        Older runs may not carry an action ``start``; those are accepted when
        the run itself is for the same day.  This keeps replay and test runs
        that predate the timestamp field usable.
        """
        if not run:
            return None
        run_day = run.get("day")
        for action in run.get("actions") or []:
            if action.get("slot") != slot:
                continue
            start = action.get("start")
            if start:
                try:
                    if datetime.fromisoformat(str(start)).date() != day:
                        continue
                except (TypeError, ValueError):
                    continue
            elif run_day not in (None, day.isoformat()):
                continue
            return action
        return None

    def _dp_run_usable(
        self, run: Optional[dict], slot: int, now: datetime
    ) -> bool:
        """Whether *run* still covers this slot.

        A plan remains valid while it covers the slot and none of its inputs
        have changed; age alone is not a reason to discard it or re-solve.
        """
        return self._dp_action_for_slot(run, slot, now.date()) is not None

    @staticmethod
    def _dp_action_amps(action: Mapping[str, Any]) -> int:
        commanded = action.get("commanded_current_a")
        if commanded is not None:
            return max(0, int(commanded))
        return max(0, int(round(float(action.get("current_a") or 0.0))))

    @staticmethod
    def _dp_charge_stop_target(
        action: Mapping[str, Any]
    ) -> Optional[float]:
        """Integer SoC stop target for a pure charge arc, if it has one."""
        if str(action.get("kind") or "") != "charge":
            return None
        try:
            target = float(action.get("stop_soc_percent"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(target) or not 0.0 <= target <= 100.0:
            return None
        return target

    def _dp_charge_target_reached(
        self,
        state,
        action: Mapping[str, Any],
    ) -> bool:
        """Whether the validated BMS SoC has reached a charge stop target.

        The planner uses the smooth estimator for its transition maths, but
        the physical stop guard uses the BMS report, matching the hard charge
        cap and discharge floor guards.
        """
        target = self._dp_charge_stop_target(action)
        if target is None:
            return False
        battery = getattr(state, "battery_level", -1)
        try:
            battery_value = float(battery)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(battery_value) or battery_value < 0.0:
            return False
        return battery_value >= target - 1e-9

    @staticmethod
    def _dp_discharge_stop_target(
        action: Mapping[str, Any]
    ) -> Optional[float]:
        """Integer SoC stop target for a partial-slot discharge arc."""
        if str(action.get("kind") or "") != "discharge":
            return None
        try:
            target = float(action.get("stop_soc_percent"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(target) or not 0.0 <= target <= 100.0:
            return None
        return target

    def _dp_discharge_target_reached(
        self,
        state,
        action: Mapping[str, Any],
    ) -> bool:
        """Whether the validated BMS SoC has reached a discharge stop target."""
        target = self._dp_discharge_stop_target(action)
        if target is None:
            return False
        battery = getattr(state, "battery_level", -1)
        try:
            battery_value = float(battery)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(battery_value) or battery_value < 0.0:
            return False
        return battery_value <= target + 1e-9

    def _dp_action_range(
        self, action: Mapping[str, Any]
    ) -> tuple[int, int]:
        minimum = int(math.ceil(self.MIN_DISCHARGE_CURRENT - 1e-9))
        low = int(round(float(action.get("current_min_a") or 0.0)))
        high = int(round(float(action.get("current_max_a") or 0.0)))
        low = max(minimum, low)
        high = max(low, high)
        return low, high

    def _dp_action_control(self, action: Mapping[str, Any]):
        kind = str(action.get("kind") or "")
        if kind == "idle":
            return ControlState.DORMANT, None, None, "DP: Idle"
        if kind == "charge":
            amps = self._dp_action_amps(action)
            stop_soc = self._dp_charge_stop_target(action)
            reason = (
                f"DP: Charge {amps}A to {stop_soc:.0f}%"
                if stop_soc is not None
                else f"DP: Charge {amps}A"
            )
            return (
                ControlState.CHARGE,
                amps,
                amps,
                reason,
            )
        if kind == "discharge":
            amps = self._dp_action_amps(action)
            stop_soc = self._dp_discharge_stop_target(action)
            reason = (
                f"DP: Discharge {amps}A to {stop_soc:.0f}%"
                if stop_soc is not None
                else f"DP: Discharge {amps}A"
            )
            return (
                ControlState.DISCHARGE,
                amps,
                amps,
                reason,
            )
        if kind == "general_charge":
            minimum = int(math.ceil(self.MIN_DISCHARGE_CURRENT - 1e-9))
            high = int(round(self.MAX_CHARGE_CURRENT))
            return (
                ControlState.LOAD_FOLLOW_CHARGE,
                minimum,
                high,
                f"DP: Harvest surplus {minimum}-{high}A",
            )
        if kind == "general_discharge":
            minimum = int(math.ceil(self.MIN_DISCHARGE_CURRENT - 1e-9))
            high = int(round(self.MAX_DISCHARGE_CURRENT))
            return (
                ControlState.LOAD_FOLLOW_DISCHARGE,
                minimum,
                high,
                f"DP: Cover house {minimum}-{high}A",
            )
        if kind == "general_bidirectional":
            return (
                ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
                None,
                None,
                "DP: General bidirectional follow",
            )
        if kind == "follow_solar":
            low, high = self._dp_action_range(action)
            return (
                ControlState.LOAD_FOLLOW_CHARGE,
                low,
                high,
                f"DP: Harvest solar {low}-{high}A",
            )
        if kind in (
            "follow_house_conservative",
            "follow_house_aggressive",
        ):
            low, high = self._dp_action_range(action)
            return (
                ControlState.LOAD_FOLLOW_DISCHARGE,
                low,
                high,
                f"DP: Cover house {low}-{high}A",
            )
        if kind.startswith("follow_house_floor"):
            floor = int(round(float(action.get("floor_current_a") or 0)))
            floor = max(
                int(math.ceil(self.MIN_DISCHARGE_CURRENT - 1e-9)),
                floor,
            )
            high = int(round(float(action.get("current_max_a") or 0)))
            high = max(floor, high)
            if self._hybrid_discharge_mode == "aggressive":
                return (
                    ControlState.LOAD_FOLLOW_DISCHARGE,
                    floor,
                    high,
                    f"DP: Discharge follow {floor}A+",
                )
            return (
                ControlState.LOAD_FOLLOW_DISCHARGE,
                floor,
                high,
                f"DP: Cover house {floor}A+",
            )
        if kind in (
            "follow_bidirectional_conservative",
            "follow_bidirectional_aggressive",
        ):
            return (
                ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
                None,
                None,
                "DP: Bidirectional follow",
            )
        return None

    def _clear_dp_slot_action(self) -> None:
        """Forget the committed action for the current half-hour slot."""
        self._dp_slot_key = None
        self._dp_slot_action = None
        self._dp_slot_plan_revision = None
        self._dp_slot_stop_reached = False

    def note_control_event(self, reason: str = "") -> None:
        """Invalidate the committed DP action after an external control change."""
        had_action = self._dp_slot_action is not None
        self._clear_dp_slot_action()
        self._last_dp_action = None
        if had_action:
            debug(
                "IOCTGO_AGILEOUT: Cleared committed DP slot action"
                + (f" ({reason})" if reason else "")
            )

    @staticmethod
    def _dp_control_context_key(state) -> tuple:
        evse_state = getattr(
            state, "effective_state", getattr(state, "evse_state", None)
        )
        ocpp_active = bool(_ocpp_handoff_active())
        if evse_state in DISCONNECTED_STATES:
            if ocpp_masks_disconnect(
                disconnected=True,
                ocpp_active=ocpp_active,
            ):
                # A raw DISCONNECTED during OCPP ownership is phantom.
                connection = "connected"
            else:
                connection = "disconnected"
        elif evse_state in (
            EvseState.NO_COMMS,
            EvseState.COMMS_FAILURE,
            EvseState.UNKNOWN,
            EvseState.ERROR,
            EvseState.ERROR_UNCONFIGURED_POWER_SHARING,
            EvseState.POWER_DEMAND_TOO_HIGH,
            EvseState.STANDBY,
        ):
            connection = (
                "fault:"
                + str(getattr(evse_state, "name", evse_state))
            )
        else:
            connection = "connected"
        return (connection, ocpp_active)

    def _note_dp_control_context(self, state) -> None:
        context = self._dp_control_context_key(state)
        if self._dp_control_context is None:
            self._dp_control_context = context
            return
        if context == self._dp_control_context:
            return
        self._clear_dp_slot_action()
        self._last_dp_action = None
        debug(
            "IOCTGO_AGILEOUT: DP control context changed "
            f"{self._dp_control_context} -> {context}; clearing committed "
            "slot action"
        )
        self._dp_control_context = context

    def _select_dp_action(
        self,
        state,
        current_slot: int,
        now,
        run: Optional[dict],
    ) -> Optional[dict]:
        """Choose the DP action for this slot at the current SoC."""
        policy = self._selected_policy()
        cells = (
            policy.get((now.date(), current_slot))
            if policy
            else None
        )
        if cells:
            soc = None
            if self._soc_estimator is not None:
                soc = self._soc_estimator.soc_percent
                if (
                    ev_readiness_store.active() is not None
                    and self._readiness_soc_stale(now)
                ):
                    # Bias policy lookup towards surety while the BMS value is
                    # stale; the discharge floor is blocked separately.
                    soc = self._soc_estimator.lower_bound()
            if soc is None:
                battery = getattr(state, "battery_level", -1)
                if battery is not None and battery >= 0:
                    soc = float(battery)
            if soc is not None:
                state_index = int(
                    round(soc / self._soc_step_percent())
                )
                state_index = max(
                    0, min(len(cells) - 1, state_index)
                )
                option = cells[state_index].action
                if option is not None:
                    return {
                        "slot": current_slot,
                        "kind": option.kind,
                        "current_a": option.current_a,
                        "current_min_a": option.current_min_a,
                        "current_max_a": option.current_max_a,
                        "follow": option.follow,
                        "floor_current_a": option.floor_current_a,
                        "gate_w": option.gate_w,
                        "charge_gate_w": getattr(
                            option, "charge_gate_w", None
                        ),
                        "discharge_gate_w": getattr(
                            option, "discharge_gate_w", None
                        ),
                        "charge_floor_current_a": getattr(
                            option, "charge_floor_current_a", None
                        ),
                        "discharge_floor_current_a": getattr(
                            option, "discharge_floor_current_a", None
                        ),
                        "stop_soc_percent": getattr(
                            option, "stop_soc_percent", None
                        ),
                        "charge_fraction": getattr(
                            option, "charge_fraction", 1.0
                        ),
                    }

        action = self._dp_action_for_slot(
            run, current_slot, now.date()
        )
        return dict(action) if action is not None else None

    def _dp_control_result(self, state, dayMinute: int):
        """Return the DP actuator tuple for this slot, or None to fall back.

        A slot action is selected once at the slot boundary (or after a new
        DP solve or control-context invalidation) and committed for the rest
        of the half-hour.  Ordinary SoC estimate movement does not re-roll it.
        """
        current_slot = int(dayMinute) // 30
        run = self._selected_dp_run()
        now = self.get_current_datetime()
        if not self._dp_run_usable(run, current_slot, now):
            return None

        slot_key = (now.date(), current_slot)
        revision = self._dp_plan_revision
        if (
            self._dp_slot_key == slot_key
            and self._dp_slot_action is not None
            and self._dp_slot_plan_revision == revision
        ):
            action = dict(self._dp_slot_action)
        else:
            action = self._select_dp_action(
                state, current_slot, now, run
            )
            if action is None:
                return None
            self._dp_slot_key = slot_key
            self._dp_slot_action = dict(action)
            self._dp_slot_plan_revision = revision
            self._dp_slot_stop_reached = False
        self._last_dp_action = dict(action)
        return self._dp_action_control(action)

    def _dp_follow_gate(
        self, action: Mapping[str, Any]
    ) -> Optional[float]:
        action_gate = action.get("gate_w")
        if action_gate is not None:
            try:
                return float(action_gate)
            except (TypeError, ValueError):
                pass
        run = self._selected_dp_run()
        if run is None:
            return None
        slot = action.get("slot")
        input_row = next(
            (
                item
                for item in run.get("inputs") or []
                if item.get("slot") == slot
            ),
            None,
        )
        if not input_row:
            return None
        kind = str(action.get("kind") or "")
        if kind.startswith("follow_house_floor"):
            floor = action.get("floor_current_a")
            if floor is None:
                return None
            try:
                floor = float(floor)
            except (TypeError, ValueError):
                return None
            if kind.endswith("balanced"):
                entries = input_row.get(
                    "follow_hybrid_balanced_floors"
                ) or []
                for entry in entries:
                    if not entry or len(entry) < 2:
                        continue
                    if abs(float(entry[0]) - floor) < 1e-9:
                        gate = entry[1]
                        return None if gate is None else float(gate)
                return None
            entries = input_row.get("follow_hybrid_floors") or []
            for entry in entries:
                if not entry or len(entry) < 3:
                    continue
                if abs(float(entry[0]) - floor) < 1e-9:
                    gate = (
                        entry[2]
                        if kind.endswith("aggressive")
                        else entry[1]
                    )
                    return None if gate is None else float(gate)
            return None
        if kind == "follow_house_conservative":
            key = "follow_conservative_gate_w"
        elif kind == "follow_house_aggressive":
            key = "follow_aggressive_gate_w"
        elif kind.endswith("conservative"):
            key = "follow_conservative_gate_w"
        elif kind.endswith("aggressive"):
            key = "follow_aggressive_gate_w"
        else:
            return None
        try:
            return float(input_row.get(key))
        except (TypeError, ValueError):
            return None

    def _dp_guard_soc(self, state) -> Optional[float]:
        """SoC for the hard DP guards.

        A valid BMS report is authoritative, including when it disagrees with
        the model.  While the BMS register is invalid (commonly -1 at startup
        until a current is applied), fall back to the continuous SoC estimate
        the planner is already using so the guard does not deadlock the very
        action that would make the BMS report valid.  With neither available
        the guard returns None and directional actions remain blocked.
        """
        battery = getattr(state, "battery_level", -1)
        try:
            reported = float(battery)
        except (TypeError, ValueError):
            reported = -1.0
        if math.isfinite(reported) and reported >= 0.0:
            return reported
        estimator = self._soc_estimator
        if estimator is None:
            return None
        try:
            estimate = float(estimator.soc_percent)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(estimate) or not 0.0 <= estimate <= 100.0:
            return None
        return estimate

    def _dp_action_blocked(self, state, action: Mapping[str, Any]) -> bool:
        """Return True when a DP action would cross a hard SoC guard."""
        kind = str(action.get("kind") or "")
        guard_soc = self._dp_guard_soc(state)
        # Check the actual reported SoC, not only the projection-derived
        # ``_discharge_inhibited`` flag.  A retained or estimator-based DP
        # plan can otherwise command discharge while the pack is already at
        # or below the absolute floor.  When the BMS is temporarily invalid,
        # use the planner's model estimate instead of blocking every action.
        charge_blocked = (
            guard_soc is None
            or guard_soc >= self.charge_cap_percent()
        )
        discharge_blocked = (
            guard_soc is None
            or guard_soc <= self.hard_floor_soc()
            or self._discharge_inhibited
        )
        if kind in ("charge", "general_charge", "follow_solar"):
            return charge_blocked
        if kind in (
            "discharge",
            "general_discharge",
            "follow_house_conservative",
            "follow_house_aggressive",
        ) or kind.startswith("follow_house_floor"):
            return discharge_blocked
        if kind.startswith("follow_bidirectional") or (
            kind == "general_bidirectional"
        ):
            return charge_blocked or discharge_blocked
        return False

    def _current_import_price(self, current_slot: int) -> float:
        """Import price for the current slot from the recorded DP input."""
        run = self._selected_dp_run()
        if run:
            row = next(
                (
                    item
                    for item in run.get("inputs") or []
                    if item.get("slot") == current_slot
                ),
                None,
            )
            if row and row.get("import_p") is not None:
                try:
                    return float(row["import_p"])
                except (TypeError, ValueError):
                    pass
        return float(self._import_standard_p())

    def _worst_planned_export_rate(
        self,
        current_slot: int,
        current_action: Optional[Mapping[str, Any]] = None,
    ) -> float:
        """Worst export price among the remaining planned export slots.

        A load spike spends the marginal stored energy.  When several export
        slots are planned, that energy comes first from the worst-priced one,
        so the import avoided now only has to beat that price.  The plan's
        actions already respect the SoC floor, so later priced slots that the
        plan does not intend to reach are not counted.
        """
        run = self._selected_dp_run()
        if not run:
            return self._best_alternative_export_rate(current_slot)
        actions = run.get("actions") or []
        inputs = run.get("inputs") or []
        current_horizon = None
        if current_action:
            current_horizon = current_action.get("horizon_index")
        planned: list[tuple[float, float]] = []
        for action in actions:
            if current_horizon is not None:
                if action.get("horizon_index", -1) <= current_horizon:
                    continue
            elif action.get("slot", -1) <= current_slot:
                continue
            ac_kw = action.get("ac_power_kw")
            if ac_kw is None or float(ac_kw) >= 0:
                continue
            input_row = next(
                (
                    item
                    for item in inputs
                    if item.get("horizon_index")
                    == action.get("horizon_index")
                ),
                None,
            )
            if input_row is None:
                input_row = next(
                    (
                        item
                        for item in inputs
                        if item.get("slot") == action.get("slot")
                    ),
                    None,
                )
            if not input_row:
                continue
            export_p = input_row.get("export_p")
            if export_p is None:
                continue
            load_kw = float(input_row.get("load_kw") or 0.0)
            export_kw = max(0.0, -float(ac_kw) - load_kw)
            if export_kw <= 0.0:
                continue
            planned.append((float(export_p), export_kw * 0.5))
        worst = worst_planned_export_price(planned)
        if worst is not None:
            return worst
        return self._best_alternative_export_rate(current_slot)

    def _live_spike_override(
        self,
        current_slot: int,
        dp_action: Optional[Mapping[str, Any]],
        now,
    ) -> Optional[LiveOverride]:
        """A live load/solar override for an idle DP action, or ``None``.

        The override is deliberately transient: it is recomputed from the
        live measurement on every control cycle, so the next cycle returns to
        the DP plan when the spike has gone.
        """
        if not self._dp_control_enabled or not dp_action:
            return None
        if str(dp_action.get("kind") or "") != "idle":
            return None
        snapshot = self._read_power_snapshot()
        if not snapshot:
            return None
        try:
            soc = float(snapshot.get("soc", -1))
        except (TypeError, ValueError):
            soc = -1.0
        if soc < 0:
            soc = (
                float(self._last_shadow_soc)
                if self._last_shadow_soc is not None
                else -1.0
            )
        if soc < 0:
            return None
        floor = self._normal_discharge_floor()
        target = ev_readiness_store.active()
        if target is not None and now >= target.ready_by:
            floor = max(floor, self._readiness_target_soc(target))
        voltage = float(
            snapshot.get("voltage") or config.WALLBOX_NOMINAL_VOLTAGE
        )
        min_discharge = int(
            math.ceil(self.MIN_DISCHARGE_CURRENT - 1e-9)
        )
        max_discharge = int(self.MAX_DISCHARGE_CURRENT)
        if not self._discharge_inhibited and bool(
            config.LIVE_LOAD_SPIKE_OVERRIDE
        ):
            load = load_spike_override(
                dp_action_kind="idle",
                baseline_w=float(snapshot.get("baseline_w") or 0.0),
                import_p=self._current_import_price(current_slot),
                export_opportunity_p=self._worst_planned_export_rate(
                    current_slot, dp_action
                ),
                soc=soc,
                discharge_floor=floor,
                min_current_a=min_discharge,
                max_current_a=max_discharge,
                voltage_v=voltage,
                margin_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
            )
            if load is not None:
                return load
        floor_a, activation_w = self._solar_charge_floor_for_slot(
            current_slot
        )
        return solar_spike_override(
            dp_action_kind="idle",
            surplus_w=float(snapshot.get("surplus_w") or 0.0),
            charge_floor_a=floor_a,
            activation_w=activation_w,
            soc=soc,
            charge_cap=self.charge_cap_percent(),
            min_current_a=min_discharge,
            max_current_a=int(self.MAX_CHARGE_CURRENT),
        )

    def _apply_live_override(self, evseController) -> bool:
        """Apply the current live override's ranges, if any."""
        override = self._last_live_override
        if override is None:
            return False
        if override.kind == "load":
            evseController.setDischargeCurrentBias(
                self.AGGRESSIVE_DISCHARGE_BIAS_A
            )
            evseController.setDischargeCurrentRange(
                override.min_current_a, override.max_current_a
            )
            evseController.setDischargeActivationPower(0)
            return True
        if override.kind == "solar":
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                override.min_current_a, override.max_current_a
            )
            evseController.setChargeActivationPower(override.activation_w)
            return True
        return False

    def _apply_dp_home_demand_levels(
        self, evseController, state, dayMinute: int
    ) -> bool:
        """Apply the current DP action's load-following ranges.

        Returns True when a DP action was applied.  False means the DP is
        paused or the action is unavailable; control mode must not configure
        heuristic ranges in that case.
        """
        action = self._last_dp_action
        if not action or action.get("slot") != int(dayMinute) // 30:
            return False
        kind = str(action.get("kind") or "")
        minimum = int(math.ceil(self.MIN_DISCHARGE_CURRENT - 1e-9))
        battery_level = getattr(state, "battery_level", -1)
        charge_blocked = battery_level >= self.charge_cap_percent()
        discharge_blocked = self._discharge_inhibited
        if kind == "idle":
            return True
        if kind == "charge":
            if charge_blocked:
                return False
            amps = self._dp_action_amps(action)
            evseController.setChargeCurrentRange(amps, amps)
        elif kind == "discharge":
            if discharge_blocked:
                return False
            amps = self._dp_action_amps(action)
            evseController.setDischargeCurrentRange(amps, amps)
        elif kind in (
            "general_charge",
            "general_discharge",
            "general_bidirectional",
        ):
            wants_charge = kind in (
                "general_charge",
                "general_bidirectional",
            )
            wants_discharge = kind in (
                "general_discharge",
                "general_bidirectional",
            )
            if wants_charge and charge_blocked:
                return False
            if wants_discharge and discharge_blocked:
                return False
            if wants_charge:
                charge_gate = action.get("charge_gate_w")
                if charge_gate is None:
                    return False
                charge_floor = action.get(
                    "charge_floor_current_a"
                )
                charge_min = max(
                    minimum,
                    int(round(float(charge_floor or minimum))),
                )
                evseController.setChargeCurrentBias(0.0)
                evseController.setChargeCurrentRange(
                    charge_min, self.MAX_CHARGE_CURRENT
                )
                evseController.setChargeActivationPower(
                    float(charge_gate)
                )
            if wants_discharge:
                discharge_gate = action.get("discharge_gate_w")
                if discharge_gate is None:
                    return False
                discharge_floor = action.get(
                    "discharge_floor_current_a"
                )
                discharge_min = max(
                    minimum,
                    int(round(float(discharge_floor or minimum))),
                )
                evseController.setDischargeCurrentBias(0.0)
                evseController.setDischargeCurrentRange(
                    discharge_min, self.MAX_DISCHARGE_CURRENT
                )
                evseController.setDischargeActivationPower(
                    float(discharge_gate)
                )
        elif kind == "follow_solar":
            if charge_blocked:
                return False
            low, _ = self._dp_action_range(action)
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                low, self.MAX_CHARGE_CURRENT
            )
            evseController.setChargeActivationPower(
                self._charge_activation_w_for_current(low)
            )
        elif kind in (
            "follow_house_conservative",
            "follow_house_aggressive",
        ):
            if discharge_blocked:
                return False
            gate = self._dp_follow_gate(action)
            if gate is None:
                return False
            low, _ = self._dp_action_range(action)
            bias = (
                self.CONSERVATIVE_DISCHARGE_BIAS_A
                if kind.endswith("conservative")
                else self.AGGRESSIVE_DISCHARGE_BIAS_A
            )
            evseController.setDischargeCurrentBias(bias)
            evseController.setDischargeCurrentRange(
                low, self.MAX_DISCHARGE_CURRENT
            )
            evseController.setDischargeActivationPower(gate)
        elif kind.startswith("follow_house_floor"):
            if discharge_blocked:
                return False
            floor = action.get("floor_current_a")
            if floor is None:
                return False
            floor = max(
                minimum,
                min(
                    int(round(float(floor))),
                    int(self.MAX_DISCHARGE_CURRENT),
                ),
            )
            if self._hybrid_discharge_mode == "aggressive":
                evseController.setDischargeCurrentBias(
                    self.AGGRESSIVE_DISCHARGE_BIAS_A
                )
                evseController.setDischargeCurrentRange(
                    floor, self.MAX_DISCHARGE_CURRENT
                )
                evseController.setDischargeActivationPower(
                    self.HYBRID_FLOOR_ALWAYS_DISCHARGE_ACTIVATION_W
                )
                return True
            gate = self._dp_follow_gate(action)
            if gate is None:
                return False
            if kind.endswith("balanced"):
                bias = 0.0
            elif kind.endswith("conservative"):
                bias = self.CONSERVATIVE_DISCHARGE_BIAS_A
            else:
                bias = self.AGGRESSIVE_DISCHARGE_BIAS_A
            evseController.setDischargeCurrentBias(bias)
            evseController.setDischargeCurrentRange(
                floor, self.MAX_DISCHARGE_CURRENT
            )
            evseController.setDischargeActivationPower(gate)
        elif kind in (
            "follow_bidirectional_conservative",
            "follow_bidirectional_aggressive",
        ):
            if discharge_blocked or charge_blocked:
                return False
            gate = self._dp_follow_gate(action)
            if gate is None:
                return False
            bias = (
                self.CONSERVATIVE_DISCHARGE_BIAS_A
                if kind.endswith("conservative")
                else self.AGGRESSIVE_DISCHARGE_BIAS_A
            )
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                minimum, self.MAX_CHARGE_CURRENT
            )
            evseController.setChargeActivationPower(
                self._charge_activation_w_for_current(minimum)
            )
            evseController.setDischargeCurrentBias(bias)
            evseController.setDischargeCurrentRange(
                minimum, self.MAX_DISCHARGE_CURRENT
            )
            evseController.setDischargeActivationPower(gate)
        else:
            return False
        return True

    def _latest_shadow_run(self) -> Optional[dict]:
        """Return the latest preview run for today, in memory or on disk."""
        today = self.get_current_datetime().date()
        run = self._last_shadow_run
        if run and run.get("day") == today.isoformat():
            return run
        try:
            runs = self._history.runs_for_day(today)
        except Exception:
            return None
        if not runs:
            return None
        run = max(
            runs,
            key=lambda item: (
                int(item.get("slot") or -1),
                str(item.get("ts") or ""),
            ),
        )
        self._last_shadow_run = run
        return run

    def learning_preview_label(self) -> Optional[str]:
        """A short description of the current preview or DP action."""
        if self._learning_mode == "off" or not self._shadow_enabled:
            return None
        now = self.get_current_datetime()
        slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        if self._dp_control_enabled:
            if self._last_live_override is not None:
                return f"Live: {self._last_live_override.reason}"
            if self._dp_slot_stop_reached:
                slot_action = self._dp_slot_action or {}
                discharge_target = self._dp_discharge_stop_target(
                    slot_action
                )
                if discharge_target is not None:
                    return (
                        "DP: Discharge stopped at "
                        f"{discharge_target:.0f}%"
                    )
                target = self._dp_charge_stop_target(slot_action)
                if target is not None:
                    return f"DP: Charge stopped at {target:.0f}%"
                return "DP: Charge stopped at SoC target"
            run = self._selected_dp_run()
            if self._dp_plan_building and run is None:
                return "DP: initial plan building, paused"
            if (
                self._last_dp_blocked
                and self._last_dp_blocked_reason == "guard"
            ):
                return "DP action stopped by SoC guard"
            if (
                self._last_dp_blocked
                and self._last_dp_blocked_reason == "error"
            ):
                return "DP: control error, paused"
            if run is None:
                return "DP: plan unavailable, paused"
            if not self._dp_run_usable(run, slot, now):
                return "DP: plan stale, paused"
            # In a control mode the actuator follows the live policy lookup,
            # which can differ from the recorded run path as the SoC estimate
            # moves.  Show the live action so the dashboard cannot claim an
            # aggressive gate while a conservative cell is running.
            live_action = self._last_dp_action
            if (
                isinstance(live_action, dict)
                and live_action.get("slot") == slot
                and live_action.get("kind")
            ):
                action = live_action
            else:
                action = self._dp_action_for_slot(run, slot, now.date())
            if action is None:
                return "DP: no action for this slot, paused"
            prefix = "DP: "
            append_component = False
        else:
            run = self._latest_shadow_run()
            if run is None:
                return "No preview plan yet"
            prefix = "Would: "
            append_component = True
            action = next(
                (
                    item
                    for item in run.get("actions") or []
                    if item.get("slot") == slot
                ),
                None,
            )
            if action is None:
                return "No action for this slot"
        slot_input = next(
            (
                item
                for item in run.get("inputs") or []
                if item.get("slot") == slot
            ),
            None,
        )
        label = f"{prefix}{action_label(action, slot_input)}"
        if append_component:
            component = self._component_preview_label(now)
            if component:
                label += f" · Component: {component}"
        return label

    def _time_to_minutes(self, time_str: str) -> int:
        """Convert time string in HH:MM format to minutes since midnight."""
        hours, minutes = map(int, time_str.split(":"))
        return hours * 60 + minutes

    def _config_import_prices(self) -> dict:
        if getattr(self, "_resolved_price_table", None) is None:
            # A preset for another product is configured.  Stay on this
            # controller's legacy bands rather than borrowing its prices.
            return {
                "standard": float(config.IMPORT_HIGH),
                "cheap": float(config.IMPORT_LOW),
                "peak": float(config.IMPORT_HIGH),
            }
        return {
            "standard": float(config.IMPORT_STANDARD_P),
            "cheap": float(config.IMPORT_CHEAP_P),
            "peak": float(config.IMPORT_PEAK_P),
        }

    def _config_export_prices(self) -> dict:
        if getattr(self, "_resolved_price_table", None) is None:
            return {
                "standard": float(config.EXPORT_MID),
                "cheap": float(config.EXPORT_MID),
                "peak": float(config.EXPORT_HIGH),
            }
        return {
            "standard": float(config.EXPORT_STANDARD_P),
            "cheap": float(config.EXPORT_CHEAP_P),
            "peak": float(config.EXPORT_PEAK_P),
        }

    def _import_cheap_p(self) -> float:
        return self._config_import_prices()["cheap"]

    def _import_standard_p(self) -> float:
        return self._config_import_prices()["standard"]

    def _export_standard_p(self) -> float:
        return self._config_export_prices()["standard"]

    def _evse_limits(self):
        """Return the active EVSE's hardware capability limits."""
        from evse_controller.drivers.evse.hardware_limits import (
            get_hardware_limits,
        )

        return get_hardware_limits()

    def _apply_hardware_limits(self) -> None:
        """Clamp the planning current/power references to the EVSE limits.

        The detected device capability is a ceiling: a configured current or
        power can be lower, but not higher.  ``WALLBOX_LIMIT_OVERRIDE`` is the
        explicit escape hatch for a register that is known to be wrong; the
        Wallbox still applies its own physical protection.
        """
        limits = self._evse_limits()
        override = bool(config.WALLBOX_LIMIT_OVERRIDE)

        charge_current = limits.effective_charge_current(
            config.WALLBOX_MAX_CHARGE_CURRENT,
            allow_override=override,
        )
        if charge_current is None:
            charge_current = float(config.WALLBOX_MAX_CHARGE_CURRENT)
        discharge_current = limits.effective_discharge_current(
            config.WALLBOX_MAX_DISCHARGE_CURRENT,
            allow_override=override,
        )
        if discharge_current is None:
            discharge_current = float(config.WALLBOX_MAX_DISCHARGE_CURRENT)

        self.MAX_CHARGE_CURRENT = charge_current
        self.MAX_DISCHARGE_CURRENT = discharge_current
        self.GRID_CHARGE_REFERENCE_CURRENT = charge_current
        self.EXPORT_REFERENCE_CURRENT = discharge_current

        # The harvest and house-load references are at the minimum current,
        # but they still cannot exceed a derated maximum.
        self.SOLAR_CHARGE_REFERENCE_CURRENT = min(
            float(config.WALLBOX_MIN_CHARGE_CURRENT), charge_current
        )
        self.SELF_USE_DISCHARGE_REFERENCE_CURRENT = min(
            max(
                float(config.WALLBOX_MIN_DISCHARGE_CURRENT),
                float(config.WALLBOX_MIN_CHARGE_CURRENT),
            ),
            discharge_current,
        )

        power_kw = limits.effective_discharge_power_kw(
            config.MAX_EXPORT_POWER_KW,
            allow_override=override,
        )
        if power_kw is None:
            power_kw = float(config.MAX_EXPORT_POWER_KW)
        self.EXPORT_POWER_KW = min(
            float(power_kw),
            self.EFFICIENCY_MODEL.discharge_ac_power_kw(discharge_current),
        )

        # Grid charge -> export round trip and pack -> AC efficiency at the
        # clamped export current.
        self.BATTERY_ROUND_TRIP_EFFICIENCY = (
            self.EFFICIENCY_MODEL.round_trip_efficiency(
                charge_current,
                discharge_current,
            )
        )
        self.STORED_TO_AC_EFFICIENCY = (
            self.EFFICIENCY_MODEL.discharge_efficiency(discharge_current)
        )

    def refresh_configuration(self) -> None:
        """Re-apply device limits after a config or driver change."""
        self._apply_hardware_limits()
        self._clear_dp_slot_action()
        self._last_dp_action = None
        self.BATTERY_ROUND_TRIP_EFFICIENCY_BIDIRECTIONAL = (
            self.solar_export_round_trip()
        )
        self.STORAGE_FLOOR_THRESHOLD_P = self._import_cheap_p()
        self.SELF_USE_VALUE_THRESHOLD_P = self.self_use_value_threshold_p()

    def hard_floor_soc(self) -> float:
        """Hard protection floor for discharge and export.

        The configured value can raise the device's physical protection floor
        (for example to 40% in winter), but it cannot lower it.  A value above
        100 is clamped to 100.
        """
        hardware_floor = float(
            self._evse_limits().min_discharge_soc_percent
        )
        try:
            configured = float(config.HARD_FLOOR_SOC)
        except (TypeError, ValueError):
            configured = float(self.BATTERY_PROTECTION_RESERVE_SOC)
        return max(hardware_floor, min(100.0, configured))

    def _buffer_floor_soc(self) -> float:
        """Lower discretionary SoC floor for house and grid-load coverage.

        At or above this floor the pack may cover the house with either
        conservative or aggressive discharge; below it, discretionary house
        discharge stops and the house imports.  Planned bulk and priority
        exports stop at the higher ``bulk_floor_soc``, while the hard
        protection floor remains ``hard_floor_soc``.
        """
        return float(config.BUFFER_FLOOR_SOC)

    def _bulk_floor_soc(self) -> float:
        """Higher discretionary SoC floor for planned bulk/priority export."""
        return float(config.BULK_FLOOR_SOC)

    def self_use_discharge_efficiency(self) -> float:
        """Pack-to-AC efficiency at the ~3 A house-load reference."""
        return self.EFFICIENCY_MODEL.discharge_efficiency(
            self.SELF_USE_DISCHARGE_REFERENCE_CURRENT
        )

    def export_discharge_efficiency(self) -> float:
        """Pack-to-AC efficiency at the maximum export current."""
        return self.EFFICIENCY_MODEL.discharge_efficiency(
            self.EXPORT_REFERENCE_CURRENT
        )

    def export_house_break_even_p(
        self, import_price_p: float | None = None
    ) -> float:
        """Export price at which bulk export beats offsetting house load.

        The charge efficiency is sunk for energy already in the pack, so only
        the two discharge efficiencies matter::

            break_even = eta_house / eta_export * import_price

        At the measured 3 A (73.4%) and 16 A (94.3%) points this is 77.8% of
        the import price.  No profit margin is added: both options are ways of
        using the same stored energy, and the controller has already decided
        to use it rather than leave it in the pack.
        """
        export_eff = self.export_discharge_efficiency()
        if export_eff <= 0:
            return float("inf")
        price = (
            self._import_standard_p()
            if import_price_p is None
            else import_price_p
        )
        return self.self_use_discharge_efficiency() / export_eff * float(price)

    def _export_priority_slots(
        self, current_slot: int | None = None
    ) -> set[int]:
        """Future slots where bulk export beats offsetting house load.

        A slot qualifies when its export price is at or above
        :meth:`export_house_break_even_p` for the import price in force, and
        it is not already marked as free-import, grid-support or EV-away.
        Off-peak slots are excluded because the car is charging then.

        These slots get first claim on the pack and stop at
        ``bulk_floor_soc``, because their export value beats offsetting the
        house load.  Surplus export slots also stop at the same bulk floor;
        ordinary house coverage may use the lower buffer instead.
        """
        if current_slot is None:
            now = self.get_current_datetime()
            current_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        marked = (
            self._free_import_slots_today()
            | self._grid_support_slots_today()
            | self._away_slots_today()
        )
        qualifying = set()
        for rate_data in self._today_rates():
            slot = rate_data['start'].hour * 2 + (
                1 if rate_data['start'].minute == 30 else 0
            )
            if slot < current_slot or slot >= 47 or slot in marked:
                continue
            if self.is_off_peak(slot * 30):
                continue
            break_even = self.export_house_break_even_p(
                self._current_import_rate_p(slot * 30)
            )
            if rate_data['rate'] >= break_even:
                qualifying.add(slot)
        return qualifying

    def _pending_priority_export_slots(
        self, current_slot: int
    ) -> list[int]:
        """Planned high-value export slots that are still ahead.

        These are the slots the planner has deliberately kept energy for, so
        the house load must not spend that energy first.  A slot is included
        only when it is strictly after the current one: during the export slot
        itself ``get_control_state()`` already commands the discharge.
        """
        priority = self._export_priority_slots(current_slot)
        return sorted(
            slot
            for slot in self._planned_export_slots
            if slot > current_slot and slot in priority
        )

    def _reserve_slots_for_priority_export(
        self, current_slot: int, day_minute: int
    ) -> list[int]:
        """Planned priority slots that beat covering the house right now.

        Pausing discharge is only justified when the best planned export price
        clears the current house-offset break-even.  If it does not, covering
        the house now is the better use of the stored energy and conservative
        discharge remains correct.
        """
        pending = self._pending_priority_export_slots(current_slot)
        if not pending:
            return []
        best_rate_p = max(
            self._current_export_rate_p(slot) for slot in pending
        )
        break_even_p = self.export_house_break_even_p(
            self._current_import_rate_p(day_minute)
        )
        return pending if best_rate_p >= break_even_p else []

    def _export_slot_soc_loss_percent(self) -> float:
        """SoC lost by one half-hour of bulk export.

        A configured value wins; zero means "derive it from the measured
        export power, efficiency and usable capacity".
        """
        if self.EXPORT_SLOT_SOC_LOSS_PERCENT > 0:
            return self.EXPORT_SLOT_SOC_LOSS_PERCENT
        return (
            self.EXPORT_POWER_KW / self.STORED_TO_AC_EFFICIENCY
            * 0.5 / self.SOC_CAPACITY_KWH
        ) * 100

    def _aggressive_slot_soc_loss_percent(self) -> float:
        """SoC lost by one half-hour of aggressive load-following discharge.

        Conservative coverage models the measured 3 A house-drain point.
        Aggressive mode adds the positive discharge bias, so it covers the
        house and exports the small surplus.  Scale the measured conservative
        loss by the extra current rather than inventing a separate figure.
        """
        base = max(0.0, float(self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT))
        bias_a = max(0.0, float(self.AGGRESSIVE_DISCHARGE_BIAS_A))
        reference_a = max(1.0, float(self.MIN_DISCHARGE_CURRENT))
        return base * (1.0 + bias_a / reference_a)

    def _profile_for_current_day(self) -> Optional[list[SlotLoad]]:
        """The rolling house-load profile for the current local day."""
        day = self.get_current_datetime().date()
        if self._profile_day != day:
            self._profile_slots = self._load_profile.for_date(day)
            self._profile_day = day
        return self._profile_slots

    def _profile_stats(self, slot: int) -> Optional[SlotLoad]:
        profile = self._profile_for_current_day()
        if not profile or slot < 0 or slot >= len(profile):
            return None
        stats = profile[slot]
        return stats if stats.available else None

    def _house_load_soc_loss_percent(
        self, load_w: float, *, aggressive: bool
    ) -> float:
        """Half-hour SoC loss for covering *load_w* with the Wallbox.

        The forecast load is the grid import before the Wallbox.  The
        conservative bias leaves a small import; the aggressive bias covers
        the house and exports the small surplus.  The current is quantised to
        whole amps, so the measured 4 A/5 A efficiency steps are included.
        """
        volts = float(config.WALLBOX_NOMINAL_VOLTAGE)
        min_current = max(1.0, float(self.MIN_DISCHARGE_CURRENT))
        max_current = max(
            min_current, float(config.WALLBOX_MAX_DISCHARGE_CURRENT)
        )
        if not aggressive and load_w < min_current * volts:
            # Conservative mode refuses to start below its minimum output.
            return 0.0
        bias = (
            self.AGGRESSIVE_DISCHARGE_BIAS_A
            if aggressive
            else self.CONSERVATIVE_DISCHARGE_BIAS_A
        )
        biased = load_w / volts + bias
        current = float(round(max(min_current, min(biased, max_current))))
        current = max(min_current, min(current, max_current))
        output_w = current * volts
        efficiency = self.EFFICIENCY_MODEL.discharge_efficiency(current)
        dc_kw = output_w / max(efficiency, 1e-6) / 1000.0
        return dc_kw * 0.5 / self.SOC_CAPACITY_KWH * 100.0

    def _conservative_slot_soc_loss(
        self, slot: int, fallback: Optional[float] = None
    ) -> float:
        """Conservative half-hour SoC loss, forecast when history allows."""
        stats = self._profile_stats(slot)
        if stats is not None and stats.p90_w is not None:
            return self._house_load_soc_loss_percent(
                max(0.0, stats.p90_w), aggressive=False
            )
        if fallback is not None:
            return max(0.0, float(fallback))
        return max(0.0, float(self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT))

    def _aggressive_slot_soc_loss(
        self, slot: int, fallback: Optional[float] = None
    ) -> float:
        """Aggressive half-hour SoC loss, forecast when history allows."""
        stats = self._profile_stats(slot)
        if stats is not None and stats.median_w is not None:
            return self._house_load_soc_loss_percent(
                max(0.0, stats.median_w), aggressive=True
            )
        if fallback is not None:
            return max(0.0, float(fallback))
        return self._aggressive_slot_soc_loss_percent()

    def _conservative_would_activate(self, slot: int) -> bool:
        """Whether the forecast expects conservative coverage to start."""
        stats = self._profile_stats(slot)
        if stats is None or stats.p90_w is None:
            # Without a forecast, keep the conservative coverage: it is the
            # higher-value use of the stored energy.
            return True
        return max(0.0, stats.p90_w) >= (
            float(self.MIN_DISCHARGE_CURRENT)
            * float(config.WALLBOX_NOMINAL_VOLTAGE)
        )

    def _integrate_estimator_power(self, state, now) -> None:
        """Advance the estimator from measured AC power."""
        if self._soc_estimator is None or self._last_estimator_at is None:
            return
        elapsed_hours = (
            now - self._last_estimator_at
        ).total_seconds() / 3600.0
        # A control gap longer than five minutes is not integrated as if the
        # Wallbox had been running continuously.
        elapsed_hours = max(0.0, min(elapsed_hours, 5.0 / 60.0))
        ac_power = getattr(state, "ac_power", None)
        if elapsed_hours <= 0 or ac_power is None:
            return
        try:
            current = abs(
                float(getattr(state, "current", 0.0) or 0.0)
            )
        except (TypeError, ValueError):
            current = 0.0
        current = max(current, float(self.MIN_DISCHARGE_CURRENT))
        self._soc_estimator.update_from_ac_power(
            float(ac_power) / 1000.0,
            elapsed_hours,
            charge_efficiency=(
                self.EFFICIENCY_MODEL.charge_efficiency(current)
            ),
            discharge_efficiency=(
                self.EFFICIENCY_MODEL.discharge_efficiency(current)
            ),
            at=now,
        )

    def _update_soc_estimator(self, state, now):
        """Integrate the pack estimate and anchor it to the latest report."""
        if not self._shadow_enabled:
            return self._soc_estimator
        evse_state = getattr(
            state,
            "effective_state",
            getattr(state, "evse_state", None),
        )
        if evse_state in DISCONNECTED_STATES:
            if ocpp_masks_disconnect(
                disconnected=True,
                ocpp_active=_ocpp_handoff_active(),
            ):
                debug(
                    "IOCTGO_AGILEOUT: ignoring phantom disconnect during "
                    "OCPP control"
                )
            else:
                # The car is away and may have been driven.  A pre-departure
                # estimate must not be used for planning or shown as current.
                self.note_vehicle_departed()
                return self._soc_estimator
        battery = getattr(state, "battery_level", -1)
        try:
            battery = float(battery)
        except (TypeError, ValueError):
            return self._soc_estimator
        if battery < 0:
            # No new report: keep integrating measured power so the estimate
            # and its variance do not freeze during a telemetry gap.
            self._integrate_estimator_power(state, now)
            self._last_estimator_at = now
            self._record_soc_history(now)
            return self._soc_estimator

        if self._soc_estimator is None:
            self._soc_estimator = SocEstimator(
                initial_soc_percent=float(battery),
                capacity_kwh=self.SOC_CAPACITY_KWH,
                at=now,
            )
            self._last_reported_soc = float(battery)
            self._last_estimator_at = now
        else:
            previous_estimate = self._soc_estimator.soc_percent
            if (
                abs(float(battery) - previous_estimate)
                >= self.LARGE_SOC_JUMP_PERCENT
            ):
                # A jump this large is a real pack state change, not filter
                # noise (reconnect after a drive, or a BMS re-read).  Start a
                # fresh filter at the report instead of converging 2.5 pp at a
                # time and planning from a stale SoC for ten minutes.
                self._soc_estimator = SocEstimator(
                    initial_soc_percent=float(battery),
                    capacity_kwh=self.SOC_CAPACITY_KWH,
                    at=now,
                )
                self._last_reported_soc = float(battery)
                # Re-anchor only.  The policy surface is independent of the
                # starting SoC, so the controller reads the cell for the new
                # estimate without re-solving the DP.
                info(
                    "IOCTGO_AGILEOUT: SoC jump "
                    f"{previous_estimate:.1f}% -> {battery:.1f}%; "
                    "re-anchored the estimator"
                )
            else:
                self._integrate_estimator_power(state, now)
                if (
                    battery != self._last_reported_soc
                    or abs(
                        battery - self._soc_estimator.soc_percent
                    )
                    > self.REPEAT_REPORT_CONVERGE_PERCENT
                ):
                    # Repeated identical reports still carry information.
                    # Observe again while the filter is catching up; stop
                    # once it is close enough and use note_report instead.
                    self._soc_estimator.observe(float(battery), at=now)
                    self._last_reported_soc = float(battery)
                else:
                    self._soc_estimator.note_report(at=now)
            self._last_estimator_at = now

        self._record_soc_history(now)
        return self._soc_estimator

    def _record_soc_history(self, now) -> None:
        if self._soc_estimator is None:
            return
        slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        if slot == self._last_soc_history_slot:
            return
        state = self._soc_estimator.state
        try:
            self._history.record_soc_sample(
                now.date(),
                {
                    "ts": now.isoformat(),
                    "slot": slot,
                    "estimate": round(state.soc_percent, 3),
                    "variance": round(state.variance, 4),
                    "sigma": round(self._soc_estimator.sigma_percent, 3),
                    "reported": self._last_reported_soc,
                    "innovation": state.last_innovation,
                },
            )
            self._last_soc_history_slot = slot
        except Exception as exc:  # history must not break control
            warning(f"IOCTGO_AGILEOUT: Could not record SoC sample: {exc}")

    def _worst_planned_export_price(
        self,
        current_slot: int,
        planned_slots: Optional[Iterable[int]] = None,
    ) -> float:
        """Worst price among the remaining planned export slots.

        The load-following gate compares the current action with the marginal
        future use of the same stored energy.  That is the worst planned
        export, not the best one.  An empty plan returns 0p, which leaves the
        ledger cost to set the hurdle.
        """
        planned = {
            slot
            for slot in (
                self._planned_export_slots
                if planned_slots is None
                else planned_slots
            )
            if slot > current_slot
        }
        if not planned:
            return 0.0
        prices = []
        for rate_data in self._today_rates():
            start = rate_data.get("start")
            if start is None:
                continue
            slot = start.hour * 2 + (1 if start.minute == 30 else 0)
            if slot in planned:
                prices.append(float(rate_data.get("rate") or 0.0))
        return min(prices) if prices else 0.0

    def _planned_export_energy_prices(
        self, current_slot: int, voltage: float
    ) -> list[tuple[float, float]]:
        """Planned export slots as ``(price_p, energy_kwh)``.

        The heuristic's export plan does not store the per-slot current, so
        the reference export current is used.  This is deliberately a simple
        heuristic input, not a DP valuation.
        """
        planned = {
            slot
            for slot in self._planned_export_slots
            if slot > current_slot
        }
        if not planned:
            return []
        energy_kwh = (
            max(0.0, float(self.EXPORT_REFERENCE_CURRENT))
            * max(0.0, float(voltage))
            * 0.5
            / 1000.0
        )
        if energy_kwh <= 0.0:
            return []
        result = []
        for rate_data in self._today_rates():
            start = rate_data.get("start")
            if start is None:
                continue
            slot = start.hour * 2 + (1 if start.minute == 30 else 0)
            if slot in planned:
                result.append(
                    (
                        float(rate_data.get("rate") or 0.0),
                        energy_kwh,
                    )
                )
        return result

    def _with_follow_gates(
        self, planner_input, hybrid_floors: Optional[Iterable[float]] = None
    ):
        """Attach the heuristic's conservative/aggressive follow gates.

        The gate is the smallest house import at which a minimum-output
        discharge repays the stored energy.  Computing it here means the
        planner and the live heuristic share the same economic threshold,
        including the integer-current efficiency steps, stored-energy cost
        and profit margin.

        ``hybrid_floors`` adds aggressive floor-plus-follow arcs for the
        supplied discharge currents, each with its own floor-specific gate.
        """
        slots = list(planner_input.slots)
        voltage = self._live_voltage()
        self._follow_gate_voltage = voltage
        hybrid_floors = tuple(
            float(floor)
            for floor in (hybrid_floors or ())
            if floor is not None
        )
        buffer_floor = max(
            float(config.BUFFER_FLOOR_SOC),
            self.hard_floor_soc(),
        )
        aggressive_floor = buffer_floor
        conservative_floor = buffer_floor
        for index, slot in enumerate(slots):
            if slot.forced:
                continue
            alternative_rate_p = (
                self._worst_planned_export_price(slot.slot)
                if slot.start.date() == planner_input.day
                else 0.0
            )
            planned_exports = (
                self._planned_export_energy_prices(slot.slot, voltage)
                if slot.start.date() == planner_input.day
                else []
            )
            conservative_gate = self.discharge_activation_threshold_w(
                slot.export_p,
                import_rate_p=slot.import_p,
                aggressive=False,
                voltage=voltage,
                alternative_rate_p=alternative_rate_p,
                planned_exports=planned_exports,
            )
            aggressive_gate = self.discharge_activation_threshold_w(
                slot.export_p,
                import_rate_p=slot.import_p,
                aggressive=True,
                voltage=voltage,
                alternative_rate_p=alternative_rate_p,
                planned_exports=planned_exports,
            )
            if conservative_gate >= self.NEVER_DISCHARGE_ACTIVATION_W:
                conservative_gate = None
            if aggressive_gate >= self.NEVER_DISCHARGE_ACTIVATION_W:
                aggressive_gate = None
            hybrid_entries = []
            for floor_a in hybrid_floors:
                # No follow headroom at the discharge limit: the fixed arc
                # already covers it, so do not record a duplicate hybrid.
                if float(floor_a) >= float(
                    slot.max_discharge_current_a
                ) - 1e-9:
                    continue
                if self._hybrid_discharge_mode == "aggressive":
                    # Unconditional floor-plus-follow: the floor always
                    # discharges, so there is no economic activation gate.
                    floor_gate = 0.0
                else:
                    floor_gate = self.discharge_activation_threshold_w(
                        slot.export_p,
                        import_rate_p=slot.import_p,
                        aggressive=True,
                        voltage=voltage,
                        alternative_rate_p=alternative_rate_p,
                        floor_current_a=floor_a,
                        planned_exports=planned_exports,
                    )
                    if floor_gate >= self.NEVER_DISCHARGE_ACTIVATION_W:
                        continue
                hybrid_entries.append(
                    (float(floor_a), None, float(floor_gate))
                )
            slots[index] = replace(
                slot,
                follow_conservative_gate_w=(
                    None if conservative_gate is None else float(conservative_gate)
                ),
                follow_aggressive_gate_w=(
                    None if aggressive_gate is None else float(aggressive_gate)
                ),
                follow_conservative_floor_percent=conservative_floor,
                follow_aggressive_floor_percent=aggressive_floor,
                follow_hybrid_floors=tuple(hybrid_entries),
            )
        return replace(planner_input, slots=tuple(slots))

    def _with_direction_hedge(self, planner_input):
        """Add a small prior for a direction the measured history never saw.

        A persistence forecast with no surplus in the window is not evidence
        that surplus is impossible, and the converse is equally true.  For
        each slot with no sample in a physically possible direction, add one
        synthetic sample at the smallest meaningful event and weight it as
        half a pseudo-day (a Jeffreys prior).  The existing samples are scaled
        down so the weights still sum to one.

        The hedge is deliberately small: it gives the DP a priced option to
        choose a bidirectional follow arc, rather than forcing one.  A slot
        that has a real sample in both directions is left untouched.
        """
        voltage = float(
            getattr(
                self,
                "_follow_gate_voltage",
                config.WALLBOX_NOMINAL_VOLTAGE,
            )
        )
        min_surplus_kw = (
            float(self.MIN_DISCHARGE_CURRENT) * voltage / 1000.0
        )
        solar_possible = bool(
            config.SOLAR_AVAILABLE or config.SOLAR_MODEL_CONFIGURED
        )
        latitude = config.WEATHER_LATITUDE
        longitude = config.WEATHER_LONGITUDE
        slots = []
        for slot in planner_input.slots:
            if slot.forced or not slot.load_samples or slot.load_days <= 0:
                slots.append(slot)
                continue
            samples = tuple(slot.load_samples)
            gate = (
                slot.follow_aggressive_gate_w
                if slot.follow_aggressive_gate_w is not None
                else slot.follow_conservative_gate_w
            )
            missing = []
            sun_up = bool(
                latitude is not None
                and longitude is not None
                and solar_position(
                    slot.start, latitude, longitude
                )[0] > 0.0
            )
            if (
                solar_possible
                and sun_up
                and not any(
                    kw <= -min_surplus_kw + 1e-9 for kw, _ in samples
                )
            ):
                missing.append(-min_surplus_kw)
            if gate is not None:
                gate_kw = float(gate) / 1000.0
                if not any(kw >= gate_kw - 1e-9 for kw, _ in samples):
                    missing.append(gate_kw)
            if not missing:
                slots.append(slot)
                continue
            prior_mass = 0.5 / (float(slot.load_days) + 1.0)
            hedge_weight = prior_mass / len(missing)
            scale = 1.0 - prior_mass
            hedged = tuple(
                (kw, weight * scale) for kw, weight in samples
            ) + tuple((kw, hedge_weight) for kw in missing)
            slots.append(
                replace(
                    slot,
                    load_samples=hedged,
                    load_hedge=tuple(
                        (kw, hedge_weight) for kw in missing
                    ),
                )
            )
        return replace(planner_input, slots=tuple(slots))

    def _hybrid_candidate_floors(self, actions) -> list[float]:
        """Fixed discharge currents worth a floor-plus-follow hybrid arc.

        The baseline plan is the guide: a fixed current it actually chose is
        a sensible floor.  Add the neighbours and, when the baseline only
        chose high currents, a small fallback set so the hybrid has something
        to work with.
        """
        minimum = float(self.MIN_DISCHARGE_CURRENT)
        maximum = float(config.WALLBOX_MAX_DISCHARGE_CURRENT)
        floors = {
            float(round(action.current_a))
            for action in actions
            if action.kind == "discharge"
            and not action.follow
            and action.current_a >= minimum
        }
        expanded = set(floors)
        for floor in floors:
            for neighbour in (floor - 1.0, floor + 1.0):
                if minimum <= neighbour <= maximum:
                    expanded.add(neighbour)
        fallback = (5.0, 8.0, 11.0, 14.0)
        if not any(floor <= maximum - 2.0 for floor in expanded):
            expanded.update(
                floor
                for floor in fallback
                if minimum <= floor <= maximum
            )
        return sorted(
            floor for floor in expanded if minimum <= floor <= maximum
        )

    def _record_decision_history(self, snapshot, result=None) -> None:
        """Record the heuristic's mode once per slot, or when it changes.

        The mode is written after ``get_control_state`` returns, so the record
        carries the actual ``ControlState`` and message, not just the intent
        built before the return.  Every change within a slot is retained; the
        report can then show the sequence rather than guessing from the first
        line.
        """
        if not self._shadow_enabled:
            return
        updated_at = snapshot.updated_at
        if updated_at is None:
            return
        slot = updated_at.hour * 2 + (1 if updated_at.minute >= 30 else 0)
        control_state = None
        message = ""
        if result is not None:
            control_state = getattr(result[0], "name", str(result[0]))
            if len(result) > 3:
                message = str(result[3])
        key = (slot, control_state, snapshot.mode)
        if key == self._last_decision_history_key:
            return
        try:
            self._history.record_decision(
                updated_at.date(),
                {
                    "ts": updated_at.isoformat(),
                    "slot": slot,
                    "mode": snapshot.mode,
                    "control_state": control_state,
                    "message": message,
                    "reason": snapshot.reason,
                    "soc": snapshot.soc_percent,
                    "target_soc": snapshot.target_soc_percent,
                    "projected_soc_2330": snapshot.projected_soc_at_2330,
                    "current_rate_p": snapshot.current_rate_p,
                    "target_rate_p": snapshot.target_rate_p,
                    "target_slot": snapshot.target_slot,
                    "charge_min_a": snapshot.charge_min_a,
                    "charge_max_a": snapshot.charge_max_a,
                    "discharge_min_a": snapshot.discharge_min_a,
                    "discharge_max_a": snapshot.discharge_max_a,
                    "shortfall": snapshot.shortfall,
                    "tier": snapshot.decision_tier,
                },
            )
            self._last_decision_history_key = key
        except Exception as exc:  # history must not break control
            warning(
                f"IOCTGO_AGILEOUT: Could not record decision history: {exc}"
            )

    def _record_live_action(self, state, day_minute: int) -> None:
        """Record the selected DP action when it changes for the actuator.

        ``runs.jsonl`` stores the planned path; within a slot the controller
        can follow a different policy cell as the SoC estimate moves.  This
        compact live history captures what was actually selected for the
        actuator, once per slot or action change rather than every tick.
        """
        if not self._shadow_enabled:
            return
        action = self._last_dp_action
        if not isinstance(action, Mapping):
            return
        current_slot = int(day_minute) // 30
        if action.get("slot") != current_slot:
            return
        now = self.get_current_datetime()

        def rounded(value):
            try:
                return round(float(value), 3)
            except (TypeError, ValueError):
                return None

        soc = None
        if self._soc_estimator is not None:
            try:
                soc = round(float(self._soc_estimator.soc_percent), 3)
            except (TypeError, ValueError):
                soc = None
        if soc is None:
            try:
                battery = float(getattr(state, "battery_level", -1))
            except (TypeError, ValueError):
                battery = -1.0
            if battery >= 0:
                soc = round(battery, 3)

        target = ev_readiness_store.active()
        target_soc = None
        readiness_phase = None
        if target is not None:
            try:
                target_soc = float(target.target_soc_percent)
                if now >= target.ready_by:
                    readiness_phase = "post_deadline"
                else:
                    guard_start = target.ready_by - timedelta(
                        minutes=SLOT_MINUTES
                        * max(1, int(config.READINESS_GUARD_SLOTS))
                    )
                    readiness_phase = (
                        "guard" if now >= guard_start else "approach"
                    )
            except (AttributeError, TypeError, ValueError):
                target_soc = None
                readiness_phase = None

        key = (
            now.date().isoformat(),
            current_slot,
            str(action.get("kind") or ""),
            rounded(action.get("current_a")),
            rounded(action.get("current_min_a")),
            rounded(action.get("current_max_a")),
            bool(action.get("follow")),
            rounded(action.get("floor_current_a")),
            rounded(action.get("gate_w")),
            rounded(action.get("stop_soc_percent")),
            readiness_phase,
        )
        if key == getattr(self, "_last_live_action_key", None):
            return
        entry = {
            "ts": now.isoformat(),
            "day": now.date().isoformat(),
            "slot": current_slot,
            "kind": action.get("kind"),
            "current_a": rounded(action.get("current_a")),
            "current_min_a": rounded(action.get("current_min_a")),
            "current_max_a": rounded(action.get("current_max_a")),
            "follow": bool(action.get("follow")),
            "floor_current_a": rounded(action.get("floor_current_a")),
            "gate_w": rounded(action.get("gate_w")),
            "stop_soc_percent": rounded(action.get("stop_soc_percent")),
            "soc": soc,
            "target_soc": target_soc,
            "readiness_phase": readiness_phase,
            "reason": None,
        }
        try:
            self._history.record_live_action(now.date(), entry)
            self._last_live_action_key = key
        except Exception as exc:  # history must not break control
            warning(
                f"IOCTGO_AGILEOUT: Could not record live action: {exc}"
            )

    @staticmethod
    def _component_model_source_signature():
        """Path and modification time of the active component model file."""
        paths = (
            Path(config.LIVE_COMPONENT_MODEL_FILE),
            Path(config.NET_GRID_MODEL_FILE),
        )
        path = next(
            (candidate for candidate in paths if candidate.is_file()),
            None,
        )
        if path is None:
            return None
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return None
        return (
            str(path),
            mtime_ns,
            bool(config.LIVE_MODEL_HISTOGRAM_ENABLED),
            config.WEATHER_SOLAR_SHADING_MODEL,
        )

    def _live_component_model(self):
        """Load the live component model, falling back to the holdout model."""
        paths = (
            Path(config.LIVE_COMPONENT_MODEL_FILE),
            Path(config.NET_GRID_MODEL_FILE),
        )
        path = next(
            (candidate for candidate in paths if candidate.is_file()),
            None,
        )
        if path is None:
            return None
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return None
        histogram_enabled = bool(config.LIVE_MODEL_HISTOGRAM_ENABLED)
        solar_shading_model = config.WEATHER_SOLAR_SHADING_MODEL
        if (
            self._component_model is not None
            and self._component_model_path == path
            and self._component_model_mtime == mtime_ns
            and self._component_model_histogram_enabled
            == histogram_enabled
            and self._component_model_solar_shading_model
            == solar_shading_model
        ):
            return self._component_model
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            self._component_model = ComponentLoadModel.from_dict(
                payload,
                enable_histogram=histogram_enabled,
                solar_shading_model=solar_shading_model,
            )
            self._component_model_path = path
            self._component_model_mtime = mtime_ns
            self._component_model_histogram_enabled = histogram_enabled
            self._component_model_solar_shading_model = (
                solar_shading_model
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            warning(
                "IOCTGO_AGILEOUT: Could not load the component model: "
                f"{exc}"
            )
            self._component_model = None
            self._component_model_path = None
            self._component_model_mtime = None
            self._component_model_histogram_enabled = None
            self._component_model_solar_shading_model = None
        return self._component_model

    @staticmethod
    def _weather_snapshot_signature(snapshot):
        """The forecast values that affect component load, ignoring fetch metadata."""
        if snapshot is None:
            return None
        hours = tuple(
            (
                getattr(hour, "time", None),
                getattr(hour, "temperature_c", None),
                getattr(hour, "tilted_irradiance_wm2", None),
                getattr(
                    hour, "direct_normal_irradiance_wm2", None
                ),
                getattr(hour, "shortwave_radiation_wm2", None),
                getattr(hour, "diffuse_radiation_wm2", None),
            )
            for hour in (getattr(snapshot, "hours", ()) or ())
        )
        return hours

    def _component_forecast_signature(self):
        """Identity of the inputs to Learn forecast.

        Weather is compared by its forecast values rather than by fetch time:
        a refresh that returns the same forecast must not re-solve the plan.
        """
        model_source = self._component_model_source_signature()
        try:
            snapshot = weather_refresher.client.latest(max_age_hours=6.0)
        except Exception:
            snapshot = None
        return (
            model_source,
            self._weather_snapshot_signature(snapshot),
        )

    def _component_planner_input(self, planner_input):
        """Return a planner input using the live component load forecast."""
        if not self._shadow_enabled or not self._uses_component_forecast:
            return None
        model = self._live_component_model()
        if model is None:
            debug("IOCTGO_AGILEOUT: Component preview has no model")
            return None
        try:
            snapshot = weather_refresher.client.latest(max_age_hours=6.0)
            if snapshot is None:
                debug(
                    "IOCTGO_AGILEOUT: Component preview has no recent "
                    "weather snapshot"
                )
                return None
            weather = weather_from_snapshot(snapshot)
            slots = apply_component_load_to_slots(
                planner_input.slots, model, weather
            )
        except MissingForecastWeather as exc:
            debug(f"IOCTGO_AGILEOUT: Component preview unavailable: {exc}")
            return None
        except Exception as exc:
            warning(f"IOCTGO_AGILEOUT: Component preview failed: {exc}")
            return None
        return self._with_direction_hedge(
            replace(planner_input, slots=slots)
        )

    def _component_preview_label(self, now: datetime) -> Optional[str]:
        """The component-load action for the current slot, if one exists."""
        run = self._last_component_shadow_run
        if run is None or run.get("day") != now.date().isoformat():
            return None
        slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        action = next(
            (
                item
                for item in run.get("actions") or []
                if item.get("slot") == slot
            ),
            None,
        )
        if action is None:
            return None
        slot_input = next(
            (
                item
                for item in run.get("inputs") or []
                if item.get("slot") == slot
            ),
            None,
        )
        return action_label(action, slot_input)

    def _refresh_vehicle_model(self, *, force: bool = False) -> None:
        """Reload the fitted active vehicle model when its file changes."""
        try:
            from evse_controller.vehicle_model_fit import VehicleModelStore

            store = VehicleModelStore()
            path = store.path(self.VEHICLE_ID)
            try:
                mtime = path.stat().st_mtime_ns
            except OSError:
                mtime = None
            if (
                not force
                and getattr(self, "_vehicle_model_path", None) == path
                and getattr(self, "_vehicle_model_mtime", None) == mtime
            ):
                return
            self._vehicle_model_path = path
            self._vehicle_model_mtime = mtime
            state = store.load(self.VEHICLE_ID) if mtime is not None else None
            active = (
                state.get("active")
                if isinstance(state, dict)
                and isinstance(state.get("active"), dict)
                else None
            )
            self.VEHICLE_MODEL = dict(active) if active is not None else None
        except Exception as exc:
            debug(
                "IOCTGO_AGILEOUT: Fitted vehicle model unavailable: "
                f"{exc}"
            )
            self._vehicle_model_path = None
            self._vehicle_model_mtime = None
            self.VEHICLE_MODEL = None

    def _vehicle_model_signature(self):
        model = getattr(self, "VEHICLE_MODEL", None)
        if not isinstance(model, dict):
            return None
        try:
            return json.dumps(
                model, sort_keys=True, separators=(",", ":")
            )
        except (TypeError, ValueError):
            return repr(model)

    def _normal_discharge_floor(self) -> float:
        return max(
            self.hard_floor_soc(),
            float(config.BUFFER_FLOOR_SOC),
        )

    def _record_agile_price_history(
        self,
        series: str,
        product_code: str,
        rates,
    ) -> None:
        try:
            record_price_rates(
                config.AGILE_PRICE_HISTORY_DIR,
                series=series,
                region=self.region,
                product_code=product_code,
                rates=rates,
            )
        except Exception as exc:
            debug(
                "IOCTGO_AGILEOUT: Could not persist Agile price history: "
                f"{exc}"
            )

    def _make_tail_planner(self) -> DpPlanner:
        return self._make_shadow_planner(
            soc_step_percent=float(DEFAULT_TAIL_SOC_STEP_PERCENT),
            terminal_energy_value_p_per_kwh=0.0,
            apply_tail_curve=False,
            # Keep every integer discharge current in the representative
            # tail.  Full-current-only arcs quantise the tail value curve in
            # ~4% SoC steps and create a sawtooth in V(SOC).
            fixed_discharge_max_only=False,
        )

    def _tail_value_model_metadata(self) -> Optional[dict]:
        model = getattr(self, "_active_tail_model", None)
        if not isinstance(model, dict):
            return None
        keys = (
            "model_id",
            "generated_at",
            "predictor",
            "region",
            "anchor_date",
            "tail_dates",
            "tail_days",
            "tail_soc_step_percent",
            "output_soc_step_percent",
            "planner_settings",
        )
        return {key: model.get(key) for key in keys}

    def _maybe_start_agile_history_backfill(self) -> bool:
        """Start a bounded background backfill when local history is short."""
        if not getattr(config, "AGILE_HISTORY_AUTO_BACKFILL", True):
            return False
        products = {}
        if self.dynamic_import:
            products["import"] = config.OCTOPUS_AGILE_IMPORT_PRODUCT
        if self.dynamic_export:
            products["export"] = self.tariff_code
        if not products:
            return False
        now_epoch = time_module.time()
        with self._agile_backfill_lock:
            if (
                self._agile_backfill_thread is not None
                and self._agile_backfill_thread.is_alive()
            ):
                return False
            if (
                self._agile_backfill_last_attempt is not None
                and now_epoch - self._agile_backfill_last_attempt < 1800.0
            ):
                return False
            self._agile_backfill_last_attempt = now_epoch
            region = self.region
            history_dir = config.AGILE_PRICE_HISTORY_DIR

            def worker():
                try:
                    results = backfill_price_history(
                        history_dir,
                        region=region,
                        series_products=dict(products),
                        today=self.get_current_datetime().date(),
                    )
                    info(
                        "IOCTGO_AGILEOUT: Backfilled Agile price history "
                        f"for region {region}: "
                        + ", ".join(
                            f"{series}={result.get('days_updated', 0)}d"
                            for series, result in results.items()
                        )
                    )
                    self._shadow_force_replan = True
                except Exception as exc:
                    warning(
                        "IOCTGO_AGILEOUT: Agile price history backfill "
                        f"failed: {exc}"
                    )
                finally:
                    with self._agile_backfill_lock:
                        self._agile_backfill_thread = None

            thread = threading.Thread(target=worker, daemon=True)
            self._agile_backfill_thread = thread
            thread.start()
            return True

    def _history_ready_for_tail(self, series: str, anchor_date) -> bool:
        days = load_price_series(
            config.AGILE_PRICE_HISTORY_DIR,
            series=series,
            region=self.region,
            start_day=anchor_date - timedelta(days=6),
            end_day=anchor_date,
        )
        return anchor_date in days and len(days) >= 7

    def _refresh_tail_value_model(self, planner_input) -> None:
        """Load or compute the representative-tail continuation curve."""
        self._active_tail_model = None
        if not planner_input.slots:
            return
        try:
            anchor_date = planner_input.slots[-1].start.date()
            tail_dates = [
                anchor_date + timedelta(days=offset)
                for offset in range(1, DEFAULT_TAIL_DAYS + 1)
            ]
            history_short = False
            if self.dynamic_import:
                if not self._history_ready_for_tail(
                    "import", anchor_date
                ):
                    history_short = True
                predicted_import = predict_tail_profiles(
                    config.AGILE_PRICE_HISTORY_DIR,
                    series="import",
                    region=self.region,
                    known_day=anchor_date,
                    future_days=tail_dates,
                )
                if predicted_import is None:
                    self._maybe_start_agile_history_backfill()
                    return
                import_rows = [
                    predicted_import[day] for day in tail_dates
                ]
            else:
                import_rows = []
                for _day in tail_dates:
                    row = []
                    for slot in range(48):
                        price = self.import_price_p(anchor_date, slot)
                        if price is None:
                            return
                        row.append(float(price))
                    import_rows.append(row)
            if self.dynamic_export:
                if not self._history_ready_for_tail(
                    "export", anchor_date
                ):
                    history_short = True
                predicted_export = predict_tail_profiles(
                    config.AGILE_PRICE_HISTORY_DIR,
                    series="export",
                    region=self.region,
                    known_day=anchor_date,
                    future_days=tail_dates,
                )
                if predicted_export is None:
                    self._maybe_start_agile_history_backfill()
                    return
                export_rows = [
                    predicted_export[day] for day in tail_dates
                ]
            else:
                export_rows = []
                for _day in tail_dates:
                    row = []
                    for slot in range(48):
                        price = self.export_price_p(anchor_date, slot)
                        if price is None:
                            return
                        row.append(float(price))
                    export_rows.append(row)

            if history_short:
                self._maybe_start_agile_history_backfill()
            load_stats = self._load_profile.for_date(anchor_date)
            load_rows = []
            profile_slots = 0
            for slot in range(48):
                item = (
                    load_stats[slot]
                    if load_stats is not None and slot < len(load_stats)
                    else None
                )
                if item is not None and item.median_w is not None:
                    profile_slots += 1
                    load_kw = float(item.median_w) / 1000.0
                    if item.samples:
                        samples = tuple(
                            (float(watts) / 1000.0, float(weight))
                            for watts, weight in item.samples
                        )
                    else:
                        samples = ((load_kw, 1.0),)
                else:
                    load_kw = float(self.SHADOW_LOAD_FALLBACK_KW)
                    samples = ((load_kw, 1.0),)
                load_rows.append((load_kw, samples))

            vehicle_model = getattr(self, "VEHICLE_MODEL", None)
            vehicle_digest = hashlib.sha1(
                (
                    json.dumps(
                        vehicle_model, sort_keys=True, default=str
                    )
                    if vehicle_model is not None
                    else str(self.VEHICLE_ID)
                ).encode("utf-8")
            ).hexdigest()[:16]
            output_step = self._soc_step_percent()
            metadata = {
                "region": self.region,
                "anchor_date": anchor_date.isoformat(),
                "tail_days": len(tail_dates),
                "predictor": "blend_prev_median7_0.50",
                "vehicle_id": self.VEHICLE_ID,
                "vehicle_model_digest": vehicle_digest,
                "load_source": (
                    "profile" if profile_slots else "fallback"
                ),
                "soc_capacity_kwh": float(self.SOC_CAPACITY_KWH),
                "soc_step_percent": float(output_step),
                "min_current_a": float(self.MIN_DISCHARGE_CURRENT),
                "charge_cap_percent": float(
                    self.buffer_charge_cap_percent()
                ),
                "protection_floor_percent": float(self.hard_floor_soc()),
                "discharge_floor_percent": float(
                    self._normal_discharge_floor()
                ),
                "max_charge_current_a": float(
                    config.WALLBOX_MAX_CHARGE_CURRENT
                ),
                "max_discharge_current_a": float(
                    config.WALLBOX_MAX_DISCHARGE_CURRENT
                ),
                "voltage_v": float(config.WALLBOX_NOMINAL_VOLTAGE),
                "hybrid_discharge": self._hybrid_discharge_mode,
                "general_arcs": self._general_arcs_enabled(),
                "soft_soc_enabled": bool(config.SOFT_SOC_ENABLED),
                "soft_soc_floor_percent": float(
                    config.SOFT_SOC_FLOOR_PERCENT
                ),
                "soft_soc_ceiling_percent": float(
                    config.SOFT_SOC_CEILING_PERCENT
                ),
                "soft_soc_low_penalty_p_per_percent": float(
                    config.SOFT_SOC_LOW_PENALTY_P_PER_PERCENT_PER_SLOT
                ),
                "soft_soc_high_penalty_p_per_percent": float(
                    config.SOFT_SOC_HIGH_PENALTY_P_PER_PERCENT_PER_SLOT
                ),
                "soft_soc_max_penalty_p_per_slot": float(
                    config.SOFT_SOC_MAX_PENALTY_P_PER_SLOT
                ),
            }
            fingerprint_payload = {
                "import_rows": import_rows,
                "export_rows": export_rows,
                "load_rows": load_rows,
                "metadata": metadata,
                "tail_soc_step_percent": float(
                    DEFAULT_TAIL_SOC_STEP_PERCENT
                ),
                "output_soc_step_percent": float(output_step),
                "tail_model_version": 2,
            }
            model_id = hashlib.sha1(
                json.dumps(
                    fingerprint_payload,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            ).hexdigest()[:16]
            if (
                isinstance(self._tail_value_model, dict)
                and self._tail_value_model.get("model_id") == model_id
            ):
                self._active_tail_model = self._tail_value_model
                return
            loaded = load_tail_value_model(
                config.AGILE_TAIL_VALUE_DIR, model_id
            )
            if loaded is not None:
                self._tail_value_model = loaded
                self._active_tail_model = loaded
                return
            if self._tail_value_failed_id == model_id:
                return
            started = time_module.perf_counter()
            model = build_tail_value_model(
                region=self.region,
                anchor_date=anchor_date,
                tail_dates=tail_dates,
                import_rows=import_rows,
                export_rows=export_rows,
                load_rows=load_rows,
                planner=self._make_tail_planner(),
                output_soc_step_percent=float(output_step),
                max_charge_current_a=float(
                    config.WALLBOX_MAX_CHARGE_CURRENT
                ),
                max_discharge_current_a=float(
                    config.WALLBOX_MAX_DISCHARGE_CURRENT
                ),
                metadata=metadata,
                model_id=model_id,
            )
            if model is None:
                self._tail_value_failed_id = model_id
                return
            save_tail_value_model(config.AGILE_TAIL_VALUE_DIR, model)
            self._tail_value_model = model
            self._active_tail_model = model
            debug(
                "IOCTGO_AGILEOUT: Computed tail value curve "
                f"{model_id} in {time_module.perf_counter() - started:.2f}s"
            )
        except Exception as exc:
            debug(
                "IOCTGO_AGILEOUT: Tail value curve unavailable: "
                f"{exc}"
            )
            self._active_tail_model = None

    def _make_shadow_planner(
        self,
        *,
        target_soc_percent: Optional[float] = None,
        discharge_floor_percent: Optional[float] = None,
        max_charge_below_percent: Optional[float] = None,
        charge_cap_percent: Optional[float] = None,
        fixed_discharge_max_only: Optional[bool] = None,
        house_follow_thresholds: Optional[bool] = None,
        general_arcs: Optional[bool] = None,
        soc_step_percent: Optional[float] = None,
        terminal_energy_value_p_per_kwh: Optional[float] = None,
        apply_tail_curve: bool = True,
    ) -> DpPlanner:
        floor = self._normal_discharge_floor()
        if discharge_floor_percent is not None:
            floor = max(floor, float(discharge_floor_percent))
        if charge_cap_percent is None:
            if (
                target_soc_percent is not None
                or ev_readiness_store.active() is not None
            ):
                # A target may need the absolute cap.
                charge_cap_percent = self.charge_cap_percent()
            else:
                # Routine DP charging stays inside the buffer envelope.
                charge_cap_percent = self.buffer_charge_cap_percent()
        soft_floor = None
        soft_ceiling = None
        low_penalty = 0.0
        high_penalty = 0.0
        max_penalty = 0.0
        if config.SOFT_SOC_ENABLED:
            soft_floor = max(
                float(config.BUFFER_FLOOR_SOC),
                min(
                    float(config.SOFT_SOC_FLOOR_PERCENT),
                    float(config.BUFFER_CEILING_SOC),
                ),
            )
            soft_ceiling = min(
                float(config.BUFFER_CEILING_SOC),
                max(
                    float(config.SOFT_SOC_CEILING_PERCENT),
                    soft_floor + 1.0,
                ),
            )
            low_penalty = (
                config.SOFT_SOC_LOW_PENALTY_P_PER_PERCENT_PER_SLOT
            )
            high_penalty = (
                config.SOFT_SOC_HIGH_PENALTY_P_PER_PERCENT_PER_SLOT
            )
            if (
                target_soc_percent is not None
                or ev_readiness_store.active() is not None
            ):
                # A target may require charging above the comfort band.  Do
                # not charge a comfort penalty for doing what it asks.
                high_penalty = 0.0
            max_penalty = config.SOFT_SOC_MAX_PENALTY_P_PER_SLOT
        step = (
            float(soc_step_percent)
            if soc_step_percent is not None
            else self._soc_step_percent()
        )
        tail_curve = None
        if (
            apply_tail_curve
            and target_soc_percent is None
            and max_charge_below_percent is None
        ):
            active_tail = getattr(self, "_active_tail_model", None)
            if isinstance(active_tail, dict):
                candidate = active_tail.get("terminal_credit_p")
                expected = int(round(100.0 / step)) + 1
                try:
                    candidate_step = float(
                        active_tail.get("output_soc_step_percent")
                    )
                except (TypeError, ValueError):
                    candidate_step = -1.0
                if (
                    isinstance(candidate, list)
                    and len(candidate) == expected
                    and abs(candidate_step - step) <= 1e-9
                ):
                    tail_curve = candidate
        scalar_value = (
            self.dp_terminal_energy_value_p_per_kwh()
            if terminal_energy_value_p_per_kwh is None
            else float(terminal_energy_value_p_per_kwh)
        )
        return DpPlanner(
            efficiency_model=self.EFFICIENCY_MODEL,
            vehicle_model=getattr(self, "VEHICLE_MODEL", None),
            capacity_kwh=self.SOC_CAPACITY_KWH,
            soc_step_percent=step,
            min_current_a=float(self.MIN_DISCHARGE_CURRENT),
            charge_cap_percent=float(charge_cap_percent),
            protection_floor_percent=self.hard_floor_soc(),
            discharge_floor_percent=floor,
            target_soc_percent=target_soc_percent,
            max_charge_below_percent=max_charge_below_percent,
            degradation_p_per_kwh=0.0,
            terminal_energy_value_p_per_kwh=scalar_value,
            terminal_credit_curve=tail_curve,
            voltage_v=float(config.WALLBOX_NOMINAL_VOLTAGE),
            hybrid_unconditional=(
                self._hybrid_discharge_mode == "aggressive"
            ),
            fixed_discharge_max_only=(
                self._hybrid_discharge_mode == "aggressive"
                if fixed_discharge_max_only is None
                else bool(fixed_discharge_max_only)
            ),
            house_follow_thresholds=(
                True
                if house_follow_thresholds is None
                else bool(house_follow_thresholds)
            ),
            general_arcs=(
                self._general_arcs_enabled()
                if general_arcs is None
                else bool(general_arcs)
            ),
            soft_soc_floor_percent=soft_floor,
            soft_soc_ceiling_percent=soft_ceiling,
            soft_soc_low_penalty_p_per_percent=low_penalty,
            soft_soc_high_penalty_p_per_percent=high_penalty,
            soft_soc_max_penalty_p_per_slot=max_penalty,
        )

    @staticmethod
    def _readiness_checkpoint_target(
        target_soc: float,
        horizon_end: datetime,
        deadline: datetime,
        max_gain_percent: float,
    ) -> float:
        """SoC needed at *horizon_end* to keep *target_soc* reachable.

        The unknown slots between the horizon end and the deadline are assumed
        to charge at the maximum rate, so this is the lowest SoC from which
        the target cannot be missed.  It is a safety floor, not a price
        forecast.
        """
        missing_slots = max(
            0,
            int(
                (deadline - horizon_end).total_seconds()
                // (SLOT_MINUTES * 60)
            ),
        )
        return max(
            0.0,
            float(target_soc) - float(max_gain_percent) * missing_slots,
        )

    @staticmethod
    def _policy_cells_from_policy(policy):
        cells = {}
        for index, slot in enumerate(policy.slots):
            # Slot numbers wrap at midnight, so a target/horizon that
            # crosses into tomorrow can contain the same 0-47 slot number
            # twice.  Key by day and slot so tomorrow's guard/post cells do
            # not overwrite today's live cell.
            slot_number = slot.slot if slot.slot >= 0 else index
            cells[(slot.start.date(), int(slot_number))] = (
                policy.cells[index]
            )
        return cells or None

    @staticmethod
    def _plan_result_from_policy(planner, policy) -> PlanResult:
        """Adapt a DP policy solve to the plan result the controller uses.

        ``DpPlanner.policy`` already walks the optimal path from the initial
        SoC as well as building the cell surface, so a separate forward
        ``plan`` solve would repeat the same dynamic program.
        """
        relaxed = bool(policy.relaxed)
        target = planner.target_soc_percent
        if relaxed and target is not None:
            message = (
                f"Target {target:.1f}% unreachable; charged at maximum "
                "to maximise the chance of reaching it"
            )
        elif relaxed:
            message = "Target unreachable; kept the highest reachable SoC"
        else:
            message = "Optimal plan"
        return PlanResult(
            actions=policy.actions,
            final_soc=policy.final_soc,
            total_cost_p=policy.total_cost_p,
            success=not relaxed,
            relaxed=relaxed,
            message=message,
            comfort_cost_p=policy.comfort_cost_p,
        )

    def _plan_and_cells(self, planner, slots, initial_soc: float):
        """Solve the DP once for both the planned path and policy cells."""
        if not slots:
            policy = planner.policy((), initial_soc)
            return (
                self._plan_result_from_policy(planner, policy),
                None,
            )
        policy_started = time_module.perf_counter()
        try:
            policy = planner.policy(slots, initial_soc)
        except Exception:
            # Preserve the previous fallback: a policy-surface failure must
            # not stop the controller obtaining a plan.
            result = planner.plan(slots, initial_soc)
            return result, None
        finally:
            self._plan_policy_seconds += (
                time_module.perf_counter() - policy_started
            )
        return (
            self._plan_result_from_policy(planner, policy),
            self._policy_cells_from_policy(policy),
        )

    def _policy_cells_by_slot(
        self,
        planner,
        slots,
        initial_soc: float,
    ):
        """Return the DP policy surface keyed by absolute slot."""
        if not slots:
            return None
        policy_started = time_module.perf_counter()
        try:
            policy = planner.policy(slots, initial_soc)
        except Exception:
            return None
        finally:
            self._plan_policy_seconds += (
                time_module.perf_counter() - policy_started
            )
        return self._policy_cells_from_policy(policy)

    def _readiness_plan(self, planner_input, target):
        """Plan to a ready-by target, then keep it as a floor.

        Returns ``(planner_input, result, info)``.  When the target is beyond
        the known horizon, a checkpoint plan keeps it reachable from the last
        known slot; ``result`` is ``None`` only when no action is needed.
        """
        target_soc = min(
            float(target.target_soc_percent),
            float(self.charge_cap_percent()),
        )
        deadline = floor_to_slot(target.ready_by)
        slots = tuple(planner_input.slots)
        info = {
            "target_soc": target_soc,
            "ready_by": target.ready_by.isoformat(),
            "status": target.status,
        }
        self._last_plan_policy_cells = None
        if not slots:
            return planner_input, None, info
        horizon_end = slots[-1].start + timedelta(minutes=SLOT_MINUTES)
        if deadline > horizon_end:
            # The target is beyond the known price horizon.  Keep it
            # reachable by assuming the maximum charge rate in every unknown
            # slot between the horizon end and the deadline.  This is the
            # 16:00 checkpoint for Agile import: before tomorrow's prices are
            # published, charge enough today that the target cannot be missed
            # later even if every remaining slot is used at full power.
            max_gain = self._full_charge_slot_soc_gain_percent()
            checkpoint_target = self._readiness_checkpoint_target(
                target_soc, horizon_end, deadline, max_gain
            )
            info["checkpoint"] = horizon_end.isoformat()
            info["checkpoint_target"] = checkpoint_target
            if checkpoint_target <= planner_input.initial_soc + 1e-9:
                info["checkpoint_met"] = True
                return planner_input, None, info
            planner = self._make_shadow_planner(
                target_soc_percent=checkpoint_target
            )
            result, cells = self._plan_and_cells(
                planner, slots, planner_input.initial_soc
            )
            self._last_plan_policy_cells = cells
            info["relaxed"] = bool(
                result.relaxed
                or planner_input.initial_soc < checkpoint_target
            )
            return (
                replace(planner_input, target_soc=None),
                result,
                info,
            )
        guard_slots = max(1, int(config.READINESS_GUARD_SLOTS))
        guard_start = deadline - timedelta(
            minutes=SLOT_MINUTES * guard_slots
        )
        floor = min(
            float(self.charge_cap_percent()),
            target_soc + 0.5,
        )
        info["guard_slots"] = guard_slots
        info["guard_start"] = guard_start.isoformat()
        info["floor"] = floor

        phase_one = tuple(
            slot for slot in slots if slot.start < guard_start
        )
        phase_guard = tuple(
            slot
            for slot in slots
            if guard_start <= slot.start < deadline
        )
        phase_two = tuple(
            slot for slot in slots if slot.start >= deadline
        )

        if not phase_one and not phase_guard:
            # The target time has arrived.  The target is now a floor and a
            # surety threshold: charge at maximum below it, then resume the
            # ordinary DP above it.
            planner = self._make_shadow_planner(
                discharge_floor_percent=floor,
                max_charge_below_percent=target_soc,
            )
            result, cells = self._plan_and_cells(
                planner, phase_two, planner_input.initial_soc
            )
            self._last_plan_policy_cells = cells
            info["post_deadline"] = True
            info["relaxed"] = bool(
                result.relaxed
                or planner_input.initial_soc < target_soc
            )
            return (
                replace(
                    planner_input,
                    slots=phase_two,
                    target_soc=None,
                ),
                result,
                info,
            )

        results = []
        policy_cells = {}
        current_soc = float(planner_input.initial_soc)

        if phase_one:
            # Approach phase.  The target is not a floor yet: the plan may
            # discharge below it if that is worthwhile, provided it can still
            # reach the target by the start of the guard window.
            planner_one = self._make_shadow_planner(
                target_soc_percent=target_soc
            )
            result_one, cells = self._plan_and_cells(
                planner_one, phase_one, current_soc
            )
            results.append(result_one)
            if cells:
                policy_cells.update(cells)
            current_soc = result_one.final_soc

        if phase_guard:
            # Guard phase.  Keep the readiness target as the terminal target,
            # but raise the discharge floor by 0.5 pp so the plan does not
            # land exactly on the target and then need a corrective charge.
            planner_guard = self._make_shadow_planner(
                target_soc_percent=target_soc,
                discharge_floor_percent=floor,
            )
            result_guard, cells = self._plan_and_cells(
                planner_guard, phase_guard, current_soc
            )
            results.append(result_guard)
            if cells:
                policy_cells.update(cells)
            current_soc = result_guard.final_soc

        if phase_two:
            planner_two = self._make_shadow_planner(
                discharge_floor_percent=floor,
                max_charge_below_percent=target_soc,
            )
            result_two, cells = self._plan_and_cells(
                planner_two, phase_two, current_soc
            )
            results.append(result_two)
            if cells:
                policy_cells.update(cells)

        self._last_plan_policy_cells = policy_cells or None

        relaxed = any(result.relaxed for result in results)
        success = all(result.success for result in results)
        message = "Optimal plan"
        if relaxed:
            message = (
                f"Target {target_soc:.1f}% by "
                f"{target.ready_by:%a %H:%M} was not reachable; "
                "charged at maximum to maximise the chance of "
                "reaching it"
            )
        combined = PlanResult(
            actions=tuple(
                action
                for result in results
                for action in result.actions
            ),
            final_soc=results[-1].final_soc,
            total_cost_p=sum(
                result.total_cost_p for result in results
            ),
            success=success,
            relaxed=relaxed,
            message=message,
            comfort_cost_p=sum(
                result.comfort_cost_p for result in results
            ),
        )
        info["relaxed"] = relaxed
        return (
            replace(
                planner_input,
                slots=phase_one + phase_guard + phase_two,
                target_soc=None,
            ),
            combined,
            info,
        )

    def _plan_input(
        self,
        planner_input,
        target,
        *,
        charge_cap_percent=None,
        collect_policy=True,
    ):
        """Plan an input, applying an active readiness target when present."""
        self._last_plan_policy_cells = None
        if target is not None:
            planned_input, result, info = self._readiness_plan(
                planner_input, target
            )
            if result is not None:
                return planned_input, result, info
        planner = self._make_shadow_planner(
            charge_cap_percent=charge_cap_percent
        )
        if collect_policy:
            result, cells = self._plan_and_cells(
                planner, planner_input.slots, planner_input.initial_soc
            )
        else:
            result = planner.plan(
                planner_input.slots, planner_input.initial_soc
            )
            cells = None
        self._last_plan_policy_cells = cells
        return planner_input, result, {}

    def _readiness_target_soc(self, target) -> float:
        return min(
            float(target.target_soc_percent),
            float(self.charge_cap_percent()),
        )

    def _readiness_soc_stale(self, now) -> bool:
        """Whether the latest BMS SoC report is too old for discharge."""
        estimator = self._soc_estimator
        if estimator is None:
            return False
        stamp = (
            estimator.state.last_report_at
            or estimator.state.last_observation
        )
        if stamp is None:
            return False
        return (
            now - stamp
        ).total_seconds() > self.READINESS_STALE_SOC_SECONDS

    def _readiness_soc(self, state) -> Optional[float]:
        """The SoC the readiness guards should use.

        Prefer the continuous estimate, matching the planner.  Fall back to
        the raw BMS value when the estimator has not been initialised.
        """
        if self._soc_estimator is not None:
            return float(self._soc_estimator.soc_percent)
        battery = getattr(state, "battery_level", -1)
        if battery is None or float(battery) < 0:
            return None
        return float(battery)

    def _readiness_charge_override(self, state, now):
        """Force charge when the readiness target is due or at risk."""
        target = ev_readiness_store.active()
        if target is None:
            return None
        battery = self._readiness_soc(state)
        if battery is None:
            return None
        if (
            self._soc_estimator is not None
            and self._readiness_soc_stale(now)
        ):
            # During a telemetry gap, use the conservative lower bound so a
            # missed report cannot leave us short at the target time.
            battery = self._soc_estimator.lower_bound()
        target_soc = self._readiness_target_soc(target)
        if now >= target.ready_by:
            if battery < target_soc:
                return (
                    ControlState.CHARGE,
                    self.MAX_CHARGE_CURRENT,
                    self.MAX_CHARGE_CURRENT,
                    f"EV readiness: charge to {target_soc:.0f}%",
                )
            return None
        remaining_hours = max(
            0.0,
            (target.ready_by - now).total_seconds() / 3600.0,
        )
        max_ac_kw = self.EFFICIENCY_MODEL.charge_ac_power_kw(
            self.MAX_CHARGE_CURRENT
        )
        efficiency = self.EFFICIENCY_MODEL.charge_efficiency(
            self.MAX_CHARGE_CURRENT
        )
        max_gain = (
            remaining_hours
            * max_ac_kw
            * efficiency
            / self.SOC_CAPACITY_KWH
            * 100.0
        )
        if battery + max_gain < target_soc:
            return (
                ControlState.CHARGE,
                self.MAX_CHARGE_CURRENT,
                self.MAX_CHARGE_CURRENT,
                f"EV readiness: charge to {target_soc:.0f}%",
            )
        return None

    def _readiness_floor_blocks(self, state, now, result) -> bool:
        """True when a discharge would cross the readiness floor.

        The floor rises by 0.5 pp only for the guard slots immediately before
        the ready-by time and afterwards.  Earlier in the approach the plan is
        allowed below the target so it can take advantage of cheap recharge
        opportunities.
        """
        target = ev_readiness_store.active()
        if target is None:
            return False
        control_state = result[0] if result else None
        if control_state not in (
            ControlState.DISCHARGE,
            ControlState.LOAD_FOLLOW_DISCHARGE,
        ):
            return False
        deadline = floor_to_slot(target.ready_by)
        guard_slots = max(1, int(config.READINESS_GUARD_SLOTS))
        guard_start = deadline - timedelta(
            minutes=SLOT_MINUTES * guard_slots
        )
        if now < guard_start:
            return False
        if self._readiness_soc_stale(now):
            # Without a fresh report we cannot know whether discharge would
            # cross the target floor.  Stop exporting rather than guess.
            return True
        battery = self._readiness_soc(state)
        if battery is None:
            # A target is active and we do not know the SoC: do not discharge.
            return True
        target_soc = self._readiness_target_soc(target)
        floor = min(
            float(self.charge_cap_percent()),
            target_soc + 0.5,
        )
        return float(battery) <= floor + 1e-9

    @staticmethod
    def _apply_readiness_target_to_run(run, readiness_info) -> None:
        """Record the target the readiness planner actually used."""
        if not readiness_info:
            return
        target = readiness_info.get("checkpoint_target")
        if target is None:
            target = readiness_info.get("target_soc")
        if target is None:
            return
        run["target_soc"] = float(target)
        planner = run.get("planner")
        if isinstance(planner, dict):
            if readiness_info.get("post_deadline"):
                # Past the deadline the target is a charge-surety threshold
                # and a discharge floor, not a terminal target.
                planner["target_soc_percent"] = None
                planner["max_charge_below_percent"] = float(target)
            else:
                planner["target_soc_percent"] = float(target)

    def _planned_charge_cap(
        self, target, slots
    ) -> float:
        """The charge cap the DP plan should use and record."""
        if (
            target is not None
            or ev_readiness_store.active() is not None
            or any(slot.forced == "charge_max" for slot in slots)
        ):
            return self.charge_cap_percent()
        return self.buffer_charge_cap_percent()

    def _planner_session_signature(self):
        """Identity of enabled energy sessions that change the DP input."""
        store = getattr(self, "session_store", None)
        sessions = list(getattr(store, "sessions", ()) or ())
        rows = []
        for session in sessions:
            if not getattr(session, "enabled", False):
                continue
            kind = getattr(session, "kind", None)
            if kind not in (FREE_IMPORT, GRID_SUPPORT, EV_AWAY):
                continue
            rows.append(
                (
                    str(getattr(session, "id", "")),
                    str(kind),
                    getattr(session, "start", None),
                    getattr(session, "end", None),
                    getattr(session, "miles", None),
                    getattr(session, "energy_kwh", None),
                    getattr(session, "miles_per_kwh", None),
                    getattr(session, "margin_percent", None),
                )
            )
        return tuple(sorted(rows, key=lambda row: (str(row[2]), row[0])))

    @staticmethod
    def _plan_signature_text(plan_signature) -> str:
        return json.dumps(
            plan_signature,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    def _restore_recent_plan(
        self,
        now,
        current_slot: int,
        plan_signature,
    ) -> bool:
        """Load today's last matching DP run after a restart.

        A restart must not re-solve a plan that is still valid: the solver
        generation and the plan inputs must both match.  The recorded policy
        path keeps the DP active immediately while the in-memory policy
        surface is rebuilt later if the plan actually needs replacing.
        """
        if self._restored_plan_attempted_day == now.date():
            return False
        self._restored_plan_attempted_day = now.date()
        day_text = now.date().isoformat()
        signature_text = self._plan_signature_text(plan_signature)
        try:
            runs = self._history.runs_for_day(now.date())
        except Exception as exc:
            debug(f"IOCTGO_AGILEOUT: Could not inspect recent DP runs: {exc}")
            return False
        matching = []
        for run in runs:
            if not isinstance(run, dict):
                continue
            if run.get("day") != day_text:
                continue
            if run.get("solver_version") != SOLVER_VERSION:
                continue
            if run.get("plan_signature") != signature_text:
                continue
            if self._dp_action_for_slot(
                run, current_slot, now.date()
            ) is None:
                continue
            matching.append(run)
        if not matching:
            return False
        baseline_runs = [
            run
            for run in matching
            if str(run.get("load_source") or "") == "recorded"
        ]
        component_runs = [
            run
            for run in matching
            if str(run.get("load_source") or "") == "component"
        ]
        baseline = (
            max(baseline_runs, key=lambda run: str(run.get("ts") or ""))
            if baseline_runs
            else None
        )
        component = (
            max(component_runs, key=lambda run: str(run.get("ts") or ""))
            if component_runs
            else None
        )
        if self._learning_mode == "control_comp" and component is None:
            return False
        if self._learning_mode != "control_comp" and baseline is None:
            return False
        if baseline is not None:
            self._last_shadow_run = baseline
        if component is not None:
            self._last_component_shadow_run = component
        selected = component if component is not None else baseline
        if selected is not None:
            self._last_shadow_slot = current_slot
            try:
                self._last_shadow_soc = float(
                    selected.get("estimate_soc")
                )
            except (TypeError, ValueError):
                self._last_shadow_soc = None
        self._last_plan_signature = plan_signature
        debug(
            "IOCTGO_AGILEOUT: Restored recent DP plan "
            f"from {selected.get('ts') if selected else 'history'}"
        )
        return True

    def _shadow_plan(self, state, current_slot: int, now) -> None:
        """Run the DP as an observer and record its plan.  Never actuate it."""
        if not self._shadow_enabled:
            return
        self._refresh_vehicle_model()
        evse_state = getattr(
            state,
            "effective_state",
            getattr(state, "evse_state", None),
        )
        if evse_state in DISCONNECTED_STATES:
            if ocpp_masks_disconnect(
                disconnected=True,
                ocpp_active=_ocpp_handoff_active(),
            ):
                debug(
                    "IOCTGO_AGILEOUT: ignoring phantom disconnect for "
                    "planning during OCPP control"
                )
            else:
                # There is no EV to plan for.  The pre-trip estimate has been
                # cleared and the next connected report will seed a new plan.
                return
        battery = getattr(state, "battery_level", -1)
        if (battery is None or battery < 0) and self._soc_estimator is not None:
            # A quick restart may have restored the Kalman estimate before
            # the Wallbox reports a valid BMS SoC again.
            battery = self._soc_estimator.soc_percent
        if battery is None or battery < 0 or current_slot > 47:
            return
        active_target = ev_readiness_store.active()
        target_signature = (
            None
            if active_target is None
            else (
                active_target.id,
                active_target.ready_by,
                active_target.status,
                active_target.target_soc_percent,
            )
        )
        session_signature = self._planner_session_signature()
        requirements_signature = (target_signature, session_signature)
        if self._dp_requirements_signature is None:
            self._dp_requirements_signature = requirements_signature
        elif requirements_signature != self._dp_requirements_signature:
            self._dp_requirements_signature = requirements_signature
            self._clear_dp_slot_action()
            self._last_dp_action = None
            debug(
                "IOCTGO_AGILEOUT: DP requirements changed; clearing "
                "committed slot action"
            )
        forecast_signature = (
            self._component_forecast_signature()
            if self._uses_component_forecast
            else None
        )
        plan_signature = (
            self._learning_mode,
            self._hybrid_discharge_mode,
            target_signature,
            session_signature,
            forecast_signature,
            self._vehicle_model_signature(),
        )
        self._restore_recent_plan(now, current_slot, plan_signature)
        if self._last_plan_signature == plan_signature:
            self._last_target_signature = target_signature
            self._last_session_signature = session_signature
            self._last_forecast_signature = forecast_signature
        covers_slot = (
            self._last_shadow_run is not None
            and self._dp_action_for_slot(
                self._last_shadow_run, current_slot, now.date()
            )
            is not None
        )
        solver_changed = any(
            run is not None
            and run.get("solver_version") != SOLVER_VERSION
            for run in (
                self._last_shadow_run,
                self._last_component_shadow_run,
            )
        )
        if (
            covers_slot
            and not solver_changed
            and not self._shadow_force_replan
            and plan_signature == self._last_plan_signature
        ):
            # The policy surface is the feedback law within and across slots.
            # A new half-hour or a different SoC is a lookup, not a reason to
            # re-solve when none of the plan inputs changed.
            return
        if self._last_shadow_run is None:
            trigger = "initial"
        elif solver_changed:
            trigger = "solver"
        elif self._shadow_force_replan:
            trigger = "forced"
        elif target_signature != self._last_target_signature:
            trigger = "target"
        elif session_signature != self._last_session_signature:
            trigger = "session"
        elif forecast_signature != self._last_forecast_signature:
            trigger = "forecast"
        elif not covers_slot:
            trigger = "horizon"
        else:
            trigger = "mode"
        # Keep the previous component run until the new one succeeds.  A
        # transient model/weather failure must not drop control to the
        # heuristic and cause an OCPP off/on at a slot boundary.

        self._dp_plan_building = True
        try:
            plan_started = time_module.perf_counter()
            slot_start = now.replace(
                minute=0 if current_slot % 2 == 0 else 30,
                second=0,
                microsecond=0,
            )
            slot_lag_seconds = max(
                0.0, (now - slot_start).total_seconds()
            )
            source = TariffSourceAdapter(self)
            initial_soc = (
                self._soc_estimator.soc_percent
                if self._soc_estimator is not None
                else float(battery)
            )
            target = ev_readiness_store.active()

            def build_input(horizon_end=None):
                return build_planner_input(
                    source,
                    self._load_profile,
                    now.date(),
                    current_slot,
                    initial_soc,
                    target_soc=None,
                    max_charge_current_a=float(
                        config.WALLBOX_MAX_CHARGE_CURRENT
                    ),
                    max_discharge_current_a=float(
                        config.WALLBOX_MAX_DISCHARGE_CURRENT
                    ),
                    load_fallback_kw=float(self.SHADOW_LOAD_FALLBACK_KW),
                    load_prior=uniform_load_prior(),
                    unknown_export_p=0.0,
                    horizon_end=horizon_end,
                    soc_capacity_kwh=self.SOC_CAPACITY_KWH,
                )

            planner_input = build_input()
            if target is not None and planner_input.slots:
                normal_end = (
                    planner_input.slots[-1].start
                    + timedelta(minutes=SLOT_MINUTES)
                )
                if target.ready_by > normal_end:
                    # Extend to the readiness deadline.  Agile import stops at
                    # its last published slot; before 16:00 the plan uses a
                    # 16:00 checkpoint so tomorrow's newly published prices
                    # can be used from the next tick.
                    extension = target.ready_by
                    if (
                        self.dynamic_import
                        and now.hour < 16
                        and target.ready_by.date() > now.date()
                    ):
                        extension = now.replace(
                            hour=16,
                            minute=0,
                            second=0,
                            microsecond=0,
                        )
                    planner_input = build_input(
                        horizon_end=extension
                    )
            self._active_tail_model = None
            if target is None:
                self._refresh_tail_value_model(planner_input)
            planner_input = self._with_follow_gates(planner_input)
            planner_input = self._with_direction_hedge(planner_input)
            if (
                self._hybrid_discharge_mode == "aggressive"
                and not self._general_arcs_enabled()
            ):
                baseline_result = self._make_shadow_planner(
                    fixed_discharge_max_only=False
                ).plan(
                    planner_input.slots, planner_input.initial_soc
                )
                hybrid_floors = self._hybrid_candidate_floors(
                    baseline_result.actions
                )
                if hybrid_floors:
                    planner_input = self._with_follow_gates(
                        planner_input, hybrid_floors=hybrid_floors
                    )
            prep_seconds = time_module.perf_counter() - plan_started
            dp_charge_cap = (
                self.charge_cap_percent()
                if any(
                    slot.forced == "charge_max"
                    for slot in planner_input.slots
                )
                else None
            )
            self._plan_policy_seconds = 0.0
            baseline_started = time_module.perf_counter()
            planner_input, result, readiness_info = self._plan_input(
                planner_input,
                target,
                charge_cap_percent=dp_charge_cap,
                # In control_comp the component policy surface supplies live
                # cell lookups; the baseline only needs its planned path for
                # the run record and comparison.  Avoiding the extra policy
                # surface approximately halves baseline solve time.
                collect_policy=(self._learning_mode != "control_comp"),
            )
            baseline_seconds = (
                time_module.perf_counter() - baseline_started
            )
            baseline_policy_seconds = self._plan_policy_seconds
            self._live_policy_cells = self._last_plan_policy_cells
            self._live_policy_at = now
            recorded_cap = self._planned_charge_cap(
                target, planner_input.slots
            )
            component_input_seconds = 0.0
            component_input = None
            if self._uses_component_forecast:
                component_input_started = time_module.perf_counter()
                component_input = self._component_planner_input(planner_input)
                component_input_seconds = (
                    time_module.perf_counter() - component_input_started
                )
            component_seconds = 0.0
            component_policy_seconds = 0.0
            run = self._shadow_run_dict(
                now,
                current_slot,
                battery,
                planner_input,
                result,
                charge_cap_percent=recorded_cap,
            )
            run["solver_mode"] = (
                "control_hist"
                if self._learning_mode == "control_hist"
                else (
                    "control_comp-baseline"
                    if self._learning_mode == "control_comp"
                    else "preview"
                )
            )
            run["trigger"] = trigger
            run["load_source"] = "recorded"
            run["plan_signature"] = self._plan_signature_text(
                plan_signature
            )
            if readiness_info:
                run["readiness"] = readiness_info
                self._apply_readiness_target_to_run(run, readiness_info)
            self._history.record_run(now.date(), run)
            self._last_shadow_run = run
            if self._learning_mode != "control_comp":
                self._dp_plan_revision += 1
            self._last_shadow_slot = current_slot
            self._last_shadow_soc = battery
            self._last_target_signature = target_signature
            self._last_session_signature = session_signature
            self._last_forecast_signature = forecast_signature
            self._last_plan_signature = plan_signature
            self._shadow_force_replan = False
            if component_input is not None:
                try:
                    self._plan_policy_seconds = 0.0
                    component_started = time_module.perf_counter()
                    (
                        component_input,
                        component_result,
                        component_readiness,
                    ) = self._plan_input(
                        component_input,
                        target,
                        charge_cap_percent=dp_charge_cap,
                    )
                    component_seconds = (
                        time_module.perf_counter() - component_started
                    )
                    component_policy_seconds = (
                        self._plan_policy_seconds
                    )
                    self._component_live_policy_cells = (
                        self._last_plan_policy_cells
                    )
                    component_run = self._shadow_run_dict(
                        now,
                        current_slot,
                        battery,
                        component_input,
                        component_result,
                        charge_cap_percent=recorded_cap,
                    )
                    component_run["solver_mode"] = (
                        "control_comp"
                        if self._learning_mode == "control_comp"
                        else "preview-component"
                    )
                    component_run["trigger"] = trigger
                    component_run["load_source"] = "component"
                    component_run["plan_signature"] = (
                        self._plan_signature_text(plan_signature)
                    )
                    if component_readiness:
                        component_run["readiness"] = component_readiness
                        self._apply_readiness_target_to_run(
                            component_run, component_readiness
                        )
                    self._last_component_shadow_run = component_run
                    if self._learning_mode == "control_comp":
                        self._dp_plan_revision += 1
                        self._history.record_run(now.date(), component_run)
                    debug(
                        "IOCTGO_AGILEOUT: Component preview for slot "
                        f"{current_slot}: SoC {component_result.final_soc:.1f}%, "
                        f"cost {component_result.total_cost_p:.1f}p, "
                        f"success={component_result.success}"
                    )
                except Exception as exc:
                    warning(
                        "IOCTGO_AGILEOUT: Component preview plan failed: "
                        f"{exc}"
                    )
            baseline_plan_seconds = max(
                0.0, baseline_seconds - baseline_policy_seconds
            )
            component_plan_seconds = max(
                0.0, component_seconds - component_policy_seconds
            )
            debug(
                "IOCTGO_AGILEOUT: DP TIMING "
                f"slot={current_slot} trigger={trigger} "
                f"mode={self._learning_mode} "
                f"lag={slot_lag_seconds:.2f}s "
                f"total={time_module.perf_counter() - plan_started:.2f}s "
                f"prep={prep_seconds:.2f}s "
                f"baseline={baseline_seconds:.2f}s "
                f"(plan={baseline_plan_seconds:.2f}s "
                f"policy={baseline_policy_seconds:.2f}s) "
                f"component_input={component_input_seconds:.2f}s "
                f"component={component_seconds:.2f}s "
                f"(plan={component_plan_seconds:.2f}s "
                f"policy={component_policy_seconds:.2f}s)"
            )
            debug(
                f"IOCTGO_AGILEOUT: Shadow DP plan for slot {current_slot}: "
                f"SoC {result.final_soc:.1f}%, cost {result.total_cost_p:.1f}p, "
                f"success={result.success}"
            )
        except Exception as exc:  # a shadow plan must never break control
            warning(f"IOCTGO_AGILEOUT: Shadow DP plan failed: {exc}")
        finally:
            self._dp_plan_building = False

    def shadow_planner_spec(
        self,
        *,
        load_fallback_kw: Optional[float] = None,
        charge_cap_percent: Optional[float] = None,
    ) -> dict:
        """Current planner parameters, for replay and backtest jobs."""
        return {
            "capacity_kwh": self.SOC_CAPACITY_KWH,
            "soc_step_percent": self._soc_step_percent(),
            "min_current_a": float(self.MIN_DISCHARGE_CURRENT),
            "charge_cap_percent": (
                self.buffer_charge_cap_percent()
                if charge_cap_percent is None
                else float(charge_cap_percent)
            ),
            "protection_floor_percent": self.hard_floor_soc(),
            "target_soc_percent": None,
            "terminal_energy_value_p_per_kwh": (
                self.dp_terminal_energy_value_p_per_kwh()
            ),
            "discharge_floor_percent": max(
                self.hard_floor_soc(),
                float(config.BUFFER_FLOOR_SOC),
            ),
            "degradation_p_per_kwh": 0.0,
            "load_fallback_kw": float(
                self.SHADOW_LOAD_FALLBACK_KW
                if load_fallback_kw is None
                else load_fallback_kw
            ),
            "load_prior": "uniform_0_400",
            "max_charge_current_a": float(
                config.WALLBOX_MAX_CHARGE_CURRENT
            ),
            "max_discharge_current_a": float(
                config.WALLBOX_MAX_DISCHARGE_CURRENT
            ),
            "voltage_v": float(config.WALLBOX_NOMINAL_VOLTAGE),
            "hybrid_discharge": self._hybrid_discharge_mode,
            "hybrid_unconditional": (
                self._hybrid_discharge_mode == "aggressive"
            ),
            "fixed_discharge_max_only": (
                self._hybrid_discharge_mode == "aggressive"
            ),
            "house_follow_thresholds": True,
            "general_arcs": self._general_arcs_enabled(),
            "charge_to_integer_targets": True,
            "soft_soc_enabled": bool(config.SOFT_SOC_ENABLED),
            # Record the configured band even when the penalty is disabled,
            # so an off run can be measured against the same band.
            "soft_soc_floor_percent": float(config.SOFT_SOC_FLOOR_PERCENT),
            "soft_soc_ceiling_percent": float(
                config.SOFT_SOC_CEILING_PERCENT
            ),
            "soft_soc_low_penalty_p_per_percent": (
                float(
                    config.SOFT_SOC_LOW_PENALTY_P_PER_PERCENT_PER_SLOT
                )
                if config.SOFT_SOC_ENABLED
                else 0.0
            ),
            "soft_soc_high_penalty_p_per_percent": (
                float(
                    config.SOFT_SOC_HIGH_PENALTY_P_PER_PERCENT_PER_SLOT
                )
                if config.SOFT_SOC_ENABLED
                else 0.0
            ),
            "soft_soc_max_penalty_p_per_slot": (
                float(config.SOFT_SOC_MAX_PENALTY_P_PER_SLOT)
                if config.SOFT_SOC_ENABLED
                else 0.0
            ),
            "efficiency_model": self.EFFICIENCY_MODEL.as_dict(),
            "vehicle_model": getattr(self, "VEHICLE_MODEL", None),
            "tail_value_model": self._tail_value_model_metadata(),
        }

    def _shadow_run_dict(
        self,
        now,
        current_slot: int,
        reported_soc: float,
        planner_input,
        result,
        *,
        charge_cap_percent: Optional[float] = None,
    ) -> dict:
        return {
            "ts": now.isoformat(),
            "day": now.date().isoformat(),
            "slot": current_slot,
            "solver_version": SOLVER_VERSION,
            "solver_mode": self._learning_mode,
            "hybrid_discharge": self._hybrid_discharge_mode,
            "reported_soc": reported_soc,
            "estimate_soc": planner_input.initial_soc,
            "target_soc": planner_input.target_soc,
            "forecast_days": planner_input.forecast_days,
            "horizon_end_slot": planner_input.horizon_end_slot,
            "horizon_end_date": (
                planner_input.horizon_end_date.isoformat()
                if planner_input.horizon_end_date is not None
                else None
            ),
            "horizon_limited_by_export": (
                planner_input.horizon_limited_by_export
            ),
            "source": planner_input.source_name,
            "success": result.success,
            "relaxed": result.relaxed,
            "final_soc": result.final_soc,
            "total_cost_p": result.total_cost_p,
            "comfort_cost_p": result.comfort_cost_p,
            "planner": self.shadow_planner_spec(
                load_fallback_kw=planner_input.load_fallback_kw,
                charge_cap_percent=charge_cap_percent,
            ),
            "actions": [
                {
                    "slot": action.slot,
                    "start": action.start.isoformat(),
                    "kind": action.kind,
                    "current_a": round(action.current_a, 3),
                    "commanded_current_a": action.commanded_current_a,
                    "ac_power_kw": round(action.ac_power_kw, 3),
                    "soc_before": action.soc_before,
                    "soc_after": action.soc_after,
                    "cost_p": round(action.cost_p, 3),
                    "session": action.session,
                    "current_min_a": action.current_min_a,
                    "current_max_a": action.current_max_a,
                    "follow": action.follow,
                    "floor_current_a": action.floor_current_a,
                    "horizon_index": action.horizon_index,
                    "stop_soc_percent": action.stop_soc_percent,
                    "charge_fraction": round(
                        action.charge_fraction, 4
                    ),
                    "gate_w": (
                        None
                        if action.gate_w is None
                        else round(float(action.gate_w), 3)
                    ),
                    "charge_gate_w": (
                        None
                        if action.charge_gate_w is None
                        else round(float(action.charge_gate_w), 3)
                    ),
                    "discharge_gate_w": (
                        None
                        if action.discharge_gate_w is None
                        else round(float(action.discharge_gate_w), 3)
                    ),
                    "charge_floor_current_a": (
                        None
                        if action.charge_floor_current_a is None
                        else round(
                            float(action.charge_floor_current_a), 3
                        )
                    ),
                    "discharge_floor_current_a": (
                        None
                        if action.discharge_floor_current_a is None
                        else round(
                            float(action.discharge_floor_current_a), 3
                        )
                    ),
                }
                for action in result.actions
            ],
            "inputs": [
                {
                    "slot": (
                        slot.slot if slot.slot >= 0 else index
                    ),
                    "horizon_index": slot.horizon_index,
                    "start": slot.start.isoformat(),
                    "import_p": slot.import_p,
                    "export_p": slot.export_p,
                    "import_price_known": slot.import_price_known,
                    "export_price_known": slot.export_price_known,
                    "load_kw": slot.load_kw,
                    "voltage": round(
                        float(
                            getattr(
                                self,
                                "_follow_gate_voltage",
                                config.WALLBOX_NOMINAL_VOLTAGE,
                            )
                        ),
                        3,
                    ),
                    "min_discharge_a": float(self.MIN_DISCHARGE_CURRENT),
                    "load_samples": [
                        [round(kw, 6), round(weight, 6)]
                        for kw, weight in slot.load_samples
                    ],
                    "load_source": slot.load_source,
                    "load_days": slot.load_days,
                    "load_hedge": [
                        [round(kw, 6), round(weight, 6)]
                        for kw, weight in slot.load_hedge
                    ],
                    "hybrid_unconditional": (
                        self._hybrid_discharge_mode == "aggressive"
                    ),
                    "session": slot.session,
                    "forced": slot.forced,
                    "exogenous_soc_delta_percent": (
                        slot.exogenous_soc_delta_percent
                    ),
                    "follow_conservative_gate_w": (
                        slot.follow_conservative_gate_w
                    ),
                    "follow_aggressive_gate_w": (
                        slot.follow_aggressive_gate_w
                    ),
                    "follow_conservative_floor_percent": (
                        slot.follow_conservative_floor_percent
                    ),
                    "follow_aggressive_floor_percent": (
                        slot.follow_aggressive_floor_percent
                    ),
                    "follow_hybrid_floors": slot.follow_hybrid_floors,
                    "follow_hybrid_balanced_floors": (
                        slot.follow_hybrid_balanced_floors
                    ),
                }
                for index, slot in enumerate(planner_input.slots)
            ],
        }

    def _aggressive_extra_soc_loss_percent(self) -> float:
        """Extra SoC spent by aggressive discharge over conservative coverage."""
        return max(
            0.0,
            self._aggressive_slot_soc_loss_percent()
            - max(0.0, float(self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT)),
        )

    def _aggressive_export_kwh(self) -> float:
        """AC energy exported by one aggressive slot, from its extra SoC.

        The extra SoC is the modelled pack energy; multiplying by the
        measured pack-to-AC efficiency gives the energy sold.  This keeps the
        slot's revenue and its SoC budget on the same model.
        """
        return (
            self._aggressive_extra_soc_loss_percent()
            / 100.0
            * self.SOC_CAPACITY_KWH
            * self.STORED_TO_AC_EFFICIENCY
        )

    def _full_charge_slot_soc_gain_percent(self) -> float:
        """SoC gained by one half-hour of sustained full-rate charging.

        A free-import session charges at the Wallbox maximum, so the default
        uses the measured AC charge power and AC→pack efficiency.  A
        configured value overrides the model when the user has measured the
        real rise per slot.
        """
        if self.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT > 0:
            return self.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT
        charge_power_kw = self.EFFICIENCY_MODEL.charge_ac_power_kw(
            self.GRID_CHARGE_REFERENCE_CURRENT
        )
        stored_kw = charge_power_kw * self.EFFICIENCY_MODEL.charge_efficiency(
            self.GRID_CHARGE_REFERENCE_CURRENT
        )
        return stored_kw * 0.5 / self.SOC_CAPACITY_KWH * 100

    def _slot_soc_delta(
        self,
        slot: int,
        projected_soc: float,
        *,
        free_import_slots: set[int],
        grid_support_slots: set[int],
        away_slots: set[int],
        planned_export_slots: set[int],
        full_charge_gain: float,
        export_loss: float,
        non_export_loss: float,
        slot_actions: dict[int, str] | None = None,
        away_loss_by_slot: dict[int, float] | None = None,
    ) -> tuple[float, str]:
        """Return the SoC change and the reason for one planning slot.

        This is the single per-slot model behind both the 23:30 projection and
        the explanation page's half-hour table, so the two cannot disagree.
        The returned kind is one of ``away``, ``free_import``,
        ``grid_support``, ``planned_export``, ``load_follow`` or ``idle``.

        ``slot_actions`` maps a slot to ``export``, ``conservative`` or
        ``idle``.  When it is supplied, an ordinary slot not named in the map
        is idle: the stage-1 planner starts from a no-discretionary-load
        baseline.  When it is omitted, ordinary slots keep the historical
        load-follow loss and ``export_slots`` alone selects exports.
        """
        charge_cap = self.charge_cap_percent(slot * 30)
        if slot in away_slots:
            loss = (away_loss_by_slot or {}).get(slot, 0.0)
            return -loss, "away"
        if slot in free_import_slots:
            if projected_soc < charge_cap:
                return (
                    min(charge_cap, projected_soc + full_charge_gain)
                    - projected_soc,
                    "free_import",
                )
            return 0.0, "free_import"
        if slot in grid_support_slots:
            return -export_loss, "grid_support"
        if slot in planned_export_slots:
            return -export_loss, "planned_export"
        if slot_actions is not None:
            action = slot_actions.get(slot)
            if action == "export":
                return -export_loss, "planned_export"
            if action == "charge":
                if projected_soc < charge_cap:
                    return (
                        min(
                            charge_cap,
                            projected_soc + full_charge_gain,
                        )
                        - projected_soc,
                        "planned_charge",
                    )
                return 0.0, "planned_charge"
            if action == "aggressive":
                return -self._aggressive_slot_soc_loss(slot), "aggressive"
            if action == "conservative":
                return -self._conservative_slot_soc_loss(
                    slot, fallback=non_export_loss
                ), "load_follow"
            return 0.0, "idle"
        return -self._conservative_slot_soc_loss(
            slot, fallback=non_export_loss
        ), "load_follow"

    def _soc_projection_path(
        self,
        current_soc_percent: float,
        current_slot_idx: int,
        *,
        export_slots: set[int] | None = None,
        slot_actions: dict[int, str] | None = None,
    ) -> list[tuple[int, float, str]]:
        """Return ``(slot, SoC after the slot, kind)`` for the rest of today.

        The path starts at ``current_slot_idx`` and stops before slot 47
        (23:30).  It is shared by the 23:30 projection, the running-minimum
        floor check and the explanation table, so all three use exactly the
        same per-slot model.
        """
        free_import_slots = self._free_import_slots_today()
        grid_support_slots = self._grid_support_slots_today()
        away_slots = self._away_slots_today()
        away_loss_by_slot = self._away_loss_by_slot_today()
        planned_export_slots = set(export_slots or ())
        non_export_loss = self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
        export_loss = self._export_slot_soc_loss_percent()
        full_charge_gain = self._full_charge_slot_soc_gain_percent()

        projected = current_soc_percent
        path: list[tuple[int, float, str]] = []
        for slot in range(current_slot_idx, 47):
            delta, kind = self._slot_soc_delta(
                slot,
                projected,
                free_import_slots=free_import_slots,
                grid_support_slots=grid_support_slots,
                away_slots=away_slots,
                planned_export_slots=planned_export_slots,
                full_charge_gain=full_charge_gain,
                export_loss=export_loss,
                non_export_loss=non_export_loss,
                slot_actions=slot_actions,
                away_loss_by_slot=away_loss_by_slot,
            )
            projected = max(0.0, projected + delta)
            path.append((slot, projected, kind))
        return path

    def _project_soc_at_2330(
        self,
        current_soc_percent: float,
        current_slot_idx: int,
        *,
        export_slots: set[int] | None = None,
        slot_actions: dict[int, str] | None = None,
    ) -> float:
        """Project the SoC at 23:30, including session, away and export slots.

        Every ordinary slot keeps the load-follow loss unless ``slot_actions``
        supplies an explicit action map.  In that case an unlisted ordinary
        slot is idle, which is the stage-1 planning baseline.  A free-import
        slot charges at full rate, a grid-support slot exports at full rate,
        and an EV-away slot is skipped entirely.  The free-import gain stops
        at the effective charge cap, matching what the controller will do.
        """
        path = self._soc_projection_path(
            current_soc_percent,
            current_slot_idx,
            export_slots=export_slots,
            slot_actions=slot_actions,
        )
        return path[-1][1] if path else current_soc_percent

    def _minimum_projected_soc(
        self,
        current_soc_percent: float,
        current_slot_idx: int,
        *,
        export_slots: set[int] | None = None,
        slot_actions: dict[int, str] | None = None,
    ) -> float:
        """Lowest SoC reached between now and 23:30, including the start.

        The export floor applies to the running minimum, not only to the final
        projection, so a later free-import charge cannot hide an earlier dip
        below the floor.
        """
        path = self._soc_projection_path(
            current_soc_percent,
            current_slot_idx,
            export_slots=export_slots,
            slot_actions=slot_actions,
        )
        minimum = current_soc_percent
        for _, soc, _ in path:
            minimum = min(minimum, soc)
        return minimum

    def _apply_discharge_policy(self, projected_soc: float) -> str:
        """Choose the house-load discharge policy from the 23:30 projection.

        Four bands, outermost first:

        * below ``hard_floor_soc``: fully inhibited, no discharge or export;
        * below ``buffer_floor_soc``: no discretionary house discharge.
          Committed exports may still run, but the house imports rather than
          spending the pack below the buffer;
        * below ``bulk_floor_soc``: the buffer zone.  House and grid-load
          coverage are allowed with either conservative or aggressive
          discharge; the per-slot price gate chooses.  Planned bulk/priority
          exports stop at the bulk floor;
        * at or above the bulk floor: aggressive load-following, and planned
          exports may run down to the bulk floor.

        Returns the policy name and updates the flags read by
        ``get_control_state()`` and ``set_home_demand_levels()``.
        """
        buffer_floor = self._buffer_floor_soc()
        absolute_floor = self.hard_floor_soc()
        bulk_floor = self._bulk_floor_soc()
        # The planner accepts a plan whose running minimum lands exactly on
        # the floor.  Floating-point arithmetic can leave it a few ulps below
        # (for example 39.99999999999999 for 40%), so use the same tolerance
        # here; otherwise a correctly planned day is reported as inhibited.
        if projected_soc < absolute_floor - 1e-9:
            policy = "inhibited"
        elif projected_soc < buffer_floor - 1e-9:
            policy = "idle"
        elif projected_soc < bulk_floor - 1e-9:
            policy = "buffer"
        else:
            policy = "aggressive"

        self._projected_soc_at_2330 = projected_soc
        self._discharge_policy = policy
        self._discharge_inhibited = policy == "inhibited"
        self._house_discharge_inhibited = policy == "idle"
        self._energy_shortfall = policy != "aggressive"

        debug(
            f"IOCTGO_AGILEOUT: Projected SoC at 23:30={projected_soc:.1f}% "
            f"(hard floor {absolute_floor:.1f}%, buffer floor "
            f"{buffer_floor:.1f}%, bulk floor {bulk_floor:.1f}%), "
            f"discharge policy={policy}"
        )
        return policy

    def _update_energy_shortfall(self, current_soc_percent: float) -> bool:
        """Update and return whether the day is projected to end in shortfall.

        The projection uses the same session-aware helper as
        ``calculate_export_plan()``, plus the currently planned export slots:
        ordinary slots lose NON_EXPORT_SLOT_SOC_LOSS_PERCENT, free-import slots
        gain the full-charge rate, grid-support and planned export slots lose
        the export rate, and planned EV-away slots are skipped.

        The returned flag is True for buffer, idle and inhibited modes.  Use
        ``_discharge_inhibited`` to distinguish the hard floor and
        ``_house_discharge_inhibited`` to distinguish the buffer floor.

        Args:
            current_soc_percent: Current battery state of charge (%), or -1
                if unknown.

        Returns:
            True if the projected SoC at 23:30 is below the buffer floor.
        """
        if current_soc_percent < 0:
            self._energy_shortfall = False
            self._discharge_policy = "aggressive"
            self._discharge_inhibited = False
            self._house_discharge_inhibited = False
            self._projected_soc_at_2330 = None
            return False

        now = self.get_current_datetime()
        current_slot_idx = now.hour * 2 + (1 if now.minute >= 30 else 0)
        # Replay the committed action map when there is one, so the projection
        # includes the conservative and idle slots the planner chose.  Without
        # a plan, keep the historical load-follow baseline.
        projection_kwargs = (
            {"slot_actions": dict(self._planned_slot_actions)}
            if self._planned_slot_actions
            else {"export_slots": set(self._planned_export_slots)}
        )
        projected_soc_at_2330 = self._project_soc_at_2330(
            current_soc_percent,
            current_slot_idx,
            **projection_kwargs,
        )
        self._apply_discharge_policy(projected_soc_at_2330)
        return self._energy_shortfall

    def _schedule_export_charge(
        self,
        actions: dict[int, str],
        current_soc_percent: float,
        current_slot_idx: int,
        target_slot: int,
        target_rate_p: float,
        floor_soc: float,
        excluded: set[int],
    ) -> list[int]:
        """Add pre-export charge slots until *target_slot* is reachable.

        This is just-in-time: candidates are taken from the last available
        slots immediately before the export, not from the cheapest slots
        earlier in the day.  That leaves the afternoon free to harvest solar
        and gives later supplier-session selections the best chance of
        fitting.  The spread must still cover the round trip and margin, and
        the top-up leaves a small buffer above the floor rather than stopping
        exactly at the hard limit.
        """
        if not self.ENABLE_EXPORT_RECHARGE:
            return []
        round_trip = self.EFFICIENCY_MODEL.round_trip_efficiency(
            self.GRID_CHARGE_REFERENCE_CURRENT,
            self.EXPORT_REFERENCE_CURRENT,
        )
        if round_trip <= 0:
            return []
        candidates = []
        for slot_idx in range(current_slot_idx, target_slot):
            if slot_idx in actions or slot_idx in excluded:
                continue
            if self.is_off_peak(slot_idx * 30):
                continue
            import_p = self._current_import_rate_p(slot_idx * 30)
            hurdle_p = (
                import_p / round_trip
                + self.MIN_PROFIT_MARGIN_P_PER_KWH
            )
            if target_rate_p < hurdle_p:
                continue
            candidates.append((import_p, slot_idx))
        # Latest first: the last available slot before the export is the
        # preferred place to buy, and the block grows backwards only when one
        # slot cannot carry enough energy.
        candidates.sort(key=lambda item: item[1], reverse=True)

        effective_floor = floor_soc + max(
            0.0, float(self.EXPORT_RECHARGE_BUFFER_SOC)
        )
        added: list[int] = []
        for _import_p, slot_idx in candidates:
            actions[slot_idx] = "charge"
            added.append(slot_idx)
            if self._minimum_projected_soc(
                current_soc_percent,
                current_slot_idx,
                slot_actions=actions,
            ) >= effective_floor - 1e-9:
                info(
                    f"IOCTGO_AGILEOUT: Added just-in-time export recharge "
                    f"slot {self._slot_range_label(slot_idx)} for "
                    f"{target_rate_p:.1f}p export"
                )
                return added

        for slot_idx in added:
            actions.pop(slot_idx, None)
        return []

    def calculate_export_plan(self, current_soc_percent: float) -> list:
        """Cherry-pick exports, then spend what is left on house load.

        The planner no longer treats the ~3 A load-follow drain as a mandatory
        baseline in every ordinary slot.  Instead it:

        1. Projects the day with **no discretionary house load** (ordinary
           slots idle, supplier sessions still applied) and takes the running
           minimum as the available budget.
        2. Spends that budget on the highest-priced export-priority slots
           first, at the full export cost per slot, down to the absolute
           minimum.  A slot is accepted only when the running minimum over the
           whole horizon stays at or above the floor.
        3. Offers ordinary profitable slots only the headroom above the bulk
           target, again highest price first.
        4. Uses whatever budget remains for conservative house coverage in
           the remaining slots, earliest first.  Slots that no longer fit are
           left idle so the house imports instead of spending reserved energy.

        Grid-support slots already export at maximum regardless of the quoted
        price.  Their drain is part of the session simulation and they are
        excluded from the candidate list, so the same slot is never charged
        for export twice.  Planned EV-away and free-import slots are excluded
        for the same reason.

        Args:
            current_soc_percent: Current battery state of charge (%)

        Returns:
            List of slot indices (0-47) planned for export
        """
        if current_soc_percent < 0:
            self._planned_slot_actions = {}
            self._planned_import_slots = []
            self._aggressive_slot_gates = {}
            self._update_energy_shortfall(current_soc_percent)
            return []

        bulk_floor_soc = float(config.BULK_FLOOR_SOC)
        buffer_floor_soc = float(config.BUFFER_FLOOR_SOC)

        export_slot_soc_loss = self._export_slot_soc_loss_percent()
        non_export_slot_soc_loss = self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT

        debug(
            f"IOCTGO_AGILEOUT: Export slot loss={export_slot_soc_loss:.2f}%, "
            f"conservative slot loss={non_export_slot_soc_loss:.2f}%"
        )
        info(
            f"IOCTGO_AGILEOUT: Planning export - SoC {current_soc_percent}%, "
            f"bulk floor {bulk_floor_soc}%, buffer floor "
            f"{buffer_floor_soc}%, export loss "
            f"{export_slot_soc_loss:.1f}%/slot, conservative loss "
            f"{non_export_slot_soc_loss:.1f}%/slot"
        )

        # Get current time to determine slot range
        now = self.get_current_datetime()
        current_slot_idx = now.hour * 2 + (1 if now.minute >= 30 else 0)

        # Slot 47 starts at 23:30, so slots remaining = 47 - current_slot
        # e.g. at 21:33 (slot 43): 47 - 43 = 4 slots (43, 44, 45, 46)
        if 47 - current_slot_idx <= 0:
            debug("IOCTGO_AGILEOUT: No slots remaining today")
            self._planned_slot_actions = {}
            self._planned_import_slots = []
            self._aggressive_slot_gates = {}
            self._apply_discharge_policy(current_soc_percent)
            return []

        free_import_slots = self._free_import_slots_today()
        grid_support_slots = self._grid_support_slots_today()
        away_slots = self._away_slots_today()

        actions: dict[int, str] = {}
        # Off-peak charging is unconditional in the live heuristic, so the
        # projection must include it.  It is also the first source of energy
        # for later high-value exports.
        for slot_idx in range(current_slot_idx, 47):
            if (
                self.is_off_peak(slot_idx * 30)
                and slot_idx not in free_import_slots
                and slot_idx not in grid_support_slots
                and slot_idx not in away_slots
            ):
                actions[slot_idx] = "charge"

        # Phase 1: the no-discretionary-load baseline, with mandatory off-peak
        # and session charging included.  The running minimum is the real
        # starting budget.
        baseline_path = self._soc_projection_path(
            current_soc_percent,
            current_slot_idx,
            slot_actions=dict(actions),
        )
        baseline_projection = (
            baseline_path[-1][1] if baseline_path else current_soc_percent
        )
        baseline_minimum = min(
            [current_soc_percent] + [soc for _, soc, _ in baseline_path]
        )
        priority_headroom_soc = baseline_minimum - bulk_floor_soc
        debug(
            "IOCTGO_AGILEOUT: Session-aware baseline 23:30="
            f"{baseline_projection:.1f}%, running minimum="
            f"{baseline_minimum:.1f}%, headroom above bulk floor="
            f"{priority_headroom_soc:.1f}%"
        )

        planned_slots: list[int] = []

        def feasible(floor_soc: float) -> bool:
            """True when the proposed action map never crosses *floor_soc*."""
            return (
                self._minimum_projected_soc(
                    current_soc_percent,
                    current_slot_idx,
                    slot_actions=actions,
                )
                >= floor_soc - 1e-9
            )

        # Calculate minimum profitable rate.  With no rate data this is just a
        # threshold that no (0p) slot can meet, so the plan is empty.
        min_export_rate_p = self.export_min_rate_p()
        info(f"IOCTGO_AGILEOUT: Min export rate {min_export_rate_p:.1f}p/kWh")

        # Candidate slots: future, not owned by a supplier session, not
        # off-peak charging, and at or above the export minimum.
        slot_rates: list[tuple[int, float]] = []
        for rate_data in self._today_rates():
            hour = rate_data['start'].hour
            slot_idx = hour * 2 + (1 if rate_data['start'].minute == 30 else 0)

            if slot_idx in away_slots:
                debug(f"IOCTGO_AGILEOUT: Slot {slot_idx} skipped - EV planned away")
                continue
            if slot_idx in free_import_slots:
                debug(f"IOCTGO_AGILEOUT: Slot {slot_idx} reserved for a free-import session")
                continue
            if slot_idx in grid_support_slots:
                debug(f"IOCTGO_AGILEOUT: Slot {slot_idx} already exports for grid support")
                continue
            if slot_idx < current_slot_idx:
                continue
            if slot_idx >= 47:
                continue
            if self.is_off_peak(slot_idx * 30):
                debug(f"IOCTGO_AGILEOUT: Slot {slot_idx} skipped - off-peak charging")
                continue

            rate_p = rate_data['rate']  # Already in p/kWh
            if rate_p >= min_export_rate_p:
                slot_rates.append((slot_idx, rate_p))
                debug(
                    f"IOCTGO_AGILEOUT: Slot {slot_idx} "
                    f"({hour:02d}:{rate_data['start'].minute:02d}) @ "
                    f"{rate_p:.1f}p (profitable)"
                )

        debug(f"IOCTGO_AGILEOUT: Found {len(slot_rates)} profitable slots")

        priority_slots = self._export_priority_slots(current_slot_idx)
        priority_rates = sorted(
            (item for item in slot_rates if item[0] in priority_slots),
            key=lambda item: item[1],
            reverse=True,
        )
        other_rates = sorted(
            (item for item in slot_rates if item[0] not in priority_slots),
            key=lambda item: item[1],
            reverse=True,
        )
        if priority_rates:
            info(
                f"IOCTGO_AGILEOUT: {len(priority_rates)} export-priority "
                "slot(s) beat the house-offset break-even"
            )

        # Phase 2a: priority exports.  They get first claim on the pack and
        # may spend it down to the hard floor.  All exports carry the same
        # full per-slot cost, so price order is also value order.
        for slot_idx, rate in priority_rates:
            actions[slot_idx] = "export"
            if not feasible(bulk_floor_soc):
                # The pack is short.  Try buying cheap energy before the
                # export, but only where the export itself covers the round
                # trip and margin.
                self._schedule_export_charge(
                    actions,
                    current_soc_percent,
                    current_slot_idx,
                    slot_idx,
                    rate,
                    bulk_floor_soc,
                    excluded=(
                        free_import_slots
                        | grid_support_slots
                        | away_slots
                        | priority_slots
                    ),
                )
            if feasible(bulk_floor_soc):
                planned_slots.append(slot_idx)
                debug(
                    f"IOCTGO_AGILEOUT: Selected priority slot {slot_idx} @ "
                    f"{rate:.1f}p, running minimum "
                    f"{self._minimum_projected_soc(current_soc_percent, current_slot_idx, slot_actions=actions):.1f}%"
                )
            else:
                del actions[slot_idx]
                debug(
                    f"IOCTGO_AGILEOUT: Skipping priority slot {slot_idx} @ "
                    f"{rate:.1f}p - it would take the running minimum below "
                    f"the {bulk_floor_soc:.0f}% bulk floor"
                )

        # Phase 2b: conservative house coverage is the next best use of the
        # pack after priority exports.  It uses the forecasted house load and
        # stops at the buffer floor.  Slots that do not fit stay idle so the
        # house imports rather than eating the reserve.
        for slot_idx in range(current_slot_idx, 47):
            if slot_idx in free_import_slots or slot_idx in grid_support_slots:
                continue
            if slot_idx in away_slots or slot_idx in actions:
                continue
            if self.is_off_peak(slot_idx * 30):
                continue
            actions[slot_idx] = "conservative"
            if not feasible(buffer_floor_soc):
                actions[slot_idx] = "idle"

        # Phase 2c: surplus exports may only use the headroom above the bulk
        # floor.  They are lower value than conservative house coverage, so
        # they replace a conservative slot only when the forecast says
        # conservative would not activate there.
        for slot_idx, rate in other_rates:
            existing = actions.get(slot_idx)
            if existing == "charge":
                continue
            if (
                existing == "conservative"
                and self._conservative_would_activate(slot_idx)
            ):
                continue
            actions[slot_idx] = "export"
            if feasible(bulk_floor_soc):
                planned_slots.append(slot_idx)
                debug(
                    f"IOCTGO_AGILEOUT: Selected surplus slot {slot_idx} @ "
                    f"{rate:.1f}p above the "
                    f"{bulk_floor_soc:.0f}% bulk floor"
                )
            else:
                if existing is not None:
                    actions[slot_idx] = existing
                else:
                    del actions[slot_idx]
                debug(
                    f"IOCTGO_AGILEOUT: Skipping surplus slot {slot_idx} @ "
                    f"{rate:.1f}p - no headroom above the "
                    f"{bulk_floor_soc:.0f}% bulk floor"
                )

        # Phase 2d: remaining priority slots can still take the small extra
        # export that aggressive load-following produces.  Conservative
        # coverage wins where the forecast expects it to activate; otherwise
        # aggressive may use the slot, but only while the running minimum
        # stays above the buffer floor.
        aggressive_count = 0
        aggressive_gates: dict[int, dict] = {}
        for slot_idx, rate in priority_rates:
            existing = actions.get(slot_idx)
            if existing in ("export", "charge"):
                continue
            if (
                existing == "conservative"
                and self._conservative_would_activate(slot_idx)
            ):
                continue
            gate = self._aggressive_slot_gate(
                slot_idx,
                planned_slots={
                    slot
                    for slot, action in actions.items()
                    if action in ("export", "aggressive")
                }
                | set(planned_slots),
            )
            if (
                gate["activation_w"]
                >= self.NEVER_DISCHARGE_ACTIVATION_W
            ):
                debug(
                    f"IOCTGO_AGILEOUT: Skipping aggressive slot {slot_idx} @ "
                    f"{rate:.1f}p - the forced output cannot repay stored "
                    f"energy (hurdle {gate['hurdle_p']:.1f}p)"
                )
                continue
            actions[slot_idx] = "aggressive"
            if feasible(buffer_floor_soc):
                aggressive_count += 1
                aggressive_gates[slot_idx] = gate
                slot_loss = self._aggressive_slot_soc_loss(slot_idx)
                debug(
                    f"IOCTGO_AGILEOUT: Selected aggressive slot {slot_idx} @ "
                    f"{rate:.1f}p, cost {slot_loss:.3f}%, starts at "
                    f"{gate['activation_w']:.0f} W house import"
                )
            else:
                if existing is not None:
                    actions[slot_idx] = existing
                else:
                    del actions[slot_idx]
                debug(
                    f"IOCTGO_AGILEOUT: Skipping aggressive slot {slot_idx} @ "
                    f"{rate:.1f}p - no headroom above the "
                    f"{buffer_floor_soc:.0f}% buffer floor"
                )

        conservative_count = sum(
            1 for action in actions.values() if action == "conservative"
        )
        aggressive_count = sum(
            1 for action in actions.values() if action == "aggressive"
        )

        planned_slots.sort()
        self._planned_slot_actions = dict(actions)
        self._planned_import_slots = sorted(
            slot for slot, action in actions.items() if action == "charge"
        )
        self._aggressive_slot_gates = dict(aggressive_gates)

        debug(
            f"IOCTGO_AGILEOUT: Final plan: {len(planned_slots)} export "
            f"slot(s), {aggressive_count} aggressive slot(s), "
            f"{conservative_count} conservative slot(s): {planned_slots}"
        )
        info(
            f"IOCTGO_AGILEOUT: Export plan - {len(planned_slots)} export "
            f"slot(s), {aggressive_count} aggressive house+export slot(s), "
            f"{conservative_count} conservative house slot(s)"
        )

        # Refresh the house-load policy with the full action map.  The
        # projection now includes both the export drain and the conservative
        # coverage, so the house mode cannot be over-optimistic.
        final_projection = self._project_soc_at_2330(
            current_soc_percent,
            current_slot_idx,
            slot_actions=actions,
        )
        self._apply_discharge_policy(final_projection)

        return planned_slots

    def _today_rates(self) -> list:
        """Export rate rows for today, or an empty list if none are available.

        Agile Outgoing uses the fetched series.  Fixed/Prime/no-export
        presets synthesize today's half-hour rows from the configured export
        tiers, so the dashboard, export planner and best-unused-slot logic all
        see a complete day.  A no-export preset returns an empty list, which
        deliberately means every export price is **0p** rather than a special
        "no data" state: the normal tier logic then stores instead of
        exporting, and the export planner finds no profitable slots.  Stale
        entries from a previous day are excluded by date, so a failed fetch
        cannot silently reuse yesterday's prices.
        """
        today = self.get_current_datetime().date()
        table = self.resolved_price_table()
        if table is not None and not table.dynamic_export:
            base = datetime.combine(today, time())
            synthesized = []
            for slot in range(48):
                price = table.export_price_p(slot * 30)
                if price is None:
                    continue
                start = base + timedelta(minutes=30 * slot)
                synthesized.append(
                    {
                        "start": start,
                        "end": start + timedelta(minutes=30),
                        "rate": float(price),
                    }
                )
            return synthesized

        return [
            rate for rate in self.agile_rates if rate['start'].date() == today
        ]

    def _export_rate_label(self) -> str:
        """Human label for the export strip: Agile series or fixed tiers."""
        table = self.resolved_price_table()
        if table is not None and table.export_source == "zero":
            return "Zero-rate export"
        if table is not None and not table.dynamic_export:
            return "Export tariff"
        return f"Agile Outgoing Export (Region {self.region})"

    def _today_import_rates(self) -> list:
        """Agile import rate rows for today, or an empty list."""
        today = self.get_current_datetime().date()
        return [
            rate
            for rate in self.agile_import_rates
            if rate["start"].date() == today
        ]

    def _agile_import_strip_html(self) -> str:
        """A compact 48-cell strip for Agile import prices."""
        if not self.dynamic_import:
            return ""
        rates = self._today_import_rates()
        if not rates:
            return (
                '<div style="height:28px;display:flex;align-items:center;'
                'justify-content:center;background:#f5f5f5;border-radius:4px;'
                'margin:6px 0 8px 0;color:#666;font-size:11px;">'
                "Loading Agile import rates...</div>"
            )
        by_slot = {}
        for rate_data in rates:
            slot = rate_data["start"].hour * 2 + (
                1 if rate_data["start"].minute >= 30 else 0
            )
            by_slot[slot] = float(rate_data["rate"])
        now = self.get_current_datetime()
        current_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        values = list(by_slot.values())
        cells = []
        for slot in range(48):
            rate = by_slot.get(slot)
            if rate is None:
                background = "#eeeeee"
                text = ""
            else:
                if rate <= 0:
                    background = "#2e7d32"
                elif rate <= 15:
                    background = "#66bb6a"
                elif rate <= 30:
                    background = "#ffb74d"
                else:
                    background = "#e57373"
                text = f"{rate:.1f}"
            border = (
                "2px solid #111" if slot == current_slot else "none"
            )
            cells.append(
                '<div style="flex:1;min-width:0;height:100%;'
                f"background:{background};border:{border};color:#fff;"
                'font-size:8px;display:flex;align-items:center;'
                f'justify-content:center;overflow:hidden;">{text}</div>'
            )
        return (
            '<div style="display:flex;justify-content:space-between;'
            'font-size:10px;color:#666;margin-top:6px;">'
            f"<span>Agile import (Region {self.region})</span>"
            f"<span>Low: {min(values):.1f}p · High: {max(values):.1f}p</span>"
            "</div>"
            '<div class="agile-rate-strip" style="height:28px;display:flex;'
            'gap:1px;border-radius:4px;overflow:hidden;margin:2px 0 8px 0;">'
            + "".join(cells)
            + "</div>"
        )

    def _current_export_rate_p(self, current_slot: int) -> float:
        """Export price for *current_slot*, or 0p if it is not known."""
        table = self.resolved_price_table()
        if table is not None and not table.dynamic_export:
            value = table.export_price_with(
                self._config_export_prices(), current_slot * 30
            )
            return 0.0 if value is None else float(value)
        for rate_data in self._today_rates():
            hour = rate_data['start'].hour
            slot_idx = hour * 2 + (1 if rate_data['start'].minute == 30 else 0)
            if slot_idx == current_slot:
                return rate_data['rate']
        return 0.0

    def import_price_p(self, day: date, slot: int) -> Optional[float]:
        """Import price for one slot, using Agile or the tier windows."""
        if self.dynamic_import:
            for rate_data in self.agile_import_rates:
                start = rate_data['start']
                if start.date() != day:
                    continue
                slot_idx = start.hour * 2 + (
                    1 if start.minute >= 30 else 0
                )
                if slot_idx == slot:
                    return float(rate_data['rate'])
            return None
        table = self.resolved_price_table()
        if table is not None:
            return table.import_price_with(
                self._config_import_prices(), slot * 30
            )
        start = datetime.combine(day, time()) + timedelta(minutes=30 * slot)
        rate = self.get_import_rate(start)
        return None if rate is None else rate * 100.0

    def export_price_p(self, day: date, slot: int) -> Optional[float]:
        """Export price for one slot on *day*, or ``None``.

        Agile Outgoing uses the fetched series.  Fixed/Prime presets use the
        configured export tiers, and a no-export preset returns ``None`` so
        the planner never imagines a paid export.
        """
        table = self.resolved_price_table()
        if table is not None and not table.dynamic_export:
            return table.export_price_with(
                self._config_export_prices(), slot * 30
            )

        match = None
        for rate_data in self.agile_rates:
            start = rate_data['start']
            if start.date() != day:
                continue
            slot_idx = start.hour * 2 + (1 if start.minute >= 30 else 0)
            if slot_idx == slot:
                match = rate_data
        return None if match is None else float(match['rate'])

    def ocpp_import_price_p(self, day: date, slot: int) -> Optional[float]:
        """Import price to book for an OCPP charge.

        Intelligent Octopus bills charging it schedules through OCPP at the
        cheap rate, even when that slot falls outside the fixed overnight
        band.  Standard Octopus Go has no supplier-scheduled OCPP charging, so
        a manual OCPP slot is booked at its actual time-of-use price.
        """
        if not self.AUTO_OCPP_SUPPORTED:
            return self._current_import_rate_p(slot * 30)
        return self._import_cheap_p()

    def export_min_rate_p(self) -> float:
        """Minimum export price covering cheap import and the profit margin.

        Cost per kWh delivered to the grid is ``IMPORT_LOW / round_trip``
        (grid charge at max, export at max) plus the minimum profit margin.
        """
        return (
            self._import_cheap_p() / self.BATTERY_ROUND_TRIP_EFFICIENCY
            + self.MIN_PROFIT_MARGIN_P_PER_KWH
        )

    def _get_best_unused_export_rate(self, current_slot: int) -> float:
        """Find the best export rate among slots not selected for export.

        This is used to determine whether bidirectional load-following is more
        beneficial than exporting at the current slot's rate.

        Args:
            current_slot: Current slot index (0-47)

        Returns:
            Best export rate (p/kWh) from unused slots, or 0 if none available
        """
        _, best_rate = self._get_best_unused_export_slot_rate(current_slot)
        return best_rate

    def _get_best_unused_export_slot_rate(
        self, current_slot: int
    ) -> tuple[Optional[int], float]:
        """Best unused export slot and its rate, or ``(None, 0.0)``.

        The slot is the *first* slot carrying the best rate, so the dashboard
        can say which half-hour the decision is aiming at.
        """
        # Build list of (slot_index, rate) for all slots that:
        # - Are in the future (or current slot)
        # - Are NOT in the planned export slots
        # - Are NOT reserved for a free-import session
        # - Are NOT planned EV-away slots
        # - Are before slot 47 (23:30-00:00, not available for export)
        unused_slot_rates = []
        free_import_slots = self._free_import_slots_today()
        away_slots = self._away_slots_today()

        for rate_data in self._today_rates():
            hour = rate_data['start'].hour
            slot_idx = hour * 2 + (1 if rate_data['start'].minute == 30 else 0)
            
            # Skip past slots
            if slot_idx < current_slot:
                continue

            # The car is not planned to be available for export.
            if slot_idx in away_slots:
                continue

            # A free-import slot cannot also be an export target.
            if slot_idx in free_import_slots:
                continue
            
            # Skip slot 47 (23:30-00:00)
            if slot_idx >= 47:
                continue
            
            # Skip slots we're already exporting in
            if slot_idx in self._planned_export_slots:
                continue
            
            rate_p = rate_data['rate']
            unused_slot_rates.append((slot_idx, rate_p))
        
        if not unused_slot_rates:
            return None, 0.0
        
        # Return the highest rate among unused slots (first slot on a tie).
        best_rate = max(r[1] for r in unused_slot_rates)
        best_slot = next(slot for slot, rate in unused_slot_rates if rate == best_rate)
        debug(f"IOCTGO_AGILEOUT: Best unused export rate: {best_rate:.1f}p/kWh")
        return best_slot, best_rate

    def _best_planned_export_slot_rate(
        self, current_slot: int
    ) -> tuple[Optional[int], float]:
        """Highest-rate planned export slot still to come, or ``(None, 0.0)``.

        A planned slot's revenue is already committed to the energy in the
        pack: the plan spends the pack's spare SoC on it.  A marginal kWh
        stored now is therefore sold in the best *unused* slot, which is what
        the storage decision compares against.

        This helper exists only to explain that.  Without it a no-store
        decision can look wrong: the best rate of the day is visible in the
        plan, yet the surplus is exported now, and the reason said "no future
        slot beats the current one".  The truthful reason is that the good
        slot is already taken.
        """
        planned = [
            (slot, self._current_export_rate_p(slot))
            for slot in self._planned_export_slots
            if current_slot <= slot < 47
        ]
        if not planned:
            return None, 0.0
        return max(planned, key=lambda item: item[1])

    def minimum_round_trip_saving_p(
        self, charge_price_p: float, round_trip_efficiency: float
    ) -> float:
        """Efficiency-adjusted break-even spread over the input price.

        This is not the displayed ``min gain``: the configured profit margin
        is the spread the policy requires, and it is what the dashboard and
        log report.  This helper answers a different question - how much the
        input price itself must rise to earn that margin *after* the
        round-trip loss.  A round trip turns 1 kWh of input into
        ``round_trip_efficiency`` kWh of output, so the break-even input price
        is ``charge_price / efficiency + margin`` and the required spread is::

            charge_price / efficiency + margin - charge_price

        For grid import at ``IMPORT_LOW`` and the ~0.833 grid round trip this
        is ~2.3p/kWh on the input price.  For free solar the input price is
        zero, so it collapses to the margin itself (~0.3p/kWh).  The tooltip
        uses these figures to show the loss component alongside the policy
        margin; control decisions apply the margin directly to the future
        price and never call this helper.
        """
        if round_trip_efficiency <= 0:
            return 0.0
        return (
            charge_price_p / round_trip_efficiency
            + self.MIN_PROFIT_MARGIN_P_PER_KWH
            - charge_price_p
        )

    def minimum_round_trip_saving_solar_p(self) -> float:
        """Minimum saving for free solar -> export, i.e. just the margin."""
        return self.minimum_round_trip_saving_p(
            0.0, self.solar_export_round_trip()
        )

    def minimum_round_trip_saving_grid_p(self) -> float:
        """Minimum saving for cheap grid import -> export."""
        return self.minimum_round_trip_saving_p(
            self._import_cheap_p(), self.BATTERY_ROUND_TRIP_EFFICIENCY
        )

    def charge_cap_percent(self, day_minute: Optional[int] = None) -> float:
        """Effective charge ceiling: the configured cap, hard-limited to 97%.

        Charging to 100% is hard on the pack and leaves no room for
        regenerative energy.  The config can lower the ceiling (for example
        ``max_charge_percent: 90``), but it cannot raise it above 97%.

        Cosy Octopus has an afternoon cheap window (13:00-16:00) that often
        coincides with solar.  ``solar_period_max_charge`` lowers the ceiling
        in that window only, so the afternoon grid charge leaves room for the
        sun.  It is deliberately a Cosy-only setting.
        """
        cap = self._evse_limits().effective_charge_cap(
            config.MAX_CHARGE_PERCENT
        )
        if (
            config.TARIFF_PRESET == "cosy"
            and day_minute is not None
            and 13 * 60 <= day_minute < 16 * 60
        ):
            cap = min(cap, config.SOLAR_PERIOD_MAX_CHARGE)
        return cap

    def buffer_charge_cap_percent(
        self, day_minute: Optional[int] = None
    ) -> float:
        """Routine charge ceiling, capped by the absolute charge cap."""
        return min(
            self.charge_cap_percent(day_minute),
            float(config.BUFFER_CEILING_SOC),
        )

    def bulk_charge_cap_percent(
        self, day_minute: Optional[int] = None
    ) -> float:
        """Planned bulk/priority charge ceiling."""
        return min(
            self.charge_cap_percent(day_minute),
            float(config.BULK_CEILING_SOC),
        )

    def solar_export_round_trip(self, harvest_current_a: float | None = None) -> float:
        """Round trip for solar harvest -> later export.

        The harvest current is the current the load-following loop will use,
        which depends on the solar surplus.  It is not fixed at 3 A: a 6 A
        harvest is 0.778 x 0.943 = 0.734, versus 0.547 at 3 A.
        """
        current = (
            self.SOLAR_CHARGE_REFERENCE_CURRENT
            if harvest_current_a is None
            else harvest_current_a
        )
        return self.EFFICIENCY_MODEL.round_trip_efficiency(
            current, self.EXPORT_REFERENCE_CURRENT
        )

    def _best_remaining_import_p(self) -> float:
        """Highest import price still ahead today, from the price source.

        This is the value of stored energy used for self-consumption.  It is
        not a forecast: it only reads the known prices for the remaining
        half-hours.  For Intelligent Octopus Go the highest remaining price is
        the standard rate, so this is unchanged.  For Cosy Octopus it is the
        peak rate while a peak window is still ahead.  For Agile import it is
        the highest fetched Agile price still ahead.
        """
        now = self.get_current_datetime()
        current_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        if self.dynamic_import:
            prices = [
                price
                for price in (
                    self.import_price_p(now.date(), slot)
                    for slot in range(current_slot, 48)
                )
                if price is not None
            ]
            if prices:
                return max(prices)
            return self._import_standard_p()
        table = self.resolved_price_table()
        if table is not None:
            prices = [
                table.import_price_with(
                    self._config_import_prices(), slot * 30
                )
                for slot in range(current_slot, 48)
            ]
            if prices:
                return max(prices)
        return self._import_standard_p()

    def self_use_value_threshold_p(
        self,
        harvest_current_a: float | None = None,
    ) -> float:
        """Value of solar stored for self-consumption, in p/kWh.

        Charge at the harvest current and discharge at ~3 A to cover the house
        base load, then compare the avoided import with the export rate forgone
        now.  The avoided import is the highest configured import price still
        ahead today, so a Cosy peak window is valued correctly without using a
        forecast.  At a 3 A harvest with the default 30p standard rate this is
        (30p - 0.3p margin) x 0.580 x 0.734 = 12.6p; at 6 A it is
        (30p - 0.3p) x 0.778 x 0.734 = 17.0p.
        Using the export current here (0.943 instead of 0.734) would overstate
        the value by ~28%.

        The minimum profit margin is subtracted from the avoided import price
        before the round trip, because the margin is required per kWh
        delivered to the house.
        """
        current = (
            self.SOLAR_CHARGE_REFERENCE_CURRENT
            if harvest_current_a is None
            else harvest_current_a
        )
        round_trip = self.EFFICIENCY_MODEL.round_trip_efficiency(
            current, self.SELF_USE_DISCHARGE_REFERENCE_CURRENT
        )
        return (
            self._best_remaining_import_p()
            - self.MIN_PROFIT_MARGIN_P_PER_KWH
        ) * round_trip

    def _minimum_harvest_charge_current_a(
        self,
        export_rate_p: float,
    ) -> Optional[float]:
        """Smallest measured charge current worth taking instead of exporting.

        The self-use branch is not filling the pack for a later sale; it is
        deciding whether to keep surplus solar for the house or sell it now at
        ``export_rate_p``.  Keeping it is worth it when the value delivered to
        the house, ``(IMPORT_HIGH - margin) × charge_eff(c) × discharge_eff``,
        beats the export price forgone.  Efficiency rises with current, so that
        condition is monotonic in ``c``: below some point the round-trip loss
        is too large, above it the solar is better kept.

        Returns the first measured point that clears the hurdle, or ``None``
        when even the best measured current does not.  ``None`` means the
        surplus should be exported now; the caller must then close the charge
        range rather than inherit a stale one.

        This is a *control* floor.  ``_estimate_solar_harvest_current()`` keeps
        the 3 A measured point because that is the efficiency at which a small
        charge would run, not the minimum worth bothering with.
        """
        for point in self.EFFICIENCY_MODEL.points:
            if (
                self.self_use_value_threshold_p(point.current_a)
                > export_rate_p
            ):
                return point.current_a
        return None

    def _best_self_use_value_p(self) -> tuple[float, float]:
        """Best self-use value over the measured points and its current.

        Used for the dashboard explanation when no charge current clears the
        current export price.
        """
        best = max(
            self.EFFICIENCY_MODEL.points,
            key=lambda point: self.self_use_value_threshold_p(point.current_a),
        )
        return (
            self.self_use_value_threshold_p(best.current_a),
            best.current_a,
        )

    def _minimum_store_harvest_current_a(
        self,
        future_rate_p: float,
        export_rate_p: float,
    ) -> Optional[float]:
        """Smallest measured current whose later sale beats exporting now.

        This mirrors the Tier 3 store test, so crossing it makes the
        controller switch from self-use to storing.  The discharge is costed
        at the export reference current, because the stored energy is sold to
        the grid rather than used at the house base load.
        """
        for point in self.EFFICIENCY_MODEL.points:
            adjusted = (
                future_rate_p - self.MIN_PROFIT_MARGIN_P_PER_KWH
            ) * self.solar_export_round_trip(point.current_a)
            if adjusted > export_rate_p:
                return point.current_a
        return None

    def _effective_charge_floor_a(
        self,
        export_rate_p: float,
        future_rate_p: Optional[float],
    ) -> tuple[Optional[float], Optional[float], Optional[float]]:
        """Charge onset for the no-store branch, and its two components.

        Charging becomes worthwhile when *either* keeping the solar for the
        house (self-use) or storing it for a later sale (Tier 3) beats the
        export price now.  The onset is therefore the lower of the two
        break-even currents.  Returning the components lets the dashboard
        explain which one is responsible.

        A store break-even below the current harvest cannot occur here: Tier 3
        would already have chosen to store, so this branch would not run.
        """
        self_use_floor = self._minimum_harvest_charge_current_a(export_rate_p)
        store_floor = (
            self._minimum_store_harvest_current_a(
                future_rate_p, export_rate_p
            )
            if future_rate_p is not None and future_rate_p > 0
            else None
        )
        candidates = [
            floor for floor in (self_use_floor, store_floor)
            if floor is not None
        ]
        return (
            min(candidates) if candidates else None,
            self_use_floor,
            store_floor,
        )

    def _solar_charge_floor_for_slot(
        self, current_slot: int
    ) -> tuple[float, float]:
        """Charge onset and activation for conservative/idle solar harvesting.

        Conservative, reserve and absolute-floor states stop discharge but
        still have to decide whether surplus solar is worth keeping.  They use
        the same break-even test as the normal self-use branch: the solar must
        be worth more kept for the house or a later sale than exported now.
        A zero floor means no measured current clears the live export price,
        so the charge range is closed and the surplus is sold instead.

        This replaces the old unconditional 3 A harvest, which could keep a
        trickle of solar at a poor round-trip efficiency while a high export
        price was available now.
        """
        export_rate_p = self._current_export_rate_p(current_slot)
        _, future_rate_p = self._get_best_unused_export_slot_rate(current_slot)
        floor_a, _, _ = self._effective_charge_floor_a(
            export_rate_p, future_rate_p
        )
        if floor_a is None:
            return 0.0, 0.0
        return float(floor_a), self._charge_activation_w_for_current(floor_a)

    def _live_voltage(self) -> float:
        """Measured grid voltage, or the configured nominal when unavailable."""
        power = self._read_power_snapshot()
        if not power:
            return float(config.WALLBOX_NOMINAL_VOLTAGE)
        try:
            voltage = float(
                power.get("voltage") or config.WALLBOX_NOMINAL_VOLTAGE
            )
        except (TypeError, ValueError):
            return float(config.WALLBOX_NOMINAL_VOLTAGE)
        return (
            voltage
            if voltage > 0
            else float(config.WALLBOX_NOMINAL_VOLTAGE)
        )

    def _charge_activation_w_for_current(self, current_a: float) -> float:
        """Surplus power at which charging at ``current_a`` should start.

        ``LOAD_FOLLOW_BIDIRECTIONAL`` treats the charge range minimum as a
        floor: if charging is active at all, a smaller surplus is topped up
        from the grid to reach it.  That is fine for the inherited 3 A floor
        (at most ~120 W of bias rounding), but a calculated 9 A floor would
        turn a 3 A surplus into a 9 A charge and import 6 A at the peak price.
        Those imported amps were never part of the self-use calculation, which
        prices the input at the export value it displaces.

        Gate on the floor's AC power instead, so the surplus must support the
        floor before charging starts.  The threshold is a current first:
        ``current_a × measured voltage``, so it stays at the intended current
        when the grid voltage moves.  The only import left is the half-amp
        bias rounding at the boundary.  A floor of zero disables charging.
        """
        return (
            0.0
            if current_a <= 0
            else float(current_a) * self._live_voltage()
        )

    def _solar_charge_floor_text(
        self,
        *,
        at_cap: bool = False,
        charge_min_a: float | None = None,
        activation_w: float | None = None,
    ) -> str:
        """One sentence describing what idle/conservative modes do with solar.

        Idle and conservative modes stop discharge but do not automatically
        accept every trickle of solar.  The charge path is armed at the
        break-even current for the live prices, or closed when exporting now
        is worth more.  The text is shared by the dashboard mode line, the
        explanation page and the export-plan rows so they cannot disagree.
        """
        cap = self.charge_cap_percent()
        if at_cap:
            return (
                f"The pack is at its {cap:.0f}% charge cap, so surplus solar "
                "is exported."
            )
        if charge_min_a is None:
            charge_min_a = float(self.SOLAR_CHARGE_REFERENCE_CURRENT)
        if activation_w is None:
            activation_w = self._charge_activation_w_for_current(charge_min_a)
        if charge_min_a <= 0:
            return (
                "No measured solar current is worth keeping at the current "
                "export price, so the surplus is sold instead of charging."
            )
        return (
            f"Below the {cap:.0f}% charge cap, surplus solar charges at "
            f"≥{charge_min_a:.0f} A (≈{activation_w:.0f} W), up to "
            f"{self.MAX_CHARGE_CURRENT:.0f} A."
        )

    def _read_power_snapshot(self) -> Optional[dict]:
        """Read the latest grid/EVSE channels, or ``None`` if unavailable.

        ``getHomeWatts()`` is ``ch1 - ch2`` (grid minus EVSE), so the house
        load without the EVSE is the baseline a no-storage system would show
        on the grid.  Its negative is the surplus available to the car.

        ``current_grid_power`` has already been normalised by
        :class:`EvseController` so that ch1 is the configured grid channel and
        ch2 the configured EVSE channel, whichever Shelly and channel those
        happen to be.
        """
        controller = getattr(self, "evseController", None)
        power = getattr(controller, "current_grid_power", None) if controller else None
        if power is None:
            return None

        try:
            grid_w = float(power.ch1Watts)
            evse_w = float(power.ch2Watts)
            baseline_w = grid_w - evse_w
            voltage = float(power.voltage) if power.voltage and power.voltage > 0 else float(config.WALLBOX_NOMINAL_VOLTAGE)
            soc = int(getattr(power, "soc", -1))
        except (AttributeError, TypeError, ValueError):
            return None

        return {
            "grid_w": grid_w,
            "evse_w": evse_w,
            "baseline_w": baseline_w,
            "surplus_w": -baseline_w,
            "voltage": voltage,
            "soc": soc,
        }

    def _bank_fallback_cost_per_dc_kwh(self) -> float:
        """Cost basis for stored energy with no recorded purchase price.

        At process start the pack may already hold charge bought before the
        ledger existed.  Rather than reporting free energy, assume it was
        bought at the off-peak rate, which is the most expensive way this
        system normally charges.  That keeps the saving conservative.
        """
        charge_efficiency = self.EFFICIENCY_MODEL.charge_efficiency(
            self.GRID_CHARGE_REFERENCE_CURRENT
        )
        return (self._import_cheap_p() / 100.0) / max(charge_efficiency, 1e-6)

    def dp_terminal_energy_value_p_per_kwh(self) -> float:
        """Value of energy left in the pack at the end of a DP horizon.

        The DP otherwise has no reason to fill the last cheap slots, because
        energy still in the pack after the final slot is free.  Valuing it at
        the cheap replacement cost per DC kWh, plus a small policy margin,
        makes charging at the cheap rate worthwhile without making charging at
        the standard or peak rate look attractive.
        """
        charge_efficiency = self.EFFICIENCY_MODEL.charge_efficiency(
            self.GRID_CHARGE_REFERENCE_CURRENT
        )
        replacement_p = self._import_cheap_p() / max(charge_efficiency, 1e-6)
        return replacement_p + max(
            0.05, self.MIN_PROFIT_MARGIN_P_PER_KWH
        )

    def _stored_cost_per_dc_kwh_p(self) -> float:
        """Average purchase cost of the energy in the pack, in p/kWh DC.

        This is the price paid per kWh actually stored in the pack (or the
        Agile export value forgone when it was stored).  The discharge
        threshold uses ``_delivered_cost_per_kwh_p()`` instead, which divides
        this by the measured discharge efficiency.  When the ledger has no
        basis (fresh process, or energy that predates it) this uses the
        off-peak purchase price, which keeps the estimate conservative.  A
        ledger smaller than ``MIN_LEDGER_BASIS_KWH`` is treated as noise
        rather than a price basis.
        """
        if self._bank_dc_kwh >= self.MIN_LEDGER_BASIS_KWH:
            return (self._bank_cost_gbp / self._bank_dc_kwh) * 100.0
        return self._bank_fallback_cost_per_dc_kwh() * 100.0

    def _delivered_cost_per_kwh_p(self, current_a: float | None = None) -> float:
        """Ledger cost per kWh delivered from the pack, in p/kWh.

        The delivered cost depends on the discharge current: the pack loses a
        larger share at low current, so the same stored energy costs more per
        kWh delivered at 3 A than at maximum current.  ``current_a`` defaults
        to ``MIN_DISCHARGE_CURRENT`` because the activation threshold is a
        decision to start at the minimum output.  Callers that describe a
        discharge at another current should pass it explicitly.
        """
        if current_a is None:
            current_a = float(self.MIN_DISCHARGE_CURRENT)
        discharge_efficiency = self.EFFICIENCY_MODEL.discharge_efficiency(
            current_a
        )
        return self._stored_cost_per_dc_kwh_p() / max(discharge_efficiency, 1e-6)

    def _delivered_cost_range_per_kwh_p(self) -> tuple[float, float]:
        """Lowest and highest delivered cost across the discharge range.

        The low end is at maximum discharge current (least loss after the
        pack); the high end is at the 3 A minimum (most loss).
        """
        min_current = self.MIN_DISCHARGE_CURRENT
        max_current = max(min_current, config.WALLBOX_MAX_DISCHARGE_CURRENT)
        return (
            self._delivered_cost_per_kwh_p(max_current),
            self._delivered_cost_per_kwh_p(min_current),
        )

    def _seed_bank_from_soc(self, soc_percent) -> None:
        """Value the charge already in the pack when the ledger is fresh.

        The ledger only sees energy that passes through the EVSE while the
        process is running.  After a restart the pack can hold a full charge
        bought before the ledger existed; without a seed, the first tiny
        sample booked afterwards would become the entire cost basis and a
        momentary positive reading at a high import price could disable
        discharge.  Value the existing DC energy at the same off-peak
        fallback used for unknown energy, so later purchases blend with it.
        """
        if self._bank_seeded:
            return
        try:
            soc = float(soc_percent)
        except (TypeError, ValueError):
            return
        if soc <= 0:
            # No usable reading yet: -1 means the measurement failed, and the
            # placeholder Power starts at 0.  Try again on a later cycle.
            return

        existing_dc_kwh = (soc / 100.0) * self.SOC_CAPACITY_KWH
        if existing_dc_kwh > 0:
            self._bank_dc_kwh += existing_dc_kwh
            self._bank_cost_gbp += (
                existing_dc_kwh * self._bank_fallback_cost_per_dc_kwh()
            )
        self._bank_seeded = True

    def _state_file_path(self) -> Optional[Path]:
        """Where this tariff's persistent state lives, or None to disable it."""
        if self._state_path_override is not None:
            return self._state_path_override
        if self.STATE_PATH is not None:
            return Path(self.STATE_PATH)
        return config.IOCTGO_AGILE_STATE_FILE

    def _persisted_state(self) -> dict:
        """The small amount of state worth carrying across a restart."""
        savings_day = self._savings_day
        dc_kwh = float(self._bank_dc_kwh)
        cost_gbp = float(self._bank_cost_gbp)
        saved_today = float(self._saved_today_gbp)
        if not math.isfinite(dc_kwh) or dc_kwh < 0:
            dc_kwh = 0.0
        if not math.isfinite(cost_gbp) or cost_gbp < 0:
            cost_gbp = 0.0
        if not math.isfinite(saved_today):
            saved_today = 0.0
        exported_slots = []
        for slot in self._exported_slots:
            try:
                value = int(slot)
            except (TypeError, ValueError):
                continue
            if 0 <= value < 48:
                exported_slots.append(value)
        saved_by_slot = []
        for value in self._saved_by_slot_gbp[:48]:
            try:
                number = float(value)
            except (TypeError, ValueError):
                number = 0.0
            if not math.isfinite(number):
                number = 0.0
            saved_by_slot.append(number)
        saved_by_slot.extend([0.0] * (48 - len(saved_by_slot)))
        total_by_slot = sum(saved_by_slot)
        if saved_today == 0.0:
            saved_by_slot = [0.0] * 48
        elif not math.isclose(total_by_slot, saved_today, abs_tol=1e-9):
            # Keep the persisted invariant even if the array was damaged or
            # came from an older file.  Attribute the residual to the last
            # slot that already holds a saving, or to the current slot.
            target = next(
                (i for i in range(47, -1, -1) if saved_by_slot[i] != 0.0),
                None,
            )
            if target is None:
                now = self.get_current_datetime()
                target = now.hour * 2 + (1 if now.minute >= 30 else 0)
            saved_by_slot[target] += saved_today - total_by_slot
        reported_soc = None
        if self._last_reported_soc is not None:
            try:
                value = float(self._last_reported_soc)
                if math.isfinite(value) and 0.0 <= value <= 100.0:
                    reported_soc = value
            except (TypeError, ValueError):
                pass
        return {
            "version": self.STATE_VERSION,
            "saved_at": self.get_current_datetime().isoformat(),
            "vehicle_id": self.VEHICLE_ID,
            "soc_capacity_kwh": float(self.SOC_CAPACITY_KWH),
            "reported_soc_percent": reported_soc,
            "ledger": {
                "dc_kwh": dc_kwh,
                "cost_gbp": cost_gbp,
                "seeded": bool(self._bank_seeded),
            },
            "savings": {
                "day": savings_day.isoformat() if savings_day else None,
                "saved_today_gbp": saved_today,
                "saved_by_slot_gbp": saved_by_slot,
            },
            "exported_slots": sorted(set(exported_slots)),
            "soc_estimator": (
                self._soc_estimator.as_dict()
                if self._soc_estimator is not None
                else None
            ),
        }

    def save_state(self) -> bool:
        """Write the ledger and daily saving to disk.

        Called when the tariff is switched away from and on a clean shutdown.
        A failed write must never take the controller down, so errors are
        logged and the in-memory state is left untouched.
        """
        path = self._state_file_path()
        if path is None:
            return False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(
                json.dumps(self._persisted_state(), indent=2) + "\n"
            )
            temporary.replace(path)
            debug(
                f"IOCTGO_AGILEOUT: Saved tariff state to {path} "
                f"(ledger {self._bank_dc_kwh:.2f} kWh, "
                f"saved today £{self._saved_today_gbp:.4f})"
            )
            return True
        except (OSError, TypeError, ValueError) as exc:
            error(f"IOCTGO_AGILEOUT: Failed to save tariff state: {exc}")
            return False

    def _load_persisted_state(self) -> None:
        """Restore the ledger and today's saving, if a valid file exists.

        Only the ledger day's saving is kept.  A file from an earlier day
        restores the ledger (which deliberately carries over midnight) but
        starts today's saving at zero, matching ``_accumulate_daily_savings``.
        """
        path = self._state_file_path()
        if path is None or not path.exists():
            return

        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            warning(
                f"IOCTGO_AGILEOUT: Ignoring unreadable tariff state at "
                f"{path}: {exc}"
            )
            return
        if not isinstance(data, dict):
            warning(
                f"IOCTGO_AGILEOUT: Ignoring tariff state at {path}: "
                "not a JSON object"
            )
            return

        ledger = data.get("ledger")
        if not isinstance(ledger, dict):
            ledger = {}
        ledger_usable = True
        try:
            dc_kwh = float(ledger.get("dc_kwh", 0.0))
            cost_gbp = float(ledger.get("cost_gbp", 0.0))
        except (TypeError, ValueError):
            warning(
                f"IOCTGO_AGILEOUT: Ignoring invalid ledger in {path}; "
                "using the off-peak fallback"
            )
            dc_kwh = 0.0
            cost_gbp = 0.0
            ledger_usable = False
        if not math.isfinite(dc_kwh) or dc_kwh < 0:
            dc_kwh = 0.0
            ledger_usable = False
        if not math.isfinite(cost_gbp) or cost_gbp < 0:
            cost_gbp = 0.0
            ledger_usable = False

        self._bank_dc_kwh = dc_kwh
        self._bank_cost_gbp = cost_gbp
        # An unusable ledger must not claim the pack has already been valued,
        # otherwise the startup SoC seed would be skipped and the fallback
        # price would never be applied.
        self._bank_seeded = bool(
            ledger.get("seeded", False)
        ) and ledger_usable

        today = self.get_current_datetime().date()
        savings = data.get("savings")
        if not isinstance(savings, dict):
            savings = {}
        saved_day = None
        raw_day = savings.get("day")
        if isinstance(raw_day, str):
            try:
                saved_day = date.fromisoformat(raw_day)
            except ValueError:
                saved_day = None
        try:
            saved_today = float(savings.get("saved_today_gbp", 0.0))
        except (TypeError, ValueError):
            saved_today = 0.0
        if not math.isfinite(saved_today):
            saved_today = 0.0

        same_day = saved_day == today
        self._savings_day = today
        self._saved_today_gbp = saved_today if same_day else 0.0

        self._saved_by_slot_gbp = [0.0] * 48
        if same_day and self._saved_today_gbp != 0.0:
            raw_by_slot = savings.get("saved_by_slot_gbp")
            restored_by_slot = []
            if isinstance(raw_by_slot, (list, tuple)) and len(raw_by_slot) == 48:
                for raw_value in raw_by_slot:
                    try:
                        value = float(raw_value)
                    except (TypeError, ValueError):
                        value = 0.0
                    restored_by_slot.append(value if math.isfinite(value) else 0.0)
            if restored_by_slot and math.isclose(
                sum(restored_by_slot), self._saved_today_gbp, abs_tol=1e-9
            ):
                self._saved_by_slot_gbp = restored_by_slot
            else:
                # An older state file (or a damaged array) has a daily total
                # but no trustworthy split.  Keep the invariant that the
                # slots sum to the total by putting the remainder in the most
                # recent slot we can identify.
                slot = 0
                saved_at = data.get("saved_at")
                if isinstance(saved_at, str):
                    try:
                        stamp = datetime.fromisoformat(saved_at)
                    except ValueError:
                        stamp = None
                    if stamp is not None and stamp.date() == today:
                        slot = stamp.hour * 2 + (1 if stamp.minute >= 30 else 0)
                self._saved_by_slot_gbp[min(slot, 47)] = self._saved_today_gbp

        restored_slots = []
        if same_day:
            raw_slots = data.get("exported_slots")
            if not isinstance(raw_slots, (list, tuple, set)):
                raw_slots = []
            for raw_slot in raw_slots:
                try:
                    slot = int(raw_slot)
                except (TypeError, ValueError):
                    continue
                if 0 <= slot < 48:
                    restored_slots.append(slot)
        self._exported_slots = sorted(set(restored_slots))

        # The gap while the tariff was inactive must not be charged to the
        # first control cycle as if it had just happened.
        self._savings_last_time = None
        self._savings_last_baseline_w = 0.0
        self._savings_last_evse_w = 0.0
        self._savings_rate_history.clear()
        self._savings_rate_gbp_per_hour = 0.0
        self._ledger_direction = 0
        self._ledger_settle_until = None

        # Only a quick restart can safely reuse the previous run's SoC state.
        # A stale estimate (or a different vehicle/capacity) is discarded and
        # seeded from the first fresh report as before.
        self._soc_estimator = None
        self._last_reported_soc = None
        self._last_estimator_at = None
        self._last_soc_history_slot = -1
        self._restore_recent_soc(data)

        info(
            f"IOCTGO_AGILEOUT: Restored tariff state from {path} "
            f"(ledger {self._bank_dc_kwh:.2f} kWh, "
            f"saved today £{self._saved_today_gbp:.4f})"
        )

    def _restore_recent_soc(self, data: dict) -> bool:
        """Restore the Kalman estimator and reported SoC on a quick restart."""
        payload = data.get("soc_estimator")
        if not isinstance(payload, dict):
            return False
        saved_text = data.get("saved_at")
        if not isinstance(saved_text, str):
            return False
        try:
            saved_at = datetime.fromisoformat(saved_text)
            now = self.get_current_datetime()
            age_s = (now - saved_at).total_seconds()
        except (TypeError, ValueError):
            return False
        if (
            not math.isfinite(age_s)
            or age_s < 0.0
            or age_s > self.SOC_RESTORE_MAX_AGE_SECONDS
        ):
            return False
        saved_vehicle = data.get("vehicle_id")
        if (
            saved_vehicle is not None
            and str(saved_vehicle) != self.VEHICLE_ID
        ):
            return False
        raw_capacity = data.get("soc_capacity_kwh")
        if raw_capacity is not None:
            try:
                saved_capacity = float(raw_capacity)
            except (TypeError, ValueError):
                return False
            if (
                not math.isfinite(saved_capacity)
                or not math.isclose(
                    saved_capacity,
                    float(self.SOC_CAPACITY_KWH),
                    rel_tol=1e-6,
                    abs_tol=1e-6,
                )
            ):
                return False
        try:
            soc_value = float(payload.get("soc_percent"))
            variance = float(payload.get("variance", 0.0))
        except (TypeError, ValueError):
            return False
        if (
            not math.isfinite(soc_value)
            or not 0.0 <= soc_value <= 100.0
            or not math.isfinite(variance)
            or variance < 0.0
        ):
            return False
        try:
            estimator = SocEstimator.from_dict(
                payload, capacity_kwh=self.SOC_CAPACITY_KWH
            )
        except (TypeError, ValueError):
            return False
        reported = None
        for candidate in (
            data.get("reported_soc_percent"),
            estimator.state.last_reported_soc,
        ):
            if candidate is None:
                continue
            try:
                value = float(candidate)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and 0.0 <= value <= 100.0:
                reported = value
                break
        if reported is not None and estimator.state.last_reported_soc is None:
            estimator.state.last_reported_soc = reported
        self._soc_estimator = estimator
        self._last_reported_soc = reported
        # Start integrating from the restart time, not across the offline gap.
        self._last_estimator_at = now
        self._last_soc_history_slot = -1
        info(
            "IOCTGO_AGILEOUT: Restored recent SoC estimate "
            f"{estimator.soc_percent:.2f}%"
            + (
                f" (reported {reported:.1f}%)"
                if reported is not None
                else ""
            )
            + f" saved {age_s:.1f}s ago"
        )
        return True

    @classmethod
    def _ledger_direction_for(cls, evse_w: float) -> int:
        """Classify the EVSE power flow, ignoring near-zero idle noise."""
        if evse_w > cls.LEDGER_DIRECTION_DEADBAND_W:
            return 1
        if evse_w < -cls.LEDGER_DIRECTION_DEADBAND_W:
            return -1
        return 0

    def _update_ledger_settle(self, now: datetime, direction: int) -> None:
        """Start a settling window when the power flow changes direction.

        The Wallbox draws power while it starts or stops, and that draw has no
        useful price.  A transition from idle or to idle opens a window for
        the corresponding delay from ``wallbox_thread.py``.  A transition
        inside an existing window is the startup transient itself (for
        example the brief import before a discharge begins), so it updates the
        direction without extending the window.  Magnitude changes within one
        direction do not open a window at all.
        """
        previous = self._ledger_direction
        if direction == previous:
            return
        self._ledger_direction = direction

        if self._ledger_settle_until is not None and now < self._ledger_settle_until:
            return

        if previous == 0:
            seconds = self.LEDGER_STARTUP_SETTLE_SECONDS
            label = "startup"
        elif direction == 0:
            seconds = self.LEDGER_SHUTDOWN_SETTLE_SECONDS
            label = "shutdown"
        else:
            seconds = self.LEDGER_STARTUP_SETTLE_SECONDS
            label = "reversal"

        self._ledger_settle_until = now + timedelta(seconds=seconds)
        debug(
            f"IOCTGO_AGILEOUT: Ledger settling for {seconds:.1f}s after "
            f"EVSE {label}"
        )

    def _best_alternative_export_rate(
        self,
        current_slot: int,
        *,
        planned_slots: list[int] | set[int] | None = None,
    ) -> float:
        """Best price a marginal stored kWh could still earn elsewhere.

        Planned export slots are already committed to the energy in the pack,
        so the small extra SoC that aggressive load-following would spend
        cannot displace them.  The alternative is therefore the best future
        slot that the plan has *not* claimed.  When no such slot exists the
        marginal energy has no better sale, so the alternative is 0p and the
        ledger cost sets the hurdle.

        The plan is current information, not a forecast: it is rebuilt from
        today's known Agile prices and the live SoC.
        """
        if planned_slots is None:
            actions = self._planned_slot_actions
            if actions:
                planned = {
                    slot
                    for slot, action in actions.items()
                    if action in ("export", "aggressive")
                }
            else:
                planned = set(self._planned_export_slots)
        else:
            planned = set(planned_slots)

        free_import_slots = self._free_import_slots_today()
        grid_support_slots = self._grid_support_slots_today()
        away_slots = self._away_slots_today()
        min_export_rate_p = self.export_min_rate_p()
        best = 0.0
        for rate_data in self._today_rates():
            slot = rate_data['start'].hour * 2 + (
                1 if rate_data['start'].minute == 30 else 0
            )
            if slot <= current_slot or slot >= 47:
                continue
            if slot in planned:
                continue
            if slot in free_import_slots or slot in away_slots:
                continue
            if slot in grid_support_slots:
                continue
            if self.is_off_peak(slot * SLOT_MINUTES):
                continue
            rate_p = float(rate_data['rate'])
            if rate_p < min_export_rate_p:
                continue
            best = max(best, rate_p)
        return best

    def _aggressive_energy_dc_cost_p(self, alternative_rate_p: float) -> float:
        """Value of one stored DC kWh: ledger cost or export alternative.

        The alternative is converted from p/kWh AC to p/kWh DC with the
        measured export efficiency, so the gate compares like with like.
        """
        alternative_value_p = (
            max(0.0, float(alternative_rate_p))
            * self.export_discharge_efficiency()
        )
        return max(
            self._stored_cost_per_dc_kwh_p(),
            alternative_value_p,
        )

    def _aggressive_activation_scan(
        self,
        export_rate_p: float,
        *,
        import_rate_p: float,
        alternative_rate_p: float,
        voltage: float | None,
        floor_current_a: float | None = None,
        planned_exports: Optional[
            Iterable[tuple[float, float]]
        ] = None,
        margin_p: Optional[float] = None,
    ) -> tuple[float, float, float]:
        """Scan house load for the first economic aggressive discharge.

        The Wallbox current is quantised to whole amps and the +0.5 A bias
        means the actual current rises with the load.  Discharge efficiency
        improves with current, so a single break-even evaluated at 3 A can
        miss a load that only pays at 4 A or 5 A.  This scan evaluates the
        integer current the Wallbox would actually choose at each load.

        A stored DC kWh is valued at the higher of its ledger cost and the
        best alternative export price, then converted to a delivered cost at
        the current being evaluated and increased by the profit margin.

        Returns ``(activation_w, hurdle_p, current_a)``.  ``hurdle_p`` is the
        delivered cost at the activation current, or at the minimum current
        when no load is economic.
        """
        volts = 240.0 if voltage is None or voltage <= 0 else float(voltage)
        min_current = max(1.0, float(self.MIN_DISCHARGE_CURRENT))
        if floor_current_a is not None:
            min_current = max(min_current, float(floor_current_a))
        max_current = float(config.WALLBOX_MAX_DISCHARGE_CURRENT)
        if min_current > max_current:
            return (
                float(self.NEVER_DISCHARGE_ACTIVATION_W),
                0.0,
                min_current,
            )
        energy_dc_p = self._aggressive_energy_dc_cost_p(alternative_rate_p)
        planned = list(planned_exports or ())
        margin_p = (
            self.MIN_PROFIT_MARGIN_P_PER_KWH
            if margin_p is None
            else float(margin_p)
        )
        min_hurdle_p = 0.0
        max_load_w = int(math.floor(max_current * volts))

        for load_w in range(0, max_load_w + 1):
            biased_current = (
                load_w / volts + self.AGGRESSIVE_DISCHARGE_BIAS_A
            )
            current_a = float(
                round(
                    max(
                        min_current,
                        min(biased_current, max_current),
                    )
                )
            )
            current_a = max(min_current, min(current_a, max_current))
            output_w = current_a * volts
            efficiency = self.EFFICIENCY_MODEL.discharge_efficiency(
                current_a
            )
            current_energy_kwh = output_w * 0.5 / 1000.0
            marginal_p = (
                energy_weighted_export_price(
                    planned, current_energy_kwh
                )
                if planned
                else None
            )
            hurdle_energy_dc_p = (
                self._aggressive_energy_dc_cost_p(marginal_p)
                if marginal_p is not None
                else energy_dc_p
            )
            hurdle_p = (
                hurdle_energy_dc_p / max(efficiency, 1e-6) + margin_p
            )
            if load_w == 0:
                min_hurdle_p = hurdle_p

            revenue_p = (
                min(load_w, output_w) * import_rate_p
                + max(0.0, output_w - load_w) * export_rate_p
            )
            if revenue_p >= output_w * hurdle_p:
                return float(load_w), hurdle_p, current_a

        return (
            float(self.NEVER_DISCHARGE_ACTIVATION_W),
            min_hurdle_p,
            min_current,
        )

    def discharge_activation_threshold_w(
        self,
        export_rate_p: float,
        *,
        import_rate_p: float | None = None,
        aggressive: bool = True,
        voltage: float | None = None,
        alternative_rate_p: float | None = None,
        floor_current_a: float | None = None,
        planned_exports: Optional[
            Iterable[tuple[float, float]]
        ] = None,
        margin_p: Optional[float] = None,
    ) -> float:
        """Smallest house import at which discharging still makes money.

        A load-following discharge cannot follow a small house load: the
        Wallbox cannot go below ``MIN_DISCHARGE_CURRENT`` (~720 W).  Starting
        for a 30 W base load therefore sends the other ~690 W to the grid at
        the prevailing export price, which can cost more than the import it
        avoids.  This threshold is the break-even load.

        **Aggressive mode** scans the load and evaluates the integer current
        the Wallbox would actually pick at each point.  A stored kWh is valued
        at the higher of its ledger cost and the best *uncommitted* export
        price, so energy is not spent now if a better unreserved slot could
        need it.  The scan naturally covers the 4 A/5 A case where higher
        discharge efficiency makes a load economic that 3 A could not repay.

        **Conservative mode** deliberately never exports at activation, so it
        keeps the closed-form break-even evaluated at the minimum output and
        floors the result at ``P_min``.  One hour at ``P_min`` serving a load
        ``L < P_min`` earns ``L * P_import + (P_min - L) * P_export`` and
        costs ``P_min * H`` with the ledger's delivered cost plus margin::

            G* = P_min * (H - P_export) / (P_import - P_export)

        * ``H >= P_import``: even a load equal to ``P_min`` cannot repay the
          stored energy, so never start (the export planner handles any
          profitable export separately).
        * ``P_export >= H``: the forced export alone clears the hurdle, so
          any import justifies a start (0 W).

        **Hybrid floor** (``floor_current_a``) uses the floor output instead
        of the 3 A minimum.  The conservative form is deliberately *not*
        floored at the floor power: the controller may start the floor even
        when the house load is below it if the export price covers the stored
        energy.  That is the intended "stay at the floor" behaviour.

        Args:
            export_rate_p: Export price that the forced excess would earn.
            import_rate_p: Import price the discharge avoids.  Defaults to
                the peak rate, because discharge decisions happen outside
                off-peak charging.
            aggressive: True for the +0.5 A bias strategy, False for the
                -0.5 A conservative strategy.
            voltage: Live grid voltage in volts.  Defaults to 240 V.
            alternative_rate_p: Best alternative export price for the stored
                energy in an uncommitted slot.  Defaults to 0p, meaning the
                marginal energy has no better sale than the ledger value.
            floor_current_a: Optional discharge floor for a hybrid follow
                arc.  ``None`` keeps the normal minimum-current behaviour.
        """
        import_p = (
            self._import_standard_p() if import_rate_p is None else import_rate_p
        )
        volts = 240.0 if voltage is None or voltage <= 0 else voltage

        if aggressive:
            threshold_w, _, _ = self._aggressive_activation_scan(
                export_rate_p,
                import_rate_p=import_p,
                alternative_rate_p=(
                    0.0
                    if alternative_rate_p is None
                    else alternative_rate_p
                ),
                voltage=volts,
                floor_current_a=floor_current_a,
                planned_exports=planned_exports,
                margin_p=margin_p,
            )
            return threshold_w

        # Conservative mode: the closed form uses the floor output.  Without
        # a hybrid floor it is floored at the minimum output so activation
        # never forces an export; with a hybrid floor it may start below the
        # floor power when the export price covers the stored energy.
        p_min_w = max(0.0, self.MIN_DISCHARGE_CURRENT) * volts
        if floor_current_a is not None:
            p_min_w = max(p_min_w, float(floor_current_a) * volts)
        marginal_p = (
            energy_weighted_export_price(
                planned_exports, p_min_w * 0.5 / 1000.0
            )
            if planned_exports
            else None
        )
        future_rate_p = (
            marginal_p
            if marginal_p is not None
            else alternative_rate_p
        )
        future_p = (
            max(0.0, float(future_rate_p or 0.0))
            * self.export_discharge_efficiency()
        )
        margin = (
            self.MIN_PROFIT_MARGIN_P_PER_KWH
            if margin_p is None
            else float(margin_p)
        )
        hurdle_p = max(
            self._delivered_cost_per_kwh_p(
                None if floor_current_a is None else float(floor_current_a)
            )
            + margin,
            future_p,
        )

        if hurdle_p >= import_p:
            return self.NEVER_DISCHARGE_ACTIVATION_W
        if export_rate_p >= hurdle_p:
            return 0.0

        spread_p = import_p - export_rate_p
        if p_min_w <= 0 or spread_p <= 0:
            return self.NEVER_DISCHARGE_ACTIVATION_W

        clamped_break_even_w = p_min_w * (hurdle_p - export_rate_p) / spread_p
        if floor_current_a is None:
            return round(max(clamped_break_even_w, p_min_w))
        return round(max(clamped_break_even_w, 0.0))

    def _slot_start_datetime(self, day_minute: int) -> datetime:
        """Start of the half-hour slot containing *day_minute* today."""
        midnight = datetime.combine(self.get_current_datetime().date(), time())
        return midnight + timedelta(minutes=SLOT_MINUTES * (day_minute // SLOT_MINUTES))

    def _session_at(self, when: datetime):
        """Session covering *when*, or ``None`` when no store is configured."""
        store = getattr(self, "session_store", None)
        return store.active(when) if store is not None else None

    def _free_import_slots_today(self) -> set[int]:
        """Today's slots whose import price is 0p under a free session."""
        store = getattr(self, "session_store", None)
        if store is None:
            return set()
        return store.free_import_slots(self.get_current_datetime().date())

    def _grid_support_slots_today(self) -> set[int]:
        """Today's slots covered by a grid-support session."""
        store = getattr(self, "session_store", None)
        if store is None:
            return set()
        return store.slots_for_kind(
            self.get_current_datetime().date(), GRID_SUPPORT
        )

    def _away_slots_today(self) -> set[int]:
        """Today's slots the EV is planned to be away for."""
        store = getattr(self, "session_store", None)
        if store is None:
            return set()
        return store.away_slots(self.get_current_datetime().date())

    def _away_loss_by_slot_today(self) -> dict[int, float]:
        """Expected SoC loss for each away slot today, in percentage points.

        The trip's total estimated energy is spread evenly across the away
        slots.  The exact position within the window does not change the
        return SoC, but spreading it keeps the 23:30 projection sensible when
        a trip spans that time.
        """
        store = getattr(self, "session_store", None)
        if store is None:
            return {}
        day = self.get_current_datetime().date()
        losses: dict[int, float] = {}
        for session in store.sessions:
            if session.kind != EV_AWAY or not session.enabled:
                continue
            loss = session.slot_soc_loss_percent(self.SOC_CAPACITY_KWH)
            if loss <= 0:
                continue
            for slot in session.slot_indices(day):
                losses[slot] = loss
        return losses

    def _current_import_rate_p(self, day_minute: int) -> float:
        """Import price in force at *day_minute*, in p/kWh.

        A ``free_import`` session overrides the normal high/low band to 0p.
        The ledger and the decision logic both call this, so the booked cost
        and the control decision cannot disagree about a free window.
        """
        session = self._session_at(self._slot_start_datetime(day_minute))
        if session is not None and session.kind == FREE_IMPORT:
            return 0.0
        if self.dynamic_import:
            price = self.import_price_p(
                self.get_current_datetime().date(), day_minute // 30
            )
            return (
                self._import_standard_p()
                if price is None
                else float(price)
            )
        table = self.resolved_price_table()
        if table is not None:
            return table.import_price_with(
                self._config_import_prices(), day_minute
            )
        return (
            self._import_cheap_p()
            if self.is_off_peak(day_minute)
            else self._import_standard_p()
        )

    @staticmethod
    def _discharge_is_active(state) -> bool:
        """True when the Wallbox is already discharging."""
        current = getattr(state, "current", 0) or 0
        if current < 0:
            return True
        power = getattr(state, "power_watts", 0) or 0
        return power < -100.0

    def _current_discharge_activation_w(
        self,
        current_slot: int,
        day_minute: int,
        *,
        aggressive: bool,
        discharge_on: bool = False,
    ) -> float:
        """Discharge activation for the live prices and stored-energy cost.

        Aggressive load-following values the stored energy at its
        energy-weighted marginal planned export, so a small action only has to
        beat the worst planned slot while a larger action reaches the next
        one.  Conservative coverage keeps the ledger's delivered-cost hurdle.

        A planned aggressive slot reuses the gate the planner recorded, so the
        threshold the plan explains and the threshold the Wallbox receives
        cannot drift apart inside the slot.

        Start/stop hysteresis: the normal threshold includes the configured
        profit margin.  Once the Wallbox is already discharging, the gate is
        recomputed with a zero margin, so it keeps running until the trade
        merely breaks even rather than chattering around the margin.
        """
        margin_p = 0.0 if discharge_on else None
        gate = (
            self._aggressive_slot_gates.get(current_slot)
            if aggressive
            else None
        )
        if aggressive and gate is not None and not discharge_on:
            return gate["activation_w"]
        power = self._read_power_snapshot()
        voltage = (
            float(power["voltage"])
            if power and power.get("voltage")
            else self._live_voltage()
        )
        threshold = self.discharge_activation_threshold_w(
            self._current_export_rate_p(current_slot),
            import_rate_p=self._current_import_rate_p(day_minute),
            aggressive=aggressive,
            voltage=voltage,
            alternative_rate_p=self._worst_planned_export_price(
                current_slot
            ),
            margin_p=margin_p,
        )
        if aggressive and discharge_on and gate is not None:
            # Never make the gate harder once the discharge is running.
            return min(float(gate["activation_w"]), threshold)
        return threshold

    @classmethod
    def _activation_note(cls, activation_w: float) -> str:
        """One-sentence explanation of a discharge activation threshold."""
        if activation_w >= cls.NEVER_DISCHARGE_ACTIVATION_W:
            return (
                "will not run: even the lowest output cannot repay the stored "
                "energy's best alternative use"
            )
        if activation_w <= 0:
            return (
                "starts on any import: export covers the stored-energy hurdle"
            )
        return (
            f"starts at {activation_w:.0f} W import: below that the "
            "forced output would export more than it saves"
        )

    @classmethod
    def _activation_explanation(cls, activation_w: float) -> str:
        """Short dashboard sentence explaining the aggressive trigger."""
        if activation_w >= cls.NEVER_DISCHARGE_ACTIVATION_W:
            return (
                "Discharge is disabled because stored energy is worth more in "
                "its best alternative use than the import it avoids."
            )
        if activation_w <= 0:
            return (
                "Any import starts discharge because the export alone clears "
                "the stored cost."
            )
        return (
            f"Discharge starts at ≥{activation_w:.0f} W house import; below "
            "that the forced output would export more than it saves."
        )

    def _aggressive_slot_gate(
        self,
        slot: int,
        *,
        planned_slots: list[int] | set[int] | None = None,
    ) -> dict:
        """Break-even house load for aggressive load-following in *slot*.

        The planner does not forecast the house load, so an aggressive slot
        is a *conditional* action: the live controller only starts the
        discharge once the house import reaches this break-even.  Evaluating
        the gate at the slot's own prices keeps the plan and the control loop
        from disagreeing about whether the slot is worthwhile.

        The stored energy is valued at the higher of its ledger cost and the
        worst *planned* export price.  A planned sale is the marginal use of
        the energy; an unplanned higher-priced slot is not, because the plan
        does not intend to reach it.  The 20-second control tick consumes far
        less than one export slot, so the current action only needs to beat
        that worst planned slot.  The scan evaluates the integer current the
        Wallbox would actually choose, so the 4 A/5 A efficiency step is
        included.  The export price and the live voltage come from the same
        helpers the control loop uses.
        """
        power = self._read_power_snapshot()
        voltage = power["voltage"] if power else None
        export_rate_p = self._current_export_rate_p(slot)
        import_rate_p = self._current_import_rate_p(slot * SLOT_MINUTES)
        alternative_rate_p = self._worst_planned_export_price(
            slot, planned_slots
        )
        (
            activation_w,
            hurdle_p,
            activation_current_a,
        ) = self._aggressive_activation_scan(
            export_rate_p,
            import_rate_p=import_rate_p,
            alternative_rate_p=alternative_rate_p,
            voltage=voltage,
        )
        return {
            "slot": slot,
            "activation_w": activation_w,
            "hurdle_p": hurdle_p,
            "activation_current_a": activation_current_a,
            "alternative_rate_p": alternative_rate_p,
            "export_rate_p": export_rate_p,
            "import_rate_p": import_rate_p,
            "voltage_v": voltage,
            "note": self._activation_note(activation_w),
            "explanation": self._activation_explanation(activation_w),
        }

    def _record_savings_rate(self, now: datetime) -> None:
        """Update the recent rate of change of the saved-today total.

        A short window keeps the figure responsive while smoothing the
        control-cycle noise.  The dashboard reads only the resulting float,
        so the deque is confined to the control thread.
        """
        history = self._savings_rate_history
        history.append((now, self._saved_today_gbp))
        cutoff = now - timedelta(seconds=self.SAVINGS_RATE_WINDOW_SECONDS)
        while len(history) > 1 and history[0][0] < cutoff:
            history.popleft()

        if len(history) < 2:
            self._savings_rate_gbp_per_hour = 0.0
            return

        start_time, start_value = history[0]
        elapsed_hours = (now - start_time).total_seconds() / 3600.0
        if elapsed_hours <= 0:
            self._savings_rate_gbp_per_hour = 0.0
            return

        self._savings_rate_gbp_per_hour = (
            self._saved_today_gbp - start_value
        ) / elapsed_hours

    def _accumulate_daily_savings(self) -> None:
        """Accumulate the money saved today by cycling stored energy.

        Each interval is priced against what would have happened without the
        EVSE/battery:

        * **Charging** puts energy into the ledger at the price paid.  Grid
          energy costs the current import rate; surplus solar is capped at the
          live surplus and costed at the current Agile export price, because
          exporting it was the alternative.  No saving is booked yet.
        * **Discharging** releases the ledger.  Energy that offsets house
          import earns the current import rate; anything beyond the house load
          earns the Agile export rate.  The saving is that avoided value minus
          the ledger cost of the energy released.

        So an off-peak charge at 7.62p followed by a daytime discharge that
        displaces 32.26p import books ``32.26p − 7.62p / η_rt`` per kWh
        delivered.  The round-trip loss is included because the ledger holds
        DC-side energy and the discharge is divided by its measured discharge
        efficiency.  Resets the daily total at midnight; the ledger persists,
        so energy bought yesterday is priced correctly when it is used today.

        This is a counterfactual cash-flow measure, not a capital-cost one.
        Solar is costed at the export revenue it displaced, so at a 0p export
        price it enters free and a later 0p export books nothing.  A negative
        figure therefore means either bought energy was sold for less than it
        cost, or stored solar was sold for less than the export it displaced —
        forgone revenue, not a running cost.
        """
        now = self.get_current_datetime()
        today = now.date()
        if self._savings_day != today:
            self._savings_day = today
            self._saved_today_gbp = 0.0
            self._saved_by_slot_gbp = [0.0] * 48
            self._savings_last_time = None
            self._savings_last_baseline_w = 0.0
            self._savings_last_evse_w = 0.0
            self._savings_rate_history.clear()
            self._savings_rate_gbp_per_hour = 0.0

        power = self._read_power_snapshot()
        if power is None:
            self._record_savings_rate(now)
            return

        # Value the charge that predates this process before booking anything,
        # so a small sample cannot become the whole cost basis.
        self._seed_bank_from_soc(power.get("soc"))

        direction = self._ledger_direction_for(power["evse_w"])
        self._update_ledger_settle(now, direction)

        if self._savings_last_time is None:
            self._savings_last_time = now
            self._savings_last_baseline_w = power["baseline_w"]
            self._savings_last_evse_w = power["evse_w"]
            self._record_savings_rate(now)
            return

        elapsed = (now - self._savings_last_time).total_seconds()
        if elapsed <= 0:
            return

        # The Wallbox is still powering up or down: discard this interval
        # rather than booking its ~200 W transient at the import price.  Keep
        # the baseline current so the first post-settle interval is correct.
        if (
            self._ledger_settle_until is not None
            and now < self._ledger_settle_until
        ):
            self._savings_last_time = now
            self._savings_last_baseline_w = power["baseline_w"]
            self._savings_last_evse_w = power["evse_w"]
            self._record_savings_rate(now)
            return

        # Cap a long gap (process suspended, clock jump) so a single sample
        # cannot invent a large saving.
        hours = min(elapsed, 300.0) / 3600.0

        day_minute = now.hour * 60 + now.minute
        import_rate_p = self._current_import_rate_p(day_minute)
        current_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        export_rate_p = self._current_export_rate_p(current_slot)

        # Trapezoidal average over the sample interval.
        baseline_w = 0.5 * (self._savings_last_baseline_w + power["baseline_w"])
        evse_w = 0.5 * (self._savings_last_evse_w + power["evse_w"])
        voltage = power["voltage"]

        energy_kwh = abs(evse_w) / 1000.0 * hours
        if energy_kwh > 0:
            current_a = abs(evse_w) / voltage
            if evse_w > 0:
                # Charging: split between free surplus and paid import.
                charge_efficiency = self.EFFICIENCY_MODEL.charge_efficiency(
                    current_a
                )
                surplus_w = max(0.0, -baseline_w)
                solar_kwh = min(energy_kwh, surplus_w / 1000.0 * hours)
                grid_kwh = energy_kwh - solar_kwh
                self._bank_dc_kwh += energy_kwh * charge_efficiency
                self._bank_cost_gbp += (
                    grid_kwh * import_rate_p / 100.0
                    + solar_kwh * export_rate_p / 100.0
                )
            else:
                # Discharging: release the ledger and book the avoided cost.
                discharge_efficiency = self.EFFICIENCY_MODEL.discharge_efficiency(
                    current_a
                )
                drain_dc = energy_kwh / max(discharge_efficiency, 1e-6)

                if self._bank_dc_kwh > 0:
                    cost_per_dc = self._bank_cost_gbp / self._bank_dc_kwh
                else:
                    cost_per_dc = self._bank_fallback_cost_per_dc_kwh()
                from_bank = min(drain_dc, self._bank_dc_kwh)
                bank_cost_used = from_bank * cost_per_dc
                released_cost = bank_cost_used + (
                    drain_dc - from_bank
                ) * self._bank_fallback_cost_per_dc_kwh()

                house_kwh = min(
                    energy_kwh, max(0.0, baseline_w) / 1000.0 * hours
                )
                export_kwh = max(0.0, energy_kwh - house_kwh)
                avoided = (
                    house_kwh * import_rate_p / 100.0
                    + export_kwh * export_rate_p / 100.0
                )

                self._saved_today_gbp += avoided - released_cost
                self._saved_by_slot_gbp[current_slot] += avoided - released_cost
                self._bank_dc_kwh = max(0.0, self._bank_dc_kwh - from_bank)
                self._bank_cost_gbp = max(
                    0.0, self._bank_cost_gbp - bank_cost_used
                )

        self._savings_last_time = now
        self._savings_last_baseline_w = power["baseline_w"]
        self._savings_last_evse_w = power["evse_w"]
        self._record_savings_rate(now)

    def saved_for_slot(self, day: date, slot: int) -> Optional[float]:
        """Return the saving booked in a local half-hour slot.

        ``0.0`` means the slot was monitored and nothing was saved; ``None``
        means the tariff has no data for that day.  The daily report uses
        ``None`` itself when no suitable tariff was active.
        """
        if not (0 <= slot < 48):
            return None
        if self._savings_day is None:
            # Nothing has been accumulated yet.  The tariff is still active,
            # so today's slots are a genuine zero rather than "unknown".
            return (
                0.0
                if day == self.get_current_datetime().date()
                else None
            )
        # Compare with the day the array belongs to, not the wall clock: the
        # report closes the previous day's last slot on the first sample after
        # midnight, which is still before the tariff resets its array.
        if day != self._savings_day:
            return None
        return float(self._saved_by_slot_gbp[slot])

    def _estimate_solar_harvest_current(self) -> float:
        """Estimate the charge current the load-following loop will use.

        ``EvseController.getHomeWatts()`` is the house load net of PV,
        *excluding* the EVSE, so its negative is the surplus available to the
        car.  Mirror the controller's calculation (``P / V + bias``, clamped to
        the configured charge range) and then round *up* to a measured
        efficiency point.

        Efficiency improves with current, so rounding down understates the
        round trip and can reject a store that would have paid.  The loop can
        start at the surplus current, so rounding up reflects the charge it
        will actually run rather than the worst plausible one.  A fractional
        surplus may import the difference up to the next measured point, which
        is small next to the 3 A floor.

        Falls back to the minimum current when there is no recent measurement,
        so the decision is never better than the old 3 A assumption.  This is
        an instantaneous estimate, re-evaluated each control cycle; a PV
        forecast would be better, and the DP replaces this heuristic.
        """
        power_snapshot = self._read_power_snapshot()
        if power_snapshot is None:
            return self.SOLAR_CHARGE_REFERENCE_CURRENT

        surplus_w = power_snapshot["surplus_w"]
        voltage = power_snapshot["voltage"]

        controller = getattr(self, "evseController", None)
        bias = getattr(controller, "chargeCurrentBias", -0.5)
        amps = surplus_w / voltage + bias
        amps = max(
            self.SOLAR_CHARGE_REFERENCE_CURRENT,
            min(amps, self.MAX_CHARGE_CURRENT),
        )
        estimate = self.EFFICIENCY_MODEL.measured_current_at_or_above(amps)
        source = (
            f"surplus {surplus_w:.0f} W"
            if surplus_w > 0
            else f"import {-surplus_w:.0f} W (no surplus)"
        )
        floor_note = (
            " (minimum)"
            if estimate <= self.SOLAR_CHARGE_REFERENCE_CURRENT
            else ""
        )
        debug(
            f"IOCTGO_AGILEOUT: Solar {source} at {voltage:.0f} V -> "
            f"harvest estimate {estimate:.0f} A{floor_note}"
        )
        return estimate

    @staticmethod
    def _slot_range_label(slot_idx: int) -> str:
        """Human-readable half-hour range for a slot index, e.g. 16:30–17:00."""
        start_minute = slot_idx * 30
        end_minute = start_minute + 30
        return (
            f"{start_minute // 60 % 24:02d}:{start_minute % 60:02d}"
            f"–{end_minute // 60 % 24:02d}:{end_minute % 60:02d}"
        )

    def _evaluate_storage_decision(
        self,
        current_slot: int,
        current_export_rate_p: float,
        soc_percent: float,
        harvest_current_a: float | None = None,
    ) -> StorageDecision:
        """Evaluate the three-tier store/export decision.

        This is the single source of truth for the decision.  The bool-returning
        ``_should_use_bidirectional_mode()`` wrapper preserves the old API; the
        dashboard reads the structured result through ``get_control_state()``.

        The solar round trip depends on the harvest current.  ``harvest_current_a``
        should be the current the load-following loop will actually use (from
        the live surplus); ``None`` falls back to the minimum current, which is
        the conservative/cold-start case.

        Missing rate data is not a special case: callers pass 0p when no
        current/future export price is known, and the normal tier logic then
        stores rather than exporting.
        """
        # Calculate remaining slots until 23:30 (slot 47)
        # This is used for dynamic SoC threshold calculation in Tier 2
        slots_remaining = max(0, 47 - current_slot)

        solar_round_trip = self.solar_export_round_trip(harvest_current_a)
        self_use_value_p = self.self_use_value_threshold_p(harvest_current_a)
        harvest_current = (
            self.SOLAR_CHARGE_REFERENCE_CURRENT
            if harvest_current_a is None
            else harvest_current_a
        )

        # === TIER 1: Storage Floor ===
        # Below this rate, always store - rate is too trivial to export.
        # With no rate data the rate is 0p, so this also covers the "Octopus
        # has not given us prices" case without a separate branch.
        if current_export_rate_p < self.STORAGE_FLOOR_THRESHOLD_P:
            debug(
                f"IOCTGO_AGILEOUT: STORE (Tier 1): rate {current_export_rate_p:.1f}p "
                f"< floor {self.STORAGE_FLOOR_THRESHOLD_P:.1f}p"
            )
            return StorageDecision(
                use_bidirectional=True,
                tier="storage floor",
                reason=(
                    f"export {current_export_rate_p:.1f}p is below the "
                    f"{self.STORAGE_FLOOR_THRESHOLD_P:.1f}p floor — storing solar"
                ),
                current_rate_p=current_export_rate_p,
                round_trip=solar_round_trip,
                efficiency_label="round trip",
            )

        # Unknown SoC - fall back to export optimization only
        if soc_percent < 0:
            target_slot, best_unused_rate = self._get_best_unused_export_slot_rate(
                current_slot
            )
            if best_unused_rate <= 0:
                return StorageDecision(
                    use_bidirectional=False,
                    tier="future export",
                    reason="SoC unknown and no future export prices — covering the house",
                    current_rate_p=current_export_rate_p,
                    round_trip=solar_round_trip,
                    efficiency_label="round trip",
                )
            net_future_rate = (
                best_unused_rate - self.MIN_PROFIT_MARGIN_P_PER_KWH
            )
            adjusted_future_rate = net_future_rate * solar_round_trip
            use_bidirectional = adjusted_future_rate > current_export_rate_p
            return StorageDecision(
                use_bidirectional=use_bidirectional,
                tier="future export",
                reason=(
                    f"(future {best_unused_rate:.1f}p − "
                    f"{self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p margin) × "
                    f"{solar_round_trip:.0%} = {adjusted_future_rate:.1f}p"
                    f" {'>' if use_bidirectional else '≤'} "
                    f"{current_export_rate_p:.1f}p now"
                ),
                current_rate_p=current_export_rate_p,
                future_rate_p=best_unused_rate,
                target_slot=target_slot,
                round_trip=solar_round_trip,
                efficiency_label="round trip",
            )

        # === TIER 2: Self-Use Value ===
        # When rate is below self-use threshold and SoC is low, store for self-consumption
        if current_export_rate_p < self_use_value_p:
            # Calculate dynamic SoC threshold based on remaining slots until 23:30
            # This attempts to "get back on the curve" without needing grid import
            # Dynamic threshold = BULK_FLOOR_SOC + (remaining_slots × NON_EXPORT_SLOT_SOC_LOSS_PERCENT)
            min_soc_percent = config.BULK_FLOOR_SOC
            dynamic_soc_threshold = min_soc_percent + (slots_remaining * self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT)

            if soc_percent < dynamic_soc_threshold:
                debug(f"IOCTGO_AGILEOUT: STORE (Tier 2): rate {current_export_rate_p:.1f}p < self-use value "
                      f"{self_use_value_p:.1f}p, SoC {soc_percent}% < dynamic threshold "
                      f"{dynamic_soc_threshold:.1f}% (min {min_soc_percent}% + {slots_remaining} slots × {self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT:.1f}%)")
                self_use_round_trip = self.EFFICIENCY_MODEL.round_trip_efficiency(
                    harvest_current, self.SELF_USE_DISCHARGE_REFERENCE_CURRENT
                )
                return StorageDecision(
                    use_bidirectional=True,
                    tier="self-use",
                    reason=(
                        f"export {current_export_rate_p:.1f}p < self-use "
                        f"{self_use_value_p:.1f}p and SoC {soc_percent:.0f}% < "
                        f"{dynamic_soc_threshold:.0f}% curve — storing for the house"
                    ),
                    current_rate_p=current_export_rate_p,
                    round_trip=self_use_round_trip,
                    efficiency_label="solar → house",
                )
            # SoC is adequate, fall through to Tier 3

        # === TIER 3: Future Export Optimization ===
        # Get the best rate among slots we're NOT exporting in
        target_slot, best_unused_rate = self._get_best_unused_export_slot_rate(
            current_slot
        )

        if best_unused_rate <= 0:
            debug(f"IOCTGO_AGILEOUT: EXPORT (Tier 3): no better future rates available")
            return StorageDecision(
                use_bidirectional=False,
                tier="future export",
                reason="no future export price beats the current one — covering the house",
                current_rate_p=current_export_rate_p,
                round_trip=solar_round_trip,
                efficiency_label="round trip",
            )

        # Apply the margin first, then the round trip at the actual harvest
        # current. 1 kWh of solar input yields `solar_round_trip` kWh later,
        # each of which must clear (future export price - margin).
        net_future_rate = best_unused_rate - self.MIN_PROFIT_MARGIN_P_PER_KWH
        adjusted_future_rate = net_future_rate * solar_round_trip

        should_use_bidirectional = adjusted_future_rate > current_export_rate_p

        slot_label = (
            self._slot_range_label(target_slot)
            if target_slot is not None
            else "later"
        )
        if should_use_bidirectional:
            debug(f"IOCTGO_AGILEOUT: STORE (Tier 3): current={current_export_rate_p:.1f}p, "
                  f"future={best_unused_rate:.1f}p - margin {self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p "
                  f"= {net_future_rate:.1f}p × {solar_round_trip:.0%} = "
                  f"{adjusted_future_rate:.1f}p")
            reason = (
                f"future {best_unused_rate:.1f}p at {slot_label} "
                f"− {self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p margin = "
                f"{net_future_rate:.1f}p × {solar_round_trip:.0%} = "
                f"{adjusted_future_rate:.1f}p > "
                f"{current_export_rate_p:.1f}p now — storing solar"
            )
        else:
            debug(f"IOCTGO_AGILEOUT: EXPORT (Tier 3): current={current_export_rate_p:.1f}p >= "
                  f"future={best_unused_rate:.1f}p - margin {self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p "
                  f"= {net_future_rate:.1f}p × {solar_round_trip:.0%} = "
                  f"{adjusted_future_rate:.1f}p")
            committed_slot, committed_rate = self._best_planned_export_slot_rate(
                current_slot
            )
            if committed_slot is not None and committed_rate > best_unused_rate:
                # Name the slot that is *better* but already committed, so the
                # dashboard does not imply the day has no higher price left.
                reason = (
                    f"{committed_rate:.1f}p at "
                    f"{self._slot_range_label(committed_slot)} is already "
                    "committed to the pack — the best unused slot is "
                    f"{best_unused_rate:.1f}p, which yields "
                    f"{adjusted_future_rate:.1f}p after the "
                    f"{solar_round_trip:.0%} round trip, below "
                    f"{current_export_rate_p:.1f}p now"
                )
            elif best_unused_rate > current_export_rate_p:
                # A higher slot exists and is not committed: say what it is
                # actually worth rather than claiming no slot beats the
                # current price.  At 3 A the round trip is poor enough that a
                # 30.5p slot can still be worth less than the 19.9p on offer.
                reason = (
                    f"future {best_unused_rate:.1f}p at {slot_label} "
                    f"− {self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p margin = "
                    f"{net_future_rate:.1f}p × {solar_round_trip:.0%} = "
                    f"{adjusted_future_rate:.1f}p ≤ "
                    f"{current_export_rate_p:.1f}p now — covering the house"
                )
            else:
                reason = (
                    f"no future slot beats {current_export_rate_p:.1f}p now after "
                    f"{solar_round_trip:.0%} round trip — covering the house"
                )

        return StorageDecision(
            use_bidirectional=should_use_bidirectional,
            tier="future export",
            reason=reason,
            current_rate_p=current_export_rate_p,
            future_rate_p=best_unused_rate,
            target_slot=target_slot,
            round_trip=solar_round_trip,
            efficiency_label="round trip",
        )

    def _should_use_bidirectional_mode(
        self,
        current_slot: int,
        current_export_rate_p: float,
        soc_percent: float,
        harvest_current_a: float | None = None,
    ) -> bool:
        """Return whether bidirectional load-following is better than export.

        Delegates to :meth:`_evaluate_storage_decision`; the bool API is kept
        for existing callers and tests.
        """
        return self._evaluate_storage_decision(
            current_slot,
            current_export_rate_p,
            soc_percent,
            harvest_current_a=harvest_current_a,
        ).use_bidirectional

    @staticmethod
    def _rate_series_signature(rates):
        """Comparable signature of a fetched rate series."""
        rows = []
        for item in rates or ():
            if not isinstance(item, Mapping):
                continue
            start = item.get("start")
            end = item.get("end")
            rows.append(
                (
                    start.isoformat()
                    if isinstance(start, datetime)
                    else str(start),
                    end.isoformat()
                    if isinstance(end, datetime)
                    else str(end),
                    item.get("rate"),
                )
            )
        return tuple(sorted(rows, key=lambda row: (row[0], row[1])))

    def _fetch_import_rates_async(self):
        """Fetch today's and tomorrow's Agile import rates asynchronously.

        Agile import is dynamic, so the planner needs a per-slot series.  The
        fetch runs at the same day boundaries as the export fetch.  Tomorrow's
        rates are normally published after 16:00; until then the readiness
        planner keeps the target reachable with a max-charge checkpoint.
        """
        if not self.dynamic_import:
            return

        def fetch_thread():
            try:
                now = self.get_current_datetime()
                today = now.date()
                tomorrow = today + timedelta(days=1)
                rates = fetch_import_rates(
                    self.region,
                    [today, tomorrow],
                    product_code=config.OCTOPUS_AGILE_IMPORT_PRODUCT,
                )
                if rates:
                    self._record_agile_price_history(
                        "import",
                        config.OCTOPUS_AGILE_IMPORT_PRODUCT,
                        rates,
                    )
                with self._rates_lock:
                    if not rates:
                        debug(
                            "IOCTGO_AGILEOUT: No Agile import rates returned, "
                            "will retry"
                        )
                        self._schedule_next_import_fetch()
                        return
                    changed = self._rate_series_signature(
                        rates
                    ) != self._rate_series_signature(
                        self.agile_import_rates
                    )
                    self.agile_import_rates = rates
                    self.agile_import_rates_fetched_at = now
                    if changed:
                        self._shadow_force_replan = True
                    counts = {}
                    for rate_data in rates:
                        day = rate_data["start"].date()
                        counts[day] = counts.get(day, 0) + 1
                    info(
                        "IOCTGO_AGILEOUT: Fetched "
                        f"{len(rates)} Agile import rates "
                        f"(region {self.region}, product "
                        f"{config.OCTOPUS_AGILE_IMPORT_PRODUCT})"
                    )
                    if counts.get(tomorrow, 0) in (46, 48):
                        if self._import_rate_fetch_timer:
                            self._import_rate_fetch_timer.cancel()
                            self._import_rate_fetch_timer = None
                    elif counts.get(today, 0) in (46, 48) and now.hour < 16:
                        target = now.replace(
                            hour=16, minute=0, second=0, microsecond=0
                        )
                        self._schedule_next_import_fetch(
                            max(60.0, (target - now).total_seconds())
                        )
                    else:
                        self._schedule_next_import_fetch()
            except Exception as exc:
                error(
                    f"IOCTGO_AGILEOUT: Failed to fetch Agile import rates: {exc}"
                )
                with self._rates_lock:
                    self._schedule_next_import_fetch()

        thread = threading.Thread(target=fetch_thread, daemon=True)
        thread.start()

    def _schedule_next_import_fetch(self, delay: float = 60.0):
        """Schedule the next Agile import fetch attempt."""
        if self._import_rate_fetch_timer:
            self._import_rate_fetch_timer.cancel()
        self._import_rate_fetch_timer = threading.Timer(
            max(1.0, float(delay)), self._fetch_import_rates_async
        )
        self._import_rate_fetch_timer.daemon = True
        self._import_rate_fetch_timer.start()

    def _fetch_rates_async(self):
        """Fetch today's and tomorrow's Agile Outgoing rates asynchronously.

        Called at startup and then scheduled until both days have complete
        data.  Before 16:00 tomorrow's day-ahead rates are not published, so
        the next attempt is scheduled for 16:00 rather than every minute.
        """
        if not self.dynamic_export:
            # Fixed/Prime/no-export presets price every slot from the tier
            # table; there is no Agile series to fetch.
            return

        def fetch_thread():
            try:
                now = self.get_current_datetime()
                today = now.date()
                tomorrow = today + timedelta(days=1)

                with self._rates_lock:
                    if (
                        self._have_complete_rates_for_date(today)
                        and self._have_complete_rates_for_date(tomorrow)
                    ):
                        debug(
                            "IOCTGO_AGILEOUT: Already have complete rates "
                            f"for {today} and {tomorrow}, not fetching"
                        )
                        return

                rates = self._fetch_rates_from_api()

                with self._rates_lock:
                    if not rates:
                        debug(
                            "IOCTGO_AGILEOUT: No rates returned from API, "
                            "will retry"
                        )
                        self._last_fetch_attempt = now
                        self._schedule_next_fetch()
                        return

                    last_fetch_date = getattr(
                        self, "_last_fetch_date", None
                    )
                    existing_count = (
                        len(self.agile_rates) if self.agile_rates else 0
                    )
                    new_count = len(rates)
                    rates_changed = self._rate_series_signature(
                        rates
                    ) != self._rate_series_signature(
                        self.agile_rates
                    )
                    if (
                        last_fetch_date != today
                        or new_count > existing_count
                        or rates_changed
                    ):
                        self.agile_rates = rates
                        self.agile_rates_fetched_at = now
                        self._last_fetch_date = today
                        self._last_fetch_attempt = now
                        # New prices can change the optimal plan in the same
                        # slot; let the next control tick re-run the shadow
                        # planner instead of waiting for the next slot.
                        self._shadow_force_replan = True

                        if last_fetch_date != today:
                            self._exported_slots = []
                            debug(
                                "IOCTGO_AGILEOUT: New day detected "
                                f"({today}), cleared exported slots"
                            )

                        info(
                            "IOCTGO_AGILEOUT: Fetched "
                            f"{new_count} Agile Outgoing rates for "
                            f"{today} and {tomorrow} "
                            f"(region {self.region})"
                        )

                        # Trigger export plan recalculation with new rates.
                        try:
                            from evse_controller.drivers.evse.async_interface import (
                                EvseThreadInterface,
                            )

                            evse = EvseThreadInterface.get_instance()
                            state = evse.get_state()
                            if state and state.battery_level >= 0:
                                self._planned_export_slots = (
                                    self.calculate_export_plan(
                                        state.battery_level
                                    )
                                )
                                self._last_plan_soc = state.battery_level
                                self._last_plan_slot = (
                                    now.hour * 60 + now.minute
                                ) // 30
                                self._plan_cache = (
                                    self._planned_export_slots.copy()
                                )
                                if self._planned_export_slots:
                                    info(
                                        "IOCTGO_AGILEOUT: Export plan "
                                        "recalculated with new rates - "
                                        f"{len(self._planned_export_slots)} "
                                        "slots planned"
                                    )
                        except Exception as e:
                            debug(
                                "IOCTGO_AGILEOUT: Could not recalculate "
                                f"export plan after rate fetch: {e}"
                            )
                    else:
                        debug(
                            "IOCTGO_AGILEOUT: Rates unchanged for "
                            f"{today} ({new_count} slots), will retry"
                        )

                    today_complete = self._have_complete_rates_for_date(
                        today
                    )
                    tomorrow_complete = self._have_complete_rates_for_date(
                        tomorrow
                    )
                    if today_complete and tomorrow_complete:
                        info(
                            "IOCTGO_AGILEOUT: Have complete rates for "
                            f"{today} and {tomorrow} ({new_count} slots)"
                        )
                        if self._rate_fetch_timer:
                            self._rate_fetch_timer.cancel()
                            self._rate_fetch_timer = None
                    elif today_complete and now.hour < 16:
                        target = now.replace(
                            hour=16, minute=0, second=0, microsecond=0
                        )
                        delay = max(
                            60.0, (target - now).total_seconds()
                        )
                        debug(
                            "IOCTGO_AGILEOUT: Waiting until 16:00 for "
                            "tomorrow's rates"
                        )
                        self._schedule_next_fetch(delay)
                    else:
                        debug(
                            "IOCTGO_AGILEOUT: Incomplete data - have "
                            f"{new_count} slots, will retry"
                        )
                        self._schedule_next_fetch()

            except Exception as e:
                error(f"IOCTGO_AGILEOUT: Failed to fetch Agile rates: {e}")
                # On error, schedule retry
                with self._rates_lock:
                    self._schedule_next_fetch()

        thread = threading.Thread(target=fetch_thread, daemon=True)
        thread.start()
    
    def _have_complete_rates_for_date(self, date) -> bool:
        """Check if we have complete rate data for the given date.

        Only checks slots from 05:30 onwards, which avoids DST ambiguity and
        focuses on the export-relevant period.  The mandatory end is 22:30
        (slot 45); Agile publishes 46 or 48 slots, so a 23:00 or 23:30 slot
        is used when present but is not required.
        """
        if not self.agile_rates:
            return False

        available_slots = set()
        for rate_data in self.agile_rates:
            if rate_data["start"].date() != date:
                continue
            hour = rate_data["start"].hour
            if hour < 5:
                continue
            slot_idx = hour * 2 + (
                1 if rate_data["start"].minute == 30 else 0
            )
            available_slots.add(slot_idx)

        required_min_slot = 11
        required_max_slot = 45
        info_text = "slots 05:30-22:30"

        has_required = all(
            slot in available_slots
            for slot in range(required_min_slot, required_max_slot + 1)
        )
        if has_required:
            debug(
                f"IOCTGO_AGILEOUT: Have {info_text} for {date} - "
                f"{len(available_slots)} slots available (05:30+)"
            )
        return has_required

    def _schedule_next_fetch(self, delay: float = 60.0):
        """Schedule the next rate fetch attempt.

        Must be called with ``self._rates_lock`` held.
        """
        if self._rate_fetch_timer:
            self._rate_fetch_timer.cancel()

        self._rate_fetch_timer = threading.Timer(
            max(1.0, float(delay)), self._fetch_rates_async
        )
        self._rate_fetch_timer.daemon = True
        self._rate_fetch_timer.start()
        debug(
            "IOCTGO_AGILEOUT: Scheduled next fetch attempt in "
            f"{max(1.0, float(delay)):.0f} seconds"
        )

    def _fetch_rates_from_api(self) -> list:
        """Fetch today's and tomorrow's Agile Outgoing rates."""
        today = self.get_current_datetime()
        day = today.date()
        rates = fetch_rates(
            self.region,
            [day, day + timedelta(days=1)],
            tariff_code=self.tariff_code,
        )
        if rates:
            self._record_agile_price_history(
                "export", self.tariff_code, rates
            )
            # Publish each day to the shared price book so the daily report
            # can still price a slot after this tariff has been stopped.
            from evse_controller.slot_prices import price_book

            by_day = {}
            for rate in rates:
                by_day.setdefault(rate["start"].date(), []).append(rate)
            for rate_day, day_rates in by_day.items():
                price_book.update_rates(rate_day, day_rates)
        return rates

    def _record_decision(
        self,
        *,
        mode: str,
        reason: str,
        soc_percent: int,
        detail: str = "",
        target_soc_percent: Optional[float] = None,
        projected_soc_at_2330: Optional[float] = None,
        current_rate_p: Optional[float] = None,
        target_rate_p: Optional[float] = None,
        target_slot: Optional[int] = None,
        harvest_current_a: Optional[float] = None,
        surplus_w: Optional[float] = None,
        efficiency_pct: Optional[float] = None,
        efficiency_label: str = "",
        min_gain_p: Optional[float] = None,
        charge_min_a: Optional[float] = None,
        charge_max_a: Optional[float] = None,
        charge_activation_w: Optional[float] = None,
        discharge_min_a: Optional[float] = None,
        discharge_max_a: Optional[float] = None,
        discharge_aggressive: bool = True,
        discharge_activation_w: Optional[float] = None,
        decision_tier: str = "",
        store_decision: bool = False,
        shortfall: bool = False,
        import_rate_p: Optional[float] = None,
        house_floor_soc: Optional[float] = None,
        charge_cap_percent: Optional[float] = None,
        stored_cost_p: Optional[float] = None,
        voltage_v: Optional[float] = None,
    ) -> DecisionSnapshot:
        """Record the decision the dashboard should display."""
        ledger_stored_cost_p = self._stored_cost_per_dc_kwh_p()
        snapshot = DecisionSnapshot(
            updated_at=self.get_current_datetime(),
            mode=mode,
            reason=reason,
            detail=detail,
            soc_percent=soc_percent,
            target_soc_percent=target_soc_percent,
            projected_soc_at_2330=projected_soc_at_2330,
            planned_export_slots=list(self._planned_export_slots),
            planned_slot_actions=(
                dict(self._planned_slot_actions)
                if self._planned_slot_actions
                else None
            ),
            current_rate_p=current_rate_p,
            target_rate_p=target_rate_p,
            target_slot=target_slot,
            harvest_current_a=harvest_current_a,
            surplus_w=surplus_w,
            efficiency_pct=efficiency_pct,
            efficiency_label=efficiency_label,
            min_gain_p=min_gain_p,
            charge_min_a=charge_min_a,
            charge_max_a=charge_max_a,
            charge_activation_w=charge_activation_w,
            discharge_min_a=discharge_min_a,
            discharge_max_a=discharge_max_a,
            discharge_aggressive=discharge_aggressive,
            discharge_activation_w=discharge_activation_w,
            decision_tier=decision_tier,
            store_decision=store_decision,
            shortfall=shortfall,
            import_rate_p=import_rate_p,
            house_floor_soc=house_floor_soc,
            charge_cap_percent=charge_cap_percent,
            stored_cost_p=stored_cost_p,
            voltage_v=voltage_v,
            ledger_dc_kwh=float(self._bank_dc_kwh),
            ledger_cost_gbp=float(self._bank_cost_gbp),
            ledger_stored_cost_p=ledger_stored_cost_p,
            ledger_delivered_cost_p=(
                stored_cost_p
                if stored_cost_p is not None
                else self._delivered_cost_per_kwh_p()
            ),
            ledger_basis=self._stored_cost_basis(),
            ledger_seeded=bool(self._bank_seeded),
            ledger_saved_today_gbp=float(self._saved_today_gbp),
        )
        self._decision_snapshot = snapshot
        self._log_decision_summary(snapshot)
        return snapshot

    def _update_snapshot_ranges(
        self,
        *,
        charge_min_a: Optional[float] = None,
        charge_max_a: Optional[float] = None,
        charge_activation_w: Optional[float] = None,
        discharge_min_a: Optional[float] = None,
        discharge_max_a: Optional[float] = None,
        discharge_aggressive: Optional[bool] = None,
        discharge_activation_w: Optional[float] = None,
    ) -> None:
        """Fill in the actual EVSE ranges after ``set_home_demand_levels()``.

        ``get_control_state()`` records the intent; these values are what the
        Wallbox really receives.  Load-follow states override the min/max
        returned by ``get_control_state()``, so the dashboard must use these.
        """
        snapshot = self._decision_snapshot
        if snapshot is None:
            return
        if charge_min_a is not None:
            snapshot.charge_min_a = charge_min_a
        if charge_max_a is not None:
            snapshot.charge_max_a = charge_max_a
        if charge_activation_w is not None:
            snapshot.charge_activation_w = charge_activation_w
        if discharge_min_a is not None:
            snapshot.discharge_min_a = discharge_min_a
        if discharge_max_a is not None:
            snapshot.discharge_max_a = discharge_max_a
        if discharge_aggressive is not None:
            snapshot.discharge_aggressive = discharge_aggressive
        if discharge_activation_w is not None:
            snapshot.discharge_activation_w = discharge_activation_w

    def _format_saved_today(self) -> str:
        """Format the running saving with an explicit sign.

        Small totals keep four decimal places so a few pence of progress is
        visible between dashboard refreshes; larger totals stay at pennies.
        """
        value = self._saved_today_gbp
        decimals = 4 if abs(value) < 10 else 2
        return f"{'-' if value < 0 else ''}£{abs(value):.{decimals}f}"

    def _format_savings_rate(self) -> str:
        """Recent rate of change of the saved-today total, or an empty string.

        The rate is hidden while the total is effectively flat, so the
        indicator only appears when there is something to watch.
        """
        rate_p_per_hour = self._savings_rate_gbp_per_hour * 100.0
        if abs(rate_p_per_hour) < 0.05:
            return ""
        arrow = "↑" if rate_p_per_hour > 0 else "↓"
        return f"{arrow}{abs(rate_p_per_hour):.1f}p/h"

    def _stored_cost_basis(self) -> str:
        """Where the stored-energy cost comes from, for the dashboard tooltip."""
        if self._bank_dc_kwh >= self.MIN_LEDGER_BASIS_KWH:
            return f"ledger of {self._bank_dc_kwh:.1f} kWh"
        return "off-peak fallback while the ledger is empty"

    def _activation_label(self, activation_w: float) -> Optional[str]:
        """Compact dashboard label for a discharge activation threshold.

        A zero threshold is omitted because the aggressive reason already says
        that any import starts discharge.
        """
        if activation_w >= self.NEVER_DISCHARGE_ACTIVATION_W:
            return "discharge off"
        if activation_w <= 0:
            return None
        return f"discharge ≥{activation_w:.0f} W"

    def _format_stored_cost(self) -> str:
        """Stored energy cost in the pack and across the discharge range."""
        low_p, high_p = self._delivered_cost_range_per_kwh_p()
        if high_p - low_p < 0.05:
            delivered = f"{high_p:.1f}p delivered"
        else:
            delivered = f"{low_p:.1f}–{high_p:.1f}p delivered"
        return (
            f"stored {self._stored_cost_per_dc_kwh_p():.1f}p/kWh "
            f"({delivered})"
        )

    def _decision_summary_text(self, snapshot) -> str:
        """Plain-text version of the dashboard decision line, for the log."""
        parts = [snapshot.mode]
        if snapshot.reason:
            parts.append(snapshot.reason)

        if snapshot.efficiency_pct is not None:
            label = snapshot.efficiency_label or "efficiency"
            parts.append(f"η {snapshot.efficiency_pct:.0f}% {label}")

        if snapshot.min_gain_p is not None:
            parts.append(f"min gain {snapshot.min_gain_p:.1f}p/kWh")

        if snapshot.harvest_current_a is not None:
            parts.append(f"harvest {snapshot.harvest_current_a:.0f} A")

        if snapshot.discharge_activation_w is not None:
            activation_label = self._activation_label(
                snapshot.discharge_activation_w
            )
            if activation_label is not None:
                parts.append(activation_label)

        parts.append(self._format_stored_cost())
        saved = self._format_saved_today()
        rate = self._format_savings_rate()
        if rate:
            saved = f"{saved} {rate}"
        parts.append(f"saved today {saved}")
        return " | ".join(parts)

    def _log_decision_summary(self, snapshot) -> None:
        """Write the decision line once per minute at INFO."""
        now = self.get_current_datetime()
        minute_key = (now.date(), now.hour, now.minute)
        if self._last_info_log_minute == minute_key:
            return
        self._last_info_log_minute = minute_key
        info(f"IOCTGO_AGILEOUT: Decision: {self._decision_summary_text(snapshot)}")

    def _stable_mode(self, snapshot: DecisionSnapshot) -> str:
        """A slot-stable, DP-like summary of the heuristic's armed policy.

        The detailed ``snapshot.mode`` follows the live decision and can flip
        when the surplus crosses the charge floor.  The dashboard should not
        flicker like that: it shows the armed floor and gate, which only
        change when the plan or its triggers change.
        """
        cap = (
            snapshot.charge_cap_percent
            if snapshot.charge_cap_percent is not None
            else self.charge_cap_percent()
        )
        if (
            not snapshot.decision_tier
            and snapshot.charge_min_a is None
            and snapshot.discharge_activation_w is None
            and not snapshot.store_decision
            and not snapshot.shortfall
        ):
            # Synthetic/manual snapshots without armed ranges keep their
            # detailed mode text.
            return snapshot.mode
        at_cap = snapshot.soc_percent >= cap
        charge = snapshot.charge_min_a
        if at_cap:
            charge_text = "no solar charge (at cap)"
        elif charge is not None and charge > 0:
            charge_text = f"solar from +{charge:.0f}A"
        else:
            charge_text = "no solar charge"

        discharge_w = snapshot.discharge_activation_w
        if snapshot.shortfall:
            prefix = "Reserve for export"
            discharge_text = ""
        elif snapshot.store_decision:
            prefix = "Store solar"
            discharge_text = ""
        else:
            prefix = "Bidir"
            if (
                discharge_w is not None
                and discharge_w < self.NEVER_DISCHARGE_ACTIVATION_W
            ):
                voltage = float(
                    snapshot.voltage_v or config.WALLBOX_NOMINAL_VOLTAGE
                )
                amps = discharge_w / voltage if voltage > 0 else 0.0
                variant = (
                    "aggr" if snapshot.discharge_aggressive else "cons"
                )
                discharge_text = (
                    f"house {variant} from {discharge_w:.0f}W "
                    f"(~{amps:.1f}A)"
                )
            else:
                discharge_text = "no house discharge"

        if prefix == "Store solar":
            if charge is not None and charge > 0:
                return f"Store solar from +{charge:.0f}A"
            return "Store solar"
        if prefix == "Bidir":
            base = (
                f"Bidir {charge_text}"
                if charge_text.startswith("solar")
                else f"Bidir · {charge_text}"
            )
            if discharge_text:
                base += f" · {discharge_text}"
            return base
        parts = [prefix, charge_text]
        if discharge_text:
            parts.append(discharge_text)
        return " · ".join(parts)

    def _mode_line_html(self) -> str:
        """One-line mode/reason summary, wrapping on narrow screens."""
        snapshot = self._decision_snapshot
        if snapshot is None:
            return self.DECISION_LINE_CSS + (
                '<div class="ioctgo-decision-line">'
                '<span class="ioctgo-metric">Waiting for the first control cycle…</span>'
                "</div>"
            )
        age_seconds = (
            self.get_current_datetime() - snapshot.updated_at
        ).total_seconds()
        if age_seconds > 120:
            return self.DECISION_LINE_CSS + (
                '<div class="ioctgo-decision-line">'
                '<span class="ioctgo-metric">Waiting for the next control '
                "cycle…</span>"
                "</div>"
            )

        parts = [
            f'<span class="ioctgo-mode">{html_module.escape(self._stable_mode(snapshot))}</span>'
        ]
        if snapshot.reason:
            parts.append(
                f'<span class="ioctgo-reason">{html_module.escape(snapshot.reason)}</span>'
            )

        if snapshot.efficiency_pct is not None:
            label = html_module.escape(snapshot.efficiency_label or "efficiency")
            worst_case = self.EFFICIENCY_MODEL.round_trip_efficiency(
                config.WALLBOX_MIN_CHARGE_CURRENT,
                config.WALLBOX_MIN_DISCHARGE_CURRENT,
            )
            title = html_module.escape(
                f"Measured {label} efficiency used for this decision. "
                f"The model varies with current; the {config.WALLBOX_MIN_CHARGE_CURRENT:.0f} A"
                f"/{config.WALLBOX_MIN_DISCHARGE_CURRENT:.0f} A worst case is "
                f"{worst_case:.0%}.",
                quote=True,
            )
            parts.append(
                f'<span class="ioctgo-metric" title="{title}">'
                f"η {snapshot.efficiency_pct:.0f}% {label}</span>"
            )

        if snapshot.min_gain_p is not None:
            title = html_module.escape(
                "Minimum profit required per kWh delivered: "
                f"{snapshot.min_gain_p:.1f}p/kWh. This is the configured "
                "policy spread, applied to the future price before the "
                "round-trip efficiency, so a later sale must beat the "
                "current price by at least this much. It is not the "
                "efficiency-adjusted break-even spread: covering the "
                "round-trip loss and earning this margin needs "
                f"{self.minimum_round_trip_saving_grid_p():.1f}p/kWh on the "
                f"input price for grid charging at {self._import_cheap_p():.1f}p, "
                f"and {self.minimum_round_trip_saving_solar_p():.1f}p/kWh "
                "for free solar.",
                quote=True,
            )
            parts.append(
                f'<span class="ioctgo-metric" title="{title}">'
                f"min gain {snapshot.min_gain_p:.1f}p/kWh</span>"
            )

        if snapshot.discharge_activation_w is not None:
            activation_label = self._activation_label(
                snapshot.discharge_activation_w
            )
            if activation_label is not None:
                title = html_module.escape(
                    "The house import at which discharging starts. A "
                    "load-following discharge cannot go below the Wallbox "
                    f"minimum ({config.WALLBOX_MIN_DISCHARGE_CURRENT:.0f} A, "
                    f"~{config.WALLBOX_MIN_DISCHARGE_CURRENT * 240:.0f} W), so "
                    "starting for a smaller load would export the difference at "
                    "the current Agile price. The threshold is the break-even "
                    "point: at the "
                    f"{config.WALLBOX_MIN_DISCHARGE_CURRENT:.0f} A minimum, "
                    f"stored energy costs "
                    f"{self._delivered_cost_per_kwh_p():.1f}p/kWh delivered "
                    f"plus a {self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p "
                    "margin. It rises when stored energy was expensive and falls "
                    "when the export price it displaces is high.",
                    quote=True,
                )
                parts.append(
                    f'<span class="ioctgo-metric" title="{title}">'
                    f"{activation_label}</span>"
                )

        if snapshot.charge_min_a is not None:
            charge_floor_a = float(snapshot.charge_min_a)
            if charge_floor_a <= 0:
                charge_label = "solar off"
                charge_title = html_module.escape(
                    "No surplus solar is accepted: the pack is at its charge "
                    "cap, this slot is committed to export, or selling the "
                    "surplus now is worth more than storing it.",
                    quote=True,
                )
            else:
                activation_w = snapshot.charge_activation_w
                if activation_w is None:
                    activation_w = self._charge_activation_w_for_current(
                        charge_floor_a
                    )
                max_a = snapshot.charge_max_a
                max_text = (
                    f", up to {float(max_a):.0f} A" if max_a else ""
                )
                charge_label = (
                    f"solar ≥{charge_floor_a:.0f} A "
                    f"(≈{activation_w:.0f} W)"
                )
                charge_title = html_module.escape(
                    "Surplus solar starts charging at "
                    f"{charge_floor_a:.0f} A (≈{activation_w:.0f} W)"
                    f"{max_text}. Below that the surplus is exported or left "
                    "unused; the car only takes what the roof provides.",
                    quote=True,
                )
            parts.append(
                f'<span class="ioctgo-metric" title="{charge_title}">'
                f"{charge_label}</span>"
            )

        low_p, high_p = self._delivered_cost_range_per_kwh_p()
        stored_title = html_module.escape(
            "Average cost of the energy in the pack: "
            f"{self._stored_cost_per_dc_kwh_p():.1f}p/kWh in the pack. "
            "Discharging it costs "
            f"{low_p:.1f}–{high_p:.1f}p/kWh delivered, depending on the "
            "discharge current: the 3 A minimum is the upper end, maximum "
            "current the lower end. The in-pack figure is the import cost paid "
            "plus any Agile export value forgone when the energy was stored, "
            "divided by the measured charge efficiency. The delivered figure "
            "divides that by the measured discharge efficiency. The activation "
            "threshold uses the 3 A minimum because a load-following discharge "
            "starts at the minimum output. Energy already in the pack when the "
            "controller starts is valued at the off-peak replacement price, "
            "not zero, so a restart does not make it look free. The threshold "
            "uses the delivered figure plus the "
            f"{self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p/kWh margin. Basis: "
            f"{self._stored_cost_basis()}.",
            quote=True,
        )
        parts.append(
            f'<span class="ioctgo-metric" title="{stored_title}">'
            f"{self._format_stored_cost()}</span>"
        )

        saved = self._format_saved_today()
        rate = self._format_savings_rate()
        saved_class = "ioctgo-saved" if self._saved_today_gbp >= 0 else "ioctgo-lost"
        title = html_module.escape(
            "Money saved today versus not cycling the battery. Each discharge "
            "earns the import price it avoids (or the Agile export price for "
            "energy sent to the grid), less what that energy cost to store, "
            "including round-trip losses. Solar is costed at the Agile export "
            "price it displaced when stored, so a negative figure means bought "
            "energy was sold for less than it cost, or stored solar was sold "
            "for less than the export it displaced (forgone revenue, not a "
            "running cost). A charge is only counted when the energy is used. "
            "Resets at midnight. The arrow shows the recent rate of change "
            "over the last couple of minutes and is hidden while the total "
            "is flat.",
            quote=True,
        )
        rate_html = (
            f'<span class="ioctgo-rate"> {rate}</span>' if rate else ""
        )
        parts.append(
            f'<span class="{saved_class}" title="{title}">'
            f"saved today {saved}{rate_html}</span>"
        )
        parts.append(
            '<a class="ioctgo-explain" href="/decision" '
            'title="Open the frozen calculation behind this decision">'
            "Explanation →</a>"
        )

        detail_attr = ""
        if snapshot.detail:
            detail_attr = f' title="{html_module.escape(snapshot.detail, quote=True)}"'
        return self.DECISION_LINE_CSS + (
            f'<div class="ioctgo-decision-line"{detail_attr}>'
            + "".join(parts)
            + "</div>"
        )

    def _ledger_explanation(self, snap: DecisionSnapshot) -> dict:
        """Explain the stored-energy ledger that priced this decision.

        The snapshot captures the ledger at the decision instant, so the
        figures here match ``stored_cost_p``.  Older snapshots fall back to the
        live ledger and say so.
        """
        timing = "decision time" if snap.ledger_dc_kwh is not None else "page load"
        dc_kwh = (
            snap.ledger_dc_kwh
            if snap.ledger_dc_kwh is not None
            else float(self._bank_dc_kwh)
        )
        cost_gbp = (
            snap.ledger_cost_gbp
            if snap.ledger_cost_gbp is not None
            else float(self._bank_cost_gbp)
        )
        stored_p = (
            snap.ledger_stored_cost_p
            if snap.ledger_stored_cost_p is not None
            else self._stored_cost_per_dc_kwh_p()
        )
        delivered_p = (
            snap.ledger_delivered_cost_p
            if snap.ledger_delivered_cost_p is not None
            else self._delivered_cost_per_kwh_p()
        )
        basis = snap.ledger_basis or self._stored_cost_basis()
        seeded = snap.ledger_seeded
        saved_today = (
            snap.ledger_saved_today_gbp
            if snap.ledger_saved_today_gbp is not None
            else float(self._saved_today_gbp)
        )
        min_basis = self.MIN_LEDGER_BASIS_KWH
        trusted = dc_kwh >= min_basis
        fallback_p = self._bank_fallback_cost_per_dc_kwh() * 100.0
        min_discharge_a = float(self.MIN_DISCHARGE_CURRENT)
        max_discharge_a = float(self.MAX_DISCHARGE_CURRENT)
        discharge_at_min = self.EFFICIENCY_MODEL.discharge_efficiency(
            min_discharge_a
        )
        discharge_at_max = self.EFFICIENCY_MODEL.discharge_efficiency(
            max_discharge_a
        )
        delivered_at_max = stored_p / max(discharge_at_max, 1e-6)
        charge_reference_a = float(self.GRID_CHARGE_REFERENCE_CURRENT)
        charge_reference_eff = self.EFFICIENCY_MODEL.charge_efficiency(
            charge_reference_a
        )

        def money(value: float) -> str:
            sign = "-" if value < 0 else ""
            return f"{sign}£{abs(value):.4f}"

        rows = [
            {
                "label": "Energy in the ledger (DC)",
                "value": f"{dc_kwh:.2f} kWh",
            },
            {
                "label": "Cost booked",
                "value": (
                    f"£{cost_gbp:.4f}"
                    if abs(cost_gbp) < 10
                    else f"£{cost_gbp:.2f}"
                ),
            },
            {
                "label": "Stored-energy cost (in pack)",
                "value": f"{stored_p:.1f}p/kWh",
            },
            {
                "label": f"Delivered at {min_discharge_a:.0f} A",
                "value": (
                    f"{delivered_p:.1f}p/kWh "
                    f"({discharge_at_min:.0%} discharge)"
                ),
            },
            {
                "label": f"Delivered at {max_discharge_a:.0f} A",
                "value": (
                    f"{delivered_at_max:.1f}p/kWh "
                    f"({discharge_at_max:.0%} discharge)"
                ),
            },
            {
                "label": "Basis",
                "value": (
                    basis
                    if trusted
                    else (
                        f"Off-peak fallback — ledger {dc_kwh:.2f} kWh is "
                        f"below the {min_basis:.2f} kWh trust floor"
                    )
                ),
            },
            {
                "label": "Seeded from SoC at startup",
                "value": "Yes" if seeded else "No",
            },
            {
                "label": "Saved today",
                "value": money(saved_today),
            },
            {
                "label": "SOC capacity used",
                "value": f"{self.SOC_CAPACITY_KWH:.2f} kWh",
            },
        ]

        steps = [
            {
                "title": "What is in the ledger?",
                "question": (
                    "The ledger holds energy that has passed through the "
                    "EVSE in DC pack terms, and what that energy cost."
                ),
                "calculation": (
                    f"{cost_gbp:.4f} ÷ {dc_kwh:.2f} kWh = "
                    f"{stored_p:.1f}p/kWh in the pack."
                    if trusted and dc_kwh > 0
                    else (
                        f"The ledger is below the {min_basis:.2f} kWh trust "
                        f"floor, so the off-peak fallback "
                        f"({self._import_cheap_p():.1f}p/kWh ÷ "
                        f"{charge_reference_eff:.0%} charge efficiency at "
                        f"{charge_reference_a:.0f} A) gives "
                        f"{fallback_p:.1f}p/kWh in the pack."
                    )
                ),
                "result": (
                    f"{dc_kwh:.2f} kWh at {stored_p:.1f}p/kWh in the pack."
                ),
                "conclusion": (
                    "This is the cost basis for every discharge decision. "
                    "It is an average, so older and newer energy blend."
                ),
            },
            {
                "title": "How does charging add to the ledger?",
                "question": (
                    "Charging adds DC energy and the money paid for it; "
                    "surplus solar is charged at the export revenue it "
                    "displaced."
                ),
                "calculation": (
                    "DC added = AC energy × charge efficiency at the actual "
                    "current. Cost added = grid kWh × import price + solar "
                    "kWh × export price. Solar is capped at the live surplus; "
                    "only the rest is paid import."
                ),
                "result": (
                    f"At the {charge_reference_a:.0f} A grid-charge reference "
                    f"the model stores {charge_reference_eff:.0%} of AC "
                    f"energy."
                ),
                "conclusion": (
                    "A charge does not create a saving yet. The saving is "
                    "booked when the energy is discharged."
                ),
            },
            {
                "title": "How does discharging release it?",
                "question": (
                    "Discharging drains DC energy and removes the matching "
                    "share of the ledger cost."
                ),
                "calculation": (
                    f"DC drained = AC delivered ÷ discharge efficiency. "
                    f"Released cost = DC drained × {stored_p:.1f}p/kWh. "
                    f"The delivered cost is the in-pack cost divided by the "
                    f"discharge efficiency."
                ),
                "result": (
                    f"At {min_discharge_a:.0f} A: {stored_p:.1f}p/kWh ÷ "
                    f"{discharge_at_min:.0%} = {delivered_p:.1f}p/kWh "
                    f"delivered. At {max_discharge_a:.0f} A: "
                    f"{delivered_at_max:.1f}p/kWh."
                ),
                "conclusion": (
                    "The same stored energy is worth less at low current "
                    "because a larger share is lost on the way out. That is "
                    "why the discharge break-even uses the 3 A figure."
                ),
            },
            {
                "title": "What happens when the ledger is empty or too small?",
                "question": (
                    "After a restart the pack may hold charge bought before "
                    "the ledger existed, or the ledger may be only metering "
                    "noise."
                ),
                "calculation": (
                    f"Below {min_basis:.2f} kWh the ledger is not trusted as "
                    f"a price basis. Existing charge is seeded at the "
                    f"off-peak replacement price: {self._import_cheap_p():.1f}p/kWh "
                    f"÷ {charge_reference_eff:.0%} = {fallback_p:.1f}p/kWh DC."
                ),
                "result": (
                    f"Fallback in-pack cost = {fallback_p:.1f}p/kWh."
                ),
                "conclusion": (
                    "This keeps the estimate conservative rather than "
                    "reporting free energy, and a tiny sample cannot become "
                    "the price of the whole pack."
                ),
            },
            {
                "title": "What does 'saved today' mean?",
                "question": (
                    "The saving is measured against not cycling the battery, "
                    "not against the price of the hardware."
                ),
                "calculation": (
                    "On discharge: avoided import (or export revenue) minus "
                    "the released ledger cost. The daily total resets at "
                    "local midnight; the ledger itself carries over."
                ),
                "result": f"Saved today: {money(saved_today)}.",
                "conclusion": (
                    "A negative figure is a real loss or forgone export "
                    "revenue, not a capital-cost estimate."
                ),
            },
        ]

        return {
            "timing": timing,
            "rows": rows,
            "steps": steps,
        }

    def _efficiency_explanation(self) -> dict:
        """Build the current-dependent efficiency table for the page.

        Rows are charge currents (AC → pack), columns are discharge currents
        (pack → AC), and each cell is the product.  Header cells show the
        single-direction efficiency at that current.
        """
        model = self.EFFICIENCY_MODEL
        min_charge = max(1, int(round(config.WALLBOX_MIN_CHARGE_CURRENT)))
        max_charge = max(
            min_charge, int(round(config.WALLBOX_MAX_CHARGE_CURRENT))
        )
        min_discharge = max(1, int(round(config.WALLBOX_MIN_DISCHARGE_CURRENT)))
        max_discharge = max(
            min_discharge, int(round(config.WALLBOX_MAX_DISCHARGE_CURRENT))
        )
        charge_reference = round(self.GRID_CHARGE_REFERENCE_CURRENT)
        export_reference = round(self.EXPORT_REFERENCE_CURRENT)

        charge_rows = []
        for current in range(min_charge, max_charge + 1):
            efficiency = model.charge_efficiency(float(current))
            charge_rows.append(
                {
                    "current": f"{current} A",
                    "efficiency": f"{efficiency * 100:.0f}%",
                    "is_reference": current == charge_reference,
                }
            )

        discharge_columns = []
        for current in range(min_discharge, max_discharge + 1):
            efficiency = model.discharge_efficiency(float(current))
            discharge_columns.append(
                {
                    "current": f"{current} A",
                    "efficiency": f"{efficiency * 100:.0f}%",
                    "is_reference": current == export_reference,
                }
            )

        matrix = []
        for charge_current in range(min_charge, max_charge + 1):
            row = []
            charge_eff = model.charge_efficiency(float(charge_current))
            for discharge_current in range(min_discharge, max_discharge + 1):
                discharge_eff = model.discharge_efficiency(
                    float(discharge_current)
                )
                round_trip = charge_eff * discharge_eff
                pct = round_trip * 100.0
                if pct < 50:
                    band = "low"
                elif pct < 65:
                    band = "mid"
                elif pct < 75:
                    band = "good"
                else:
                    band = "high"
                row.append(
                    {
                        "value": f"{pct:.0f}%",
                        "exact": (
                            f"{charge_current} A × {discharge_current} A: "
                            f"{charge_eff * 100:.1f}% × "
                            f"{discharge_eff * 100:.1f}% = {pct:.1f}%"
                        ),
                        "band": band,
                        "diagonal": charge_current == discharge_current,
                    }
                )
            matrix.append(row)

        measured_max = model.max_current_a
        configured_max = max(max_charge, max_discharge)
        note = (
            f"The model is measured from {model.min_current_a:.0f} A to "
            f"{measured_max:.0f} A. The table follows the configured limits "
            f"({max_charge} A charge, {max_discharge} A discharge)."
        )
        if configured_max > measured_max:
            note += (
                f" Above {measured_max:.0f} A the efficiency is held at the "
                f"{measured_max:.0f} A measurement; AC power still scales "
                "with current, but the extra cells are planning values, not "
                "new measurements."
            )

        return {
            "charge_rows": charge_rows,
            "discharge_columns": discharge_columns,
            "matrix": matrix,
            "note": note,
            "measured_min_a": model.min_current_a,
            "measured_max_a": measured_max,
            "max_charge_a": max_charge,
            "max_discharge_a": max_discharge,
            "charge_reference_a": charge_reference,
            "export_reference_a": export_reference,
        }

    def _plan_explanation(self, snap: DecisionSnapshot) -> dict:
        """Build the remaining-day SoC projection and export-option tables.

        The rows use the same per-slot model as
        :meth:`_project_soc_at_2330`, including the committed export plan, so
        the number at the bottom of the table is the number the controller
        used.  Every future slot carries enough context to answer "why not?"
        when it qualifies on price but the plan leaves it alone.
        """
        start_slot = snap.updated_at.hour * 2 + (
            1 if snap.updated_at.minute >= 30 else 0
        )
        current_soc = (
            float(snap.soc_percent)
            if snap.soc_percent is not None and snap.soc_percent >= 0
            else None
        )

        free_import_slots = self._free_import_slots_today()
        grid_support_slots = self._grid_support_slots_today()
        away_slots = self._away_slots_today()
        away_loss_by_slot = self._away_loss_by_slot_today()
        planned_export_slots = set(
            snap.planned_export_slots
            if snap.planned_export_slots is not None
            else self._planned_export_slots
        )
        planned_slot_actions = (
            dict(snap.planned_slot_actions)
            if snap.planned_slot_actions is not None
            else None
        )
        if planned_slot_actions is not None:
            planned_export_slots = {
                slot
                for slot, action in planned_slot_actions.items()
                if action == "export"
            }
        exported_slots = set(self._exported_slots)
        priority_slots = self._export_priority_slots(start_slot)
        planned_priority_slots = planned_export_slots & priority_slots

        rate_by_slot: dict[int, float] = {}
        for rate_data in self._today_rates():
            slot = rate_data['start'].hour * 2 + (
                1 if rate_data['start'].minute == 30 else 0
            )
            rate_by_slot[slot] = float(rate_data['rate'])

        bulk_floor_soc = float(config.BULK_FLOOR_SOC)
        absolute_min_soc = self.hard_floor_soc()
        target_soc = bulk_floor_soc
        house_floor_soc = float(config.BUFFER_FLOOR_SOC)
        export_loss = self._export_slot_soc_loss_percent()
        non_export_loss = self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
        full_charge_gain = self._full_charge_slot_soc_gain_percent()
        charge_cap = self.charge_cap_percent()
        slot_export_kwh = self.EXPORT_POWER_KW * 0.5
        aggressive_export_kwh = self._aggressive_export_kwh()
        aggressive_soc_loss = self._aggressive_slot_soc_loss_percent()
        profile = self._profile_for_current_day()
        forecast_days = (
            max((item.days for item in profile), default=0)
            if profile
            else 0
        )
        forecast_slots = (
            sum(1 for item in profile if item.available) if profile else 0
        )
        min_export_rate_p = self.export_min_rate_p()
        default_break_even_p = self.export_house_break_even_p(self._import_standard_p())

        if current_soc is None:
            baseline_projection = None
            plan_projection = None
            headroom = None
            priority_headroom = None
        elif planned_slot_actions is not None:
            # Stage-1 plan: the budget is measured against a day with no
            # discretionary house load, using the running minimum so a later
            # charge cannot hide an earlier dip.
            baseline_projection = self._project_soc_at_2330(
                current_soc,
                start_slot,
                slot_actions={},
            )
            baseline_minimum = self._minimum_projected_soc(
                current_soc,
                start_slot,
                slot_actions={},
            )
            plan_projection = self._project_soc_at_2330(
                current_soc,
                start_slot,
                slot_actions=planned_slot_actions,
            )
            headroom = baseline_minimum - target_soc
            priority_headroom = baseline_minimum - bulk_floor_soc
        else:
            baseline_projection = self._project_soc_at_2330(
                current_soc, start_slot
            )
            plan_projection = self._project_soc_at_2330(
                current_soc,
                start_slot,
                export_slots=planned_export_slots,
            )
            headroom = baseline_projection - target_soc
            # Planned exports stop at the bulk floor, so their budget is
            # measured against it.
            priority_headroom = baseline_projection - bulk_floor_soc

        rows: list[dict] = []
        projected = current_soc
        for slot in range(start_slot, 47):
            delta, change_kind = self._slot_soc_delta(
                slot,
                projected if projected is not None else 0.0,
                free_import_slots=free_import_slots,
                grid_support_slots=grid_support_slots,
                away_slots=away_slots,
                planned_export_slots=planned_export_slots,
                full_charge_gain=full_charge_gain,
                export_loss=export_loss,
                non_export_loss=non_export_loss,
                slot_actions=planned_slot_actions,
                away_loss_by_slot=away_loss_by_slot,
            )
            if projected is not None:
                projected = max(0.0, projected + delta)

            rate = rate_by_slot.get(slot)
            import_price_p = self._current_import_rate_p(slot * 30)
            break_even_p = self.export_house_break_even_p(import_price_p)
            qualifies = slot in priority_slots
            planned = slot in planned_export_slots
            exported = slot in exported_slots
            off_peak = self.is_off_peak(slot * 30)
            aggressive_gate = None

            revenue_gbp = None
            gain_gbp = None
            gain_p_per_kwh = None
            if (
                change_kind in (
                    "load_follow",
                    "planned_export",
                    "aggressive",
                    "idle",
                )
                and not off_peak
                and rate is not None
            ):
                export_kwh = (
                    aggressive_export_kwh
                    if change_kind == "aggressive"
                    else slot_export_kwh
                )
                gain_p_per_kwh = rate - break_even_p
                revenue_gbp = rate * export_kwh / 100.0
                gain_gbp = gain_p_per_kwh * export_kwh / 100.0

            if change_kind == "away":
                status = "away"
                status_label = "EV AWAY"
                status_class = "status-session"
                reason = (
                    "EV planned away — the pack neither supplies nor charges, "
                    "and the slot is not an export target."
                )
            elif change_kind == "free_import":
                status = "free_import"
                status_label = "FREE IMPORT"
                status_class = "status-session"
                if delta <= 0:
                    reason = (
                        "Free-import session — the pack is already at the "
                        f"{charge_cap:.0f}% charge cap."
                    )
                else:
                    reason = (
                        "Free-import session — the pack charges at full rate. "
                        "The Wallbox cannot import and export at the same time."
                    )
            elif change_kind == "grid_support":
                status = "grid_support"
                status_label = "GRID SUPPORT"
                status_class = "status-session"
                reason = (
                    "Grid-support session — already exports at maximum. It is "
                    "excluded from the export plan so its drain is not counted "
                    "twice."
                )
            elif off_peak:
                status = "off_peak"
                status_label = "OFF-PEAK"
                status_class = "status-session"
                reason = (
                    "Off-peak charging window — the car is charging and the "
                    "slot is not available for export."
                )
            elif rate is None:
                status = "no_price"
                status_label = "NO PRICE"
                status_class = "status-normal"
                reason = "No export price is available for this slot."
            elif exported:
                status = "exported"
                status_label = "EXPORTED"
                status_class = "status-exported"
                reason = "The controller exported in this slot."
            elif planned:
                status = "planned"
                status_label = "PLANNED"
                status_class = "status-planned"
                if qualifies:
                    reason = (
                        f"Planned — {rate:.1f}p is "
                        f"{rate - break_even_p:.1f}p above the "
                        f"{break_even_p:.1f}p house-offset break-even."
                    )
                else:
                    reason = (
                        f"Planned — above the {min_export_rate_p:.1f}p export "
                        "minimum, using spare headroom after the priority slots."
                    )
            elif change_kind == "aggressive":
                status = "aggressive"
                status_label = "AGGRESSIVE"
                status_class = "status-normal"
                gate = self._aggressive_slot_gates.get(slot)
                if gate is None:
                    gate = self._aggressive_slot_gate(slot)
                aggressive_gate = gate
                activation_w = gate["activation_w"]
                activation_a = gate.get("activation_current_a")
                if activation_w >= self.NEVER_DISCHARGE_ACTIVATION_W:
                    gate_text = (
                        "The live gate is closed: even the lowest output "
                        "cannot repay the stored energy's best alternative "
                        f"use ({gate['hurdle_p']:.1f}p/kWh delivered), so "
                        "this slot will idle."
                    )
                elif activation_w <= 0:
                    gate_text = (
                        "It starts on any grid import because the "
                        f"{rate:.1f}p export alone clears the "
                        f"{gate['hurdle_p']:.1f}p/kWh stored-energy hurdle "
                        "(best alternative use or delivered cost, whichever "
                        "is higher, plus the profit margin)."
                    )
                else:
                    current_text = (
                        f" ({activation_a:.0f} A)"
                        if activation_a is not None
                        else ""
                    )
                    gate_text = (
                        f"It starts only when the house imports at least "
                        f"{activation_w:.0f} W{current_text}; below that the "
                        "forced export would cost more than it saves. The "
                        f"{gate['hurdle_p']:.1f}p/kWh hurdle is the higher "
                        "of the energy's best alternative use and its "
                        "delivered cost, plus the profit margin."
                    )
                reason = (
                    f"Aggressive load-following — if the house load reaches "
                    f"the gate, it covers the house and exports the surplus "
                    f"at {rate:.1f}p. The extra "
                    f"{self._aggressive_extra_soc_loss_percent():.2f}% of SoC "
                    f"sells about {aggressive_export_kwh:.3f} kWh this slot. "
                    f"{gate_text}"
                )
                if not qualifies:
                    reason += (
                        f" It is below the {break_even_p:.1f}p house-offset "
                        "break-even, so another conservative slot would "
                        "normally be worth more."
                    )
            elif change_kind == "load_follow" and planned_slot_actions is not None:
                status = "conservative"
                status_label = "CONSERVATIVE"
                status_class = "status-normal"
                reason = (
                    "Conservative house coverage — about 3 A, using "
                    f"{abs(delta):.1f}% of SoC this slot and stopping "
                    f"at the {house_floor_soc:.0f}% buffer floor."
                )
                if qualifies:
                    reason += (
                        f" Its {rate:.1f}p export price qualifies, but the "
                        "remaining budget went to higher-priced slots."
                    )
            elif change_kind == "idle":
                if qualifies:
                    status = "skipped"
                    status_label = "QUALIFIES"
                    status_class = "status-skipped"
                    if priority_headroom is None:
                        reason = (
                            "Qualifies on price, but the battery state of "
                            "charge is unknown, so no headroom can be "
                            "committed."
                        )
                    elif priority_headroom <= 0:
                        reason = (
                            f"Qualifies at {rate:.1f}p, but the no-load "
                            f"baseline already reaches {baseline_projection:.0f}% "
                            f"at 23:30, at or below the "
                            f"{bulk_floor_soc:.0f}% bulk floor, so "
                            "there is no headroom."
                        )
                    else:
                        reason = (
                            f"Qualifies at {rate:.1f}p, but the "
                            f"{priority_headroom:.1f}% headroom above the "
                            f"{bulk_floor_soc:.0f}% bulk floor was "
                            "used by higher-priced slots. The remaining "
                            f"budget is below the {house_floor_soc:.0f}% "
                            "buffer floor, so it stays idle rather than "
                            "load-following."
                        )
                else:
                    status = "idle"
                    status_label = "IDLE"
                    status_class = "status-normal"
                    if rate < min_export_rate_p:
                        reason = (
                            f"Left idle — {rate:.1f}p is below the "
                            f"{min_export_rate_p:.1f}p export minimum; the "
                            "house imports in this slot."
                        )
                    else:
                        reason = (
                            "Left idle to protect the "
                            f"{house_floor_soc:.0f}% buffer floor — "
                            f"{rate:.1f}p is below the "
                            f"{break_even_p:.1f}p house-offset break-even, "
                            "and the remaining budget went to higher-value "
                            "export slots. The house imports."
                        )
            elif qualifies:
                status = "skipped"
                status_label = "QUALIFIES"
                status_class = "status-skipped"
                if priority_headroom is None:
                    reason = (
                        "Qualifies on price, but the battery state of charge "
                        "is unknown, so no headroom can be committed."
                    )
                elif priority_headroom <= 0:
                    reason = (
                        f"Qualifies at {rate:.1f}p, but the session-aware "
                        f"23:30 projection ({baseline_projection:.0f}%) is at "
                        f"or below the {absolute_min_soc:.0f}% absolute "
                        "minimum, so there is no headroom."
                    )
                else:
                    reason = (
                        f"Qualifies at {rate:.1f}p, but the "
                        f"{priority_headroom:.1f}% headroom above the "
                        f"{bulk_floor_soc:.0f}% bulk floor was used by "
                        "higher-priced slots."
                    )
            else:
                status = "not_selected"
                status_label = "NOT SELECTED"
                status_class = "status-normal"
                if rate < min_export_rate_p:
                    reason = (
                        f"Below the {min_export_rate_p:.1f}p export minimum."
                    )
                elif headroom is None:
                    reason = "The battery state of charge is unknown."
                elif headroom <= 0:
                    if planned_priority_slots:
                        reason = (
                            f"Not selected — the high-value priority slots used "
                            f"the reserve below the {target_soc:.0f}% target."
                        )
                    else:
                        reason = (
                            f"Not selected — the 23:30 projection is at or "
                            f"below the {target_soc:.0f}% export floor."
                        )
                else:
                    reason = (
                        f"{rate:.1f}p is below the {break_even_p:.1f}p "
                        "house-offset break-even; the spare headroom went to "
                        "higher-priced priority slots."
                    )

            rows.append(
                {
                    "slot": slot,
                    "time": self._slot_range_label(slot),
                    "kind": change_kind,
                    "kind_label": {
                        "away": "EV away",
                        "free_import": "Free import",
                        "grid_support": "Grid support",
                        "planned_export": "Export",
                        "aggressive": "Aggressive",
                        "load_follow": (
                            "Conservative"
                            if planned_slot_actions is not None
                            else "Normal"
                        ),
                        "idle": "Idle",
                    }.get(change_kind, change_kind),
                    "status": status,
                    "status_label": status_label,
                    "status_class": status_class,
                    "export_price_p": rate,
                    "import_price_p": import_price_p,
                    "break_even_p": break_even_p,
                    "aggressive_activation_w": (
                        aggressive_gate["activation_w"]
                        if aggressive_gate is not None
                        else None
                    ),
                    "aggressive_hurdle_p": (
                        aggressive_gate["hurdle_p"]
                        if aggressive_gate is not None
                        else None
                    ),
                    "qualifies": qualifies,
                    "planned": planned,
                    "exported": exported,
                    "off_peak": off_peak,
                    "soc_delta": delta,
                    "projected_soc_after": projected,
                    "revenue_gbp": revenue_gbp,
                    "gain_gbp": gain_gbp,
                    "gain_p_per_kwh": gain_p_per_kwh,
                    "reason": reason,
                }
            )

        planned_rows = [row for row in rows if row["planned"]]
        aggressive_rows = [
            row for row in rows if row["kind"] == "aggressive"
        ]
        skipped_qualifying = [
            row
            for row in rows
            if row["qualifies"]
            and not row["planned"]
            and row["status"] == "skipped"
        ]
        options = sorted(
            [
                row
                for row in rows
                if row["kind"] in (
                    "load_follow",
                    "planned_export",
                    "aggressive",
                    "idle",
                )
                and not row["off_peak"]
                and row["export_price_p"] is not None
            ],
            key=lambda row: (-row["export_price_p"], row["slot"]),
        )

        additional_cost = export_loss

        if current_soc is None:
            diagnosis = (
                "The battery state of charge is unknown, so the controller "
                "cannot calculate a 23:30 projection or commit export headroom."
            )
        elif start_slot >= 47:
            diagnosis = (
                "No export slots remain today: the export window closes at "
                "23:30 (slot 47)."
            )
        elif not rate_by_slot:
            diagnosis = (
                "No Agile Outgoing prices are loaded, so the planner has no "
                "profitable slots to choose from."
            )
        elif not planned_rows:
            if aggressive_rows:
                diagnosis = (
                    f"No full export slot fits, but {len(aggressive_rows)} "
                    "high-value slot(s) are planned for aggressive "
                    "load-following: if the house load reaches the gate, the "
                    "house is covered and the small surplus is exported. This "
                    f"spends {aggressive_soc_loss:.2f}% of SoC per slot "
                    f"instead of {export_loss:.1f}% for a bulk export."
                )
            elif priority_headroom is None:
                diagnosis = (
                    "No export is planned because the battery state of charge "
                    "is unknown."
                )
            elif priority_headroom <= 0:
                diagnosis = (
                    "No export is planned. With ordinary slots idle, the "
                    "weakest point before 23:30 is at or below the "
                    f"{bulk_floor_soc:.0f}% bulk floor, so there is no "
                    "headroom to spend."
                )
                if skipped_qualifying:
                    diagnosis += (
                        f" {len(skipped_qualifying)} slot(s) beat the "
                        f"{default_break_even_p:.1f}p house-offset break-even, "
                        "but exporting in them would breach the bulk "
                        "discharge floor."
                    )
            elif priority_headroom < additional_cost:
                diagnosis = (
                    f"No export is planned. The no-load baseline leaves "
                    f"{priority_headroom:.1f}% above the "
                    f"{bulk_floor_soc:.0f}% bulk floor, which is less "
                    f"than the {additional_cost:.1f}% cost of one export slot."
                )
                if skipped_qualifying:
                    diagnosis += (
                        f" {len(skipped_qualifying)} slot(s) beat the "
                        f"{default_break_even_p:.1f}p house-offset break-even."
                    )
            elif skipped_qualifying:
                diagnosis = (
                    f"No export is planned even though "
                    f"{priority_headroom:.1f}% is available above the "
                    f"{bulk_floor_soc:.0f}% bulk floor. "
                    f"{len(skipped_qualifying)} slot(s) beat the "
                    f"{default_break_even_p:.1f}p house-offset break-even, but "
                    "none could be fitted without crossing the floor."
                )
            else:
                diagnosis = (
                    f"No export is planned. The no-load baseline leaves "
                    f"{priority_headroom:.1f}% above the "
                    f"{bulk_floor_soc:.0f}% bulk floor, but no future "
                    f"slot reaches the {min_export_rate_p:.1f}p export minimum."
                )
        else:
            diagnosis = (
                f"{len(planned_rows)} export slot(s) planned. With ordinary "
                f"slots idle, the day ends at {baseline_projection:.0f}%; the "
                f"plan ends at {plan_projection:.0f}%. Planned exports may "
                f"spend down to the {bulk_floor_soc:.0f}% bulk floor; house "
                f"and grid-load coverage may spend down to the "
                f"{house_floor_soc:.0f}% buffer floor with either bias."
            )
            if aggressive_rows:
                diagnosis += (
                    f" {len(aggressive_rows)} high-value slot(s) are also "
                    "planned for aggressive load-following; they only run if "
                    "the live house import reaches their break-even."
                )
            if skipped_qualifying:
                diagnosis += (
                    f" {len(skipped_qualifying)} qualifying slot(s) are left "
                    "idle because the export budget was used by higher-priced "
                    "slots."
                )

        if any(row["kind"] == "idle" for row in rows):
            # Idle means "no battery discharge" in the plan, not "no solar".
            # Say so once for the table instead of repeating it in every row.
            # The charge floor is price-dependent, so do not imply a fixed 3 A.
            diagnosis += (
                " Idle rows stop battery discharge, not solar charging: "
                "surplus is still harvested when it beats exporting at the "
                "live price."
            )

        return {
            "start_slot": start_slot,
            "current_soc": current_soc,
            "baseline_projection": baseline_projection,
            "plan_projection": plan_projection,
            "target_soc": target_soc,
            "bulk_floor_soc": bulk_floor_soc,
            "house_floor_soc": house_floor_soc,
            "absolute_min_soc": absolute_min_soc,
            "headroom_soc": headroom,
            "priority_headroom_soc": priority_headroom,
            "planned_slots": sorted(
                slot for slot in planned_export_slots if start_slot <= slot < 47
            ),
            "forecast_days": forecast_days,
            "forecast_slots": forecast_slots,
            "aggressive_slots": sorted(
                row["slot"] for row in aggressive_rows
            ),
            "aggressive_activation_w": {
                row["slot"]: row["aggressive_activation_w"]
                for row in aggressive_rows
            },
            "aggressive_hurdle_p": {
                row["slot"]: row["aggressive_hurdle_p"]
                for row in aggressive_rows
            },
            "aggressive_conditional": bool(aggressive_rows),
            "qualifying_slots": sorted(priority_slots),
            "skipped_qualifying_slots": [
                row["slot"] for row in skipped_qualifying
            ],
            "slot_export_kwh": slot_export_kwh,
            "aggressive_export_kwh": aggressive_export_kwh,
            "aggressive_soc_loss_percent": aggressive_soc_loss,
            "aggressive_extra_soc_loss_percent": (
                self._aggressive_extra_soc_loss_percent()
            ),
            "export_soc_loss_percent": export_loss,
            "non_export_soc_loss_percent": non_export_loss,
            "full_charge_soc_gain_percent": full_charge_gain,
            "additional_export_soc_cost_percent": additional_cost,
            "min_export_rate_p": min_export_rate_p,
            "default_break_even_p": default_break_even_p,
            "selected_revenue_gbp": sum(
                row["revenue_gbp"] or 0.0
                for row in planned_rows + aggressive_rows
            ),
            "selected_gain_gbp": sum(
                row["gain_gbp"] or 0.0
                for row in planned_rows + aggressive_rows
            ),
            "diagnosis": diagnosis,
            "rows": rows,
            "options": options,
        }

    def get_decision_explanation(self) -> dict:
        """Return a frozen, plain-language explanation of the last decision.

        The dashboard calls this once when ``/decision`` is loaded.  The
        snapshot is deep-copied, so the explanation cannot change under the
        reader while they study it.  The numbers are taken from the snapshot
        wherever possible and from the same helpers the control loop used, so
        the page and the decision cannot disagree.
        """
        snapshot = self._decision_snapshot
        if snapshot is None:
            return {
                "available": False,
                "message": (
                    "No control decision has been recorded yet. The controller "
                    "writes one on its first control cycle; reload this page "
                    "after a few seconds."
                ),
            }

        snap = copy.deepcopy(snapshot)
        slot = snap.updated_at.hour * 2 + (1 if snap.updated_at.minute >= 30 else 0)
        slot_label = self._slot_range_label(slot)
        cap = (
            snap.charge_cap_percent
            if snap.charge_cap_percent is not None
            else self.charge_cap_percent()
        )
        import_p = (
            snap.import_rate_p
            if snap.import_rate_p is not None
            else (
                self._import_cheap_p()
                if self.is_off_peak(snap.updated_at.hour * 60 + snap.updated_at.minute)
                else self._import_standard_p()
            )
        )
        export_p = max(0.0, snap.current_rate_p or 0.0)
        if snap.decision_tier in (
            "free", "off_peak", "unknown_soc", "protection"
        ):
            # These branches store the import price (or nothing) in
            # ``current_rate_p``.  The explanation still needs the real export
            # price for the state table and the discharge comparison.
            export_p = max(0.0, self._current_export_rate_p(slot))
        target_p = snap.target_rate_p
        target_label = (
            self._slot_range_label(snap.target_slot)
            if snap.target_slot is not None
            else None
        )
        margin = self.MIN_PROFIT_MARGIN_P_PER_KWH
        min_discharge_a = float(self.MIN_DISCHARGE_CURRENT)
        min_discharge_w = min_discharge_a * 240.0
        stored_cost_p = (
            snap.stored_cost_p
            if snap.stored_cost_p is not None
            else self._delivered_cost_per_kwh_p()
        )
        if (
            snap.discharge_aggressive
            and snap.decision_tier
            not in (
                "planned_export",
                "export_priority",
                "export_reserve",
                "grid_support",
            )
        ):
            # Aggressive load-following values the energy at its best
            # uncommitted export alternative, so the answer page must use the
            # same hurdle as the live gate rather than the ledger alone.
            gate = self._aggressive_slot_gate(slot)
            stored_cost_p = max(0.0, gate["hurdle_p"] - margin)
        hurdle_p = stored_cost_p + margin
        harvest_a = snap.harvest_current_a
        voltage = (
            snap.voltage_v if snap.voltage_v and snap.voltage_v > 0 else 240.0
        )
        charge_floor_a = snap.charge_min_a
        charge_activation_w = (
            snap.charge_activation_w
            if snap.charge_activation_w is not None
            else self._charge_activation_w_for_current(charge_floor_a or 0.0)
        )
        if charge_floor_a and not charge_activation_w:
            # The store branch always records one, but a snapshot written
            # before that field existed should still explain the floor.
            charge_activation_w = self._charge_activation_w_for_current(
                charge_floor_a
            )
        at_cap = snap.soc_percent >= cap if snap.soc_percent >= 0 else False

        self_use_rt = (
            self.EFFICIENCY_MODEL.round_trip_efficiency(
                harvest_a or self.SOLAR_CHARGE_REFERENCE_CURRENT,
                self.SELF_USE_DISCHARGE_REFERENCE_CURRENT,
            )
            if harvest_a is not None
            else None
        )
        self_use_value_p = (
            self.self_use_value_threshold_p(harvest_a)
            if harvest_a is not None
            else None
        )
        export_rt = self.solar_export_round_trip(harvest_a)
        store_value_p = (
            (target_p - margin) * export_rt
            if target_p is not None and target_p > 0
            else None
        )

        steps: list[dict] = []

        def add_step(
            title: str,
            question: str,
            calculation: str,
            result: str,
            conclusion: str,
        ) -> None:
            steps.append(
                {
                    "title": title,
                    "question": question,
                    "calculation": calculation,
                    "result": result,
                    "conclusion": conclusion,
                }
            )

        def surplus_text(value: Optional[float]) -> Optional[str]:
            """Readable grid balance: negative is a house import, not surplus."""
            if value is None:
                return None
            if value < 0:
                return f"{abs(value):.0f} W house import (no surplus)"
            return f"{value:.0f} W surplus"

        def discharge_step() -> None:
            activation = snap.discharge_activation_w
            if activation is None:
                add_step(
                    "When does the battery start powering the home?",
                    "Discharging cannot follow a house load below the "
                    f"Wallbox's {min_discharge_a:.0f} A minimum.",
                    "No activation threshold was recorded for this decision.",
                    "Unknown.",
                    "The next control cycle will record one.",
                )
                return
            if activation >= self.NEVER_DISCHARGE_ACTIVATION_W:
                add_step(
                    "When does the battery start powering the home?",
                    "Would discharging save more than the energy costs?",
                    f"Stored energy costs {stored_cost_p:.1f}p/kWh delivered "
                    f"+ {margin:.1f}p margin = {hurdle_p:.1f}p/kWh. The import "
                    f"it would avoid costs {import_p:.1f}p/kWh.",
                    f"{hurdle_p:.1f}p ≥ {import_p:.1f}p, so every kWh "
                    "discharged would cost more than it saves.",
                    "Discharge is disabled. The planner exports only when a "
                    "sale clears the stored cost on its own.",
                )
                return
            if activation <= 0:
                add_step(
                    "When does the battery start powering the home?",
                    "Would the forced minimum output already cover the stored "
                    "energy?",
                    f"The {min_discharge_a:.0f} A minimum is "
                    f"{min_discharge_w:.0f} W. The surplus it cannot use is "
                    f"exported at {export_p:.1f}p/kWh. Stored energy costs "
                    f"{stored_cost_p:.1f}p/kWh delivered + {margin:.1f}p "
                    f"margin = {hurdle_p:.1f}p/kWh.",
                    f"{export_p:.1f}p ≥ {hurdle_p:.1f}p, so the exported "
                    "surplus alone covers the stored cost.",
                    "Any house import justifies starting discharge. "
                    "Answer ≥0 W because the exported surplus alone covers "
                    "the stored cost, so start immediately.",
                )
                return
            spread_p = import_p - export_p
            bias_a = self.AGGRESSIVE_DISCHARGE_BIAS_A
            bias_w = bias_a * voltage
            if spread_p <= 0:
                calculation = (
                    f"The import price ({import_p:.1f}p) is not above the "
                    f"export price ({export_p:.1f}p), so there is no saving "
                    "to recover."
                )
            else:
                clamped_w = (
                    min_discharge_w * (hurdle_p - export_p) / spread_p
                )
                if not snap.discharge_aggressive:
                    calculation = (
                        f"{min_discharge_w:.0f} W × ({hurdle_p:.1f}p − "
                        f"{export_p:.1f}p) ÷ ({import_p:.1f}p − "
                        f"{export_p:.1f}p) = {clamped_w:.0f} W. Conservative "
                        f"discharge refuses to start below the "
                        f"{min_discharge_w:.0f} W minimum, so the floor is "
                        f"{max(clamped_w, min_discharge_w):.0f} W."
                    )
                elif clamped_w <= min_discharge_w - bias_w:
                    calculation = (
                        f"{min_discharge_w:.0f} W × ({hurdle_p:.1f}p − "
                        f"{export_p:.1f}p) ÷ ({import_p:.1f}p − "
                        f"{export_p:.1f}p) = {clamped_w:.0f} W."
                    )
                else:
                    calculation = (
                        f"The {bias_a:.1f} A bias already exports "
                        f"{bias_w:.0f} W at this load. Allowing half an amp "
                        "for the Wallbox's whole-amp steps: "
                        f"({bias_w:.0f} W + {voltage / 2:.0f} W) × "
                        f"({hurdle_p:.1f}p − {export_p:.1f}p) ÷ "
                        f"({import_p:.1f}p − {hurdle_p:.1f}p) = "
                        f"{activation:.0f} W."
                    )
            add_step(
                "When does the battery start powering the home?",
                "The Wallbox cannot run below "
                f"{min_discharge_a:.0f} A (≈{min_discharge_w:.0f} W). Below "
                "the break-even load, the surplus it exports costs more than "
                "the import it avoids.",
                calculation,
                f"Break-even house import = {activation:.0f} W.",
                f"Answer {activation:.0f} W because that is the point where "
                "the import avoided plus the exported surplus exactly covers "
                "the cost of the stored energy.",
            )

        def charge_step_store() -> None:
            if at_cap:
                add_step(
                    "Will the car take any charge?",
                    f"Is the battery below its {cap:.0f}% charge cap?",
                    f"State of charge = {snap.soc_percent}%; cap = {cap:.0f}%.",
                    f"{snap.soc_percent}% is at or above {cap:.0f}%.",
                    "No charging, from solar or grid. The pack is full enough.",
                )
                return
            floor = charge_floor_a if charge_floor_a is not None else 3.0
            activation = charge_activation_w
            add_step(
                "When will the car start charging from surplus?",
                "How strong must the solar surplus be before charging starts?",
                f"The charge floor is {floor:.0f} A. "
                f"{floor:.0f} A × 240 V = {activation:.0f} W.",
                f"Charging starts at ≥{floor:.0f} A surplus "
                f"(≈{activation:.0f} W).",
                "Below that the surplus is left to export. The charge and "
                "discharge ranges are independent, so the car can charge from "
                "a strong surplus while the house still runs from the battery.",
            )

        def charge_step_no_store() -> None:
            if at_cap:
                add_step(
                    "Will the car take any charge?",
                    f"Is the battery below its {cap:.0f}% charge cap?",
                    f"State of charge = {snap.soc_percent}%; cap = {cap:.0f}%.",
                    f"{snap.soc_percent}% is at or above {cap:.0f}%.",
                    "No charging. The charge range is closed to 0 A.",
                )
                return
            if not charge_floor_a:
                add_step(
                    "Will the car take any charge?",
                    "Is there any charge current at which keeping the solar "
                    "beats selling it now?",
                    f"The best measured self-use value is "
                    f"{self._best_self_use_value_p()[0]:.1f}p after the round "
                    f"trip; the export price now is {export_p:.1f}p.",
                    f"No measured current clears {export_p:.1f}p.",
                    "The charge range is closed to 0 A. The surplus is sold "
                    "rather than stored.",
                )
                return
            floor = charge_floor_a
            activation = charge_activation_w
            current_surplus = snap.surplus_w
            current_harvest = snap.harvest_current_a
            waiting = (
                (current_harvest is not None and current_harvest < floor)
                or (
                    current_surplus is not None
                    and current_surplus < activation
                )
            )
            observed = []
            if current_harvest is not None:
                observed.append(f"{current_harvest:.0f} A harvest estimate")
            if current_surplus is not None:
                surplus_label = surplus_text(current_surplus)
                if surplus_label is not None:
                    observed.append(surplus_label)
            observed_text = (
                " and ".join(observed) if observed else "no live power sample"
            )
            add_step(
                "Can today's surplus reach the charging floor?",
                "Is the live surplus strong enough to start charging?",
                f"Floor = {floor:.0f} A (≈{activation:.0f} W). "
                f"Observed: {observed_text}.",
                (
                    f"No: {observed_text} is below the floor."
                    if waiting
                    else f"Yes: {observed_text} reaches the floor."
                ),
                (
                    "The floor stays armed for a stronger surplus later, but "
                    "the car is not charging yet."
                    if waiting
                    else "The car charges at the floor current, without "
                    "importing from the grid."
                ),
            )

        # ---- Branch-specific reasoning -------------------------------------
        if snap.decision_tier == "shortfall":
            projected = snap.projected_soc_at_2330
            floor = snap.house_floor_soc
            bulk = snap.target_soc_percent
            if projected is not None:
                projection_text = f"{math.floor(projected)}%"
                comparison = (
                    f"Projected 23:30 SoC = {projection_text}; buffer floor = "
                    f"{floor:.0f}%."
                    if floor is not None
                    else f"Projected 23:30 SoC = {projection_text}."
                )
                conclusion = (
                    "The projection is below the buffer floor, so the pack must "
                    "not be spent on exports or extra charging."
                    if floor is not None and projected < floor
                    else "The projection is below the target, so the controller "
                    "keeps a conservative margin."
                )
            else:
                comparison = "The 23:30 projection is unavailable."
                conclusion = (
                    "Without a projection the controller conserves energy "
                    "rather than risk running the house from the grid."
                )
            add_step(
                "Will the battery last until 23:30?",
                "The controller projects the state of charge at the end of "
                "the cheap window and compares it with the buffer floor.",
                (
                    f"Buffer floor = {floor:.0f}%; bulk floor = "
                    f"{bulk:.0f}%."
                    if bulk is not None and floor is not None
                    else comparison
                ),
                comparison,
                conclusion,
            )
            if at_cap:
                add_step(
                    "Will the car take any charge?",
                    f"Is the battery below its {cap:.0f}% charge cap?",
                    f"State of charge = {snap.soc_percent}%; cap = {cap:.0f}%.",
                    f"{snap.soc_percent}% is at or above {cap:.0f}%.",
                    "No charging. The charge range is closed to 0 A.",
                )
            elif charge_floor_a and charge_floor_a > 0:
                add_step(
                    "Will the car take any charge?",
                    "Can the pack accept solar without risking the 23:30 floor?",
                    f"SoC {snap.soc_percent}% is below the {cap:.0f}% cap. "
                    f"The break-even charge floor is {charge_floor_a:.0f} A "
                    f"(≈{charge_activation_w:.0f} W) at the live export price.",
                    f"Charging is allowed from surplus at "
                    f"≥{charge_floor_a:.0f} A (≈{charge_activation_w:.0f} W).",
                    "The car absorbs only what the roof provides above the "
                    "break-even floor; it does not import at the peak price.",
                )
            else:
                add_step(
                    "Will the car take any charge?",
                    "Is any measured solar current worth keeping right now?",
                    f"SoC {snap.soc_percent}% is below the {cap:.0f}% cap, "
                    f"but no measured current clears the {export_p:.1f}p "
                    "export price now.",
                    "No. The surplus is worth more exported.",
                    "The charge range is closed; the car does not store the "
                    "surplus at a poor round-trip efficiency.",
                )
            discharge_step()
            answer = {
                "heading": "Conserve energy for the house",
                "summary": (
                    f"The pack is projected to finish below its "
                    f"{floor:.0f}% buffer floor, so today's energy is kept for "
                    "the house rather than sold or used to charge the car."
                    if floor is not None
                    and projected is not None
                    and projected < floor
                    else (
                        f"The pack is projected to finish at "
                        f"{projection_text}, below its {bulk:.0f}% bulk "
                        "target, so the controller covers the house "
                        "conservatively without spending the remaining "
                        "reserve."
                        if bulk is not None
                        else "The pack is projected to be short of energy, so "
                        "it is kept for the house."
                    )
                ),
                "charge": self._answer_charge(
                    snap, charge_floor_a, charge_activation_w, at_cap, cap
                ),
                "discharge": self._answer_discharge(
                    snap.discharge_activation_w,
                    hurdle_p,
                    import_p,
                    export_p,
                    min_discharge_w,
                ),
            }

        elif snap.decision_tier == "export_reserve":
            pending = sorted(
                export_slot
                for export_slot in (snap.planned_export_slots or [])
                if export_slot >= slot
                and export_slot in self._export_priority_slots(slot)
            )
            target_slot = snap.target_slot
            target_rate_p = snap.target_rate_p or 0.0
            break_even_p = self.export_house_break_even_p(import_p)
            projected = snap.projected_soc_at_2330
            floor = snap.house_floor_soc
            projection_text = (
                f"{math.floor(projected)}%"
                if projected is not None
                else "below the floor"
            )
            slot_text = ", ".join(
                self._slot_range_label(export_slot)
                for export_slot in pending[:3]
            )
            if len(pending) > 3:
                slot_text += f" (+{len(pending) - 3} more)"
            add_step(
                "Why is the house load not covered now?",
                "Is the stored energy worth more in a later high-value export?",
                (
                    f"Importing now avoids {import_p:.1f}p through the house "
                    f"at {self.self_use_discharge_efficiency() * 100:.1f}%. "
                    f"Exporting later sells through "
                    f"{self.export_discharge_efficiency() * 100:.1f}% at "
                    f"{target_rate_p:.1f}p. Break-even = "
                    f"{self.self_use_discharge_efficiency() * 100:.1f}% ÷ "
                    f"{self.export_discharge_efficiency() * 100:.1f}% × "
                    f"{import_p:.1f}p = {break_even_p:.1f}p."
                ),
                f"Export {target_rate_p:.1f}p ≥ break-even {break_even_p:.1f}p.",
                "The later export is worth more per stored kWh, so the pack is "
                "held for it and the house imports for now.",
            )
            if floor is not None:
                add_step(
                    "Will the battery last until 23:30?",
                    "Does pausing house discharge protect the planned export?",
                    (
                        f"Projected 23:30 SoC = {projection_text}; buffer floor = "
                        f"{floor:.0f}%. Planned high-value slots: "
                        f"{slot_text or 'none'}."
                    ),
                    f"{projection_text} is below the {floor:.0f}% buffer floor.",
                    "Yes. The planned export slots are reserved rather than "
                    "spent on the house at the 3 A minimum.",
                )
            answer = {
                "heading": "Reserve the pack for high-value export",
                "summary": (
                    f"The pack is projected to finish at {projection_text}, "
                    f"below its {floor:.0f}% buffer floor, but the planned "
                    f"export at {target_rate_p:.1f}p beats covering the house "
                    f"at {import_p:.1f}p. House load is imported for now."
                    if floor is not None
                    else "The pack is projected to be short of energy, but a "
                    "later high-value export is worth more than covering the "
                    "house now."
                ),
                "charge": self._answer_charge(
                    snap, charge_floor_a, charge_activation_w, at_cap, cap
                ),
                "discharge": {
                    "headline": "Do not discharge — holding for export",
                    "because": (
                        f"The planned export at {target_rate_p:.1f}p clears "
                        f"the {break_even_p:.1f}p house-offset break-even, so "
                        "the pack is not spent covering the house first."
                    ),
                },
            }

        elif snap.store_decision:
            add_step(
                "What is the surplus worth if we sell it now?",
                "The alternative to storing is exporting the solar immediately.",
                f"Export price = {export_p:.1f}p/kWh.",
                f"{export_p:.1f}p/kWh.",
                "Every other option has to beat this value.",
            )
            if self_use_value_p is not None and self_use_rt is not None:
                add_step(
                    "What is the surplus worth if the house uses it later?",
                    "Storing the solar to cover the house avoids importing at "
                    "the peak rate.",
                    f"(best remaining import {self._best_remaining_import_p():.1f}p − {margin:.1f}p "
                    f"margin) × {self_use_rt * 100:.0f}% round trip at "
                    f"{harvest_a:.0f} A = {self_use_value_p:.1f}p/kWh.",
                    f"{self_use_value_p:.1f}p/kWh.",
                    (
                        f"That beats {export_p:.1f}p now."
                        if self_use_value_p > export_p
                        else f"That does not beat {export_p:.1f}p now."
                    ),
                )
            if store_value_p is not None:
                add_step(
                    "What is the surplus worth if we store it for a later sale?",
                    "The later slot is the best unused export price still "
                    "ahead of us.",
                    f"({target_p:.1f}p at {target_label} − {margin:.1f}p "
                    f"margin) × {export_rt * 100:.0f}% round trip at "
                    f"{harvest_a:.0f} A = {store_value_p:.1f}p/kWh.",
                    f"{store_value_p:.1f}p/kWh.",
                    (
                        f"That beats {export_p:.1f}p now, so storing for the "
                        "later slot wins."
                        if store_value_p > export_p
                        else f"That does not beat {export_p:.1f}p now."
                    ),
                )
            tier = snap.decision_tier
            if tier == "storage floor":
                because = (
                    f"Export at {export_p:.1f}p is below the "
                    f"{self.STORAGE_FLOOR_THRESHOLD_P:.1f}p floor, so selling "
                    "now is not worth doing. The surplus is stored."
                )
            elif tier == "self-use":
                remaining_slots = max(0, 47 - slot)
                dynamic_floor = (
                    config.BULK_FLOOR_SOC
                    + remaining_slots * self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
                )
                because = (
                    f"Keeping the solar is worth {self_use_value_p:.1f}p, "
                    f"above the {export_p:.1f}p export price, and SoC "
                    f"{snap.soc_percent}% is below the {dynamic_floor:.0f}% "
                    "curve for this time of day. Storing for the house wins."
                )
            else:
                because = (
                    f"The later {target_p:.1f}p sale is worth "
                    f"{store_value_p:.1f}p after the round trip, above the "
                    f"{export_p:.1f}p available now. Storing for the later "
                    "slot wins."
                    if store_value_p is not None and store_value_p > export_p
                    else f"Storing is worth at least {export_p:.1f}p after "
                    "the round trip, so holding the solar wins."
                )
            add_step(
                "Which option wins?",
                "Compare the values calculated above.",
                because,
                "Store the solar.",
                "The pack fills from surplus solar and sells or uses the "
                "energy later.",
            )
            charge_step_store()
            discharge_step()
            answer = {
                "heading": "Store the solar for later",
                "summary": because,
                "charge": {
                    "headline": (
                        "No charging — at the cap"
                        if at_cap
                        else f"Charge from surplus ≥"
                        f"{charge_floor_a or 3:.0f} A "
                        f"(≈{charge_activation_w:.0f} W)"
                    ),
                    "because": (
                        "The pack is at its charge cap."
                        if at_cap
                        else "The stored energy is worth more later than the "
                        "surplus is worth exported now."
                    ),
                },
                "discharge": self._answer_discharge(
                    snap.discharge_activation_w,
                    hurdle_p,
                    import_p,
                    export_p,
                    min_discharge_w,
                ),
            }

        elif not snap.store_decision and snap.decision_tier in (
            "storage floor", "self-use", "future export"
        ):
            add_step(
                "What is the surplus worth if we sell it now?",
                "The alternative to keeping the solar is exporting it "
                "immediately.",
                f"Export price = {export_p:.1f}p/kWh.",
                f"{export_p:.1f}p/kWh.",
                "Every other option has to beat this value.",
            )
            self_use_floor = self._minimum_harvest_charge_current_a(export_p)
            store_floor = (
                self._minimum_store_harvest_current_a(target_p, export_p)
                if target_p is not None and target_p > 0
                else None
            )
            if self_use_value_p is not None and self_use_rt is not None:
                add_step(
                    "What is the surplus worth if the house uses it later?",
                    "Storing the solar to cover the house avoids importing at "
                    "the peak rate.",
                    f"(best remaining import {self._best_remaining_import_p():.1f}p − {margin:.1f}p "
                    f"margin) × {self_use_rt * 100:.0f}% round trip at "
                    f"{harvest_a:.0f} A = {self_use_value_p:.1f}p/kWh.",
                    f"{self_use_value_p:.1f}p/kWh.",
                    (
                        f"That beats {export_p:.1f}p at the current "
                        f"{harvest_a:.0f} A harvest."
                        if self_use_value_p > export_p
                        else f"At the current {harvest_a:.0f} A harvest that "
                        f"does not beat {export_p:.1f}p; the value rises with "
                        "a stronger surplus."
                    ),
                )
            if store_value_p is not None:
                add_step(
                    "What is the surplus worth if we store it for a later sale?",
                    "The later slot is the best unused export price still "
                    "ahead of us.",
                    f"({target_p:.1f}p at {target_label} − {margin:.1f}p "
                    f"margin) × {export_rt * 100:.0f}% round trip at "
                    f"{harvest_a:.0f} A = {store_value_p:.1f}p/kWh.",
                    f"{store_value_p:.1f}p/kWh.",
                    (
                        f"That beats {export_p:.1f}p at the current "
                        f"{harvest_a:.0f} A harvest, but only above the "
                        "break-even charge current."
                        if store_value_p > export_p
                        else f"At the current {harvest_a:.0f} A harvest that "
                        f"does not beat {export_p:.1f}p."
                    ),
                )
            break_even_bits = []
            if self_use_floor is not None:
                break_even_bits.append(
                    f"self-use first clears at {self_use_floor:.0f} A, where "
                    f"it is worth "
                    f"{self.self_use_value_threshold_p(self_use_floor):.1f}p"
                )
            else:
                break_even_bits.append("self-use never clears at any measured current")
            if store_floor is not None:
                break_even_bits.append(
                    f"the later sale first clears at {store_floor:.0f} A, "
                    f"where it is worth "
                    f"{(target_p - margin) * self.solar_export_round_trip(store_floor):.1f}p"
                )
            elif target_p is not None and target_p > 0:
                break_even_bits.append(
                    "the later sale never clears at any measured current"
                )
            floor = charge_floor_a
            if floor and self_use_floor is not None and floor == self_use_floor:
                value_at_floor = self.self_use_value_threshold_p(floor)
            elif (
                floor
                and store_floor is not None
                and floor == store_floor
            ):
                value_at_floor = (
                    (target_p - margin) * self.solar_export_round_trip(floor)
                )
            else:
                value_at_floor = None
            add_step(
                "Where is the break-even for charging?",
                "At what surplus current does keeping the solar start to beat "
                "selling it?",
                "Efficiency rises with current, so the test is monotonic: "
                + "; ".join(break_even_bits) + ".",
                (
                    f"Charging onset = {floor:.0f} A (≈"
                    f"{self._charge_activation_w_for_current(floor):.0f} W), "
                    f"where the surplus is worth {value_at_floor:.1f}p against "
                    f"{export_p:.1f}p now."
                    if floor and value_at_floor is not None
                    else (
                        f"Charging onset = {floor:.0f} A (≈"
                        f"{self._charge_activation_w_for_current(floor):.0f} W)."
                        if floor
                        else "No measured current clears the export price."
                    )
                ),
                (
                    "The stronger the surplus, the more of it survives the "
                    "round trip and the more valuable it is. The floor is the "
                    "first whole-amp step that wins."
                    if floor
                    else "The surplus is worth more sold now than stored."
                ),
            )
            charge_step_no_store()
            discharge_step()
            if at_cap:
                heading = "Cover the house; do not charge"
                summary = (
                    f"The pack is already at its {cap:.0f}% charge cap, so "
                    "extra solar cannot be stored. It is exported and the "
                    "battery covers the house."
                )
            elif not charge_floor_a:
                heading = (
                    "Sell the surplus; no measured current beats the export "
                    "price"
                )
                summary = (
                    f"This surplus is worth more exported at {export_p:.1f}p "
                    "than kept for the house or a later sale."
                )
            else:
                waiting = (
                    (snap.harvest_current_a is not None
                     and snap.harvest_current_a < charge_floor_a)
                    or (snap.surplus_w is not None
                        and snap.surplus_w < charge_activation_w)
                )
                if waiting:
                    heading = "Do not charge yet; sell the current surplus"
                    summary = (
                        f"Charging becomes worthwhile at "
                        f"≥{charge_floor_a:.0f} A "
                        f"(≈{charge_activation_w:.0f} W) of surplus. Today's "
                        "surplus is below that, so the floor is armed for a "
                        "stronger surplus later."
                    )
                else:
                    heading = "Charge from surplus and cover the house"
                    summary = (
                        f"Surplus at or above {charge_floor_a:.0f} A "
                        f"(≈{charge_activation_w:.0f} W) is worth keeping."
                    )
            answer = {
                "heading": heading,
                "summary": summary,
                "charge": self._answer_charge(
                    snap, charge_floor_a, charge_activation_w, at_cap, cap
                ),
                "discharge": self._answer_discharge(
                    snap.discharge_activation_w,
                    hurdle_p,
                    import_p,
                    export_p,
                    min_discharge_w,
                ),
            }

        elif snap.decision_tier == "absolute_floor":
            absolute_floor = self.hard_floor_soc()
            projected = snap.projected_soc_at_2330
            if snap.soc_percent <= absolute_floor:
                comparison = (
                    f"SoC {snap.soc_percent}% is at or below the "
                    f"{absolute_floor:.0f}% hard floor."
                )
            elif projected is not None:
                comparison = (
                    f"Projected 23:30 SoC {math.floor(projected)}% is below "
                    f"the {absolute_floor:.0f}% hard floor."
                )
            else:
                comparison = (
                    f"The pack is at or below the {absolute_floor:.0f}% "
                    "hard floor."
                )
            add_step(
                "Why is the pack not discharging?",
                "Can the pack still cover the house or export today?",
                comparison,
                "Discharge is inhibited.",
                "The hard floor is the protection limit: the controller stops "
                "discharging and exporting there even when the price is "
                "attractive. Surplus solar may still refill the pack.",
            )
            solar_floor_a = (
                float(charge_floor_a)
                if charge_floor_a is not None
                else float(self.SOLAR_CHARGE_REFERENCE_CURRENT)
            )
            solar_activation_w = (
                charge_activation_w
                if charge_activation_w is not None
                else self._charge_activation_w_for_current(solar_floor_a)
            )
            if not at_cap and solar_floor_a > 0:
                add_step(
                    "Will the car still take surplus solar?",
                    "Does the hard floor close the charge path as well?",
                    f"Discharge floor = {absolute_floor:.0f}%. Charge floor = "
                    f"{solar_floor_a:.0f} A "
                    f"(≈{solar_activation_w:.0f} W); cap = {cap:.0f}%.",
                    f"Charging is allowed from surplus at "
                    f"≥{solar_floor_a:.0f} A "
                    f"(≈{solar_activation_w:.0f} W).",
                    "The floor stops discharge and export, not free solar. The "
                    "pack can refill during the day without importing at the "
                    "peak rate.",
                )
            elif not at_cap:
                add_step(
                    "Will the car still take surplus solar?",
                    "Does the hard floor close the charge path as well?",
                    f"Discharge floor = {absolute_floor:.0f}%. No measured "
                    f"charge current clears the {export_p:.1f}p export price "
                    "now.",
                    "The surplus is worth more exported, so charging stays off.",
                    "The hard floor stops discharge; it does not force "
                    "the pack to accept a poorly performing trickle charge.",
                )
            charge_answer = {
                "headline": (
                    "No charging — at the cap"
                    if at_cap
                    else (
                        f"Charge from surplus solar at ≥{solar_floor_a:.0f} A "
                        f"(≈{solar_activation_w:.0f} W)"
                        if solar_floor_a > 0
                        else "Do not charge — no solar current beats the export price"
                    )
                ),
                "because": self._solar_charge_floor_text(
                    at_cap=at_cap,
                    charge_min_a=solar_floor_a,
                    activation_w=solar_activation_w,
                ),
            }
            discharge_answer = {
                "headline": "Do not discharge",
                "because": (
                    f"The {absolute_floor:.0f}% hard floor is the protection "
                    "limit for discharge and export, regardless of the "
                    "quoted price."
                ),
            }
            answer = {
                "heading": "Hold at the hard floor",
                "summary": comparison,
                "charge": charge_answer,
                "discharge": discharge_answer,
            }

        elif snap.decision_tier == "export_priority":
            break_even_p = self.export_house_break_even_p(import_p)
            self_use_eff = self.self_use_discharge_efficiency()
            export_eff = self.export_discharge_efficiency()
            ratio = self_use_eff / export_eff if export_eff > 0 else 0.0
            add_step(
                "Why export instead of offsetting house load?",
                "Both options use the same stored energy. Which returns more "
                "per kWh?",
                f"Offsetting the house avoids {import_p:.1f}p of import "
                f"through ~{self.SELF_USE_DISCHARGE_REFERENCE_CURRENT:.0f} A "
                f"at {self_use_eff * 100:.1f}%. Exporting sells through "
                f"{self.EXPORT_REFERENCE_CURRENT:.0f} A at "
                f"{export_eff * 100:.1f}%. Break-even = "
                f"{self_use_eff * 100:.1f}% ÷ {export_eff * 100:.1f}% × "
                f"{import_p:.1f}p = {break_even_p:.1f}p.",
                f"Export {export_p:.1f}p ≥ break-even {break_even_p:.1f}p.",
                "Exporting returns more per stored kWh than offsetting the "
                "house, so this slot is exported at maximum rate.",
            )
            answer = {
                "heading": "Export beats offsetting the house",
                "summary": (
                    f"This slot pays {export_p:.1f}p/kWh, at or above the "
                    f"{break_even_p:.1f}p break-even for using the same "
                    "energy to avoid importing at the peak rate."
                ),
                "charge": {
                    "headline": "No charging",
                    "because": (
                        "The controller is exporting at the maximum rate for "
                        "this slot, so the charge range is closed."
                    ),
                },
                "discharge": {
                    "headline": (
                        f"Export at maximum rate "
                        f"({self.MAX_DISCHARGE_CURRENT:.0f} A)"
                    ),
                    "because": (
                        "Exporting returns more than offsetting house load, "
                        "so the stored energy is sold while the price clears "
                        "the break-even."
                    ),
                },
            }

        else:
            # Simple branches with a single reason: free energy, off-peak,
            # supplier support, protection, unknown SoC, or a planned export.
            add_step(
                "What state was the controller in?",
                "The decision came from a priority rule, before the ordinary "
                "store-or-sell comparison.",
                snap.reason or "No further detail was recorded.",
                snap.mode,
                "The rule applies directly; no break-even comparison is needed.",
            )
            if snap.decision_tier not in (
                "planned_export", "grid_support", "protection",
                "off_peak", "free", "unknown_soc",
            ):
                discharge_step()
            if snap.decision_tier in ("planned_export", "grid_support"):
                charge_answer = {
                    "headline": "No charging",
                    "because": (
                        "The controller is exporting at the maximum rate for "
                        "this slot, so the charge range is closed."
                    ),
                }
                discharge_answer = {
                    "headline": (
                        f"Export at maximum rate "
                        f"({self.MAX_DISCHARGE_CURRENT:.0f} A)"
                    ),
                    "because": (
                        "This is a planned export slot priced at "
                        f"{export_p:.1f}p/kWh."
                        if snap.decision_tier == "planned_export"
                        else "The supplier requested grid support for this "
                        "window."
                    ),
                }
            elif snap.decision_tier == "protection":
                charge_answer = {
                    "headline": "No charging",
                    "because": (
                        f"SoC {snap.soc_percent}% is at the protection "
                        "reserve; the pack is left alone."
                    ),
                }
                discharge_answer = {
                    "headline": "Do not discharge",
                    "because": (
                        f"SoC {snap.soc_percent}% is at or below the "
                        f"{self.BATTERY_PROTECTION_RESERVE_SOC}% protection "
                        "reserve, so discharging would risk the battery."
                    ),
                }
            elif snap.decision_tier in ("free", "off_peak"):
                charge_answer = {
                    "headline": (
                        "Charge at maximum rate"
                        if not at_cap
                        else "No charging — at the cap"
                    ),
                    "because": snap.detail
                    or "The price for this window decides it directly.",
                }
                discharge_answer = {
                    "headline": "No discharge while charging",
                    "because": (
                        "The car is filling from a free or cheap import "
                        "window; discharging would work against that."
                    ),
                }
            elif snap.decision_tier == "unknown_soc":
                charge_answer = {
                    "headline": "Charge gently at 3 A",
                    "because": (
                        "The battery has not reported a state of charge, so "
                        "the controller cannot safely choose a discharge."
                    ),
                }
                discharge_answer = {
                    "headline": "No discharge until SoC returns",
                    "because": (
                        "Without a state of charge the controller cannot tell "
                        "whether discharging would enter the protection "
                        "reserve."
                    ),
                }
            else:
                charge_answer = {
                    "headline": (
                        f"Charge at {snap.charge_min_a:.0f} A"
                        if snap.charge_min_a
                        else "No charging"
                    ),
                    "because": snap.detail
                    or "The state above decides this directly.",
                }
                discharge_answer = self._answer_discharge(
                    snap.discharge_activation_w,
                    hurdle_p,
                    import_p,
                    export_p,
                    min_discharge_w,
                )
            answer = {
                "heading": snap.mode,
                "summary": snap.reason or "The controller applied a priority rule.",
                "charge": charge_answer,
                "discharge": discharge_answer,
            }

        plan = self._plan_explanation(snap)

        state = [
            {"label": "Decision taken at", "value": snap.updated_at.strftime("%H:%M:%S")},
            {"label": "Half-hour slot", "value": slot_label},
            {"label": "Mode", "value": snap.mode},
            {"label": "Battery state of charge", "value": f"{snap.soc_percent}%"},
            {"label": "Charge cap", "value": f"{cap:.0f}%"},
            {
                "label": "Import price",
                "value": f"{import_p:.1f}p/kWh",
            },
            {
                "label": "Export price now",
                "value": f"{export_p:.1f}p/kWh",
            },
        ]
        if target_p is not None and target_label is not None:
            state.append(
                {
                    "label": "Best later export",
                    "value": f"{target_p:.1f}p/kWh at {target_label}",
                }
            )
        if snap.harvest_current_a is not None:
            state.append(
                {
                    "label": "Solar harvest estimate",
                    "value": f"{snap.harvest_current_a:.0f} A",
                }
            )
        if snap.surplus_w is not None:
            grid_balance = surplus_text(snap.surplus_w)
            if grid_balance is not None:
                state.append(
                    {
                        "label": "Grid balance",
                        "value": grid_balance,
                    }
                )
        state.append(
            {
                "label": "Stored energy cost",
                "value": f"{stored_cost_p:.1f}p/kWh delivered",
            }
        )
        state.append(
            {
                "label": "Minimum discharge",
                "value": (
                    f"{min_discharge_a:.0f} A "
                    f"(≈{min_discharge_w:.0f} W at 240 V)"
                ),
            }
        )
        if plan["baseline_projection"] is not None:
            state.append(
                {
                    "label": "Projected 23:30 SoC (before house load/exports)",
                    "value": f"{math.floor(plan['baseline_projection'])}%",
                }
            )
            state.append(
                {
                    "label": "Projected 23:30 SoC (with plan)",
                    "value": f"{math.floor(plan['plan_projection'])}%",
                }
            )
        if plan.get("bulk_floor_soc") is not None:
            state.append(
                {
                    "label": "Bulk floor",
                    "value": f"{plan['bulk_floor_soc']:.0f}%",
                }
            )
        if plan.get("house_floor_soc") is not None:
            state.append(
                {
                    "label": "Buffer floor",
                    "value": f"{plan['house_floor_soc']:.0f}%",
                }
            )
        if plan.get("bulk_floor_soc") is not None:
            state.append(
                {
                    "label": "Bulk floor",
                    "value": f"{plan['bulk_floor_soc']:.0f}%",
                }
            )
        state.append(
            {
                "label": "Hard protection floor",
                "value": f"{plan['absolute_min_soc']:.0f}%",
            }
        )
        if plan["headroom_soc"] is not None:
            state.append(
                {
                    "label": "SoC headroom above bulk floor",
                    "value": f"{max(0.0, plan['headroom_soc']):.1f}%",
                }
            )
        if plan.get("priority_headroom_soc") is not None:
            state.append(
                {
                    "label": "SoC headroom above hard floor",
                    "value": f"{max(0.0, plan['priority_headroom_soc']):.1f}%",
                }
            )
        state.append(
            {
                "label": "Export slots planned",
                "value": f"{len(plan['planned_slots'])}",
            }
        )
        if plan.get("aggressive_slots"):
            state.append(
                {
                    "label": "Aggressive house+export slots (conditional)",
                    "value": f"{len(plan['aggressive_slots'])}",
                }
            )
        if snap.decision_tier in (
            "planned_export", "export_priority", "export_reserve", "grid_support"
        ):
            break_even_p = self.export_house_break_even_p(import_p)
            state.append(
                {
                    "label": "House-offset break-even",
                    "value": f"{break_even_p:.1f}p/kWh",
                }
            )
        if snap.decision_tier in ("free", "off_peak"):
            charging_value = (
                "None — at the charge cap"
                if at_cap
                else f"Grid charge at "
                f"{(charge_floor_a or self.MAX_CHARGE_CURRENT):.0f} A"
            )
        elif snap.decision_tier in (
            "planned_export", "export_priority", "grid_support"
        ):
            charging_value = "None — exporting at maximum rate"
        elif snap.decision_tier == "absolute_floor":
            charging_value = (
                "None — at the charge cap"
                if at_cap
                else "Surplus solar only (≥3 A)"
            )
        elif snap.decision_tier == "protection":
            charging_value = "None — protection reserve"
        elif snap.decision_tier == "unknown_soc":
            charging_value = "Gentle charge at 3 A until SoC returns"
        elif at_cap:
            charging_value = "None — at the charge cap"
        elif charge_floor_a:
            charging_value = (
                f"From surplus at ≥{charge_floor_a:.0f} A "
                f"(≈{charge_activation_w:.0f} W)"
            )
        else:
            charging_value = "None — the surplus is sold instead"
        state.append(
            {"label": "Charging", "value": charging_value}
        )
        if snap.discharge_activation_w is not None:
            if snap.decision_tier == "export_reserve":
                discharge_value = "Paused — holding energy for planned export"
            elif snap.discharge_activation_w >= self.NEVER_DISCHARGE_ACTIVATION_W:
                discharge_value = "Disabled — stored energy costs more than it saves"
            elif snap.discharge_activation_w <= 0:
                discharge_value = "Any house import (≥0 W)"
            else:
                discharge_value = (
                    f"≥{snap.discharge_activation_w:.0f} W house import"
                )
            state.append(
                {"label": "Discharge starts", "value": discharge_value}
            )

        assumptions = [
            "One half-hour slot is the smallest unit. Prices and sessions are "
            "applied to whole slots.",
            "The round-trip efficiency comes from the measured battery table "
            "at the estimated harvest current, not a fixed percentage.",
            f"The minimum profit margin is {margin:.1f}p/kWh delivered, "
            "applied before the round-trip efficiency.",
            "The stored-energy cost comes from the ledger; when the ledger is "
            "too small to trust, the off-peak purchase price is used instead.",
            "The Wallbox cannot run below "
            f"{min_discharge_a:.0f} A (≈{min_discharge_w:.0f} W), so a "
            "discharge decision is a decision to start at that output.",
            "No negative-margin trade is accepted. Every action must cover "
            "its own cost plus the configured margin.",
            "The house-offset break-even is a pure efficiency ratio: "
            "η_house ÷ η_export × the import price. No profit margin is added, "
            "because both options use energy that is already in the pack.",
            "The hard floor SoC is the protection limit for discharge and "
            "export. It can be raised above the 25% physical reserve but not "
            "lowered.",
            f"The 23:30 projection applies {self.NON_EXPORT_SLOT_SOC_LOSS_PERCENT:.1f}% "
            "of load-follow loss per ordinary slot, the measured export loss "
            f"of {self._export_slot_soc_loss_percent():.1f}% per export slot, "
            "and the session effects. EV-away slots are skipped entirely.",
            "Export slots are ranked by price and the best are selected first, "
            "but the plan still stops at the export floor. A slot can therefore "
            "qualify on price and still be left unplanned because the reserve "
            "has no headroom.",
        ]

        return {
            "available": True,
            "snapshot_at": snap.updated_at,
            "slot": slot,
            "slot_label": slot_label,
            "mode": self._stable_mode(snap),
            "reason": snap.reason,
            "detail": snap.detail,
            "state": state,
            "ledger": self._ledger_explanation(snap),
            "efficiency": self._efficiency_explanation(),
            "plan": plan,
            "steps": steps,
            "answer": answer,
            "assumptions": assumptions,
        }

    def _answer_discharge(
        self,
        activation_w: Optional[float],
        hurdle_p: float,
        import_p: float,
        export_p: float,
        min_discharge_w: float,
    ) -> dict:
        """Plain-language discharge half of the explanation's answer."""
        if activation_w is None:
            return {
                "headline": "Discharge threshold not recorded",
                "because": "The next control cycle will record one.",
            }
        if activation_w >= self.NEVER_DISCHARGE_ACTIVATION_W:
            return {
                "headline": "Do not discharge",
                "because": (
                    "Stored energy is worth at least "
                    f"{hurdle_p:.1f}p/kWh delivered in its best alternative "
                    "use or measured cost, which is at or above the "
                    f"{import_p:.1f}p/kWh import price. Discharging would "
                    "lose money."
                ),
            }
        if activation_w <= 0:
            return {
                "headline": "Power the home at any import (≥0 W)",
                "because": (
                    f"Export at {export_p:.1f}p/kWh already covers the "
                    f"{hurdle_p:.1f}p/kWh stored-energy hurdle, so the "
                    f"{min_discharge_w:.0f} W minimum does not lose money."
                ),
            }
        return {
            "headline": (
                f"Power the home at ≥{activation_w:.0f} W house import"
            ),
            "because": (
                "That is the break-even point: below it, the forced output "
                "exports more than the import it avoids, so the stored energy "
                "would cost more than it saves."
            ),
        }

    @staticmethod
    def _answer_charge(
        snap: DecisionSnapshot,
        floor_a: Optional[float],
        activation_w: float,
        at_cap: bool,
        cap: float,
    ) -> dict:
        """Plain-language charging half of the explanation's answer."""
        if at_cap:
            return {
                "headline": "Do not charge",
                "because": (
                    f"State of charge {snap.soc_percent}% is at the "
                    f"{cap:.0f}% cap."
                ),
            }
        if not floor_a:
            return {
                "headline": (
                    "Do not charge — no measured current beats the export "
                    "price"
                ),
                "because": (
                    "No measured charge current makes the stored energy worth "
                    "more than exporting it now."
                ),
            }
        waiting = (
            (snap.harvest_current_a is not None
             and snap.harvest_current_a < floor_a)
            or (snap.surplus_w is not None and snap.surplus_w < activation_w)
        )
        if waiting:
            return {
                "headline": (
                    f"Not yet — will charge from ≥{floor_a:.0f} A "
                    f"(≈{activation_w:.0f} W) of surplus"
                ),
                "because": (
                    "That is the break-even point where the stored energy is "
                    "worth more than exporting the surplus now. Today's "
                    "surplus is below it, so the floor stays armed but the "
                    "car is not charging."
                ),
            }
        return {
            "headline": (
                f"Charge from surplus ≥{floor_a:.0f} A "
                f"(≈{activation_w:.0f} W)"
            ),
            "because": (
                "That is the break-even point where the stored energy is worth "
                "more than exporting the surplus now."
            ),
        }

    def get_dashboard_html(self) -> str:
        """Return HTML for the export-rate display.

        Returns a 48-cell visual strip showing today's export rates with
        red→green gradient coloring. Responsive design adapts to viewport width.
        Missing slots shown as grey placeholders.
        Planned export slots are highlighted with "EX" label.
        Free Energy Session, Save Energy Session and EV Away slots carry a
        coloured bar and appear in the legend below the strip.
        """
        with self._rates_lock:
            mode_line = self._mode_line_html()
            mode_line += self._agile_import_strip_html()
            # Only today's rates are valid.  Empty (no fetch yet, or only
            # stale data) shows the loading placeholder rather than yesterday's
            # prices.
            rates = self._today_rates()
            if not rates:
                table = self.resolved_price_table()
                message = (
                    "No export tariff configured"
                    if table is not None and not table.dynamic_export
                    else "Loading Agile Outgoing rates..."
                )
                return (
                    mode_line
                    + f"""
                <div class="agile-rate-strip" style="height:40px;display:flex;
                    align-items:center;justify-content:center;background:#f5f5f5;
                    border-radius:4px;margin:10px 0;">
                    <span style="color:#666;font-size:12px;">{message}</span>
                </div>
                """
                )

            # Get current time to determine current slot
            now = self.get_current_datetime()
            current_slot_idx = now.hour * 2 + (1 if now.minute >= 30 else 0)
            
            # Use cached export plan (calculated in set_home_demand_levels)
            # Don't recalculate here to avoid excessive logging
            planned_slots = self._planned_export_slots

            # Supplier-requested sessions are pinned to whole slots.  Mark the
            # windows on the strip even though the rate colour still shows the
            # quoted export price, which the session may be overriding.
            free_import_slots = self._free_import_slots_today()
            store = getattr(self, "session_store", None)
            grid_support_slots = (
                store.slots_for_kind(now.date(), GRID_SUPPORT)
                if store is not None
                else set()
            )
            away_slots = (
                store.away_slots(now.date()) if store is not None else set()
            )
            planned_import_slots = set(self._planned_import_slots)
            for slot_idx in range(48):
                if (
                    self.is_off_peak(slot_idx * 30)
                    and slot_idx not in away_slots
                    and slot_idx not in grid_support_slots
                ):
                    planned_import_slots.add(slot_idx)

            # Create a dict for quick lookup by slot index
            # Each slot is 30 minutes, so slot 0 = 00:00, slot 1 = 00:30, etc.
            rate_dict = {}
            for r in rates:
                slot_idx = r['start'].hour * 2 + (1 if r['start'].minute == 30 else 0)
                rate_dict[slot_idx] = r
            
            # Find the slot that may be partially filled (lowest rate, last of ties)
            partial_slot_idx = None
            if planned_slots and rate_dict:
                # Calculate energy needed for all planned slots
                energy_per_slot_kwh = (
                    self.EXPORT_POWER_KW / self.STORED_TO_AC_EFFICIENCY
                ) * 0.5
                total_energy_needed = len(planned_slots) * energy_per_slot_kwh
                
                # Calculate available energy
                battery_capacity_kwh = self.SOC_CAPACITY_KWH
                min_soc_kwh = (config.BULK_FLOOR_SOC / 100.0) * battery_capacity_kwh
                current_soc = 0
                try:
                    from evse_controller.drivers.evse.async_interface import EvseThreadInterface
                    evse = EvseThreadInterface.get_instance()
                    state = evse.get_state()
                    if state and state.battery_level >= 0:
                        current_soc = state.battery_level
                except:
                    pass
                current_energy_kwh = (current_soc / 100.0) * battery_capacity_kwh
                available_energy_kwh = current_energy_kwh - min_soc_kwh
                
                # Only mark a partial slot if we don't have enough energy for all slots
                if available_energy_kwh < total_energy_needed:
                    # Find minimum rate among planned slots
                    min_rate = min(rate_dict[idx]['rate'] for idx in planned_slots if idx in rate_dict)
                    # Find all slots with minimum rate
                    min_rate_slots = [idx for idx in planned_slots if idx in rate_dict and rate_dict[idx]['rate'] == min_rate]
                    # Take the last one (furthest in future)
                    if min_rate_slots:
                        partial_slot_idx = min_rate_slots[-1]

            # Calculate min/max for color scaling (only for actual rates)
            rate_values = [r['rate'] for r in rates]
            min_rate = min(rate_values) if rate_values else 0
            max_rate = max(rate_values) if rate_values else 0
            rate_range = max_rate - min_rate if max_rate > min_rate else 1

            # Generate HTML - always 48 slots
            html = [mode_line, '<div style="position:relative;margin:6px 0;">']
            html.append(
                '<div class="agile-rate-strip" style="height:40px;display:flex;'
                "gap:1px;padding:5px;background:#fafafa;border-radius:4px;"
                'overflow:hidden;">'
            )
            
            for slot_idx in range(48):
                hour = slot_idx // 2
                minute = 30 if slot_idx % 2 else 0

                session_style = ""
                session_tooltip = ""
                if slot_idx in free_import_slots:
                    session_style = "box-shadow:inset 0 4px 0 #2563eb;"
                    session_tooltip = " - FREE ENERGY SESSION"
                elif slot_idx in grid_support_slots:
                    session_style = "box-shadow:inset 0 4px 0 #d97706;"
                    session_tooltip = " - SAVE ENERGY SESSION (grid support)"
                elif slot_idx in away_slots:
                    session_style = "box-shadow:inset 0 4px 0 #6b7280;"
                    session_tooltip = " - EV AWAY (excluded from projection)"

                if slot_idx in rate_dict:
                    # Actual rate available
                    rate_data = rate_dict[slot_idx]
                    rate = rate_data['rate']
                    
                    # Calculate color (red→green gradient)
                    normalized = (rate - min_rate) / rate_range
                    red = int(255 * (1 - normalized))
                    green = int(255 * normalized)
                    blue = 100
                    
                    # Calculate brightness to determine text color
                    # Using luminance formula: Y = 0.299R + 0.587G + 0.114B
                    # Lower threshold (150) ensures black text on bright colors
                    brightness = 0.299 * red + 0.587 * green + 0.114 * blue
                    text_color = "#000000" if brightness > 150 else "#ffffff"
                    
                    rate_int = int(round(rate))
                    
                    # Check if this slot is planned for export, already exported, or in the past
                    is_planned = slot_idx in planned_slots
                    is_import = slot_idx in planned_import_slots
                    is_exported = slot_idx in self._exported_slots
                    is_past = slot_idx < current_slot_idx
                    
                    # Check if this is the partial slot (lowest rate, last of ties)
                    is_partial = (slot_idx == partial_slot_idx)
                    
                    # Determine visual indication - all cells have same border width for consistent sizing
                    if is_past and not is_exported:
                        if is_import:
                            extra_style = (
                                "opacity:0.5;border:2px solid #2563eb;"
                            )
                            tooltip_extra = " - IMPORTED (past)"
                            label = (
                                '<span class="agile-rate-badge" '
                                f'style="color:{text_color};">IM</span>'
                            )
                        else:
                            extra_style = "opacity:0.5;border:2px solid #bbb;"
                            tooltip_extra = " (past)"
                            label = ""
                    elif is_exported:
                        # Already exported - show green border, checkmark in text color
                        extra_style = "border:2px solid #4caf50;"
                        tooltip_extra = " - EXPORTED"
                        label = f'<span class="agile-rate-badge" style="color:{text_color};">✓</span>'
                    elif is_partial:
                        # Partial slot (lowest rate) - show lowercase 'e'
                        extra_style = "border:2px solid #ff9800;"
                        tooltip_extra = " - PLANNED EXPORT (may be partial)"
                        label = f'<span class="agile-rate-badge" style="color:{text_color};">e</span>'
                    elif is_planned:
                        # Planned for export - show orange border, EX in text color
                        extra_style = "border:2px solid #ff9800;"
                        tooltip_extra = " - PLANNED EXPORT"
                        label = f'<span class="agile-rate-badge" style="color:{text_color};">EX</span>'
                    elif is_import:
                        # Planned grid charge / off-peak import - blue IM badge
                        extra_style = "border:2px solid #2563eb;"
                        tooltip_extra = " - PLANNED IMPORT / CHARGE"
                        label = f'<span class="agile-rate-badge" style="color:{text_color};">IM</span>'
                    else:
                        # Normal future slot - grey border
                        extra_style = "border:2px solid #ddd;"
                        tooltip_extra = ""
                        label = ""
                    
                    html.append(f'''
                    <div class="agile-rate-cell" data-rate="{rate}" data-rate-int="{rate_int}" data-planned="{is_planned}" data-import="{is_import}" data-exported="{is_exported}" data-past="{is_past}" style="
                        flex:1;
                        min-width:0;
                        height:100%;
                        background:rgb({red},{green},{blue});
                        color:{text_color};
                        font-size:10px;
                        font-weight:bold;
                        display:flex;
                        flex-direction:column;
                        align-items:center;
                        justify-content:center;
                        border-radius:1px;
                        cursor:default;
                        position:relative;
                        box-sizing:border-box;
                        padding:0;
                        margin:0;
                        {extra_style}
                        {session_style}
                    " title="{hour:02d}:{minute:02d}: {rate:.1f}p/kWh{tooltip_extra}{session_tooltip}">
                        {label}
                        <span class="rate-value-full" style="font-size:9px;line-height:1.2;">{rate:.1f}</span>
                        <span class="rate-value-int" style="font-size:9px;line-height:1.2;display:none;">{rate_int}</span>
                        <span class="rate-value-none" style="display:none;">&nbsp;</span>
                    </div>
                    ''')
                else:
                    # Missing slot - show placeholder with same sizing as rate cells
                    html.append(f'''
                    <div class="agile-rate-cell-placeholder" data-missing="true" style="
                        flex:1;
                        min-width:0;
                        height:100%;
                        background:#e0e0e0;
                        color:#999;
                        font-size:10px;
                        font-weight:bold;
                        display:flex;
                        flex-direction:column;
                        align-items:center;
                        justify-content:center;
                        border-radius:1px;
                        cursor:default;
                        position:relative;
                        box-sizing:border-box;
                        padding:0;
                        margin:0;
                        border:2px solid #ddd;
                        {session_style}
                    " title="{hour:02d}:{minute:02d}: Rate not available{session_tooltip}">
                        <span style="font-size:14px;line-height:1;font-weight:300;">?</span>
                    </div>
                    ''')
            
            html.append('</div>')  # Close agile-rate-strip
            
            # Add time axis with horizontal line and tick marks
            # Use flex structure matching the cells for perfect alignment
            time_axis = '<div style="display:flex;gap:1px;padding:0 5px;height:20px;position:relative;">'
            
            # Add horizontal line across top (full width of container)
            time_axis += '<span style="position:absolute;left:0;right:0;top:0;height:1px;background:#666;"></span>'
            
            # Generate 48 flex items matching the cells
            for slot_idx in range(48):
                hour = slot_idx // 2
                
                # Add tick at 2-hour boundaries (00:00, 02:00, 04:00, ..., 22:00)
                # 00:00 = slot 0, 02:00 = slot 4, 04:00 = slot 8, etc.
                if slot_idx % 4 == 0:
                    time_axis += f'<div style="flex:1;min-width:0;position:relative;">'
                    # Tick mark (hanging down from horizontal line)
                    time_axis += f'<span style="position:absolute;left:0;top:1px;transform:translateX(-50%);width:1px;height:6px;background:#666;"></span>'
                    # Time label (for 02:00 through 22:00 only, not 00:00)
                    if slot_idx > 0:
                        time_axis += (
                            '<span style="position:absolute;left:0;top:5px;'
                            'transform:translateX(-50%);font-size:9px;color:#666;">'
                            f"{hour:02d}:00</span>"
                        )
                    time_axis += '</div>'
                else:
                    time_axis += '<div style="flex:1;min-width:0;"></div>'
            
            time_axis += '</div>'
            html.append(time_axis)
            html.append('</div>')  # Close outer wrapper

            if (
                free_import_slots
                or grid_support_slots
                or away_slots
                or planned_import_slots
            ):
                legend_items = []
                if planned_import_slots:
                    legend_items.append(
                        '<span><span style="display:inline-block;width:10px;'
                        'height:10px;background:#fff;border:2px solid #2563eb;'
                        'border-radius:2px;margin-right:4px;'
                        'vertical-align:middle;"></span>'
                        'Planned import / charge (IM)</span>'
                    )
                if free_import_slots:
                    legend_items.append(
                        '<span><span style="display:inline-block;width:10px;'
                        'height:10px;background:#2563eb;border-radius:2px;'
                        'margin-right:4px;vertical-align:middle;"></span>'
                        'Free Energy Session (Max Charge)</span>'
                    )
                if grid_support_slots:
                    legend_items.append(
                        '<span><span style="display:inline-block;width:10px;'
                        'height:10px;background:#d97706;border-radius:2px;'
                        'margin-right:4px;vertical-align:middle;"></span>'
                        'Save Energy Session (Max Discharge)</span>'
                    )
                if away_slots:
                    legend_items.append(
                        '<span><span style="display:inline-block;width:10px;'
                        'height:10px;background:#6b7280;border-radius:2px;'
                        'margin-right:4px;vertical-align:middle;"></span>'
                        'EV Away (excluded from 23:30 projection)</span>'
                    )
                html.append(
                    '<div style="display:flex;flex-wrap:wrap;gap:12px;'
                    'font-size:10px;color:#555;margin:2px 0 6px 5px;">'
                    + ''.join(legend_items)
                    + '</div>'
                )

            # Calculate expected revenue and SoC drop
            num_slots = len(planned_slots)
            if num_slots > 0:
                # Get average rate of planned slots
                total_revenue_p = sum(rate_dict[idx]['rate'] for idx in planned_slots if idx in rate_dict)
                avg_rate = total_revenue_p / num_slots

                # Calculate expected revenue (£)
                # Revenue = rate (p/kWh) × power (kW) × time (h) / 100 (to convert p to £)
                expected_revenue_gbp = (avg_rate * self.EXPORT_POWER_KW * 0.5 * num_slots) / 100

                # Calculate SoC drop per export slot
                # Use configured value if set, otherwise calculate from EXPORT_POWER_KW
                if self.EXPORT_SLOT_SOC_LOSS_PERCENT > 0:
                    soc_drop_per_slot = self.EXPORT_SLOT_SOC_LOSS_PERCENT
                else:
                    soc_drop_per_slot = (
                        self.EXPORT_POWER_KW / self.STORED_TO_AC_EFFICIENCY
                        * 0.5 / self.SOC_CAPACITY_KWH
                    ) * 100
            else:
                expected_revenue_gbp = 0
                soc_drop_per_slot = 0
            
            # Add legend with revenue and SoC drop info
            html.append(f'''
            <div style="display:flex;justify-content:space-between;font-size:10px;color:#666;margin-top:2px;">
                <span>Low: {min_rate:.1f}p</span>
                <span>{self._export_rate_label()}{f" - Est. £{expected_revenue_gbp:.2f} ({num_slots} slots)" if num_slots > 0 else ""}</span>
                <span>High: {max_rate:.1f}p | SoC: {soc_drop_per_slot:.1f}%/slot</span>
            </div>
            ''')

            # Name the planned slots in text as well as on the strip.  The
            # orange "EX" badge is small and is the first thing to become
            # illegible on a narrow screen, so the plan must also be readable
            # as words.  An empty plan is stated too: it explains a decision
            # that declined to store solar for a later sale.
            priority = self._export_priority_slots(current_slot_idx)
            skipped_priority = priority - set(planned_slots)
            aggressive_slots = sorted(
                slot
                for slot, action in self._planned_slot_actions.items()
                if action == "aggressive"
            )
            if self._planned_slot_actions:
                # A qualifying slot that is used conservatively is not a
                # skipped export.  Only idle qualifying slots were left out.
                skipped_priority = {
                    slot
                    for slot in skipped_priority
                    if self._planned_slot_actions.get(slot) == "idle"
                }
            if planned_slots:
                plan_items = [
                    f"{self._slot_range_label(idx)} @ {rate_dict[idx]['rate']:.1f}p"
                    + (" (partial)" if idx == partial_slot_idx else "")
                    for idx in planned_slots
                    if idx in rate_dict
                ]
            else:
                plan_items = []
            if plan_items:
                if len(plan_items) > 6:
                    plan_items = plan_items[:6] + [
                        f"+{len(planned_slots) - 6} more"
                    ]
                plan_text = "Export plan: " + " · ".join(plan_items)
                if skipped_priority:
                    plan_text += (
                        f" · {len(skipped_priority)} qualifying slot(s) "
                        "skipped (headroom used)"
                    )
                if aggressive_slots:
                    plan_text += (
                        f" · {len(aggressive_slots)} aggressive "
                        "(conditional house + surplus export)"
                    )
                plan_colour = "#e65100"
            elif aggressive_slots:
                plan_text = (
                    f"Aggressive plan: {len(aggressive_slots)} conditional "
                    "slot(s) cover the house and export the surplus when the "
                    "load reaches the break-even — no full export fits"
                )
                plan_colour = "#e65100"
            else:
                # An empty plan is easy to misread as "nothing qualified".  If
                # slots did clear the break-even, say explicitly that the SoC
                # floor, not the prices, is what stopped the export.
                target = max(
                    config.BULK_FLOOR_SOC,
                    self.hard_floor_soc(),
                )
                absolute_floor = self.hard_floor_soc()
                projected = self._projected_soc_at_2330
                if priority:
                    qualifier = (
                        f"{len(priority)} slot(s) beat the "
                        f"{self.export_house_break_even_p(self._import_standard_p()):.1f}p "
                        "break-even, but "
                    )
                    if projected is None:
                        plan_text = (
                            "Export plan: none planned — " + qualifier
                            + "no 23:30 projection is available"
                        )
                    elif projected <= absolute_floor:
                        plan_text = (
                            "Export plan: none planned — " + qualifier
                            + f"the 23:30 projection is {projected:.0f}% "
                            f"against the {absolute_floor:.0f}% hard floor"
                        )
                    elif projected <= target:
                        plan_text = (
                            "Export plan: none planned — " + qualifier
                            + f"the 23:30 projection is {projected:.0f}% "
                            f"against the {target:.0f}% target"
                        )
                    else:
                        plan_text = (
                            "Export plan: none planned — " + qualifier
                            + f"the remaining {projected - absolute_floor:.1f}% "
                            f"above the {absolute_floor:.0f}% hard floor "
                            "is less than one export slot"
                        )
                    plan_colour = "#a15c00"
                else:
                    plan_text = "Export plan: none planned"
                    plan_colour = "#888"
            html.append(
                '<div style="font-size:10px;color:' + plan_colour + ";"
                'margin-top:1px;" title="Slots the planner will export in. '
                'They carry an orange border and an EX badge on the strip.">'
                + html_module.escape(plan_text)
                + "</div>"
            )
            import_slots = sorted(self._planned_import_slots)
            if import_slots:
                import_items = [
                    f"{self._slot_range_label(idx)} @ "
                    f"{self._current_import_rate_p(idx * 30):.1f}p"
                    for idx in import_slots[:6]
                ]
                if len(import_slots) > 6:
                    import_items.append(
                        f"+{len(import_slots) - 6} more"
                    )
                html.append(
                    '<div style="font-size:10px;color:#2563eb;'
                    'margin-top:1px;" title="Slots the planner will import '
                    'or charge in. They carry a blue border and an IM badge '
                    'on the strip.">'
                    + html_module.escape(
                        "Import plan: " + " · ".join(import_items)
                    )
                    + "</div>"
                )
            
            # Add CSS for responsive behavior with progressive degradation
            html.append('''
            <style>
            /* Default: show full rate with 1dp */
            .agile-rate-cell .rate-value-full { display: inline; }
            .agile-rate-cell .rate-value-int { display: none; }
            .agile-rate-cell .rate-value-none { display: none; }

            /* Export/exported badge in the top-right corner of a cell.  It
               needs a fixed, small size and no wrap: the label is what marks
               a bulk-export slot, so it must survive every breakpoint. */
            .agile-rate-cell .agile-rate-badge {
                position: absolute;
                top: 2px;
                right: 2px;
                font-size: 8px;
                line-height: 1;
                font-weight: bold;
                white-space: nowrap;
                text-shadow: 0 0 2px #fff;
            }

            /* < 1200px: smaller fonts */
            @media (max-width: 1200px) {
                .agile-rate-cell { font-size: 9px !important; }
                .agile-rate-cell .rate-value-full { font-size: 8px !important; }
            }

            /* < 900px: integer rates only */
            @media (max-width: 900px) {
                .agile-rate-cell .rate-value-full { display: none; }
                .agile-rate-cell .rate-value-int { display: inline; }
                .agile-rate-cell { font-size: 8px !important; }
            }

            /* < 700px: hide rate values, show only color */
            @media (max-width: 700px) {
                .agile-rate-cell .rate-value-full { display: none; }
                .agile-rate-cell .rate-value-int { display: none; }
                .agile-rate-cell .rate-value-none { display: inline; }
                .agile-rate-cell { min-height: 28px; }
                .agile-rate-strip { height: 36px !important; }
                .agile-rate-cell .agile-rate-badge {
                    top: 1px; right: 1px; font-size: 7px;
                }
            }

            /* < 400px: keep a readable strip rather than squeezing the badge */
            @media (max-width: 400px) {
                .agile-rate-cell { min-height: 24px; }
                .agile-rate-strip { height: 32px !important; padding: 4px !important; }
                /* Cells are ~7px wide here, so the two-letter badge cannot
                   fit.  Keep a dot (currentColor) and let the export-plan
                   line below the strip carry the detail. */
                .agile-rate-cell .agile-rate-badge {
                    font-size: 0;
                    top: 2px;
                    right: 2px;
                    width: 4px;
                    height: 4px;
                    border-radius: 50%;
                    background: currentColor;
                    text-shadow: none;
                }
            }
            </style>
            ''')
            
            return ''.join(html)

    def is_off_peak(self, dayMinute: int) -> bool:
        """Whether the slot is inside a cheap import window.

        For Agile import there is no fixed cheap window.  A negative import
        price is treated as an off-peak charging opportunity; positive Agile
        slots are left to the DP or the normal price-based heuristic.
        """
        if self.dynamic_import:
            price = self.import_price_p(
                self.get_current_datetime().date(), dayMinute // 30
            )
            return price is not None and float(price) < 0.0
        table = self.resolved_price_table()
        if table is not None:
            return table.is_cheap(dayMinute)
        return dayMinute >= 1410 or dayMinute < 330

    def is_expensive_period(self, dayMinute: int) -> bool:
        """Whether the slot is inside a configured peak import window."""
        table = self.resolved_price_table()
        if table is not None:
            return table.is_peak(dayMinute)
        return False

    def calculate_target_discharge_current(self, current_soc: float, dayMinute: int) -> float:
        """Calculate discharge current to hit target SoC at bulk discharge end time."""
        if not self.ENABLE_BULK_DISCHARGE:
            return 0
        
        if dayMinute < self.BULK_DISCHARGE_START_TIME or dayMinute >= self.BULK_DISCHARGE_END_TIME:
            return 0
        
        minutes_until_bulk_discharge_end = self.BULK_DISCHARGE_END_TIME - dayMinute
        hours_until_bulk_discharge_end = minutes_until_bulk_discharge_end / 60.0
        soc_difference = current_soc - self.TARGET_SOC_AT_BULK_DISCHARGE_END
        
        if soc_difference <= 0:
            return 0
        
        required_discharge_rate = soc_difference / hours_until_bulk_discharge_end
        if required_discharge_rate < self.EFFICIENCY_MODEL.soc_rate_percent_per_hour(
            self.MIN_DISCHARGE_CURRENT
        ):
            return 0
        required_amps = self.EFFICIENCY_MODEL.discharge_current_for_soc_rate(
            required_discharge_rate,
            max_current_a=self.MAX_DISCHARGE_CURRENT,
        )
        required_amps = max(0, min(required_amps, self.MAX_DISCHARGE_CURRENT))
        
        if required_amps < self.MIN_DISCHARGE_CURRENT:
            return 0
        
        return required_amps

    def get_control_state(self, state: EvseAsyncState, dayMinute: int) -> tuple:
        """Return the heuristic decision, or the DP action in control modes.

        The heuristic is always evaluated first so its observer history and
        export plan stay warm.  In a control mode the DP action then replaces
        the actuator tuple.  If the DP plan is unavailable or fails, control
        pauses (DORMANT); the heuristic never takes over the actuator.
        """
        previous = self._decision_snapshot
        self._note_dp_control_context(state)
        result = self._decide_control_state(state, dayMinute)
        self._last_live_override = None
        if self._decision_snapshot is not previous:
            self._record_decision_history(self._decision_snapshot, result)
        now = self.get_current_datetime()
        target = ev_readiness_store.active()
        if (
            target is not None
            and now >= target.ready_by
            and getattr(state, "evse_state", None) in DISCONNECTED_STATES
            and not ocpp_masks_disconnect(
                disconnected=True,
                ocpp_active=_ocpp_handoff_active(),
            )
        ):
            ev_readiness_store.complete(target.id)
            # The target that shaped the committed action has ended.
            self._clear_dp_slot_action()
            self._last_dp_action = None
        override = self._readiness_charge_override(state, now)
        if override is not None:
            self._last_dp_action = None
            return override
        if self._readiness_floor_blocks(state, now, result):
            self._last_dp_action = None
            return (
                ControlState.DORMANT,
                None,
                None,
                "EV readiness floor",
            )
        if not self._dp_control_enabled:
            return result
        # A missing or failed DP plan must leave no stale action behind for
        # set_home_demand_levels() and must not hand control to the
        # heuristic.  Pause until the DP can provide an action.
        self._last_dp_action = None
        self._last_dp_blocked = False
        self._last_dp_blocked_reason = None
        try:
            current_slot = int(dayMinute) // 30
            self._shadow_plan(state, current_slot, now)
            dp_result = self._dp_control_result(state, dayMinute)
        except Exception as exc:
            warning(
                "IOCTGO_AGILEOUT: DP control failed; pausing: "
                f"{exc}"
            )
            self._last_dp_action = None
            self._last_dp_blocked = True
            self._last_dp_blocked_reason = "error"
            return (
                ControlState.DORMANT,
                None,
                None,
                "DP: control error, paused",
            )
        if dp_result is None:
            debug("IOCTGO_AGILEOUT: DP action unavailable; pausing")
            self._last_dp_action = None
            self._last_dp_blocked = True
            self._last_dp_blocked_reason = "unavailable"
            return (
                ControlState.DORMANT,
                None,
                None,
                "DP: plan unavailable, paused",
            )
        action = self._last_dp_action
        if self._dp_slot_stop_reached:
            slot_action = self._dp_slot_action or {}
            discharge_target = self._dp_discharge_stop_target(
                slot_action
            )
            if discharge_target is not None:
                reason = (
                    "DP: Discharge stopped at "
                    f"{discharge_target:.0f}%"
                )
            else:
                target = self._dp_charge_stop_target(slot_action)
                reason = (
                    f"DP: Charge stopped at {target:.0f}%"
                    if target is not None
                    else "DP: Charge stopped at SoC target"
                )
            self._last_dp_action = None
            return ControlState.DORMANT, None, None, reason
        if action and self._dp_discharge_target_reached(state, action):
            target = self._dp_discharge_stop_target(action)
            self._dp_slot_stop_reached = True
            self._last_dp_action = None
            debug(
                "IOCTGO_AGILEOUT: DP discharge reached stop target "
                f"{target:.0f}% (BMS {getattr(state, 'battery_level', -1)})"
            )
            return (
                ControlState.DORMANT,
                None,
                None,
                f"DP: Discharge stopped at {target:.0f}%",
            )
        if action and self._dp_charge_target_reached(state, action):
            target = self._dp_charge_stop_target(action)
            self._dp_slot_stop_reached = True
            self._last_dp_action = None
            debug(
                "IOCTGO_AGILEOUT: DP charge reached stop target "
                f"{target:.0f}% (BMS {getattr(state, 'battery_level', -1)})"
            )
            return (
                ControlState.DORMANT,
                None,
                None,
                f"DP: Charge stopped at {target:.0f}%",
            )
        if action and self._dp_action_blocked(state, action):
            debug(
                "IOCTGO_AGILEOUT: DP action blocked by the SoC guard; "
                "pausing rather than switching to the heuristic"
            )
            self._last_dp_action = None
            self._last_dp_blocked = True
            self._last_dp_blocked_reason = "guard"
            return (
                ControlState.DORMANT,
                None,
                None,
                "IOCTGO_AGILEOUT: DP action stopped by SoC guard",
            )
        if self._readiness_floor_blocks(state, now, dp_result):
            self._last_dp_action = None
            return (
                ControlState.DORMANT,
                None,
                None,
                "EV readiness floor",
            )
        if getattr(state, "evse_state", None) not in DISCONNECTED_STATES:
            try:
                live_override = self._live_spike_override(
                    current_slot, action, now
                )
            except Exception as exc:
                debug(
                    "IOCTGO_AGILEOUT: Live spike override skipped: "
                    f"{exc}"
                )
                live_override = None
            if live_override is not None:
                self._last_live_override = live_override
                return (
                    (
                        ControlState.LOAD_FOLLOW_DISCHARGE
                        if live_override.kind == "load"
                        else ControlState.LOAD_FOLLOW_CHARGE
                    ),
                    live_override.min_current_a,
                    live_override.max_current_a,
                    live_override.reason,
                )
        return dp_result

    def _decide_control_state(
        self, state: EvseAsyncState, dayMinute: int
    ) -> tuple:
        """Determine charging strategy based on time, battery level, and export plan.

        Logic:
        - Off-peak (23:30-05:30): Charge at max rate (IOCTGO cheap rate) - ABSOLUTE PRIORITY
        - Battery depleted: Dormant
        - During planned export slots: Discharge at max rate
        - Energy shortfall: Bidirectional mode with conservative discharge
          (cover most of the house load, no planned export)
        - Other times: Three-tier decision for bidirectional vs export:
          1. Rate < STORAGE_FLOOR_THRESHOLD_P: STORE (too trivial to export)
          2. Rate < self-use value and low SoC: STORE (self-use value)
          3. Otherwise: STORE if future_rate × solar round trip > current_rate

        The solar round trip is evaluated at the harvest current implied by the
        live solar surplus, not at the 3 A floor, so a strong surplus is stored
        when a weak one would be exported.
        """
        battery_level = state.battery_level
        current_slot = dayMinute // 30
        target_soc = config.BULK_FLOOR_SOC
        absolute_charge_cap = self.charge_cap_percent()
        # Routine heuristic charging stays within the buffer envelope.  Free
        # import sessions use the absolute cap below; planned export recharge
        # uses the narrower bulk ceiling.
        charge_cap = self.buffer_charge_cap_percent()
        now = self.get_current_datetime()

        # Keep the continuous SoC estimate warm even when the DP is only
        # running in shadow mode.  It is an observer: never let an estimator
        # error escape into the heuristic's control decision.
        try:
            self._update_soc_estimator(state, now)
        except Exception as exc:
            warning(
                f"IOCTGO_AGILEOUT: SoC estimator update failed: {exc}"
            )

        # During a quick restart the driver may not yet expose the BMS SoC
        # (raw 0 / unknown).  Use the restored continuous estimate rather than
        # falling into the unknown-SoC 3 A charge branch.
        if (
            (battery_level is None or battery_level < 0)
            and self._soc_estimator is not None
        ):
            battery_level = self._soc_estimator.soc_percent

        # Roll the dashboard saving forward with the latest power sample.
        self._accumulate_daily_savings()

        # If we have just reached the 00:00 slot or the 16:00 slot then we
        # should schedule fetching the rates again.  Use a dedicated key so a
        # no-change fetch that leaves _last_plan_slot untouched does not
        # refetch on every 20-second control tick until the prices appear.
        rate_fetch_key = (now.date(), current_slot)
        should_fetch_rates = (
            (self.dynamic_export or self.dynamic_import)
            and rate_fetch_key != self._last_rate_fetch_key
            and current_slot in (0, 32)
        )

        if should_fetch_rates:
            self._last_rate_fetch_key = rate_fetch_key
            if self.dynamic_export:
                self._fetch_rates_async()
            if self.dynamic_import:
                self._fetch_import_rates_async()

        # Recalculate export plan only at slot boundaries (every 30 minutes)
        # unless we triggered fetching the rates again (which should trigger a
        # recalculation by itself).
        # This prevents mid-slot thrashing where a high-value slot gets partially
        # completed then dropped due to SoC changes, only to be replaced by a
        # lower-value slot later. Once committed to a slot, see it through.
        should_recalculate = (current_slot != self._last_plan_slot)
        # We should also recalculate if the SoC has changed significantly
        # (by more than 3%). This will cover SoC unknown cases and cases where the
        # the EV has been plugged in after being disconnected and driven.
        should_recalculate = should_recalculate or abs(self._prev_battery_level - battery_level) > 3
        should_recalculate = should_recalculate and not should_fetch_rates

        if should_recalculate:
            self._planned_export_slots = self.calculate_export_plan(battery_level)
            self._last_plan_soc = battery_level
            self._last_plan_slot = current_slot
            self._plan_cache = self._planned_export_slots.copy()
            if self._planned_export_slots:
                info(f"IOCTGO_AGILEOUT: Export plan updated at slot boundary - {len(self._planned_export_slots)} slots planned")
        else:
            # Use cached plan
            self._planned_export_slots = self._plan_cache

        debug(f"IOCTGO_AGILEOUT: get_control_state - SoC={battery_level}%, dayMinute={dayMinute}, current_slot={current_slot}, planned_slots={self._planned_export_slots}")

        self._prev_battery_level = battery_level

        # The DP observes; the heuristic below still decides what to execute.
        self._shadow_plan(state, current_slot, now)

        power_snapshot = self._read_power_snapshot()
        surplus_w = power_snapshot["surplus_w"] if power_snapshot else None

        # Supplier-requested sessions are whole-slot windows, so they outrank
        # the ordinary price logic while they are active.
        now = self.get_current_datetime()
        session = self._session_at(now)

        # Free Energy Session: import costs nothing, so fill the pack even when
        # the normal target SoC would say to stop.  The charge cap still holds.
        if session is not None and session.kind == FREE_IMPORT:
            charge_efficiency = (
                self.EFFICIENCY_MODEL.charge_efficiency(
                    self.GRID_CHARGE_REFERENCE_CURRENT
                ) * 100
            )
            if battery_level < absolute_charge_cap:
                self._record_decision(
                    mode=(
                        f"Free energy {session.start:%H:%M}–{session.end:%H:%M}"
                        f" · max charge ({self.MAX_CHARGE_CURRENT:.0f} A)"
                    ),
                    reason=(
                        f"{session.label} — your supplier is offering free "
                        f"energy; charging at {self.MAX_CHARGE_CURRENT:.0f} A "
                        f"to the {absolute_charge_cap:.0f}% cap"
                    ),
                    soc_percent=battery_level,
                    detail=(
                        f"Import is 0p for {session.start:%H:%M}–"
                        f"{session.end:%H:%M}, so the pack is filled regardless "
                        f"of the normal price comparison. SoC {battery_level}%, "
                        f"cap {absolute_charge_cap:.0f}%, charge efficiency "
                        f"{charge_efficiency:.0f}% at "
                        f"{self.GRID_CHARGE_REFERENCE_CURRENT:.0f} A. The "
                        "ledger books this energy at 0p."
                    ),
                    current_rate_p=0.0,
                    efficiency_pct=charge_efficiency,
                    efficiency_label="charge",
                    min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                    charge_min_a=self.MAX_CHARGE_CURRENT,
                    charge_max_a=self.MAX_CHARGE_CURRENT,
                    charge_activation_w=0,
                    decision_tier="free",
                    import_rate_p=0.0,
                    charge_cap_percent=absolute_charge_cap,
                )
                return (
                    ControlState.CHARGE,
                    self.MAX_CHARGE_CURRENT,
                    self.MAX_CHARGE_CURRENT,
                    f"IOCTGO_AGILEOUT {session.label}: charge at max rate",
                )
            self._record_decision(
                mode=(
                    f"Free energy {session.start:%H:%M}–{session.end:%H:%M}"
                    f" · SoC at {absolute_charge_cap:.0f}% cap"
                ),
                reason=(
                    f"{session.label} — free import, but SoC {battery_level}% "
                    f"is at the {absolute_charge_cap:.0f}% cap"
                ),
                soc_percent=battery_level,
                detail=(
                    f"Import is 0p for {session.start:%H:%M}–"
                    f"{session.end:%H:%M}, but the pack is already at its "
                    f"{absolute_charge_cap:.0f}% charge cap, so no energy is taken."
                ),
                current_rate_p=0.0,
                decision_tier="free",
                import_rate_p=0.0,
                charge_cap_percent=absolute_charge_cap,
            )
            return (
                ControlState.DORMANT,
                None,
                None,
                f"IOCTGO_AGILEOUT {session.label}: SoC at cap",
            )

        # OFF-PEAK CHARGING HAS ABSOLUTE PRIORITY (the preset's cheap windows)
        # Charge at max rate regardless of SoC or other states
        if self.is_off_peak(dayMinute):
            cap = self.buffer_charge_cap_percent(dayMinute)
            off_peak_price_p = self._current_import_rate_p(dayMinute)
            charge_efficiency = (
                self.EFFICIENCY_MODEL.charge_efficiency(
                    self.GRID_CHARGE_REFERENCE_CURRENT
                ) * 100
            )
            if battery_level < cap:
                mode = f"Max charge ({self.MAX_CHARGE_CURRENT:.0f} A)"
                reason = (
                    f"off-peak {off_peak_price_p:.1f}p — charging to the "
                    f"{cap:.0f}% cap"
                )
                self._record_decision(
                    mode=mode,
                    reason=reason,
                    soc_percent=battery_level,
                    detail=(
                        f"Off-peak import at {off_peak_price_p:.1f}p/kWh. "
                        f"SoC {battery_level}%, cap {cap:.0f}%. Charge "
                        f"efficiency {charge_efficiency:.0f}% at "
                        f"{self.GRID_CHARGE_REFERENCE_CURRENT:.0f} A."
                    ),
                    current_rate_p=off_peak_price_p,
                    efficiency_pct=charge_efficiency,
                    efficiency_label="charge",
                    min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                    charge_min_a=self.MAX_CHARGE_CURRENT,
                    charge_max_a=self.MAX_CHARGE_CURRENT,
                    charge_activation_w=0,
                    decision_tier="off_peak",
                    import_rate_p=off_peak_price_p,
                    charge_cap_percent=cap,
                )
                return (
                    ControlState.CHARGE,
                    self.MAX_CHARGE_CURRENT,
                    self.MAX_CHARGE_CURRENT,
                    "IOCTGO_AGILEOUT Off-peak: CHARGE AT MAX RATE (priority)",
                )
            else:
                self._record_decision(
                    mode=f"Idle — SoC at {cap:.0f}% cap",
                    reason=(
                        f"off-peak {off_peak_price_p:.1f}p — no charge needed "
                        f"at SoC {battery_level}%"
                    ),
                    soc_percent=battery_level,
                    detail=(
                        f"Off-peak import at {off_peak_price_p:.1f}p/kWh. "
                        f"SoC {battery_level}% is at or above the {cap:.0f}% "
                        "charge cap, so the battery is left alone."
                    ),
                    current_rate_p=off_peak_price_p,
                    decision_tier="off_peak",
                    import_rate_p=off_peak_price_p,
                    charge_cap_percent=cap,
                )
                return ControlState.DORMANT, None, None, "IOCTGO_AGILEOUT Off-peak: SoC max, dormant"

        # Handle unknown SoC (outside off-peak hours)
        if battery_level == -1:
            charge_efficiency = (
                self.EFFICIENCY_MODEL.charge_efficiency(
                    self.SOLAR_CHARGE_REFERENCE_CURRENT
                ) * 100
            )
            self._record_decision(
                mode="Charge at 3 A (SoC unknown)",
                reason="no BMS SoC reading — charging gently until it returns",
                soc_percent=battery_level,
                detail=(
                    "The vehicle has not reported a state of charge, so the "
                    "controller cannot project the 23:30 target or choose a "
                    "discharge strategy. It charges at the minimum current "
                    "instead."
                ),
                efficiency_pct=charge_efficiency,
                efficiency_label="charge",
                min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                charge_min_a=3,
                charge_max_a=3,
                charge_activation_w=0,
                decision_tier="unknown_soc",
                import_rate_p=self._current_import_rate_p(dayMinute),
            )
            return ControlState.CHARGE, 3, 3, "IOCTGO_AGILEOUT SoC unknown, charge at 3A"

        # Planned high-value export recharge.  This buys energy before an
        # expensive export only when the planner has established that the
        # spread covers the round trip and margin.
        slot_action = self._planned_slot_actions.get(current_slot)
        if slot_action == "charge":
            recharge_cap = self.bulk_charge_cap_percent()
            if battery_level < recharge_cap:
                import_price_p = self._current_import_rate_p(dayMinute)
                target_rate_p = max(
                    (
                        self._current_export_rate_p(slot)
                        for slot in self._planned_export_slots
                        if slot > current_slot
                    ),
                    default=0.0,
                )
                self._record_decision(
                    mode=(
                        f"Charge for export ({self.MAX_CHARGE_CURRENT:.0f} A)"
                    ),
                    reason=(
                        f"import {import_price_p:.1f}p now to serve a later "
                        f"export at up to {target_rate_p:.1f}p"
                    ),
                    soc_percent=battery_level,
                    detail=(
                        f"The export plan needs more stored energy than the "
                        f"pack currently holds. SoC {battery_level}%, charge "
                        f"cap {recharge_cap:.0f}%, import "
                        f"{import_price_p:.1f}p/kWh, later export up to "
                        f"{target_rate_p:.1f}p/kWh. The spread covers the "
                        "measured round trip and margin."
                    ),
                    current_rate_p=target_rate_p,
                    efficiency_pct=(
                        self.EFFICIENCY_MODEL.charge_efficiency(
                            self.GRID_CHARGE_REFERENCE_CURRENT
                        ) * 100
                    ),
                    efficiency_label="charge",
                    min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                    charge_min_a=self.MAX_CHARGE_CURRENT,
                    charge_max_a=self.MAX_CHARGE_CURRENT,
                    charge_activation_w=0,
                    decision_tier="export_recharge",
                    import_rate_p=import_price_p,
                    charge_cap_percent=recharge_cap,
                )
                return (
                    ControlState.CHARGE,
                    self.MAX_CHARGE_CURRENT,
                    self.MAX_CHARGE_CURRENT,
                    "IOCTGO_AGILEOUT Export recharge: CHARGE AT MAX RATE",
                )
            self._record_decision(
                mode=f"Idle — SoC at {recharge_cap:.0f}% cap",
                reason="export recharge planned, but the pack is at its cap",
                soc_percent=battery_level,
                detail=(
                    f"An export recharge slot is planned, but SoC "
                    f"{battery_level}% is at or above the {recharge_cap:.0f}% "
                    "charge cap."
                ),
                decision_tier="export_recharge",
                import_rate_p=self._current_import_rate_p(dayMinute),
                charge_cap_percent=recharge_cap,
            )
            return (
                ControlState.DORMANT,
                None,
                None,
                "IOCTGO_AGILEOUT Export recharge: SoC at cap",
            )

        # Battery depleted - protect battery
        if battery_level <= self.BATTERY_PROTECTION_RESERVE_SOC:
            self._record_decision(
                mode="Idle — battery protection",
                reason=(
                    f"SoC {battery_level}% at or below the "
                    f"{self.BATTERY_PROTECTION_RESERVE_SOC}% reserve"
                ),
                soc_percent=battery_level,
                detail=(
                    f"SoC {battery_level}% is at or below the "
                    f"{self.BATTERY_PROTECTION_RESERVE_SOC}% protection "
                    "reserve. The controller will not discharge the pack."
                ),
                decision_tier="protection",
                import_rate_p=self._current_import_rate_p(dayMinute),
                charge_cap_percent=charge_cap,
            )
            return ControlState.DORMANT, None, None, "IOCTGO_AGILEOUT Battery depleted"

        # Configured hard floor.  Discharge and export stop here even when the
        # price is attractive; the physical 25% reserve above still wins if it
        # is higher.  The floor applies both when the pack is already at the
        # minimum and when the 23:30 projection is below it.  Charging from
        # solar remains allowed, so this is not a DORMANT decision except for
        # grid-support, which is an export mode.
        absolute_floor = self.hard_floor_soc()
        at_absolute_floor = battery_level <= absolute_floor
        discharge_inhibited = at_absolute_floor or self._discharge_inhibited
        if discharge_inhibited:
            self._discharge_policy = "inhibited"
            self._discharge_inhibited = True
            self._energy_shortfall = True
        if at_absolute_floor:
            floor_reason = (
                f"SoC {battery_level}% is at or below the "
                f"{absolute_floor:.0f}% hard floor"
            )
            floor_detail = (
                f"SoC {battery_level}% has reached the configured "
                f"{absolute_floor:.0f}% hard floor."
            )
        else:
            floor_reason = (
                "the projected 23:30 SoC would fall below the "
                f"{absolute_floor:.0f}% hard floor"
            )
            floor_detail = (
                f"The 23:30 projection is "
                f"{math.floor(self._projected_soc_at_2330)}%, below the "
                f"configured {absolute_floor:.0f}% hard floor."
                if self._projected_soc_at_2330 is not None
                else "The 23:30 projection is below the configured "
                f"{absolute_floor:.0f}% hard floor."
            )

        # Save Energy Session: the supplier has asked for reduced grid demand,
        # and for a battery-backed installation the useful response is to push
        # as much out as possible.  This sits above the export planner because
        # the reason for exporting is the request, not the quoted export price.
        # The hard floor is the limit: at or below it the pack idles
        # instead of exporting, even though the mode is explicit.
        if (
            session is not None
            and session.kind == GRID_SUPPORT
            and at_absolute_floor
        ):
            self._record_decision(
                mode=(
                    f"{session.label} {session.start:%H:%M}–"
                    f"{session.end:%H:%M} · export inhibited"
                ),
                reason=(
                    f"{session.label} — SoC {battery_level}% is at or below "
                    f"the {absolute_floor:.0f}% hard floor, so the pack "
                    "will not export"
                ),
                soc_percent=battery_level,
                detail=(
                    f"{session.start:%H:%M}–{session.end:%H:%M} is a "
                    "supplier-requested grid support window, but SoC "
                    f"{battery_level}% has reached the configured "
                    f"{absolute_floor:.0f}% hard floor. The pack idles "
                    "instead of exporting. Raise hard_floor_soc only "
                    "after checking the battery reserve."
                ),
                current_rate_p=self._current_export_rate_p(current_slot),
                discharge_min_a=0,
                discharge_max_a=0,
                discharge_aggressive=False,
                decision_tier="absolute_floor",
                import_rate_p=self._current_import_rate_p(dayMinute),
                charge_cap_percent=charge_cap,
            )
            return (
                ControlState.DORMANT,
                None,
                None,
                "IOCTGO_AGILEOUT Grid support inhibited at hard floor SoC",
            )

        if session is not None and session.kind == GRID_SUPPORT:
            export_rate_p = self._current_export_rate_p(current_slot)
            discharge_efficiency = (
                self.EFFICIENCY_MODEL.discharge_efficiency(
                    self.EXPORT_REFERENCE_CURRENT
                ) * 100
            )
            expected_gbp = (
                export_rate_p * self.EXPORT_POWER_KW * 0.5 / 100.0
            )
            self._record_decision(
                mode=(
                    f"{session.label} {session.start:%H:%M}–"
                    f"{session.end:%H:%M} · max export"
                ),
                reason=(
                    f"{session.label} — your supplier has asked for grid "
                    f"support; exporting at {self.MAX_DISCHARGE_CURRENT:.0f} A "
                    "regardless of the quoted export price"
                ),
                soc_percent=battery_level,
                detail=(
                    f"{session.start:%H:%M}–{session.end:%H:%M} is a "
                    "supplier-requested grid support window. SoC "
                    f"{battery_level}% is above the "
                    f"{absolute_floor:.0f}% hard floor, so the "
                    f"pack exports at {self.EXPORT_POWER_KW:.2f} kW. The quoted "
                    f"export price is {export_rate_p:.1f}p (expected "
                    f"£{expected_gbp:.2f} for the slot at "
                    f"{discharge_efficiency:.0f}% discharge efficiency), but "
                    "the support request is the reason for exporting, not the "
                    "price. The supplier reward is not booked in the ledger."
                ),
                current_rate_p=export_rate_p,
                efficiency_pct=discharge_efficiency,
                efficiency_label="discharge",
                min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                discharge_min_a=self.MAX_DISCHARGE_CURRENT,
                discharge_max_a=self.MAX_DISCHARGE_CURRENT,
                discharge_aggressive=True,
                discharge_activation_w=0,
                decision_tier="grid_support",
                import_rate_p=self._current_import_rate_p(dayMinute),
                charge_cap_percent=charge_cap,
            )
            return (
                ControlState.DISCHARGE,
                None,
                None,
                f"IOCTGO_AGILEOUT {session.label}: export at max rate",
            )

        # Configured hard floor: no discharge or export, even at a good price.
        # Charging from surplus solar is still allowed, so the pack can recover
        # during the day without importing at the peak rate.
        if discharge_inhibited:
            charge_at_cap = battery_level >= charge_cap
            if charge_at_cap:
                solar_floor_a, solar_activation_w = 0.0, 0.0
                solar_reason = (
                    "the pack is at its charge cap, so surplus solar is "
                    "exported"
                )
            else:
                solar_floor_a, solar_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
                if solar_floor_a <= 0:
                    solar_reason = (
                        "surplus solar is worth more exported now, so "
                        "charging stays off"
                    )
                else:
                    solar_reason = (
                        f"surplus solar still charges at "
                        f"≥{solar_floor_a:.0f} A "
                        f"(≈{solar_activation_w:.0f} W) up to "
                        f"{self.MAX_CHARGE_CURRENT:.0f} A"
                    )
            self._record_decision(
                mode="Idle — hard floor SoC",
                reason=(
                    f"{floor_reason}, so the pack will not discharge; "
                    f"{solar_reason}"
                ),
                soc_percent=battery_level,
                detail=(
                    f"{floor_detail} The pack will not discharge or export, "
                    "even at an attractive price. "
                    + self._solar_charge_floor_text(
                        at_cap=charge_at_cap,
                        charge_min_a=solar_floor_a,
                        activation_w=solar_activation_w,
                    )
                ),
                current_rate_p=self._current_export_rate_p(current_slot),
                charge_min_a=0 if charge_at_cap else solar_floor_a,
                charge_max_a=(
                    0 if charge_at_cap else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=0 if charge_at_cap else solar_activation_w,
                discharge_min_a=0,
                discharge_max_a=0,
                discharge_aggressive=False,
                discharge_activation_w=self.NEVER_DISCHARGE_ACTIVATION_W,
                decision_tier="absolute_floor",
                import_rate_p=self._current_import_rate_p(dayMinute),
                charge_cap_percent=charge_cap,
            )
            return (
                ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
                None,
                None,
                "IOCTGO_AGILEOUT Hard floor SoC - discharge inhibited",
            )

        # Check if current slot is a planned export slot.  Every planned
        # export stops at the bulk floor.  Scheduled grid-support sessions sit
        # above this guard and may still run down to the hard protection floor.
        planned_export = current_slot in self._planned_export_slots
        export_is_priority = (
            planned_export
            and current_slot in self._export_priority_slots(current_slot)
        )
        export_floor = config.BULK_FLOOR_SOC
        if planned_export and battery_level <= export_floor:
            debug(
                f"IOCTGO_AGILEOUT: Planned export in slot {current_slot} "
                f"stopped at the {export_floor}% bulk floor"
            )
        if planned_export and battery_level > export_floor:
            # Export at maximum rate during planned slots
            export_rate_p = self._current_export_rate_p(current_slot)
            import_price_p = self._current_import_rate_p(dayMinute)
            break_even_p = self.export_house_break_even_p(import_price_p)
            discharge_efficiency = (
                self.EFFICIENCY_MODEL.discharge_efficiency(
                    self.EXPORT_REFERENCE_CURRENT
                ) * 100
            )
            expected_gbp = (
                export_rate_p * self.EXPORT_POWER_KW * 0.5 / 100.0
            )
            debug(f"IOCTGO_AGILEOUT: In export slot {current_slot}, commanding DISCHARGE")
            self._record_decision(
                mode=(
                    f"Max discharge ({self.MAX_DISCHARGE_CURRENT:.0f} A) · "
                    + (
                        "export priority"
                        if export_is_priority
                        else "aggressive"
                    )
                ),
                reason=(
                    f"planned export slot {self._slot_range_label(current_slot)} "
                    f"at {export_rate_p:.1f}p"
                    + (
                        f" — clears the {break_even_p:.1f}p house-offset "
                        "break-even"
                        if export_is_priority
                        else ""
                    )
                ),
                soc_percent=battery_level,
                detail=(
                    f"Export slot {self._slot_range_label(current_slot)} at "
                    f"{export_rate_p:.1f}p/kWh. SoC {battery_level}%, "
                    f"expected {expected_gbp:.2f} for the slot at "
                    f"{self.EXPORT_POWER_KW:.2f} kW, discharge efficiency "
                    f"{discharge_efficiency:.0f}%."
                    + (
                        f" The break-even against offsetting house load at "
                        f"~{self.SELF_USE_DISCHARGE_REFERENCE_CURRENT:.0f} A "
                        f"is {break_even_p:.1f}p "
                        f"({self.self_use_discharge_efficiency() * 100:.0f}% "
                        f"÷ {self.export_discharge_efficiency() * 100:.0f}% "
                        f"× {import_price_p:.1f}p import), so this slot is "
                        "given priority."
                        if export_is_priority
                        else ""
                    )
                ),
                current_rate_p=export_rate_p,
                target_rate_p=export_rate_p,
                target_slot=current_slot,
                efficiency_pct=discharge_efficiency,
                efficiency_label="discharge",
                min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                discharge_min_a=self.MAX_DISCHARGE_CURRENT,
                discharge_max_a=self.MAX_DISCHARGE_CURRENT,
                discharge_aggressive=True,
                decision_tier=(
                    "export_priority" if export_is_priority else "planned_export"
                ),
                import_rate_p=import_price_p,
                charge_cap_percent=charge_cap,
            )
            return (
                ControlState.DISCHARGE,
                self.MAX_DISCHARGE_CURRENT,
                self.MAX_DISCHARGE_CURRENT,
                "IOCTGO_AGILEOUT Export slot (max discharge)",
            )

        # A planned aggressive slot is a conditional house-load action.  It
        # forces aggressive in the buffer zone and above the bulk floor; below
        # the buffer the current policy wins and the pack is conserved instead.
        slot_action = self._planned_slot_actions.get(current_slot)
        force_aggressive = (
            slot_action == "aggressive"
            and self._discharge_policy in ("aggressive", "buffer")
        )

        # Shortfall with a high-value export still ahead: keep the energy for
        # that export instead of spending it on the house at 3 A.  This is the
        # same comparison as the per-slot priority rule, applied across time:
        # importing the house now is cheaper than losing a later export that
        # clears the house-offset break-even.
        reserve_slots = self._reserve_slots_for_priority_export(
            current_slot, dayMinute
        )
        if self._energy_shortfall and not force_aggressive and reserve_slots:
            harvest_current_a = self._estimate_solar_harvest_current()
            target_slot = max(
                reserve_slots,
                key=lambda slot: self._current_export_rate_p(slot),
            )
            target_rate_p = self._current_export_rate_p(target_slot)
            import_price_p = self._current_import_rate_p(dayMinute)
            break_even_p = self.export_house_break_even_p(import_price_p)
            projected = self._projected_soc_at_2330
            projection_text = (
                f"{math.floor(projected)}%"
                if projected is not None
                else "below floor"
            )
            detail_projection = (
                f"projected 23:30 SoC {math.floor(projected)}%"
                if projected is not None
                else "23:30 SoC projection unavailable"
            )
            house_floor = self._buffer_floor_soc()
            slot_text = ", ".join(
                f"{self._slot_range_label(slot)} @ "
                f"{self._current_export_rate_p(slot):.1f}p"
                for slot in reserve_slots[:3]
            )
            if len(reserve_slots) > 3:
                slot_text += f" (+{len(reserve_slots) - 3} more)"
            at_cap = battery_level >= charge_cap
            if at_cap:
                charge_min_a, charge_activation_w = 0.0, 0.0
                charge_mode = (
                    f"Do not charge — SoC at {charge_cap:.0f}% cap · "
                    "reserve for export"
                )
            else:
                charge_min_a, charge_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
                if charge_min_a <= 0:
                    charge_mode = (
                        "Do not charge — no solar current beats the export price · "
                        "reserve for export"
                    )
                elif harvest_current_a < charge_min_a:
                    charge_mode = (
                        f"Do not charge yet — will charge from "
                        f"≥{charge_min_a:.0f} A surplus · reserve for export"
                    )
                else:
                    charge_mode = (
                        f"Charge from surplus ≥{charge_min_a:.0f} A · "
                        "reserve for export"
                    )
            self._record_decision(
                mode=charge_mode,
                reason=(
                    f"projected 23:30 SoC {projection_text} < "
                    f"{house_floor:.0f}% buffer floor — holding for "
                    f"{target_rate_p:.1f}p export"
                ),
                soc_percent=battery_level,
                detail=(
                    f"SoC {battery_level}%, {detail_projection}. Current "
                    f"import is {import_price_p:.1f}p, while the best planned "
                    f"export is {target_rate_p:.1f}p, above the "
                    f"{break_even_p:.1f}p house-offset break-even. Discharge is "
                    "paused so the pack is not spent covering the house now. "
                    f"High-value slots: {slot_text}. "
                    + self._solar_charge_floor_text(
                        at_cap=at_cap,
                        charge_min_a=charge_min_a,
                        activation_w=charge_activation_w,
                    )
                ),
                target_soc_percent=target_soc,
                projected_soc_at_2330=projected,
                current_rate_p=self._current_export_rate_p(current_slot),
                target_rate_p=target_rate_p,
                target_slot=target_slot,
                harvest_current_a=harvest_current_a,
                surplus_w=surplus_w,
                efficiency_pct=self.export_discharge_efficiency() * 100,
                efficiency_label="discharge",
                min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=0,
                discharge_max_a=0,
                discharge_aggressive=False,
                discharge_activation_w=self.NEVER_DISCHARGE_ACTIVATION_W,
                decision_tier="export_reserve",
                shortfall=True,
                import_rate_p=import_price_p,
                house_floor_soc=house_floor,
                charge_cap_percent=charge_cap,
                stored_cost_p=self._delivered_cost_per_kwh_p(),
                voltage_v=power_snapshot["voltage"] if power_snapshot else None,
            )
            return (
                ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
                None,
                None,
                "IOCTGO_AGILEOUT Shortfall: reserve energy for planned export",
            )

        # Below the buffer floor: no discretionary house discharge.  Planned
        # exports may still run down to the hard floor, but the house
        # imports rather than spending the pack below its buffer floor.
        if self._house_discharge_inhibited and not force_aggressive:
            harvest_current_a = self._estimate_solar_harvest_current()
            charge_at_cap = battery_level >= charge_cap
            if charge_at_cap:
                charge_min_a, charge_activation_w = 0.0, 0.0
                mode = (
                    f"Do not charge — SoC at {charge_cap:.0f}% cap · "
                    "buffer floor"
                )
            else:
                charge_min_a, charge_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
                if charge_min_a <= 0:
                    mode = (
                        "Do not charge — no solar current beats the export price · "
                        "buffer floor"
                    )
                else:
                    mode = (
                        f"Charge from surplus ≥{charge_min_a:.0f} A · "
                        "buffer floor"
                    )
            projected = self._projected_soc_at_2330
            projection_text = (
                f"{math.floor(projected)}%"
                if projected is not None
                else "below floor"
            )
            detail_projection = (
                f"projected 23:30 SoC {math.floor(projected)}%"
                if projected is not None
                else "23:30 SoC projection unavailable"
            )
            house_floor = self._buffer_floor_soc()
            self._record_decision(
                mode=mode,
                reason=(
                    f"projected 23:30 SoC {projection_text} < "
                    f"{house_floor:.0f}% buffer floor — no house discharge"
                ),
                soc_percent=battery_level,
                detail=(
                    f"SoC {battery_level}%, {detail_projection}. "
                    f"Buffer floor {house_floor:.0f}% "
                    f"(bulk floor {target_soc:.0f}%). Discharge is "
                    "paused so the pack is not spent below its conservative "
                    "floor. "
                    + self._solar_charge_floor_text(
                        at_cap=charge_at_cap,
                        charge_min_a=charge_min_a,
                        activation_w=charge_activation_w,
                    )
                ),
                target_soc_percent=target_soc,
                projected_soc_at_2330=projected,
                current_rate_p=self._current_export_rate_p(current_slot),
                harvest_current_a=harvest_current_a,
                surplus_w=surplus_w,
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=0,
                discharge_max_a=0,
                discharge_aggressive=False,
                discharge_activation_w=self.NEVER_DISCHARGE_ACTIVATION_W,
                decision_tier="house_floor",
                shortfall=True,
                import_rate_p=self._current_import_rate_p(dayMinute),
                house_floor_soc=house_floor,
                charge_cap_percent=charge_cap,
                stored_cost_p=self._delivered_cost_per_kwh_p(),
                voltage_v=(
                    power_snapshot["voltage"] if power_snapshot else None
                ),
            )
            return (
                ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
                None,
                None,
                "IOCTGO_AGILEOUT Buffer floor: no discretionary discharge",
            )

        # Energy shortfall: conserve energy for the house rather than exporting.
        # Stay bidirectional so surplus solar can still be absorbed, but use
        # the conservative discharge configuration in set_home_demand_levels().
        if self._energy_shortfall and not force_aggressive:
            harvest_current_a = self._estimate_solar_harvest_current()
            debug(
                f"IOCTGO_AGILEOUT: Energy shortfall (SoC {battery_level}%), "
                f"using conservative bidirectional mode"
            )
            charge_at_cap = battery_level >= charge_cap
            if charge_at_cap:
                charge_min_a, charge_activation_w = 0.0, 0.0
                mode = (
                    f"Do not charge — SoC at {charge_cap:.0f}% cap · "
                    "conservative discharge"
                )
            else:
                charge_min_a, charge_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
                if charge_min_a <= 0:
                    mode = (
                        "Do not charge — no solar current beats the export price · "
                        "conservative discharge"
                    )
                else:
                    mode = (
                        f"Charge from surplus ≥{charge_min_a:.0f} A · "
                        "conservative discharge"
                    )
            projected = self._projected_soc_at_2330
            # Display the projection floored, not rounded.  With a 45% house
            # floor a projection of 44.6% would otherwise read
            # "45% < 45% buffer floor", which looks like a contradiction even
            # though the comparison itself is correct.
            projection_text = (
                f"{math.floor(projected)}%" if projected is not None else "below floor"
            )
            detail_projection = (
                f"projected 23:30 SoC {math.floor(projected)}%"
                if projected is not None
                else "23:30 SoC projection unavailable"
            )
            house_floor = self._buffer_floor_soc()
            # Conservative discharge deliberately refuses to start below the
            # Wallbox's minimum output, so this is usually the 3 A floor.
            activation_w = self._current_discharge_activation_w(
                current_slot,
                dayMinute,
                aggressive=False,
                discharge_on=self._discharge_is_active(state),
            )
            activation_text = self._activation_note(activation_w)
            if charge_at_cap:
                reason = (
                    f"SoC {battery_level}% at the {charge_cap:.0f}% cap — "
                    "conserving energy"
                )
            elif projected is not None:
                reason = (
                    f"projected 23:30 SoC {projection_text} < "
                    f"{target_soc:.0f}% bulk floor — conserving energy "
                    "with conservative discharge"
                )
            else:
                reason = (
                    f"projected to miss the {target_soc:.0f}% aggressive "
                    "floor — conserving energy with conservative discharge"
                )
            self._record_decision(
                mode=mode,
                reason=reason,
                soc_percent=battery_level,
                detail=(
                    f"SoC {battery_level}%, {detail_projection}. "
                    f"Buffer floor {house_floor:.0f}% "
                    f"(bulk floor {target_soc:.0f}%). "
                    f"Conservative discharge {activation_text}. "
                    f"Stored energy costs "
                    f"{self._delivered_cost_per_kwh_p():.1f}p/kWh delivered "
                    f"at the {self.MIN_DISCHARGE_CURRENT:.0f} A minimum plus a "
                    f"{self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p margin. "
                    f"Harvest estimate {harvest_current_a:.0f} A. "
                    + self._solar_charge_floor_text(
                        at_cap=charge_at_cap,
                        charge_min_a=charge_min_a,
                        activation_w=charge_activation_w,
                    )
                ),
                target_soc_percent=target_soc,
                projected_soc_at_2330=projected,
                current_rate_p=self._current_export_rate_p(current_slot),
                harvest_current_a=harvest_current_a,
                surplus_w=surplus_w,
                min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=3,
                discharge_max_a=self.MAX_DISCHARGE_CURRENT,
                discharge_aggressive=False,
                discharge_activation_w=activation_w,
                decision_tier="shortfall",
                shortfall=True,
                import_rate_p=self._current_import_rate_p(dayMinute),
                house_floor_soc=house_floor,
                charge_cap_percent=charge_cap,
                stored_cost_p=self._delivered_cost_per_kwh_p(),
                voltage_v=power_snapshot["voltage"] if power_snapshot else None,
            )
            return (
                ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
                3,
                self.MAX_DISCHARGE_CURRENT,
                "IOCTGO_AGILEOUT Shortfall: conserve energy for house load",
            )

        # All other times: Decide between load-follow discharge and bidirectional mode
        # Get current slot's export rate for comparison
        # No rates means 0p; the tier logic then stores rather than exports.
        current_export_rate_p = self._current_export_rate_p(current_slot)

        # Determine if bidirectional mode is better than export (uses SoC-aware
        # logic).  Cost the solar at the current the surplus will actually
        # support, not at the 3 A floor: a sunny slot can harvest at 6-12 A,
        # where the round trip is materially better.
        harvest_current_a = self._estimate_solar_harvest_current()
        decision = self._evaluate_storage_decision(
            current_slot,
            current_export_rate_p,
            battery_level,
            harvest_current_a=harvest_current_a,
        )
        efficiency_pct = (
            decision.round_trip * 100 if decision.round_trip is not None else None
        )
        target_slot = decision.target_slot
        target_rate_p = decision.future_rate_p

        if decision.use_bidirectional:
            harvest_label = (
                f"Harvest {harvest_current_a:.0f} A"
                if harvest_current_a > self.SOLAR_CHARGE_REFERENCE_CURRENT
                else f"Harvest ≥{self.SOLAR_CHARGE_REFERENCE_CURRENT:.0f} A"
            )
            charge_at_cap = battery_level >= charge_cap
            activation_w = self._current_discharge_activation_w(
                current_slot,
                dayMinute,
                aggressive=True,
                discharge_on=self._discharge_is_active(state),
            )
            activation_text = self._activation_note(activation_w)
            if charge_at_cap:
                mode = (
                    f"Do not charge — SoC at {charge_cap:.0f}% cap · "
                    "aggressive discharge"
                )
                reason = (
                    f"SoC {battery_level}% at the {charge_cap:.0f}% cap — "
                    "covering the house instead of storing"
                )
            else:
                mode = f"{harvest_label} · aggressive discharge"
                reason = decision.reason
            reason = (
                f"{reason.rstrip('.')}. "
                f"{self._activation_explanation(activation_w)}"
            )
            # Bidirectional mode: charge from solar, prefer small export over any import
            debug(f"IOCTGO_AGILEOUT: Using LOAD_FOLLOW_BIDIRECTIONAL (current rate {current_export_rate_p:.1f}p, SoC {battery_level}%)")
            self._record_decision(
                mode=mode,
                reason=reason,
                soc_percent=battery_level,
                detail=(
                    f"{decision.tier.capitalize()} decision. SoC {battery_level}%, "
                    f"current export {current_export_rate_p:.1f}p, harvest "
                    f"estimate {harvest_current_a:.0f} A, surplus "
                    f"{surplus_w:.0f} W. Aggressive discharge {activation_text}. "
                    "Stored energy is valued at the higher of its ledger "
                    "cost and its best alternative export use; the break-even "
                    "adds the delivery loss at the actual discharge current "
                    f"and a {self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p/kWh "
                    "margin. "
                    "Detailed slot and SoC projections are in the log."
                    if surplus_w is not None
                    else (
                        f"{decision.tier.capitalize()} decision. SoC "
                        f"{battery_level}%, current export "
                        f"{current_export_rate_p:.1f}p, harvest estimate "
                        f"{harvest_current_a:.0f} A. No live power sample yet. "
                        f"Aggressive discharge {activation_text}."
                    )
                ),
                target_soc_percent=target_soc,
                projected_soc_at_2330=self._projected_soc_at_2330,
                current_rate_p=current_export_rate_p,
                target_rate_p=target_rate_p,
                target_slot=target_slot,
                harvest_current_a=harvest_current_a,
                surplus_w=surplus_w,
                efficiency_pct=efficiency_pct,
                efficiency_label=decision.efficiency_label,
                min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                charge_min_a=0 if charge_at_cap else 3,
                charge_max_a=0 if charge_at_cap else self.MAX_CHARGE_CURRENT,
                charge_activation_w=self._charge_activation_w_for_current(
                    config.WALLBOX_MIN_CHARGE_CURRENT
                ),
                discharge_min_a=3,
                discharge_max_a=self.MAX_DISCHARGE_CURRENT,
                discharge_aggressive=True,
                discharge_activation_w=activation_w,
                decision_tier=decision.tier,
                store_decision=True,
                import_rate_p=self._current_import_rate_p(dayMinute),
                house_floor_soc=self._buffer_floor_soc(),
                charge_cap_percent=charge_cap,
                stored_cost_p=self._delivered_cost_per_kwh_p(),
                voltage_v=power_snapshot["voltage"] if power_snapshot else None,
            )
            return ControlState.LOAD_FOLLOW_BIDIRECTIONAL, 3, self.MAX_DISCHARGE_CURRENT, "IOCTGO_AGILEOUT Bidirectional (store for better rate)"
        else:
            # Self-use load-follow.  The pack is not being filled for a later
            # sale, so it covers the house; a surplus is still taken, but only
            # once it supports the minimum harvest current.  That keeps a
            # trickle from displacing export revenue while letting a strong
            # surplus charge at a current where the round trip is worthwhile.
            best_future_text = (
                f"{target_rate_p:.1f}p"
                if target_rate_p is not None
                else "no future rate"
            )
            charge_at_cap = battery_level >= charge_cap
            activation_w = self._current_discharge_activation_w(
                current_slot,
                dayMinute,
                aggressive=True,
                discharge_on=self._discharge_is_active(state),
            )
            activation_text = self._activation_note(activation_w)
            committed_slot, committed_rate = self._best_planned_export_slot_rate(
                current_slot
            )
            committed_note = (
                f"The {committed_rate:.1f}p "
                f"{self._slot_range_label(committed_slot)} slot is already "
                "committed to energy in the pack, so only an unused slot can "
                "sell extra solar. "
                if committed_slot is not None
                and committed_rate > 0
                and (target_rate_p is None or committed_rate > target_rate_p)
                else ""
            )
            reason = (
                f"SoC {battery_level}% at the {charge_cap:.0f}% cap — covering "
                "the house instead of storing"
                if charge_at_cap
                else decision.reason
            )
            reason = (
                f"{reason.rstrip('.')}. "
                f"{self._activation_explanation(activation_w)}"
            )
            charge_floor_a, self_use_floor, store_floor = (
                self._effective_charge_floor_a(
                    current_export_rate_p, target_rate_p
                )
            )
            if charge_at_cap:
                charge_min_a = 0.0
                mode = (
                    f"Do not charge — SoC at {charge_cap:.0f}% cap · "
                    "aggressive discharge"
                )
                charge_note = (
                    f"Charging is inhibited at the {charge_cap:.0f}% cap. "
                )
            elif charge_floor_a is None:
                # Neither use clears the export price, so keeping the solar
                # would destroy more value than it delivers.  Close the charge
                # range rather than leave the previous mode's range in place.
                charge_min_a = 0.0
                best_value_p, best_current_a = self._best_self_use_value_p()
                mode = (
                    "Do not charge — no solar current beats the export price · "
                    f"aggressive discharge ≥{self.MIN_DISCHARGE_CURRENT:.0f} A"
                )
                charge_note = (
                    f"No measured charge current makes self-use or a later "
                    f"sale worth more than exporting at "
                    f"{current_export_rate_p:.1f}p now: the best self-use "
                    f"value is {best_value_p:.1f}p at {best_current_a:.0f} A "
                    f"after the round trip, so the surplus is sold instead. "
                )
            else:
                charge_min_a = charge_floor_a
                floor_activation_w = self._charge_activation_w_for_current(
                    charge_floor_a
                )
                # The floor is armed even when the live surplus cannot reach
                # it: a later, stronger surplus may still make charging worth
                # more than exporting.  Say so, rather than implying the car is
                # charging now.  At 22:29 with a 19.2p export the floor is 8 A
                # (self-use worth 19.5p) but the surplus is 3 A, so the honest
                # line is "not yet".
                waiting_for_surplus = (
                    harvest_current_a < charge_floor_a
                    or (
                        surplus_w is not None
                        and surplus_w < floor_activation_w
                    )
                )
                mode = (
                    (
                        f"Do not charge yet — will charge from "
                        f"≥{charge_floor_a:.0f} A surplus"
                    )
                    if waiting_for_surplus
                    else f"Charge from surplus ≥{charge_floor_a:.0f} A"
                )
                mode = (
                    f"{mode} · aggressive discharge "
                    f"≥{self.MIN_DISCHARGE_CURRENT:.0f} A"
                )
                below_text = (
                    f"Below {charge_floor_a:.0f} A the surplus is worth more "
                    "exported. "
                    if waiting_for_surplus
                    else ""
                )
                if (
                    store_floor is not None
                    and store_floor == charge_floor_a
                    and (
                        self_use_floor is None
                        or store_floor < self_use_floor
                    )
                ):
                    self_use_text = (
                        f"self-use alone would need {self_use_floor:.0f} A"
                        if self_use_floor is not None
                        else (
                            "self-use alone never clears "
                            f"{current_export_rate_p:.1f}p"
                        )
                    )
                    charge_note = (
                        f"{below_text}"
                        f"Charging starts at {charge_floor_a:.0f} A because "
                        f"the {target_rate_p:.1f}p slot makes storing worth "
                        f"more than exporting at {current_export_rate_p:.1f}p "
                        f"now; {self_use_text}. "
                        "The charge and discharge ranges are independent, so "
                        "a stronger surplus can charge while the pack still "
                        "covers the house. "
                    )
                else:
                    charge_note = (
                        f"{below_text}"
                        f"At {charge_floor_a:.0f} A the self-use value "
                        f"({self.self_use_value_threshold_p(charge_floor_a):.1f}p) "
                        f"beats exporting at {current_export_rate_p:.1f}p now. "
                        "The charge and discharge ranges are independent, so a "
                        "stronger surplus can charge while the pack still "
                        "covers the house. "
                    )
            charge_activation_w = self._charge_activation_w_for_current(
                charge_min_a
            )
            debug(
                f"IOCTGO_AGILEOUT: Using LOAD_FOLLOW_BIDIRECTIONAL self-use "
                f"(current rate {current_export_rate_p:.1f}p, "
                f"SoC {battery_level}%, charge "
                f"≥{charge_min_a:.0f}A, discharge "
                f"≥{self.MIN_DISCHARGE_CURRENT:.0f}A)"
            )
            self._record_decision(
                mode=mode,
                reason=reason,
                soc_percent=battery_level,
                detail=(
                    f"SoC {battery_level}%, "
                    f"current export {current_export_rate_p:.1f}p, harvest "
                    f"estimate {harvest_current_a:.0f} A, best unused slot "
                    f"{best_future_text}. Aggressive discharge {activation_text}. "
                    f"{charge_note}"
                    f"{committed_note}"
                    "Stored energy costs "
                    f"{self._delivered_cost_per_kwh_p():.1f}p/kWh delivered "
                    f"at the {self.MIN_DISCHARGE_CURRENT:.0f} A minimum plus a "
                    f"{self.MIN_PROFIT_MARGIN_P_PER_KWH:.1f}p margin. "
                    "Detailed slot and SoC projections are in the log."
                ),
                target_soc_percent=target_soc,
                projected_soc_at_2330=self._projected_soc_at_2330,
                current_rate_p=current_export_rate_p,
                target_rate_p=target_rate_p,
                target_slot=target_slot,
                harvest_current_a=harvest_current_a,
                surplus_w=surplus_w,
                efficiency_pct=efficiency_pct,
                efficiency_label=decision.efficiency_label,
                min_gain_p=self.MIN_PROFIT_MARGIN_P_PER_KWH,
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=self.MIN_DISCHARGE_CURRENT,
                discharge_max_a=self.MAX_DISCHARGE_CURRENT,
                discharge_aggressive=True,
                discharge_activation_w=activation_w,
                decision_tier=decision.tier,
                store_decision=False,
                import_rate_p=self._current_import_rate_p(dayMinute),
                house_floor_soc=self._buffer_floor_soc(),
                charge_cap_percent=charge_cap,
                stored_cost_p=self._delivered_cost_per_kwh_p(),
                voltage_v=power_snapshot["voltage"] if power_snapshot else None,
            )
            return (
                ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
                None,
                None,
                "IOCTGO_AGILEOUT Bidirectional self-use "
                f"(charge ≥{charge_min_a:.0f} A)",
            )

    def set_home_demand_levels(self, evseController, state: EvseAsyncState, dayMinute: int):
        """Configure home demand power levels.

        In normal operation the existing tier logic chooses between storing
        solar for a later sale and self-use load-following. The discharge
        activation is not fixed: it is the smallest house import that repays
        the stored energy after the forced minimum output is accounted for.

        When the decision is to *not* store (self-use), the controller stays
        bidirectional so the house can still discharge while the car absorbs a
        surplus. The charge floor is not a fixed current: it is the lower of
        the smallest measured current whose self-use value beats exporting now
        and the smallest whose sale in the best unused slot does. If neither
        qualifies - or the pack is at its charge cap - the charge range is
        explicitly closed to 0 A, so a stale range from the previous mode
        cannot persist.

        When the day is projected to end in an energy shortfall, the system
        instead discharges conservatively, with the activation floored at the
        Wallbox minimum (3 A, ~720 W) and a -0.5 A bias, so it covers the house
        load without intentionally exporting.  The solar charge path in that
        mode uses the same break-even floor as the normal self-use branch, so
        a high export price can close it instead of accepting a 3 A trickle.
        """
        if not hasattr(self, 'evseController'):
            self.evseController = evseController
            self.original_calculation_method = evseController.use_new_current_calculation
            evseController.use_new_current_calculation = True

        if self._last_live_override is not None:
            if self._apply_live_override(evseController):
                return

        if self._dp_control_enabled:
            if self._apply_dp_home_demand_levels(
                evseController, state, dayMinute
            ):
                self._record_live_action(state, dayMinute)
            elif self._last_dp_action is not None:
                # The action was selected but cannot be configured safely
                # (for example a missing gate).  Close both ranges rather
                # than leaving the mode's default follow range or falling
                # back to the heuristic.
                evseController.setChargeCurrentRange(0, 0)
                evseController.setDischargeCurrentRange(0, 0)
            # DP control never falls through to the heuristic ranges.  A
            # missing or blocked action is handled by get_control_state()
            # pausing the actuator; leaving the ranges as DORMANT set them is
            # safer than configuring an unrelated heuristic follow mode.
            return

        battery_level = state.battery_level
        current_slot = dayMinute // 30

        # At or above the effective ceiling the pack must not accept charge from
        # any source, including surplus solar.  Outside off-peak/export slots
        # that means a zero charge range rather than the usual 3 A floor.
        charge_at_cap = battery_level >= self.buffer_charge_cap_percent()

        # Supplier-requested sessions command a single fixed mode, so
        # load-follow ranges must not be configured on top of them.
        session = self._session_at(self.get_current_datetime())
        if session is not None:
            debug(
                f"IOCTGO_AGILEOUT: {session.label} active - skipping "
                "load-following configuration"
            )
            if session.kind == GRID_SUPPORT and state.current < -1:
                if current_slot not in self._exported_slots:
                    self._exported_slots.append(current_slot)
                    info(
                        f"IOCTGO_AGILEOUT: Export started in slot {current_slot} "
                        f"({dayMinute//60:02d}:{dayMinute%60:02d}) for "
                        f"{session.label}"
                    )
            return

        # During off-peak hours (23:30-05:30), don't configure load-following
        # The control state is already set to CHARGE at max current by get_control_state()
        if self.is_off_peak(dayMinute):
            debug(f"IOCTGO_AGILEOUT: Off-peak hours - skipping load-following configuration")
            return  # Don't configure load-following during off-peak charging

        # If we're in an export slot, don't configure load-following.  Every
        # planned export stops at the bulk floor; below it the normal house
        # configuration resumes.
        if current_slot in self._planned_export_slots:
            export_floor = config.BULK_FLOOR_SOC
            if battery_level > export_floor:
                # Export slot - max discharge already commanded by
                # get_control_state().  Just track that we're exporting.
                if state.current < -1:  # More than 1A discharge
                    if current_slot not in self._exported_slots:
                        self._exported_slots.append(current_slot)
                        info(f"IOCTGO_AGILEOUT: Export started in slot {current_slot} ({dayMinute//60:02d}:{dayMinute%60:02d})")
                return  # Don't configure load-following during export slots
            debug(
                f"IOCTGO_AGILEOUT: Export slot {current_slot} at the "
                f"{export_floor}% floor - configuring house levels"
            )

        if self._planned_slot_actions.get(current_slot) == "charge":
            debug(
                "IOCTGO_AGILEOUT: Export recharge slot - fixed CHARGE at "
                "max current, skipping load-following configuration"
            )
            return

        # A planned aggressive slot is a conditional house-load action.  It
        # forces aggressive in the buffer zone and above the bulk floor; below
        # the buffer the current policy wins and the pack is conserved instead.
        slot_action = self._planned_slot_actions.get(current_slot)
        force_aggressive = (
            slot_action == "aggressive"
            and self._discharge_policy in ("aggressive", "buffer")
        )

        # Hard floor: close the discharge range entirely.  The pack may
        # still absorb surplus solar, so charging stays available unless the
        # battery is already at its cap.
        if self._discharge_inhibited:
            if charge_at_cap:
                charge_min_a, charge_activation_w = 0.0, 0.0
            else:
                charge_min_a, charge_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
            evseController.setDischargeActivationPower(
                self.NEVER_DISCHARGE_ACTIVATION_W
            )
            evseController.setDischargeCurrentBias(0)
            evseController.setDischargeCurrentRange(0, 0)
            evseController.setChargeActivationPower(charge_activation_w)
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                charge_min_a,
                0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT,
            )
            self._update_snapshot_ranges(
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=0,
                discharge_max_a=0,
                discharge_aggressive=False,
                discharge_activation_w=self.NEVER_DISCHARGE_ACTIVATION_W,
            )
            debug(
                "IOCTGO_AGILEOUT: Hard floor SoC - discharge range "
                f"closed (0 A), solar charge floor {charge_min_a:.0f} A"
            )
            return

        # Shortfall with a high-value export ahead: hold the pack for the
        # export rather than covering the house now.  The pack may still absorb
        # surplus solar, so charging stays available unless it is at the cap.
        if (
            self._energy_shortfall
            and not force_aggressive
            and self._reserve_slots_for_priority_export(current_slot, dayMinute)
        ):
            if charge_at_cap:
                charge_min_a, charge_activation_w = 0.0, 0.0
            else:
                charge_min_a, charge_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
            evseController.setDischargeActivationPower(
                self.NEVER_DISCHARGE_ACTIVATION_W
            )
            evseController.setDischargeCurrentBias(0)
            evseController.setDischargeCurrentRange(0, 0)
            evseController.setChargeActivationPower(charge_activation_w)
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                charge_min_a,
                0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT,
            )
            self._update_snapshot_ranges(
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=0,
                discharge_max_a=0,
                discharge_aggressive=False,
                discharge_activation_w=self.NEVER_DISCHARGE_ACTIVATION_W,
            )
            debug(
                "IOCTGO_AGILEOUT: Shortfall with planned priority export - "
                f"discharge closed, solar charge floor {charge_min_a:.0f} A"
            )
            return

        # Below the buffer floor: close discretionary house discharge.  Planned
        # exports may still run down to the hard floor; surplus solar
        # can still charge.
        if self._house_discharge_inhibited and not force_aggressive:
            if charge_at_cap:
                charge_min_a, charge_activation_w = 0.0, 0.0
            else:
                charge_min_a, charge_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
            evseController.setDischargeActivationPower(
                self.NEVER_DISCHARGE_ACTIVATION_W
            )
            evseController.setDischargeCurrentBias(0)
            evseController.setDischargeCurrentRange(0, 0)
            evseController.setChargeActivationPower(charge_activation_w)
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                charge_min_a,
                0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT,
            )
            self._update_snapshot_ranges(
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=0,
                discharge_max_a=0,
                discharge_aggressive=False,
                discharge_activation_w=self.NEVER_DISCHARGE_ACTIVATION_W,
            )
            debug(
                "IOCTGO_AGILEOUT: Buffer floor - discharge closed, solar "
                f"charge floor {charge_min_a:.0f} A"
            )
            return

        # Energy shortfall: conserve energy. Stay bidirectional so surplus
        # solar is still absorbed, but discharge conservatively - cover most
        # of the house load and leave a small import rather than intentionally
        # exporting. This replaces the fixed SOC_THRESHOLD_FOR_STRATEGY test.
        if self._energy_shortfall and not force_aggressive:
            # Conservative discharge floors the activation at the Wallbox's
            # minimum output (3 A, ~720 W), so it never starts a discharge
            # that would have to export at the activation point.
            activation_w = self._current_discharge_activation_w(
                current_slot,
                dayMinute,
                aggressive=False,
                discharge_on=self._discharge_is_active(state),
            )
            if charge_at_cap:
                charge_min_a, charge_activation_w = 0.0, 0.0
            else:
                charge_min_a, charge_activation_w = (
                    self._solar_charge_floor_for_slot(current_slot)
                )
            evseController.setDischargeActivationPower(activation_w)
            evseController.setDischargeCurrentBias(
                self.CONSERVATIVE_DISCHARGE_BIAS_A
            )
            evseController.setDischargeCurrentRange(3, self.MAX_DISCHARGE_CURRENT)
            evseController.setChargeActivationPower(charge_activation_w)
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                charge_min_a,
                0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT,
            )
            self._update_snapshot_ranges(
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=3,
                discharge_max_a=self.MAX_DISCHARGE_CURRENT,
                discharge_aggressive=False,
                discharge_activation_w=activation_w,
            )
            debug(
                f"IOCTGO_AGILEOUT: Shortfall mode configured - conservative "
                f"discharge (activation={activation_w:.0f}W, bias=-0.5, "
                f"range=3-{self.MAX_DISCHARGE_CURRENT}A), solar charge floor "
                f"{charge_min_a:.0f} A"
            )
            return

        # Not shortfall: use the existing tier logic to decide between storing
        # (bidirectional) and exporting (load-follow discharge).
        # Get current export rate for comparison
        # No rates means 0p; the tier logic then stores rather than exports.
        current_export_rate_p = self._current_export_rate_p(current_slot)

        # Use the same surplus-derived harvest current as get_control_state()
        # so the control state and the configured levels agree.
        harvest_current_a = self._estimate_solar_harvest_current()
        decision = self._evaluate_storage_decision(
            current_slot,
            current_export_rate_p,
            battery_level,
            harvest_current_a=harvest_current_a,
        )

        # Aggressive discharge: start only once the forced output earns back
        # the stored energy's best alternative use or measured delivered cost,
        # whichever is higher, plus the profit margin.  The gate can sit below
        # 720 W for cheap energy, but never at the old blanket 1 W, which
        # exported at a loss.
        activation_w = self._current_discharge_activation_w(
            current_slot,
            dayMinute,
            aggressive=True,
            discharge_on=self._discharge_is_active(state),
        )

        if decision.use_bidirectional:
            # Bidirectional mode: prefer small export over any import.
            # Positive bias = favour higher discharge currents.
            evseController.setDischargeActivationPower(activation_w)
            evseController.setDischargeCurrentBias(
                self.AGGRESSIVE_DISCHARGE_BIAS_A
            )
            evseController.setDischargeCurrentRange(3, self.MAX_DISCHARGE_CURRENT)
            evseController.setChargeActivationPower(
                self._charge_activation_w_for_current(
                    config.WALLBOX_MIN_CHARGE_CURRENT
                )
            )
            evseController.setChargeCurrentBias(-0.5)
            if charge_at_cap:
                evseController.setChargeCurrentRange(0, 0)
            else:
                evseController.setChargeCurrentRange(3, self.MAX_CHARGE_CURRENT)
            self._update_snapshot_ranges(
                charge_min_a=0 if charge_at_cap else 3,
                charge_max_a=0 if charge_at_cap else self.MAX_CHARGE_CURRENT,
                charge_activation_w=self._charge_activation_w_for_current(
                    config.WALLBOX_MIN_CHARGE_CURRENT
                ),
                discharge_min_a=3,
                discharge_max_a=self.MAX_DISCHARGE_CURRENT,
                discharge_aggressive=True,
                discharge_activation_w=activation_w,
            )
            debug(f"IOCTGO_AGILEOUT: Bidirectional mode configured (activation={activation_w:.0f}W, bias=+0.5, range=3-{self.MAX_DISCHARGE_CURRENT}A)")
        else:
            # Self-use load-follow.  Cover the house and take only a surplus
            # that is worth keeping.  The minimum charge current is the
            # *effective* onset: either keeping the solar for the house
            # (self-use) or storing it for the best later slot may make it
            # worthwhile, so the lower of the two break-evens wins.  It is
            # derived from the measured efficiency curve and the live prices,
            # not a fixed 3 A or 6 A.  Both ranges are set explicitly: a stale
            # charge range from the previous mode must not leak into this one.
            target_rate_p = decision.future_rate_p
            charge_floor_a, _, _ = self._effective_charge_floor_a(
                current_export_rate_p, target_rate_p
            )
            charge_min_a = (
                0.0
                if charge_at_cap or charge_floor_a is None
                else float(charge_floor_a)
            )
            charge_activation_w = self._charge_activation_w_for_current(
                charge_min_a
            )
            evseController.setDischargeActivationPower(activation_w)
            evseController.setDischargeCurrentBias(
                self.AGGRESSIVE_DISCHARGE_BIAS_A
            )
            evseController.setDischargeCurrentRange(
                config.WALLBOX_MIN_DISCHARGE_CURRENT,
                config.WALLBOX_MAX_DISCHARGE_CURRENT,
            )
            evseController.setChargeActivationPower(charge_activation_w)
            evseController.setChargeCurrentBias(-0.5)
            evseController.setChargeCurrentRange(
                charge_min_a,
                0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT,
            )
            self._update_snapshot_ranges(
                charge_min_a=charge_min_a,
                charge_max_a=(
                    0.0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT
                ),
                charge_activation_w=charge_activation_w,
                discharge_min_a=config.WALLBOX_MIN_DISCHARGE_CURRENT,
                discharge_max_a=config.WALLBOX_MAX_DISCHARGE_CURRENT,
                discharge_aggressive=True,
                discharge_activation_w=activation_w,
            )
            debug(
                f"IOCTGO_AGILEOUT: Self-use bidirectional configured "
                f"(activation={activation_w:.0f}W, bias=+0.5, "
                f"charge={charge_min_a:.0f}-"
                f"{0 if charge_min_a <= 0 else self.MAX_CHARGE_CURRENT}A, "
                f"discharge={config.WALLBOX_MIN_DISCHARGE_CURRENT}-"
                f"{config.WALLBOX_MAX_DISCHARGE_CURRENT}A)"
            )

    def cleanup(self):
        """Persist the ledger, then restore the original calculation mode."""
        self._last_live_override = None
        self.save_state()
        if hasattr(self, 'original_calculation_method') and hasattr(self, 'evseController'):
            self.evseController.use_new_current_calculation = self.original_calculation_method

    # === OCPP Management Methods (copied from IOCTGO) ===

    def idle_ocpp_source(self) -> str:
        """Which plan defines idle slots under the current control selection."""
        return "dp" if self._dp_control_enabled else "heuristic"

    def idle_ocpp_settle_remaining(
        self, now: Optional[datetime] = None
    ) -> float:
        """Seconds left in the post-mode-change settling period."""
        if self._mode_changed_at is None:
            return 0.0
        now = now or self.get_current_datetime()
        elapsed = (now - self._mode_changed_at).total_seconds()
        return max(0.0, self.IDLE_OCPP_SETTLE_SECONDS - elapsed)

    def idle_ocpp_window(
        self, now: datetime | None = None
    ) -> Optional[tuple[datetime, datetime]]:
        """Return the current contiguous planned-idle run, if enabled.

        The source follows the control selection:

        * ``control_hist`` / ``control_comp`` use the selected DP run.  A
          slot is idle only when the DP would actually leave the Wallbox
          idle.  The previous plan is retained while a new one is computed,
          so a slot boundary does not release and re-arm OCPP.  If the DP is
          paused or has no idle action for the current slot, the window is
          ``None``.
        * ``off`` / ``preview`` use the heuristic export plan, which is what
          the live heuristic executes.

        Free-import, grid-support and EV-away sessions, off-peak charging and
        any planned charge/export/follow action all break the run.  A control
        or hybrid-mode change also suppresses the handoff for
        ``IDLE_OCPP_SETTLE_SECONDS`` so the new plan can settle.
        """
        if not config.OCPP_IDLE_ENABLED or not self.AUTO_OCPP_SUPPORTED:
            return None
        now = now or self.get_current_datetime()
        if self.idle_ocpp_settle_remaining(now) > 0:
            return None
        if self._dp_control_enabled:
            return self._dp_idle_window(now)
        return self._export_plan_idle_window(now)

    def idle_ocpp_plan_ready(
        self, now: datetime | None = None
    ) -> bool:
        """Whether the tariff has a usable plan for the current slot."""
        now = now or self.get_current_datetime()
        current_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        try:
            plan_soc = float(self._last_plan_soc)
        except (TypeError, ValueError):
            plan_soc = -1.0
        plan_known = math.isfinite(plan_soc) and plan_soc >= 0.0
        if not self._dp_control_enabled:
            return plan_known and (
                self._last_plan_slot == current_slot
                or bool(self._planned_slot_actions)
            )
        run = self._selected_dp_run()
        return self._dp_run_usable(run, current_slot, now)

    @staticmethod
    def _idle_run_window(
        now: datetime,
        slot: int,
        is_idle,
        plan_start: int,
        horizon: int,
    ) -> Optional[tuple[datetime, datetime]]:
        """Expand the contiguous idle run containing *slot*."""
        if slot < plan_start or slot > horizon or not is_idle(slot):
            return None
        start_slot = slot
        while start_slot > plan_start and is_idle(start_slot - 1):
            start_slot -= 1
        end_slot = slot + 1
        while end_slot <= horizon and is_idle(end_slot):
            end_slot += 1
        midnight = datetime.combine(now.date(), time())
        return (
            midnight + timedelta(minutes=30 * start_slot),
            midnight + timedelta(minutes=30 * end_slot),
        )

    def _session_slots_for_day(
        self, day
    ) -> tuple[set[int], set[int], set[int]]:
        """Free-import, grid-support and EV-away slots for *day*."""
        store = getattr(self, "session_store", None)
        if store is None:
            return set(), set(), set()
        return (
            store.free_import_slots(day),
            store.slots_for_kind(day, GRID_SUPPORT),
            store.away_slots(day),
        )

    def _export_plan_idle_window(
        self, now: datetime
    ) -> Optional[tuple[datetime, datetime]]:
        """Idle run from the heuristic's export plan."""
        actions = dict(self._planned_slot_actions)
        if not actions:
            return None
        slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        free, grid, away = self._session_slots_for_day(now.date())

        def planned_idle(index: int) -> bool:
            if index in free or index in grid or index in away:
                return False
            if self.is_off_peak(index * 30):
                return False
            return actions.get(index) in (None, "idle")

        return self._idle_run_window(
            now, slot, planned_idle, min(actions), max(actions)
        )

    def _dp_idle_kind_at(
        self,
        run: dict,
        policy: Optional[dict],
        slot: int,
        soc: Optional[float],
        day,
    ) -> Optional[str]:
        """Best DP action kind for *slot* at the live SoC estimate.

        The live policy cell is the primary control surface, so the idle
        window must follow it rather than only the recorded run path.  The
        recorded path remains the fallback when no policy surface exists.
        """
        cells = policy.get((day, slot)) if policy else None
        if cells and soc is not None:
            step = float(self._soc_step_percent())
            if step > 0:
                index = int(round(float(soc) / step))
                index = max(0, min(len(cells) - 1, index))
                option = cells[index].action
                if option is not None:
                    return str(option.kind)
        action = self._dp_action_for_slot(run, slot, day)
        if action is None:
            return None
        return str(action.get("kind") or "")

    def _dp_idle_window(
        self, now: datetime
    ) -> Optional[tuple[datetime, datetime]]:
        """Idle run from the DP run that is actually driving this slot."""
        current_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
        run = self._selected_dp_run()
        # The previous plan is retained while a new one is computed, so an
        # OCPP handoff is not released and re-armed at a slot boundary.
        if not self._dp_run_usable(run, current_slot, now):
            return None

        action_slots: list[int] = []
        for item in run.get("actions") or []:
            try:
                when = datetime.fromisoformat(str(item.get("start")))
            except (TypeError, ValueError):
                continue
            if when.date() != now.date():
                continue
            slot = item.get("slot")
            if isinstance(slot, int) and 0 <= slot <= 47:
                action_slots.append(slot)
        if not action_slots:
            return None

        policy = self._selected_policy()
        soc: Optional[float] = None
        if self._soc_estimator is not None:
            soc = self._soc_estimator.soc_percent
            if (
                ev_readiness_store.active() is not None
                and self._readiness_soc_stale(now)
            ):
                soc = self._soc_estimator.lower_bound()
        elif self._last_reported_soc is not None:
            soc = float(self._last_reported_soc)

        live_action = self._last_dp_action
        if (
            isinstance(live_action, dict)
            and live_action.get("slot") == current_slot
            and live_action.get("kind")
        ):
            current_kind = str(live_action.get("kind"))
        else:
            current_kind = self._dp_idle_kind_at(
                run, policy, current_slot, soc, now.date()
            )
        if current_kind != "idle":
            return None

        free, grid, away = self._session_slots_for_day(now.date())

        def planned_idle(index: int) -> bool:
            if index in free or index in grid or index in away:
                return False
            if self.is_off_peak(index * 30):
                return False
            return (
                self._dp_idle_kind_at(
                    run, policy, index, soc, now.date()
                )
                == "idle"
            )

        return self._idle_run_window(
            now,
            current_slot,
            planned_idle,
            min(action_slots),
            max(action_slots),
        )

    def should_enable_ocpp_due_to_soc(self, state):
        """Check if OCPP should be enabled due to low SoC."""
        if not self.AUTO_OCPP_SUPPORTED:
            return False
        if state.battery_level < 0:
            return False
        return state.battery_level < self.OCPP_ENABLE_SOC_THRESHOLD
    
    def should_enable_ocpp_due_to_time(self, dayMinute):
        """Check if OCPP should be enabled due to time (23:30)."""
        if not self.AUTO_OCPP_SUPPORTED:
            return False
        return dayMinute >= self.OCPP_ENABLE_TIME or dayMinute <= 5 * 60 + 30 # between OCPP_ENABLE_TIME and 05:30, wrapping around midnight

    def _schedule_return_to_smart(self):
        """Schedule events to return to smart tariff when OCPP is enabled.
        
        Creates two events:
        1. Unconditional: AT OCPP_DISABLE_TIME -> switch to "smart"
        2. Conditional: BETWEEN 05:30 (next day) AND OCPP_DISABLE_TIME, 
           IF SoC >= OCPP_DISABLE_SOC_THRESHOLD -> switch to "smart"
        """
        from datetime import datetime, timedelta
        from evse_controller.scheduler import ScheduledEvent

        now = self.get_current_datetime()
        
        # Calculate OCPP disable time for today/tomorrow
        disable_hour, disable_minute = map(int, self.OCPP_DISABLE_TIME_STR.split(':'))
        target_disable_time = now.replace(hour=disable_hour, minute=disable_minute, second=0, microsecond=0)
        
        # If disable time is already past today, schedule for tomorrow
        if target_disable_time <= now:
            target_disable_time += timedelta(days=1)
        
        # Event 1: Unconditional switch to smart at OCPP_DISABLE_TIME
        event_unconditional = ScheduledEvent(
            timestamp=target_disable_time,
            state="smart"
        )
        self._add_scheduled_event(event_unconditional)
        info(f"IOCTGO_AGILEOUT Scheduled unconditional return to smart at {target_disable_time}")
        
        # Event 2: Conditional switch to smart if SoC threshold is reached
        # Window: 05:30 next day to OCPP_DISABLE_TIME
        # Calculate 05:30 for the day after today (next morning)
        next_day = now.date() + timedelta(days=1)
        window_start = datetime(next_day.year, next_day.month, next_day.day, 5, 30, 0, 0)
        
        # The window end is the same as the unconditional event time
        # But we need it in HH:MM format for the scheduler
        window_end_str = self.OCPP_DISABLE_TIME_STR
        
        # Create conditional event
        # Note: The event timestamp is the window start (05:30), and time_window_end is the disable time
        event_conditional = ScheduledEvent(
            timestamp=window_start,
            state="smart",
            time_window_end=window_end_str,
            min_soc=float(self.OCPP_DISABLE_SOC_THRESHOLD)
        )
        self._add_scheduled_event(event_conditional)
        info(f"IOCTGO_AGILEOUT Scheduled conditional return to smart: BETWEEN 05:30 AND {window_end_str}, IF SoC >= {self.OCPP_DISABLE_SOC_THRESHOLD}%")

    def _add_scheduled_event(self, event):
        """Add a scheduled event using the scheduler from the main controller."""
        from evse_controller.smart_evse_controller import scheduler
        scheduler.add_event(event)

    def _ocpp_check_turn_on(self, state: EvseAsyncState, dayMinute: int):
        """Turn on OCPP if time or SoC condition is met.
        
        When OCPP is triggered (by SoC or time), this method:
        1. Sends "ocpp" command to switch to OCPP mode
        2. Creates an unconditional event to switch back at OCPP_DISABLE_TIME
        3. Creates a conditional event to switch back early if SoC threshold is reached
           (between 05:30 next day and OCPP_DISABLE_TIME)
        """
        should_enable_due_to_soc = self.should_enable_ocpp_due_to_soc(state)
        should_enable_due_to_time = self.should_enable_ocpp_due_to_time(dayMinute)

        if not self.AUTO_OCPP_SUPPORTED:
            return

        # Handle OCPP enable (both SoC and time triggers use the command queue)
        if should_enable_due_to_soc or should_enable_due_to_time:
            trigger_type = "SoC" if should_enable_due_to_soc else "time"
            info(f"IOCTGO_AGILEOUT Requesting OCPP enable via command queue ({trigger_type}-triggered)")

            # Put the 'ocpp' command in the queue to switch to OCPP mode
            if self.command_queue:
                self.command_queue.put("ocpp")
                info(f"IOCTGO_AGILEOUT OCPP enable command sent to queue ({trigger_type}-triggered)")

                # Schedule events to return to smart tariff
                self._schedule_return_to_smart()
