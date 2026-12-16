"""The controller must not start polling threads half-initialised.

A fast Shelly failure during construction used to reach update() before
``history`` existed and produce a traceback in the PowerMonitor thread.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import evse_controller.drivers.EvseController as evse_module
from evse_controller.drivers.EvseController import EvseController


def test_polling_threads_start_after_controller_state_exists(monkeypatch):
    events = []

    class FakePollingThread:
        def __init__(self, monitor, offset=0.0, name=None):
            self.monitor = monitor
            self.offset = offset
            self.name = name

        def attach(self, observer):
            events.append(
                (self.name, "attach", hasattr(observer, "history"))
            )

        def start(self):
            events.append((self.name, "start", True))

    monkeypatch.setattr(
        evse_module, "PowerMonitorShelly", lambda *a, **k: Mock()
    )
    monkeypatch.setattr(
        evse_module, "PowerMonitorPollingThread", FakePollingThread
    )
    monkeypatch.setattr(
        evse_module, "BatteryTelemetryRecorder", lambda *a, **k: Mock()
    )
    monkeypatch.setattr(evse_module, "HistoryStore", lambda *a, **k: Mock())
    monkeypatch.setattr(evse_module, "set_hardware_limits", lambda *a: None)
    monkeypatch.setattr(evse_module, "subscribe_limits", lambda *a: None)
    monkeypatch.setattr(
        evse_module,
        "EvseThreadInterface",
        SimpleNamespace(
            get_instance=lambda: SimpleNamespace(
                hardware_limits=lambda: Mock()
            )
        ),
    )
    monkeypatch.setattr(
        evse_module, "WallboxAPIWithOCPP", lambda *a, **k: Mock(
            is_ocpp_enabled=Mock(return_value=False)
        )
    )
    monkeypatch.setattr(evse_module, "EventBus", lambda: Mock())
    monkeypatch.setattr(
        evse_module.config, "INFLUXDB_ENABLED", False, raising=False
    )

    controller = EvseController(Mock())

    assert hasattr(controller, "history")
    assert events == [
        ("PrimaryMonitor", "attach", True),
        ("PrimaryMonitor", "start", True),
        ("SecondaryMonitor", "attach", True),
        ("SecondaryMonitor", "start", True),
    ]
