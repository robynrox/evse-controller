"""Ownership rules for temporary Wallbox overrides.

Importing the controller itself starts MQTT, OCPP and hardware threads, so the
release rules live in a small pure module and are tested directly here.
"""

from datetime import datetime, timedelta

from evse_controller.execution_state import (
    ControlOverride,
    ExecState,
    override_release_reason,
)


def _override(mode=ExecState.PAUSE, **kwargs):
    return ControlOverride(mode=mode, reason="test", **kwargs)


def test_untimed_override_stays_active():
    assert _override().is_active()


def test_override_expires_at_the_deadline():
    expires = datetime(2026, 11, 8, 18, 0, 0)
    override = _override(expires_at=expires)

    assert override.is_active(expires - timedelta(seconds=1))
    assert not override.is_active(expires)
    assert not override.is_active(expires + timedelta(seconds=1))


def test_override_round_trips_through_state_file_payload():
    expires = datetime(2026, 11, 8, 18, 30, 0)
    original = ControlOverride(
        mode=ExecState.FIXED,
        reason="hold 6 A",
        source="schedule",
        fixed_current=-6,
        expires_at=expires,
    )

    restored = ControlOverride.from_dict(original.to_dict())

    assert restored is not None
    assert restored.mode is ExecState.FIXED
    assert restored.reason == "hold 6 A"
    assert restored.source == "schedule"
    assert restored.fixed_current == -6
    assert restored.expires_at == expires


def test_unknown_or_missing_mode_is_ignored():
    assert ControlOverride.from_dict({}) is None
    assert ControlOverride.from_dict({"mode": "NOT_A_MODE"}) is None


def test_no_override_needs_no_release():
    assert override_release_reason(None) is None


def test_active_override_is_not_released():
    assert override_release_reason(_override()) is None


def test_expired_override_is_released():
    override = _override(
        expires_at=datetime.now() - timedelta(minutes=1)
    )

    assert override_release_reason(override) == "expired"


def test_pause_until_disconnect_releases_when_the_vehicle_leaves():
    override = _override(mode=ExecState.PAUSE_UNTIL_DISCONNECT)

    assert (
        override_release_reason(override, vehicle_disconnected=True)
        == "vehicle disconnected"
    )
    assert (
        override_release_reason(override, vehicle_disconnected=False) is None
    )


def test_unplugging_does_not_release_other_overrides():
    for mode in (
        ExecState.PAUSE,
        ExecState.CHARGE,
        ExecState.DISCHARGE,
        ExecState.SOLAR,
        ExecState.FIXED,
        ExecState.POWER_HOME,
        ExecState.BALANCE,
        ExecState.FREERUN,
        ExecState.OCPP,
    ):
        assert (
            override_release_reason(
                _override(mode=mode), vehicle_disconnected=True
            )
            is None
        ), f"{mode.name} must wait for an explicit SMART command"


def test_override_labels_say_who_owns_the_wallbox():
    from evse_controller.execution_state import describe_override

    text = describe_override(
        _override(mode=ExecState.PAUSE_UNTIL_DISCONNECT), "IOCTGO"
    )

    assert "Remove plug" in text
    assert "waiting for car to disconnect" in text
    assert "override" in text
    assert "IOCTGO observing" in text


def test_fixed_override_label_includes_the_current():
    from evse_controller.execution_state import describe_override

    text = describe_override(
        _override(mode=ExecState.FIXED, fixed_current=-6), "COSY"
    )

    assert "Fixed current -6 A" in text


def test_soc_probe_label_is_explicit():
    from evse_controller.execution_state import describe_override

    text = describe_override(_override(mode=ExecState.SOC_PROBE), "FLUX")

    assert "max charge probe" in text
    assert "override" in text


def test_soc_probe_ends_when_unknown_soc_becomes_valid():
    from evse_controller.execution_state import soc_probe_complete

    assert soc_probe_complete(-1, 42, 5) is True
    assert soc_probe_complete(-1, -1, 5) is False


def test_soc_probe_ends_when_the_reported_soc_changes():
    from evse_controller.execution_state import soc_probe_complete

    assert soc_probe_complete(50, 50, 30) is False
    assert soc_probe_complete(50, 51, 30) is True


def test_soc_probe_times_out_if_the_soc_never_changes():
    from evse_controller.execution_state import soc_probe_complete

    assert soc_probe_complete(50, 50, 89, 90) is False
    assert soc_probe_complete(50, 50, 90, 90) is True


def test_startup_probe_skips_when_raw_or_recent_soc_is_valid():
    from evse_controller.execution_state import startup_soc_probe_needed

    assert not startup_soc_probe_needed(35.0, None)
    assert not startup_soc_probe_needed(0.0, 35.07)
    assert not startup_soc_probe_needed(-1.0, 35.0)
    assert startup_soc_probe_needed(0.0, None)
    assert startup_soc_probe_needed(4.0, -1.0)


