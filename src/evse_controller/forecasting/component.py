"""Component-based net-grid load forecast for the DP shadow planner."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from evse_controller.forecasting.heatpump import HeatPumpModel
from evse_controller.forecasting.heatpump_histogram import (
    HeatPumpHistogramModel,
    samples_quantile,
)
from evse_controller.forecasting.solar import SolarModel
from evse_controller.planner.dp import PlannerSlot
from evse_controller.utils.logging_config import warning


class MissingForecastWeather(ValueError):
    """Raised when a component run has no forecast weather for a slot."""


class ComponentLoadModel:
    """Baseload + heat-pump − solar forecast with residual quantiles."""

    def __init__(
        self,
        *,
        baseload_profile_kw: Mapping[int, float],
        baseload_overall_kw: float,
        solar_model: SolarModel,
        heatpump_model: HeatPumpModel,
        residual_quantiles_kw: Mapping[str, float],
        timezone: str = "Europe/London",
        heatpump_histogram_model: Optional[
            HeatPumpHistogramModel
        ] = None,
        histogram_enabled: bool = True,
        histogram_residual_mode: str = "non_heat",
        non_heat_residual_quantiles_kw: Optional[
            Mapping[str, float]
        ] = None,
    ):
        self.baseload_profile_kw = {
            int(slot): float(value)
            for slot, value in baseload_profile_kw.items()
        }
        self.baseload_overall_kw = float(baseload_overall_kw)
        self.solar_model = solar_model
        self.heatpump_model = heatpump_model
        self.residual_quantiles_kw = {
            str(key): float(value)
            for key, value in residual_quantiles_kw.items()
        }
        self.non_heat_residual_quantiles_kw = {
            str(key): float(value)
            for key, value in (
                non_heat_residual_quantiles_kw or {}
            ).items()
        }
        self.timezone = timezone
        if histogram_residual_mode not in (
            "none",
            "median",
            "convolve",
            "non_heat",
        ):
            raise ValueError(
                "histogram_residual_mode must be none, median, "
                "convolve or non_heat"
            )
        self.histogram_enabled = bool(histogram_enabled)
        self.heatpump_histogram_model = (
            heatpump_histogram_model if self.histogram_enabled else None
        )
        self.histogram_residual_mode = histogram_residual_mode
        self.histogram_error: Optional[str] = None

    @property
    def uses_histogram(self) -> bool:
        return self.heatpump_histogram_model is not None

    @classmethod
    def from_dict(
        cls,
        payload: Mapping[str, Any],
        *,
        enable_histogram: Optional[bool] = None,
        solar_shading_model: Optional[str] = None,
    ) -> "ComponentLoadModel":
        histogram_model = None
        histogram_error = None
        payload_enabled = bool(
            payload.get("heatpump_histogram_enabled", True)
        )
        histogram_enabled = (
            payload_enabled
            if enable_histogram is None
            else bool(enable_histogram)
        )
        if (
            histogram_enabled
            and payload_enabled
            and payload.get("heatpump_histogram_model")
        ):
            try:
                histogram_model = HeatPumpHistogramModel.from_dict(
                    payload.get("heatpump_histogram_model") or {}
                )
            except (KeyError, TypeError, ValueError) as exc:
                histogram_error = str(exc)
                warning(
                    "Component model: ignoring invalid heat-pump "
                    f"histogram model: {exc}"
                )
        solar_model = SolarModel.from_dict(
            payload.get("solar_model") or {}
        )
        if solar_shading_model is not None:
            selected_shading = str(solar_shading_model).strip().lower()
            if selected_shading != "direct_diffuse":
                solar_model.shading_model = "scalar"
        model = cls(
            baseload_profile_kw=payload.get("baseload_profile_kw") or {},
            baseload_overall_kw=float(
                payload.get("baseload_overall_kw", 0.0)
            ),
            solar_model=solar_model,
            heatpump_model=HeatPumpModel.from_dict(
                payload.get("heatpump_model") or {}
            ),
            residual_quantiles_kw=(
                payload.get("residual_quantiles_kw") or {}
            ),
            non_heat_residual_quantiles_kw=(
                payload.get("non_heat_residual_quantiles_kw") or {}
            ),
            timezone=str(payload.get("timezone", "Europe/London")),
            heatpump_histogram_model=histogram_model,
            histogram_enabled=histogram_enabled,
            histogram_residual_mode=str(
                payload.get(
                    "heatpump_histogram_residual_mode", "non_heat"
                )
            ),
        )
        model.histogram_error = histogram_error
        return model

    def _slot(self, when: datetime) -> int:
        local = when.astimezone(ZoneInfo(self.timezone))
        return local.hour * 2 + (1 if local.minute >= 30 else 0)

    def _histogram_heat_samples(
        self,
        when: datetime,
        temperature_c: Optional[float],
        trailing_temperature_c: Optional[float],
    ) -> tuple[tuple[float, float], ...]:
        model = self.heatpump_histogram_model
        if model is None or temperature_c is None:
            return ()
        try:
            return model.predict_distribution(
                when,
                float(temperature_c),
                trailing_temperature_c,
            )
        except Exception as exc:
            warning(
                "Component model: heat-pump histogram prediction failed, "
                f"using scalar fallback: {exc}"
            )
            return ()

    def _histogram_samples(
        self,
        when: datetime,
        temperature_c: float,
        gti_wm2: float,
        trailing_temperature_c: Optional[float],
        baseload: float,
        solar: float,
    ) -> tuple[tuple[float, float], ...]:
        heat_samples = self._histogram_heat_samples(
            when, temperature_c, trailing_temperature_c
        )
        if not heat_samples:
            return ()
        shift = baseload - solar
        if self.histogram_residual_mode == "none":
            return tuple(
                (shift + kw, weight)
                for kw, weight in heat_samples
            )
        if self.histogram_residual_mode == "median":
            median = self.residual_quantiles_kw.get("0.5", 0.0)
            return tuple(
                (shift + kw + median, weight)
                for kw, weight in heat_samples
            )
        if self.histogram_residual_mode == "non_heat":
            residual_map = self.non_heat_residual_quantiles_kw
        else:
            residual_map = self.residual_quantiles_kw
        residuals = list(residual_map.values()) or list(
            self.residual_quantiles_kw.values()
        ) or [0.0]
        residual_weight = 1.0 / len(residuals)
        combined: dict[float, float] = {}
        for kw, weight in heat_samples:
            for residual in residuals:
                value = round(shift + kw + float(residual), 6)
                combined[value] = (
                    combined.get(value, 0.0)
                    + weight * residual_weight
                )
        return tuple(sorted(combined.items()))

    def _predict_solar(
        self,
        when: datetime,
        gti_wm2: float,
        dni_wm2: Optional[float] = None,
        ghi_wm2: Optional[float] = None,
        dhi_wm2: Optional[float] = None,
    ) -> float:
        if dni_wm2 is None or ghi_wm2 is None or dhi_wm2 is None:
            return self.solar_model.predict(when, gti_wm2)
        return self.solar_model.predict(
            when,
            gti_wm2,
            dni_wm2=dni_wm2,
            ghi_wm2=ghi_wm2,
            dhi_wm2=dhi_wm2,
        )

    def predict(
        self,
        when: datetime,
        temperature_c: float,
        gti_wm2: float,
        trailing_temperature_c: Optional[float] = None,
        dni_wm2: Optional[float] = None,
        ghi_wm2: Optional[float] = None,
        dhi_wm2: Optional[float] = None,
    ) -> float:
        """Median/expected net-grid load in kW (positive import)."""
        slot = self._slot(when)
        baseload = self.baseload_profile_kw.get(
            slot, self.baseload_overall_kw
        )
        solar = self._predict_solar(
            when, gti_wm2, dni_wm2, ghi_wm2, dhi_wm2
        )
        if self.heatpump_histogram_model is not None:
            heat_samples = self._histogram_heat_samples(
                when, temperature_c, trailing_temperature_c
            )
            if heat_samples:
                if self.histogram_residual_mode in (
                    "convolve",
                    "non_heat",
                ):
                    samples = self._histogram_samples(
                        when,
                        temperature_c,
                        gti_wm2,
                        trailing_temperature_c,
                        baseload,
                        solar,
                    )
                    return _weighted_median(samples)
                median_residual = (
                    self.residual_quantiles_kw.get("0.5", 0.0)
                    if self.histogram_residual_mode == "median"
                    else 0.0
                )
                return (
                    baseload
                    - solar
                    + samples_quantile(heat_samples, 0.5)
                    + median_residual
                )
        heat = (
            self.heatpump_model.predict(
                when, temperature_c, quantile="p50"
            )
            / 1000.0
        )
        median_residual = self.residual_quantiles_kw.get("0.5", 0.0)
        return baseload + heat - solar + median_residual

    def samples(
        self,
        when: datetime,
        temperature_c: float,
        gti_wm2: float,
        trailing_temperature_c: Optional[float] = None,
        dni_wm2: Optional[float] = None,
        ghi_wm2: Optional[float] = None,
        dhi_wm2: Optional[float] = None,
    ) -> tuple[tuple[float, float], ...]:
        """Net-grid load samples for the DP's expected-cost calculation."""
        slot = self._slot(when)
        baseload = self.baseload_profile_kw.get(
            slot, self.baseload_overall_kw
        )
        solar = self._predict_solar(
            when, gti_wm2, dni_wm2, ghi_wm2, dhi_wm2
        )
        if self.heatpump_histogram_model is not None:
            histogram_samples = self._histogram_samples(
                when,
                temperature_c,
                gti_wm2,
                trailing_temperature_c,
                baseload,
                solar,
            )
            if histogram_samples:
                return histogram_samples
        heat = (
            self.heatpump_model.predict(
                when, temperature_c, quantile="p50"
            )
            / 1000.0
        )
        base = baseload + heat - solar
        values = list(self.residual_quantiles_kw.values()) or [0.0]
        weight = 1.0 / len(values)
        return tuple(
            (base + float(residual), weight) for residual in values
        )


