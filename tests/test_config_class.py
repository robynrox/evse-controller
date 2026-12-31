import pytest
import tempfile
from pathlib import Path
from unittest.mock import patch, mock_open
import yaml

from evse_controller.utils.config import Config


@pytest.fixture(autouse=True)
def reset_config():
    """Reset the Config singleton before and after each test"""
    # Save original state
    original_testing = Config._testing
    original_config_data = Config._config_data
    original_instance = Config._instance

    # Set up testing mode with default configuration
    Config._testing = True
    Config._config_data = None
    Config._instance = None

    yield  # Run the test

    # Restore original state
    Config._testing = original_testing
    Config._config_data = original_config_data
    Config._instance = original_instance


class TestConfig:
    """Test suite for the Config class"""

    def test_singleton_pattern(self):
        """Test that Config follows the singleton pattern"""
        config1 = Config()
        config2 = Config()
        assert config1 is config2

    def test_testing_mode_initialization(self):
        """Test Config initialization in testing mode"""
        # Access the config instance which will trigger initialization
        config = Config()
        # Force initialization by accessing a property
        _ = config.WALLBOX_URL

        assert config._testing is True
        assert config._config_data is not None
        # In testing mode, the config loads from tests/test_config.yaml which has:
        # test_mode: true
        # wallbox:
        #   enabled: false
        # shelly:
        #   enabled: false
        # modbus:
        #   enabled: false
        assert "wallbox" in config._config_data
        # The test config doesn't include tariffs section as it loads test_config.yaml file
        # So we'll check if the structure matches the test file
        assert config._config_data["wallbox"]["enabled"] is False
        assert config._config_data["shelly"]["enabled"] is False
        assert config._config_data["modbus"]["enabled"] is False
        assert config._config_data["test_mode"] is True

    def test_get_method_with_dot_notation(self):
        """Test the get method with dot notation"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # In test mode it loads test_config.yaml, which has different structure
        # Test getting nested values that exist in test_config.yaml
        value = config.get("wallbox.enabled")
        assert value is False

        # Test getting top-level values
        value = config.get("test_mode")
        assert value is True

        # Test default value when key doesn't exist
        value = config.get("non.existent.key", "default_value")
        assert value == "default_value"

    def test_ioctgo_property_getters(self):
        """Test all IOCTGO property getters"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        assert config.IOCTGO_BATTERY_CAPACITY_KWH == 59
        assert config.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END == 60
        assert config.IOCTGO_BULK_DISCHARGE_START_TIME == "16:00"
        assert config.IOCTGO_BULK_DISCHARGE_END_TIME == "19:00"
        assert config.IOCTGO_ENABLE_BULK_DISCHARGE is True
        assert config.WALLBOX_MIN_CHARGE_CURRENT == 3
        assert config.WALLBOX_MIN_DISCHARGE_CURRENT == 3
        assert config.WALLBOX_NOMINAL_VOLTAGE == 240
        assert config.LEARNING_HYBRID_DISCHARGE == "off"
        assert config.IOCTGO_SOC_THRESHOLD_FOR_STRATEGY == 50
        assert config.IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC == 0
        assert config.IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC == 720
        assert config.IOCTGO_SMART_OCPP_OPERATION is True
        assert config.IOCTGO_OCPP_ENABLE_SOC_THRESHOLD == 30
        assert config.IOCTGO_OCPP_DISABLE_SOC_THRESHOLD == 95
        assert config.IOCTGO_OCPP_ENABLE_TIME == "23:30"
        assert config.IOCTGO_OCPP_DISABLE_TIME == "11:00"

    def test_ioctgo_property_setters(self):
        """Test all IOCTGO property setters - ensuring they properly set nested values"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Set new values
        config.IOCTGO_BATTERY_CAPACITY_KWH = 60
        config.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END = 60
        config.IOCTGO_BULK_DISCHARGE_START_TIME = "17:00"
        config.IOCTGO_BULK_DISCHARGE_END_TIME = "19:00"
        config.IOCTGO_ENABLE_BULK_DISCHARGE = False
        config.IOCTGO_SOC_THRESHOLD_FOR_STRATEGY = 60
        config.IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC = 100
        config.IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC = 800
        config.IOCTGO_SMART_OCPP_OPERATION = False
        config.IOCTGO_OCPP_ENABLE_SOC_THRESHOLD = 40
        config.IOCTGO_OCPP_DISABLE_SOC_THRESHOLD = 90
        config.IOCTGO_OCPP_ENABLE_TIME = "22:00"
        config.IOCTGO_OCPP_DISABLE_TIME = "10:00"

        # Verify values were properly set in nested structure
        assert config.IOCTGO_BATTERY_CAPACITY_KWH == 60
        assert config.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END == 60
        assert config.IOCTGO_BULK_DISCHARGE_START_TIME == "17:00"
        assert config.IOCTGO_BULK_DISCHARGE_END_TIME == "19:00"
        assert config.IOCTGO_ENABLE_BULK_DISCHARGE is False
        assert config.IOCTGO_SOC_THRESHOLD_FOR_STRATEGY == 60
        assert config.IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC == 100
        assert config.IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC == 800
        assert config.IOCTGO_SMART_OCPP_OPERATION is False
        assert config.IOCTGO_OCPP_ENABLE_SOC_THRESHOLD == 40
        assert config.IOCTGO_OCPP_DISABLE_SOC_THRESHOLD == 90
        assert config.IOCTGO_OCPP_ENABLE_TIME == "22:00"
        assert config.IOCTGO_OCPP_DISABLE_TIME == "10:00"

    def test_live_model_defaults_and_setters(self):
        config = Config()
        _ = config.WALLBOX_URL

        assert config.LIVE_MODEL_AUTO_ENABLED is True
        assert config.LIVE_MODEL_FIT_HOUR == 3
        assert config.LIVE_MODEL_MIN_DAYS == 14
        assert config.LIVE_MODEL_HISTORY_DAYS == 400

        config.LIVE_MODEL_AUTO_ENABLED = False
        config.LIVE_MODEL_FIT_HOUR = 5
        config.LIVE_MODEL_MIN_DAYS = 21
        config.LIVE_MODEL_HISTORY_DAYS = 500

        assert config.LIVE_MODEL_AUTO_ENABLED is False
        assert config.LIVE_MODEL_FIT_HOUR == 5
        assert config.LIVE_MODEL_MIN_DAYS == 21
        assert config.LIVE_MODEL_HISTORY_DAYS == 500

    def test_solar_model_configuration_requires_array_kwp(self):
        config = Config()
        _ = config.WALLBOX_URL
        config.WEATHER_LATITUDE = 51.5
        config.WEATHER_LONGITUDE = -3.2
        config.WEATHER_PANEL_AZIMUTH = 180.0
        config.WEATHER_PANEL_TILT = 35.0
        config.SOLAR_AVAILABLE = True
        config.SOLAR_MONITOR_DEVICE = "primary"
        config.SOLAR_MONITOR_CHANNEL = 1
        config.WEATHER_ARRAY_KWP = None

        assert config.SOLAR_MODEL_CONFIGURED is False

        config.WEATHER_ARRAY_KWP = 4.7

        assert config.WEATHER_ARRAY_KWP == pytest.approx(4.7)
        assert config.SOLAR_MODEL_CONFIGURED is True

        # Without solar monitoring, the weather geometry is enough for the
        # heat-pump and baseload components.
        config.SOLAR_AVAILABLE = False
        config.SOLAR_MONITOR_DEVICE = ""
        config.SOLAR_MONITOR_CHANNEL = None
        config.WEATHER_ARRAY_KWP = None
        assert config.SOLAR_MODEL_CONFIGURED is True

    def test_solar_and_heatpump_monitoring_configuration(self):
        config = Config()
        _ = config.WALLBOX_URL

        assert config.SOLAR_AVAILABLE is False
        assert config.SOLAR_MONITOR_DEVICE == ""
        assert config.SOLAR_MONITOR_CHANNEL is None
        assert config.HEATPUMP_AVAILABLE is False
        assert config.HEATPUMP_MONITOR_DEVICE == ""
        assert config.HEATPUMP_MONITOR_CHANNEL is None

        config.SOLAR_AVAILABLE = True
        config.SOLAR_MONITOR_DEVICE = "secondary"
        config.SOLAR_MONITOR_CHANNEL = 2
        config.HEATPUMP_AVAILABLE = True
        config.HEATPUMP_MONITOR_DEVICE = "secondary"
        config.HEATPUMP_MONITOR_CHANNEL = 1

        assert config.SOLAR_AVAILABLE is True
        assert config.SOLAR_MONITOR_DEVICE == "secondary"
        assert config.SOLAR_MONITOR_CHANNEL == 2
        assert config.SOLAR_MONITORED is True
        assert config.HEATPUMP_AVAILABLE is True
        assert config.HEATPUMP_MONITOR_DEVICE == "secondary"
        assert config.HEATPUMP_MONITOR_CHANNEL == 1
        assert config.HEATPUMP_MONITORED is True

    def test_local_weather_configuration(self):
        config = Config()
        _ = config.WALLBOX_URL

        assert config.LOCAL_WEATHER_ENABLED is False
        assert config.LOCAL_WEATHER_INGEST_TOKEN == ""
        assert config.LOCAL_WEATHER_TIMEZONE == "Europe/London"

        config.LOCAL_WEATHER_ENABLED = True
        config.LOCAL_WEATHER_INGEST_TOKEN = "secret"
        config.LOCAL_WEATHER_TIMEZONE = "Europe/London"

        assert config.LOCAL_WEATHER_ENABLED is True
        assert config.LOCAL_WEATHER_INGEST_TOKEN == "secret"
        assert config.LOCAL_WEATHER_TIMEZONE == "Europe/London"

    def test_charging_property_getters_and_setters(self):
        """Test charging property getters and setters"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Test initial values
        assert config.STARTUP_STATE == "FREERUN"
        assert config.MAX_CHARGE_PERCENT == 97
        assert config.SOLAR_PERIOD_MAX_CHARGE == 80

        # Test setting new values
        config.STARTUP_STATE = "OCPP"
        config.MAX_CHARGE_PERCENT = 85
        config.SOLAR_PERIOD_MAX_CHARGE = 75

        # Verify values were properly set
        assert config.STARTUP_STATE == "OCPP"
        assert config.MAX_CHARGE_PERCENT == 85
        assert config.SOLAR_PERIOD_MAX_CHARGE == 75

    def test_wallbox_property_getters_and_setters(self):
        """Test wallbox property getters and setters"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # In test mode it loads test_config.yaml, so test the actual values
        # The test config has "wallbox: {enabled: false}" but not the other fields
        # So they will be the default empty values
        assert config.WALLBOX_URL == ""
        assert config.WALLBOX_USERNAME == ""
        assert config.WALLBOX_PASSWORD == ""
        assert config.WALLBOX_SERIAL is None
        # The USE_WALLBOX_SIMULATOR will be the default value (False)
        # because it's not in the test config
        assert config.USE_WALLBOX_SIMULATOR is False

        # Test setting new values
        config.WALLBOX_URL = "new.test.local"
        config.WALLBOX_USERNAME = "newuser"
        config.WALLBOX_PASSWORD = "newpass"
        config.WALLBOX_SERIAL = "newserial"
        config.USE_WALLBOX_SIMULATOR = True

        # Verify values were properly set
        assert config.WALLBOX_URL == "new.test.local"
        assert config.WALLBOX_USERNAME == "newuser"
        assert config.WALLBOX_PASSWORD == "newpass"
        assert config.WALLBOX_SERIAL == "newserial"
        assert config.USE_WALLBOX_SIMULATOR is True

    def test_shelly_property_getters_and_setters(self):
        """Test shelly property getters and setters"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Test initial values
        assert config.SHELLY_PRIMARY_URL == ""
        assert config.SHELLY_SECONDARY_URL == ""

        # Test setting new values
        config.SHELLY_PRIMARY_URL = "http://primary-shelly.local"
        config.SHELLY_SECONDARY_URL = "http://secondary-shelly.local"

        # Verify values were properly set
        assert config.SHELLY_PRIMARY_URL == "http://primary-shelly.local"
        assert config.SHELLY_SECONDARY_URL == "http://secondary-shelly.local"

    def test_logging_property_getters_and_setters(self):
        """Test logging property getters and setters"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Test initial values
        assert config.FILE_LOGGING == "INFO"
        assert config.CONSOLE_LOGGING == "WARNING"

        # Test setting new values
        config.FILE_LOGGING = "DEBUG"
        config.CONSOLE_LOGGING = "ERROR"

        # Verify values were properly set
        assert config.FILE_LOGGING == "DEBUG"
        assert config.CONSOLE_LOGGING == "ERROR"

    def test_as_dict_method(self):
        """Test the as_dict method returns all configuration properly"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        config_dict = config.as_dict()

        # Check that critical sections exist
        assert "tariffs" in config_dict
        assert "ioctgo" in config_dict["tariffs"]
        assert "wallbox" in config_dict
        assert "shelly" in config_dict
        assert "charging" in config_dict
        assert "logging" in config_dict

        # Check that IOCTGO values are properly included
        assert config_dict["tariffs"]["ioctgo"]["battery_capacity_kwh"] == 59
        assert config_dict["tariffs"]["ioctgo"]["target_soc_at_bulk_discharge_end"] == 60
        assert config_dict["tariffs"]["ioctgo"]["bulk_discharge_end_time"] == "19:00"
        assert config_dict["tariffs"]["ioctgo"]["enable_bulk_discharge"] is True
        assert config_dict["tariffs"]["ioctgo"]["min_profit_margin_p_per_kwh"] == 0.3
        assert config_dict["charging"]["min_discharge_percent"] == 25
        assert config_dict["tariffs"]["ioctgo"]["buffer_floor_soc"] == 30
        assert config_dict["tariffs"]["ioctgo"]["buffer_ceiling_soc"] == 92
        assert config_dict["tariffs"]["ioctgo"]["bulk_floor_soc"] == 35
        assert config_dict["tariffs"]["ioctgo"]["bulk_ceiling_soc"] == 87
        assert (
            config_dict["charging"]["min_discharge_percent"]
            <= config_dict["tariffs"]["ioctgo"]["buffer_floor_soc"]
            <= config_dict["tariffs"]["ioctgo"]["bulk_floor_soc"]
        )

        # Update a value and check it appears in as_dict
        config.IOCTGO_BATTERY_CAPACITY_KWH = 70
        config_dict = config.as_dict()
        assert config_dict["tariffs"]["ioctgo"]["battery_capacity_kwh"] == 70

    def test_save_method_creates_backup(self):
        """Test the save method creates a backup and writes config to file"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        with tempfile.TemporaryDirectory() as temp_dir:
            # Patch the get_config_file function to use our temp directory
            with patch('evse_controller.utils.config.get_config_file') as mock_get_config:
                config_path = Path(temp_dir) / "config.yaml"
                mock_get_config.return_value = config_path

                # Write initial config file
                with open(config_path, 'w') as f:
                    yaml.dump({
                        "wallbox": {"url": "original.local"},
                        "tariffs": {"ioctgo": {"battery_capacity_kwh": 50}}
                    }, f)

                # Modify config and save
                config.IOCTGO_BATTERY_CAPACITY_KWH = 80
                config.WALLBOX_URL = "modified.local"
                config.save()

                # Check that backup was created
                backup_path = config_path.with_suffix('.yaml.bak')
                assert backup_path.exists()

                # Check that new config was written
                with open(config_path, 'r') as f:
                    saved_config = yaml.safe_load(f)

                assert saved_config["wallbox"]["url"] == "modified.local"
                assert saved_config["tariffs"]["ioctgo"]["battery_capacity_kwh"] == 80

                # Check that backup has original values
                with open(backup_path, 'r') as f:
                    backup_config = yaml.safe_load(f)

                assert backup_config["wallbox"]["url"] == "original.local"
                assert backup_config["tariffs"]["ioctgo"]["battery_capacity_kwh"] == 50

    def test_save_method_with_exception_restores_backup(self):
        """Test that if save fails, the backup is restored"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        with tempfile.TemporaryDirectory() as temp_dir:
            # Mock the get_config_file function to use our temp directory
            with patch('evse_controller.utils.config.get_config_file') as mock_get_config:
                config_path = Path(temp_dir) / "config.yaml"
                mock_get_config.return_value = config_path

                # Create initial config file
                with open(config_path, 'w') as f:
                    yaml.dump({"wallbox": {"url": "original.local"}}, f)

                # Mock yaml.dump to raise an exception
                with patch('yaml.dump', side_effect=Exception("Save failed")):
                    with pytest.raises(Exception, match="Save failed"):
                        config.WALLBOX_URL = "modified.local"
                        config.save()

                # Check that original config was restored
                with open(config_path, 'r') as f:
                    restored_config = yaml.safe_load(f)

                assert restored_config["wallbox"]["url"] == "original.local"

    def test_channel_methods(self):
        """Test the channel-related methods and properties"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Test default channel values
        assert config.get_channel_name("primary", 1) == "Channel 1"
        assert config.get_channel_abbreviation("primary", 1) == "Ch1"
        assert config.is_channel_in_use("primary", 1) is True
        assert config.get_channel_power_scale("primary", 1) == pytest.approx(1.0)

        # Test setting channel properties
        config.set_channel_name("primary", 1, "Solar Panel")
        config.set_channel_abbreviation("primary", 1, "SP1")
        config.set_channel_in_use("primary", 1, False)
        config.set_channel_power_scale("primary", 1, 2.5)

        # Verify the changes
        assert config.get_channel_name("primary", 1) == "Solar Panel"
        assert config.get_channel_abbreviation("primary", 1) == "SP1"
        assert config.is_channel_in_use("primary", 1) is False
        assert config.get_channel_power_scale("primary", 1) == pytest.approx(2.5)
        with pytest.raises(ValueError, match="greater than 0"):
            config.set_channel_power_scale("primary", 1, 0)
        with pytest.raises(ValueError, match="number"):
            config.set_channel_power_scale("primary", 1, "bad")

    def test_channel_dict_fills_a_partial_configuration(self):
        """A wizard-created partial channel map must still render fully."""
        config = Config()
        _ = config.WALLBOX_URL
        config._config_data["shelly"] = {
            "secondary_url": "192.168.1.186",
            "channels": {
                "primary": {
                    "channel1": {
                        "name": "Grid",
                        "abbreviation": "Grid",
                        "in_use": True,
                    }
                }
            },
        }

        channels = config.as_dict()["shelly"]["channels"]

        assert channels["primary"]["channel1"]["name"] == "Grid"
        assert channels["primary"]["channel1"]["power_scale"] == pytest.approx(1.0)
        assert channels["primary"]["channel2"]["name"] == "Channel 2"
        assert channels["secondary"]["channel1"]["in_use"] is True
        assert channels["secondary"]["channel2"]["abbreviation"] == "Ch2"
        assert channels["secondary"]["channel2"]["power_scale"] == pytest.approx(1.0)

    def test_ev_consumption_defaults_and_clamping(self):
        config = Config()
        _ = config.WALLBOX_URL

        assert config.EV_MILES_PER_KWH == pytest.approx(3.5)
        assert config.EV_AWAY_MARGIN_PERCENT == pytest.approx(10.0)

        config.EV_MILES_PER_KWH = 4.2
        config.EV_AWAY_MARGIN_PERCENT = 150
        assert config.EV_MILES_PER_KWH == pytest.approx(4.2)
        assert config.EV_AWAY_MARGIN_PERCENT == pytest.approx(100.0)

        config.EV_MILES_PER_KWH = 0
        assert config.EV_MILES_PER_KWH == pytest.approx(3.5)

        ev = config.as_dict()["ev"]
        assert ev["miles_per_kwh"] == pytest.approx(3.5)
        assert ev["away_margin_percent"] == pytest.approx(100.0)

    def test_dual_address_defaults_and_migration(self):
        config = Config()
        _ = config.WALLBOX_URL

        config.WALLBOX_URL = "192.168.1.180"
        assert config.WALLBOX_IP == "192.168.1.180"
        assert config.WALLBOX_HOSTNAME == ""
        assert config.WALLBOX_URL == "192.168.1.180"

        config.WALLBOX_HOSTNAME = "WB123456.local"
        assert config.WALLBOX_URL == "192.168.1.180"
        assert config.WALLBOX_IDENTITY == "123456"

        config.WALLBOX_IP = "192.168.1.181"
        assert config.WALLBOX_URL == "192.168.1.181"
        assert config.WALLBOX_HOSTNAME == "WB123456.local"

        config.SHELLY_PRIMARY_URL = "shellyem-98cdac123456.local"
        assert config.SHELLY_PRIMARY_IP == ""
        assert config.SHELLY_PRIMARY_HOSTNAME == "shellyem-98cdac123456.local"
        assert config.SHELLY_PRIMARY_IDENTITY == "98CDAC123456"
        assert config.SHELLY_PRIMARY_URL == "shellyem-98cdac123456.local"

        config.SHELLY_PRIMARY_IP = "192.168.1.118"
        assert config.SHELLY_PRIMARY_URL == "192.168.1.118"
        assert config.SHELLY_PRIMARY_HOSTNAME == "shellyem-98cdac123456.local"

        address = config.as_dict()["wallbox"]["address"]
        assert address["ip"] == "192.168.1.181"
        assert address["hostname"] == "WB123456.local"

    def test_idle_ocpp_settings_default_and_persist(self):
        config = Config()
        _ = config.WALLBOX_URL

        assert config.OCPP_IDLE_ENABLED is False
        assert config.OCPP_AUTO_RANDOMISE is False
        config.OCPP_IDLE_ENABLED = True
        config.OCPP_AUTO_RANDOMISE = True
        ocpp = config.as_dict()["ocpp"]
        assert ocpp["idle_enabled"] is True
        assert ocpp["auto_randomise"] is True

    def test_backward_compatibility_for_use_simulator_flag(self):
        """Test that missing use_simulator flag is handled correctly"""
        # Save original state
        original_testing = Config._testing
        original_config_data = Config._config_data
        original_instance = Config._instance

        try:
            # Create a test config without use_simulator flag
            test_config_data = {
                'wallbox': {
                    'url': 'test.local',
                    'username': 'test',
                    'password': 'test',
                    'serial': 'test'
                    # Note: no use_simulator flag
                }
            }

            # Set up the config directly with test data
            Config._testing = False  # Disable testing mode to force file loading behavior
            Config._config_data = test_config_data
            Config._instance = None  # Force new instance

            config = Config()
            # The system should default to False when use_simulator is missing but URL is present
            assert config.USE_WALLBOX_SIMULATOR is False
        finally:
            # Restore original state
            Config._testing = original_testing
            Config._config_data = original_config_data
            Config._instance = original_instance

    def test_property_consistency_after_setting(self):
        """Test that setting properties results in consistent get behavior"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Test IOCTGO properties
        test_values = {
            'IOCTGO_BATTERY_CAPACITY_KWH': 75,
            'IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END': 65,
            'IOCTGO_BULK_DISCHARGE_END_TIME': "21:00",
            'IOCTGO_ENABLE_BULK_DISCHARGE': False,
            'IOCTGO_SOC_THRESHOLD_FOR_STRATEGY': 60,
            'IOCTGO_MIN_PROFIT_MARGIN_P_PER_KWH': 0.75
        }

        for prop_name, test_value in test_values.items():
            # Set the property
            setattr(config, prop_name, test_value)
            # Get the property and verify it matches
            assert getattr(config, prop_name) == test_value

    def test_influxdb_property_getters_and_setters(self):
        """Test influxdb property getters and setters"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Test initial values
        assert config.INFLUXDB_ENABLED is False
        assert config.INFLUXDB_URL == "http://localhost:8086"
        assert config.INFLUXDB_TOKEN == ""
        assert config.INFLUXDB_ORG == ""
        assert config.INFLUXDB_BUCKET == "powerlog"

        # Test setting new values
        config.INFLUXDB_ENABLED = True
        config.INFLUXDB_URL = "http://influxdb.example.com:8086"
        config.INFLUXDB_TOKEN = "my-token"
        config.INFLUXDB_ORG = "my-org"
        config.INFLUXDB_BUCKET = "my-bucket"

        # Verify values were properly set
        assert config.INFLUXDB_ENABLED is True
        assert config.INFLUXDB_URL == "http://influxdb.example.com:8086"
        assert config.INFLUXDB_TOKEN == "my-token"
        assert config.INFLUXDB_ORG == "my-org"
        assert config.INFLUXDB_BUCKET == "my-bucket"

    def test_config_file_roundtrip_ioctgo_values(self):
        """Test that IOCTGO values are properly written to and read from config file"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Set new values for IOCTGO properties
        config.IOCTGO_BATTERY_CAPACITY_KWH = 80
        config.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END = 70
        config.IOCTGO_BULK_DISCHARGE_START_TIME = "18:00"
        config.IOCTGO_BULK_DISCHARGE_END_TIME = "19:30"
        config.IOCTGO_ENABLE_BULK_DISCHARGE = False
        config.WALLBOX_MIN_CHARGE_CURRENT = 6
        config.WALLBOX_MIN_DISCHARGE_CURRENT = 6
        config.WALLBOX_NOMINAL_VOLTAGE = 230
        config.LEARNING_HYBRID_DISCHARGE = "aggressive"
        config.IOCTGO_SOC_THRESHOLD_FOR_STRATEGY = 55
        config.IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC = 200
        config.IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC = 850
        config.IOCTGO_SMART_OCPP_OPERATION = False
        config.IOCTGO_OCPP_ENABLE_SOC_THRESHOLD = 35
        config.IOCTGO_OCPP_DISABLE_SOC_THRESHOLD = 90
        config.IOCTGO_OCPP_ENABLE_TIME = "22:30"
        config.IOCTGO_OCPP_DISABLE_TIME = "10:30"

        with tempfile.TemporaryDirectory() as temp_dir:
            # Patch the get_config_file function to use our temp directory
            with patch('evse_controller.utils.config.get_config_file') as mock_get_config:
                config_path = Path(temp_dir) / "config.yaml"
                mock_get_config.return_value = config_path

                # Save the config to file
                config.save()

                # Check that the config file was written correctly
                assert config_path.exists()
                with open(config_path, 'r') as f:
                    saved_config = yaml.safe_load(f)

                # Verify all IOCTGO values were saved properly
                assert saved_config["tariffs"]["ioctgo"]["battery_capacity_kwh"] == 80
                assert saved_config["tariffs"]["ioctgo"]["target_soc_at_bulk_discharge_end"] == 70
                assert saved_config["tariffs"]["ioctgo"]["bulk_discharge_start_time"] == "18:00"
                assert saved_config["tariffs"]["ioctgo"]["bulk_discharge_end_time"] == "19:30"
                assert saved_config["tariffs"]["ioctgo"]["enable_bulk_discharge"] is False
                assert saved_config["wallbox"]["min_charge_current"] == 6
                assert saved_config["wallbox"]["min_discharge_current"] == 6
                assert saved_config["tariffs"]["ioctgo"]["soc_threshold_for_strategy"] == 55
                assert saved_config["tariffs"]["ioctgo"]["grid_import_threshold_high_soc"] == 200
                assert saved_config["tariffs"]["ioctgo"]["grid_import_threshold_low_soc"] == 850
                assert saved_config["tariffs"]["ioctgo"]["smart_ocpp_operation"] is False
                assert saved_config["tariffs"]["ioctgo"]["ocpp_enable_soc_threshold"] == 35
                assert saved_config["tariffs"]["ioctgo"]["ocpp_disable_soc_threshold"] == 90
                assert saved_config["tariffs"]["ioctgo"]["ocpp_enable_time"] == "22:30"
                assert saved_config["tariffs"]["ioctgo"]["ocpp_disable_time"] == "10:30"

                # Create a new Config instance to load from the file
                # Save original state and reset config singleton
                original_testing = Config._testing
                original_config_data = Config._config_data
                original_instance = Config._instance
                
                # Reset the Config singleton
                Config._testing = False
                Config._config_data = None
                Config._instance = None

                # Now create another Config instance and mock the file path
                with patch('evse_controller.utils.config.get_config_file') as mock_get_config2:
                    mock_get_config2.return_value = config_path
                    config2 = Config()
                    # Force initialization
                    _ = config2.IOCTGO_BATTERY_CAPACITY_KWH

                    # Verify that values were properly loaded from file
                    assert config2.IOCTGO_BATTERY_CAPACITY_KWH == 80
                    assert config2.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END == 70
                    assert config2.IOCTGO_BULK_DISCHARGE_START_TIME == "18:00"
                    assert config2.IOCTGO_BULK_DISCHARGE_END_TIME == "19:30"
                    assert config2.IOCTGO_ENABLE_BULK_DISCHARGE is False
                    assert config2.WALLBOX_MIN_CHARGE_CURRENT == 6
                    assert config2.WALLBOX_MIN_DISCHARGE_CURRENT == 6
                    assert config2.WALLBOX_NOMINAL_VOLTAGE == 230
                    assert config2.LEARNING_HYBRID_DISCHARGE == "aggressive"
                    assert config2.IOCTGO_SOC_THRESHOLD_FOR_STRATEGY == 55
                    assert config2.IOCTGO_GRID_IMPORT_THRESHOLD_HIGH_SOC == 200
                    assert config2.IOCTGO_GRID_IMPORT_THRESHOLD_LOW_SOC == 850
                    assert config2.IOCTGO_SMART_OCPP_OPERATION is False
                    assert config2.IOCTGO_OCPP_ENABLE_SOC_THRESHOLD == 35
                    assert config2.IOCTGO_OCPP_DISABLE_SOC_THRESHOLD == 90
                    assert config2.IOCTGO_OCPP_ENABLE_TIME == "22:30"
                    assert config2.IOCTGO_OCPP_DISABLE_TIME == "10:30"

                # Restore original state
                Config._testing = original_testing
                Config._config_data = original_config_data
                Config._instance = original_instance

    def test_config_file_roundtrip_all_sections(self):
        """Test that values from all sections are properly written to and read from config file"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Set new values across different sections
        config.WALLBOX_URL = "test.evse.local"
        config.WALLBOX_USERNAME = "newuser"
        config.WALLBOX_PASSWORD = "newpass"
        config.WALLBOX_MIN_CHARGE_CURRENT = 6
        config.WALLBOX_MIN_DISCHARGE_CURRENT = 6
        config.SHELLY_PRIMARY_URL = "http://shelly1.local"
        config.SHELLY_SECONDARY_URL = "http://shelly2.local"
        config.STARTUP_STATE = "OCPP"
        config.MAX_CHARGE_PERCENT = 85
        config.IOCTGO_BATTERY_CAPACITY_KWH = 75
        config.INFLUXDB_ENABLED = True
        config.INFLUXDB_URL = "http://influx.example.com:8086"

        with tempfile.TemporaryDirectory() as temp_dir:
            # Patch the get_config_file function to use our temp directory
            with patch('evse_controller.utils.config.get_config_file') as mock_get_config:
                config_path = Path(temp_dir) / "config.yaml"
                mock_get_config.return_value = config_path

                # Save the config to file
                config.save()

                # Check that the config file was written correctly
                assert config_path.exists()
                with open(config_path, 'r') as f:
                    saved_config = yaml.safe_load(f)

                # Verify values from all sections were saved properly
                assert saved_config["wallbox"]["url"] == "test.evse.local"
                assert saved_config["wallbox"]["username"] == "newuser"
                assert saved_config["wallbox"]["password"] == "newpass"
                assert saved_config["wallbox"]["min_charge_current"] == 6
                assert saved_config["wallbox"]["min_discharge_current"] == 6
                assert saved_config["shelly"]["primary_url"] == "http://shelly1.local"
                assert saved_config["shelly"]["secondary_url"] == "http://shelly2.local"
                assert saved_config["charging"]["startup_state"] == "OCPP"
                assert saved_config["charging"]["max_charge_percent"] == 85
                assert saved_config["tariffs"]["ioctgo"]["battery_capacity_kwh"] == 75
                assert saved_config["influxdb"]["enabled"] is True
                assert saved_config["influxdb"]["url"] == "http://influx.example.com:8086"

                # Create a new Config instance to load from the file
                # Save original state and reset config singleton
                original_testing = Config._testing
                original_config_data = Config._config_data
                original_instance = Config._instance
                
                # Reset the Config singleton
                Config._testing = False
                Config._config_data = None
                Config._instance = None

                # Now create another Config instance and mock the file path
                with patch('evse_controller.utils.config.get_config_file') as mock_get_config2:
                    mock_get_config2.return_value = config_path
                    config2 = Config()
                    # Force initialization
                    _ = config2.WALLBOX_URL

                    # Verify that values were properly loaded from file
                    assert config2.WALLBOX_URL == "test.evse.local"
                    assert config2.WALLBOX_USERNAME == "newuser"
                    assert config2.WALLBOX_PASSWORD == "newpass"
                    assert config2.SHELLY_PRIMARY_URL == "http://shelly1.local"
                    assert config2.SHELLY_SECONDARY_URL == "http://shelly2.local"
                    assert config2.STARTUP_STATE == "OCPP"
                    assert config2.MAX_CHARGE_PERCENT == 85
                    assert config2.IOCTGO_BATTERY_CAPACITY_KWH == 75
                    assert config2.INFLUXDB_ENABLED is True
                    assert config2.INFLUXDB_URL == "http://influx.example.com:8086"

                # Restore original state
                Config._testing = original_testing
                Config._config_data = original_config_data
                Config._instance = original_instance

    def test_no_duplicate_config_keys_after_setting_ioctgo_values(self):
        """Test that setting IOCTGO values doesn't create duplicate config structure"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Set IOCTGO values which previously caused duplication issue
        config.IOCTGO_BATTERY_CAPACITY_KWH = 80
        config.IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END = 70
        config.IOCTGO_BULK_DISCHARGE_END_TIME = "19:00"
        config.IOCTGO_ENABLE_BULK_DISCHARGE = False
        config.WALLBOX_MIN_CHARGE_CURRENT = 6
        config.WALLBOX_MIN_DISCHARGE_CURRENT = 6

        # Check internal structure - there should be a 'tariffs' key with 'ioctgo' inside
        # There should NOT be a key named 'tariffs.ioctgo' (with dot in the name)
        assert 'tariffs' in config._config_data
        assert 'ioctgo' in config._config_data['tariffs']
        assert 'tariffs.ioctgo' not in config._config_data  # This is the key test

        # Verify the values are correctly nested
        ioctgo_config = config._config_data['tariffs']['ioctgo']
        assert ioctgo_config['battery_capacity_kwh'] == 80
        assert ioctgo_config['target_soc_at_bulk_discharge_end'] == 70
        assert ioctgo_config['bulk_discharge_end_time'] == "19:00"
        assert ioctgo_config['enable_bulk_discharge'] is False
        wallbox_config = config._config_data['wallbox']
        assert wallbox_config['min_charge_current'] == 6
        assert wallbox_config['min_discharge_current'] == 6

        # Check that save and load operations don't create duplication
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch('evse_controller.utils.config.get_config_file') as mock_get_config:
                config_path = Path(temp_dir) / "config.yaml"
                mock_get_config.return_value = config_path

                config.save()

                # Load the saved config
                with open(config_path, 'r') as f:
                    saved_config = yaml.safe_load(f)

                # Verify the saved config doesn't have the duplicated structure
                assert 'tariffs' in saved_config
                assert 'ioctgo' in saved_config['tariffs']
                assert 'tariffs.ioctgo' not in saved_config  # Main test for regression

                # Verify values were saved properly
                assert saved_config['tariffs']['ioctgo']['battery_capacity_kwh'] == 80
                assert saved_config['tariffs']['ioctgo']['target_soc_at_bulk_discharge_end'] == 70
                assert saved_config['tariffs']['ioctgo']['bulk_discharge_end_time'] == "19:00"
                assert saved_config['tariffs']['ioctgo']['enable_bulk_discharge'] is False
                assert saved_config['wallbox']['min_charge_current'] == 6
                assert saved_config['wallbox']['min_discharge_current'] == 6

    def test_no_duplicate_config_keys_all_dotted_sections(self):
        """Test that all dotted sections (tariffs.ioctgo, shelly.grid, shelly.evse, wallbox.simulator) 
        don't create duplicate config structures"""
        config = Config()
        # Force initialization
        _ = config.WALLBOX_URL

        # Set values for all dotted sections
        config.IOCTGO_BATTERY_CAPACITY_KWH = 80
        
        config.SIMULATOR_INITIAL_BATTERY_LEVEL = 65
        config.SIMULATOR_BATTERY_CAPACITY_KWH = 60
        
        config.SHELLY_GRID_DEVICE = "primary"
        config.SHELLY_GRID_CHANNEL = 2
        config.SHELLY_EVSE_DEVICE = "secondary"
        config.SHELLY_EVSE_CHANNEL = 1

        # Check internal structure - verify no dotted keys exist at root level
        dotted_keys_at_root = []
        for key in config._config_data.keys():
            if '.' in key:
                dotted_keys_at_root.append(key)
        
        assert not dotted_keys_at_root, f"Found dotted keys at root level: {dotted_keys_at_root}"

        # Verify proper nested structure exists
        assert 'tariffs' in config._config_data
        assert 'ioctgo' in config._config_data['tariffs']
        assert 'wallbox' in config._config_data
        assert 'simulator' in config._config_data['wallbox']
        assert 'shelly' in config._config_data
        assert 'grid' in config._config_data['shelly']
        assert 'evse' in config._config_data['shelly']

        # Verify specific values are correctly nested
        assert config._config_data['tariffs']['ioctgo']['battery_capacity_kwh'] == 80
        assert config._config_data['wallbox']['simulator']['initial_battery_level'] == 65
        assert config._config_data['shelly']['grid']['device'] == "primary"
        assert config._config_data['shelly']['evse']['device'] == "secondary"

        # Check that save and load operations don't create duplication
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch('evse_controller.utils.config.get_config_file') as mock_get_config:
                config_path = Path(temp_dir) / "config.yaml"
                mock_get_config.return_value = config_path

                config.save()

                # Load the saved config
                with open(config_path, 'r') as f:
                    saved_config = yaml.safe_load(f)

                # Verify the saved config doesn't have any dotted keys at root level
                saved_dotted_keys = []
                for key in saved_config.keys():
                    if '.' in key:
                        saved_dotted_keys.append(key)
                
                assert not saved_dotted_keys, f"Found dotted keys in saved config: {saved_dotted_keys}"

                # Verify proper structure is maintained
                assert 'tariffs' in saved_config and 'ioctgo' in saved_config['tariffs']
                assert 'wallbox' in saved_config and 'simulator' in saved_config['wallbox']
                assert 'shelly' in saved_config and 'grid' in saved_config['shelly']
                assert 'shelly' in saved_config and 'evse' in saved_config['shelly']

                # Verify values were saved properly
                assert saved_config['tariffs']['ioctgo']['battery_capacity_kwh'] == 80
                assert saved_config['wallbox']['simulator']['initial_battery_level'] == 65
                assert saved_config['shelly']['grid']['device'] == "primary"
                assert saved_config['shelly']['evse']['device'] == "secondary"

