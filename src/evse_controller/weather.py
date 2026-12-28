"""Optional weather snapshots from Open-Meteo.

Weather is a reporting and research input, not a control dependency.  The
client fetches a small hourly series, normalises it, and caches it locally so
the reports keep working when the network or the API is unavailable.

There are deliberately no default coordinates or panel geometry.  If any of
latitude, longitude, panel azimuth or panel tilt is missing or invalid,
:attr:`OpenMeteoClient.configured` is false and no request is made.

Open-Meteo's ``global_tilted_irradiance`` azimuth is measured from south
(0° south, -90° east, 90° west, ±180° north).  The configuration uses the
normal compass bearing (0° north, 90° east, 180° south, 270° west), and this
module converts once at the request boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import threading
import time
from typing import Any, Optional

import requests

from evse_controller.utils.config import config
from evse_controller.utils.logging_config import debug, info, warning


OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
OPEN_METEO_HISTORICAL_FORECAST_URL = (
    "https://historical-forecast-api.open-meteo.com/v1/forecast"
)
HOURLY_VARIABLES = (
    "temperature_2m",
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "global_tilted_irradiance",
    "cloud_cover",
    "cloud_cover_low",
    "cloud_cover_mid",
    "cloud_cover_high",
    "terrestrial_radiation",
    "sunshine_duration",
    "wind_speed_10m",
)


class WeatherNotConfigured(RuntimeError):
    """Raised when a weather fetch is attempted without full geometry."""


@dataclass(frozen=True)
class WeatherHour:
    """One hourly weather row, in local wall-clock time."""

    time: datetime
    temperature_c: Optional[float]
    shortwave_radiation_wm2: Optional[float]
    direct_normal_irradiance_wm2: Optional[float]
    diffuse_radiation_wm2: Optional[float]
    tilted_irradiance_wm2: Optional[float]
    cloud_cover_pct: Optional[float]
    cloud_cover_low_pct: Optional[float] = None
    cloud_cover_mid_pct: Optional[float] = None
    cloud_cover_high_pct: Optional[float] = None
    terrestrial_radiation_wm2: Optional[float] = None
    sunshine_duration_s: Optional[float] = None
    wind_speed_10m_kmh: Optional[float] = None


@dataclass(frozen=True)
class WeatherSnapshot:
    """A normalised Open-Meteo response."""

    fetched_at: datetime
    latitude: float
    longitude: float
    panel_azimuth: float
    panel_tilt: float
    timezone: str
    hours: tuple[WeatherHour, ...]
    source: str = "open-meteo"
    model: str = "best_match"

    def hours_for_day(self, day: date) -> list[WeatherHour]:
        return [hour for hour in self.hours if hour.time.date() == day]


def _optional_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _api_azimuth(compass_azimuth: float) -> float:
    """Convert a compass bearing to Open-Meteo's south-zero convention."""
    value = float(compass_azimuth) - 180.0
    while value < -180.0:
        value += 360.0
    while value > 180.0:
        value -= 360.0
    return value


def normalise_forecast_model(value: Any) -> str:
    """Return a canonical comma-separated Open-Meteo model specification."""
    names = sorted(
        {
            part.strip()
            for part in str(value or "").split(",")
            if part.strip()
        }
    )
    return ",".join(names) if names else "best_match"


def _model_names(value: Optional[str]) -> tuple[str, ...]:
    return tuple(
        part
        for part in normalise_forecast_model(value).split(",")
        if part
    )


def _value_at(
    hourly: dict,
    key: str,
    index: int,
    models: tuple[str, ...] = (),
) -> Optional[float]:
    names = []
    if len(models) > 1:
        names.extend(f"{key}_{model}" for model in models)
    else:
        names.append(key)
        if models:
            names.append(f"{key}_{models[0]}")
    values = []
    for name in names:
        series = hourly.get(name)
        if not isinstance(series, list) or index >= len(series):
            continue
        value = _optional_float(series[index])
        if value is not None:
            values.append(value)
    if not values:
        return None
    if len(models) > 1:
        return sum(values) / len(values)
    return values[0]


