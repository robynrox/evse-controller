import pytest
from evse_controller.utils.config import Config

def pytest_configure(config):
    """Called before test collection - set up test configuration"""
    Config.set_testing(True)

def pytest_unconfigure(config):
    """Called after all tests are done"""
    Config.set_testing(False)

@pytest.fixture(autouse=True)
def setup_test_config():
    """Per-test configuration if needed"""
    yield


@pytest.fixture(autouse=True)
def isolated_hardware_limits():
    """Keep a real EVSE's limits out of unrelated tests.

    The limits are process-wide because the planner and actuator both read
    them.  A Wallbox driver left running by another test must not make the
    charging ceilings depend on test order.
    """
    from evse_controller.drivers.evse.hardware_limits import (
        reset_hardware_limits,
    )

    reset_hardware_limits()
    try:
        yield
    finally:
        reset_hardware_limits()


@pytest.fixture(autouse=True)
def isolated_energy_sessions(tmp_path):
    """Keep real supplier sessions out of the shared store during tests.

    The store is a process-wide singleton so the web UI and the tariff see the
    same windows.  Without this, a session added on the live system would
    change the tariff decisions under test.
    """
    from evse_controller.energy_sessions import session_store

    original_path = session_store.path
    original_sessions = session_store.sessions
    session_store.path = tmp_path / "sessions.json"
    session_store.sessions = []
    try:
        yield session_store
    finally:
        session_store.path = original_path
        session_store.sessions = original_sessions


@pytest.fixture(autouse=True)
def isolated_ev_readiness(tmp_path):
    """Keep live readiness targets and schedules out of unit tests.

    Both stores are process-wide singletons loaded from the live data
    directory.  An active target on the host would otherwise change the
    tariff's targets and shadow-planner replanning decisions under test.
    """
    from evse_controller.ev_readiness import ev_readiness_store
    from evse_controller.ev_readiness_schedule import (
        ev_readiness_schedule_store,
    )

    original_path = ev_readiness_store.path
    original_targets = ev_readiness_store.targets
    original_schedule_path = ev_readiness_schedule_store.path
    original_events = ev_readiness_schedule_store.events
    original_paused_until = ev_readiness_schedule_store.paused_until
    original_skipped = ev_readiness_schedule_store.skipped

    ev_readiness_store.path = tmp_path / "ev_readiness.json"
    ev_readiness_store.targets = []
    ev_readiness_schedule_store.path = (
        tmp_path / "ev_readiness_schedule.json"
    )
    ev_readiness_schedule_store.events = []
    ev_readiness_schedule_store.paused_until = None
    ev_readiness_schedule_store.skipped = set()
    try:
        yield ev_readiness_store
    finally:
        ev_readiness_store.path = original_path
        ev_readiness_store.targets = original_targets
        ev_readiness_schedule_store.path = original_schedule_path
        ev_readiness_schedule_store.events = original_events
        ev_readiness_schedule_store.paused_until = original_paused_until
        ev_readiness_schedule_store.skipped = original_skipped


@pytest.fixture(autouse=True)
def isolated_weather_forecast_snapshot_archive(tmp_path, monkeypatch):
    """Keep live weather forecast snapshots out of the data directory."""
    monkeypatch.setattr(
        Config,
        "WEATHER_FORECAST_SNAPSHOT_DIR",
        property(lambda self: tmp_path / "weather_forecast_snapshots"),
    )
    yield


@pytest.fixture(autouse=True)
def isolated_live_forecast_inputs(tmp_path, monkeypatch):
    """Keep live component models and weather cache out of unit tests.

    Shadow-planner tests that do not stage these files expect the component
    preview to be unavailable.  On a live host the real model and a recent
    weather snapshot would otherwise make the preview run and add a second
    history record.
    """
    monkeypatch.setattr(
        Config,
        "WEATHER_CACHE_FILE",
        property(lambda self: tmp_path / "weather_cache.json"),
    )
    monkeypatch.setattr(
        Config,
        "LIVE_COMPONENT_MODEL_FILE",
        property(lambda self: tmp_path / "live_model.json"),
    )
    monkeypatch.setattr(
        Config,
        "NET_GRID_MODEL_FILE",
        property(lambda self: tmp_path / "model.json"),
    )
    yield


@pytest.fixture(autouse=True)
def isolated_wallbox_standby_recovery(tmp_path, monkeypatch):
    """Keep unexpected-standby reset state out of the copied data directory."""
    monkeypatch.setattr(
        Config,
        "WALLBOX_STANDBY_RECOVERY_FILE",
        property(lambda self: tmp_path / "wallbox_standby_recovery.json"),
    )
    yield


