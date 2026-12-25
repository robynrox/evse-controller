import math
import requests
import time
from typing import Callable

from evse_controller.drivers.Power import Power
from evse_controller.drivers.PowerMonitorInterface import PowerMonitorInterface
from evse_controller.device_address import FallbackThrottle
from evse_controller.poll_health import PollHealth
from evse_controller.utils.logging_config import debug, info, warning, error, critical


class PowerMonitorShelly(PowerMonitorInterface):
    def __init__(
        self,
        url_getter: Callable[[], str],
        fallback=None,
        channel_scale_getter: Callable[[], tuple[float, float]] | None = None,
    ):
        """
        Initialize Shelly power monitor
        
        Args:
            url_getter: Callable that returns the current URL
            fallback: Optional callable that resolves and verifies a new host
            channel_scale_getter: Optional callable returning (ch1, ch2) power
                calibration multipliers (default 1.0 each)
        """
        self._url_getter = url_getter
        self._fallback = fallback
        self._channel_scale_getter = channel_scale_getter
        self._fallback_throttle = FallbackThrottle()
        self._had_config_error = False
        self._last_failure_warning_at = 0.0
        self._failure_warning_active = False
        # A flaky Wi-Fi link can fail every second; warn once per outage and
        # then only once per interval while the same trouble continues.
        self.FAILURE_WARNING_INTERVAL_SECONDS = 300.0
        
        # Initialize all the attributes
        self.powerCh0 = 0
        self.pfCh0 = 0
        self.powerCh1 = 0
        self.pfCh1 = 0
        self.voltage = 0
        self.lastUpdate = 0
        self.unixtime = -1
        self.posEnergyJoulesCh0 = 0
        self.negEnergyJoulesCh0 = 0
        self.posEnergyJoulesCh1 = 0
        self.negEnergyJoulesCh1 = 0
        self._consecutive_failures = 0
        # One retry is enough inside a one-second sampling cycle.  The next
        # cycle retries anyway, and a long synchronous retry chain delays the
        # control loop and the next sample.  Total worst-case budget is 0.3 s.
        self.MAX_RETRIES = 2
        self.BASE_TIMEOUT = 0.1
        self.MAX_TIMEOUT = 1.0
        self.poll_health = PollHealth()

    @property
    def ENDPOINT(self) -> str:
        """
        Dynamically construct endpoint URL using the current URL
        
        Raises:
            ValueError: If the current URL is empty
        """
        url = self._url_getter()
        if not url:
            raise ValueError("Cannot construct endpoint: Shelly URL is empty")
        return f"http://{url.replace('http://', '')}/status"

    def _channel_scales(self) -> tuple[float, float]:
        """Return the configured (channel 1, channel 2) power multipliers."""
        if self._channel_scale_getter is None:
            return 1.0, 1.0
        try:
            values = self._channel_scale_getter()
            first, second = values
            ch1 = float(first)
            ch2 = float(second)
        except (TypeError, ValueError):
            return 1.0, 1.0
        if not (
            math.isfinite(ch1)
            and math.isfinite(ch2)
            and ch1 > 0.0
            and ch2 > 0.0
        ):
            return 1.0, 1.0
        return ch1, ch2

    def fetch_data(self):
        max_attempts = self.MAX_RETRIES
        ok = False
        for attempt in range(max_attempts):
            try:
                # Increase timeout with each retry, but cap at MAX_TIMEOUT
                timeout = min(self.BASE_TIMEOUT * (2 ** attempt), self.MAX_TIMEOUT)
                r = requests.get(self.ENDPOINT, timeout=timeout)
                self._had_config_error = False  # Reset config error state on success
                r.raise_for_status()
                reqJson = r.json()
                scale_ch1, scale_ch2 = self._channel_scales()
                self.powerCh0 = reqJson["emeters"][0]["power"] * scale_ch1
                self.pfCh0 = reqJson["emeters"][0]["pf"]
                self.powerCh1 = reqJson["emeters"][1]["power"] * scale_ch2
                self.pfCh1 = reqJson["emeters"][1]["pf"]
                self.voltage = reqJson["emeters"][0]["voltage"]
                self.unixtime = reqJson["unixtime"]
                self.lastUpdate = time.time()
                if self._failure_warning_active:
                    info(
                        "Shelly fetch recovered after "
                        f"{self._consecutive_failures} failed attempts"
                    )
                    self._failure_warning_active = False
                self._consecutive_failures = 0  # Reset on success
                self._fallback_throttle.reset()
                ok = True
                break  # Exit the loop if the request is successful
            except ValueError as e:
                if not self._had_config_error:
                    warning(f"Configuration issue - failed to fetch data from Shelly: {e}")
                    self._had_config_error = True
                return
            except requests.exceptions.RequestException as e:
                self._consecutive_failures += 1
                if attempt == max_attempts - 1:
                    now = time.time()
                    if (
                        now - self._last_failure_warning_at
                        >= self.FAILURE_WARNING_INTERVAL_SECONDS
                    ):
                        warning(
                            "Failed to fetch data from Shelly after "
                            f"{max_attempts} attempts. Reason: {e}"
                        )
                        self._last_failure_warning_at = now
                        self._failure_warning_active = True
                    else:
                        debug(
                            "Failed to fetch data from Shelly after "
                            f"{max_attempts} attempts (warning suppressed; "
                            f"{self._consecutive_failures} consecutive failed "
                            f"attempts). Reason: {e}"
                        )
                else:
                    debug(f"Attempt {attempt + 1} failed (timeout={timeout:.2f}s), retrying immediately")
        self.poll_health.record(ok)
        if (
            not ok
            and self._fallback is not None
            and self._fallback_throttle.should_try(self._consecutive_failures)
        ):
            self._fallback_throttle.mark_attempt()
            try:
                resolved = self._fallback()
            except Exception as exc:
                warning(f"Shelly address fallback failed: {exc}")
                resolved = None
            if resolved:
                # The getter now returns the verified address; force the next
                # poll to fetch immediately rather than waiting for the old
                # lastUpdate timestamp.
                self.lastUpdate = 0
                self._consecutive_failures = 0
                self._failure_warning_active = False
                info(f"Shelly address fallback using {resolved}")

    def last_power(self) -> Power:
        """The most recent reading without touching the network.

        Use this from another device's update path.  Calling
        :meth:`getPowerLevels` there can trigger a second synchronous Shelly
        fetch and double a network stall.
        """
        return Power(
            self.powerCh0,
            self.pfCh0,
            self.powerCh1,
            self.pfCh1,
            self.voltage,
            self.unixtime,
            self.posEnergyJoulesCh0,
            self.negEnergyJoulesCh0,
            self.posEnergyJoulesCh1,
            self.negEnergyJoulesCh1,
        )

    def is_configured(self) -> bool:
        """Whether this device has an address to poll."""
        return bool(str(self._url_getter() or "").strip())

    def getPowerLevels(self):
        if (time.time() - self.lastUpdate) > 0.9:
            lastUnixtime = self.unixtime
            self.fetch_data()
            if (lastUnixtime == -1):
                lastUnixtime = self.unixtime
            if (self.powerCh0 < 0):
                self.negEnergyJoulesCh0 -= self.powerCh0 * (self.unixtime - lastUnixtime)
            else:
                self.posEnergyJoulesCh0 += self.powerCh0 * (self.unixtime - lastUnixtime)
            if (self.powerCh1 < 0):
                self.negEnergyJoulesCh1 -= self.powerCh1 * (self.unixtime - lastUnixtime)
            else:
                self.posEnergyJoulesCh1 += self.powerCh1 * (self.unixtime - lastUnixtime)
        return self.last_power()

    def getPower(self) -> Power:
        """Get current power readings from the Shelly device.
        
        Returns:
            Power: A Power object containing the current readings
        """
        try:
            response = requests.get(self.ENDPOINT, timeout=2)
            if response.status_code == 200:
                data = response.json()
                scale_ch1, scale_ch2 = self._channel_scales()
                has_ch2 = len(data['emeters']) > 1
                # Create and return a Power object with the Shelly data
                return Power(
                    ch1Watts=float(data['emeters'][0]['power']) * scale_ch1,
                    ch1Pf=float(data['emeters'][0]['pf']),
                    ch2Watts=(
                        float(data['emeters'][1]['power']) * scale_ch2
                        if has_ch2 else 0
                    ),
                    ch2Pf=(
                        float(data['emeters'][1]['pf']) if has_ch2 else 0
                    ),
                    voltage=float(data['emeters'][0]['voltage']),
                    unixtime=int(time.time()),
                    posEnergyJoulesCh0=(
                        float(data['emeters'][0]['total'])
                        * 3600000 * scale_ch1
                    ),
                    negEnergyJoulesCh0=(
                        float(data['emeters'][0]['total_returned'])
                        * 3600000 * scale_ch1
                    ),
                    posEnergyJoulesCh1=(
                        float(data['emeters'][1]['total'])
                        * 3600000 * scale_ch2
                        if has_ch2 else 0
                    ),
                    negEnergyJoulesCh1=(
                        float(data['emeters'][1]['total_returned'])
                        * 3600000 * scale_ch2
                        if has_ch2 else 0
                    )
                )
        except Exception as e:
            error(f"Error getting power from Shelly: {e}")
            # Return a Power object with zero values instead of a float
            return Power()
