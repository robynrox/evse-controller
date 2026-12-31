"""Tests for the capped solar forecast model."""

from datetime import datetime, timedelta, timezone

import pytest

from types import SimpleNamespace

from evse_controller.forecasting.solar import (
    SolarBiasCorrection,
    SolarModel,
    SolarSample,
    fit_solar_bias_correction,
    fit_solar_model,
    tilted_irradiance_components,
)


def test_prediction_caps_at_the_inverter_limit():
    model = SolarModel(
        kwp=4.7,
        latitude=51.5,
        longitude=-3.2,
        performance_ratio=0.8,
        inverter_limit_kw=3.6,
    )
    when = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)

    assert model.predict(when, 500.0) == pytest.approx(1.88)
    assert model.predict(when, 1200.0) == pytest.approx(3.6)
    assert model.predict(when, 0.0) == 0.0


def test_fit_learns_a_shading_factor_and_round_trips():
    when = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)
    samples = [
        SolarSample(when=when, gti_wm2=500.0, actual_kw=1.0)
        for _ in range(20)
    ]

    model = fit_solar_model(
        samples,
        kwp=4.7,
        latitude=51.5,
        longitude=-3.2,
        inverter_limit_kw=3.6,
        min_samples=5,
    )

    assert model.performance_ratio == pytest.approx(1.0 / 2.35)
    assert model.shading_factor(when) == pytest.approx(1.0)
    assert model.predict(when, 500.0) == pytest.approx(1.0, abs=0.01)

    restored = SolarModel.from_dict(model.to_dict())
    assert restored.predict(when, 500.0) == pytest.approx(1.0, abs=0.01)


def test_sparse_shading_bins_are_pulled_toward_unshaded():
    clear = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)
    shaded = datetime(2026, 6, 21, 10, tzinfo=timezone.utc)
    samples = [
        SolarSample(when=clear, gti_wm2=500.0, actual_kw=1.0)
        for _ in range(20)
    ]
    samples.append(
        SolarSample(when=shaded, gti_wm2=500.0, actual_kw=0.5)
    )

    model = fit_solar_model(
        samples,
        kwp=4.7,
        latitude=51.5,
        longitude=-3.2,
        inverter_limit_kw=3.6,
        min_samples=20,
    )

    # A single dark sample is not allowed to create a permanent hard shadow.
    assert 0.5 < model.shading_factor(shaded) < 1.0


def test_direct_diffuse_fit_predicts_components_and_round_trips():
    when = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)
    samples = [
        SolarSample(
            when=when,
            gti_wm2=500.0,
            actual_kw=1.0,
            dni_wm2=700.0,
            ghi_wm2=550.0,
            dhi_wm2=120.0,
        )
        for _ in range(20)
    ]

    model = fit_solar_model(
        samples,
        kwp=4.7,
        latitude=51.5,
        longitude=-3.2,
        inverter_limit_kw=3.6,
        min_samples=5,
        shading_model="direct_diffuse",
        panel_azimuth=180.0,
        panel_tilt=35.0,
    )

    assert model.shading_model == "direct_diffuse"
    assert model.uses_direct_diffuse
    assert model.performance_ratio > 0
    assert model.component_performance_ratio is not None
    assert model.direct_shading
    assert model.diffuse_shading
    predicted = model.predict(
        when,
        500.0,
        dni_wm2=700.0,
        ghi_wm2=550.0,
        dhi_wm2=120.0,
    )
    assert predicted == pytest.approx(1.0, abs=0.02)
    restored = SolarModel.from_dict(model.to_dict())
    assert restored.uses_direct_diffuse
    assert restored.predict(
        when,
        500.0,
        dni_wm2=700.0,
        ghi_wm2=550.0,
        dhi_wm2=120.0,
    ) == pytest.approx(predicted)
    # Missing component weather falls back to the legacy scalar model.
    assert restored.predict(when, 500.0) == pytest.approx(
        model.performance_ratio
        * 4.7
        * 500.0
        / 1000.0
        * model.shading_factor(when)
    )


def test_direct_diffuse_applies_direct_and_diffuse_shading_separately():
    when = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)
    model = SolarModel(
        kwp=1.0,
        latitude=51.5,
        longitude=-3.2,
        performance_ratio=1.0,
        shading_model="direct_diffuse",
        panel_azimuth=180.0,
        panel_tilt=0.0,
        component_performance_ratio=1.0,
    )
    key = model.bin_for(when)
    assert key is not None
    model.direct_shading = {key: 0.5}
    model.diffuse_shading = {key: 1.0}
    direct, diffuse = tilted_irradiance_components(
        when,
        latitude=51.5,
        longitude=-3.2,
        panel_azimuth=180.0,
        panel_tilt=0.0,
        dni_wm2=700.0,
        ghi_wm2=550.0,
        dhi_wm2=120.0,
    )

    predicted = model.predict(
        when,
        400.0,
        dni_wm2=700.0,
        ghi_wm2=550.0,
        dhi_wm2=120.0,
    )

    assert predicted == pytest.approx((0.5 * direct + diffuse) / 1000.0)


