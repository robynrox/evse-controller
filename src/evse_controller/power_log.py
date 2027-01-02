"""Daily flat-file power log.

This is the file-based replacement for the per-sample InfluxDB sink.  Each
local day has one append-only JSONL file:

    data/state/power_log/YYYY-MM-DD.jsonl

Every line is one measurement, matching the fields written to InfluxDB::

    {"ts":"2027-01-02T13:45:01.123456+00:00","measurement":"measurement","fields":{...}}

Once a local day is over, the file is compressed to
``YYYY-MM-DD.jsonl.gz``.  gzip level 6 is used deliberately: decompression is
fast and simple, while the daily file still shrinks to a small fraction of the
plain JSONL size.  Reads accept either form and merge a compressed archive
with any late plain tail, just like the planner history reader.

The writer is best-effort: a failed disk write is logged and never interrupts
power monitoring or control.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import threading
from typing import Any, Mapping, Optional

from evse_controller.utils.config import config
from evse_controller.utils.logging_config import info, warning


PLAIN_SUFFIX = ".jsonl"
ARCHIVE_SUFFIX = ".jsonl.gz"
#: Good balance between archive size and fast decompression speed.
GZIP_COMPRESS_LEVEL = 6


@dataclass(frozen=True)
class ArchiveSummary:
    """Outcome of one power-log compression pass."""

    compressed: tuple[Path, ...] = ()
    skipped: tuple[Path, ...] = ()
    failed: tuple[Path, ...] = ()
    bytes_before: int = 0
    bytes_after: int = 0


def _day_from_name(name: str, suffix: str) -> Optional[date]:
    if not name.endswith(suffix):
        return None
    try:
        return date.fromisoformat(name[: -len(suffix)])
    except ValueError:
        return None


def _json_safe_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return number if math.isfinite(number) else None


def _sha256(path: Path, *, compressed: bool = False) -> bytes:
    digest = hashlib.sha256()
    opener = gzip.open if compressed else open
    with opener(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


class PowerLogStore:
    """Append-only per-day JSONL power log with gzip archiving."""

    def __init__(self, directory: Path | str | None = None):
        self._dir_override = Path(directory) if directory else None
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        if self._dir_override is not None:
            return self._dir_override
        return Path(config.POWER_LOG_DIR)

    def set_directory(self, directory) -> None:
        self._dir_override = Path(directory) if directory else None

    @staticmethod
    def _normalise_timestamp(timestamp) -> tuple[datetime, date]:
        if timestamp is None:
            local = datetime.now().astimezone()
        elif isinstance(timestamp, datetime):
            local = timestamp if timestamp.tzinfo is not None else timestamp.astimezone()
        elif isinstance(timestamp, (int, float)):
            local = datetime.fromtimestamp(float(timestamp)).astimezone()
        else:
            parsed = datetime.fromisoformat(str(timestamp))
            local = parsed if parsed.tzinfo is not None else parsed.astimezone()
        return local, local.date()

    def append(
        self,
        timestamp,
        fields: Mapping[str, Any],
        *,
        measurement: str = "measurement",
    ) -> bool:
        """Append one sample to its local day's plain JSONL file."""
        local, day = self._normalise_timestamp(timestamp)
        path = self.directory / f"{day.isoformat()}{PLAIN_SUFFIX}"
        payload = {
            "ts": local.isoformat(),
            "measurement": str(measurement),
            "fields": {
                str(name): _json_safe_value(value)
                for name, value in fields.items()
            },
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(
                payload,
                default=str,
                separators=(",", ":"),
                allow_nan=False,
            )
            with self._lock:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            return True
        except (OSError, TypeError, ValueError) as exc:
            warning(f"POWER LOG: Could not append to {path}: {exc}")
            return False

    def samples_for_day(self, day: date) -> list[dict]:
        """Return samples for *day*, including an archived or plain file."""
        rows: list[dict] = []
        sources = (
            (
                self.directory
                / f"{day.isoformat()}{ARCHIVE_SUFFIX}",
                True,
            ),
            (
                self.directory
                / f"{day.isoformat()}{PLAIN_SUFFIX}",
                False,
            ),
        )
        for path, compressed in sources:
            if not path.exists():
                continue
            try:
                if compressed:
                    handle = gzip.open(path, "rt", encoding="utf-8")
                else:
                    handle = path.open("r", encoding="utf-8")
                with handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            value = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(value, dict):
                            rows.append(value)
            except (OSError, EOFError, gzip.BadGzipFile) as exc:
                warning(f"POWER LOG: Could not read {path}: {exc}")
        return rows

    def available_days(self) -> list[date]:
        days: set[date] = set()
        try:
            entries = list(self.directory.iterdir())
        except OSError:
            return []
        for path in entries:
            if not path.is_file():
                continue
            for suffix in (PLAIN_SUFFIX, ARCHIVE_SUFFIX):
                day = _day_from_name(path.name, suffix)
                if day is not None:
                    days.add(day)
                    break
        return sorted(days, reverse=True)

    # -- archiving ------------------------------------------------------

    def archive_completed(self, today: Optional[date] = None) -> ArchiveSummary:
        """Compress completed days strictly before *today*."""
        today = today or date.today()
        return self.archive_before(today)

    def archive_before(self, cutoff: date) -> ArchiveSummary:
        """Compress plain daily files whose local day is before *cutoff*."""
        compressed: list[Path] = []
        skipped: list[Path] = []
        failed: list[Path] = []
        bytes_before = 0
        bytes_after = 0
        try:
            entries = sorted(self.directory.iterdir())
        except OSError:
            return ArchiveSummary()
        for path in entries:
            if not path.is_file() or not path.name.endswith(PLAIN_SUFFIX):
                continue
            day = _day_from_name(path.name, PLAIN_SUFFIX)
            if day is None or day >= cutoff:
                continue
            target = path.with_name(path.name + ".gz")
            if target.exists():
                skipped.append(path)
                continue
            try:
                before, after = self._archive_file(path, target)
            except (
                OSError,
                EOFError,
                gzip.BadGzipFile,
            ) as exc:
                warning(
                    f"POWER LOG: Could not compress {path.name}: {exc}"
                )
                failed.append(path)
                continue
            compressed.append(path)
            bytes_before += before
            bytes_after += after
            info(
                f"POWER LOG: Archived {path.name} -> {target.name} "
                f"({before:,} -> {after:,} bytes)"
            )
        return ArchiveSummary(
            compressed=tuple(compressed),
            skipped=tuple(skipped),
            failed=tuple(failed),
            bytes_before=bytes_before,
            bytes_after=bytes_after,
        )

    def _archive_file(self, path: Path, target: Path) -> tuple[int, int]:
        temporary = target.with_name(
            f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        before = 0
        after = 0
        try:
            with self._lock:
                if target.exists():
                    raise FileExistsError(f"{target.name} already exists")
                before = path.stat().st_size
                with path.open("rb") as source:
                    with temporary.open("wb") as raw:
                        with gzip.GzipFile(
                            filename="",
                            mode="wb",
                            fileobj=raw,
                            compresslevel=GZIP_COMPRESS_LEVEL,
                            mtime=0,
                        ) as gz:
                            for chunk in iter(
                                lambda: source.read(1024 * 1024), b""
                            ):
                                gz.write(chunk)
                after = temporary.stat().st_size
                if _sha256(path) != _sha256(temporary, compressed=True):
                    raise OSError(
                        "decompressed archive does not match the source"
                    )
                os.replace(temporary, target)
                path.unlink()
            return before, after
        except Exception:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise


class PowerLogArchiver:
    """Run the power-log compression pass at most once per local day."""

    def __init__(self, store: Optional[PowerLogStore] = None):
        self._store = store
        self._lock = threading.Lock()
        self._last_attempt_date: Optional[date] = None
        self._thread: Optional[threading.Thread] = None

    def maybe_start(self, now: Optional[datetime] = None) -> bool:
        """Start one background archive pass for *now*'s local day."""
        now = now or datetime.now().astimezone()
        today = now.date()
        with self._lock:
            if self._last_attempt_date == today:
                return False
            if self._thread is not None and self._thread.is_alive():
                return False
            self._last_attempt_date = today
            store = self._store or power_log
            thread = threading.Thread(
                target=self._archive,
                args=(store, today),
                name="power-log-archive",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    @staticmethod
    def _archive(store: PowerLogStore, today: date) -> None:
        try:
            summary = store.archive_completed(today)
        except Exception as exc:
            warning(f"POWER LOG: Archive pass failed: {exc}")
            return
        if summary.compressed or summary.failed:
            info(
                "POWER LOG: Archive pass finished: "
                f"{len(summary.compressed)} compressed, "
                f"{len(summary.failed)} failed "
                f"({summary.bytes_before:,} -> "
                f"{summary.bytes_after:,} bytes)"
            )


power_log = PowerLogStore()
power_log_archiver = PowerLogArchiver()
