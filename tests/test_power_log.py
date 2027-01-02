"""Daily flat-file power log, gzip archiving and controller integration."""

from collections import deque
from datetime import date, datetime
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import evse_controller.drivers.EvseController as evse_module
import evse_controller.power_log as power_log_module
from evse_controller.drivers.EvseController import EvseController
from evse_controller.drivers.Power import Power
from evse_controller.drivers.evse.async_interface import EvseState
from evse_controller.power_log import (
    ArchiveSummary,
    PowerLogArchiver,
    PowerLogStore,
)


def test_append_and_read_round_trip_by_local_day(tmp_path):
    store = PowerLogStore(tmp_path)
    fields = {
        "voltage": 240.5,
        "evseTargetCurrent": 5,
        "evseDesiredCurrent": -4.0,
        "batteryChargeLevel": 55,
        "ac_power": -950.0,
        "channel_1": 720.0,
        "channel_1_pf": 0.98,
    }

    assert store.append(datetime(2026, 12, 15, 12, 0), fields) is True
    assert store.append(
        datetime(2026, 12, 15, 12, 0, 1), {"voltage": 241.0}
    ) is True

    assert (tmp_path / "2026-12-15.jsonl").exists()
    assert store.available_days() == [date(2026, 12, 15)]
    rows = store.samples_for_day(date(2026, 12, 15))
    assert len(rows) == 2
    assert rows[0]["measurement"] == "measurement"
    assert rows[0]["ts"].startswith("2026-12-15T12:00:00")
    assert rows[0]["fields"] == fields
    assert rows[1]["fields"] == {"voltage": 241.0}


def test_archive_compresses_only_completed_days_and_merges_late_tail(
    tmp_path,
):
    store = PowerLogStore(tmp_path)
    for index in range(200):
        store.append(
            datetime(2026, 12, 15, 12, 0, index % 60),
            {"voltage": 240.0, "sample": index},
        )
    store.append(datetime(2026, 12, 16, 0, 1), {"voltage": 239.0})

    summary = store.archive_completed(today=date(2026, 12, 16))

    archived = tmp_path / "2026-12-15.jsonl.gz"
    assert summary.compressed == (tmp_path / "2026-12-15.jsonl",)
    assert summary.failed == ()
    assert not (tmp_path / "2026-12-15.jsonl").exists()
    assert archived.exists()
    assert (tmp_path / "2026-12-16.jsonl").exists()
    assert summary.bytes_after < summary.bytes_before
    with gzip.open(archived, "rt", encoding="utf-8") as handle:
        assert len([line for line in handle if line.strip()]) == 200
    assert len(store.samples_for_day(date(2026, 12, 15))) == 200
    assert len(store.samples_for_day(date(2026, 12, 16))) == 1

    # A late append creates a plain companion; reads merge compressed + plain.
    store.append(datetime(2026, 12, 15, 23, 59), {"sample": 200})
    rows = store.samples_for_day(date(2026, 12, 15))
    assert [row["fields"]["sample"] for row in rows[-2:]] == [199, 200]