class TestWholeNumberSocSettings:
    """SoC targets, thresholds and floors are whole percentages.

    The web form submits integers, but the YAML can be edited by hand.  A
    fractional value there used to survive into the decision line, where a
    44.6% projection against a 45% buffer floor rendered as "45% < 45%".
    """

    WHOLE_SOC_SETTINGS = [
        ("MAX_CHARGE_PERCENT", 89.6, 90),
        ("SOLAR_PERIOD_MAX_CHARGE", 79.6, 80),
        ("IOCTGO_TARGET_SOC_AT_BULK_DISCHARGE_END", 59.6, 60),
        ("IOCTGO_SOC_THRESHOLD_FOR_STRATEGY", 49.6, 50),
        ("IOCTGO_OCPP_ENABLE_SOC_THRESHOLD", 29.6, 30),
        ("IOCTGO_OCPP_DISABLE_SOC_THRESHOLD", 94.6, 95),
        ("HARD_FLOOR_SOC", 39.6, 40),
        ("BUFFER_FLOOR_SOC", 44.6, 45),
        ("BULK_FLOOR_SOC", 49.6, 50),
    ]

    @pytest.mark.parametrize("attribute,written,expected", WHOLE_SOC_SETTINGS)
    def test_setter_stores_a_whole_number(self, attribute, written, expected):
        config = Config()
        _ = config.WALLBOX_URL

        setattr(config, attribute, written)

        assert getattr(config, attribute) == expected
        assert isinstance(getattr(config, attribute), int)

    def test_fractional_value_in_yaml_is_coerced_on_read(self):
        config = Config()
        _ = config.WALLBOX_URL
        config._config_data.setdefault("tariffs", {}).setdefault("ioctgo", {})[
            "buffer_floor_soc"
        ] = 44.6

        assert config.BUFFER_FLOOR_SOC == 45

    def test_hard_floor_defaults_to_the_physical_reserve(self):
        config = Config()
        _ = config.WALLBOX_URL
        ioctgo = config._config_data.setdefault("tariffs", {}).setdefault(
            "ioctgo", {}
        )
        ioctgo.pop("hard_floor_soc", None)
        ioctgo.pop("absolute_min_soc_percent", None)

        assert config.HARD_FLOOR_SOC == 25

    def test_hard_floor_cannot_be_set_below_the_physical_reserve(self):
        config = Config()
        _ = config.WALLBOX_URL

        config.HARD_FLOOR_SOC = 10

        assert config.HARD_FLOOR_SOC == 25

    def test_hard_floor_is_capped_at_one_hundred(self):
        config = Config()
        _ = config.WALLBOX_URL

        config.HARD_FLOOR_SOC = 120

        assert config.HARD_FLOOR_SOC == 100

    def test_non_numeric_value_falls_back_to_the_default(self):
        config = Config()
        _ = config.WALLBOX_URL
        config._config_data.setdefault("tariffs", {}).setdefault("ioctgo", {})[
            "hard_floor_soc"
        ] = "not a number"

        assert config.HARD_FLOOR_SOC == 25

    def test_per_slot_soc_loss_rates_stay_fractional(self):
        """These are rates, not thresholds, so 0.5%/slot must survive."""
        config = Config()
        _ = config.WALLBOX_URL

        config.IOCTGO_EXPORT_SLOT_SOC_LOSS_PERCENT = 0.5
        config.IOCTGO_NON_EXPORT_SLOT_SOC_LOSS_PERCENT = 1.5
        config.IOCTGO_FULL_CHARGE_SLOT_SOC_GAIN_PERCENT = 6.5

        assert config.IOCTGO_EXPORT_SLOT_SOC_LOSS_PERCENT == pytest.approx(0.5)
        assert config.IOCTGO_NON_EXPORT_SLOT_SOC_LOSS_PERCENT == pytest.approx(1.5)
        assert config.IOCTGO_FULL_CHARGE_SLOT_SOC_GAIN_PERCENT == pytest.approx(6.5)


