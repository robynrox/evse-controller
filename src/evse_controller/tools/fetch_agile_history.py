#!/usr/bin/env python3
"""Fetch and cache historical Octopus Agile import/export half-hour rates.

This is an offline research tool.  It does not touch the controller's small
runtime rate cache or any control state.  Rates are cached one local day per
JSON file under::

    <output-dir>/<series>/<region>/<YYYY-MM-DD>.json

where ``series`` is ``import`` or ``export``.  The Octopus API is paginated
newest-first, so an initial full backfill walks all pages; a later run with an
existing contiguous cache stops as soon as it reaches the newest cached day.

Examples
--------
Backfill export history for the configured region::

    python -m evse_controller.tools.fetch_agile_history --series export

Backfill both series for every UK region from 2024 onward::

    python -m evse_controller.tools.fetch_agile_history \\
        --series both --regions all --start 2024-01-01

Refresh a date range::

    python -m evse_controller.tools.fetch_agile_history \\
        --series import --regions K --start 2026-11-01 --end 2026-12-30 \\
        --force
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from evse_controller.tariffs.octopus.agile_rates import (
    DEFAULT_AGILE_IMPORT_PRODUCT,
    tariff_code_for_region,
)
from evse_controller.utils.config import config


DEFAULT_OUTPUT_DIR = "data/analysis/agile_price_history"
REGION_CODES = tuple("ABCDEFGHJKLMNP")
SERIES = ("import", "export")
UK_TZ = ZoneInfo("Europe/London")
API_BASE = "https://api.octopus.energy/v1/products"
CACHE_VERSION = 1
DEFAULT_PAGE_SIZE = 1500


def parse_day(value: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ValueError(
            f"Invalid date {value!r}; expected YYYY-MM-DD"
        ) from None


def parse_regions(value: Optional[str]) -> tuple[str, ...]:
    """Parse a comma-separated region list, or ``all``/``*``."""
    if value is None or not str(value).strip():
        configured = str(config.OCTOPUS_REGION or "K").strip().upper()
        return (configured if configured in REGION_CODES else "K",)
    text = str(value).strip()
    if text.lower() in ("all", "*"):
        return REGION_CODES
    regions = []
    for token in text.replace(" ", ",").split(","):
        code = token.strip().upper()
        if not code:
            continue
        if code not in REGION_CODES:
            raise ValueError(
                f"Unknown Octopus region {code!r}; expected one of "
                + ",".join(REGION_CODES)
            )
        if code not in regions:
            regions.append(code)
    if not regions:
        raise ValueError("At least one region is required")
    return tuple(regions)


def parse_series(value: Optional[str]) -> tuple[str, ...]:
    text = str(value or "both").strip().lower()
    if text == "both":
        return SERIES
    if text in SERIES:
        return (text,)
    if text == "all":
        return SERIES
    raise ValueError("series must be import, export or both")


def _product_code(series: str, region: str, args) -> str:
    if series == "import":
        return args.import_product or config.OCTOPUS_AGILE_IMPORT_PRODUCT
    if args.export_product:
        return args.export_product
    return tariff_code_for_region(region)


def _utc_bounds(
    start: Optional[date], end: Optional[date]
) -> tuple[Optional[str], Optional[str]]:
    lower = None
    upper = None
    if start is not None:
        local = datetime.combine(start, datetime_time.min, tzinfo=UK_TZ)
        lower = local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if end is not None:
        local = datetime.combine(
            end + timedelta(days=1), datetime_time.min, tzinfo=UK_TZ
        )
        upper = local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return lower, upper


class AgileHistoryClient:
    """Minimal paginated client for Octopus standard unit rates."""

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        page_size: int = DEFAULT_PAGE_SIZE,
        base_url: str = API_BASE,
        opener: Callable = urllib.request.urlopen,
    ):
        self.timeout = float(timeout)
        self.page_size = max(1, int(page_size))
        self.base_url = base_url.rstrip("/")
        self._opener = opener

    def page_url(
        self,
        product_code: str,
        region: str,
        page: int,
        *,
        start: Optional[date] = None,
        end: Optional[date] = None,
    ) -> str:
        tariff_id = f"E-1R-{product_code}-{region}"
        url = (
            f"{self.base_url}/{urllib.parse.quote(product_code)}"
            f"/electricity-tariffs/{urllib.parse.quote(tariff_id)}"
            "/standard-unit-rates/"
        )
        params: dict[str, Any] = {
            "page": max(1, int(page)),
            "page_size": self.page_size,
        }
        lower, upper = _utc_bounds(start, end)
        if lower:
            params["period__started_at__gte"] = lower
        if upper:
            params["period__started_at__lt"] = upper
        return f"{url}?{urllib.parse.urlencode(params)}"

    def fetch_page(
        self,
        product_code: str,
        region: str,
        page: int,
        *,
        start: Optional[date] = None,
        end: Optional[date] = None,
    ) -> dict:
        url = self.page_url(
            product_code, region, page, start=start, end=end
        )
        request = urllib.request.Request(
            url, headers={"User-Agent": "EVSE-Controller/1.0"}
        )
        with self._opener(request, timeout=self.timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Octopus rate response was not a JSON object")
        return payload


def day_path(
    directory: Path, series: str, region: str, day: date
) -> Path:
    return directory / series / region / f"{day.isoformat()}.json"


def read_day(path: Path) -> Optional[dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def write_day(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def cached_days(directory: Path, series: str, region: str) -> list[date]:
    folder = directory / series / region
    if not folder.is_dir():
        return []
    days = []
    for path in folder.glob("*.json"):
        try:
            days.append(date.fromisoformat(path.stem))
        except ValueError:
            continue
    return sorted(days)


def _is_contiguous(days: Sequence[date]) -> bool:
    if not days:
        return False
    return len(days) == (days[-1] - days[0]).days + 1


def _parse_rate_results(
    results: Iterable[Mapping[str, Any]],
    *,
    start: Optional[date],
    end: Optional[date],
) -> dict[date, dict[str, dict]]:
    by_day: dict[date, dict[str, dict]] = {}
    for result in results:
        if not isinstance(result, Mapping):
            continue
        valid_from = result.get("valid_from")
        valid_to = result.get("valid_to")
        value = result.get("value_inc_vat")
        if valid_from is None or valid_to is None or value is None:
            continue
        try:
            start_utc = datetime.fromisoformat(
                str(valid_from).replace("Z", "+00:00")
            )
            end_utc = datetime.fromisoformat(
                str(valid_to).replace("Z", "+00:00")
            )
            rate = float(value)
        except (TypeError, ValueError):
            continue
        if start_utc.tzinfo is None:
            start_utc = start_utc.replace(tzinfo=timezone.utc)
        if end_utc.tzinfo is None:
            end_utc = end_utc.replace(tzinfo=timezone.utc)
        local_start = start_utc.astimezone(UK_TZ)
        local_end = end_utc.astimezone(UK_TZ)
        day = local_start.date()
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        key = local_start.isoformat()
        by_day.setdefault(day, {})[key] = {
            "start": key,
            "end": local_end.isoformat(),
            "rate": round(rate, 2),
        }
    return by_day


def _merge_day(
    directory: Path,
    series: str,
    region: str,
    product_code: str,
    day: date,
    rates_by_start: Mapping[str, dict],
    fetched_at: str,
) -> tuple[bool, int]:
    path = day_path(directory, series, region, day)
    existing = read_day(path) or {}
    merged: dict[str, dict] = {}
    for item in existing.get("rates") or []:
        if not isinstance(item, dict) or "start" not in item:
            continue
        merged[str(item["start"])] = dict(item)
    merged.update(rates_by_start)
    rates = [merged[key] for key in sorted(merged)]
    payload = {
        "version": CACHE_VERSION,
        "region": region,
        "series": series,
        "product_code": product_code,
        "date": day.isoformat(),
        "fetched_at": fetched_at,
        "rates": rates,
    }
    if existing.get("rates") == rates and existing.get("product_code") == product_code:
        return False, len(rates)
    write_day(path, payload)
    return True, len(rates)


def fetch_series(
    *,
    output_dir: Path,
    series: str,
    region: str,
    product_code: str,
    client: AgileHistoryClient,
    start: Optional[date] = None,
    end: Optional[date] = None,
    force: bool = False,
    delay: float = 0.05,
    quiet: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    allow_incremental: bool = True,
) -> dict:
    existing = cached_days(output_dir, series, region)
    incremental_stop: Optional[date] = None
    if (
        allow_incremental
        and not force
        and start is None
        and existing
        and _is_contiguous(existing)
    ):
        incremental_stop = existing[-1]
    fetched_at = datetime.now(timezone.utc).isoformat()
    page = 1
    pages = 0
    records = 0
    written_days = 0
    updated_days = 0
    exhausted = False
    # When collecting incrementally we have no API date filter; otherwise the
    # start/end bounds narrow the server-side result set.
    api_start = start
    api_end = end
    while True:
        payload = client.fetch_page(
            product_code,
            region,
            page,
            start=api_start,
            end=api_end,
        )
        results = payload.get("results") or []
        if not results:
            exhausted = True
            break
        pages += 1
        records += len(results)
        parsed = _parse_rate_results(results, start=start, end=end)
        for day, rates in parsed.items():
            changed, _count = _merge_day(
                output_dir,
                series,
                region,
                product_code,
                day,
                rates,
                fetched_at,
            )
            written_days += 1
            if changed:
                updated_days += 1
        page_days = sorted(parsed)
        if incremental_stop is not None and page_days and page_days[0] <= incremental_stop:
            break
        if start is not None and page_days and page_days[0] < start:
            break
        count = payload.get("count")
        if (
            payload.get("next") is None
            and len(results) < client.page_size
        ):
            exhausted = True
            break
        if isinstance(count, int) and page * client.page_size >= count:
            exhausted = True
            break
        if len(results) < client.page_size:
            exhausted = True
            break
        page += 1
        if delay > 0:
            sleep(delay)
    if not quiet:
        print(
            f"{series}/{region}: {pages} page(s), {records} record(s), "
            f"{written_days} day(s) seen, {updated_days} updated",
            file=sys.stderr,
        )
    return {
        "series": series,
        "region": region,
        "product_code": product_code,
        "pages": pages,
        "records": records,
        "days_seen": written_days,
        "days_updated": updated_days,
        "full_history": (
            start is None
            and end is None
            and (exhausted or incremental_stop is not None)
        ),
    }


def read_manifest(output_dir: Path) -> dict:
    path = output_dir / "manifest.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def build_manifest(
    output_dir: Path,
    *,
    generated_at: Optional[str] = None,
    full_history: Optional[Mapping[tuple[str, str], bool]] = None,
) -> dict:
    manifest: dict = {
        "version": CACHE_VERSION,
        "generated_at": generated_at
        or datetime.now(timezone.utc).isoformat(),
        "series": {},
    }
    for series in SERIES:
        region_rows = {}
        series_dir = output_dir / series
        if series_dir.is_dir():
            for folder in sorted(series_dir.iterdir()):
                if not folder.is_dir():
                    continue
                region = folder.name
                days = cached_days(output_dir, series, region)
                region_rows[region] = {
                    "days": len(days),
                    "earliest": days[0].isoformat() if days else None,
                    "latest": days[-1].isoformat() if days else None,
                    "contiguous": _is_contiguous(days),
                    "full_history": bool(
                        (full_history or {}).get((series, region), False)
                    ),
                }
        manifest["series"][series] = {"regions": region_rows}
    return manifest


def write_manifest(output_dir: Path, manifest: dict) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "manifest.json"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch and cache historical Octopus Agile import/export rates."
        )
    )
    parser.add_argument(
        "--series",
        choices=("import", "export", "both"),
        default="both",
        help="Tariff series to fetch (default: both)",
    )
    parser.add_argument(
        "--regions",
        default=None,
        help=(
            "Comma-separated DNO region letters, or 'all' "
            "(default: configured Octopus region)"
        ),
    )
    parser.add_argument("--start", help="First local date (YYYY-MM-DD)")
    parser.add_argument("--end", help="Last local date (YYYY-MM-DD)")
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Cache directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--import-product",
        default=None,
        help="Override Agile import product code",
    )
    parser.add_argument(
        "--export-product",
        default=None,
        help="Override Agile Outgoing product code",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help=f"API page size (default: {DEFAULT_PAGE_SIZE})",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.05,
        help="Delay between API pages in seconds (default: 0.05)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Refetch days even when cached history is contiguous",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress messages",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        regions = parse_regions(args.regions)
        series_list = parse_series(args.series)
        start = parse_day(args.start) if args.start else None
        end = parse_day(args.end) if args.end else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if start is not None and end is not None and start > end:
        print("error: start must not be after end", file=sys.stderr)
        return 2

    output_dir = Path(args.output_dir).expanduser()
    previous_manifest = read_manifest(output_dir)
    full_history: dict[tuple[str, str], bool] = {}
    for series_name, series_payload in (
        previous_manifest.get("series") or {}
    ).items():
        if not isinstance(series_payload, dict):
            continue
        for region_name, entry in (
            series_payload.get("regions") or {}
        ).items():
            if not isinstance(entry, dict):
                continue
            # Pre-flag manifests were written only after a complete run.
            full_history[(str(series_name), str(region_name))] = bool(
                entry.get("full_history", True)
            )
    client = AgileHistoryClient(
        timeout=args.timeout,
        page_size=args.page_size,
    )
    for region in regions:
        for series in series_list:
            product_code = _product_code(series, region, args)
            allow_incremental = full_history.get((series, region), False)
            try:
                result = fetch_series(
                    output_dir=output_dir,
                    series=series,
                    region=region,
                    product_code=product_code,
                    client=client,
                    start=start,
                    end=end,
                    force=args.force,
                    delay=args.delay,
                    quiet=args.quiet,
                    allow_incremental=allow_incremental,
                )
            except Exception as exc:
                print(
                    f"error: {series}/{region}: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                return 1
            if start is None and end is None:
                full_history[(series, region)] = bool(
                    result.get("full_history")
                )
            else:
                full_history[(series, region)] = (
                    allow_incremental
                    or bool(result.get("full_history"))
                )
            write_manifest(
                output_dir,
                build_manifest(output_dir, full_history=full_history),
            )
    manifest = build_manifest(output_dir, full_history=full_history)
    write_manifest(output_dir, manifest)
    if not args.quiet:
        print(
            f"Wrote manifest to {output_dir / 'manifest.json'}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
