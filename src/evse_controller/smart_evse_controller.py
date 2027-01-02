import os
import sys
import signal
import threading
from evse_controller.execution_state import (
    ControlOverride,
    ExecState,
    SOC_PROBE_INVALID_TIMEOUT_SECONDS,
    UNPLUG_OCPP_SETTLE_SECONDS,
    VALID_SOC_FLOOR_PERCENT,
    describe_override,
    invalid_soc_has_risen,
    ocpp_masks_disconnect,
    override_release_reason,
    reconnect_confirmed,
    soc_probe_should_finish,
    startup_soc_probe_needed,
    unplug_settle_active,
    unplug_settle_deadline,
)
from evse_controller.drivers.EvseController import ControlState, EvseController, EvseState
from evse_controller.drivers.Shelly import PowerMonitorShelly
from evse_controller.tariffs.manager import TariffManager
import time
import random
import math
import queue
import threading
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import List, Dict, Optional
from evse_controller.utils.paths import ensure_data_dirs
from evse_controller.drivers.evse.async_interface import (
    DISCONNECTED_STATES,
    EvseThreadInterface,
)
from evse_controller.utils.memory_monitor import MemoryMonitor
from evse_controller.control_watchdog import ControlLoopWatchdog, STALL_SECONDS
from evse_controller.mqtt import MQTTManager

# Ensure data directories exist before anything else
print("Ensuring data directories exist...", file=sys.stderr)
ensure_data_dirs()

# Now import the rest of the modules
from evse_controller.utils.logging_config import setup_logging, debug, info, warning, error, critical
from evse_controller.utils.config import config
from evse_controller.scheduler import Scheduler, ScheduledEvent
from evse_controller.energy_sessions import (
    BIDIRECTIONAL,
    HOME_ONLY,
    OCPP as OCPP_SESSION,
    PAUSE as PAUSE_SESSION,
    SOLAR_ONLY,
    floor_to_slot,
    session_store,
)
from evse_controller.ev_readiness import ev_readiness_store
from evse_controller.ev_readiness_schedule import ev_readiness_scheduler
from evse_controller.ocpp_auto import maybe_schedule_auto_ocpp
from evse_controller.ocpp_timing import (
    OcppSwitchWindow,
    idle_run_key,
    switch_window,
)
from evse_controller.ocpp_slot import (
    OcppChargeTracker,
    should_flag_ocpp_slot,
)
from evse_controller.live_model_fit import live_model_fit
from evse_controller.build_info import current_build_info
from evse_controller.planner.history import (
    planner_history,
    planner_history_archiver,
)
from evse_controller.power_log import power_log_archiver
from evse_controller.vehicle_profiles import vehicle_profiles
from evse_controller.weather import weather_refresher

# Setup logging
logger = setup_logging()
info("Starting EVSE controller...")
info(f"BUILD {current_build_info().summary()}")

info(f"Using config file: {config.CONFIG_FILE}")

# Main application
active_override: Optional[ControlOverride] = None

#: A control session the user explicitly dismissed by choosing SMART.  It is
#: skipped until its window ends, so the manual command really does win.
_dismissed_session_id: Optional[str] = None
_idle_ocpp_window: Optional[OcppSwitchWindow] = None
_idle_ocpp_key: Optional[datetime] = None
_idle_ocpp_rng = random.Random()
_idle_ocpp_retry_after: Optional[datetime] = None
_idle_ocpp_dismissed_key: Optional[datetime] = None
_idle_ocpp_waiting_plan = False
_session_ocpp_windows: dict[str, OcppSwitchWindow] = {}

#: Deadline for the post-OCPP unplug settle.  While set and in the future,
#: the pause-until-disconnect hold ignores transitional Wallbox states.
_unplug_settle_until: Optional[datetime] = None

#: Last Wallbox state seen by the 1-second transition watcher.
_last_evse_state: Optional[EvseState] = None
#: First stable connected poll after a disconnect.  The reconnect is only
#: trusted, and a SoC probe only started, once this is old enough.
_reconnect_candidate_since: Optional[datetime] = None
#: True after a disconnect until the car is seen again.
_awaiting_reconnect = False
#: Check an invalid SoC once after a process restart, even though there is no
#: reconnect event to arm the usual post-reconnect probe.
_startup_soc_check_pending = True
#: The max-charge post-reconnect SoC probe, if one is running.
_soc_probe_started_at: Optional[datetime] = None
_soc_probe_start_soc: Optional[int] = None
_soc_probe_current: Optional[float] = None
#: Highest raw SoC seen while the probe reading is still below the valid
#: floor.  A new high means charging is genuinely working, so the safety
#: timer restarts.
_soc_probe_max_raw: Optional[float] = None
#: Last disconnect event, used to pair it with the next reconnect.
_last_vehicle_disconnect: Optional[dict] = None
#: Continuous OCPP-controlled charging time within the current slot.
_ocpp_charge_tracker = OcppChargeTracker()
#: Reconnect waiting for the SoC probe to measure the new battery level.
_pending_vehicle_reconnect: Optional[dict] = None
#: Last valid SoC seen while the car was connected.
_last_valid_vehicle_soc: Optional[float] = None

#: Monotonic time of the last completed control-loop pass.  Exposed to the
#: container healthcheck so a hung loop is not reported as healthy.
_last_control_tick: Optional[float] = None

SOC_PROBE_TIMEOUT_SECONDS = 90.0


def control_loop_health() -> dict:
    """Return the control loop's liveness for the container healthcheck.

    ``starting`` is healthy: the web server can answer before ``main()`` has
    completed its first pass.  Once the loop has beaten, a tick older than the
    watchdog's stall threshold is reported as unhealthy.
    """
    tick = _last_control_tick
    if tick is None:
        return {
            "ok": True,
            "state": "starting",
            "stalled_seconds": None,
        }
    stalled = max(0.0, time.monotonic() - tick)
    return {
        "ok": stalled < STALL_SECONDS,
        "state": "running" if stalled < STALL_SECONDS else "stalled",
        "stalled_seconds": round(stalled, 1),
    }


def _soc_probe_amps() -> float:
    """Current for the max-charge probe, even before one has started."""
    return float(
        _soc_probe_current
        if _soc_probe_current is not None
        else config.WALLBOX_MAX_CHARGE_CURRENT
    )

def ensure_ocpp_disabled():
    """Ensure OCPP is disabled by using the OCPPManager.
    This function can be called even if OCPP is already disabled.
    """
    # Use OCPPManager to disable OCPP
    try:
        from evse_controller.drivers.evse.ocpp_manager import ocpp_manager
        ocpp_manager.set_state(False)  # Disable OCPP
        # Mark as disabled in our logical state
        print("OCPP disable request sent successfully")
        return True
    except Exception as e:
        error(f"Failed to send OCPP disable request: {e}")
        print("Failed to send OCPP disable request")
        return False


def _ocpp_mode_active() -> bool:
    """Whether OCPP currently owns the Wallbox.

    Prefers the explicit override, then the manager's confirmed state.  Used
    by the unplug hold to decide whether the Wallbox needs a transition
    settle before its state can be trusted.
    """
    if active_override is not None and active_override.mode == ExecState.OCPP:
        return True
    try:
        from evse_controller.drivers.evse.ocpp_manager import ocpp_manager

        return ocpp_manager.get_state() is True
    except Exception:
        return False


def _ocpp_transition_blanking() -> bool:
    """Whether an OCPP on/off switch is still inside its blanking window."""
    try:
        from evse_controller.drivers.evse.ocpp_manager import (
            ocpp_switch_blanking,
        )

        return ocpp_switch_blanking()
    except Exception:
        return False


def _arm_unplug_settle(ocpp_was_active: bool) -> None:
    """Start the post-OCPP settle before the unplug hold trusts the state."""
    global _unplug_settle_until
    _unplug_settle_until = unplug_settle_deadline(
        datetime.now(), ocpp_was_active=ocpp_was_active
    )
    if _unplug_settle_until is not None:
        info(
            "CONTROL UNPLUG: waiting "
            f"{UNPLUG_OCPP_SETTLE_SECONDS:.0f}s for the Wallbox to leave "
            "OCPP before checking the cable"
        )


def enter_freerun_mode():
    """Enter FREERUN mode with proper OCPP handling."""
    global execState  # Ensure we can modify the global execState variable
    info("Disabling OCPP mode for the Wallbox (exits to FREERUN)")
    # Use OCPPManager to disable OCPP
    try:
        from evse_controller.drivers.evse.ocpp_manager import ocpp_manager
        ocpp_manager.set_state(False)  # Disable OCPP
        print("OCPP disable request sent successfully")
        success = True
    except Exception as e:
        error(f"Failed to send OCPP disable request: {e}")
        print("Failed to send OCPP disable request")
        success = False
    
    if success:
        execState = ExecState.FREERUN
    
    # Set freerun mode at the EVSE level regardless of OCPP success/failure
    evseController.setFreeRun()
    return success


# Initialize core components at module level
execQueue = queue.SimpleQueue()
mqttManager = MQTTManager(execQueue)
tariffManager = TariffManager(execQueue)
evseController = EvseController(tariffManager)

# Initialize the OCPP manager to start worker threads
from evse_controller.drivers.evse.ocpp_manager import ocpp_manager
ocpp_manager.initialize()

# State persistence file
STATE_FILE = config.SCHEDULE_FILE.parent / "exec_state.json"

# Global variable to track fixed current value (for FIXED state)
_fixed_current_amps = None

