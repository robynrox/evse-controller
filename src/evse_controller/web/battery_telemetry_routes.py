"""Read-only report for passive battery telemetry.

The page is deliberately server-rendered and uses no charting library.  It
shows:

* an empirical Wh-per-SoC-point table for charge and discharge;
* AC power averaged by SoC and current setpoint;
* the same power data averaged by current alone, which is the quickest way to
  spot a setpoint that is no longer delivering its usual power.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from flask import render_template, request

from evse_controller.battery_telemetry import (
    BatteryTelemetryStore,
    aggregate_power,
    aggregate_power_by_current,
    aggregate_soc_steps,
)


WINDOW_CHOICES = (7, 30, 90, 365)
DEFAULT_WINDOW = 30


def _fmt_wh(value) -> str:
    return "—" if value is None else f"{value:,.0f} Wh"


def _fmt_w(value) -> str:
    return "—" if value is None else f"{value:,.0f} W"


def _fmt_wpa(value) -> str:
    return "—" if value is None else f"{value:,.0f} W/A"


def _fmt_pct(value) -> str:
    return "—" if value is None else f"{value:.1f}%"


def _fmt_duration(value) -> str:
    if value is None:
        return "—"
    seconds = float(value)
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def _fmt_int(value) -> str:
    return "—" if value is None else f"{value:,}"


def _requested_window() -> tuple[Optional[int], str]:
    raw = request.args.get("days", str(DEFAULT_WINDOW))
    if raw == "all":
        return None, "all"
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = DEFAULT_WINDOW
    if days not in WINDOW_CHOICES:
        days = DEFAULT_WINDOW
    return days, str(days)


def _date_range(days: list[date]) -> str:
    if not days:
        return "—"
    if len(days) == 1:
        return days[0].isoformat()
    return f"{days[-1].isoformat()} → {days[0].isoformat()}"


def register_battery_telemetry_routes(app, store=None) -> None:
    """Attach the battery telemetry page to *app*."""
    telemetry = store or BatteryTelemetryStore()

    @app.route("/reports/battery-telemetry")
    def battery_telemetry_page():
        days, window_label = _requested_window()
        segments = telemetry.power_segments(days=days)
        transitions = telemetry.soc_transitions(days=days)
        steps = aggregate_soc_steps(transitions)
        available = telemetry.available_days()
        if days is None:
            visible_days = available
        else:
            visible_days = available[:days]

        charge_power = aggregate_power(segments, "charge")
        discharge_power = aggregate_power(segments, "discharge")
        charge_current = aggregate_power_by_current(segments, "charge")
        discharge_current = aggregate_power_by_current(segments, "discharge")
        current_rows = [
            {"direction": "Charge", **row} for row in charge_current
        ] + [
            {"direction": "Discharge", **row}
            for row in discharge_current
        ]
        latest_segment = max(
            (
                str(item.get("ts"))
                for item in segments
                if item.get("ts")
            ),
            default=None,
        )

        soc_rows = [
            {
                "soc": soc,
                "charge": steps["charge"].get(soc),
                "discharge": steps["discharge"].get(soc),
            }
            for soc in range(101)
        ]
        return render_template(
            "battery_telemetry.html",
            window_label=window_label,
            window_choices=WINDOW_CHOICES,
            date_range=_date_range(visible_days),
            days_available=len(visible_days),
            segment_count=len(segments),
            latest_segment=latest_segment,
            transition_count=len(transitions),
            charge_soc_count=len(steps["charge"]),
            discharge_soc_count=len(steps["discharge"]),
            soc_rows=soc_rows,
            charge_power=charge_power,
            discharge_power=discharge_power,
            current_rows=current_rows,
            fmt_wh=_fmt_wh,
            fmt_w=_fmt_w,
            fmt_wpa=_fmt_wpa,
            fmt_pct=_fmt_pct,
            fmt_duration=_fmt_duration,
            fmt_int=_fmt_int,
        )
