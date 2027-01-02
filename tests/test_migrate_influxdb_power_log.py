"""InfluxDB backfill into compressed daily power-log files."""

from datetime import date, datetime, timezone
import gzip
import json
from pathlib import Path
import re

from evse_controller.power_log import PowerLogStore
from evse_controller.tools.analyse_efficiency import InfluxSettings
from evse_controller.tools.migrate_influxdb_power_log import (
    build_day_query,
    build_first_query,
    migrate_influx_power_log,
    parse_day,
    resolve_completed_bounds,
)


SETTINGS = InfluxSettings(
    url="http://localhost:8086",
    token="secret",
    org="home",
    bucket="powerlog",
    measurement="measurement",
)


class FakeRecord:
    def __init__(self, timestamp, values):
        self._timestamp = timestamp
        self.values = values

    def get_time(self):
        return self._timestamp


class FakeTable:
    def __init__(self, records):
        self.records = records


class FakeQueryApi:
    """Return pivot rows whose timestamp falls inside each Flux range."""

    def __init__(self, rows, *, fail_on_day=None):
        self.rows = list(rows)
        self.fail_on_day = fail_on_day
        self.queries = []

    def query(self, query):
        self.queries.append(query)
        if "first()" in query:
            first = min((row[0] for row in self.rows), default=None)
            return [
                FakeTable(
                    [
                        FakeRecord(
                            first,
                            {"_time": first},
                        )
                    ]
                )
            ] if first is not None else []
        match = re.search(
            r"range\(start: ([^,]+), stop: ([^)]+)\)", query
        )
        start = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
        stop = datetime.fromisoformat(match.group(2).replace("Z", "+00:00"))
        if self.fail_on_day is not None and start.date() == self.fail_on_day:
            raise RuntimeError("query failed")
        records = []
        for timestamp, fields in self.rows:
            if start <= timestamp < stop:
                values = {
                    "result": "_result",
                    "table": 0,
                    "_start": start,
                    "_stop": stop,
                    "_time": timestamp,
                    "_measurement": "measurement",
                }
                values.update(fields)
                records.append(FakeRecord(timestamp, values))
        return [FakeTable(records)] if records else []


def test_day_query_pivots_all_fields_and_excludes_metadata():
    query = build_day_query(
        SETTINGS,
        datetime(2026, 12, 15, tzinfo=timezone.utc),
        datetime(2026, 12, 16, tzinfo=timezone.utc),
    )

    assert 'from(bucket: "powerlog")' in query
    assert "range(start: 2026-12-15T00:00:00Z" in query
    assert "stop: 2026-12-16T00:00:00Z" in query
    assert 'r["_measurement"] == "measurement"' in query
    assert 'pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")' in query

    first_query = build_first_query(
        SETTINGS, datetime(2026, 12, 16, tzinfo=timezone.utc)
    )
    assert "keep(columns: [\"_time\"])" in first_query
    assert "group()" in first_query
    assert "first()" in first_query


def test_completed_bounds_never_include_today():
    today = date(2026, 12, 16)

    assert resolve_completed_bounds(
        date(2026, 12, 10), date(2026, 12, 16), today=today
    ) == (date(2026, 12, 10), date(2026, 12, 15))
    assert resolve_completed_bounds(None, None, today=today) == (
        None,
        date(2026, 12, 15),
    )
    assert resolve_completed_bounds(
        date(2026, 12, 16), date(2026, 12, 16), today=today
    ) == (None, None)