def test_control_mode_change_is_allowed_without_an_idle_handoff():
    from evse_controller.execution_state import control_mode_change_blocked

    assert not control_mode_change_blocked(
        "control_comp", "preview", idle_ocpp_active=False
    )


def test_control_mode_change_is_blocked_while_idle_ocpp_owns_the_wallbox():
    from evse_controller.execution_state import control_mode_change_blocked

    assert control_mode_change_blocked(
        "control_comp", "preview", idle_ocpp_active=True
    )


def test_control_mode_change_to_the_same_mode_is_not_blocked():
    from evse_controller.execution_state import control_mode_change_blocked

    assert not control_mode_change_blocked(
        "preview", "preview", idle_ocpp_active=True
    )


def test_control_mode_change_without_a_request_is_not_blocked():
    from evse_controller.execution_state import control_mode_change_blocked

    assert not control_mode_change_blocked(
        None, "preview", idle_ocpp_active=True
    )


def test_unplug_settle_only_applies_after_ocpp():
    from evse_controller.execution_state import unplug_settle_deadline

    now = datetime(2026, 11, 27, 23, 0, 0)
    assert unplug_settle_deadline(now, ocpp_was_active=False) is None
    assert unplug_settle_deadline(
        now, ocpp_was_active=True
    ) == now + timedelta(seconds=60)


def test_unplug_settle_covers_the_transition_minute():
    from evse_controller.execution_state import unplug_settle_active

    now = datetime(2026, 11, 27, 23, 0, 0)
    deadline = now + timedelta(seconds=60)

    assert unplug_settle_active(deadline, now)
    assert unplug_settle_active(deadline, now + timedelta(seconds=59))
    assert not unplug_settle_active(deadline, now + timedelta(seconds=60))
    assert not unplug_settle_active(None, now)


def test_ocpp_control_masks_disconnected_readings():
    from evse_controller.execution_state import ocpp_masks_disconnect

    for label in ("switch blanking", "active OCPP handoff"):
        assert ocpp_masks_disconnect(
            disconnected=True,
            ocpp_active=True,
        ), label


def test_real_disconnect_outside_ocpp_control_is_not_masked():
    from evse_controller.execution_state import ocpp_masks_disconnect

    assert not ocpp_masks_disconnect(
        disconnected=True,
        ocpp_active=False,
    )
    assert not ocpp_masks_disconnect(
        disconnected=False,
        ocpp_active=True,
    )


def test_reconnect_is_only_confirmed_after_the_stability_window():
    from evse_controller.execution_state import reconnect_confirmed

    now = datetime(2026, 11, 27, 22, 34, 0)
    candidate = now

    assert not reconnect_confirmed(candidate, now + timedelta(seconds=29))
    assert reconnect_confirmed(candidate, now + timedelta(seconds=30))
    assert not reconnect_confirmed(None, now)


def test_max_charge_probe_keeps_going_while_the_soc_is_invalid():
    from evse_controller.execution_state import soc_probe_should_finish

    assert not soc_probe_should_finish(-1, -1, 5)
    assert not soc_probe_should_finish(-1, -1, 1799)
    assert soc_probe_should_finish(-1, -1, 1800)
    assert not soc_probe_should_finish(4, 4, 5)
    assert soc_probe_should_finish(4, 5, 5)
    assert soc_probe_should_finish(-1, 5, 5)


def test_max_charge_probe_ends_immediately_when_the_soc_is_valid():
    from evse_controller.execution_state import soc_probe_should_finish

    # Any valid current reading is enough; do not hold full current waiting
    # for the value to change.
    assert soc_probe_should_finish(50, 50, 0)
    assert soc_probe_should_finish(50, 51, 0)
    assert soc_probe_should_finish(4, 5, 0)
    assert soc_probe_should_finish(-1, 5, 0)

    # A valid start that drops to an invalid reading keeps charging.
    assert not soc_probe_should_finish(50, 4, 90)
    assert soc_probe_should_finish(50, 4, 1800)


def test_invalid_soc_rise_resets_only_on_a_new_high():
    from evse_controller.execution_state import invalid_soc_has_risen

    assert invalid_soc_has_risen(-1, 0)
    assert invalid_soc_has_risen(0, 1)
    assert invalid_soc_has_risen(3, 4)
    assert not invalid_soc_has_risen(4, 4)
    assert not invalid_soc_has_risen(4, 3)
    assert not invalid_soc_has_risen(2, 2)
    assert invalid_soc_has_risen(2, 4)
    # A valid reading ends the invalid phase rather than restarting it.
    assert not invalid_soc_has_risen(4, 5)
    # The first invalid reading after a valid one starts a fresh window.
    assert invalid_soc_has_risen(50, 4)
    assert not invalid_soc_has_risen(None, -1)
