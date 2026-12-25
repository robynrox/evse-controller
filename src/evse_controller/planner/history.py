"""Append-only planner and SoC-estimator history.

This is the confidence layer: it stores what the shadow planner saw and chose,
and what the SoC estimator believed, so later reports can compare the plan with
the outcome without reconstructing either from today's data.

The format is one JSON object per line, one file per local day:

    data/state/planner_history/YYYY-MM-DD.runs.jsonl
    data/state/planner_history/YYYY-MM-DD.soc.jsonl
    data/state/planner_history/YYYY-MM-DD.decisions.jsonl
    data/state/planner_history/YYYY-MM-DD.vehicle.jsonl
    data/state/planner_history/YYYY-MM-DD.live.jsonl

JSONL is deliberate for the first slice: it is append-only, trivially
inspectable, and needs no schema migration.  A run is stored once per plan
rather than once per control cycle, SoC samples are stored once per slot,
decisions are stored only when the slot or mode changes, and live DP actions
are stored only when the selected action or slot changes.

Completed days up to the day before yesterday are compressed to
``YYYY-MM-DD.<kind>.jsonl.xz`` with xz preset 6.  Yesterday and today stay
plain so late events and the current day never race the archiver.  Reads
transparently accept both plain and compressed files.  A late append to an
already-compressed past day creates a small plain companion file; reads merge
the compressed archive first and then the plain tail.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import lzma
import os
from pathlib import Path
import shutil
import threading
from typing import Optional

from evse_controller.utils.config import config
from evse_controller.utils.logging_config import info, warning


#: xz compression preset used for archived history files.
XZ_PRESET = 6
#: Keep today and yesterday as plain append-only JSONL; archive anything older.
ARCHIVE_KEEP_DAYS = 2


@dataclass(frozen=True)
class ArchiveSummary:
    """Outcome of one planner-history compression pass."""

    compressed: tuple[Path, ...] = ()
    skipped: tuple[Path, ...] = ()
    failed: tuple[Path, ...] = ()
    bytes_before: int = 0
    bytes_after: int = 0


def _history_day(name: str) -> Optional[date]:
    """Return the local day prefix of a history filename, or None."""
    prefix = name.split(".", 1)[0]
    try:
        return date.fromisoformat(prefix)
    except ValueError:
        return None


def _sha256(path: Path, *, compressed: bool = False) -> bytes:
    digest = hashlib.sha256()
    if compressed:
        handle = lzma.open(path, "rb")
    else:
        handle = path.open("rb")
    with handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


class PlannerHistory:
    """Read/write planner-run and SoC-sample history."""

    def __init__(self, directory: Path | str | None = None):
        self._dir_override = Path(directory) if directory else None
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        if self._dir_override is not None:
            return self._dir_override
        return Path(config.PLANNER_HISTORY_DIR)

    def set_directory(self, directory) -> None:
        self._dir_override = Path(directory) if directory else None

    def record_run(self, day: date, run: dict) -> None:
        self._append(self._path(day, "runs"), run)

    def record_soc_sample(self, day: date, sample: dict) -> None:
        self._append(self._path(day, "soc"), sample)

    def record_decision(self, day: date, decision: dict) -> None:
        self._append(self._path(day, "decisions"), decision)

    def record_vehicle_event(self, day: date, event: dict) -> None:
        """Record a disconnect or reconnect event with the measured SoC."""
        self._append(self._path(day, "vehicle"), event)

    def record_live_action(self, day: date, action: dict) -> None:
        """Record the DP action actually selected for the actuator."""
        self._append(self._path(day, "live"), action)

    def runs_for_day(self, day: date) -> list[dict]:
        return self._read(self._path(day, "runs"))

    def soc_samples_for_day(self, day: date) -> list[dict]:
        return self._read(self._path(day, "soc"))

    def decisions_for_day(self, day: date) -> list[dict]:
        return self._read(self._path(day, "decisions"))

    def vehicle_events_for_day(self, day: date) -> list[dict]:
        return self._read(self._path(day, "vehicle"))

    def live_actions_for_day(self, day: date) -> list[dict]:
        return self._read(self._path(day, "live"))

    def available_days(self) -> list[date]:
        days = []
        try:
            paths = list(self.directory.iterdir())
        except OSError:
            return []
        for path in paths:
            name = path.name
            suffix = None
            if name.endswith(".runs.jsonl.xz"):
                suffix = ".runs.jsonl.xz"
            elif name.endswith(".runs.jsonl"):
                suffix = ".runs.jsonl"
            if suffix is None:
                continue
            try:
                days.append(date.fromisoformat(name[: -len(suffix)]))
            except ValueError:
                continue
        return sorted(set(days), reverse=True)

    # -- archiving ------------------------------------------------------

    def archive_completed(self, today: Optional[date] = None) -> ArchiveSummary:
        """Compress history up to the day before yesterday.

        Uses local date when *today* is omitted.  Today and yesterday are
        deliberately left as plain append-only JSONL.
        """
        today = today or date.today()
        cutoff = today - timedelta(days=ARCHIVE_KEEP_DAYS - 1)
        return self.archive_before(cutoff)

    def archive_before(self, cutoff: date) -> ArchiveSummary:
        """Compress dated ``*.jsonl`` history files with day < *cutoff*."""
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
            if not path.is_file() or not path.name.endswith(".jsonl"):
                continue
            day = _history_day(path.name)
            if day is None or day >= cutoff:
                continue
            target = path.with_name(path.name + ".xz")
            if target.exists():
                skipped.append(path)
                continue
            try:
                before, after = self._archive_file(path, target)
            except (OSError, EOFError, lzma.LZMAError) as exc:
                warning(
                    f"PLANNER_HISTORY: Could not compress {path.name}: {exc}"
                )
                failed.append(path)
                continue
            compressed.append(path)
            bytes_before += before
            bytes_after += after
            info(
                f"PLANNER_HISTORY: Archived {path.name} -> {target.name} "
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
                    with lzma.open(
                        temporary, "wb", preset=XZ_PRESET
                    ) as destination:
                        shutil.copyfileobj(
                            source, destination, length=1024 * 1024
                        )
                with temporary.open("rb") as handle:
                    os.fsync(handle.fileno())
                if _sha256(path) != _sha256(temporary, compressed=True):
                    raise OSError(
                        "decompressed archive does not match the source"
                    )
                after = temporary.stat().st_size
                os.replace(temporary, target)
                try:
                    path.unlink()
                except OSError:
                    try:
                        target.unlink()
                    except OSError:
                        pass
                    raise
            return before, after
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass

    # -- internals -----------------------------------------------------

    def _path(self, day: date, kind: str) -> Path:
        return self.directory / f"{day.isoformat()}.{kind}.jsonl"

    def _append(self, path: Path, payload: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(payload, default=str, separators=(",", ":"))
            with self._lock:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        except (OSError, TypeError, ValueError) as exc:
            warning(f"PLANNER_HISTORY: Could not append to {path}: {exc}")

    @staticmethod
    def _read(path: Path) -> list[dict]:
        rows: list[dict] = []
        archive = path.with_name(path.name + ".xz")
        sources: list[tuple[Path, bool]] = []
        if archive.exists():
            sources.append((archive, True))
        if path.exists():
            sources.append((path, False))
        for source, compressed in sources:
            try:
                if compressed:
                    handle = lzma.open(source, "rt", encoding="utf-8")
                else:
                    handle = source.open("r", encoding="utf-8")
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
            except (OSError, EOFError, lzma.LZMAError) as exc:
                warning(f"PLANNER_HISTORY: Could not read {source}: {exc}")
        return rows


class PlannerHistoryArchiver:
    """Run the history compression pass at most once per local day."""

    def __init__(self, history: Optional[PlannerHistory] = None):
        self._history = history
        self._lock = threading.Lock()
        self._last_attempt_date: Optional[date] = None
        self._thread: Optional[threading.Thread] = None

    def maybe_start(self, now: Optional[datetime] = None) -> bool:
        """Start one background archive pass for *now*'s local day."""
        now = now or datetime.now()
        today = now.date()
        with self._lock:
            if self._last_attempt_date == today:
                return False
            if self._thread is not None and self._thread.is_alive():
                return False
            self._last_attempt_date = today
            history = self._history or planner_history
            thread = threading.Thread(
                target=self._archive,
                args=(history, today),
                name="planner-history-archive",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    @staticmethod
    def _archive(history: PlannerHistory, today: date) -> None:
        try:
            summary = history.archive_completed(today)
        except Exception as exc:
            warning(f"PLANNER_HISTORY: Archive pass failed: {exc}")
            return
        if summary.compressed or summary.failed:
            info(
                "PLANNER_HISTORY: Archive pass finished: "
                f"{len(summary.compressed)} compressed, "
                f"{len(summary.failed)} failed "
                f"({summary.bytes_before:,} -> "
                f"{summary.bytes_after:,} bytes)"
            )


planner_history = PlannerHistory()
planner_history_archiver = PlannerHistoryArchiver()