def parse_weather_payload(
    payload: dict,
    *,
    fetched_at: Optional[datetime] = None,
    source: str = "open-meteo",
    model: Optional[str] = None,
) -> WeatherSnapshot:
    """Normalise an Open-Meteo forecast or archive payload."""
    hourly = payload.get("hourly") or {}
    if model is None:
        model = str(payload.get("model") or "best_match")
    resolved_model = normalise_forecast_model(model)
    models = _model_names(resolved_model)
    times = hourly.get("time") or []
    rows = []
    for index, text in enumerate(times):
        try:
            when = datetime.fromisoformat(str(text))
        except ValueError:
            continue
        rows.append(
            WeatherHour(
                time=when,
                temperature_c=_value_at(
                    hourly, "temperature_2m", index, models
                ),
                shortwave_radiation_wm2=_value_at(
                    hourly, "shortwave_radiation", index, models
                ),
                direct_normal_irradiance_wm2=_value_at(
                    hourly, "direct_normal_irradiance", index, models
                ),
                diffuse_radiation_wm2=_value_at(
                    hourly, "diffuse_radiation", index, models
                ),
                tilted_irradiance_wm2=_value_at(
                    hourly, "global_tilted_irradiance", index, models
                ),
                cloud_cover_pct=_value_at(
                    hourly, "cloud_cover", index, models
                ),
                cloud_cover_low_pct=_value_at(
                    hourly, "cloud_cover_low", index, models
                ),
                cloud_cover_mid_pct=_value_at(
                    hourly, "cloud_cover_mid", index, models
                ),
                cloud_cover_high_pct=_value_at(
                    hourly, "cloud_cover_high", index, models
                ),
                terrestrial_radiation_wm2=_value_at(
                    hourly, "terrestrial_radiation", index, models
                ),
                sunshine_duration_s=_value_at(
                    hourly, "sunshine_duration", index, models
                ),
                wind_speed_10m_kmh=_value_at(
                    hourly, "wind_speed_10m", index, models
                ),
            )
        )
    return WeatherSnapshot(
        fetched_at=fetched_at or datetime.now(),
        latitude=float(payload.get("latitude", 0.0)),
        longitude=float(payload.get("longitude", 0.0)),
        panel_azimuth=float(config.WEATHER_PANEL_AZIMUTH),
        panel_tilt=float(config.WEATHER_PANEL_TILT),
        timezone=str(payload.get("timezone", "")),
        hours=tuple(rows),
        source=source,
        model=resolved_model,
    )


def snapshot_to_payload(snapshot: WeatherSnapshot) -> dict:
    """Serialise a snapshot for the forecast or archive cache."""
    return {
        "source": snapshot.source,
        "model": snapshot.model,
        "fetched_at": snapshot.fetched_at.isoformat(),
        "latitude": snapshot.latitude,
        "longitude": snapshot.longitude,
        "panel_azimuth": snapshot.panel_azimuth,
        "panel_tilt": snapshot.panel_tilt,
        "timezone": snapshot.timezone,
        "hours": [
            {
                "time": hour.time.isoformat(),
                "temperature_c": hour.temperature_c,
                "shortwave_radiation_wm2": hour.shortwave_radiation_wm2,
                "direct_normal_irradiance_wm2": (
                    hour.direct_normal_irradiance_wm2
                ),
                "diffuse_radiation_wm2": hour.diffuse_radiation_wm2,
                "tilted_irradiance_wm2": hour.tilted_irradiance_wm2,
                "cloud_cover_pct": hour.cloud_cover_pct,
                "cloud_cover_low_pct": hour.cloud_cover_low_pct,
                "cloud_cover_mid_pct": hour.cloud_cover_mid_pct,
                "cloud_cover_high_pct": hour.cloud_cover_high_pct,
                "terrestrial_radiation_wm2": (
                    hour.terrestrial_radiation_wm2
                ),
                "sunshine_duration_s": hour.sunshine_duration_s,
                "wind_speed_10m_kmh": hour.wind_speed_10m_kmh,
            }
            for hour in snapshot.hours
        ],
    }


