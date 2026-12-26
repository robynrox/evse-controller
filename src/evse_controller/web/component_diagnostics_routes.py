"""Selected-day diagnostic pages for solar and heat-pump forecasts."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional, Sequence

from flask import render_template, request

from evse_controller.component_diagnostics import (
    ComponentDiagnostics,
    HourDiagnostic,
    build_component_diagnostics,
)


HIST_WIDTH = 340
HIST_HEIGHT = 112
HIST_LEFT = 30
HIST_RIGHT = 8
HIST_TOP = 8
HIST_BOTTOM = 18
LEAD_COLORS = (
    "#6a1b9a",
    "#1565c0",
    "#00838f",
    "#2e7d32",
    "#ef6c00",
)


def _parse_day(value: Optional[str]) -> date:
    if value:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return date.today() - timedelta(days=1)


def _fmt_kw(value, digits=2) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f} kW"
    except (TypeError, ValueError):
        return "—"


def _fmt_temp(value, digits=1) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}°C"
    except (TypeError, ValueError):
        return "—"


def _fmt_gti(value) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.0f} W/m²"
    except (TypeError, ValueError):
        return "—"


def _fmt_cloud(value) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.0f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_lead(hours) -> str:
    try:
        minutes = int(round(max(0.0, float(hours)) * 60.0))
    except (TypeError, ValueError):
        return "—"
    hour_part, minute_part = divmod(minutes, 60)
    if hour_part:
        return f"{hour_part}h {minute_part:02d}m"
    return f"{minute_part}m"


def _x_of(value_kw, diagnostics: ComponentDiagnostics) -> float:
    plot_w = HIST_WIDTH - HIST_LEFT - HIST_RIGHT
    span = max(1e-9, diagnostics.x_max_kw - diagnostics.x_min_kw)
    return HIST_LEFT + (
        (float(value_kw) - diagnostics.x_min_kw) / span
    ) * plot_w


def _y_of(probability, height: int, plot_h: float) -> float:
    return HIST_TOP + plot_h - max(0.0, min(1.0, float(probability))) * plot_h


def _step_path(
    probabilities: Sequence[float],
    diagnostics: ComponentDiagnostics,
    plot_h: float,
    *,
    close: bool = False,
) -> str:
    if not probabilities:
        return ""
    bottom = HIST_TOP + plot_h
    parts = [
        f"M {_x_of(diagnostics.x_min_kw, diagnostics):.1f},{bottom:.1f}"
    ]
    for index, probability in enumerate(probabilities):
        x0 = _x_of(
            diagnostics.x_min_kw + index * diagnostics.bin_width_kw,
            diagnostics,
        )
        x1 = _x_of(
            diagnostics.x_min_kw
            + (index + 1) * diagnostics.bin_width_kw,
            diagnostics,
        )
        y = _y_of(probability, HIST_HEIGHT, plot_h)
        parts.append(f"L {x0:.1f},{y:.1f} L {x1:.1f},{y:.1f}")
    if close:
        parts.append(f"L {_x_of(diagnostics.x_max_kw, diagnostics):.1f},{bottom:.1f} Z")
    return " ".join(parts)


def _histogram_svg(
    hour: HourDiagnostic,
    diagnostics: ComponentDiagnostics,
) -> str:
    plot_w = HIST_WIDTH - HIST_LEFT - HIST_RIGHT
    plot_h = HIST_HEIGHT - HIST_TOP - HIST_BOTTOM
    bottom = HIST_TOP + plot_h
    right = HIST_LEFT + plot_w
    label = f"{diagnostics.title} power distribution at {hour.hour:02d}:00"
    svg = [
        f'<svg class="mini-hist" width="{HIST_WIDTH}" height="{HIST_HEIGHT}" '
        f'viewBox="0 0 {HIST_WIDTH} {HIST_HEIGHT}" role="img" '
        f'aria-label="{label}">'
    ]
    # Horizontal grid at 0, 50 and 100% of the observed seconds.
    for fraction, text in ((0.0, "0"), (0.5, "50"), (1.0, "100%")):
        y = _y_of(fraction, HIST_HEIGHT, plot_h)
        svg.append(
            f'<line x1="{HIST_LEFT}" y1="{y:.1f}" x2="{right}" '
            f'y2="{y:.1f}" class="grid"/>'
        )
        svg.append(
            f'<text x="{HIST_LEFT - 4}" y="{y + 3:.1f}" '
            f'text-anchor="end" class="axis">{text}</text>'
        )
    for fraction in (0.0, 0.5, 1.0):
        value = diagnostics.x_min_kw + (
            diagnostics.x_max_kw - diagnostics.x_min_kw
        ) * fraction
        x = HIST_LEFT + plot_w * fraction
        svg.append(
            f'<line x1="{x:.1f}" y1="{HIST_TOP}" x2="{x:.1f}" '
            f'y2="{bottom}" class="grid"/>'
        )
        svg.append(
            f'<text x="{x:.1f}" y="{HIST_HEIGHT - 4}" '
            f'text-anchor="middle" class="axis">{value:.1f}</text>'
        )
    if hour.baseline.available:
        path = _step_path(
            hour.baseline.probabilities,
            diagnostics,
            plot_h,
            close=True,
        )
        svg.append(
            f'<path d="{path}" class="hist-baseline"/>'
        )
    if hour.replay.available:
        path = _step_path(hour.replay.probabilities, diagnostics, plot_h)
        svg.append(f'<path d="{path}" class="hist-replay"/>')
    if hour.actual.available:
        path = _step_path(hour.actual.probabilities, diagnostics, plot_h)
        svg.append(f'<path d="{path}" class="hist-actual"/>')
    lead_colors = {
        float(target): LEAD_COLORS[index % len(LEAD_COLORS)]
        for index, target in enumerate(diagnostics.lead_targets)
    }
    for target, point in hour.forecasts.items():
        color = lead_colors.get(float(target), "#333333")
        if point.predicted_kw is not None:
            x = _x_of(point.predicted_kw, diagnostics)
            svg.append(
                f'<line x1="{x:.1f}" y1="{HIST_TOP}" x2="{x:.1f}" '
                f'y2="{bottom}" stroke="{color}" stroke-width="1.4" '
                f'stroke-dasharray="3 2"><title>'
                f"T-{float(target):g}h ({_fmt_lead(point.lead_hours)} before): "
                f"{_fmt_kw(point.predicted_kw)}</title></line>"
            )
        if point.p90_kw is not None:
            x = _x_of(point.p90_kw, diagnostics)
            svg.append(
                f'<line x1="{x:.1f}" y1="{HIST_TOP}" x2="{x:.1f}" '
                f'y2="{HIST_TOP + plot_h * 0.35:.1f}" stroke="{color}" '
                f'stroke-width="1" opacity="0.65" '
                f'stroke-dasharray="1 2">'
                f"<title>T-{float(target):g}h P90: "
                f"{_fmt_kw(point.p90_kw)}</title></line>"
            )
    svg.append("</svg>")
    return "".join(svg)


def _lead_columns(
    diagnostics: ComponentDiagnostics,
) -> list[dict]:
    has_forecasts = any(hour.forecasts for hour in diagnostics.hours)
    if not has_forecasts:
        return []
    return [
        {
            "target": float(target),
            "label": f"T−{float(target):g}h",
            "color": LEAD_COLORS[index % len(LEAD_COLORS)],
        }
        for index, target in enumerate(diagnostics.lead_targets)
    ]


def _render_component(component: str):
    day = _parse_day(request.args.get("date"))
    error = None
    diagnostics = None
    rows = []
    lead_columns = []
    try:
        diagnostics = build_component_diagnostics(component, day)
        lead_columns = _lead_columns(diagnostics)
        rows = [
            {
                "hour": hour,
                "svg": _histogram_svg(hour, diagnostics),
            }
            for hour in diagnostics.hours
        ]
    except Exception as exc:
        error = str(exc)
    return render_template(
        "component_diagnostics.html",
        component=component,
        day=day,
        error=error,
        diagnostics=diagnostics,
        rows=rows,
        lead_columns=lead_columns,
        fmt_kw=_fmt_kw,
        fmt_temp=_fmt_temp,
        fmt_gti=_fmt_gti,
        fmt_cloud=_fmt_cloud,
        fmt_lead=_fmt_lead,
    )


def register_component_diagnostics_routes(app) -> None:
    """Attach the selected-day solar and heat-pump diagnostic pages."""

    @app.route("/reports/solar")
    def solar_diagnostics_page():
        return _render_component("solar")

    @app.route("/reports/heatpump")
    def heatpump_diagnostics_page():
        return _render_component("heatpump")