def test_migrates_only_completed_days_and_compresses(tmp_path):
    rows = [
        (
            datetime(2026, 12, 15, 0, 15, tzinfo=timezone.utc),
            {
                "voltage": 240.5,
                "evseTargetCurrent": 4,
                "evseDesiredCurrent": -4.0,
                "batteryChargeLevel": 55,
                "primary_channel_1": 720.0,
                "primary_channel_1_pf": 0.98,
            },
        ),
        (
            datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
            {"voltage": 241.0, "primary_channel_1": 300.0},
        ),
        (
            datetime(2026, 12, 16, 0, 1, tzinfo=timezone.utc),
            {"voltage": 250.0},
        ),
    ]
    api = FakeQueryApi(rows)
    store = PowerLogStore(tmp_path)

    summary = migrate_influx_power_log(
        SETTINGS,
        store,
        query_api=api,
        timezone_obj=timezone.utc,
        start_day=date(2026, 12, 15),
        end_day=date(2026, 12, 16),
        now=datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc),
        batch_hours=6,
        progress=False,
    )

    assert summary.migrated == (date(2026, 12, 15),)
    assert summary.samples == 2
    assert summary.failed == ()
    assert (tmp_path / "2026-12-15.jsonl.gz").exists()
    assert not (tmp_path / "2026-12-15.jsonl").exists()
    assert not (tmp_path / "2026-12-16.jsonl.gz").exists()
    assert not list(tmp_path.glob("*.tmp"))
    assert not list(tmp_path.glob(".migrate-*"))
    assert any("pivot(" in query for query in api.queries)

    with gzip.open(
        tmp_path / "2026-12-15.jsonl.gz", "rt", encoding="utf-8"
    ) as handle:
        saved = [json.loads(line) for line in handle if line.strip()]
    assert len(saved) == 2
    assert saved[0]["measurement"] == "measurement"
    assert saved[0]["fields"]["voltage"] == 240.5
    assert saved[0]["fields"]["primary_channel_1_pf"] == 0.98
    assert "_time" not in saved[0]["fields"]
    assert saved[1]["fields"]["voltage"] == 241.0
    assert len(store.samples_for_day(date(2026, 12, 15))) == 2


def test_skip_existing_day_and_overwrite_replaces_it(tmp_path):
    day = datetime(2026, 12, 15, tzinfo=timezone.utc)
    api = FakeQueryApi([(day, {"voltage": 240.0})])
    store = PowerLogStore(tmp_path)
    common = dict(
        query_api=api,
        timezone_obj=timezone.utc,
        start_day=date(2026, 12, 15),
        end_day=date(2026, 12, 15),
        now=datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc),
        batch_hours=12,
        progress=False,
    )

    first = migrate_influx_power_log(SETTINGS, store, **common)
    second = migrate_influx_power_log(SETTINGS, store, **common)
    assert first.migrated == (date(2026, 12, 15),)
    assert second.skipped == (date(2026, 12, 15),)
    assert second.migrated == ()

    api.rows = [(day, {"voltage": 251.0})]
    third = migrate_influx_power_log(
        SETTINGS, store, overwrite=True, **common
    )
    assert third.migrated == (date(2026, 12, 15),)
    rows = store.samples_for_day(date(2026, 12, 15))
    assert rows[0]["fields"]["voltage"] == 251.0


def test_without_range_starts_at_earliest_and_excludes_today(tmp_path):
    rows = [
        (datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc), {"voltage": 1.0}),
        (datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc), {"voltage": 2.0}),
        (datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc), {"voltage": 3.0}),
    ]
    api = FakeQueryApi(rows)
    store = PowerLogStore(tmp_path)

    summary = migrate_influx_power_log(
        SETTINGS,
        store,
        query_api=api,
        timezone_obj=timezone.utc,
        start_day=None,
        end_day=None,
        now=datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc),
        batch_hours=24,
        progress=False,
    )

    assert summary.migrated == (
        date(2026, 12, 14),
        date(2026, 12, 15),
    )
    assert summary.samples == 2
    assert not (tmp_path / "2026-12-16.jsonl.gz").exists()
    assert any("first()" in query for query in api.queries)


def test_query_failure_leaves_no_partial_file(tmp_path):
    api = FakeQueryApi([], fail_on_day=date(2026, 12, 15))
    store = PowerLogStore(tmp_path)

    summary = migrate_influx_power_log(
        SETTINGS,
        store,
        query_api=api,
        timezone_obj=timezone.utc,
        start_day=date(2026, 12, 15),
        end_day=date(2026, 12, 15),
        now=datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc),
        progress=False,
    )

    assert summary.failed == (date(2026, 12, 15),)
    assert not any(tmp_path.iterdir())


def test_parse_day_reports_bad_format():
    assert parse_day("2026-12-15", flag="--start") == date(2026, 12, 15)
    try:
        parse_day("15/12/2026", flag="--start")
    except ValueError as error:
        assert "--start" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
