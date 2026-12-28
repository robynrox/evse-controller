"""Tests for the component load forecast used by the shadow planner."""

from datetime import datetime, timedelta, timezone

import pytest

from evse_controller.forecasting.component import (
    ComponentLoadModel,
    apply_component_load_to_run,
    apply_component_load_to_slots,
    weather_from_snapshot,
)
from evse_controller.planner.dp import PlannerSlot


class StubSolar:
    def predict(self, when, gti_wm2):
        return 0.4


class StubHeatPump:
    def predict(self, when, temperature_c, quantile="p50"):
        return 250.0


class StubHistogram:
    class _Params:
        trailing_hours = 2

    params = _Params()

    def __init__(self):
        self.calls = []

    def predict_distribution(
        self, when, temperature_c, trailing_temperature_c=None
    ):
        self.calls.append(
            (when, temperature_c, trailing_temperature_c)
        )
        if temperature_c is None:
            return ()
        return ((0.0, 0.5), (0.5, 0.5))


class FailingHeatPump:
    def predict(self, when, temperature_c, quantile="p50"):
        raise AssertionError("scalar predictor should have been replaced")


def _histogram_model(
    histogram=None,
    residual_mode="none",
    histogram_enabled=True,
    non_heat_residuals=None,
):
    return ComponentLoadModel(
        baseload_profile_kw={0: 0.3},
        baseload_overall_kw=0.3,
        solar_model=StubSolar(),
        heatpump_model=FailingHeatPump(),
        heatpump_histogram_model=histogram or StubHistogram(),
        histogram_residual_mode=residual_mode,
        histogram_enabled=histogram_enabled,
        residual_quantiles_kw={
            "0.1": -0.1,
            "0.5": 0.05,
            "0.9": 0.2,
        },
        non_heat_residual_quantiles_kw=non_heat_residuals or {},
        timezone="Europe/London",
    )


def _model():
    return ComponentLoadModel(
        baseload_profile_kw={0: 0.3},
        baseload_overall_kw=0.3,
        solar_model=StubSolar(),
        heatpump_model=StubHeatPump(),
        residual_quantiles_kw={
            "0.1": -0.1,
            "0.5": 0.0,
            "0.9": 0.2,
        },
        timezone="Europe/London",
    )


def _run():
    return {
        "ts": "2026-11-07T00:00:00",
        "slot": 0,
        "estimate_soc": 50.0,
        "inputs": [
            {
                "slot": 0,
                "start": "2026-11-07T00:00:00",
                "import_p": 20.0,
                "export_p": 5.0,
                "load_kw": 0.2,
                "load_samples": [[0.2, 1.0]],
                "load_source": "profile",
                "forced": None,
                "session": None,
                "follow_conservative_gate_w": 0.0,
            }
        ],
        "actions": [],
    }


def _weather():
    hour = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)
    return {
        "temperature_c": {hour: 9.0},
        "tilted_irradiance_wm2": {hour: 0.0},
    }


def test_component_load_replaces_only_load_fields():
    run = _run()

    updated = apply_component_load_to_run(run, _model(), _weather())

    assert run["inputs"][0]["load_source"] == "profile"
    item = updated["inputs"][0]
    assert item["load_source"] == "component"
    assert item["import_p"] == 20.0
    assert item["follow_conservative_gate_w"] == 0.0
    assert len(item["load_samples"]) == 3
    assert sum(weight for _, weight in item["load_samples"]) == pytest.approx(
        1.0
    )
    # 0.3 baseload + 0.25 heat − 0.4 solar = 0.15, plus the mean
    # residual of the three quantiles.
    assert item["load_kw"] == pytest.approx(0.183333, abs=1e-6)
    assert updated["estimate_soc"] == 50.0


def test_component_load_requires_weather_for_every_slot():
    with pytest.raises(ValueError, match="No forecast weather"):
        apply_component_load_to_run(
            _run(),
            _model(),
            {"temperature_c": {}, "tilted_irradiance_wm2": {}},
        )


def test_component_load_rejects_an_input_without_a_start():
    run = _run()
    del run["inputs"][0]["start"]

    with pytest.raises(ValueError, match="without a valid start"):
        apply_component_load_to_run(run, _model(), _weather())


def test_component_samples_include_the_residual_quantiles():
    model = _model()
    when = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)

    samples = model.samples(when, 9.0, 0.0)

    assert [kw for kw, _ in samples] == pytest.approx([0.05, 0.15, 0.35])
    assert sum(weight for _, weight in samples) == pytest.approx(1.0)
    assert model.predict(when, 9.0, 0.0) == pytest.approx(0.15)