class TestExplicitSocFloors:
    """Three explicit floors, always ordered hard <= buffer <= bulk."""

    @staticmethod
    def _config():
        config = Config()
        _ = config.WALLBOX_URL  # force initialisation
        return config

    def test_new_keys_override_the_old_keys(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 40,
            "buffer_floor_soc": 48,
            "bulk_floor_soc": 55,
            "absolute_min_soc_percent": 30,
            "conservative_soc_lower_limit": 44,
            "aggressive_soc_lower_limit": 50,
            "min_agile_discharge_soc": 60,
        }

        assert config.HARD_FLOOR_SOC == 40
        assert config.BUFFER_FLOOR_SOC == 48
        assert config.BULK_FLOOR_SOC == 55

    def test_old_keys_migrate(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "absolute_min_soc_percent": 40,
            "conservative_soc_lower_limit": 48,
            "aggressive_soc_lower_limit": 55,
            "min_agile_discharge_soc": 60,
        }

        assert config.HARD_FLOOR_SOC == 40
        assert config.BUFFER_FLOOR_SOC == 48
        assert config.BULK_FLOOR_SOC == 55

    def test_old_min_agile_and_margin_migrate(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "min_agile_discharge_soc": 60,
            "house_load_margin_percent": 5,
            "absolute_min_soc_percent": 40,
        }

        assert config.HARD_FLOOR_SOC == 40
        assert config.BUFFER_FLOOR_SOC == 55
        assert config.BULK_FLOOR_SOC == 60

    def test_limits_are_clamped_into_order(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 25,
            "buffer_floor_soc": 20,
            "bulk_floor_soc": 20,
        }

        assert config.HARD_FLOOR_SOC == 25
        assert config.BUFFER_FLOOR_SOC == 25
        assert config.BULK_FLOOR_SOC == 25

    def test_hard_floor_above_buffer_raises_the_effective_floors(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 60,
            "buffer_floor_soc": 45,
            "bulk_floor_soc": 50,
        }

        assert config.HARD_FLOOR_SOC == 60
        assert config.BUFFER_FLOOR_SOC == 60
        assert config.BULK_FLOOR_SOC == 60

    def test_bulk_cannot_sit_below_buffer(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 25,
            "buffer_floor_soc": 50,
            "bulk_floor_soc": 45,
        }

        assert config.BUFFER_FLOOR_SOC == 50
        assert config.BULK_FLOOR_SOC == 50

    def test_retired_bulk_discharge_floor_is_ignored(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 25,
            "buffer_floor_soc": 45,
            "bulk_floor_soc": 50,
            "bulk_discharge_soc_lower_limit": 20,
        }

        assert config.BULK_FLOOR_SOC == 50

    def test_old_negative_margin_is_treated_as_zero(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "min_agile_discharge_soc": 60,
            "house_load_margin_percent": -5,
            "absolute_min_soc_percent": 25,
        }

        assert config.BUFFER_FLOOR_SOC == 60
        assert config.BULK_FLOOR_SOC == 60

    def test_charging_min_discharge_wins_over_the_legacy_key(self):
        config = self._config()
        config._config_data.setdefault("charging", {})[
            "min_discharge_percent"
        ] = 55
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 40,
        }

        assert config.MIN_DISCHARGE_PERCENT == 55

    def test_save_moves_the_legacy_floor_to_charging(self, tmp_path):
        config = self._config()
        config._config_data.pop("charging", None)
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 40,
        }
        target = tmp_path / "config.yaml"

        with patch(
            "evse_controller.utils.config.get_config_file",
            return_value=target,
        ):
            config.save()

        saved = yaml.safe_load(target.read_text())
        assert saved["charging"]["min_discharge_percent"] == 40
        assert "hard_floor_soc" not in saved["tariffs"]["ioctgo"]

    def test_save_drops_the_legacy_key_when_both_exist(self, tmp_path):
        config = self._config()
        config._config_data.setdefault("charging", {})[
            "min_discharge_percent"
        ] = 55
        config._config_data.setdefault("tariffs", {})["ioctgo"] = {
            "hard_floor_soc": 40,
        }
        target = tmp_path / "config.yaml"

        with patch(
            "evse_controller.utils.config.get_config_file",
            return_value=target,
        ):
            config.save()

        saved = yaml.safe_load(target.read_text())
        assert saved["charging"]["min_discharge_percent"] == 55
        assert "hard_floor_soc" not in saved["tariffs"]["ioctgo"]

    def test_default_ceilings_follow_the_hardware_maximum(self):
        config = self._config()

        assert config.BUFFER_FLOOR_SOC == 30
        assert config.BULK_FLOOR_SOC == 35
        assert config.BULK_CEILING_SOC == 87
        assert config.BUFFER_CEILING_SOC == 92

    def test_lowering_the_cap_clamps_the_ceilings(self):
        config = self._config()

        config.MAX_CHARGE_PERCENT = 90

        assert config.BUFFER_CEILING_SOC == 90
        assert config.BULK_CEILING_SOC == 87

    def test_soft_soc_defaults_are_off_and_linear(self):
        config = self._config()

        assert config.SOFT_SOC_ENABLED is False
        assert config.SOFT_SOC_FLOOR_PERCENT == 50
        assert config.SOFT_SOC_CEILING_PERCENT == 80
        assert (
            config.SOFT_SOC_LOW_PENALTY_P_PER_PERCENT_PER_SLOT == 0.1
        )
        assert (
            config.SOFT_SOC_HIGH_PENALTY_P_PER_PERCENT_PER_SLOT == 0.1
        )
        assert config.SOFT_SOC_MAX_PENALTY_P_PER_SLOT == 3.0
        soft = config.as_dict()["planner"]["soft_soc"]
        assert soft["enabled"] is False
        assert soft["floor_percent"] == 50
        assert soft["ceiling_percent"] == 80

    def test_readiness_guard_defaults_to_one_slot_and_clamps(self):
        config = self._config()

        assert config.READINESS_GUARD_SLOTS == 1
        assert (
            config.as_dict()["planner"]["readiness"]["guard_slots"] == 1
        )

        config.READINESS_GUARD_SLOTS = 0
        assert config.READINESS_GUARD_SLOTS == 1

        config.READINESS_GUARD_SLOTS = 2.6
        assert config.READINESS_GUARD_SLOTS == 3

    def test_planner_soc_step_defaults_to_point_one_and_accepts_all_options(
        self,
    ):
        config = self._config()

        assert config.PLANNER_SOC_STEP_PERCENT == 0.1
        assert (
            config.as_dict()["planner"]["soc_step_percent"] == 0.1
        )

        config.PLANNER_SOC_STEP_PERCENT = 0.25
        assert config.PLANNER_SOC_STEP_PERCENT == 0.25

        config.PLANNER_SOC_STEP_PERCENT = 0.5
        assert config.PLANNER_SOC_STEP_PERCENT == 0.5

        config.PLANNER_SOC_STEP_PERCENT = 1
        assert config.PLANNER_SOC_STEP_PERCENT == 1.0

        config.PLANNER_SOC_STEP_PERCENT = 0.3
        assert config.PLANNER_SOC_STEP_PERCENT == 0.1

        config.PLANNER_SOC_STEP_PERCENT = 0.1
        assert config.PLANNER_SOC_STEP_PERCENT == 0.1


