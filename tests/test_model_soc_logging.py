"""State log lines include the continuous model SoC beside the BMU SoC."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evse_controller.drivers.EvseController import EvseController
from evse_controller.drivers.Power import Power
from evse_controller.utils.config import config


class _PrimaryPower(Power):
    def getHomeWatts(self):
        return self.ch1Watts - self.ch2Watts


def _controller(model_soc):
    controller = EvseController.__new__(EvseController)
    controller.tariffManager = Mock()
    if model_soc is None:
        controller.tariffManager.get_tariff.return_value = SimpleNamespace(
            _soc_estimator=None
        )
    else:
        controller.tariffManager.get_tariff.return_value = SimpleNamespace(
            _soc_estimator=SimpleNamespace(soc_percent=model_soc)
        )
    controller.evseCurrent = -14
    return controller


def test_state_log_includes_model_soc_with_bmu_soc(monkeypatch):
    monkeypatch.setattr(config, "SHELLY_GRID_DEVICE", "primary")
    monkeypatch.setattr(config, "SHELLY_GRID_CHANNEL", 1)
    monkeypatch.setattr(config, "SHELLY_EVSE_DEVICE", "")
    monkeypatch.setattr(config, "SHELLY_EVSE_CHANNEL", None)
    power = _PrimaryPower(ch1Watts=500, ch2Watts=0, soc=55, voltage=243.0)

    message, log_state = _controller(54.641)._build_power_log_message(
        power, desired_evse_current=-14, primary_power=power
    )

    assert "C%:55" in message
    assert "Model%:54.6" in message
    assert log_state["soc_pct"] == 55
    assert log_state["model_soc_pct"] == 54.6


def test_state_log_omits_model_soc_when_estimator_is_unavailable(monkeypatch):
    monkeypatch.setattr(config, "SHELLY_GRID_DEVICE", "primary")
    monkeypatch.setattr(config, "SHELLY_GRID_CHANNEL", 1)
    monkeypatch.setattr(config, "SHELLY_EVSE_DEVICE", "")
    monkeypatch.setattr(config, "SHELLY_EVSE_CHANNEL", None)
    power = _PrimaryPower(ch1Watts=500, ch2Watts=0, soc=55, voltage=243.0)

    message, log_state = _controller(None)._build_power_log_message(
        power, desired_evse_current=-14, primary_power=power
    )

    assert "C%:55" in message
    assert "Model%" not in message
    assert "model_soc_pct" not in log_state
