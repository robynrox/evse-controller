"""Hardware capability limits and the config-only-stricter rule."""

from unittest.mock import Mock, patch

import pytest

from evse_controller.drivers.evse.hardware_limits import (
    WALLBOX_LIMITS,
    HardwareLimits,
    get_hardware_limits,
    reset_hardware_limits,
    set_hardware_limits,
)
from evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing import (
    IOctGoWithAgileOutgoingTariff,
)
from evse_controller.utils.config import Config, config


def _build_tariff() -> IOctGoWithAgileOutgoingTariff:
    """Create a tariff without the Wallbox thread or rate fetchers."""
    mock_thread = Mock()
    mock_thread.getBatteryChargeLevel = Mock(return_value=75)
    mock_thread.get_state = Mock(return_value={})
    with patch(
        "evse_controller.drivers.evse.wallbox.wallbox_thread."
        "WallboxThread.get_instance",
        return_value=mock_thread,
    ), patch.object(
        IOctGoWithAgileOutgoingTariff, "_fetch_rates_async"
    ), patch.object(
        IOctGoWithAgileOutgoingTariff, "_fetch_import_rates_async"
    ):
        return IOctGoWithAgileOutgoingTariff()


class TestHardwareLimitValues:
    def test_discharge_floor_can_only_be_raised(self):
        assert WALLBOX_LIMITS.effective_discharge_floor(10) == 25
        assert WALLBOX_LIMITS.effective_discharge_floor(40) == 40

    def test_charge_ceiling_can_only_be_lowered(self):
        assert WALLBOX_LIMITS.effective_charge_cap(100) == 97
        assert WALLBOX_LIMITS.effective_charge_cap(90) == 90

    def test_valid_soc_floor_rejects_sensor_noise(self):
        # Observed raw readings of -1% and 4%.
        assert not WALLBOX_LIMITS.is_valid_soc(-1)
        assert not WALLBOX_LIMITS.is_valid_soc(4)
        assert WALLBOX_LIMITS.is_valid_soc(5)
        assert WALLBOX_LIMITS.is_valid_soc(80)

    def test_configured_current_is_clamped_to_detected_limit(self):
        limits = HardwareLimits(
            max_charge_current_a=16,
            max_discharge_current_a=16,
        )
        assert limits.effective_charge_current(32) == 16
        assert limits.effective_charge_current(10) == 10
        assert limits.effective_discharge_current(32) == 16

    def test_override_allows_the_configured_current(self):
        limits = HardwareLimits(
            max_charge_current_a=16,
            max_discharge_current_a=16,
        )
        assert (
            limits.effective_charge_current(32, allow_override=True) == 32
        )
        assert (
            limits.effective_discharge_current(32, allow_override=True) == 32
        )

    def test_missing_detected_value_uses_the_configured_value(self):
        limits = HardwareLimits()
        assert limits.effective_charge_current(32) == 32
        assert limits.effective_discharge_power_kw(7.2) == 7.2

    def test_power_is_converted_from_watts_and_clamped(self):
        limits = HardwareLimits(max_discharge_power_w=4000)
        assert limits.effective_discharge_power_kw(7.2) == 4.0
        assert (
            limits.effective_discharge_power_kw(7.2, allow_override=True) == 7.2
        )

    def test_publishing_limits_notifies_and_can_be_reset(self):
        seen = []
        from evse_controller.drivers.evse.hardware_limits import (
            subscribe_limits,
        )

        subscribe_limits(seen.append)
        limits = HardwareLimits(source="test")
        set_hardware_limits(limits)

        assert get_hardware_limits() is limits
        assert seen[-1] is limits

        reset_hardware_limits()
        assert get_hardware_limits() is WALLBOX_LIMITS