class TestWeatherConfig:
    """Weather geometry is optional and has no hidden defaults."""

    @staticmethod
    def _config():
        config = Config()
        _ = config.WALLBOX_URL
        config._config_data.pop("weather", None)
        return config

    def test_weather_is_unconfigured_without_all_four_values(self):
        config = self._config()
        assert config.WEATHER_CONFIGURED is False
        assert config.WEATHER_LATITUDE is None
        assert config.WEATHER_LONGITUDE is None
        assert config.WEATHER_PANEL_AZIMUTH is None
        assert config.WEATHER_PANEL_TILT is None

        config.WEATHER_LATITUDE = 51.5
        config.WEATHER_LONGITUDE = -3.2
        config.WEATHER_PANEL_AZIMUTH = 180
        assert config.WEATHER_CONFIGURED is False
        config.WEATHER_PANEL_TILT = 35
        assert config.WEATHER_CONFIGURED is True

    def test_weather_values_round_trip(self):
        config = self._config()
        config.WEATHER_LATITUDE = 51.5
        config.WEATHER_LONGITUDE = -3.2
        config.WEATHER_PANEL_AZIMUTH = 180
        config.WEATHER_PANEL_TILT = 35

        assert config.WEATHER_LATITUDE == pytest.approx(51.5)
        assert config.WEATHER_LONGITUDE == pytest.approx(-3.2)
        assert config.WEATHER_PANEL_AZIMUTH == pytest.approx(180.0)
        assert config.WEATHER_PANEL_TILT == pytest.approx(35.0)

        again = Config()
        again._config_data = config._config_data
        assert again.WEATHER_CONFIGURED is True

    def test_invalid_weather_values_become_none(self):
        config = self._config()
        config.WEATHER_LATITUDE = 100
        config.WEATHER_LONGITUDE = -200
        config.WEATHER_PANEL_AZIMUTH = 400
        config.WEATHER_PANEL_TILT = -5

        assert config.WEATHER_LATITUDE is None
        assert config.WEATHER_LONGITUDE is None
        assert config.WEATHER_PANEL_AZIMUTH is None
        assert config.WEATHER_PANEL_TILT is None
        assert config.WEATHER_CONFIGURED is False

    def test_forecast_model_defaults_and_round_trips(self):
        config = self._config()

        assert config.WEATHER_FORECAST_MODEL == "best_match"
        config.WEATHER_FORECAST_MODEL = " ecmwf_aifs025_single "
        assert config.WEATHER_FORECAST_MODEL == "ecmwf_aifs025_single"
        config.WEATHER_FORECAST_MODEL = "  "
        assert config.WEATHER_FORECAST_MODEL == "best_match"

    def test_solar_shading_model_defaults_and_normalises(self):
        config = self._config()

        assert config.WEATHER_SOLAR_SHADING_MODEL == "scalar"
        config.WEATHER_SOLAR_SHADING_MODEL = " DIRECT_DIFFUSE "
        assert config.WEATHER_SOLAR_SHADING_MODEL == "direct_diffuse"
        config.WEATHER_SOLAR_SHADING_MODEL = "unknown"
        assert config.WEATHER_SOLAR_SHADING_MODEL == "scalar"

    def test_previous_runs_cache_directory_is_configured(self):
        config = self._config()

        assert config.WEATHER_PREVIOUS_RUNS_DIR.name == (
            "weather_previous_runs"
        )

    def test_wallbox_standby_recovery_file_is_configured(self):
        config = self._config()

        assert config.WALLBOX_STANDBY_RECOVERY_FILE.name == (
            "wallbox_standby_recovery.json"
        )


