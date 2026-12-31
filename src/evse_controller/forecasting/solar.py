"""Capped solar forecast with a learned sun-position shading mask.

The default scalar model is deliberately simple and transparent:

``P_dc = kWp × GTI/1000 × performance_ratio × shade(elevation, azimuth)``
``P_ac = min(P_dc, inverter_limit_kw)``

The optional direct/diffuse model decomposes the tilted irradiance into
direct and diffuse components from Open-Meteo DNI, GHI and DHI, then learns
separate sun-position shading factors for each:

``P_dc = kWp/1000 × component_PR × (shade_direct(elev, az) × direct_tilted
                                      + shade_diffuse(elev, az) × diffuse_tilted)``

It keeps the legacy scalar fields so old model files still load and the new
model can fall back to scalar prediction whenever component weather or panel
geometry is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import math
import statistics
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from evse_controller.solar_position import solar_position


ELEVATION_BIN_DEGREES = 5.0
AZIMUTH_BIN_DEGREES = 15.0
SCALAR_SHADING_MODEL = "scalar"
DIRECT_DIFFUSE_SHADING_MODEL = "direct_diffuse"
SHADING_MODELS = (SCALAR_SHADING_MODEL, DIRECT_DIFFUSE_SHADING_MODEL)
#: Ridge prior scale: one unit of penalty corresponds to a sample at this
#: direct tilted irradiance, keeping regularisation comparable across arrays.
DIRECT_DIFFUSE_RIDGE_REFERENCE_WM2 = 240.0
DEFAULT_BIAS_WINDOW_DAYS = 14
DEFAULT_BIAS_REGULARIZATION_KW = 0.05
DEFAULT_BIAS_MIN_DAYS = 3
DEFAULT_BIAS_MIN_FACTOR = 0.25
DEFAULT_BIAS_MAX_FACTOR = 4.0


@dataclass(frozen=True)
class SolarSample:
    """One measured hourly solar observation."""

    when: datetime
    gti_wm2: float
    actual_kw: float
    dni_wm2: Optional[float] = None
    ghi_wm2: Optional[float] = None
    dhi_wm2: Optional[float] = None


def _shading_key(
    when: datetime, latitude: float, longitude: float
) -> Optional[tuple[int, int]]:
    elevation, azimuth = solar_position(when, latitude, longitude)
    if elevation <= 0:
        return None
    elevation_bin = int(
        math.floor(elevation / ELEVATION_BIN_DEGREES)
        * ELEVATION_BIN_DEGREES
    )
    azimuth_bin = int(
        math.floor(azimuth / AZIMUTH_BIN_DEGREES)
        * AZIMUTH_BIN_DEGREES
    )
    if azimuth_bin >= 360:
        azimuth_bin = int(360 - AZIMUTH_BIN_DEGREES)
    return elevation_bin, azimuth_bin


def tilted_irradiance_components(
    when: datetime,
    *,
    latitude: float,
    longitude: float,
    panel_azimuth: Optional[float],
    panel_tilt: Optional[float],
    dni_wm2: Optional[float],
    ghi_wm2: Optional[float],
    dhi_wm2: Optional[float],
) -> Optional[tuple[float, float]]:
    """Return ``(direct_tilted, diffuse_tilted)`` W/m² from components.

    ``panel_azimuth`` is the same compass bearing used in configuration.
    Returns ``None`` when any required input is missing or invalid.
    """
    if (
        panel_azimuth is None
        or panel_tilt is None
        or dni_wm2 is None
        or ghi_wm2 is None
        or dhi_wm2 is None
    ):
        return None
    try:
        dni = float(dni_wm2)
        ghi = float(ghi_wm2)
        dhi = float(dhi_wm2)
        azimuth_deg = float(panel_azimuth)
        tilt_deg = float(panel_tilt)
    except (TypeError, ValueError):
        return None
    if not all(
        math.isfinite(value)
        for value in (dni, ghi, dhi, azimuth_deg, tilt_deg)
    ):
        return None
    elevation, sun_azimuth = solar_position(
        when, float(latitude), float(longitude)
    )
    if elevation <= 0:
        return 0.0, 0.0
    elevation_rad = math.radians(elevation)
    tilt_rad = math.radians(tilt_deg)
    cos_incidence = max(
        0.0,
        math.sin(elevation_rad) * math.cos(tilt_rad)
        + math.cos(elevation_rad)
        * math.sin(tilt_rad)
        * math.cos(math.radians(sun_azimuth - azimuth_deg)),
    )
    direct = max(0.0, dni * cos_incidence)
    diffuse = max(
        0.0,
        dhi * (1.0 + math.cos(tilt_rad)) / 2.0
        + ghi * 0.2 * (1.0 - math.cos(tilt_rad)) / 2.0,
    )
    return direct, diffuse


def _serialise_factors(
    factors: Mapping[tuple[int, int], float],
) -> dict[str, float]:
    return {
        f"{elevation},{azimuth}": factor
        for (elevation, azimuth), factor in sorted(factors.items())
    }


def _parse_factors(value: Any) -> dict[tuple[int, int], float]:
    parsed = {}
    if not isinstance(value, Mapping):
        return parsed
    for key, factor in value.items():
        try:
            elevation, azimuth = str(key).split(",", 1)
            parsed[(int(elevation), int(azimuth))] = float(factor)
        except (TypeError, ValueError):
            continue
    return parsed


@dataclass(frozen=True)
class SolarBiasCorrection:
    """Recent per-slot multiplicative correction for solar forecasts.

    The weather-driven model already captures the main irradiance and
    shading response.  This small correction learns from the last few
    measured days how its recent local performance differs by clock slot.
    """

    factors: dict[int, float] = field(default_factory=dict)
    timezone: str = "Europe/London"
    window_days: int = DEFAULT_BIAS_WINDOW_DAYS
    regularization_kw: float = DEFAULT_BIAS_REGULARIZATION_KW
    min_days: int = DEFAULT_BIAS_MIN_DAYS
    fitted_start: Optional[str] = None
    fitted_end: Optional[str] = None
    days_used: int = 0

    def _zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, TypeError, ValueError):
            return ZoneInfo("UTC")

    def factor_for(self, when: datetime) -> float:
        if not self.factors:
            return 1.0
        zone = self._zone()
        local = (
            when.replace(tzinfo=zone)
            if when.tzinfo is None
            else when.astimezone(zone)
        )
        slot = local.hour * 2 + (1 if local.minute >= 30 else 0)
        try:
            return float(self.factors.get(slot, 1.0))
        except (TypeError, ValueError):
            return 1.0

    def to_dict(self) -> dict:
        return {
            "method": "slot_factor",
            "factors": {
                str(slot): round(float(factor), 6)
                for slot, factor in sorted(self.factors.items())
            },
            "timezone": self.timezone,
            "window_days": int(self.window_days),
            "regularization_kw": float(self.regularization_kw),
            "min_days": int(self.min_days),
            "fitted_start": self.fitted_start,
            "fitted_end": self.fitted_end,
            "days_used": int(self.days_used),
        }

    @classmethod
    def from_dict(
        cls, payload: Any
    ) -> Optional["SolarBiasCorrection"]:
        if not isinstance(payload, Mapping):
            return None
        raw = payload.get("factors")
        if not isinstance(raw, Mapping):
            return None
        factors = {}
        for key, value in raw.items():
            try:
                slot = int(key)
                factor = float(value)
            except (TypeError, ValueError):
                continue
            if 0 <= slot < 48 and math.isfinite(factor) and factor > 0:
                factors[slot] = factor
        if not factors:
            return None
        return cls(
            factors=factors,
            timezone=str(payload.get("timezone") or "Europe/London"),
            window_days=int(
                payload.get("window_days", DEFAULT_BIAS_WINDOW_DAYS)
            ),
            regularization_kw=float(
                payload.get(
                    "regularization_kw", DEFAULT_BIAS_REGULARIZATION_KW
                )
            ),
            min_days=int(
                payload.get("min_days", DEFAULT_BIAS_MIN_DAYS)
            ),
            fitted_start=(
                None
                if payload.get("fitted_start") is None
                else str(payload.get("fitted_start"))
            ),
            fitted_end=(
                None
                if payload.get("fitted_end") is None
                else str(payload.get("fitted_end"))
            ),
            days_used=int(payload.get("days_used", 0)),
        )


def fit_solar_bias_correction(
    records: Iterable[Any],
    solar_model: "SolarModel",
    *,
    timezone: str = "Europe/London",
    window_days: int = DEFAULT_BIAS_WINDOW_DAYS,
    regularization_kw: float = DEFAULT_BIAS_REGULARIZATION_KW,
    min_days: int = DEFAULT_BIAS_MIN_DAYS,
    min_factor: float = DEFAULT_BIAS_MIN_FACTOR,
    max_factor: float = DEFAULT_BIAS_MAX_FACTOR,
) -> Optional[SolarBiasCorrection]:
    """Fit a causal-looking per-slot factor from the latest measured days.

    ``records`` must expose ``when``, ``solar_kw``, ``gti_wm2`` and optional
    ``dni_wm2``, ``ghi_wm2`` and ``dhi_wm2`` attributes.  The fit uses the
    last *window_days* distinct local dates present in the records; it does
    not reach forward or require InfluxDB.
    """
    if window_days <= 0:
        return None
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        zone = ZoneInfo("UTC")
    window_days = max(1, int(window_days))
    min_days = max(1, int(min_days))
    regularization_kw = max(0.0, float(regularization_kw))
    by_day: dict[Any, list[Any]] = {}
    for record in records:
        when = getattr(record, "when", None)
        if not isinstance(when, datetime):
            continue
        local_when = (
            when.replace(tzinfo=zone)
            if when.tzinfo is None
            else when.astimezone(zone)
        )
        by_day.setdefault(local_when.date(), []).append(record)
    day_keys = sorted(by_day)
    if len(day_keys) < min_days:
        return None
    selected_days = day_keys[-window_days:]
    if len(selected_days) < min_days:
        return None
    actual_sum = [0.0] * 48
    predicted_sum = [0.0] * 48
    seen_days: list[set[int]] = [set() for _ in range(48)]
    for day in selected_days:
        for record in by_day[day]:
            when = getattr(record, "when", None)
            gti = getattr(record, "gti_wm2", None)
            actual = getattr(record, "solar_kw", None)
            if not isinstance(when, datetime) or gti is None or actual is None:
                continue
            try:
                actual_kw = max(0.0, float(actual))
                gti_value = float(gti)
            except (TypeError, ValueError):
                continue
            predicted = solar_model.predict(
                when,
                gti_value,
                dni_wm2=getattr(record, "dni_wm2", None),
                ghi_wm2=getattr(record, "ghi_wm2", None),
                dhi_wm2=getattr(record, "dhi_wm2", None),
                apply_bias=False,
            )
            if not math.isfinite(predicted):
                continue
            local_when = (
                when.replace(tzinfo=zone)
                if when.tzinfo is None
                else when.astimezone(zone)
            )
            slot = local_when.hour * 2 + (
                1 if local_when.minute >= 30 else 0
            )
            actual_sum[slot] += actual_kw
            predicted_sum[slot] += max(0.0, float(predicted))
            seen_days[slot].add(day)
    factors: dict[int, float] = {}
    for slot in range(48):
        if len(seen_days[slot]) < min_days:
            factors[slot] = 1.0
            continue
        factor = (actual_sum[slot] + regularization_kw) / (
            predicted_sum[slot] + regularization_kw
        )
        if not math.isfinite(factor):
            factor = 1.0
        factor = max(
            float(min_factor), min(float(max_factor), factor)
        )
        factors[slot] = factor
    return SolarBiasCorrection(
        factors=factors,
        timezone=timezone,
        window_days=window_days,
        regularization_kw=regularization_kw,
        min_days=min_days,
        fitted_start=selected_days[0].isoformat(),
        fitted_end=selected_days[-1].isoformat(),
        days_used=len(selected_days),
    )


@dataclass
class SolarModel:
    """A capped solar model with a learned sun-position mask."""

    kwp: float
    latitude: float
    longitude: float
    performance_ratio: float
    inverter_limit_kw: Optional[float] = None
    shading: dict[tuple[int, int], float] = field(default_factory=dict)
    min_samples: int = 5
    min_gti: float = 100.0
    pr_min_gti: float = 700.0
    samples: int = 0
    shading_model: str = SCALAR_SHADING_MODEL
    panel_azimuth: Optional[float] = None
    panel_tilt: Optional[float] = None
    component_performance_ratio: Optional[float] = None
    direct_shading: dict[tuple[int, int], float] = field(
        default_factory=dict
    )
    diffuse_shading: dict[tuple[int, int], float] = field(
        default_factory=dict
    )
    bias_correction: Optional[SolarBiasCorrection] = None

    def bin_for(
        self, when: datetime
    ) -> Optional[tuple[int, int]]:
        return _shading_key(when, self.latitude, self.longitude)

    @property
    def uses_direct_diffuse(self) -> bool:
        return (
            self.shading_model == DIRECT_DIFFUSE_SHADING_MODEL
            and self.component_performance_ratio is not None
            and self.panel_azimuth is not None
            and self.panel_tilt is not None
        )

    def shading_factor(self, when: datetime) -> float:
        key = self.bin_for(when)
        if key is None:
            return 0.0
        return float(self.shading.get(key, 1.0))

    def direct_shading_factor(self, when: datetime) -> float:
        key = self.bin_for(when)
        if key is None:
            return 0.0
        return float(self.direct_shading.get(key, 1.0))

    def diffuse_shading_factor(self, when: datetime) -> float:
        key = self.bin_for(when)
        if key is None:
            return 0.0
        return float(self.diffuse_shading.get(key, 1.0))

    def _components(
        self,
        when: datetime,
        dni_wm2: Optional[float],
        ghi_wm2: Optional[float],
        dhi_wm2: Optional[float],
    ) -> Optional[tuple[float, float]]:
        return tilted_irradiance_components(
            when,
            latitude=self.latitude,
            longitude=self.longitude,
            panel_azimuth=self.panel_azimuth,
            panel_tilt=self.panel_tilt,
            dni_wm2=dni_wm2,
            ghi_wm2=ghi_wm2,
            dhi_wm2=dhi_wm2,
        )

    def _capped(self, dc_kw: float) -> float:
        if dc_kw <= 0:
            return 0.0
        if self.inverter_limit_kw is not None:
            return min(dc_kw, float(self.inverter_limit_kw))
        return dc_kw

    def predict(
        self,
        when: datetime,
        gti_wm2: float,
        *,
        dni_wm2: Optional[float] = None,
        ghi_wm2: Optional[float] = None,
        dhi_wm2: Optional[float] = None,
        apply_bias: bool = True,
    ) -> float:
        """Predicted AC solar power in kW."""
        if gti_wm2 is None or gti_wm2 <= 0:
            return 0.0
        dc_kw: Optional[float] = None
        if self.uses_direct_diffuse:
            components = self._components(
                when, dni_wm2, ghi_wm2, dhi_wm2
            )
            if components is not None:
                direct, diffuse = components
                component_pr = float(self.component_performance_ratio)
                dc_kw = (
                    self.kwp
                    * component_pr
                    / 1000.0
                    * (
                        direct * self.direct_shading_factor(when)
                        + diffuse * self.diffuse_shading_factor(when)
                    )
                )
        if dc_kw is None:
            dc_kw = (
                self.kwp
                * float(gti_wm2)
                / 1000.0
                * self.performance_ratio
                * self.shading_factor(when)
            )
        if (
            apply_bias
            and self.bias_correction is not None
        ):
            dc_kw *= self.bias_correction.factor_for(when)
        return self._capped(dc_kw)

    def to_dict(self) -> dict:
        return {
            "kwp": self.kwp,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "performance_ratio": self.performance_ratio,
            "inverter_limit_kw": self.inverter_limit_kw,
            "shading": _serialise_factors(self.shading),
            "shading_model": self.shading_model,
            "panel_azimuth": self.panel_azimuth,
            "panel_tilt": self.panel_tilt,
            "component_performance_ratio": (
                self.component_performance_ratio
            ),
            "direct_shading": _serialise_factors(self.direct_shading),
            "diffuse_shading": _serialise_factors(self.diffuse_shading),
            "min_samples": self.min_samples,
            "min_gti": self.min_gti,
            "pr_min_gti": self.pr_min_gti,
            "samples": self.samples,
            **(
                {"bias_correction": self.bias_correction.to_dict()}
                if self.bias_correction is not None
                else {}
            ),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SolarModel":
        shading_model = str(
            payload.get("shading_model") or SCALAR_SHADING_MODEL
        ).strip().lower()
        if shading_model not in SHADING_MODELS:
            shading_model = SCALAR_SHADING_MODEL

        def optional_float(key: str) -> Optional[float]:
            value = payload.get(key)
            return None if value is None else float(value)

        return cls(
            kwp=float(payload["kwp"]),
            latitude=float(payload["latitude"]),
            longitude=float(payload["longitude"]),
            performance_ratio=float(payload["performance_ratio"]),
            inverter_limit_kw=(
                None
                if payload.get("inverter_limit_kw") in (None, 0)
                else float(payload["inverter_limit_kw"])
            ),
            shading=_parse_factors(payload.get("shading")),
            min_samples=int(payload.get("min_samples", 5)),
            min_gti=float(payload.get("min_gti", 100.0)),
            pr_min_gti=float(payload.get("pr_min_gti", 700.0)),
            samples=int(payload.get("samples", 0)),
            shading_model=shading_model,
            panel_azimuth=optional_float("panel_azimuth"),
            panel_tilt=optional_float("panel_tilt"),
            component_performance_ratio=optional_float(
                "component_performance_ratio"
            ),
            direct_shading=_parse_factors(
                payload.get("direct_shading")
            ),
            diffuse_shading=_parse_factors(
                payload.get("diffuse_shading")
            ),
            bias_correction=SolarBiasCorrection.from_dict(
                payload.get("bias_correction")
            ),
        )


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(
        0,
        min(
            len(ordered) - 1,
            int(round(fraction * (len(ordered) - 1))),
        ),
    )
    return ordered[index]


def _fit_direct_diffuse(
    model: SolarModel,
    usable: list[SolarSample],
    *,
    kwp: float,
    latitude: float,
    longitude: float,
    panel_azimuth: float,
    panel_tilt: float,
    inverter_limit_kw: Optional[float],
    min_gti: float,
    pr_min_gti: float,
    performance_percentile: float,
    ridge_lambda: Optional[float],
) -> SolarModel:
    entries = []
    for sample in usable:
        components = tilted_irradiance_components(
            sample.when,
            latitude=latitude,
            longitude=longitude,
            panel_azimuth=panel_azimuth,
            panel_tilt=panel_tilt,
            dni_wm2=sample.dni_wm2,
            ghi_wm2=sample.ghi_wm2,
            dhi_wm2=sample.dhi_wm2,
        )
        if components is None:
            continue
        direct, diffuse = components
        computed = direct + diffuse
        if computed <= 0:
            continue
        entries.append((sample, direct, diffuse, computed))
    if not entries:
        return model

    def ratios_at(threshold: float) -> list[float]:
        values = []
        for sample, _direct, _diffuse, computed in entries:
            if computed < threshold:
                continue
            if (
                inverter_limit_kw is not None
                and sample.actual_kw
                >= float(inverter_limit_kw) * 0.98
            ):
                continue
            dc_kw = kwp * computed / 1000.0
            if dc_kw > 0:
                values.append(sample.actual_kw / dc_kw)
        return values

    ratios = ratios_at(max(min_gti, pr_min_gti))
    if not ratios:
        ratios = ratios_at(min_gti)
    if not ratios:
        return model
    component_pr = max(
        0.0, min(1.0, _percentile(ratios, performance_percentile))
    )
    if component_pr <= 0:
        return model

    if ridge_lambda is None:
        reference_kw = (
            kwp
            * component_pr
            / 1000.0
            * DIRECT_DIFFUSE_RIDGE_REFERENCE_WM2
        )
        ridge = reference_kw * reference_kw
    else:
        ridge = max(0.0, float(ridge_lambda))
    base_kw = kwp * component_pr / 1000.0
    # Per bin: [sum X², sum XY, sum Y², sum actual·X, sum actual·Y].
    sums: dict[tuple[int, int], list[float]] = {}
    for sample, direct, diffuse, computed in entries:
        if computed < min_gti:
            continue
        if (
            inverter_limit_kw is not None
            and sample.actual_kw >= float(inverter_limit_kw) * 0.98
        ):
            continue
        key = _shading_key(sample.when, latitude, longitude)
        if key is None:
            continue
        x_value = base_kw * direct
        y_value = base_kw * diffuse
        actual = sample.actual_kw
        values = sums.setdefault(key, [0.0, 0.0, 0.0, 0.0, 0.0])
        values[0] += x_value * x_value
        values[1] += x_value * y_value
        values[2] += y_value * y_value
        values[3] += actual * x_value
        values[4] += actual * y_value
    if not sums:
        return model

    direct_shading: dict[tuple[int, int], float] = {}
    diffuse_shading: dict[tuple[int, int], float] = {}
    for key, values in sums.items():
        sxx, sxy, syy, rhs_x, rhs_y = values
        a11 = sxx + ridge
        a22 = syy + ridge
        det = a11 * a22 - sxy * sxy
        if det <= 1e-12:
            direct_factor = diffuse_factor = 1.0
        else:
            bx = rhs_x + ridge
            by = rhs_y + ridge
            direct_factor = (bx * a22 - by * sxy) / det
            diffuse_factor = (a11 * by - sxy * bx) / det
        direct_shading[key] = max(0.0, min(1.0, direct_factor))
        diffuse_shading[key] = max(0.0, min(1.0, diffuse_factor))

    model.shading_model = DIRECT_DIFFUSE_SHADING_MODEL
    model.panel_azimuth = float(panel_azimuth)
    model.panel_tilt = float(panel_tilt)
    model.component_performance_ratio = float(component_pr)
    model.direct_shading = direct_shading
    model.diffuse_shading = diffuse_shading
    return model


def fit_solar_model(
    samples: Iterable[SolarSample],
    *,
    kwp: float,
    latitude: float,
    longitude: float,
    inverter_limit_kw: Optional[float] = None,
    min_samples: int = 5,
    min_gti: float = 100.0,
    pr_min_gti: float = 700.0,
    performance_percentile: float = 0.90,
    shading_model: str = SCALAR_SHADING_MODEL,
    panel_azimuth: Optional[float] = None,
    panel_tilt: Optional[float] = None,
    direct_diffuse_ridge_lambda: Optional[float] = None,
) -> SolarModel:
    """Fit the performance ratio and the sun-position shading mask."""
    if kwp <= 0:
        raise ValueError("kWp must be positive")
    usable = [
        sample
        for sample in samples
        if sample.gti_wm2 >= min_gti and sample.actual_kw > 0
    ]
    if not usable:
        raise ValueError("No usable solar samples above the GTI threshold")

    def ratios_at(threshold: float) -> list[float]:
        values = []
        for sample in usable:
            if sample.gti_wm2 < threshold:
                continue
            if (
                inverter_limit_kw is not None
                and sample.actual_kw >= float(inverter_limit_kw) * 0.98
            ):
                continue
            dc_kw = kwp * sample.gti_wm2 / 1000.0
            if dc_kw > 0:
                values.append(sample.actual_kw / dc_kw)
        return values

    ratios = ratios_at(max(min_gti, pr_min_gti))
    if not ratios:
        ratios = ratios_at(min_gti)
    if not ratios:
        raise ValueError("No unclipped solar samples to fit")
    performance_ratio = max(
        0.0, min(1.0, _percentile(ratios, performance_percentile))
    )
    if performance_ratio <= 0:
        raise ValueError("Could not estimate a positive performance ratio")

    bins: dict[tuple[int, int], list[float]] = {}
    for sample in usable:
        if (
            inverter_limit_kw is not None
            and sample.actual_kw >= float(inverter_limit_kw) * 0.98
        ):
            continue
        dc_kw = (
            kwp
            * sample.gti_wm2
            / 1000.0
            * performance_ratio
        )
        if dc_kw <= 0:
            continue
        key = _shading_key(sample.when, latitude, longitude)
        if key is None:
            continue
        factor = sample.actual_kw / dc_kw
        bins.setdefault(key, []).append(max(0.0, min(1.0, factor)))

    shading = {}
    for key, values in bins.items():
        median = statistics.median(values)
        count = len(values)
        # Pull sparse bins toward the unshaded value.  A bin with only one
        # sample should not create a permanent hard shadow.
        weight = count / (count + max(1, min_samples))
        shading[key] = median * weight + 1.0 * (1.0 - weight)

    model = SolarModel(
        kwp=float(kwp),
        latitude=float(latitude),
        longitude=float(longitude),
        performance_ratio=float(performance_ratio),
        inverter_limit_kw=(
            None
            if inverter_limit_kw in (None, 0)
            else float(inverter_limit_kw)
        ),
        shading=shading,
        min_samples=int(min_samples),
        min_gti=float(min_gti),
        pr_min_gti=float(pr_min_gti),
        samples=len(usable),
        panel_azimuth=(
            None if panel_azimuth is None else float(panel_azimuth)
        ),
        panel_tilt=None if panel_tilt is None else float(panel_tilt),
    )
    if (
        str(shading_model or "").strip().lower()
        != DIRECT_DIFFUSE_SHADING_MODEL
    ):
        return model
    if panel_azimuth is None or panel_tilt is None:
        return model
    return _fit_direct_diffuse(
        model,
        usable,
        kwp=float(kwp),
        latitude=float(latitude),
        longitude=float(longitude),
        panel_azimuth=float(panel_azimuth),
        panel_tilt=float(panel_tilt),
        inverter_limit_kw=inverter_limit_kw,
        min_gti=float(min_gti),
        pr_min_gti=float(pr_min_gti),
        performance_percentile=float(performance_percentile),
        ridge_lambda=direct_diffuse_ridge_lambda,
    )
