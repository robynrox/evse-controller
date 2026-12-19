"""Compress completed planner-history JSONL files with xz.

Completed days up to the day before yesterday are archived as
``YYYY-MM-DD.<kind>.jsonl.xz`` using xz preset 6.  Yesterday and today are
left plain append-only.  The controller starts the same pass once per local
day; this tool runs it immediately, which is useful for existing history or
from cron.

Examples::

    poetry run python -m evse_controller.tools.archive_planner_history
    PYTHONPATH=src python3 -m evse_controller.tools.archive_planner_history \\
        --through 2026-12-16
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from pathlib import Path
from typing import Optional, Sequence

from evse_controller.planner.history import PlannerHistory


def _megabytes(value: int) -> str:
    return f"{value / (1024 * 1024):.2f} MB"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compress planner-history JSONL files through the day before "
            "yesterday with xz preset 6."
        )
    )
    parser.add_argument(
        "--directory",
        default=None,
        help="Planner history directory (default: configured data path)",
    )
    parser.add_argument(
        "--through",
        metavar="YYYY-MM-DD",
        default=None,
        help=(
            "Last local day to compress, inclusive (default: day before "
            "yesterday)"
        ),
    )
    args = parser.parse_args(argv)

    history = PlannerHistory(Path(args.directory) if args.directory else None)
    if args.through:
        try:
            through = date.fromisoformat(args.through)
        except ValueError:
            parser.error("--through must be YYYY-MM-DD")
        summary = history.archive_before(through + timedelta(days=1))
    else:
        summary = history.archive_completed()

    for path in summary.compressed:
        print(f"compressed {path.name} -> {path.name}.xz")
    for path in summary.skipped:
        print(f"skipped {path.name} (archive already exists)")
    for path in summary.failed:
        print(f"failed {path.name}")
    print(
        f"{len(summary.compressed)} compressed, "
        f"{len(summary.skipped)} skipped, "
        f"{len(summary.failed)} failed; "
        f"{_megabytes(summary.bytes_before)} -> "
        f"{_megabytes(summary.bytes_after)}"
    )
    return 1 if summary.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