class TestPriceTiers:
    """The preset carries windows; the six prices are normally the only edit."""

    @staticmethod
    def _config():
        config = Config()
        _ = config.WALLBOX_URL  # force initialisation
        return config

    def test_preset_defaults_from_the_configured_tariff(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {}).pop("preset", None)

        config.STARTUP_STATE = "COSY"
        assert config.TARIFF_PRESET == "cosy"

        config.STARTUP_STATE = "OCTGO"
        assert config.TARIFF_PRESET == "octopus_go"

        config.STARTUP_STATE = "IOCTGO_AGILEOUT"
        assert config.TARIFF_PRESET == "iog_agile"

    def test_explicit_preset_wins(self):
        config = self._config()
        config.TARIFF_PRESET = "iog_prime"

        assert config.TARIFF_PRESET == "iog_prime"

    def test_smart_tariff_comes_from_the_preset(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {})["preset"] = "iog_agile"

        assert config.SMART_TARIFF == "IOCTGO_AGILEOUT"

        config.TARIFF_PRESET = "iog_prime"
        assert config.SMART_TARIFF == "IOCTGO_AGILEOUT"

        config.TARIFF_PRESET = "octopus_go"
        assert config.SMART_TARIFF == "IOCTGO_AGILEOUT"
        assert config.AUTO_OCPP_SUPPORTED is False

        config.TARIFF_PRESET = "iog_agile"
        assert config.AUTO_OCPP_SUPPORTED is True

        config.TARIFF_PRESET = "cosy"
        assert config.SMART_TARIFF == "IOCTGO_AGILEOUT"
        assert config.AUTO_OCPP_SUPPORTED is False

        config.TARIFF_PRESET = "flux"
        assert config.SMART_TARIFF == "IOCTGO_AGILEOUT"
        assert config.AUTO_OCPP_SUPPORTED is False

        config.TARIFF_PRESET = "agile_import"
        assert config.SMART_TARIFF == "IOCTGO_AGILEOUT"
        assert config.AUTO_OCPP_SUPPORTED is False

    def test_agile_import_product_defaults_and_overrides(self):
        config = self._config()
        octopus = config._config_data.setdefault("octopus", {})
        octopus.pop("agile_import_product", None)

        assert config.OCTOPUS_AGILE_IMPORT_PRODUCT == "AGILE-24-10-01"

        config.OCTOPUS_AGILE_IMPORT_PRODUCT = "AGILE-25-01-01"
        assert config.OCTOPUS_AGILE_IMPORT_PRODUCT == "AGILE-25-01-01"

    def test_legacy_startup_state_survives_without_a_preset(self):
        config = self._config()
        config._config_data.setdefault("tariffs", {}).pop("preset", None)

        config.STARTUP_STATE = "IOCTGO"
        assert config.SMART_TARIFF == "IOCTGO"

        config.STARTUP_STATE = "IOCTGO_AGILEOUT"
        assert config.SMART_TARIFF == "IOCTGO_AGILEOUT"

    def test_startup_mode_derives_from_the_legacy_state(self):
        config = self._config()
        config._config_data.setdefault("charging", {}).pop(
            "startup_mode", None
        )

        config.STARTUP_STATE = "FREERUN"
        assert config.STARTUP_MODE == "FREERUN"

        config.STARTUP_STATE = "IOCTGO_AGILEOUT"
        assert config.STARTUP_MODE == "SMART"

        config.STARTUP_MODE = "freerun"
        assert config.STARTUP_MODE == "FREERUN"

    def test_build_table_uses_prices_and_preset_windows(self):
        config = self._config()
        config.TARIFF_PRESET = "iog_prime"
        config.IMPORT_STANDARD_P = 31.0
        config.IMPORT_CHEAP_P = 7.5
        config.IMPORT_PEAK_P = 33.0
        config.EXPORT_STANDARD_P = 9.0
        config.EXPORT_CHEAP_P = 9.0
        config.EXPORT_PEAK_P = 16.0
        config.EXPORT_SOURCE = None

        table = config.build_price_table()

        assert table.import_price_p(0) == pytest.approx(7.5)
        assert table.import_price_p(12 * 60) == pytest.approx(31.0)
        assert table.export_price_p(17 * 60) == pytest.approx(16.0)
        assert table.export_price_p(12 * 60) == pytest.approx(9.0)

    def test_window_override_is_stored_and_can_be_cleared(self):
        config = self._config()
        config.TARIFF_PRESET = "iog_agile"

        config.set_price_windows("import", "cheap", ["01:00-02:00"])
        assert config.IMPORT_CHEAP_WINDOWS == ["01:00-02:00"]

        config.set_price_windows("import", "cheap", None)
        assert config.IMPORT_CHEAP_WINDOWS is None

    def test_overlapping_windows_are_rejected_before_running(self):
        config = self._config()
        config.TARIFF_PRESET = "iog_prime"

        config.set_price_windows("import", "cheap", ["12:00-14:00"])
        config.set_price_windows("import", "peak", ["13:00-15:00"])

        with pytest.raises(ValueError, match="overlaps"):
            config.build_price_table()