def _save_exec_state():
    """Save current execution state to file for persistence across restarts."""
    try:
        state_data = {
            "exec_state": execState.name,
            "previous_state": previous_state.name if previous_state else None,
            "fixed_current_amps": _fixed_current_amps,  # Persist fixed current for FIXED state
            "override": (
                active_override.to_dict()
                if active_override is not None
                else None
            ),
            "timestamp": datetime.now().isoformat()
        }
        with STATE_FILE.open('w') as f:
            json.dump(state_data, f, indent=2)
        debug(f"Saved execution state: {execState.name}")
    except Exception as e:
        error(f"Failed to save execution state: {e}")

def _load_exec_state():
    """Load execution state from file (for recovery after restart)."""
    if not STATE_FILE.exists():
        return None, None, None, None
    
    try:
        with STATE_FILE.open('r') as f:
            state_data = json.load(f)
        
        exec_state_name = state_data.get("exec_state")
        previous_state_name = state_data.get("previous_state")
        fixed_current = state_data.get("fixed_current_amps")
        override_payload = state_data.get("override")
        
        exec_state = ExecState[exec_state_name] if exec_state_name else None
        previous_state = ExecState[previous_state_name] if previous_state_name else None
        override = (
            ControlOverride.from_dict(override_payload)
            if isinstance(override_payload, dict)
            else None
        )
        if override is not None and not override.is_active():
            override = None
        
        info(f"Loaded execution state: {exec_state.name} (previous: {previous_state.name if previous_state else 'None'}, fixed_current: {fixed_current}, override: {override.mode.name if override else 'None'})")
        return exec_state, previous_state, fixed_current, override
    except Exception as e:
        error(f"Failed to load execution state: {e}")
        return None, None, None, None

def _note_tariff_control_event(reason: str) -> None:
    """Invalidate the tariff's committed DP slot action after a control change."""
    tariff = tariffManager.get_tariff()
    note = getattr(tariff, "note_control_event", None)
    if not callable(note):
        return
    try:
        note(reason)
    except Exception as exc:
        warning(f"CONTROL: could not invalidate tariff slot action: {exc}")


def _set_exec_state(new_state, new_previous_state=None):
    """Set execution state and persist it to disk."""
    global execState, previous_state
    previous = globals().get("execState")
    execState = new_state
    if new_previous_state is not None:
        previous_state = new_previous_state
    _save_exec_state()
    if previous is not new_state:
        _note_tariff_control_event(
            "exec state "
            f"{getattr(previous, 'name', previous)} -> {new_state.name}"
        )
    info(f"Execution state changed to: {new_state.name}")


def _ensure_tariff_active() -> None:
    """Keep the configured tariff alive as the observer during overrides."""
    if tariffManager.get_tariff() is not None:
        return
    try:
        tariffManager.start_tariff()
    except Exception as exc:
        warning(f"Could not start observer tariff: {exc}")


def _set_override(mode: ExecState, reason: str, *, source: str = "dashboard",
                  fixed_current: Optional[int] = None,
                  expires_at: Optional[datetime] = None) -> ControlOverride:
    """Take temporary actuator ownership while the tariff keeps observing."""
    global active_override, _unplug_settle_until
    _unplug_settle_until = None
    if source == "dashboard":
        # A dashboard command is an immediate override of the plan.  Cancel
        # the current idle-OCPP run so the same run cannot re-arm when this
        # override ends; a later, distinct idle run can still arm.
        _dismiss_idle_ocpp()
    _ensure_tariff_active()
    active_override = ControlOverride(
        mode=mode,
        reason=reason,
        source=source,
        fixed_current=fixed_current,
        expires_at=expires_at,
    )
    _set_exec_state(mode)
    _note_tariff_control_event(f"override {mode.name}: {reason}")
    info(
        f"CONTROL OVERRIDE: {mode.name} ({reason}); tariff remains active "
        "as an observer"
    )
    return active_override


def _clear_override(reason: str = "cleared") -> None:
    global active_override, _unplug_settle_until
    _unplug_settle_until = None
    if active_override is None:
        return
    info(f"CONTROL OVERRIDE CLEARED: {reason}")
    active_override = None
    _save_exec_state()
    _note_tariff_control_event(f"override cleared: {reason}")


def _tariff_display_name() -> str:
    tariff = tariffManager.get_tariff()
    if tariff is None:
        return "no tariff"
    return tariff.__class__.__name__.replace("Tariff", "")


