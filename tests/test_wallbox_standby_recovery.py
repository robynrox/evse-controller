"""Tests for unexpected Wallbox standby detection and recovery."""

import time

from evse_controller.drivers.EvseController import EvseController
from evse_controller.drivers.evse.async_interface import EvseState
from evse_controller.drivers.evse.wallbox.wallbox_thread import (
    WallboxThread,
)


class RecordingWallboxApi:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.reset_calls = 0
        self.reset_serials = []

    def authenticate(self):
        return True

    def restartCharger(self, serial):
        self.reset_calls += 1
        self.reset_serials.append(serial)
        if self.fail:
            raise RuntimeError("API down")
        return True


def _wait_for(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not reached in time")


def _make_thread(tmp_path, api=None):
    api = api or RecordingWallboxApi()
    thread = WallboxThread(
        "dummy_host",
        modbus_client=object(),
        poll_interval=1.0,
        wallbox_username="u",
        wallbox_password="p",
        wallbox_serial="SERIAL",
        wallbox_api_client=api,
        standby_state_path=tmp_path / "wallbox_standby.json",
    )
    return thread, api


def test_expected_short_boot_standby_is_ignored(tmp_path):
    thread, api = _make_thread(tmp_path)
    base = time.time()
    thread._state.evse_state = EvseState.STANDBY

    thread._handle_standby_recovery(now=base)
    thread._handle_standby_recovery(now=base + 6.0)
    thread._state.evse_state = EvseState.WAITING_FOR_CAR_DEMAND
    thread._handle_standby_recovery(now=base + 7.0)

    status = thread.standby_recovery_status(now=base + 8.0)
    assert status["occurred"] is False
    assert status["events"] == []
    assert api.reset_calls == 0


def test_unexpected_standby_triggers_one_auto_reset_and_status(
    tmp_path,
):
    thread, api = _make_thread(tmp_path)
    base = time.time()
    thread._state.evse_state = EvseState.STANDBY

    thread._handle_standby_recovery(now=base)
    thread._handle_standby_recovery(
        now=base + thread.STANDBY_RECOVERY_DELAY_SECONDS - 0.1
    )
    assert api.reset_calls == 0

    # Use a real timestamp for the async restart comparison.
    trigger = max(base + 15.0, time.time() + 15.0)
    thread._handle_standby_recovery(now=trigger)
    _wait_for(lambda: api.reset_calls == 1)
    assert api.reset_serials == ["SERIAL"]

    status = thread.standby_recovery_status(now=trigger + 1.0)
    assert status["occurred"] is True
    assert status["active"] is True
    assert status["manual_intervention_required"] is False
    assert status["auto_reset_available"] is False
    assert status["started_at"] is not None
    assert status["last_auto_reset_at"] is not None
    assert len(status["events"]) == 1
    event = status["events"][0]
    assert event["action"] == "auto_reset"
    assert event["reset_requested_at"] is not None
    assert (tmp_path / "wallbox_standby.json").exists()

    thread._finish_restart()
    thread._state.evse_state = EvseState.WAITING_FOR_CAR_DEMAND
    thread._handle_standby_recovery(now=trigger + 20.0)
    recovered = thread.standby_recovery_status(
        now=trigger + 21.0
    )
    assert recovered["occurred"] is True
    assert recovered["active"] is False
    assert recovered["resolved_at"] is not None
    assert recovered["events"][0]["resolved_at"] is not None


def test_second_standby_within_24h_requires_manual_intervention(
    tmp_path,
):
    thread, api = _make_thread(tmp_path)
    base = max(time.time(), 10.0)
    thread._state.evse_state = EvseState.STANDBY
    first_start = base + 100.0
    thread._handle_standby_recovery(now=first_start)
    thread._handle_standby_recovery(now=first_start + 15.0)
    _wait_for(lambda: api.reset_calls == 1)
    thread._finish_restart()
    thread._state.evse_state = EvseState.WAITING_FOR_CAR_DEMAND
    thread._handle_standby_recovery(now=first_start + 30.0)

    second_start = first_start + 3600.0
    thread._state.evse_state = EvseState.STANDBY
    thread._handle_standby_recovery(now=second_start)
    thread._handle_standby_recovery(now=second_start + 15.0)

    assert api.reset_calls == 1
    status = thread.standby_recovery_status(
        now=second_start + 20.0
    )
    assert status["active"] is True
    assert status["manual_intervention_required"] is True
    assert status["auto_reset_available"] is False
    assert len(status["events"]) == 2
    assert status["events"][-1]["action"] == "manual_required"
    assert status["events"][-1]["started_at"] is not None


def test_24h_budget_persists_and_expires(tmp_path):
    path = tmp_path / "wallbox_standby.json"
    thread, api = _make_thread(tmp_path)
    base = max(time.time(), 10.0)
    thread._state.evse_state = EvseState.STANDBY
    start = base + 100.0
    thread._handle_standby_recovery(now=start)
    thread._handle_standby_recovery(now=start + 15.0)
    _wait_for(lambda: api.reset_calls == 1)
    thread._finish_restart()
    thread._state.evse_state = EvseState.WAITING_FOR_CAR_DEMAND
    thread._handle_standby_recovery(now=start + 30.0)
    assert path.exists()

    # A new controller process loads the persisted reset timestamp.
    restarted = WallboxThread(
        "dummy_host",
        modbus_client=object(),
        poll_interval=1.0,
        wallbox_username="u",
        wallbox_password="p",
        wallbox_serial="SERIAL",
        wallbox_api_client=api,
        standby_state_path=path,
    )
    thread = restarted
    thread._state.evse_state = EvseState.STANDBY
    within = start + 3600.0
    thread._handle_standby_recovery(now=within)
    thread._handle_standby_recovery(now=within + 15.0)
    assert api.reset_calls == 1
    status = thread.standby_recovery_status(now=within + 20.0)
    assert status["manual_intervention_required"] is True

    # Recover, then a fresh standby after the 24-hour cooldown is allowed
    # to use another automatic reset.
    thread._finish_restart()
    thread._state.evse_state = EvseState.WAITING_FOR_CAR_DEMAND
    thread._handle_standby_recovery(now=within + 30.0)
    later = start + 24 * 60 * 60 + 60.0
    thread._state.evse_state = EvseState.STANDBY
    thread._handle_standby_recovery(now=later)
    thread._handle_standby_recovery(now=later + 15.0)
    _wait_for(lambda: api.reset_calls == 2)
    assert api.reset_calls == 2


def test_failed_auto_reset_marks_manual_intervention(tmp_path):
    api = RecordingWallboxApi(fail=True)
    thread, _ = _make_thread(tmp_path, api)
    base = max(time.time(), 10.0)
    thread._state.evse_state = EvseState.STANDBY
    thread._handle_standby_recovery(now=base)
    thread._handle_standby_recovery(now=base + 15.0)
    _wait_for(lambda: api.reset_calls == 1)
    _wait_for(
        lambda: thread.standby_recovery_status(
            now=base + 16.0
        )["events"][0]["action"] == "manual_required"
    )
    status = thread.standby_recovery_status(now=base + 17.0)
    assert status["manual_intervention_required"] is True
    assert "API down" in status["events"][0]["reset_error"]


def test_evse_controller_delegates_wallbox_standby_status():
    class StubEvse:
        def standby_recovery_status(self):
            return {"occurred": True}

    class BrokenEvse:
        def standby_recovery_status(self):
            raise RuntimeError("boom")

    controller = type("Controller", (), {})()
    controller.evse = StubEvse()
    assert EvseController.get_wallbox_standby_status(controller) == {
        "occurred": True
    }
    controller.evse = BrokenEvse()
    assert EvseController.get_wallbox_standby_status(controller) is None
    controller.evse = object()
    assert EvseController.get_wallbox_standby_status(controller) is None