class TestAutoOcppConfig:
    @staticmethod
    def _config():
        config = Config()
        _ = config.WALLBOX_URL  # force initialisation
        return config

    def test_defaults_are_weekly_overnight(self):
        config = self._config()

        assert config.OCPP_AUTO_ENABLED is False
        assert config.OCPP_AUTO_FREQUENCY_DAYS == 7
        assert config.OCPP_AUTO_DURATION_SLOTS == 2
        assert config.OCPP_AUTO_WINDOW_START == "23:30"
        assert config.OCPP_AUTO_WINDOW_END == "05:30"

    def test_values_round_trip_and_appear_in_the_page_dict(self):
        config = self._config()
        config.OCPP_AUTO_ENABLED = True
        config.OCPP_AUTO_FREQUENCY_DAYS = 30
        config.OCPP_AUTO_DURATION_SLOTS = 4
        config.OCPP_AUTO_WINDOW_START = "01:00"
        config.OCPP_AUTO_WINDOW_END = "04:00"

        row = config.as_dict()["ocpp"]

        assert row["auto_enabled"] is True
        assert row["frequency_days"] == 30
        assert row["duration_slots"] == 4
        assert row["window_start"] == "01:00"
        assert row["window_end"] == "04:00"


class TestLearningMode:
    @staticmethod
    def _config():
        config = Config()
        _ = config.WALLBOX_URL  # force initialisation
        return config

    def test_preview_is_the_default(self):
        config = self._config()

        assert config.LEARNING_MODE == "preview"
        assert config.as_dict()["learning"]["mode"] == "preview"

    def test_off_round_trips_and_appears_in_the_page_dict(self):
        config = self._config()
        config.LEARNING_MODE = "off"

        assert config.LEARNING_MODE == "off"
        assert config.as_dict()["learning"]["mode"] == "off"