def test_component_load_can_replace_planner_slots():
    slot = PlannerSlot(
        start=datetime(2026, 11, 7, 0, 0),
        slot=0,
        import_p=20.0,
        export_p=5.0,
        load_kw=0.2,
        load_samples=((0.2, 1.0),),
        load_source="profile",
    )

    updated = apply_component_load_to_slots(
        [slot], _model(), _weather()
    )

    assert len(updated) == 1
    assert updated[0].load_source == "component"
    assert updated[0].import_p == 20.0
    assert updated[0].load_kw == pytest.approx(0.183333, abs=1e-6)
    assert len(updated[0].load_samples) == 3
    assert slot.load_source == "profile"


def test_histogram_replaces_scalar_heatpump_distribution():
    histogram = StubHistogram()
    model = _histogram_model(histogram)
    when = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)

    samples = model.samples(when, 9.0, 0.0, trailing_temperature_c=8.0)

    assert model.uses_histogram
    assert histogram.calls
    assert [kw for kw, _ in samples] == pytest.approx([-0.1, 0.4])
    assert sum(weight for _, weight in samples) == pytest.approx(1.0)
    # predict is the median of the histogram after baseload - solar.
    assert model.predict(
        when, 9.0, 0.0, trailing_temperature_c=8.0
    ) == pytest.approx(-0.1)


def test_histogram_residual_modes_and_disabled_fallback():
    when = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)
    median_model = _histogram_model(residual_mode="median")
    assert [
        kw for kw, _ in median_model.samples(when, 9.0, 0.0)
    ] == pytest.approx([-0.05, 0.45])
    assert median_model.predict(when, 9.0, 0.0) == pytest.approx(-0.05)

    convolve_model = _histogram_model(residual_mode="convolve")
    convolved = convolve_model.samples(when, 9.0, 0.0)
    assert len(convolved) == 6
    assert sum(weight for _, weight in convolved) == pytest.approx(1.0)

    disabled = _histogram_model(histogram_enabled=False)
    disabled.heatpump_model = StubHeatPump()
    assert not disabled.uses_histogram
    disabled_samples = disabled.samples(when, 9.0, 0.0)
    assert [kw for kw, _ in disabled_samples] == pytest.approx(
        [0.05, 0.20, 0.35]
    )
    assert [weight for _, weight in disabled_samples] == pytest.approx(
        [1 / 3, 1 / 3, 1 / 3]
    )


def test_histogram_non_heat_residual_mode_uses_separate_residuals():
    when = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)
    model = _histogram_model(
        residual_mode="non_heat",
        non_heat_residuals={
            "0.1": -0.02,
            "0.5": 0.0,
            "0.9": 0.04,
        },
    )
    samples = model.samples(when, 9.0, 0.0)
    assert [kw for kw, _ in samples] == pytest.approx(
        [-0.12, -0.10, -0.06, 0.38, 0.40, 0.44]
    )
    assert sum(weight for _, weight in samples) == pytest.approx(1.0)


def test_component_apply_computes_trailing_temperature_from_weather():
    histogram = StubHistogram()
    model = _histogram_model(histogram)
    hour = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)
    weather = {
        "temperature_c": {
            hour - timedelta(hours=1): 8.0,
            hour: 10.0,
        },
        "tilted_irradiance_wm2": {hour: 0.0},
    }

    updated = apply_component_load_to_run(_run(), model, weather)

    assert histogram.calls
    assert histogram.calls[-1][2] == pytest.approx(9.0)
    assert updated["inputs"][0]["load_source"] == "component"


def test_component_from_dict_falls_back_when_histogram_is_invalid():
    payload = {
        "baseload_profile_kw": {"0": 0.3},
        "baseload_overall_kw": 0.3,
        "solar_model": {
            "kwp": 4.7,
            "latitude": 51.5,
            "longitude": -3.2,
            "performance_ratio": 0.8,
        },
        "heatpump_model": {
            "timezone": "Europe/London",
            "temperature_bin_c": 2.0,
            "min_samples": 5,
            "bins": {},
            "slot_profiles": {},
            "overall": {"n": 0, "p50": 0.0, "p90": 0.0},
            "samples": 0,
        },
        "residual_quantiles_kw": {"0.5": 0.0},
        "heatpump_histogram_model": {"version": 999},
    }
    model = ComponentLoadModel.from_dict(payload)
    assert not model.uses_histogram
    assert model.histogram_error


def test_component_from_dict_enable_histogram_override():
    from evse_controller.forecasting.heatpump_histogram import (
        HeatPumpHistogramModel,
    )

    payload = {
        "baseload_profile_kw": {"0": 0.3},
        "baseload_overall_kw": 0.3,
        "solar_model": {
            "kwp": 4.7,
            "latitude": 51.5,
            "longitude": -3.2,
            "performance_ratio": 0.8,
        },
        "heatpump_model": {
            "timezone": "Europe/London",
            "bins": {},
            "slot_profiles": {},
            "overall": {"n": 0, "p50": 0.0, "p90": 0.0},
        },
        "residual_quantiles_kw": {"0.5": 0.0},
        "heatpump_histogram_model": HeatPumpHistogramModel(
            timezone="Europe/London"
        ).to_dict(),
        "heatpump_histogram_enabled": True,
    }
    assert ComponentLoadModel.from_dict(payload).uses_histogram
    assert not ComponentLoadModel.from_dict(
        payload, enable_histogram=False
    ).uses_histogram
    payload["heatpump_histogram_enabled"] = False
    assert not ComponentLoadModel.from_dict(payload).uses_histogram


