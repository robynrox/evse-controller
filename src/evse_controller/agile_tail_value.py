"""Representative Agile price tail and continuation-value curves.

The live DP plans over the currently published Agile price horizon.  This
module supplies an optional continuation curve derived from a representative
tail of future half-hour prices:

* persist fetched import/export half-hour rates by region and local day;
* predict representative future tail days from recent rates;
* solve a small tail DP with zero terminal value at the far end; and
* cache the resulting ``V(SOC)`` terminal credit curve for the live planner.

Nothing here is specific to a given tariff class; the tariff supplies the
tail price profiles, load forecast and DP construction settings.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
import threading
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from evse_controller.planner.dp import DpPlanner, PlannerSlot


# Version 2 gives the tail planner the full integer discharge-current set;
# older bulk-discharge-only curves must not be reused.
CACHE_VERSION = 2
PREDICTOR_NAME = "blend_prev_median7_0.50"
DEFAULT_TAIL_DAYS = 6
DEFAULT_BACKFILL_DAYS = 30
DEFAULT_TAIL_SOC_STEP_PERCENT = 0.5
SLOTS_PER_DAY = 48
UK_TZ = ZoneInfo("Europe/London")
HISTORY_LOOKBACK_DAYS = 35


def local_day(value: date | datetime | str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UK_TZ)
        return parsed.astimezone(UK_TZ).date()
    if isinstance(value, datetime):
        local = value
        if local.tzinfo is None:
            local = local.replace(tzinfo=UK_TZ)
        return local.astimezone(UK_TZ).date()
    raise TypeError(f"Cannot convert {value!r} to a local date")


def _parse_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UK_TZ)
    return parsed


def _day_path(directory: Path, series: str, region: str, day: date) -> Path:
    return directory / series / region / f"{day.isoformat()}.json"


def _read_day(path: Path) -> Optional[dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_day(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def record_price_rates(
    directory: Path | str,
    *,
    series: str,
    region: str,
    product_code: str,
    rates: Iterable[Mapping[str, Any]],
    fetched_at: Optional[datetime] = None,
) -> int:
    """Merge current fetched rates into the per-day price history cache."""
    root = Path(directory).expanduser()
    if series not in ("import", "export"):
        raise ValueError(f"Unknown Agile series {series!r}")
    by_day: dict[date, dict[str, dict]] = {}
    for item in rates or ():
        if not isinstance(item, Mapping):
            continue
        start = _parse_datetime(item.get("start"))
        end = _parse_datetime(item.get("end"))
        value = item.get("rate")
        if start is None or end is None or value is None:
            continue
        try:
            rate = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(rate):
            continue
        local_start = start.astimezone(UK_TZ)
        local_end = end.astimezone(UK_TZ)
        key = local_start.isoformat()
        by_day.setdefault(local_start.date(), {})[key] = {
            "start": key,
            "end": local_end.isoformat(),
            "rate": round(rate, 2),
        }
    stamp = (fetched_at or datetime.now(timezone.utc)).astimezone(
        timezone.utc
    ).isoformat()
    written = 0
    for day, rows in by_day.items():
        path = _day_path(root, series, region, day)
        existing = _read_day(path) or {}
        merged: dict[str, dict] = {}
        for item in existing.get("rates") or []:
            if isinstance(item, Mapping) and "start" in item:
                merged[str(item["start"])] = dict(item)
        merged.update(rows)
        rate_rows = [merged[key] for key in sorted(merged)]
        payload = {
            "version": CACHE_VERSION,
            "region": region,
            "series": series,
            "product_code": product_code,
            "date": day.isoformat(),
            "fetched_at": stamp,
            "rates": rate_rows,
        }
        if (
            existing.get("rates") != rate_rows
            or existing.get("product_code") != product_code
        ):
            _write_day(path, payload)
            written += 1
    return written


def load_price_series(
    directory: Path | str,
    *,
    series: str,
    region: str,
    start_day: Optional[date] = None,
    end_day: Optional[date] = None,
) -> dict[date, dict[int, float]]:
    """Read cached rates into ``{local_day: {slot: rate}}``."""
    root = Path(directory).expanduser() / series / region
    result: dict[date, dict[int, float]] = {}
    if not root.is_dir():
        return result
    for path in sorted(root.glob("*.json")):
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if start_day is not None and day < start_day:
            continue
        if end_day is not None and day > end_day:
            continue
        payload = _read_day(path)
        if payload is None:
            continue
        slots: dict[int, float] = {}
        for row in payload.get("rates") or []:
            if not isinstance(row, Mapping):
                continue
            start = _parse_datetime(row.get("start"))
            value = row.get("rate")
            if start is None or value is None:
                continue
            try:
                rate = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(rate):
                continue
            local = start.astimezone(UK_TZ)
            slots[local.hour * 2 + (1 if local.minute >= 30 else 0)] = rate
        if slots:
            result[day] = slots
    return result


def _predict_series_days(
    days_by_date: Mapping[date, Mapping[int, float]],
    known_day: date,
    future_days: Sequence[date],
) -> Optional[dict[date, list[float]]]:
    if known_day not in days_by_date:
        return None
    history: dict[int, list[tuple[date, float]]] = {}
    earliest = known_day - timedelta(days=HISTORY_LOOKBACK_DAYS - 1)
    for day in sorted(days_by_date):
        if day < earliest or day > known_day:
            continue
        for slot, value in days_by_date[day].items():
            if 0 <= int(slot) < SLOTS_PER_DAY:
                history.setdefault(int(slot), []).append(
                    (day, float(value))
                )
    # Agile occasionally omits the final slot(s) of a day.  Fill a missing
    # slot from the nearest earlier slot's history rather than disabling the
    # whole tail model.
    for slot in range(SLOTS_PER_DAY):
        if history.get(slot):
            continue
        donor = next(
            (
                history[candidate]
                for candidate in range(slot - 1, -1, -1)
                if history.get(candidate)
            ),
            None,
        )
        if donor is None:
            donor = next(
                (
                    history[candidate]
                    for candidate in range(slot + 1, SLOTS_PER_DAY)
                    if history.get(candidate)
                ),
                None,
            )
        if donor is None:
            return None
        history[slot] = list(donor)
    profiles: dict[date, list[float]] = {}
    for target_day in future_days:
        profile: list[float] = []
        for slot in range(SLOTS_PER_DAY):
            rows = history[slot]
            previous_day = target_day - timedelta(days=1)
            previous = next(
                (value for day, value in reversed(rows) if day == previous_day),
                None,
            )
            window = [
                value
                for day, value in rows
                if 0 < (target_day - day).days <= 7
            ]
            if not window:
                window = [value for _day, value in rows[-7:]]
            median = (
                float(statistics.median(window)) if window else None
            )
            if previous is None and median is None:
                return None
            if previous is not None and median is not None:
                predicted = 0.5 * (float(previous) + median)
            elif previous is not None:
                predicted = float(previous)
            else:
                predicted = float(median)
            profile.append(predicted)
            rows.append((target_day, predicted))
        profiles[target_day] = profile
    return profiles


def backfill_price_history(
    directory: Path | str,
    *,
    region: str,
    series_products: Mapping[str, str],
    days: int = DEFAULT_BACKFILL_DAYS,
    today: Optional[date] = None,
    timeout: float = 20.0,
    page_size: int = 1500,
) -> dict[str, dict]:
    """Backfill recent Agile history for the active region.

    Called in a background thread by the tariff when its local history is
    missing or too short for the representative-tail predictor.  It only
    fetches a bounded recent window, not the entire API archive.
    """
    from evse_controller.tools.fetch_agile_history import (
        AgileHistoryClient,
        build_manifest,
        fetch_series,
        write_manifest,
    )

    end_day = (today or date.today()) + timedelta(days=1)
    start_day = (today or date.today()) - timedelta(
        days=max(7, int(days)) - 1
    )
    root = Path(directory).expanduser()
    client = AgileHistoryClient(
        timeout=timeout, page_size=page_size
    )
    results = {}
    for series, product_code in series_products.items():
        results[series] = fetch_series(
            output_dir=root,
            series=series,
            region=region,
            product_code=product_code,
            client=client,
            start=start_day,
            end=end_day,
            force=False,
            delay=0.05,
            quiet=True,
            allow_incremental=False,
        )
    try:
        write_manifest(root, build_manifest(root))
    except OSError:
        pass
    return results


def predict_tail_profiles(
    directory: Path | str,
    *,
    series: str,
    region: str,
    known_day: date,
    future_days: Sequence[date],
) -> Optional[dict[date, list[float]]]:
    """Predict representative future tails with the 50/50 blend predictor."""
    start_day = known_day - timedelta(days=HISTORY_LOOKBACK_DAYS)
    days = load_price_series(
        directory,
        series=series,
        region=region,
        start_day=start_day,
        end_day=known_day,
    )
    return _predict_series_days(days, known_day, future_days)


def _tail_slots(
    *,
    tail_dates: Sequence[date],
    import_rows: Sequence[Sequence[float]],
    export_rows: Sequence[Sequence[float]],
    load_rows: Sequence[tuple[float, tuple[tuple[float, float], ...]]],
    max_charge_current_a: float,
    max_discharge_current_a: float,
) -> list[PlannerSlot]:
    slots: list[PlannerSlot] = []
    for day_index, day in enumerate(tail_dates):
        imp = import_rows[day_index]
        exp = export_rows[day_index]
        for slot in range(SLOTS_PER_DAY):
            start = datetime.combine(day, time.min) + timedelta(
                minutes=30 * slot
            )
            load_kw, samples = load_rows[slot]
            slots.append(
                PlannerSlot(
                    start=start,
                    slot=slot,
                    import_p=float(imp[slot]),
                    export_p=max(0.0, float(exp[slot])),
                    load_kw=float(load_kw),
                    max_charge_current_a=float(max_charge_current_a),
                    max_discharge_current_a=float(max_discharge_current_a),
                    load_samples=tuple(samples),
                    load_source=(
                        "profile"
                        if len(samples) != 1
                        or samples[0][0] != float(load_kw)
                        else "fallback"
                    ),
                )
            )
    return slots


def _interpolate_credit_curve(
    cost_values: Sequence[float],
    *,
    tail_step_percent: float,
    output_step_percent: float,
) -> Optional[list[float]]:
    if not cost_values or any(
        not math.isfinite(float(value)) for value in cost_values
    ):
        return None
    base = float(cost_values[0])
    output_count = int(round(100.0 / output_step_percent)) + 1
    tail_max_index = len(cost_values) - 1
    credits: list[float] = []
    for index in range(output_count):
        soc = index * output_step_percent
        position = soc / tail_step_percent
        lower = int(math.floor(position))
        upper = min(tail_max_index, lower + 1)
        fraction = position - lower
        lower = max(0, min(tail_max_index, lower))
        cost = (
            float(cost_values[lower]) * (1.0 - fraction)
            + float(cost_values[upper]) * fraction
        )
        credits.append(round(max(0.0, base - cost), 4))
    return credits


def _model_fingerprint(payload: Mapping[str, Any]) -> str:
    serialised = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha1(serialised.encode("utf-8")).hexdigest()[:16]


def build_tail_value_model(
    *,
    region: str,
    anchor_date: date,
    tail_dates: Sequence[date],
    import_rows: Sequence[Sequence[float]],
    export_rows: Sequence[Sequence[float]],
    load_rows: Sequence[tuple[float, tuple[tuple[float, float], ...]]],
    planner: DpPlanner,
    output_soc_step_percent: float,
    max_charge_current_a: float,
    max_discharge_current_a: float,
    metadata: Optional[Mapping[str, Any]] = None,
    model_id: Optional[str] = None,
) -> Optional[dict]:
    """Solve the representative tail and build its cached model payload."""
    if len(tail_dates) != len(import_rows) or len(tail_dates) != len(export_rows):
        return None
    slots = _tail_slots(
        tail_dates=tail_dates,
        import_rows=import_rows,
        export_rows=export_rows,
        load_rows=load_rows,
        max_charge_current_a=max_charge_current_a,
        max_discharge_current_a=max_discharge_current_a,
    )
    policy = planner.policy(slots, 0.0)
    cost_values = policy.policy_values[0]
    tail_step = float(planner.soc_step_percent)
    credit = _interpolate_credit_curve(
        cost_values,
        tail_step_percent=tail_step,
        output_step_percent=float(output_soc_step_percent),
    )
    if credit is None:
        return None
    curve_count = len(credit)
    marginal = [
        round(
            (credit[index + 1] - credit[index])
            / float(output_soc_step_percent),
            4,
        )
        for index in range(curve_count - 1)
    ]
    info = dict(metadata or {})
    fingerprint_payload = {
        "version": CACHE_VERSION,
        "predictor": PREDICTOR_NAME,
        "anchor_date": anchor_date.isoformat(),
        "tail_dates": [day.isoformat() for day in tail_dates],
        "import_rows": [[round(v, 4) for v in row] for row in import_rows],
        "export_rows": [[round(v, 4) for v in row] for row in export_rows],
        "load_rows": [
            [
                round(float(kw), 5),
                [[round(float(w), 5), round(float(weight), 6)] for w, weight in samples],
            ]
            for kw, samples in load_rows
        ],
        "metadata": info,
        "tail_soc_step_percent": tail_step,
        "output_soc_step_percent": float(output_soc_step_percent),
        "max_charge_current_a": float(max_charge_current_a),
        "max_discharge_current_a": float(max_discharge_current_a),
        "capacity_kwh": float(planner.capacity_kwh),
    }
    resolved_model_id = model_id or _model_fingerprint(
        fingerprint_payload
    )
    return {
        "version": CACHE_VERSION,
        "model_id": resolved_model_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "predictor": PREDICTOR_NAME,
        "region": region,
        "anchor_date": anchor_date.isoformat(),
        "tail_dates": [day.isoformat() for day in tail_dates],
        "tail_days": len(tail_dates),
        "tail_soc_step_percent": tail_step,
        "output_soc_step_percent": float(output_soc_step_percent),
        "planner_settings": dict(metadata or {}),
        "tail_import_price_p": [
            [round(float(v), 3) for v in row] for row in import_rows
        ],
        "tail_export_price_p": [
            [round(float(v), 3) for v in row] for row in export_rows
        ],
        "terminal_credit_p": credit,
        "marginal_value_p_per_percent": marginal,
    }


def tail_model_path(directory: Path | str, model_id: str) -> Path:
    safe = "".join(
        char if char.isalnum() or char in "-_." else "_"
        for char in str(model_id or "unknown")
    )
    return Path(directory).expanduser() / f"{safe}.json"


def save_tail_value_model(
    directory: Path | str, model: Mapping[str, Any]
) -> Path:
    path = tail_model_path(directory, str(model.get("model_id") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(model, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)
    return path


def load_tail_value_model(
    directory: Path | str, model_id: str
) -> Optional[dict]:
    path = tail_model_path(directory, model_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if str(payload.get("model_id") or "") != str(model_id):
        return None
    curve = payload.get("terminal_credit_p")
    if not isinstance(curve, list) or not curve:
        return None
    try:
        [float(value) for value in curve]
    except (TypeError, ValueError):
        return None
    return payload
