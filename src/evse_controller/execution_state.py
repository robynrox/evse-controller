"""Execution modes and the temporary override that owns the Wallbox.

The configured tariff keeps running while an override drives the hardware.
These types are deliberately free of hardware imports so the ownership rules
can be unit-tested without starting the controller, MQTT or OCPP threads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional


class ExecState(Enum):
    SMART = 1
    CHARGE = 2
    DISCHARGE = 3
    PAUSE = 4
    FIXED = 5
    SOLAR = 6
    POWER_HOME = 7
    BALANCE = 8
    PAUSE_UNTIL_DISCONNECT = 9
    FREERUN = 10
    OCPP = 11
    SOC_PROBE = 12


#: Human-readable labels for the dashboard.  These modes are temporary
#: overrides, not tariff modes, so the text says who owns the Wallbox.
OVERRIDE_LABELS = {
    ExecState.PAUSE: "Pause",
    ExecState.CHARGE: "Charge at maximum",
    ExecState.DISCHARGE: "Discharge at maximum",
    ExecState.FIXED: "Fixed current",
    ExecState.SOLAR: "Solar only",
    ExecState.POWER_HOME: "Power home",
    ExecState.BALANCE: "Bidirectional",
    ExecState.PAUSE_UNTIL_DISCONNECT: (
        "Remove plug — waiting for car to disconnect"
    ),
    ExecState.FREERUN: "Freerun",
    ExecState.OCPP: "OCPP handoff",
    ExecState.SOC_PROBE: "Checking battery level — max charge probe",
}


#: Reported SoC values below this are treated as invalid sensor readings, not
#: as a real state of charge.  The Wallbox has been seen to report -1% and 4%.
#: This is a sensor-validity floor; it is not the hardware discharge floor.
VALID_SOC_FLOOR_PERCENT = 5.0

#: While the reported SoC is still invalid or unknown, the max-charge probe
#: keeps going.  This long cap only prevents an indefinite full-rate charge
#: from a permanently broken sensor.
SOC_PROBE_INVALID_TIMEOUT_SECONDS = 30 * 60.0


def describe_override(
    override: ControlOverride,
    tariff_name: str = "no tariff",
) -> str:
    """Dashboard text for an active override."""
    label = OVERRIDE_LABELS.get(override.mode, override.mode.name.title())
    if override.mode == ExecState.FIXED and override.fixed_current is not None:
        label = f"Fixed current {override.fixed_current} A"
    return f"{label} (override; {tariff_name} observing)"


def soc_probe_complete(
    start_soc: Optional[float],
    current_soc: Optional[float],
    elapsed_seconds: float,
    timeout_seconds: float = 120.0,
) -> bool:
    """Legacy change-or-timeout check for a reported SoC.

    The controller now ends a probe as soon as the current reading is valid
    (see :func:`soc_probe_should_finish`).  This helper is retained for
    callers that specifically need to detect a changed reading.
    """
    if elapsed_seconds >= timeout_seconds:
        return True
    if current_soc is None or current_soc < 0:
        return False
    if start_soc is None or start_soc < 0:
        return True
    return float(current_soc) != float(start_soc)


def soc_probe_should_finish(
    start_soc: Optional[float],
    current_soc: Optional[float],
    elapsed_seconds: float,
    *,
    normal_timeout_seconds: float = 90.0,
    invalid_timeout_seconds: float = SOC_PROBE_INVALID_TIMEOUT_SECONDS,
    valid_floor_percent: float = VALID_SOC_FLOOR_PERCENT,
) -> bool:
    """Whether the max-charge probe should hand control back.

    A valid current reading ends the probe immediately, whether the reading
    was already valid at reconnect or became valid during the probe.  Waiting
    for the value to change held the Wallbox at full current for up to the
    normal timeout even though the control system already had a usable SoC.
    Only an invalid or unknown reading keeps charging, with a long safety cap
    so a broken sensor cannot charge indefinitely.

    ``normal_timeout_seconds`` is retained for callers that still use the
    older change-or-timeout helper; it is not part of the controller policy.
    """
    current_invalid = (
        current_soc is None or current_soc < valid_floor_percent
    )
    if current_invalid:
        return elapsed_seconds >= invalid_timeout_seconds
    return True


def startup_soc_probe_needed(
    raw_soc: Optional[float],
    recent_soc: Optional[float],
    *,
    valid_floor_percent: float = VALID_SOC_FLOOR_PERCENT,
) -> bool:
    """Whether a restart should begin a max-charge SoC probe.

    A valid raw reading needs no probe.  Neither does a quick restart that
    restored a recent continuous SoC estimate: starting a 16 A charge merely
    because the unfiltered register is temporarily zero races the first BMS
    poll and can leave the car charging unnecessarily.
    """
    if raw_soc is not None and raw_soc >= valid_floor_percent:
        return False
    if recent_soc is not None and recent_soc >= valid_floor_percent:
        return False
    return True


def invalid_soc_has_risen(
    previous_max: Optional[float],
    raw_soc: Optional[float],
    *,
    valid_floor_percent: float = VALID_SOC_FLOOR_PERCENT,
) -> bool:
    """Whether a still-invalid raw SoC has moved above the previous maximum.

    A genuine charge can report 0, 1, 2, 3, 4% before it reaches the valid
    floor.  Each new high means the sensor and charging are working, so the
    caller can restart the invalid-probe safety timer instead of cutting off
    at a fixed wall-clock limit.
    """
    if raw_soc is None or raw_soc < 0:
        return False
    if raw_soc >= valid_floor_percent:
        return False
    if previous_max is None or previous_max >= valid_floor_percent:
        # First invalid reading, or the first after a previously valid value.
        return True
    return float(raw_soc) > float(previous_max)


@dataclass
class ControlOverride:
    """A temporary owner of the Wallbox, while the tariff keeps observing."""

    mode: ExecState
    reason: str
    source: str = "dashboard"
    fixed_current: Optional[int] = None
    created_at: datetime = field(default_factory=datetime.now)
    expires_at: Optional[datetime] = None

    def is_active(self, now: Optional[datetime] = None) -> bool:
        if self.expires_at is None:
            return True
        return (now or datetime.now()) < self.expires_at

    def to_dict(self) -> dict:
        return {
            "mode": self.mode.name,
            "reason": self.reason,
            "source": self.source,
            "fixed_current": self.fixed_current,
            "created_at": self.created_at.isoformat(),
            "expires_at": (
                self.expires_at.isoformat()
                if self.expires_at is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: dict) -> Optional["ControlOverride"]:
        try:
            mode = ExecState[data["mode"]]
        except (KeyError, TypeError):
            return None
        expires_at = data.get("expires_at")
        try:
            expires = (
                datetime.fromisoformat(expires_at)
                if expires_at
                else None
            )
        except (TypeError, ValueError):
            expires = None
        return cls(
            mode=mode,
            reason=str(data.get("reason") or "override"),
            source=str(data.get("source") or "dashboard"),
            fixed_current=data.get("fixed_current"),
            expires_at=expires,
        )


def override_release_reason(
    override: Optional[ControlOverride],
    *,
    now: Optional[datetime] = None,
    vehicle_disconnected: bool = False,
) -> Optional[str]:
    """Why an override should hand the Wallbox back to the tariff, if at all.

    A timed override expires.  Pause-until-disconnect releases when the cable
    leaves.  Other overrides stay until the user explicitly chooses SMART or
    switches tariff, so they must not be released merely because the vehicle
    is unplugged.
    """
    if override is None:
        return None
    if not override.is_active(now):
        return "expired"
    if (
        override.mode == ExecState.PAUSE_UNTIL_DISCONNECT
        and vehicle_disconnected
    ):
        return "vehicle disconnected"
    return None


#: After leaving OCPP, give the Wallbox time to finish its state transition
#: before trusting a DISCONNECTED reading for the unplug hold.
UNPLUG_OCPP_SETTLE_SECONDS = 60.0

#: A car is only treated as reconnected after the Wallbox has reported a
#: connected state continuously for this long.  A flaky state register can
#: otherwise look like a reconnect every few seconds and start a SoC probe
#: each time.
RECONNECT_CONFIRM_SECONDS = 30.0


def reconnect_confirmed(
    candidate_since: Optional[datetime],
    now: datetime,
    *,
    seconds: float = RECONNECT_CONFIRM_SECONDS,
) -> bool:
    """Whether a connected state has been stable long enough to trust."""
    if candidate_since is None:
        return False
    return (now - candidate_since).total_seconds() >= seconds


def unplug_settle_deadline(
    now: datetime,
    *,
    ocpp_was_active: bool,
) -> Optional[datetime]:
    """Deadline for the post-OCPP unplug settle, or ``None`` if not needed."""
    if not ocpp_was_active:
        return None
    return now + timedelta(seconds=UNPLUG_OCPP_SETTLE_SECONDS)


def unplug_settle_active(
    deadline: Optional[datetime],
    now: datetime,
) -> bool:
    """Whether the post-OCPP unplug settle is still running."""
    return deadline is not None and now < deadline


def ocpp_masks_disconnect(
    *,
    disconnected: bool,
    ocpp_active: bool,
) -> bool:
    """Whether a disconnected reading is a phantom from OCPP control.

    The Wallbox reports DISCONNECTED (raw 0) while it applies an OCPP
    on/off configuration change and throughout an OCPP handoff, because
    FREERUN preserves the internal state while the raw state register stays
    0.  Callers pass ``ocpp_active`` when either the switch blanking window
    is running or OCPP currently owns the charger.  These readings must not
    look like a cable event: otherwise they clear the SoC estimate, discard
    the DP run and trigger a reconnect SoC probe while OCPP is operating
    normally.
    """
    return bool(disconnected and ocpp_active)


def control_mode_change_blocked(
    requested_mode: Optional[str],
    current_mode: Optional[str],
    *,
    idle_ocpp_active: bool,
) -> bool:
    """Whether a control-mode change must wait for an idle OCPP handoff.

    Swapping the control method while OCPP owns the Wallbox would otherwise
    silently pull the car out of the supplier schedule.  Requiring an
    explicit cancel gives the user one clear point where they see the
    handoff end and choose the new mode afterwards.
    """
    if not idle_ocpp_active or not requested_mode:
        return False
    return str(requested_mode) != str(current_mode)
