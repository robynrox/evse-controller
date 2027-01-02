from enum import Enum
from datetime import datetime
import math
import time
from evse_controller.drivers.evse.async_interface import (
    DISCONNECTED_STATES,
    EvseState,
    EvseThreadInterface,
    EvseCommand,
    EvseCommandData,
)
from evse_controller.drivers.PowerMonitorInterface import PowerMonitorObserver, PowerMonitorPollingThread
from evse_controller.drivers.Power import Power
from evse_controller.drivers.evse.SimpleEvseModel import SimpleEvseModel
from evse_controller.drivers.evse.hardware_limits import (
    HardwareLimits,
    get_hardware_limits,
    set_hardware_limits,
    subscribe_limits,
)
from evse_controller.utils.logging_config import debug, info, warning, error
from evse_controller.utils.config import config
from evse_controller.device_address import DeviceAddress, FallbackThrottle, verify_identity
from evse_controller.drivers.Shelly import PowerMonitorShelly
from evse_controller.utils.config import config
from evse_controller.history_store import HistoryStore
from evse_controller.battery_telemetry import BatteryTelemetryRecorder
from evse_controller.power_log import power_log
from evse_controller.drivers.evse.wallbox.wallbox_api_with_ocpp import WallboxAPIWithOCPP
from evse_controller.event_bus import EventBus, EventType
            
try:
    import influxdb_client
    from influxdb_client.client.write_api import SYNCHRONOUS
except ImportError:
    pass

from collections import deque
from typing import Optional
import gzip
import json
import threading

class ControlState(Enum):
    """Defines possible operational states for the EVSE controller.

    These states determine how the EVSE responds to power demand and grid conditions:

    DORMANT: No charging or discharging
    CHARGE: Charge at specified rate within min/max range
    DISCHARGE: Discharge at specified rate within min/max range
    LOAD_FOLLOW_CHARGE: Charge while following grid load, stop if load too low
    LOAD_FOLLOW_DISCHARGE: Discharge while following grid load, stop if load too low
    LOAD_FOLLOW_BIDIRECTIONAL: Bidirectional power flow following grid load
    PAUSE_UNTIL_DISCONNECT: Temporary pause state for safe cable removal
    FREERUN: EVSE operates independently without Modbus control
    """

    DORMANT = 0
    # The EVSE will charge the vehicle and follow the grid load between the ranges specified.
    # If the load moves out of range, target current will be set to the minimum or maximum as appropriate.
    CHARGE = 1
    # The EVSE will discharge the vehicle similar to the CHARGE state.
    DISCHARGE = 2
    # The EVSE will charge the vehicle and follow the grid load between the ranges specified.
    # If the load goes too high, target current will be set to the maximum.
    # If the load goes too low, charging will be stopped.
    LOAD_FOLLOW_CHARGE = 3
    # The EVSE will discharge the vehicle similar to the LOAD_FOLLOW_CHARGE state.
    LOAD_FOLLOW_DISCHARGE = 4
    # This is like a combination of LOAD_FOLLOW_CHARGE and LOAD_FOLLOW_DISCHARGE.
    # If the load goes too high in either direction, target current will be set to the maximum.
    # If the load goes too low in either direction, charging will be stopped.
    LOAD_FOLLOW_BIDIRECTIONAL = 5
    # New state for pause-to-remove functionality
    PAUSE_UNTIL_DISCONNECT = 6
    # New state for free run operation
    FREERUN = 7


