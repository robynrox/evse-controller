"""Hardware capability limits declared by an EVSE driver.

These are physical/device limits, not user preferences.  The driver is the
source of truth; the planner, sessions and actuator must clamp to them.  The
configured values may only make the limits *stricter* (a higher discharge
floor or a lower charge cap/current), unless the explicit override flag is
set for a register that is known to be wrong.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

#: Wallbox Quasar limits.  The 25% discharge floor and 97% charge ceiling are
#: device limits; the 5% floor is the range below which reported SoC values
#: are treated as invalid sensor readings (-1% and 4% have been observed).


@dataclass(frozen=True)
class HardwareLimits:
    """The limits one EVSE model can physically enforce."""

    min_discharge_soc_percent: float = 0.0
    max_charge_soc_percent: float = 100.0
    valid_soc_floor_percent: float = 0.0
    max_charge_current_a: Optional[float] = None
    max_discharge_current_a: Optional[float] = None
    max_charge_power_w: Optional[float] = None
    max_discharge_power_w: Optional[float] = None
    source: str = "default"

    # -- SoC limits ------------------------------------------------------

    def effective_discharge_floor(self, configured: float) -> float:
        """The discharge floor, never below the hardware floor."""
        return max(float(configured), float(self.min_discharge_soc_percent))

    def effective_charge_cap(self, configured: float) -> float:
        """The charge ceiling, never above the hardware ceiling."""
        return min(float(configured), float(self.max_charge_soc_percent))

    def is_valid_soc(self, soc: Optional[float]) -> bool:
        """Whether a reported SoC is a usable sensor value."""
        return (
            soc is not None
            and float(soc) >= float(self.valid_soc_floor_percent)
        )

    # -- current and power limits ---------------------------------------

    @staticmethod
    def _clamp_current(
        configured: Optional[float],
        detected: Optional[float],
        *,
        allow_override: bool,
    ) -> Optional[float]:
        if configured is None:
            return detected
        if allow_override or detected is None:
            return float(configured)
        return min(float(configured), float(detected))

    def effective_charge_current(
        self,
        configured: Optional[float],
        *,
        allow_override: bool = False,
    ) -> Optional[float]:
        return self._clamp_current(
            configured,
            self.max_charge_current_a,
            allow_override=allow_override,
        )

    def effective_discharge_current(
        self,
        configured: Optional[float],
        *,
        allow_override: bool = False,
    ) -> Optional[float]:
        return self._clamp_current(
            configured,
            self.max_discharge_current_a,
            allow_override=allow_override,
        )

    @staticmethod
    def _clamp_power_kw(
        configured: Optional[float],
        detected_w: Optional[float],
        *,
        allow_override: bool,
    ) -> Optional[float]:
        if configured is None:
            return None if detected_w is None else detected_w / 1000.0
        if allow_override or detected_w is None:
            return float(configured)
        return min(float(configured), float(detected_w) / 1000.0)

    def effective_charge_power_kw(
        self,
        configured: Optional[float],
        *,
        allow_override: bool = False,
    ) -> Optional[float]:
        return self._clamp_power_kw(
            configured,
            self.max_charge_power_w,
            allow_override=allow_override,
        )

    def effective_discharge_power_kw(
        self,
        configured: Optional[float],
        *,
        allow_override: bool = False,
    ) -> Optional[float]:
        return self._clamp_power_kw(
            configured,
            self.max_discharge_power_w,
            allow_override=allow_override,
        )


WALLBOX_LIMITS = HardwareLimits(
    min_discharge_soc_percent=25.0,
    max_charge_soc_percent=97.0,
    valid_soc_floor_percent=5.0,
    source="Wallbox Quasar",
)

#: Fallback for a driver that does not declare limits.  The SoC envelope is
#: deliberately permissive; the Wallbox driver supplies the real values as
#: soon as it is created.
DEFAULT_LIMITS = HardwareLimits()


#: The only supported charger is the Wallbox Quasar, so its envelope is the
#: safe default even before the driver has published its detected registers.
_active_limits: HardwareLimits = WALLBOX_LIMITS
_listeners: list = []


def get_hardware_limits() -> HardwareLimits:
    """Return the limits of the active EVSE driver."""
    return _active_limits


def subscribe_limits(callback) -> None:
    """Call ``callback(limits)`` whenever the published limits change."""
    if callback not in _listeners:
        _listeners.append(callback)


def set_hardware_limits(limits: HardwareLimits) -> None:
    """Publish the active driver's limits for the rest of the process.

    Listeners run after the new value is visible, so they can read it through
    :func:`get_hardware_limits`.  A failing listener must not stop the driver
    from publishing its real limits, so exceptions are swallowed here.
    """
    global _active_limits
    if limits == _active_limits:
        return
    _active_limits = limits
    for callback in tuple(_listeners):
        try:
            callback(limits)
        except Exception:
            pass


def reset_hardware_limits() -> None:
    """Restore the Wallbox envelope (tests and simulator teardown)."""
    global _active_limits
    _active_limits = WALLBOX_LIMITS
    _listeners.clear()