@pytest.fixture(autouse=True)
def isolated_tariff_state(tmp_path, monkeypatch):
    """Keep a live tariff state file out of unit tests.

    The tariff restores its stored-energy ledger on construction.  Without
    this, running the controller on the same machine and then running the
    tests would silently change the ledger and savings the tests start with.
    """
    from evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing import (
        IOctGoWithAgileOutgoingTariff,
    )

    monkeypatch.setattr(
        IOctGoWithAgileOutgoingTariff,
        "STATE_PATH",
        tmp_path / "ioctgo_agile_outgoing_state.json",
    )
    yield


@pytest.fixture(autouse=True)
def isolated_planner_history(tmp_path, monkeypatch):
    """Keep shadow-planner history out of the live data directory.

    The shadow DP is disabled by default in tests: it is deliberately slow
    enough to be realistic and would otherwise add a plan to every control
    test.  The dedicated shadow tests enable it on their own instance.
    """
    from evse_controller.planner.history import PlannerHistory
    from evse_controller.tariffs.octopus.ioctgo_with_agile_outgoing import (
        IOctGoWithAgileOutgoingTariff,
    )

    def temp_directory(self):
        if self._dir_override is not None:
            return self._dir_override
        return tmp_path / "planner_history"

    monkeypatch.setattr(PlannerHistory, "directory", property(temp_directory))
    monkeypatch.setattr(
        IOctGoWithAgileOutgoingTariff, "ENABLE_SHADOW_PLANNER", False
    )
    yield


@pytest.fixture(autouse=True)
def isolated_vehicle_profiles(tmp_path, monkeypatch):
    """Keep the vehicle timeline out of the live data directory."""
    from evse_controller.vehicle_profiles import VehicleProfileStore

    def temp_path(self):
        if self._path_override is not None:
            return self._path_override
        return tmp_path / "vehicles.json"

    monkeypatch.setattr(
        VehicleProfileStore, "path", property(temp_path)
    )
    yield


@pytest.fixture(autouse=True)
def isolated_vehicle_models(tmp_path, monkeypatch):
    """Keep fitted per-vehicle model files out of the live data directory."""
    from evse_controller.vehicle_model_fit import VehicleModelStore

    def temp_directory(self):
        if self._dir_override is not None:
            return self._dir_override
        return tmp_path / "vehicle_models"

    monkeypatch.setattr(
        VehicleModelStore, "directory", property(temp_directory)
    )
    yield


@pytest.fixture(autouse=True)
def isolated_agile_price_tail(tmp_path, monkeypatch):
    """Keep Agile price history and tail-value caches out of live data."""
    monkeypatch.setattr(
        Config,
        "AGILE_PRICE_HISTORY_DIR",
        property(lambda self: tmp_path / "agile_price_history"),
    )
    monkeypatch.setattr(
        Config,
        "AGILE_TAIL_VALUE_DIR",
        property(lambda self: tmp_path / "agile_tail_values"),
    )
    monkeypatch.setattr(
        Config,
        "AGILE_HISTORY_AUTO_BACKFILL",
        property(lambda self: False),
    )
    yield


@pytest.fixture(autouse=True)
def isolated_daily_report(tmp_path):
    """Keep the per-day energy log out of the live data directory.

    The log is a process-wide singleton because the controller, the web UI
    and the API must see the same day.  Tests point it at a temporary file and
    reset its in-memory day between cases.
    """
    from evse_controller.daily_report import daily_log

    daily_log.reset(
        tmp_path / "daily_reports",
        profile_directory=tmp_path / "load_profile",
    )
    try:
        yield daily_log
    finally:
        daily_log.reset()
        daily_log.set_directory(None)
        daily_log.set_profile_directory(None)


@pytest.fixture(autouse=True)
def isolated_battery_telemetry(tmp_path, monkeypatch):
    """Keep passive battery telemetry out of the live data directory."""
    from evse_controller.battery_telemetry import BatteryTelemetryStore

    def temp_directory(self):
        if self._dir_override is not None:
            return self._dir_override
        return tmp_path / "battery_telemetry"

    monkeypatch.setattr(
        BatteryTelemetryStore, "directory", property(temp_directory)
    )
    yield


@pytest.fixture(autouse=True)
def isolated_price_book(tmp_path, monkeypatch):
    """Keep the Agile rate cache local and never hit the network in tests."""
    from evse_controller import slot_prices

    slot_prices.price_book.reset(tmp_path / "agile_rates")
    monkeypatch.setattr(
        slot_prices, "fetch_day_rates", lambda *args, **kwargs: []
    )
    try:
        yield slot_prices.price_book
    finally:
        slot_prices.price_book.reset()
        slot_prices.price_book.set_directory(None)