def _weighted_median(
    samples: Sequence[tuple[float, float]]
) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples, key=lambda item: item[0])
    total = sum(weight for _, weight in ordered)
    if total <= 0:
        return 0.0
    target = total / 2.0
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative >= target:
            return value
    return ordered[-1][0]


def _aware(when: datetime, zone: ZoneInfo) -> datetime:
    if when.tzinfo is None:
        return when.replace(tzinfo=zone)
    return when


def _samples_for_when(
    model: ComponentLoadModel,
    weather: Mapping[str, Mapping[datetime, float]],
    when: datetime,
) -> tuple[tuple[tuple[float, float], ...], float]:
    """Return component samples and their weighted mean for *when*."""
    zone = ZoneInfo(model.timezone)
    local = _aware(when, zone)
    hour = local.astimezone(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )
    temperature_c = (weather.get("temperature_c") or {}).get(hour)
    gti_wm2 = (weather.get("tilted_irradiance_wm2") or {}).get(hour)
    if temperature_c is None or gti_wm2 is None:
        raise MissingForecastWeather(
            "No forecast weather for " f"{local.isoformat()}"
        )
    dni_wm2 = (weather.get("dni_wm2") or {}).get(hour)
    ghi_wm2 = (weather.get("ghi_wm2") or {}).get(hour)
    dhi_wm2 = (weather.get("dhi_wm2") or {}).get(hour)
    component_kwargs = (
        {
            "dni_wm2": dni_wm2,
            "ghi_wm2": ghi_wm2,
            "dhi_wm2": dhi_wm2,
        }
        if dni_wm2 is not None
        and ghi_wm2 is not None
        and dhi_wm2 is not None
        else {}
    )
    uses_histogram = bool(getattr(model, "uses_histogram", False))
    if uses_histogram:
        trailing_temperature_c = None
        hours = model.heatpump_histogram_model.params.trailing_hours
        trailing_map = weather.get("trailing_temperature_c") or {}
        trailing_value = trailing_map.get(hour)
        if trailing_value is not None:
            trailing_temperature_c = float(trailing_value)
        elif hours > 0:
            temperatures = weather.get("temperature_c") or {}
            trailing_values = []
            for offset in range(hours):
                value = temperatures.get(hour - timedelta(hours=offset))
                if value is None:
                    trailing_values = []
                    break
                trailing_values.append(float(value))
            if trailing_values:
                trailing_temperature_c = sum(trailing_values) / len(
                    trailing_values
                )
        samples = model.samples(
            local,
            float(temperature_c),
            float(gti_wm2),
            trailing_temperature_c=trailing_temperature_c,
            **component_kwargs,
        )
    else:
        samples = model.samples(
            local,
            float(temperature_c),
            float(gti_wm2),
            **component_kwargs,
        )
    total_weight = sum(weight for _, weight in samples)
    if total_weight <= 0:
        raise ValueError(
            f"Component forecast has no weight for {local.isoformat()}"
        )
    load_kw = sum(
        kw * weight for kw, weight in samples
    ) / total_weight
    return samples, load_kw


