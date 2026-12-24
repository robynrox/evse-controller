"""Sampling must not block the whole loop when a Shelly is slow."""

import logging
import time
from unittest.mock import Mock, patch

import pytest
import requests

from evse_controller.drivers.Shelly import PowerMonitorShelly


def _monitor():
    monitor = PowerMonitorShelly(lambda: "shelly.local")
    monitor.powerCh0 = 510.0
    monitor.pfCh0 = 0.9
    monitor.powerCh1 = -120.0
    monitor.pfCh1 = 0.8
    monitor.voltage = 241.0
    monitor.unixtime = 1000
    monitor.lastUpdate = time.time()
    return monitor


def test_last_power_is_cached_and_does_not_fetch():
    monitor = _monitor()

    with patch("evse_controller.drivers.Shelly.requests.get") as get:
        power = monitor.last_power()

    get.assert_not_called()
    assert power.ch1Watts == 510.0
    assert power.ch2Watts == -120.0
    assert power.voltage == 241.0


def test_is_configured_tracks_the_url():
    assert PowerMonitorShelly(lambda: "shelly.local").is_configured()
    assert not PowerMonitorShelly(lambda: "").is_configured()
    assert not PowerMonitorShelly(lambda: "   ").is_configured()


def test_fallback_runs_after_repeated_fetch_failures():
    calls = []

    def fallback():
        calls.append(True)
        return "new.local"

    monitor = PowerMonitorShelly(lambda: "old.local", fallback=fallback)
    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        side_effect=requests.exceptions.ConnectTimeout("slow"),
    ) as get:
        for _ in range(2):
            monitor.fetch_data()

    assert calls
    assert get.call_count >= 3


def test_fetch_data_stops_after_one_retry():
    monitor = _monitor()

    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        side_effect=requests.exceptions.ConnectTimeout("slow"),
    ) as get:
        monitor.fetch_data()

    # A 1 Hz loop retries on its next tick; a five-attempt synchronous chain
    # would consume several seconds and miss samples.
    assert get.call_count == 2
    # The last good reading is kept rather than replaced with zero.
    assert monitor.powerCh0 == 510.0


def test_get_power_levels_uses_the_cache_within_the_same_second():
    monitor = _monitor()

    with patch("evse_controller.drivers.Shelly.requests.get") as get:
        power = monitor.getPowerLevels()

    get.assert_not_called()
    assert power.ch1Watts == 510.0


def test_failed_fetch_records_a_failed_poll():
    monitor = _monitor()

    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        side_effect=requests.exceptions.ConnectTimeout("slow"),
    ):
        monitor.fetch_data()

    snapshot = monitor.poll_health.snapshot()
    assert snapshot["windows"]["60"]["success"] == 0
    assert snapshot["windows"]["60"]["total"] == 1
    assert snapshot["consecutive_failures"] == 1


def test_successful_fetch_records_a_successful_poll():
    monitor = _monitor()
    response = Mock()
    response.raise_for_status = Mock()
    response.json.return_value = {
        "emeters": [
            {"power": 400.0, "pf": 0.9, "voltage": 240.0},
            {"power": -80.0, "pf": 0.8},
        ],
        "unixtime": 1001,
    }

    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        return_value=response,
    ):
        monitor.fetch_data()

    snapshot = monitor.poll_health.snapshot()
    assert snapshot["windows"]["60"]["success"] == 1
    assert snapshot["windows"]["60"]["total"] == 1
    assert snapshot["consecutive_failures"] == 0



def test_fetch_data_applies_per_channel_power_scaling():
    monitor = PowerMonitorShelly(
        lambda: "shelly.local",
        channel_scale_getter=lambda: (2.0, 0.5),
    )
    response = Mock()
    response.raise_for_status = Mock()
    response.json.return_value = {
        "emeters": [
            {"power": 400.0, "pf": 0.9, "voltage": 240.0},
            {"power": -80.0, "pf": 0.8},
        ],
        "unixtime": 1001,
    }

    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        return_value=response,
    ):
        monitor.fetch_data()

    assert monitor.powerCh0 == pytest.approx(800.0)
    assert monitor.powerCh1 == pytest.approx(-40.0)
    assert monitor.last_power().ch1Watts == pytest.approx(800.0)
    assert monitor.last_power().ch2Watts == pytest.approx(-40.0)


def test_get_power_applies_channel_scaling_to_power_and_energy():
    monitor = PowerMonitorShelly(
        lambda: "shelly.local",
        channel_scale_getter=lambda: (2.0, 0.5),
    )
    response = Mock()
    response.status_code = 200
    response.json.return_value = {
        "emeters": [
            {
                "power": 400.0,
                "pf": 0.9,
                "voltage": 240.0,
                "total": 10.0,
                "total_returned": 1.0,
            },
            {
                "power": -80.0,
                "pf": 0.8,
                "total": 20.0,
                "total_returned": 2.0,
            },
        ],
    }

    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        return_value=response,
    ):
        power = monitor.getPower()

    assert power.ch1Watts == pytest.approx(800.0)
    assert power.ch2Watts == pytest.approx(-40.0)
    assert power.posEnergyJoulesCh0 == pytest.approx(20.0 * 3600000)
    assert power.negEnergyJoulesCh0 == pytest.approx(2.0 * 3600000)
    assert power.posEnergyJoulesCh1 == pytest.approx(10.0 * 3600000)
    assert power.negEnergyJoulesCh1 == pytest.approx(1.0 * 3600000)


def test_failure_warnings_are_throttled_and_recovery_is_logged(
    monkeypatch, caplog
):
    import evse_controller.drivers.Shelly as shelly_module

    clock = [1000.0]
    monkeypatch.setattr(shelly_module.time, "time", lambda: clock[0])
    monitor = PowerMonitorShelly(lambda: "shelly.local")
    failure = requests.exceptions.ConnectTimeout("slow")

    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        side_effect=failure,
    ):
        with caplog.at_level(logging.WARNING, logger="evse_controller"):
            for _ in range(3):
                monitor.fetch_data()
                clock[0] += 10.0

    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "Failed to fetch data from Shelly" in record.getMessage()
    ]
    assert len(warnings) == 1

    caplog.clear()
    clock[0] += 400.0
    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        side_effect=failure,
    ):
        with caplog.at_level(logging.WARNING, logger="evse_controller"):
            monitor.fetch_data()
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "Failed to fetch data from Shelly" in record.getMessage()
    ]
    assert len(warnings) == 1

    response = Mock()
    response.raise_for_status = Mock()
    response.json.return_value = {
        "emeters": [
            {"power": 400.0, "pf": 0.9, "voltage": 240.0},
            {"power": -80.0, "pf": 0.8},
        ],
        "unixtime": 1001,
    }
    caplog.clear()
    with patch(
        "evse_controller.drivers.Shelly.requests.get",
        return_value=response,
    ):
        with caplog.at_level(logging.INFO, logger="evse_controller"):
            monitor.fetch_data()

    assert any(
        "Shelly fetch recovered" in record.getMessage()
        for record in caplog.records
    )