def test_failed_archive_keeps_plain_file_and_removes_temporary(
    tmp_path, monkeypatch
):
    store = PowerLogStore(tmp_path)
    store.append(datetime(2026, 12, 15, 12, 0), {"voltage": 240.0})
    plain = tmp_path / "2026-12-15.jsonl"

    def fail_replace(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(power_log_module.os, "replace", fail_replace)
    summary = store.archive_completed(today=date(2026, 12, 16))

    assert summary.compressed == ()
    assert summary.failed == (plain,)
    assert plain.exists()
    assert not (tmp_path / "2026-12-15.jsonl.gz").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_archiver_runs_at_most_once_per_day():
    class RecordingStore:
        def __init__(self):
            self.calls = []

        def archive_completed(self, today=None):
            self.calls.append(today)
            return ArchiveSummary()

    store = RecordingStore()
    archiver = PowerLogArchiver(store)
    now = datetime(2026, 12, 16, 10, 0)

    assert archiver.maybe_start(now) is True
    archiver._thread.join(2)
    assert store.calls == [date(2026, 12, 16)]
    assert archiver.maybe_start(now) is False
    assert archiver.maybe_start(now.replace(hour=23)) is False
    assert store.calls == [date(2026, 12, 16)]


def test_power_log_fields_match_the_influx_schema(monkeypatch):
    controller = object.__new__(EvseController)
    controller.evseCurrent = -4
    config = SimpleNamespace(
        SHELLY_PRIMARY_URL="primary.local",
        SHELLY_SECONDARY_URL="secondary.local",
        is_channel_in_use=lambda device, channel: True,
        get_channel_name=lambda device, channel: f"{device} Channel {channel}",
    )
    monkeypatch.setattr(evse_module, "config", config)
    power = Power(ch1Watts=500, ch2Watts=1000, voltage=241)
    primary = Power(
        ch1Watts=500, ch1Pf=0.9, ch2Watts=1000, ch2Pf=0.8
    )
    secondary = Power(
        ch1Watts=200, ch1Pf=0.7, ch2Watts=300, ch2Pf=0.6
    )
    evse_state = SimpleNamespace(
        battery_level=55,
        ac_power=-1200.0,
        ac_voltage=240.0,
        ac_current=-5.0,
        dc_voltage=360.0,
        dc_current=-3.0,
        efficiency=0.9,
    )

    fields = controller._power_log_fields(
        power, -4.0, primary, secondary, evse_state
    )

    assert fields == {
        "voltage": 241.0,
        "evseTargetCurrent": -4,
        "evseDesiredCurrent": -4.0,
        "batteryChargeLevel": 55,
        "ac_power": -1200.0,
        "ac_voltage": 240.0,
        "ac_current": -5.0,
        "dc_voltage": 360.0,
        "dc_current": -3.0,
        "dc_power": -1080.0,
        "efficiency": 0.9,
        "primary_channel_1": 500.0,
        "primary_channel_1_pf": 0.9,
        "primary_channel_2": 1000.0,
        "primary_channel_2_pf": 0.8,
        "secondary_channel_1": 200.0,
        "secondary_channel_1_pf": 0.7,
        "secondary_channel_2": 300.0,
        "secondary_channel_2_pf": 0.6,
    }


def test_update_writes_the_daily_power_log_without_influx(monkeypatch):
    captured = {}

    class FakeLog:
        def append(self, timestamp, fields, measurement="measurement"):
            captured["timestamp"] = timestamp
            captured["fields"] = dict(fields)
            captured["measurement"] = measurement
            return True

    controller = object.__new__(EvseController)
    controller.evse_power_model = Mock()
    controller.evse_power_model.get_power.return_value = 0.0
    controller.auxpower = Power()
    controller.MAX_HISTORY_POINTS = 10
    controller.history = {"entries": deque()}
    controller.pmon, controller.pmon2 = object(), object()
    controller.gridpower = Power()
    controller.batteryChargeLevel = 50
    controller.powerAtBatteryChargeLevel = None
    controller.powerAtLastHalfHourlyLog = None
    controller.nextHalfHourlyLog = 9e18
    controller.write_api = None
    controller.power_log = FakeLog()
    controller.state = 0
    controller.evseCurrent = 0
    controller.chargerState = EvseState.STANDBY
    controller._ocpp_mode_active = False
    controller.lastTargetCurrent = 0
    controller.evse = Mock()
    controller.evse.get_state.return_value = SimpleNamespace(
        current=0,
        evse_state=EvseState.STANDBY,
        battery_level=50,
        ac_power=0,
        ac_voltage=240,
        ac_current=0,
        dc_voltage=0,
        dc_current=0,
        efficiency=0,
    )
    controller.evse.get_time_until_current_change_allowed.return_value = 0
    controller.getEvseState = Mock(return_value=EvseState.STANDBY)
    controller._build_power_log_message = Mock(return_value=("", {}))
    controller._build_measurements_data = Mock(return_value={})
    controller.calculateTargetCurrent = Mock(return_value=0)
    controller.get_wallbox_state_label = Mock(return_value="STANDBY")

    config = SimpleNamespace(
        SHELLY_PRIMARY_URL="primary.local",
        SHELLY_SECONDARY_URL="",
        SHELLY_GRID_DEVICE="primary",
        SHELLY_GRID_CHANNEL=1,
        SHELLY_EVSE_DEVICE="",
        SHELLY_EVSE_CHANNEL=None,
        is_channel_in_use=lambda device, channel: True,
        get_channel_name=lambda device, channel: f"Primary Channel {channel}",
    )
    monkeypatch.setattr(evse_module, "config", config)
    monkeypatch.setattr(evse_module, "EventBus", Mock())
    monkeypatch.setattr(evse_module, "datetime", SimpleNamespace(
        now=lambda: SimpleNamespace(
            astimezone=lambda: datetime(2026, 12, 16, 12, 34, 56)
        )
    ))

    controller.update(
        controller.pmon,
        Power(ch1Watts=500, ch1Pf=0.9, ch2Watts=250, voltage=240),
    )

    assert captured["measurement"] == "measurement"
    assert captured["timestamp"] == datetime(2026, 12, 16, 12, 34, 56)
    assert captured["fields"]["voltage"] == 240.0
    assert captured["fields"]["evseTargetCurrent"] == 0
    assert captured["fields"]["evseDesiredCurrent"] == 0.0
    assert captured["fields"]["batteryChargeLevel"] == 50
    assert captured["fields"]["primary_channel_1"] == 500.0
    assert captured["fields"]["primary_channel_1_pf"] == 0.9
    assert captured["fields"]["primary_channel_2"] == 250.0
    assert "secondary_channel_1" not in captured["fields"]
