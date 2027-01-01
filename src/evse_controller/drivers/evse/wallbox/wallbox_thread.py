import json
import threading
import queue
import time
import traceback
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from pyModbusTCP.client import ModbusClient
from evse_controller.drivers.evse.async_interface import EvseThreadInterface, EvseAsyncState, EvseCommand, EvseCommandData
from evse_controller.utils.logging_config import debug, info, warning, error, critical
from evse_controller.utils.config import config
from .modbus_interface import ModbusClientInterface, ModbusClientWrapper
from evse_controller.drivers.evse.async_interface import (
    DISCONNECTED_STATES,
    EvseState,
)
from .wallbox_api_with_ocpp import WallboxAPIWithOCPP as Wallbox
from evse_controller.event_bus import EventBus, EventType
from evse_controller.drivers.evse.SimpleEvseModel import SimpleEvseModel
from evse_controller.drivers.Power import Power
from evse_controller.device_address import (
    DeviceAddress,
    FallbackThrottle,
    verify_identity,
)
from evse_controller.poll_health import PollHealth
from evse_controller.drivers.evse.hardware_limits import (
    HardwareLimits,
    WALLBOX_LIMITS,
    set_hardware_limits,
)

class WallboxThread(threading.Thread, EvseThreadInterface):
    _instance = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(cls, host: str = None, **kwargs) -> EvseThreadInterface:
        with cls._lock:
            if cls._instance is None:
                if host is None:
                    from evse_controller.utils.config import config
                    host = config.WALLBOX_URL
                    kwargs.setdefault('wallbox_username', config.WALLBOX_USERNAME)
                    kwargs.setdefault('wallbox_password', config.WALLBOX_PASSWORD)
                    kwargs.setdefault('wallbox_serial', config.WALLBOX_SERIAL)
                cls._instance = cls(host=host, **kwargs)
                cls._instance.start()
            return cls._instance

    @staticmethod
    def convert_to_16_bit_twos_complement(value: int) -> int:
        """Convert a signed integer to its 16-bit two's complement representation.
        
        This conversion allows both positive and negative numbers to be stored in a 16-bit register:
        - Positive numbers (0 to 32767) remain unchanged
        - Negative numbers (-32768 to -1) are converted to their two's complement form
        
        Args:
            value: The signed integer to convert (-32768 to 32767)
            
        Returns:
            The 16-bit two's complement representation (0 to 65535)
        """
        return ((1 << 16) + value) & 0xFFFF

    def _convert_to_signed(self, value: int) -> int:
        """Convert a 16-bit unsigned integer to signed."""
        if value > 32767:  # If high bit is set
            return value - 65536
        return value

    def __init__(self, host: str, modbus_client=None, poll_interval: float = 1.0,
                 wallbox_username: str = None, wallbox_password: str = None, 
                 wallbox_serial: str = None, wallbox_api_client=None,
                 time_scale: float = 1.0,
                 standby_state_path: Optional[Path | str] = None):
        if WallboxThread._instance is not None:
            raise RuntimeError("WallboxThread is a singleton. Use get_instance() instead")
        threading.Thread.__init__(self)
        # Initialize our attributes
        self._host = host
        self._poll_interval = poll_interval
        self._running = threading.Event()
        self._state_lock = threading.Lock()
        self._command_queue = queue.Queue()
        self._state = EvseAsyncState()
        self.poll_health = PollHealth()
        self._client = modbus_client if modbus_client else ModbusClientWrapper(host=host)
        self._fallback_throttle = FallbackThrottle()
        self._address_lock = threading.Lock()
        self._hardware_limits: HardwareLimits = WALLBOX_LIMITS
        self._limits_loaded = False
        self._limits_attempts = 0
        
        # Initialize power model
        self._power_model = SimpleEvseModel()
        
        # Wallbox API credentials for reset functionality
        self._wallbox_username = wallbox_username
        self._wallbox_password = wallbox_password
        self._wallbox_serial = wallbox_serial
        self._wallbox_api_client = wallbox_api_client
        
        # Add tracking for reset attempts
        self._last_reset_attempt = 0
        self._reset_attempt_threshold = 10  # consecutive errors before attempting reset
        self._reset_cooldown_period = 420  # 7 minutes in seconds
        # A reboot normally takes about six minutes.  Keep a transient label
        # until Modbus reads succeed again, with a bounded timeout so a stuck
        # charger eventually shows its real error state.
        self.RESTART_TIMEOUT_SECONDS = 600.0
        # An early successful poll after the API call can happen before the
        # charger actually reboots.  Do not let that clear the label before
        # the reboot has had time to begin.
        self.RESTART_MIN_SECONDS = 90.0
        self.TRANSITION_RETENTION_SECONDS = 600.0
        self._restart_started_at: Optional[float] = None
        self._last_restart_started_at: Optional[float] = None
        self._last_restart_finished_at: Optional[float] = None
        # Diagnostics: keep the most recent Modbus failure so the reset log
        # can say why the charger is being rebooted, and remember an unknown
        # state code so it is logged once rather than every poll.
        self._last_modbus_error: Optional[str] = None
        self._modbus_error_expected_for_ocpp = False
        self._last_unknown_state_reg: Optional[int] = None
        # A single raw 0 while the car is connected is usually the charger
        # rebooting or a one-poll transition.  Require two consecutive reads
        # before publishing DISCONNECTED; a real unplug lasts longer than that.
        self._disconnected_streak = 0

        # Unexpected standby recovery.  Expected Wallbox boot transitions pass
        # through STANDBY (raw 7) for only a few seconds; a longer stay means
        # the charger has latched and needs a reboot.
        self.STANDBY_RECOVERY_DELAY_SECONDS = 15.0
        self.STANDBY_AUTO_RESET_COOLDOWN_SECONDS = 24 * 60 * 60.0
        self.STANDBY_EVENT_RETENTION_SECONDS = 48 * 60 * 60.0
        self._standby_state_path_override = (
            Path(standby_state_path) if standby_state_path else None
        )
        self._standby_lock = threading.Lock()
        self._standby_candidate_started_at: Optional[float] = None
        self._standby_events: list[dict] = []
        self._standby_last_auto_reset_at: Optional[float] = None
        self._load_standby_recovery_state()

        # A single lost Modbus transaction should not abort the whole poll.
        # pyModbusTCP closes the socket on a transport error and reopens it on
        # the next request, so retrying the same register is effectively a
        # reconnect.  Keep the retry budget small: the poll loop runs every
        # second, and a dead link should still reach the reset logic promptly.
        # The same budget applies to reads and writes.
        self.MODBUS_ATTEMPTS = 2
        self.MODBUS_RETRY_DELAY_SECONDS = 0.05
        
        # Add tracking for OCPP state change to implement 2-minute delay for resets
        self._last_ocpp_change_time = 0
        self._ocpp_delay_duration = 120  # 2 minutes in seconds
        
        # Subscribe to OCPP state change events
        EventBus().subscribe(EventType.OCPP_ENABLED, self._handle_ocpp_state_change)
        EventBus().subscribe(EventType.OCPP_DISABLED, self._handle_ocpp_state_change)

        # Internal Modbus register addresses and values
        self._CONTROL_LOCKOUT_REG = 0x51
        self._MODBUS_CONTROL = 1
        self._USER_CONTROL = 0
        self._CONTROL_CURRENT_REG = 0x102
        self._CONTROL_STATE_REG = 0x101
        self._START_CHARGING = 1
        self._STOP_CHARGING = 2
        self._READ_STATE_REG = 0x0219
        self._READ_BATTERY_REG = 0x021a
        # Hardware capability registers, set by an electrician's switch.
        # Read once at startup and cached; 0x200 is maximum available current
        # in amps and 0x202 is maximum available power in watts.
        self._READ_MAX_CURRENT_REG = 0x0200
        self._READ_MAX_POWER_REG = 0x0202
        # Efficiency monitoring registers
        self._READ_AC_POWER_REG = 0x020E
        self._READ_AC_VOLTAGE_REG = 0x020A
        self._READ_AC_CURRENT_REG = 0x0207
        self._READ_DC_VOLTAGE_REG = 0x0223
        self._READ_DC_CURRENT_REG = 0x0224

        # State change timing configuration
        self._time_scale = time_scale
        self._state_change_delays = {
            'start_charging': 21.9,  # Starting from zero
            'small_change': 5.9,     # Current change <= 1A
            'medium_change': 7.9,    # Current change <= 2A
            'large_change': 10.9     # Current change > 2A
        }
        self._next_state_change_allowed = 0

    def get_state(self) -> EvseAsyncState:
        with self._state_lock:
            return self._state

    def get_raw_battery_level(self) -> int:
        with self._state_lock:
            return self._state.raw_battery_level

    def send_command(self, command: EvseCommandData) -> bool:
        """Queue a command to be executed by the thread"""
        debug(f"WALLBOX Received command: {command}")
        if not self.is_running():
            return False
        self._command_queue.put(command)
        return True

    def start(self):
        """Start the wallbox monitoring thread"""
        self._running.set()  # Set the running flag
        super().start()  # Call the parent class's start method

    def stop(self):
        """Stop the wallbox monitoring thread"""
        self._running.clear()
        if self.is_alive():
            self.join()

    def is_running(self) -> bool:
        return self._running.is_set()

    def run(self):
        loop_start_time = time.time() - self._poll_interval
        last_heartbeat = time.time()
        while self._running.is_set():
            try:
                current_time = time.time()
                # Heartbeat every 30 seconds
                if current_time - last_heartbeat >= 30:
                    debug(f"Wallbox thread heartbeat - Thread state: {self.is_alive()}, "
                          f"Running flag: {self._running.is_set()}")
                    last_heartbeat = current_time

                # Calculate remaining time until next iteration should start
                elapsed = time.time() - loop_start_time
                sleep_time = self._poll_interval - elapsed
                
                if sleep_time < 0:
                    overrun = -sleep_time
                    expected_ocpp = self._ocpp_transition_expected()
                    suffix = (
                        " (expected during OCPP transition)"
                        if expected_ocpp
                        else ""
                    )
                    if overrun >= 1.0 and not expected_ocpp:
                        warning(
                            "Wallbox thread loop overrun by "
                            f"{overrun:.3f} seconds"
                        )
                    else:
                        debug(
                            "Wallbox thread loop overrun by "
                            f"{overrun:.3f} seconds{suffix}"
                            if overrun >= 1.0
                            else "Wallbox thread minor overrun by "
                            f"{overrun:.3f} seconds{suffix}"
                        )
                    loop_start_time = time.time()
                else:
                    # Guard against excessive sleep times
                    if sleep_time > self._poll_interval * 2:
                        debug(
                            "Wallbox thread sleep "
                            f"{sleep_time:.3f}s limited to "
                            f"{self._poll_interval}s"
                        )
                        sleep_time = self._poll_interval
                    time.sleep(sleep_time)
                    loop_start_time += self._poll_interval

                #debug("Starting Wallbox state update cycle")  # New log
                self._check_and_handle_comms_failures()
                try:
                    self._update_state()
                except Exception:
                    self.poll_health.record(False)
                    raise
                else:
                    self.poll_health.record(True)
                self._process_commands()
                #debug("Completed Wallbox state update cycle")  # New log

            except ConnectionError as e:
                # A read failure is usually a transport problem, not a bug.
                # Log it once and then keep the per-poll detail at DEBUG so
                # an intermittent link does not fill the log with stack
                # traces.  The underlying Modbus error code is included in
                # the message so timeouts can be told apart from exceptions.
                self._log_connection_error(e)
                self._handle_error()
            except Exception as e:
                error(f"Error in Wallbox thread: {e}")
                error(f"Stack trace: {traceback.format_exc()}")  # Add stack trace
                self._handle_error()

    def _check_and_handle_comms_failures(self):
        """Check if we need to handle communication failures and do so if appropriate"""
        current_time = time.time()
        with self._state_lock:
            consecutive_errors = self._state.consecutive_connection_errors
            current_state = self._state.evse_state
            
        # Don't attempt reset if we're in FREERUN state
        if current_state == EvseState.FREERUN:
            # In FREERUN state, we don't want to interfere with the Wallbox
            # so we don't attempt automatic resets
            return
            
        # Don't attempt reset if we're in OCPP delay period (2 minutes after OCPP state change)
        if self.is_in_ocpp_delay():
            time_remaining = self._ocpp_delay_duration - (current_time - self._last_ocpp_change_time)
            debug(f"In OCPP delay period. Waiting {time_remaining:.1f}s before allowing resets due to Wallbox Modbus not responding")
            return
            
        if consecutive_errors < self._reset_attempt_threshold:
            return
        scaled_cooldown = self._get_scaled_delay(self._reset_cooldown_period)
        time_since_last_reset = current_time - self._last_reset_attempt

        if time_since_last_reset < scaled_cooldown:
            debug(f"Too soon to attempt another reset. Waiting {scaled_cooldown - time_since_last_reset:.1f}s")
            return

        self._last_reset_attempt = current_time
        reset_successful = self._handle_comms_failure()        
        if reset_successful:
            info("Reset attempt successful - continuing to monitor")
        else:
            warning("Reset attempt failed - will retry after cooldown period")
            # Keep the consecutive errors count high so we'll try again after cooldown

    def _handle_ocpp_state_change(self, event_data) -> None:
        """Handle OCPP state change event from the event bus.
        
        This handler now only expects boolean values (True/False) indicating 
        whether OCPP is enabled or disabled, but for backward compatibility
        it accepts any data type and uses the current time for the delay mechanism.
        """
        with self._state_lock:
            # For delay mechanism purposes, we just need to record when the change occurred
            # We use current time regardless of what the event data contains
            self._last_ocpp_change_time = time.time()
    
    def set_last_ocpp_change_time(self, change_time: float) -> None:
        """Set the time of the last OCPP state change to implement delay mechanism.
        This method is maintained for backward compatibility but now stores the time directly."""
        with self._state_lock:
            self._last_ocpp_change_time = change_time
            
    def is_in_ocpp_delay(self):
        """Check if we're currently in the OCPP delay period after an OCPP state change."""
        with self._state_lock:
            current_time = time.time()
            time_since_ocpp_change = current_time - self._last_ocpp_change_time
            return time_since_ocpp_change < self._ocpp_delay_duration

    def _ocpp_transition_expected_locked(self) -> bool:
        """OCPP-handoff test; caller already holds ``_state_lock``."""
        return (
            self._state.evse_state == EvseState.FREERUN
            or time.time() - self._last_ocpp_change_time
            < self._ocpp_delay_duration
        )

    def _ocpp_transition_expected(self) -> bool:
        """Whether transient Modbus trouble is expected from an OCPP handoff."""
        try:
            with self._state_lock:
                return self._ocpp_transition_expected_locked()
        except Exception:
            return False

    def _start_restart(self) -> None:
        now = time.time()
        self._restart_started_at = now
        self._last_restart_started_at = now
        self._last_restart_finished_at = None

    def _finish_restart(self) -> None:
        if self._restart_started_at is None:
            return
        self._restart_started_at = None
        self._last_restart_finished_at = time.time()

    def restart_status(self, now=None):
        """Return ``("Restarting", elapsed_seconds)`` during a reboot."""
        started = self._restart_started_at
        if started is None:
            return None
        now = time.time() if now is None else float(now)
        elapsed = now - started
        if elapsed >= self.RESTART_TIMEOUT_SECONDS:
            self._finish_restart()
            return None
        return "Restarting", elapsed

    def last_transition_status(self, now=None):
        """The latest reboot and its age, including after it has settled."""
        started = self._last_restart_started_at
        if started is None:
            return None
        now = time.time() if now is None else float(now)
        active = self._restart_started_at is not None
        finished = self._last_restart_finished_at
        if (
            not active
            and finished is not None
            and now - finished > self.TRANSITION_RETENTION_SECONDS
        ):
            return None
        return {
            "label": "Restart",
            "started_at": started,
            "elapsed_seconds": max(0.0, now - started),
            "active": active,
            "source": "wallbox",
        }

    def request_reset(self) -> bool:
        """Request a manual Wallbox reboot.

        The API call runs off the control thread so a slow cloud request does
        not stall the main loop.  The restart label starts immediately and is
        cleared if the request fails.
        """
        return self._launch_wallbox_reset(purpose="manual")

    # -- Unexpected standby recovery ------------------------------------

    @property
    def _standby_state_path(self) -> Path:
        if self._standby_state_path_override is not None:
            return self._standby_state_path_override
        return Path(config.WALLBOX_STANDBY_RECOVERY_FILE)

    def _load_standby_recovery_state(self) -> None:
        path = self._standby_state_path
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            warning(f"WALLBOX ignoring invalid standby recovery state: {exc}")
            return
        if not isinstance(payload, dict):
            return
        last_auto = payload.get("last_auto_reset_at")
        try:
            self._standby_last_auto_reset_at = (
                None if last_auto is None else float(last_auto)
            )
        except (TypeError, ValueError):
            self._standby_last_auto_reset_at = None
        events = []
        now = time.time()
        for item in payload.get("events") or []:
            if not isinstance(item, dict):
                continue
            try:
                started_at = float(item["started_at"])
            except (KeyError, TypeError, ValueError):
                continue
            resolved_raw = item.get("resolved_at")
            try:
                resolved_at = (
                    None
                    if resolved_raw is None
                    else float(resolved_raw)
                )
            except (TypeError, ValueError):
                resolved_at = None
            if (
                resolved_at is not None
                and started_at
                < now - self.STANDBY_EVENT_RETENTION_SECONDS
            ):
                continue
            event = dict(item)
            event["started_at"] = started_at
            event["resolved_at"] = resolved_at
            for timestamp_key in (
                "detected_at",
                "reset_requested_at",
                "manual_required_at",
            ):
                raw = event.get(timestamp_key)
                if raw is None:
                    event[timestamp_key] = None
                    continue
                try:
                    event[timestamp_key] = float(raw)
                except (TypeError, ValueError):
                    event[timestamp_key] = None
            events.append(event)
        self._standby_events = events

    def _save_standby_recovery_state(self) -> None:
        path = self._standby_state_path
        with self._standby_lock:
            events = [dict(event) for event in self._standby_events]
            last_auto = self._standby_last_auto_reset_at
        payload = {
            "version": 1,
            "last_auto_reset_at": last_auto,
            "events": events,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            temporary.replace(path)
        except OSError as exc:
            warning(
                f"WALLBOX could not save standby recovery state: {exc}"
            )

    @staticmethod
    def _iso_timestamp(value: Optional[float]) -> Optional[str]:
        if value is None:
            return None
        try:
            return datetime.fromtimestamp(float(value)).astimezone().isoformat()
        except (OverflowError, OSError, TypeError, ValueError):
            return None

    def _resolve_standby_events(self, now: float) -> None:
        changed = False
        with self._standby_lock:
            for event in self._standby_events:
                if event.get("resolved_at") is None:
                    event["resolved_at"] = now
                    changed = True
        if changed:
            self._save_standby_recovery_state()

    def _mark_standby_manual_required(
        self,
        event: dict,
        now: float,
        reason: str,
    ) -> None:
        with self._standby_lock:
            if event.get("action") == "manual_required":
                return
            event["action"] = "manual_required"
            event["manual_required_at"] = now
            event["reset_error"] = reason
        self._save_standby_recovery_state()
        warning(
            "WALLBOX unexpected standby needs manual intervention: "
            f"{reason}"
        )

    def _launch_wallbox_reset(
        self,
        *,
        purpose: str,
        on_failure: Optional[Callable[[str], None]] = None,
    ) -> bool:
        now = time.time()
        with self._state_lock:
            started = self._restart_started_at
        if (
            started is not None
            and now - started < self.RESTART_TIMEOUT_SECONDS
        ):
            if purpose == "manual":
                warning("A Wallbox reset is already in progress")
            else:
                warning(
                    "WALLBOX automatic standby reset skipped: another "
                    "reset is already in progress"
                )
            return False
        if not all(
            [
                self._wallbox_username,
                self._wallbox_password,
                self._wallbox_serial,
            ]
        ):
            if purpose == "manual":
                error(
                    "Cannot reset via API - missing credentials or serial "
                    "number"
                )
            else:
                error(
                    "Cannot automatically reset unexpected standby - "
                    "missing Wallbox credentials or serial number"
                )
            return False

        self._start_restart()

        def _run_reset():
            try:
                if self._wallbox_api_client is None:
                    self._wallbox_api_client = Wallbox(
                        self._wallbox_username,
                        self._wallbox_password,
                    )
                self._wallbox_api_client.authenticate()
                self._wallbox_api_client.restartCharger(
                    self._wallbox_serial
                )
                if purpose == "manual":
                    info("Manual Wallbox reset command sent successfully")
                else:
                    info(
                        "Automatic Wallbox reset command sent successfully "
                        "after unexpected standby"
                    )
            except Exception as exc:
                self._finish_restart()
                if purpose == "manual":
                    error(f"Failed to reset charger via API: {exc}")
                else:
                    error(
                        "Automatic Wallbox reset after unexpected standby "
                        f"failed: {exc}"
                    )
                if on_failure is not None:
                    try:
                        on_failure(str(exc))
                    except Exception as callback_exc:
                        warning(
                            "WALLBOX standby reset failure callback "
                            f"failed: {callback_exc}"
                        )

        threading.Thread(
            target=_run_reset,
            name=(
                "ManualWallboxReset"
                if purpose == "manual"
                else "StandbyWallboxReset"
            ),
            daemon=True,
        ).start()
        return True

    def _handle_standby_recovery(self, now: Optional[float] = None) -> None:
        """Trigger at most one automatic reset per 24 hours on stuck STANDBY.

        Normal boot transitions through raw state 7 last 2-6 seconds in the
        site logs, so a standby lasting ``STANDBY_RECOVERY_DELAY_SECONDS`` is
        unexpected.  A second unexpected standby within 24 hours is recorded
        for manual intervention and is not auto-reset.
        """
        now = time.time() if now is None else float(now)
        with self._state_lock:
            state = self._state.evse_state
            restart_started = self._restart_started_at
        restart_active = (
            restart_started is not None
            and now - restart_started < self.RESTART_TIMEOUT_SECONDS
        )
        if restart_active:
            with self._state_lock:
                self._standby_candidate_started_at = None
            return
        if state != EvseState.STANDBY:
            with self._state_lock:
                self._standby_candidate_started_at = None
            self._resolve_standby_events(now)
            return

        with self._state_lock:
            if self._standby_candidate_started_at is None:
                self._standby_candidate_started_at = now
            started_at = self._standby_candidate_started_at
        if now - started_at < self.STANDBY_RECOVERY_DELAY_SECONDS:
            return

        event = None
        needs_save = False
        with self._standby_lock:
            unresolved = next(
                (
                    item
                    for item in self._standby_events
                    if item.get("resolved_at") is None
                ),
                None,
            )
            if unresolved is not None:
                if unresolved.get("action") == "auto_reset":
                    # A reboot was requested, but the charger is still in
                    # STANDBY after it finished.  Do not count this as a new
                    # instance; the automatic reset has already been spent.
                    unresolved["action"] = "manual_required"
                    unresolved["manual_required_at"] = now
                    unresolved["reset_error"] = (
                        "Wallbox remained in standby after automatic reset"
                    )
                    event = unresolved
                    needs_save = True
            else:
                cooldown = self.STANDBY_AUTO_RESET_COOLDOWN_SECONDS
                last_auto = self._standby_last_auto_reset_at
                auto_available = (
                    last_auto is None or now - last_auto >= cooldown
                )
                event = {
                    "started_at": started_at,
                    "detected_at": now,
                    "action": (
                        "auto_reset"
                        if auto_available
                        else "manual_required"
                    ),
                    "reset_requested_at": None,
                    "manual_required_at": (
                        None if auto_available else now
                    ),
                    "resolved_at": None,
                    "reset_error": None,
                }
                if auto_available:
                    self._standby_last_auto_reset_at = now
                self._standby_events.append(event)
                needs_save = True
        if not needs_save or event is None:
            return
        self._save_standby_recovery_state()

        if event["action"] == "auto_reset":
            warning(
                "WALLBOX unexpected STANDBY for "
                f"{max(0.0, now - started_at):.1f}s; requesting automatic "
                "reset (maximum once per 24 hours)"
            )
            requested = self._launch_wallbox_reset(
                purpose="standby",
                on_failure=lambda error: self._mark_standby_manual_required(
                    event, time.time(), f"automatic reset failed: {error}"
                ),
            )
            if requested:
                with self._standby_lock:
                    event["reset_requested_at"] = time.time()
                self._save_standby_recovery_state()
            else:
                self._mark_standby_manual_required(
                    event,
                    time.time(),
                    "automatic reset could not be started",
                )
            return
        warning(
            "WALLBOX unexpected STANDBY at "
            f"{self._iso_timestamp(started_at)}; automatic reset already "
            "used within the last 24 hours - manual intervention required"
        )

    def standby_recovery_status(
        self, now: Optional[float] = None
    ) -> dict:
        """Dashboard-safe status for unexpected standby recovery."""
        now = time.time() if now is None else float(now)
        with self._standby_lock:
            events = [dict(item) for item in self._standby_events]
            last_auto = self._standby_last_auto_reset_at
        local_today = datetime.fromtimestamp(now).astimezone().date()

        def local_day(value: float):
            return datetime.fromtimestamp(value).astimezone().date()

        display_events = [
            event
            for event in events
            if event.get("resolved_at") is None
            or local_day(event["started_at"]) == local_today
        ]
        display_events.sort(key=lambda item: item["started_at"])
        unresolved = [
            event
            for event in events
            if event.get("resolved_at") is None
        ]
        manual_required = any(
            event.get("action") == "manual_required"
            for event in unresolved
        )
        auto_available = (
            last_auto is None
            or now - last_auto >= self.STANDBY_AUTO_RESET_COOLDOWN_SECONDS
        )
        latest = display_events[-1] if display_events else None
        return {
            "occurred": bool(display_events),
            "occurred_today": any(
                local_day(event["started_at"]) == local_today
                for event in events
            ),
            "started_at": (
                self._iso_timestamp(latest["started_at"])
                if latest is not None
                else None
            ),
            "resolved_at": (
                self._iso_timestamp(latest.get("resolved_at"))
                if latest is not None
                else None
            ),
            "active": bool(unresolved),
            "manual_intervention_required": manual_required,
            "auto_reset_available": auto_available,
            "last_auto_reset_at": self._iso_timestamp(last_auto),
            "events": [
                {
                    "started_at": self._iso_timestamp(
                        event["started_at"]
                    ),
                    "detected_at": self._iso_timestamp(
                        event.get("detected_at")
                    ),
                    "resolved_at": self._iso_timestamp(
                        event.get("resolved_at")
                    ),
                    "action": event.get("action"),
                    "reset_requested_at": self._iso_timestamp(
                        event.get("reset_requested_at")
                    ),
                    "manual_required_at": self._iso_timestamp(
                        event.get("manual_required_at")
                    ),
                    "reset_error": event.get("reset_error"),
                }
                for event in display_events
            ],
        }

    def _handle_comms_failure(self):
        """Handle communication failure by attempting to reset via Wallbox API"""
        with self._state_lock:
            # Don't attempt reset if we're in FREERUN state
            if self._state.evse_state == EvseState.FREERUN:
                warning("Skipping comms failure handling in FREERUN state - not attempting API reset")
                return False
            if (
                self._restart_started_at is not None
                and time.time() - self._restart_started_at
                < self.RESTART_TIMEOUT_SECONDS
            ):
                debug(
                    "Wallbox reset already in progress; not resetting again"
                )
                return False
            
            consecutive_errors = self._state.consecutive_connection_errors
            self._state.evse_state = EvseState.COMMS_FAILURE

        if not all([self._wallbox_username, self._wallbox_password, self._wallbox_serial]):
            error("Cannot reset via API - missing credentials or serial number")
            return False

        warning(
            f"Resetting Wallbox after {consecutive_errors} consecutive "
            f"Modbus error(s); last error: "
            f"{self._last_modbus_error or 'not recorded'}"
        )

        try:
            info("Attempting to reset charger via Wallbox API")
            if self._wallbox_api_client is None:
                self._wallbox_api_client = Wallbox(self._wallbox_username, self._wallbox_password)
            
            self._wallbox_api_client.authenticate()
            self._wallbox_api_client.restartCharger(self._wallbox_serial)
            self._start_restart()
            
            info("Reset command sent successfully")
            return True
            
        except Exception as e:
            error(f"Failed to reset charger via API: {str(e)}")
            return False

    def _process_commands(self):
        # Process any pending commands
        try:
            while not self._command_queue.empty():
                cmd = self._command_queue.get_nowait()
                self._execute_command(cmd)
        except queue.Empty:
            pass

    def _modbus_error_code(self) -> Optional[int]:
        """Return pyModbusTCP's last error code, if the client exposes one."""
        wrapped = getattr(self._client, "_client", None)
        if wrapped is None:
            return None
        try:
            return int(getattr(wrapped, "last_error", 0) or 0)
        except (TypeError, ValueError):
            return None

    def _modbus_failure_detail(self) -> str:
        """Return the underlying Modbus error, if the client exposes one.

        ``read_holding_registers`` returns ``None`` for several different
        failures, so the bare register address cannot distinguish a timeout
        from a refused connection or a Modbus exception.  pyModbusTCP keeps
        the last error on the client; include it when available.  Test and
        third-party clients may not have these attributes, hence the
        defensive ``getattr`` calls.
        """
        wrapped = getattr(self._client, "_client", None)
        error_code = self._modbus_error_code()
        if wrapped is None or not error_code:
            return ""
        text = getattr(wrapped, "last_error_as_txt", "") or str(error_code)
        if error_code == 7:  # Modbus exception response
            except_text = getattr(wrapped, "last_except_as_full_txt", "")
            if except_text:
                return f"{text}: {except_text}"
        return text

    def _read_holding_registers(self, reg: int) -> Optional[list[int]]:
        """Read one register, retrying a transport failure once.

        The Kotlin proof of concept reconnects and retries the same register
        when the link is lost, but does not retry a Modbus exception (which
        will simply happen again).  ``pyModbusTCP`` returns ``None`` rather
        than raising, and its ``auto_open`` mode reconnects on the next
        request, so closing the socket and calling the same read is the
        equivalent here.  Limit this to one retry so a genuinely dead link
        still reaches the existing reset logic quickly.
        """
        last_error: Optional[ConnectionError] = None
        for attempt in range(1, self.MODBUS_ATTEMPTS + 1):
            try:
                output = self._client.read_holding_registers(reg)
            except ConnectionError as exc:
                output = None
                last_error = exc

            if output is not None:
                return output

            # A Modbus exception is a valid response from the device, not a
            # lost connection.  Retrying it just repeats the same error.
            if self._modbus_error_code() == 7:
                return None

            if attempt < self.MODBUS_ATTEMPTS:
                try:
                    self._client.close()
                except Exception:
                    # A client that was never opened may not have a socket.
                    pass
                time.sleep(self.MODBUS_RETRY_DELAY_SECONDS)

        if last_error is not None:
            raise last_error
        return None

    def _write_single_register(self, reg: int, value: int) -> bool:
        """Write one register, retrying a transport failure once.

        This mirrors :meth:`_read_holding_registers`.  ``write_single_register``
        returns ``True`` on success and ``None`` on failure; the previous code
        ignored that result, so a failed command could silently do nothing and
        still leave the controller believing the setpoint had changed.
        """
        last_error: Optional[ConnectionError] = None
        for attempt in range(1, self.MODBUS_ATTEMPTS + 1):
            try:
                result = self._client.write_single_register(reg, value)
            except ConnectionError as exc:
                result = None
                last_error = exc

            if result:
                return True

            # A Modbus exception is a valid response from the device, not a
            # lost connection.  Retrying it just repeats the same error.
            if self._modbus_error_code() == 7:
                break

            if attempt < self.MODBUS_ATTEMPTS:
                try:
                    self._client.close()
                except Exception:
                    # A client that was never opened may not have a socket.
                    pass
                time.sleep(self.MODBUS_RETRY_DELAY_SECONDS)

        detail = self._modbus_failure_detail()
        message = f"Failed to write register {hex(reg)}"
        if detail:
            message += f" ({detail})"
        elif last_error is not None:
            message += f" ({last_error})"
        raise ConnectionError(message)

    def _maybe_fallback_address(self) -> Optional[str]:
        """Resolve and verify the Wallbox hostname after repeated failures."""
        hostname = config.WALLBOX_HOSTNAME
        if not hostname:
            return None
        with self._state_lock:
            failures = self._state.consecutive_connection_errors
        if not self._fallback_throttle.should_try(failures):
            return None
        self._fallback_throttle.mark_attempt()

        address = DeviceAddress(
            "wallbox",
            ip=config.WALLBOX_IP,
            hostname=hostname,
            identity=config.WALLBOX_IDENTITY,
            prefer_ip=config.WALLBOX_PREFER_IP,
        )
        ok, _identity = verify_identity("wallbox", address, None)
        if not ok:
            warning(
                "WALLBOX address fallback refused: hostname does not match "
                "the stored serial/identity"
            )
            return None

        for candidate in address.fallback_candidates():
            if candidate == self._host:
                continue
            probe = ModbusClientWrapper(host=candidate)
            try:
                alive = False
                for register in (0x51, 0x300):
                    try:
                        if probe.read_holding_registers(register) is not None:
                            alive = True
                            break
                    except Exception:
                        continue
                if not alive:
                    continue
            finally:
                try:
                    probe.close()
                except Exception:
                    pass

            with self._address_lock:
                config.WALLBOX_IP = candidate
                if _identity:
                    config.WALLBOX_IDENTITY = _identity
                config.save()
            set_host = getattr(self._client, "set_host", None)
            if callable(set_host):
                set_host(candidate)
            else:
                warning(
                    "WALLBOX address fallback verified, but the Modbus client "
                    "cannot change host in place; restart required"
                )
            self._host = candidate
            with self._state_lock:
                self._state.consecutive_connection_errors = 0
            info(
                f"WALLBOX address fallback: switched to {candidate} after "
                "hostname resolution"
            )
            return candidate
        return None

    def _log_connection_error(self, exc: ConnectionError) -> None:
        """Log a Modbus read failure at a rate that matches its severity."""
        self._last_modbus_error = str(exc)
        expected = self._ocpp_transition_expected()
        with self._state_lock:
            count = self._state.consecutive_connection_errors
            if count <= 1:
                self._modbus_error_expected_for_ocpp = expected
            else:
                expected = expected or self._modbus_error_expected_for_ocpp
        if count <= 1:
            suffix = (
                " (expected during OCPP transition)" if expected else ""
            )
            message = f"WALLBOX Modbus communication failed{suffix}: {exc}"
            (info if expected else warning)(message)
        elif count == self._reset_attempt_threshold or count % 100 == 0:
            suffix = (
                "; expected during OCPP transition" if expected else ""
            )
            message = (
                "WALLBOX Modbus still failing "
                f"({count} consecutive errors{suffix}): {exc}"
            )
            (info if expected else warning)(message)
        else:
            suffix = (
                "; expected during OCPP transition" if expected else ""
            )
            debug(
                f"WALLBOX Modbus read failed "
                f"({count} consecutive errors{suffix}): {exc}"
            )

    def _battery_percentage_valid(self, value: int) -> bool:
        return self._hardware_limits.valid_soc_floor_percent <= value <= 100

    def _calculate_efficiency(self, ac_power: float, dc_power: float) -> float:
        """Calculate efficiency based on power flow direction.
        
        Args:
            ac_power: AC power in Watts (positive = charging/importing, negative = discharging/exporting)
            dc_power: DC power in Watts (positive = charging, negative = discharging)
        
        Returns:
            Efficiency as a percentage (0-100), or 0.0 when idle
        """
        # Idle threshold - if AC power is very low, consider it idle
        if abs(ac_power) < 10:
            return 0.0
        
        if ac_power > 0:
            # Charging: AC → DC conversion
            # Efficiency = DC power / AC power
            return (dc_power / ac_power) * 100 if ac_power != 0 else 0.0
        else:
            # Discharging: DC → AC conversion
            # Efficiency = |AC power| / |DC power|
            return (abs(ac_power) / abs(dc_power)) * 100 if dc_power != 0 else 0.0

    def _state_from_register(self, state_reg: int) -> EvseState:
        """Map a raw Wallbox state register to :class:`EvseState`.

        The Wallbox defines more codes than this application needs to act on.
        An unhandled code is a valid Modbus response, not a communication
        failure, so map it to ``UNKNOWN`` and log it once instead of raising.
        Raising here used to count towards the reset threshold and could reboot
        the charger simply because it reported an unrecognised status.
        """
        try:
            state = EvseState(state_reg)
        except ValueError:
            state = EvseState.UNKNOWN
            if state_reg != self._last_unknown_state_reg:
                warning(
                    f"WALLBOX reported unknown EVSE state register "
                    f"{state_reg}; treating it as UNKNOWN rather than a "
                    "communication failure"
                )
                self._last_unknown_state_reg = state_reg
        else:
            self._last_unknown_state_reg = None
        return state

    def _update_state(self):
        try:
            # Read all registers including efficiency monitoring
            reg_contents = []
            regs_to_read = [
                self._READ_STATE_REG,
                self._READ_BATTERY_REG,
                self._CONTROL_CURRENT_REG,
                self._READ_AC_POWER_REG,
                self._READ_AC_VOLTAGE_REG,
                self._READ_AC_CURRENT_REG,
                self._READ_DC_VOLTAGE_REG,
                self._READ_DC_CURRENT_REG
            ]
            for reg in regs_to_read:
                output = self._read_holding_registers(reg)
                if output is None:
                    detail = self._modbus_failure_detail()
                    message = f"Failed to read register {hex(reg)}"
                    if detail:
                        message += f" ({detail})"
                    raise ConnectionError(message)
                reg_contents.append(output)

            state_reg = reg_contents[0][0]
            battery_reg = reg_contents[1][0]
            current_reg = reg_contents[2][0]
            
            # Convert the current from unsigned to signed when reading from Wallbox
            current = self._convert_to_signed(current_reg)
            
            # Read and convert efficiency monitoring registers
            ac_power = float(self._convert_to_signed(reg_contents[3][0]))  # Signed Watts
            ac_voltage = float(reg_contents[4][0])  # Volts (1V resolution)
            ac_current = float(self._convert_to_signed(reg_contents[5][0]))  # Signed Amps (1A resolution)
            dc_voltage = float(reg_contents[6][0]) * 0.1  # 0.1V resolution
            dc_current = float(self._convert_to_signed(reg_contents[7][0])) * 0.1  # 0.1A resolution, signed

            state = {}
            state["inverter_state_reg"] = state_reg
            state["inverter_battery_reg"] = battery_reg
            state["inverter_current_reg"] = current
            # TODO Omit these if the values are wrong (check state_reg)
            if state_reg == EvseState.CHARGING.value or state_reg == EvseState.DISCHARGING.value:
                state["inverter_ac_power_W"] = int(ac_power)
                state["inverter_ac_voltage_V"] = int(ac_voltage)
                state["inverter_ac_current_A"] = int(ac_current)
                state["inverter_dc_voltage_mV"] = round(dc_voltage * 1000)
                state["inverter_dc_current_mA"] = round(dc_current * 1000)
            state["inverter_model"] = "Wallbox Quasar"
            EventBus().publish(EventType.INVERTER_STATE, state)
            
            # Calculate DC power and efficiency
            dc_power = dc_voltage * dc_current
            efficiency = self._calculate_efficiency(ac_power, dc_power)

            #debug(f"Update state successful. State: {state_reg}, Battery: {battery_reg}, Current: {current}")

            with self._state_lock:
                previous_errors = self._state.consecutive_connection_errors
                previous_expected = self._modbus_error_expected_for_ocpp
                self._modbus_error_expected_for_ocpp = False
                # If we're in FREERUN state, we don't override our tracked state with the Modbus state
                # but we still update other values like battery level and current
                if self._state.evse_state == EvseState.FREERUN:
                    # In FREERUN state, we preserve our internal state but still update
                    # battery level and current for monitoring purposes
                    # We also store the actual Modbus state for when we transition out of FREERUN
                    self._state._actual_modbus_state = self._state_from_register(
                        state_reg
                    )
                else:
                    previous_state = self._state.evse_state
                    new_state = self._state_from_register(state_reg)
                    # A one-poll raw 0 from a connected charger is usually a
                    # reboot or a transitional read.  Confirm it on the next
                    # poll before telling the rest of the system the car is
                    # gone.  Real disconnects persist.
                    if (
                        state_reg == EvseState.DISCONNECTED.value
                        and previous_state not in DISCONNECTED_STATES
                        and previous_state
                        not in (
                            EvseState.UNKNOWN,
                            EvseState.COMMS_FAILURE,
                            EvseState.FREERUN,
                        )
                    ):
                        self._disconnected_streak += 1
                        if self._disconnected_streak < 2:
                            debug(
                                "WALLBOX raw state 0 ignored as a transient "
                                f"disconnect (previous {previous_state.name})"
                            )
                            new_state = previous_state
                    else:
                        self._disconnected_streak = 0

                    # Update power model with new current
                    if new_state != self._state.evse_state or current != self._state.current:
                        self._power_model.set_current(float(current))

                    self._state.evse_state = new_state
                    if new_state != previous_state:
                        if new_state in DISCONNECTED_STATES:
                            expected_ocpp = (
                                self._ocpp_transition_expected_locked()
                            )
                            suffix = (
                                " (expected during OCPP transition)"
                                if expected_ocpp
                                else ""
                            )
                            message = (
                                f"WALLBOX state {previous_state.name} -> "
                                f"{new_state.name} (raw {state_reg}, "
                                f"battery {battery_reg}%){suffix}"
                            )
                            (info if expected_ocpp else warning)(message)
                        else:
                            info(
                                f"WALLBOX state {previous_state.name} -> "
                                f"{new_state.name} (raw {state_reg})"
                            )

                self._state.raw_battery_level = battery_reg
                if self._battery_percentage_valid(battery_reg):
                    self._state.battery_level = battery_reg
                if self._state.evse_state == EvseState.PAUSED:
                    self._state.current = 0
                    self._power_model.set_current(0.0)
                else:
                    self._state.current = current
                
                # Update efficiency monitoring data
                self._state.ac_power = ac_power
                self._state.ac_voltage = ac_voltage
                self._state.ac_current = ac_current
                self._state.dc_voltage = dc_voltage
                self._state.dc_current = dc_current
                self._state.efficiency = efficiency
                
                self._state.last_update = time.time()
                self._state.consecutive_connection_errors = 0
                # A successful Modbus read means the reboot has finished, but
                # ignore an early read before the charger has actually begun
                # rebooting.
                if (
                    self._restart_started_at is not None
                    and time.time() - self._restart_started_at
                    >= self.RESTART_MIN_SECONDS
                ):
                    self._finish_restart()

            self._handle_standby_recovery()

            if previous_errors:
                suffix = (
                    " (expected during OCPP transition)"
                    if previous_expected
                    else ""
                )
                info(
                    "WALLBOX Modbus communication recovered after "
                    f"{previous_errors} consecutive error(s){suffix}"
                )

            if not self._limits_loaded:
                self._load_hardware_limits()

        except ConnectionError:
            with self._state_lock:
                # Even in FREERUN state, we still count communication errors
                # but we don't change the state to COMMS_FAILURE
                self._state.consecutive_connection_errors += 1
                # Preserve FREERUN state even when there are communication errors
                if self._state.evse_state != EvseState.FREERUN:
                    # Only set to COMMS_FAILURE if we're not in FREERUN state
                    if self._state.consecutive_connection_errors >= self._reset_attempt_threshold:
                        self._state.evse_state = EvseState.COMMS_FAILURE
            try:
                self._maybe_fallback_address()
            except Exception as exc:
                debug(f"WALLBOX address fallback failed: {exc}")
            raise  # Re-raise ConnectionError to be caught by the controller
        except Exception as e:
            with self._state_lock:
                self._state.consecutive_connection_errors += 1
                # Preserve FREERUN state even when there are communication errors
                if self._state.evse_state != EvseState.FREERUN:
                    # Only set to COMMS_FAILURE if we're not in FREERUN state
                    if self._state.consecutive_connection_errors >= self._reset_attempt_threshold:
                        self._state.evse_state = EvseState.COMMS_FAILURE
            try:
                self._maybe_fallback_address()
            except Exception as exc:
                debug(f"WALLBOX address fallback failed: {exc}")
            error(f"Error reading EVSE state: {str(e)}")
            debug(traceback.format_exc())
            raise ConnectionError(f"Communication error: {str(e)}")

    def _load_hardware_limits(self) -> None:
        """Read and cache the electrician-set current/power caps once.

        0x200 is the maximum available current in amps; 0x202 is the maximum
        available power in watts.  Both are set by a hardware switch, so they
        are read at startup and then treated as static.  A missing or
        implausible value falls back to the configured/nameplate value.
        """
        current_a: Optional[int] = None
        power_w: Optional[int] = None
        try:
            registers = self._read_holding_registers(
                self._READ_MAX_CURRENT_REG
            )
            if registers:
                current_a = int(registers[0])
        except Exception as exc:
            debug(f"WALLBOX max-current register read failed: {exc}")
        try:
            registers = self._read_holding_registers(
                self._READ_MAX_POWER_REG
            )
            if registers:
                power_w = int(registers[0])
        except Exception as exc:
            debug(f"WALLBOX max-power register read failed: {exc}")

        if current_a is not None and not (1 <= current_a <= 64):
            debug(
                "WALLBOX ignoring implausible max-current register value "
                f"{current_a}"
            )
            current_a = None
        if power_w is not None and not (100 <= power_w <= 30000):
            debug(
                "WALLBOX ignoring implausible max-power register value "
                f"{power_w}"
            )
            power_w = None

        self._limits_attempts += 1
        if (
            current_a is None
            and power_w is None
            and self._limits_attempts < 3
        ):
            # A transient link failure should not freeze the fallback for the
            # whole process; retry on the next successful poll.
            return

        source = (
            "Modbus 0x200/0x202"
            if current_a is not None or power_w is not None
            else "Wallbox defaults"
        )
        limits = replace(
            WALLBOX_LIMITS,
            max_charge_current_a=current_a,
            max_discharge_current_a=current_a,
            max_charge_power_w=power_w,
            max_discharge_power_w=power_w,
            source=source,
        )
        self._hardware_limits = limits
        self._limits_loaded = True
        set_hardware_limits(limits)
        info(
            "WALLBOX hardware limits: "
            f"{limits.min_discharge_soc_percent:.0f}% discharge floor, "
            f"{limits.max_charge_soc_percent:.0f}% charge ceiling, "
            f"valid SoC >= {limits.valid_soc_floor_percent:.0f}%, "
            f"max current {current_a if current_a is not None else 'configured'} A, "
            f"max power {power_w if power_w is not None else 'configured'} W "
            f"({source})"
        )

    def hardware_limits(self) -> HardwareLimits:
        """Return the cached hardware capability limits."""
        return self._hardware_limits

    def _get_scaled_delay(self, delay: float) -> float:
        """Convert a standard delay into a scaled delay."""
        return delay * self._time_scale

    def _calculate_next_state_change_time(self, current_value: int, new_value: int) -> float:
        """Calculate when the next state change will be allowed."""
        if current_value == 0 and new_value != 0:
            delay = self._state_change_delays['start_charging']
        elif abs(current_value - new_value) <= 1:
            delay = self._state_change_delays['small_change']
        elif abs(current_value - new_value) <= 2:
            delay = self._state_change_delays['medium_change']
        else:
            delay = self._state_change_delays['large_change']
        
        return time.time() + self._get_scaled_delay(delay)

    def get_time_until_current_change_allowed(self) -> float:
        """
        Returns the number of seconds remaining until the next current change is allowed.
        Returns 0 if a change is currently allowed.
        """
        remaining = self._next_state_change_allowed - time.time()
        return max(0, remaining)

    def _execute_command(self, cmd: EvseCommandData):
        if cmd.command == EvseCommand.SET_CURRENT:
            # First check if the requested current matches current state
            was_in_freerun_state = False
            with self._state_lock:
                current_value = self._state.current
                current_state = self._state.evse_state
                
                # If we're in FREERUN state, any SET_CURRENT command should transition us out
                if current_state == EvseState.FREERUN:
                    info("Transitioning from FREERUN to controlled state")
                    # When transitioning from FREERUN, we need to actually send the command
                    # to change the state, so we don't return early
                    # Use the actual Modbus state that we've been tracking
                    self._state.evse_state = self._state._actual_modbus_state
                    was_in_freerun_state = True

            # Check if we're allowed to change state yet (even when transitioning from FREERUN)
            if time.time() < self._next_state_change_allowed:
                warning(f"Command received before minimum delay period elapsed. "
                    f"Waiting {self._next_state_change_allowed - time.time():.1f} seconds")
                return

            # For non-freerun states, check if current value is the same and state is appropriate
            if not was_in_freerun_state:
                with self._state_lock:
                    current_value = self._state.current
                    current_state = self._state.evse_state
                    
                    if current_value == cmd.value and (
                        (cmd.value > 0 and current_state == EvseState.CHARGING) or
                        (cmd.value < 0 and current_state == EvseState.DISCHARGING) or
                        (cmd.value == 0 and current_state in [EvseState.PAUSED, EvseState.DISCONNECTED])
                    ):
                        debug(f"Ignoring command as current state ({current_value}A, {current_state}) already matches desired state ({cmd.value}A)")
                        return

            # Set next state change time based on the current and new values
            with self._state_lock:
                current_value = self._state.current
            self._next_state_change_allowed = self._calculate_next_state_change_time(
                current_value, cmd.value)
            debug(f"Next state change allowed in {self._get_scaled_delay(self._next_state_change_allowed - time.time()):.1f} seconds")
            self._set_current(cmd.value)
        elif cmd.command == EvseCommand.SET_FREERUN:
            self._set_freerun()
        elif cmd.command == EvseCommand.CLEAR_FREERUN:
            self._clear_freerun()

    def _set_current(self, current: int):
        try:
            # Take control
            self._write_single_register(
                self._CONTROL_LOCKOUT_REG, self._MODBUS_CONTROL
            )
            # If current is zero, stop charging
            if current == 0:
                self._write_single_register(
                    self._CONTROL_STATE_REG, self._STOP_CHARGING
                )
                self._write_single_register(self._CONTROL_CURRENT_REG, 0)
                # Update power model
                self._power_model.set_current(0.0)
            else:
                # Set charging current as 16-bit value
                reg_value = self.convert_to_16_bit_twos_complement(current)
                self._write_single_register(
                    self._CONTROL_CURRENT_REG, reg_value
                )
                # Start charging
                self._write_single_register(
                    self._CONTROL_STATE_REG, self._START_CHARGING
                )
                # Update power model
                self._power_model.set_current(float(current))

        except ConnectionError:
            with self._state_lock:
                self._state.consecutive_connection_errors += 1
            raise  # Re-raise ConnectionError to be caught by the controller
        except Exception as e:
            with self._state_lock:
                self._state.consecutive_connection_errors += 1
            error(f"Error setting current: {str(e)}")
            raise ConnectionError(f"Communication error: {str(e)}")
        finally:
            try:
                # Always attempt to return control to user, even if previous operations failed
                self._write_single_register(
                    self._CONTROL_LOCKOUT_REG, self._USER_CONTROL
                )
                # Don't close the client here as we will be reading the state in the next step
                # (don't do self._client.close())
            except Exception:
                pass

    def _set_freerun(self):
        """Put the Wallbox in a free run state where it won't respond to Modbus commands
        until a standard state is requested."""
        try:
            with self._state_lock:
                # Store the current state as the actual Modbus state before transitioning to FREERUN
                self._state._actual_modbus_state = self._state.evse_state
                # Set the state to FREERUN in our internal state tracking
                self._state.evse_state = EvseState.FREERUN
                info("Wallbox set to FREERUN state - Modbus control temporarily disabled")
                
                # We don't actually send any Modbus commands to the Wallbox for this state
                # as the intention is to stop interacting with it via Modbus
                # The state change is purely internal to our tracking
                
        except Exception as e:
            error(f"Error setting free run state: {str(e)}")
            raise ConnectionError(f"Communication error: {str(e)}")

    def _clear_freerun(self):
        """Clear the FREERUN state and restore the actual Modbus state.
        
        This method transitions the Wallbox thread from FREERUN state to the actual
        Modbus state that was being tracked while in FREERUN mode.
        """
        try:
            with self._state_lock:
                # Check if we're actually in FREERUN state
                if self._state.evse_state != EvseState.FREERUN:
                    debug("CLEAR_FREERUN command received but not in FREERUN state - ignoring")
                    return
                
                # Restore the actual Modbus state that we've been tracking
                restored_state = self._state._actual_modbus_state
                self._state.evse_state = restored_state
                info(f"Wallbox cleared FREERUN state - restored to {restored_state}")
                
        except Exception as e:
            error(f"Error clearing free run state: {str(e)}")
            raise ConnectionError(f"Communication error: {str(e)}")

    def _handle_error(self):
        # Error handling and auto-reset logic
        # Implementation coming in next step
        pass

    # Add new methods for power model access
    def get_modelled_power(self) -> float:
        """Get the estimated power consumption in watts based on current state."""
        return self._power_model.get_power()

    def is_full(self) -> bool:
        """Check if the battery is at the hardware charge ceiling."""
        with self._state_lock:
            battery = self._state.battery_level
            return (
                battery >= self._hardware_limits.valid_soc_floor_percent
                and battery
                >= self._hardware_limits.max_charge_soc_percent
            )

    def is_empty(self) -> bool:
        """Check if the battery is at the hardware discharge floor.

        An invalid/unknown BMS reading (for example -1 while the Quasar is
        idle before a current has been applied) must not be treated as an
        empty pack: that would suppress the very discharge command needed to
        wake the BMS and obtain a valid reading.
        """
        with self._state_lock:
            battery = self._state.battery_level
            return (
                battery >= self._hardware_limits.valid_soc_floor_percent
                and battery
                <= self._hardware_limits.min_discharge_soc_percent
            )
