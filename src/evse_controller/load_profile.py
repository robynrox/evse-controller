"""Rolling per-series load profile from sparse per-slot power histograms.

The daily report writes one profile file per day under
``data/state/load_profile``.  Each file stores, for every half-hour slot and
meter, a sparse time-weighted power histogram.  This module merges the recent
files and produces the per-slot estimates used by the export planner and the
load-profile reports.

The profile is intentionally a persistence forecast: it says what a meter has
done at this time of day over the last few weeks, not what it will do
tomorrow.  It uses measured days only.  Missing days are not synthesised as
zero or as a base-load prior: a short window simply means a less confident
forecast, and the report exposes the number of measured days.

The sparse per-slot histograms are kept whole for the DP: every non-empty
bin becomes one time-weighted sample at its bin centre (25 W by default).
They are not further grouped into a fixed number of buckets, so the observed
shape and tails survive into expected-cost planning.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import json
from pathlib import Path
from typing import Optional

from evse_controller.utils.config import config
from evse_controller.utils.logging_config import debug, warning


SLOTS_PER_DAY = 48
DEFAULT_BIN_WIDTH_W = 25.0
DEFAULT_WINDOW_DAYS = 28
DEFAULT_MIN_DAYS = 14
DEFAULT_MIN_COVERAGE_S = 600.0  # ten minutes of valid samples


@dataclass(frozen=True)
class SlotLoad:
    """One half-hour distribution, or a merged forecast for it."""

    median_w: Optional[float]
    p90_w: Optional[float]
    days: int
    coverage_s: float
    p10_w: Optional[float] = None
    mean_w: Optional[float] = None
    #: Sparse time-weighted samples as ``(watts, weight)``.  Every non-empty
    #: stored bin is kept as one sample at its bin centre.
    samples: tuple[tuple[float, float], ...] = ()
    #: Retained for compatibility with older report payloads.  New profiles
    #: use measured days only, so this is always 0.
    prior_days: int = 0

    @property
    def available(self) -> bool:
        return self.median_w is not None or self.p90_w is not None


class LoadProfile:
    """Merge recent sparse histograms into a per-slot load forecast."""

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        window_days: int = DEFAULT_WINDOW_DAYS,
        min_days: int = DEFAULT_MIN_DAYS,
        min_coverage_s: float = DEFAULT_MIN_COVERAGE_S,
        bin_width_w: float = DEFAULT_BIN_WIDTH_W,
    ):
        self._dir_override = Path(directory) if directory else None
        self.window_days = max(1, int(window_days))
        #: Confidence threshold for callers and reports.  Forecasts are built
        #: from measured days only; ``min_days`` no longer synthesises days.
        self.min_days = max(1, int(min_days))
        self.min_coverage_s = max(0.0, float(min_coverage_s))
        self.bin_width_w = float(bin_width_w)
        self._cache: dict[tuple[date, str], list[SlotLoad]] = {}

    @property
    def directory(self) -> Path:
        if self._dir_override is not None:
            return self._dir_override
        return Path(config.LOAD_PROFILE_DIR)

    def set_directory(self, directory) -> None:
        self._dir_override = Path(directory) if directory else None
        self.reset()

    def reset(self) -> None:
        self._cache.clear()

    def for_date(
        self, day: date, series: str = "house"
    ) -> list[SlotLoad]:
        """Per-slot estimates for *day*, newest data first.

        The cache is keyed by the requested day and series.  The planner calls
        this at slot boundaries, so a day's worth of files is read at most
        once.
        """
        key = (day, series)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        merged: list[dict[int, float]] = [dict() for _ in range(SLOTS_PER_DAY)]
        days = [0] * SLOTS_PER_DAY
        coverage = [0.0] * SLOTS_PER_DAY

        for offset in range(self.window_days):
            file_day = day - timedelta(days=offset)
            data = self._read_day(file_day)
            if data is None:
                continue
            for index, slot in enumerate(data["slots"]):
                if not slot.get("closed"):
                    continue
                series_coverage = float(
                    (slot.get("coverage_s") or {}).get(series, 0.0)
                )
                if series_coverage < self.min_coverage_s:
                    continue
                series_bins = (slot.get("bins_s") or {}).get(series) or {}
                if not series_bins:
                    continue
                target = merged[index]
                for bin_index, seconds in series_bins.items():
                    target[bin_index] = target.get(bin_index, 0.0) + seconds
                days[index] += 1
                coverage[index] += series_coverage

        profile: list[SlotLoad] = []
        for index in range(SLOTS_PER_DAY):
            if days[index] == 0 or not merged[index]:
                profile.append(
                    SlotLoad(None, None, days[index], coverage[index])
                )
                continue
            # Only measured days contribute.  A short window is a confidence
            # problem, not evidence that the missing days were zero.
            profile.append(
                self._slot_load(
                    merged[index],
                    days=days[index],
                    coverage_s=coverage[index],
                )
            )

        self._cache[key] = profile
        if any(item.available for item in profile):
            used = sum(1 for item in profile if item.available)
            debug(
                f"LOAD_PROFILE: {used}/{SLOTS_PER_DAY} slots have a forecast "
                f"for {series} from up to {self.window_days} day(s)"
            )
        return profile

    def day_stats(
        self, day: date, series: str = "house"
    ) -> list[SlotLoad]:
        """The actual distribution on *day* for every slot.

        Unlike :meth:`for_date`, this is a single day and is not merged with
        previous days, so it is the right input for a forecast-accuracy report.
        """
        data = self._read_day(day)
        profile: list[SlotLoad] = []
        for index in range(SLOTS_PER_DAY):
            slot = data["slots"][index] if data is not None else {}
            bins = (slot.get("bins_s") or {}).get(series) or {}
            coverage = float(
                (slot.get("coverage_s") or {}).get(series, 0.0)
            )
            if not bins:
                profile.append(SlotLoad(None, None, 0, coverage))
                continue
            profile.append(
                self._slot_load(bins, days=1, coverage_s=coverage)
            )
        return profile

    def available_days(self) -> list[date]:
        """Days with a profile file, newest first."""
        days = []
        try:
            for path in self.directory.glob("*.json"):
                try:
                    days.append(date.fromisoformat(path.stem))
                except ValueError:
                    continue
        except OSError:
            return []
        return sorted(set(days), reverse=True)

    def _slot_load(
        self,
        bins: dict[int, float],
        *,
        days: int,
        coverage_s: float,
    ) -> SlotLoad:
        return SlotLoad(
            median_w=self._percentile(bins, 0.50),
            p90_w=self._percentile(bins, 0.90),
            days=days,
            coverage_s=coverage_s,
            p10_w=self._percentile(bins, 0.10),
            mean_w=self._mean(bins),
            samples=self._samples(bins),
        )

    def _samples(
        self, bins: dict[int, float]
    ) -> tuple[tuple[float, float], ...]:
        """Time-weighted load samples for expected-cost planning.

        The histograms are already a time distribution.  Every non-empty bin
        is kept as one sample at its bin centre, weighted by its share of the
        merged slot's time.  No further grouping is applied: keeping the whole
        sparse histogram preserves the observed shape and tails exactly at
        the stored bin resolution (the bin centre remains the 25 W-bin
        approximation).
        """
        items = [
            (index, seconds)
            for index, seconds in sorted(bins.items())
            if seconds > 0
        ]
        total = sum(seconds for _, seconds in items)
        if total <= 0:
            return ()
        return tuple(
            ((index + 0.5) * self.bin_width_w, seconds / total)
            for index, seconds in items
        )

    def _mean(self, bins: dict[int, float]) -> float:
        total = sum(value for value in bins.values() if value > 0)
        if total <= 0:
            return 0.0
        return (
            sum(
                (bin_index + 0.5) * self.bin_width_w * seconds
                for bin_index, seconds in bins.items()
                if seconds > 0
            )
            / total
        )

    def _read_day(self, day: date) -> Optional[dict]:
        path = self.directory / f"{day.isoformat()}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            warning(f"LOAD_PROFILE: Ignoring unreadable profile {path}: {exc}")
            return None
        if not isinstance(data, dict) or data.get("date") != day.isoformat():
            warning(
                f"LOAD_PROFILE: Ignoring profile with a mismatched date: {path}"
            )
            return None
        try:
            bin_width = float(data.get("bin_width_w", DEFAULT_BIN_WIDTH_W))
        except (TypeError, ValueError):
            bin_width = DEFAULT_BIN_WIDTH_W
        if abs(bin_width - self.bin_width_w) > 1e-9:
            warning(
                f"LOAD_PROFILE: Ignoring profile with bin width {bin_width}: "
                f"{path}"
            )
            return None
        slots = data.get("slots")
        if not isinstance(slots, list) or len(slots) != SLOTS_PER_DAY:
            warning(f"LOAD_PROFILE: Ignoring profile with bad slots: {path}")
            return None

        for slot in slots:
            if not isinstance(slot, dict):
                continue
            coverage = slot.get("coverage_s")
            if not isinstance(coverage, dict):
                coverage = {}
            slot["coverage_s"] = {
                str(key): float(value)
                for key, value in coverage.items()
                if isinstance(value, (int, float)) and value > 0
            }
            raw_bins = slot.get("bins_s")
            if not isinstance(raw_bins, dict):
                raw_bins = {}
            bins_by_series: dict[str, dict[int, float]] = {}
            for key, bins in raw_bins.items():
                if not isinstance(bins, dict):
                    continue
                converted: dict[int, float] = {}
                for bin_index, seconds in bins.items():
                    try:
                        index = int(bin_index)
                        value = float(seconds)
                    except (TypeError, ValueError):
                        continue
                    if value > 0:
                        converted[index] = value
                bins_by_series[str(key)] = converted
            slot["bins_s"] = bins_by_series
        return data

    def _percentile(self, bins: dict[int, float], fraction: float) -> float:
        total = sum(value for value in bins.values() if value > 0)
        if total <= 0:
            return 0.0
        target = total * max(0.0, min(1.0, fraction))
        cumulative = 0.0
        for bin_index in sorted(bins):
            count = bins[bin_index]
            if count <= 0:
                continue
            if cumulative + count >= target:
                within = (target - cumulative) / count if count else 0.0
                return (bin_index + within) * self.bin_width_w
            cumulative += count
        return max(bins) * self.bin_width_w


# Process-wide profile shared by the tariff.  Tests can point it at a
# temporary directory with ``set_directory`` or inject their own instance.
load_profile = LoadProfile()