def _valid_soc(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or number > 100:
        return None
    return number


def _reported_soc() -> Optional[float]:
    try:
        return _valid_soc(evseController.getBatteryChargeLevel())
    except Exception:
        return None


def _reconnect_anchor_soc() -> Optional[float]:
    """The freshest usable SoC for anchoring a reconnect estimate.

    The unfiltered register is preferred: the validated ``battery_level`` can
    still be the last known value from before the car was driven.  A raw value
    below the hardware-valid floor is not used as a pack anchor.
    """
    try:
        raw = _valid_soc(evseController.getRawBatteryChargeLevel())
    except Exception:
        raw = None
    if raw is not None and raw >= VALID_SOC_FLOOR_PERCENT:
        return raw
    return _reported_soc()


def _recent_tariff_soc() -> Optional[float]:
    """A valid SoC estimate restored by the active tariff, if any."""
    try:
        tariff = tariffManager.get_tariff()
    except Exception:
        return None
    if tariff is None:
        return None
    estimator = getattr(tariff, "_soc_estimator", None)
    value = _valid_soc(getattr(estimator, "soc_percent", None))
    if value is None or value < VALID_SOC_FLOOR_PERCENT:
        return None
    return value


def _reconnect_soc_pending() -> bool:
    """Whether a reconnect is still waiting to establish a usable SoC."""
    return (
        _reconnect_candidate_since is not None
        or _awaiting_reconnect
    )


def _vehicle_slot(now: datetime) -> int:
    return now.hour * 2 + (1 if now.minute >= 30 else 0)


def complete_pending_vehicle_change(
    reason: str = "vehicle change",
) -> Optional[dict]:
    """Apply an armed vehicle change to the live tariff and profile store."""
    pending = vehicle_profiles.pending_change()
    if pending is None:
        return None
    tariff = tariffManager.get_tariff()
    archived_ledger = None
    if tariff is not None:
        snapshot = getattr(tariff, "vehicle_state_snapshot", None)
        if callable(snapshot):
            try:
                archived_ledger = snapshot()
            except Exception as exc:
                warning(
                    "VEHICLE: could not snapshot the old ledger before "
                    f"the vehicle change: {exc}"
                )
    profile = vehicle_profiles.complete_pending_change(
        applied_at=datetime.now(),
        archived_ledger=archived_ledger,
    )
    if profile is None:
        return None
    try:
        if ev_readiness_store.active() is not None:
            ev_readiness_store.cancel(reason=reason)
    except Exception as exc:
        warning(f"VEHICLE: could not cancel active readiness target: {exc}")
    if tariff is not None:
        apply_profile = getattr(tariff, "apply_vehicle_profile", None)
        if callable(apply_profile):
            try:
                apply_profile(profile)
            except Exception as exc:
                warning(
                    "VEHICLE: could not apply the new profile to the live "
                    f"tariff: {exc}"
                )
    info(
        f"VEHICLE: Changed to {profile.get('label')} "
        f"({profile.get('id')}); nominal "
        f"{float(profile.get('nominal_capacity_kwh', 0)):.1f} kWh, "
        f"provisional effective "
        f"{float(profile.get('effective_soc_capacity_kwh', 0)):.3f} kWh"
    )
    return profile


def _record_vehicle_event(event: dict) -> None:
    try:
        day = datetime.fromisoformat(str(event["ts"])).date()
        planner_history.record_vehicle_event(day, event)
    except Exception as exc:
        warning(f"CONTROL VEHICLE EVENT: could not record event: {exc}")


def _record_vehicle_disconnect() -> None:
    """Record the time and reported SoC when the car disappears."""
    global _last_vehicle_disconnect

    now = datetime.now()
    soc = _reported_soc()
    if soc is None:
        soc = _last_valid_vehicle_soc
    if _pending_vehicle_reconnect is not None:
        _finalize_vehicle_reconnect(soc, "disconnected_before_measure")
    event = {
        "ts": now.isoformat(),
        "day": now.date().isoformat(),
        "slot": _vehicle_slot(now),
        "event": "disconnect",
        "soc": soc,
        "soc_source": "reported" if soc is not None else "unavailable",
    }
    _last_vehicle_disconnect = event
    _record_vehicle_event(event)
    _note_vehicle_departed()


def _start_vehicle_reconnect() -> None:
    """Start pairing a reconnect with the last disconnect."""
    global _pending_vehicle_reconnect

    now = datetime.now()
    disconnect = _last_vehicle_disconnect or {}
    before = disconnect.get("soc")
    if before is None:
        before = _last_valid_vehicle_soc
    _pending_vehicle_reconnect = {
        "ts": now.isoformat(),
        "day": now.date().isoformat(),
        "slot": _vehicle_slot(now),
        "event": "reconnect",
        "soc_before": before,
        "disconnect_ts": disconnect.get("ts"),
    }


def _finalize_vehicle_reconnect(soc, source: str) -> None:
    """Write the reconnect event once the new SoC has been measured."""
    global _pending_vehicle_reconnect

    pending = _pending_vehicle_reconnect
    if pending is None:
        return
    measured = _valid_soc(soc)
    if measured is None:
        measured = _reported_soc()
    before = _valid_soc(pending.get("soc_before"))
    delta = (
        measured - before
        if measured is not None and before is not None
        else None
    )
    duration = None
    disconnect_ts = pending.get("disconnect_ts")
    reconnect_ts = pending.get("ts")
    if disconnect_ts and reconnect_ts:
        try:
            duration = (
                datetime.fromisoformat(str(reconnect_ts))
                - datetime.fromisoformat(str(disconnect_ts))
            ).total_seconds()
        except (TypeError, ValueError):
            duration = None
    event = {
        **pending,
        "event": "reconnect",
        "measured_at": datetime.now().isoformat(),
        "soc": measured,
        "soc_source": source,
        "soc_delta": delta,
        "soc_measured": (
            measured is not None
            and source in ("probe", "probe_timeout", "timeout", "reported")
        ),
        "duration_s": duration,
    }
    _attach_away_estimate(event, disconnect_ts, reconnect_ts)
    _record_vehicle_event(event)
    _pending_vehicle_reconnect = None
    try:
        complete_pending_vehicle_change(
            reason="vehicle changed on reconnect"
        )
    except Exception as exc:
        warning(f"VEHICLE: pending change completion failed: {exc}")


def _attach_away_estimate(event: dict, disconnect_ts, reconnect_ts) -> None:
    """Attach the EV Away plan that covered this trip, for later learning.

    The measured ``soc_delta`` is already on the event.  Keeping the session's
    distance, canonical energy, conversion and margin lets an offline report
    compare the estimate with the outcome without depending on today's
    configuration or on a session that may since have been deleted.
    """
    try:
        reconnect = datetime.fromisoformat(str(reconnect_ts))
    except (TypeError, ValueError):
        return
    try:
        disconnect = datetime.fromisoformat(str(disconnect_ts))
    except (TypeError, ValueError):
        disconnect = None
    away = {}
    if disconnect is not None and disconnect < reconnect:
        away = session_store.away_estimate_for_interval(
            disconnect, reconnect
        )
    if not away:
        away = session_store.away_estimate_for_interval(
            reconnect, reconnect + timedelta(seconds=1)
        )
    if away:
        event.update(away)


def _note_vehicle_returned(when: datetime) -> None:
    """End an EV Away window and rebuild the plan after a confirmed return.

    The away window is inclusive, so a return in its last slot is expected.
    A confirmed return in any slot is treated the same way: the remaining
    away estimate is dropped from the current slot onward and the measured
    reconnect SoC becomes the anchor for the next plan.
    """
    session = None
    try:
        session = session_store.end_away_on_return(when)
    except Exception as exc:
        warning(f"CONTROL: could not end the EV Away window: {exc}")
    if session is not None:
        ended_at = min(session.end, floor_to_slot(when))
        info(
            f"EV AWAY: {session.label} ended at {ended_at:%H:%M} after the "
            "car returned"
        )
    tariff = tariffManager.get_tariff()
    note = getattr(tariff, "note_vehicle_returned", None)
    if callable(note):
        try:
            note(_reconnect_anchor_soc())
        except TypeError:
            # Other tariff implementations may only have the older no-arg
            # hook; still rebuild their plan.
            try:
                note()
            except Exception as exc:
                warning(
                    "CONTROL: could not rebuild the plan after the EV "
                    f"returned: {exc}"
                )
        except Exception as exc:
            warning(
                "CONTROL: could not rebuild the plan after the EV returned: "
                f"{exc}"
            )


def _note_vehicle_departed() -> None:
    """Tell the active tariff that the car has left; clear stale estimates."""
    tariff = tariffManager.get_tariff()
    note = getattr(tariff, "note_vehicle_departed", None)
    if not callable(note):
        return
    try:
        note()
    except Exception as exc:
        warning(
            "CONTROL: could not clear the SoC estimate after the EV left: "
            f"{exc}"
        )


def _begin_soc_probe() -> None:
    """Max-charge until a reconnected car reports a determined SoC.

    A low or unknown reading is not a safe state to sit in: the probe charges
    at the full configured rate and hands control back on the next watcher
    tick once the reported SoC is valid.  It does not wait for the value to
    change or for the normal timeout when a usable reading is already there.
    """
    global _soc_probe_started_at, _soc_probe_start_soc, _soc_probe_current
    global _soc_probe_max_raw

    if active_override is not None:
        return
    raw_soc = evseController.getRawBatteryChargeLevel()
    if raw_soc is not None and raw_soc >= VALID_SOC_FLOOR_PERCENT:
        # The reconnect already has a usable reading.  Do not take the
        # Wallbox to full current just to see whether the value changes.
        info(
            "CONTROL RECONNECT: SoC "
            f"{raw_soc}% is already valid; returning to smart control"
        )
        _finalize_vehicle_reconnect(raw_soc, "reported")
        _note_vehicle_returned(datetime.now())
        _finish_soc_probe("SoC already valid at reconnect")
        return
    _soc_probe_started_at = datetime.now()
    _soc_probe_start_soc = raw_soc
    _soc_probe_max_raw = _soc_probe_start_soc
    _soc_probe_current = float(config.WALLBOX_MAX_CHARGE_CURRENT)
    _set_override(
        ExecState.SOC_PROBE,
        "checking battery level after reconnect",
        source="system",
        # The normal completion ends the probe much sooner; the long expiry is
        # only a safety net while the reported SoC is still invalid.
        expires_at=_soc_probe_started_at
        + timedelta(seconds=SOC_PROBE_INVALID_TIMEOUT_SECONDS),
    )
    info(
        f"CONTROL SOC PROBE: charging at {_soc_probe_amps():.0f} A to read "
        f"the battery level (previous {_soc_probe_start_soc}%)"
    )
    # Start the charge now rather than waiting for the next 20 s tick.
    _apply_override(active_override)


def _finish_soc_probe(reason: str) -> None:
    global _soc_probe_started_at, _soc_probe_start_soc, _soc_probe_current
    global _soc_probe_max_raw

    _clear_override(reason)
    _soc_probe_started_at = None
    _soc_probe_start_soc = None
    _soc_probe_current = None
    _soc_probe_max_raw = None
    _ensure_tariff_active()
    _set_exec_state(ExecState.SMART)
    _apply_exec_state(ExecState.SMART)
    # Do not leave the Wallbox at the probe's full current while the tariff
    # computes its replacement plan.  Stop first, then apply the decision once
    # the DP lookup/solve returns.
    try:
        evseController.setControlState(ControlState.DORMANT)
    except Exception as exc:
        warning(f"CONTROL: could not stop the SoC probe charge: {exc}")
    try:
        _apply_smart_tariff_control()
    except Exception as exc:
        warning(
            "CONTROL: could not apply tariff control after the SoC probe: "
            f"{exc}; stopping charge for safety"
        )
        try:
            evseController.setControlState(ControlState.DORMANT)
        except Exception:
            pass


def _check_evse_transition() -> None:
    """Fast watch for unplug/reconnect while the 20 s control tick waits.

    A short unplug can fall entirely between two control ticks.  The Wallbox
    state updates about once a second, so the transition is handled here and
    the 20 s loop only deals with tariff control and timed overrides.
    """
    global _last_evse_state, _awaiting_reconnect, _last_valid_vehicle_soc
    global _unplug_settle_until
    global _reconnect_candidate_since
    global _soc_probe_max_raw
    global _soc_probe_started_at
    global _startup_soc_check_pending

    try:
        state = evseController.getEvseState()
    except Exception as exc:
        debug(f"Could not read EVSE state for transition check: {exc}")
        return

    disconnected = state in DISCONNECTED_STATES
    previous = _last_evse_state
    if ocpp_masks_disconnect(
        disconnected=disconnected,
        ocpp_active=(
            _ocpp_mode_active() or _ocpp_transition_blanking()
        ),
    ):
        # The Wallbox reports DISCONNECTED/raw 0 while it applies an OCPP
        # on/off change and while OCPP owns the charger in FREERUN.  Keep the
        # last trusted state so a phantom reading cannot record a departure
        # or arm a reconnect probe; a genuine unplug is still recorded once
        # OCPP releases the charger.
        _reconnect_candidate_since = None
        if previous is not None and previous not in DISCONNECTED_STATES:
            debug(
                "CONTROL: ignoring phantom disconnected reading "
                f"{getattr(state, 'name', state)} during OCPP control"
            )
        return
    _last_evse_state = state

    now = datetime.now()
    if disconnected:
        _reconnect_candidate_since = None
    elif (
        _reconnect_candidate_since is None
        and previous in DISCONNECTED_STATES
    ):
        # A flaky state register can alternate between connected and
        # disconnected every few polls.  Start a stability timer instead of
        # treating the first connected read as a real reconnect.
        _reconnect_candidate_since = now

    was_disconnected = previous in DISCONNECTED_STATES
    if previous is not None and not was_disconnected and not disconnected:
        current_soc = _reported_soc()
        if current_soc is not None:
            _last_valid_vehicle_soc = current_soc
    if previous is not None and not was_disconnected and disconnected:
        _record_vehicle_disconnect()

    # A reconnect outside the normal SMART/probe path still needs its event
    # closed, otherwise the backtest cannot apply the measured SoC change.
    if _pending_vehicle_reconnect is not None and not disconnected:
        try:
            started = datetime.fromisoformat(
                str(_pending_vehicle_reconnect.get("ts"))
            )
            elapsed = (datetime.now() - started).total_seconds()
        except (TypeError, ValueError):
            elapsed = SOC_PROBE_TIMEOUT_SECONDS
        if elapsed >= SOC_PROBE_TIMEOUT_SECONDS:
            _finalize_vehicle_reconnect(_reported_soc(), "timeout")

    # Only trust a reconnect once the car has stayed connected for the
    # stability window.  This is what stops a flapping state register from
    # starting a SoC probe every few seconds.
    if (
        _reconnect_candidate_since is not None
        and not disconnected
        and reconnect_confirmed(_reconnect_candidate_since, now)
    ):
        _reconnect_candidate_since = None
        _start_vehicle_reconnect()
        # Anchor the observer to the measured return SoC even when OCPP owns
        # the actuator.  Waiting for the SMART probe here left the DP planning
        # from the pre-trip estimate for the whole OCPP session.
        _note_vehicle_returned(datetime.now())
        _awaiting_reconnect = True

    if (
        active_override is not None
        and active_override.mode == ExecState.PAUSE_UNTIL_DISCONNECT
    ):
        now = datetime.now()
        if unplug_settle_active(_unplug_settle_until, now):
            # OCPP has just been switched off.  The Wallbox can briefly
            # report a stale or transitional state; do not treat it as a
            # cable event until it has had time to settle.
            return
        if _unplug_settle_until is not None:
            info(
                "CONTROL UNPLUG: OCPP settle finished; checking the cable"
            )
            _unplug_settle_until = None
        if disconnected:
            info("Vehicle disconnected; resuming smart tariff control")
            _clear_override("vehicle disconnected")
            _ensure_tariff_active()
            _set_exec_state(ExecState.SMART)
            _apply_exec_state(ExecState.SMART)
            _awaiting_reconnect = True
        elif state != previous:
            debug(
                "Remove plug: still waiting for disconnect; Wallbox reports "
                f"{state.name}"
            )
        return

    if (
        active_override is not None
        and active_override.mode == ExecState.SOC_PROBE
    ):
        if disconnected:
            # The car left again before the probe finished; wait for the next
            # reconnect rather than charging into nothing.
            _awaiting_reconnect = True
            _finish_soc_probe("vehicle disconnected during probe")
            return
        elapsed = 0.0
        if _soc_probe_started_at is not None:
            elapsed = (
                datetime.now() - _soc_probe_started_at
            ).total_seconds()
        current_soc = evseController.getRawBatteryChargeLevel()
        if invalid_soc_has_risen(_soc_probe_max_raw, current_soc):
            _soc_probe_max_raw = current_soc
            _soc_probe_started_at = datetime.now()
            if active_override is not None:
                active_override.expires_at = (
                    _soc_probe_started_at
                    + timedelta(
                        seconds=SOC_PROBE_INVALID_TIMEOUT_SECONDS
                    )
                )
            info(
                "CONTROL SOC PROBE: raw SoC rose to "
                f"{current_soc}% while below the valid floor; extending "
                "the probe"
            )
            elapsed = 0.0
        if soc_probe_should_finish(
            _soc_probe_start_soc,
            current_soc,
            elapsed,
            normal_timeout_seconds=SOC_PROBE_TIMEOUT_SECONDS,
            invalid_timeout_seconds=SOC_PROBE_INVALID_TIMEOUT_SECONDS,
        ):
            info(f"SoC probe complete (battery now {current_soc}%)")
            _awaiting_reconnect = False
            start_valid = (
                _soc_probe_start_soc is not None
                and _soc_probe_start_soc >= VALID_SOC_FLOOR_PERCENT
            )
            if start_valid:
                timed_out = elapsed >= SOC_PROBE_TIMEOUT_SECONDS
            else:
                timed_out = elapsed >= SOC_PROBE_INVALID_TIMEOUT_SECONDS
            _finalize_vehicle_reconnect(
                current_soc,
                "probe_timeout" if timed_out else "probe",
            )
            _note_vehicle_returned(datetime.now())
            _finish_soc_probe("SoC probe complete")
        return

    if _startup_soc_check_pending:
        if active_override is not None or disconnected:
            _startup_soc_check_pending = False
        elif state in (EvseState.UNKNOWN, EvseState.NO_COMMS):
            # Wait for the first meaningful poll before deciding.
            return
        elif execState == ExecState.SMART:
            _startup_soc_check_pending = False
            raw_soc = evseController.getRawBatteryChargeLevel()
            recent_soc = _recent_tariff_soc()
            if startup_soc_probe_needed(raw_soc, recent_soc):
                info(
                    "CONTROL SOC PROBE: starting after restart because the "
                    f"reported SoC is {raw_soc}%"
                )
                _begin_soc_probe()
                return
            if raw_soc is None or raw_soc < VALID_SOC_FLOOR_PERCENT:
                info(
                    "CONTROL STARTUP: using recent SoC estimate "
                    f"{recent_soc:.1f}% and skipping the max-charge probe"
                )
        else:
            _startup_soc_check_pending = False

    if active_override is not None or execState != ExecState.SMART:
        return

    if _awaiting_reconnect and not disconnected:
        _awaiting_reconnect = False
        _begin_soc_probe()
        return


_SESSION_CONTROL_MODES = {
    HOME_ONLY: ExecState.POWER_HOME,
    BIDIRECTIONAL: ExecState.BALANCE,
    SOLAR_ONLY: ExecState.SOLAR,
    PAUSE_SESSION: ExecState.PAUSE,
    OCPP_SESSION: ExecState.OCPP,
}


def _enter_ocpp_override(
    reason: str,
    *,
    source: str = "dashboard",
    expires_at: Optional[datetime] = None,
) -> bool:
    """Take the OCPP handoff and remember the override for the arbiter."""
    _set_override(
        ExecState.OCPP,
        reason,
        source=source,
        expires_at=expires_at,
    )
    evseController.setFreeRun()
    try:
        from evse_controller.drivers.evse.ocpp_manager import ocpp_manager

        ocpp_manager.set_state(True)
    except Exception as exc:
        error(f"Failed to send OCPP enable request: {exc}")
        _clear_override("OCPP enable failed")
        _set_exec_state(ExecState.SMART)
        _apply_exec_state(ExecState.SMART)
        return False
    return True


def _release_idle_ocpp(reason: str) -> None:
    """Release an idle-slot OCPP handoff and return control to smart."""
    if active_override is None or active_override.source != "idle_ocpp":
        return
    _clear_override(reason)
    _ensure_tariff_active()
    _set_exec_state(ExecState.SMART)
    try:
        ensure_ocpp_disabled()
    except Exception as exc:
        error(f"Failed to disable OCPP after idle handoff: {exc}")
    _apply_exec_state(ExecState.SMART)


def _session_ocpp_window(session) -> Optional[OcppSwitchWindow]:
    """Randomised switch window for an automatic OCPP session."""
    if (
        not config.OCPP_AUTO_RANDOMISE
        or not getattr(session, "auto", False)
        or session.kind != OCPP_SESSION
    ):
        return None
    window = _session_ocpp_windows.get(session.id)
    if (
        window is None
        or window.start != session.start
        or window.end != session.end
    ):
        window = switch_window(
            session.start, session.end, rng=_idle_ocpp_rng
        )
        _session_ocpp_windows[session.id] = window
    return window


def _dismiss_idle_ocpp() -> None:
    """Let a manual SMART command suppress the current idle run."""
    global _idle_ocpp_dismissed_key
    _idle_ocpp_dismissed_key = _idle_ocpp_key


def _check_idle_ocpp(now: Optional[datetime] = None) -> None:
    """Arm or release OCPP for the current planned-idle run."""
    global _idle_ocpp_window, _idle_ocpp_key, _idle_ocpp_retry_after
    global _idle_ocpp_dismissed_key, _idle_ocpp_waiting_plan

    now = now or datetime.now()
    tariff = tariffManager.get_tariff()
    window = tariff.idle_ocpp_window(now) if tariff is not None else None
    if window is None:
        plan_ready = getattr(tariff, "idle_ocpp_plan_ready", None)
        plan_pending = (
            active_override is not None
            and active_override.source == "idle_ocpp"
            and callable(plan_ready)
            and not plan_ready(now)
            and active_override.is_active(now)
        )
        if plan_pending:
            if not _idle_ocpp_waiting_plan:
                info(
                    "CONTROL Idle OCPP window pending: waiting for a usable "
                    "tariff plan after restart"
                )
                _idle_ocpp_waiting_plan = True
            return
        _idle_ocpp_waiting_plan = False
        _idle_ocpp_window = None
        _idle_ocpp_key = None
        _idle_ocpp_retry_after = None
        _release_idle_ocpp("idle slot window ended")
        return
    _idle_ocpp_waiting_plan = False
    if _idle_ocpp_retry_after is not None and now < _idle_ocpp_retry_after:
        return

    key = idle_run_key(window)
    previous_window = _idle_ocpp_window
    if key != _idle_ocpp_key:
        _idle_ocpp_key = key
        if _idle_ocpp_dismissed_key != key:
            _idle_ocpp_dismissed_key = None
        _idle_ocpp_window = switch_window(
            window[0], window[1], rng=_idle_ocpp_rng
        )
        # One line per run makes the randomised switch points visible in the
        # log, so a future report can tell whether the idle handoff was
        # involved in a control problem.
        debug(
            "CONTROL Idle OCPP window "
            f"{window[0]:%H:%M}-{window[1]:%H:%M}; switch in "
            f"{_idle_ocpp_window.switch_in:%H:%M:%S}, out "
            f"{_idle_ocpp_window.switch_out:%H:%M:%S}"
        )
    if _idle_ocpp_dismissed_key == key:
        if active_override is not None and active_override.source == "idle_ocpp":
            _release_idle_ocpp("idle OCPP dismissed")
        return

    if active_override is not None and active_override.source != "idle_ocpp":
        return
    if _idle_ocpp_window is None:
        return
    if active_override is not None:
        if active_override.source == "idle_ocpp":
            continued = (
                previous_window is not None
                and previous_window.continues_into(
                    _idle_ocpp_window, now
                )
            )
            if _idle_ocpp_window.active(now) or continued:
                # Keep the handoff through a slot-boundary rebuild of the
                # same idle run, and track the latest randomised switch-out.
                active_override.expires_at = (
                    _idle_ocpp_window.switch_out
                )
                return
        if not _idle_ocpp_window.active(now):
            _release_idle_ocpp("idle OCPP switch-out")
        return
    if session_store.control_session(now) is not None:
        return
    if _idle_ocpp_window.active(now):
        if _enter_ocpp_override(
            "idle slot OCPP handoff",
            source="idle_ocpp",
            expires_at=_idle_ocpp_window.switch_out,
        ):
            _idle_ocpp_retry_after = None
        else:
            _idle_ocpp_retry_after = now + timedelta(minutes=1)


def idle_ocpp_active() -> bool:
    """True while an idle-slot handoff currently owns OCPP."""
    return (
        active_override is not None
        and active_override.source == "idle_ocpp"
    )


def idle_ocpp_status(now: Optional[datetime] = None) -> dict:
    """Describe the current idle-OCPP intent for the dashboard.

    ``planned`` means a handoff is armed for the current run; ``active`` means
    OCPP already owns the Wallbox.  ``source`` says which plan produced the
    run (``dp`` or ``heuristic``), and ``settling_seconds`` is the remaining
    hold-off after a mode change.
    """
    now = now or datetime.now()
    tariff = tariffManager.get_tariff()
    enabled = bool(
        config.OCPP_IDLE_ENABLED
        and tariff is not None
        and getattr(tariff, "AUTO_OCPP_SUPPORTED", False)
    )
    source = "heuristic"
    settling = 0.0
    if tariff is not None:
        source = getattr(tariff, "idle_ocpp_source", lambda: "heuristic")()
        remaining = getattr(tariff, "idle_ocpp_settle_remaining", None)
        if callable(remaining):
            try:
                settling = float(remaining(now))
            except Exception:
                settling = 0.0

    window = _idle_ocpp_window
    dismissed = bool(
        window is not None
        and _idle_ocpp_key is not None
        and _idle_ocpp_dismissed_key == _idle_ocpp_key
    )
    active = idle_ocpp_active()
    planned = window is not None and not dismissed and not active
    return {
        "enabled": enabled,
        "source": source,
        "settling_seconds": round(settling),
        "planned": planned,
        "active": active,
        "dismissed": dismissed,
        "run_start": window.start.isoformat() if window else None,
        "run_end": window.end.isoformat() if window else None,
        "switch_in": window.switch_in.isoformat() if window else None,
        "switch_out": window.switch_out.isoformat() if window else None,
    }


def cancel_idle_ocpp() -> dict:
    """Cancel the current idle-OCPP switch, or leave OCPP early."""
    if _idle_ocpp_key is not None:
        _dismiss_idle_ocpp()
    if active_override is not None and active_override.source == "idle_ocpp":
        info("CONTROL: idle OCPP cancelled from the dashboard")
        _release_idle_ocpp("cancelled from dashboard")
    return idle_ocpp_status()


def _sync_session_override(now: datetime) -> None:
    """Arm or release a scheduled control session.

    A dashboard override outranks a session: the user's manual command lasts
    until they choose SMART or switch tariff.  A session-sourced override is
    refreshed in place and released when its window ends.
    """
    global _dismissed_session_id

    session = session_store.control_session(now)
    if session is not None:
        if _dismissed_session_id == session.id:
            return
        if active_override is not None and active_override.source not in (
            "session", "idle_ocpp"
        ):
            return

        desired = _SESSION_CONTROL_MODES.get(session.kind)
        if desired is None:
            return
        reason = f"session {session.id} {session.label}"
        window = _session_ocpp_window(session)
        expiry = window.switch_out if window is not None else session.end
        if window is not None and not window.active(now):
            if (
                active_override is not None
                and active_override.source == "session"
                and active_override.reason == reason
            ):
                info("CONTROL SESSION OCPP SWITCH-OUT, resuming smart control")
                _clear_override("session OCPP switch-out")
                _ensure_tariff_active()
                _set_exec_state(ExecState.SMART)
                ensure_ocpp_disabled()
                _apply_exec_state(ExecState.SMART)
            return
        if (
            active_override is not None
            and active_override.mode == desired
            and active_override.reason == reason
            and active_override.expires_at == expiry
        ):
            return

        if desired == ExecState.OCPP:
            if (
                active_override is not None
                and active_override.source == "idle_ocpp"
                and active_override.mode == ExecState.OCPP
            ):
                # Idle OCPP already owns the hardware.  Adopt the session
                # rather than switching OCPP off and on again.
                active_override.source = "session"
                active_override.reason = reason
                active_override.expires_at = expiry
                info("CONTROL Idle OCPP absorbed by scheduled session")
                return
            _enter_ocpp_override(
                reason, source="session", expires_at=expiry
            )
        else:
            if (
                active_override is not None
                and active_override.source == "idle_ocpp"
            ):
                ensure_ocpp_disabled()
            _set_override(
                desired,
                reason,
                source="session",
                expires_at=expiry,
            )
        return

    if _dismissed_session_id is not None:
        _dismissed_session_id = None
    _session_ocpp_windows.clear()

    if active_override is not None and active_override.source == "session":
        info("CONTROL SESSION ENDED, resuming smart tariff control")
        _clear_override("session ended")
        _ensure_tariff_active()
        _set_exec_state(ExecState.SMART)
        ensure_ocpp_disabled()
        _apply_exec_state(ExecState.SMART)


def _dismiss_active_session() -> None:
    """Let an explicit SMART command outrank a running control session."""
    global _dismissed_session_id

    session = session_store.control_session(datetime.now())
    _dismissed_session_id = session.id if session is not None else None


def _maybe_schedule_auto_ocpp(now: datetime) -> None:
    """Create the next automatic OCPP handoff when one is due."""
    if not config.OCPP_AUTO_ENABLED or not config.AUTO_OCPP_SUPPORTED:
        return

    try:
        table = config.build_price_table()
    except Exception as exc:
        warning(f"Automatic OCPP price table unavailable: {exc}")
        return

    tariff = tariffManager.get_tariff()

    def price_fn(when: datetime):
        slot = when.hour * 2 + (1 if when.minute >= 30 else 0)
        if tariff is not None:
            try:
                price = tariff.import_price_p(when.date(), slot)
                if price is not None:
                    return float(price)
            except Exception as exc:
                debug(f"Automatic OCPP tariff price failed: {exc}")
        return table.import_price_p(slot * 30)

    try:
        session = maybe_schedule_auto_ocpp(
            now,
            session_store,
            enabled=True,
            frequency_days=config.OCPP_AUTO_FREQUENCY_DAYS,
            duration_slots=config.OCPP_AUTO_DURATION_SLOTS,
            window_start=config.OCPP_AUTO_WINDOW_START,
            window_end=config.OCPP_AUTO_WINDOW_END,
            price_fn=price_fn,
        )
    except Exception as exc:
        warning(f"Automatic OCPP scheduling failed: {exc}")
        return

    if session is not None:
        info(
            "AUTO OCPP scheduled "
            f"{session.start:%Y-%m-%d %H:%M}–"
            f"{session.end:%Y-%m-%d %H:%M}"
        )


def _evse_is_charging() -> bool:
    """True when the Wallbox is actually delivering power to the vehicle.

    In OCPP mode the Wallbox is deliberately left in FREERUN, so
    ``evse_state`` is not necessarily ``CHARGING`` even while the car is
    taking power.  ``EvseAsyncState.is_charging`` resolves the real Modbus
    state first.
    """
    return EvseThreadInterface.get_instance().get_state().is_charging


def _flag_ocpp_slot_if_active(
    now: Optional[datetime] = None,
    *,
    ocpp_active: Optional[bool] = None,
) -> None:
    """Record an OCPP-charged slot for off-peak import pricing.

    Two conditions must hold: OCPP is on, and the Wallbox has been charging
    under that handoff for at least a minute in this slot.  A handoff on its
    own is not enough, because Octopus may enable OCPP without the vehicle
    taking any power.

    ``ocpp_active`` lets the caller supply the handoff state directly.  An
    OCPP override or an ``ocpp`` energy session is authoritative even when
    the Wallbox API has not confirmed the manager's state yet; relying only on
    ``ocpp_manager.get_state()`` missed those slots.
    """
    now = now or datetime.now()
    try:
        if ocpp_active is None:
            from evse_controller.drivers.evse.ocpp_manager import (
                ocpp_manager,
            )

            ocpp_active = ocpp_manager.get_state() is True
        if not ocpp_active:
            _ocpp_charge_tracker.reset()
            return
        if not should_flag_ocpp_slot(
            _ocpp_charge_tracker,
            now,
            ocpp_active=True,
            charging=_evse_is_charging(),
        ):
            return
        from evse_controller.daily_report import daily_log

        daily_log.flag(now, "ocpp")
    except Exception as exc:
        debug(f"Could not flag OCPP slot: {exc}")


def _observe_tariff(dayMinute: int) -> None:
    """Let the configured tariff keep recording while an override drives.

    An observer failure must never disturb the actuator override.  The SoC
    probe is different: its completion runs in this same control loop's
    one-second watcher, so a long DP observer pass would hold the probe at
    full current.  Defer the observer until the probe has finished.
    """
    if (
        active_override is not None
        and active_override.mode == ExecState.SOC_PROBE
    ):
        debug(
            "CONTROL: deferring tariff observer while SoC probe is active"
        )
        return
    try:
        tariffManager.observe(dayMinute)
    except Exception as exc:
        warning(f"Tariff observer failed: {exc}")


def _apply_smart_tariff_control(day_minute: Optional[int] = None) -> None:
    """Ask the tariff for its current decision and apply it immediately.

    This is the normal SMART branch of the control loop, extracted so a probe
    can hand back control on the next one-second watcher tick instead of
    leaving the Wallbox at full current until the next 20-second tick.
    """
    if day_minute is None:
        now = time.localtime()
        day_minute = now.tm_hour * 60 + now.tm_min

    # While a reconnect is waiting for its SoC, the controller owns the
    # acquisition.  Do not let the tariff's unknown-SoC fallback start a
    # 3 A charge that is about to be replaced by the probe/tariff decision.
    if _reconnect_soc_pending():
        raw_soc = evseController.getRawBatteryChargeLevel()
        if raw_soc is None or raw_soc < VALID_SOC_FLOOR_PERCENT:
            debug(
                "CONTROL: reconnect pending with no valid SoC yet; "
                "holding off tariff control"
            )
            evseController.setControlState(ControlState.DORMANT)
            return

    evse = EvseThreadInterface.get_instance()
    state = evse.get_state()
    control_state, min_current, max_current, log_message = (
        tariffManager.get_control_state(day_minute)
    )
    debug(log_message)
    evseController.setControlState(control_state)
    tariff = tariffManager.get_tariff()
    if tariff is not None:
        tariff.set_home_demand_levels(
            evseController, state, day_minute
        )
    if min_current is not None and max_current is not None:
        if control_state == ControlState.CHARGE:
            evseController.setChargeCurrentRange(min_current, max_current)
        elif control_state == ControlState.DISCHARGE:
            evseController.setDischargeCurrentRange(
                min_current, max_current
            )
    # The tariff may enable OCPP itself for a supplier handoff.
    _flag_ocpp_slot_if_active()


def _apply_override(override: ControlOverride) -> None:
    """Apply the temporary owner's mode to the Wallbox."""
    mode = override.mode
    if mode in (ExecState.PAUSE, ExecState.PAUSE_UNTIL_DISCONNECT):
        info(f"CONTROL {mode.name} (override)")
        evseController.setControlState(ControlState.DORMANT)
    elif mode == ExecState.CHARGE:
        info("CONTROL CHARGE (override)")
        evseController.setControlState(ControlState.CHARGE)
        evseController.setChargeCurrentRange(
            config.WALLBOX_MAX_CHARGE_CURRENT,
            config.WALLBOX_MAX_CHARGE_CURRENT,
        )
    elif mode == ExecState.DISCHARGE:
        info("CONTROL DISCHARGE (override)")
        evseController.setControlState(ControlState.DISCHARGE)
        evseController.setDischargeCurrentRange(
            config.WALLBOX_MAX_DISCHARGE_CURRENT,
            config.WALLBOX_MAX_DISCHARGE_CURRENT,
        )
    elif mode == ExecState.FIXED:
        current = (
            override.fixed_current
            if override.fixed_current is not None
            else _fixed_current_amps
        )
        info(f"CONTROL FIXED {current} A (override)")
        if current is None:
            evseController.setControlState(ControlState.DORMANT)
        elif current > 0:
            evseController.setControlState(ControlState.CHARGE)
            evseController.setChargeCurrentRange(current, current)
        elif current < 0:
            evseController.setControlState(ControlState.DISCHARGE)
            evseController.setDischargeCurrentRange(-current, -current)
        else:
            evseController.setControlState(ControlState.DORMANT)
    elif mode == ExecState.SOLAR:
        info("CONTROL SOLAR (override)")
        evseController.setControlState(ControlState.LOAD_FOLLOW_CHARGE)
        evseController.setChargeCurrentRange(3, config.WALLBOX_MAX_CHARGE_CURRENT)
    elif mode == ExecState.POWER_HOME:
        info("CONTROL POWER_HOME (override)")
        evseController.setControlState(ControlState.LOAD_FOLLOW_DISCHARGE)
        evseController.setDischargeCurrentRange(
            3, config.WALLBOX_MAX_DISCHARGE_CURRENT
        )
    elif mode == ExecState.BALANCE:
        info("CONTROL BALANCE (override)")
        evseController.setControlState(ControlState.LOAD_FOLLOW_BIDIRECTIONAL)
        evseController.setChargeCurrentRange(3, config.WALLBOX_MAX_CHARGE_CURRENT)
        evseController.setDischargeCurrentRange(
            3, config.WALLBOX_MAX_DISCHARGE_CURRENT
        )
    elif mode == ExecState.SOC_PROBE:
        amps = _soc_probe_amps()
        info(f"CONTROL SOC_PROBE (override, {amps:.0f} A)")
        evseController.setControlState(ControlState.CHARGE)
        evseController.setChargeCurrentRange(amps, amps)
    elif mode in (ExecState.FREERUN, ExecState.OCPP):
        # The EVSE owns the actuator in these modes; sending commands would
        # fight the OCPP/free-running handoff.
        info(f"CONTROL {mode.name} (override) - EVSE operates independently")
        if mode == ExecState.OCPP:
            # The report prices OCPP-driven import at the tariff's off-peak
            # rate, so record which slots were handed to the supplier.  The
            # override is authoritative even if the Wallbox API has not yet
            # confirmed the manager's state.
            _flag_ocpp_slot_if_active(ocpp_active=True)
    elif mode == ExecState.SMART:
        # SMART is not a hardware override; fail safe if it is ever stored.
        warning("SMART cannot be an actuator override; leaving EVSE untouched")

def _apply_exec_state(state, fixed_current=None):
    """Apply hardware/settings for a given execution state."""
    global _fixed_current_amps
    if state == ExecState.FREERUN:
        evseController.setFreeRun()
    elif state == ExecState.OCPP:
        # Ensure OCPP is enabled
        try:
            ocpp_manager.set_state(True)
            info("OCPP enabled during state restoration")
        except Exception as e:
            error(f"Failed to restore OCPP state: {e}")
    elif state == ExecState.FIXED:
        # Restore fixed current setting
        if fixed_current is not None:
            _fixed_current_amps = fixed_current
            if fixed_current > 0:
                evseController.setControlState(ControlState.CHARGE)
                evseController.setChargeCurrentRange(fixed_current, fixed_current)
            elif fixed_current < 0:
                evseController.setControlState(ControlState.DISCHARGE)
                evseController.setDischargeCurrentRange(-fixed_current, -fixed_current)
            else:
                evseController.setControlState(ControlState.DORMANT)
            info(f"Restored FIXED state with current: {fixed_current}A")
    elif state == ExecState.SOC_PROBE:
        try:
            ocpp_manager.set_state(False)
        except Exception as e:
            error(f"Failed to disable OCPP for SoC probe: {e}")
        amps = _soc_probe_amps()
        evseController.setControlState(ControlState.CHARGE)
        evseController.setChargeCurrentRange(amps, amps)
    elif state in [ExecState.CHARGE, ExecState.DISCHARGE, ExecState.PAUSE, ExecState.PAUSE_UNTIL_DISCONNECT, ExecState.SMART, ExecState.SOLAR, ExecState.POWER_HOME, ExecState.BALANCE]:
        # Ensure OCPP is disabled for non-OCPP states
        try:
            ocpp_manager.set_state(False)
        except Exception as e:
            error(f"Failed to disable OCPP for non-OCPP state: {e}")

# Set initial state based on startup configuration or persisted state
from evse_controller.utils.config import config

# Try to load persisted state first
loaded_exec_state, loaded_previous_state, loaded_fixed_current, loaded_override = _load_exec_state()

if loaded_override is not None:
    info(f"Resuming override: {loaded_override.mode.name}")
    active_override = loaded_override
    execState = loaded_override.mode
    previous_state = loaded_previous_state
    _fixed_current_amps = loaded_fixed_current
    _ensure_tariff_active()
    _apply_exec_state(execState, loaded_fixed_current)
elif loaded_exec_state is not None:
    # Use persisted state
    info(f"Resuming from persisted state: {loaded_exec_state.name}")
    execState = loaded_exec_state
    previous_state = loaded_previous_state
    _fixed_current_amps = loaded_fixed_current
    _apply_exec_state(execState, loaded_fixed_current)
elif config.STARTUP_MODE == "FREERUN":
    execState = ExecState.FREERUN
    previous_state = None
    _apply_exec_state(execState)
else:
    # No persisted state and not configured for FREERUN - start in FREERUN for safety
    # FREERUN doesn't interfere with anything and is OCPP-independent
    info("No persisted state found, starting in FREERUN state for safety")
    execState = ExecState.FREERUN
    previous_state = None
    _apply_exec_state(execState)

scheduler = Scheduler()


def handle_pause_until_disconnect(previous_state: Optional[ExecState], 
                                   evse_state: EvseState) -> tuple[ExecState, Optional[ExecState]]:
    """
    Handle PAUSE_UNTIL_DISCONNECT state logic.
    
    This function determines the appropriate state transition when in PAUSE_UNTIL_DISCONNECT mode.
    When the vehicle disconnects, it returns to the previous state (or PAUSE if no previous state).
    
    Args:
        previous_state: The state to return to after disconnection (e.g., SMART, CHARGE, etc.)
        evse_state: Current EVSE state (connected/disconnected/etc.)
    
    Returns:
        Tuple of (new_exec_state, new_previous_state):
        - If disconnected: Returns (previous_state, None) or (PAUSE, None) if no previous state
        - If still connected: Returns (PAUSE_UNTIL_DISCONNECT, previous_state) to maintain current state
    """
    if evse_state in DISCONNECTED_STATES:
        if previous_state is not None:
            return previous_state, None
        else:
            return ExecState.PAUSE, None
    # Still connected, stay in PAUSE_UNTIL_DISCONNECT
    return ExecState.PAUSE_UNTIL_DISCONNECT, previous_state


def get_system_state():
    """
    Returns the current system state information including active mode and tariff if applicable.
    """
    tariff_name = _tariff_display_name()

    if active_override is not None:
        return describe_override(active_override, tariff_name)

    if execState == ExecState.SMART:
        current_state = f"SMART ({tariff_name})"
        try:
            if evseController.getEvseState() in DISCONNECTED_STATES:
                current_state += " — car disconnected"
                if _awaiting_reconnect:
                    current_state += "; will check battery on reconnect"
        except Exception as exc:
            debug(f"Could not describe EVSE connection state: {exc}")
        return current_state

    if execState == ExecState.PAUSE_UNTIL_DISCONNECT:
        return "Remove plug — waiting for car to disconnect"
    if execState == ExecState.SOC_PROBE:
        return "Checking battery level — max charge probe"

    return execState.name

class InputParser(threading.Thread):
    def __init__(self):
        threading.Thread.__init__(self)

    def run(self):
        global execQueue
        while True:
            try:
                execQueue.put(input())
            except EOFError:
                info("Standard input closed, exiting monitoring thread")
                break
            except Exception as e:
                error(f"Exception raised: {e}")


def handle_schedule_command(command_parts):
    """Handle schedule command: schedule 2025-03-01T17:30:00 discharge"""
    if len(command_parts) != 3:
        print("Usage: schedule YYYY-MM-DDTHH:MM:SS state")
        return

    try:
        timestamp = datetime.fromisoformat(command_parts[1])
        state = command_parts[2]
        event = ScheduledEvent(timestamp, state)
        scheduler.add_event(event)
        print(f"Scheduled state change to {state} at {timestamp}")
    except ValueError:
        print("Invalid datetime format. Use YYYY-MM-DDTHH:MM:SS")

def handle_list_schedule_command():
    """Handle list-schedule command"""
    events = scheduler.get_future_events()
    if not events:
        print("No scheduled events")
        return

    print("Scheduled events:")
    for event in events:
        print(f"- {event.timestamp.isoformat()} -> {event.state}")


def print_usage_instructions():
    """Print usage instructions for the text-based interface."""
    print("\nAvailable commands:")
    print("p | pause: Enter pause state")
    print("c | charge: Enter full charge state")
    print("d | discharge: Enter full discharge state")
    print("s | smart: Enter the smart tariff controller state for whichever smart tariff is active")
    print("g | go | octgo: Switch to Octopus Go tariff")
    print("ioctgo: Switch to Intelligent Octopus Go tariff")
    print("f | flux: Switch to Octopus Flux tariff")
    print("cosy: Switch to Cosy Octopus tariff")
    print("u | unplug: Allow the vehicle to be unplugged")
    print("reset: Manually restart the Wallbox (asks for confirmation in the UI)")
    print("z | freerun | disable-ocpp: Turn off OCPP if it is on and enter free-running state")
    print("enable-ocpp: Turn on OCPP mode and monitor Wallbox state only")
    print("solar: Enter solar-only charging mode")
    print("power-home: Enter power home state")
    print("balance: Enter power balance state")
    print("[current]: Enter fixed current state (positive to charge, negative to discharge)")
    print("           (current is expressed in Amps)")
    print("schedule YYYY-MM-DDTHH:MM:SS state: Schedule a state change at a specific time")
    print("list-schedule: List all scheduled events")


_shutdown_event = threading.Event()


def signal_handler(signum, frame):
    """Handle shutdown signals gracefully"""
    global inputThread, memory_monitor, mqttManager

    if _shutdown_event.is_set():
        return  # Already shutting down

    _shutdown_event.set()
    info("Shutting down gracefully...")

    try:
        tariffManager.save_state()  # Persist the ledger and today's saving
        evseController.stop()  # Stop the controller first
        # Persist the partial daily report and the sparse house-load profile,
        # including the slot that is still open.
        from evse_controller.daily_report import daily_log

        daily_log.flush()
        mqttManager.shutdown() # Stop the MQTT manager

        # Give threads time to clean up
        if 'inputThread' in globals() and inputThread.is_alive():
            inputThread.join(timeout=1)

        # Stop and cleanup memory monitor
        if 'memory_monitor' in globals() and memory_monitor.is_alive():
            memory_monitor.stop()
            memory_monitor.join(timeout=1)

    except Exception as e:
        error(f"Error during shutdown: {e}")
    finally:
        info("Shutdown complete")
        os._exit(0)  # Force exit all threads

# Register handlers for both SIGINT (Ctrl+C) and SIGTERM
signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

def main():
    """Main loop for EVSE controller without web interface"""
    global execState, previous_state, _fixed_current_amps
    global _last_control_tick
    nextStateCheck = 0
    previous_state = None
    tariff = None

    # Start input thread for CLI
    inputThread = InputParser()
    inputThread.start()

    # Start memory monitoring
    memory_monitor = MemoryMonitor(interval=3600)  # Log every hour
    memory_monitor.start()

    # Watch the loop itself.  If a call blocks forever, this dumps every
    # thread's stack so the stall can be diagnosed instead of being lost on
    # the next restart.
    loop_watchdog = ControlLoopWatchdog(
        report=error, slow_report=warning
    )
    loop_watchdog.start()

    while not _shutdown_event.is_set():
        loop_watchdog.beat()
        loop_watchdog.set_phase("loop_start")
        _last_control_tick = time.monotonic()
        try:
            # Get current SoC for conditional event evaluation
            current_soc = None
            try:
                evse = EvseThreadInterface.get_instance()
                state = evse.get_state()
                if state and state.battery_level >= 0:
                    current_soc = state.battery_level
            except Exception as e:
                debug(f"Could not get SoC for scheduler: {e}")

            local_now = time.localtime()
            loop_watchdog.set_context(
                slot=(local_now.tm_hour * 60 + local_now.tm_min) // 30,
                soc=current_soc,
                exec_state=getattr(execState, "name", str(execState)),
                override=(
                    getattr(active_override.mode, "name", None)
                    if active_override is not None
                    else None
                ),
            )

            # Check for scheduled events
            loop_watchdog.set_phase("scheduler")
            try:
                due_events = scheduler.get_due_events(current_soc=current_soc)
            except Exception as exc:
                error(f"CONTROL: scheduled-event check failed: {exc}")
                due_events = []
            for event in due_events:
                info(f"Executing scheduled event: changing to {event.state}")
                execQueue.put(event.state)

            # Command handling
            loop_watchdog.set_phase("command_wait")
            command = execQueue.get(True, 1)
            loop_watchdog.set_phase("command")
            info(f"Executing command {command} from queue")
            match command.lower():
                case "p" | "pause":
                    ensure_ocpp_disabled()
                    info("Entering pause override")
                    _set_override(ExecState.PAUSE, "dashboard pause")
                    nextStateCheck = time.time()
                case "c" | "charge":
                    ensure_ocpp_disabled()
                    info("Entering charge override")
                    _set_override(ExecState.CHARGE, "dashboard max charge")
                    nextStateCheck = time.time()
                case "d" | "discharge":
                    ensure_ocpp_disabled()
                    info("Entering discharge override")
                    _set_override(
                        ExecState.DISCHARGE, "dashboard max discharge"
                    )
                    nextStateCheck = time.time()
                case "s" | "smart":
                    ensure_ocpp_disabled()
                    _dismiss_active_session()
                    _dismiss_idle_ocpp()
                    _clear_override("smart mode")
                    info("Entering smart tariff controller state")
                    tariffManager.start_tariff()
                    _set_exec_state(ExecState.SMART)
                    nextStateCheck = time.time()
                case "g" | "go" | "octgo":
                    ensure_ocpp_disabled()
                    _clear_override("tariff switch")
                    info("Switching to Octopus Go tariff")
                    tariffManager.set_tariff("OCTGO")
                    _set_exec_state(ExecState.SMART)
                    nextStateCheck = time.time()
                case "ioctgo":
                    _clear_override("tariff switch")
                    info("Switching to Intelligent Octopus Go tariff")
                    tariffManager.set_tariff("IOCTGO")
                    _set_exec_state(ExecState.SMART)
                    nextStateCheck = time.time()
                case "ioctgo_agileout":
                    ensure_ocpp_disabled()
                    _clear_override("tariff switch")
                    info("Switching to Intelligent Octopus Go with Agile Outgoing")
                    tariffManager.set_tariff("IOCTGO_AGILEOUT")
                    _set_exec_state(ExecState.SMART)
                    nextStateCheck = time.time()
                case "f" | "flux":
                    ensure_ocpp_disabled()
                    _clear_override("tariff switch")
                    info("Switching to Octopus Flux tariff")
                    tariffManager.set_tariff("FLUX")
                    _set_exec_state(ExecState.SMART)
                    nextStateCheck = time.time()
                case "cosy":
                    ensure_ocpp_disabled()
                    _clear_override("tariff switch")
                    info("Switching to Cosy Octopus tariff")
                    tariffManager.set_tariff("COSY")
                    _set_exec_state(ExecState.SMART)
                    nextStateCheck = time.time()
                case "schedule":
                    handle_schedule_command(command.split())
                case "list-schedule":
                    handle_list_schedule_command()
                case "u" | "unplug":
                    was_ocpp = _ocpp_mode_active()
                    ensure_ocpp_disabled()
                    if execState != ExecState.PAUSE_UNTIL_DISCONNECT:
                        info("Entering pause-until-disconnect override")
                        _set_override(
                            ExecState.PAUSE_UNTIL_DISCONNECT,
                            "unplug safety hold",
                        )
                        _arm_unplug_settle(was_ocpp)
                        nextStateCheck = time.time()
                    else:
                        debug("Already in pause-until-disconnect state, ignoring command")
                case "reset":
                    reset = getattr(
                        evseController.evse, "request_reset", None
                    )
                    if callable(reset):
                        if reset():
                            print("Manual Wallbox reset requested")
                        else:
                            print(
                                "Wallbox reset not started; it is already "
                                "restarting or credentials are missing"
                            )
                    else:
                        print(
                            "Manual Wallbox reset is not available for this "
                            "EVSE"
                        )
                    nextStateCheck = time.time()
                case "z" | "freerun" | "disable-ocpp":
                    success = enter_freerun_mode()
                    _set_override(
                        ExecState.FREERUN,
                        "freerun handoff",
                    )
                    nextStateCheck = time.time()
                case "enable-ocpp" | "ocpp":
                    info("Enabling OCPP override; tariff remains observing")
                    if _enter_ocpp_override("OCPP supplier handoff"):
                        print("OCPP enable request sent successfully and OCPP state entered")
                    else:
                        print("Failed to send OCPP enable request")
                case "solar":
                    ensure_ocpp_disabled()
                    info("Entering solar-only override")
                    _set_override(ExecState.SOLAR, "solar-only override")
                    nextStateCheck = time.time()
                case "power-home" | "ph":
                    ensure_ocpp_disabled()
                    info("Entering power-home override")
                    _set_override(
                        ExecState.POWER_HOME, "power-home override"
                    )
                    nextStateCheck = time.time()
                case "balance" | "b":
                    ensure_ocpp_disabled()
                    info("Entering power-balance override")
                    _set_override(
                        ExecState.BALANCE, "bidirectional override"
                    )
                    nextStateCheck = time.time()
                case "help" | "h" | "?":
                    print_usage_instructions()
                case _:
                    try:
                        currentAmps = int(command)
                        ensure_ocpp_disabled()
                        info(f"Setting fixed-current override to {currentAmps} A")
                        _fixed_current_amps = currentAmps
                        _set_override(
                            ExecState.FIXED,
                            f"fixed current {currentAmps} A",
                            fixed_current=currentAmps,
                        )
                    except ValueError:
                        print_usage_instructions()
        except queue.Empty:
            pass

        # Watch unplug/reconnect once a second.  A short unplug can fall
        # entirely between two 20-second control ticks.  Either watcher
        # failing must not stop the control loop.
        loop_watchdog.set_phase("evse_transition")
        try:
            _check_evse_transition()
        except Exception as exc:
            error(f"CONTROL: EVSE transition check failed: {exc}")
        loop_watchdog.set_phase("idle_ocpp")
        try:
            _check_idle_ocpp()
        except Exception as exc:
            error(f"CONTROL: idle OCPP check failed: {exc}")

        loop_watchdog.set_phase("timed_checks")
        now = time.localtime()
        nowInSeconds = time.time()
        if nowInSeconds >= nextStateCheck:
            loop_watchdog.set_phase("control_tick")
            nextStateCheck = math.ceil((nowInSeconds + 1) / 20) * 20
            dayMinute = now.tm_hour * 60 + now.tm_min

            # Scheduled control sessions arm their temporary override before
            # the release check, so an expiring session and a starting one
            # cannot both leave the Wallbox ownerless.
            now_for_sessions = datetime.now()
            try:
                ev_readiness_scheduler.tick(
                    now_for_sessions, current_soc=current_soc
                )
            except Exception as exc:
                warning(
                    f"EV READINESS: schedule check failed: {exc}"
                )
            _maybe_schedule_auto_ocpp(now_for_sessions)
            try:
                _sync_session_override(now_for_sessions)
            except Exception as exc:
                error(f"CONTROL: session override sync failed: {exc}")
            try:
                weather_refresher.maybe_fetch()
            except Exception as exc:
                # Weather is optional and must never disturb control.
                warning(f"WEATHER: Refresh check failed: {exc}")
            try:
                live_model_fit.maybe_start(now_for_sessions)
            except Exception as exc:
                # A failed fit is retried on the next day.
                warning(f"LIVE MODEL: Automatic fit check failed: {exc}")
            try:
                planner_history_archiver.maybe_start(now_for_sessions)
            except Exception as exc:
                warning(
                    f"PLANNER HISTORY: Archive check failed: {exc}"
                )
            try:
                power_log_archiver.maybe_start(now_for_sessions)
            except Exception as exc:
                warning(f"POWER LOG: Archive check failed: {exc}")

            # Timed overrides expire here.  Unplug and SoC-probe transitions
            # are handled by the 1 s watcher above.
            release_reason = override_release_reason(active_override)
            if release_reason is not None:
                info(f"CONTROL OVERRIDE RELEASED: {release_reason}")
                released_mode = active_override.mode
                _clear_override(release_reason)
                _ensure_tariff_active()
                _set_exec_state(ExecState.SMART)
                if released_mode == ExecState.OCPP:
                    # Never leave OCPP driving while the tariff believes it
                    # owns the Wallbox again.
                    ensure_ocpp_disabled()
                _apply_exec_state(ExecState.SMART)

            if active_override is not None:
                # The override owns the Wallbox; the configured tariff keeps
                # running as an observer so history and forecasts stay warm.
                _apply_override(active_override)
                _observe_tariff(dayMinute)
            elif execState == ExecState.SMART:
                _apply_smart_tariff_control(dayMinute)
            elif execState == ExecState.FREERUN:
                # In FREERUN state, we don't send any control commands to the EVSE
                # The EVSE operates independently via the setFreeRun() method
                info("CONTROL FREERUN - EVSE operating independently")
                # No action needed - the EVSE is already in freerun mode
                # OCPP state tracking is handled in command parsing to prevent exiting 
                # FREERUN when OCPP is enabled
                _observe_tariff(dayMinute)
            elif execState == ExecState.OCPP:
                # In OCPP state, we don't send any control commands to the EVSE
                # The EVSE operates via OCPP protocol, which is handled by the Wallbox API
                info("CONTROL OCPP - EVSE operating via OCPP protocol")
                _flag_ocpp_slot_if_active(
                    now_for_sessions, ocpp_active=True
                )
                # No action needed - the EVSE is operating via OCPP
                _observe_tariff(dayMinute)
            elif execState in [ExecState.PAUSE, ExecState.CHARGE, ExecState.DISCHARGE]:
                # Legacy persisted states without an override record.
                info(f"CONTROL {execState}")
                if execState == ExecState.PAUSE:
                    evseController.setControlState(ControlState.DORMANT)
                elif execState == ExecState.CHARGE:
                    evseController.setControlState(ControlState.CHARGE)
                    evseController.setChargeCurrentRange(config.WALLBOX_MAX_CHARGE_CURRENT, config.WALLBOX_MAX_CHARGE_CURRENT)
                elif execState == ExecState.DISCHARGE:
                    evseController.setControlState(ControlState.DISCHARGE)
                    evseController.setDischargeCurrentRange(config.WALLBOX_MAX_DISCHARGE_CURRENT, config.WALLBOX_MAX_DISCHARGE_CURRENT)
            elif execState == ExecState.SOLAR:
                info("CONTROL SOLAR")
                evseController.setControlState(ControlState.LOAD_FOLLOW_CHARGE)
                evseController.setChargeCurrentRange(3, config.WALLBOX_MAX_CHARGE_CURRENT)
            elif execState == ExecState.POWER_HOME:
                info("CONTROL POWER_HOME")
                evseController.setControlState(ControlState.LOAD_FOLLOW_DISCHARGE)
                evseController.setDischargeCurrentRange(3, config.WALLBOX_MAX_DISCHARGE_CURRENT)
            elif execState == ExecState.BALANCE:
                info("CONTROL BALANCE")
                evseController.setControlState(ControlState.LOAD_FOLLOW_BIDIRECTIONAL)
                evseController.setChargeCurrentRange(3, config.WALLBOX_MAX_CHARGE_CURRENT)
                evseController.setDischargeCurrentRange(3, config.WALLBOX_MAX_DISCHARGE_CURRENT)
            elif execState == ExecState.PAUSE_UNTIL_DISCONNECT:
                # Legacy persisted state without an override record: behave
                # like a pause and use the old disconnect transition.  The
                # post-OCPP settle lives with the override and is handled by
                # the one-second watcher.
                info("CONTROL PAUSE_UNTIL_DISCONNECT")
                evseController.setControlState(ControlState.DORMANT)
                evse_state = evseController.getEvseState()
                new_exec_state, new_previous_state = handle_pause_until_disconnect(
                    previous_state, evse_state
                )
                if new_exec_state != execState:
                    _set_exec_state(new_exec_state, new_previous_state)

        loop_watchdog.set_phase("idle")

if __name__ == '__main__':
    main()