def apply_component_load_to_run(
    run: Mapping[str, Any],
    model: ComponentLoadModel,
    weather: Mapping[str, Mapping[datetime, float]],
) -> dict:
    """Return a copy of *run* with component net-grid load inputs.

    Prices, sessions, follow gates and the initial SoC are left untouched.
    The recorded load is replaced only where forecast weather is available;
    a missing slot is an error rather than a synthetic zero.
    """
    inputs = []
    for item in run.get("inputs") or []:
        if not isinstance(item, Mapping):
            raise ValueError(
                "Component load source found a non-mapping input row"
            )
        updated = dict(item)
        try:
            when = datetime.fromisoformat(str(item["start"]))
        except (KeyError, TypeError, ValueError):
            raise ValueError(
                "Component load source found an input row without a "
                f"valid start: {item!r}"
            ) from None
        samples, load_kw = _samples_for_when(model, weather, when)
        updated["load_kw"] = round(load_kw, 6)
        updated["load_samples"] = [
            [round(kw, 6), weight] for kw, weight in samples
        ]
        updated["load_source"] = "component"
        updated["load_hedge"] = []
        inputs.append(updated)
    result = dict(run)
    result["inputs"] = inputs
    return result


def apply_component_load_to_slots(
    slots: Sequence[PlannerSlot],
    model: ComponentLoadModel,
    weather: Mapping[str, Mapping[datetime, float]],
) -> tuple[PlannerSlot, ...]:
    """Return planner slots with component net-grid load samples."""
    updated = []
    for slot in slots:
        samples, load_kw = _samples_for_when(model, weather, slot.start)
        updated.append(
            replace(
                slot,
                load_kw=round(load_kw, 6),
                load_samples=tuple(
                    (round(kw, 6), weight) for kw, weight in samples
                ),
                load_source="component",
                load_hedge=(),
            )
        )
    return tuple(updated)