def snapshot_from_payload(payload: dict) -> WeatherSnapshot:
    """Read a snapshot written by :func:`snapshot_to_payload`."""
    hours = []
    for row in payload.get("hours") or []:
        hours.append(
            WeatherHour(
                time=datetime.fromisoformat(row["time"]),
                temperature_c=row.get("temperature_c"),
                shortwave_radiation_wm2=row.get(
                    "shortwave_radiation_wm2"
                ),
                direct_normal_irradiance_wm2=row.get(
                    "direct_normal_irradiance_wm2"
                ),
                diffuse_radiation_wm2=row.get("diffuse_radiation_wm2"),
                tilted_irradiance_wm2=row.get("tilted_irradiance_wm2"),
                cloud_cover_pct=row.get("cloud_cover_pct"),
                cloud_cover_low_pct=row.get("cloud_cover_low_pct"),
                cloud_cover_mid_pct=row.get("cloud_cover_mid_pct"),
                cloud_cover_high_pct=row.get("cloud_cover_high_pct"),
                terrestrial_radiation_wm2=row.get(
                    "terrestrial_radiation_wm2"
                ),
                sunshine_duration_s=row.get("sunshine_duration_s"),
                wind_speed_10m_kmh=row.get("wind_speed_10m_kmh"),
            )
        )
    return WeatherSnapshot(
        fetched_at=datetime.fromisoformat(payload["fetched_at"]),
        latitude=float(payload["latitude"]),
        longitude=float(payload["longitude"]),
        panel_azimuth=float(payload["panel_azimuth"]),
        panel_tilt=float(payload["panel_tilt"]),
        timezone=str(payload.get("timezone", "")),
        hours=tuple(hours),
        source=str(payload.get("source", "open-meteo")),
        model=str(payload.get("model", "best_match")),
    )


class WeatherForecastArchive:
    """Append-only archive of live forecast snapshots with fetch times.

    Each daily file contains one JSON snapshot per fetch, including the
    snapshot's ``fetched_at`` timestamp and every hourly weather value.  The
    normalized weather cache keeps only the latest response; this archive lets
    diagnostic pages show what was actually forecast at each lead time.
    """

    def __init__(self, directory: Optional[Path | str] = None):
        self._dir_override = Path(directory) if directory else None
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        if self._dir_override is not None:
            return self._dir_override
        return Path(config.WEATHER_FORECAST_SNAPSHOT_DIR)

    def set_directory(self, directory: Optional[Path | str]) -> None:
        self._dir_override = Path(directory) if directory else None

    def record(self, snapshot: WeatherSnapshot) -> Path:
        """Append *snapshot* to the daily JSONL archive."""
        day = snapshot.fetched_at.date()
        path = self.directory / f"{day.isoformat()}.jsonl"
        line = json.dumps(
            snapshot_to_payload(snapshot),
            separators=(",", ":"),
            sort_keys=True,
        )
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return path

    def snapshots_for_day(
        self,
        target_day: date,
        *,
        lookback_days: int = 7,
    ) -> list[WeatherSnapshot]:
        """Read archived snapshots fetched up to *lookback_days* before *target_day*.

        Snapshot files are keyed by the local fetch date.  A forecast fetched
        before the target day can cover it, so earlier daily files are read
        too.  Results are ordered oldest fetch first.
        """
        try:
            lookback = max(0, int(lookback_days))
        except (TypeError, ValueError):
            lookback = 7
        snapshots: dict[str, WeatherSnapshot] = {}
        with self._lock:
            for offset in range(lookback, -1, -1):
                fetched_day = target_day - timedelta(days=offset)
                path = self.directory / f"{fetched_day.isoformat()}.jsonl"
                if not path.exists():
                    continue
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except OSError as exc:
                    warning(
                        "WEATHER: Could not read forecast archive "
                        f"{path}: {exc}"
                    )
                    continue
                for line in lines:
                    if not line.strip():
                        continue
                    try:
                        payload = json.loads(line)
                        snapshot = snapshot_from_payload(payload)
                    except (
                        KeyError,
                        TypeError,
                        ValueError,
                        json.JSONDecodeError,
                    ):
                        continue
                    key = snapshot.fetched_at.isoformat()
                    snapshots[key] = snapshot
        return sorted(
            snapshots.values(), key=lambda item: item.fetched_at
        )


