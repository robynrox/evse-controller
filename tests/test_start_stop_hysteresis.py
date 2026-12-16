"""Start/stop hysteresis separates 0 A from an active current.

The tariff decides *whether* a load-following direction is economic and sets
the activation threshold.  A stopped direction must clear that threshold plus
a small current-equivalent deadband before starting; once running, it stops at
the unmodified tariff threshold.  House power is positive for import
(discharge) and negative for export/surplus (charge), so raising the start
threshold moves the signed power boundary in opposite directions.  The band
never changes the selection between two non-zero currents.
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
    enabled: bool = True,
) -> EvseController:
    ctl = object.__new__(EvseController)
    ctl.state = state
    ctl.minChargeCurrent = 3
    ctl.maxChargeCurrent = 16
    ctl.minDischargeCurrent = 3
    ctl.maxDischargeCurrent = 16
    ctl.minChargeActivationPower = 720
    ctl.minDischargeActivationPower = 1000
    ctl.startStopHysteresisEnabled = enabled
    ctl.startStopHysteresisA = hysteresis_a
    ctl.chargeCurrentBias = -0.5
    ctl.dischargeCurrentBias = 0.5
    ctl.use_new_current_calculation = True
    ctl.lastTargetCurrent = 0
    return ctl


def test_charge_hysteresis_raises_the_start_threshold_only():
    ctl = make_controller()

    # Idle: export must exceed 720 + (0.5 A * 240 V) = 840 W to start.
    assert ctl.calculateTargetCurrent(FakePower(-830.0)) == 0
    assert ctl.calculateTargetCurrent(FakePower(-850.0)) == 3

    # Already charging: it continues down to the unmodified 720 W stop gate.
    ctl.lastTargetCurrent = 3
    assert ctl.calculateTargetCurrent(FakePower(-730.0)) == 3
    assert ctl.lastTargetCurrent == 3

    # Below the stop gate it turns off.
    assert ctl.calculateTargetCurrent(FakePower(-710.0)) == 0
    assert ctl.lastTargetCurrent == 0

    # It takes the raised start gate to switch back on.
    assert ctl.calculateTargetCurrent(FakePower(-830.0)) == 0
    assert ctl.calculateTargetCurrent(FakePower(-850.0)) == 3


def test_discharge_hysteresis_raises_the_start_threshold_only():
    ctl = make_controller()

    # Idle: import must exceed 1000 + 120 = 1120 W to start.
    assert ctl.calculateTargetCurrent(FakePower(1100.0)) == 0
    assert ctl.calculateTargetCurrent(FakePower(1130.0)) < 0

    # Already discharging: it continues down to the unmodified 1000 W stop
    # gate.  The +0.5 A bias chooses the current level; hysteresis does not.
    ctl.lastTargetCurrent = -3
    assert ctl.calculateTargetCurrent(FakePower(1050.0)) == -5
    assert ctl.lastTargetCurrent == -5

    # Below the stop gate it turns off.
    assert ctl.calculateTargetCurrent(FakePower(990.0)) == 0
    assert ctl.lastTargetCurrent == 0

    # It takes the raised start gate to switch back on.
    assert ctl.calculateTargetCurrent(FakePower(1110.0)) == 0
    assert ctl.calculateTargetCurrent(FakePower(1130.0)) < 0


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


def test_zero_hysteresis_disables_the_deadband():
    ctl = make_controller(hysteresis_a=0.0)

    assert ctl.calculateTargetCurrent(FakePower(-700.0)) == 0
    ctl.lastTargetCurrent = 3
    assert ctl.calculateTargetCurrent(FakePower(-700.0)) == 0

    assert ctl.calculateTargetCurrent(FakePower(900.0)) == 0
    ctl.lastTargetCurrent = -3
    assert ctl.calculateTargetCurrent(FakePower(900.0)) == 0


def test_hysteresis_can_be_switched_off_while_amount_is_kept():
    ctl = make_controller(hysteresis_a=0.5, enabled=True)
    assert ctl.calculateTargetCurrent(FakePower(-800.0)) == 0
    assert ctl.calculateTargetCurrent(FakePower(1080.0)) == 0

    ctl.startStopHysteresisEnabled = False
    assert ctl.calculateTargetCurrent(FakePower(-800.0)) == 3
    assert ctl.calculateTargetCurrent(FakePower(1080.0)) < 0

    # The configured amount is retained for when it is enabled again.
    assert ctl.startStopHysteresisA == 0.5


def test_hysteresis_band_uses_measured_voltage():
    ctl = make_controller()

    # At 200 V the 0.5 A band is 100 W, so the charge start gate is 820 W.
    assert ctl.calculateTargetCurrent(FakePower(-810.0, voltage=200.0)) == 0
    assert ctl.calculateTargetCurrent(FakePower(-825.0, voltage=200.0)) > 0

    # And the discharge start gate is 1100 W.
    ctl.lastTargetCurrent = 0
    assert ctl.calculateTargetCurrent(FakePower(1090.0, voltage=200.0)) == 0
    assert ctl.calculateTargetCurrent(FakePower(1105.0, voltage=200.0)) < 0


def test_hysteresis_band_falls_back_to_nominal_voltage():
    ctl = make_controller()

    # A zero/unknown voltage reading still uses the configured 120 W band
    # at the nominal 240 V.
    assert ctl._start_stop_hysteresis_w(FakePower(0.0, voltage=0.0)) == 120.0


def test_config_defaults_and_saves_start_stop_hysteresis():
    from evse_controller.utils.config import Config

    cfg = Config()
    _ = cfg.WALLBOX_URL
    assert cfg.WALLBOX_START_STOP_HYSTERESIS_ENABLED is True
    assert cfg.WALLBOX_START_STOP_HYSTERESIS_A == 0.2
    wallbox = cfg.as_dict()["wallbox"]
    assert wallbox["start_stop_hysteresis_enabled"] is True
    assert wallbox["start_stop_hysteresis_a"] == 0.2
    assert config.WALLBOX_NOMINAL_VOLTAGE > 0