def weather_from_snapshot(snapshot: Any) -> dict[str, dict[datetime, float]]:
    """Convert a live weather snapshot into the component weather mapping."""
    zone = ZoneInfo(str(getattr(snapshot, "timezone", "Europe/London")))
    temperature: dict[datetime, float] = {}
    gti: dict[datetime, float] = {}
    dni: dict[datetime, float] = {}
    ghi: dict[datetime, float] = {}
    dhi: dict[datetime, float] = {}
    for hour in getattr(snapshot, "hours", ()):
        when = getattr(hour, "time", None)
        if when is None:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=zone)
        utc = when.astimezone(timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        temperature_c = getattr(hour, "temperature_c", None)
        gti_wm2 = getattr(hour, "tilted_irradiance_wm2", None)
        dni_wm2 = getattr(hour, "direct_normal_irradiance_wm2", None)
        ghi_wm2 = getattr(hour, "shortwave_radiation_wm2", None)
        dhi_wm2 = getattr(hour, "diffuse_radiation_wm2", None)
        if temperature_c is not None:
            temperature[utc] = float(temperature_c)
        if gti_wm2 is not None:
            gti[utc] = float(gti_wm2)
        if dni_wm2 is not None:
            dni[utc] = float(dni_wm2)
        if ghi_wm2 is not None:
            ghi[utc] = float(ghi_wm2)
        if dhi_wm2 is not None:
            dhi[utc] = float(dhi_wm2)
    return {
        "temperature_c": temperature,
        "tilted_irradiance_wm2": gti,
        "dni_wm2": dni,
        "ghi_wm2": ghi,
        "dhi_wm2": dhi,
    }