class TestLiveLoadSpikeOverride:
    @staticmethod
    def _config():
        config = Config()
        _ = config.WALLBOX_URL  # force initialisation
        return config

    def test_enabled_is_the_default(self):
        config = self._config()

        assert config.LIVE_LOAD_SPIKE_OVERRIDE is True
        assert (
            config.as_dict()["control"]["live_load_spike_override"] is True
        )

    def test_can_be_disabled(self):
        config = self._config()
        config.LIVE_LOAD_SPIKE_OVERRIDE = False

        assert config.LIVE_LOAD_SPIKE_OVERRIDE is False
        assert (
            config.as_dict()["control"]["live_load_spike_override"] is False
        )


class TestDashboardButtonStyle:
    @staticmethod
    def _config():
        config = Config()
        _ = config.WALLBOX_URL  # force initialisation
        return config

    def test_icons_are_the_default(self):
        config = self._config()

        assert config.UI_USE_ICON_BUTTONS is True
        assert config.as_dict()["ui"]["use_icon_buttons"] is True

    def test_text_abbreviations_can_be_selected(self):
        config = self._config()
        config.UI_USE_ICON_BUTTONS = False

        assert config.UI_USE_ICON_BUTTONS is False
        assert config.as_dict()["ui"]["use_icon_buttons"] is False

    def test_empty_channel_name_and_abbreviation_fall_back(self):
        config = Config()
        _ = config.WALLBOX_URL
        config.set_channel_name("primary", 1, "   ")
        config.set_channel_abbreviation("primary", 1, "")

        assert config.get_channel_name("primary", 1) == "Channel 1"
        assert config.get_channel_abbreviation("primary", 1) == "Ch1"
