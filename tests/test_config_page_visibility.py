"""The config page hides settings that do not apply to the selected tariff."""

import copy
import re
from pathlib import Path
from types import SimpleNamespace

from flask import Flask, render_template
import pytest

from evse_controller.drivers.evse.hardware_limits import get_hardware_limits
from evse_controller.price_tiers import PRESETS
from evse_controller.utils.config import config


TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "evse_controller"
    / "templates"
)


@pytest.fixture
def app():
    app = Flask(__name__, template_folder=str(TEMPLATES))
    app.add_url_rule("/setup", "setup_page", lambda: "")
    return app


def _render(app, preset, export_source=None, setup_checklist=None):
    _ = config.WALLBOX_URL
    config_dict = copy.deepcopy(config.as_dict())
    config_dict["tariffs"]["preset"] = preset
    config_dict["tariffs"]["export_source"] = export_source
    with app.test_request_context("/config"):
        return render_template(
            "config.html",
            config=config_dict,
            price_presets=PRESETS,
            hardware_limits=get_hardware_limits(),
            setup_checklist=setup_checklist or [],
        )


def _field_value(html, field_id):
    match = re.search(
        rf'id="{re.escape(field_id)}"[^>]*value="([^"]*)"',
        html,
        re.S,
    )
    return None if match is None else match.group(1)


def test_detected_hardware_limits_and_override_are_on_the_config_page(app):
    body = _render(app, "iog_agile")

    assert "Detected hardware limits:" in body
    assert 'name="wallbox[limit_override]"' in body
    assert "Override detected limits" in body


def test_discovery_and_connection_tests_are_on_the_config_page(app):
    body = _render(app, "iog_agile")

    assert 'id="discovery-start"' in body
    assert 'id="discovery-results"' in body
    assert 'id="discovery-networks"' in body
    assert 'value="192.168.1.0/24"' in body
    assert 'data-kind="wallbox"' in body
    assert body.count('data-kind="shelly"') >= 2


def test_wallbox_simulator_checkbox_and_settings_are_on_the_config_page(
    app, monkeypatch
):
    monkeypatch.setattr(config, "USE_WALLBOX_SIMULATOR", False)
    body = _render(app, "iog_agile")
    assert 'id="wallbox_use_simulator"' in body
    assert 'name="wallbox[use_simulator]"' in body
    assert 'id="wallbox-simulator-settings"' in body
    assert 'name="simulator[initial_battery_level]"' in body
    assert 'name="simulator[battery_capacity]"' in body
    assert 'name="simulator[speed]"' in body
    assert "Use Wallbox simulator" in body

    monkeypatch.setattr(config, "USE_WALLBOX_SIMULATOR", True)
    body = _render(app, "iog_agile")
    checkbox = re.search(
        r'<input[^>]*id="wallbox_use_simulator"[^>]*>', body, re.S
    )
    assert checkbox is not None
    assert "checked" in checkbox.group(0)
    url_input = re.search(
        r'<input[^>]*id="wallbox_url"[^>]*>', body, re.S
    )
    assert url_input is not None
    assert "disabled" in url_input.group(0)
    assert 'id="wallbox-simulator-settings"' in body
    assert "hidden" not in re.search(
        r'<div[^>]*id="wallbox-simulator-settings"[^>]*>',
        body,
        re.S,
    ).group(0)


def test_heatpump_schedule_section_is_on_config_page(app):
    body = _render(app, "iog_agile")

    assert 'id="heatpump-schedule"' in body
    assert "Heat-pump service schedule" in body
    assert 'name="heatpump_schedule[dhw_windows]"' in body
    assert 'name="heatpump_schedule[legionella_windows]"' in body
    assert "effective date" in body
    assert 'name="live_model[heatpump_histogram_enabled]"' in body
    assert "heat-pump histogram predictor" in body


def test_config_sections_have_checklist_anchors(app):
    body = _render(app, "iog_agile")

    for anchor in (
        "wallbox",
        "shelly",
        "device-assignment",
        "soc-floors",
        "tariff-prices",
        "learning-mode",
    ):
        assert f'id="{anchor}"' in body


def test_config_page_embeds_the_live_setup_checklist(app):
    item = SimpleNamespace(
        key="wallbox",
        label="Wallbox address",
        detail="Enter the Wallbox address",
        ready=False,
        anchor="#wallbox",
    )

    body = _render(
        app, "iog_agile", setup_checklist=[item]
    )

    assert 'id="config-setup-checklist"' in body
    assert 'id="setup-summary"' in body
    assert 'data-setup-key="wallbox"' in body
    assert "Enter the Wallbox address" in body
    assert 'href="#wallbox"' in body


def test_dual_address_fields_are_visible(app):
    body = _render(app, "iog_agile")

    for field in (
        "wallbox_hostname",
        "wallbox_identity",
        "shelly_primary_hostname",
        "shelly_primary_identity",
        "shelly_secondary_hostname",
        "shelly_secondary_identity",
    ):
        assert f'id="{field}"' in body
    assert 'name="wallbox[address][prefer_ip]"' in body
    assert 'name="shelly[primary_address][prefer_ip]"' in body


