#!/usr/bin/env python3
"""Walk-forward comparison of simple Agile half-hour price predictors.

Reads the historical cache produced by
``evse_controller.tools.fetch_agile_history`` and evaluates candidate
predictors one day at a time, using only strictly earlier days for each
target.  This is a research tool: it does not alter the live tariff or the
runtime rate cache.

Built-in candidates cover previous-day, rolling median/trimmed mean,
exponentially weighted moving averages (IIR), blends with a weekly lag, and a
shrunken weekday estimate.  Custom FIR weights can be supplied with
``--fir-weights`` (results are normalised to sum to one).

Example::

    python -m evse_controller.tools.compare_agile_price_predictors \\
        --cache-dir data/analysis/agile_price_history \\
        --series export --regions K --output-dir data/analysis/agile_predictors
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

from evse_controller.tools.fetch_agile_history import (
    REGION_CODES,
    cached_days,
    day_path,
    parse_day,
    parse_regions,
    parse_series,
)
from evse_controller.utils.config import config


DEFAULT_OUTPUT_DIR = "data/analysis/agile_price_predictors"
WEEKDAY_PEAK_START_SLOT = 16 * 2  # 16:00
WEEKDAY_PEAK_END_SLOT = 20 * 2   # 20:00
# Longest lookback used by any built-in predictor (weekday four-week shrink).
MAX_LOOKBACK_DAYS = 35

RateHistory = list[tuple[date, float]]


@dataclass(frozen=True)
class Predictor:
    name: str
    description: str
    function: Callable[[RateHistory, date], Optional[float]]


@dataclass
class MetricAccumulator:
    count: int = 0
    abs_sum: float = 0.0
    square_sum: float = 0.0
    signed_sum: float = 0.0
    peak_count: int = 0
    peak_abs_sum: float = 0.0
    weekend_count: int = 0
    weekend_abs_sum: float = 0.0

    def add(self, actual: float, predicted: float, *, slot: int, day: date) -> None:
        error = predicted - actual
        absolute = abs(error)
        self.count += 1
        self.abs_sum += absolute
        self.square_sum += error * error
        self.signed_sum += error
        if day.weekday() < 5 and WEEKDAY_PEAK_START_SLOT <= slot < WEEKDAY_PEAK_END_SLOT:
            self.peak_count += 1
            self.peak_abs_sum += absolute
        if day.weekday() >= 5:
            self.weekend_count += 1
            self.weekend_abs_sum += absolute

    def merge(self, other: "MetricAccumulator") -> None:
        self.count += other.count
        self.abs_sum += other.abs_sum
        self.square_sum += other.square_sum
        self.signed_sum += other.signed_sum
        self.peak_count += other.peak_count
        self.peak_abs_sum += other.peak_abs_sum
        self.weekend_count += other.weekend_count
        self.weekend_abs_sum += other.weekend_abs_sum

    def as_dict(self) -> dict:
        return {
            "samples": self.count,
            "mae_p": self.abs_sum / self.count if self.count else None,
            "rmse_p": (
                math.sqrt(self.square_sum / self.count)
                if self.count
                else None
            ),
            "bias_p": self.signed_sum / self.count if self.count else None,
            "weekday_peak_mae_p": (
                self.peak_abs_sum / self.peak_count
                if self.peak_count
                else None
            ),
            "weekend_mae_p": (
                self.weekend_abs_sum / self.weekend_count
                if self.weekend_count
                else None
            ),
        }


def _lagged(history: RateHistory, day: date, max_lag: int) -> list[tuple[int, float]]:
    rows = []
    for previous_day, value in history:
        lag = (day - previous_day).days
        if 1 <= lag <= max_lag:
            rows.append((lag, float(value)))
    return rows


def _median(history: RateHistory, day: date, window: int) -> Optional[float]:
    rows = _lagged(history, day, window)
    if not rows:
        return None
    return float(statistics.median(value for _lag, value in rows))


def _trimmed_mean(
    history: RateHistory, day: date, window: int
) -> Optional[float]:
    values = sorted(value for _lag, value in _lagged(history, day, window))
    if not values:
        return None
    if len(values) >= 5:
        values = values[1:-1]
    return float(statistics.fmean(values))


def _ewma(
    history: RateHistory,
    day: date,
    half_life: float,
    max_lag: int = 21,
) -> Optional[float]:
    rows = _lagged(history, day, max_lag)
    if not rows:
        return None
    total_weight = 0.0
    total = 0.0
    for lag, value in rows:
        weight = 2.0 ** (-lag / max(1e-9, float(half_life)))
        total += weight * value
        total_weight += weight
    return total / total_weight if total_weight else None


def _blend(
    history: RateHistory,
    day: date,
    first: Callable[[RateHistory, date], Optional[float]],
    second: Callable[[RateHistory, date], Optional[float]],
    first_weight: float,
) -> Optional[float]:
    a = first(history, day)
    b = second(history, day)
    if a is None or b is None:
        return None
    return first_weight * a + (1.0 - first_weight) * b


def _fir(
    weights: Sequence[float],
) -> Callable[[RateHistory, date], Optional[float]]:
    clean = [max(0.0, float(weight)) for weight in weights]
    total = sum(clean)
    if total <= 0:
        raise ValueError("FIR weights must have a positive sum")
    clean = [weight / total for weight in clean]

    def predict(history: RateHistory, day: date) -> Optional[float]:
        by_lag = {
            lag: value
            for lag, value in _lagged(history, day, len(clean))
        }
        if not by_lag:
            return None
        available = [
            (index + 1, weight)
            for index, weight in enumerate(clean)
            if (index + 1) in by_lag
        ]
        if not available:
            return None
        weight_sum = sum(weight for _lag, weight in available)
        return sum(
            weight * by_lag[lag] for lag, weight in available
        ) / weight_sum

    return predict


def _weekday_shrunk(
    history: RateHistory, day: date, weeks: int = 4, shrink: float = 2.0
) -> Optional[float]:
    same_weekday = [
        value
        for lag_days in range(7, 7 * weeks + 1, 7)
        for previous_day, value in history
        if (day - previous_day).days == lag_days
    ]
    recent = [
        value
        for lag, value in _lagged(history, day, 7)
    ]
    if not same_weekday:
        return _median(history, day, 7)
    prior = float(statistics.median(recent)) if recent else float(
        statistics.median(same_weekday)
    )
    return (
        sum(same_weekday) + shrink * prior
    ) / (len(same_weekday) + shrink)


def build_predictors(custom_firs: Sequence[str] = ()) -> list[Predictor]:
    def previous(history: RateHistory, day: date) -> Optional[float]:
        values = [
            value
            for previous_day, value in history
            if (day - previous_day).days == 1
        ]
        return values[-1] if values else None

    predictors = [
        Predictor("previous_day", "previous day same slot", previous),
        Predictor(
            "median7",
            "median of last 7 calendar days",
            lambda h, d: _median(h, d, 7),
        ),
        Predictor(
            "median14",
            "median of last 14 calendar days",
            lambda h, d: _median(h, d, 14),
        ),
        Predictor(
            "trimmed_mean7",
            "trimmed mean of last 7 days",
            lambda h, d: _trimmed_mean(h, d, 7),
        ),
    ]
    for half_life in (1.0, 1.5, 2.0, 3.0, 4.0, 7.0):
        predictors.append(
            Predictor(
                f"ewma_hl{half_life:g}",
                f"exponentially weighted mean, half-life {half_life:g} d",
                lambda h, d, hl=half_life: _ewma(h, d, hl),
            )
        )
    for weight in (0.5, 0.7, 0.8):
        predictors.append(
            Predictor(
                f"blend_prev_median7_{weight:.2f}",
                f"{weight:.2f} previous day + "
                f"{1 - weight:.2f} seven-day median",
                lambda h, d, w=weight: _blend(
                    h,
                    d,
                    previous,
                    lambda hh, dd: _median(hh, dd, 7),
                    w,
                ),
            )
        )
    for weekly_weight in (0.1, 0.2, 0.3):
        def lag7(history: RateHistory, day: date) -> Optional[float]:
            values = [
                value
                for previous_day, value in history
                if (day - previous_day).days == 7
            ]
            return values[-1] if values else None

        predictors.append(
            Predictor(
                f"ewma2_weekly_{weekly_weight:.1f}",
                f"EWMA half-life 2 d with {weekly_weight:.0%} lag-7 blend",
                lambda h, d, w=weekly_weight: _blend(
                    h,
                    d,
                    lag7,
                    lambda hh, dd: _ewma(hh, dd, 2.0),
                    w,
                ),
            )
        )
    predictors.append(
        Predictor(
            "weekday4_shrunk",
            "same-weekday mean over 4 weeks, shrunk to 7-day median",
            _weekday_shrunk,
        )
    )
    for index, spec in enumerate(custom_firs):
        try:
            weights = [
                float(token.strip())
                for token in str(spec).replace(" ", ",").split(",")
                if token.strip()
            ]
        except ValueError:
            raise ValueError(
                f"Invalid FIR weights {spec!r}; expected comma-separated numbers"
            )
        if not weights or any(not math.isfinite(w) or w < 0 for w in weights):
            raise ValueError("FIR weights must be non-negative finite numbers")
        predictors.append(
            Predictor(
                f"fir_custom_{index + 1}",
                "FIR weights " + ",".join(f"{w:g}" for w in weights),
                _fir(weights),
            )
        )
    return predictors


def read_series_days(
    cache_dir: Path, series: str, region: str
) -> dict[date, dict[int, float]]:
    """Load cached half-hour rates as ``{day: {slot: rate}}``."""
    result: dict[date, dict[int, float]] = {}
    for day in cached_days(cache_dir, series, region):
        path = day_path(cache_dir, series, region, day)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
        slots: dict[int, float] = {}
        for row in payload.get("rates") or []:
            if not isinstance(row, dict):
                continue
            try:
                start = datetime.fromisoformat(str(row["start"]))
                rate = float(row["rate"])
            except (KeyError, TypeError, ValueError):
                continue
            slots[start.hour * 2 + (1 if start.minute >= 30 else 0)] = rate
        if slots:
            result[day] = slots
    return result


def evaluate_series(
    days_by_date: Mapping[date, Mapping[int, float]],
    predictors: Sequence[Predictor],
    *,
    start: Optional[date] = None,
    end: Optional[date] = None,
    min_history_days: int = 7,
) -> tuple[dict[str, MetricAccumulator], int]:
    """Evaluate all predictors walk-forward over cached days."""
    days = sorted(days_by_date)
    if not days:
        return {}, 0
    first_day = days[0]
    accumulators = {predictor.name: MetricAccumulator() for predictor in predictors}
    evaluated_days = 0
    slot_history: dict[int, RateHistory] = {}
    for day in days:
        if (day - first_day).days < min_history_days:
            # Populate history for future slots but do not evaluate.
            pass
        elif (start is None or day >= start) and (end is None or day <= end):
            evaluated_days += 1
            for slot, actual in days_by_date[day].items():
                history = slot_history.get(slot, [])
                if not history:
                    continue
                for predictor in predictors:
                    try:
                        predicted = predictor.function(history, day)
                    except Exception:
                        predicted = None
                    if predicted is None:
                        continue
                    accumulators[predictor.name].add(
                        float(actual),
                        float(predicted),
                        slot=slot,
                        day=day,
                    )
        for slot, actual in days_by_date[day].items():
            rows = slot_history.setdefault(slot, [])
            rows.append((day, float(actual)))
            cutoff = day - timedelta(days=MAX_LOOKBACK_DAYS)
            if rows and rows[0][0] < cutoff:
                slot_history[slot] = [
                    row for row in rows if row[0] >= cutoff
                ]
    return accumulators, evaluated_days


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compare walk-forward predictors for cached Octopus Agile prices."
        )
    )
    parser.add_argument(
        "--cache-dir",
        default="data/analysis/agile_price_history",
        help=(
            "Historical cache directory from fetch_agile_history "
            "(default: data/analysis/agile_price_history)"
        ),
    )
    parser.add_argument(
        "--series",
        choices=("import", "export", "both"),
        default="both",
        help="Tariff series to evaluate (default: both)",
    )
    parser.add_argument(
        "--regions",
        default=None,
        help=(
            "Comma-separated DNO region letters or 'all' "
            "(default: configured region; 'all' means regions present)"
        ),
    )
    parser.add_argument("--start", help="First evaluation day (YYYY-MM-DD)")
    parser.add_argument("--end", help="Last evaluation day (YYYY-MM-DD)")
    parser.add_argument(
        "--min-history-days",
        type=int,
        default=7,
        help="Minimum calendar history before scoring (default: 7)",
    )
    parser.add_argument(
        "--fir-weights",
        action="append",
        default=[],
        help=(
            "Add a custom FIR predictor with comma-separated lag weights, "
            "e.g. --fir-weights 0.4,0.25,0.15,0.1,0.06,0.04"
        ),
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR})",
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
        cache_dir = Path(args.cache_dir).expanduser()
        start = parse_day(args.start) if args.start else None
        end = parse_day(args.end) if args.end else None
        if start is not None and end is not None and start > end:
            raise ValueError("start must not be after end")
        series_list = parse_series(args.series)
        predictors = build_predictors(args.fir_weights)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.regions is None:
        region_codes = parse_regions(None)
    elif str(args.regions).strip().lower() in ("all", "*"):
        available = sorted(
            {
                child.name
                for series in series_list
                for child in (cache_dir / series).glob("*")
                if child.is_dir()
            }
        )
        region_codes = tuple(available) or REGION_CODES
    else:
        try:
            region_codes = parse_regions(args.regions)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    summary: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cache_dir": str(cache_dir),
        "min_history_days": int(args.min_history_days),
        "series": {},
    }
    rows = []
    for series in series_list:
        series_summary = {"regions": {}, "aggregate": {}}
        aggregate: dict[str, MetricAccumulator] = {
            predictor.name: MetricAccumulator() for predictor in predictors
        }
        for region in region_codes:
            days_by_date = read_series_days(cache_dir, series, region)
            if not days_by_date:
                continue
            accumulators, evaluated_days = evaluate_series(
                days_by_date,
                predictors,
                start=start,
                end=end,
                min_history_days=int(args.min_history_days),
            )
            if not evaluated_days:
                continue
            series_summary["regions"][region] = {
                "evaluated_days": evaluated_days,
                "days_total": len(days_by_date),
                "methods": {
                    name: acc.as_dict()
                    for name, acc in accumulators.items()
                    if acc.count > 0
                },
            }
            for name, acc in accumulators.items():
                aggregate[name].merge(acc)
                methods = series_summary["regions"][region]["methods"]
                if name in methods:
                    methods[name]["evaluated_days"] = evaluated_days
                    rows.append(
                        {
                            "series": series,
                            "region": region,
                            "method": name,
                            "evaluated_days": evaluated_days,
                            **methods[name],
                        }
                    )
            if not args.quiet:
                best_name = min(
                    (
                        name
                        for name, acc in accumulators.items()
                        if acc.count > 0
                    ),
                    key=lambda name: accumulators[name].as_dict()["mae_p"],
                    default=None,
                )
                print(
                    f"{series}/{region}: {evaluated_days} day(s), "
                    f"best {best_name}",
                    file=sys.stderr,
                )
        series_summary["aggregate"] = {
            name: acc.as_dict()
            for name, acc in aggregate.items()
            if acc.count > 0
        }
        summary["series"][series] = series_summary

    output_dir = Path(args.output_dir).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if rows:
        fieldnames = [
            "series",
            "region",
            "method",
            "evaluated_days",
            "samples",
            "mae_p",
            "rmse_p",
            "bias_p",
            "weekday_peak_mae_p",
            "weekend_mae_p",
        ]
        with (output_dir / "evaluation.csv").open(
            "w", newline="", encoding="utf-8"
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow({key: row.get(key) for key in fieldnames})

    for series in series_list:
        aggregate_rows = summary["series"].get(series, {}).get(
            "aggregate", {}
        )
        if not aggregate_rows:
            continue
        if not args.quiet:
            print(f"\n{series.upper()} aggregate:")
            ranked = sorted(
                aggregate_rows.items(),
                key=lambda item: item[1]["mae_p"] or float("inf"),
            )
            for name, metrics in ranked:
                print(
                    f"  {name:28s} MAE {metrics['mae_p']:5.2f}p "
                    f"RMSE {metrics['rmse_p']:5.2f}p "
                    f"bias {metrics['bias_p']:+5.2f}p"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