#: Process-wide archive of live weather forecast snapshots.
forecast_archive = WeatherForecastArchive()


class OpenMeteoClient:
    """Fetch, normalise and cache the optional weather series."""

    def __init__(
        self,
        *,
        session=None,
        cache_file: Optional[Path | str] = None,
        timeout: float = 15.0,
        max_age_hours: float = 3.0,
    ):
        self._session = session or requests.Session()
        self._cache_file_override = (
            Path(cache_file) if cache_file is not None else None
        )
        self.timeout = float(timeout)
        self.max_age_hours = float(max_age_hours)

    @property
    def cache_file(self) -> Path:
        if self._cache_file_override is not None:
            return self._cache_file_override
        return Path(config.WEATHER_CACHE_FILE)

    @property
    def configured(self) -> bool:
        return bool(config.WEATHER_CONFIGURED)

    def fetch(
        self,
        *,
        past_days: int = 1,
        forecast_days: int = 3,
        at: Optional[datetime] = None,
        model: Optional[str] = None,
    ) -> WeatherSnapshot:
        if not self.configured:
            raise WeatherNotConfigured(
                "Weather latitude, longitude, panel azimuth and panel tilt "
                "must all be configured"
            )
        params = {
            "latitude": config.WEATHER_LATITUDE,
            "longitude": config.WEATHER_LONGITUDE,
            "hourly": ",".join(HOURLY_VARIABLES),
            "tilt": config.WEATHER_PANEL_TILT,
            "azimuth": _api_azimuth(config.WEATHER_PANEL_AZIMUTH),
            "past_days": max(0, int(past_days)),
            "forecast_days": max(1, int(forecast_days)),
            "timezone": "auto",
        }
        selected_model = self._resolve_model(model)
        if selected_model != "best_match":
            params["models"] = selected_model
        response = self._session.get(
            OPEN_METEO_URL, params=params, timeout=self.timeout
        )
        response.raise_for_status()
        payload = response.json()
        snapshot = self._parse(payload, at=at, model=selected_model)
        self._write_cache(snapshot)
        try:
            forecast_archive.record(snapshot)
        except Exception as exc:
            warning(
                f"WEATHER: Could not archive forecast snapshot: {exc}"
            )
        return snapshot

    def load_cached(self) -> Optional[WeatherSnapshot]:
        path = self.cache_file
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            warning(f"WEATHER: Ignoring unreadable cache {path}: {exc}")
            return None
        try:
            return self._from_dict(payload)
        except (KeyError, TypeError, ValueError) as exc:
            warning(f"WEATHER: Ignoring malformed cache {path}: {exc}")
            return None

    @staticmethod
    def _resolve_model(model: Optional[str] = None) -> str:
        if model is None:
            model = getattr(config, "WEATHER_FORECAST_MODEL", "best_match")
        return normalise_forecast_model(model)

    def latest(
        self,
        *,
        max_age_hours: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> Optional[WeatherSnapshot]:
        snapshot = self.load_cached()
        if snapshot is None:
            return None
        if snapshot.model != self._resolve_model():
            return None
        max_age = self.max_age_hours if max_age_hours is None else max_age_hours
        now = now or datetime.now()
        age_hours = (now - snapshot.fetched_at).total_seconds() / 3600.0
        if max_age is not None and age_hours > max_age:
            return None
        return snapshot

    def hours_for_day(
        self,
        day: date,
        *,
        max_age_hours: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> list[WeatherHour]:
        snapshot = self.latest(max_age_hours=max_age_hours, now=now)
        return snapshot.hours_for_day(day) if snapshot is not None else []

    # -- parsing and cache ---------------------------------------------

    def _parse(
        self,
        payload: dict,
        *,
        at: Optional[datetime] = None,
        model: Optional[str] = None,
    ) -> WeatherSnapshot:
        return parse_weather_payload(
            payload,
            fetched_at=at,
            source="open-meteo",
            model=model,
        )

    def _write_cache(self, snapshot: WeatherSnapshot) -> None:
        path = self.cache_file
        payload = snapshot_to_payload(snapshot)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(json.dumps(payload, indent=2) + "\n")
            temporary.replace(path)
            debug(f"WEATHER: Wrote {path}")
        except OSError as exc:
            warning(f"WEATHER: Could not write {path}: {exc}")

    @staticmethod
    def _from_dict(payload: dict) -> WeatherSnapshot:
        return snapshot_from_payload(payload)


class OpenMeteoArchiveClient:
    """Fetch historical hourly weather from Open-Meteo's archive API."""

    url = OPEN_METEO_ARCHIVE_URL
    source = "open-meteo-archive"

    def __init__(self, *, session=None, timeout: float = 60.0):
        self._session = session or requests.Session()
        self.timeout = float(timeout)

    @property
    def configured(self) -> bool:
        return bool(config.WEATHER_CONFIGURED)

    def fetch_range(
        self,
        start: date,
        end: date,
        *,
        chunk_days: int = 31,
        model: Optional[str] = None,
    ) -> WeatherSnapshot:
        """Fetch *start*..*end* inclusive, in bounded API requests."""
        if not self.configured:
            raise WeatherNotConfigured(
                "Weather latitude, longitude, panel azimuth and panel tilt "
                "must all be configured"
            )
        if start > end:
            raise ValueError("start must not be after end")
        if chunk_days <= 0:
            raise ValueError("chunk_days must be positive")

        hours: dict[datetime, WeatherHour] = {}
        first_payload: Optional[dict] = None
        selected_model = (
            "" if model is None else normalise_forecast_model(model)
        )
        cursor = start
        while cursor <= end:
            chunk_end = min(
                end, cursor + timedelta(days=chunk_days - 1)
            )
            params = {
                "latitude": config.WEATHER_LATITUDE,
                "longitude": config.WEATHER_LONGITUDE,
                "hourly": ",".join(HOURLY_VARIABLES),
                "tilt": config.WEATHER_PANEL_TILT,
                "azimuth": _api_azimuth(config.WEATHER_PANEL_AZIMUTH),
                "start_date": cursor.isoformat(),
                "end_date": chunk_end.isoformat(),
                "timezone": "auto",
            }
            if selected_model and selected_model != "best_match":
                params["models"] = selected_model
            response = self._session.get(
                self.url,
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
            if first_payload is None:
                first_payload = payload
            snapshot = parse_weather_payload(
                payload,
                source=self.source,
                model=selected_model or None,
            )
            for hour in snapshot.hours:
                hours[hour.time] = hour
            cursor = chunk_end + timedelta(days=1)

        payload = first_payload or {}
        return WeatherSnapshot(
            fetched_at=datetime.now(),
            latitude=float(payload.get("latitude", 0.0)),
            longitude=float(payload.get("longitude", 0.0)),
            panel_azimuth=float(config.WEATHER_PANEL_AZIMUTH),
            panel_tilt=float(config.WEATHER_PANEL_TILT),
            timezone=str(payload.get("timezone", "")),
            hours=tuple(hours[key] for key in sorted(hours)),
            source=self.source,
            model=str(
                selected_model or payload.get("model") or "best_match"
            ).strip()
            or "best_match",
        )


class OpenMeteoHistoricalForecastClient(OpenMeteoArchiveClient):
    """Fetch archived forecast runs from Open-Meteo's historical API."""

    url = OPEN_METEO_HISTORICAL_FORECAST_URL
    source = "open-meteo-historical-forecast"


class WeatherRefresher:
    """Keep the optional weather cache fresh in the background.

    The controller calls :meth:`maybe_fetch` from its periodic loop.  The
    report route can call it too when a page is opened before the first
    fetch.  A failed attempt is retried after a backoff, and concurrent
    fetches are suppressed.
    """

    def __init__(
        self,
        client: Optional[OpenMeteoClient] = None,
        *,
        check_interval_seconds: float = 600.0,
        max_age_hours: float = 3.0,
        retry_seconds: float = 900.0,
    ):
        self.client = client or OpenMeteoClient()
        self.check_interval_seconds = max(1.0, float(check_interval_seconds))
        self.max_age_hours = max(0.0, float(max_age_hours))
        self.retry_seconds = max(1.0, float(retry_seconds))
        self._lock = threading.Lock()
        self._fetching = False
        self._last_check = 0.0
        self._last_attempt = 0.0

    def maybe_fetch(self, now: Optional[float] = None) -> bool:
        """Start a background fetch when the cache is missing or stale."""
        moment = time.time() if now is None else float(now)
        with self._lock:
            if not self.client.configured or self._fetching:
                return False
            if moment - self._last_check < self.check_interval_seconds:
                return False
            self._last_check = moment
            if (
                self.client.latest(
                    max_age_hours=self.max_age_hours,
                    now=datetime.now(),
                )
                is not None
            ):
                return False
            if (
                self._last_attempt
                and moment - self._last_attempt < self.retry_seconds
            ):
                return False
            self._fetching = True
            self._last_attempt = moment

        threading.Thread(
            target=self._run,
            name="WeatherRefresh",
            daemon=True,
        ).start()
        return True

    def _run(self) -> None:
        try:
            self.client.fetch()
            info("WEATHER: Fetched and cached the Open-Meteo snapshot")
        except Exception as exc:
            warning(f"WEATHER: Automatic fetch failed: {exc}")
        finally:
            with self._lock:
                self._fetching = False


#: Shared by the controller loop and the report pages.
weather_refresher = WeatherRefresher()


def main(argv=None) -> int:
    """Manual smoke test for the configured location and panel geometry."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Fetch or print the optional Open-Meteo snapshot."
    )
    parser.add_argument(
        "--cached",
        action="store_true",
        help="print the cached snapshot without fetching",
    )
    parser.add_argument(
        "--day",
        type=date.fromisoformat,
        default=None,
        help="local day to print (YYYY-MM-DD; default today)",
    )
    args = parser.parse_args(argv)

    client = OpenMeteoClient()
    if not client.configured:
        print(
            "Weather is not configured. Set weather.latitude, "
            "weather.longitude, weather.panel_azimuth and weather.panel_tilt."
        )
        return 1

    snapshot = client.load_cached() if args.cached else None
    if snapshot is None:
        try:
            snapshot = client.fetch()
        except Exception as exc:
            print(f"Weather fetch failed: {exc}")
            snapshot = client.load_cached()
            if snapshot is None:
                return 2
            print("Using the cached snapshot.")

    day = args.day or datetime.now().date()
    hours = snapshot.hours_for_day(day)
    print(
        f"Open-Meteo snapshot fetched {snapshot.fetched_at:%Y-%m-%d %H:%M} "
        f"for {snapshot.latitude:.5f}, {snapshot.longitude:.5f}"
    )
    print(
        f"Panel azimuth {snapshot.panel_azimuth:.0f}°, "
        f"tilt {snapshot.panel_tilt:.0f}°, timezone {snapshot.timezone}"
    )
    if not hours:
        print(f"No hourly rows for {day.isoformat()} in the snapshot.")
        return 0

    print(
        f"{'Time':<16} {'Temp °C':>8} {'GTI W/m²':>10} "
        f"{'GHI W/m²':>10} {'Cloud %':>8}"
    )
    for hour in hours:
        def fmt(value, width, places=1):
            if value is None:
                return f"{'-':>{width}}"
            return f"{value:{width}.{places}f}"

        print(
            f"{hour.time:%Y-%m-%d %H:%M} "
            f"{fmt(hour.temperature_c, 8)} "
            f"{fmt(hour.tilted_irradiance_wm2, 10, 0)} "
            f"{fmt(hour.shortwave_radiation_wm2, 10, 0)} "
            f"{fmt(hour.cloud_cover_pct, 8, 0)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
