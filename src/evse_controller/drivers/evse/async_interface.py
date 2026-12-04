from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional, Type, TypeVar

from evse_controller.drivers.evse.hardware_limits import (
    DEFAULT_LIMITS,
    HardwareLimits,
)


class EvseState(Enum):
    NO_COMMS = -1
    DISCONNECTED = 0
    CHARGING = 1
    WAITING_FOR_CAR_DEMAND = 2
    WAITING_FOR_SCHEDULE = 3
    PAUSED = 4
    CONNECTED_END_OF_SCHEDULE = 5
    NO_CAR_CONNECTED_AND_CHARGER_LOCKED = 6
    STANDBY = 7
    CONNECTED_IN_QUEUE_POWER_SHARING = 8
    ERROR_UNCONFIGURED_POWER_SHARING = 9
    POWER_DEMAND_TOO_HIGH = 10
    DISCHARGING = 11
    ERROR = 12
    FREERUN = 997
    COMMS_FAILURE = 998
    UNKNOWN = 999


# Codes that mean the vehicle is not available to the controller.  Code 6 is
# "no car connected and charger locked": the connector may be physically
# present, but the charger is telling us there is no vehicle session.
DISCONNECTED_STATES = frozenset(
    {
        EvseState.DISCONNECTED,
        EvseState.NO_CAR_CONNECTED_AND_CHARGER_LOCKED,
    }
)


class EvseCommand(Enum):
    SET_CURRENT = auto()
    SET_FREERUN = auto()
    CLEAR_FREERUN = auto()


@dataclass
class EvseCommandData:
    command: EvseCommand = EvseCommand.SET_CURRENT
    value: int = 0


@dataclass
class EvseAsyncState:
    """Thread-safe data container for Wallbox state"""
    evse_state: EvseState = EvseState.UNKNOWN
    current: int = 0
    battery_level: int = -1  # Changed from 0 to -1 to indicate unknown/invalid state
    #: The unfiltered register/telemetry value.  ``battery_level`` may later
    #: be validated against the hardware's valid-SoC floor; this keeps the
    #: raw reading so a rising genuine value can be observed even while it is
    #: still below that floor.
    raw_battery_level: int = -1
    last_update: float = 0
    consecutive_connection_errors: int = 0
    power_watts: float = 0.0
    power_factor: float = 1.0
    # Field to store actual Modbus state when in FREERUN mode
    _actual_modbus_state: EvseState = EvseState.UNKNOWN
    # Efficiency monitoring fields (AC/DC power measurements)
    ac_power: float = 0.0       # Watts (signed: + importing/charging, - exporting/discharging)
    ac_voltage: float = 0.0     # Volts
    ac_current: float = 0.0     # Amps (signed)
    dc_voltage: float = 0.0     # Volts
    dc_current: float = 0.0     # Amps (signed)
    efficiency: float = 0.0     # Percentage (0-100), 0 when idle

    @property
    def effective_state(self) -> EvseState:
        """The Modbus state even while OCPP control keeps us in FREERUN.

        ``setFreeRun`` intentionally preserves ``evse_state == FREERUN`` so
        the controller does not fight OCPP.  The real charger state is kept in
        ``_actual_modbus_state``; reporting and pricing logic should use that
        when deciding whether the car is actually charging.
        """
        if self.evse_state == EvseState.FREERUN:
            return self._actual_modbus_state
        return self.evse_state

    @property
    def is_charging(self) -> bool:
        """True when the vehicle is actually taking power."""
        return self.effective_state == EvseState.CHARGING and (
            self.current > 0
            or self.power_watts > 0
            or self.ac_power > 0
        )


# Define a TypeVar for the EvseThreadInterface
T = TypeVar('T', bound='EvseThreadInterface')

class EvseThreadInterface(ABC):
    @staticmethod
    def get_instance() -> 'EvseThreadInterface':
        """
        Factory method to get the appropriate EVSE thread instance based on configuration.

        Returns:
            An instance of a class implementing EvseThreadInterface
        """
        # Import here to avoid circular imports
        from evse_controller.utils.config import config
        from evse_controller.drivers.evse.wallbox.wallbox_thread import WallboxThread
        from evse_controller.drivers.evse.simulator.simulator_thread import SimulatedWallboxThread

        # Use simulator if configured or if no Wallbox URL is defined
        if config.USE_WALLBOX_SIMULATOR or not config.WALLBOX_URL:
            if config.USE_WALLBOX_SIMULATOR:
                from evse_controller.utils.logging_config import info
                info("Using simulated Wallbox for testing (explicitly configured)")
            else:
                from evse_controller.utils.logging_config import info
                info("Using simulated Wallbox for testing (no Wallbox URL defined)")

            simulator_config = {
                "initial_battery_level": config.SIMULATOR_INITIAL_BATTERY_LEVEL,
                "battery_capacity_kwh": config.SIMULATOR_BATTERY_CAPACITY_KWH,
                "simulation_speed": config.SIMULATOR_SPEED
            }
            return SimulatedWallboxThread.get_instance(**simulator_config)
        else:
            from evse_controller.utils.logging_config import info
            return WallboxThread.get_instance()

    @abstractmethod
    def get_state(self) -> EvseAsyncState:
        """Get current cached state"""
        pass

    def get_raw_battery_level(self) -> int:
        """Get the unfiltered reported SoC.

        The default assumes the driver keeps the raw value in
        ``battery_level``.  Drivers that validate or filter it should override
        this and keep ``raw_battery_level`` in the cached state.
        """
        return self.get_state().battery_level

    def hardware_limits(self) -> HardwareLimits:
        """Physical limits of this EVSE, or a permissive fallback."""
        return DEFAULT_LIMITS

    @abstractmethod
    def send_command(self, command: EvseCommandData) -> bool:
        """Queue a command to be executed by the thread"""
        pass

    @abstractmethod
    def start(self) -> None:
        """Start the thread"""
        pass

    @abstractmethod
    def stop(self) -> None:
        """Stop the thread"""
        pass

    @abstractmethod
    def is_running(self) -> bool:
        """Check if thread is running"""
        pass

    @abstractmethod
    def get_time_until_current_change_allowed(self) -> float:
        """
        Returns the number of seconds remaining until the next current change is allowed.
        Returns 0 if a change is currently allowed.
        """
        pass

    @abstractmethod
    def is_full(self) -> bool:
        """Check if the battery is effectively at maximum charge.

        Returns:
            bool: True if battery is at or above the charger's maximum charging threshold
                 (e.g., 97% for Wallbox), False otherwise
        """
        pass

    @abstractmethod
    def is_empty(self) -> bool:
        """Check if the battery is effectively empty.

        Returns:
            bool: True if battery is at or below the minimum usable charge threshold
                 (currently 5%), False otherwise

        TODO: Make the minimum threshold configurable via config file
        """
        pass

    @abstractmethod
    def set_last_ocpp_change_time(self, change_time: float) -> None:
        """Set the time of the last OCPP state change to implement delay mechanism."""
        pass