def test_ev_consumption_fields_are_visible(app):
    body = _render(app, "iog_agile")

    assert 'id="ev_miles_per_kwh"' in body
    assert 'id="ev_away_margin_percent"' in body
    assert "miles/kWh" in body


def test_start_stop_hysteresis_is_advanced_and_populated(app):
    body = _render(app, "iog_agile")

    assert "Advanced: start/stop hysteresis" in body
    assert 'name="wallbox[start_stop_hysteresis_enabled]"' in body
    assert 'name="wallbox[start_stop_hysteresis_a]"' in body
    assert _field_value(body, "start_stop_hysteresis_a") == "0.2"


def test_shelly_channel_power_scaling_is_advanced_and_populated(app):
    body = _render(app, "iog_agile")

    assert "Advanced: Shelly channel power calibration" in body
    assert (
        'name="shelly[channels][primary][channel1][power_scale]"' in body
    )
    assert (
        'name="shelly[channels][primary][channel2][power_scale]"' in body
    )
    assert _field_value(body, "primary_channel1_power_scale") == "1.0"
    assert _field_value(body, "primary_channel2_power_scale") == "1.0"
    assert "CT clamp" in body


def test_soc_floors_are_visible_and_populated(app):
    body = _render(app, "iog_agile")

    assert "Battery and SoC limits" in body
    assert _field_value(body, "min_discharge_percent") == "25"
    assert _field_value(body, "max_charge_percent") == "97"
    assert _field_value(body, "buffer_floor_soc") == "30"
    assert _field_value(body, "buffer_ceiling_soc") == "92"
    assert _field_value(body, "bulk_floor_soc") == "35"
    assert _field_value(body, "bulk_ceiling_soc") == "87"


def test_soft_soc_band_is_only_shown_for_dp_control(app, monkeypatch):
    monkeypatch.setattr(config, "LEARNING_MODE", "preview")
    assert 'id="soft_soc_enabled"' not in _render(app, "iog_agile")

    monkeypatch.setattr(config, "LEARNING_MODE", "control_hist")
    body = _render(app, "iog_agile")
    assert 'id="soft_soc_enabled"' in body
    assert 'id="soft_soc_floor_percent"' in body
    assert 'id="soft_soc_ceiling_percent"' in body


def test_legacy_bulk_and_grid_settings_are_gone(app):
    body = _render(app, "iog_agile")

    for field in (
        "ioctgo_enable_bulk_discharge",
        "ioctgo_bulk_discharge_start_time",
        "ioctgo_bulk_discharge_end_time",
        "ioctgo_target_soc_at_bulk_discharge_end",
        "ioctgo_soc_threshold_strategy",
        "ioctgo_grid_import_threshold_high_soc",
        "ioctgo_grid_import_threshold_low_soc",
    ):
        assert f'id="{field}"' not in body


def test_ocpp_is_only_shown_for_intelligent_go(app):
    iog = _render(app, "iog_agile")
    cosy = _render(app, "cosy")
    go = _render(app, "octopus_go")
    agile = _render(app, "agile_import")

    assert 'id="ocpp_idle_enabled"' in iog
    assert 'name="ocpp[auto_randomise]"' in iog
    assert 'id="ocpp_idle_enabled"' not in cosy
    assert 'id="ocpp_idle_enabled"' not in go
    assert 'id="ocpp_idle_enabled"' not in agile


def test_cosy_solar_cap_is_cosy_only(app):
    assert 'id="solar_period_max_charge"' in _render(app, "cosy")
    assert 'id="solar_period_max_charge"' not in _render(app, "iog_agile")
    assert 'id="solar_period_max_charge"' not in _render(app, "octopus_go")


def test_agile_section_only_for_agile_tariffs(app):
    agile = _render(app, "iog_agile")
    agile_import = _render(app, "agile_import")
    cosy = _render(app, "cosy")
    agile_export = _render(app, "cosy", export_source="agile")

    assert 'id="octopus_region"' in agile
    assert 'id="octopus_agile_import_product"' not in agile
    assert 'id="octopus_agile_import_product"' in agile_import
    assert 'id="octopus_region"' not in cosy
    assert 'id="octopus_region"' in agile_export


def test_import_prices_are_hidden_for_agile_import(app):
    agile = _render(app, "agile_import")
    cosy = _render(app, "cosy")

    assert 'name="prices[import][standard]"' not in agile
    assert 'name="prices[import][cheap_windows]"' not in agile
    assert "Advanced: custom time windows" not in agile
    assert 'name="prices[import][standard]"' in cosy


