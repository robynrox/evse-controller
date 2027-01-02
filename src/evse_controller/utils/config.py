import math
import yaml
import sys
from pathlib import Path
from typing import Dict, Any, Optional
from evse_controller.utils.paths import get_data_dir, get_config_file
from evse_controller.device_address import (
    is_ipv4,
    normalize_identity,
)

class Config:
    _instance = None
    _initialized = False
    _testing = False
    _config_data = None

    @classmethod
    def set_testing(cls, testing: bool = True):
        """Enable testing mode - uses default config instead of loading from file"""
        cls._testing = testing
        cls._instance = None  # Reset singleton to force reinitialization
        cls._initialized = False
        cls._config_data = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def _ensure_initialized(self):
        """Ensure configuration is loaded when needed"""
        if self._config_data is None:
            if self._testing:
                test_config = Path(__file__).parent.parent.parent.parent / "tests" / "test_config.yaml"
                if test_config.exists():
                    with test_config.open('r') as f:
                        self._config_data = yaml.safe_load(f)
                else:
                    self._config_data = {
                        'wallbox': {
                            'url': 'test.local',
                            'username': 'test',
                            'password': 'test',
                            'serial': 'test',
                            'use_simulator': True,
                            'max_charge_current': 32,
                            'max_discharge_current': 32,
                            'min_charge_current': 3,
                            'min_discharge_current': 3,
                            'start_stop_hysteresis_enabled': True,
                            'start_stop_hysteresis_a': 0.2,
                            'simulator': {
                                'initial_battery_level': 50,
                                'battery_capacity_kwh': 50,
                                'simulation_speed': 60
                            }
                        },
                        'shelly': {
                            'primary_url': '',
                            'secondary_url': '',
                            'grid': {'device': 'primary', 'channel': 1},
                            'evse': {'device': '', 'channel': None}
                        },
                        'charging': {
                            'min_discharge_percent': 25,
                            'max_charge_percent': 97,
                            'solar_period_max_charge': 80,
                            'startup_mode': 'FREERUN',
                            'startup_state': 'FREERUN'
                        },
                        'logging': {
                            'file_level': 'INFO',
                            'console_level': 'WARNING',
                            'directory': 'log',
                            'file_prefix': 'evse',
                            'max_bytes': 10485760,
                            'backup_count': 30
                        },
                        'tariffs': {
                            'ioctgo': {
                                'battery_capacity_kwh': 59,
                                'target_soc_at_bulk_discharge_end': 60,
                                'bulk_discharge_start_time': '16:00',
                                'bulk_discharge_end_time': '19:00',
                                'enable_bulk_discharge': True,
                                'soc_threshold_for_strategy': 50,
                                'buffer_floor_soc': 30,
                                'buffer_ceiling_soc': 92,
                                'bulk_floor_soc': 35,
                                'bulk_ceiling_soc': 87,
                                'max_export_power_kw': 7.2,
                                'export_slot_soc_loss_percent': 0,
                                'non_export_slot_soc_loss_percent': 1.0,
                                'full_charge_slot_soc_gain_percent': 0,
                                'min_profit_margin_p_per_kwh': 0.3,
                                'grid_import_threshold_high_soc': 0,
                                'grid_import_threshold_low_soc': 720,
                                'smart_ocpp_operation': True,
                                'ocpp_enable_soc_threshold': 30,
                                'ocpp_disable_soc_threshold': 95,
                                'ocpp_enable_time': '23:30',
                                'ocpp_disable_time': '11:00'
                            }
                        },
                        'octopus': {
                            'region': 'K',  # Southern Wales (default)
                            'agile_import_product': 'AGILE-24-10-01',
                        },
                        'planner': {
                            'soft_soc': {
                                'enabled': False,
                                'floor_percent': 50,
                                'ceiling_percent': 80,
                                'low_penalty_p_per_percent_per_slot': 0.1,
                                'high_penalty_p_per_percent_per_slot': 0.1,
                                'max_penalty_p_per_slot': 3.0,
                            },
                            'readiness': {
                                'guard_slots': 1,
                            },
                            'general_arcs_enabled': False,
                        },
                    }
            else:
                self.CONFIG_FILE = get_config_file()
                self._config_data = self._load_config()

            # Standard paths
            data_dir = get_data_dir()
            self.SCHEDULE_FILE = data_dir / "state" / "schedule.json"
            self.HISTORY_FILE = data_dir / "state" / "history.json"
            self.EVSE_STATE_FILE = data_dir / "state" / "evse_state.json"
            self.LOG_DIR = data_dir / "logs"

    @property
    def SESSIONS_FILE(self):
        """Path to the supplier-session store.

        A property rather than a plain attribute so importing the store before
        any other config value has been read still triggers initialisation.
        """
        self._ensure_initialized()
        return get_data_dir() / "state" / "sessions.json"

    @property
    def EV_READINESS_FILE(self):
        """Path to the one-off EV readiness target store."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "ev_readiness.json"

    @property
    def EV_READINESS_SCHEDULE_FILE(self):
        """Path to the recurring EV readiness schedule store."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "ev_readiness_schedule.json"

    @property
    def IOCTGO_AGILE_STATE_FILE(self):
        """Path to the IOCTGO + Agile Outgoing tariff's saved state.

        Holds the stored-energy ledger and today's saving so a restart or a
        switch to another controller state does not forget what the battery
        has already earned.
        """
        self._ensure_initialized()
        return get_data_dir() / "state" / "ioctgo_agile_outgoing_state.json"

    @property
    def DAILY_REPORT_DIR(self):
        """Directory holding one JSON energy log per day."""
        self._ensure_initialized()
        return get_data_dir() / "reports" / "daily"

    @property
    def AGILE_RATES_DIR(self):
        """Directory holding the per-day Agile Outgoing rate cache."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "agile_rates"

    @property
    def AGILE_PRICE_HISTORY_DIR(self):
        """Persistent per-region historical Agile import/export prices."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "agile_price_history"

    @property
    def AGILE_TAIL_VALUE_DIR(self):
        """Cached representative-tail continuation value models."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "agile_tail_values"

    @property
    def AGILE_HISTORY_AUTO_BACKFILL(self):
        """Whether the tariff may backfill missing recent Agile history."""
        return bool(
            self._get_config_value(
                "octopus", "agile_history_auto_backfill", True
            )
        )

    @property
    def LOAD_PROFILE_DIR(self):
        """Directory holding sparse per-slot power histograms per day."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "load_profile"

    @property
    def PLANNER_HISTORY_DIR(self):
        """Directory holding planner-run and SoC-estimator history."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "planner_history"

    @property
    def POWER_LOG_DIR(self):
        """Directory holding the daily flat-file power log."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "power_log"

    @property
    def VEHICLE_PROFILES_FILE(self):
        """Vehicle epochs, calibration settings and archived ledger totals."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "vehicles.json"

    @property
    def VEHICLE_MODELS_DIR(self):
        """Per-vehicle active/candidate fitted energy models."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "vehicle_models"

    @property
    def BACKTEST_JOBS_DIR(self):
        """Directory holding re-solver jobs and their A/B results."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "backtest_jobs"

    @property
    def BATTERY_TELEMETRY_DIR(self):
        """Passive power and SoC-step telemetry for later calibration."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "battery_telemetry"

    @property
    def WALLBOX_STANDBY_RECOVERY_FILE(self):
        """Persisted unexpected-standby recovery events and reset budget."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "wallbox_standby_recovery.json"

    @property
    def WEATHER_CACHE_FILE(self):
        """Cached Open-Meteo snapshot, or absent until the first fetch."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "weather_cache.json"

    @property
    def WEATHER_HISTORY_DIR(self):
        """Per-day cached Open-Meteo archive snapshots for research."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "weather_history"

    @property
    def WEATHER_FORECAST_HISTORY_DIR(self):
        """Per-day cached historical-forecast snapshots for research."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "weather_forecast_history"

    @property
    def WEATHER_PREVIOUS_RUNS_DIR(self):
        """Per-model cached fixed-lead Open-Meteo previous-runs forecasts."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "weather_previous_runs"

    @property
    def WEATHER_FORECAST_SNAPSHOT_DIR(self):
        """Live Open-Meteo forecast snapshots archived with fetch times."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "weather_forecast_snapshots"

    @property
    def NET_GRID_MODEL_FILE(self):
        """Fitted component net-grid model used by shadow backtests."""
        self._ensure_initialized()
        return get_data_dir() / "analysis" / "net_grid_model" / "model.json"

    @property
    def LIVE_COMPONENT_MODEL_FILE(self):
        """Component model fitted on all recent data for live preview."""
        self._ensure_initialized()
        return (
            get_data_dir()
            / "analysis"
            / "net_grid_model"
            / "live_model.json"
        )

    @property
    def WEATHER_FORECAST_HISTORY_FILE(self):
        """Tidy historical-forecast weather CSV for shadow backtests."""
        self._ensure_initialized()
        return (
            get_data_dir() / "analysis" / "weather_forecast_history.csv.gz"
        )

    @property
    def WEATHER_ARCHIVE_FILE(self):
        """Tidy archive/reanalysis weather CSV for actual-weather comparisons."""
        self._ensure_initialized()
        return get_data_dir() / "analysis" / "weather_history.csv.gz"

    @property
    def INFLUX_ANALYSIS_FILE(self):
        """Stable tidy Influx range export for the automatic live model fit."""
        self._ensure_initialized()
        return get_data_dir() / "analysis" / "influx_analysis.csv.gz"

    @property
    def LIVE_MODEL_FIT_DIR(self):
        """Directory holding the daily live-model fit job and status."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "live_model_fit"

    @property
    def LOCAL_WEATHER_DIR(self):
        """Append-only local weather observations, one JSONL per day."""
        self._ensure_initialized()
        return get_data_dir() / "state" / "local_weather"

    LOCAL_WEATHER_ENABLED = property(
        lambda self: bool(
            self._get_config_value("local_weather", "enabled", False)
        ),
        lambda self, value: self._set_config_value(
            "local_weather", "enabled", bool(value)
        ),
    )

    LOCAL_WEATHER_INGEST_TOKEN = property(
        lambda self: self._get_config_value(
            "local_weather", "ingest_token", ""
        ),
        lambda self, value: self._set_config_value(
            "local_weather", "ingest_token", value
        ),
    )

    LOCAL_WEATHER_TIMEZONE = property(
        lambda self: self._get_config_value(
            "local_weather", "timezone", "Europe/London"
        ),
        lambda self, value: self._set_config_value(
            "local_weather", "timezone", value
        ),
    )

    @staticmethod
    def _bool_setting(value, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return default

    def _live_model_int(
        self, key: str, default: int, minimum: int, maximum: int
    ) -> int:
        value = self.get(f"live_model.{key}", default)
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = default
        return max(minimum, min(maximum, number))

    LIVE_MODEL_AUTO_ENABLED = property(
        lambda self: self._bool_setting(
            self.get("live_model.auto_enabled", True), True
        ),
        lambda self, value: self._set_config_value(
            "live_model", "auto_enabled", self._bool_setting(value, True)
        ),
    )

    def _set_live_model_int(
        self, key: str, value, minimum: int, maximum: int
    ) -> None:
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = None
        if number is not None:
            number = max(minimum, min(maximum, number))
        self._set_config_value("live_model", key, number)

    LIVE_MODEL_FIT_HOUR = property(
        lambda self: self._live_model_int("fit_hour", 3, 0, 23),
        lambda self, value: self._set_live_model_int(
            "fit_hour", value, 0, 23
        ),
    )

    LIVE_MODEL_MIN_DAYS = property(
        lambda self: self._live_model_int("min_days", 14, 1, 365),
        lambda self, value: self._set_live_model_int(
            "min_days", value, 1, 365
        ),
    )

    LIVE_MODEL_HISTORY_DAYS = property(
        lambda self: self._live_model_int("history_days", 400, 7, 2000),
        lambda self, value: self._set_live_model_int(
            "history_days", value, 7, 2000
        ),
    )

    LIVE_MODEL_HISTOGRAM_ENABLED = property(
        lambda self: self._bool_setting(
            self.get("live_model.heatpump_histogram_enabled", False),
            False,
        ),
        lambda self, value: self._set_config_value(
            "live_model",
            "heatpump_histogram_enabled",
            self._bool_setting(value, False),
        ),
    )

    @staticmethod
    def _schedule_lines(value) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw_lines = value.splitlines()
        elif isinstance(value, (list, tuple)):
            raw_lines = [
                line
                for item in value
                for line in str(item).splitlines()
            ]
        else:
            return []
        return [line.strip() for line in raw_lines if line.strip()]

    def _heatpump_schedule_lines(self, key: str) -> list[str]:
        return self._schedule_lines(
            self.get(f"heatpump_schedule.{key}", [])
        )

    def _set_heatpump_schedule_lines(self, key: str, value) -> None:
        self._set_config_value(
            "heatpump_schedule", key, self._schedule_lines(value)
        )

    HEATPUMP_DHW_WINDOWS = property(
        lambda self: self._heatpump_schedule_lines("dhw_windows"),
        lambda self, value: self._set_heatpump_schedule_lines(
            "dhw_windows", value
        ),
    )

    HEATPUMP_LEGIONELLA_WINDOWS = property(
        lambda self: self._heatpump_schedule_lines(
            "legionella_windows"
        ),
        lambda self, value: self._set_heatpump_schedule_lines(
            "legionella_windows", value
        ),
    )

    def _optional_weather_float(
        self, key: str, minimum: float, maximum: float
    ) -> Optional[float]:
        """Read an optional numeric weather setting.

        There are deliberately no defaults for the location or panel
        geometry.  A missing or invalid value means "weather is not
        configured", not "use a guess".
        """
        value = self.get(f"weather.{key}", None)
        if value is None or value == "":
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not (minimum <= number <= maximum):
            return None
        return number

    def _set_optional_weather_float(
        self,
        key: str,
        value,
        minimum: float,
        maximum: float,
    ) -> None:
        if value is None or value == "":
            self._set_config_value("weather", key, None)
            return
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = None
        if number is not None and not (minimum <= number <= maximum):
            number = None
        self._set_config_value("weather", key, number)

    # Weather location and panel geometry.  Azimuth is degrees clockwise
    # from north (0=N, 90=E, 180=S, 270=W); tilt is degrees from horizontal.
    WEATHER_LATITUDE = property(
        lambda self: self._optional_weather_float("latitude", -90.0, 90.0),
        lambda self, value: self._set_optional_weather_float(
            "latitude", value, -90.0, 90.0
        ),
    )

    WEATHER_LONGITUDE = property(
        lambda self: self._optional_weather_float(
            "longitude", -180.0, 180.0
        ),
        lambda self, value: self._set_optional_weather_float(
            "longitude", value, -180.0, 180.0
        ),
    )

    WEATHER_PANEL_AZIMUTH = property(
        lambda self: self._optional_weather_float(
            "panel_azimuth", 0.0, 360.0
        ),
        lambda self, value: self._set_optional_weather_float(
            "panel_azimuth", value, 0.0, 360.0
        ),
    )

    WEATHER_PANEL_TILT = property(
        lambda self: self._optional_weather_float(
            "panel_tilt", 0.0, 90.0
        ),
        lambda self, value: self._set_optional_weather_float(
            "panel_tilt", value, 0.0, 90.0
        ),
    )

    WEATHER_ARRAY_KWP = property(
        lambda self: self._optional_weather_float(
            "array_kwp", 0.01, 1000.0
        ),
        lambda self, value: self._set_optional_weather_float(
            "array_kwp", value, 0.01, 1000.0
        ),
    )

    WEATHER_INVERTER_LIMIT_KW = property(
        lambda self: self._optional_weather_float(
            "inverter_limit_kw", 0.01, 1000.0
        ),
        lambda self, value: self._set_optional_weather_float(
            "inverter_limit_kw", value, 0.01, 1000.0
        ),
    )

    SOLAR_MODEL_CONFIGURED = property(
        lambda self: self.WEATHER_CONFIGURED
        and (not self.SOLAR_MONITORED or self.WEATHER_ARRAY_KWP is not None)
    )

    WEATHER_CONFIGURED = property(
        lambda self: all(
            value is not None
            for value in (
                self.WEATHER_LATITUDE,
                self.WEATHER_LONGITUDE,
                self.WEATHER_PANEL_AZIMUTH,
                self.WEATHER_PANEL_TILT,
            )
        )
    )

    WEATHER_FORECAST_MODEL = property(
        lambda self: str(
            self.get("weather.forecast_model", "best_match")
            or "best_match"
        ).strip(),
        lambda self, value: self._set_config_value(
            "weather",
            "forecast_model",
            str(value or "best_match").strip() or "best_match",
        ),
    )

    @staticmethod
    def _normalise_solar_shading_model(value) -> str:
        selected = str(value or "scalar").strip().lower()
        return (
            selected
            if selected in ("scalar", "direct_diffuse")
            else "scalar"
        )

    WEATHER_SOLAR_SHADING_MODEL = property(
        lambda self: self._normalise_solar_shading_model(
            self.get("weather.solar_shading_model", "scalar")
        ),
        lambda self, value: self._set_config_value(
            "weather",
            "solar_shading_model",
            self._normalise_solar_shading_model(value),
        ),
    )

    def _load_config(self) -> Dict[str, Any]:
        """Load configuration from YAML file."""
        try:
            if self.CONFIG_FILE.exists():
                with self.CONFIG_FILE.open('r') as f:
                    config = yaml.safe_load(f)
                    print(f"Debug: Loaded config from {self.CONFIG_FILE}", file=sys.stderr)

                    # Handle backward compatibility for use_simulator flag
                    # If Wallbox URL is defined but use_simulator flag is missing, default to False
                    if "wallbox" in config and config["wallbox"].get("url") and "use_simulator" not in config["wallbox"]:
                        config["wallbox"]["use_simulator"] = False
                        print(f"Debug: Wallbox URL found but no use_simulator flag, defaulting to False", file=sys.stderr)

                    # Handle backward compatibility for IOCTGO target SoC parameter
                    # If old parameter exists but new one doesn't, migrate the value
                    if ("tariffs" in config and "ioctgo" in config["tariffs"] and 
                        "target_soc_at_cheap_start" in config["tariffs"]["ioctgo"] and
                        "target_soc_at_bulk_discharge_end" not in config["tariffs"]["ioctgo"]):
                        config["tariffs"]["ioctgo"]["target_soc_at_bulk_discharge_end"] = config["tariffs"]["ioctgo"]["target_soc_at_cheap_start"]
                        print(f"Debug: Migrated IOCTGO target_soc_at_cheap_start to target_soc_at_bulk_discharge_end", file=sys.stderr)

                    # Clean up any duplicate dotted keys that may have been created by older versions
                    # For example, remove 'tariffs.ioctgo' if 'tariffs' with 'ioctgo' subkey exists
                    self._cleanup_duplicate_config_keys(config)

                    # Split the old startup tariff selector into a startup
                    # mode (SMART/FREE RUN) plus the tariff preset.  Keep the
                    # legacy key so an older binary can still read the file.
                    charging = config.get("charging")
                    if isinstance(charging, dict) and "startup_mode" not in charging:
                        legacy = charging.get("startup_state", "FREERUN")
                        charging["startup_mode"] = (
                            "FREERUN"
                            if str(legacy).upper() == "FREERUN"
                            else "SMART"
                        )

                    return config
            print(f"Error: Config file not found: {self.CONFIG_FILE}", file=sys.stderr)
            return {}
        except Exception as e:
            print(f"Error: Failed to load config: {e}", file=sys.stderr)
            return {}

    def _cleanup_duplicate_config_keys(self, config_dict: Dict[str, Any]):
        """Remove duplicate config entries that were created by older versions of the code.

        This handles cases where dotted keys like 'tariffs.ioctgo' were incorrectly
        created as top-level keys instead of nested structures.
        """
        # Find all keys that contain dots
        dotted_keys = [key for key in config_dict.keys() if '.' in key]
        
        for dotted_key in dotted_keys:
            # Split the dotted key to see its path
            path_parts = dotted_key.split('.')
            
            # For example, if we have a key 'tariffs.ioctgo' which should be 'tariffs' -> 'ioctgo'
            # we'll check if the parent path ('tariffs') already has the nested structure
            if len(path_parts) >= 2:
                parent_key = path_parts[0]
                nested_key = path_parts[1]
                
                # If the parent key exists in config and has the nested key,
                # and the dotted key also exists, remove the dotted key
                # (the dotted key would have been incorrectly created by old code)
                if (parent_key in config_dict and 
                    isinstance(config_dict[parent_key], dict) and 
                    nested_key in config_dict[parent_key] and
                    dotted_key in config_dict):
                    # Remove the old dotted key as it represents duplicate data
                    del config_dict[dotted_key]
                    print(f"Debug: Removed duplicate config key '{dotted_key}'", file=sys.stderr)

    def get(self, key: str, default: Any = None) -> Any:
        """Get a value from config with dot notation support."""
        self._ensure_initialized()
        keys = key.split('.')
        value = self._config_data
        for k in keys:
            if isinstance(value, dict):
                value = value.get(k, default)
            else:
                return default
        return value

    def _get_config_value(self, section: str, key: str, default: Any) -> Any:
        """Generic getter for config values"""
        self._ensure_initialized()
        return self.get(f"{section}.{key}", default)

    def _set_config_value(self, section: str, key: str, value: Any):
        """Generic setter for config values with dot notation support"""
        self._ensure_initialized()
        # Split both section and key to handle nested sections properly
        section_parts = section.split('.')
        all_keys = section_parts + [key]
        
        # Navigate to the parent of the target key
        config_ref = self._config_data
        for k in all_keys[:-1]:  # Go to parent section
            if k not in config_ref:
                config_ref[k] = {}
            config_ref = config_ref[k]
        
        # Set the final value
        config_ref[all_keys[-1]] = value

    @staticmethod
    def _as_int(value: Any, default: int) -> int:
        """Coerce a setting to a whole number.

        SoC targets, thresholds and margin sizes are whole percentages.  The
        web form only submits integers, but the YAML can be edited by hand, so
        coercion here keeps a fractional value from leaking into the decision
        line (where ``44.6%`` used to render as "45% < 45%").
        """
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _as_float(value: Any, default: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return number if math.isfinite(number) else default

    def _get_config_int(self, section: str, key: str, default: int) -> int:
        """Read a whole-number setting, coercing a hand-edited float."""
        return self._as_int(self._get_config_value(section, key, default), default)

    def _set_config_int(self, section: str, key: str, value: Any, default: int) -> int:
        """Store a whole-number setting and return the coerced value."""
        coerced = self._as_int(value, default)
        self._set_config_value(section, key, coerced)
        return coerced

    # Charging section properties
    STARTUP_STATE = property(
        lambda self: self._get_config_value("charging", "startup_state", "FREERUN"),
        lambda self, value: self._set_config_value("charging", "startup_state", value)
    )

    def _default_startup_mode(self) -> str:
        """Derive the new startup mode from a legacy ``startup_state``."""
        legacy = str(
            self._get_config_value(
                "charging", "startup_state", "FREERUN"
            )
        ).upper()
        return "FREERUN" if legacy == "FREERUN" else "SMART"

    def _get_startup_mode(self) -> str:
        mode = str(
            self._get_config_value(
                "charging",
                "startup_mode",
                self._default_startup_mode(),
            )
        ).upper()
        return mode if mode in ("SMART", "FREERUN") else "SMART"

    def _set_startup_mode(self, value) -> str:
        mode = str(value or "SMART").strip().upper()
        if mode not in ("SMART", "FREERUN"):
            mode = "SMART"
        self._set_config_value("charging", "startup_mode", mode)
        return mode

    STARTUP_MODE = property(_get_startup_mode, _set_startup_mode)

    def _smart_tariff(self) -> str:
        """The tariff controller selected by the price preset.

        New configs use the preset as the single tariff selector.  A legacy
        config with no ``tariffs.preset`` keeps its old ``startup_state``
        tariff so an upgrade does not silently change controller.
        """
        from evse_controller.price_tiers import PRESET_TARIFF

        preset_key = self.get("tariffs.preset", None)
        if preset_key:
            return PRESET_TARIFF.get(
                str(preset_key), "IOCTGO_AGILEOUT"
            )
        legacy = str(self.STARTUP_STATE or "").upper()
        if legacy in {
            "OCTGO",
            "IOCTGO",
            "IOCTGO_AGILEOUT",
            "COSY",
            "FLUX",
        }:
            return legacy
        return PRESET_TARIFF.get(
            self.TARIFF_PRESET, "IOCTGO_AGILEOUT"
        )

    SMART_TARIFF = property(_smart_tariff)

    #: Only Intelligent Octopus Go uses supplier-scheduled OCPP charging.
    #: Standard Go, Cosy and Flux must not auto-trigger OCPP.
    def _auto_ocpp_supported(self) -> bool:
        from evse_controller.price_tiers import OCPP_PRESETS

        return self.TARIFF_PRESET in OCPP_PRESETS

    AUTO_OCPP_SUPPORTED = property(_auto_ocpp_supported)

    # -- automatic OCPP handoff ------------------------------------------
    #
    # The supplier handoff is useful periodically even when the heuristic
    # would otherwise keep control.  A frequency longer than 30 days is
    # clamped by the scheduler because the handoff must happen at least that
    # often.

    OCPP_AUTO_ENABLED = property(
        lambda self: self._get_config_value(
            "ocpp", "auto_enabled", False
        ),
        lambda self, value: self._set_config_value(
            "ocpp", "auto_enabled", value
        )
    )

    OCPP_AUTO_FREQUENCY_DAYS = property(
        lambda self: self._get_config_int(
            "ocpp", "frequency_days", 7
        ),
        lambda self, value: self._set_config_int(
            "ocpp", "frequency_days", value, 7
        )
    )

    OCPP_AUTO_DURATION_SLOTS = property(
        lambda self: self._get_config_int(
            "ocpp", "duration_slots", 2
        ),
        lambda self, value: self._set_config_int(
            "ocpp", "duration_slots", value, 2
        )
    )

    OCPP_AUTO_WINDOW_START = property(
        lambda self: self._get_config_value(
            "ocpp", "window_start", "23:30"
        ),
        lambda self, value: self._set_config_value(
            "ocpp", "window_start", value
        )
    )

    OCPP_AUTO_WINDOW_END = property(
        lambda self: self._get_config_value(
            "ocpp", "window_end", "05:30"
        ),
        lambda self, value: self._set_config_value(
            "ocpp", "window_end", value
        )
    )

    #: Hand the Wallbox to OCPP during planned idle slots.  The switch times
    #: are randomised inside the slot run; this replaces the old SoC/time
    #: smart-OCPP trigger.
    OCPP_IDLE_ENABLED = property(
        lambda self: bool(
            self._get_config_value("ocpp", "idle_enabled", False)
        ),
        lambda self, value: self._set_config_value(
            "ocpp", "idle_enabled", bool(value)
        ),
    )

    #: Apply the same randomised switch window to automatic OCPP sessions.
    OCPP_AUTO_RANDOMISE = property(
        lambda self: bool(
            self._get_config_value("ocpp", "auto_randomise", False)
        ),
        lambda self, value: self._set_config_value(
            "ocpp", "auto_randomise", bool(value)
        ),
    )

    #: Learning mode: ``off`` disables the planner, ``preview`` records the
    #: dynamic-programming plan without changing control, and
    #: ``control_hist``/``control_comp`` put the DP in control.
    LEARNING_MODE = property(
        lambda self: self._get_config_value(
            "learning", "mode", "preview"
        ),
        lambda self, value: self._set_config_value(
            "learning", "mode", value
        )
    )

    #: Experimental hybrid discharge arcs.  ``off`` keeps the normal fixed
    #: and pure-follow arcs; ``aggressive`` adds floor-plus-follow arcs that
    #: use the +0.5 A aggressive bias above the selected floor.
    LEARNING_HYBRID_DISCHARGE = property(
        lambda self: self._get_config_value(
            "learning", "hybrid_discharge", "off"
        ),
        lambda self, value: self._set_config_value(
            "learning", "hybrid_discharge", value
        )
    )

    #: Let a live house-load spike replace an idle DP action with discharge.
    #: Disable it when the live measurement should not override the plan; the
    #: solar-spike override is independent and remains available.
    LIVE_LOAD_SPIKE_OVERRIDE = property(
        lambda self: self._bool_setting(
            self.get("control.live_load_spike_override", True), True
        ),
        lambda self, value: self._set_config_value(
            "control",
            "live_load_spike_override",
            self._bool_setting(value, True),
        ),
    )

    #: Dashboard command buttons use the supplied illustrations by default.
    #: Users who prefer words can switch to the text abbreviations.
    UI_USE_ICON_BUTTONS = property(
        lambda self: self._get_config_value(
            "ui", "use_icon_buttons", True
        ),
        lambda self, value: self._set_config_value(
            "ui", "use_icon_buttons", value
        )
    )

    MAX_CHARGE_PERCENT = property(
        lambda self: self._get_config_int(
            "charging", "max_charge_percent", 97
        ),
        lambda self, value: self._set_config_int(
            "charging", "max_charge_percent", value, 97
        )
    )

    SOLAR_PERIOD_MAX_CHARGE = property(
        lambda self: self._get_config_int("charging", "solar_period_max_charge", 80),
        lambda self, value: self._set_config_int("charging", "solar_period_max_charge", value, 80)
    )

    # Logging section properties
    FILE_LOGGING = property(
        lambda self: self._get_config_value("logging", "file_level", "INFO"),
        lambda self, value: self._set_config_value("logging", "file_level", value)
    )

    CONSOLE_LOGGING = property(
        lambda self: self._get_config_value("logging", "console_level", "WARNING"),
        lambda self, value: self._set_config_value("logging", "console_level", value)
    )

    # -- Dual addressing helpers ----------------------------------------

    def _device_ip(self, address_section: str, raw_url: str) -> str:
        stored = self._get_config_value(address_section, "ip", "")
        if stored:
            return str(stored).strip()
        return str(raw_url).strip() if is_ipv4(raw_url) else ""

    def _device_hostname(self, address_section: str, raw_url: str) -> str:
        stored = self._get_config_value(address_section, "hostname", "")
        if stored:
            return str(stored).strip()
        text = str(raw_url or "").strip()
        if text and not is_ipv4(text) and text.lower() not in (
            "simulator",
            "localhost",
        ):
            return text
        return ""

    def _device_identity(
        self,
        address_section: str,
        kind: str,
        hostname: str,
        serial: str = "",
    ) -> str:
        stored = self._get_config_value(address_section, "identity", "")
        if stored:
            return normalize_identity(kind, stored)
        if serial:
            return normalize_identity(kind, serial)
        return normalize_identity(kind, hostname)

    def _device_prefer_ip(self, address_section: str) -> bool:
        return bool(
            self._get_config_value(address_section, "prefer_ip", True)
        )

    def _device_current_url(
        self, address_section: str, raw_url: str
    ) -> str:
        ip = self._device_ip(address_section, raw_url)
        hostname = self._device_hostname(address_section, raw_url)
        if self._device_prefer_ip(address_section) and ip:
            return ip
        if hostname:
            return hostname
        return ip or str(raw_url or "").strip()

    def _set_device_url(
        self,
        address_section: str,
        section: str,
        url_key: str,
        value,
    ) -> str:
        text = str(value or "").strip()
        self._set_config_value(section, url_key, text)
        if not text:
            self._set_config_value(address_section, "ip", "")
            self._set_config_value(address_section, "hostname", "")
            return text
        if text.lower() in ("simulator", "localhost"):
            return text
        if is_ipv4(text):
            self._set_config_value(address_section, "ip", text)
        else:
            self._set_config_value(address_section, "hostname", text)
            self._set_config_value(address_section, "ip", "")
        return text

    # Wallbox section properties
    def _get_wallbox_url(self) -> str:
        raw = self._get_config_value("wallbox", "url", "")
        return self._device_current_url("wallbox.address", raw)

    def _set_wallbox_url(self, value) -> str:
        return self._set_device_url(
            "wallbox.address", "wallbox", "url", value
        )

    WALLBOX_URL = property(_get_wallbox_url, _set_wallbox_url)

    WALLBOX_IP = property(
        lambda self: self._device_ip(
            "wallbox.address", self._get_config_value("wallbox", "url", "")
        ),
        lambda self, value: self._set_config_value(
            "wallbox.address", "ip", str(value or "").strip()
        ),
    )

    WALLBOX_HOSTNAME = property(
        lambda self: self._device_hostname(
            "wallbox.address", self._get_config_value("wallbox", "url", "")
        ),
        lambda self, value: self._set_config_value(
            "wallbox.address", "hostname", str(value or "").strip()
        ),
    )

    WALLBOX_IDENTITY = property(
        lambda self: self._device_identity(
            "wallbox.address",
            "wallbox",
            self.WALLBOX_HOSTNAME,
            str(self.WALLBOX_SERIAL or ""),
        ),
        lambda self, value: self._set_config_value(
            "wallbox.address",
            "identity",
            normalize_identity("wallbox", value),
        ),
    )

    WALLBOX_PREFER_IP = property(
        lambda self: self._device_prefer_ip("wallbox.address"),
        lambda self, value: self._set_config_value(
            "wallbox.address", "prefer_ip", bool(value)
        ),
    )

    WALLBOX_USERNAME = property(
        lambda self: self._get_config_value("wallbox", "username", ""),
        lambda self, value: self._set_config_value("wallbox", "username", value)
    )

    WALLBOX_PASSWORD = property(
        lambda self: self._get_config_value("wallbox", "password", ""),
        lambda self, value: self._set_config_value("wallbox", "password", value)
    )

    WALLBOX_SERIAL = property(
        lambda self: self._get_config_value("wallbox", "serial", None),
        lambda self, value: self._set_config_value("wallbox", "serial", value)
    )

    WALLBOX_MAX_CHARGE_CURRENT = property(
        lambda self: self._get_config_value("wallbox", "max_charge_current", 32),
        lambda self, value: self._set_config_value("wallbox", "max_charge_current", value)
    )

    WALLBOX_MAX_DISCHARGE_CURRENT = property(
        lambda self: self._get_config_value("wallbox", "max_discharge_current", 32),
        lambda self, value: self._set_config_value("wallbox", "max_discharge_current", value)
    )

    #: Allow the configured current/power caps to exceed the limits detected
    #: from the device.  Normally the detected limits are a ceiling; this is
    #: an escape hatch for a register that is known to be wrong.
    WALLBOX_LIMIT_OVERRIDE = property(
        lambda self: bool(
            self._get_config_value("wallbox", "limit_override", False)
        ),
        lambda self, value: self._set_config_value(
            "wallbox", "limit_override", bool(value)
        ),
    )

    WALLBOX_MIN_CHARGE_CURRENT = property(
        lambda self: self._get_config_value("wallbox", "min_charge_current", 3),
        lambda self, value: self._set_config_value("wallbox", "min_charge_current", value)
    )

    WALLBOX_MIN_DISCHARGE_CURRENT = property(
        lambda self: self._get_config_value("wallbox", "min_discharge_current", 3),
        lambda self, value: self._set_config_value("wallbox", "min_discharge_current", value)
    )

    #: Whether the load-following 0 A start/stop hysteresis is active.
    WALLBOX_START_STOP_HYSTERESIS_ENABLED = property(
        lambda self: bool(
            self._get_config_value(
                "wallbox", "start_stop_hysteresis_enabled", True
            )
        ),
        lambda self, value: self._set_config_value(
            "wallbox", "start_stop_hysteresis_enabled", bool(value)
        ),
    )

    #: Start/stop deadband for the load-following 0 A decision, in amps.  A
    #: stopped direction requires the tariff threshold plus this band before
    #: it starts; once running it stops at the unmodified tariff threshold.
    #: It never alters the chosen non-zero current, only 0 A <-> active.
    WALLBOX_START_STOP_HYSTERESIS_A = property(
        lambda self: float(
            self._get_config_value("wallbox", "start_stop_hysteresis_a", 0.2)
        ),
        lambda self, value: self._set_config_value(
            "wallbox", "start_stop_hysteresis_a", float(value)
        ),
    )

    #: Nominal grid voltage used by the planner's load-to-current model and
    #: as the fallback when no live voltage sample is available.  Live
    #: activation thresholds still use the measured voltage.  240 V is the
    #: historical default; set 220 or 230 V for other European supplies.
    WALLBOX_NOMINAL_VOLTAGE = property(
        lambda self: self._get_config_value("wallbox", "nominal_voltage", 240),
        lambda self, value: self._set_config_value("wallbox", "nominal_voltage", value)
    )

    # Intelligent Octopus Go tariff parameters
    IOCTGO_BATTERY_CAPACITY_KWH = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "battery_capacity_kwh", 59),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "battery_capacity_kwh", value)
    )

    IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END = property(
        lambda self: self._get_config_int("tariffs.ioctgo", "target_soc_at_bulk_discharge_end", 60),
        lambda self, value: self._set_config_int("tariffs.ioctgo", "target_soc_at_bulk_discharge_end", value, 60)
    )

    IOCTGO_BULK_DISCHARGE_START_TIME = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "bulk_discharge_start_time", "16:00"),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "bulk_discharge_start_time", value)
    )

    IOCTGO_BULK_DISCHARGE_END_TIME = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "bulk_discharge_end_time", "19:00"),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "bulk_discharge_end_time", value)
    )

    IOCTGO_ENABLE_BULK_DISCHARGE = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "enable_bulk_discharge", True),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "enable_bulk_discharge", value)
    )

    IOCTGO_SOC_THRESHOLD_FOR_STRATEGY = property(
        lambda self: self._get_config_int("tariffs.ioctgo", "soc_threshold_for_strategy", 50),
        lambda self, value: self._set_config_int("tariffs.ioctgo", "soc_threshold_for_strategy", value, 50)
    )

    IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC = property(
        lambda self: self._get_config_int("tariffs.ioctgo", "grid_import_threshold_high_soc", 0),
        lambda self, value: self._set_config_int("tariffs.ioctgo", "grid_import_threshold_high_soc", value, 0)
    )

    IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC = property(
        lambda self: self._get_config_int("tariffs.ioctgo", "grid_import_threshold_low_soc", 720),
        lambda self, value: self._set_config_int("tariffs.ioctgo", "grid_import_threshold_low_soc", value, 720)
    )

    IOCTGO_SMART_OCPP_OPERATION = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "smart_ocpp_operation", True),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "smart_ocpp_operation", value)
    )

    IOCTGO_OCPP_ENABLE_SOC_THRESHOLD = property(
        lambda self: self._get_config_int("tariffs.ioctgo", "ocpp_enable_soc_threshold", 30),
        lambda self, value: self._set_config_int("tariffs.ioctgo", "ocpp_enable_soc_threshold", value, 30)
    )

    IOCTGO_OCPP_DISABLE_SOC_THRESHOLD = property(
        lambda self: self._get_config_int("tariffs.ioctgo", "ocpp_disable_soc_threshold", 95),
        lambda self, value: self._set_config_int("tariffs.ioctgo", "ocpp_disable_soc_threshold", value, 95)
    )

    IOCTGO_OCPP_ENABLE_TIME = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "ocpp_enable_time", "23:30"),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "ocpp_enable_time", value)
    )

    IOCTGO_OCPP_DISABLE_TIME = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "ocpp_disable_time", "11:00"),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "ocpp_disable_time", value)
    )

    # Octopus Agile Outgoing region
    OCTOPUS_REGION = property(
        lambda self: self._get_config_value("octopus", "region", "K"),
        lambda self, value: self._set_config_value("octopus", "region", value)
    )

    # Agile import is a versioned Octopus product.  Keep the current product
    # as the default, but allow a config override when Octopus publishes a
    # newer version.
    OCTOPUS_AGILE_IMPORT_PRODUCT = property(
        lambda self: self._get_config_value(
            "octopus", "agile_import_product", None
        )
        or self._default_agile_import_product(),
        lambda self, value: self._set_config_value(
            "octopus", "agile_import_product", value
        ),
    )

    @staticmethod
    def _default_agile_import_product() -> str:
        from evse_controller.tariffs.octopus.agile_rates import (
            DEFAULT_AGILE_IMPORT_PRODUCT,
        )

        return DEFAULT_AGILE_IMPORT_PRODUCT

    # SoC floors for discharge and export.  All three are explicit percentages;
    # none is an offset from another floor.  The effective order is always
    # ``hard <= buffer <= bulk``:
    #
    # * hard   - physical protection reserve; nothing discharges or exports
    #            below it, and it cannot be configured below 25%.
    # * buffer - the lower discretionary floor.  House and grid-load coverage
    #            may spend down to it, with either conservative or aggressive
    #            discharge.  The DP uses this as its one discretionary floor.
    # * bulk   - the higher discretionary floor.  Planned bulk and priority
    #            exports stop here.
    #
    # The getters clamp each floor against the one below it, so a hand-edited
    # YAML file cannot invert the order.
    def _ioctgo_soc_setting(self, key: str) -> Optional[int]:
        """Read an explicit SoC limit, or ``None`` when it is not configured."""
        value = self.get(f"tariffs.ioctgo.{key}", None)
        if value is None:
            return None
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _hardware_min_discharge_percent() -> int:
        """The hardware discharge floor, used as the default absolute floor."""
        try:
            from evse_controller.drivers.evse.hardware_limits import (
                get_hardware_limits,
            )

            return int(
                round(
                    get_hardware_limits().min_discharge_soc_percent
                )
            )
        except Exception:
            return 25

    @staticmethod
    def _hardware_max_charge_percent() -> int:
        """The hardware charge ceiling, used as the default absolute cap."""
        try:
            from evse_controller.drivers.evse.hardware_limits import (
                get_hardware_limits,
            )

            return int(
                round(
                    get_hardware_limits().max_charge_soc_percent
                )
            )
        except Exception:
            return 97

    def _min_discharge_percent(self) -> int:
        raw = self._get_config_value(
            "charging", "min_discharge_percent", None
        )
        if raw is None:
            # Migration: the old key lived under tariffs.ioctgo.
            raw = self._ioctgo_soc_setting("hard_floor_soc")
        if raw is None:
            raw = self._ioctgo_soc_setting("absolute_min_soc_percent")
        if raw is None:
            raw = self._hardware_min_discharge_percent()
        return max(
            self._hardware_min_discharge_percent(),
            min(100, self._as_int(raw, 25)),
        )

    def _buffer_floor_soc(self) -> int:
        raw = self._ioctgo_soc_setting("buffer_floor_soc")
        if raw is None:
            raw = self._ioctgo_soc_setting("conservative_soc_lower_limit")
        if raw is None:
            legacy_target = self._ioctgo_soc_setting(
                "min_agile_discharge_soc"
            )
            if legacy_target is None:
                legacy_target = self._ioctgo_soc_setting(
                    "aggressive_soc_lower_limit"
                )
            if legacy_target is None:
                raw = self.MIN_DISCHARGE_PERCENT + 5
            else:
                margin = self._as_int(
                    self._get_config_value(
                        "tariffs.ioctgo",
                        "house_load_margin_percent",
                        5,
                    ),
                    5,
                )
                raw = legacy_target - max(0, margin)
        return max(
            self.MIN_DISCHARGE_PERCENT,
            min(self.MAX_CHARGE_PERCENT, self._as_int(raw, 30)),
        )

    def _bulk_floor_soc(self) -> int:
        raw = self._ioctgo_soc_setting("bulk_floor_soc")
        if raw is None:
            raw = self._ioctgo_soc_setting("aggressive_soc_lower_limit")
        if raw is None:
            raw = self._ioctgo_soc_setting("min_agile_discharge_soc")
        if raw is None:
            raw = self.BUFFER_FLOOR_SOC + 5
        return max(
            self.BUFFER_FLOOR_SOC,
            min(self.MAX_CHARGE_PERCENT, self._as_int(raw, 35)),
        )

    def _bulk_ceiling_soc(self) -> int:
        raw = self._get_config_value(
            "tariffs.ioctgo", "bulk_ceiling_soc", None
        )
        if raw is None:
            raw = self._hardware_max_charge_percent() - 10
        return max(
            self.BULK_FLOOR_SOC,
            min(self.MAX_CHARGE_PERCENT, self._as_int(raw, 87)),
        )

    def _buffer_ceiling_soc(self) -> int:
        raw = self._get_config_value(
            "tariffs.ioctgo", "buffer_ceiling_soc", None
        )
        if raw is None:
            raw = self._hardware_max_charge_percent() - 5
        return max(
            self.BULK_CEILING_SOC,
            min(self.MAX_CHARGE_PERCENT, self._as_int(raw, 92)),
        )

    #: Absolute discharge floor for all discharge and export.  The old
    #: ``tariffs.ioctgo.hard_floor_soc`` key is still read during migration.
    MIN_DISCHARGE_PERCENT = property(
        _min_discharge_percent,
        lambda self, value: self._set_config_int(
            "charging",
            "min_discharge_percent",
            max(
                self._hardware_min_discharge_percent(),
                min(100, self._as_int(value, 25)),
            ),
            25,
        ),
    )

    #: Backwards-compatible Python alias.  Configuration is written only
    #: under ``charging.min_discharge_percent``.
    HARD_FLOOR_SOC = property(
        lambda self: self.MIN_DISCHARGE_PERCENT,
        lambda self, value: setattr(self, "MIN_DISCHARGE_PERCENT", value),
    )

    BUFFER_FLOOR_SOC = property(
        _buffer_floor_soc,
        lambda self, value: self._set_config_int(
            "tariffs.ioctgo",
            "buffer_floor_soc",
            max(
                self.MIN_DISCHARGE_PERCENT,
                min(self.MAX_CHARGE_PERCENT, self._as_int(value, 30)),
            ),
            self.MIN_DISCHARGE_PERCENT,
        ),
    )

    BULK_FLOOR_SOC = property(
        _bulk_floor_soc,
        lambda self, value: self._set_config_int(
            "tariffs.ioctgo",
            "bulk_floor_soc",
            max(
                self.BUFFER_FLOOR_SOC,
                min(self.MAX_CHARGE_PERCENT, self._as_int(value, 35)),
            ),
            self.BUFFER_FLOOR_SOC,
        ),
    )

    BULK_CEILING_SOC = property(
        _bulk_ceiling_soc,
        lambda self, value: self._set_config_int(
            "tariffs.ioctgo",
            "bulk_ceiling_soc",
            max(
                self.BULK_FLOOR_SOC,
                min(self.MAX_CHARGE_PERCENT, self._as_int(value, 87)),
            ),
            self.BULK_FLOOR_SOC,
        ),
    )

    BUFFER_CEILING_SOC = property(
        _buffer_ceiling_soc,
        lambda self, value: self._set_config_int(
            "tariffs.ioctgo",
            "buffer_ceiling_soc",
            max(
                self.BULK_CEILING_SOC,
                min(self.MAX_CHARGE_PERCENT, self._as_int(value, 92)),
            ),
            self.BULK_CEILING_SOC,
        ),
    )

    #: Soft SoC comfort band for the DP.  Off by default.  The band is a
    #: preference, not a constraint; penalties are linear in this version.
    SOFT_SOC_ENABLED = property(
        lambda self: bool(
            self._get_config_value("planner.soft_soc", "enabled", False)
        ),
        lambda self, value: self._set_config_value(
            "planner.soft_soc", "enabled", bool(value)
        ),
    )

    SOFT_SOC_FLOOR_PERCENT = property(
        lambda self: self._get_config_int(
            "planner.soft_soc", "floor_percent", 50
        ),
        lambda self, value: self._set_config_int(
            "planner.soft_soc", "floor_percent", value, 50
        ),
    )

    SOFT_SOC_CEILING_PERCENT = property(
        lambda self: self._get_config_int(
            "planner.soft_soc", "ceiling_percent", 80
        ),
        lambda self, value: self._set_config_int(
            "planner.soft_soc", "ceiling_percent", value, 80
        ),
    )

    SOFT_SOC_LOW_PENALTY_P_PER_PERCENT_PER_SLOT = property(
        lambda self: self._as_float(
            self._get_config_value(
                "planner.soft_soc",
                "low_penalty_p_per_percent_per_slot",
                0.1,
            ),
            0.1,
        ),
        lambda self, value: self._set_config_value(
            "planner.soft_soc",
            "low_penalty_p_per_percent_per_slot",
            self._as_float(value, 0.1),
        ),
    )

    SOFT_SOC_HIGH_PENALTY_P_PER_PERCENT_PER_SLOT = property(
        lambda self: self._as_float(
            self._get_config_value(
                "planner.soft_soc",
                "high_penalty_p_per_percent_per_slot",
                0.1,
            ),
            0.1,
        ),
        lambda self, value: self._set_config_value(
            "planner.soft_soc",
            "high_penalty_p_per_percent_per_slot",
            self._as_float(value, 0.1),
        ),
    )

    SOFT_SOC_MAX_PENALTY_P_PER_SLOT = property(
        lambda self: self._as_float(
            self._get_config_value(
                "planner.soft_soc", "max_penalty_p_per_slot", 3.0
            ),
            3.0,
        ),
        lambda self, value: self._set_config_value(
            "planner.soft_soc",
            "max_penalty_p_per_slot",
            self._as_float(value, 3.0),
        ),
    )

    #: SoC grid resolution for the DP planner in percentage points.  Offered
    #: values are 0.1% (1001 states, default), 0.25% (401 states), 0.5%
    #: (201 states) and 1% (101 states).
    @staticmethod
    def _soc_step_percent_value(value: Any = None) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.1
        if abs(number - 1.0) < 1e-9:
            return 1.0
        if abs(number - 0.5) < 1e-9:
            return 0.5
        if abs(number - 0.25) < 1e-9:
            return 0.25
        if abs(number - 0.1) < 1e-9:
            return 0.1
        return 0.1

    #: Experimental unified conditional-arc DP solver.  When enabled, the
    #: planner evaluates one threshold-derived charge/discharge arc per state
    #: instead of the legacy follow-arc families.
    PLANNER_GENERAL_ARCS_ENABLED = property(
        lambda self: bool(
            self._get_config_value(
                "planner", "general_arcs_enabled", False
            )
        ),
        lambda self, value: self._set_config_value(
            "planner", "general_arcs_enabled", bool(value)
        ),
    )

    PLANNER_SOC_STEP_PERCENT = property(
        lambda self: self._soc_step_percent_value(
            self._get_config_value(
                "planner", "soc_step_percent", 0.1
            )
        ),
        lambda self, value: self._set_config_value(
            "planner",
            "soc_step_percent",
            self._soc_step_percent_value(value),
        ),
    )

    #: Number of half-hour slots before the ready-by time in which the
    #: readiness discharge floor rises to target + 0.5 pp.  One slot is the
    #: default; the setting is deliberately tucked away in the advanced
    #: configuration because most users should never need to change it.
    READINESS_GUARD_SLOTS = property(
        lambda self: max(
            1,
            self._get_config_int(
                "planner.readiness", "guard_slots", 1
            ),
        ),
        lambda self, value: self._set_config_int(
            "planner.readiness",
            "guard_slots",
            max(1, self._as_int(value, 1)),
            1,
        ),
    )

    # Maximum export power for Agile Outgoing (kW).  Default is the non-derated
    # Wallbox nameplate (7.2 kW).  The export decision is additionally capped by
    # the measured AC power at the configured discharge current, so a derated
    # 16 A unit plans ~3.534 kW while a 32 A unit plans ~7.07 kW.
    MAX_EXPORT_POWER_KW = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "max_export_power_kw", 7.2),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "max_export_power_kw", value)
    )

    # Agile Outgoing export slot SoC loss percentage (per 30-min slot, 0 = use calculated value)
    IOCTGO_EXPORT_SLOT_SOC_LOSS_PERCENT = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "export_slot_soc_loss_percent", 0),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "export_slot_soc_loss_percent", value)
    )

    # Agile Outgoing non-export (load-following) slot SoC loss percentage (per 30-min slot)
    IOCTGO_NON_EXPORT_SLOT_SOC_LOSS_PERCENT = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "non_export_slot_soc_loss_percent", 1.0),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "non_export_slot_soc_loss_percent", value)
    )

    # Agile Outgoing full-charge (free-import) slot SoC gain percentage (per
    # 30-min slot, 0 = use calculated value from charge power and efficiency)
    IOCTGO_FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = property(
        lambda self: self._get_config_value("tariffs.ioctgo", "full_charge_slot_soc_gain_percent", 0),
        lambda self, value: self._set_config_value("tariffs.ioctgo", "full_charge_slot_soc_gain_percent", value)
    )

    # Minimum profit margin, p/kWh delivered, required before the controller
    # will cycle the battery or export.  This is a policy hurdle, not a
    # measured degradation figure: it covers marginal wear plus unmodelled
    # actuation/forecast overheads.  The DP will use the same value as a
    # provision in its arc cost.  Set to 0 to optimise purely on the measured
    # efficiency model.
    IOCTGO_MIN_PROFIT_MARGIN_P_PER_KWH = property(
        lambda self: self._get_config_value(
            "tariffs.ioctgo", "min_profit_margin_p_per_kwh", 0.3
        ),
        lambda self, value: self._set_config_value(
            "tariffs.ioctgo", "min_profit_margin_p_per_kwh", value
        )
    )

    # EV consumption estimate for EV Away windows.  The value is the car's
    # typical miles per kWh; the margin covers climate control, wind, terrain
    # and other effects we do not ask the user to model.
    def _ev_miles_per_kwh(self) -> float:
        raw = self._get_config_value("ev", "miles_per_kwh", 3.5)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 3.5
        return value if value > 0 else 3.5

    def _set_ev_miles_per_kwh(self, value) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 3.5
        if number <= 0:
            number = 3.5
        number = round(number, 3)
        self._set_config_value("ev", "miles_per_kwh", number)
        return number

    EV_MILES_PER_KWH = property(
        _ev_miles_per_kwh, _set_ev_miles_per_kwh
    )

    def _ev_away_margin_percent(self) -> float:
        raw = self._get_config_value("ev", "away_margin_percent", 10.0)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 10.0
        return max(0.0, min(100.0, value))

    def _set_ev_away_margin_percent(self, value) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 10.0
        number = max(0.0, min(100.0, number))
        self._set_config_value("ev", "away_margin_percent", number)
        return number

    EV_AWAY_MARGIN_PERCENT = property(
        _ev_away_margin_percent, _set_ev_away_margin_percent
    )

    # Wallbox simulator properties
    USE_WALLBOX_SIMULATOR = property(
        lambda self: self._get_config_value("wallbox", "use_simulator", False),
        lambda self, value: self._set_config_value("wallbox", "use_simulator", value)
    )

    SIMULATOR_INITIAL_BATTERY_LEVEL = property(
        lambda self: self._get_config_value("wallbox.simulator", "initial_battery_level", 80),
        lambda self, value: self._set_config_value("wallbox.simulator", "initial_battery_level", value)
    )

    SIMULATOR_BATTERY_CAPACITY_KWH = property(
        lambda self: self._get_config_value("wallbox.simulator", "battery_capacity_kwh", 50),
        lambda self, value: self._set_config_value("wallbox.simulator", "battery_capacity_kwh", value)
    )

    SIMULATOR_SPEED = property(
        lambda self: self._get_config_value("wallbox.simulator", "simulation_speed", 60),
        lambda self, value: self._set_config_value("wallbox.simulator", "simulation_speed", value)
    )

    # Shelly section properties
    def _get_shelly_primary_url(self) -> str:
        raw = self._get_config_value("shelly", "primary_url", "")
        return self._device_current_url("shelly.primary_address", raw)

    def _set_shelly_primary_url(self, value) -> str:
        return self._set_device_url(
            "shelly.primary_address", "shelly", "primary_url", value
        )

    def _get_shelly_secondary_url(self) -> str:
        raw = self._get_config_value("shelly", "secondary_url", "")
        return self._device_current_url("shelly.secondary_address", raw)

    def _set_shelly_secondary_url(self, value) -> str:
        return self._set_device_url(
            "shelly.secondary_address", "shelly", "secondary_url", value
        )

    SHELLY_PRIMARY_URL = property(
        _get_shelly_primary_url, _set_shelly_primary_url
    )
    SHELLY_SECONDARY_URL = property(
        _get_shelly_secondary_url, _set_shelly_secondary_url
    )

    SHELLY_PRIMARY_IP = property(
        lambda self: self._device_ip(
            "shelly.primary_address",
            self._get_config_value("shelly", "primary_url", ""),
        ),
        lambda self, value: self._set_config_value(
            "shelly.primary_address", "ip", str(value or "").strip()
        ),
    )
    SHELLY_PRIMARY_HOSTNAME = property(
        lambda self: self._device_hostname(
            "shelly.primary_address",
            self._get_config_value("shelly", "primary_url", ""),
        ),
        lambda self, value: self._set_config_value(
            "shelly.primary_address", "hostname", str(value or "").strip()
        ),
    )
    SHELLY_PRIMARY_IDENTITY = property(
        lambda self: self._device_identity(
            "shelly.primary_address",
            "shelly",
            self.SHELLY_PRIMARY_HOSTNAME,
        ),
        lambda self, value: self._set_config_value(
            "shelly.primary_address",
            "identity",
            normalize_identity("shelly", value),
        ),
    )
    SHELLY_PRIMARY_PREFER_IP = property(
        lambda self: self._device_prefer_ip("shelly.primary_address"),
        lambda self, value: self._set_config_value(
            "shelly.primary_address", "prefer_ip", bool(value)
        ),
    )

    SHELLY_SECONDARY_IP = property(
        lambda self: self._device_ip(
            "shelly.secondary_address",
            self._get_config_value("shelly", "secondary_url", ""),
        ),
        lambda self, value: self._set_config_value(
            "shelly.secondary_address", "ip", str(value or "").strip()
        ),
    )
    SHELLY_SECONDARY_HOSTNAME = property(
        lambda self: self._device_hostname(
            "shelly.secondary_address",
            self._get_config_value("shelly", "secondary_url", ""),
        ),
        lambda self, value: self._set_config_value(
            "shelly.secondary_address", "hostname", str(value or "").strip()
        ),
    )
    SHELLY_SECONDARY_IDENTITY = property(
        lambda self: self._device_identity(
            "shelly.secondary_address",
            "shelly",
            self.SHELLY_SECONDARY_HOSTNAME,
        ),
        lambda self, value: self._set_config_value(
            "shelly.secondary_address",
            "identity",
            normalize_identity("shelly", value),
        ),
    )
    SHELLY_SECONDARY_PREFER_IP = property(
        lambda self: self._device_prefer_ip("shelly.secondary_address"),
        lambda self, value: self._set_config_value(
            "shelly.secondary_address", "prefer_ip", bool(value)
        ),
    )

    SHELLY_GRID_DEVICE = property(
        lambda self: self._get_config_value("shelly.grid", "device", "primary"),
        lambda self, value: self._set_config_value("shelly.grid", "device", value)
    )

    SHELLY_GRID_CHANNEL = property(
        lambda self: self._get_config_value("shelly.grid", "channel", 1),
        lambda self, value: self._set_config_value("shelly.grid", "channel", value)
    )

    SHELLY_EVSE_DEVICE = property(
        lambda self: self._get_config_value("shelly.evse", "device", ""),
        lambda self, value: self._set_config_value("shelly.evse", "device", value)
    )

    SHELLY_EVSE_CHANNEL = property(
        lambda self: self._get_config_value("shelly.evse", "channel", None),
        lambda self, value: self._set_config_value("shelly.evse", "channel", value)
    )

    SOLAR_AVAILABLE = property(
        lambda self: bool(
            self._get_config_value("shelly.solar", "available", False)
        ),
        lambda self, value: self._set_config_value(
            "shelly.solar", "available", bool(value)
        ),
    )

    SOLAR_MONITOR_DEVICE = property(
        lambda self: self._get_config_value("shelly.solar", "device", ""),
        lambda self, value: self._set_config_value(
            "shelly.solar", "device", value
        ),
    )

    SOLAR_MONITOR_CHANNEL = property(
        lambda self: self._get_config_value(
            "shelly.solar", "channel", None
        ),
        lambda self, value: self._set_config_value(
            "shelly.solar", "channel", value
        ),
    )

    SOLAR_MONITORED = property(
        lambda self: self.SOLAR_AVAILABLE
        and bool(self.SOLAR_MONITOR_DEVICE)
        and self.SOLAR_MONITOR_CHANNEL in (1, 2)
    )

    HEATPUMP_AVAILABLE = property(
        lambda self: bool(
            self._get_config_value("shelly.heatpump", "available", False)
        ),
        lambda self, value: self._set_config_value(
            "shelly.heatpump", "available", bool(value)
        ),
    )

    HEATPUMP_MONITOR_DEVICE = property(
        lambda self: self._get_config_value("shelly.heatpump", "device", ""),
        lambda self, value: self._set_config_value(
            "shelly.heatpump", "device", value
        ),
    )

    HEATPUMP_MONITOR_CHANNEL = property(
        lambda self: self._get_config_value(
            "shelly.heatpump", "channel", None
        ),
        lambda self, value: self._set_config_value(
            "shelly.heatpump", "channel", value
        ),
    )

    HEATPUMP_MONITORED = property(
        lambda self: self.HEATPUMP_AVAILABLE
        and bool(self.HEATPUMP_MONITOR_DEVICE)
        and self.HEATPUMP_MONITOR_CHANNEL in (1, 2)
    )

    # InfluxDB section properties
    INFLUXDB_ENABLED = property(
        lambda self: self._get_config_value("influxdb", "enabled", False),
        lambda self, value: self._set_config_value("influxdb", "enabled", value)
    )

    INFLUXDB_URL = property(
        lambda self: self._get_config_value("influxdb", "url", "http://localhost:8086"),
        lambda self, value: self._set_config_value("influxdb", "url", value)
    )

    INFLUXDB_TOKEN = property(
        lambda self: self._get_config_value("influxdb", "token", ""),
        lambda self, value: self._set_config_value("influxdb", "token", value)
    )

    INFLUXDB_ORG = property(
        lambda self: self._get_config_value("influxdb", "org", ""),
        lambda self, value: self._set_config_value("influxdb", "org", value)
    )

    INFLUXDB_BUCKET = property(
        lambda self: self._get_config_value("influxdb", "bucket", "powerlog"),
        lambda self, value: self._set_config_value("influxdb", "bucket", value)
    )

    # MQTT section
    MQTT_BROKER = property(
        lambda self: self._get_config_value("mqtt", "url", ""),
        lambda self, value: self._set_config_value("mqtt", "url", value)
    )

    MQTT_PORT = property(
        lambda self: self._get_config_value("mqtt", "port", 1883),
        lambda self, value: self._set_config_value("mqtt", "port", value)
    )

    MQTT_USER = property(
        lambda self: self._get_config_value("mqtt", "username", ""),
        lambda self, value: self._set_config_value("mqtt", "username", value)
    )

    MQTT_PASS = property(
        lambda self: self._get_config_value("mqtt", "password", ""),
        lambda self, value: self._set_config_value("mqtt", "password", value)
    )

    MQTT_CLIENT_ID = property(
        lambda self: self._get_config_value("mqtt", "client_id", "wbquasar"),
        lambda self, value: self._set_config_value("mqtt", "client_id", value)
    )

    MQTT_TLS_ENABLED = property(
        lambda self: self._get_config_value("mqtt", "tls_enabled", False),
        lambda self, value: self._set_config_value("mqtt", "tls_enabled", value)
    )

    IMPORT_HIGH = property(
        lambda self: self._get_config_value("import", "high", 30),
        lambda self, value: self._set_config_value("import", "high", value)
    )

    IMPORT_LOW = property(
        lambda self: self._get_config_value("import", "low", 10),
        lambda self, value: self._set_config_value("import", "low", value)
    )

    EXPORT_HIGH = property(
        lambda self: self._get_config_value("export", "high", 12),
        lambda self, value: self._set_config_value("export", "high", value)
    )

    EXPORT_MID = property(
        lambda self: self._get_config_value("export", "mid", 8),
        lambda self, value: self._set_config_value("export", "mid", value)
    )

    # -- three-tier price table ------------------------------------------
    #
    # Existing installs keep using import.high/mid/low and export.high/mid/low.
    # The new ``prices`` block makes the standard/cheap/peak role explicit and
    # adds optional window overrides.  A preset supplies the windows, so a
    # normal install edits only these six prices.

    TARIFF_PRESET = property(
        lambda self: self._get_config_value(
            "tariffs", "preset", self._default_price_preset()
        ),
        lambda self, value: self._set_config_value("tariffs", "preset", value)
    )

    EXPORT_SOURCE = property(
        lambda self: self._get_config_value("tariffs", "export_source", None),
        lambda self, value: self._set_config_value(
            "tariffs", "export_source", value
        )
    )

    IMPORT_STANDARD_P = property(
        lambda self: self._get_config_value(
            "prices.import", "standard",
            self._preset_default_price("import", "standard"),
        ),
        lambda self, value: self._set_config_value(
            "prices.import", "standard", value
        )
    )

    IMPORT_CHEAP_P = property(
        lambda self: self._get_config_value(
            "prices.import", "cheap",
            self._preset_default_price("import", "cheap"),
        ),
        lambda self, value: self._set_config_value(
            "prices.import", "cheap", value
        )
    )

    IMPORT_PEAK_P = property(
        lambda self: self._get_config_value(
            "prices.import", "peak",
            self._preset_default_price("import", "peak"),
        ),
        lambda self, value: self._set_config_value(
            "prices.import", "peak", value
        )
    )

    EXPORT_STANDARD_P = property(
        lambda self: self._get_config_value(
            "prices.export", "standard",
            self._preset_default_price("export", "standard"),
        ),
        lambda self, value: self._set_config_value(
            "prices.export", "standard", value
        )
    )

    EXPORT_CHEAP_P = property(
        lambda self: self._get_config_value(
            "prices.export", "cheap",
            self._preset_default_price("export", "cheap"),
        ),
        lambda self, value: self._set_config_value(
            "prices.export", "cheap", value
        )
    )

    EXPORT_PEAK_P = property(
        lambda self: self._get_config_value(
            "prices.export", "peak",
            self._preset_default_price("export", "peak"),
        ),
        lambda self, value: self._set_config_value(
            "prices.export", "peak", value
        )
    )

    IMPORT_CHEAP_WINDOWS = property(
        lambda self: self._get_config_value(
            "prices.import", "cheap_windows", None
        ),
        lambda self, value: self._set_config_value(
            "prices.import", "cheap_windows", value
        )
    )

    IMPORT_PEAK_WINDOWS = property(
        lambda self: self._get_config_value(
            "prices.import", "peak_windows", None
        ),
        lambda self, value: self._set_config_value(
            "prices.import", "peak_windows", value
        )
    )

    EXPORT_CHEAP_WINDOWS = property(
        lambda self: self._get_config_value(
            "prices.export", "cheap_windows", None
        ),
        lambda self, value: self._set_config_value(
            "prices.export", "cheap_windows", value
        )
    )

    EXPORT_PEAK_WINDOWS = property(
        lambda self: self._get_config_value(
            "prices.export", "peak_windows", None
        ),
        lambda self, value: self._set_config_value(
            "prices.export", "peak_windows", value
        )
    )

    def _default_price_preset(self) -> str:
        """The preset that matches the configured tariff, for old configs."""
        return {
            "OCTGO": "octopus_go",
            "IOCTGO": "iog_outgoing",
            "IOCTGO_AGILEOUT": "iog_agile",
            "COSY": "cosy",
            "FLUX": "flux",
        }.get(self.STARTUP_STATE, "iog_agile")

    def _preset_default_price(self, side: str, tier: str) -> float:
        """Starter price for a first run, or the legacy value for old configs.

        An old config has no ``tariffs.preset`` key, so it keeps the rates it
        already stores under ``import.high/low`` and ``export.mid/high``.  Once
        a preset is chosen explicitly, that preset's starter prices apply until
        the user saves the ``prices`` block.
        """
        legacy = {
            ("import", "standard"): self.IMPORT_HIGH,
            ("import", "cheap"): self.IMPORT_LOW,
            ("import", "peak"): self.IMPORT_HIGH,
            ("export", "standard"): self.EXPORT_MID,
            ("export", "cheap"): self.EXPORT_MID,
            ("export", "peak"): self.EXPORT_HIGH,
        }.get((side, tier), 0.0)

        if (
            self.get("tariffs.preset", None) is None
            and self._default_price_preset() == "iog_agile"
        ):
            # The original IOctGo installs stored their rates in the legacy
            # import/export bands.  Keep honouring those until a preset is
            # chosen explicitly.
            return legacy

        from evse_controller.price_tiers import PRESETS

        preset = PRESETS.get(self.TARIFF_PRESET)
        if preset is not None:
            prices = (
                preset.default_import_prices
                if side == "import"
                else preset.default_export_prices
            )
            if tier in prices:
                return prices[tier]
        # A hand-edited unknown preset still needs a safe number; the table
        # builder will reject the preset name with a clear message.
        return legacy

    def build_price_table(self):
        """Resolve the configured preset, prices and window overrides."""
        from evse_controller.price_tiers import build_price_table

        return build_price_table(
            self.TARIFF_PRESET,
            {
                "standard": self.IMPORT_STANDARD_P,
                "cheap": self.IMPORT_CHEAP_P,
                "peak": self.IMPORT_PEAK_P,
            },
            {
                "standard": self.EXPORT_STANDARD_P,
                "cheap": self.EXPORT_CHEAP_P,
                "peak": self.EXPORT_PEAK_P,
            },
            import_windows={
                "cheap": self.IMPORT_CHEAP_WINDOWS,
                "peak": self.IMPORT_PEAK_WINDOWS,
            },
            export_windows={
                "cheap": self.EXPORT_CHEAP_WINDOWS,
                "peak": self.EXPORT_PEAK_WINDOWS,
            },
            export_source=self.EXPORT_SOURCE,
        )

    def set_price_windows(self, side: str, tier: str, windows) -> None:
        """Store or clear a window override.

        An empty value removes the key so the preset's structure applies
        again, rather than persisting a misleading empty list.
        """
        key = f"{tier}_windows"
        section = f"prices.{side}"
        if windows:
            self._set_config_value(section, key, list(windows))
            return
        container = self.get(section, None)
        if isinstance(container, dict):
            container.pop(key, None)

    def _migrate_legacy_soc_keys(self) -> None:
        """Move the old hard-floor key to charging.min_discharge_percent.

        The legacy key is never written again.  If both keys are present the
        new one wins; if only the old one is present it is copied across.
        """
        tariffs = self._config_data.get("tariffs")
        ioctgo = tariffs.get("ioctgo") if isinstance(tariffs, dict) else None
        legacy = None
        if isinstance(ioctgo, dict):
            legacy = ioctgo.get("hard_floor_soc")
        if legacy is None:
            return
        charging = self._config_data.setdefault("charging", {})
        if not isinstance(charging, dict):
            charging = {}
            self._config_data["charging"] = charging
        if "min_discharge_percent" not in charging:
            charging["min_discharge_percent"] = self.MIN_DISCHARGE_PERCENT
        ioctgo.pop("hard_floor_soc", None)

    def save(self):
        """Save configuration to YAML file with backup."""
        self._migrate_legacy_soc_keys()
        config_path = get_config_file()
        backup_path = config_path.with_suffix('.yaml.bak')

        # Create backup of existing config if it exists
        if config_path.exists():
            backup_path.write_text(config_path.read_text())

        # Ensure parent directory exists
        config_path.parent.mkdir(parents=True, exist_ok=True)

        # Save new configuration
        try:
            with config_path.open('w') as f:
                yaml.dump(self._config_data, f, default_flow_style=False)
        except Exception as e:
            # If save fails and backup exists, restore from backup
            if backup_path.exists():
                config_path.write_text(backup_path.read_text())
            raise e

    def as_dict(self) -> dict:
        """Return the current configuration as a dictionary."""
        return {
            'wallbox': {
                'url': self.WALLBOX_URL,
                'use_simulator': self.USE_WALLBOX_SIMULATOR,
                'simulator': {
                    'initial_battery_level': (
                        self.SIMULATOR_INITIAL_BATTERY_LEVEL
                    ),
                    'battery_capacity_kwh': (
                        self.SIMULATOR_BATTERY_CAPACITY_KWH
                    ),
                    'simulation_speed': self.SIMULATOR_SPEED,
                },
                'username': self.WALLBOX_USERNAME,
                'password': self.WALLBOX_PASSWORD,
                'serial': self.WALLBOX_SERIAL,
                'max_charge_current': self.WALLBOX_MAX_CHARGE_CURRENT,
                'max_discharge_current': self.WALLBOX_MAX_DISCHARGE_CURRENT,
                'limit_override': self.WALLBOX_LIMIT_OVERRIDE,
                'min_charge_current': self.WALLBOX_MIN_CHARGE_CURRENT,
                'min_discharge_current': self.WALLBOX_MIN_DISCHARGE_CURRENT,
                'start_stop_hysteresis_enabled': (
                    self.WALLBOX_START_STOP_HYSTERESIS_ENABLED
                ),
                'start_stop_hysteresis_a': self.WALLBOX_START_STOP_HYSTERESIS_A,
                'nominal_voltage': self.WALLBOX_NOMINAL_VOLTAGE,
                'address': {
                    'ip': self.WALLBOX_IP,
                    'hostname': self.WALLBOX_HOSTNAME,
                    'identity': self.WALLBOX_IDENTITY,
                    'prefer_ip': self.WALLBOX_PREFER_IP,
                },
            },
            'ev': {
                'miles_per_kwh': self.EV_MILES_PER_KWH,
                'away_margin_percent': self.EV_AWAY_MARGIN_PERCENT,
            },
            'shelly': {
                'primary_url': self.SHELLY_PRIMARY_URL,
                'secondary_url': self.SHELLY_SECONDARY_URL,
                'primary_address': {
                    'ip': self.SHELLY_PRIMARY_IP,
                    'hostname': self.SHELLY_PRIMARY_HOSTNAME,
                    'identity': self.SHELLY_PRIMARY_IDENTITY,
                    'prefer_ip': self.SHELLY_PRIMARY_PREFER_IP,
                },
                'secondary_address': {
                    'ip': self.SHELLY_SECONDARY_IP,
                    'hostname': self.SHELLY_SECONDARY_HOSTNAME,
                    'identity': self.SHELLY_SECONDARY_IDENTITY,
                    'prefer_ip': self.SHELLY_SECONDARY_PREFER_IP,
                },
                'grid': {
                    'device': self.SHELLY_GRID_DEVICE,
                    'channel': self.SHELLY_GRID_CHANNEL
                },
                'evse': {
                    'device': self.SHELLY_EVSE_DEVICE,
                    'channel': self.SHELLY_EVSE_CHANNEL
                },
                'solar': {
                    'available': self.SOLAR_AVAILABLE,
                    'device': self.SOLAR_MONITOR_DEVICE,
                    'channel': self.SOLAR_MONITOR_CHANNEL,
                },
                'heatpump': {
                    'available': self.HEATPUMP_AVAILABLE,
                    'device': self.HEATPUMP_MONITOR_DEVICE,
                    'channel': self.HEATPUMP_MONITOR_CHANNEL,
                },
                'channels': self._get_channels_dict()
            },
            'influxdb': {
                'enabled': self.INFLUXDB_ENABLED,
                'url': self.INFLUXDB_URL,
                'token': self.INFLUXDB_TOKEN,
                'org': self.INFLUXDB_ORG,
                'bucket': self.INFLUXDB_BUCKET
            },
            'mqtt': {
                'broker': self.MQTT_BROKER,
                'port': self.MQTT_PORT,
                'username': self.MQTT_USER,
                'password': self.MQTT_PASS,
                'client_id': self.MQTT_CLIENT_ID,
                'tls_enabled': self.MQTT_TLS_ENABLED
            },
            'charging': {
                'min_discharge_percent': self.MIN_DISCHARGE_PERCENT,
                'max_charge_percent': self.MAX_CHARGE_PERCENT,
                'solar_period_max_charge': self.SOLAR_PERIOD_MAX_CHARGE,
                'startup_mode': self.STARTUP_MODE
            },
            'tariffs': {
                'preset': self.TARIFF_PRESET,
                'export_source': self.EXPORT_SOURCE,
                'smart_tariff': self.SMART_TARIFF,
                'ioctgo': {
                    'battery_capacity_kwh': self.IOCTGO_BATTERY_CAPACITY_KWH,
                    'target_soc_at_bulk_discharge_end': self.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END,
                    'bulk_discharge_start_time': self.IOCTGO_BULK_DISCHARGE_START_TIME,
                    'bulk_discharge_end_time': self.IOCTGO_BULK_DISCHARGE_END_TIME,
                    'enable_bulk_discharge': self.IOCTGO_ENABLE_BULK_DISCHARGE,
                    'soc_threshold_for_strategy': self.IOCTGO_SOC_THRESHOLD_FOR_STRATEGY,
                    'buffer_floor_soc': self.BUFFER_FLOOR_SOC,
                    'buffer_ceiling_soc': self.BUFFER_CEILING_SOC,
                    'bulk_floor_soc': self.BULK_FLOOR_SOC,
                    'bulk_ceiling_soc': self.BULK_CEILING_SOC,
                    'max_export_power_kw': self.MAX_EXPORT_POWER_KW,
                    'export_slot_soc_loss_percent': self.IOCTGO_EXPORT_SLOT_SOC_LOSS_PERCENT,
                    'non_export_slot_soc_loss_percent': self.IOCTGO_NON_EXPORT_SLOT_SOC_LOSS_PERCENT,
                    'full_charge_slot_soc_gain_percent': self.IOCTGO_FULL_CHARGE_SLOT_SOC_GAIN_PERCENT,
                    'min_profit_margin_p_per_kwh': self.IOCTGO_MIN_PROFIT_MARGIN_P_PER_KWH,
                    'grid_import_threshold_high_soc': self.IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC,
                    'grid_import_threshold_low_soc': self.IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC,
                    'smart_ocpp_operation': self.IOCTGO_SMART_OCPP_OPERATION,
                    'ocpp_enable_soc_threshold': self.IOCTGO_OCPP_ENABLE_SOC_THRESHOLD,
                    'ocpp_disable_soc_threshold': self.IOCTGO_OCPP_DISABLE_SOC_THRESHOLD,
                    'ocpp_enable_time': self.IOCTGO_OCPP_ENABLE_TIME,
                    'ocpp_disable_time': self.IOCTGO_OCPP_DISABLE_TIME
                }
            },
            'octopus': {
                'region': self.OCTOPUS_REGION,
                'agile_import_product': self.OCTOPUS_AGILE_IMPORT_PRODUCT,
            },
            'weather': {
                'latitude': self.WEATHER_LATITUDE,
                'longitude': self.WEATHER_LONGITUDE,
                'panel_azimuth': self.WEATHER_PANEL_AZIMUTH,
                'panel_tilt': self.WEATHER_PANEL_TILT,
                'array_kwp': self.WEATHER_ARRAY_KWP,
                'inverter_limit_kw': self.WEATHER_INVERTER_LIMIT_KW,
                'forecast_model': self.WEATHER_FORECAST_MODEL,
                'solar_shading_model': self.WEATHER_SOLAR_SHADING_MODEL,
            },
            'live_model': {
                'auto_enabled': self.LIVE_MODEL_AUTO_ENABLED,
                'fit_hour': self.LIVE_MODEL_FIT_HOUR,
                'min_days': self.LIVE_MODEL_MIN_DAYS,
                'history_days': self.LIVE_MODEL_HISTORY_DAYS,
                'heatpump_histogram_enabled': (
                    self.LIVE_MODEL_HISTOGRAM_ENABLED
                ),
            },
            'heatpump_schedule': {
                'dhw_windows': self.HEATPUMP_DHW_WINDOWS,
                'legionella_windows': self.HEATPUMP_LEGIONELLA_WINDOWS,
            },
            'local_weather': {
                'enabled': self.LOCAL_WEATHER_ENABLED,
                'ingest_token': self.LOCAL_WEATHER_INGEST_TOKEN,
                'timezone': self.LOCAL_WEATHER_TIMEZONE,
            },
            'planner': {
                'soft_soc': {
                    'enabled': self.SOFT_SOC_ENABLED,
                    'floor_percent': self.SOFT_SOC_FLOOR_PERCENT,
                    'ceiling_percent': self.SOFT_SOC_CEILING_PERCENT,
                    'low_penalty_p_per_percent_per_slot': (
                        self.SOFT_SOC_LOW_PENALTY_P_PER_PERCENT_PER_SLOT
                    ),
                    'high_penalty_p_per_percent_per_slot': (
                        self.SOFT_SOC_HIGH_PENALTY_P_PER_PERCENT_PER_SLOT
                    ),
                    'max_penalty_p_per_slot': (
                        self.SOFT_SOC_MAX_PENALTY_P_PER_SLOT
                    ),
                },
                'readiness': {
                    'guard_slots': self.READINESS_GUARD_SLOTS,
                },
                'soc_step_percent': self.PLANNER_SOC_STEP_PERCENT,
                'general_arcs_enabled': self.PLANNER_GENERAL_ARCS_ENABLED,
            },
            'logging': {
                'file_level': self.FILE_LOGGING,
                'console_level': self.CONSOLE_LOGGING
            },
            'import': {
                'high': self.IMPORT_HIGH,
                'low': self.IMPORT_LOW
            },
            'export': {
                'high': self.EXPORT_HIGH,
                'mid': self.EXPORT_MID
            },
            'prices': {
                'import': {
                    'standard': self.IMPORT_STANDARD_P,
                    'cheap': self.IMPORT_CHEAP_P,
                    'peak': self.IMPORT_PEAK_P,
                    'cheap_windows': self.IMPORT_CHEAP_WINDOWS,
                    'peak_windows': self.IMPORT_PEAK_WINDOWS,
                },
                'export': {
                    'standard': self.EXPORT_STANDARD_P,
                    'cheap': self.EXPORT_CHEAP_P,
                    'peak': self.EXPORT_PEAK_P,
                    'cheap_windows': self.EXPORT_CHEAP_WINDOWS,
                    'peak_windows': self.EXPORT_PEAK_WINDOWS,
                },
            },
            'ocpp': {
                'auto_enabled': self.OCPP_AUTO_ENABLED,
                'frequency_days': self.OCPP_AUTO_FREQUENCY_DAYS,
                'duration_slots': self.OCPP_AUTO_DURATION_SLOTS,
                'window_start': self.OCPP_AUTO_WINDOW_START,
                'window_end': self.OCPP_AUTO_WINDOW_END,
                'idle_enabled': self.OCPP_IDLE_ENABLED,
                'auto_randomise': self.OCPP_AUTO_RANDOMISE,
            },
            'learning': {
                'mode': self.LEARNING_MODE,
                'hybrid_discharge': self.LEARNING_HYBRID_DISCHARGE,
            },
            'control': {
                'live_load_spike_override': self.LIVE_LOAD_SPIKE_OVERRIDE,
            },
            'ui': {
                'use_icon_buttons': self.UI_USE_ICON_BUTTONS,
            }
        }

    # Channel-related methods
    def _get_channels_dict(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Get a complete channel configuration.

        The configured file can contain only the devices or channels that have
        been touched (the setup wizard, for example, creates just the assigned
        grid/EVSE channel).  The configuration page renders both Shelly
        devices, so fill the missing entries with defaults instead of
        returning a partial dict that makes the template fail.
        """
        self._ensure_initialized()
        defaults = {
            "channel1": {
                "name": "Channel 1",
                "abbreviation": "Ch1",
                "in_use": True,
                "power_scale": 1.0,
            },
            "channel2": {
                "name": "Channel 2",
                "abbreviation": "Ch2",
                "in_use": True,
                "power_scale": 1.0,
            },
        }
        shelly = self._config_data.get("shelly", {})
        configured = (
            shelly.get("channels", {}) if isinstance(shelly, dict) else {}
        )
        channels: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for device in ("primary", "secondary"):
            device_config = configured.get(device) or {}
            channels[device] = {}
            for channel_key, channel_default in defaults.items():
                channel_config = device_config.get(channel_key) or {}
                channels[device][channel_key] = {
                    **channel_default,
                    **channel_config,
                }
        return channels

    def get_channel_name(self, device: str, channel: int) -> str:
        """Get the name for a specific channel.

        Args:
            device: 'primary' or 'secondary'
            channel: 1 or 2

        Returns:
            The channel name or a default if not configured
        """
        self._ensure_initialized()
        channel_key = f"channel{channel}"
        try:
            name = self._config_data["shelly"]["channels"][device][channel_key]["name"]
        except (KeyError, TypeError):
            return f"Channel {channel}"
        name = str(name or "").strip()
        return name or f"Channel {channel}"

    def get_channel_abbreviation(self, device: str, channel: int) -> str:
        """Get the abbreviation for a specific channel.

        Args:
            device: 'primary' or 'secondary'
            channel: 1 or 2

        Returns:
            The channel abbreviation or a default if not configured
        """
        self._ensure_initialized()
        channel_key = f"channel{channel}"
        try:
            abbr = self._config_data["shelly"]["channels"][device][channel_key]["abbreviation"]
        except (KeyError, TypeError):
            return f"Ch{channel}"
        abbr = str(abbr or "").strip()
        return abbr or f"Ch{channel}"

    def is_channel_in_use(self, device: str, channel: int) -> bool:
        """Check if a specific channel is in use.

        Args:
            device: 'primary' or 'secondary'
            channel: 1 or 2

        Returns:
            True if the channel is in use, False otherwise
        """
        self._ensure_initialized()
        channel_key = f"channel{channel}"
        try:
            return self._config_data["shelly"]["channels"][device][channel_key]["in_use"]
        except (KeyError, TypeError):
            # For backward compatibility, assume all channels are in use
            return True

    def set_channel_name(self, device: str, channel: int, name: str):
        """Set the name for a specific channel.

        Args:
            device: 'primary' or 'secondary'
            channel: 1 or 2
            name: The name to set
        """
        self._ensure_initialized()
        self._ensure_channel_structure(device, channel)
        channel_key = f"channel{channel}"
        self._config_data["shelly"]["channels"][device][channel_key]["name"] = str(
            name or ""
        ).strip()

    def set_channel_abbreviation(self, device: str, channel: int, abbreviation: str):
        """Set the abbreviation for a specific channel.

        Args:
            device: 'primary' or 'secondary'
            channel: 1 or 2
            abbreviation: The abbreviation to set
        """
        self._ensure_initialized()
        self._ensure_channel_structure(device, channel)
        channel_key = f"channel{channel}"
        self._config_data["shelly"]["channels"][device][channel_key]["abbreviation"] = str(
            abbreviation or ""
        ).strip()

    def set_channel_in_use(self, device: str, channel: int, in_use: bool):
        """Set whether a specific channel is in use.

        Args:
            device: 'primary' or 'secondary'
            channel: 1 or 2
            in_use: True if the channel is in use, False otherwise
        """
        self._ensure_initialized()
        self._ensure_channel_structure(device, channel)
        channel_key = f"channel{channel}"
        self._config_data["shelly"]["channels"][device][channel_key]["in_use"] = in_use

    def get_channel_power_scale(self, device: str, channel: int) -> float:
        """Get the calibration scaling factor for a Shelly channel."""
        self._ensure_initialized()
        channel_key = f"channel{channel}"
        try:
            raw = self._config_data["shelly"]["channels"][device][
                channel_key
            ].get("power_scale", 1.0)
        except (KeyError, TypeError, AttributeError):
            return 1.0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 1.0
        return value if math.isfinite(value) and value > 0.0 else 1.0

    def set_channel_power_scale(
        self, device: str, channel: int, power_scale
    ):
        """Set the calibration scaling factor for a Shelly channel."""
        self._ensure_initialized()
        try:
            value = float(power_scale)
        except (TypeError, ValueError):
            raise ValueError(
                "Shelly channel scaling factor must be a number"
            ) from None
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError(
                "Shelly channel scaling factor must be greater than 0"
            )
        self._ensure_channel_structure(device, channel)
        channel_key = f"channel{channel}"
        self._config_data["shelly"]["channels"][device][channel_key][
            "power_scale"
        ] = value

    def _ensure_channel_structure(self, device: str, channel: int):
        """Ensure the channel structure exists in the configuration.

        Args:
            device: 'primary' or 'secondary'
            channel: 1 or 2
        """
        if "channels" not in self._config_data["shelly"]:
            self._config_data["shelly"]["channels"] = {}

        if device not in self._config_data["shelly"]["channels"]:
            self._config_data["shelly"]["channels"][device] = {}

        channel_key = f"channel{channel}"
        if channel_key not in self._config_data["shelly"]["channels"][device]:
            self._config_data["shelly"]["channels"][device][channel_key] = {
                "name": f"Channel {channel}",
                "abbreviation": f"Ch{channel}",
                "in_use": True,
                "power_scale": 1.0,
            }
        elif "power_scale" not in self._config_data["shelly"]["channels"][
            device
        ][channel_key]:
            self._config_data["shelly"]["channels"][device][channel_key][
                "power_scale"
            ] = 1.0

    def __getattr__(self, name):
        """Handle attributes not explicitly defined."""
        raise AttributeError(f"'Config' object has no attribute '{name}'")

# Create the singleton instance
config = Config()

# Export the instance as the primary import
__all__ = ['config']
