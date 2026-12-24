"""Dashboard quick-start checklist."""

from types import SimpleNamespace

from evse_controller.web.setup_checklist import (
    build_setup_checklist,
    setup_is_incomplete,
)


def _config(**overrides):
    values = {
        "WALLBOX_URL": "",
        "USE_WALLBOX_SIMULATOR": False,
        "SHELLY_PRIMARY_URL": "",
        "SHELLY_SECONDARY_URL": "",
        "SHELLY_GRID_DEVICE": "primary",
        "SHELLY_GRID_CHANNEL": 1,
        "SHELLY_EVSE_DEVICE": "",
        "SHELLY_EVSE_CHANNEL": None,
        "TARIFF_PRESET": "iog_agile",
        "IMPORT_STANDARD_P": 30.0,
        "EXPORT_STANDARD_P": 8.0,
        "MIN_DISCHARGE_PERCENT": 25,
        "MAX_CHARGE_PERCENT": 97,
        "BUFFER_FLOOR_SOC": 30,
        "BUFFER_CEILING_SOC": 92,
        "BULK_FLOOR_SOC": 35,
        "BULK_CEILING_SOC": 87,
        "LEARNING_MODE": "preview",
    }
    values.update(overrides)
    config = SimpleNamespace(**values)
    config.is_channel_in_use = lambda device, channel: True
    config.get_channel_name = (
        lambda device, channel: f"Channel {channel}"
    )
    config.get_channel_abbreviation = (
        lambda device, channel: f"Ch{channel}"
    )
    return config


def _items(config):
    return {item.key: item for item in build_setup_checklist(config)}


def test_blank_config_reports_the_blocking_items():
    items = _items(_config())

    assert items["wallbox"].ready is False
    assert items["shelly"].ready is False
    assert items["grid"].ready is False
    assert items["evse"].ready is False
    assert setup_is_incomplete(list(items.values())) is True


def test_simulator_counts_as_a_configured_wallbox():
    items = _items(_config(WALLBOX_URL="simulator"))
    assert items["wallbox"].ready is True
    assert "Simulator" in items["wallbox"].detail

    explicit = _items(
        _config(WALLBOX_URL="", USE_WALLBOX_SIMULATOR=True)
    )
    assert explicit["wallbox"].ready is True
    assert explicit["wallbox"].detail == "Simulator (testing)"


def test_complete_hardware_hides_the_checklist():
    from evse_controller.vehicle_profiles import vehicle_profiles

    vehicle_profiles.configure_first_vehicle(
        label="Test Leaf", nominal_capacity_kwh=59
    )
    items = _items(
        _config(
            WALLBOX_URL="192.168.1.180",
            SHELLY_PRIMARY_URL="192.168.1.118",
            SHELLY_SECONDARY_URL="192.168.1.186",
            SHELLY_EVSE_DEVICE="primary",
            SHELLY_EVSE_CHANNEL=2,
        )
    )

    assert items["wallbox"].ready is True
    assert items["shelly"].ready is True
    assert items["grid"].ready is True
    assert items["evse"].ready is True
    assert items["vehicle"].ready is True
    assert "Test Leaf" in items["vehicle"].detail
    assert "59.0 kWh nominal" in items["vehicle"].detail
    assert "47.200 kWh effective" in items["vehicle"].detail
    assert setup_is_incomplete(list(items.values())) is False


def test_unconfigured_vehicle_is_a_blocking_review_item():
    items = _items(
        _config(
            WALLBOX_URL="192.168.1.180",
            SHELLY_PRIMARY_URL="192.168.1.118",
            SHELLY_EVSE_DEVICE="primary",
            SHELLY_EVSE_CHANNEL=2,
        )
    )

    assert items["vehicle"].ready is False
    assert items["vehicle"].blocking is True
    assert items["vehicle"].anchor == "#vehicle-profile"
    assert "legacy capacity default" in items["vehicle"].detail
    assert setup_is_incomplete(list(items.values())) is True


def test_unused_channel_is_not_ready():
    config = _config(
        WALLBOX_URL="192.168.1.180",
        SHELLY_PRIMARY_URL="192.168.1.118",
    )
    config.is_channel_in_use = lambda device, channel: False

    items = _items(config)

    assert items["grid"].ready is False
    assert setup_is_incomplete(list(items.values())) is True


def test_secondary_assignment_needs_the_secondary_address():
    items = _items(
        _config(
            WALLBOX_URL="192.168.1.180",
            SHELLY_PRIMARY_URL="192.168.1.118",
            SHELLY_GRID_DEVICE="secondary",
            SHELLY_GRID_CHANNEL=1,
        )
    )

    assert items["grid"].ready is False
    assert "no address" in items["grid"].detail


def test_invalid_floors_and_preset_keep_the_checklist_visible():
    items = _items(
        _config(
            WALLBOX_URL="192.168.1.180",
            SHELLY_PRIMARY_URL="192.168.1.118",
            SHELLY_EVSE_DEVICE="primary",
            SHELLY_EVSE_CHANNEL=2,
            MIN_DISCHARGE_PERCENT=60,
            BUFFER_FLOOR_SOC=45,
            TARIFF_PRESET="not-a-preset",
        )
    )

    assert items["floors"].ready is False
    assert items["tariff"].ready is False
    assert setup_is_incomplete(list(items.values())) is True


def test_tariff_and_control_details_are_friendly():
    items = _items(_config())

    assert "Intelligent Octopus Go" in items["tariff"].detail
    assert "import 30.0p" in items["tariff"].detail
    assert "export 8.0p" in items["tariff"].detail
    assert items["control"].detail == "Preview (observing)"


def test_monitor_details_use_the_configured_channel_name():
    config = _config(
        WALLBOX_URL="192.168.1.180",
        SHELLY_PRIMARY_URL="192.168.1.118",
    )
    config.get_channel_name = lambda device, channel: "Grid"
    config.get_channel_abbreviation = lambda device, channel: "G"

    items = _items(config)

    assert "Shelly 1 · Grid (G)" in items["grid"].detail