def test_export_prices_follow_the_outgoing_choice(app):
    agile = _render(app, "iog_agile")
    fixed = _render(app, "iog_outgoing")
    zero = _render(app, "cosy", export_source="zero")
    none = _render(app, "cosy", export_source="none")

    assert 'name="prices[export][standard]"' not in agile
    assert 'name="prices[export][standard]"' in fixed
    assert 'name="prices[export][standard]"' not in zero
    assert 'name="prices[export][standard]"' not in none


def test_flux_has_no_outgoing_selector(app):
    body = _render(app, "flux")

    assert 'id="export_source"' not in body
    assert 'name="prices[export][standard]"' in body


def test_channel_assignment_options_use_the_configured_names(app):
    original_name = config.get_channel_name("primary", 1)
    original_abbr = config.get_channel_abbreviation("primary", 1)
    try:
        config.set_channel_name("primary", 1, "Grid")
        config.set_channel_abbreviation("primary", 1, "G")

        html = _render(app, "iog_agile")

        assert "Shelly 1 · Grid (G)" in html
    finally:
        config.set_channel_name("primary", 1, original_name)
        config.set_channel_abbreviation("primary", 1, original_abbr)


def test_readiness_guard_is_a_hidden_advanced_setting(app):
    body = _render(app, "iog_agile")

    assert "Advanced: EV readiness guard" in body
    assert 'id="readiness_guard_slots"' in body
    assert 'name="planner.readiness[guard_slots]"' in body
    assert 'min="1"' in body
    assert 'step="1"' in body


def test_planner_soc_step_resolution_is_an_advanced_select(app):
    body = _render(app, "iog_agile")

    assert "Advanced: DP SoC grid resolution" in body
    assert 'id="planner_soc_step_percent"' in body
    assert 'name="planner[soc_step_percent]"' in body
    assert 'value="0.1"' in body
    assert 'value="0.25"' in body
    assert 'value="0.5"' in body
    assert 'value="1"' in body
    assert "1001 states per slot" in body
    assert "401 states per slot" in body
    assert "201 states per slot" in body
    assert "101 states per slot" in body


def test_vehicle_capacity_setting_is_replaced_by_vehicle_profile(app):
    body = _render(app, "iog_agile")

    assert 'id="ioctgo_battery_capacity_kwh"' not in body
    assert 'name="tariffs.ioctgo[battery_capacity_kwh]"' not in body
    assert 'id="vehicle-profile"' in body
    assert 'name="vehicle[label]"' in body
    assert 'name="vehicle[nominal_capacity_kwh]"' in body
    assert 'name="vehicle[soh_percent]"' in body
    assert 'name="confirm_vehicle_change"' in body
    assert "/config/vehicle/change" in body
    assert "/config/vehicle/calibrate" in body
    assert "80% of the normalised size" in body


def test_vehicle_profile_section_joins_category_navigation(app):
    body = _render(app, "iog_agile")

    assert 'id="vehicle-profile" data-config-group="battery"' in body
    # The profile card has its own POST forms, so it sits after the main
    # config form; category navigation and search must still cover it.
    assert (
        "configMain.querySelectorAll('.config-section[data-config-group]')"
        in body
    )
    assert "configMain.contains(target)" in body


def test_config_checklist_checks_simulator_before_an_empty_address(app):
    body = _render(app, "iog_agile")

    simulator = body.find("setupSet('wallbox', true, 'Simulator (testing)')")
    missing = body.find("setupSet('wallbox', false, 'Enter the Wallbox address')")
    assert simulator != -1
    assert missing != -1
    assert simulator < missing


def test_config_page_has_category_navigation_and_search(app):
    body = _render(app, "iog_agile")

    assert 'id="config-nav"' in body
    assert 'id="config-search"' in body
    assert 'placeholder="Search settings' in body
    assert 'id="config-search-status"' in body
    tabs = (
        "wallbox",
        "shelly",
        "ev",
        "battery",
        "tariff",
        "control",
        "ocpp",
        "integrations",
        "system",
    )
    for tab in tabs:
        assert f'data-config-tab="{tab}"' in body
    assert body.count('class="config-tab"') == len(tabs)
    assert body.count("config-tab-count") >= len(tabs)


def test_every_config_section_belongs_to_a_navigation_category(app):
    body = _render(app, "iog_agile")

    section_tags = re.findall(
        r'<div class="config-section"[^>]*>', body
    )
    assert section_tags
    assert all("data-config-group=" in tag for tag in section_tags)
    groups = set(
        re.findall(r'data-config-group="([^"]+)"', body)
    )
    tabs = set(
        re.findall(r'data-config-tab="([^"]+)"', body)
    )
    assert groups <= tabs


def test_config_navigation_script_preserves_anchor_reveals(app):
    body = _render(app, "iog_agile")

    assert "function applySearch(" in body
    assert "function showTab(" in body
    assert "function revealAnchorTarget(" in body
    assert "evse-config-active-tab" in body
    assert "rememberActiveTab" in body
    assert "readActiveTab" in body
    # Setup checklist links to a heading inside a category panel must reveal
    # the panel before scrolling to the anchor.
    assert "target.closest('.config-section[data-config-group]')" in body
