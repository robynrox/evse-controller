"""Tests for IOctGoWithAgileOutgoingTariff bidirectional storage decision logic."""

import pytest
from unittest.mock import Mock, patch, MagicMock
from datetime import datetime, timedelta, timezone, time
import json
from evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing import (
    DecisionSnapshot,
    IOctGoWithAgileOutgoingTariff,
)
from evse_controller.load_profile import SlotLoad
from evse_controller.energy_sessions import (
    EV_AWAY,
    FREE_IMPORT,
    GRID_SUPPORT,
    EnergySession,
    SessionStore,
)
from evse_controller.drivers.EvseController import ControlState, EvseController
from evse_controller.drivers.Power import Power
from evse_controller.drivers.evse.async_interface import (
    EvseAsyncState,
    EvseState,
)
from evse_controller.ev_readiness import (
    EvReadinessTarget,
    ev_readiness_store,
)
from evse_controller.planner.version import SOLVER_VERSION
from evse_controller.control_overrides import LiveOverride
from evse_controller.utils.config import config, Config


def create_test_state(battery_level: int, current: float = 0.0) -> EvseAsyncState:
    """Helper function to create a test state with specified battery level"""
    state = EvseAsyncState()
    state.battery_level = battery_level
    state.current = current
    return state


def create_mock_agile_rates(base_date=None):
    """Create mock Agile Outgoing rates for testing.

    ``base_date`` keeps the generated series on the same local day as the
    tariff's mocked clock.  It defaults to today so existing direct callers
    keep working.

    Creates a realistic rate profile with:
    - Low rates overnight (00:00-05:30): 3-5p
    - Medium rates morning (05:30-16:00): 8-12p
    - Peak rates evening (16:00-19:00): 25-35p
    - Medium rates night (19:00-23:30): 10-15p
    """
    rates = []
    base_date = (base_date or _fixed_test_now()).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    
    # Define rate profile (hour, minute, rate_p)
    rate_profile = [
        # Overnight low rates
        (0, 0, 4.0), (0, 30, 3.5), (1, 0, 3.0), (1, 30, 3.0),
        (2, 0, 3.0), (2, 30, 3.0), (3, 0, 3.5), (3, 30, 4.0),
        (4, 0, 4.5), (4, 30, 5.0), (5, 0, 5.5), (5, 30, 6.0),
        # Morning medium rates
        (6, 0, 8.0), (6, 30, 9.0), (7, 0, 10.0), (7, 30, 11.0),
        (8, 0, 12.0), (8, 30, 11.0), (9, 0, 10.0), (9, 30, 9.0),
        (10, 0, 8.5), (10, 30, 8.0), (11, 0, 8.0), (11, 30, 8.5),
        (12, 0, 9.0), (12, 30, 9.5), (13, 0, 10.0), (13, 30, 10.5),
        (14, 0, 11.0), (14, 30, 11.5), (15, 0, 12.0), (15, 30, 12.5),
        # Evening peak rates
        (16, 0, 18.0), (16, 30, 22.0), (17, 0, 28.0), (17, 30, 32.0),
        (18, 0, 35.0), (18, 30, 30.0), (19, 0, 25.0), (19, 30, 20.0),
        # Night medium rates
        (20, 0, 15.0), (20, 30, 14.0), (21, 0, 13.0), (21, 30, 12.0),
        (22, 0, 11.0), (22, 30, 10.0), (23, 0, 9.0), (23, 30, 8.0),
    ]
    
    for hour, minute, rate in rate_profile:
        start = base_date.replace(hour=hour, minute=minute)
        end = start + timedelta(minutes=30)
        rates.append({
            'start': start,
            'end': end,
            'rate': rate
        })
    
    return rates


def _fixed_test_now(hour: int = 12, minute: int = 0) -> datetime:
    """A deterministic local clock for tariff tests.

    Tests must not depend on the wall-clock hour.  Values such as the
    self-use threshold and export plans are based on the prices still ahead
    today, so a late-evening test run would otherwise see the cheap window
    already open and assert against different numbers.  Keeping today's date
    preserves the tests that compare with ``datetime.now().date()``.
    """
    return datetime.now().replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )


def _build_tariff(state_path=None, now=None) -> IOctGoWithAgileOutgoingTariff:
    """Create a tariff instance with the Wallbox thread and clock mocked out."""
    fixed_now = now or _fixed_test_now()
    mock_thread = Mock()
    mock_thread.getBatteryChargeLevel = Mock(return_value=75)
    mock_thread.get_state = Mock(return_value={})

    with patch(
        'evse_controller.drivers.evse.wallbox.wallbox_thread.WallboxThread.get_instance',
        return_value=mock_thread,
    ), patch.object(
        IOctGoWithAgileOutgoingTariff,
        "get_current_datetime",
        return_value=fixed_now,
    ), patch.object(
        IOctGoWithAgileOutgoingTariff,
        "_fetch_rates_async",
    ), patch.object(
        IOctGoWithAgileOutgoingTariff,
        "_fetch_import_rates_async",
    ):
        tariff = IOctGoWithAgileOutgoingTariff(state_path=state_path)
    # Tests that need another hour call set_time_functions afterwards.  This
    # default keeps every other test on the same deterministic clock,
    # including the values cached during construction.
    tariff.set_time_functions(datetime_func=lambda: fixed_now)
    tariff.agile_rates = create_mock_agile_rates(base_date=fixed_now)
    tariff._planned_export_slots = []  # No planned exports for these tests
    return tariff


@pytest.fixture
def agile_tariff(tmp_path):
    """Create tariff instance with mocked Agile rates.

    The rolling load profile is pointed at a temporary directory so a test
    never reads (or writes) the live history.
    """
    tariff = _build_tariff()
    tariff._load_profile.set_directory(tmp_path / "load_profile")
    yield tariff


class TestStorageFloorThreshold:
    """Test Tier 1: Storage Floor (< 5p/kWh) - always store."""
    
    def test_rate_below_floor_always_store(self, agile_tariff):
        """When rate < 5p, should store regardless of SoC or future rates."""
        # Rate of 3p at slot 4 (02:00-02:30)
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=4,
            current_export_rate_p=3.0,
            soc_percent=80  # High SoC
        )
        assert result is True, "Should store when rate < floor (5p), even with high SoC"
    
    def test_rate_at_floor_boundary(self, agile_tariff):
        """Test behavior at exactly 5p boundary."""
        # Rate of 4.9p should store
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=4,
            current_export_rate_p=4.9,
            soc_percent=80
        )
        assert result is True, "Should store when rate < 5p"
        
        # Rate of 5.0p should NOT trigger Tier 1 (may trigger other tiers)
        # This will fall through to Tier 3 evaluation
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=4,
            current_export_rate_p=5.0,
            soc_percent=80
        )
        # At 5p with high SoC, Tier 3 applies: best_future × 0.5 > 5?
        # Best future is 35p, 35 × 0.5 = 17.5p > 5p, so should still store
        assert result is True


class TestSelfUseValueThreshold:
    """Test Tier 2: Self-Use Value (5p-SELF_USE_VALUE_THRESHOLD_P/kWh with dynamic SoC threshold)."""

    def test_rate_below_self_use_with_low_soc(self, agile_tariff):
        """When 5p < rate < SELF_USE_VALUE_THRESHOLD_P and SoC below dynamic threshold, should store for self-use."""
        # Rate of 10p, low SoC (30%)
        # At slot 20 (10:00), remaining slots = 47 - 20 = 27
        # Dynamic threshold = 60% + (27 × 1.0%) = 87%
        # SoC 30% < 87%, should store
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=20,  # 10:00-10:30, rate ~10p
            current_export_rate_p=10.0,
            soc_percent=30  # Low SoC (below dynamic threshold)
        )
        assert result is True, "Should store when rate < self-use value (SELF_USE_VALUE_THRESHOLD_P) and SoC below dynamic threshold"

    def test_rate_below_self_use_with_high_soc(self, agile_tariff):
        """When 5p < rate < SELF_USE_VALUE_THRESHOLD_P and SoC above dynamic threshold, fall through to Tier 3."""
        # Rate of 10p at slot 20 (10:00)
        # Dynamic threshold = 60% + (27 × 1.0%) = 87%
        # SoC 90% > 87%, should fall through to Tier 3
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=20,
            current_export_rate_p=10.0,
            soc_percent=90  # High SoC (above dynamic threshold)
        )
        # Falls to Tier 3: best_future (35p) × 0.5 = 17.5p > 10p, so store
        assert result is True, "Should store when future rate justifies (Tier 3)"

    def test_rate_at_self_use_boundary_low_soc(self, agile_tariff):
        """Test behavior at SELF_USE_VALUE_THRESHOLD_P boundary with low SoC."""
        # Rate of 15.5p (just below self-use threshold), low SoC
        # At slot 32 (16:00), remaining slots = 47 - 32 = 15
        # Dynamic threshold = 60% + (15 × 1.0%) = 75%
        # SoC 30% < 75%, should store
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=32,  # 16:00-16:30
            current_export_rate_p=15.5,
            soc_percent=30
        )
        assert result is True, "Should store when rate < SELF_USE_VALUE_THRESHOLD_P and SoC below dynamic threshold"

    def test_rate_above_self_use_threshold(self, agile_tariff):
        """When rate > SELF_USE_VALUE_THRESHOLD_P, only Tier 3 applies."""
        # Rate of 20p (above self-use threshold)
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=35,  # 17:30-18:00, peak rate
            current_export_rate_p=20.0,
            soc_percent=30  # Low SoC doesn't matter above threshold
        )
        # Tier 3: best remaining future rate after excluding current slot
        # Best might be 35p at slot 36 (18:00), 35 × 0.5 = 17.5p < 20p
        # So should export
        assert result is False, "Should export when current rate > adjusted future rate"

    def test_dynamic_threshold_early_day(self, agile_tariff):
        """Test dynamic threshold is higher early in the day."""
        # At slot 10 (05:00), remaining slots = 47 - 10 = 37
        # Dynamic threshold = 60% + (37 × 1.0%) = 97%
        # SoC 80% < 97%, should store
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=10,
            current_export_rate_p=10.0,  # Below self-use threshold
            soc_percent=80
        )
        assert result is True, "Should store early in day when dynamic threshold is high"

    def test_dynamic_threshold_late_day(self, agile_tariff):
        """Test dynamic threshold approaches minimum late in the day."""
        # At slot 43 (21:30), remaining slots = 47 - 43 = 4.
        # With the wider default bulk floor (35%), the dynamic threshold is
        # 35% + (4 × 1.0%) = 39%.
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=43,
            current_export_rate_p=10.0,  # Below self-use threshold
            soc_percent=30
        )
        # SoC 30% < 39% dynamic threshold, so Tier 2 applies
        assert result is True, "Late day: SoC below dynamic threshold (30% < 39%), Tier 2 applies"


class TestFutureExportOptimization:
    """Test Tier 3: Future Export Optimization."""
    
    def test_future_rate_justifies_storage(self, agile_tariff):
        """When future_rate × 0.5 > current_rate, should store."""
        # Current rate 12p, best future 35p
        # 35 × 0.5 = 17.5p > 12p, should store
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=28,  # 14:00-14:30, rate ~11p
            current_export_rate_p=12.0,
            soc_percent=80  # High SoC
        )
        assert result is True, "Should store when future justifies (35×0.5=17.5 > 12)"
    
    def test_future_rate_does_not_justify(self, agile_tariff):
        """When future_rate × 0.5 < current_rate, should export."""
        # Current rate 25p, best remaining future might be 20p
        # 20 × 0.5 = 10p < 25p, should export
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=38,  # 19:00-19:30, rate ~20p
            current_export_rate_p=25.0,
            soc_percent=80
        )
        assert result is False, "Should export when current > adjusted future"
    
    def test_unknown_soc_falls_back_to_tier3(self, agile_tariff):
        """When SoC is unknown (-1), only Tier 3 applies."""
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=20,
            current_export_rate_p=10.0,
            soc_percent=-1  # Unknown
        )
        # Tier 3 only: 35 × 0.5 = 17.5p > 10p, store
        assert result is True


class TestHarvestCurrentDecision:
    """The store/export decision is costed at the current solar will use."""

    def test_strong_surplus_stores_where_3a_would_export(self, agile_tariff):
        """At 22p with a 35p future: 3 A exports, a 6 A harvest stores.

        35p x 0.547 = 19.1p < 22p (export), but 35p x 0.734 = 25.7p > 22p
        (store).  This is the case the old fixed-3-A assumption got wrong.
        """
        kicker = dict(
            current_slot=33,  # 16:30, next peak is 35p at 18:00
            current_export_rate_p=22.0,
            soc_percent=80,
        )

        assert agile_tariff._should_use_bidirectional_mode(
            **kicker, harvest_current_a=3
        ) is False
        assert agile_tariff._should_use_bidirectional_mode(
            **kicker, harvest_current_a=6
        ) is True

    def test_self_use_threshold_moves_with_harvest_current(self, agile_tariff):
        """15p is above the 3 A self-use value but below the 6 A one."""
        kicker = dict(
            current_slot=39,  # 19:30, best remaining future is 15p
            current_export_rate_p=15.0,
            soc_percent=30,  # below the 60% + 8 slots dynamic threshold
        )

        assert agile_tariff._should_use_bidirectional_mode(
            **kicker, harvest_current_a=3
        ) is False
        assert agile_tariff._should_use_bidirectional_mode(
            **kicker, harvest_current_a=6
        ) is True

    def test_default_harvest_current_is_minimum(self, agile_tariff):
        """Without a surplus estimate the conservative 3 A assumption holds."""
        assert agile_tariff.SOLAR_CHARGE_REFERENCE_CURRENT == pytest.approx(3)
        assert agile_tariff.solar_export_round_trip() == pytest.approx(
            agile_tariff.EFFICIENCY_MODEL.round_trip_efficiency(3, 32)
        )


class TestPlannedExportSlotExplanation:
    """A committed export slot is not a sale price for extra solar.

    At a high SoC the export plan already spends the pack's spare capacity on
    the best slot of the day.  Solar stored now can only be sold in the next
    unused slot, so ``no store`` is the right decision even with a strong
    surplus.  The reason must say that, because naming only the unused rate
    looks like the planner has missed the good price.
    """

    @staticmethod
    def _set_two_peak_rates(tariff, now_slot=24, now_rate=21.4, later_slot=32,
                            later_rate=30.5, default=5.0):
        base = _fixed_test_now().replace(hour=0, minute=0, second=0, microsecond=0)
        rates = []
        for slot in range(48):
            start = base + timedelta(minutes=30 * slot)
            rate = now_rate if slot == now_slot else (
                later_rate if slot == later_slot else default
            )
            rates.append({"start": start, "end": start + timedelta(minutes=30),
                          "rate": rate})
        tariff.agile_rates = rates

    def test_committed_slot_is_named_in_the_no_store_reason(self, agile_tariff):
        self._set_two_peak_rates(agile_tariff)
        agile_tariff._planned_export_slots = [32]

        decision = agile_tariff._evaluate_storage_decision(
            24, 21.4, 90, harvest_current_a=6
        )

        assert decision.use_bidirectional is False
        # 30.5p is in the plan, so the marginal sale is the next unused slot.
        assert decision.future_rate_p == pytest.approx(21.4)
        assert "30.5p at 16:00–16:30 is already committed" in decision.reason
        assert "best unused slot is 21.4p" in decision.reason
        assert "15.5p after the 73% round trip" in decision.reason
        assert "no future slot beats" not in decision.reason

    def test_unplanned_slot_still_stores(self, agile_tariff):
        """Without the commitment the same surplus stores at 30.5p."""
        self._set_two_peak_rates(agile_tariff)
        agile_tariff._planned_export_slots = []

        decision = agile_tariff._evaluate_storage_decision(
            24, 21.4, 80, harvest_current_a=6
        )

        assert decision.use_bidirectional is True
        assert decision.target_slot == 32
        assert "storing solar" in decision.reason

    def test_higher_unused_slot_is_valued_not_denied(self, agile_tariff):
        """A 30.5p slot is not "no future slot" just because 3 A loses 45%.

        This is the 09:30 case: no solar surplus, 19.9p now, 30.5p later, and
        a 3 A harvest.  (30.5 - 0.3) x 0.547 = 16.5p, so exporting now wins.
        """
        self._set_two_peak_rates(agile_tariff, now_slot=19, now_rate=19.9)
        agile_tariff._planned_export_slots = []

        decision = agile_tariff._evaluate_storage_decision(
            19, 19.9, 78, harvest_current_a=3
        )

        assert decision.use_bidirectional is False
        assert "future 30.5p at 16:00–16:30" in decision.reason
        assert "30.2p × 55% = 16.5p ≤ 19.9p now" in decision.reason
        assert "no future slot beats" not in decision.reason

    def test_best_planned_rate_ignores_past_slots(self, agile_tariff):
        self._set_two_peak_rates(agile_tariff)
        agile_tariff._planned_export_slots = [20, 32, 47]

        slot, rate = agile_tariff._best_planned_export_slot_rate(24)

        assert slot == 32
        assert rate == pytest.approx(30.5)

    def test_no_planned_slots_returns_nothing(self, agile_tariff):
        agile_tariff._planned_export_slots = []

        assert agile_tariff._best_planned_export_slot_rate(24) == (None, 0.0)


class TestSolarHarvestCurrentEstimate:
    """Estimate the load-following charge current from the live surplus."""

    @staticmethod
    def _attach(tariff, surplus_w, voltage=240.0, bias=-0.5):
        controller = Mock()
        controller.chargeCurrentBias = bias
        # getHomeWatts() = ch1 - ch2, and -getHomeWatts() is the solar surplus.
        controller.current_grid_power = Power(
            ch1Watts=0, ch2Watts=surplus_w, voltage=voltage
        )
        tariff.evseController = controller
        return controller

    def test_uses_surplus_and_snaps_up_to_measured_point(self, agile_tariff):
        # 1680 W / 240 V = 7 A, -0.5 A bias = 6.5 A -> 7 A measured point.
        self._attach(agile_tariff, 1680)
        assert agile_tariff._estimate_solar_harvest_current() == pytest.approx(7)

    def test_fractional_surplus_rounds_up(self, agile_tariff):
        # 1320 W / 240 V = 5.5 A -> 6 A, not 5 A.  Efficiency improves with
        # current, so rounding down would understate a store that pays.
        self._attach(agile_tariff, 1320, bias=0.0)
        assert agile_tariff._estimate_solar_harvest_current() == pytest.approx(6)

    def test_surplus_at_a_measured_point_stays_there(self, agile_tariff):
        # 1200 W / 240 V = 5 A, -0.5 A bias = 4.5 A -> 5 A.
        self._attach(agile_tariff, 1200)
        assert agile_tariff._estimate_solar_harvest_current() == pytest.approx(5)

    def test_weak_surplus_stays_at_minimum(self, agile_tariff):
        # 720 W / 240 V = 3 A, bias takes it to 2.5 A -> clamped to 3 A.
        self._attach(agile_tariff, 720)
        assert agile_tariff._estimate_solar_harvest_current() == pytest.approx(3)

    def test_huge_surplus_clamps_to_measured_model(self, agile_tariff):
        """Efficiency is flat above 16 A, so the estimate stops there."""
        self._attach(agile_tariff, 20000)
        assert agile_tariff._estimate_solar_harvest_current() == pytest.approx(16)

    def test_no_power_reading_falls_back_to_minimum(self, agile_tariff):
        agile_tariff.evseController = None
        assert agile_tariff._estimate_solar_harvest_current() == pytest.approx(3)

    def test_missing_voltage_uses_nominal(self, agile_tariff):
        self._attach(agile_tariff, 1680, voltage=0)
        assert agile_tariff._estimate_solar_harvest_current() == pytest.approx(7)


class TestExampleScenarios:
    """Test the example scenarios from the docstring."""

    def test_scenario_1_trivial_rate(self, agile_tariff):
        """Example 1: 3p/kWh current, 10p/kWh future → STORE (Tier 1)."""
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=4,  # 02:00-02:30, ~3p
            current_export_rate_p=3.0,
            soc_percent=50
        )
        assert result is True, "STORE: rate too trivial (3p < 5p floor)"

    def test_scenario_2_low_rate_low_soc(self, agile_tariff):
        """Example 2: 6p/kWh current, 8p/kWh future, low SoC → STORE (Tier 2)."""
        # At slot 12 (06:00), remaining slots = 47 - 12 = 35
        # Dynamic threshold = 60% + (35 × 1.0%) = 95%
        # SoC 30% < 95%, should store via Tier 2
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=12,  # 06:00-06:30, ~8p
            current_export_rate_p=6.0,
            soc_percent=30  # Low SoC (below dynamic threshold)
        )
        assert result is True, "STORE: self-use value (6p < SELF_USE_VALUE_THRESHOLD_P, SoC below dynamic threshold)"

    def test_scenario_3_low_rate_high_soc(self, agile_tariff):
        """Example 3: 6p/kWh current, 8p/kWh future, high SoC → Tier 3 evaluation."""
        # At slot 12 (06:00), remaining slots = 35
        # Dynamic threshold = 60% + 35 = 95%
        # SoC 80% < 95%, still below dynamic threshold, so Tier 2 applies
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=12,
            current_export_rate_p=6.0,
            soc_percent=80  # High SoC but still below dynamic threshold
        )
        # Actually stores via Tier 2 since 80% < 95%
        assert result is True, "STORE: SoC below dynamic threshold (Tier 2)"

    def test_scenario_4_high_rate_good_future(self, agile_tariff):
        """Example 4: 20p/kWh current, 45p/kWh future → STORE (Tier 3)."""
        # Note: Our mock rates max at 35p, so adjust test
        # With 20p current and 35p future: 35×0.5=17.5p < 20p → EXPORT
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=38,  # 19:00-19:30
            current_export_rate_p=20.0,
            soc_percent=80
        )
        # Best remaining future after 19:00 is ~15p at 20:00
        # 15 × 0.5 = 7.5p < 20p, EXPORT
        assert result is False, "EXPORT: current (20p) > adjusted future"

    def test_scenario_5_high_rate_poor_future(self, agile_tariff):
        """Example 5: 20p/kWh current, 30p/kWh future → EXPORT (Tier 3)."""
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=36,  # 18:00-18:30, peak
            current_export_rate_p=30.0,
            soc_percent=80
        )
        # Best remaining: 25p at 19:00, 25×0.5=12.5p < 30p → EXPORT
        assert result is False, "EXPORT: current (30p) > adjusted future (12.5p)"


class TestSetHomeDemandLevels:
    """Test set_home_demand_levels() configures correctly for bidirectional."""
    
    def test_bidirectional_configuration(self, agile_tariff):
        """Test demand levels when bidirectional mode is active."""
        mock_controller = Mock()
        mock_controller.use_new_current_calculation = False
        state = create_test_state(50)
        
        # Force bidirectional by setting low rate
        agile_tariff._planned_export_slots = []
        
        agile_tariff.set_home_demand_levels(mock_controller, state, 120)  # 02:00
        
        # Verify initialization
        assert mock_controller.use_new_current_calculation is True
        
        # When in bidirectional mode, should configure:
        # - Activation power: 1W (discharge at low surplus)
        # - Bias: +0.5 (favor higher currents)
        # - Range: 3A to max
        # Note: This depends on the rate at 02:00 triggering bidirectional
        # which it should (3-4p < 5p floor)
    
    def test_export_slot_skips_configuration(self, agile_tariff):
        """Test that export slots skip load-following configuration."""
        mock_controller = Mock()
        mock_controller.use_new_current_calculation = False
        state = create_test_state(50)

        # Mark slot 4 (02:00-02:30) as export slot
        agile_tariff._planned_export_slots = [4]

        agile_tariff.set_home_demand_levels(mock_controller, state, 120)  # 02:00

        # Should return early without configuring discharge parameters
        assert not mock_controller.setDischargeActivationPower.called

    def test_off_peak_skips_load_following_configuration(self, agile_tariff):
        """Test that off-peak hours (23:30-05:30) skip load-following configuration.
        
        This prevents the load-following configuration from overriding the 
        off-peak charging behavior (which should charge at max current).
        
        Regression test for issue where charging dropped to 3A after midnight
        during off-peak hours.
        """
        mock_controller = Mock()
        mock_controller.use_new_current_calculation = False
        state = create_test_state(50)
        
        # Clear any planned export slots
        agile_tariff._planned_export_slots = []
        
        # Test at 00:00 (midnight, during off-peak)
        agile_tariff.set_home_demand_levels(mock_controller, state, 0)  # 00:00
        
        # Should return early without configuring discharge/charge parameters
        assert not mock_controller.setDischargeActivationPower.called
        assert not mock_controller.setChargeActivationPower.called
        assert not mock_controller.setChargeCurrentRange.called
        
        # Test at 03:00 (during off-peak)
        mock_controller.reset_mock()
        agile_tariff.set_home_demand_levels(mock_controller, state, 180)  # 03:00 = 3*60
        
        # Should return early
        assert not mock_controller.setDischargeActivationPower.called
        assert not mock_controller.setChargeActivationPower.called
        assert not mock_controller.setChargeCurrentRange.called
        
        # Test at 23:45 (during off-peak, before midnight)
        mock_controller.reset_mock()
        agile_tariff.set_home_demand_levels(mock_controller, state, 1425)  # 23:45 = 23*60+45
        
        # Should return early
        assert not mock_controller.setDischargeActivationPower.called
        assert not mock_controller.setChargeActivationPower.called
        assert not mock_controller.setChargeCurrentRange.called
        
        # Test at 06:00 (outside off-peak, should configure load-following)
        mock_controller.reset_mock()
        agile_tariff.set_home_demand_levels(mock_controller, state, 360)  # 06:00 = 6*60
        
        # Should configure load-following parameters (not in export slot, not off-peak)
        # Either discharge or charge parameters should be set
        assert (mock_controller.setDischargeActivationPower.called or 
                mock_controller.setChargeActivationPower.called), \
               "Should configure load-following outside off-peak hours"


class TestConstants:
    """Test that constants are correctly defined."""

    def test_storage_thresholds(self, agile_tariff):
        """Test storage decision thresholds."""
        assert agile_tariff.STORAGE_FLOOR_THRESHOLD_P == config.IMPORT_LOW
        # Reference round trip: minimum harvest current -> export current.
        solar_round_trip = agile_tariff.EFFICIENCY_MODEL.round_trip_efficiency(
            agile_tariff.SOLAR_CHARGE_REFERENCE_CURRENT,
            agile_tariff.EXPORT_REFERENCE_CURRENT,
        )
        assert agile_tariff.BATTERY_ROUND_TRIP_EFFICIENCY_BIDIRECTIONAL == pytest.approx(
            solar_round_trip
        )
        # The self-use value discharge is at ~3 A, not the export current, and
        # the avoided import price is reduced by the minimum profit margin.
        self_use_round_trip = agile_tariff.EFFICIENCY_MODEL.round_trip_efficiency(
            agile_tariff.SOLAR_CHARGE_REFERENCE_CURRENT,
            agile_tariff.SELF_USE_DISCHARGE_REFERENCE_CURRENT,
        )
        assert agile_tariff.SELF_USE_DISCHARGE_REFERENCE_CURRENT == pytest.approx(3)
        assert agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH == pytest.approx(0.3)
        assert agile_tariff.SELF_USE_VALUE_THRESHOLD_P == pytest.approx(
            (config.IMPORT_HIGH - agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH)
            * self_use_round_trip
        )
        assert agile_tariff.SELF_USE_VALUE_THRESHOLD_P == pytest.approx(12.64, abs=0.05)

    def test_self_use_value_rises_with_harvest_current(self, agile_tariff):
        """A strong surplus harvest is worth more than a 3 A trickle."""
        assert agile_tariff.self_use_value_threshold_p(3) == pytest.approx(
            12.64, abs=0.05
        )
        assert agile_tariff.self_use_value_threshold_p(6) == pytest.approx(
            16.96, abs=0.1
        )
        assert agile_tariff.self_use_value_threshold_p(6) > (
            agile_tariff.self_use_value_threshold_p(3)
        )

    def test_export_min_rate_includes_margin(self, agile_tariff):
        """Cheap grid -> export must cover the round trip plus the margin."""
        assert agile_tariff.export_min_rate_p() == pytest.approx(12.3, abs=0.05)

        agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH = 0.0
        assert agile_tariff.export_min_rate_p() == pytest.approx(12.0, abs=0.05)

    def test_margin_suppresses_a_marginal_cycle(self, agile_tariff):
        """A 35p future justifies 18.5p at 3 A only without a margin."""
        kicker = dict(
            current_slot=33,  # best remaining future is 35p at 18:00
            current_export_rate_p=18.5,
            soc_percent=80,  # above the Tier 2 dynamic threshold
            harvest_current_a=3,
        )

        agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH = 0.0
        assert agile_tariff._should_use_bidirectional_mode(**kicker) is True

        agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH = 2.0
        assert agile_tariff._should_use_bidirectional_mode(**kicker) is False

    def test_round_trips_are_current_dependent(self, agile_tariff):
        """A blanket 50% is wrong at both ends of the current range."""
        model = agile_tariff.EFFICIENCY_MODEL

        assert model.round_trip_efficiency(3, 16) == pytest.approx(0.547, abs=0.002)
        assert model.round_trip_efficiency(16, 16) == pytest.approx(0.833, abs=0.002)
        assert model.round_trip_efficiency(3, 3) == pytest.approx(0.426, abs=0.002)
        assert agile_tariff.BATTERY_ROUND_TRIP_EFFICIENCY == pytest.approx(0.833, abs=0.002)

    def test_export_power_and_soc_drop_follow_configured_current(self, agile_tariff):
        """A 32 A default plans the extrapolated power, not the derated limit."""
        model = agile_tariff.EFFICIENCY_MODEL

        # The committed config defaults to 32 A, so export is planned at the
        # extrapolated 32 A AC power (~7.07 kW), capped by MAX_EXPORT_POWER_KW.
        assert agile_tariff.EXPORT_REFERENCE_CURRENT == 32
        assert agile_tariff.EXPORT_POWER_KW == pytest.approx(7.068, abs=0.002)
        assert agile_tariff.STORED_TO_AC_EFFICIENCY == pytest.approx(0.943, abs=0.002)
        # 7.068 AC / 0.943 / 48.292 kWh × 0.5 h × 100 = ~7.76 %/slot
        expected_drop = (
            agile_tariff.EXPORT_POWER_KW
            / agile_tariff.STORED_TO_AC_EFFICIENCY
            * 0.5
            / agile_tariff.SOC_CAPACITY_KWH
            * 100
        )
        assert expected_drop == pytest.approx(7.76, abs=0.1)
        # And the model itself still honours the measured 16 A point.
        assert model.discharge_ac_power_kw(16) == pytest.approx(3.534, abs=0.002)

    def test_derated_16a_site_plans_measured_limit(self):
        """A physically derated unit should plan at its configured 16 A."""
        with patch.object(Config, "WALLBOX_MAX_DISCHARGE_CURRENT", 16):
            tariff = _build_tariff()

        assert tariff.EXPORT_REFERENCE_CURRENT == 16
        assert tariff.EXPORT_POWER_KW == pytest.approx(3.534, abs=0.002)
        expected_drop = (
            tariff.EXPORT_POWER_KW
            / tariff.STORED_TO_AC_EFFICIENCY
            * 0.5
            / tariff.SOC_CAPACITY_KWH
            * 100
        )
        assert expected_drop == pytest.approx(3.88, abs=0.1)

    def test_bulk_discharge_current_uses_measured_soc_rate(self, agile_tariff):
        """The old 0.46 %/h/A fudge is replaced by the measured curve."""
        # 67% -> 60% over 3 hours is 2.33 %/h, between the 3 A and 4 A points.
        current = agile_tariff.calculate_target_discharge_current(67, 960)
        assert current == pytest.approx(3.57, abs=0.1)

        # 90% -> 60% over 3 hours needs 10 %/h, above the 16 A measured rate
        # (~7.8 %/h), so it scales into the extrapolated range but stays within
        # the configured 32 A limit.
        current = agile_tariff.calculate_target_discharge_current(90, 960)
        assert current == pytest.approx(20.62, abs=0.1)
        assert current <= agile_tariff.MAX_DISCHARGE_CURRENT

        # A tiny difference below the 3 A minimum is not worth discharging.
        assert agile_tariff.calculate_target_discharge_current(60.2, 960) == 0


class TestEnergyShortfall:
    """Test the shortfall projection and conservative discharge mode."""

    @pytest.fixture(autouse=True)
    def _sixty_percent_target(self, monkeypatch):
        """Pin the target these cases describe.

        The shipped default is covered in test_config_class; keeping it out of
        these examples preserves their 55% house-floor arithmetic.
        """
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)

    @staticmethod
    def _set_time(tariff, hour, minute=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)

    def test_shortfall_true_when_projection_below_house_floor(self, agile_tariff):
        """At 12:00, 23 slots remain, so 23% is lost at 1%/slot."""
        self._set_time(agile_tariff, 12, 0)
        # 77% - 23% = 54%, below the 55% house floor (60% target - 5%).
        assert agile_tariff._update_energy_shortfall(77) is True
        assert agile_tariff._energy_shortfall is True
        assert agile_tariff._discharge_policy == "idle"
        assert agile_tariff._house_discharge_inhibited is True

    def test_no_shortfall_when_projection_meets_the_target(self, agile_tariff):
        """At 22:00 only 3 slots remain, so 3% is lost."""
        self._set_time(agile_tariff, 22, 0)
        # 70% - 3% = 67%, above the 60% bulk target.
        assert agile_tariff._update_energy_shortfall(70) is False
        assert agile_tariff._energy_shortfall is False
        assert agile_tariff._discharge_policy == "aggressive"

    def test_projection_at_buffer_floor_is_buffer_zone(self, agile_tariff):
        """Exactly on the buffer floor still allows house coverage."""
        self._set_time(agile_tariff, 12, 0)
        # 78% - 23% = 55%, exactly the buffer floor.
        assert agile_tariff._update_energy_shortfall(78) is True
        assert agile_tariff._energy_shortfall is True
        assert agile_tariff._discharge_policy == "buffer"
        assert agile_tariff._house_discharge_inhibited is False

    def test_between_buffer_and_bulk_is_buffer_zone(self, agile_tariff):
        """A projection between the floors allows either discharge bias."""
        self._set_time(agile_tariff, 12, 0)
        # 80% - 23% = 57%: below the 60% bulk floor but above the 55% buffer.
        assert agile_tariff._update_energy_shortfall(80) is True
        assert agile_tariff._energy_shortfall is True
        assert agile_tariff._discharge_policy == "buffer"

    def test_buffer_floor_can_be_configured(self, agile_tariff, monkeypatch):
        """The buffer is an explicit percentage, not a margin."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 50)
        # 59% - 3% = 56%, below the 60% bulk floor but above the 50% buffer.
        self._set_time(agile_tariff, 22, 0)
        assert agile_tariff._buffer_floor_soc() == 50
        assert agile_tariff._update_energy_shortfall(59) is True
        assert agile_tariff._discharge_policy == "buffer"

        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 60)
        assert agile_tariff._buffer_floor_soc() == 60
        assert agile_tariff._update_energy_shortfall(59) is True
        assert agile_tariff._discharge_policy == "idle"

    def test_buffer_floor_is_explicit(self, agile_tariff, monkeypatch):
        """A low buffer is honoured as configured."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 25)
        assert agile_tariff._buffer_floor_soc() == 25

    def test_buffer_can_sit_below_bulk(self, agile_tariff, monkeypatch):
        """The buffer is the lower discretionary floor."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 50)
        assert agile_tariff._buffer_floor_soc() == 50
        assert agile_tariff._bulk_floor_soc() == 60

    def test_unknown_soc_clears_shortfall(self, agile_tariff):
        """An unknown SoC should not leave a stale shortfall flag."""
        agile_tariff._energy_shortfall = True
        assert agile_tariff._update_energy_shortfall(-1) is False
        assert agile_tariff._energy_shortfall is False

    def test_plan_recalculation_updates_shortfall(self, agile_tariff):
        """The flag is refreshed whenever the export plan is calculated."""
        self._set_time(agile_tariff, 12, 0)
        agile_tariff.calculate_export_plan(77)
        assert agile_tariff._energy_shortfall is True

    def test_export_planning_still_uses_the_bulk_floor(
        self, agile_tariff, monkeypatch
    ):
        """Changing the buffer must not add or remove export slots."""
        self._set_time(agile_tariff, 12, 0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        target_plan = agile_tariff.calculate_export_plan(100)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 25)
        flexible_plan = agile_tariff.calculate_export_plan(100)

        assert target_plan
        assert flexible_plan == target_plan

    def test_get_control_state_bidirectional_in_shortfall(self, agile_tariff):
        """Shortfall should force bidirectional mode, even if export is otherwise better."""
        self._set_time(agile_tariff, 12, 0)
        # 80% - 23% = 57%, inside the 55-60% buffer zone, so the pack is in
        # conservative coverage rather than inhibited.
        state = create_test_state(80)

        control_state, _, _, reason = agile_tariff.get_control_state(state, 12 * 60)

        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert "Shortfall" in reason

    def test_get_control_state_inhibits_discharge_below_absolute_floor(
        self, agile_tariff, monkeypatch
    ):
        """A projection below the hard floor stops discharge entirely."""
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        self._set_time(agile_tariff, 12, 0)
        # The stage-1 planner treats ordinary slots as idle, so the running
        # minimum is the current SoC.  At 30% the pack is above the 25%
        # physical reserve but below the configured 40% hard floor.
        state = create_test_state(30)

        control_state, _, _, reason = agile_tariff.get_control_state(state, 12 * 60)

        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert "hard floor" in reason.lower()
        snapshot = agile_tariff._decision_snapshot
        assert snapshot.decision_tier == "absolute_floor"
        assert snapshot.discharge_min_a == 0
        assert snapshot.discharge_max_a == 0

    def test_get_control_state_stays_bidirectional_when_not_shortfall(self, agile_tariff):
        """Outside shortfall the self-use branch still allows solar charging."""
        self._set_time(agile_tariff, 22, 0)
        state = create_test_state(80)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 22 * 60)

        # At 22:00 with 11p current and 10p best future, 10p × solar round trip
        # (~0.547) < 11p, so storing for a later sale is not worth it.  The
        # pack still covers the house, and 11p is below the 12.6p self-use
        # value at 3 A, so surplus solar is worth keeping.
        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        snapshot = agile_tariff._decision_snapshot
        assert snapshot.mode.startswith("Charge from surplus ≥3 A")
        assert snapshot.charge_min_a == pytest.approx(3.0)

    def test_shortfall_configures_conservative_discharge(self, agile_tariff):
        """Shortfall must use 720W activation and -0.5A bias."""
        mock_controller = Mock()
        mock_controller.use_new_current_calculation = False
        state = create_test_state(50)

        agile_tariff._energy_shortfall = True
        agile_tariff.set_home_demand_levels(mock_controller, state, 12 * 60)

        mock_controller.setDischargeActivationPower.assert_called_with(720)
        mock_controller.setDischargeCurrentBias.assert_called_with(-0.5)
        mock_controller.setChargeActivationPower.assert_called_with(720)
        mock_controller.setChargeCurrentBias.assert_called_with(-0.5)

    def test_shortfall_sells_surplus_when_export_is_worth_more(
        self, agile_tariff
    ):
        """A high export price must close the conservative solar charge path."""
        TestDecisionSnapshot._set_time(agile_tariff, 12, 0)
        TestDecisionSnapshot._pin_plan(
            agile_tariff, 24, 30, shortfall=True
        )
        TestStageOneExportBudget._set_rates(
            agile_tariff, {24: 19.9}, default=5.0
        )
        controller = Mock()
        controller.use_new_current_calculation = False
        state = create_test_state(30)

        agile_tariff.get_control_state(state, 12 * 60)
        snapshot = agile_tariff._decision_snapshot

        assert snapshot.mode.startswith(
            "Do not charge — no solar current beats the export price"
        )
        assert snapshot.charge_min_a == pytest.approx(0.0)
        agile_tariff.set_home_demand_levels(controller, state, 12 * 60)
        controller.setChargeCurrentRange.assert_called_with(0.0, 0.0)
        controller.setChargeActivationPower.assert_called_with(0.0)

    def test_no_shortfall_configures_aggressive_discharge(self, agile_tariff):
        """Outside shortfall the aggressive bias is used, at the break-even."""
        mock_controller = Mock()
        mock_controller.use_new_current_calculation = False
        state = create_test_state(80)

        # Slot 24 (12:00) exports at 9p and no better uncommitted slot is
        # ahead, so the ledger cost sets the hurdle.  The activation must be
        # the break-even load, not the old blanket 1 W.
        TestStageOneExportBudget._set_rates(
            agile_tariff, {24: 9.0}, default=0.0
        )
        expected = agile_tariff.discharge_activation_threshold_w(9.0)

        agile_tariff._energy_shortfall = False
        agile_tariff.set_home_demand_levels(mock_controller, state, 12 * 60)

        assert 0 < expected < 720
        mock_controller.setDischargeActivationPower.assert_called_with(expected)
        mock_controller.setDischargeCurrentBias.assert_called_with(0.5)


class TestSessionAwareSocProjection:
    """Session slots replace the load-follow baseline in the 23:30 projection."""

    @pytest.fixture(autouse=True)
    def _sixty_percent_target(self, monkeypatch):
        """Pin the 60% target used by these projection examples."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)

    @staticmethod
    def _set_time(tariff, hour, minute=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        return fixed

    @staticmethod
    def _store(tariff, tmp_path):
        store = SessionStore(tmp_path / "sessions.json")
        tariff.session_store = store
        return store

    def test_projection_without_sessions_is_the_load_follow_baseline(
        self, agile_tariff, tmp_path
    ):
        self._store(agile_tariff, tmp_path)
        self._set_time(agile_tariff, 12, 0)

        assert agile_tariff._project_soc_at_2330(77, 24) == pytest.approx(
            77 - 23 * agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
        )

    def test_free_import_slots_raise_the_projection(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(
                FREE_IMPORT,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )
        agile_tariff.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = 5.0

        # Two free slots replace the 1% loss with a 5% gain each.
        expected = 77 - 23 * 1.0 + 2 * (5.0 + 1.0)

        assert agile_tariff._project_soc_at_2330(77, 24) == pytest.approx(
            expected
        )
        # Without the session 77% projects to 54%, below the 55% house floor.
        assert agile_tariff._update_energy_shortfall(77) is False
        assert agile_tariff._projected_soc_at_2330 == pytest.approx(expected)

    def test_grid_support_slots_use_the_export_loss(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(
                GRID_SUPPORT,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 5.0

        # Two grid-support slots lose 5% each instead of the 1% baseline.
        expected = 77 - 23 * 1.0 - 2 * (5.0 - 1.0)

        assert agile_tariff._project_soc_at_2330(77, 24) == pytest.approx(
            expected
        )
        assert agile_tariff._update_energy_shortfall(77) is True

    def test_mixed_sessions_combine_charge_and_export(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(FREE_IMPORT, start, start + timedelta(hours=1))
        )
        store.add(
            EnergySession(
                GRID_SUPPORT,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )
        agile_tariff.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = 4.0
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 5.0

        expected = 77 - 23 * 1.0 + 2 * (4.0 + 1.0) - 2 * (5.0 - 1.0)

        assert agile_tariff._project_soc_at_2330(77, 24) == pytest.approx(
            expected
        )

    def test_free_import_gain_is_derived_when_unset(self, agile_tariff):
        agile_tariff.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = 0
        current = agile_tariff.GRID_CHARGE_REFERENCE_CURRENT
        stored_kw = (
            agile_tariff.EFFICIENCY_MODEL.charge_ac_power_kw(current)
            * agile_tariff.EFFICIENCY_MODEL.charge_efficiency(current)
        )
        expected = stored_kw * 0.5 / agile_tariff.SOC_CAPACITY_KWH * 100

        assert agile_tariff._full_charge_slot_soc_gain_percent() == pytest.approx(
            expected
        )
        assert expected > agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT

    def test_free_import_gain_stops_at_the_charge_cap(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(FREE_IMPORT, start, start + timedelta(hours=1))
        )
        agile_tariff.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = 5.0
        cap = agile_tariff.charge_cap_percent()

        # The first free slot reaches the cap; the second cannot add more.
        expected = cap - 21 * agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT

        assert agile_tariff._project_soc_at_2330(cap - 2, 24) == pytest.approx(
            expected
        )

    def test_export_plan_uses_the_session_aware_projection(
        self, agile_tariff, tmp_path, monkeypatch
    ):
        """A free session creates headroom that the planner can spend."""
        # This case needs the bulk floor at the old priority-export level so
        # the free session can create real headroom from a 25% start.
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 25)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 25)
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        agile_tariff.FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = 5.0

        # At the 25% absolute minimum there is no headroom for an export
        # before the later free-import window.  The running-minimum check must
        # not let the later charge pay for an earlier dip.
        assert agile_tariff.calculate_export_plan(25) == []

        store.add(
            EnergySession(
                FREE_IMPORT,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )

        # The two free slots lift the pack to 35%, so a later priority slot
        # fits while the pre-charge peaks are still rejected.
        plan = agile_tariff.calculate_export_plan(25)
        assert plan
        assert all(slot >= 38 for slot in plan)

    def test_grid_support_slots_are_not_planned_twice(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(
                GRID_SUPPORT,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 2.0

        plan = agile_tariff.calculate_export_plan(100)

        assert plan
        # 18:00–19:00 carries the best rates, but those two slots already
        # export for grid support and their drain is in the projection.
        assert 36 not in plan
        assert 37 not in plan

    def test_away_slots_are_left_out_of_the_projection(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(
                EV_AWAY,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )

        # 23 remaining slots minus the two away slots still lose 1% each.
        expected = 77 - 21 * agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT

        assert agile_tariff._project_soc_at_2330(77, 24) == pytest.approx(
            expected
        )
        # Without the away window the projection is 54%, below the 55% floor.
        # With the away window it is 56%: above the buffer floor but below
        # the 60% bulk floor, so it is in the buffer zone rather than short.
        assert agile_tariff._update_energy_shortfall(77) is True
        assert agile_tariff._discharge_policy == "buffer"
        assert agile_tariff._projected_soc_at_2330 == pytest.approx(expected)

    def test_away_estimate_reduces_the_projection(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        session = EnergySession(
            EV_AWAY,
            start.replace(hour=18, minute=0),
            start.replace(hour=19, minute=0),
            energy_kwh=24.0,
            margin_percent=0.0,
        )
        store.add(session)

        loss = session.soc_loss_percent(agile_tariff.SOC_CAPACITY_KWH)
        expected = (
            77
            - 21 * agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
            - loss
        )

        path = agile_tariff._soc_projection_path(77, 24)
        away = [entry for entry in path if entry[2] == "away"]
        assert len(away) == 2
        first_away = 77 - 12 * agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
        assert away[0][1] == pytest.approx(first_away - loss / 2)
        assert away[1][1] == pytest.approx(first_away - loss)
        assert agile_tariff._project_soc_at_2330(77, 24) == pytest.approx(
            expected
        )

    def test_away_slots_are_not_export_targets(self, agile_tariff, tmp_path):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(
                EV_AWAY,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 2.0

        plan = agile_tariff.calculate_export_plan(100)
        slot, rate = agile_tariff._get_best_unused_export_slot_rate(24)

        assert plan
        # 18:00–19:00 carries the best rates, but the EV is planned away.
        assert 36 not in plan
        assert 37 not in plan
        assert slot != 36
        assert slot == 35
        assert rate == pytest.approx(32.0)

    def test_away_slot_does_not_override_the_normal_heuristic(
        self, agile_tariff, tmp_path
    ):
        """Away is a planning hint; connected control still runs normally."""
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(EnergySession(EV_AWAY, start, start + timedelta(hours=1)))

        control_state, _, _, _ = agile_tariff.get_control_state(
            create_test_state(79), 12 * 60
        )

        snapshot = agile_tariff._decision_snapshot
        assert agile_tariff._session_at(start).kind == EV_AWAY
        assert snapshot.decision_tier not in ("free", "grid_support")
        # The import price is the normal band, not the free-session 0p.
        assert agile_tariff._current_import_rate_p(12 * 60) == pytest.approx(
            config.IMPORT_HIGH
        )
        assert control_state is not None


class TestDischargeActivation:
    """The discharge activation threshold is the economic break-even load.

    The Wallbox cannot discharge below 3 A (~720 W).  Starting for a small
    house load therefore exports the difference, so the activation must be
    high enough that the avoided import pays for the forced export.
    """

    @staticmethod
    def _ledger(tariff, dc_kwh, cost_gbp):
        tariff._bank_dc_kwh = dc_kwh
        tariff._bank_cost_gbp = cost_gbp

    def test_threshold_matches_the_break_even_formula(self, agile_tariff):
        # 1 GBP for 10 DC kWh = 10p per DC kWh.
        self._ledger(agile_tariff, dc_kwh=10.0, cost_gbp=1.0)
        delivered_p = 10.0 / agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
            agile_tariff.MIN_DISCHARGE_CURRENT
        )
        hurdle_p = delivered_p + agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH
        expected = round(
            720.0 * (hurdle_p - 5.0) / (30.0 - 5.0)
        )

        assert agile_tariff.discharge_activation_threshold_w(
            5.0, import_rate_p=30.0
        ) == pytest.approx(expected, abs=1)

    def test_any_import_starts_when_export_covers_the_hurdle(self, agile_tariff):
        """If the forced export alone clears the hurdle, do not wait."""
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.0)  # free energy

        assert agile_tariff.discharge_activation_threshold_w(
            1.0, import_rate_p=30.0
        ) == 0

    def test_never_starts_when_stored_energy_costs_more_than_import(
        self, agile_tariff
    ):
        # 50p per DC kWh, before discharge losses and margin.
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.50)

        threshold = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0
        )

        assert threshold == agile_tariff.NEVER_DISCHARGE_ACTIVATION_W
        assert agile_tariff._activation_note(threshold).startswith("will not run")

    def test_expensive_stored_energy_raises_the_threshold(self, agile_tariff):
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.10)
        cheap = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0
        )
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.20)
        dear = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0
        )

        assert dear > cheap

    def test_export_price_lowers_the_threshold(self, agile_tariff):
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.08)
        at_zero = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0
        )
        at_eight = agile_tariff.discharge_activation_threshold_w(
            8.0, import_rate_p=30.0
        )

        assert 0 < at_eight < at_zero < 720

    def test_zero_margin_gives_a_lower_shutdown_threshold(self, agile_tariff):
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.08)

        on = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0
        )
        off = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0, margin_p=0.0
        )

        assert 0 < off < on < 720

    def test_running_discharge_recomputes_without_the_margin(
        self, agile_tariff
    ):
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.0)
        slot = 24
        agile_tariff._aggressive_slot_gates = {
            slot: {"activation_w": 500.0}
        }

        assert agile_tariff._current_discharge_activation_w(
            slot, 12 * 60, aggressive=True, discharge_on=False
        ) == pytest.approx(500.0)
        assert agile_tariff._current_discharge_activation_w(
            slot, 12 * 60, aggressive=True, discharge_on=True
        ) == pytest.approx(0.0)

    def test_discharge_is_active_uses_current_or_power(self):
        state = create_test_state(50)
        state.current = -3
        assert IOctGoWithAgileOutgoingTariff._discharge_is_active(state)

        state.current = 0
        state.power_watts = -800.0
        assert IOctGoWithAgileOutgoingTariff._discharge_is_active(state)

        state.power_watts = 0.0
        assert not IOctGoWithAgileOutgoingTariff._discharge_is_active(state)

    def test_negative_export_price_raises_the_threshold(self, agile_tariff):
        """Paying to export means the forced excess hurts more, not less."""
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.08)
        at_zero = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0
        )
        at_minus_five = agile_tariff.discharge_activation_threshold_w(
            -5.0, import_rate_p=30.0
        )

        assert at_minus_five > at_zero

    def test_dp_discharge_stop_target_checks_bms_soc(self, agile_tariff):
        action = {
            "kind": "discharge",
            "stop_soc_percent": 40.0,
        }

        class State:
            battery_level = 40

        class Above:
            battery_level = 41

        assert agile_tariff._dp_discharge_stop_target(action) == 40.0
        assert agile_tariff._dp_discharge_target_reached(
            State(), action
        )
        assert not agile_tariff._dp_discharge_target_reached(
            Above(), action
        )

    def test_dp_follow_gate_prefers_the_action_threshold(self, agile_tariff):
        assert agile_tariff._dp_follow_gate(
            {
                "kind": "follow_house_conservative",
                "gate_w": 960.0,
            }
        ) == pytest.approx(960.0)

    def test_activation_scan_steps_up_to_4a_and_5a(self, agile_tariff):
        """Higher-current efficiency can make 4 A or 5 A pay when 3 A cannot.

        The old closed form priced the forced output at the 3 A efficiency and
        could miss the step where a whole-amp increase makes the load
        economic.  The scan evaluates the integer current at each load.
        """
        self._ledger(agile_tariff, dc_kwh=10.0, cost_gbp=2.20)
        at_22, _, current_22 = agile_tariff._aggressive_activation_scan(
            0.0,
            import_rate_p=30.0,
            alternative_rate_p=0.0,
            voltage=240.0,
        )
        assert current_22 >= 4
        assert at_22 >= 720

        self._ledger(agile_tariff, dc_kwh=10.0, cost_gbp=2.35)
        at_235, _, current_235 = agile_tariff._aggressive_activation_scan(
            0.0,
            import_rate_p=30.0,
            alternative_rate_p=0.0,
            voltage=240.0,
        )
        assert current_235 >= 5
        assert at_235 > at_22

    def test_planned_export_alternative_raises_the_gate(
        self, agile_tariff, monkeypatch
    ):
        """A worse planned slot is the marginal alternative for the energy."""
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        self._ledger(agile_tariff, dc_kwh=10.0, cost_gbp=1.0)  # 10p DC

        # No planned export ahead: the cheap ledger cost sets a modest gate.
        TestStageOneExportBudget._set_rates(
            agile_tariff, {24: 5.0}, default=0.0
        )
        without_better = agile_tariff._aggressive_slot_gate(
            24, planned_slots=set()
        )
        assert 0 < without_better["activation_w"] < 720

        # A planned 26p export ahead: spending the energy now forgoes that
        # sale, so the gate rises above 720 W.
        TestStageOneExportBudget._set_rates(
            agile_tariff, {24: 5.0, 36: 26.0}, default=0.0
        )
        with_better = agile_tariff._aggressive_slot_gate(
            24, planned_slots={36}
        )
        assert with_better["alternative_rate_p"] == pytest.approx(26.0)
        assert with_better["activation_w"] > without_better["activation_w"]
        assert with_better["activation_w"] > 720
        assert with_better["activation_current_a"] > (
            without_better["activation_current_a"]
        )

    def test_unaffordable_stored_energy_never_load_follows(self, agile_tariff):
        """H above import is a job for the export planner, not load-following."""
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.50)

        assert agile_tariff.discharge_activation_threshold_w(
            45.0, import_rate_p=30.0
        ) == agile_tariff.NEVER_DISCHARGE_ACTIVATION_W

    def test_hybrid_floor_gate_uses_the_floor_output_without_a_power_floor(
        self, agile_tariff
    ):
        self._ledger(agile_tariff, dc_kwh=10.0, cost_gbp=1.0)
        hurdle_p = (
            agile_tariff._delivered_cost_per_kwh_p(11.0)
            + agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH
        )
        expected = round(11.0 * 240.0 * (hurdle_p - 5.0) / (30.0 - 5.0))

        gate = agile_tariff.discharge_activation_threshold_w(
            5.0,
            import_rate_p=30.0,
            aggressive=False,
            floor_current_a=11.0,
        )

        assert gate == pytest.approx(expected, abs=1)
        assert gate < 11.0 * 240.0

    def test_aggressive_hybrid_scan_starts_at_the_floor_current(
        self, agile_tariff
    ):
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.0)
        threshold, _, current = agile_tariff._aggressive_activation_scan(
            5.0,
            import_rate_p=30.0,
            alternative_rate_p=0.0,
            voltage=240.0,
            floor_current_a=11.0,
        )

        assert threshold < agile_tariff.NEVER_DISCHARGE_ACTIVATION_W
        assert current >= 11.0

    def test_conservative_mode_never_starts_below_the_minimum(
        self, agile_tariff
    ):
        """Conservative mode refuses to force an export at the threshold."""
        self._ledger(agile_tariff, dc_kwh=10.0, cost_gbp=1.0)
        aggressive = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0, aggressive=True
        )
        conservative = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0, aggressive=False
        )

        assert aggressive < 720
        assert conservative == 720

    def test_voltage_scales_the_minimum_output(self, agile_tariff):
        self._ledger(agile_tariff, dc_kwh=1.0, cost_gbp=0.10)
        at_240 = agile_tariff.discharge_activation_threshold_w(
            5.0, import_rate_p=30.0, voltage=240.0
        )
        at_230 = agile_tariff.discharge_activation_threshold_w(
            5.0, import_rate_p=30.0, voltage=230.0
        )

        assert at_230 == pytest.approx(at_240 * 230.0 / 240.0, abs=1)

    def test_small_load_stays_off_and_affordable_load_starts(
        self, agile_tariff
    ):
        """End-to-end with the controller's own activation comparison."""
        self._ledger(agile_tariff, dc_kwh=0.0, cost_gbp=0.0)
        threshold = agile_tariff.discharge_activation_threshold_w(
            0.0, import_rate_p=30.0
        )
        assert 0 < threshold < 720

        def current_for(house_w):
            return EvseController._compute_wallbox_current(
                home_power=house_w,
                discharge_current_min=3,
                discharge_current_max=32,
                minimum_discharge_activation_power=threshold,
                discharge_current_bias=0.5,
                charge_current_min=3,
                charge_current_max=16,
                minimum_charge_activation_power=720,
                charge_current_bias=-0.5,
                grid_voltage=240,
            )

        # A 30 W base load must not force the 3 A minimum and export 690 W.
        assert current_for(30) == 0
        assert current_for(threshold - 1) == 0
        # Above the break-even the clamp to 3 A is economic.
        assert current_for(threshold + 1) == -3
        assert current_for(480) == -3


class TestEdgeCases:
    """Test edge cases and boundary conditions."""
    
    def test_no_agile_rates(self, agile_tariff):
        """No rates means every export price is 0p, so the normal tier logic stores."""
        agile_tariff.agile_rates = []

        # The rate lookup itself defaults to 0p; there is no special branch.
        assert agile_tariff._current_export_rate_p(20) == 0.0
        assert agile_tariff._get_best_unused_export_rate(20) == 0.0

        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=20,
            current_export_rate_p=agile_tariff._current_export_rate_p(20),
            soc_percent=50
        )

        assert result is True, "0p export price should store via Tier 1"

    def test_stale_rates_are_treated_as_zero_price(self, agile_tariff):
        """Yesterday's prices must not be used after a failed fetch."""
        yesterday = _fixed_test_now() - timedelta(days=1)
        for rate_data in agile_tariff.agile_rates:
            rate_data['start'] = rate_data['start'].replace(
                year=yesterday.year, month=yesterday.month, day=yesterday.day
            )
            rate_data['end'] = rate_data['end'].replace(
                year=yesterday.year, month=yesterday.month, day=yesterday.day
            )

        assert agile_tariff._today_rates() == []
        assert agile_tariff._current_export_rate_p(20) == 0.0
        assert agile_tariff._should_use_bidirectional_mode(
            current_slot=20,
            current_export_rate_p=0.0,
            soc_percent=50
        ) is True

    def test_no_rates_plans_no_exports(self, agile_tariff):
        """The export planner sees 0p everywhere, so no slot is profitable."""
        agile_tariff.agile_rates = []
        assert agile_tariff.calculate_export_plan(80) == []

    def test_no_rates_stores_instead_of_exporting(self, agile_tariff):
        """An API outage must not silently put the controller into export."""
        fixed = _fixed_test_now().replace(hour=22, minute=0, second=0, microsecond=0)
        agile_tariff.set_time_functions(datetime_func=lambda: fixed)
        agile_tariff.agile_rates = []
        state = create_test_state(80)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 22 * 60)

        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL

    def test_negative_export_prices_store_and_plan_nothing(self, agile_tariff):
        """Agile can go negative; paying to export must never be chosen."""
        for rate_data in agile_tariff.agile_rates:
            rate_data['rate'] = -5.0

        assert agile_tariff._should_use_bidirectional_mode(
            current_slot=20, current_export_rate_p=-5.0, soc_percent=50
        ) is True
        assert agile_tariff.calculate_export_plan(80) == []

    def test_dashboard_renders_with_flat_zero_rates(self, agile_tariff):
        """All-zero rates collapse the colour range; that must not divide by 0."""
        for rate_data in agile_tariff.agile_rates:
            rate_data['rate'] = 0.0

        html = agile_tariff.get_dashboard_html()

        assert "agile-rate-strip" in html
        assert "ioctgo-decision-line" in html
    
    def test_all_slots_already_exporting(self, agile_tariff):
        """Test when all future slots are already planned for export."""
        # Mark all slots 0-46 as export slots
        agile_tariff._planned_export_slots = list(range(47))

        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=20,
            current_export_rate_p=10.0,
            soc_percent=50
        )

        # At slot 20, remaining slots = 47 - 20 = 27
        # Dynamic threshold = 60% + (27 × 1.0%) = 87%
        # SoC 50% < 87%, and rate 10p < SELF_USE_VALUE_THRESHOLD_P (self-use threshold)
        # So Tier 2 applies - should store even if all slots are exporting
        # (the plan should be recalculated)
        assert result is True, "Should store via Tier 2 when SoC below dynamic threshold"
    
    def test_current_slot_is_best_rate(self, agile_tariff):
        """Test when current slot has the best rate of the day."""
        # At 18:00 with 35p rate (peak)
        result = agile_tariff._should_use_bidirectional_mode(
            current_slot=36,  # 18:00-18:30
            current_export_rate_p=35.0,
            soc_percent=80
        )
        
        # All future rates are lower, so export now
        assert result is False, "Should export when current rate is best"


class TestDecisionSnapshot:
    """The dashboard snapshot must explain the mode and the reason."""

    @staticmethod
    def _set_time(tariff, hour, minute=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        return fixed

    @staticmethod
    def _pin_plan(tariff, slot, soc, shortfall=False, house_floor=False):
        """Stop get_control_state() recalculating the plan for this test."""
        tariff._last_plan_slot = slot
        tariff._last_plan_soc = soc
        tariff._prev_battery_level = soc
        tariff._planned_export_slots = []
        tariff._plan_cache = []
        tariff._energy_shortfall = shortfall
        tariff._discharge_policy = (
            "idle"
            if house_floor
            else ("buffer" if shortfall else "aggressive")
        )
        tariff._house_discharge_inhibited = house_floor
        tariff._discharge_inhibited = False

    def test_off_peak_charges_to_the_effective_cap(self, agile_tariff):
        self._set_time(agile_tariff, 23, 45)
        state = create_test_state(50)

        control_state, min_current, max_current, _ = agile_tariff.get_control_state(
            state, 23 * 60 + 45
        )

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.CHARGE
        # The range must be explicit so a stale 3 A range from the SoC-unknown
        # branch cannot survive a repeated CHARGE decision.
        assert min_current == agile_tariff.MAX_CHARGE_CURRENT
        assert max_current == agile_tariff.MAX_CHARGE_CURRENT
        assert snapshot.mode.startswith("Max charge")
        assert "charging to the" in snapshot.reason
        assert snapshot.efficiency_label == "charge"
        assert snapshot.min_gain_p == pytest.approx(
            agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH
        )

        # The displayed gain is the policy spread, not the larger
        # efficiency-adjusted break-even spread on the input price.
        assert agile_tariff.minimum_round_trip_saving_grid_p() > snapshot.min_gain_p
        html = agile_tariff.get_dashboard_html()
        assert "min gain 0.3p/kWh" in html
        assert "min gain 2.3p/kWh" not in html

    def test_off_peak_idles_at_the_cap(self, agile_tariff):
        self._set_time(agile_tariff, 23, 45)
        state = create_test_state(95)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 23 * 60 + 45)

        assert control_state == ControlState.DORMANT
        assert "cap" in agile_tariff._decision_snapshot.mode

    def test_unknown_soc_mode(self, agile_tariff):
        self._set_time(agile_tariff, 12, 0)
        state = create_test_state(-1)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 12 * 60)

        assert control_state == ControlState.CHARGE
        assert agile_tariff._decision_snapshot.mode == "Charge at 3 A (SoC unknown)"

    def test_depleted_battery_mode(self, agile_tariff):
        self._set_time(agile_tariff, 12, 0)
        state = create_test_state(20)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 12 * 60)

        assert control_state == ControlState.DORMANT
        assert agile_tariff._decision_snapshot.mode == "Idle — battery protection"

    def test_export_slot_mode_is_export_priority(self, agile_tariff):
        self._set_time(agile_tariff, 18, 0)
        self._pin_plan(agile_tariff, 36, 80)
        agile_tariff._planned_export_slots = [36]
        agile_tariff._plan_cache = [36]
        state = create_test_state(80)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 18 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.DISCHARGE
        assert snapshot.mode.startswith("Max discharge")
        assert "export priority" in snapshot.mode
        assert snapshot.decision_tier == "export_priority"
        assert "clears the" in snapshot.reason
        assert "18:00–18:30" in snapshot.reason
        assert snapshot.efficiency_label == "discharge"

    def test_export_slot_below_break_even_is_not_priority(self, agile_tariff):
        self._set_time(agile_tariff, 19, 30)
        self._pin_plan(agile_tariff, 39, 80)
        agile_tariff._planned_export_slots = [39]
        agile_tariff._plan_cache = [39]
        state = create_test_state(80)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 19 * 60 + 30)

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.DISCHARGE
        assert "aggressive" in snapshot.mode
        assert snapshot.decision_tier == "planned_export"

    def test_shortfall_mode_is_conservative(self, agile_tariff):
        self._set_time(agile_tariff, 12, 0)
        self._pin_plan(agile_tariff, 24, 30, shortfall=True)
        state = create_test_state(30)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 12 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert "conservative discharge" in snapshot.mode
        assert "conserving" in snapshot.reason
        assert snapshot.discharge_aggressive is False
        assert snapshot.discharge_activation_w == 720

    def test_dashboard_shows_the_discharge_activation(self, agile_tariff):
        self._set_time(agile_tariff, 12, 0)
        self._pin_plan(agile_tariff, 24, 30, shortfall=True)
        state = create_test_state(30)

        agile_tariff.get_control_state(state, 12 * 60)
        html = agile_tariff.get_dashboard_html()

        assert "discharge ≥720 W" in html

    def test_buffer_floor_reason_names_the_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        self._set_time(agile_tariff, 12, 0)
        self._pin_plan(
            agile_tariff, 24, 30, shortfall=True, house_floor=True
        )
        agile_tariff._projected_soc_at_2330 = 54
        state = create_test_state(30)

        agile_tariff.get_control_state(state, 12 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert "55% buffer floor" in snapshot.reason
        assert "no house discharge" in snapshot.reason
        assert "Buffer floor 55%" in snapshot.detail
        assert "bulk floor 60%" in snapshot.detail
        assert snapshot.decision_tier == "house_floor"

    def test_buffer_floor_reason_floors_the_projection(
        self, agile_tariff, monkeypatch
    ):
        """54.6% must read as 54% against a 55% floor, not 55% vs 55%."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        self._set_time(agile_tariff, 12, 0)
        self._pin_plan(
            agile_tariff, 24, 30, shortfall=True, house_floor=True
        )
        agile_tariff._projected_soc_at_2330 = 54.6
        state = create_test_state(30)

        agile_tariff.get_control_state(state, 12 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert "54% < 55% buffer floor" in snapshot.reason
        assert "no house discharge" in snapshot.reason
        assert "55% < 55%" not in snapshot.reason
        assert "projected 23:30 SoC 54%" in snapshot.detail

    def test_bidirectional_mode_is_aggressive(self, agile_tariff):
        self._set_time(agile_tariff, 10, 0)
        self._pin_plan(agile_tariff, 20, 80)
        state = create_test_state(80)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 10 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert "aggressive discharge" in snapshot.mode
        assert snapshot.discharge_aggressive is True
        assert snapshot.efficiency_label in ("round trip", "solar → house")

    def test_self_use_mode_charges_above_the_efficiency_floor(self, agile_tariff):
        self._set_time(agile_tariff, 22, 0)
        self._pin_plan(agile_tariff, 44, 80)
        state = create_test_state(80)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 22 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert snapshot.mode.startswith("Charge from surplus ≥3 A")
        assert "aggressive discharge ≥3 A" in snapshot.mode
        assert snapshot.charge_min_a == pytest.approx(3.0)
        assert snapshot.discharge_min_a == pytest.approx(3.0)

    def test_charge_floor_follows_the_efficiency_curve(self, agile_tariff):
        """The floor is the first measured current that beats export now.

        Efficiency rises with current, so the hurdle is monotonic.  These
        values come from the measured Leaf/Quasar table at the configured
        30p peak import price, not from a fixed constant.
        """
        assert agile_tariff._minimum_harvest_charge_current_a(11.0) == pytest.approx(3.0)
        assert agile_tariff._minimum_harvest_charge_current_a(13.0) == pytest.approx(4.0)
        assert agile_tariff._minimum_harvest_charge_current_a(18.0) == pytest.approx(8.0)
        assert agile_tariff._minimum_harvest_charge_current_a(19.0) == pytest.approx(12.0)
        # The best measured point is worth ~19.25p, so a 19.9p export wins.
        assert agile_tariff._minimum_harvest_charge_current_a(19.9) is None

    def test_self_use_charge_range_is_computed_for_the_case(self, agile_tariff):
        """A 13p export sets a 4 A floor; it is not the old 3 A default."""
        TestPlannedExportSlotExplanation._set_two_peak_rates(
            agile_tariff, now_slot=24, now_rate=13.0,
            later_slot=32, later_rate=5.0, default=5.0,
        )
        self._pin_plan(agile_tariff, 24, 88)
        controller = Mock()
        controller.use_new_current_calculation = False
        state = create_test_state(88)

        agile_tariff.get_control_state(state, 12 * 60)
        agile_tariff.set_home_demand_levels(controller, state, 12 * 60)

        controller.setChargeCurrentRange.assert_called_with(
            4.0, agile_tariff.MAX_CHARGE_CURRENT
        )
        controller.setChargeActivationPower.assert_called_with(4.0 * 240)
        assert agile_tariff._decision_snapshot.charge_min_a == pytest.approx(4.0)

    def test_no_suitable_current_closes_the_charge_range(self, agile_tariff):
        """No stale charge range: when export wins, the range is set to zero."""
        TestPlannedExportSlotExplanation._set_two_peak_rates(
            agile_tariff, now_slot=24, now_rate=19.9,
            later_slot=32, later_rate=5.0, default=5.0,
        )
        self._pin_plan(agile_tariff, 24, 88)
        controller = Mock()
        controller.use_new_current_calculation = False
        state = create_test_state(88)

        agile_tariff.get_control_state(state, 12 * 60)
        agile_tariff.set_home_demand_levels(controller, state, 12 * 60)

        controller.setChargeCurrentRange.assert_called_with(0.0, 0.0)
        controller.setChargeActivationPower.assert_called_with(0.0)
        snapshot = agile_tariff._decision_snapshot
        assert snapshot.charge_min_a == pytest.approx(0.0)
        assert snapshot.charge_max_a == pytest.approx(0.0)

    def test_no_store_detail_names_the_committed_slot(self, agile_tariff):
        """The hover text explains why a strong surplus was not stored."""
        self._set_time(agile_tariff, 12, 0)
        self._pin_plan(agile_tariff, 24, 88)
        agile_tariff._planned_export_slots = [32]
        agile_tariff._plan_cache = [32]
        TestPlannedExportSlotExplanation._set_two_peak_rates(agile_tariff)
        controller = Mock()
        controller.chargeCurrentBias = -0.5
        controller.current_grid_power = Power(
            ch1Watts=-1440, ch2Watts=0, voltage=240
        )
        agile_tariff.evseController = controller
        state = create_test_state(88)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 12 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert snapshot.mode.startswith("Do not charge — no solar current beats the export price")
        assert snapshot.charge_min_a == pytest.approx(0.0)
        assert snapshot.charge_max_a == pytest.approx(0.0)
        assert "30.5p" in snapshot.reason
        assert "committed" in snapshot.reason
        assert "harvest estimate 6 A" in snapshot.detail
        assert "30.5p 16:00–16:30 slot is already committed" in snapshot.detail
        assert "best unused slot 21.4p" in snapshot.detail

    def test_floor_gates_charge_activation_instead_of_importing(
        self, agile_tariff, monkeypatch
    ):
        """The 09:30 case: 19.8p now, 30.4p later, 32.26p peak import.

        Charging can pay off either by keeping the solar for the house or by
        storing it for the 30.4p slot.  The self-use floor alone is 9 A, but
        the store break-even is 5 A, so 5 A is the effective onset.  A 3 A
        surplus must not activate a 5 A charge and import the difference at
        the peak price.
        """
        monkeypatch.setattr(config, "IMPORT_HIGH", 32.26)
        TestPlannedExportSlotExplanation._set_two_peak_rates(
            agile_tariff, now_slot=19, now_rate=19.8,
            later_slot=36, later_rate=30.4, default=5.0,
        )
        self._pin_plan(agile_tariff, 19, 79)
        controller = Mock()
        controller.use_new_current_calculation = False
        controller.chargeCurrentBias = -0.5
        controller.current_grid_power = Power(
            ch1Watts=85, ch2Watts=0, voltage=243
        )
        agile_tariff.evseController = controller
        state = create_test_state(79)

        agile_tariff.get_control_state(state, 9 * 60 + 30)

        snapshot = agile_tariff._decision_snapshot
        # The floor is armed at 5 A, but the live 3 A surplus cannot reach it,
        # so the dashboard must not imply the car is charging now.
        assert snapshot.mode.startswith(
            "Do not charge yet — will charge from ≥5 A surplus"
        )
        assert snapshot.charge_min_a == pytest.approx(5.0)
        assert snapshot.charge_activation_w == pytest.approx(5 * 243)
        assert "Below 5 A the surplus is worth more exported" in snapshot.detail
        # The components are still reported/derivable independently.
        assert agile_tariff._minimum_harvest_charge_current_a(19.8) == pytest.approx(9.0)
        assert agile_tariff._minimum_store_harvest_current_a(30.4, 19.8) == pytest.approx(5.0)

        def charge_at(home_power):
            return EvseController._compute_wallbox_current(
                home_power=home_power,
                discharge_current_min=3,
                discharge_current_max=16,
                minimum_discharge_activation_power=0,
                discharge_current_bias=0.5,
                charge_current_min=5,
                charge_current_max=16,
                minimum_charge_activation_power=snapshot.charge_activation_w,
                charge_current_bias=-0.5,
                grid_voltage=243,
            )

        # A 3 A surplus is below the floor, so charging stays off.
        assert charge_at(-750) == 0
        # A surplus at the floor charges at it without importing.
        assert charge_at(-1250) == pytest.approx(5.0)

    def test_armed_floor_says_not_yet_when_the_surplus_is_below_it(
        self, agile_tariff, monkeypatch
    ):
        """The 22:29 case: 19.2p now, 19.8p later, 3 A surplus, 52% SoC.

        Keeping an 8 A surplus for the house is worth 19.5p after the round
        trip, beating the 19.2p export, so the floor stays armed at 8 A.  But
        the live surplus is only 3 A, so the dashboard must say "not yet"
        rather than implying the car is charging now.
        """
        monkeypatch.setattr(config, "IMPORT_HIGH", 32.26)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        TestPlannedExportSlotExplanation._set_two_peak_rates(
            agile_tariff, now_slot=44, now_rate=19.2,
            later_slot=45, later_rate=19.8, default=5.0,
        )
        self._set_time(agile_tariff, 22, 29)
        self._pin_plan(agile_tariff, 44, 52)
        controller = Mock()
        controller.chargeCurrentBias = -0.5
        controller.current_grid_power = Power(
            ch1Watts=370, ch2Watts=0, voltage=243
        )
        agile_tariff.evseController = controller
        state = create_test_state(52)

        agile_tariff.get_control_state(state, 22 * 60 + 29)

        snapshot = agile_tariff._decision_snapshot
        assert snapshot.mode.startswith(
            "Do not charge yet — will charge from ≥8 A surplus"
        )
        assert snapshot.charge_min_a == pytest.approx(8.0)
        assert snapshot.charge_activation_w == pytest.approx(8 * 243)
        # The tooltip explains both sides of the 8 A threshold in plain words.
        assert "Below 8 A the surplus is worth more exported" in snapshot.detail
        assert "19.5p" in snapshot.detail
        assert "19.2p" in snapshot.detail
        # No internal tier names in anything the user can see.
        for text in (snapshot.mode, snapshot.reason, snapshot.detail):
            assert "Tier" not in text
            assert "tier" not in text

    def test_aggressive_reason_includes_the_break_even(self, agile_tariff):
        self._set_time(agile_tariff, 22, 0)
        self._pin_plan(agile_tariff, 44, 80)
        agile_tariff._current_discharge_activation_w = Mock(return_value=250)
        state = create_test_state(80)

        agile_tariff.get_control_state(state, 22 * 60)

        reason = agile_tariff._decision_snapshot.reason
        assert "starts at ≥250 W house import" in reason
        assert "forced output would export more than it saves" in reason

    def test_aggressive_reason_explains_a_zero_break_even(self, agile_tariff):
        self._set_time(agile_tariff, 10, 0)
        self._pin_plan(agile_tariff, 20, 80)
        agile_tariff._current_discharge_activation_w = Mock(return_value=0)
        state = create_test_state(80)

        agile_tariff.get_control_state(state, 10 * 60)

        reason = agile_tariff._decision_snapshot.reason
        assert "Any import starts discharge" in reason
        assert "export alone clears the stored cost" in reason

    def test_aggressive_reason_explains_a_disabled_discharge(self, agile_tariff):
        self._set_time(agile_tariff, 22, 0)
        self._pin_plan(agile_tariff, 44, 80)
        agile_tariff._current_discharge_activation_w = Mock(
            return_value=agile_tariff.NEVER_DISCHARGE_ACTIVATION_W
        )
        state = create_test_state(80)

        agile_tariff.get_control_state(state, 22 * 60)

        reason = agile_tariff._decision_snapshot.reason
        assert "Discharge is disabled" in reason
        assert "worth more in its best alternative use" in reason

    def test_soc_at_cap_stops_solar_charging(self, agile_tariff):
        """At the cap the mode says so, and no charge range is offered."""
        self._set_time(agile_tariff, 10, 0)
        self._pin_plan(agile_tariff, 20, 95)
        state = create_test_state(95)

        control_state, _, _, _ = agile_tariff.get_control_state(state, 10 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert "SoC at" in snapshot.mode
        assert "cap" in snapshot.mode
        assert snapshot.charge_min_a == 0
        assert snapshot.charge_max_a == 0


class TestStableDashboardMode:
    """The dashboard line shows the armed policy, not the live crossing."""

    @staticmethod
    def _snapshot(**overrides):
        values = dict(
            updated_at=_fixed_test_now(),
            mode="Do not charge yet — will charge from ≥3 A surplus",
            reason="holding for export",
            soc_percent=60,
            charge_min_a=3.0,
            charge_activation_w=720.0,
            discharge_activation_w=1076.0,
            discharge_aggressive=True,
            voltage_v=240.0,
            charge_cap_percent=97.0,
        )
        values.update(overrides)
        return DecisionSnapshot(**values)

    def test_stable_mode_does_not_show_the_live_waiting_state(self):
        tariff = _build_tariff()

        assert tariff._stable_mode(self._snapshot()) == (
            "Bidir solar from +3A · house aggr from 1076W (~4.5A)"
        )

    def test_stable_mode_reserve_for_export(self):
        tariff = _build_tariff()
        snapshot = self._snapshot(
            mode="Do not charge — no solar current beats the export price",
            shortfall=True,
            charge_min_a=0.0,
            discharge_activation_w=tariff.NEVER_DISCHARGE_ACTIVATION_W,
        )

        assert tariff._stable_mode(snapshot) == (
            "Reserve for export · no solar charge"
        )

    def test_stable_mode_store_solar(self):
        tariff = _build_tariff()
        snapshot = self._snapshot(
            mode="Store the solar for later",
            store_decision=True,
            charge_min_a=5.0,
            discharge_activation_w=None,
        )

        assert tariff._stable_mode(snapshot) == "Store solar from +5A"

    def test_dashboard_mode_line_uses_the_stable_mode(self):
        tariff = _build_tariff()
        tariff._decision_snapshot = self._snapshot()

        html = tariff.get_dashboard_html()

        assert "Bidir solar from +3A" in html
        assert "Do not charge yet" not in html


class TestDecisionExplanation:
    """The /decision data must teach the calculation, not ask for trust."""

    @staticmethod
    def _flat(explanation):
        parts = [explanation.get("mode", ""), explanation.get("reason", "")]
        parts.append(explanation.get("detail", ""))
        for row in explanation.get("state", []):
            parts.extend((row["label"], row["value"]))
        for step in explanation.get("steps", []):
            parts.extend(
                (
                    step["title"],
                    step["question"],
                    step["calculation"],
                    step["result"],
                    step["conclusion"],
                )
            )
        for key in ("heading", "summary"):
            parts.append(explanation["answer"][key])
        for key in ("charge", "discharge"):
            parts.extend(
                (
                    explanation["answer"][key]["headline"],
                    explanation["answer"][key]["because"],
                )
            )
        ledger = explanation.get("ledger") or {}
        for row in ledger.get("rows", []):
            parts.extend((row["label"], row["value"]))
        for step in ledger.get("steps", []):
            parts.extend(
                (
                    step["title"],
                    step["question"],
                    step["calculation"],
                    step["result"],
                    step["conclusion"],
                )
            )
        efficiency = explanation.get("efficiency") or {}
        parts.append(efficiency.get("note", ""))
        parts.extend(explanation.get("assumptions", []))
        return " ".join(str(part) for part in parts)

    def _run_2229(self, agile_tariff, monkeypatch):
        monkeypatch.setattr(config, "IMPORT_HIGH", 32.26)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        TestPlannedExportSlotExplanation._set_two_peak_rates(
            agile_tariff, now_slot=44, now_rate=19.2,
            later_slot=45, later_rate=19.8, default=5.0,
        )
        TestDecisionSnapshot._set_time(agile_tariff, 22, 29)
        TestDecisionSnapshot._pin_plan(agile_tariff, 44, 52)
        controller = Mock()
        controller.chargeCurrentBias = -0.5
        controller.current_grid_power = Power(
            ch1Watts=370, ch2Watts=0, voltage=243
        )
        agile_tariff.evseController = controller
        state = create_test_state(52)
        agile_tariff.get_control_state(state, 22 * 60 + 29)
        return agile_tariff.get_decision_explanation()

    def test_2229_explanation_names_both_sides_of_the_floor(
        self, agile_tariff, monkeypatch
    ):
        """8 A is armed because self-use is worth 19.5p vs 19.2p exported.

        The live 3 A surplus is below the floor, so the answer must say the
        car is not charging yet.  No internal tier language may leak out.
        """
        explanation = self._run_2229(agile_tariff, monkeypatch)
        text = self._flat(explanation)

        assert explanation["available"] is True
        assert explanation["slot_label"] == "22:00–22:30"
        assert explanation["answer"]["heading"] == (
            "Do not charge yet; sell the current surplus"
        )
        assert "≥8 A" in explanation["answer"]["charge"]["headline"]
        assert "Not yet" in explanation["answer"]["charge"]["headline"]
        assert "19.5p" in text
        assert "19.2p" in text
        assert "Answer" in text and "W" in text
        assert "Tier" not in text
        assert "tier" not in text

        dashboard_html = agile_tariff.get_dashboard_html()
        assert 'href="/decision"' in dashboard_html
        assert "Explanation" in dashboard_html

    def test_explanation_is_a_frozen_copy(self, agile_tariff, monkeypatch):
        explanation = self._run_2229(agile_tariff, monkeypatch)
        original_mode = explanation["mode"]

        agile_tariff._decision_snapshot.mode = "A newer decision"

        assert explanation["mode"] == original_mode
        assert explanation["mode"] != "A newer decision"

    def test_store_decision_explains_the_house_value(self, agile_tariff):
        TestDecisionSnapshot._set_time(agile_tariff, 10, 0)
        TestDecisionSnapshot._pin_plan(agile_tariff, 20, 80)
        state = create_test_state(80)

        agile_tariff.get_control_state(state, 10 * 60)
        assert agile_tariff._decision_snapshot.store_decision is True

        explanation = agile_tariff.get_decision_explanation()
        text = self._flat(explanation)

        assert explanation["answer"]["heading"] == "Store the solar for later"
        assert (
            "What is the surplus worth if the house uses it later?"
            in text
        )
        assert "Charge from surplus ≥3 A" in (
            explanation["answer"]["charge"]["headline"]
        )
        assert "Tier" not in text
        assert "tier" not in text

    def test_shortfall_explanation_names_the_buffer_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        TestDecisionSnapshot._set_time(agile_tariff, 12, 0)
        TestDecisionSnapshot._pin_plan(
            agile_tariff, 24, 30, shortfall=True
        )
        agile_tariff._projected_soc_at_2330 = 54
        state = create_test_state(30)

        agile_tariff.get_control_state(state, 12 * 60)
        explanation = agile_tariff.get_decision_explanation()
        text = self._flat(explanation)

        assert explanation["answer"]["heading"] == (
            "Conserve energy for the house"
        )
        assert "Will the battery last until 23:30?" in text
        assert "55% buffer floor" in text
        assert "Charge from surplus ≥3 A" in (
            explanation["answer"]["charge"]["headline"]
        )

    def test_reserve_explanation_names_the_later_export(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 12, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 8.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.0

        agile_tariff.get_control_state(create_test_state(77), 12 * 60)
        explanation = agile_tariff.get_decision_explanation()
        text = self._flat(explanation)

        assert explanation["answer"]["heading"] == (
            "Reserve the pack for high-value export"
        )
        assert "buffer floor" in text
        assert "house-offset break-even" in text
        assert "Do not discharge — holding for export" in (
            explanation["answer"]["discharge"]["headline"]
        )
        assert "House load is imported for now" in text

    def test_ledger_explanation_matches_the_decision_snapshot(
        self, agile_tariff
    ):
        """The ledger shown must be the one that priced the decision.

        Mutating the live ledger after the decision must not change the page.
        """
        TestDecisionSnapshot._set_time(agile_tariff, 10, 0)
        TestDecisionSnapshot._pin_plan(agile_tariff, 20, 80)
        agile_tariff._bank_dc_kwh = 10.0
        agile_tariff._bank_cost_gbp = 0.8
        agile_tariff._bank_seeded = True

        agile_tariff.get_control_state(create_test_state(80), 10 * 60)

        # A later control cycle has moved the live ledger on.
        agile_tariff._bank_dc_kwh = 40.0
        agile_tariff._bank_cost_gbp = 4.0

        explanation = agile_tariff.get_decision_explanation()
        ledger = explanation["ledger"]
        rows = {row["label"]: row["value"] for row in ledger["rows"]}
        text = self._flat(explanation)

        assert ledger["timing"] == "decision time"
        assert rows["Energy in the ledger (DC)"] == "10.00 kWh"
        assert rows["Cost booked"] == "£0.8000"
        assert rows["Stored-energy cost (in pack)"] == "8.0p/kWh"
        assert rows["Basis"] == "ledger of 10.0 kWh"
        assert rows["Seeded from SoC at startup"] == "Yes"
        # Delivered cost divides by the measured 3 A discharge efficiency.
        delivered = 8.0 / agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(3)
        assert f"{delivered:.1f}p/kWh" in rows["Delivered at 3 A"]
        assert "8.0p/kWh in the pack" in text
        assert "How does charging add to the ledger?" in text
        assert "How does discharging release it?" in text

    def test_efficiency_matrix_uses_the_configured_limits(self, agile_tariff):
        efficiency = agile_tariff._efficiency_explanation()
        model = agile_tariff.EFFICIENCY_MODEL

        min_charge = max(1, round(config.WALLBOX_MIN_CHARGE_CURRENT))
        max_charge = max(min_charge, round(config.WALLBOX_MAX_CHARGE_CURRENT))
        min_discharge = max(
            1, round(config.WALLBOX_MIN_DISCHARGE_CURRENT)
        )
        max_discharge = max(
            min_discharge, round(config.WALLBOX_MAX_DISCHARGE_CURRENT)
        )

        assert len(efficiency["charge_rows"]) == max_charge - min_charge + 1
        assert len(efficiency["discharge_columns"]) == (
            max_discharge - min_discharge + 1
        )
        assert efficiency["charge_rows"][0]["current"] == f"{min_charge} A"
        assert efficiency["charge_rows"][-1]["current"] == f"{max_charge} A"
        assert efficiency["discharge_columns"][-1]["current"] == (
            f"{max_discharge} A"
        )
        assert len(efficiency["matrix"]) == len(efficiency["charge_rows"])
        assert all(
            len(row) == len(efficiency["discharge_columns"])
            for row in efficiency["matrix"]
        )

        charge_3 = model.charge_efficiency(3)
        discharge_3 = model.discharge_efficiency(3)
        assert efficiency["charge_rows"][0]["efficiency"] == (
            f"{charge_3 * 100:.0f}%"
        )
        assert efficiency["discharge_columns"][0]["efficiency"] == (
            f"{discharge_3 * 100:.0f}%"
        )
        assert efficiency["matrix"][0][0]["value"] == (
            f"{charge_3 * discharge_3 * 100:.0f}%"
        )

        # Above the measured ceiling the model holds the last efficiency, so
        # a 32 A row/column is a planning value, not a new measurement.
        measured_max = round(model.max_current_a)
        assert f"measured from {model.min_current_a:.0f} A to " in (
            efficiency["note"]
        )
        if max(max_charge, max_discharge) > measured_max:
            assert (
                f"Above {measured_max} A the efficiency is held"
                in efficiency["note"]
            )
            assert model.charge_efficiency(max_charge) == (
                model.charge_efficiency(measured_max)
            )

    def test_decision_template_renders_without_auto_refresh(
        self, agile_tariff, monkeypatch
    ):
        from pathlib import Path
        from jinja2 import Environment, FileSystemLoader

        explanation = self._run_2229(agile_tariff, monkeypatch)
        templates = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "evse_controller"
            / "templates"
        )
        env = Environment(
            loader=FileSystemLoader(str(templates)), autoescape=True
        )
        env.globals["url_for"] = lambda endpoint, **kwargs: f"/{endpoint}"
        html = env.get_template("decision.html").render(**explanation)

        assert "Frozen at 22:29:00" in html
        assert "Refresh snapshot" in html
        assert "19.5p" in html
        assert "19.2p" in html
        assert "The stored-energy ledger" in html
        assert "How the ledger is calculated" in html
        assert "Efficiency at each current" in html
        assert 'http-equiv="refresh"' not in html
        assert "setInterval" not in html
        assert "Tier" not in html


class TestChargeCap:
    """Charging cannot exceed 97% even if the config asks for more."""

    def test_cap_is_limited_to_97(self):
        original = config.MAX_CHARGE_PERCENT
        try:
            config.MAX_CHARGE_PERCENT = 100
            tariff = _build_tariff()
            assert tariff.charge_cap_percent() == 97
        finally:
            config.MAX_CHARGE_PERCENT = original

    def test_cap_can_be_lowered_by_config(self):
        original = config.MAX_CHARGE_PERCENT
        try:
            config.MAX_CHARGE_PERCENT = 80
            tariff = _build_tariff()
            assert tariff.charge_cap_percent() == 80
        finally:
            config.MAX_CHARGE_PERCENT = original

    def test_solar_charge_range_stops_at_cap(self, agile_tariff):
        """Surplus solar must not keep charging a pack that is at the cap."""
        controller = Mock()
        controller.use_new_current_calculation = False
        agile_tariff._planned_export_slots = []
        agile_tariff._energy_shortfall = False

        agile_tariff.set_home_demand_levels(
            controller, create_test_state(50), 10 * 60
        )
        controller.setChargeCurrentRange.assert_called_with(
            3, agile_tariff.MAX_CHARGE_CURRENT
        )

        controller.reset_mock()
        agile_tariff.set_home_demand_levels(
            controller, create_test_state(95), 10 * 60
        )
        controller.setChargeCurrentRange.assert_called_with(0, 0)

    def test_shortfall_charge_range_stops_at_cap(self, agile_tariff):
        controller = Mock()
        controller.use_new_current_calculation = False
        agile_tariff._planned_export_slots = []
        agile_tariff._energy_shortfall = True

        agile_tariff.set_home_demand_levels(
            controller, create_test_state(95), 12 * 60
        )

        controller.setChargeCurrentRange.assert_called_with(0, 0)


class TestMinimumRoundTripSaving:
    """The tooltip can state the efficiency-adjusted break-even spread.

    This is the extra spread needed on the input price to cover the
    round-trip loss and still earn the configured margin.  It is not the
    displayed ``min gain``, which is the margin itself.
    """

    def test_grid_spread_includes_efficiency_and_margin(self, agile_tariff):
        expected = (
            config.IMPORT_LOW / agile_tariff.BATTERY_ROUND_TRIP_EFFICIENCY
            + agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH
            - config.IMPORT_LOW
        )
        assert agile_tariff.minimum_round_trip_saving_grid_p() == pytest.approx(
            expected
        )
        assert agile_tariff.minimum_round_trip_saving_grid_p() == pytest.approx(
            2.3, abs=0.05
        )

    def test_solar_spread_is_just_the_margin(self, agile_tariff):
        assert agile_tariff.minimum_round_trip_saving_solar_p() == pytest.approx(
            agile_tariff.MIN_PROFIT_MARGIN_P_PER_KWH
        )


class TestDailySavings:
    """Saved today is the price spread captured by cycling stored energy."""

    @staticmethod
    def _start(tariff, hour, minute=0):
        clock = [_fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )]
        tariff.set_time_functions(datetime_func=lambda: clock[0])
        controller = Mock()
        controller.chargeCurrentBias = -0.5
        tariff.evseController = controller
        return clock

    @staticmethod
    def _prime(tariff, clock, ch1, ch2, soc=None):
        power = Power(ch1Watts=ch1, ch2Watts=ch2, voltage=240)
        if soc is not None:
            power.soc = soc
        tariff.evseController.current_grid_power = power
        tariff._savings_last_time = None
        tariff._accumulate_daily_savings()

    @staticmethod
    def _run(tariff, clock, minutes, ch1, ch2, soc=None):
        power = Power(ch1Watts=ch1, ch2Watts=ch2, voltage=240)
        if soc is not None:
            power.soc = soc
        tariff.evseController.current_grid_power = power
        clock[0] = clock[0] + timedelta(minutes=minutes)
        tariff._accumulate_daily_savings()

    def test_off_peak_charge_then_daytime_discharge(self, agile_tariff):
        """A 7.62p charge displacing 32.26p import saves the difference/η."""
        clock = self._start(agile_tariff, 2, 0)

        # House 300 W plus 3.6 kW charging, for 30 minutes.
        self._prime(agile_tariff, clock, ch1=3900, ch2=3600)
        self._run(agile_tariff, clock, 30, ch1=3900, ch2=3600)
        assert agile_tariff._saved_today_gbp == pytest.approx(0.0)
        assert agile_tariff._bank_dc_kwh > 0

        # Midday: the EVSE covers the whole 300 W house load for one minute.
        clock[0] = clock[0].replace(hour=12, minute=0)
        self._prime(agile_tariff, clock, ch1=0, ch2=-300)
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-300)

        delivered_kwh = 0.3 / 60.0
        eta_chg = agile_tariff.EFFICIENCY_MODEL.charge_efficiency(
            3600 / 240.0
        )
        eta_dis = agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
            300 / 240.0
        )
        expected = delivered_kwh * (
            config.IMPORT_HIGH - config.IMPORT_LOW / (eta_chg * eta_dis)
        ) / 100.0
        assert agile_tariff._saved_today_gbp == pytest.approx(
            expected, rel=0.01
        )

    def test_charge_is_booked_when_the_energy_is_used(self, agile_tariff):
        """Charging is an asset, not a loss, until the energy comes back out."""
        clock = self._start(agile_tariff, 2, 0)

        self._prime(agile_tariff, clock, ch1=3900, ch2=3600)
        self._run(agile_tariff, clock, 30, ch1=3900, ch2=3600)

        assert agile_tariff._saved_today_gbp == pytest.approx(0.0)
        assert agile_tariff._bank_cost_gbp > 0

    def test_solar_basis_is_the_export_price(self, agile_tariff):
        """Harvested solar is costed at what exporting it would have earned."""
        clock = self._start(agile_tariff, 12, 0)
        current_slot = 24

        # 2 kW surplus, charging at 1 kW for two minutes.
        self._prime(agile_tariff, clock, ch1=-1000, ch2=1000)
        self._run(agile_tariff, clock, 2, ch1=-1000, ch2=1000)

        self._prime(agile_tariff, clock, ch1=0, ch2=-300)
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-300)

        export_rate_p = agile_tariff._current_export_rate_p(current_slot)
        delivered_kwh = 0.3 / 60.0
        eta_chg = agile_tariff.EFFICIENCY_MODEL.charge_efficiency(
            1000 / 240.0
        )
        eta_dis = agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
            300 / 240.0
        )
        expected = delivered_kwh * (
            config.IMPORT_HIGH - export_rate_p / (eta_chg * eta_dis)
        ) / 100.0
        assert agile_tariff._saved_today_gbp == pytest.approx(
            expected, rel=0.01
        )

    def test_export_beyond_the_house_earns_the_agile_rate(self, agile_tariff):
        clock = self._start(agile_tariff, 2, 0)

        self._prime(agile_tariff, clock, ch1=3900, ch2=3600)
        self._run(agile_tariff, clock, 30, ch1=3900, ch2=3600)
        cost_per_dc_kwh = (
            agile_tariff._bank_cost_gbp / agile_tariff._bank_dc_kwh
        )

        clock[0] = clock[0].replace(hour=18, minute=0)
        self._prime(agile_tariff, clock, ch1=-3300, ch2=-3600)
        self._run(agile_tariff, clock, 1, ch1=-3300, ch2=-3600)

        export_rate_p = agile_tariff._current_export_rate_p(36)
        delivered_kwh = 3.6 / 60.0
        house_kwh = 0.3 / 60.0
        avoided = (
            house_kwh * config.IMPORT_HIGH
            + (delivered_kwh - house_kwh) * export_rate_p
        ) / 100.0
        eta_dis = agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
            3600 / 240.0
        )
        released_cost = delivered_kwh / eta_dis * cost_per_dc_kwh
        assert agile_tariff._saved_today_gbp == pytest.approx(
            avoided - released_cost, rel=0.01
        )

    def test_solar_at_zero_price_is_worth_nothing_to_export(self, agile_tariff):
        """Zero-price solar exported at zero price must book exactly £0.

        No cash changed hands, so there is no operational loss: the ledger
        cost is zero because the displaced export was worth zero.
        """
        clock = self._start(agile_tariff, 12, 0)
        for rate_data in agile_tariff.agile_rates:
            rate_data['rate'] = 0.0

        # 2 kW surplus, charging at 1 kW for five minutes.
        self._prime(agile_tariff, clock, ch1=-1000, ch2=1000)
        self._run(agile_tariff, clock, 5, ch1=-1000, ch2=1000)
        assert agile_tariff._bank_cost_gbp == pytest.approx(0.0)
        assert agile_tariff._bank_dc_kwh > 0.03

        # Export 1 kW at 0p for one minute, with no house load to offset.
        clock[0] = clock[0].replace(hour=18, minute=0)
        self._prime(agile_tariff, clock, ch1=-1000, ch2=-1000)
        self._run(agile_tariff, clock, 1, ch1=-1000, ch2=-1000)

        assert agile_tariff._saved_today_gbp == pytest.approx(0.0)

    def test_zero_export_price_books_a_loss_on_export(self, agile_tariff):
        """Exporting bought energy at 0p loses the money spent on it."""
        clock = self._start(agile_tariff, 2, 0)

        self._prime(agile_tariff, clock, ch1=3900, ch2=3600)
        self._run(agile_tariff, clock, 30, ch1=3900, ch2=3600)

        for rate_data in agile_tariff.agile_rates:
            rate_data['rate'] = 0.0

        clock[0] = clock[0].replace(hour=18, minute=0)
        self._prime(agile_tariff, clock, ch1=-3300, ch2=-3600)
        self._run(agile_tariff, clock, 1, ch1=-3300, ch2=-3600)

        assert agile_tariff._saved_today_gbp < 0

    def test_saved_today_rate_tracks_recent_discharge(self, agile_tariff):
        """The dashboard can show how fast saved-today is moving."""
        clock = self._start(agile_tariff, 2, 0)
        self._prime(agile_tariff, clock, ch1=3900, ch2=3600)
        self._run(agile_tariff, clock, 30, ch1=3900, ch2=3600)

        clock[0] = clock[0].replace(hour=12, minute=0)
        self._prime(agile_tariff, clock, ch1=0, ch2=-300)
        saved_before = agile_tariff._saved_today_gbp
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-300)

        gained = agile_tariff._saved_today_gbp - saved_before
        assert gained > 0
        assert agile_tariff._savings_rate_gbp_per_hour == pytest.approx(
            gained * 60.0, rel=0.01
        )
        assert agile_tariff._format_savings_rate().startswith("↑")

    def test_ledger_survives_midnight_but_daily_total_resets(self, agile_tariff):
        clock = self._start(agile_tariff, 23, 0)

        self._prime(agile_tariff, clock, ch1=3900, ch2=3600)
        self._run(agile_tariff, clock, 30, ch1=3900, ch2=3600)
        bank_dc = agile_tariff._bank_dc_kwh
        bank_cost = agile_tariff._bank_cost_gbp
        assert bank_dc > 0

        clock[0] = clock[0] + timedelta(days=1)
        agile_tariff._savings_last_time = None
        agile_tariff._accumulate_daily_savings()

        assert agile_tariff._saved_today_gbp == pytest.approx(0.0)
        assert agile_tariff._bank_dc_kwh == pytest.approx(bank_dc)
        assert agile_tariff._bank_cost_gbp == pytest.approx(bank_cost)

    def test_first_discharge_prices_unknown_energy_at_off_peak(
        self, agile_tariff
    ):
        """Energy already in the pack has no purchase price.

        It is not treated as free: the ledger falls back to the off-peak
        rate, so the first discharge books the import it avoids minus that
        conservative cost.  At 30p import that is still a saving, but a
        smaller one than a charge the ledger actually saw.
        """
        clock = self._start(agile_tariff, 12, 0)
        assert agile_tariff._bank_dc_kwh == 0.0

        # The EVSE covers the whole 300 W house load for one minute.
        self._prime(agile_tariff, clock, ch1=0, ch2=-300)
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-300)

        delivered_kwh = 0.3 / 60.0
        eta_chg = agile_tariff.EFFICIENCY_MODEL.charge_efficiency(
            agile_tariff.GRID_CHARGE_REFERENCE_CURRENT
        )
        eta_dis = agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
            300 / 240.0
        )
        expected = delivered_kwh * (
            config.IMPORT_HIGH - config.IMPORT_LOW / (eta_chg * eta_dis)
        ) / 100.0
        assert agile_tariff._saved_today_gbp == pytest.approx(
            expected, rel=0.01
        )
        # The cost basis is the fallback, not zero.
        assert agile_tariff._delivered_cost_per_kwh_p() == pytest.approx(
            config.IMPORT_LOW / (eta_chg * eta_dis), rel=0.01
        )

    def test_startup_transient_is_not_booked(self, agile_tariff):
        """The Wallbox's power-up draw is not priced into the ledger."""
        clock = self._start(agile_tariff, 22, 40)
        self._prime(agile_tariff, clock, ch1=300, ch2=0, soc=50)
        bank_before = agile_tariff._bank_dc_kwh
        saved_before = agile_tariff._saved_today_gbp

        # It powers up drawing ~200 W before it can discharge.
        self._run(agile_tariff, clock, 0.5, ch1=500, ch2=200, soc=50)

        assert agile_tariff._bank_dc_kwh == pytest.approx(bank_before)
        assert agile_tariff._saved_today_gbp == pytest.approx(saved_before)
        assert (
            agile_tariff.discharge_activation_threshold_w(
                8.0, import_rate_p=config.IMPORT_HIGH
            )
            < agile_tariff.NEVER_DISCHARGE_ACTIVATION_W
        )

    def test_steady_operation_is_booked_after_startup(self, agile_tariff):
        """Once the settle window has passed, normal charging is recorded."""
        clock = self._start(agile_tariff, 22, 40)
        self._prime(agile_tariff, clock, ch1=300, ch2=0, soc=50)
        bank_before = agile_tariff._bank_dc_kwh

        # First sample starts the 21.9 s window and is discarded.
        self._run(agile_tariff, clock, 0.5, ch1=500, ch2=200, soc=50)
        # Thirty seconds later the Wallbox is active and the energy counts.
        self._run(agile_tariff, clock, 0.5, ch1=500, ch2=200, soc=50)

        assert agile_tariff._bank_dc_kwh > bank_before

    def test_shutdown_transient_is_not_booked(self, agile_tariff):
        """The power-down draw is not booked as a charge."""
        clock = self._start(agile_tariff, 12, 0)
        self._prime(agile_tariff, clock, ch1=0, ch2=-300, soc=50)
        # Move past the startup settle so the discharge is recorded.
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-300, soc=50)
        bank_after = agile_tariff._bank_dc_kwh
        saved_after = agile_tariff._saved_today_gbp

        # Stopping draws ~200 W the other way for a few seconds.
        self._run(agile_tariff, clock, 0.1, ch1=300, ch2=200, soc=50)

        assert agile_tariff._bank_dc_kwh == pytest.approx(bank_after)
        assert agile_tariff._saved_today_gbp == pytest.approx(saved_after)

    def test_current_change_within_a_direction_is_not_delayed(
        self, agile_tariff
    ):
        """A larger discharge while already discharging books immediately."""
        clock = self._start(agile_tariff, 12, 0)
        self._prime(agile_tariff, clock, ch1=0, ch2=-300, soc=50)
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-300, soc=50)
        bank_after = agile_tariff._bank_dc_kwh

        self._run(agile_tariff, clock, 0.5, ch1=0, ch2=-700, soc=50)

        assert agile_tariff._bank_dc_kwh < bank_after

    def test_startup_and_shutdown_use_the_wallbox_delays(self, agile_tariff):
        clock = self._start(agile_tariff, 12, 0)
        self._prime(agile_tariff, clock, ch1=0, ch2=0, soc=50)

        self._run(agile_tariff, clock, 0.1, ch1=0, ch2=-700, soc=50)
        assert (
            agile_tariff._ledger_settle_until - clock[0]
        ).total_seconds() == pytest.approx(
            agile_tariff.LEDGER_STARTUP_SETTLE_SECONDS
        )

        # Move past the startup window, then stop.
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-700, soc=50)
        self._run(agile_tariff, clock, 0.1, ch1=0, ch2=0, soc=50)
        assert (
            agile_tariff._ledger_settle_until - clock[0]
        ).total_seconds() == pytest.approx(
            agile_tariff.LEDGER_SHUTDOWN_SETTLE_SECONDS
        )

    def test_pack_energy_at_restart_is_valued_at_the_fallback(
        self, agile_tariff
    ):
        """A restart does not make the existing charge look free or dear."""
        clock = self._start(agile_tariff, 22, 40)
        self._prime(agile_tariff, clock, ch1=300, ch2=0, soc=50)

        assert agile_tariff._bank_dc_kwh == pytest.approx(
            0.5 * agile_tariff.SOC_CAPACITY_KWH
        )
        eta_dis = agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
            agile_tariff.MIN_DISCHARGE_CURRENT
        )
        assert agile_tariff._delivered_cost_per_kwh_p() == pytest.approx(
            agile_tariff._bank_fallback_cost_per_dc_kwh() * 100.0 / eta_dis
        )

    def test_stored_cost_reports_pack_and_delivered_basis(
        self, agile_tariff
    ):
        """The pack cost and the delivered cost are both shown.

        A 7.6p/kWh charge at 88% charge efficiency puts energy in the pack at
        about 8.6p/kWh.  The discharge threshold needs the cost per kWh
        delivered, which adds the discharge loss on top.
        """
        agile_tariff._bank_dc_kwh = 20.0
        agile_tariff._bank_cost_gbp = 20.0 * 0.086
        low_p, high_p = agile_tariff._delivered_cost_range_per_kwh_p()

        assert agile_tariff._stored_cost_per_dc_kwh_p() == pytest.approx(8.6)
        assert low_p < high_p
        assert high_p == pytest.approx(
            8.6
            / agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
                agile_tariff.MIN_DISCHARGE_CURRENT
            )
        )
        assert low_p == pytest.approx(
            8.6
            / agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
                config.WALLBOX_MAX_DISCHARGE_CURRENT
            )
        )
        assert agile_tariff._format_stored_cost() == (
            f"stored 8.6p/kWh ({low_p:.1f}–{high_p:.1f}p delivered)"
        )

    def test_tiny_high_price_sample_does_not_disable_discharge(
        self, agile_tariff
    ):
        """Regression: a transient charge must not become the whole basis.

        A 2 W positive EVSE reading for 30 s at the 30p import rate used to
        set the cost of the entire pack to ~70p/kWh delivered, so the very
        next control cycle disabled discharge even though the pack had been
        charged long before the process started.
        """
        clock = self._start(agile_tariff, 22, 40)
        self._prime(agile_tariff, clock, ch1=300, ch2=0, soc=50)
        self._run(agile_tariff, clock, 0.5, ch1=302, ch2=2, soc=50)

        threshold = agile_tariff.discharge_activation_threshold_w(
            8.0, import_rate_p=config.IMPORT_HIGH
        )

        assert threshold < agile_tariff.NEVER_DISCHARGE_ACTIVATION_W
        assert "disabled" not in agile_tariff._activation_explanation(
            threshold
        )

    def test_unknown_soc_noise_keeps_the_fallback_basis(self, agile_tariff):
        """With no SoC to seed from, a sub-threshold ledger is still noise."""
        clock = self._start(agile_tariff, 22, 40)
        self._prime(agile_tariff, clock, ch1=300, ch2=0, soc=-1)
        self._run(agile_tariff, clock, 0.5, ch1=302, ch2=2, soc=-1)

        assert agile_tariff._bank_dc_kwh < agile_tariff.MIN_LEDGER_BASIS_KWH
        assert agile_tariff._delivered_cost_per_kwh_p() == pytest.approx(
            agile_tariff._bank_fallback_cost_per_dc_kwh()
            * 100.0
            / agile_tariff.EFFICIENCY_MODEL.discharge_efficiency(
                agile_tariff.MIN_DISCHARGE_CURRENT
            )
        )

    def test_saving_is_attributed_to_the_slot_it_happened_in(
        self, agile_tariff
    ):
        """The report needs a per-slot split whose sum is the daily total."""
        clock = self._start(agile_tariff, 2, 0)
        self._prime(agile_tariff, clock, ch1=3900, ch2=3600, soc=50)
        self._run(agile_tariff, clock, 30, ch1=3900, ch2=3600, soc=50)

        clock[0] = clock[0].replace(hour=12, minute=0)
        self._prime(agile_tariff, clock, ch1=0, ch2=-300, soc=50)
        self._run(agile_tariff, clock, 1, ch1=0, ch2=-300, soc=50)

        saved = agile_tariff._saved_today_gbp
        assert saved > 0
        assert sum(agile_tariff._saved_by_slot_gbp) == pytest.approx(saved)
        assert agile_tariff.saved_for_slot(clock[0].date(), 24) == pytest.approx(
            saved
        )
        assert agile_tariff.saved_for_slot(clock[0].date(), 25) == pytest.approx(
            0.0
        )

    def test_slot_savings_reset_at_midnight(self, agile_tariff):
        old_day = _fixed_test_now().replace(
            hour=23, minute=30, second=0, microsecond=0
        ) - timedelta(days=1)
        clock = [old_day]
        agile_tariff.set_time_functions(datetime_func=lambda: clock[0])
        controller = Mock()
        controller.chargeCurrentBias = -0.5
        agile_tariff.evseController = controller
        controller.current_grid_power = Power(
            ch1Watts=300, ch2Watts=0, voltage=240, soc=50
        )

        agile_tariff._savings_day = old_day.date()
        agile_tariff._saved_today_gbp = 0.5
        agile_tariff._saved_by_slot_gbp = [0.0] * 48
        agile_tariff._saved_by_slot_gbp[47] = 0.5
        agile_tariff._savings_last_time = None
        agile_tariff._accumulate_daily_savings()

        clock[0] = old_day + timedelta(minutes=30)
        agile_tariff._accumulate_daily_savings()

        assert agile_tariff._saved_today_gbp == pytest.approx(0.0)
        assert agile_tariff._saved_by_slot_gbp == [0.0] * 48
        assert agile_tariff.saved_for_slot(old_day.date(), 47) is None

    def test_last_slot_is_still_readable_just_after_midnight(
        self, agile_tariff
    ):
        """The report closes the previous slot before the tariff resets."""
        old_day = _fixed_test_now().replace(
            hour=23, minute=30, second=0, microsecond=0
        ) - timedelta(days=1)
        # The clock has just passed midnight, but the tariff has not run its
        # midnight reset yet.
        now = old_day + timedelta(minutes=30, seconds=5)
        agile_tariff.set_time_functions(datetime_func=lambda: now)
        agile_tariff._savings_day = old_day.date()
        agile_tariff._saved_today_gbp = 0.5
        agile_tariff._saved_by_slot_gbp = [0.0] * 48
        agile_tariff._saved_by_slot_gbp[47] = 0.5

        assert agile_tariff.saved_for_slot(old_day.date(), 47) == pytest.approx(
            0.5
        )
        assert agile_tariff.saved_for_slot(now.date(), 47) is None

    def test_no_accumulation_yet_is_a_zero_for_today(self, agile_tariff):
        """An active tariff with no samples yet has saved nothing today."""
        now = _fixed_test_now()
        agile_tariff.set_time_functions(datetime_func=lambda: now)
        agile_tariff._savings_day = None
        agile_tariff._saved_by_slot_gbp = [0.0] * 48

        assert agile_tariff.saved_for_slot(now.date(), 0) == 0.0
        assert agile_tariff.saved_for_slot(
            now.date() - timedelta(days=1), 0
        ) is None


class TestDashboardModeLine:
    """The compact decision line sits above the 48-slot strip."""

    def test_mode_line_precedes_the_strip(self, agile_tariff):
        agile_tariff._record_decision(
            mode="Harvest 5 A · aggressive discharge",
            reason="future 24.6p at 16:30–17:00 × 73% = 17.7p now",
            soc_percent=47,
            efficiency_pct=73,
            efficiency_label="round trip",
            min_gain_p=0.3,
        )

        html = agile_tariff.get_dashboard_html()

        mode_pos = html.find("ioctgo-decision-line")
        strip_pos = html.find("agile-rate-strip")
        assert mode_pos != -1
        assert strip_pos != -1
        assert mode_pos < strip_pos
        assert "Harvest 5 A" in html
        assert "round trip" in html
        assert "min gain 0.3p/kWh" in html
        assert "min gain 0.3p/kWh (" not in html
        assert "saved today" in html

    def test_mode_line_shows_stored_energy_cost(self, agile_tariff):
        agile_tariff._bank_dc_kwh = 10.0
        agile_tariff._bank_cost_gbp = 1.0
        agile_tariff._record_decision(
            mode="Do not charge · aggressive discharge",
            reason="covering the house",
            soc_percent=47,
        )

        html = agile_tariff.get_dashboard_html()

        low_p, high_p = agile_tariff._delivered_cost_range_per_kwh_p()
        assert (
            f"stored {agile_tariff._stored_cost_per_dc_kwh_p():.1f}p/kWh" in html
        )
        assert f"({low_p:.1f}–{high_p:.1f}p delivered)" in html
        assert "ledger of 10.0 kWh" in html

    def test_zero_activation_does_not_repeat_the_chip(self, agile_tariff):
        """The reason already says that any import starts discharge."""
        agile_tariff._record_decision(
            mode="Harvest ≥3 A · aggressive discharge",
            reason=(
                "Any import starts discharge because the export alone clears "
                "the stored cost."
            ),
            soc_percent=47,
            discharge_activation_w=0,
        )

        html = agile_tariff.get_dashboard_html()

        assert html.count("Any import starts discharge") == 1
        assert "discharge on any import" not in html

    def test_mode_line_marks_the_fallback_cost_basis(self, agile_tariff):
        agile_tariff._bank_dc_kwh = 0.0
        agile_tariff._record_decision(
            mode="Do not charge · aggressive discharge",
            reason="covering the house",
            soc_percent=47,
        )

        html = agile_tariff.get_dashboard_html()

        assert "off-peak fallback" in html

    def test_saved_today_shows_finer_resolution(self, agile_tariff):
        agile_tariff._saved_today_gbp = 0.0243
        assert agile_tariff._format_saved_today() == "£0.0243"

        agile_tariff._saved_today_gbp = -0.0243
        assert agile_tariff._format_saved_today() == "-£0.0243"

        agile_tariff._saved_today_gbp = 12.3456
        assert agile_tariff._format_saved_today() == "£12.35"

    def test_savings_rate_is_hidden_while_flat(self, agile_tariff):
        agile_tariff._savings_rate_gbp_per_hour = 0.0
        assert agile_tariff._format_savings_rate() == ""

        agile_tariff._savings_rate_gbp_per_hour = 0.224
        assert agile_tariff._format_savings_rate() == "↑22.4p/h"

        agile_tariff._savings_rate_gbp_per_hour = -0.224
        assert agile_tariff._format_savings_rate() == "↓22.4p/h"

    def test_mode_line_shows_the_savings_rate_when_moving(self, agile_tariff):
        agile_tariff._record_decision(
            mode="Harvest 5 A · aggressive discharge",
            reason="covering the house",
            soc_percent=47,
        )
        agile_tariff._saved_today_gbp = 0.0243
        agile_tariff._savings_rate_gbp_per_hour = 0.224

        html = agile_tariff.get_dashboard_html()

        assert "saved today £0.0243" in html
        assert "↑22.4p/h" in html

    def test_strip_has_room_for_the_rate_and_badge(self, agile_tariff):
        """The strip must not be squeezed: the EX badge sits above the rate."""
        agile_tariff._record_decision(
            mode="Idle — battery protection",
            reason="SoC at the reserve",
            soc_percent=20,
        )

        html = agile_tariff.get_dashboard_html()

        assert 'class="agile-rate-strip" style="height:40px' in html
        assert ".agile-rate-cell .agile-rate-badge" in html

    def test_export_plan_is_named_in_text(self, agile_tariff):
        """A planned slot is marked on the strip and named in words."""
        # The strip marks planned future slots, so pin the time before the
        # 16:00/17:00 fixtures.  A wall-clock time after those slots would
        # (correctly) render them as past and suppress the EX badge.
        TestDecisionSnapshot._set_time(agile_tariff, 9, 0)
        agile_tariff._planned_export_slots = [32, 34]
        agile_tariff._record_decision(
            mode="Do not charge · aggressive discharge",
            reason="covering the house",
            soc_percent=47,
        )

        html = agile_tariff.get_dashboard_html()

        assert 'class="agile-rate-badge"' in html
        assert ">EX</span>" in html
        assert "Export plan: 16:00–16:30 @ 18.0p" in html
        assert "17:00–17:30 @ 28.0p" in html

    def test_empty_export_plan_is_stated(self, agile_tariff):
        agile_tariff._planned_export_slots = []
        agile_tariff._record_decision(
            mode="Harvest 6 A · aggressive discharge",
            reason="storing solar",
            soc_percent=47,
        )

        html = agile_tariff.get_dashboard_html()

        assert "Export plan: none planned" in html
        assert ">EX</span>" not in html

    def test_mode_line_still_shows_while_rates_load(self, agile_tariff):
        agile_tariff.agile_rates = []
        agile_tariff._record_decision(
            mode="Max charge (32 A)",
            reason="off-peak",
            soc_percent=50,
        )

        html = agile_tariff.get_dashboard_html()

        assert "ioctgo-decision-line" in html
        assert "Max charge (32 A)" in html
        assert "Loading Agile Outgoing rates" in html



class TestDecisionLog:
    """The compact decision line is written to the log once per minute."""

    @staticmethod
    def _set_time(tariff, hour, minute, second=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=second, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        return fixed

    def test_decision_summary_logs_once_per_minute(self, agile_tariff):
        self._set_time(agile_tariff, 12, 0, second=5)
        target = (
            "evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing.info"
        )

        with patch(target) as log_info:
            agile_tariff._record_decision(
                mode="Harvest 5 A · aggressive discharge",
                reason="storing solar",
                soc_percent=47,
                efficiency_pct=73,
                efficiency_label="round trip",
                min_gain_p=0.3,
                harvest_current_a=6,
                discharge_activation_w=250,
            )
            # A second control cycle in the same minute must not repeat it.
            agile_tariff._record_decision(
                mode="Harvest 6 A · aggressive discharge",
                reason="still storing solar",
                soc_percent=47,
            )

            assert log_info.call_count == 1
            message = log_info.call_args[0][0]
            assert message.startswith("IOCTGO_AGILEOUT: Decision: ")
            assert "Harvest 5 A" in message
            assert "storing solar" in message
            assert "η 73% round trip" in message
            assert "min gain 0.3p/kWh" in message
            assert "min gain 0.3p/kWh (" not in message
            assert "harvest 6 A" in message
            assert "discharge ≥250 W" in message
            assert "stored " in message
            assert "saved today" in message

            # The next minute logs again, with the current decision.
            self._set_time(agile_tariff, 12, 1)
            agile_tariff._record_decision(
                mode="Harvest 6 A · aggressive discharge",
                reason="still storing solar",
                soc_percent=47,
            )

            assert log_info.call_count == 2
            assert "Harvest 6 A" in log_info.call_args[0][0]


class TestStatePersistence:
    """The ledger and today's saving survive a restart or a tariff switch."""

    @staticmethod
    def _populate(tariff, now):
        tariff.set_time_functions(datetime_func=lambda: now)
        tariff._bank_dc_kwh = 9.5
        tariff._bank_cost_gbp = 0.76
        tariff._bank_seeded = True
        tariff._savings_day = now.date()
        tariff._saved_today_gbp = 0.34
        tariff._saved_by_slot_gbp = [0.0] * 48
        tariff._saved_by_slot_gbp[24] = 0.34
        tariff._savings_last_time = now
        tariff._savings_last_baseline_w = 120.0
        tariff._savings_last_evse_w = -240.0
        tariff._ledger_direction = -1
        tariff._ledger_settle_until = now + timedelta(seconds=20)
        tariff._savings_rate_history.append((now, 0.34))
        tariff._savings_rate_gbp_per_hour = 0.12
        tariff._exported_slots = [34, 12, 34, 99]

    def test_save_then_load_restores_ledger_and_saving(self, tmp_path):
        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        first = _build_tariff(state_path=state_path)
        self._populate(first, now)

        assert first.save_state() is True

        second = _build_tariff(state_path=state_path)
        assert second._bank_dc_kwh == pytest.approx(9.5)
        assert second._bank_cost_gbp == pytest.approx(0.76)
        assert second._bank_seeded is True
        assert second._savings_day == now.date()
        assert second._saved_today_gbp == pytest.approx(0.34)
        assert second._saved_by_slot_gbp[24] == pytest.approx(0.34)
        assert sum(second._saved_by_slot_gbp) == pytest.approx(0.34)
        assert second._exported_slots == [12, 34]

        # The interval across the switch must not be booked as if it had
        # just happened: the next control sample starts a fresh baseline.
        assert second._savings_last_time is None
        assert second._savings_last_baseline_w == 0.0
        assert second._savings_last_evse_w == 0.0
        assert second._ledger_direction == 0
        assert second._ledger_settle_until is None
        assert second._savings_rate_gbp_per_hour == 0.0
        assert list(second._savings_rate_history) == []

    def test_quick_restart_restores_the_recent_soc_state(self, tmp_path):
        from evse_controller.planner.soc_estimator import SocEstimator

        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        first = _build_tariff(state_path=state_path, now=now)
        estimator = SocEstimator(
            29.0,
            capacity_kwh=first.SOC_CAPACITY_KWH,
            at=now - timedelta(minutes=5),
        )
        estimator.observe(30.0, at=now - timedelta(seconds=20))
        first._soc_estimator = estimator
        first._last_reported_soc = 29.0
        assert first.save_state() is True

        data = json.loads(state_path.read_text())
        assert data["vehicle_id"] == first.VEHICLE_ID
        assert data["soc_capacity_kwh"] == pytest.approx(
            first.SOC_CAPACITY_KWH
        )
        assert data["reported_soc_percent"] == pytest.approx(29.0)
        assert data["saved_at"] == now.isoformat()

        restarted_at = now + timedelta(seconds=10)
        second = _build_tariff(
            state_path=state_path, now=restarted_at
        )

        assert second._soc_estimator is not None
        assert second._soc_estimator.soc_percent == pytest.approx(
            estimator.soc_percent
        )
        assert second._soc_estimator.variance == pytest.approx(
            estimator.variance
        )
        assert second._last_reported_soc == pytest.approx(29.0)
        assert second._last_estimator_at == restarted_at

    def test_stale_soc_state_is_not_restored(self, tmp_path):
        from evse_controller.planner.soc_estimator import SocEstimator

        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        first = _build_tariff(state_path=state_path, now=now)
        first._soc_estimator = SocEstimator(
            29.0, capacity_kwh=first.SOC_CAPACITY_KWH, at=now
        )
        first._last_reported_soc = 29.0
        first.save_state()

        second = _build_tariff(
            state_path=state_path,
            now=now + timedelta(seconds=61),
        )

        assert second._soc_estimator is None
        assert second._last_reported_soc is None
        assert second._last_estimator_at is None

    def test_soc_state_from_another_vehicle_or_capacity_is_not_restored(
        self, tmp_path
    ):
        from evse_controller.planner.soc_estimator import SocEstimator

        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        first = _build_tariff(state_path=state_path, now=now)
        first._soc_estimator = SocEstimator(
            29.0, capacity_kwh=first.SOC_CAPACITY_KWH, at=now
        )
        first._last_reported_soc = 29.0
        first.save_state()
        data = json.loads(state_path.read_text())

        data["vehicle_id"] = "another-vehicle"
        state_path.write_text(json.dumps(data))
        other_vehicle = _build_tariff(
            state_path=state_path, now=now + timedelta(seconds=5)
        )
        assert other_vehicle._soc_estimator is None
        assert other_vehicle._last_reported_soc is None

        data["vehicle_id"] = first.VEHICLE_ID
        data["soc_capacity_kwh"] = first.SOC_CAPACITY_KWH + 1.0
        state_path.write_text(json.dumps(data))
        other_capacity = _build_tariff(
            state_path=state_path, now=now + timedelta(seconds=5)
        )
        assert other_capacity._soc_estimator is None

    def test_old_state_without_vehicle_markers_restores_a_recent_soc(
        self, tmp_path
    ):
        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "saved_at": now.isoformat(),
                    "ledger": {"dc_kwh": 1.0, "cost_gbp": 0.1},
                    "savings": {"day": now.date().isoformat()},
                    "exported_slots": [],
                    "soc_estimator": {
                        "soc_percent": 29.5,
                        "variance": 2.25,
                        "last_reported_soc": 29.0,
                        "last_update": (
                            now - timedelta(seconds=5)
                        ).isoformat(),
                        "observations": 4,
                    },
                }
            )
        )

        tariff = _build_tariff(
            state_path=state_path, now=now + timedelta(seconds=5)
        )

        assert tariff._soc_estimator is not None
        assert tariff._soc_estimator.soc_percent == pytest.approx(29.5)
        assert tariff._last_reported_soc == pytest.approx(29.0)

    def test_invalid_restored_soc_state_is_ignored(self, tmp_path):
        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "saved_at": now.isoformat(),
                    "soc_estimator": {
                        "soc_percent": 129.0,
                        "variance": 2.0,
                    },
                }
            )
        )

        tariff = _build_tariff(
            state_path=state_path, now=now + timedelta(seconds=5)
        )

        assert tariff._soc_estimator is None
        assert tariff._last_reported_soc is None

    def test_cleanup_saves_state(self, tmp_path):
        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        tariff = _build_tariff(state_path=state_path)
        self._populate(tariff, now)

        tariff.cleanup()

        data = json.loads(state_path.read_text())
        assert data["version"] == tariff.STATE_VERSION
        assert data["ledger"]["dc_kwh"] == pytest.approx(9.5)
        assert data["ledger"]["cost_gbp"] == pytest.approx(0.76)
        assert data["ledger"]["seeded"] is True
        assert data["savings"]["day"] == now.date().isoformat()
        assert data["savings"]["saved_today_gbp"] == pytest.approx(0.34)
        assert data["savings"]["saved_by_slot_gbp"][24] == pytest.approx(0.34)
        assert sum(data["savings"]["saved_by_slot_gbp"]) == pytest.approx(0.34)
        assert data["exported_slots"] == [12, 34]

    def test_stale_saving_resets_but_the_ledger_survives(self, tmp_path):
        state_path = tmp_path / "tariff-state.json"
        yesterday = _fixed_test_now().date() - timedelta(days=1)
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "saved_at": f"{yesterday.isoformat()}T23:59:00",
                    "ledger": {
                        "dc_kwh": 7.25,
                        "cost_gbp": 0.58,
                        "seeded": True,
                    },
                    "savings": {
                        "day": yesterday.isoformat(),
                        "saved_today_gbp": 0.41,
                    },
                    "exported_slots": [30, 31],
                }
            )
        )

        tariff = _build_tariff(state_path=state_path)

        # The ledger deliberately crosses midnight, so it is kept.
        assert tariff._bank_dc_kwh == pytest.approx(7.25)
        assert tariff._bank_cost_gbp == pytest.approx(0.58)
        assert tariff._bank_seeded is True
        # Today's total and today's export markers start clean.
        assert tariff._savings_day == _fixed_test_now().date()
        assert tariff._saved_today_gbp == 0.0
        assert tariff._exported_slots == []

    def test_restored_ledger_is_not_seeded_again(self, tmp_path):
        state_path = tmp_path / "tariff-state.json"
        now = _fixed_test_now().replace(microsecond=0)
        first = _build_tariff(state_path=state_path)
        self._populate(first, now)
        first.save_state()

        second = _build_tariff(state_path=state_path)
        before_dc = second._bank_dc_kwh
        before_cost = second._bank_cost_gbp

        second._seed_bank_from_soc(80)

        assert second._bank_dc_kwh == pytest.approx(before_dc)
        assert second._bank_cost_gbp == pytest.approx(before_cost)

    def test_corrupt_state_is_ignored(self, tmp_path):
        state_path = tmp_path / "tariff-state.json"
        state_path.write_text("{this is not json")

        tariff = _build_tariff(state_path=state_path)

        assert tariff._bank_dc_kwh == 0.0
        assert tariff._bank_cost_gbp == 0.0
        assert tariff._bank_seeded is False
        assert tariff._saved_today_gbp == 0.0

    def test_negative_or_invalid_ledger_values_are_ignored(self, tmp_path):
        state_path = tmp_path / "tariff-state.json"
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "ledger": {
                        "dc_kwh": -2.0,
                        "cost_gbp": "not a number",
                        "seeded": True,
                    },
                    "savings": {
                        "day": _fixed_test_now().date().isoformat(),
                        "saved_today_gbp": 0.12,
                    },
                }
            )
        )

        tariff = _build_tariff(state_path=state_path)

        assert tariff._bank_dc_kwh == 0.0
        assert tariff._bank_cost_gbp == 0.0
        # The invalid ledger allows the startup SoC seed to run again.
        assert tariff._bank_seeded is False
        # The ledger is bad, but a valid today's saving is still usable.
        assert tariff._saved_today_gbp == pytest.approx(0.12)

    def test_missing_state_file_leaves_defaults(self, tmp_path):
        tariff = _build_tariff(state_path=tmp_path / "absent.json")

        assert tariff._bank_dc_kwh == 0.0
        assert tariff._bank_seeded is False
        assert tariff._saved_today_gbp == 0.0


class TestRateFetchState:
    """The rate cache must be usable before the first successful fetch."""

    def test_complete_rates_check_before_first_fetch(self):
        """A fresh process can check per-date completeness directly.

        ``_last_fetch_date`` is only used to detect a new day; the
        completeness check filters the stored rates by their own date.
        """
        mock_thread = Mock()
        mock_thread.getBatteryChargeLevel = Mock(return_value=75)
        mock_thread.get_state = Mock(return_value={})

        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ), patch(
            'evse_controller.drivers.evse.wallbox.wallbox_thread.WallboxThread.get_instance',
            return_value=mock_thread,
        ):
            tariff = IOctGoWithAgileOutgoingTariff()

        tariff.agile_rates = create_mock_agile_rates()

        assert tariff._last_fetch_date is None
        assert tariff._have_complete_rates_for_date(_fixed_test_now().date()) is True

    def test_rate_fetch_triggers_once_per_fetch_slot(self):
        fixed = _fixed_test_now().replace(
            hour=15, minute=50, second=0, microsecond=0
        )
        clock = [fixed]
        tariff = _build_tariff(now=fixed)
        tariff.set_time_functions(datetime_func=lambda: clock[0])
        tariff.dynamic_export = True
        tariff.dynamic_import = True
        tariff._shadow_enabled = False
        tariff._fetch_rates_async = Mock()
        tariff._fetch_import_rates_async = Mock()

        clock[0] = fixed.replace(hour=16, minute=0)
        tariff.get_control_state(create_test_state(60), 16 * 60)
        tariff.get_control_state(create_test_state(60), 16 * 60)

        assert tariff._fetch_rates_async.call_count == 1
        assert tariff._fetch_import_rates_async.call_count == 1

    def test_fetch_rates_from_api_requests_today_and_tomorrow(
        self, monkeypatch
    ):
        import evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing as module

        tariff = _build_tariff()
        calls = []

        def fake_fetch(region, days, tariff_code=None):
            calls.append((region, list(days)))
            return []

        monkeypatch.setattr(module, "fetch_rates", fake_fetch)

        tariff._fetch_rates_from_api()

        today = _fixed_test_now().date()
        assert calls[0][1] == [today, today + timedelta(days=1)]

    def test_complete_rates_are_checked_per_date(self):
        tariff = _build_tariff()
        today = _fixed_test_now().date()
        tomorrow = today + timedelta(days=1)

        def rates_for(day):
            base = datetime.combine(day, datetime.min.time())
            return [
                {
                    "start": base + timedelta(minutes=30 * index),
                    "end": base + timedelta(minutes=30 * (index + 1)),
                    "rate": 5.0,
                }
                for index in range(48)
            ]

        tariff.agile_rates = rates_for(today) + rates_for(tomorrow)

        assert tariff._have_complete_rates_for_date(today) is True
        assert tariff._have_complete_rates_for_date(tomorrow) is True


class TestEnergySessions:
    """Supplier-requested half-hour windows change the control mode."""

    @staticmethod
    def _fixed(hour, minute=0):
        return _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )

    @staticmethod
    def _set_up_store(tariff, tmp_path):
        store = SessionStore(tmp_path / "sessions.json")
        tariff.session_store = store
        return store

    def test_free_session_charges_at_max(self, agile_tariff, tmp_path):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(EnergySession(FREE_IMPORT, start, start + timedelta(hours=1)))
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        control_state, min_current, max_current, reason = agile_tariff.get_control_state(
            create_test_state(79), 12 * 60
        )

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.CHARGE
        # Explicit max range: the free session must not inherit whatever
        # narrower range the previous mode left behind.
        assert min_current == agile_tariff.MAX_CHARGE_CURRENT
        assert max_current == agile_tariff.MAX_CHARGE_CURRENT
        assert snapshot.mode.startswith("Free energy 12:00–13:00")
        assert "free energy" in reason.lower()
        assert snapshot.current_rate_p == pytest.approx(0.0)

    def test_free_session_respects_the_charge_cap(self, agile_tariff, tmp_path):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(EnergySession(FREE_IMPORT, start, start + timedelta(hours=1)))
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        control_state, _, _, _ = agile_tariff.get_control_state(
            create_test_state(98), 12 * 60
        )

        assert control_state == ControlState.DORMANT
        assert "cap" in agile_tariff._decision_snapshot.mode.lower()

    def test_free_session_sets_the_import_price_to_zero(
        self, agile_tariff, tmp_path
    ):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(EnergySession(FREE_IMPORT, start, start + timedelta(hours=1)))
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        assert agile_tariff._current_import_rate_p(12 * 60) == pytest.approx(0.0)
        # Outside the window the normal peak band applies.
        assert agile_tariff._current_import_rate_p(14 * 60) == pytest.approx(
            config.IMPORT_HIGH
        )

    def test_free_session_books_zero_import_cost(self, agile_tariff, tmp_path):
        """The ledger must agree with the decision, not just the dashboard."""
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(EnergySession(FREE_IMPORT, start, start + timedelta(hours=1)))

        controller = Mock()
        controller.current_grid_power = Power(
            ch1Watts=3456, ch2Watts=3456, voltage=240, soc=50
        )
        agile_tariff.evseController = controller
        agile_tariff.set_time_functions(datetime_func=lambda: start)
        agile_tariff._savings_day = start.date()
        agile_tariff._savings_last_time = start - timedelta(seconds=60)
        agile_tariff._savings_last_baseline_w = 0.0
        agile_tariff._savings_last_evse_w = 0.0
        agile_tariff._ledger_settle_until = None
        agile_tariff._ledger_direction = 1
        agile_tariff._bank_dc_kwh = 0.0
        agile_tariff._bank_cost_gbp = 0.0
        agile_tariff._bank_seeded = True

        agile_tariff._accumulate_daily_savings()

        assert agile_tariff._bank_dc_kwh > 0
        assert agile_tariff._bank_cost_gbp == pytest.approx(0.0)

    def test_free_slot_is_excluded_from_the_export_plan(
        self, agile_tariff, tmp_path
    ):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        # 18:00–19:00 carries the best rate of the day (35p).
        store.add(
            EnergySession(
                FREE_IMPORT, self._fixed(18), self._fixed(19)
            )
        )
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        slot, rate = agile_tariff._get_best_unused_export_slot_rate(24)

        assert slot != 36
        assert slot == 35
        assert rate == pytest.approx(32.0)

    def test_grid_support_exports_at_max_regardless_of_price(
        self, agile_tariff, tmp_path
    ):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(
            EnergySession(GRID_SUPPORT, start, start + timedelta(hours=1))
        )
        agile_tariff.set_time_functions(datetime_func=lambda: start)
        # Even a 0p export price must not stop a support request.
        for rate_data in agile_tariff.agile_rates:
            if rate_data["start"].hour == 12:
                rate_data["rate"] = 0.0

        control_state, _, _, reason = agile_tariff.get_control_state(
            create_test_state(79), 12 * 60
        )

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.DISCHARGE
        assert snapshot.mode.startswith(
            "Save Energy Session (Max Discharge) 12:00–13:00"
        )
        assert "grid support" in snapshot.reason.lower()
        assert "Save Energy Session" in reason
        assert snapshot.discharge_min_a == pytest.approx(
            agile_tariff.MAX_DISCHARGE_CURRENT
        )

    def test_grid_support_stops_at_the_protection_reserve(
        self, agile_tariff, tmp_path
    ):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(
            EnergySession(GRID_SUPPORT, start, start + timedelta(hours=1))
        )
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        control_state, _, _, _ = agile_tariff.get_control_state(
            create_test_state(agile_tariff.BATTERY_PROTECTION_RESERVE_SOC),
            12 * 60,
        )

        assert control_state == ControlState.DORMANT

    def test_sessions_skip_load_follow_configuration(
        self, agile_tariff, tmp_path
    ):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(EnergySession(FREE_IMPORT, start, start + timedelta(hours=1)))
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        controller = Mock()
        controller.use_new_current_calculation = False
        state = create_test_state(79)
        agile_tariff.get_control_state(state, 12 * 60)
        agile_tariff.set_home_demand_levels(controller, state, 12 * 60)

        controller.setChargeCurrentRange.assert_not_called()
        controller.setDischargeCurrentRange.assert_not_called()
        controller.setChargeActivationPower.assert_not_called()

    def test_dashboard_marks_session_slots(self, agile_tariff, tmp_path):
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(
            EnergySession(
                FREE_IMPORT, self._fixed(18), self._fixed(19)
            )
        )
        store.add(
            EnergySession(
                GRID_SUPPORT, self._fixed(20), self._fixed(20, 30)
            )
        )
        store.add(
            EnergySession(
                EV_AWAY, self._fixed(21), self._fixed(21, 30)
            )
        )
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        html = agile_tariff.get_dashboard_html()

        assert "FREE ENERGY SESSION" in html
        assert "SAVE ENERGY SESSION (grid support)" in html
        assert "EV AWAY (excluded from projection)" in html
        assert "box-shadow:inset 0 4px 0 #2563eb;" in html
        assert "box-shadow:inset 0 4px 0 #d97706;" in html
        assert "box-shadow:inset 0 4px 0 #6b7280;" in html
        assert "Free Energy Session" in html  # legend
        assert "EV Away (excluded from 23:30 projection)" in html


class TestBreakEvenExportPriority:
    """Bulk export is preferred when it beats offsetting house load."""

    @staticmethod
    def _set_time(tariff, hour, minute=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        return fixed

    @staticmethod
    def _store(tariff, tmp_path):
        store = SessionStore(tmp_path / "sessions.json")
        tariff.session_store = store
        return store

    def test_break_even_is_the_discharge_efficiency_ratio(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 32.3)
        ratio = (
            agile_tariff.self_use_discharge_efficiency()
            / agile_tariff.export_discharge_efficiency()
        )

        assert ratio == pytest.approx(0.7784, abs=1e-3)
        assert agile_tariff.export_house_break_even_p() == pytest.approx(
            ratio * 32.3
        )
        assert agile_tariff.export_house_break_even_p(30.0) == pytest.approx(
            ratio * 30.0
        )
        assert agile_tariff.export_house_break_even_p() == pytest.approx(
            25.14, abs=0.05
        )

    def test_priority_slots_are_the_rates_above_break_even(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        self._set_time(agile_tariff, 12, 0)

        qualifying = agile_tariff._export_priority_slots(24)

        # 16:30 is 22p (<23.35p), 17:00-19:00 are 28-35p, 19:30 is 20p.
        assert qualifying == {34, 35, 36, 37, 38}

    def test_free_import_slots_are_not_export_priority(
        self, agile_tariff, tmp_path
    ):
        store = self._store(agile_tariff, tmp_path)
        start = self._set_time(agile_tariff, 12, 0)
        store.add(
            EnergySession(
                FREE_IMPORT,
                start.replace(hour=18, minute=0),
                start.replace(hour=19, minute=0),
            )
        )

        qualifying = agile_tariff._export_priority_slots(24)

        assert 36 not in qualifying
        assert 37 not in qualifying
        assert 38 in qualifying

    def test_plan_selects_priority_slots_until_the_floor_is_reached(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        self._set_time(agile_tariff, 17, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 10.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.0

        # 17:00 starts at 90% and the 60% bulk floor gives a 30% export
        # budget.  Three 10% priority exports fit (highest price first):
        # 35 (32p), 36 (35p) and 37 (30p), ending at 60%.  House coverage may
        # then spend down to the 55% buffer, but exports may not.
        plan = agile_tariff.calculate_export_plan(90)

        assert plan == [35, 36, 37]
        assert agile_tariff._minimum_projected_soc(
            90, 34, slot_actions=agile_tariff._planned_slot_actions
        ) >= 55.0 - 1e-9
        # The remaining priority slot (34, 28p) and 38 are not exported:
        # they would cross the bulk floor.  They may be covered
        # conservatively only while above the buffer.
        assert agile_tariff._planned_slot_actions.get(34) != "export"
        assert agile_tariff._planned_slot_actions.get(38) != "export"

    def test_shortfall_reserves_the_pack_for_a_planned_priority_export(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        self._set_time(agile_tariff, 12, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 8.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.0
        # Pin a committed plan and a shortfall projection.  With the bulk
        # floor above the buffer, a freshly planned export normally keeps the
        # running minimum at or above the bulk floor; this branch protects a
        # plan committed earlier when a later projection turns short.
        agile_tariff._last_plan_slot = 24
        agile_tariff._prev_battery_level = 77
        agile_tariff._planned_export_slots = [35]
        agile_tariff._plan_cache = [35]
        agile_tariff._planned_slot_actions = {35: "export"}
        agile_tariff._projected_soc_at_2330 = 54
        agile_tariff._energy_shortfall = True
        agile_tariff._discharge_policy = "idle"
        state = create_test_state(77)

        control_state, _, _, _ = agile_tariff.get_control_state(
            state, 12 * 60
        )

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.LOAD_FOLLOW_BIDIRECTIONAL
        assert snapshot.decision_tier == "export_reserve"
        assert snapshot.discharge_min_a == 0
        assert snapshot.discharge_max_a == 0
        assert "buffer floor" in snapshot.reason
        assert "holding for" in snapshot.reason
        assert agile_tariff._planned_export_slots
        assert all(
            slot in agile_tariff._export_priority_slots(24)
            for slot in agile_tariff._planned_export_slots
        )

        # The load-follow range must match the decision: no discharge at all,
        # while surplus solar may still charge.
        controller = Mock()
        controller.use_new_current_calculation = False
        agile_tariff.set_home_demand_levels(controller, state, 12 * 60)

        controller.setDischargeCurrentRange.assert_called_with(0, 0)
        controller.setDischargeActivationPower.assert_called_with(
            agile_tariff.NEVER_DISCHARGE_ACTIVATION_W
        )
        controller.setChargeCurrentRange.assert_called_with(
            3, agile_tariff.MAX_CHARGE_CURRENT
        )

    def test_planned_aggressive_slot_executes_in_the_aggressive_band(
        self, agile_tariff, monkeypatch
    ):
        """A planned aggressive slot uses its stored gate when the band allows."""
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 11, 0)
        TestDecisionSnapshot._pin_plan(
            agile_tariff, 22, 79, shortfall=False
        )
        agile_tariff._planned_slot_actions = {22: "aggressive"}
        # The live gate is the house load that repays the pack; the planned
        # aggressive slot must use it rather than starting at any import.
        monkeypatch.setattr(
            agile_tariff,
            "_current_discharge_activation_w",
            lambda *args, **kwargs: 275,
        )
        state = create_test_state(79)

        agile_tariff.get_control_state(state, 11 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert snapshot.discharge_aggressive is True
        assert "aggressive discharge" in snapshot.mode
        assert snapshot.discharge_activation_w == 275

        controller = Mock()
        controller.use_new_current_calculation = False
        agile_tariff.set_home_demand_levels(controller, state, 11 * 60)

        controller.setDischargeActivationPower.assert_called_with(275)
        controller.setDischargeCurrentBias.assert_called_with(
            agile_tariff.AGGRESSIVE_DISCHARGE_BIAS_A
        )
        controller.setDischargeCurrentRange.assert_called_with(
            3, agile_tariff.MAX_DISCHARGE_CURRENT
        )

    def test_planned_aggressive_slot_executes_in_the_buffer_zone(
        self, agile_tariff, monkeypatch
    ):
        """The buffer allows either bias, so a planned aggressive slot runs."""
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 11, 0)
        TestDecisionSnapshot._pin_plan(
            agile_tariff, 22, 57, shortfall=True
        )
        agile_tariff._planned_slot_actions = {22: "aggressive"}
        monkeypatch.setattr(
            agile_tariff,
            "_current_discharge_activation_w",
            lambda *args, **kwargs: 275,
        )
        state = create_test_state(57)

        agile_tariff.get_control_state(state, 11 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert snapshot.discharge_aggressive is True
        assert "aggressive discharge" in snapshot.mode
        assert snapshot.discharge_activation_w == 275

    def test_planned_aggressive_slot_yields_at_the_idle_floor(
        self, agile_tariff, monkeypatch
    ):
        """An aggressive plan action must not override the idle floor."""
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 11, 0)
        TestDecisionSnapshot._pin_plan(
            agile_tariff, 22, 54, shortfall=True, house_floor=True
        )
        agile_tariff._planned_slot_actions = {22: "aggressive"}
        monkeypatch.setattr(
            agile_tariff,
            "_current_discharge_activation_w",
            lambda *args, **kwargs: 720,
        )
        state = create_test_state(54)

        agile_tariff.get_control_state(state, 11 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert snapshot.discharge_aggressive is False
        assert snapshot.discharge_min_a == 0
        assert snapshot.discharge_max_a == 0

    def test_dashboard_names_the_reserved_priority_plan(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        self._set_time(agile_tariff, 12, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 8.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.0
        # Pin the committed plan; the shortfall branch protects it.
        agile_tariff._last_plan_slot = 24
        agile_tariff._prev_battery_level = 77
        agile_tariff._planned_export_slots = [34]
        agile_tariff._plan_cache = [34]
        agile_tariff._planned_slot_actions = {34: "export"}
        agile_tariff._projected_soc_at_2330 = 54
        agile_tariff._energy_shortfall = True
        agile_tariff._discharge_policy = "idle"

        agile_tariff.get_control_state(create_test_state(77), 12 * 60)
        html = agile_tariff.get_dashboard_html()

        assert "Export plan: none planned" not in html
        assert "Export plan: 17:00" in html


class TestStageOneExportBudget:
    """Stage 1 cherry-picks exports and spends the rest on house load."""

    @staticmethod
    def _set_time(tariff, hour, minute=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        return fixed

    @staticmethod
    def _set_rates(tariff, prices, default=8.0):
        """Replace the mock day with a slot -> export-price map."""
        base = _fixed_test_now().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        tariff.agile_rates = []
        for slot in range(48):
            start = base + timedelta(minutes=30 * slot)
            tariff.agile_rates.append(
                {
                    "start": start,
                    "end": start + timedelta(minutes=30),
                    "rate": float(prices.get(slot, default)),
                }
            )

    def test_high_value_exports_stop_at_the_bulk_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        self._set_time(agile_tariff, 9, 0)  # slot 18, 29 slots to 23:30
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 4.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.1

        # Twelve slots beat the 23.4p house-offset break-even, prices 26-37p.
        priority = [20, 22, 24, 26, 28, 30, 32, 34, 36, 38, 40, 42]
        prices = {
            slot: 26.0 + index for index, slot in enumerate(priority)
        }
        self._set_rates(agile_tariff, prices)

        plan = agile_tariff.calculate_export_plan(79)

        # 79% - 50% = 29% of export budget; at 4% per export seven priority
        # slots fit and the eighth would cross the bulk floor.
        assert len(plan) == 7
        assert set(plan) <= set(priority)
        assert plan == sorted(
            sorted(priority, key=lambda slot: prices[slot], reverse=True)[:7]
        )

        actions = agile_tariff._planned_slot_actions
        minimum = agile_tariff._minimum_projected_soc(
            79, 18, slot_actions=actions
        )
        # Exports stop at 50%; conservative house coverage may then spend
        # down to the 45% buffer.
        assert minimum == pytest.approx(45.5)

        aggressive = [
            slot for slot, action in actions.items()
            if action == "aggressive"
        ]
        conservative = [
            slot for slot, action in actions.items()
            if action == "conservative"
        ]
        assert aggressive == []
        assert conservative
        assert agile_tariff._discharge_policy == "buffer"

    def test_aggressive_plan_is_empty_when_exports_max_out_below_the_target(
        self, agile_tariff, monkeypatch
    ):
        """Exports get first claim; house coverage then uses the buffer.

        This is the 16 A / 4%-per-slot case: five high-value exports fit down
        to the 50% bulk floor, and the remaining slots may cover the house
        conservatively down to the 45% buffer, but no aggressive slot is
        added below the export budget.
        """
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        self._set_time(agile_tariff, 14, 0)  # slot 28
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 4.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.1

        # 15:00 and 15:30 are the lowest-priced qualifying slots; 16:00-19:30
        # are the higher-value planned exports.  23p ordinary slots are
        # profitable but below the house-offset break-even.
        priority = {30: 26.0, 31: 26.0}
        priority.update(
            {slot: 30.0 + (slot - 32) for slot in range(32, 40)}
        )
        prices = dict(priority)
        prices.update({40: 23.0, 41: 23.0})
        self._set_rates(agile_tariff, prices)

        plan = agile_tariff.calculate_export_plan(70)

        # Five 4% exports fit above the 50% bulk floor.
        assert plan == [35, 36, 37, 38, 39]
        assert 30 not in plan
        assert 31 not in plan

        actions = agile_tariff._planned_slot_actions
        assert actions[30] != "aggressive"
        assert actions[31] != "aggressive"
        assert all(
            action != "aggressive" for action in actions.values()
        )
        assert any(
            action == "conservative" for action in actions.values()
        )
        assert agile_tariff._minimum_projected_soc(
            70, 28, slot_actions=actions
        ) == pytest.approx(45.6)
        assert agile_tariff._discharge_policy == "buffer"

    def test_aggressive_slots_below_the_planned_export_are_rejected(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        self._set_time(agile_tariff, 9, 0)
        # A large export loss leaves headroom above the 50% aggressive target
        # after the one full export that fits.
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 20.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.1
        monkeypatch.setattr(
            agile_tariff,
            "_conservative_slot_soc_loss",
            lambda slot, fallback=None: 0.0,
        )
        monkeypatch.setattr(
            agile_tariff, "_conservative_would_activate", lambda slot: False
        )

        prices = {42: 37.0, 40: 36.0, 38: 35.0}
        self._set_rates(agile_tariff, prices)

        plan = agile_tariff.calculate_export_plan(79)

        aggressive = sorted(
            slot
            for slot, action in agile_tariff._planned_slot_actions.items()
            if action == "aggressive"
        )
        # 42 is the only full export that fits.  The lower-priced slots would
        # spend the same stored energy for less than the planned export, so
        # the future-aware gate rejects them.
        assert plan == [42]
        assert aggressive == []
        assert agile_tariff._planned_slot_actions[42] == "export"

    def test_aggressive_cost_sits_between_conservative_and_bulk_export(
        self, agile_tariff
    ):
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.1
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 4.0

        conservative = agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
        aggressive = agile_tariff._aggressive_slot_soc_loss_percent()
        export = agile_tariff._export_slot_soc_loss_percent()

        assert conservative < aggressive < export
        assert agile_tariff._aggressive_extra_soc_loss_percent() == (
            pytest.approx(aggressive - conservative)
        )
        assert agile_tariff._aggressive_export_kwh() > 0

    def test_aggressive_gate_shows_the_break_even_house_load(
        self, agile_tariff, monkeypatch
    ):
        """The gate is the load at which the forced output repays the pack."""
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        self._set_time(agile_tariff, 11, 0)
        agile_tariff._bank_dc_kwh = 10.0
        agile_tariff._bank_cost_gbp = 1.0  # 10p/kWh DC
        self._set_rates(agile_tariff, {22: 5.0}, default=5.0)

        gate = agile_tariff._aggressive_slot_gate(22)

        assert 0 < gate["activation_w"] < 720
        assert gate["hurdle_p"] > 5.0
        assert "starts at" in gate["note"]

        # Free stored energy and a high current export price clear the
        # hurdle, so any import is enough to start.  No future slot is set,
        # so the current price is not competing with a better alternative.
        agile_tariff._bank_dc_kwh = 1.0
        agile_tariff._bank_cost_gbp = 0.0
        self._set_rates(agile_tariff, {22: 27.0}, default=0.0)

        gate = agile_tariff._aggressive_slot_gate(22)

        assert gate["activation_w"] == 0
        assert "starts on any import" in gate["note"]

    def test_aggressive_plan_skips_slots_that_cannot_repay_stored_energy(
        self, agile_tariff, monkeypatch
    ):
        """A gate of NEVER must fall back to conservative/idle, not promise."""
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        self._set_time(agile_tariff, 9, 0)
        # Leave headroom above the 50% target so the aggressive phase really
        # considers these slots; the gate, not the budget, must reject them.
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 20.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.1
        monkeypatch.setattr(
            agile_tariff,
            "_conservative_slot_soc_loss",
            lambda slot, fallback=None: 0.0,
        )
        monkeypatch.setattr(
            agile_tariff, "_conservative_would_activate", lambda slot: False
        )
        # 50p/kWh DC is above the peak import price even after discharge
        # losses, so the 3 A minimum can never repay the pack.
        agile_tariff._bank_dc_kwh = 1.0
        agile_tariff._bank_cost_gbp = 0.5

        priority = [38, 40, 42]
        prices = {42: 37.0, 40: 36.0, 38: 35.0}
        self._set_rates(agile_tariff, prices)

        plan = agile_tariff.calculate_export_plan(79)

        actions = agile_tariff._planned_slot_actions
        assert plan == [42]
        assert agile_tariff._aggressive_slot_gates == {}
        assert all(action != "aggressive" for action in actions.values())

    def test_plan_explanation_marks_aggressive_slots(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        self._set_time(agile_tariff, 9, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 50.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.1
        monkeypatch.setattr(
            agile_tariff,
            "_conservative_slot_soc_loss",
            lambda slot, fallback=None: 0.0,
        )
        monkeypatch.setattr(
            agile_tariff, "_conservative_would_activate", lambda slot: False
        )

        priority = [38, 40, 42]
        prices = {42: 37.0, 40: 36.0, 38: 35.0}
        self._set_rates(agile_tariff, prices)

        agile_tariff.get_control_state(create_test_state(60), 9 * 60)
        explanation = agile_tariff.get_decision_explanation()
        plan = explanation["plan"]

        assert plan["planned_slots"] == []
        assert plan["aggressive_slots"] == [42]
        aggressive_rows = [
            row for row in plan["rows"] if row["kind"] == "aggressive"
        ]
        assert [row["slot"] for row in aggressive_rows] == [42]
        assert all(row["status"] == "aggressive" for row in aggressive_rows)
        assert all(row["revenue_gbp"] for row in aggressive_rows)
        # The plan is conditional: every aggressive row carries the live
        # house-load gate and the stored-energy hurdle, and the reason says
        # the slot only runs if the load reaches that gate.
        for row in aggressive_rows:
            assert row["aggressive_activation_w"] is not None
            assert row["aggressive_hurdle_p"] is not None
            assert (
                "starts only when the house imports"
                in row["reason"]
                or "starts on any grid import" in row["reason"]
            )
        assert set(plan["aggressive_activation_w"]) == {42}
        assert set(plan["aggressive_hurdle_p"]) == {42}
        assert plan["aggressive_conditional"] is True
        assert plan["selected_revenue_gbp"] == pytest.approx(
            sum(
                row["revenue_gbp"] or 0.0
                for row in plan["rows"]
                if row["planned"] or row["kind"] == "aggressive"
            )
        )
        assert "aggressive" in plan["diagnosis"].lower()
        assert {
            row["slot"]
            for row in plan["options"]
            if row["kind"] == "aggressive"
        } == {42}

        html = agile_tariff.get_dashboard_html()
        assert "Aggressive plan: 1 conditional slot(s)" in html

    def test_ordinary_exports_stop_at_the_bulk_target(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        self._set_time(agile_tariff, 12, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 4.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.1
        # The house is forecast below the conservative activation point, so
        # conservative coverage does not consume the surplus headroom.
        monkeypatch.setattr(
            agile_tariff,
            "_conservative_slot_soc_loss",
            lambda slot, fallback=None: 0.0,
        )
        monkeypatch.setattr(
            agile_tariff, "_conservative_would_activate", lambda slot: False
        )

        # Five high-value slots, plus many 23p slots that are profitable but
        # below the 23.4p house-offset break-even.
        prices = {slot: 23.0 for slot in range(24, 47)}
        for slot, rate in zip((34, 35, 36, 37, 38), (28, 32, 35, 30, 25)):
            prices[slot] = float(rate)
        self._set_rates(agile_tariff, prices)

        plan = agile_tariff.calculate_export_plan(100)

        priority = {34, 35, 36, 37, 38}
        ordinary = [slot for slot in plan if slot not in priority]
        assert set(plan) & priority == priority
        assert ordinary
        # The ordinary slots may only use headroom above the 50% bulk target.
        exports_only = {
            slot: "export" for slot in plan
        }
        assert agile_tariff._minimum_projected_soc(
            100, 24, slot_actions=exports_only
        ) >= 50.0 - 1e-9
        # Conservative coverage stops at the 45% house floor, never below it.
        assert agile_tariff._minimum_projected_soc(
            100, 24, slot_actions=agile_tariff._planned_slot_actions
        ) >= 45.0 - 1e-9


class TestFourBandDischargePolicy:
    """The house-load mode follows the projected 23:30 SoC."""

    def test_aggressive_at_or_above_the_bulk_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)

        assert agile_tariff._apply_discharge_policy(70) == "aggressive"
        assert agile_tariff._apply_discharge_policy(60) == "aggressive"
        assert agile_tariff._apply_discharge_policy(59.9) == "buffer"
        assert agile_tariff._energy_shortfall is True
        assert agile_tariff._discharge_inhibited is False
        assert agile_tariff._house_discharge_inhibited is False

    def test_buffer_between_the_buffer_and_bulk_floors(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)

        assert agile_tariff._apply_discharge_policy(57) == "buffer"
        assert agile_tariff._energy_shortfall is True
        assert agile_tariff._discharge_inhibited is False
        assert agile_tariff._house_discharge_inhibited is False

    def test_idle_below_the_buffer_floor(self, agile_tariff, monkeypatch):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)

        assert agile_tariff._apply_discharge_policy(54) == "idle"
        assert agile_tariff._energy_shortfall is True
        assert agile_tariff._discharge_inhibited is False
        assert agile_tariff._house_discharge_inhibited is True

    def test_inhibited_below_the_hard_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)

        assert agile_tariff._apply_discharge_policy(20) == "inhibited"
        assert agile_tariff._energy_shortfall is True
        assert agile_tariff._discharge_inhibited is True

    def test_hard_floor_wins_over_the_buffer(self, agile_tariff, monkeypatch):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 65)

        assert agile_tariff._apply_discharge_policy(60) == "inhibited"

    def test_hard_floor_cannot_go_below_the_physical_reserve(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 10)

        assert agile_tariff.hard_floor_soc() == 25

    def test_projection_uses_the_export_loss_for_planned_slots(
        self, agile_tariff
    ):
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 5.0
        baseline = agile_tariff._project_soc_at_2330(77, 24)
        with_export = agile_tariff._project_soc_at_2330(
            77, 24, export_slots={36}
        )

        assert baseline == pytest.approx(54.0)
        assert with_export == pytest.approx(
            baseline
            - (5.0 - agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT)
        )

    def test_inhibited_discharge_closes_the_range_and_keeps_charging(
        self, agile_tariff
    ):
        controller = Mock()
        controller.use_new_current_calculation = False
        agile_tariff._energy_shortfall = True
        agile_tariff._discharge_inhibited = True

        agile_tariff.set_home_demand_levels(
            controller, create_test_state(80), 12 * 60
        )

        controller.setDischargeCurrentRange.assert_called_with(0, 0)
        controller.setChargeCurrentRange.assert_called_with(
            3, agile_tariff.MAX_CHARGE_CURRENT
        )

    def test_plan_landing_exactly_on_the_buffer_floor_is_buffer(
        self, agile_tariff, monkeypatch
    ):
        """Floating-point noise must not turn a floor-level plan into Idle."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)

        assert agile_tariff._apply_discharge_policy(45.0) == "buffer"
        assert (
            agile_tariff._apply_discharge_policy(45.0 - 1e-12)
            == "buffer"
        )
        assert agile_tariff._apply_discharge_policy(44.9) == "idle"

    def test_plan_landing_exactly_on_the_hard_floor_is_idle(
        self, agile_tariff, monkeypatch
    ):
        """The hard floor allows committed exports but no house load."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)

        assert agile_tariff._apply_discharge_policy(40.0) == "idle"
        assert agile_tariff._apply_discharge_policy(39.9) == "inhibited"


class TestAbsoluteMinimumSocControl:
    """The configured floor applies to house load and grid support."""

    @staticmethod
    def _fixed(hour, minute=0):
        return _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )

    @staticmethod
    def _set_up_store(tariff, tmp_path):
        store = SessionStore(tmp_path / "sessions.json")
        tariff.session_store = store
        return store

    def test_grid_support_exports_just_above_the_configured_floor(
        self, agile_tariff, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(
            EnergySession(GRID_SUPPORT, start, start + timedelta(hours=1))
        )
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        control_state, _, _, _ = agile_tariff.get_control_state(
            create_test_state(45), 12 * 60
        )

        assert control_state == ControlState.DISCHARGE

    def test_grid_support_stops_at_the_configured_floor(
        self, agile_tariff, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        store = self._set_up_store(agile_tariff, tmp_path)
        start = self._fixed(12)
        store.add(
            EnergySession(GRID_SUPPORT, start, start + timedelta(hours=1))
        )
        agile_tariff.set_time_functions(datetime_func=lambda: start)

        control_state, _, _, _ = agile_tariff.get_control_state(
            create_test_state(40), 12 * 60
        )

        assert control_state == ControlState.DORMANT
        assert (
            agile_tariff._decision_snapshot.decision_tier == "absolute_floor"
        )

    def test_export_priority_explanation_names_the_break_even(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        TestDecisionSnapshot._set_time(agile_tariff, 18, 0)
        TestDecisionSnapshot._pin_plan(agile_tariff, 36, 80)
        agile_tariff._planned_export_slots = [36]
        agile_tariff._plan_cache = [36]

        agile_tariff.get_control_state(create_test_state(80), 18 * 60)
        explanation = agile_tariff.get_decision_explanation()

        labels = [row["label"] for row in explanation["state"]]
        text = " ".join(
            [explanation["answer"]["heading"]]
            + [step["calculation"] for step in explanation["steps"]]
            + [step["result"] for step in explanation["steps"]]
        )
        assert "House-offset break-even" in labels
        assert explanation["answer"]["heading"] == (
            "Export beats offsetting the house"
        )
        assert "Break-even" in text
        assert "23.4p" in text

    def test_absolute_floor_explanation_stops_discharge(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        TestDecisionSnapshot._set_time(agile_tariff, 12, 0)
        # No pinned plan: with ordinary slots idle the running minimum is the
        # current 30%, already below the configured 40% absolute floor.
        agile_tariff.get_control_state(create_test_state(30), 12 * 60)
        explanation = agile_tariff.get_decision_explanation()

        labels = [row["label"] for row in explanation["state"]]
        assert explanation["answer"]["heading"] == "Hold at the hard floor"
        assert "Hard protection floor" in labels
        assert "Bulk floor" in labels
        assert "Buffer floor" in labels
        assert explanation["answer"]["discharge"]["headline"] == (
            "Do not discharge"
        )

    def test_absolute_floor_message_names_the_solar_charge_floor(
        self, agile_tariff, monkeypatch
    ):
        """Idle at the floor still has to say how solar is harvested."""
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        TestDecisionSnapshot._set_time(agile_tariff, 12, 0)

        agile_tariff.get_control_state(create_test_state(40), 12 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert snapshot.decision_tier == "absolute_floor"
        assert snapshot.charge_min_a == pytest.approx(3.0)
        assert snapshot.charge_max_a == pytest.approx(
            agile_tariff.MAX_CHARGE_CURRENT
        )
        assert snapshot.charge_activation_w == pytest.approx(720.0)
        assert (
            "surplus solar still charges at ≥3 A (≈720 W)"
            in snapshot.reason
        )

        html = agile_tariff.get_dashboard_html()
        assert "solar ≥3 A (≈720 W)" in html

        explanation = agile_tariff.get_decision_explanation()
        assert explanation["answer"]["charge"]["headline"] == (
            "Charge from surplus solar at ≥3 A (≈720 W)"
        )
        assert any(
            "surplus solar" in step["title"].lower()
            for step in explanation["steps"]
        )

    def test_absolute_floor_uses_the_break_even_harvest_current(
        self, agile_tariff, monkeypatch
    ):
        """3 A is not automatic: the floor follows the export price."""
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        TestDecisionSnapshot._set_time(agile_tariff, 12, 0)
        # 18p at the current slot makes 3 A solar storage uneconomic; the
        # measured efficiency curve only clears it from 8 A.
        TestStageOneExportBudget._set_rates(
            agile_tariff, {24: 18.0}, default=5.0
        )
        controller = Mock()
        controller.use_new_current_calculation = False
        state = create_test_state(40)

        agile_tariff.get_control_state(state, 12 * 60)
        snapshot = agile_tariff._decision_snapshot

        assert snapshot.charge_min_a == pytest.approx(8.0)
        assert snapshot.charge_activation_w == pytest.approx(8 * 240)
        agile_tariff.set_home_demand_levels(controller, state, 12 * 60)
        controller.setChargeCurrentRange.assert_called_with(
            8.0, agile_tariff.MAX_CHARGE_CURRENT
        )
        controller.setChargeActivationPower.assert_called_with(8 * 240)

    def test_absolute_floor_sells_surplus_when_export_is_worth_more(
        self, agile_tariff, monkeypatch
    ):
        """No measured current clears a very high export price."""
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)
        TestDecisionSnapshot._set_time(agile_tariff, 12, 0)
        TestStageOneExportBudget._set_rates(
            agile_tariff, {24: 19.9}, default=5.0
        )
        controller = Mock()
        controller.use_new_current_calculation = False
        state = create_test_state(40)

        agile_tariff.get_control_state(state, 12 * 60)
        snapshot = agile_tariff._decision_snapshot

        assert snapshot.charge_min_a == pytest.approx(0.0)
        assert snapshot.charge_activation_w == pytest.approx(0.0)
        assert "surplus solar is worth more exported now" in snapshot.reason
        agile_tariff.set_home_demand_levels(controller, state, 12 * 60)
        controller.setChargeCurrentRange.assert_called_with(0.0, 0.0)
        controller.setChargeActivationPower.assert_called_with(0.0)


class TestPlanExplanation:
    """The explanation page shows the projection and every export option."""

    @staticmethod
    def _set_time(tariff, hour, minute=0):
        return TestDecisionSnapshot._set_time(tariff, hour, minute)

    def test_plan_rows_match_the_projection_and_mark_the_selected_slots(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 60)
        self._set_time(agile_tariff, 17, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 10.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.0

        agile_tariff.get_control_state(create_test_state(90), 17 * 60)
        explanation = agile_tariff.get_decision_explanation()
        plan = explanation["plan"]

        assert plan["current_soc"] == pytest.approx(90.0)
        # The stage-1 baseline is the day with no discretionary house load.
        assert plan["baseline_projection"] == pytest.approx(90.0)
        assert plan["priority_headroom_soc"] == pytest.approx(30.0)
        assert plan["headroom_soc"] == pytest.approx(30.0)
        assert plan["planned_slots"] == [35, 36, 37]
        assert plan["skipped_qualifying_slots"] == []
        assert plan["plan_projection"] == pytest.approx(
            plan["rows"][-1]["projected_soc_after"]
        )

        planned_rows = [row for row in plan["rows"] if row["planned"]]
        assert [row["slot"] for row in planned_rows] == [35, 36, 37]
        assert all(row["status"] == "planned" for row in planned_rows)
        assert all(row["status_class"] == "status-planned" for row in planned_rows)
        assert all(
            "break-even" in row["reason"] for row in planned_rows
        )
        assert plan["selected_revenue_gbp"] == pytest.approx(
            sum(row["revenue_gbp"] for row in planned_rows)
        )

        # The options table is ranked by price, and the selected slots carry
        # their planned status into it.
        option_prices = [row["export_price_p"] for row in plan["options"]]
        assert option_prices == sorted(option_prices, reverse=True)
        assert {
            row["slot"] for row in plan["options"] if row["planned"]
        } == {35, 36, 37}

        # 34 and 38 are used for conservative house coverage, which is
        # allowed down to the buffer floor rather than skipped.
        html = agile_tariff.get_dashboard_html()
        assert "buffer floor" in html
        # Idle plan rows mean "no discharge", not "no solar".  The charge floor
        # is price-dependent, so the note must not imply a fixed 3 A.
        assert "Idle rows stop battery discharge, not solar charging" in (
            plan["diagnosis"]
        )

    def test_empty_plan_explains_that_the_floor_blocked_qualifying_slots(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 25)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 25)
        self._set_time(agile_tariff, 12, 0)

        agile_tariff.get_control_state(create_test_state(25), 12 * 60)
        explanation = agile_tariff.get_decision_explanation()
        plan = explanation["plan"]

        # With ordinary slots idle, 25% is already at the hard floor.
        # Even the high-value afternoon peak cannot be committed without
        # breaching the hard floor.
        assert plan["planned_slots"] == []
        assert plan["headroom_soc"] == pytest.approx(0.0)
        assert plan["priority_headroom_soc"] == pytest.approx(0.0)
        assert plan["skipped_qualifying_slots"] == [34, 35, 36, 37, 38]
        assert "No export is planned" in plan["diagnosis"]
        assert "bulk floor" in plan["diagnosis"]
        assert "5 slot(s) beat" in plan["diagnosis"]

        skipped_rows = [
            row for row in plan["rows"] if row["status"] == "skipped"
        ]
        assert len(skipped_rows) == 5
        assert all(row["qualifies"] for row in skipped_rows)
        assert all("no headroom" in row["reason"] for row in skipped_rows)

        # The options list still shows them, ranked best price first, so the
        # user can see the trade-off rather than an unexplained empty plan.
        assert plan["options"][0]["slot"] == 36
        assert {
            row["slot"] for row in plan["options"] if row["qualifies"]
        } == {34, 35, 36, 37, 38}

        html = agile_tariff.get_dashboard_html()
        assert "break-even, but" in html
        assert "25% hard floor" in html

    def test_session_slots_are_named_and_excluded_from_export_options(
        self, agile_tariff, tmp_path
    ):
        start = self._set_time(agile_tariff, 12, 0)
        store = SessionStore(tmp_path / "sessions.json")
        agile_tariff.session_store = store
        store.add(
            EnergySession(
                FREE_IMPORT,
                start.replace(hour=14, minute=0),
                start.replace(hour=15, minute=0),
            )
        )
        store.add(
            EnergySession(
                GRID_SUPPORT,
                start.replace(hour=20, minute=0),
                start.replace(hour=20, minute=30),
            )
        )
        store.add(
            EnergySession(
                EV_AWAY,
                start.replace(hour=21, minute=0),
                start.replace(hour=21, minute=30),
            )
        )

        agile_tariff.get_control_state(create_test_state(50), 12 * 60)
        explanation = agile_tariff.get_decision_explanation()
        rows = {row["slot"]: row for row in explanation["plan"]["rows"]}

        assert rows[28]["kind"] == "free_import"
        assert rows[28]["status"] == "free_import"
        assert "charges at full rate" in rows[28]["reason"]
        assert rows[40]["kind"] == "grid_support"
        assert "already exports at maximum" in rows[40]["reason"]
        assert rows[42]["kind"] == "away"
        assert "not an export target" in rows[42]["reason"]

        option_slots = {
            row["slot"] for row in explanation["plan"]["options"]
        }
        assert not ({28, 29, 40, 42} & option_slots)

    def test_decision_template_renders_the_plan_and_options(
        self, agile_tariff, monkeypatch
    ):
        from pathlib import Path

        from flask import Flask

        monkeypatch.setattr(config, "IMPORT_HIGH", 30.0)
        self._set_time(agile_tariff, 17, 0)
        agile_tariff.EXPORT_SLOT_SOC_LOSS_PERCENT = 10.0
        agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.0
        agile_tariff.get_control_state(create_test_state(92), 17 * 60)
        explanation = agile_tariff.get_decision_explanation()

        templates = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "evse_controller"
            / "templates"
        )
        app = Flask(
            __name__,
            template_folder=str(templates),
            static_folder=str(templates.parent / "static"),
        )
        app.config.update(TESTING=True)

        @app.route("/")
        def index():
            return "dashboard"

        @app.route("/sessions")
        def sessions_page():
            return "sessions"

        @app.route("/config")
        def config_page():
            return "config"

        @app.route("/decision")
        def decision_page():
            from flask import render_template

            return render_template("decision.html", **explanation)

        html = app.test_client().get("/decision").get_data(as_text=True)

        assert "The rest of today: SoC projection and export plan" in html
        assert "Export options, best price first" in html
        assert "23:30 with plan" in html
        assert "PLANNED" in html
        assert "House break-even" in html


class TestLoadProfileForecast:
    """The planner uses the rolling house-load profile when it exists."""

    @staticmethod
    def _expected_loss(tariff, load_w: float, aggressive: bool) -> float:
        volts = 240.0
        min_current = max(1.0, float(tariff.MIN_DISCHARGE_CURRENT))
        max_current = max(
            min_current, float(config.WALLBOX_MAX_DISCHARGE_CURRENT)
        )
        bias = (
            tariff.AGGRESSIVE_DISCHARGE_BIAS_A
            if aggressive
            else tariff.CONSERVATIVE_DISCHARGE_BIAS_A
        )
        current = float(
            round(max(min_current, min(load_w / volts + bias, max_current)))
        )
        current = max(min_current, min(current, max_current))
        efficiency = tariff.EFFICIENCY_MODEL.discharge_efficiency(current)
        return (
            current * volts / max(efficiency, 1e-6) / 1000.0
            * 0.5
            / tariff.SOC_CAPACITY_KWH
            * 100.0
        )

    def test_conservative_loss_uses_the_p90_forecast(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(
            agile_tariff,
            "_profile_stats",
            lambda slot: SlotLoad(1200.0, 2400.0, 14, 1800.0),
        )

        loss = agile_tariff._conservative_slot_soc_loss(0)

        assert loss == pytest.approx(
            self._expected_loss(agile_tariff, 2400.0, aggressive=False)
        )
        assert loss > agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT

    def test_aggressive_loss_uses_the_median_forecast(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(
            agile_tariff,
            "_profile_stats",
            lambda slot: SlotLoad(1200.0, 2400.0, 14, 1800.0),
        )

        loss = agile_tariff._aggressive_slot_soc_loss(0)

        assert loss == pytest.approx(
            self._expected_loss(agile_tariff, 1200.0, aggressive=True)
        )
        assert loss > agile_tariff._aggressive_slot_soc_loss_percent()

    def test_conservative_does_not_start_below_the_minimum_output(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(
            agile_tariff,
            "_profile_stats",
            lambda slot: SlotLoad(300.0, 400.0, 14, 1800.0),
        )

        assert agile_tariff._conservative_slot_soc_loss(0) == 0.0

    def test_forecast_absent_falls_back_to_the_configured_loss(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(
            agile_tariff, "_profile_stats", lambda slot: None
        )

        assert agile_tariff._conservative_slot_soc_loss(0) == pytest.approx(
            agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT
        )
        assert agile_tariff._aggressive_slot_soc_loss(0) == pytest.approx(
            agile_tariff._aggressive_slot_soc_loss_percent()
        )


class TestLoadProfileForecastHierarchy:
    """Conservative coverage outranks surplus and aggressive use."""

    def test_conservative_activation_uses_the_p90_forecast(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(
            agile_tariff,
            "_profile_stats",
            lambda slot: SlotLoad(300.0, 1200.0, 14, 1800.0),
        )
        assert agile_tariff._conservative_would_activate(0) is True

        monkeypatch.setattr(
            agile_tariff,
            "_profile_stats",
            lambda slot: SlotLoad(200.0, 400.0, 14, 1800.0),
        )
        assert agile_tariff._conservative_would_activate(0) is False

    def test_conservative_activation_defaults_to_true_without_a_forecast(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(
            agile_tariff, "_profile_stats", lambda slot: None
        )
        assert agile_tariff._conservative_would_activate(0) is True


class TestExportFloors:
    """Planned exports stop at the bulk floor, not the hard floor."""

    def test_priority_export_stops_at_the_bulk_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 35)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 40)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 18, 0)
        TestDecisionSnapshot._pin_plan(agile_tariff, 36, 40)
        agile_tariff._planned_export_slots = [36]
        agile_tariff._plan_cache = [36]
        agile_tariff._planned_slot_actions = {36: "export"}

        agile_tariff.get_control_state(create_test_state(40), 18 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert snapshot.decision_tier != "export_priority"
        assert not snapshot.mode.startswith("Max discharge")

    def test_priority_export_runs_above_the_bulk_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 35)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 40)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 18, 0)
        TestDecisionSnapshot._pin_plan(agile_tariff, 36, 41)
        agile_tariff._planned_export_slots = [36]
        agile_tariff._plan_cache = [36]
        agile_tariff._planned_slot_actions = {36: "export"}

        control_state, _, _, _ = agile_tariff.get_control_state(
            create_test_state(41), 18 * 60
        )

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.DISCHARGE
        assert snapshot.decision_tier == "export_priority"

    def test_surplus_export_stops_at_the_bulk_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 35)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 40)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 20, 0)
        TestDecisionSnapshot._pin_plan(agile_tariff, 40, 40)
        agile_tariff._planned_export_slots = [40]
        agile_tariff._plan_cache = [40]
        agile_tariff._planned_slot_actions = {40: "export"}

        agile_tariff.get_control_state(create_test_state(40), 20 * 60)

        snapshot = agile_tariff._decision_snapshot
        assert snapshot.decision_tier != "planned_export"
        assert not snapshot.mode.startswith("Max discharge")

    def test_surplus_export_runs_above_the_bulk_floor(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 35)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 40)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        TestDecisionSnapshot._set_time(agile_tariff, 20, 0)
        TestDecisionSnapshot._pin_plan(agile_tariff, 40, 41)
        agile_tariff._planned_export_slots = [40]
        agile_tariff._plan_cache = [40]
        agile_tariff._planned_slot_actions = {40: "export"}

        control_state, _, _, _ = agile_tariff.get_control_state(
            create_test_state(41), 20 * 60
        )

        snapshot = agile_tariff._decision_snapshot
        assert control_state == ControlState.DISCHARGE
        assert snapshot.decision_tier == "planned_export"


class TestLoadProfileIntegration:
    """The tariff reads the rolling profile files end to end."""

    def test_tariff_uses_the_rolling_profile(
        self, agile_tariff, tmp_path
    ):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        agile_tariff.set_time_functions(datetime_func=lambda: fixed)
        day = fixed.date()
        bin_index = int(1200 / 25)
        for offset in range(14):
            file_day = day - timedelta(days=offset)
            slots = [
                {
                    "index": index,
                    "closed": True,
                    "coverage_s": {},
                    "bins_s": {},
                }
                for index in range(48)
            ]
            slots[24] = {
                "index": 24,
                "closed": True,
                "coverage_s": {"house": 1800.0},
                "bins_s": {"house": {str(bin_index): 1800.0}},
            }
            payload = {
                "version": 1,
                "date": file_day.isoformat(),
                "bin_width_w": 25.0,
                "slots": slots,
            }
            (tmp_path / f"{file_day.isoformat()}.json").write_text(
                json.dumps(payload)
            )

        agile_tariff._load_profile.set_directory(tmp_path)
        agile_tariff._profile_day = None
        agile_tariff._profile_slots = None

        stats = agile_tariff._load_profile.for_date(day)[24]
        assert stats.p90_w is not None
        loss = agile_tariff._conservative_slot_soc_loss(24)
        expected = agile_tariff._house_load_soc_loss_percent(
            stats.p90_w, aggressive=False
        )

        assert loss == pytest.approx(expected)
        assert loss > agile_tariff.NON_EXPORT_SLOT_SOC_LOSS_PERCENT


class TestExplicitSocLimitsInTheTariff:
    """The tariff's bands follow the three explicit floors."""

    def test_explicit_limits_drive_the_bands(self, agile_tariff, monkeypatch):
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 48)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 55)
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 40)

        assert agile_tariff._buffer_floor_soc() == 48
        assert agile_tariff._apply_discharge_policy(55) == "aggressive"
        assert agile_tariff._apply_discharge_policy(50) == "buffer"
        assert agile_tariff._apply_discharge_policy(47) == "idle"
        assert agile_tariff._apply_discharge_policy(39) == "inhibited"


class TestFutureAwareGate:
    """The gate current is the first current that beats the future gain."""

    def _tariff(self, monkeypatch, efficiency):
        tariff = _build_tariff()
        tariff.MIN_DISCHARGE_CURRENT = 3
        tariff.MIN_PROFIT_MARGIN_P_PER_KWH = 0
        monkeypatch.setattr(
            tariff, "_aggressive_energy_dc_cost_p", lambda alternative: 20.0
        )

        class FakeEfficiency:
            def discharge_efficiency(self, current):
                return efficiency(float(current))

        tariff.EFFICIENCY_MODEL = FakeEfficiency()
        return tariff

    def test_aggressive_gate_current_is_the_first_current_that_beats_future(
        self, monkeypatch
    ):
        tariff = self._tariff(
            monkeypatch,
            lambda current: 0.9 if current < 11 else 1.0,
        )

        activation_w, _, current_a = tariff._aggressive_activation_scan(
            20.1,
            import_rate_p=20.1,
            alternative_rate_p=20.0,
            voltage=240.0,
        )

        assert current_a == 11
        assert activation_w == pytest.approx(2400, abs=10)

    def test_aggressive_gate_can_start_at_the_minimum_current(
        self, monkeypatch
    ):
        tariff = self._tariff(monkeypatch, lambda current: 1.0)

        activation_w, _, current_a = tariff._aggressive_activation_scan(
            20.1,
            import_rate_p=20.1,
            alternative_rate_p=20.0,
            voltage=240.0,
        )

        assert current_a == 3
        assert activation_w == 0.0

    def test_aggressive_gate_is_absent_when_no_current_beats_future(
        self, monkeypatch
    ):
        tariff = self._tariff(monkeypatch, lambda current: 0.5)

        activation_w, _, _ = tariff._aggressive_activation_scan(
            20.1,
            import_rate_p=20.1,
            alternative_rate_p=20.0,
            voltage=240.0,
        )

        assert activation_w == tariff.NEVER_DISCHARGE_ACTIVATION_W

    def test_worst_planned_export_price_uses_the_plan(self, monkeypatch):
        tariff = _build_tariff()
        tariff._planned_export_slots = [25, 26]
        monkeypatch.setattr(
            tariff,
            "_today_rates",
            lambda: [
                {
                    "start": datetime(2026, 11, 18, 12, 30),
                    "rate": 20.0,
                },
                {
                    "start": datetime(2026, 11, 18, 13, 0),
                    "rate": 27.4,
                },
            ],
        )

        assert tariff._worst_planned_export_price(24) == 20.0
        assert tariff._worst_planned_export_price(26) == 0.0

    def test_follow_gates_use_the_worst_planned_export(self, monkeypatch):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        tariff._planned_export_slots = [25, 26]
        monkeypatch.setattr(
            tariff,
            "_today_rates",
            lambda: [
                {
                    "start": datetime(2026, 11, 18, 12, 30),
                    "rate": 20.0,
                },
                {
                    "start": datetime(2026, 11, 18, 13, 0),
                    "rate": 27.4,
                },
            ],
        )
        captured = []

        def fake_gate(export_rate_p, **kwargs):
            captured.append(kwargs.get("alternative_rate_p"))
            return 720.0

        monkeypatch.setattr(
            tariff, "discharge_activation_threshold_w", fake_gate
        )
        planner_input = PlannerInput(
            day=datetime(2026, 11, 18).date(),
            slots=(
                PlannerSlot(
                    start=datetime(2026, 11, 18, 12, 0),
                    slot=24,
                    import_p=32.26,
                    export_p=18.0,
                    load_kw=0.5,
                    load_samples=((0.5, 1.0),),
                    max_discharge_current_a=16.0,
                ),
            ),
            initial_soc=60.0,
            target_soc=None,
            source_name="test",
        )

        tariff._with_follow_gates(planner_input)

        assert captured
        assert all(rate == 20.0 for rate in captured)

    def test_planned_export_energy_prices_uses_the_reference_current(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        tariff._planned_export_slots = [25, 26]
        tariff.EXPORT_REFERENCE_CURRENT = 11.0
        monkeypatch.setattr(
            tariff,
            "_today_rates",
            lambda: [
                {
                    "start": datetime(2026, 11, 18, 12, 30),
                    "rate": 20.0,
                },
                {
                    "start": datetime(2026, 11, 18, 13, 0),
                    "rate": 27.4,
                },
            ],
        )

        planned = tariff._planned_export_energy_prices(24, 240.0)

        assert [price for price, _ in planned] == [20.0, 27.4]
        assert all(
            energy == pytest.approx(1.32) for _, energy in planned
        )

    def test_current_discharge_gate_uses_worst_planned_export(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        tariff._aggressive_slot_gates = {}
        monkeypatch.setattr(
            tariff,
            "_worst_planned_export_price",
            lambda slot: 20.0,
        )
        captured = {}

        def fake_threshold(export_rate_p, **kwargs):
            captured.update(kwargs)
            return 720.0

        monkeypatch.setattr(
            tariff, "discharge_activation_threshold_w", fake_threshold
        )
        monkeypatch.setattr(
            tariff,
            "_read_power_snapshot",
            lambda: {"voltage": 240.0},
        )
        monkeypatch.setattr(
            tariff, "_current_export_rate_p", lambda slot: 20.0
        )
        monkeypatch.setattr(
            tariff, "_current_import_rate_p", lambda minute: 20.0
        )

        assert tariff._current_discharge_activation_w(
            24, 24 * 30, aggressive=True
        ) == 720.0
        assert captured["alternative_rate_p"] == 20.0
        assert captured.get("planned_exports") is None

    def test_aggressive_scan_uses_the_energy_weighted_marginal(
        self, monkeypatch
    ):
        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )

        tariff = self._tariff(monkeypatch, lambda current: 1.0)
        calls = []

        def fake_marginal(planned, energy_kwh):
            calls.append((tuple(planned), energy_kwh))
            return 20.0

        monkeypatch.setattr(
            module, "energy_weighted_export_price", fake_marginal
        )

        tariff._aggressive_activation_scan(
            20.1,
            import_rate_p=20.1,
            alternative_rate_p=20.0,
            voltage=240.0,
            planned_exports=[(20.0, 1.0)],
        )

        assert calls
        assert calls[0][0] == ((20.0, 1.0),)
        assert calls[0][1] == pytest.approx(3 * 240 * 0.5 / 1000.0)

    def test_conservative_gate_uses_the_future_gain(self, monkeypatch):
        tariff = _build_tariff()
        tariff.MIN_DISCHARGE_CURRENT = 3
        tariff.MIN_PROFIT_MARGIN_P_PER_KWH = 0
        monkeypatch.setattr(
            tariff, "_delivered_cost_per_kwh_p", lambda current=None: 10.0
        )
        monkeypatch.setattr(
            tariff, "export_discharge_efficiency", lambda: 1.0
        )

        base = tariff.discharge_activation_threshold_w(
            5.0,
            import_rate_p=30.0,
            aggressive=False,
            voltage=240.0,
            alternative_rate_p=0.0,
            floor_current_a=11.0,
        )
        future = tariff.discharge_activation_threshold_w(
            5.0,
            import_rate_p=30.0,
            aggressive=False,
            voltage=240.0,
            alternative_rate_p=20.0,
            floor_current_a=11.0,
        )

        assert future > base


class TestLiveSpikeOverride:
    """Live load and solar spikes override only an idle DP action."""

    def _tariff(
        self,
        monkeypatch,
        *,
        baseline_w=4800.0,
        surplus_w=None,
        import_p=32.26,
        best_export_p=27.4,
        solar_floor=(0.0, 0.0),
    ):
        tariff = _build_tariff()
        tariff._learning_mode = "control_hist"
        tariff._last_shadow_soc = 60.0
        if surplus_w is None:
            surplus_w = -baseline_w
        snapshot = {
            "baseline_w": baseline_w,
            "surplus_w": surplus_w,
            "voltage": 240.0,
            "soc": 60,
        }
        monkeypatch.setattr(
            tariff, "_read_power_snapshot", lambda: snapshot
        )
        monkeypatch.setattr(
            tariff,
            "_current_import_price",
            lambda slot: import_p,
        )
        monkeypatch.setattr(
            tariff,
            "_best_alternative_export_rate",
            lambda slot: best_export_p,
        )
        monkeypatch.setattr(
            tariff, "_normal_discharge_floor", lambda: 40.0
        )
        monkeypatch.setattr(
            tariff,
            "_solar_charge_floor_for_slot",
            lambda slot: solar_floor,
        )
        monkeypatch.setattr(ev_readiness_store, "active", lambda: None)
        return tariff

    def test_live_load_spike_overrides_idle_then_returns_to_dp(
        self, monkeypatch
    ):
        tariff = self._tariff(monkeypatch)
        action = {"kind": "idle"}

        override = tariff._live_spike_override(
            24, action, tariff.get_current_datetime()
        )

        assert override is not None
        assert override.kind == "load"
        assert override.min_current_a == 3
        assert override.max_current_a == tariff.MAX_DISCHARGE_CURRENT
        assert override.activation_w == 0.0

        monkeypatch.setattr(
            tariff,
            "_read_power_snapshot",
            lambda: {
                "baseline_w": 300.0,
                "surplus_w": -300.0,
                "voltage": 240.0,
                "soc": 60,
            },
        )
        assert tariff._live_spike_override(
            24, action, tariff.get_current_datetime()
        ) is None

    def test_live_load_spike_override_can_be_disabled(self, monkeypatch):
        tariff = self._tariff(monkeypatch)
        monkeypatch.setattr(
            Config,
            "LIVE_LOAD_SPIKE_OVERRIDE",
            property(lambda self: False),
        )

        assert tariff._live_spike_override(
            24, {"kind": "idle"}, tariff.get_current_datetime()
        ) is None

    def test_disabling_load_override_keeps_solar_override(
        self, monkeypatch
    ):
        tariff = self._tariff(
            monkeypatch,
            baseline_w=-3500.0,
            surplus_w=3500.0,
            solar_floor=(3.0, 720.0),
        )
        monkeypatch.setattr(
            Config,
            "LIVE_LOAD_SPIKE_OVERRIDE",
            property(lambda self: False),
        )

        override = tariff._live_spike_override(
            24, {"kind": "idle"}, tariff.get_current_datetime()
        )

        assert override is not None
        assert override.kind == "solar"

    def test_live_load_spike_does_not_override_a_follow_action(
        self, monkeypatch
    ):
        tariff = self._tariff(monkeypatch)

        assert tariff._live_spike_override(
            24,
            {"kind": "follow_house_aggressive"},
            tariff.get_current_datetime(),
        ) is None

    def test_live_solar_spike_overrides_idle_then_returns_to_dp(
        self, monkeypatch
    ):
        tariff = self._tariff(
            monkeypatch,
            baseline_w=-3500.0,
            surplus_w=3500.0,
            solar_floor=(3.0, 720.0),
        )
        action = {"kind": "idle"}

        override = tariff._live_spike_override(
            24, action, tariff.get_current_datetime()
        )

        assert override is not None
        assert override.kind == "solar"
        assert override.min_current_a == 3
        assert override.max_current_a == tariff.MAX_CHARGE_CURRENT
        assert override.activation_w == 720.0

        monkeypatch.setattr(
            tariff,
            "_read_power_snapshot",
            lambda: {
                "baseline_w": -100.0,
                "surplus_w": 100.0,
                "voltage": 240.0,
                "soc": 60,
            },
        )
        assert tariff._live_spike_override(
            24, action, tariff.get_current_datetime()
        ) is None

    def test_get_control_state_uses_live_load_override_then_returns_to_dp(
        self, monkeypatch
    ):
        tariff = self._tariff(monkeypatch)
        tariff._shadow_enabled = True
        monkeypatch.setattr(
            tariff,
            "_decide_control_state",
            lambda state, minute: (
                ControlState.DORMANT,
                None,
                None,
                "heuristic",
            ),
        )
        monkeypatch.setattr(
            tariff, "_shadow_plan", lambda state, slot, now: None
        )

        def dp_result(state, minute):
            tariff._last_dp_action = {"kind": "idle", "slot": 24}
            return ControlState.DORMANT, None, None, "DP: Idle"

        monkeypatch.setattr(tariff, "_dp_control_result", dp_result)
        monkeypatch.setattr(
            tariff, "_dp_action_blocked", lambda state, action: False
        )
        monkeypatch.setattr(
            tariff,
            "_readiness_floor_blocks",
            lambda state, now, result: False,
        )
        monkeypatch.setattr(
            tariff,
            "_readiness_charge_override",
            lambda state, now: None,
        )
        state = create_test_state(60)

        result = tariff.get_control_state(state, 24 * 30)

        assert result[0] == ControlState.LOAD_FOLLOW_DISCHARGE
        assert "Unforecasted load" in result[3]
        assert tariff._last_live_override is not None

        monkeypatch.setattr(
            tariff,
            "_read_power_snapshot",
            lambda: {
                "baseline_w": 300.0,
                "surplus_w": -300.0,
                "voltage": 240.0,
                "soc": 60,
            },
        )

        result = tariff.get_control_state(state, 24 * 30)

        assert result[0] == ControlState.DORMANT
        assert result[3] == "DP: Idle"
        assert tariff._last_live_override is None

    def test_get_control_state_uses_live_solar_override_then_returns_to_dp(
        self, monkeypatch
    ):
        tariff = self._tariff(
            monkeypatch,
            baseline_w=-3500.0,
            surplus_w=3500.0,
            solar_floor=(3.0, 720.0),
        )
        tariff._shadow_enabled = True
        monkeypatch.setattr(
            tariff,
            "_decide_control_state",
            lambda state, minute: (
                ControlState.DORMANT,
                None,
                None,
                "heuristic",
            ),
        )
        monkeypatch.setattr(
            tariff, "_shadow_plan", lambda state, slot, now: None
        )

        def dp_result(state, minute):
            tariff._last_dp_action = {"kind": "idle", "slot": 24}
            return ControlState.DORMANT, None, None, "DP: Idle"

        monkeypatch.setattr(tariff, "_dp_control_result", dp_result)
        monkeypatch.setattr(
            tariff, "_dp_action_blocked", lambda state, action: False
        )
        monkeypatch.setattr(
            tariff,
            "_readiness_floor_blocks",
            lambda state, now, result: False,
        )
        monkeypatch.setattr(
            tariff,
            "_readiness_charge_override",
            lambda state, now: None,
        )
        state = create_test_state(60)

        result = tariff.get_control_state(state, 24 * 30)

        assert result[0] == ControlState.LOAD_FOLLOW_CHARGE
        assert "Unforecasted solar" in result[3]

        monkeypatch.setattr(
            tariff,
            "_read_power_snapshot",
            lambda: {
                "baseline_w": -100.0,
                "surplus_w": 100.0,
                "voltage": 240.0,
                "soc": 60,
            },
        )

        result = tariff.get_control_state(state, 24 * 30)

        assert result[0] == ControlState.DORMANT
        assert result[3] == "DP: Idle"
        assert tariff._last_live_override is None

    def test_set_home_demand_levels_applies_live_override(self):
        tariff = _build_tariff()
        tariff.SMART_OCPP_OPERATION = False
        tariff._last_live_override = LiveOverride(
            "load", 3, 16, 0.0, "test"
        )
        controller = Mock()
        state = create_test_state(60)

        tariff.set_home_demand_levels(controller, state, 24 * 30)

        controller.setDischargeCurrentRange.assert_called_with(3, 16)
        controller.setDischargeActivationPower.assert_called_with(0)

    def test_worst_planned_export_rate_uses_the_lowest_planned_slot(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        tariff._learning_mode = "control_hist"
        run = {
            "actions": [
                {
                    "slot": 24,
                    "horizon_index": 0,
                    "kind": "idle",
                    "ac_power_kw": 0.0,
                },
                {
                    "slot": 25,
                    "horizon_index": 1,
                    "kind": "discharge",
                    "ac_power_kw": -3.0,
                },
                {
                    "slot": 26,
                    "horizon_index": 2,
                    "kind": "discharge",
                    "ac_power_kw": -3.0,
                },
            ],
            "inputs": [
                {
                    "slot": 24,
                    "horizon_index": 0,
                    "load_kw": 0.5,
                    "export_p": 18.0,
                },
                {
                    "slot": 25,
                    "horizon_index": 1,
                    "load_kw": 0.5,
                    "export_p": 20.0,
                },
                {
                    "slot": 26,
                    "horizon_index": 2,
                    "load_kw": 0.5,
                    "export_p": 27.4,
                },
            ],
        }
        monkeypatch.setattr(tariff, "_selected_dp_run", lambda: run)

        assert tariff._worst_planned_export_rate(
            24, {"horizon_index": 0}
        ) == 20.0
        assert tariff._worst_planned_export_rate(
            24, {"horizon_index": 1}
        ) == 27.4

    def test_worst_planned_export_ignores_slots_after_the_plan(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        tariff._learning_mode = "control_hist"
        run = {
            "actions": [
                {
                    "slot": 24,
                    "horizon_index": 0,
                    "kind": "idle",
                    "ac_power_kw": 0.0,
                },
                {
                    "slot": 25,
                    "horizon_index": 1,
                    "kind": "discharge",
                    "ac_power_kw": -3.0,
                },
            ],
            "inputs": [
                {
                    "slot": 24,
                    "horizon_index": 0,
                    "load_kw": 0.5,
                    "export_p": 18.0,
                },
                {
                    "slot": 25,
                    "horizon_index": 1,
                    "load_kw": 0.5,
                    "export_p": 20.0,
                },
                {
                    "slot": 26,
                    "horizon_index": 2,
                    "load_kw": 0.5,
                    "export_p": 27.4,
                },
            ],
        }
        monkeypatch.setattr(tariff, "_selected_dp_run", lambda: run)

        assert tariff._worst_planned_export_rate(
            24, {"horizon_index": 0}
        ) == 20.0

    def test_worst_planned_export_falls_back_when_nothing_is_planned(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        tariff._learning_mode = "control_hist"
        run = {
            "actions": [
                {
                    "slot": 24,
                    "horizon_index": 0,
                    "kind": "idle",
                    "ac_power_kw": 0.0,
                }
            ],
            "inputs": [
                {
                    "slot": 24,
                    "horizon_index": 0,
                    "load_kw": 0.5,
                    "export_p": 18.0,
                }
            ],
        }
        monkeypatch.setattr(tariff, "_selected_dp_run", lambda: run)
        monkeypatch.setattr(
            tariff, "_best_alternative_export_rate", lambda slot: 27.4
        )

        assert tariff._worst_planned_export_rate(
            24, {"horizon_index": 0}
        ) == 27.4

    def test_live_load_override_uses_the_worst_planned_export(
        self, monkeypatch
    ):
        tariff = self._tariff(monkeypatch, import_p=22.0)
        monkeypatch.setattr(
            tariff,
            "_worst_planned_export_rate",
            lambda slot, action=None: 20.0,
        )

        override = tariff._live_spike_override(
            24, {"kind": "idle"}, tariff.get_current_datetime()
        )
        assert override is not None
        assert override.kind == "load"

        monkeypatch.setattr(
            tariff,
            "_worst_planned_export_rate",
            lambda slot, action=None: 27.4,
        )
        assert tariff._live_spike_override(
            24, {"kind": "idle"}, tariff.get_current_datetime()
        ) is None

    def test_learning_preview_label_shows_live_override(self):
        tariff = _build_tariff()
        tariff._learning_mode = "control_hist"
        tariff._shadow_enabled = True
        tariff._last_live_override = LiveOverride(
            "load", 3, 16, 0.0, "Unforecasted load 4800W"
        )

        assert (
            tariff.learning_preview_label()
            == "Live: Unforecasted load 4800W"
        )

    def test_apply_live_override_sets_load_ranges(self):
        tariff = _build_tariff()
        tariff._last_live_override = LiveOverride(
            "load", 3, 16, 0.0, "test"
        )
        controller = Mock()

        assert tariff._apply_live_override(controller)

        controller.setDischargeCurrentBias.assert_called_with(
            tariff.AGGRESSIVE_DISCHARGE_BIAS_A
        )
        controller.setDischargeCurrentRange.assert_called_with(3, 16)
        controller.setDischargeActivationPower.assert_called_with(0)

    def test_apply_live_override_sets_solar_ranges(self):
        tariff = _build_tariff()
        tariff._last_live_override = LiveOverride(
            "solar", 3, 16, 720.0, "test"
        )
        controller = Mock()

        assert tariff._apply_live_override(controller)

        controller.setChargeCurrentBias.assert_called_with(-0.5)
        controller.setChargeCurrentRange.assert_called_with(3, 16)
        controller.setChargeActivationPower.assert_called_with(720.0)


class TestShadowPlannerAndEstimator:
    """The DP observes and records; the heuristic still decides."""

    @staticmethod
    def _write_profile_day(directory, day):
        directory.mkdir(parents=True, exist_ok=True)
        slots = []
        for index in range(48):
            has_data = index == 24
            slots.append(
                {
                    "index": index,
                    "closed": True,
                    "coverage_s": {"house": 1800.0} if has_data else {},
                    "bins_s": (
                        {"house": {"24": 1800.0}} if has_data else {}
                    ),
                }
            )
        (directory / f"{day.isoformat()}.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "date": day.isoformat(),
                    "bin_width_w": 25.0,
                    "slots": slots,
                }
            )
        )

    @classmethod
    def _prepare_shadow_tariff(cls, tariff, tmp_path):
        tariff._shadow_enabled = True
        tariff._history.set_directory(tmp_path / "history")
        today = _fixed_test_now().date()
        profile_dir = tmp_path / "profiles"
        for offset in range(14):
            cls._write_profile_day(
                profile_dir, today - timedelta(days=offset)
            )
        tariff._load_profile.set_directory(profile_dir)
        return today, profile_dir

    def test_soc_estimator_seeds_and_tracks_reports(self, tmp_path):
        tariff = _build_tariff()
        tariff._shadow_enabled = True
        tariff._history.set_directory(tmp_path / "history")
        now = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: now)

        state = create_test_state(60)
        estimator = tariff._update_soc_estimator(state, now)
        assert estimator.soc_percent == pytest.approx(60.0)

        state.ac_power = 3600.0
        state.current = 10.0
        estimator = tariff._update_soc_estimator(
            state, now + timedelta(minutes=30)
        )
        assert estimator.soc_percent > 60.0

        state.battery_level = 63
        estimator = tariff._update_soc_estimator(
            state, now + timedelta(minutes=31)
        )
        assert 60.0 < estimator.soc_percent <= 63.0

        samples = tariff._history.soc_samples_for_day(now.date())
        assert samples
        assert samples[0]["estimate"] == pytest.approx(60.0, abs=0.5)

    def test_restored_estimator_covers_unknown_reported_soc(self):
        from evse_controller.planner.soc_estimator import SocEstimator

        tariff = _build_tariff()
        now = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: now)
        tariff._record_soc_history = lambda now: None
        tariff._soc_estimator = SocEstimator(
            29.0,
            capacity_kwh=tariff.SOC_CAPACITY_KWH,
            at=now,
        )
        tariff._last_reported_soc = 29.0
        tariff._prev_battery_level = -1

        tariff._decide_control_state(create_test_state(-1), 12 * 60)

        assert tariff._prev_battery_level == pytest.approx(29.0)
        assert tariff._last_plan_soc == pytest.approx(29.0)

    def test_shadow_plan_runs_with_restored_estimator_when_soc_unknown(
        self, tmp_path
    ):
        from evse_controller.planner.soc_estimator import SocEstimator

        tariff = _build_tariff()
        today, _profile_dir = self._prepare_shadow_tariff(tariff, tmp_path)
        now = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: now)
        tariff._soc_estimator = SocEstimator(
            29.0,
            capacity_kwh=tariff.SOC_CAPACITY_KWH,
            at=now,
        )
        tariff._last_reported_soc = 29.0
        tariff._last_estimator_at = now
        tariff._record_soc_history = lambda now: None

        tariff._shadow_plan(create_test_state(-1), 24, now)

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 1
        assert runs[0]["slot"] == 24
        assert runs[0]["estimate_soc"] == pytest.approx(29.0)

    def test_shadow_plan_records_a_run(self, tmp_path):
        tariff = _build_tariff()
        tariff._shadow_enabled = True
        tariff._history.set_directory(tmp_path / "history")
        today = _fixed_test_now().date()
        profile_dir = tmp_path / "profiles"
        for offset in range(14):
            self._write_profile_day(
                profile_dir, today - timedelta(days=offset)
            )
        tariff._load_profile.set_directory(profile_dir)
        TestDecisionSnapshot._set_time(tariff, 12, 0)

        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 1
        run = runs[0]
        assert run["slot"] == 24
        assert run["solver_version"] == SOLVER_VERSION
        assert run["solver_mode"] == "preview"
        assert run["reported_soc"] == 60
        assert run["estimate_soc"] == pytest.approx(60.0)
        assert run["target_soc"] is None
        assert run["forecast_days"] >= 14
        assert run["horizon_limited_by_export"] is True
        assert run["horizon_end_date"] == today.isoformat()
        assert run["inputs"][-1]["horizon_index"] == 23
        assert len(run["actions"]) == 24
        assert len(run["inputs"]) == 24
        assert run["actions"][0]["slot"] == 24
        assert run["actions"][-1]["slot"] == 47
        assert run["inputs"][0]["slot"] == 24
        assert run["inputs"][-1]["slot"] == 47
        assert all(item["import_price_known"] for item in run["inputs"])
        assert all(item["export_price_known"] for item in run["inputs"])
        assert run["planner"]["capacity_kwh"] > 0
        assert run["planner"]["soc_step_percent"] == 0.1
        assert run["planner"]["load_fallback_kw"] == pytest.approx(0.72)
        assert run["planner"]["load_prior"] == "uniform_0_400"
        assert run["planner"]["target_soc_percent"] is None
        assert run["planner"]["efficiency_model"]["points"]
        assert any(
            item["load_source"] == "prior" for item in run["inputs"]
        )
        assert run["inputs"][0]["load_samples"]
        assert any(
            item["follow_aggressive_gate_w"] is not None
            for item in run["inputs"]
        )

        decisions = tariff._history.decisions_for_day(today)
        assert len(decisions) == 1
        assert decisions[0]["slot"] == 24
        assert decisions[0]["mode"]
        assert decisions[0]["control_state"]

    def test_shadow_run_records_unknown_price_flags(self):
        from types import SimpleNamespace
        from evse_controller.planner.dp import PlannerSlot

        tariff = _build_tariff()
        now = _fixed_test_now()
        slot = PlannerSlot(
            start=now,
            import_p=20.0,
            export_p=0.0,
            slot=24,
            horizon_index=0,
            export_price_known=False,
        )
        planner_input = SimpleNamespace(
            initial_soc=60.0,
            target_soc=None,
            forecast_days=0,
            horizon_end_slot=24,
            horizon_end_date=now.date(),
            horizon_limited_by_export=False,
            source_name="test",
            load_fallback_kw=0.0,
            slots=(slot,),
        )
        result = SimpleNamespace(
            success=True,
            relaxed=False,
            final_soc=60.0,
            total_cost_p=0.0,
            comfort_cost_p=0.0,
            actions=(),
        )

        run = tariff._shadow_run_dict(now, 24, 60.0, planner_input, result)

        row = run["inputs"][0]
        assert row["import_price_known"] is True
        assert row["export_price_known"] is False

    @pytest.mark.parametrize("soc_step", [0.25, 0.5, 1.0])
    def test_shadow_plan_records_configured_soc_grid(
        self, tmp_path, monkeypatch, soc_step
    ):
        tariff = _build_tariff()
        tariff._shadow_enabled = True
        tariff._history.set_directory(tmp_path / "history")
        today = _fixed_test_now().date()
        profile_dir = tmp_path / "profiles"
        for offset in range(14):
            self._write_profile_day(
                profile_dir, today - timedelta(days=offset)
            )
        tariff._load_profile.set_directory(profile_dir)
        TestDecisionSnapshot._set_time(tariff, 12, 0)
        monkeypatch.setattr(
            config, "PLANNER_SOC_STEP_PERCENT", soc_step
        )

        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert runs
        assert runs[0]["planner"]["soc_step_percent"] == soc_step
        assert tariff._make_shadow_planner().soc_step_percent == soc_step

    def test_shadow_plan_records_hybrid_floors_when_enabled(self, tmp_path):
        tariff = _build_tariff()
        tariff._shadow_enabled = True
        tariff._hybrid_discharge_mode = "aggressive"
        tariff._bank_dc_kwh = 1.0
        tariff._bank_cost_gbp = 0.0
        tariff._history.set_directory(tmp_path / "history")
        today = _fixed_test_now().date()
        profile_dir = tmp_path / "profiles"
        for offset in range(14):
            self._write_profile_day(
                profile_dir, today - timedelta(days=offset)
            )
        tariff._load_profile.set_directory(profile_dir)
        TestDecisionSnapshot._set_time(tariff, 12, 0)

        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 1
        run = runs[0]
        assert run["hybrid_discharge"] == "aggressive"
        assert run["planner"]["fixed_discharge_max_only"] is True
        assert any(
            item["follow_hybrid_floors"] for item in run["inputs"]
        )

    def test_live_dp_action_history_records_changes_once(
        self, tmp_path
    ):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff._shadow_enabled = True
        tariff._learning_mode = "control_hist"
        tariff.set_time_functions(datetime_func=lambda: fixed)
        controller = Mock()
        state = create_test_state(60)

        tariff._last_dp_action = {"slot": 24, "kind": "idle"}
        tariff.set_home_demand_levels(controller, state, 12 * 60)
        tariff.set_home_demand_levels(controller, state, 12 * 60)

        live = tariff._history.live_actions_for_day(fixed.date())
        assert len(live) == 1
        assert live[0]["slot"] == 24
        assert live[0]["kind"] == "idle"
        assert live[0]["soc"] == 60.0

        tariff._last_dp_action = {
            "slot": 24,
            "kind": "charge",
            "current_a": 10.0,
            "current_min_a": 10.0,
            "current_max_a": 10.0,
        }
        tariff.set_home_demand_levels(controller, state, 12 * 60)
        live = tariff._history.live_actions_for_day(fixed.date())
        assert len(live) == 2
        assert live[-1]["kind"] == "charge"
        assert live[-1]["current_a"] == 10.0

        # A new slot records its first live action even if it is the same kind.
        tariff._last_dp_action = {"slot": 25, "kind": "idle"}
        tariff.set_home_demand_levels(controller, state, 12 * 60 + 30)
        live = tariff._history.live_actions_for_day(fixed.date())
        assert len(live) == 3
        assert live[-1]["slot"] == 25

    def test_shadow_plan_does_not_rerun_at_next_slot_or_soc_change(
        self, tmp_path
    ):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        clock = [fixed]
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: clock[0])

        tariff.get_control_state(create_test_state(60), 12 * 60)
        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        # A new half-hour slot is a policy lookup on the same horizon, not a
        # reason to solve the same problem again.
        clock[0] = fixed + timedelta(minutes=30)
        tariff.get_control_state(
            create_test_state(60), 12 * 60 + 30
        )
        assert len(tariff._history.runs_for_day(today)) == 1

        # A different SoC is another policy state on the same plan.  The live
        # policy lookup handles it.
        tariff.get_control_state(
            create_test_state(64), 12 * 60 + 30
        )
        assert len(tariff._history.runs_for_day(today)) == 1
        assert tariff._live_policy_cells is not None
        assert tariff._dp_control_result(
            create_test_state(64), 12 * 60 + 30
        ) is not None

    def test_restart_reuses_matching_recent_dp_plan(self, tmp_path):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            first = _build_tariff(now=fixed)
        today, profile_dir = self._prepare_shadow_tariff(
            first, tmp_path
        )
        first.set_time_functions(datetime_func=lambda: fixed)
        first.get_control_state(create_test_state(60), 12 * 60)
        runs = first._history.runs_for_day(today)
        assert len(runs) >= 1
        assert runs[-1].get("plan_signature")

        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            second = _build_tariff(now=fixed)
        second._shadow_enabled = True
        second._history.set_directory(tmp_path / "history")
        second._load_profile.set_directory(profile_dir)
        second.set_time_functions(datetime_func=lambda: fixed)
        second.get_control_state(create_test_state(60), 12 * 60)

        assert len(second._history.runs_for_day(today)) == len(runs)
        assert second._last_shadow_run is not None
        assert second._last_shadow_run.get("ts") == runs[-1].get("ts")

    def test_shadow_plan_reruns_when_plan_no_longer_covers_slot(
        self, tmp_path
    ):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        clock = [fixed]
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: clock[0])

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        # Simulate a plan horizon that stopped at the slot it was solved in.
        tariff._last_shadow_run["actions"] = [
            action
            for action in tariff._last_shadow_run["actions"]
            if action.get("slot") == 24
        ]
        clock[0] = fixed + timedelta(minutes=30)
        tariff.get_control_state(
            create_test_state(60), 12 * 60 + 30
        )

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 2
        assert runs[-1]["trigger"] == "horizon"

    def test_shadow_plan_reruns_when_energy_session_declared(
        self, tmp_path
    ):
        from evse_controller.energy_sessions import session_store

        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: fixed)

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        session = EnergySession(
            GRID_SUPPORT,
            fixed.replace(hour=14, minute=0),
            fixed.replace(hour=15, minute=0),
        )
        session_store.add(session)

        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 2
        assert runs[-1]["trigger"] == "session"
        assert any(
            row.get("forced") == "discharge_max"
            for row in runs[-1]["inputs"]
        )

    def test_control_session_does_not_trigger_dp_replan(self, tmp_path):
        from evse_controller.energy_sessions import (
            HOME_ONLY,
            session_store,
        )

        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: fixed)

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        session_store.add(
            EnergySession(
                HOME_ONLY,
                fixed.replace(hour=14, minute=0),
                fixed.replace(hour=15, minute=0),
            )
        )
        tariff.get_control_state(create_test_state(60), 12 * 60)

        assert len(tariff._history.runs_for_day(today)) == 1

    def test_shadow_plan_reruns_when_readiness_target_declared(
        self, tmp_path, monkeypatch
    ):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: fixed)

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        target = EvReadinessTarget(80, fixed + timedelta(hours=4))
        monkeypatch.setattr(ev_readiness_store, "active", lambda: target)

        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 2
        assert runs[-1]["trigger"] == "target"
        assert runs[-1]["readiness"]["target_soc"] == pytest.approx(80.0)

    def test_shadow_plan_reruns_when_component_forecast_changes(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        clock = [fixed]
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: clock[0])
        tariff.set_learning_mode("control_comp")

        signature = [("model-a", (("12:00", 8.0, 200.0),))]
        monkeypatch.setattr(
            tariff,
            "_component_forecast_signature",
            lambda: signature[0],
        )

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        clock[0] = fixed + timedelta(minutes=30)
        tariff.get_control_state(
            create_test_state(60), 12 * 60 + 30
        )
        assert len(tariff._history.runs_for_day(today)) == 1

        signature[0] = ("model-a", (("12:00", 7.0, 150.0),))
        tariff.get_control_state(
            create_test_state(60), 12 * 60 + 30
        )

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 2
        assert runs[-1]["trigger"] == "forecast"

    def test_learn_history_ignores_component_forecast_changes(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        clock = [fixed]
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: clock[0])
        tariff.set_learning_mode("control_hist")

        signature = [("model-a", (("12:00", 8.0, 200.0),))]
        monkeypatch.setattr(
            tariff,
            "_component_forecast_signature",
            lambda: signature[0],
        )

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        signature[0] = ("model-a", (("12:00", 7.0, 150.0),))
        clock[0] = fixed + timedelta(minutes=30)
        tariff.get_control_state(
            create_test_state(60), 12 * 60 + 30
        )

        assert len(tariff._history.runs_for_day(today)) == 1

    def test_shadow_plan_does_not_rerun_on_large_soc_jump(
        self, tmp_path
    ):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: fixed)

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        tariff.get_control_state(create_test_state(80), 12 * 60)

        assert tariff._soc_estimator.soc_percent == pytest.approx(80.0)
        assert tariff._shadow_force_replan is False
        assert len(tariff._history.runs_for_day(today)) == 1

    def test_shadow_plan_reruns_when_solver_version_changes(
        self, tmp_path
    ):
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: fixed)

        tariff.get_control_state(create_test_state(60), 12 * 60)
        assert len(tariff._history.runs_for_day(today)) == 1

        tariff._last_shadow_run["solver_version"] = "dp-old-generation"
        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert len(runs) == 2
        assert runs[-1]["trigger"] == "solver"
        assert runs[-1]["solver_version"] == SOLVER_VERSION

    def test_component_forecast_signature_uses_values_not_fetch_time(
        self, monkeypatch
    ):
        from types import SimpleNamespace

        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )

        tariff = _build_tariff()
        monkeypatch.setattr(
            tariff,
            "_component_model_source_signature",
            lambda: ("/model.json", 123),
        )
        when = datetime(2026, 12, 15, 12, 0)

        def snapshot(fetched_at, temperature, gti):
            return SimpleNamespace(
                fetched_at=fetched_at,
                hours=(
                    SimpleNamespace(
                        time=when,
                        temperature_c=temperature,
                        tilted_irradiance_wm2=gti,
                    ),
                ),
            )

        first = snapshot(when, 8.0, 200.0)
        same_values = snapshot(when + timedelta(hours=3), 8.0, 200.0)
        changed = snapshot(when + timedelta(hours=3), 7.0, 150.0)
        latest = [first]
        monkeypatch.setattr(
            module.weather_refresher.client,
            "latest",
            lambda **kwargs: latest[0],
        )

        signature = tariff._component_forecast_signature()
        latest[0] = same_values
        assert tariff._component_forecast_signature() == signature

        latest[0] = changed
        assert tariff._component_forecast_signature() != signature

    def test_learning_mode_off_disables_preview(self, monkeypatch):
        monkeypatch.setattr(
            Config, "LEARNING_MODE", property(lambda self: "off")
        )

        tariff = _build_tariff()

        assert tariff._learning_mode == "off"
        assert tariff._shadow_enabled is False

    def test_preview_mode_enables_the_planner(self, monkeypatch):
        monkeypatch.setattr(
            Config, "LEARNING_MODE", property(lambda self: "preview")
        )
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )

        tariff = _build_tariff()

        assert tariff._learning_mode == "preview"
        assert tariff._shadow_enabled is True

    def test_control_mode_is_accepted(self, monkeypatch):
        monkeypatch.setattr(
            Config, "LEARNING_MODE", property(lambda self: "control")
        )
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )

        tariff = _build_tariff()

        assert tariff._learning_mode == "control_hist"
        assert tariff._shadow_enabled is True
        assert tariff._dp_control_enabled is True

    def test_readiness_charge_override_after_ready_by(self, monkeypatch):
        tariff = _build_tariff()
        now = tariff.get_current_datetime()
        target = EvReadinessTarget(
            97, now - timedelta(hours=1)
        )
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )

        result = tariff._readiness_charge_override(
            create_test_state(50), now
        )

        assert result[0] == ControlState.CHARGE
        assert result[1] == tariff.MAX_CHARGE_CURRENT
        assert "EV readiness" in result[3]

    def test_readiness_charge_override_when_at_risk(self, monkeypatch):
        tariff = _build_tariff()
        now = tariff.get_current_datetime()
        target = EvReadinessTarget(
            97, now + timedelta(hours=1)
        )
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )

        result = tariff._readiness_charge_override(
            create_test_state(20), now
        )

        assert result is not None
        assert result[0] == ControlState.CHARGE

    def test_readiness_floor_blocks_discharge_at_target(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        now = tariff.get_current_datetime()
        target = EvReadinessTarget(
            80, now - timedelta(hours=1)
        )
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )

        assert tariff._readiness_floor_blocks(
            create_test_state(80),
            now,
            (ControlState.DISCHARGE, 5, 5, "test"),
        )
        assert not tariff._readiness_floor_blocks(
            create_test_state(80),
            now,
            (ControlState.CHARGE, 5, 5, "test"),
        )

    def test_readiness_target_plan_records_target(
        self, tmp_path, monkeypatch
    ):
        tariff = _build_tariff()
        tariff._shadow_enabled = True
        tariff._history.set_directory(tmp_path / "history")
        today = _fixed_test_now().date()
        profile_dir = tmp_path / "profiles"
        for offset in range(14):
            self._write_profile_day(
                profile_dir, today - timedelta(days=offset)
            )
        tariff._load_profile.set_directory(profile_dir)
        TestDecisionSnapshot._set_time(tariff, 12, 0)
        now = tariff.get_current_datetime()
        target = EvReadinessTarget(
            97, now + timedelta(hours=6)
        )
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )

        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert runs
        run = runs[0]
        expected = min(97.0, tariff.charge_cap_percent())
        assert run["readiness"]["target_soc"] == pytest.approx(expected)
        assert run["target_soc"] == pytest.approx(expected)
        assert run["planner"]["target_soc_percent"] == pytest.approx(expected)
        assert len(run["actions"]) == 24

    def test_readiness_plan_records_post_deadline_mode(
        self, tmp_path, monkeypatch
    ):
        tariff = _build_tariff()
        tariff._shadow_enabled = True
        tariff._history.set_directory(tmp_path / "history")
        today = _fixed_test_now().date()
        profile_dir = tmp_path / "profiles"
        for offset in range(14):
            self._write_profile_day(
                profile_dir, today - timedelta(days=offset)
            )
        tariff._load_profile.set_directory(profile_dir)
        TestDecisionSnapshot._set_time(tariff, 12, 0)
        now = tariff.get_current_datetime()
        target = EvReadinessTarget(
            97, now - timedelta(hours=1)
        )
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )

        tariff.get_control_state(create_test_state(60), 12 * 60)

        runs = tariff._history.runs_for_day(today)
        assert runs
        run = runs[0]
        expected = min(97.0, tariff.charge_cap_percent())
        assert run["readiness"]["post_deadline"] is True
        assert run["planner"]["target_soc_percent"] is None
        assert run["planner"]["max_charge_below_percent"] == pytest.approx(
            expected
        )
        assert run["target_soc"] == pytest.approx(expected)

    def test_readiness_plan_splits_at_ready_by(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        now = datetime(2026, 11, 16, 12, 0)
        slots = tuple(
            PlannerSlot(
                start=now + timedelta(minutes=30 * index),
                slot=24 + index,
                import_p=20.0,
                export_p=5.0,
                load_kw=0.5,
                load_samples=((0.5, 1.0),),
                load_source="profile",
                max_discharge_current_a=16.0,
            )
            for index in range(4)
        )
        planner_input = PlannerInput(
            day=now.date(),
            slots=slots,
            initial_soc=50.0,
            target_soc=None,
            source_name="test",
        )
        target = EvReadinessTarget(
            80, now + timedelta(hours=1)
        )

        planned, result, info = tariff._readiness_plan(
            planner_input, target
        )

        assert result is not None
        assert len(result.actions) == 4
        assert info["target_soc"] == pytest.approx(80.0)
        assert info["floor"] >= 80.0
        assert planned.target_soc is None

    def test_readiness_plan_charges_at_maximum_after_ready_by(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        now = datetime(2026, 11, 16, 12, 0)
        slots = tuple(
            PlannerSlot(
                start=now + timedelta(minutes=30 * index),
                slot=24 + index,
                import_p=20.0,
                export_p=100.0,
                load_kw=0.5,
                load_samples=((0.5, 1.0),),
                load_source="profile",
                max_discharge_current_a=16.0,
            )
            for index in range(4)
        )
        planner_input = PlannerInput(
            day=now.date(),
            slots=slots,
            initial_soc=50.0,
            target_soc=None,
            source_name="test",
        )
        target = EvReadinessTarget(
            80, now - timedelta(minutes=30)
        )

        _, result, info = tariff._readiness_plan(
            planner_input, target
        )

        assert result is not None
        assert info["floor"] >= 80.0
        assert result.actions[0].kind == "charge"
        assert result.actions[0].current_a == pytest.approx(
            slots[0].max_charge_current_a
        )

    def test_readiness_guard_floor_applies_only_in_the_last_slot(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        now = datetime(2026, 11, 16, 10, 0)
        slots = tuple(
            PlannerSlot(
                start=now + timedelta(minutes=30 * index),
                slot=20 + index,
                import_p=20.0,
                export_p=5.0,
                load_kw=0.5,
                load_samples=((0.5, 1.0),),
                load_source="profile",
                max_discharge_current_a=16.0,
            )
            for index in range(4)
        )
        planner_input = PlannerInput(
            day=now.date(),
            slots=slots,
            initial_soc=50.0,
            target_soc=None,
            source_name="test",
        )
        target = EvReadinessTarget(80, now + timedelta(hours=1))

        planned, result, info = tariff._readiness_plan(
            planner_input, target
        )

        assert result is not None
        assert info["guard_slots"] == 1
        assert info["guard_start"] == "2026-11-16T10:30:00"
        assert info["floor"] == pytest.approx(80.5)
        assert planned.target_soc is None
        assert tariff._last_plan_policy_cells is not None
        guard_cells = tariff._last_plan_policy_cells[(now.date(), 21)]
        for cell in guard_cells:
            action = cell.action
            if action is None or action.kind == "idle":
                continue
            if action.kind == "charge":
                continue
            assert action.soc_after >= 80.5 - 1e-9

        post_cells = tariff._last_plan_policy_cells[(now.date(), 22)]
        step = tariff._soc_step_percent()
        below_target = int(round((80.0 - step) / step))
        assert post_cells[below_target].action.kind == "charge"
        assert post_cells[below_target + 1].action.kind != "charge"

    def test_readiness_policy_cells_do_not_collide_across_midnight(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        today = datetime(2026, 11, 16, 16, 0)
        tomorrow = datetime(2026, 11, 17)

        def slot(start, number):
            return PlannerSlot(
                start=start,
                slot=number,
                import_p=20.0,
                export_p=5.0,
                load_kw=0.5,
                load_samples=((0.5, 1.0),),
                load_source="profile",
                max_charge_current_a=16.0,
                max_discharge_current_a=16.0,
            )

        slots = (
            slot(today, 32),
            slot(today + timedelta(minutes=30), 33),
            slot(tomorrow.replace(hour=8, minute=30), 17),
            slot(tomorrow.replace(hour=9, minute=0), 18),
            slot(tomorrow.replace(hour=9, minute=30), 19),
            slot(tomorrow.replace(hour=16, minute=0), 32),
        )
        planner_input = PlannerInput(
            day=today.date(),
            slots=slots,
            initial_soc=60.0,
            target_soc=None,
            source_name="test",
        )
        target = EvReadinessTarget(
            60, tomorrow.replace(hour=9, minute=30)
        )

        _, result, _ = tariff._readiness_plan(
            planner_input, target
        )

        cells = tariff._last_plan_policy_cells
        today_key = (today.date(), 32)
        tomorrow_key = (tomorrow.date(), 32)
        assert today_key in cells
        assert tomorrow_key in cells
        assert today_key != tomorrow_key
        state = int(
            round(result.actions[0].soc_before / tariff._soc_step_percent())
        )
        assert (
            cells[today_key][state].action.kind
            == result.actions[0].kind
        )

    def test_readiness_floor_blocks_only_in_guard_and_after(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        target = EvReadinessTarget(
            80, datetime(2026, 12, 13, 11, 0)
        )
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )
        discharge = (ControlState.DISCHARGE, 5, 5, "test")

        assert not tariff._readiness_floor_blocks(
            create_test_state(79),
            datetime(2026, 12, 13, 10, 15),
            discharge,
        )
        assert tariff._readiness_floor_blocks(
            create_test_state(80),
            datetime(2026, 12, 13, 10, 45),
            discharge,
        )
        assert not tariff._readiness_floor_blocks(
            create_test_state(81),
            datetime(2026, 12, 13, 10, 45),
            discharge,
        )
        assert tariff._readiness_floor_blocks(
            create_test_state(80),
            datetime(2026, 12, 13, 11, 5),
            discharge,
        )
        assert tariff._readiness_floor_blocks(
            create_test_state(-1),
            datetime(2026, 12, 13, 10, 45),
            discharge,
        )

        from evse_controller.planner.soc_estimator import SocEstimator

        tariff._soc_estimator = SocEstimator(
            80.0,
            capacity_kwh=tariff.SOC_CAPACITY_KWH,
            at=datetime(2026, 12, 13, 10, 0),
        )
        assert tariff._readiness_floor_blocks(
            create_test_state(90),
            datetime(2026, 12, 13, 10, 45),
            discharge,
        )

    def test_readiness_charge_override_uses_fractional_time(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        target = EvReadinessTarget(
            80, datetime(2026, 12, 13, 11, 0)
        )
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )

        # At 10:31 there are 29 minutes left, not zero slots.  A 0.1 pp
        # shortfall is easily reachable at maximum charge, so the override
        # must not force maximum current for the rest of the slot.
        assert tariff._readiness_charge_override(
            create_test_state(79.9),
            datetime(2026, 12, 13, 10, 31),
        ) is None

    def test_readiness_plan_ignores_a_target_beyond_the_horizon(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        now = datetime(2026, 11, 16, 12, 0)
        planner_input = PlannerInput(
            day=now.date(),
            slots=(
                PlannerSlot(
                    start=now,
                    slot=24,
                    import_p=20.0,
                    export_p=5.0,
                    load_kw=0.5,
                    load_samples=((0.5, 1.0),),
                ),
            ),
            initial_soc=50.0,
            target_soc=None,
            source_name="test",
        )
        target = EvReadinessTarget(
            80, now + timedelta(days=2)
        )

        _, result, info = tariff._readiness_plan(
            planner_input, target
        )

        assert result is None
        assert info["target_soc"] == pytest.approx(80.0)

    def test_auto_completes_readiness_target_on_unplug(
        self, monkeypatch
    ):
        tariff = _build_tariff()
        now = tariff.get_current_datetime()
        target = EvReadinessTarget(
            80, now - timedelta(hours=1)
        )
        completed = []
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )
        monkeypatch.setattr(
            ev_readiness_store,
            "complete",
            lambda target_id=None: completed.append(target_id) or True,
        )
        state = create_test_state(90)
        state.evse_state = EvseState.DISCONNECTED

        tariff.get_control_state(state, 12 * 60)

        assert completed == [target.id]

    def test_direction_hedge_covers_unseen_surplus_and_import(
        self, monkeypatch
    ):
        from types import SimpleNamespace

        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput
        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )

        tariff = _build_tariff()
        monkeypatch.setattr(
            module,
            "config",
            SimpleNamespace(
                SOLAR_AVAILABLE=True,
                SOLAR_MODEL_CONFIGURED=True,
                WEATHER_LATITUDE=51.5,
                WEATHER_LONGITUDE=-0.1,
                WALLBOX_NOMINAL_VOLTAGE=240.0,
            ),
        )
        tariff._follow_gate_voltage = 240.0
        start = datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc)
        slot = PlannerSlot(
            start=start,
            slot=24,
            import_p=20.0,
            export_p=5.0,
            load_kw=0.2,
            load_samples=((0.2, 1.0),),
            load_days=14,
            follow_conservative_gate_w=500.0,
            follow_aggressive_gate_w=500.0,
            follow_conservative_floor_percent=40.0,
            follow_aggressive_floor_percent=50.0,
        )
        planner_input = PlannerInput(
            day=start.date(),
            slots=(slot,),
            initial_soc=60.0,
            target_soc=None,
            source_name="test",
        )

        hedged = tariff._with_direction_hedge(planner_input).slots[0]

        assert len(hedged.load_hedge) == 2
        assert hedged.load_hedge[0][0] == pytest.approx(-0.72)
        assert hedged.load_hedge[1][0] == pytest.approx(0.5)
        expected = 0.5 / (14 + 1) / 2
        assert hedged.load_hedge[0][1] == pytest.approx(expected)
        assert sum(
            weight for _, weight in hedged.load_samples
        ) == pytest.approx(1.0)

    def test_direction_hedge_leaves_a_two_sided_forecast_alone(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        start = datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc)
        slot = PlannerSlot(
            start=start,
            slot=24,
            import_p=20.0,
            export_p=5.0,
            load_kw=0.2,
            load_samples=((-0.8, 0.5), (0.6, 0.5)),
            load_days=14,
            follow_aggressive_gate_w=500.0,
            follow_aggressive_floor_percent=50.0,
        )
        planner_input = PlannerInput(
            day=start.date(),
            slots=(slot,),
            initial_soc=60.0,
            target_soc=None,
            source_name="test",
        )

        hedged = tariff._with_direction_hedge(planner_input).slots[0]

        assert hedged.load_hedge == ()
        assert hedged.load_samples == slot.load_samples

    def test_direction_hedge_skips_forced_slots(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        start = datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc)
        slot = PlannerSlot(
            start=start,
            slot=24,
            import_p=20.0,
            export_p=5.0,
            load_kw=0.2,
            load_samples=((0.2, 1.0),),
            load_days=14,
            forced="idle",
            follow_aggressive_gate_w=500.0,
        )
        planner_input = PlannerInput(
            day=start.date(),
            slots=(slot,),
            initial_soc=60.0,
            target_soc=None,
            source_name="test",
        )

        hedged = tariff._with_direction_hedge(planner_input).slots[0]

        assert hedged.load_hedge == ()
        assert hedged.load_samples == slot.load_samples

    def test_unconditional_hybrid_always_uses_load_follow_range(self):
        tariff = _build_tariff()
        tariff._hybrid_discharge_mode = "aggressive"
        action = {
            "kind": "follow_house_floor_aggressive",
            "floor_current_a": 11.0,
            "current_max_a": 16.0,
        }

        result = tariff._dp_action_control(action)

        assert result[0] == ControlState.LOAD_FOLLOW_DISCHARGE
        assert result[1] == 11
        assert result[2] == 16
        assert result[3] == "DP: Discharge follow 11A+"

    def test_unconditional_hybrid_applies_floor_follow_and_always_on_gate(
        self,
    ):
        tariff = _build_tariff()
        tariff._hybrid_discharge_mode = "aggressive"
        tariff._last_dp_action = {
            "slot": 24,
            "kind": "follow_house_floor_aggressive",
            "floor_current_a": 11.0,
            "current_max_a": 16.0,
        }
        controller = Mock()
        state = create_test_state(60)

        assert tariff._apply_dp_home_demand_levels(
            controller, state, 24 * 30
        )
        controller.setDischargeCurrentBias.assert_called_with(
            tariff.AGGRESSIVE_DISCHARGE_BIAS_A
        )
        controller.setDischargeCurrentRange.assert_called_with(
            11, tariff.MAX_DISCHARGE_CURRENT
        )
        controller.setDischargeActivationPower.assert_called_with(
            tariff.HYBRID_FLOOR_ALWAYS_DISCHARGE_ACTIVATION_W
        )

    def test_hybrid_discharge_mode_is_off_by_default(self):
        tariff = _build_tariff()

        assert tariff._hybrid_discharge_mode == "off"
        assert tariff.set_hybrid_discharge_mode("aggressive") == "aggressive"
        assert tariff._hybrid_discharge_mode == "aggressive"
        assert tariff.set_hybrid_discharge_mode("off") == "off"

    def test_aggressive_hybrid_restricts_live_fixed_discharge_to_maximum(
        self,
    ):
        tariff = _build_tariff()
        tariff._hybrid_discharge_mode = "off"
        assert tariff._make_shadow_planner().fixed_discharge_max_only is False
        assert (
            tariff.shadow_planner_spec()["fixed_discharge_max_only"] is False
        )

        tariff._hybrid_discharge_mode = "aggressive"
        assert tariff._make_shadow_planner().fixed_discharge_max_only is True
        assert (
            tariff._make_shadow_planner(
                fixed_discharge_max_only=False
            ).fixed_discharge_max_only
            is False
        )
        assert (
            tariff.shadow_planner_spec()["fixed_discharge_max_only"] is True
        )

    def test_learning_preview_label_uses_the_current_slot_action(self):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=12, minute=10, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff._learning_mode = "preview"
        tariff._shadow_enabled = True
        tariff._last_shadow_run = {
            "day": fixed.date().isoformat(),
            "slot": 24,
            "actions": [
                {"slot": 24, "kind": "charge", "current_a": 11.0},
                {"slot": 25, "kind": "idle", "current_a": 0.0},
            ],
            "inputs": [{"slot": 24}],
        }

        assert tariff.learning_preview_label() == "Would: Charge 11A"

    def test_learning_preview_label_includes_the_component_action(self):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=12, minute=10, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff._learning_mode = "preview"
        tariff._shadow_enabled = True
        tariff._last_shadow_run = {
            "day": fixed.date().isoformat(),
            "slot": 24,
            "actions": [
                {"slot": 24, "kind": "charge", "current_a": 11.0},
                {"slot": 25, "kind": "idle", "current_a": 0.0},
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._last_component_shadow_run = {
            "day": fixed.date().isoformat(),
            "slot": 24,
            "actions": [
                {"slot": 24, "kind": "discharge", "current_a": 5.0},
                {"slot": 25, "kind": "idle", "current_a": 0.0},
            ],
            "inputs": [{"slot": 24}],
        }

        assert tariff.learning_preview_label() == (
            "Would: Charge 11A · Component: Discharge 5A"
        )

    def test_component_planner_input_uses_the_live_weather(
        self, monkeypatch
    ):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput
        import evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing as module

        class StubModel:
            timezone = "Europe/London"

            def samples(self, when, temperature_c, gti_wm2):
                return ((0.5, 0.5), (1.0, 0.5))

        class Hour:
            time = datetime(2026, 11, 14, 12, 0)
            temperature_c = 8.0
            tilted_irradiance_wm2 = 200.0

        class Snapshot:
            timezone = "Europe/London"
            hours = (Hour(),)

        tariff = _build_tariff()
        tariff._shadow_enabled = True
        monkeypatch.setattr(
            tariff, "_live_component_model", lambda: StubModel()
        )
        monkeypatch.setattr(
            module.weather_refresher.client,
            "latest",
            lambda **kwargs: Snapshot(),
        )
        planner_input = PlannerInput(
            day=datetime(2026, 11, 14).date(),
            slots=(
                PlannerSlot(
                    start=datetime(2026, 11, 14, 12, 0),
                    slot=24,
                    import_p=20.0,
                    export_p=5.0,
                    load_kw=0.2,
                    load_samples=((0.2, 1.0),),
                    load_source="profile",
                ),
            ),
            initial_soc=50.0,
            target_soc=None,
            source_name="test",
        )

        updated = tariff._component_planner_input(planner_input)

        assert updated is not None
        assert updated.slots[0].load_source == "component"
        assert updated.slots[0].load_kw == pytest.approx(0.75)
        assert len(updated.slots[0].load_samples) == 2
        assert planner_input.slots[0].load_source == "profile"

    def test_with_follow_gates_adds_aggressive_hybrid_floors(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        tariff._bank_dc_kwh = 1.0
        tariff._bank_cost_gbp = 0.0
        planner_input = PlannerInput(
            day=datetime(2026, 11, 16).date(),
            slots=(
                PlannerSlot(
                    start=datetime(2026, 11, 16, 12, 0),
                    slot=24,
                    import_p=25.0,
                    export_p=10.0,
                    load_kw=1.0,
                    load_samples=((1.0, 1.0),),
                    load_source="profile",
                    max_discharge_current_a=16.0,
                ),
            ),
            initial_soc=60.0,
            target_soc=None,
            source_name="test",
        )

        updated = tariff._with_follow_gates(
            planner_input, hybrid_floors=[11.0]
        )

        entry = updated.slots[0].follow_hybrid_floors[0]
        assert entry[0] == pytest.approx(11.0)
        assert entry[1] is None
        assert entry[2] is not None

    def test_with_follow_gates_skips_hybrid_floor_at_the_limit(self):
        from evse_controller.planner.dp import PlannerSlot
        from evse_controller.planner.inputs import PlannerInput

        tariff = _build_tariff()
        planner_input = PlannerInput(
            day=datetime(2026, 11, 16).date(),
            slots=(
                PlannerSlot(
                    start=datetime(2026, 11, 16, 12, 0),
                    slot=24,
                    import_p=25.0,
                    export_p=10.0,
                    load_kw=1.0,
                    load_samples=((1.0, 1.0),),
                    load_source="profile",
                    max_discharge_current_a=16.0,
                ),
            ),
            initial_soc=60.0,
            target_soc=None,
            source_name="test",
        )

        updated = tariff._with_follow_gates(
            planner_input, hybrid_floors=[16.0, 15.0]
        )

        entries = updated.slots[0].follow_hybrid_floors
        assert [entry[0] for entry in entries] == [15.0]

    def test_live_component_model_prefers_the_live_file(
        self, tmp_path, monkeypatch
    ):
        live = tmp_path / "live_model.json"
        holdout = tmp_path / "model.json"
        payload = {
            "timezone": "Europe/London",
            "baseload_profile_kw": {"24": 0.3},
            "baseload_overall_kw": 0.3,
            "residual_quantiles_kw": {"0.5": 0.0},
            "solar_model": {
                "kwp": 4.7,
                "latitude": 51.5,
                "longitude": -3.2,
                "performance_ratio": 0.8,
                "inverter_limit_kw": 3.6,
                "shading": {},
            },
            "heatpump_model": {
                "timezone": "Europe/London",
                "bins": {},
                "slot_profiles": {},
                "overall": {"n": 0, "p50": 0.0, "p90": 0.0},
            },
        }
        live.write_text(json.dumps(payload))
        holdout.write_text(json.dumps(payload))
        monkeypatch.setattr(
            Config,
            "LIVE_COMPONENT_MODEL_FILE",
            property(lambda self: live),
        )
        monkeypatch.setattr(
            Config,
            "NET_GRID_MODEL_FILE",
            property(lambda self: holdout),
        )
        tariff = _build_tariff()

        assert tariff._live_component_model() is not None
        assert tariff._component_model_path == live

        live.unlink()
        tariff._component_model = None
        tariff._component_model_path = None
        tariff._component_model_mtime = None

        assert tariff._live_component_model() is not None
        assert tariff._component_model_path == holdout

    def test_live_component_model_honours_runtime_histogram_switch(
        self, tmp_path, monkeypatch
    ):
        from evse_controller.forecasting.heatpump_histogram import (
            HeatPumpHistogramModel,
        )

        live = tmp_path / "live_model.json"
        payload = {
            "timezone": "Europe/London",
            "baseload_profile_kw": {"24": 0.3},
            "baseload_overall_kw": 0.3,
            "residual_quantiles_kw": {"0.5": 0.0},
            "solar_model": {
                "kwp": 4.7,
                "latitude": 51.5,
                "longitude": -3.2,
                "performance_ratio": 0.8,
                "inverter_limit_kw": 3.6,
                "shading": {},
            },
            "heatpump_model": {
                "timezone": "Europe/London",
                "bins": {},
                "slot_profiles": {},
                "overall": {"n": 0, "p50": 0.0, "p90": 0.0},
            },
            "heatpump_histogram_model": HeatPumpHistogramModel(
                timezone="Europe/London"
            ).to_dict(),
            "heatpump_histogram_enabled": True,
        }
        live.write_text(json.dumps(payload))
        flag = {"enabled": True}
        monkeypatch.setattr(
            Config,
            "LIVE_COMPONENT_MODEL_FILE",
            property(lambda self: live),
        )
        monkeypatch.setattr(
            Config,
            "NET_GRID_MODEL_FILE",
            property(lambda self: tmp_path / "missing.json"),
        )
        monkeypatch.setattr(
            Config,
            "LIVE_MODEL_HISTOGRAM_ENABLED",
            property(lambda self: flag["enabled"]),
        )
        tariff = _build_tariff()

        first = tariff._live_component_model()
        assert first is not None and first.uses_histogram
        signature = tariff._component_model_source_signature()

        flag["enabled"] = False
        second = tariff._live_component_model()
        assert second is not None and not second.uses_histogram
        assert tariff._component_model_source_signature() != signature

        flag["enabled"] = True
        third = tariff._live_component_model()
        assert third is not None and third.uses_histogram

    def test_learning_preview_label_is_absent_when_preview_is_off(self):
        tariff = _build_tariff()
        tariff._learning_mode = "off"
        tariff._shadow_enabled = False
        tariff._last_shadow_run = {
            "day": _fixed_test_now().date().isoformat(),
            "slot": 24,
            "actions": [{"slot": 24, "kind": "charge", "current_a": 11.0}],
            "inputs": [{"slot": 24}],
        }

        assert tariff.learning_preview_label() is None

    def test_set_learning_mode_switches_control_and_observer(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()

        assert tariff.set_learning_mode("control_hist") == "control_hist"
        assert tariff._learning_mode == "control_hist"
        assert tariff._shadow_enabled is True
        assert tariff._dp_control_enabled is True

        assert tariff.set_learning_mode("control_comp") == "control_comp"
        assert tariff._dp_control_enabled is True

        assert tariff.set_learning_mode("preview") == "preview"
        assert tariff._shadow_enabled is True
        assert tariff._dp_control_enabled is False

        assert tariff.set_learning_mode("off") == "off"
        assert tariff._shadow_enabled is False
        assert tariff._dp_control_enabled is False

    def test_control_mode_returns_the_dp_action(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        today = tariff.get_current_datetime().date().isoformat()
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[0] == ControlState.CHARGE
        assert result[1] == 7
        assert result[2] == 7
        assert result[3] == "DP: Charge 7A"

    def test_control_mode_retains_the_previous_plan_while_replanning(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        today = tariff.get_current_datetime().date().isoformat()
        # The run was generated in the previous slot, but its horizon
        # already covers the current slot.
        tariff._last_shadow_slot = 23
        tariff._last_shadow_run = {
            "day": today,
            "slot": 23,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[0] == ControlState.CHARGE
        assert result[1] == 7
        assert result[3] == "DP: Charge 7A"

    def test_learning_mode_change_retains_the_previous_plan(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_comp")
        today = tariff.get_current_datetime().date().isoformat()
        baseline = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        component = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "discharge",
                    "current_a": -5.0,
                    "commanded_current_a": 5,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._last_shadow_run = baseline
        tariff._last_component_shadow_run = component
        tariff._live_policy_cells = {"old": "baseline"}
        tariff._component_live_policy_cells = {"old": "component"}

        tariff.set_learning_mode("control_hist")

        # The old runs stay in force until the new mode has been solved; a
        # pending solve must not create a heuristic-fallback gap.
        assert tariff._last_shadow_run is baseline
        assert tariff._last_component_shadow_run is component
        assert tariff._live_policy_cells == {"old": "baseline"}
        assert tariff._component_live_policy_cells == {"old": "component"}
        assert tariff._shadow_force_replan is True
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[3] == "DP: Charge 7A"

    def test_hybrid_mode_change_retains_the_previous_plan(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        today = tariff.get_current_datetime().date().isoformat()
        old_run = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._last_shadow_run = old_run
        tariff._live_policy_cells = {"old": "surface"}

        tariff.set_hybrid_discharge_mode("aggressive")

        assert tariff._last_shadow_run is old_run
        assert tariff._live_policy_cells == {"old": "surface"}
        assert tariff._shadow_force_replan is True
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[3] == "DP: Charge 7A"

    def test_control_mode_uses_an_old_plan_that_still_covers_the_slot(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        now = tariff.get_current_datetime()
        tariff._last_shadow_slot = 23
        tariff._last_shadow_run = {
            "day": now.date().isoformat(),
            "slot": 23,
            "ts": (now - timedelta(hours=3)).isoformat(),
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[0] == ControlState.CHARGE
        assert result[3] == "DP: Charge 7A"

    def test_control_mode_rejects_a_plan_without_the_current_slot(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        now = tariff.get_current_datetime()
        tariff._last_shadow_run = {
            "day": now.date().isoformat(),
            "slot": 23,
            "ts": now.isoformat(),
            "actions": [
                {
                    "slot": 23,
                    "kind": "charge",
                    "current_a": 7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 23}],
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[0] == ControlState.DORMANT
        assert result[1] is None
        assert result[2] is None
        assert result[3] == "DP: plan unavailable, paused"
        assert tariff._last_dp_action is None
        assert tariff.learning_preview_label() == "DP: plan stale, paused"

    def test_dp_discharge_is_blocked_at_the_absolute_floor(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        today = tariff.get_current_datetime().date().isoformat()
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "discharge",
                    "current_a": -7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._discharge_inhibited = True
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(5), 12 * 60)

        assert not str(result[3]).startswith("DP:")
        assert tariff._last_dp_action is None

    def test_dp_discharge_is_blocked_by_the_actual_floor_without_the_flag(
        self, tmp_path, monkeypatch
    ):
        """A retained/estimator plan must not discharge a pack at 16% SoC."""
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        today = tariff.get_current_datetime().date().isoformat()
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "discharge",
                    "current_a": -16.0,
                    "commanded_current_a": 16,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._discharge_inhibited = False
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(16), 12 * 60)

        assert not str(result[3]).startswith("DP:")
        assert tariff._last_dp_action is None
        assert (
            tariff.learning_preview_label()
            == "DP action stopped by SoC guard"
        )

    def test_dp_charge_is_blocked_at_the_actual_ceiling(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        today = tariff.get_current_datetime().date().isoformat()
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 16.0,
                    "commanded_current_a": 16,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(97), 12 * 60)

        assert not str(result[3]).startswith("DP:")
        assert tariff._last_dp_action is None

    def test_general_arc_respects_the_actual_soc_guard(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        today = tariff.get_current_datetime().date().isoformat()
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "general_discharge",
                    "current_min_a": 3.0,
                    "current_max_a": 16.0,
                    "discharge_floor_current_a": 5.0,
                    "discharge_gate_w": 1200.0,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._discharge_inhibited = False
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(16), 12 * 60)

        assert result[0] == ControlState.DORMANT
        assert result[1] is None
        assert result[2] is None
        assert tariff._last_dp_action is None
        assert (
            tariff.learning_preview_label()
            == "DP action stopped by SoC guard"
        )

    @staticmethod
    def _general_discharge_action_run(tariff) -> dict:
        today = tariff.get_current_datetime().date().isoformat()
        return {
            "day": today,
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "general_discharge",
                    "current_min_a": 3.0,
                    "current_max_a": 16.0,
                    "discharge_floor_current_a": 5.0,
                    "discharge_gate_w": 1200.0,
                }
            ],
            "inputs": [{"slot": 24}],
        }

    def test_general_arc_guard_uses_model_soc_when_bms_unknown(
        self, tmp_path, monkeypatch
    ):
        from evse_controller.planner.soc_estimator import SocEstimator

        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff._soc_estimator = SocEstimator(
            35.0,
            capacity_kwh=tariff.SOC_CAPACITY_KWH,
            at=tariff.get_current_datetime(),
        )
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = self._general_discharge_action_run(tariff)
        tariff._discharge_inhibited = False
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(-1), 12 * 60)

        assert result[0] == ControlState.LOAD_FOLLOW_DISCHARGE
        assert tariff._last_dp_action["kind"] == "general_discharge"
        assert tariff._dp_guard_soc(create_test_state(-1)) == pytest.approx(
            35.0
        )

    def test_general_arc_guard_blocks_model_soc_below_floor(
        self, tmp_path, monkeypatch
    ):
        from evse_controller.planner.soc_estimator import SocEstimator

        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff._soc_estimator = SocEstimator(
            10.0,
            capacity_kwh=tariff.SOC_CAPACITY_KWH,
            at=tariff.get_current_datetime(),
        )
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = self._general_discharge_action_run(tariff)
        tariff._discharge_inhibited = False
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(-1), 12 * 60)

        assert result[0] == ControlState.DORMANT
        assert tariff._last_dp_action is None
        assert (
            tariff.learning_preview_label()
            == "DP action stopped by SoC guard"
        )

    @staticmethod
    def _cells_by_soc(
        split_soc,
        *,
        low_kind="charge",
        low_amps=10.0,
        high_kind="discharge",
        high_amps=7.0,
        step=0.1,
    ):
        from types import SimpleNamespace

        def option(kind, amps):
            return SimpleNamespace(
                kind=kind,
                current_a=amps,
                current_min_a=None,
                current_max_a=None,
                follow=False,
                floor_current_a=None,
                gate_w=None,
            )

        count = int(round(100.0 / step)) + 1
        cells = []
        for index in range(count):
            soc = index * step
            if soc < split_soc:
                value = option(low_kind, low_amps)
            else:
                value = option(high_kind, high_amps)
            cells.append(SimpleNamespace(action=value))
        return tuple(cells)

    def test_dp_slot_action_is_committed_until_new_solve_or_slot(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        clock = [fixed]
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff.set_time_functions(datetime_func=lambda: clock[0])
        today = fixed.date()
        step = tariff._soc_step_percent()
        tariff._live_policy_cells = {
            (today, 24): self._cells_by_soc(
                62.0, step=step
            ),
            (today, 25): self._cells_by_soc(
                -1.0,
                high_kind="idle",
                high_amps=0.0,
                step=step,
            ),
        }
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today.isoformat(),
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 10.0,
                    "commanded_current_a": 10,
                },
                {
                    "slot": 25,
                    "kind": "idle",
                    "current_a": 0.0,
                    "commanded_current_a": 0,
                },
            ],
            "inputs": [{"slot": 24}, {"slot": 25}],
        }
        tariff._soc_estimator = SimpleNamespace(soc_percent=60.0)
        monkeypatch.setattr(
            tariff,
            "_update_soc_estimator",
            lambda state, now: tariff._soc_estimator,
        )
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        first = tariff.get_control_state(create_test_state(60), 12 * 60)
        assert first[3] == "DP: Charge 10A"
        assert tariff.learning_preview_label() == "DP: Charge 10A"

        # Ordinary SoC movement into another policy cell does not re-roll it.
        tariff._soc_estimator.soc_percent = 64.0
        held = tariff.get_control_state(create_test_state(64), 12 * 60)
        assert held[3] == "DP: Charge 10A"

        # A genuine new solve refreshes the slot action immediately.
        tariff._dp_plan_revision += 1
        refreshed = tariff.get_control_state(
            create_test_state(64), 12 * 60
        )
        assert refreshed[3] == "DP: Discharge 7A"

        # A new half-hour slot also starts from a fresh policy lookup.
        clock[0] = fixed + timedelta(minutes=30)
        next_slot = tariff.get_control_state(
            create_test_state(64), 12 * 60 + 30
        )
        assert next_slot[3] == "DP: Idle"

    def test_dp_slot_commitment_resets_on_control_event_and_evse_fault(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff.set_time_functions(datetime_func=lambda: fixed)
        today = fixed.date()
        tariff._live_policy_cells = {
            (today, 24): self._cells_by_soc(
                62.0, step=tariff._soc_step_percent()
            ),
        }
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today.isoformat(),
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 10.0,
                    "commanded_current_a": 10,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._soc_estimator = SimpleNamespace(soc_percent=60.0)
        monkeypatch.setattr(
            tariff,
            "_update_soc_estimator",
            lambda state, now: tariff._soc_estimator,
        )
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        connected = create_test_state(60)
        connected.evse_state = EvseState.CHARGING
        assert (
            tariff.get_control_state(connected, 12 * 60)[3]
            == "DP: Charge 10A"
        )
        tariff._soc_estimator.soc_percent = 64.0
        moved = create_test_state(64)
        moved.evse_state = EvseState.CHARGING
        assert (
            tariff.get_control_state(moved, 12 * 60)[3]
            == "DP: Charge 10A"
        )

        # A dashboard/system override invalidates the commitment even
        # though the slot and EVSE connection are unchanged.
        tariff.note_control_event("override")
        assert tariff._dp_slot_action is None
        after_override = tariff.get_control_state(moved, 12 * 60)
        assert after_override[3] == "DP: Discharge 7A"

        # A fresh solve puts a charge action back on the slot; an EVSE fault
        # then invalidates it and refreshes at the current SoC.
        tariff._soc_estimator.soc_percent = 60.0
        tariff._dp_plan_revision += 1
        connected_60 = create_test_state(60)
        connected_60.evse_state = EvseState.CHARGING
        assert (
            tariff.get_control_state(connected_60, 12 * 60)[3]
            == "DP: Charge 10A"
        )
        tariff._soc_estimator.soc_percent = 64.0
        assert (
            tariff.get_control_state(moved, 12 * 60)[3]
            == "DP: Charge 10A"
        )
        fault = create_test_state(64)
        fault.evse_state = EvseState.STANDBY
        fault_result = tariff.get_control_state(fault, 12 * 60)
        assert fault_result[3] == "DP: Discharge 7A"

        # Disconnect and reconnect likewise invalidate the committed action.
        tariff.note_control_event("reset")
        tariff._soc_estimator.soc_percent = 60.0
        connected_60 = create_test_state(60)
        connected_60.evse_state = EvseState.CHARGING
        assert (
            tariff.get_control_state(connected_60, 12 * 60)[3]
            == "DP: Charge 10A"
        )
        tariff._soc_estimator.soc_percent = 64.0
        assert (
            tariff.get_control_state(moved, 12 * 60)[3]
            == "DP: Charge 10A"
        )
        departed = create_test_state(64)
        departed.evse_state = EvseState.DISCONNECTED
        assert (
            tariff.get_control_state(departed, 12 * 60)[3]
            == "DP: Discharge 7A"
        )
        returned = create_test_state(64)
        returned.evse_state = EvseState.CHARGING
        assert (
            tariff.get_control_state(returned, 12 * 60)[3]
            == "DP: Discharge 7A"
        )

    def test_dp_requirements_change_clears_committed_slot_action(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        today, _ = self._prepare_shadow_tariff(tariff, tmp_path)
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff._learning_mode = "control_hist"
        tariff._dp_requirements_signature = (None, ())
        tariff._dp_slot_key = (today, 24)
        tariff._dp_slot_action = {
            "slot": 24,
            "kind": "charge",
            "current_a": 7.0,
        }
        tariff._dp_slot_plan_revision = tariff._dp_plan_revision
        tariff._last_dp_action = dict(tariff._dp_slot_action)
        session = EnergySession(
            FREE_IMPORT,
            fixed.replace(hour=13, minute=0),
            fixed.replace(hour=14, minute=0),
        )
        tariff.session_store = SimpleNamespace(sessions=[session])
        monkeypatch.setattr(
            tariff,
            "_with_follow_gates",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("stop after invalidation")
            ),
        )

        tariff._shadow_plan(create_test_state(60), 24, fixed)

        assert tariff._dp_slot_action is None
        assert tariff._dp_slot_key is None
        assert tariff._last_dp_action is None

    def test_blocked_dp_action_stops_instead_of_heuristic_opposite(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        now = tariff.get_current_datetime()
        today = now.date()
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today.isoformat(),
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 10.0,
                    "commanded_current_a": 10,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._live_policy_cells = {
            (today, 24): self._cells_by_soc(
                -1.0,
                high_kind="charge",
                high_amps=10.0,
                step=tariff._soc_step_percent(),
            ),
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)
        monkeypatch.setattr(
            tariff,
            "_decide_control_state",
            lambda state, minute: (
                ControlState.DISCHARGE,
                9,
                9,
                "heuristic opposite action",
            ),
        )

        result = tariff.get_control_state(create_test_state(97), 12 * 60)

        assert result[0] == ControlState.DORMANT
        assert result[1] is None
        assert result[2] is None
        assert "stopped" in result[3]
        assert tariff._last_dp_action is None
        assert (
            tariff.learning_preview_label()
            == "DP action stopped by SoC guard"
        )

    def test_dp_charge_stop_target_uses_bms_and_latches_until_invalidation(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        fixed = _fixed_test_now().replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        with patch.object(
            IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
        ):
            tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff.set_time_functions(datetime_func=lambda: fixed)
        today = fixed.date()
        option = SimpleNamespace(
            kind="charge",
            current_a=16.0,
            current_min_a=16.0,
            current_max_a=16.0,
            follow=False,
            floor_current_a=None,
            gate_w=None,
            stop_soc_percent=90.0,
            charge_fraction=0.5,
        )
        cells = tuple(
            SimpleNamespace(action=option)
            for _ in range(
                int(round(100 / tariff._soc_step_percent())) + 1
            )
        )
        tariff._live_policy_cells = {(today, 24): cells}
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today.isoformat(),
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 16.0,
                    "commanded_current_a": 16,
                    "stop_soc_percent": 90.0,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._soc_estimator = SimpleNamespace(soc_percent=85.0)
        monkeypatch.setattr(
            tariff,
            "_update_soc_estimator",
            lambda state, now: tariff._soc_estimator,
        )
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        charging = tariff.get_control_state(
            create_test_state(88), 12 * 60
        )
        assert charging[0] == ControlState.CHARGE
        assert charging[1] == 16
        assert charging[2] == 16
        assert charging[3] == "DP: Charge 16A to 90%"
        assert tariff._last_dp_action["stop_soc_percent"] == 90.0
        assert tariff._last_dp_action["charge_fraction"] == 0.5
        assert tariff.learning_preview_label() == "DP: Charge 16A to 90%"

        # The BMS, not the estimator, decides when the target is reached.
        stopped = tariff.get_control_state(
            create_test_state(90), 12 * 60
        )
        assert stopped[0] == ControlState.DORMANT
        assert stopped[1] is None
        assert stopped[2] is None
        assert stopped[3] == "DP: Charge stopped at 90%"
        assert tariff._last_dp_action is None
        assert (
            tariff.learning_preview_label()
            == "DP: Charge stopped at 90%"
        )

        # BMS jitter below the target does not restart within the same slot.
        held = tariff.get_control_state(
            create_test_state(89), 12 * 60
        )
        assert held[0] == ControlState.DORMANT
        assert held[3] == "DP: Charge stopped at 90%"

        # A new solve clears the latch; the stop check still uses BMS 88
        # even though the estimator is now above the target.
        tariff._soc_estimator.soc_percent = 95.0
        tariff._dp_plan_revision += 1
        restarted = tariff.get_control_state(
            create_test_state(88), 12 * 60
        )
        assert restarted[0] == ControlState.CHARGE
        assert restarted[3] == "DP: Charge 16A to 90%"

    def test_active_vehicle_model_is_loaded_and_passed_to_planner(
        self, tmp_path, monkeypatch
    ):
        from evse_controller.vehicle_model_fit import VehicleModelStore
        from evse_controller.vehicle_profiles import vehicle_profiles

        model = {
            "capacity_soc_percent": [0.0, 50.0, 100.0],
            "capacity_wh_per_percent": [300.0, 400.0, 500.0],
            "active_load_kw": 0.1,
            "current_a": [3.0, 10.0, 16.0],
            "charge": {
                "efficiency": [0.6, 0.85, 0.88],
                "ac_power_kw": [0.74, 2.42, 3.15],
            },
            "discharge": {
                "efficiency": [0.73, 0.92, 0.94],
                "ac_power_kw": [0.72, 2.41, 3.53],
            },
        }
        profile = vehicle_profiles.current_profile()
        vehicle_id = str(profile.get("id") or "legacy")
        VehicleModelStore().save(
            {"vehicle_id": vehicle_id, "active": model}
        )
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )

        tariff = _build_tariff()
        planner = tariff._make_shadow_planner()

        assert tariff.VEHICLE_MODEL == model
        assert planner.vehicle_model == model
        assert planner._state_energy_kwh is not None
        assert tariff.shadow_planner_spec()["vehicle_model"] == model

    def test_tail_value_curve_is_built_cached_and_used_by_planner(
        self, tmp_path
    ):
        from datetime import timezone
        from types import SimpleNamespace

        from evse_controller.agile_tail_value import (
            load_tail_value_model,
            record_price_rates,
        )
        from evse_controller.utils.config import config

        tariff = _build_tariff()
        tariff.dynamic_import = False
        tariff.dynamic_export = True
        tariff._load_profile.set_directory(tmp_path / "load_profile")
        anchor = tariff.get_current_datetime().date()
        for lag in range(8):
            day = anchor - timedelta(days=lag)
            rates = []
            for slot in range(48):
                start = datetime.combine(day, time.min) + timedelta(
                    minutes=30 * slot
                )
                rates.append(
                    {
                        "start": start.replace(tzinfo=timezone.utc),
                        "end": (
                            start + timedelta(minutes=30)
                        ).replace(tzinfo=timezone.utc),
                        "rate": 5.0 + (slot % 12) * 0.4,
                    }
                )
            record_price_rates(
                config.AGILE_PRICE_HISTORY_DIR,
                series="export",
                region=tariff.region,
                product_code=tariff.tariff_code,
                rates=rates,
            )
        planner_input = SimpleNamespace(
            slots=[
                SimpleNamespace(
                    start=datetime.combine(anchor, time.min)
                    + timedelta(hours=12)
                )
            ]
        )

        tariff._refresh_tail_value_model(planner_input)

        model = tariff._active_tail_model
        assert model is not None
        assert model["tail_days"] == 6
        assert len(model["terminal_credit_p"]) == int(
            round(100 / tariff._soc_step_percent())
        ) + 1
        assert load_tail_value_model(
            config.AGILE_TAIL_VALUE_DIR, model["model_id"]
        ) is not None
        spec = tariff.shadow_planner_spec()
        assert spec["tail_value_model"]["model_id"] == model["model_id"]
        planner = tariff._make_shadow_planner()
        assert planner._terminal_credit_curve is not None
        assert tariff._make_shadow_planner(
            target_soc_percent=97.0
        )._terminal_credit_curve is None
        tail_planner = tariff._make_tail_planner()
        assert tail_planner.fixed_discharge_max_only is False
        from evse_controller.planner.dp import PlannerSlot

        sample_slot = PlannerSlot(
            start=anchor and datetime.combine(anchor, time.min),
            slot=0,
            import_p=20.0,
            export_p=5.0,
            load_kw=0.5,
            max_charge_current_a=16.0,
            max_discharge_current_a=16.0,
        )
        discharge_currents = {
            template.current_a
            for template in tail_planner._action_templates(sample_slot)
            if template.kind == "discharge"
        }
        assert len(discharge_currents) == 14

    def test_missing_history_starts_background_backfill(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace
        import threading

        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )
        from evse_controller.utils.config import Config

        monkeypatch.setattr(
            Config,
            "AGILE_HISTORY_AUTO_BACKFILL",
            property(lambda self: True),
        )
        tariff = _build_tariff()
        tariff.dynamic_import = False
        tariff.dynamic_export = True
        tariff._load_profile.set_directory(tmp_path / "load_profile")
        called = threading.Event()
        captured = {}

        def fake_backfill(directory, *, region, series_products, **kwargs):
            captured.update(
                directory=directory,
                region=region,
                series_products=series_products,
            )
            called.set()
            return {"export": {"days_updated": 30}}

        monkeypatch.setattr(
            module, "backfill_price_history", fake_backfill
        )
        anchor = tariff.get_current_datetime().date()
        planner_input = SimpleNamespace(
            slots=[
                SimpleNamespace(
                    start=datetime.combine(anchor, time.min)
                    + timedelta(hours=12)
                )
            ]
        )

        tariff._refresh_tail_value_model(planner_input)

        assert called.wait(2.0)
        thread = tariff._agile_backfill_thread
        if thread is not None:
            thread.join(timeout=2.0)
        assert captured["region"] == tariff.region
        assert "export" in captured["series_products"]
        assert tariff._shadow_force_replan is True

    def test_control_comp_uses_the_component_run(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_comp")
        today = tariff.get_current_datetime().date().isoformat()
        tariff._last_shadow_slot = 24
        tariff._last_shadow_run = {
            "day": today,
            "slot": 24,
            "load_source": "recorded",
            "actions": [
                {
                    "slot": 24,
                    "kind": "charge",
                    "current_a": 7.0,
                    "commanded_current_a": 7,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        tariff._last_component_shadow_run = {
            "day": today,
            "slot": 24,
            "load_source": "component",
            "actions": [
                {
                    "slot": 24,
                    "kind": "discharge",
                    "current_a": 5.0,
                    "commanded_current_a": 5,
                }
            ],
            "inputs": [{"slot": 24}],
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[0] == ControlState.DISCHARGE
        assert result[1] == 5
        assert result[2] == 5
        assert result[3] == "DP: Discharge 5A"

    def test_control_mode_pauses_without_a_dp_plan(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff._last_shadow_slot = -1
        tariff._last_shadow_run = None
        tariff._last_dp_action = {
            "slot": 24,
            "kind": "charge",
            "current_a": 7.0,
            "commanded_current_a": 7,
        }
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[0] == ControlState.DORMANT
        assert result[1] is None
        assert result[2] is None
        assert result[3] == "DP: plan unavailable, paused"
        assert tariff._last_dp_action is None
        assert (
            tariff.learning_preview_label()
            == "DP: plan unavailable, paused"
        )

    def test_control_mode_error_pauses_instead_of_heuristic(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        monkeypatch.setattr(tariff, "_shadow_plan", lambda *args: None)
        monkeypatch.setattr(
            tariff,
            "_dp_control_result",
            lambda *args: (_ for _ in ()).throw(
                RuntimeError("planner failed")
            ),
        )

        result = tariff.get_control_state(create_test_state(60), 12 * 60)

        assert result[0] == ControlState.DORMANT
        assert result[1] is None
        assert result[2] is None
        assert result[3] == "DP: control error, paused"
        assert tariff._last_dp_action is None
        assert (
            tariff.learning_preview_label()
            == "DP: control error, paused"
        )

    def test_initial_plan_building_label_is_paused(self):
        tariff = _build_tariff()
        tariff.set_learning_mode("control_hist")
        tariff._shadow_enabled = True
        tariff._last_shadow_run = None
        tariff._dp_plan_building = True

        assert (
            tariff.learning_preview_label()
            == "DP: initial plan building, paused"
        )

    def test_dp_control_does_not_configure_heuristic_ranges(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff.set_learning_mode("control_hist")
        tariff.SMART_OCPP_OPERATION = False
        tariff._last_dp_action = None
        controller = Mock()

        tariff.set_home_demand_levels(
            controller, create_test_state(60), 12 * 60
        )

        assert controller.mock_calls == []

    def test_dp_follow_action_sets_the_load_follow_ranges(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff.SMART_OCPP_OPERATION = False
        tariff._last_dp_action = {
            "slot": 24,
            "kind": "follow_house_conservative",
            "current_min_a": 3.0,
            "current_max_a": 12.0,
        }
        tariff._last_shadow_run = {
            "day": tariff.get_current_datetime().date().isoformat(),
            "slot": 24,
            "actions": [dict(tariff._last_dp_action)],
            "inputs": [
                {"slot": 24, "follow_conservative_gate_w": 830.0}
            ],
        }
        controller = Mock()

        tariff.set_home_demand_levels(
            controller, create_test_state(60), 12 * 60
        )

        controller.setDischargeCurrentRange.assert_called_once_with(
            3, tariff.MAX_DISCHARGE_CURRENT
        )
        controller.setDischargeCurrentBias.assert_called_once_with(
            tariff.CONSERVATIVE_DISCHARGE_BIAS_A
        )
        controller.setDischargeActivationPower.assert_called_once_with(
            pytest.approx(830.0)
        )

    def test_dp_follow_solar_action_gates_on_its_own_floor(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff._last_dp_action = {
            "slot": 24,
            "kind": "follow_solar",
            "current_min_a": 4.0,
            "current_max_a": 9.0,
        }
        controller = Mock()

        tariff.set_home_demand_levels(
            controller, create_test_state(60), 12 * 60
        )

        controller.setChargeCurrentRange.assert_called_once_with(
            4, tariff.MAX_CHARGE_CURRENT
        )
        controller.setChargeCurrentBias.assert_called_once_with(-0.5)
        controller.setChargeActivationPower.assert_called_once_with(
            pytest.approx(960.0)
        )

    def test_charge_activation_uses_the_measured_voltage(self):
        tariff = _build_tariff()
        power = Mock()
        power.ch1Watts = 0.0
        power.ch2Watts = 0.0
        power.voltage = 230.0
        power.soc = 60
        tariff.evseController = Mock()
        tariff.evseController.current_grid_power = power

        assert tariff._charge_activation_w_for_current(3) == pytest.approx(
            690.0
        )

    def test_charge_activation_defaults_to_240_without_a_sample(self):
        tariff = _build_tariff()

        assert tariff._charge_activation_w_for_current(3) == pytest.approx(
            720.0
        )

    def test_dp_bidirectional_follow_is_not_capped_by_the_modelled_current(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff._last_dp_action = {
            "slot": 24,
            "kind": "follow_bidirectional_conservative",
            "current_a": 0.0,
            "current_min_a": -5.0,
            "current_max_a": 5.0,
        }
        tariff._last_shadow_run = {
            "day": tariff.get_current_datetime().date().isoformat(),
            "slot": 24,
            "actions": [dict(tariff._last_dp_action)],
            "inputs": [
                {"slot": 24, "follow_conservative_gate_w": 830.0}
            ],
        }
        controller = Mock()

        tariff.set_home_demand_levels(
            controller, create_test_state(60), 12 * 60
        )

        controller.setDischargeCurrentRange.assert_called_once_with(
            3, tariff.MAX_DISCHARGE_CURRENT
        )
        controller.setChargeCurrentRange.assert_called_once_with(
            3, tariff.MAX_CHARGE_CURRENT
        )
        controller.setDischargeCurrentBias.assert_called_once_with(
            tariff.CONSERVATIVE_DISCHARGE_BIAS_A
        )
        controller.setDischargeActivationPower.assert_called_once_with(
            pytest.approx(830.0)
        )

    def test_dp_hybrid_aggressive_sets_floor_and_gate(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            IOctGoWithAgileOutgoingTariff,
            "ENABLE_SHADOW_PLANNER",
            True,
        )
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        tariff.set_learning_mode("control_hist")
        tariff.SMART_OCPP_OPERATION = False
        action = {
            "slot": 24,
            "kind": "follow_house_floor_aggressive",
            "floor_current_a": 11.0,
            "current_min_a": 11.0,
            "current_max_a": 16.0,
        }
        tariff._last_dp_action = dict(action)
        tariff._last_shadow_run = {
            "day": tariff.get_current_datetime().date().isoformat(),
            "slot": 24,
            "actions": [dict(action)],
            "inputs": [
                {
                    "slot": 24,
                    "follow_hybrid_floors": [[11.0, None, 720.0]],
                }
            ],
        }
        controller = Mock()

        tariff.set_home_demand_levels(
            controller, create_test_state(60), 12 * 60
        )

        controller.setDischargeCurrentRange.assert_called_once_with(
            11, tariff.MAX_DISCHARGE_CURRENT
        )
        controller.setDischargeCurrentBias.assert_called_once_with(
            tariff.AGGRESSIVE_DISCHARGE_BIAS_A
        )
        controller.setDischargeActivationPower.assert_called_once_with(
            720.0
        )
        control = tariff._dp_action_control(action)
        assert control[0] == ControlState.LOAD_FOLLOW_DISCHARGE
        assert control[1] == 11
        assert control[2] == 16

    def test_learning_preview_label_shows_dp_action_in_control_mode(
        self,
    ):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=12, minute=10, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff._learning_mode = "control_hist"
        tariff._shadow_enabled = True
        tariff._last_shadow_slot = 24
        tariff._last_dp_action = {
            "slot": 24,
            "kind": "charge",
            "current_a": 7.0,
        }
        tariff._last_shadow_run = {
            "day": fixed.date().isoformat(),
            "slot": 24,
            "actions": [
                {"slot": 24, "kind": "charge", "current_a": 7.0}
            ],
            "inputs": [{"slot": 24}],
        }

        assert tariff.learning_preview_label() == "DP: Charge 7A"

    def test_dp_label_shows_live_policy_action_not_recorded_path(
        self,
    ):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=12, minute=10, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff._learning_mode = "control_comp"
        tariff._shadow_enabled = True
        tariff._last_shadow_slot = 24
        # The recorded path was solved with an aggressive gate, but the live
        # policy lookup at the current SoC is conservative.
        tariff._last_dp_action = {
            "slot": 24,
            "kind": "follow_bidirectional_conservative",
            "current_a": -0.5,
            "current_min_a": -4.0,
            "current_max_a": 3.0,
        }
        tariff._last_component_shadow_run = {
            "day": fixed.date().isoformat(),
            "slot": 24,
            "actions": [
                {
                    "slot": 24,
                    "kind": "follow_bidirectional_aggressive",
                    "current_a": 0.0,
                    "current_min_a": -4.0,
                    "current_max_a": 3.0,
                }
            ],
            "inputs": [
                {
                    "slot": 24,
                    "voltage": 245.0,
                    "min_discharge_a": 3.0,
                    "follow_aggressive_gate_w": 25.0,
                    "follow_conservative_gate_w": 733.0,
                }
            ],
        }

        assert tariff.learning_preview_label() == (
            "DP: Bidir solar from +3A house cons from 733W"
        )

    def test_disabled_shadow_planner_records_nothing(self, tmp_path):
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        today = _fixed_test_now().date()
        TestDecisionSnapshot._set_time(tariff, 12, 0)

        tariff.get_control_state(create_test_state(60), 12 * 60)

        assert tariff._shadow_enabled is False
        assert tariff._history.runs_for_day(today) == []
        assert tariff._history.soc_samples_for_day(today) == []

    def test_estimator_failure_does_not_break_control(self, tmp_path):
        tariff = _build_tariff()
        tariff._history.set_directory(tmp_path / "history")
        TestDecisionSnapshot._set_time(tariff, 12, 0)

        def boom(*args, **kwargs):
            raise RuntimeError("estimator failed")

        tariff._update_soc_estimator = boom

        result = tariff.get_control_state(
            create_test_state(60), 12 * 60
        )

        assert isinstance(result, tuple)
        assert result[0] is not None

    def test_shadow_planner_is_disabled_by_default(self):
        tariff = _build_tariff()
        assert tariff._shadow_enabled is False


class TestHighValueExportRecharge:
    @pytest.fixture(autouse=True)
    def _low_bulk_floor(self, monkeypatch):
        """These recharge cases use the old priority-export headroom."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 25)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 25)

    def test_low_soc_plans_peak_charge_before_high_export(self):
        tariff = _build_tariff()
        tariff._shadow_enabled = False
        TestDecisionSnapshot._set_time(tariff, 12, 0)

        rates = []
        for rate in tariff.agile_rates:
            slot = rate['start'].hour * 2 + (
                1 if rate['start'].minute == 30 else 0
            )
            updated = dict(rate)
            updated['rate'] = 90.0 if 36 <= slot <= 41 else 5.0
            rates.append(updated)
        tariff.agile_rates = rates

        planned_exports = tariff.calculate_export_plan(30)
        charge_slots = {
            slot
            for slot, action in tariff._planned_slot_actions.items()
            if action == "charge"
        }

        assert planned_exports
        assert set(planned_exports) & set(range(36, 42))
        assert tariff._planned_import_slots
        assert charge_slots & set(range(24, 36))

        html = tariff.get_dashboard_html()
        assert "data-import=\"True\"" in html
        assert ">IM<" in html
        assert "Planned import / charge (IM)" in html

    def test_peak_recharge_charges_at_max(self):
        tariff = _build_tariff()
        tariff._shadow_enabled = False
        TestDecisionSnapshot._set_time(tariff, 12, 0)
        rates = []
        for rate in tariff.agile_rates:
            slot = rate['start'].hour * 2 + (
                1 if rate['start'].minute == 30 else 0
            )
            updated = dict(rate)
            updated['rate'] = 90.0 if 36 <= slot <= 41 else 5.0
            rates.append(updated)
        tariff.agile_rates = rates
        tariff._planned_slot_actions = {24: "charge"}
        tariff._planned_import_slots = [24]
        tariff._planned_export_slots = [36]
        # Keep the manual action map: this test is about the live branch, not
        # about recalculating the plan.
        tariff._last_plan_slot = 24
        tariff._plan_cache = [36]
        tariff._prev_battery_level = 30

        control_state, minimum, maximum, _ = tariff.get_control_state(
            create_test_state(30), 12 * 60
        )

        assert control_state == ControlState.CHARGE
        assert minimum == maximum == config.WALLBOX_MAX_CHARGE_CURRENT


class TestStandardOctopusGo:
    """Standard Go is the same controller with a 00:30 cheap window."""

    @pytest.fixture(autouse=True)
    def _standard_go(self, monkeypatch):
        tariffs = config._config_data.setdefault("tariffs", {})
        monkeypatch.setitem(tariffs, "preset", "octopus_go")
        for side, tier, value in (
            ("import", "standard", 31.42),
            ("import", "cheap", 8.50),
            ("import", "peak", 31.42),
            ("export", "standard", 15.0),
            ("export", "cheap", 15.0),
            ("export", "peak", 15.0),
        ):
            prices = config._config_data.setdefault("prices", {}).setdefault(
                side, {}
            )
            monkeypatch.setitem(prices, tier, value)
        # Keep this class independent of floor values another test left in
        # the shared config.
        monkeypatch.setattr(config, "HARD_FLOOR_SOC", 25)
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 45)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 50)

    def test_cheap_window_is_0030_to_0530(self):
        tariff = _build_tariff()

        assert tariff.is_off_peak(0) is False
        assert tariff.is_off_peak(30) is True
        assert tariff.is_off_peak(5 * 60 + 29) is True
        assert tariff.is_off_peak(5 * 60 + 30) is False
        assert tariff.is_off_peak(23 * 60 + 45) is False
        assert tariff.time_of_use["low"]["start"] == "00:30"
        assert tariff.time_of_use["low"]["end"] == "05:30"

    def test_ocpp_is_not_auto_triggered(self, monkeypatch):
        monkeypatch.setattr(config, "IOCTGO_SMART_OCPP_OPERATION", True)
        tariff = _build_tariff()
        queue = Mock()
        tariff.command_queue = queue

        assert tariff.AUTO_OCPP_SUPPORTED is False
        assert tariff.SMART_OCPP_OPERATION is False
        assert tariff.should_enable_ocpp_due_to_soc(
            create_test_state(10)
        ) is False
        assert tariff.should_enable_ocpp_due_to_time(23 * 60 + 45) is False

        tariff._ocpp_check_turn_on(create_test_state(10), 23 * 60 + 45)
        queue.put.assert_not_called()

    def test_manual_ocpp_uses_the_actual_slot_price(self):
        tariff = _build_tariff()
        day = _fixed_test_now().date()

        assert tariff.ocpp_import_price_p(day, 2) == pytest.approx(
            tariff._import_cheap_p()
        )
        assert tariff.ocpp_import_price_p(day, 24) == pytest.approx(
            tariff._current_import_rate_p(12 * 60)
        )

    def test_fixed_export_rates_feed_the_planner(self, monkeypatch):
        tariff = _build_tariff()
        monkeypatch.setattr(
            tariff, "_conservative_would_activate", lambda slot: False
        )

        rates = tariff._today_rates()
        assert len(rates) == 48
        assert all(rate["rate"] == pytest.approx(15.0) for rate in rates)

        plan = tariff.calculate_export_plan(90)
        assert plan
        assert all(
            tariff._planned_slot_actions[slot] == "export"
            for slot in plan
        )

    def test_dashboard_uses_the_fixed_export_label(self):
        tariff = _build_tariff()

        html = tariff.get_dashboard_html()

        assert "Export tariff" in html
        assert "Agile Outgoing Export" not in html


class TestCosyOctopusShared:
    """Cosy Octopus is the same controller with three cheap bands and a peak."""

    @pytest.fixture(autouse=True)
    def _cosy(self, monkeypatch):
        tariffs = config._config_data.setdefault("tariffs", {})
        monkeypatch.setitem(tariffs, "preset", "cosy")
        for side, tier, value in (
            ("import", "standard", 28.75),
            ("import", "cheap", 14.10),
            ("import", "peak", 43.13),
            ("export", "standard", 15.0),
            ("export", "cheap", 15.0),
            ("export", "peak", 15.0),
        ):
            prices = config._config_data.setdefault("prices", {}).setdefault(
                side, {}
            )
            monkeypatch.setitem(prices, tier, value)
        monkeypatch.setattr(config, "MAX_CHARGE_PERCENT", 90)
        monkeypatch.setattr(config, "SOLAR_PERIOD_MAX_CHARGE", 80)

    @staticmethod
    def _at(tariff, hour, minute=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        return fixed

    def test_cheap_and_peak_windows(self):
        tariff = _build_tariff()

        for minute in (4 * 60 + 30, 13 * 60 + 30, 22 * 60 + 30):
            assert tariff.is_off_peak(minute) is True
        assert tariff.is_off_peak(12 * 60) is False
        assert tariff.is_off_peak(16 * 60 + 30) is False
        assert tariff.is_expensive_period(16 * 60 + 30) is True
        assert tariff.is_expensive_period(12 * 60) is False

    def test_afternoon_charge_cap_is_cosy_only(self):
        tariff = _build_tariff()

        assert tariff.charge_cap_percent(13 * 60 + 30) == 80
        assert tariff.charge_cap_percent(22 * 60 + 30) == 90

        config.TARIFF_PRESET = "iog_agile"
        iog = _build_tariff()
        assert iog.charge_cap_percent(13 * 60 + 30) == 90

    def test_off_peak_charge_respects_the_afternoon_cap(self):
        tariff = _build_tariff()

        self._at(tariff, 13, 30)
        afternoon, _, _, _ = tariff.get_control_state(
            create_test_state(85), 13 * 60 + 30
        )
        assert afternoon == ControlState.DORMANT

        self._at(tariff, 22, 30)
        evening, _, _, _ = tariff.get_control_state(
            create_test_state(85), 22 * 60 + 30
        )
        assert evening == ControlState.CHARGE

    def test_self_use_value_uses_the_peak_ahead(self):
        tariff = _build_tariff()
        self._at(tariff, 10, 0)

        assert tariff._best_remaining_import_p() == pytest.approx(43.13)
        round_trip = tariff.EFFICIENCY_MODEL.round_trip_efficiency(
            tariff.SOLAR_CHARGE_REFERENCE_CURRENT,
            tariff.SELF_USE_DISCHARGE_REFERENCE_CURRENT,
        )
        assert tariff.self_use_value_threshold_p() == pytest.approx(
            (43.13 - tariff.MIN_PROFIT_MARGIN_P_PER_KWH) * round_trip
        )

        self._at(tariff, 20, 0)
        assert tariff._best_remaining_import_p() == pytest.approx(28.75)

    def test_peak_slot_uses_the_peak_import_price(self):
        tariff = _build_tariff()
        self._at(tariff, 16, 30)

        assert tariff._current_import_rate_p(16 * 60 + 30) == pytest.approx(
            43.13
        )
        state = create_test_state(60)
        control_state, _, _, _ = tariff.get_control_state(
            state, 16 * 60 + 30
        )
        assert control_state != ControlState.DORMANT
        assert tariff._decision_snapshot.import_rate_p == pytest.approx(43.13)

    def test_ocpp_is_not_auto_triggered(self, monkeypatch):
        monkeypatch.setattr(config, "IOCTGO_SMART_OCPP_OPERATION", True)
        tariff = _build_tariff()
        queue = Mock()
        tariff.command_queue = queue

        assert tariff.AUTO_OCPP_SUPPORTED is False
        assert tariff.SMART_OCPP_OPERATION is False
        assert tariff.should_enable_ocpp_due_to_soc(
            create_test_state(10)
        ) is False
        assert tariff.should_enable_ocpp_due_to_time(16 * 60 + 30) is False

        tariff._ocpp_check_turn_on(create_test_state(10), 16 * 60 + 30)
        queue.put.assert_not_called()

        # A manual OCPP slot is booked at its actual time-of-use price.
        day = _fixed_test_now().date()
        assert tariff.ocpp_import_price_p(day, 33) == pytest.approx(43.13)

    def test_zero_export_rate_can_be_selected(self, monkeypatch):
        monkeypatch.setattr(config, "EXPORT_SOURCE", "zero")
        tariff = _build_tariff()

        rates = tariff._today_rates()
        assert len(rates) == 48
        assert all(rate["rate"] == 0.0 for rate in rates)
        assert "Zero-rate export" in tariff.get_dashboard_html()
        assert tariff.calculate_export_plan(90) == []

    def test_agile_export_can_be_selected_for_cosy(self, monkeypatch):
        monkeypatch.setattr(config, "EXPORT_SOURCE", "agile")
        tariff = _build_tariff()

        assert tariff.dynamic_export is True
        assert tariff._today_rates()


class TestFluxShared:
    """Flux is coupled: one import/export product on the shared controller."""

    @pytest.fixture(autouse=True)
    def _flux(self, monkeypatch):
        tariffs = config._config_data.setdefault("tariffs", {})
        monkeypatch.setitem(tariffs, "preset", "flux")
        for side, tier, value in (
            ("import", "standard", 26.73),
            ("import", "cheap", 16.14),
            ("import", "peak", 37.33),
            ("export", "standard", 11.10),
            ("export", "cheap", 4.71),
            ("export", "peak", 30.26),
        ):
            prices = config._config_data.setdefault("prices", {}).setdefault(
                side, {}
            )
            monkeypatch.setitem(prices, tier, value)

    @staticmethod
    def _at(tariff, hour, minute=0):
        fixed = _fixed_test_now().replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        return fixed

    def test_import_and_export_windows_are_coupled(self):
        tariff = _build_tariff()
        day = _fixed_test_now().date()

        assert tariff.is_off_peak(2 * 60 + 30) is True
        assert tariff.is_expensive_period(16 * 60 + 30) is True
        assert tariff.import_price_p(day, 4) == pytest.approx(16.14)
        assert tariff.import_price_p(day, 33) == pytest.approx(37.33)
        assert tariff.export_price_p(day, 4) == pytest.approx(4.71)
        assert tariff.export_price_p(day, 33) == pytest.approx(30.26)

    def test_export_source_override_is_ignored(self, monkeypatch):
        monkeypatch.setattr(config, "EXPORT_SOURCE", "zero")
        tariff = _build_tariff()
        day = _fixed_test_now().date()

        assert tariff.export_price_p(day, 33) == pytest.approx(30.26)
        assert tariff.dynamic_export is False

    def test_peak_export_is_a_priority_slot(self):
        tariff = _build_tariff()
        self._at(tariff, 12, 0)

        assert 33 in tariff._export_priority_slots(24)

    def test_off_peak_charges_and_peak_does_not_idle(self):
        tariff = _build_tariff()

        self._at(tariff, 2, 30)
        morning, _, _, _ = tariff.get_control_state(
            create_test_state(50), 2 * 60 + 30
        )
        assert morning == ControlState.CHARGE

        self._at(tariff, 16, 30)
        evening, _, _, _ = tariff.get_control_state(
            create_test_state(60), 16 * 60 + 30
        )
        assert evening != ControlState.DORMANT
        assert tariff._decision_snapshot.import_rate_p == pytest.approx(37.33)

    def test_ocpp_is_not_auto_triggered(self, monkeypatch):
        monkeypatch.setattr(config, "IOCTGO_SMART_OCPP_OPERATION", True)
        tariff = _build_tariff()

        assert tariff.AUTO_OCPP_SUPPORTED is False
        assert tariff.SMART_OCPP_OPERATION is False


class TestAgileImportShared:
    """Agile import is dynamic and DP-first, with a minimal fallback."""

    @pytest.fixture(autouse=True)
    def _agile_import(self, monkeypatch):
        tariffs = config._config_data.setdefault("tariffs", {})
        monkeypatch.setitem(tariffs, "preset", "agile_import")
        monkeypatch.setitem(tariffs, "export_source", "zero")
        monkeypatch.setattr(
            "evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing."
            "fetch_import_rates",
            lambda *args, **kwargs: [],
        )
        prices = config._config_data.setdefault("prices", {}).setdefault(
            "import", {}
        )
        for tier, value in (
            ("standard", 30.0),
            ("cheap", 10.0),
            ("peak", 30.0),
        ):
            monkeypatch.setitem(prices, tier, value)

    @staticmethod
    def _rates(tariff, rates_by_slot):
        base = tariff.get_current_datetime().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return [
            {
                "start": base + timedelta(minutes=30 * slot),
                "end": base + timedelta(minutes=30 * (slot + 1)),
                "rate": float(rates_by_slot.get(slot, 20.0)),
            }
            for slot in range(48)
        ]

    def test_dynamic_import_prices_drive_the_heuristic(self):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff.agile_import_rates = self._rates(
            tariff, {19: -5.0, 20: 12.0, 32: 45.0}
        )
        day = fixed.date()

        assert tariff.dynamic_import is True
        assert tariff.import_price_p(day, 19) == pytest.approx(-5.0)
        assert tariff.import_price_p(day, 20) == pytest.approx(12.0)
        assert tariff.import_price_p(day, 32) == pytest.approx(45.0)
        assert tariff._current_import_rate_p(19 * 30) == pytest.approx(-5.0)
        assert tariff.is_off_peak(19 * 30) is True
        assert tariff.is_off_peak(20 * 30) is False
        assert tariff._best_remaining_import_p() == pytest.approx(45.0)
        assert tariff.AUTO_OCPP_SUPPORTED is False

    def test_negative_price_charges_at_max(self):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=9, minute=30, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff.agile_import_rates = self._rates(tariff, {19: -5.0})

        control_state, _, _, _ = tariff.get_control_state(
            create_test_state(50), 9 * 60 + 30
        )

        assert control_state == ControlState.CHARGE
        assert tariff._decision_snapshot.current_rate_p == pytest.approx(-5.0)

    def test_missing_import_price_falls_back_to_standard(self):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff.agile_import_rates = []

        assert tariff.import_price_p(fixed.date(), 20) is None
        assert tariff._current_import_rate_p(20 * 30) == pytest.approx(
            tariff._import_standard_p()
        )

    def test_dashboard_shows_the_import_strip(self):
        tariff = _build_tariff()
        fixed = _fixed_test_now().replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        tariff.set_time_functions(datetime_func=lambda: fixed)
        tariff.agile_import_rates = self._rates(
            tariff, {19: -5.0, 20: 12.0, 32: 45.0}
        )

        html = tariff.get_dashboard_html()

        assert "Agile import (Region" in html
        assert "Low: -5.0p" in html
        assert "High: 45.0p" in html

    def test_readiness_checkpoint_target_keeps_the_target_reachable(self):
        tariff = _build_tariff()

        # Ten half-hour slots at 5%/slot: 80% target needs 30% by the
        # checkpoint.
        assert tariff._readiness_checkpoint_target(
            80.0,
            datetime(2026, 11, 18, 16, 0),
            datetime(2026, 11, 18, 21, 0),
            5.0,
        ) == pytest.approx(30.0)

        # Beyond the maximum possible gain the checkpoint is already zero.
        assert tariff._readiness_checkpoint_target(
            80.0,
            datetime(2026, 11, 18, 16, 0),
            datetime(2026, 11, 19, 7, 0),
            5.0,
        ) == 0.0


class TestIntelligentOctopusGoStillUsesItsOwnWindow:
    def test_cheap_window_and_ocpp_are_unchanged(self, monkeypatch):
        tariffs = config._config_data.setdefault("tariffs", {})
        monkeypatch.setitem(tariffs, "preset", "iog_agile")
        monkeypatch.setattr(config, "IOCTGO_SMART_OCPP_OPERATION", True)
        tariff = _build_tariff()

        assert tariff.is_off_peak(0) is True
        assert tariff.is_off_peak(23 * 60 + 45) is True
        assert tariff.is_off_peak(30) is True
        assert tariff.is_off_peak(5 * 60 + 30) is False
        assert tariff.time_of_use["low"]["start"] == "23:30"
        assert tariff.AUTO_OCPP_SUPPORTED is True
        assert tariff.SMART_OCPP_OPERATION is True


class TestTieredExportVariants:
    """The three outgoing products share one controller and one price table."""

    def _tariff_with(self, preset, export_prices, monkeypatch):
        from evse_controller.price_tiers import build_price_table

        def set_price(side, tier, value):
            prices = config._config_data.setdefault("prices", {}).setdefault(
                side, {}
            )
            monkeypatch.setitem(prices, tier, value)

        set_price("import", "standard", 30.0)
        set_price("import", "cheap", 7.5)
        set_price("import", "peak", 30.0)
        for tier, value in export_prices.items():
            set_price("export", tier, value)

        tariff = _build_tariff()
        table = build_price_table(
            preset,
            {"standard": 30.0, "cheap": 7.5, "peak": 30.0},
            export_prices,
        )
        tariff._resolved_price_table = table
        tariff.dynamic_export = table.dynamic_export
        return tariff

    def test_flat_outgoing_export_uses_the_standard_tier(self, monkeypatch):
        tariff = self._tariff_with(
            "iog_outgoing",
            {"standard": 12.0, "cheap": 12.0, "peak": 12.0},
            monkeypatch,
        )

        assert tariff.export_price_p(_fixed_test_now().date(), 0) == 12.0
        assert tariff.export_price_p(_fixed_test_now().date(), 34) == 12.0
        assert tariff.dynamic_export is False

    def test_prime_export_uses_the_peak_window(self, monkeypatch):
        tariff = self._tariff_with(
            "iog_prime",
            {"standard": 9.0, "cheap": 9.0, "peak": 16.0},
            monkeypatch,
        )

        assert tariff.export_price_p(_fixed_test_now().date(), 32) == 16.0  # 16:00
        assert tariff.export_price_p(_fixed_test_now().date(), 20) == 9.0

    def test_no_export_tariff_returns_unknown(self, monkeypatch):
        tariff = self._tariff_with(
            "iog_no_export",
            {"standard": 9.0, "cheap": 9.0, "peak": 16.0},
            monkeypatch,
        )

        assert tariff.export_price_p(_fixed_test_now().date(), 32) is None

    def test_live_import_price_uses_the_table(self, monkeypatch):
        tariff = self._tariff_with(
            "iog_prime",
            {"standard": 9.0, "cheap": 9.0, "peak": 16.0},
            monkeypatch,
        )

        assert tariff._current_import_rate_p(0) == pytest.approx(7.5)
        assert tariff._current_import_rate_p(12 * 60) == pytest.approx(30.0)

    def test_other_product_preset_falls_back_to_the_legacy_bands(
        self, monkeypatch
    ):
        tariffs = config._config_data.setdefault("tariffs", {})
        monkeypatch.setitem(tariffs, "preset", "unknown_product")

        tariff = _build_tariff()

        assert tariff.resolved_price_table() is None
        assert tariff.dynamic_export is True
        assert tariff.import_price_p(_fixed_test_now().date(), 0) == pytest.approx(
            config.IMPORT_LOW
        )


class TestTerminalEnergyValue:
    """The shadow DP should not leave cheap charging slots half-used."""

    def test_terminal_value_is_just_above_cheap_replacement_cost(
        self, agile_tariff
    ):
        efficiency = agile_tariff.EFFICIENCY_MODEL.charge_efficiency(
            agile_tariff.GRID_CHARGE_REFERENCE_CURRENT
        )
        cheap_cost = agile_tariff._import_cheap_p() / efficiency
        standard_cost = agile_tariff._import_standard_p() / efficiency

        value = agile_tariff.dp_terminal_energy_value_p_per_kwh()

        assert value > cheap_cost
        assert value < standard_cost


class TestJustInTimeExportRecharge:
    """Pre-export buying should wait for the last slots before the export."""

    @pytest.fixture(autouse=True)
    def _low_bulk_floor(self, monkeypatch):
        """These recharge cases use the old priority-export headroom."""
        monkeypatch.setattr(config, "BUFFER_FLOOR_SOC", 25)
        monkeypatch.setattr(config, "BULK_FLOOR_SOC", 25)

    def _plan(self, tariff, cheap_early=5.0, cheap_late=5.0):
        TestDecisionSnapshot._set_time(tariff, 12, 0)
        rates = []
        for rate in tariff.agile_rates:
            slot = rate['start'].hour * 2 + (
                1 if rate['start'].minute == 30 else 0
            )
            updated = dict(rate)
            if 36 <= slot <= 41:
                updated['rate'] = 90.0
            elif slot < 28:
                updated['rate'] = cheap_early
            else:
                updated['rate'] = cheap_late
            rates.append(updated)
        tariff.agile_rates = rates
        tariff.calculate_export_plan(30)
        return {
            slot
            for slot, action in tariff._planned_slot_actions.items()
            if action == "charge"
        }

    def test_recharge_starts_immediately_before_the_export(self):
        tariff = _build_tariff()
        tariff._shadow_enabled = False

        charge_slots = self._plan(tariff)

        assert charge_slots
        assert max(charge_slots) == 35
        assert all(slot >= 28 for slot in charge_slots)

    def test_earlier_cheaper_slots_do_not_win_over_just_in_time(self):
        tariff = _build_tariff()
        tariff._shadow_enabled = False

        charge_slots = self._plan(
            tariff, cheap_early=1.0, cheap_late=10.0
        )

        assert charge_slots
        assert max(charge_slots) == 35
        assert all(slot >= 28 for slot in charge_slots)

    def test_recharge_leaves_a_buffer_above_the_export_floor(self):
        tariff = _build_tariff()
        tariff._shadow_enabled = False
        TestDecisionSnapshot._set_time(tariff, 12, 0)
        charge_slots = self._plan(tariff)
        assert charge_slots

        current_slot = 24
        minimum = tariff._minimum_projected_soc(
            30,
            current_slot,
            slot_actions=tariff._planned_slot_actions,
        )

        # The plan may use the buffer for later house coverage, but no export
        # may take it below the bulk floor.
        assert minimum >= float(config.BULK_FLOOR_SOC) - 1e-9

        # The recharge target itself leaves the configured buffer above the
        # bulk floor before the first export starts.
        path = tariff._soc_projection_path(
            30,
            current_slot,
            slot_actions=tariff._planned_slot_actions,
        )
        soc_after = {slot: soc for slot, soc, _ in path}
        first_export = min(
            slot
            for slot, action in tariff._planned_slot_actions.items()
            if action == "export"
        )
        soc_before = soc_after.get(first_export - 1, 30.0)
        assert soc_before >= (
            float(config.BULK_FLOOR_SOC)
            + tariff.EXPORT_RECHARGE_BUFFER_SOC
            - 1e-9
        )


class TestIdleOcppWindow:
    def test_contiguous_idle_slots_form_one_run(self, agile_tariff, monkeypatch):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "preview"
        agile_tariff._planned_slot_actions = {
            24: "idle",
            25: "idle",
            26: "export",
        }
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )

        window = agile_tariff.idle_ocpp_window(now)

        assert window is not None
        assert window[0].strftime("%H:%M") == "12:00"
        assert window[1].strftime("%H:%M") == "13:00"

    def test_a_planned_action_breaks_the_idle_run(self, agile_tariff, monkeypatch):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "preview"
        agile_tariff._planned_slot_actions = {
            24: "idle",
            25: "charge",
            26: "idle",
        }
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )

        window = agile_tariff.idle_ocpp_window(now)

        assert window is not None
        assert window[0].strftime("%H:%M") == "12:00"
        assert window[1].strftime("%H:%M") == "12:30"

    def test_disabled_or_unplanned_idle_handoff_returns_none(
        self, agile_tariff, monkeypatch
    ):
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )
        agile_tariff._learning_mode = "preview"
        agile_tariff._planned_slot_actions = {24: "idle"}

        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", False)
        assert agile_tariff.idle_ocpp_window(now) is None

        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._planned_slot_actions = {}
        assert agile_tariff.idle_ocpp_window(now) is None

    @staticmethod
    def _dp_run(agile_tariff, start_slot, *, idle_slots, kinds=None, day=None):
        when = agile_tariff.get_current_datetime()
        day = day or when.date()
        actions = []
        for slot in range(start_slot, 48):
            start = datetime.combine(day, time()) + timedelta(
                minutes=30 * slot
            )
            kind = (
                "idle" if slot in idle_slots else "follow_house_conservative"
            )
            if kinds and slot in kinds:
                kind = kinds[slot]
            actions.append(
                {
                    "slot": slot,
                    "start": start.isoformat(),
                    "kind": kind,
                }
            )
        return {
            "day": day.isoformat(),
            "slot": start_slot,
            "actions": actions,
            "success": True,
        }

    def test_dp_mode_uses_the_selected_dp_actions(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_hist"
        agile_tariff._last_shadow_slot = 24
        agile_tariff._last_shadow_run = self._dp_run(
            agile_tariff, 24, idle_slots={24, 25}
        )
        # The heuristic map deliberately disagrees; the DP must win.
        agile_tariff._planned_slot_actions = {24: "export"}
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )

        window = agile_tariff.idle_ocpp_window(now)

        assert window is not None
        assert window[0].strftime("%H:%M") == "12:00"
        assert window[1].strftime("%H:%M") == "13:00"
        assert agile_tariff.idle_ocpp_source() == "dp"

    def test_dp_mode_retains_the_previous_plan_for_the_current_slot(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_hist"
        agile_tariff._planned_slot_actions = {24: "idle"}
        # The plan was generated in the previous slot but already covers the
        # current one.  Keep it until the new plan is ready instead of
        # releasing and re-arming OCPP at the slot boundary.
        agile_tariff._last_shadow_slot = 23
        agile_tariff._last_shadow_run = self._dp_run(
            agile_tariff, 23, idle_slots={24, 25}
        )
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )

        window = agile_tariff.idle_ocpp_window(now)

        assert window is not None
        assert window[0].strftime("%H:%M") == "12:00"
        assert window[1].strftime("%H:%M") == "13:00"

    def test_dp_mode_uses_an_old_plan_that_covers_the_slot(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_hist"
        agile_tariff._planned_slot_actions = {24: "idle"}
        agile_tariff._last_shadow_slot = 23
        run = self._dp_run(
            agile_tariff, 23, idle_slots={23, 24, 25}
        )
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )
        run["ts"] = (now - timedelta(hours=3)).isoformat()
        agile_tariff._last_shadow_run = run

        window = agile_tariff.idle_ocpp_window(now)

        assert window is not None
        assert window[0].strftime("%H:%M") == "11:30"
        assert window[1].strftime("%H:%M") == "13:00"

    def test_dp_mode_does_not_use_a_plan_without_the_current_slot(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_hist"
        agile_tariff._planned_slot_actions = {24: "idle"}
        agile_tariff._last_shadow_slot = 23
        run = self._dp_run(
            agile_tariff, 23, idle_slots={23, 24, 25}
        )
        run["actions"] = [
            action
            for action in run["actions"]
            if action.get("slot") != 24
        ]
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )
        agile_tariff._last_shadow_run = run

        assert agile_tariff.idle_ocpp_window(now) is None

    @staticmethod
    def _policy_cells(kind):
        from evse_controller.planner.dp import PolicyCell, PolicyOption

        option = PolicyOption(
            kind=kind,
            current_a=0.0,
            ac_power_kw=0.0,
            soc_after=0.0,
            immediate_cost_p=0.0,
            future_cost_p=0.0,
            total_cost_p=0.0,
            policy_cost_p=0.0,
        )
        return tuple(
            PolicyCell(
                slot=0,
                state_index=index,
                soc_percent=index * 0.1,
                action=option,
                cost_to_go_p=0.0,
                advantage_p=None,
                second_best_p=None,
                target_reachable=True,
            )
            for index in range(1001)
        )

    def test_live_policy_idle_arms_ocpp_despite_non_idle_recorded_path(
        self, agile_tariff, monkeypatch
    ):
        """A 26% SoC policy cell can be idle after a 35% solve wasn't.

        The recorded run path still says follow_house_conservative, but the
        live component policy loses headroom as the SoC estimate falls and
        switches to idle.  The OCPP idle handoff must follow the live policy
        action that the controller is actually executing.
        """
        from evse_controller.planner.soc_estimator import SocEstimator

        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_comp"
        agile_tariff._shadow_enabled = True
        today = agile_tariff.get_current_datetime().date()
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )
        agile_tariff._soc_estimator = SocEstimator(
            26.4,
            capacity_kwh=agile_tariff.SOC_CAPACITY_KWH,
            at=now,
        )
        agile_tariff._last_reported_soc = 26.0
        agile_tariff._last_component_shadow_run = self._dp_run(
            agile_tariff, 24, idle_slots=set()
        )
        agile_tariff._component_live_policy_cells = {
            (today, 24): self._policy_cells("idle"),
            (today, 25): self._policy_cells("idle"),
            (today, 26): self._policy_cells("charge"),
        }
        monkeypatch.setattr(agile_tariff, "_shadow_plan", lambda *args: None)

        result = agile_tariff.get_control_state(
            create_test_state(26), 12 * 60
        )

        assert result[0] == ControlState.DORMANT
        assert result[3] == "DP: Idle"
        window = agile_tariff.idle_ocpp_window(now)

        assert window is not None
        assert window[0].strftime("%H:%M") == "12:00"
        assert window[1].strftime("%H:%M") == "13:00"

    def test_dp_blocked_does_not_use_the_heuristic_idle_window(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_hist"
        agile_tariff._last_dp_blocked = True
        agile_tariff._last_shadow_run = None
        agile_tariff._planned_slot_actions = {
            24: "idle",
            25: "idle",
            26: "export",
        }
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )

        assert agile_tariff.idle_ocpp_window(now) is None

    def test_dp_mode_does_not_hand_off_a_non_idle_action(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_hist"
        agile_tariff._last_shadow_slot = 24
        agile_tariff._last_shadow_run = self._dp_run(
            agile_tariff,
            24,
            idle_slots=set(),
            kinds={24: "follow_house_conservative"},
        )
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )

        assert agile_tariff.idle_ocpp_window(now) is None

    def test_learn_forecast_uses_the_component_run(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._learning_mode = "control_comp"
        agile_tariff._last_shadow_slot = 24
        agile_tariff._last_shadow_run = self._dp_run(
            agile_tariff, 24, idle_slots=set()
        )
        agile_tariff._last_component_shadow_run = self._dp_run(
            agile_tariff, 24, idle_slots={24}
        )
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )

        window = agile_tariff.idle_ocpp_window(now)

        assert window is not None
        assert window[0].strftime("%H:%M") == "12:00"
        assert window[1].strftime("%H:%M") == "12:30"

    def test_mode_change_holds_off_the_idle_handoff(
        self, agile_tariff, monkeypatch
    ):
        monkeypatch.setattr(config, "OCPP_IDLE_ENABLED", True)
        agile_tariff._planned_slot_actions = {24: "idle"}
        # The tariff clock in _build_tariff is fixed at 12:00.
        agile_tariff._learning_mode = "preview"
        agile_tariff.set_learning_mode("off")
        base = agile_tariff.get_current_datetime()

        assert agile_tariff.idle_ocpp_window(
            base.replace(minute=4, second=59)
        ) is None
        assert agile_tariff.idle_ocpp_window(
            base.replace(minute=5, second=1)
        ) is not None

    def test_idle_ocpp_plan_ready_follows_the_selected_plan(
        self, agile_tariff
    ):
        now = agile_tariff.get_current_datetime().replace(
            hour=12, minute=5, second=0, microsecond=0
        )
        agile_tariff._learning_mode = "control_comp"
        agile_tariff._last_component_shadow_run = None
        agile_tariff._last_dp_blocked = False
        assert agile_tariff.idle_ocpp_plan_ready(now) is False

        # A paused DP is not ready even when a heuristic plan exists: the
        # heuristic no longer drives a control mode.
        agile_tariff._last_dp_blocked = True
        agile_tariff._last_plan_slot = -1
        agile_tariff._last_plan_soc = -1
        agile_tariff._planned_slot_actions = {}
        assert agile_tariff.idle_ocpp_plan_ready(now) is False
        agile_tariff._last_plan_slot = 24
        assert agile_tariff.idle_ocpp_plan_ready(now) is False
        agile_tariff._last_plan_slot = -1
        agile_tariff._last_plan_soc = 29.0
        agile_tariff._planned_slot_actions = {24: "charge"}
        assert agile_tariff.idle_ocpp_plan_ready(now) is False
        agile_tariff._last_dp_blocked = False
        agile_tariff._planned_slot_actions = {}
        assert agile_tariff.idle_ocpp_plan_ready(now) is False

        agile_tariff._last_component_shadow_run = self._dp_run(
            agile_tariff, 24, idle_slots={24}
        )
        assert agile_tariff.idle_ocpp_plan_ready(now) is True

        agile_tariff._learning_mode = "preview"
        agile_tariff._planned_slot_actions = {}
        agile_tariff._last_plan_slot = -1
        agile_tariff._last_plan_soc = -1
        assert agile_tariff.idle_ocpp_plan_ready(now) is False
        agile_tariff._last_plan_slot = 24
        assert agile_tariff.idle_ocpp_plan_ready(now) is False
        agile_tariff._last_plan_soc = 29.0
        assert agile_tariff.idle_ocpp_plan_ready(now) is True

    def test_idle_source_follows_the_control_selection(self, agile_tariff):
        agile_tariff._learning_mode = "preview"
        assert agile_tariff.idle_ocpp_source() == "heuristic"
        agile_tariff._learning_mode = "control_hist"
        assert agile_tariff.idle_ocpp_source() == "dp"
        agile_tariff._learning_mode = "control_comp"
        assert agile_tariff.idle_ocpp_source() == "dp"


class TestVehicleReturn:
    def test_returning_ev_forces_a_fresh_export_plan_and_dp_run(
        self, agile_tariff
    ):
        agile_tariff._shadow_force_replan = False
        agile_tariff._last_shadow_slot = 24
        agile_tariff._last_shadow_soc = 28
        agile_tariff._last_plan_slot = 24
        agile_tariff._last_plan_soc = 28
        agile_tariff._prev_battery_level = 28
        agile_tariff._last_dp_action = {"kind": "idle"}
        old_run = {"slot": 24, "actions": [{"slot": 24, "kind": "idle"}]}
        agile_tariff._last_shadow_run = old_run
        agile_tariff._live_policy_cells = {"old": "surface"}

        agile_tariff.note_vehicle_returned()

        assert agile_tariff._shadow_force_replan is True
        assert agile_tariff._last_shadow_slot == -1
        assert agile_tariff._last_shadow_soc is None
        assert agile_tariff._last_plan_slot == -1
        assert agile_tariff._last_plan_soc == -1
        assert agile_tariff._prev_battery_level == -1
        assert agile_tariff._last_dp_action is None
        # Keep the old run in force until the re-anchored replacement is
        # solved; a pending replan must not cause a heuristic-fallback gap.
        assert agile_tariff._last_shadow_run is old_run
        assert agile_tariff._live_policy_cells == {"old": "surface"}

    def test_departure_clears_the_soc_estimate(self, agile_tariff):
        from evse_controller.planner.soc_estimator import SocEstimator

        agile_tariff._shadow_enabled = True
        agile_tariff._soc_estimator = SocEstimator(
            94.0,
            capacity_kwh=agile_tariff.SOC_CAPACITY_KWH,
            at=agile_tariff.get_current_datetime(),
        )

        agile_tariff.note_vehicle_departed()

        assert agile_tariff._soc_estimator is None
        assert agile_tariff._last_reported_soc is None
        assert agile_tariff._last_shadow_run is None
        assert agile_tariff._shadow_force_replan is True

    def test_return_anchors_the_estimator_to_the_measured_soc(
        self, agile_tariff
    ):
        agile_tariff.note_vehicle_returned(22.0)

        assert agile_tariff._soc_estimator is not None
        assert agile_tariff._soc_estimator.soc_percent == pytest.approx(
            22.0
        )
        assert agile_tariff._last_reported_soc == pytest.approx(22.0)

    def test_large_soc_jump_reanchors_while_connected(self, agile_tariff):
        from evse_controller.planner.soc_estimator import SocEstimator

        agile_tariff._shadow_enabled = True
        agile_tariff._shadow_force_replan = False
        agile_tariff._record_soc_history = lambda now: None
        now = agile_tariff.get_current_datetime()
        agile_tariff._soc_estimator = SocEstimator(
            94.0,
            capacity_kwh=agile_tariff.SOC_CAPACITY_KWH,
            at=now,
        )
        state = create_test_state(22)
        state.evse_state = EvseState.CHARGING
        state._actual_modbus_state = EvseState.CHARGING

        agile_tariff._update_soc_estimator(state, now)

        assert agile_tariff._soc_estimator.soc_percent == pytest.approx(
            22.0
        )
        assert agile_tariff._shadow_force_replan is False

    def test_disconnected_state_clears_the_estimate(self, agile_tariff):
        from evse_controller.planner.soc_estimator import SocEstimator

        agile_tariff._shadow_enabled = True
        now = agile_tariff.get_current_datetime()
        agile_tariff._soc_estimator = SocEstimator(
            94.0,
            capacity_kwh=agile_tariff.SOC_CAPACITY_KWH,
            at=now,
        )
        state = create_test_state(94)
        state.evse_state = EvseState.DISCONNECTED

        agile_tariff._update_soc_estimator(state, now)

        assert agile_tariff._soc_estimator is None

    def test_ocpp_handoff_disconnected_state_is_ignored(
        self, agile_tariff, monkeypatch
    ):
        from evse_controller.planner.soc_estimator import SocEstimator
        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )

        agile_tariff._shadow_enabled = True
        agile_tariff._record_soc_history = lambda now: None
        now = agile_tariff.get_current_datetime()
        agile_tariff._soc_estimator = SocEstimator(
            94.0,
            capacity_kwh=agile_tariff.SOC_CAPACITY_KWH,
            at=now,
        )
        state = create_test_state(94)
        state.evse_state = EvseState.FREERUN
        state._actual_modbus_state = EvseState.DISCONNECTED
        retained_run = {"slot": 23, "trigger": "initial"}
        agile_tariff._last_component_shadow_run = retained_run
        agile_tariff._last_shadow_run = retained_run
        agile_tariff._shadow_force_replan = False

        # OCPP stays enabled for longer than the switch-blanking window and
        # the Wallbox keeps reporting raw 0 in FREERUN.  That is a phantom,
        # not a departure: the SoC estimate and retained DP run must survive.
        monkeypatch.setattr(
            module, "_ocpp_transition_blanking", lambda: False
        )
        monkeypatch.setattr(
            module, "_ocpp_handoff_active", lambda: True
        )
        agile_tariff._update_soc_estimator(state, now)
        assert agile_tariff._soc_estimator is not None
        assert agile_tariff._last_component_shadow_run is retained_run
        assert agile_tariff._last_shadow_run is retained_run
        assert agile_tariff._shadow_force_replan is False

        # Once OCPP releases the charger the same reading is a real
        # disconnect and clears the estimate.
        monkeypatch.setattr(
            module, "_ocpp_handoff_active", lambda: False
        )
        agile_tariff._update_soc_estimator(state, now)
        assert agile_tariff._soc_estimator is None

    def test_ocpp_handoff_disconnect_keeps_slot_control_context(
        self, agile_tariff, monkeypatch
    ):
        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )

        monkeypatch.setattr(
            module, "_ocpp_transition_blanking", lambda: False
        )
        monkeypatch.setattr(
            module, "_ocpp_handoff_active", lambda: True
        )
        phantom = create_test_state(60)
        phantom.evse_state = EvseState.FREERUN
        phantom._actual_modbus_state = EvseState.DISCONNECTED
        connected = create_test_state(60)
        connected.evse_state = EvseState.CHARGING

        assert module.IOctGoWithAgileOutgoingTariff._dp_control_context_key(
            phantom
        ) == module.IOctGoWithAgileOutgoingTariff._dp_control_context_key(
            connected
        ) == ("connected", True)

        monkeypatch.setattr(
            module, "_ocpp_handoff_active", lambda: False
        )
        assert module.IOctGoWithAgileOutgoingTariff._dp_control_context_key(
            phantom
        ) == ("disconnected", False)

    def test_ocpp_handoff_active_includes_confirmed_ocpp_state(
        self, agile_tariff, monkeypatch
    ):
        from evse_controller.drivers.evse.ocpp_manager import ocpp_manager
        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )

        monkeypatch.setattr(
            module, "_ocpp_transition_blanking", lambda: False
        )
        monkeypatch.setattr(ocpp_manager, "get_state", lambda: True)
        assert module._ocpp_handoff_active() is True

        monkeypatch.setattr(ocpp_manager, "get_state", lambda: False)
        assert module._ocpp_handoff_active() is False

    def test_ocpp_handoff_disconnect_does_not_complete_readiness(
        self, agile_tariff, monkeypatch
    ):
        from evse_controller.ev_readiness import EvReadinessTarget
        from evse_controller.tariffs.octopus import (
            ioctgo_with_agile_outgoing as module,
        )

        now = agile_tariff.get_current_datetime()
        target = EvReadinessTarget(80, now - timedelta(hours=1))
        completed = []
        monkeypatch.setattr(
            ev_readiness_store, "active", lambda: target
        )
        monkeypatch.setattr(
            ev_readiness_store,
            "complete",
            lambda target_id=None: completed.append(target_id) or True,
        )
        monkeypatch.setattr(
            module, "_ocpp_handoff_active", lambda: True
        )
        state = create_test_state(90)
        state.evse_state = EvseState.DISCONNECTED
        agile_tariff._shadow_plan = lambda *args: None

        agile_tariff.get_control_state(state, 12 * 60)

        assert completed == []

        monkeypatch.setattr(
            module, "_ocpp_handoff_active", lambda: False
        )
        agile_tariff.get_control_state(state, 12 * 60)

        assert completed == [target.id]


def test_tariff_uses_current_vehicle_profile_capacity():
    from evse_controller.vehicle_profiles import vehicle_profiles

    vehicle_profiles.request_change(
        label="40 kWh Leaf", nominal_capacity_kwh=40
    )
    profile = vehicle_profiles.complete_pending_change()

    tariff = _build_tariff()

    assert tariff.VEHICLE_ID == profile["id"]
    assert tariff.BATTERY_CAPACITY_KWH == pytest.approx(39.0)
    assert tariff.SOC_CAPACITY_KWH == pytest.approx(31.2)
    assert tariff.EFFICIENCY_MODEL.capacity_kwh == pytest.approx(31.2)


def test_apply_vehicle_profile_resets_ledger_and_dp_state(agile_tariff):
    from evse_controller.planner.soc_estimator import SocEstimator
    from evse_controller.vehicle_profiles import vehicle_profiles

    agile_tariff._bank_dc_kwh = 12.0
    agile_tariff._bank_cost_gbp = 1.5
    agile_tariff._bank_seeded = True
    agile_tariff._exported_slots = [3]
    agile_tariff._saved_today_gbp = 0.4
    agile_tariff._saved_by_slot_gbp[2] = 0.4
    agile_tariff._soc_estimator = SocEstimator(
        55.0, agile_tariff.SOC_CAPACITY_KWH
    )
    agile_tariff._last_shadow_run = {"run": 1}
    agile_tariff._last_component_shadow_run = {"run": 2}
    agile_tariff._live_policy_cells = {1: []}
    agile_tariff._component_live_policy_cells = {1: []}
    agile_tariff._shadow_force_replan = False
    snapshot = agile_tariff.vehicle_state_snapshot()
    assert snapshot["ledger"]["dc_kwh"] == pytest.approx(12.0)

    vehicle_profiles.request_change(
        label="Replacement Leaf",
        nominal_capacity_kwh=62,
        notes="same physical pack",
    )
    profile = vehicle_profiles.complete_pending_change(
        archived_ledger=snapshot
    )

    agile_tariff.apply_vehicle_profile(profile)

    assert agile_tariff.BATTERY_CAPACITY_KWH == pytest.approx(59.0)
    assert agile_tariff.SOC_CAPACITY_KWH == pytest.approx(47.2)
    assert agile_tariff.EFFICIENCY_MODEL.capacity_kwh == pytest.approx(47.2)
    assert agile_tariff._bank_dc_kwh == 0.0
    assert agile_tariff._bank_cost_gbp == 0.0
    assert agile_tariff._bank_seeded is False
    assert agile_tariff._exported_slots == []
    assert agile_tariff._saved_today_gbp == 0.0
    assert agile_tariff._saved_by_slot_gbp == [0.0] * 48
    assert agile_tariff._soc_estimator is None
    assert agile_tariff._last_shadow_run is None
    assert agile_tariff._last_component_shadow_run is None
    assert agile_tariff._live_policy_cells is None
    assert agile_tariff._shadow_force_replan is True
    assert vehicle_profiles.profiles()[0]["archived_ledger"] == snapshot


def test_apply_vehicle_calibration_preserves_ledger(agile_tariff):
    from evse_controller.vehicle_profiles import vehicle_profiles

    agile_tariff._bank_dc_kwh = 12.0
    agile_tariff._bank_cost_gbp = 1.5
    agile_tariff._bank_seeded = True
    agile_tariff._last_shadow_run = {"run": 1}
    agile_tariff._shadow_force_replan = False

    vehicle_profiles.request_change(
        label="Replacement Leaf",
        nominal_capacity_kwh=62,
        soh_percent=90.56,
    )
    profile = vehicle_profiles.complete_pending_change()
    agile_tariff.apply_vehicle_profile(profile)
    agile_tariff._bank_dc_kwh = 12.0
    agile_tariff._bank_cost_gbp = 1.5
    agile_tariff._bank_seeded = True

    updated = vehicle_profiles.update_current_capacity(soh_percent=92.0)
    agile_tariff.apply_vehicle_calibration(updated)

    expected = 59.0 * 0.8846 * 0.92
    assert agile_tariff.SOC_CAPACITY_KWH == pytest.approx(
        expected, abs=0.002
    )
    assert agile_tariff.EFFICIENCY_MODEL.capacity_kwh == pytest.approx(
        expected, abs=0.002
    )
    assert agile_tariff._bank_dc_kwh == pytest.approx(12.0)
    assert agile_tariff._bank_cost_gbp == pytest.approx(1.5)
    assert agile_tariff._bank_seeded is True
    assert agile_tariff._shadow_force_replan is True