def test_weather_from_snapshot_converts_local_hours_to_utc():
    class Hour:
        def __init__(self, time, temperature, gti):
            self.time = time
            self.temperature_c = temperature
            self.tilted_irradiance_wm2 = gti

    class Snapshot:
        timezone = "Europe/London"
        hours = (
            Hour(datetime(2026, 1, 1, 12, 0), 5.0, 100.0),
            Hour(datetime(2026, 7, 1, 12, 0), 18.0, 500.0),
            Hour(datetime(2026, 7, 1, 13, 0), None, None),
        )

    weather = weather_from_snapshot(Snapshot())

    assert weather["temperature_c"][
        datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    ] == pytest.approx(5.0)
    # July is BST, so local noon is 11:00 UTC.
    assert weather["temperature_c"][
        datetime(2026, 7, 1, 11, 0, tzinfo=timezone.utc)
    ] == pytest.approx(18.0)
    assert weather["tilted_irradiance_wm2"][
        datetime(2026, 7, 1, 11, 0, tzinfo=timezone.utc)
    ] == pytest.approx(500.0)
    assert len(weather["temperature_c"]) == 2


def test_component_passes_irradiance_components_to_solar_model():
    class RecordingSolar:
        def __init__(self):
            self.calls = []

        def predict(self, when, gti_wm2, **kwargs):
            self.calls.append((when, gti_wm2, kwargs))
            return 0.4

    solar = RecordingSolar()
    model = ComponentLoadModel(
        baseload_profile_kw={0: 0.3},
        baseload_overall_kw=0.3,
        solar_model=solar,
        heatpump_model=StubHeatPump(),
        residual_quantiles_kw={"0.5": 0.0},
        timezone="Europe/London",
    )
    hour = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)
    weather = {
        "temperature_c": {hour: 9.0},
        "tilted_irradiance_wm2": {hour: 0.0},
        "dni_wm2": {hour: 0.0},
        "ghi_wm2": {hour: 0.0},
        "dhi_wm2": {hour: 0.0},
    }

    updated = apply_component_load_to_run(_run(), model, weather)

    assert updated["inputs"][0]["load_source"] == "component"
    assert len(solar.calls) == 1
    assert solar.calls[0][2] == {
        "dni_wm2": 0.0,
        "ghi_wm2": 0.0,
        "dhi_wm2": 0.0,
    }


def test_weather_from_snapshot_includes_component_components():
    class Hour:
        time = datetime(2026, 7, 1, 12, 0)
        temperature_c = 18.0
        tilted_irradiance_wm2 = 500.0
        direct_normal_irradiance_wm2 = 700.0
        shortwave_radiation_wm2 = 550.0
        diffuse_radiation_wm2 = 120.0

    class Snapshot:
        timezone = "Europe/London"
        hours = (Hour(),)

    weather = weather_from_snapshot(Snapshot())
    hour_utc = datetime(2026, 7, 1, 11, 0, tzinfo=timezone.utc)

    assert weather["dni_wm2"][hour_utc] == pytest.approx(700.0)
    assert weather["ghi_wm2"][hour_utc] == pytest.approx(550.0)
    assert weather["dhi_wm2"][hour_utc] == pytest.approx(120.0)


def test_component_from_dict_can_disable_direct_diffuse_shading():
    payload = {
        "baseload_profile_kw": {"0": 0.3},
        "baseload_overall_kw": 0.3,
        "solar_model": {
            "kwp": 4.7,
            "latitude": 51.5,
            "longitude": -3.2,
            "performance_ratio": 0.8,
            "shading_model": "direct_diffuse",
            "panel_azimuth": 180.0,
            "panel_tilt": 35.0,
            "component_performance_ratio": 0.9,
            "direct_shading": {"30,180": 0.5},
            "diffuse_shading": {"30,180": 0.9},
        },
        "heatpump_model": {
            "timezone": "Europe/London",
            "bins": {},
            "slot_profiles": {},
            "overall": {"n": 0, "p50": 0.0, "p90": 0.0},
        },
        "residual_quantiles_kw": {"0.5": 0.0},
    }

    enabled = ComponentLoadModel.from_dict(
        payload, solar_shading_model="direct_diffuse"
    )
    disabled = ComponentLoadModel.from_dict(
        payload, solar_shading_model="scalar"
    )

    assert enabled.solar_model.uses_direct_diffuse
    assert not disabled.solar_model.uses_direct_diffuse
