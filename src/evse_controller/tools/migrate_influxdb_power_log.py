"""Backfill the daily flat-file power log from InfluxDB.

Each completed local day is queried from InfluxDB, converted into the same
JSONL schema as the live :mod:`evse_controller.power_log` writer, compressed
to ``YYYY-MM-DD.jsonl.gz``, and placed in the configured power-log directory.

Only completed days are migrated: today is always excluded, even if a range
includes it.  Without ``--start``/``--end`` the tool migrates everything
currently available in InfluxDB through yesterday.

Examples::

    python -m evse_controller.tools.migrate_influxdb_power_log
    python -m evse_controller.tools.migrate_influxdb_power_log \\
        --start 2026-11-01 --end 2026-11-30
    python -m evse_controller.tools.migrate_influxdb_power_log \\
        --directory data/state/power_log --overwrite

Configuration precedence matches the other InfluxDB tools: CLI flags, then
``INFLUXDB_*`` environment variables, then the ``influxdb`` section of
``data/config/config.yaml``.  The token is never printed.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import date, datetime, time as datetime_time, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile
from typing import Callable, Iterable, Iterator, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from evse_controller.power_log import (
        ARCHIVE_SUFFIX,
        PLAIN_SUFFIX,
        PowerLogStore,
    )
    from evse_controller.tools.analyse_efficiency import (
        ConfigError,
        InfluxSettings,
        resolve_influx_settings,
    )
except ModuleNotFoundError:  # pragma: no cover - direct execution only
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from evse_controller.power_log import (
        ARCHIVE_SUFFIX,
        PLAIN_SUFFIX,
        PowerLogStore,
    )
    from evse_controller.tools.analyse_efficiency import (
        ConfigError,
        InfluxSettings,
        resolve_influx_settings,
    )


DEFAULT_BATCH_HOURS = 6
DEFAULT_TIMEOUT_MS = 120_000
_META_KEYS = {
    "result",
    "table",
    "_start",
    "_stop",
    "_time",
    "_measurement",
    "_field",
    "_value",
}


@dataclass(frozen=True)
class MigrationSummary:
    """What one migration run did."""

    migrated: tuple[date, ...] = ()
    skipped: tuple[date, ...] = ()
    failed: tuple[date, ...] = ()
    samples: int = 0
    bytes_after: int = 0


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _flux_time(value: datetime) -> str:
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def _flux_string(value: str) -> str:
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _parse_timezone(value: Optional[str]):
    if value:
        try:
            return ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"Unknown timezone {value!r}") from error
    tz_name = os.environ.get("TZ")
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def _local_midnight(day: date, tz) -> datetime:
    return datetime.combine(day, datetime_time.min, tzinfo=tz)


def _day_bounds_utc(day: date, tz) -> tuple[datetime, datetime]:
    start = _as_utc(_local_midnight(day, tz))
    stop = _as_utc(_local_midnight(day + timedelta(days=1), tz))
    return start, stop


def parse_day(value: str, *, flag: str) -> date:
    text = str(value).strip()
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise ValueError(
            f"{flag} must be a date in YYYY-MM-DD format, got {value!r}"
        ) from error


def resolve_completed_bounds(
    start_day: Optional[date],
    end_day: Optional[date],
    *,
    today: date,
) -> tuple[Optional[date], Optional[date]]:
    """Clamp a requested day range to completed days (ending yesterday)."""
    latest = today - timedelta(days=1)
    if end_day is not None:
        end_day = min(end_day, latest)
    else:
        end_day = latest
    if start_day is not None and start_day > end_day:
        return None, None
    return start_day, end_day


def build_day_query(
    settings: InfluxSettings,
    start: datetime,
    stop: datetime,
) -> str:
    """Build a raw-sample Flux query pivoted to one row per timestamp."""
    return "\n".join(
        [
            f"from(bucket: {_flux_string(settings.bucket)})",
            f"  |> range(start: {_flux_time(start)}, stop: {_flux_time(stop)})",
            "  |> filter(fn: (r) => "
            f"r[\"_measurement\"] == {_flux_string(settings.measurement)})",
            '  |> pivot(rowKey: ["_time"], columnKey: ["_field"], '
            'valueColumn: "_value")',
            '  |> sort(columns: ["_time"])',
        ]
    )


def build_first_query(
    settings: InfluxSettings,
    stop: datetime,
) -> str:
    """Build a Flux query for the earliest sample before *stop*."""
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return "\n".join(
        [
            f"from(bucket: {_flux_string(settings.bucket)})",
            f"  |> range(start: {_flux_time(epoch)}, stop: {_flux_time(stop)})",
            "  |> filter(fn: (r) => "
            f"r[\"_measurement\"] == {_flux_string(settings.measurement)})",
            '  |> keep(columns: ["_time"])',
            "  |> group()",
            "  |> first()",
        ]
    )


def _extract_fields(values: Mapping, measurement: str):
    fields = {}
    for key, value in values.items():
        name = str(key)
        if name in _META_KEYS or name.startswith("_"):
            continue
        fields[name] = value
    row_measurement = values.get("_measurement") or measurement
    return fields, str(row_measurement)


def _query_chunk(
    query_api,
    query: str,
    *,
    tz,
    measurement: str,
) -> list[tuple[datetime, dict, str]]:
    rows: list[tuple[datetime, dict, str]] = []
    tables = query_api.query(query)
    for table in tables:
        for record in table.records:
            timestamp = record.get_time()
            if timestamp is None:
                continue
            fields, row_measurement = _extract_fields(
                record.values, measurement
            )
            if not fields:
                continue
            local_timestamp = _as_utc(timestamp).astimezone(tz)
            rows.append((local_timestamp, fields, row_measurement))
    rows.sort(key=lambda item: item[0])
    return rows


def first_influx_timestamp(
    query_api,
    settings: InfluxSettings,
    stop: datetime,
) -> Optional[datetime]:
    tables = query_api.query(build_first_query(settings, stop))
    earliest = None
    for table in tables:
        for record in table.records:
            timestamp = record.get_time()
            if timestamp is None:
                continue
            utc = _as_utc(timestamp)
            if earliest is None or utc < earliest:
                earliest = utc
    return earliest


def iter_day_samples(
    query_api,
    settings: InfluxSettings,
    day: date,
    *,
    tz,
    batch_hours: int = DEFAULT_BATCH_HOURS,
    progress: bool = True,
) -> Iterator[tuple[datetime, dict, str]]:
    """Yield ``(local_timestamp, fields, measurement)`` for one local day."""
    if batch_hours <= 0:
        raise ValueError("batch_hours must be positive")
    day_start, day_stop = _day_bounds_utc(day, tz)
    cursor = day_start
    while cursor < day_stop:
        chunk_stop = min(
            cursor + timedelta(hours=batch_hours), day_stop
        )
        if progress:
            print(
                f"Querying {day.isoformat()} "
                f"{_flux_time(cursor)} .. {_flux_time(chunk_stop)}",
                file=sys.stderr,
            )
        query = build_day_query(settings, cursor, chunk_stop)
        yield from _query_chunk(
            query_api,
            query,
            tz=tz,
            measurement=settings.measurement,
        )
        cursor = chunk_stop


def write_day_archive(
    store: PowerLogStore,
    day: date,
    samples: Iterable[tuple[datetime, dict, str]],
    *,
    overwrite: bool = False,
) -> tuple[int, Optional[Path]]:
    """Write and compress one day, returning ``(count, target_path)``.

    The day is built in a temporary directory and only moved into place once
    complete, so a failed query cannot leave a partial daily archive.
    """
    directory = store.directory
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{day.isoformat()}{ARCHIVE_SUFFIX}"
    plain = directory / f"{day.isoformat()}{PLAIN_SUFFIX}"
    if not overwrite and (target.exists() or plain.exists()):
        return 0, None

    count = 0
    with tempfile.TemporaryDirectory(
        prefix=f".migrate-{day.isoformat()}-", dir=directory
    ) as temporary:
        temp_store = PowerLogStore(temporary)
        for timestamp, fields, measurement in samples:
            temp_store.append(
                timestamp, fields, measurement=measurement
            )
            count += 1
        if count == 0:
            return 0, None
        temp_target = Path(temporary) / f"{day.isoformat()}{ARCHIVE_SUFFIX}"
        summary = temp_store.archive_before(day + timedelta(days=1))
        if summary.failed or not temp_target.exists():
            raise OSError(f"could not compress migrated day {day}")
        if overwrite:
            if plain.exists():
                plain.unlink()
        os.replace(temp_target, target)
    return count, target


def migrate_influx_power_log(
    settings: InfluxSettings,
    store: PowerLogStore,
    *,
    query_api,
    timezone_obj,
    start_day: Optional[date],
    end_day: Optional[date],
    now: Optional[datetime] = None,
    batch_hours: int = DEFAULT_BATCH_HOURS,
    overwrite: bool = False,
    progress: bool = True,
) -> MigrationSummary:
    """Backfill completed days from InfluxDB into *store*."""
    local_now = (now or datetime.now().astimezone()).astimezone(timezone_obj)
    today = local_now.date()
    start_day, end_day = resolve_completed_bounds(
        start_day, end_day, today=today
    )
    if end_day is None:
        return MigrationSummary()

    if start_day is None:
        stop_utc = _as_utc(_local_midnight(end_day + timedelta(days=1), timezone_obj))
        earliest = first_influx_timestamp(query_api, settings, stop_utc)
        if earliest is None:
            return MigrationSummary()
        start_day = earliest.astimezone(timezone_obj).date()
        if start_day > end_day:
            return MigrationSummary()

    migrated: list[date] = []
    skipped: list[date] = []
    failed: list[date] = []
    total_samples = 0
    total_bytes = 0
    day = start_day
    while day <= end_day:
        existing = (
            store.directory / f"{day.isoformat()}{ARCHIVE_SUFFIX}"
        ).exists() or (
            store.directory / f"{day.isoformat()}{PLAIN_SUFFIX}"
        ).exists()
        if existing and not overwrite:
            skipped.append(day)
            if progress:
                print(
                    f"Skipping {day.isoformat()}: log file already exists",
                    file=sys.stderr,
                )
            day += timedelta(days=1)
            continue
        try:
            samples = iter_day_samples(
                query_api,
                settings,
                day,
                tz=timezone_obj,
                batch_hours=batch_hours,
                progress=progress,
            )
            count, target = write_day_archive(
                store, day, samples, overwrite=overwrite
            )
        except Exception as exc:
            failed.append(day)
            print(
                f"error: {day.isoformat()}: {exc}",
                file=sys.stderr,
            )
            day += timedelta(days=1)
            continue
        if target is None:
            if progress:
                print(
                    f"Skipping {day.isoformat()}: no samples found",
                    file=sys.stderr,
                )
            skipped.append(day)
        else:
            migrated.append(day)
            total_samples += count
            total_bytes += target.stat().st_size
            if progress:
                print(
                    f"Wrote {day.isoformat()} -> {target.name} "
                    f"({count:,} samples, {target.stat().st_size:,} bytes)",
                    file=sys.stderr,
                )
        day += timedelta(days=1)

    return MigrationSummary(
        migrated=tuple(migrated),
        skipped=tuple(skipped),
        failed=tuple(failed),
        samples=total_samples,
        bytes_after=total_bytes,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Backfill daily compressed power-log files from InfluxDB. "
            "Only completed days are migrated; today is excluded."
        )
    )
    parser.add_argument(
        "--start",
        help="First local day to migrate, inclusive (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--end",
        help=(
            "Last local day to migrate, inclusive (YYYY-MM-DD); "
            "default yesterday, never today"
        ),
    )
    parser.add_argument(
        "--directory",
        help="Power-log directory (default: configured POWER_LOG_DIR)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing daily file instead of skipping the day",
    )
    parser.add_argument(
        "--batch-hours",
        type=int,
        default=DEFAULT_BATCH_HOURS,
        help=f"Hours per InfluxDB query chunk (default: {DEFAULT_BATCH_HOURS})",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_MS,
        help=f"InfluxDB timeout in milliseconds (default: {DEFAULT_TIMEOUT_MS})",
    )
    parser.add_argument("--config", help="Path to config.yaml")
    parser.add_argument("--url", help="InfluxDB URL")
    parser.add_argument("--token", help="InfluxDB token")
    parser.add_argument("--org", help="InfluxDB organisation")
    parser.add_argument("--bucket", help="InfluxDB bucket")
    parser.add_argument("--measurement", help="Measurement name")
    parser.add_argument(
        "--timezone",
        help="IANA timezone for daily files (default: local/TZ)",
    )
    parser.add_argument(
        "--quiet", action="store_true", help="Suppress progress messages"
    )
    return parser


def _open_query_api(settings: InfluxSettings, timeout_ms: int):
    try:
        import influxdb_client
    except ImportError as error:  # pragma: no cover - project dependency
        raise ConfigError(
            "influxdb-client is not installed; install project dependencies."
        ) from error
    client = influxdb_client.InfluxDBClient(
        url=settings.url,
        token=settings.token,
        org=settings.org,
        timeout=timeout_ms,
    )
    return client, client.query_api()


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.batch_hours <= 0:
        print("error: --batch-hours must be positive", file=sys.stderr)
        return 2
    try:
        start_day = (
            parse_day(args.start, flag="--start") if args.start else None
        )
        end_day = parse_day(args.end, flag="--end") if args.end else None
        tz = _parse_timezone(args.timezone)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    overrides = {
        "url": args.url,
        "token": args.token,
        "org": args.org,
        "bucket": args.bucket,
        "measurement": args.measurement,
    }
    client = None
    try:
        settings, _ = resolve_influx_settings(
            config_path=args.config, overrides=overrides
        )
        store = PowerLogStore(Path(args.directory) if args.directory else None)
        client, query_api = _open_query_api(settings, args.timeout)
        summary = migrate_influx_power_log(
            settings,
            store,
            query_api=query_api,
            timezone_obj=tz,
            start_day=start_day,
            end_day=end_day,
            batch_hours=args.batch_hours,
            overwrite=args.overwrite,
            progress=not args.quiet,
        )
        print(
            f"Migrated {len(summary.migrated)} day(s), "
            f"{summary.samples:,} samples, "
            f"{summary.bytes_after:,} bytes; "
            f"skipped {len(summary.skipped)}, failed {len(summary.failed)}"
        )
        if not summary.migrated and not summary.skipped and not summary.failed:
            print("No completed days found to migrate.", file=sys.stderr)
            return 1
        return 1 if summary.failed else 0
    except (ConfigError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # network, auth or Flux query errors
        print(f"error: InfluxDB migration failed: {error}", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