class EvseController(PowerMonitorObserver):
    """Controls an EVSE (Electric Vehicle Supply Equipment) based on power monitoring data.

    This class manages the charging and discharging behavior of an EVSE by monitoring
    power consumption and following configured demand levels. It supports various control
    states including smart charging, load following, and bidirectional power flow.

    The controller respects both internal FREERUN state and external OCPP mode. When
    either is active, the controller will not send commands to the Wallbox to avoid
    interfering with external control systems.

    Args:
        tariffManager: Manager for electricity tariff rules and scheduling

    Attributes:
        pmon (PowerMonitorInterface): Primary power monitor for grid consumption
        pmon2 (PowerMonitorInterface): Secondary power monitor for additional consumption monitoring
        evse (EvseThreadInterface): The EVSE device being controlled
        state (ControlState): Current operational state of the controller
        homeDemandLevels (list): List of (min_power, max_power, target_current) tuples
        hysteresisWindow (int): Power window in Watts to prevent oscillation
        tariffManager: Manager for electricity tariff rules and scheduling
        batteryChargeLevel (int): Current battery charge level percentage
        evseCurrent (float): Current EVSE charging/discharging rate
        _ocpp_mode_active (bool): Whether the Wallbox is currently in OCPP mode (tracked via EventBus events)
    """

    def __init__(self, tariffManager):
        """Initialize the EVSE controller.

        Args:
            tariffManager: Manager for electricity tariff rules and scheduling
        """
        # Add MAX_HISTORY_POINTS constant
        self.MAX_HISTORY_POINTS = 300
        self.history_store = HistoryStore()
        self._address_save_lock = threading.Lock()
        # Set before the power-monitor threads start: they call update() and
        # calculateTargetCurrent() immediately, and an unset flag there raises
        # an AttributeError that kills the first sample.
        self._use_new_current_calculation = False

        # Initialize power monitors
        # Initialize primary Shelly
        self.pmon = PowerMonitorShelly(
            lambda: config.SHELLY_PRIMARY_URL,
            fallback=self._make_shelly_fallback("primary"),
            channel_scale_getter=lambda: (
                config.get_channel_power_scale("primary", 1),
                config.get_channel_power_scale("primary", 2),
            ),
        )
        debug(f"Initializing primary Shelly with URL: {config.SHELLY_PRIMARY_URL}")

        # Initialize secondary Shelly
        self.pmon2 = PowerMonitorShelly(
            lambda: config.SHELLY_SECONDARY_URL,
            fallback=self._make_shelly_fallback("secondary"),
            channel_scale_getter=lambda: (
                config.get_channel_power_scale("secondary", 1),
                config.get_channel_power_scale("secondary", 2),
            ),
        )
        debug(f"Initializing secondary Shelly with URL: {config.SHELLY_SECONDARY_URL}")

        # Initialize power tracking attributes
        self.gridpower = Power()
        self.auxpower = Power()

        # Get Wallbox instance using the factory method
        try:
            self.evse: EvseThreadInterface = EvseThreadInterface.get_instance()
        except Exception as e:
            error(f"Failed to initialize Wallbox: {e}")
            raise

        # Passive calibration data for the planner's battery model.  This
        # never changes a control decision; failures are contained inside the
        # recorder and leave the charger running normally.
        self.battery_telemetry = BatteryTelemetryRecorder()
        # Daily flat-file power log, written alongside InfluxDB when enabled.
        self.power_log = power_log

        # Publish the device's capability envelope before the power-monitor
        # threads (and therefore the control path) start using it.  The tariff
        # is built before this controller, so refresh it with the real limits.
        try:
            set_hardware_limits(self.evse.hardware_limits())
        except Exception as exc:
            warning(f"Could not read hardware limits: {exc}")

        def _apply_limits_to_tariff(_limits=None):
            refresh_limits = getattr(
                tariffManager, "refresh_hardware_limits", None
            )
            if callable(refresh_limits):
                try:
                    refresh_limits()
                except Exception as exc:
                    warning(
                        "Could not apply hardware limits to the tariff: "
                        f"{exc}"
                    )

        # The Wallbox reads its capability registers on the first successful
        # poll, after this constructor.  Subscribe so the planner picks up the
        # real current/power ceilings as soon as they are known.
        subscribe_limits(_apply_limits_to_tariff)
        _apply_limits_to_tariff()

        self.MIN_CURRENT = 3
        self.evseCurrent = 0
        self.minDischargeCurrent = 0
        self.maxDischargeCurrent = 0
        self.minChargeCurrent = 0
        self.maxChargeCurrent = 0
        self.minDischargeActivationPower = 0
        self.minChargeActivationPower = 0
        # Start/stop deadband for the 0 A <-> active decision.  A stopped
        # direction requires the tariff threshold plus this band before it
        # starts; once running, it continues until the normal threshold.
        self.startStopHysteresisEnabled = bool(
            config.WALLBOX_START_STOP_HYSTERESIS_ENABLED
        )
        self.startStopHysteresisA = float(
            config.WALLBOX_START_STOP_HYSTERESIS_A
        )
        # Bias parameters that will be used with the new calculation method
        self.chargeCurrentBias = 0.0
        self.dischargeCurrentBias = 0.0

        self.batteryChargeLevel = -1
        self.powerAtBatteryChargeLevel = None
        self.powerAtLastHalfHourlyLog = None
        self.nextHalfHourlyLog = 0
        self.state = ControlState.DORMANT
        self.hysteresisWindow = 50 # Default hysteresis in Watts
        self.lastTargetCurrent = 0 # The current setpoint current in the last iteration
        self.current_grid_power = Power()
        self.last_save_time = 0
        self.save_interval = 10  # Save every 10 seconds
        self.chargerState = EvseState.UNKNOWN
        # Home demand levels for targeting range 0W to 240W with startup at 720W demand
        # (to conserve power)
        levels = [(0, 720, 0)]
        for current in range(3, 32):
            start = current * 240
            end = start + 240
            levels.append((start, end, current))
        levels.append((7680, 99999, 32))
        self.setHomeDemandLevels(levels)
        # Initialize InfluxDB if enabled
        self.write_api = None
        if config.INFLUXDB_ENABLED:
            try:
                client = influxdb_client.InfluxDBClient(
                    url=config.INFLUXDB_URL,
                    token=config.INFLUXDB_TOKEN,
                    org=config.INFLUXDB_ORG
                )
                self.write_api = client.write_api(write_options=SYNCHRONOUS)
                # Add logging to verify bucket
                info(f"Writing to InfluxDB bucket: {config.INFLUXDB_BUCKET}")

            except Exception as e:
                error(f"Failed to initialize InfluxDB: {e}")

        # Initialize the persistent state
        self.persistent_state = {
            'last_soc': -1,
            'last_update_time': 0
        }

        # Single history deque for all data
        self.history = {
            "entries": deque(maxlen=self.MAX_HISTORY_POINTS),
            "channel_metadata": {}
        }
        self._update_channel_metadata()
        self.tariffManager = tariffManager
        self.history_file = config.HISTORY_FILE
        self.history_graph_file = self.history_file.with_name(
            "history_graph.json.gz"
        )
        self._load_graph_history()
        self._load_history()
        self.state_file = config.EVSE_STATE_FILE
        self._load_persistent_state()
        info("EvseController started")

        self.evse_power_model = SimpleEvseModel()  # Add this line
        self._shutdown_event = threading.Event()
        
        # Initialize OCPP state tracking
        # Check the actual OCPP status but fall back to False if it can't be determined
        self._ocpp_mode_active = False
        try:
            wallbox_api = WallboxAPIWithOCPP(
                config.WALLBOX_USERNAME,
                config.WALLBOX_PASSWORD
            )
            self._ocpp_mode_active = wallbox_api.is_ocpp_enabled(config.WALLBOX_SERIAL)
            info(f"Initial OCPP mode status checked: {'ACTIVE' if self._ocpp_mode_active else 'INACTIVE'}")
        except Exception as e:
            error(f"Could not determine initial OCPP status, assuming inactive: {e}")
            # OCPP remains False if credentials are incorrect or unavailable
            self._ocpp_mode_active = False
        
        # Flag to determine which current calculation method to use
        # True = use new method with configurable current limits and bias
        # False = use traditional method with predefined power ranges (default)
        self._use_new_current_calculation = False

        # Subscribe to OCPP state change events to keep internal state synchronized
        EventBus().subscribe(EventType.OCPP_ENABLED, self._handle_ocpp_enabled)
        EventBus().subscribe(EventType.OCPP_DISABLED, self._handle_ocpp_disabled)

        # Publish the configured meters before the first power sample, so a
        # report page opened straight after startup still knows the columns.
        try:
            from evse_controller.daily_report import configured_series, daily_log

            daily_log.configure(configured_series())
        except Exception as exc:
            warning(f"DAILY_REPORT: Could not configure series: {exc}")

        # Start the polling threads only after every attribute update() and
        # calculateTargetCurrent() use has been initialised.  Attaching before
        # starting guarantees the first poll cannot notify a half-built
        # controller (previously a fast Shelly failure could hit missing
        # attributes such as history and spam tracebacks during startup).
        self.thread = PowerMonitorPollingThread(
            self.pmon, offset=0.0, name="PrimaryMonitor"
        )
        self.thread.attach(self)
        self.thread.start()
        self.thread2 = PowerMonitorPollingThread(
            self.pmon2, offset=0.5, name="SecondaryMonitor"
        )
        self.thread2.attach(self)
        self.thread2.start()

    @property
    def use_new_current_calculation(self) -> bool:
        """Get whether the new current calculation method is enabled.
        
        Returns:
            bool: True if using new method with configurable parameters, 
                  False if using traditional power range method
        """
        return getattr(self, "_use_new_current_calculation", False)

    @use_new_current_calculation.setter
    def use_new_current_calculation(self, value: bool) -> None:
        """Set whether to use the new current calculation method.
        
        Args:
            value: True to use new method with configurable parameters,
                   False to use traditional power range method
        """
        if not isinstance(value, bool):
            raise TypeError("use_new_current_calculation must be a boolean value")
        
        self._use_new_current_calculation = value
        from evse_controller.utils.logging_config import info
        info(f"CONTROL: Set current calculation method to {'NEW' if value else 'TRADITIONAL'}")

    @staticmethod
    def _compute_wallbox_current(home_power, discharge_current_min, discharge_current_max, 
                                minimum_discharge_activation_power, discharge_current_bias,
                                charge_current_min, charge_current_max, 
                                minimum_charge_activation_power, charge_current_bias,
                                grid_voltage):
        """
        Calculate the desired Wallbox current setting based on home power and configured parameters.

        Args:
            home_power (float): Current home power consumption in watts (positive = importing, negative = exporting)
            discharge_current_min (float): Minimum discharge current in amps
            discharge_current_max (float): Maximum discharge current in amps
            minimum_discharge_activation_power (float): Minimum power threshold to activate discharge (positive value in watts). A negative value means unconditional discharge at the minimum floor, even while exporting.
            discharge_current_bias (float): Bias adjustment for discharge current (-1.0 to 1.0, where -0.5, 0, 0.5 represent the strategies)
            charge_current_min (float): Minimum charge current in amps
            charge_current_max (float): Maximum charge current in amps
            minimum_charge_activation_power (float): Minimum power threshold to activate charging (positive value in watts)
            charge_current_bias (float): Bias adjustment for charge current (-1.0 to 1.0, where -0.5, 0, 0.5 represent the strategies)
            grid_voltage (float): Grid voltage in volts

        Returns:
            float: Desired Wallbox current in amps (negative for discharge, positive for charge)
        """
        # Ensure min values are not greater than max values
        discharge_current_min = min(discharge_current_min, discharge_current_max)
        charge_current_min = min(charge_current_min, charge_current_max)
        
        # A negative discharge activation threshold is an unconditional
        # floor-plus-follow request (hybrid floor arcs): always discharge at
        # least the minimum floor, even while solar is exporting.  Only
        # positive house import raises the current above the floor, so solar
        # activity cannot turn this into a charge command.
        if minimum_discharge_activation_power < 0:
            house_import = max(0.0, float(home_power))
            base_current = house_import / grid_voltage
            biased_current = base_current + discharge_current_bias
            result = max(
                discharge_current_min,
                min(biased_current, discharge_current_max),
            )
            return -result

        # Determine if we need to discharge or charge based on home power
        if home_power > 0:  # Importing from grid - consider discharging
            # Determine if power exceeds discharge activation threshold
            if home_power >= minimum_discharge_activation_power:
                # Calculate base discharge current directly from power: I = P / V
                # This is a direct conversion to counteract the grid import
                base_current = home_power / grid_voltage
                
                # Apply bias to adjust the discharge current
                biased_current = base_current + discharge_current_bias
                
                # Clamp to valid range, ensuring minimum discharge current is met if appropriate
                result = max(discharge_current_min, min(biased_current, discharge_current_max))
                return -result  # Negative for discharge
            else:
                # Not enough import to warrant discharge
                return 0
                
        elif home_power < 0:  # Exporting to grid - consider charging
            exported_power = abs(home_power)  # Convert to positive value

            # Determine if exported power exceeds charge activation threshold
            if exported_power >= minimum_charge_activation_power:
                # Calculate base charge current directly from power: I = P / V
                # This is a direct conversion to utilize the exported power
                base_current = exported_power / grid_voltage
                
                # Apply bias to adjust the charge current
                biased_current = base_current + charge_current_bias
                
                # Clamp to valid range
                result = max(charge_current_min, min(biased_current, charge_current_max))
                return result  # Positive for charge
            else:
                # Not enough exported power to warrant charging
                return 0
        else:  # home_power == 0 exactly
            # When home power is exactly zero, use biases to determine if we should charge or discharge slightly
            if discharge_current_bias > 0.1:  # Threshold to prevent oscillation
                base_current = discharge_current_min
                biased_current = base_current + discharge_current_bias
                result = max(discharge_current_min, min(biased_current, discharge_current_max))
                return -result
            elif charge_current_bias > 0.1:  # Threshold to prevent oscillation
                base_current = charge_current_min
                biased_current = base_current + charge_current_bias
                result = max(charge_current_min, min(biased_current, charge_current_max))
                return result
            else:
                return 0  # Zero if neither bias is strong enough

    def _update_channel_metadata(self):
        """Update the channel metadata in the history dictionary.
        This method can be called whenever config changes in the future.
        """
        self.history["channel_metadata"] = {
            "channels": {
                "primary": {
                    "channel1": {
                        "name": config.get_channel_name("primary", 1),
                        "abbreviation": config.get_channel_abbreviation("primary", 1),
                        "in_use": config.is_channel_in_use("primary", 1)
                    },
                    "channel2": {
                        "name": config.get_channel_name("primary", 2),
                        "abbreviation": config.get_channel_abbreviation("primary", 2),
                        "in_use": config.is_channel_in_use("primary", 2)
                    }
                },
                "secondary": {
                    "channel1": {
                        "name": config.get_channel_name("secondary", 1),
                        "abbreviation": config.get_channel_abbreviation("secondary", 1),
                        "in_use": config.is_channel_in_use("secondary", 1)
                    },
                    "channel2": {
                        "name": config.get_channel_name("secondary", 2),
                        "abbreviation": config.get_channel_abbreviation("secondary", 2),
                        "in_use": config.is_channel_in_use("secondary", 2)
                    }
                }
            },
            "roles": {
                "grid": {
                    "device": config.SHELLY_GRID_DEVICE,
                    "channel": config.SHELLY_GRID_CHANNEL
                }
            }
        }

        # Add EVSE role if configured
        if config.SHELLY_EVSE_DEVICE and config.SHELLY_EVSE_CHANNEL:
            self.history["channel_metadata"]["roles"]["evse"] = {
                "device": config.SHELLY_EVSE_DEVICE,
                "channel": config.SHELLY_EVSE_CHANNEL
            }

    def _save_history(self):
        """Save historical data to file if 10 seconds have passed since last save."""
        current_time = time.time()
        if current_time - self.last_save_time < self.save_interval:
            return

        try:
            # Only save the entries, not the metadata (which can be regenerated)
            data = {
                "entries": list(self.history["entries"])
            }

            self.history_file.write_text(json.dumps(data))
            self.last_save_time = current_time
            debug("Historical data saved successfully")
        except Exception as e:
            error(f"Failed to save historical data: {e}")

    def _load_history(self):
        """Load historical data from file if it exists."""
        if self.history_file.exists():
            try:
                data = json.loads(self.history_file.read_text())

                if "entries" not in data:
                    raise ValueError("Invalid history file format")

                # Initialize the history dictionary structure
                self.history = {
                    "entries": deque(data["entries"], maxlen=self.MAX_HISTORY_POINTS),
                    "channel_metadata": {}
                }

                # Seed the multi-resolution store from the saved short history.
                store = getattr(self, "history_store", None)
                if store is not None:
                    for entry in self.history["entries"]:
                        timestamp = entry.get("timestamp")
                        channels = entry.get("channels")
                        if timestamp is not None and isinstance(channels, dict):
                            store.record(timestamp, channels)

                # Update the metadata (will be overwritten anyway)
                self._update_channel_metadata()

                info("Historical data loaded successfully")
            except Exception as e:
                warning(f"Failed to load historical data: {e}")
                # Initialize with empty structure if loading fails
                self.history = {
                    "entries": deque(maxlen=self.MAX_HISTORY_POINTS),
                    "channel_metadata": {}
                }
                self._update_channel_metadata()

    def _save_graph_history(self):
        """Persist the multi-resolution graph history on shutdown."""
        store = getattr(self, "history_store", None)
        path = getattr(self, "history_graph_file", None)
        if store is None or path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            with gzip.open(temporary, "wt", encoding="utf-8") as handle:
                json.dump(
                    store.snapshot(),
                    handle,
                    default=str,
                    separators=(",", ":"),
                )
            temporary.replace(path)
            debug("Graph history saved successfully")
        except Exception as e:
            error(f"Failed to save graph history: {e}")

    def _load_graph_history(self):
        """Restore the multi-resolution graph history after a restart."""
        store = getattr(self, "history_store", None)
        path = getattr(self, "history_graph_file", None)
        if store is None or path is None or not path.exists():
            return
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                snapshot = json.load(handle)
            store.restore(snapshot)
            info("Graph history loaded successfully")
        except Exception as e:
            warning(f"Failed to load graph history: {e}")

    def setHysteresisWindow(self, window):
        """
        Set the hysteresis window for power transitions.
        :param window: Hysteresis window in watts.
        """
        self.hysteresisWindow = window
        info(f"CONTROL Setting hysteresis window to {self.hysteresisWindow} W")

    def setHomeDemandLevels(self, levels):
        """Set power demand levels that determine charging behavior.

        Args:
            levels (list): List of tuples (min_power, max_power, target_current) where:
                - min_power (int): Minimum grid power demand in Watts
                - max_power (int): Maximum grid power demand in Watts
                - target_current (int): Target EVSE current in Amps for this range
        """
        newLevels = sorted(levels, key=lambda x: x[0])
        try:
            if self.homeDemandLevels != newLevels:
                self.homeDemandLevels = newLevels
                info(f"CONTROL Setting home demand levels: {self.homeDemandLevels}")
        except:
            self.homeDemandLevels = newLevels
            info(f"CONTROL Setting home demand levels: {self.homeDemandLevels}")

    def _start_stop_hysteresis_w(self, power) -> float:
        """Power deadband added to a stopped direction's start threshold.

        The band is defined in amps and converted with the measured grid
        voltage, so it follows the same current scale as the activation
        thresholds.  It is only applied to the 0 A -> active decision; an
        already-running direction stops at the unmodified tariff threshold.
        """
        if not bool(getattr(self, "startStopHysteresisEnabled", True)):
            return 0.0
        try:
            amps = max(
                0.0, float(getattr(self, "startStopHysteresisA", 0.0))
            )
        except (TypeError, ValueError):
            amps = 0.0
        if amps <= 0.0:
            return 0.0
        try:
            voltage = float(getattr(power, "voltage", 0.0) or 0.0)
        except (TypeError, ValueError):
            voltage = 0.0
        if voltage <= 0.0:
            voltage = float(config.WALLBOX_NOMINAL_VOLTAGE)
        return amps * voltage

    def calculateTargetCurrent(self, power: Power):
        """Calculate target EVSE current based on home power demand.

        Uses hysteresis to prevent oscillation when power demand is near level boundaries.

        Args:
            power (Power): Current power readings from monitors

        Returns:
            int: Target current in Amps for the EVSE
        """
        if self.use_new_current_calculation:
            # Use the new method with configurable parameters
            homeWatts = power.getHomeWatts()
            hysteresis_w = self._start_stop_hysteresis_w(power)
            discharge_activation_w = float(self.minDischargeActivationPower)
            charge_activation_w = float(self.minChargeActivationPower)
            last_current = self.lastTargetCurrent or 0.0
            if last_current >= 0:
                # Not already discharging: require more house import before
                # starting.  Once running, the unmodified tariff threshold
                # decides when it stops.  Non-zero current selection is
                # unchanged.
                discharge_activation_w += hysteresis_w
            if last_current <= 0:
                # Not already charging: require more solar surplus before
                # starting.  The signed house power is negative for export,
                # so raising the magnitude threshold moves the start point
                # the opposite way in signed power.  Once charging, the
                # unmodified threshold decides when it stops.
                charge_activation_w += hysteresis_w

            # Calculate the desired current using the new method
            # For this, we can use parameters like min/max discharge/charge currents and biases
            # These would come from the tariff or configuration
            desiredEvseCurrent = round(self._compute_wallbox_current(
                home_power=homeWatts,
                discharge_current_min=self.minDischargeCurrent, 
                discharge_current_max=self.maxDischargeCurrent,
                minimum_discharge_activation_power=discharge_activation_w,
                discharge_current_bias=self.dischargeCurrentBias,
                charge_current_min=self.minChargeCurrent, 
                charge_current_max=self.maxChargeCurrent,
                minimum_charge_activation_power=charge_activation_w,
                charge_current_bias=self.chargeCurrentBias,  # Bias from instance
                grid_voltage=power.voltage
            ))
        else:
            # Use the traditional method based on power demand levels
            homeWatts = power.getHomeWatts()
            desiredEvseCurrent = self.lastTargetCurrent  # Default to last current

            # Determine desired current based on home power draw with hysteresis
            for min_power, max_power, target_current in self.homeDemandLevels:
                if min_power - self.hysteresisWindow <= homeWatts < max_power + self.hysteresisWindow:
                    if (homeWatts < min_power or homeWatts > max_power) and target_current != self.lastTargetCurrent:
                        continue  # Stay within hysteresis window
                    desiredEvseCurrent = -target_current
                    break
                if min_power - self.hysteresisWindow <= -homeWatts < max_power + self.hysteresisWindow:
                    if (-homeWatts < min_power or -homeWatts > max_power) and target_current != self.lastTargetCurrent:
                        continue  # Stay within hysteresis window
                    desiredEvseCurrent = target_current
                    break

        # Apply control state logic to both methods' results - this ensures that
        # state-dependent current limits and inhibitions are applied regardless of calculation method
        match self.state:
            case ControlState.LOAD_FOLLOW_CHARGE:
                if (desiredEvseCurrent < self.minChargeCurrent):
                    desiredEvseCurrent = 0
                elif (desiredEvseCurrent > self.maxChargeCurrent):
                    desiredEvseCurrent = self.maxChargeCurrent
            case ControlState.LOAD_FOLLOW_DISCHARGE:
                if (-desiredEvseCurrent < self.minDischargeCurrent):
                    desiredEvseCurrent = 0
                elif (-desiredEvseCurrent > self.maxDischargeCurrent):
                    desiredEvseCurrent = -self.maxDischargeCurrent
            case ControlState.LOAD_FOLLOW_BIDIRECTIONAL:
                if (-self.minDischargeCurrent < desiredEvseCurrent < self.minChargeCurrent):
                    desiredEvseCurrent = 0
                elif (-desiredEvseCurrent > self.maxDischargeCurrent):
                    desiredEvseCurrent = -self.maxDischargeCurrent
                elif (desiredEvseCurrent > self.maxChargeCurrent):
                    desiredEvseCurrent = self.maxChargeCurrent
            case ControlState.CHARGE:
                if (desiredEvseCurrent < self.minChargeCurrent):
                    desiredEvseCurrent = self.minChargeCurrent
                elif (desiredEvseCurrent > self.maxChargeCurrent):
                    desiredEvseCurrent = self.maxChargeCurrent
            case ControlState.DISCHARGE:
                if (-desiredEvseCurrent < self.minDischargeCurrent):
                    desiredEvseCurrent = -self.minDischargeCurrent
                elif (-desiredEvseCurrent > self.maxDischargeCurrent):
                    desiredEvseCurrent = -self.maxDischargeCurrent
            case ControlState.DORMANT:
                desiredEvseCurrent = 0

        self.lastTargetCurrent = desiredEvseCurrent  # Update last current level with final value
        return desiredEvseCurrent

    def _is_valid_soc(self, soc):
        """
        Validate SoC reading.
        Returns True if the SoC reading is valid (between 5% and 100% inclusive).
        """
        return 5 <= soc <= 100

    def _load_persistent_state(self):
        """Load persistent state data from file if it exists."""
        default_state = {
            "last_known_soc": -1,
            "last_soc_timestamp": 0,
            "last_power_state": {
                "ch1Watts": 0,
                "ch2Watts": 0,
                "posEnergyJoulesCh0": 0,
                "negEnergyJoulesCh0": 0,
                "posEnergyJoulesCh1": 0,
                "negEnergyJoulesCh1": 0,
                "unixtime": 0
            }
        }

        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text())
                self.persistent_state = default_state | data
                info("Persistent state loaded successfully")

                # Restore relevant state with validation
                loaded_soc = self.persistent_state["last_known_soc"]
                self.batteryChargeLevel = loaded_soc if self._is_valid_soc(loaded_soc) else -1
                info(f"Restored battery charge level: {self.batteryChargeLevel}%")

                # Restore last power state
                last_power = self.persistent_state["last_power_state"]
                self.powerAtLastHalfHourlyLog = Power(
                    ch1Watts=last_power["ch1Watts"],
                    ch2Watts=last_power["ch2Watts"],
                    posEnergyJoulesCh0=last_power["posEnergyJoulesCh0"],
                    negEnergyJoulesCh0=last_power["negEnergyJoulesCh0"],
                    posEnergyJoulesCh1=last_power["posEnergyJoulesCh1"],
                    negEnergyJoulesCh1=last_power["negEnergyJoulesCh1"],
                    unixtime=last_power["unixtime"]
                )
            except Exception as e:
                warning(f"Failed to load persistent state: {e}")
                self.persistent_state = default_state
                self.batteryChargeLevel = -1
        else:
            self.persistent_state = default_state
            self.batteryChargeLevel = -1

    def _save_persistent_state(self):
        """Save persistent state to file."""
        try:
            if self.powerAtLastHalfHourlyLog:
                power_state = {
                    "ch1Watts": self.powerAtLastHalfHourlyLog.ch1Watts,
                    "ch2Watts": self.powerAtLastHalfHourlyLog.ch2Watts,
                    "posEnergyJoulesCh0": self.powerAtLastHalfHourlyLog.posEnergyJoulesCh0,
                    "negEnergyJoulesCh0": self.powerAtLastHalfHourlyLog.negEnergyJoulesCh0,
                    "posEnergyJoulesCh1": self.powerAtLastHalfHourlyLog.posEnergyJoulesCh1,
                    "negEnergyJoulesCh1": self.powerAtLastHalfHourlyLog.negEnergyJoulesCh1,
                    "unixtime": self.powerAtLastHalfHourlyLog.unixtime
                }
            else:
                power_state = self.persistent_state["last_power_state"]

            # Only update SoC if we have a valid reading
            if self._is_valid_soc(self.batteryChargeLevel):
                self.persistent_state.update({
                    "last_known_soc": self.batteryChargeLevel,
                    "last_soc_timestamp": time.time(),
                })

            self.persistent_state["last_power_state"] = power_state

            self.state_file.write_text(json.dumps(self.persistent_state))
            #debug(f"Saved persistent state with SoC: {self.batteryChargeLevel}%")
        except Exception as e:
            error(f"Failed to save persistent state: {e}")

    def _model_soc_percent(self):
        """Return the active tariff's continuous model SoC, if available."""
        try:
            manager = getattr(self, "tariffManager", None)
            tariff = manager.get_tariff() if manager is not None else None
            estimator = getattr(tariff, "_soc_estimator", None)
            if estimator is None:
                return None
            value = float(estimator.soc_percent)
            if not math.isfinite(value):
                return None
            return max(0.0, min(100.0, value))
        except Exception:
            return None

    def _build_power_log_message(self, power, evse_power=0, desired_evse_current=0, primary_power=None, secondary_power=None):
        """
        Build a log message with power values from all channels.

        Args:
            power: The Power object from the monitor
            evse_power: The calculated EVSE power (used if no EVSE channel is configured)
            desired_evse_current: The desired EVSE current
            primary_power: The Power object from the primary monitor (optional)
            secondary_power: The Power object from the secondary monitor (optional)

        Returns:
            A formatted log message string
        """
        # Get the grid power from the configured channel
        grid_device = config.SHELLY_GRID_DEVICE
        grid_channel = config.SHELLY_GRID_CHANNEL

        # Use instantaneous values if available
        if grid_device == "primary" and primary_power is not None:
            grid_power = round(primary_power.ch1Watts if grid_channel == 1 else primary_power.ch2Watts)
        elif grid_device == "secondary" and secondary_power is not None:
            grid_power = round(secondary_power.ch1Watts if grid_channel == 1 else secondary_power.ch2Watts)
        else:
            # Fallback
            grid_power = 0
            debug(f"No grid power data available for {grid_device}.{grid_channel}")

        # Get EVSE power
        evse_power_value = 0
        if config.SHELLY_EVSE_DEVICE and config.SHELLY_EVSE_CHANNEL:
            evse_device = config.SHELLY_EVSE_DEVICE
            evse_channel = config.SHELLY_EVSE_CHANNEL

            # Use instantaneous values if available
            if evse_device == "primary" and primary_power is not None:
                evse_power_value = round(primary_power.ch1Watts if evse_channel == 1 else primary_power.ch2Watts)
            elif evse_device == "secondary" and secondary_power is not None:
                evse_power_value = round(secondary_power.ch1Watts if evse_channel == 1 else secondary_power.ch2Watts)
            else:
                # Fallback
                evse_power_value = round(evse_power)
                debug(f"No EVSE power data available for {evse_device}.{evse_channel}, using calculated value: {evse_power_value}")
        else:
            evse_power_value = round(evse_power)

        # Collect all channel powers, abbreviations and names for logging
        channel_powers = {}
        channel_names = {}
        total_non_grid_power = 0

        # Process all channels
        for device in ["primary", "secondary"]:
            device_power = primary_power if device == "primary" else secondary_power

            for ch_num in [1, 2]:

                # Skip the grid channel
                if device == grid_device and ch_num == grid_channel:
                    continue

                # Skip channels that are not in use
                if not config.is_channel_in_use(device, ch_num):
                    continue

                # Get the channel power
                channel_power = None

                # Use instantaneous values if available
                if device_power is not None:
                    channel_power = round(device_power.ch1Watts if ch_num == 1 else device_power.ch2Watts)

                if channel_power is not None:
                    # Get the channel abbreviation
                    abbr = config.get_channel_abbreviation(device, ch_num)
                    name = config.get_channel_name(device, ch_num)

                    # Store for logging
                    channel_powers[abbr] = channel_power
                    channel_names[abbr] = name

                    # Add to total non-grid power
                    total_non_grid_power += channel_power

        # Calculate home power
        home_power = round(grid_power - total_non_grid_power)

        # Add grid power to channel_powers
        grid_abbr = config.get_channel_abbreviation(grid_device, grid_channel)
        grid_name = config.get_channel_name(grid_device, grid_channel)
        channel_powers[grid_abbr] = grid_power
        channel_names[grid_abbr] = grid_name

        # Build the log message
        log_msg = f"STATE Home:{home_power}"
        log_state = {}
        log_state["home_power_W"] = home_power

        # Add EVSE power if configured
        if config.SHELLY_EVSE_DEVICE and config.SHELLY_EVSE_CHANNEL:
            evse_abbr = config.get_channel_abbreviation(config.SHELLY_EVSE_DEVICE, config.SHELLY_EVSE_CHANNEL)
            log_msg += f" {evse_abbr}:{evse_power_value}"
            evse_name = config.get_channel_name(config.SHELLY_EVSE_DEVICE, config.SHELLY_EVSE_CHANNEL).lower()
            log_state[f"{evse_name}_power_W"] = evse_power_value

        # Add all other channels
        for abbr, power_value in channel_powers.items():
            # Skip EVSE as it's already added
            if config.SHELLY_EVSE_DEVICE and config.SHELLY_EVSE_CHANNEL:
                evse_abbr = config.get_channel_abbreviation(config.SHELLY_EVSE_DEVICE, config.SHELLY_EVSE_CHANNEL)
                if abbr == evse_abbr:
                    continue

            log_msg += f" {abbr}:{power_value}"
            name = channel_names[abbr].lower()
            log_state[f"{name}_power_W"] = power_value

        # Add the rest of the log message
        # Round the SoC to the nearest integer
        rounded_soc = round(power.soc)
        if (rounded_soc >= 5):
            log_state["soc_pct"] = rounded_soc
        log_state["ac_voltage_V"] = round(power.voltage)
        log_state["target_A"] = desired_evse_current
        log_state["setpoint_A"] = self.evseCurrent
        log_msg += f" V:{power.voltage}; I(evse):{self.evseCurrent} I(target):{desired_evse_current} C%:{rounded_soc} "
        model_soc = self._model_soc_percent()
        if model_soc is not None:
            log_state["model_soc_pct"] = round(model_soc, 1)
            log_msg += f"Model%:{model_soc:.1f} "

        return log_msg, log_state

    def get_transition_status(self):
        """The most recent OCPP/restart transition and its age.

        This is separate from the Wallbox State label: the state row may have
        returned to Disconnected or another valid state while the user still
        wants to see how long the last transition has been running.
        """
        candidates = []

        restart = getattr(self.evse, "last_transition_status", None)
        if callable(restart):
            try:
                status = restart()
            except Exception as exc:
                debug(f"Could not read Wallbox transition history: {exc}")
                status = None
            if status:
                candidates.append(status)

        try:
            from evse_controller.drivers.evse.ocpp_manager import ocpp_manager

            status = ocpp_manager.last_transition_status()
        except Exception as exc:
            debug(f"Could not read OCPP transition history: {exc}")
            status = None
        if status:
            candidates.append(status)

        if not candidates:
            return None
        latest = max(
            candidates, key=lambda item: item.get("started_at", 0.0)
        )
        return {
            "label": latest.get("label") or "Transition",
            "started_at": latest.get("started_at"),
            "elapsed_seconds": round(
                float(latest.get("elapsed_seconds", 0.0)), 1
            ),
            "active": bool(latest.get("active")),
            "source": latest.get("source", ""),
        }

    def get_wallbox_standby_status(self):
        """Dashboard caution status for unexpected Wallbox standby recovery."""
        getter = getattr(self.evse, "standby_recovery_status", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception as exc:
            debug(f"Could not read Wallbox standby recovery status: {exc}")
            return None

    def get_wallbox_state_label(self) -> str:
        """The Wallbox State row, with timed switch/reboot labels.

        A reset takes priority because it explains why the charger is
        unreachable.  An OCPP switch otherwise masks DISCONNECTED/ERROR for
        the minute or so the charger needs to apply it.
        """
        restart = getattr(self.evse, "restart_status", None)
        if callable(restart):
            try:
                status = restart()
            except Exception as exc:
                debug(f"Could not read Wallbox restart status: {exc}")
                status = None
            if status is not None:
                label, elapsed = status
                return f"{label} ({max(0, int(elapsed))}s)"

        try:
            from evse_controller.drivers.evse.ocpp_manager import ocpp_manager

            status = ocpp_manager.transition_status()
        except Exception as exc:
            debug(f"Could not read OCPP transition status: {exc}")
            status = None
        if status is not None:
            label, elapsed = status
            return f"{label} ({max(0, int(elapsed))}s)"

        return self.chargerState.name if self.chargerState else "UNKNOWN"

    def _build_measurements_data(self, power, evse_power=0, desired_evse_current=0, primary_power=None, secondary_power=None):
        """
        Build a structured data object with power values from all channels.

        Args:
            power: The Power object from the monitor
            evse_power: The calculated EVSE power (used if no EVSE channel is configured)
            desired_evse_current: The desired EVSE current
            primary_power: The Power object from the primary monitor (optional)
            secondary_power: The Power object from the secondary monitor (optional)

        Returns:
            A dictionary containing the structured measurement data
        """
        # Get the grid power from the configured channel
        grid_device = config.SHELLY_GRID_DEVICE
        grid_channel = config.SHELLY_GRID_CHANNEL

        # Use instantaneous values if available
        if (
            grid_device == "primary"
            and primary_power is not None
            and self._device_configured("primary")
        ):
            grid_power = round(primary_power.ch1Watts if grid_channel == 1 else primary_power.ch2Watts)
        elif (
            grid_device == "secondary"
            and secondary_power is not None
            and self._device_configured("secondary")
        ):
            grid_power = round(secondary_power.ch1Watts if grid_channel == 1 else secondary_power.ch2Watts)
        else:
            # Fallback
            grid_power = 0
            debug(f"No grid power data available for {grid_device}.{grid_channel}")

        # Get EVSE power
        evse_power_value = 0
        if config.SHELLY_EVSE_DEVICE and config.SHELLY_EVSE_CHANNEL:
            evse_device = config.SHELLY_EVSE_DEVICE
            evse_channel = config.SHELLY_EVSE_CHANNEL

            # Use instantaneous values if available
            if (
                evse_device == "primary"
                and primary_power is not None
                and self._device_configured("primary")
            ):
                evse_power_value = round(primary_power.ch1Watts if evse_channel == 1 else primary_power.ch2Watts)
            elif (
                evse_device == "secondary"
                and secondary_power is not None
                and self._device_configured("secondary")
            ):
                evse_power_value = round(secondary_power.ch1Watts if evse_channel == 1 else secondary_power.ch2Watts)
            else:
                # Fallback
                evse_power_value = round(evse_power)
                debug(f"No EVSE power data available for {evse_device}.{evse_channel}, using calculated value: {evse_power_value}")
        else:
            evse_power_value = round(evse_power)

        # Collect all channel powers and abbreviations for measurements
        channel_powers = {}
        total_non_grid_power = 0

        # Process all channels
        for device in ["primary", "secondary"]:
            if not self._device_configured(device):
                continue
            device_power = primary_power if device == "primary" else secondary_power

            for ch_num in [1, 2]:

                # Skip the grid channel
                if device == grid_device and ch_num == grid_channel:
                    continue

                # Skip channels that are not in use
                if not config.is_channel_in_use(device, ch_num):
                    continue

                # Get the channel power
                channel_power = None

                # Use instantaneous values if available
                if device_power is not None:
                    channel_power = round(device_power.ch1Watts if ch_num == 1 else device_power.ch2Watts)

                if channel_power is not None:
                    # Get the channel abbreviation
                    abbr = config.get_channel_abbreviation(device, ch_num)

                    # Store for measurements
                    channel_powers[abbr] = channel_power

                    # Add to total non-grid power
                    total_non_grid_power += channel_power

        # Calculate home power
        home_power = round(grid_power - total_non_grid_power)

        # Add grid power to channel_powers
        grid_abbr = config.get_channel_abbreviation(grid_device, grid_channel)
        channel_powers[grid_abbr] = grid_power

        # Build the structured measurements data
        measurements_data = {
            "timestamp": time.time(),
            "home_power": home_power,
            "evse_power": evse_power_value if config.SHELLY_EVSE_DEVICE and config.SHELLY_EVSE_CHANNEL else None,
            "grid_power": grid_power,
            "channel_powers": channel_powers,
            "voltage": power.voltage,
            "evse_current": self.evseCurrent,
            "target_current": desired_evse_current,
            "soc": round(power.soc) if power.soc is not None else -1,
            "charger_state": self.get_wallbox_state_label()
        }

        # Add EVSE power separately if configured
        if config.SHELLY_EVSE_DEVICE and config.SHELLY_EVSE_CHANNEL:
            evse_abbr = config.get_channel_abbreviation(config.SHELLY_EVSE_DEVICE, config.SHELLY_EVSE_CHANNEL)
            measurements_data["inverter_power"] = evse_power_value
            measurements_data["channel_powers"][evse_abbr] = evse_power_value

        # Add Wallbox efficiency monitoring data
        evse_state = self.evse.get_state()
        measurements_data["wallbox"] = {
            "ac_power": evse_state.ac_power,
            "ac_voltage": evse_state.ac_voltage,
            "ac_current": evse_state.ac_current,
            "dc_voltage": evse_state.dc_voltage,
            "dc_current": evse_state.dc_current,
            "dc_power": evse_state.dc_voltage * evse_state.dc_current,
            "efficiency": evse_state.efficiency
        }

        return measurements_data

    def _format_influxdb_field_name(self, channel_name: str) -> str:
        """Format a channel name for use as an InfluxDB field name.
        
        Converts to lowercase and replaces spaces with underscores to ensure
        compatibility with InfluxDB.
        
        Args:
            channel_name: The raw channel name from config
            
        Returns:
            A formatted string safe for use as an InfluxDB field name
        """
        return channel_name.lower().replace(' ', '_')

    def _power_log_fields(
        self,
        power,
        desired_evse_current,
        primary_power,
        secondary_power,
        evse_state,
    ) -> dict:
        """All fields currently stored in the InfluxDB ``measurement`` point.

        Shared by the daily flat-file log and InfluxDB so the two sinks cannot
        drift while they run in parallel.
        """
        ac_power = evse_state.ac_power
        ac_voltage = evse_state.ac_voltage
        ac_current = evse_state.ac_current
        dc_voltage = evse_state.dc_voltage
        dc_current = evse_state.dc_current
        dc_power = dc_voltage * dc_current
        efficiency = evse_state.efficiency
        fields = {
            "voltage": float(power.voltage),
            "evseTargetCurrent": self.evseCurrent,
            # The InfluxDB schema stores this field as float.  Commanded
            # currents are integer-valued but must keep the established type
            # or InfluxDB rejects the whole point with a 422 conflict.
            "evseDesiredCurrent": float(desired_evse_current),
            "batteryChargeLevel": evse_state.battery_level,
            "ac_power": float(ac_power),
            "ac_voltage": float(ac_voltage),
            "ac_current": float(ac_current),
            "dc_voltage": float(dc_voltage),
            "dc_current": float(dc_current),
            "dc_power": float(dc_power),
            "efficiency": float(efficiency),
        }
        for device, monitor_power in (
            ("primary", primary_power),
            ("secondary", secondary_power),
        ):
            if not monitor_power or not self._device_configured(device):
                continue
            for channel in (1, 2):
                if not config.is_channel_in_use(device, channel):
                    continue
                name = self._format_influxdb_field_name(
                    config.get_channel_name(device, channel)
                )
                fields[name] = float(
                    getattr(monitor_power, f"ch{channel}Watts")
                )
                fields[f"{name}_pf"] = float(
                    getattr(monitor_power, f"ch{channel}Pf")
                )
        return fields

    @staticmethod
    def _device_configured(device: str) -> bool:
        """True when a Shelly device has a configured address."""
        if device == "primary":
            if not hasattr(config, "SHELLY_PRIMARY_URL"):
                return True
            url = config.SHELLY_PRIMARY_URL
        elif device == "secondary":
            if not hasattr(config, "SHELLY_SECONDARY_URL"):
                return True
            url = config.SHELLY_SECONDARY_URL
        else:
            return False
        return bool(str(url or "").strip())

    @staticmethod
    def _channel_watts(power: Power, channel) -> float:
        """Read the configured channel from a Shelly reading."""
        return power.ch1Watts if channel == 1 else power.ch2Watts

    def _shelly_address(self, slot: str) -> DeviceAddress:
        if slot == "primary":
            return DeviceAddress(
                "shelly",
                ip=config.SHELLY_PRIMARY_IP,
                hostname=config.SHELLY_PRIMARY_HOSTNAME,
                identity=config.SHELLY_PRIMARY_IDENTITY,
                prefer_ip=config.SHELLY_PRIMARY_PREFER_IP,
            )
        return DeviceAddress(
            "shelly",
            ip=config.SHELLY_SECONDARY_IP,
            hostname=config.SHELLY_SECONDARY_HOSTNAME,
            identity=config.SHELLY_SECONDARY_IDENTITY,
            prefer_ip=config.SHELLY_SECONDARY_PREFER_IP,
        )

    def _make_shelly_fallback(self, slot: str):
        """Build the verified hostname fallback used by a Shelly poller."""

        def fallback():
            import requests

            address = self._shelly_address(slot)
            if not address.hostname:
                return None
            for candidate in address.fallback_candidates():
                if candidate == address.ip:
                    continue
                try:
                    response = requests.get(
                        f"http://{candidate}/status", timeout=2
                    )
                    response.raise_for_status()
                    payload = response.json()
                except Exception as exc:
                    debug(
                        f"SHELLY fallback {slot}: {candidate} did not respond: "
                        f"{exc}"
                    )
                    continue
                mac = payload.get("mac") if isinstance(payload, dict) else None
                if not mac:
                    warning(
                        f"SHELLY fallback {slot}: {candidate} returned no MAC; "
                        "refusing to adopt it"
                    )
                    continue
                ok, identity = verify_identity("shelly", address, mac)
                if not ok:
                    warning(
                        f"SHELLY fallback {slot}: rejected {candidate}: "
                        f"{identity}"
                    )
                    continue
                with self._address_save_lock:
                    setattr(
                        config, f"SHELLY_{slot.upper()}_IP", candidate
                    )
                    if identity:
                        setattr(
                            config,
                            f"SHELLY_{slot.upper()}_IDENTITY",
                            identity,
                        )
                    config.save()
                info(
                    f"SHELLY fallback {slot}: switched to {candidate} "
                    f"after hostname resolution"
                )
                return candidate
            return None

        return fallback

    def _resolve_evse_watts(self, grid_power: Power) -> float:
        """EVSE AC power from the configured channel, or the power model.

        The EVSE is not tied to channel 2 of the grid device: it may be on
        either channel of either Shelly, or not monitored at all.  When it is
        monitored on the other device, ``auxpower`` holds that device's most
        recent reading.
        """
        device = config.SHELLY_EVSE_DEVICE
        channel = config.SHELLY_EVSE_CHANNEL
        if not device or channel not in (1, 2):
            self.evse_power_model.set_voltage(grid_power.voltage)
            return self.evse_power_model.get_power()

        if device == config.SHELLY_GRID_DEVICE:
            return self._channel_watts(grid_power, channel)

        aux_power = getattr(self, "auxpower", None)
        if aux_power is None:
            return 0.0
        return self._channel_watts(aux_power, channel)

    @staticmethod
    def _normalised_power(
        grid_w: float, evse_w: float, source: Power
    ) -> Power:
        """Return a ch1 = grid, ch2 = EVSE view of *source*.

        ``Power.getHomeWatts()`` and the tariff ledgers both assume that
        ordering.  The Shelly channel assignment is configuration, so resolve
        it once and hand every consumer the same view rather than letting
        each one guess which channel is which.
        """
        return Power(
            ch1Watts=grid_w,
            ch2Watts=evse_w,
            voltage=source.voltage,
            unixtime=source.unixtime,
            soc=source.soc,
        )

    def _normalise_grid_power(self, power: Power) -> Power:
        """Resolve the configured grid and EVSE channels for *power*."""
        grid_w = self._channel_watts(power, config.SHELLY_GRID_CHANNEL)
        evse_w = self._resolve_evse_watts(power)
        return self._normalised_power(grid_w, evse_w, power)

    # How long a device's last reading is trusted by the daily report.  A
    # device that stops reporting must become ``None`` rather than having its
    # final reading integrated for the rest of the slot.
    REPORT_DEVICE_STALE_SECONDS = 30.0
    REPORT_EVSE_STALE_SECONDS = 60.0

    def _feed_daily_report(self, monitor, power: Power) -> None:
        """Hand the latest meter readings to the process-wide daily log.

        This runs for both Shellys before ``update()`` returns early for the
        non-grid device, so every channel is sampled at its own poll rate.
        The log integrates power itself; the Shelly cumulative counters are
        never read, because a Wi-Fi power-cycle resets them.
        """
        try:
            from evse_controller.daily_report import configured_series, daily_log

            device = None
            pmon = getattr(self, "pmon", None)
            pmon2 = getattr(self, "pmon2", None)
            if monitor is not None and monitor is pmon:
                device = "primary"
            elif monitor is not None and monitor is pmon2:
                device = "secondary"

            now_mono = time.monotonic()
            last_power = getattr(self, "_report_last_power", None)
            if last_power is None:
                last_power = {}
                self._report_last_power = last_power
            seen = getattr(self, "_report_device_seen", None)
            if seen is None:
                seen = {}
                self._report_device_seen = seen
            if device is not None:
                last_power[device] = power
                seen[device] = now_mono

            evse_state = None
            evse = getattr(self, "evse", None)
            if evse is not None:
                try:
                    evse_state = evse.get_state()
                except Exception as exc:  # a report must not break control
                    debug(f"DAILY_REPORT: Could not read Wallbox state: {exc}")

            specs = configured_series()
            signature = tuple(
                (spec.key, spec.label, spec.in_label, spec.out_label)
                for spec in specs
            )
            if signature != getattr(self, "_report_spec_signature", None):
                daily_log.configure(specs)
                self._report_spec_signature = signature
            values = {}
            for spec in specs:
                values[spec.key] = self._report_value(
                    spec.key, last_power, seen, now_mono, evse_state,
                )

            soc = None
            currents = {"evse": None}
            if evse_state is not None:
                level = getattr(evse_state, "battery_level", -1)
                if isinstance(level, int) and level >= 0:
                    soc = level
                if self._evse_is_fresh(evse_state):
                    ac_current = getattr(evse_state, "ac_current", None)
                    if ac_current is not None:
                        try:
                            currents["evse"] = float(ac_current)
                        except (TypeError, ValueError):
                            currents["evse"] = None
            daily_log.observe(datetime.now(), values, soc, currents=currents)
        except Exception as exc:
            # Reporting is best-effort: a broken report must never stop the
            # controller from controlling.
            debug(f"DAILY_REPORT: Feed failed: {exc}")

    def _report_value(
        self,
        key: str,
        last_power: dict,
        seen: dict,
        now_mono: float,
        evse_state,
    ):
        """The current watts for one series, or ``None`` if it is stale."""
        if key == "grid":
            device = config.SHELLY_GRID_DEVICE
            channel = config.SHELLY_GRID_CHANNEL
            power = last_power.get(device)
            if power is None or not self._device_is_fresh(device, seen, now_mono):
                return None
            return self._channel_watts(power, channel)

        if key == "evse":
            device = config.SHELLY_EVSE_DEVICE
            channel = config.SHELLY_EVSE_CHANNEL
            if device and channel in (1, 2):
                power = last_power.get(device)
                if power is None or not self._device_is_fresh(
                    device, seen, now_mono
                ):
                    return None
                return self._channel_watts(power, channel)
            if not self._evse_is_fresh(evse_state):
                return None
            return float(getattr(evse_state, "ac_power", 0.0))

        if key == "battery_dc":
            if not self._evse_is_fresh(evse_state):
                return None
            voltage = float(getattr(evse_state, "dc_voltage", 0.0))
            current = float(getattr(evse_state, "dc_current", 0.0))
            return voltage * current

        if key.startswith("shelly."):
            _, device, channel_name = key.split(".", 2)
            try:
                channel = int(channel_name.replace("channel", ""))
            except ValueError:
                return None
            power = last_power.get(device)
            if power is None or not self._device_is_fresh(device, seen, now_mono):
                return None
            return self._channel_watts(power, channel)

        return None

    def _device_is_fresh(self, device, seen: dict, now_mono: float) -> bool:
        last_seen = seen.get(device)
        if last_seen is None:
            return False
        return (now_mono - last_seen) <= self.REPORT_DEVICE_STALE_SECONDS

    def _evse_is_fresh(self, evse_state) -> bool:
        if evse_state is None:
            return False
        last_update = getattr(evse_state, "last_update", 0)
        try:
            last_update = float(last_update)
        except (TypeError, ValueError):
            return False
        # 0 means the state has never been filled in (e.g. a mock in a unit
        # test); do not treat it as fresh and integrate a placeholder 0 W.
        if last_update <= 0:
            return False
        return (time.time() - last_update) <= self.REPORT_EVSE_STALE_SECONDS

    def update(self, monitor, power):
        """Update controller state based on power monitor readings.

        Args:
            monitor: The Shelly power monitor that's reporting
            power: Power readings from the monitor
        """
        # A Shelly with no configured URL still has a polling thread.  Ignore
        # its empty readings so the grid path runs once per second and no
        # phantom secondary fields reach InfluxDB or the daily report.
        if monitor is self.pmon and not self._device_configured("primary"):
            return
        if monitor is self.pmon2 and not self._device_configured("secondary"):
            return

        self._feed_daily_report(monitor, power)

        # Determine if this update is from the grid monitoring device
        is_grid_monitor = (
            (monitor == self.pmon and config.SHELLY_GRID_DEVICE == "primary") or
            (monitor == self.pmon2 and config.SHELLY_GRID_DEVICE == "secondary")
        )

        # Update the appropriate power readings
        if monitor == self.pmon:
            primary_power = power
            secondary_power = self.auxpower
            if is_grid_monitor:
                self.gridpower = power
        else:  # monitor == self.pmon2
            primary_power = self.gridpower
            secondary_power = power
            if is_grid_monitor:
                self.gridpower = power

        # Only add history entry when we receive data from the grid monitor
        # This ensures we maintain exactly 5 minutes of history (300 seconds)
        if is_grid_monitor:
            channels_data = {
                "primary": {
                    "channel1": primary_power.ch1Watts if primary_power else None,
                    "channel2": primary_power.ch2Watts if primary_power else None
                },
                "secondary": {
                    "channel1": secondary_power.ch1Watts if secondary_power else None,
                    "channel2": secondary_power.ch2Watts if secondary_power else None
                }
            }
            
            self.history["entries"].append({
                "timestamp": time.time(),
                "channels": channels_data
            })

            # Keep history size limited
            while len(self.history["entries"]) > self.MAX_HISTORY_POINTS:
                self.history["entries"].popleft()

            store = getattr(self, "history_store", None)
            if store is not None:
                entry_timestamp = self.history["entries"][-1]["timestamp"]
                store.record(entry_timestamp, channels_data)

        if not is_grid_monitor:
            # Update auxiliary power readings and return
            self.auxpower = power
            return

        # From here on, we're handling the grid monitor update
        # Get EVSE state once at the start
        evse_state = self.evse.get_state()
        self.evseCurrent = evse_state.current
        self.chargerState = evse_state.evse_state

        # Get the current battery SoC from the Wallbox/EVSE
        try:
            current_soc = evse_state.battery_level
            # Only update if we get a valid reading
            if not self._is_valid_soc(current_soc):
                if self._is_valid_soc(self.batteryChargeLevel):
                    current_soc = self.batteryChargeLevel
                else:
                    current_soc = -1
        except Exception as e:
            error(f"Failed to get battery charge level: {e}")
            current_soc = -1

        # Update the power object's SoC for backward compatibility
        power.soc = current_soc

        # Get the current power values from both monitors
        if monitor == self.pmon:  # Primary Shelly update
            primary_power = power
            secondary_power = (
                self.auxpower
                if self._device_configured("secondary")
                else None
            )
        else:  # Secondary Shelly update
            secondary_power = power
            primary_power = (
                self.pmon.last_power()
                if self._device_configured("primary")
                else None
            )

        # Create a new history entry with all available data
        history_entry = {
            'timestamp': time.time(),
            'soc': current_soc,
            'voltage': power.voltage,
            'channels': {
                'primary': {
                    'channel1': primary_power.ch1Watts if primary_power else None,
                    'channel2': primary_power.ch2Watts if primary_power else None
                },
                'secondary': {
                    'channel1': secondary_power.ch1Watts if secondary_power else None,
                    'channel2': secondary_power.ch2Watts if secondary_power else None
                }
            }
        }

        if (time.time() >= self.nextHalfHourlyLog):
            self.nextHalfHourlyLog = math.ceil((time.time() + 1) / 1800) * 1800
            info(f"ENERGY {power.getAccumulatedEnergy()}")
            if (self.powerAtLastHalfHourlyLog is not None):
                info(f"DELTA {power.getEnergyDelta(self.powerAtLastHalfHourlyLog)}")
            self.powerAtLastHalfHourlyLog = power

        # Resolve the configured channels into the ch1 = grid, ch2 = EVSE
        # view that the current calculation and the tariff ledgers assume.
        normalised_power = self._normalise_grid_power(power)
        evse_power = normalised_power.ch2Watts

        # Calculate desired current based on latest reading
        desiredEvseCurrent = self.calculateTargetCurrent(normalised_power)
        self.current_grid_power = normalised_power

        # Get the current power values from the monitors
        # We already have these from earlier in the method
        if monitor == self.pmon:  # Primary Shelly update
            primary_power = power
            secondary_power = (
                self.auxpower
                if self._device_configured("secondary")
                else None
            )
        else:  # Secondary Shelly update
            secondary_power = power
            primary_power = (
                self.pmon.last_power()
                if self._device_configured("primary")
                else None
            )

        # Build the log message with power values
        log_msg, log_state = self._build_power_log_message(power, evse_power, desiredEvseCurrent, primary_power, secondary_power)
        
        # Build structured measurements data and publish via event bus
        measurements_data = self._build_measurements_data(power, evse_power, desiredEvseCurrent, primary_power, secondary_power)
        EventBus().publish(EventType.MEASUREMENTS_UPDATE, measurements_data)

        if power.soc != self.batteryChargeLevel and self._is_valid_soc(power.soc):
            if self.powerAtBatteryChargeLevel is not None:
                info(f"CHANGE_SoC {power.getEnergyDelta(self.powerAtBatteryChargeLevel)}; OldC%:{self.powerAtBatteryChargeLevel.soc}; NewC%:{power.soc}; Time:{power.unixtime - self.powerAtBatteryChargeLevel.unixtime}s")
            self.batteryChargeLevel = power.soc
            self.powerAtBatteryChargeLevel = power
        
        # Get Wallbox efficiency data for logging
        evse_state = self.evse.get_state()
        ac_power = evse_state.ac_power
        ac_voltage = evse_state.ac_voltage
        ac_current = evse_state.ac_current
        dc_voltage = evse_state.dc_voltage
        dc_current = evse_state.dc_current
        dc_power = dc_voltage * dc_current
        efficiency = evse_state.efficiency

        # Passive battery telemetry: record the operating point and integrate
        # DC energy between reported SoC changes.  This is deliberately
        # separate from InfluxDB and must never affect control.
        try:
            telemetry_soc = (
                evse_state.battery_level
                if self._is_valid_soc(evse_state.battery_level)
                else None
            )
            self.battery_telemetry.observe(
                soc=telemetry_soc,
                setpoint_a=self.evseCurrent,
                desired_a=desiredEvseCurrent,
                state_current_a=evse_state.current,
                ac_current_a=ac_current,
                ac_power_w=ac_power,
                dc_power_w=dc_power,
                ac_voltage_v=ac_voltage,
                dc_voltage_v=dc_voltage,
                dc_current_a=dc_current,
                efficiency_pct=efficiency,
                state=evse_state.evse_state.name,
                connected=(
                    self._evse_is_fresh(evse_state)
                    and evse_state.evse_state not in DISCONNECTED_STATES
                ),
            )
        except Exception as exc:
            debug(f"Battery telemetry skipped this sample: {exc}")

        # Log efficiency data with raw register values
        if efficiency > 0:
            mode = "CHARGE" if ac_power > 0 else "DISCHARGE"
            info(f"EFFICIENCY {mode} AC:{ac_power:.0f}W({ac_voltage:.0f}V,{ac_current:.0f}A) DC:{dc_power:.0f}W({dc_voltage:.1f}V,{dc_current:.1f}A) η:{efficiency:.0f}%")
        
        store = getattr(self, "power_log", None)
        if store is not None or self.write_api:
            fields = self._power_log_fields(
                power,
                desiredEvseCurrent,
                primary_power,
                secondary_power,
                evse_state,
            )
            if store is not None:
                try:
                    store.append(datetime.now().astimezone(), fields)
                except Exception as exc:
                    debug(f"POWER LOG: Skipped this sample: {exc}")
            if self.write_api:
                try:
                    point = influxdb_client.Point("measurement")
                    for name, value in fields.items():
                        point = point.field(name, value)
                    self.write_api.write(
                        bucket=config.INFLUXDB_BUCKET, record=point
                    )
                except Exception as e:
                    error(f"Failed to write to InfluxDB: {e}")

        new_state = self.getEvseState()
        if new_state != self.chargerState:
            info(f"EVSE state changed from {self.chargerState} to {new_state}")
        self.chargerState = new_state
        log_msg += f"CS:{self.chargerState.name} "
        log_state["inverter_state"] = self.chargerState.name

        nextWriteAllowed = math.ceil(self.evse.get_time_until_current_change_allowed())
        log_state["guard_time_remaining_s"] = nextWriteAllowed
        EventBus().publish(EventType.SYSTEM_STATE, log_state)
        if nextWriteAllowed > 0:
            log_msg += f"NextChgIn:{nextWriteAllowed}s "
            debug(log_msg)
            return

        # Always log the power state information
        debug(log_msg)
        
        resetState = False
        if self.evseCurrent != desiredEvseCurrent:
            resetState = True
        if self.chargerState == EvseState.PAUSED and desiredEvseCurrent > 0:
            resetState = True
            if self.evse.is_full():
                desiredEvseCurrent = 0
        if self.chargerState == EvseState.PAUSED and desiredEvseCurrent < 0:
            resetState = True
            if self.evse.is_empty():
                desiredEvseCurrent = 0
        if self.chargerState == EvseState.CHARGING and desiredEvseCurrent == 0:
            resetState = True
        if self.chargerState == EvseState.DISCHARGING and desiredEvseCurrent == 0:
            resetState = True
        if resetState:
            # Only log ADJUST message and set current when not in FREERUN state or OCPP mode
            if self.state != ControlState.FREERUN and not self._ocpp_mode_active:
                if (self.evseCurrent != desiredEvseCurrent):
                    info(f"ADJUST Changing from {self.evseCurrent} A to {desiredEvseCurrent} A")
                self._setCurrent(desiredEvseCurrent)

    def hardware_limits(self) -> HardwareLimits:
        """The active EVSE's capability limits."""
        return get_hardware_limits()

    def _effective_charge_current(self) -> float:
        limits = get_hardware_limits()
        value = limits.effective_charge_current(
            config.WALLBOX_MAX_CHARGE_CURRENT,
            allow_override=config.WALLBOX_LIMIT_OVERRIDE,
        )
        if value is None:
            return float(config.WALLBOX_MAX_CHARGE_CURRENT)
        return float(value)

    def _effective_discharge_current(self) -> float:
        limits = get_hardware_limits()
        value = limits.effective_discharge_current(
            config.WALLBOX_MAX_DISCHARGE_CURRENT,
            allow_override=config.WALLBOX_LIMIT_OVERRIDE,
        )
        if value is None:
            return float(config.WALLBOX_MAX_DISCHARGE_CURRENT)
        return float(value)

    def setControlState(self, state: ControlState):
        """Set the control state and apply its canonical current ranges.

        The ranges of fixed modes (CHARGE, DISCHARGE, DORMANT) are applied on
        **every** call, not only when the state changes.  Such a mode must
        reassert ``min == max`` each time: the controller can already be in
        CHARGE with a narrower range left over from the SoC-unknown branch
        (3 A), and a state that does not change would otherwise never widen
        it again.  That is exactly how a "charge at max" decision can end up
        commanding 3 A, and it applies to off-peak and free-energy charging
        alike.

        Load-following ranges are only re-applied on a transition, because
        the tariff refines them immediately afterwards in
        ``set_home_demand_levels()``; widening them here on every cycle would
        briefly expose the default range to the control thread.
        """
        changed = state != self.state
        if changed:
            info(f"CONTROL Setting control state to {state}")
            # If we're transitioning from FREERUN state to any other state,
            # we need to send a command to the Wallbox thread to take control
            transitioning_from_freerun = (self.state == ControlState.FREERUN)
            self.state = state
        else:
            transitioning_from_freerun = False

        reassert_range = changed or state in (
            ControlState.CHARGE,
            ControlState.DISCHARGE,
            ControlState.DORMANT,
        )
        if reassert_range:
            match state:
                case ControlState.DORMANT:
                    self.minDischargeCurrent = 0
                    self.maxDischargeCurrent = 0
                    self.minChargeCurrent = 0
                    self.maxChargeCurrent = 0
                case ControlState.CHARGE:
                    current = self._effective_charge_current()
                    self.minChargeCurrent = current
                    self.maxChargeCurrent = current
                case ControlState.DISCHARGE:
                    current = self._effective_discharge_current()
                    self.minDischargeCurrent = current
                    self.maxDischargeCurrent = current
                case ControlState.LOAD_FOLLOW_CHARGE:
                    self.minChargeCurrent = 0
                    self.maxChargeCurrent = self._effective_charge_current()
                case ControlState.LOAD_FOLLOW_DISCHARGE:
                    self.minDischargeCurrent = 0
                    self.maxDischargeCurrent = self._effective_discharge_current()
                case ControlState.LOAD_FOLLOW_BIDIRECTIONAL:
                    self.minChargeCurrent = 0
                    self.maxChargeCurrent = self._effective_charge_current()
                    self.minDischargeCurrent = 0
                    self.maxDischargeCurrent = self._effective_discharge_current()
                case ControlState.FREERUN:
                    # In FREERUN state, we don't set any current ranges
                    # The EVSE operates independently
                    pass

        # If we're transitioning from FREERUN state, send a command to take control
        if transitioning_from_freerun and state != ControlState.FREERUN:
            # Send a CLEAR_FREERUN command to the Wallbox thread
            try:
                cmd = EvseCommandData(command=EvseCommand.CLEAR_FREERUN)
                if not self.evse.send_command(cmd):
                    raise RuntimeError("Failed to send CLEAR_FREERUN command to EVSE thread")
                info("Sent CLEAR_FREERUN command to Wallbox thread")
            except Exception as e:
                error(f"Failed to send CLEAR_FREERUN command: {e}")

        if changed:
            if state != ControlState.FREERUN:
                info(f"CONTROL Setting control state to {state}: minDischargeCurrent: {self.minDischargeCurrent}, maxDischargeCurrent: {self.maxDischargeCurrent}, minChargeCurrent: {self.minChargeCurrent}, maxChargeCurrent: {self.maxChargeCurrent}")
            else:
                info("CONTROL Setting control state to FREERUN: EVSE operating independently")

    def setDischargeCurrentRange(self, minCurrent, maxCurrent):
        limit = self._effective_discharge_current()
        if maxCurrent is not None:
            maxCurrent = min(maxCurrent, limit)
        if minCurrent is not None:
            minCurrent = min(minCurrent, maxCurrent)
        if self.minDischargeCurrent != minCurrent or self.maxDischargeCurrent != maxCurrent:
            self.minDischargeCurrent = minCurrent
            self.maxDischargeCurrent = maxCurrent
            info(f"CONTROL Setting discharge current range: minDischargeCurrent: {self.minDischargeCurrent}, maxDischargeCurrent: {self.maxDischargeCurrent}")

    def setChargeCurrentRange(self, minCurrent, maxCurrent):
        limit = self._effective_charge_current()
        if maxCurrent is not None:
            maxCurrent = min(maxCurrent, limit)
        if minCurrent is not None:
            minCurrent = min(minCurrent, maxCurrent)
        if self.minChargeCurrent != minCurrent or self.maxChargeCurrent != maxCurrent:
            self.minChargeCurrent = minCurrent
            self.maxChargeCurrent = maxCurrent
            info(f"CONTROL Setting charge current range: minChargeCurrent: {self.minChargeCurrent}, maxChargeCurrent: {self.maxChargeCurrent}")

    def setChargeActivationPower(self, minChargeActivationPower):
        if self.minChargeActivationPower != minChargeActivationPower:
            self.minChargeActivationPower = minChargeActivationPower
            info(f"CONTROL Setting charge activation power to {self.minChargeActivationPower} W")

    def setDischargeActivationPower(self, minDischargeActivationPower):
        if self.minDischargeActivationPower != minDischargeActivationPower:
            self.minDischargeActivationPower = minDischargeActivationPower
            info(f"CONTROL Setting discharge activation power to {self.minDischargeActivationPower} W")

    def setChargeCurrentBias(self, chargeCurrentBias: float):
        """
        Set a level of bias to use when charging. The bias is applied to the calculated current required to
        satisfy the home demand before it is rounded and subjected to the minimum and maximum current levels.
        The value can be anything, but typically three values are useful:
        -0.5 aims to keep the charging current lower than that which is available, so between 0A and 1A is exported.
        0 aims to target the available current as closely as possible, so the use of the grid is minimised and is
        typically between -0.5A and 0.5A.
        0.5 aims to use all of the available current for charging and draw the excess from the grid, so between
        0A and 1A is imported.
        """
        self.chargeCurrentBias = chargeCurrentBias

    def setDischargeCurrentBias(self, dischargeCurrentBias: float):
        """
        Set a level of bias to use when discharging. The bias is applied to the calculated current required to
        satisfy the home demand before it is rounded and subjected to the minimum and maximum current levels.
        The value can be anything, but typically three values are useful:
        -0.5 aims to keep the discharging current lower than that which would fully satisfy home demand, and between
        0A and 1A is imported.
        0 aims to target the home demand as closely as possible, so the use of the grid is minimised and is
        typically between -0.5A and 0.5A.
        0.5 aims to satisfy the whole of the home demand and export the excess.
        """
        self.dischargeCurrentBias = dischargeCurrentBias

    def getHistory(
        self,
        window_s: Optional[int] = None,
        since: Optional[float] = None,
    ) -> dict:
        """
        Return dashboard power history.

        With no arguments this preserves the original last-300-point response.
        With ``window_s`` (and optionally ``since``) it returns a downsampled
        time window from the multi-resolution store.  ``since`` includes the
        current partial bucket so an incremental poll can replace it.
        """
        # Update metadata (in the future, this could be called only when config changes)
        self._update_channel_metadata()

        store = getattr(self, "history_store", None)
        if store is not None and (window_s is not None or since is not None):
            result = store.query(
                int(window_s or 300),
                since=since,
            )
            result["channel_metadata"] = self.history["channel_metadata"]
            return result

        # Create a new dictionary with the entries converted to a list for JSON serialization
        result = {
            "entries": list(self.history["entries"]),
            "channel_metadata": self.history["channel_metadata"]
        }

        return result

    def getEvseState(self) -> EvseState:
        """Get current EVSE state."""
        try:
            return self.evse.get_state().evse_state
        except Exception as e:
            error(f"Failed to get EVSE state: {e}")
            return EvseState.ERROR

    def getBatteryChargeLevel(self) -> int:
        """Get current battery charge level."""
        try:
            return self.evse.get_state().battery_level
        except Exception as e:
            error(f"Failed to get battery charge level: {e}")
            return -1

    def getRawBatteryChargeLevel(self) -> int:
        """Get the unfiltered reported SoC from the EVSE driver."""
        try:
            getter = getattr(self.evse, "get_raw_battery_level", None)
            if callable(getter):
                return int(getter())
            return self.evse.get_state().battery_level
        except Exception as e:
            error(f"Failed to get raw battery charge level: {e}")
            return -1

    def _setCurrent(self, current: float):
        """Set the EVSE current.

        Args:
            current: Current in amperes. Positive for charging, negative for discharging.
        """
        try:
            cmd = EvseCommandData(command=EvseCommand.SET_CURRENT, value=int(current))  # Remove abs()
            if not self.evse.send_command(cmd):
                raise RuntimeError("Failed to send command to EVSE thread")
            self.evseCurrent = current
        except Exception as e:
            error(f"Failed to set current: {e}")

    def setFreeRun(self):
        """Set the EVSE to FREERUN state.
        
        In this state, the EVSE controller will not send Modbus commands to the Wallbox,
        allowing it to operate independently until a standard state is requested.
        """
        try:
            # Set the control state to FREERUN to prevent other commands from being sent
            self.setControlState(ControlState.FREERUN)
            
            # Send the SET_FREERUN command to the EVSE thread
            cmd = EvseCommandData(command=EvseCommand.SET_FREERUN)
            if not self.evse.send_command(cmd):
                raise RuntimeError("Failed to send command to EVSE thread")
        except Exception as e:
            error(f"Failed to set free run state: {e}")

    def _handle_ocpp_enabled(self, event_data=None):
        """Handle OCPP enabled event from the event bus.
        
        Updates the internal OCPP state tracking when OCPP mode is enabled.
        
        Args:
            event_data: Event data (ignored but required for EventBus callback signature)
        """
        old_state = self._ocpp_mode_active
        self._ocpp_mode_active = True
        if old_state != self._ocpp_mode_active:
            info("EvseController: OCPP state changed to enabled")
        
    def _handle_ocpp_disabled(self, event_data=None):
        """Handle OCPP disabled event from the event bus.
        
        Updates the internal OCPP state tracking when OCPP mode is disabled.
        
        Args:
            event_data: Event data (ignored but required for EventBus callback signature)
        """
        old_state = self._ocpp_mode_active
        self._ocpp_mode_active = False
        if old_state != self._ocpp_mode_active:
            info("EvseController: OCPP state changed to disabled")

    def enableOcpp(self):
        """Enable OCPP mode for the Wallbox - DEPRECATED.
        
        This method is deprecated. OCPP state is now managed by the OCPPManager.
        Direct calls to enable OCPP should use the OCPPManager instead.
        
        Returns:
            bool: Always returns False as this method is deprecated
        """
        warning("EvseController.enableOcpp() is deprecated. Use OCPPManager instead.")
        return False

    def disableOcpp(self):
        """Disable OCPP mode for the Wallbox - DEPRECATED.
        
        This method is deprecated. OCPP state is now managed by the OCPPManager.
        Direct calls to disable OCPP should use the OCPPManager instead.
        
        Returns:
            bool: Always returns False as this method is deprecated
        """
        warning("EvseController.disableOcpp() is deprecated. Use OCPPManager instead.")
        return False

    def stop(self):
        """Stop the controller and cleanup resources."""
        if self._shutdown_event.is_set():
            return  # Already shutting down

        self._shutdown_event.set()
        info("Stopping charging")

        try:
            # Save both history and persistent state before stopping
            self._save_history()
            self._save_graph_history()
            self._save_persistent_state()
            
            # Stop charging before cleanup, but only if not in FREERUN state or OCPP mode
            if self.state != ControlState.FREERUN and not self._ocpp_mode_active:
                self._setCurrent(0)
            elif self.state == ControlState.FREERUN:
                debug("Skipping stop command in FREERUN state")
            elif self._ocpp_mode_active:
                debug("Skipping stop command in OCPP mode")

            # Stop threads first
            if hasattr(self.thread, 'stop'):
                self.thread.stop()
            if hasattr(self.thread2, 'stop'):
                self.thread2.stop()

            # Stop power monitors
            if hasattr(self.pmon, 'stop'):
                self.pmon.stop()
            if hasattr(self.pmon2, 'stop'):
                self.pmon2.stop()

        except Exception as e:
            error(f"Error during controller shutdown: {e}")
            
    def _cleanup(self):
        """Cleanup event bus subscriptions when the controller is destroyed."""
        try:
            EventBus().unsubscribe(EventType.OCPP_ENABLED, self._handle_ocpp_enabled)
            EventBus().unsubscribe(EventType.OCPP_DISABLED, self._handle_ocpp_disabled)
        except Exception as e:
            # Ignore errors during cleanup
            pass