class TestTariffUsesHardwareLimits:
    def test_detected_currents_clamp_the_planner_references(self):
        set_hardware_limits(
            HardwareLimits(
                max_charge_current_a=16,
                max_discharge_current_a=16,
                max_charge_power_w=4000,
                max_discharge_power_w=4000,
                source="test",
            )
        )
        tariff = _build_tariff()

        assert tariff.GRID_CHARGE_REFERENCE_CURRENT == 16
        assert tariff.EXPORT_REFERENCE_CURRENT == 16
        assert tariff.MAX_CHARGE_CURRENT == 16
        assert tariff.MAX_DISCHARGE_CURRENT == 16
        # 4.0 kW is the detected power ceiling, but the 16 A measured model
        # is the binding limit at ~3.53 kW.
        assert tariff.EXPORT_POWER_KW == pytest.approx(3.534, abs=0.002)

    def test_config_cannot_lower_the_discharge_floor(self):
        set_hardware_limits(WALLBOX_LIMITS)
        with patch.object(Config, "HARD_FLOOR_SOC", 10):
            tariff = _build_tariff()
            assert tariff.hard_floor_soc() == 25

    def test_config_can_raise_the_discharge_floor(self):
        set_hardware_limits(WALLBOX_LIMITS)
        with patch.object(Config, "HARD_FLOOR_SOC", 40):
            tariff = _build_tariff()
            assert tariff.hard_floor_soc() == 40

    def test_config_cannot_raise_the_charge_ceiling(self):
        set_hardware_limits(WALLBOX_LIMITS)
        with patch.object(Config, "MAX_CHARGE_PERCENT", 100):
            tariff = _build_tariff()
            assert tariff.charge_cap_percent() == 97

    def test_override_flag_restores_the_configured_currents(self):
        set_hardware_limits(
            HardwareLimits(
                max_charge_current_a=16,
                max_discharge_current_a=16,
                source="test",
            )
        )
        with patch.object(Config, "WALLBOX_LIMIT_OVERRIDE", True):
            tariff = _build_tariff()

        # The override is only for a register known to be wrong, and the
        # Wallbox still applies its own protection.
        assert tariff.GRID_CHARGE_REFERENCE_CURRENT == 32
        assert tariff.EXPORT_REFERENCE_CURRENT == 32

    def test_refresh_picks_up_limits_published_after_construction(self):
        tariff = _build_tariff()
        assert tariff.EXPORT_REFERENCE_CURRENT == 32

        set_hardware_limits(
            HardwareLimits(
                max_charge_current_a=16,
                max_discharge_current_a=16,
                source="late",
            )
        )
        tariff.refresh_configuration()

        assert tariff.GRID_CHARGE_REFERENCE_CURRENT == 16
        assert tariff.EXPORT_REFERENCE_CURRENT == 16


class TestActuatorClamping:
    def _controller(self):
        from evse_controller.drivers.EvseController import (
            ControlState,
            EvseController,
        )

        ctl = object.__new__(EvseController)
        ctl.state = ControlState.DORMANT
        ctl.minChargeCurrent = 0
        ctl.maxChargeCurrent = 0
        ctl.minDischargeCurrent = 0
        ctl.maxDischargeCurrent = 0
        ctl.minChargeActivationPower = 0
        ctl.minDischargeActivationPower = 0
        ctl.chargeCurrentBias = 0
        ctl.dischargeCurrentBias = 0
        return ctl

    def test_charge_state_and_range_use_the_detected_current(self):
        from evse_controller.drivers.EvseController import ControlState

        set_hardware_limits(
            HardwareLimits(
                max_charge_current_a=16,
                max_discharge_current_a=16,
                source="test",
            )
        )
        ctl = self._controller()
        ctl.setControlState(ControlState.CHARGE)
        assert ctl.maxChargeCurrent == 16

        ctl.setChargeCurrentRange(3, 32)
        assert ctl.maxChargeCurrent == 16
        assert ctl.minChargeCurrent == 3

    def test_override_lets_the_actuator_use_the_configured_current(self):
        from evse_controller.drivers.EvseController import ControlState

        set_hardware_limits(
            HardwareLimits(
                max_charge_current_a=16,
                max_discharge_current_a=16,
                source="test",
            )
        )
        ctl = self._controller()
        with patch.object(Config, "WALLBOX_LIMIT_OVERRIDE", True):
            ctl.setControlState(ControlState.CHARGE)
            ctl.setChargeCurrentRange(3, 32)

        assert ctl.maxChargeCurrent == 32


class TestWallboxRegisterLoad:
    def _thread(self, current, power):
        from evse_controller.drivers.evse.wallbox.wallbox_thread import (
            WallboxThread,
        )

        class Client:
            def read_holding_registers(self, register, count=1):
                return {
                    0x0200: [current],
                    0x0202: [power],
                }.get(register)

        WallboxThread._instance = None
        return WallboxThread("dummy", modbus_client=Client())

    def test_reads_current_and_power_from_the_capability_registers(self):
        thread = self._thread(16, 3600)
        thread._load_hardware_limits()

        limits = thread.hardware_limits()
        assert limits.max_charge_current_a == 16
        assert limits.max_discharge_current_a == 16
        assert limits.max_charge_power_w == 3600
        assert limits.max_discharge_power_w == 3600
        assert limits.min_discharge_soc_percent == 25
        assert limits.max_charge_soc_percent == 97

    def test_implausible_values_fall_back_to_the_configured_limits(self):
        thread = self._thread(999, 1)
        # A failed read is retried a few polls before the fallback is frozen.
        for _ in range(3):
            thread._load_hardware_limits()

        limits = thread.hardware_limits()
        assert limits.max_charge_current_a is None
        assert limits.max_discharge_power_w is None
        assert limits.source == "Wallbox defaults"
