"""Compact human-readable labels for planner actions.

The policy reports use full mode names.  The dashboard needs something
shorter, but it must stay unambiguous: the current, the mode and any
activation gate that applies to a follow arc.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _amps(value: Any) -> Optional[str]:
    number = _number(value)
    if number is None:
        return None
    return f"{abs(number):.0f}A"


def _min_magnitude(*values: Any) -> Optional[float]:
    numbers = [abs(number) for number in map(_number, values) if number is not None]
    return min(numbers) if numbers else None


def _gate_value_text(
    gate: Optional[float], slot_input: Optional[Mapping[str, Any]]
) -> str:
    if gate is None or gate >= 1e8 or gate <= 0:
        return ""
    voltage = _number((slot_input or {}).get("voltage")) or 240.0
    min_current = (
        _number((slot_input or {}).get("min_discharge_a")) or 3.0
    )
    if gate <= min_current * voltage:
        return f" from {gate:.0f}W"
    amps = gate / voltage
    if abs(amps - round(amps)) < 0.05:
        amps_text = f"{amps:.0f}A"
    else:
        amps_text = f"{amps:.1f}A"
    return f" from {gate:.0f}W (~{amps_text})"


def _gate_text(
    slot_input: Optional[Mapping[str, Any]], key: str
) -> str:
    if not slot_input:
        return ""
    return _gate_value_text(_number(slot_input.get(key)), slot_input)


def _action_gate_text(
    action: Mapping[str, Any],
    slot_input: Optional[Mapping[str, Any]],
    key: str,
) -> str:
    """Gate text for *action*, preferring a per-action threshold gate."""
    gate = _number(action.get("gate_w"))
    if gate is None and slot_input:
        gate = _number(slot_input.get(key))
    return _gate_value_text(gate, slot_input)


def _hybrid_gate(
    slot_input: Optional[Mapping[str, Any]],
    floor: Optional[float],
    *,
    aggressive: bool,
    balanced: bool,
) -> Optional[float]:
    if not slot_input or floor is None:
        return None
    if balanced:
        entries = slot_input.get("follow_hybrid_balanced_floors") or []
        for entry in entries:
            if entry and len(entry) >= 2:
                if abs(float(entry[0]) - floor) < 1e-9:
                    return _number(entry[1])
        return None
    entries = slot_input.get("follow_hybrid_floors") or []
    for entry in entries:
        if entry and len(entry) >= 3:
            if abs(float(entry[0]) - floor) < 1e-9:
                return _number(entry[2] if aggressive else entry[1])
    return None


def _follow_min_current(
    action: Mapping[str, Any],
) -> Optional[float]:
    return _min_magnitude(
        action.get("current_min_a"),
        action.get("current_max_a"),
        action.get("current_a"),
    )


def action_label(
    action: Optional[Mapping[str, Any]],
    slot_input: Optional[Mapping[str, Any]] = None,
) -> str:
    """Return a compact description of an action for the dashboard."""
    if not action:
        return "No action"
    kind = str(action.get("kind") or "")
    current = _number(action.get("current_a"))

    if kind == "idle":
        return "Idle"
    if kind == "charge":
        amps = _amps(action.get("commanded_current_a") or current)
        stop = _number(action.get("stop_soc_percent"))
        label = f"Charge {amps}" if amps else "Charge"
        if stop is not None:
            return f"{label} to {stop:.0f}%"
        return label
    if kind == "discharge":
        amps = _amps(action.get("commanded_current_a") or current)
        stop = _number(action.get("stop_soc_percent"))
        label = f"Discharge {amps}" if amps else "Discharge"
        if stop is not None:
            return f"{label} to {stop:.0f}%"
        return label

    if kind == "general_charge":
        gate = _number(action.get("charge_gate_w"))
        if gate is None:
            gate = _number(action.get("gate_w"))
        floor = _number(action.get("charge_floor_current_a"))
        floor_text = (
            f" {floor:.0f}A" if floor is not None else ""
        )
        text = _gate_value_text(gate, slot_input)
        return (
            f"Harvest surplus{floor_text}{text}"
            if text
            else f"Harvest surplus{floor_text}".rstrip()
        )

    if kind == "general_discharge":
        gate = _number(action.get("discharge_gate_w"))
        if gate is None:
            gate = _number(action.get("gate_w"))
        floor = _number(action.get("discharge_floor_current_a"))
        floor_text = (
            f" {floor:.0f}A" if floor is not None else ""
        )
        text = _gate_value_text(gate, slot_input)
        return (
            f"Cover house{floor_text}{text}"
            if text
            else f"Cover house{floor_text}".rstrip()
        )

    if kind == "general_bidirectional":
        charge_gate = _number(action.get("charge_gate_w"))
        discharge_gate = _number(action.get("discharge_gate_w"))
        charge_floor = _number(action.get("charge_floor_current_a"))
        discharge_floor = _number(
            action.get("discharge_floor_current_a")
        )
        charge_text = _gate_value_text(charge_gate, slot_input)
        discharge_text = _gate_value_text(
            discharge_gate, slot_input
        )
        charge_label = (
            f" solar {charge_floor:.0f}A"
            if charge_floor is not None
            else " solar"
        )
        discharge_label = (
            f" house {discharge_floor:.0f}A"
            if discharge_floor is not None
            else " house"
        )
        return (
            "Bidir"
            + (charge_label + charge_text if charge_text else charge_label)
            + (
                discharge_label + discharge_text
                if discharge_text
                else discharge_label
            )
        )

    if kind == "follow_solar":
        amps = _follow_min_current(action)
        return (
            f"Harvest solar >={amps:.0f}A"
            if amps is not None
            else "Harvest solar"
        )

    if kind == "follow_house_conservative":
        amps = _follow_min_current(action)
        gate = _action_gate_text(
            action, slot_input, "follow_conservative_gate_w"
        )
        return (
            f"Cover house cons >={amps:.0f}A{gate}"
            if amps is not None
            else "Cover house cons"
        )

    if kind == "follow_house_aggressive":
        amps = _follow_min_current(action)
        gate = _action_gate_text(
            action, slot_input, "follow_aggressive_gate_w"
        )
        return (
            f"Cover house aggr >={amps:.0f}A{gate}"
            if amps is not None
            else "Cover house aggr"
        )

    if kind in (
        "follow_house_floor_conservative",
        "follow_house_floor_aggressive",
        "follow_house_floor_balanced",
    ):
        aggressive = kind.endswith("aggressive")
        balanced = kind.endswith("balanced")
        variant = "bal" if balanced else ("aggr" if aggressive else "cons")
        floor = _number(action.get("floor_current_a"))
        if slot_input and slot_input.get("hybrid_unconditional"):
            if floor is not None:
                return f"Discharge follow {floor:.0f}A+"
            return "Discharge follow"
        gate_value = _number(action.get("gate_w"))
        if gate_value is None:
            gate_value = _hybrid_gate(
                slot_input,
                floor,
                aggressive=aggressive,
                balanced=balanced,
            )
        gate = _gate_value_text(gate_value, slot_input)
        if floor is not None:
            return f"Discharge follow {variant} {floor:.0f}A+{gate}"
        return f"Discharge follow {variant}"

    if kind in (
        "follow_bidirectional_conservative",
        "follow_bidirectional_aggressive",
    ):
        aggressive = kind.endswith("aggressive")
        variant = "aggr" if aggressive else "cons"
        charge = _number(action.get("current_max_a"))
        discharge = _number(action.get("current_min_a"))
        if charge is None and current is not None and current > 0:
            charge = current
        if discharge is None and current is not None and current < 0:
            discharge = current
        gate = _action_gate_text(
            action,
            slot_input,
            (
                "follow_aggressive_gate_w"
                if aggressive
                else "follow_conservative_gate_w"
            ),
        )
        parts = ["Bidir"]
        charge_floor = (
            _number((slot_input or {}).get("min_discharge_a")) or 3.0
        )
        if charge is not None and charge > 0:
            parts.append(f"solar from +{charge_floor:.0f}A")
        if discharge is not None and discharge < 0:
            if gate:
                parts.append(f"house {variant}{gate}")
            else:
                min_current = (
                    _number((slot_input or {}).get("min_discharge_a")) or 3.0
                )
                parts.append(f"house {variant} ≥{min_current:.0f}A")
        return " ".join(parts) if len(parts) > 1 else "Bidir follow"

    if kind:
        return kind.replace("_", " ").capitalize()
    return "No action"
