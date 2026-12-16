"""Start/stop hysteresis separates 0 A from an active current.

The tariff decides *whether* a load-following direction is economic and sets
the start activation threshold.  Once the Wallbox is running in that
direction, the controller eases that threshold by a small current-equivalent
deadband so power noise around the gate cannot chatter 0 A <-> 3 A.  It must
never smooth changes between two non-zero currents.
"""

from evse_controller.drivers.EvseController import ControlState, EvseController
from evse_controller.utils.config import config


class FakePower:
    def __init__(self, home_w: float, voltage: float = 240.0):
        self._home_w = home_w
        self.voltage = voltage

    def getHomeWatts(self) -> float:
        return self._home_w


def make_controller(
    *,
    state: ControlState = ControlState.LOAD_FOLLOW_BIDIRECTIONAL,
    hysteresis_a: float = 0.5,
) -> EvseController:
    ctl = object.__new__(EvseController)
    ctl.state = state
    ctl.minChargeCurrent = 3
    ctl.maxChargeCurrent = 16
    ctl.minDischargeCurrent = 3
    ctl.maxDischargeCurrent = 16
    ctl.minChargeActivationPower = 720
    ctl.minDischargeActivationPower = 1000
    ctl.startStopHysteresisA = hysteresis_a
    ctl.chargeCurrentBias = -0.5
    ctl.dischargeCurrentBias = 0.5
    ctl.use_new_current_calculation = True
    ctl.lastTargetCurrent = 0
    return ctl


def test_charge_hysteresis_holds_between_stop_and_start():
    ctl = make_controller()

    # Idle: 700 W of export is below the 720 W start gate, so stay off.
    assert ctl.calculateTargetCurrent(FakePower(-700.0)) == 0

    # Already charging: the hold gate is 720 - (0.5 A * 240 V) = 600 W.
    ctl.lastTargetCurrent = 3
    assert ctl.calculateTargetCurrent(FakePower(-650.0)) == 3
    assert ctl.lastTargetCurrent == 3

    # Below the hold gate it turns off.
    assert ctl.calculateTargetCurrent(FakePower(-590.0)) == 0
    assert ctl.lastTargetCurrent == 0

    # It takes the full start gate to switch back on.
    assert ctl.calculateTargetCurrent(FakePower(-730.0)) == 3


def test_discharge_hysteresis_holds_between_stop_and_start():
    ctl = make_controller()

    # Idle: 900 W import is below the 1000 W start gate, so stay off.
    assert ctl.calculateTargetCurrent(FakePower(900.0)) == 0

    # Already discharging: import 900 W still clears the 880 W hold gate.
    # With the +0.5 A discharge bias it computes 4 A, and the active latch
    # does not hold the previous 3 A level.
    ctl.lastTargetCurrent = -3
    assert ctl.calculateTargetCurrent(FakePower(900.0)) == -4
    assert ctl.lastTargetCurrent == -4

    # Below the hold gate it turns off.
    assert ctl.calculateTargetCurrent(FakePower(870.0)) == 0
    assert ctl.lastTargetCurrent == 0

    # It takes the full start gate to switch back on.
    assert ctl.calculateTargetCurrent(FakePower(1010.0)) < 0


def test_hysteresis_does_not_change_non_zero_current_selection():
    ctl = make_controller()
    ctl.chargeCurrentBias = 0.0
    ctl.dischargeCurrentBias = 0.0

    # Charge: 1200 W export computes 5 A both from idle and when already
    # charging at 3 A.  The previous 3 A level is not held.
    assert ctl.calculateTargetCurrent(FakePower(-1200.0)) == 5
    ctl.lastTargetCurrent = 3
    assert ctl.calculateTargetCurrent(FakePower(-1200.0)) == 5

    # Discharge: 1500 W import computes 6 A both from idle and when already
    # discharging at 3 A.
    ctl.lastTargetCurrent = 0
    assert ctl.calculateTargetCurrent(FakePower(1500.0)) == -6
    ctl.lastTargetCurrent = -3
    assert ctl.calculateTargetCurrent(FakePower(1500.0)) == -6


def test_zero_hysteresis_disables_the_hold_band():
    ctl = make_controller(hysteresis_a=0.0)

    ctl.lastTargetCurrent = 3
    assert ctl.calculateTargetCurrent(FakePower(-700.0)) == 0

    ctl.lastTargetCurrent = -3
    assert ctl.calculateTargetCurrent(FakePower(900.0)) == 0


def test_hysteresis_band_uses_measured_voltage():
    ctl = make_controller()

    # At 200 V the 0.5 A band is 100 W, so the charge hold gate is 620 W.
    ctl.lastTargetCurrent = 3
    assert ctl.calculateTargetCurrent(FakePower(-625.0, voltage=200.0)) == 3
    assert ctl.calculateTargetCurrent(FakePower(-615.0, voltage=200.0)) == 0


def test_hysteresis_band_falls_back_to_nominal_voltage():
    ctl = make_controller()

    # A zero/unknown voltage reading still uses the configured 120 W band
    # at the nominal 240 V.
    assert ctl._start_stop_hysteresis_w(FakePower(0.0, voltage=0.0)) == 120.0


def test_config_defaults_and_saves_start_stop_hysteresis():
    from evse_controller.utils.config import Config

    cfg = Config()
    _ = cfg.WALLBOX_URL
    assert cfg.WALLBOX_START_STOP_HYSTERESIS_A == 0.5
    assert cfg.as_dict()["wallbox"]["start_stop_hysteresis_a"] == 0.5
    assert config.WALLBOX_NOMINAL_VOLTAGE > 0
