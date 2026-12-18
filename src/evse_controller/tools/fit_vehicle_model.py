"""Fit and validate the smooth vehicle energy model from local telemetry.

This is the observational calibration tool.  It reads clean battery telemetry
for the active vehicle profile, runs the daily candidate model through the
adaptive low-pass filter, and compares active and candidate models on
out-of-sample observations.  It does not change control decisions or switch
the planner to the fitted curve model.

Typical offline run against a production-data copy::

    PYTHONPATH=src python3 -m \\
        evse_controller.tools.fit_vehicle_model --fresh \\
        --telemetry-dir prod/data/state/battery_telemetry \\
        --vehicles-file prod/data/state/vehicles.json

Use ``--write`` to persist the per-vehicle active/candidate state under the
configured ``state/vehicle_models/`` path.
"""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
from typing import Optional, Sequence

from evse_controller.utils.config import config
from evse_controller.vehicle_model_fit import (
    DEFAULT_ALPHA_FLOOR,
    DEFAULT_PRIOR_UPDATES,
    VehicleModelStore,
    initial_model_from_profile,
    load_telemetry_days,
    metrics_from_scores,
    new_model_state,
    process_day,
)
from evse_controller.vehicle_profiles import VehicleProfileStore


def _parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    return date.fromisoformat(value)


def _summary(state: dict, profile: dict, days: list, events: list[dict]) -> dict:
    validation_days = state.get("validation_days", [])
    active_metrics = metrics_from_scores(
        [entry["active"] for entry in validation_days]
    )
    candidate_metrics = metrics_from_scores(
        [entry["candidate"] for entry in validation_days]
    )
    return {
        "vehicle_id": profile.get("id"),
        "vehicle_label": profile.get("label"),
        "days_available": len(days),
        "days_processed": len(events),
        "transitions": sum(len(day.transitions) for day in days),
        "segments": sum(len(day.segments) for day in days),
        "candidate_updates": int(state.get("updates", 0)),
        "last_fit_day": state.get("last_fit_day"),
        "promotions": state.get("promotions", []),
        "promotion_count": len(state.get("promotions", [])),
        "validation_days": len(validation_days),
        "validation_active": active_metrics,
        "validation_candidate": candidate_metrics,
        "active_model": state.get("active"),
        "candidate_model": state.get("candidate"),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fit the per-vehicle smooth capacity/efficiency model from local "
            "battery telemetry and report candidate-vs-active validation."
        )
    )
    parser.add_argument(
        "--telemetry-dir",
        default=None,
        help="Battery telemetry directory (default: configured data path)",
    )
    parser.add_argument(
        "--vehicles-file",
        default=None,
        help="Vehicle profiles JSON file (default: configured data path)",
    )
    parser.add_argument(
        "--models-dir",
        default=None,
        help="Vehicle model state directory (default: configured data path)",
    )
    parser.add_argument(
        "--start",
        default=None,
        metavar="YYYY-MM-DD",
        help="First local day to process",
    )
    parser.add_argument(
        "--end",
        default=None,
        metavar="YYYY-MM-DD",
        help="Last local day to process",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Start from the profile's initial model instead of saved state",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Persist the resulting active/candidate state",
    )
    parser.add_argument(
        "--alpha-floor",
        type=float,
        default=DEFAULT_ALPHA_FLOOR,
        help="Steady-state low-pass weight for new daily fits",
    )
    parser.add_argument(
        "--prior-updates",
        type=float,
        default=DEFAULT_PRIOR_UPDATES,
        help="Adaptive low-pass prior count (alpha_n = max(floor, 1/(n+prior)))",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full JSON summary instead of the text report",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to write the JSON summary",
    )
    args = parser.parse_args(argv)

    profiles_store = VehicleProfileStore(
        Path(args.vehicles_file) if args.vehicles_file else None
    )
    profile = profiles_store.current_profile()
    model_store = VehicleModelStore(
        Path(args.models_dir) if args.models_dir else None
    )
    vehicle_id = str(profile.get("id") or "legacy")
    state = None if args.fresh else model_store.load(vehicle_id)
    if state is None:
        state = new_model_state(profile)
    if not state.get("candidate"):
        state["candidate"] = initial_model_from_profile(profile)

    telemetry_dir = (
        Path(args.telemetry_dir)
        if args.telemetry_dir
        else Path(config.BATTERY_TELEMETRY_DIR)
    )
    days = load_telemetry_days(
        telemetry_dir,
        profile,
        start_day=_parse_date(args.start),
        end_day=_parse_date(args.end),
    )
    events = []
    for day in days:
        state, result = process_day(
            state,
            profile,
            day,
            alpha_floor=float(args.alpha_floor),
            prior_updates=float(args.prior_updates),
        )
        events.append(result)

    summary = _summary(state, profile, days, events)
    if args.write:
        model_store.save(state)
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        active = summary["active_model"] or {}
        print(
            f"Vehicle: {profile.get('label')} ({vehicle_id}) · "
            f"{summary['days_processed']} scoring day(s), "
            f"{summary['transitions']} transition(s), "
            f"{summary['segments']} segment(s)"
        )
        print(
            f"Candidate updates: {summary['candidate_updates']} · "
            f"last fit: {summary['last_fit_day']} · "
            f"promotions: {summary['promotion_count']}"
        )
        for promotion in summary["promotions"]:
            print(
                f"  promoted on {promotion['day']} "
                f"(active {promotion['active'].get('combined')}, "
                f"candidate {promotion['candidate'].get('combined')})"
            )
        validation = summary["validation_days"]
        if validation:
            print(
                f"Current validation window: {validation} day(s) · "
                f"active combined {summary['validation_active'].get('combined')} · "
                f"candidate combined {summary['validation_candidate'].get('combined')}"
            )
        curve = active.get("capacity_wh_per_percent") or []
        if len(curve) == 11:
            samples = ", ".join(
                f"{curve[index]:.2f}" for index in (0, 2, 5, 8, 10)
            )
            print(
                "Active capacity curve (Wh/% at 0,20,50,80,100%): "
                + samples
            )
        else:
            print("Active capacity curve: unavailable")
        print(
            f"Active aux load: {float(active.get('active_load_kw', 0.0)):.4f} kW"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