def test_direct_diffuse_fit_falls_back_without_component_weather():
    when = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)
    samples = [
        SolarSample(when=when, gti_wm2=500.0, actual_kw=1.0)
        for _ in range(20)
    ]

    model = fit_solar_model(
        samples,
        kwp=4.7,
        latitude=51.5,
        longitude=-3.2,
        inverter_limit_kw=3.6,
        min_samples=5,
        shading_model="direct_diffuse",
        panel_azimuth=180.0,
        panel_tilt=35.0,
    )

    assert model.shading_model == "scalar"
    assert not model.uses_direct_diffuse
    assert model.predict(when, 500.0) == pytest.approx(1.0, abs=0.01)


def test_slot_bias_correction_scales_prediction_and_round_trips():
    when = datetime(2026, 6, 21, 12, tzinfo=timezone.utc)
    model = SolarModel(
        kwp=4.7,
        latitude=51.5,
        longitude=-3.2,
        performance_ratio=0.8,
        inverter_limit_kw=3.6,
    )
    raw = model.predict(when, 500.0)
    model.bias_correction = SolarBiasCorrection(
        factors={26: 0.5},
        timezone="Europe/London",
        window_days=14,
        fitted_start="2026-06-01",
        fitted_end="2026-06-14",
        days_used=14,
    )

    # 12:00 UTC is 13:00 BST in June, slot 26.
    assert model.bias_correction.factor_for(when) == pytest.approx(0.5)
    assert model.predict(when, 500.0) == pytest.approx(raw * 0.5)
    assert model.predict(when, 500.0, apply_bias=False) == pytest.approx(
        raw
    )

    restored = SolarModel.from_dict(model.to_dict())
    assert restored.bias_correction is not None
    assert restored.predict(when, 500.0) == pytest.approx(raw * 0.5)

    # The physical inverter cap still applies after the correction.
    model.bias_correction = SolarBiasCorrection(
        factors={26: 4.0}, timezone="Europe/London"
    )
    assert model.predict(when, 1200.0) == pytest.approx(3.6)


def _bias_record(day, actual_kw):
    return SimpleNamespace(
        when=datetime(2026, 1, day, 12, 0, tzinfo=timezone.utc),
        gti_wm2=500.0,
        dni_wm2=None,
        ghi_wm2=None,
        dhi_wm2=None,
        solar_kw=actual_kw,
    )


def test_fit_solar_bias_correction_uses_recent_window_and_is_clamped():
    model = SolarModel(
        kwp=1.0,
        latitude=51.5,
        longitude=-3.2,
        performance_ratio=1.0,
    )
    records = [
        _bias_record(day, 0.2) for day in range(1, 6)
    ] + [
        _bias_record(day, 0.4) for day in range(6, 11)
    ]

    bias = fit_solar_bias_correction(
        records,
        model,
        timezone="Europe/London",
        window_days=5,
        regularization_kw=0.05,
        min_days=3,
    )

    assert bias is not None
    assert bias.days_used == 5
    assert bias.fitted_start == "2026-01-06"
    assert bias.fitted_end == "2026-01-10"
    # Raw prediction at 500 W/m2 is 0.5 kW; recent actual is 0.4 kW.
    expected = (5 * 0.4 + 0.05) / (5 * 0.5 + 0.05)
    assert bias.factors[24] == pytest.approx(expected, abs=1e-4)
    # Slots with no observations stay neutral.
    assert bias.factors[0] == 1.0

    extreme = [
        _bias_record(day, 100.0) for day in range(1, 5)
    ]
    clamped = fit_solar_bias_correction(
        extreme, model, window_days=4, min_days=3
    )
    assert clamped is not None
    assert clamped.factors[24] == pytest.approx(4.0)

    assert (
        fit_solar_bias_correction(
            records[:2], model, min_days=3
        )
        is None
    )


def test_fit_solar_bias_correction_ignores_existing_bias_when_fitting():
    model = SolarModel(
        kwp=1.0,
        latitude=51.5,
        longitude=-3.2,
        performance_ratio=1.0,
    )
    model.bias_correction = SolarBiasCorrection(
        factors={24: 0.25}, timezone="Europe/London"
    )
    records = [_bias_record(day, 0.4) for day in range(1, 5)]

    bias = fit_solar_bias_correction(
        records, model, window_days=4, min_days=3
    )

    assert bias is not None
    expected = (4 * 0.4 + 0.05) / (4 * 0.5 + 0.05)
    assert bias.factors[24] == pytest.approx(expected, abs=1e-4)
