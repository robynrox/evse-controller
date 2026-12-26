"""Route tests for the selected-day component diagnostic pages."""

from datetime import date, datetime
from pathlib import Path

from flask import Flask

from evse_controller.component_diagnostics import (
    ComponentDiagnostics,
    ForecastPoint,
    HistogramLayer,
    HourDiagnostic,
)
from evse_controller.web import component_diagnostics_routes


DAY = date(2026, 7, 1)
TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "evse_controller"
    / "templates"
)


def _layer(probabilities):
    values = tuple(probabilities)
    return HistogramLayer(values, 3600.0, 2)


def _diagnostics(component):
    probabilities = [0.0] * 45
    probabilities[10] = 0.3
    probabilities[20] = 0.7
    layer = _layer(probabilities)
    empty = HistogramLayer((), 0.0, 0)
    forecast = ForecastPoint(
        target_lead_hours=24.0,
        fetched_at=datetime(2026, 6, 30, 12, 0),
        lead_hours=24.0,
        temperature_c=7.0,
        gti_wm2=365.0,
        cloud_cover_pct=70.0,
        predicted_kw=1.37,
        p90_kw=1.80 if component == "heatpump" else None,
    )
    hour = HourDiagnostic(
        hour=12,
        start=datetime(2026, 7, 1, 12, 0),
        baseline=layer,
        replay=layer,
        actual=layer,
        forecasts={24.0: forecast},
        actual_temperature_c=9.0,
        actual_gti_wm2=400.0,
        actual_cloud_cover_pct=50.0,
        actual_mean_kw=1.20,
        actual_coverage_s=3600.0,
    )
    return ComponentDiagnostics(
        component=component,
        title="Solar" if component == "solar" else "Heat pump",
        day=DAY,
        timezone="Europe/London",
        x_min_kw=-0.5 if component == "solar" else 0.0,
        x_max_kw=4.0,
        bin_width_kw=0.1,
        bin_count=45,
        hours=(hour,),
        lead_targets=(24.0,),
        lookback_days=28,
        baseline_days=2,
        model_path="model.json",
        model_error=None,
        profile_error=None,
        archive_snapshot_count=1,
        weather_note="archive/reanalysis",
        civil_dawn=(
            datetime(2026, 7, 1, 4, 40)
            if component == "solar"
            else None
        ),
        civil_dusk=(
            datetime(2026, 7, 1, 21, 25)
            if component == "solar"
            else None
        ),
        omitted_night_hours=(0, 1) if component == "solar" else (),
        notes=(),
    )


def _client(monkeypatch, builder):
    monkeypatch.setattr(
        component_diagnostics_routes,
        "build_component_diagnostics",
        builder,
    )
    app = Flask(__name__, template_folder=str(TEMPLATES))
    app.config.update(TESTING=True)
    component_diagnostics_routes.register_component_diagnostics_routes(app)
    return app.test_client()


def test_solar_page_renders_histograms_markers_and_civil_night(
    monkeypatch,
):
    client = _client(
        monkeypatch,
        lambda component, day: _diagnostics(component),
    )

    response = client.get("/reports/solar?date=2026-07-01")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Solar forecast diagnostics" in body
    assert "color: #1f2933" in body
    assert "T−24h" in body
    assert "24h 00m before hour" in body
    assert "7.0°C · 70% cld · 365 W/m²" in body
    assert "1.37 kW" in body
    assert "hist-baseline" in body
    assert "hist-replay" in body
    assert "hist-actual" in body
    assert "standby or parasitic inverter drain" in body
    assert "2 fully civil-night hour(s) omitted" in body
    assert "04:40–21:25" in body
    assert "power distribution" in body.lower()


def test_heatpump_page_shows_p50_and_p90_without_solar_night_cutoff(
    monkeypatch,
):
    client = _client(
        monkeypatch,
        lambda component, day: _diagnostics(component),
    )

    response = client.get("/reports/heatpump?date=2026-07-01")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Heat pump forecast diagnostics" in body
    assert "P90 1.80 kW" in body
    assert "Cloud cover and irradiance are not model inputs" in body
    assert "civil-night hour(s) omitted" not in body


def test_component_page_shows_build_error_and_model_warnings(monkeypatch):
    def fail(component, day):
        raise ValueError("broken profile")

    response = _client(monkeypatch, fail).get(
        "/reports/solar?date=2026-07-01"
    )
    assert response.status_code == 200
    assert "Could not build the component diagnostic view" in response.get_data(
        as_text=True
    )

    diag = _diagnostics("solar")
    diag = ComponentDiagnostics(
        **{
            **diag.__dict__,
            "model_path": None,
            "model_error": "No component model found",
            "profile_error": "No measured profile",
        }
    )
    response = _client(
        monkeypatch, lambda component, day: diag
    ).get("/reports/solar?date=2026-07-01")
    body = response.get_data(as_text=True)
    assert "Component model unavailable" in body
    assert "Measured power profile" in body
