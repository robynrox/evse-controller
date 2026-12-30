"""Per-vehicle smooth energy-model fitting and out-of-sample validation.

This is the observational calibration layer: it reads clean battery telemetry,
fits a smooth dashboard-SoC capacity curve, current-dependent efficiency and
AC-power curves, and a lumped vehicle auxiliary/thermal load, then updates a
candidate model with an adaptive low-pass filter.  The stored active model is
replaced only when the candidate predicts held-out observations better.

No control decision consumes this model yet; the planner integration is a
separate step once the fitted model has earned confidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import json
import math
from pathlib import Path
import statistics
import threading
from typing import Any, Iterable, Optional

from evse_controller.battery_telemetry import (
    MIN_ABS_DC_POWER_W,
    MIN_TRANSITION_DURATION_S,
    MIN_WH_PER_STEP,
    BatteryTelemetryStore,
)
from evse_controller.utils.config import config
from evse_controller.vehicle_profiles import model_for_profile


MODEL_VERSION = 1
SOC_KNOTS = tuple(float(value) for value in range(0, 101, 10))
CURRENT_KNOTS = (3.0, 4.0, 6.0, 8.0, 10.0, 12.0, 16.0, 24.0, 32.0)

#: Low-pass defaults agreed for candidate updates.
DEFAULT_ALPHA_FLOOR = 0.05
DEFAULT_PRIOR_UPDATES = 4.0

#: Promotion validation defaults.
VALIDATION_WINDOW_DAYS = 7
PROMOTION_MIN_DAYS = 3
PROMOTION_MIN_TRANSITIONS = 4
PROMOTION_MIN_SEGMENTS = 2
PROMOTION_IMPROVEMENT_MARGIN = 0.05
PROMOTION_COMPONENT_TOLERANCE = 1.05
PROMOTION_COMPONENT_ABSOLUTE_TOLERANCE = 0.01

#: Daily fit data-presence and plausibility guards.
MIN_DAILY_TRANSITIONS = 2
MIN_DAILY_SEGMENTS_PER_DIRECTION = 1
MAX_DAILY_CAPACITY_CHANGE = 0.25
MAX_DAILY_EFFICIENCY_CHANGE = 0.08
MAX_DAILY_POWER_CHANGE = 0.30
MAX_DAILY_ACTIVE_LOAD_CHANGE_KW = 0.25
MAX_ACTIVE_LOAD_KW = 1.0
MIN_PLAUSIBLE_EFFICIENCY = 0.20
MAX_PLAUSIBLE_EFFICIENCY = 1.00
DEFAULT_ACTIVE_LOAD_KW = 0.1395


@dataclass(frozen=True)
class TransitionObservation:
    day: date
    start_soc: int
    end_soc: int
    direction: str
    energy_wh: float
    ac_energy_wh: float
    duration_s: float
    current_a: float


@dataclass(frozen=True)
class SegmentObservation:
    day: date
    direction: str
    current_a: float
    efficiency: float
    ac_power_kw: float
    duration_s: float


@dataclass(frozen=True)
class DayObservations:
    day: date
    transitions: tuple[TransitionObservation, ...] = ()
    segments: tuple[SegmentObservation, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.transitions and not self.segments


# -- initial model ------------------------------------------------------


def _default_active_load_kw() -> float:
    try:
        from evse_controller.tariffs.octopus.battery_efficiency import (
            VEHICLE_ACTIVE_LOAD_KW,
        )

        return float(VEHICLE_ACTIVE_LOAD_KW)
    except Exception:
        return DEFAULT_ACTIVE_LOAD_KW


def initial_model_from_profile(profile: dict) -> dict:
    """Build the smooth model representation from a vehicle profile."""
    effective_kwh = float(profile["effective_soc_capacity_kwh"])
    wh_per_percent = effective_kwh * 10.0
    source = model_for_profile(profile)
    active_load = float(profile.get("active_load_kw", _default_active_load_kw()))
    model = {
        "version": MODEL_VERSION,
        "capacity_soc_percent": list(SOC_KNOTS),
        "capacity_wh_per_percent": [wh_per_percent for _ in SOC_KNOTS],
        "active_load_kw": active_load,
        "current_a": list(CURRENT_KNOTS),
        "charge": {
            "efficiency": [
                float(source.charge_efficiency(current))
                for current in CURRENT_KNOTS
            ],
            "ac_power_kw": [
                float(source.charge_ac_power_kw(current))
                for current in CURRENT_KNOTS
            ],
        },
        "discharge": {
            "efficiency": [
                float(source.discharge_efficiency(current))
                for current in CURRENT_KNOTS
            ],
            "ac_power_kw": [
                float(source.discharge_ac_power_kw(current))
                for current in CURRENT_KNOTS
            ],
        },
    }
    return model


def copy_model(model: dict) -> dict:
    return json.loads(json.dumps(model))


# -- curve helpers ------------------------------------------------------


def _linear_basis_row(knots: tuple[float, ...], x: float) -> list[float]:
    row = [0.0] * len(knots)
    if x <= knots[0]:
        row[0] = 1.0
        return row
    if x >= knots[-1]:
        row[-1] = 1.0
        return row
    for index in range(len(knots) - 1):
        low, high = knots[index], knots[index + 1]
        if low <= x <= high:
            fraction = (x - low) / (high - low) if high > low else 0.0
            row[index] = 1.0 - fraction
            row[index + 1] = fraction
            return row
    row[-1] = 1.0
    return row


def _interpolate_knots(knots: Iterable[float], values: Iterable[float], x: float) -> float:
    knots_list = list(knots)
    values_list = list(values)
    if x <= knots_list[0]:
        return float(values_list[0])
    if x >= knots_list[-1]:
        return float(values_list[-1])
    for index in range(len(knots_list) - 1):
        low, high = knots_list[index], knots_list[index + 1]
        if low <= x <= high:
            fraction = (x - low) / (high - low) if high > low else 0.0
            return float(
                values_list[index]
                + fraction * (values_list[index + 1] - values_list[index])
            )
    return float(values_list[-1])


def capacity_wh_per_percent(model: dict, soc_percent: float) -> float:
    return _interpolate_knots(
        model["capacity_soc_percent"],
        model["capacity_wh_per_percent"],
        float(soc_percent),
    )


def _capacity_interval_weights(
    low: float, high: float, knots: tuple[float, ...] = SOC_KNOTS
) -> list[float]:
    """Integral of piecewise-linear capacity basis over [low, high]."""
    low = max(knots[0], min(knots[-1], float(low)))
    high = max(knots[0], min(knots[-1], float(high)))
    if high < low:
        low, high = high, low
    weights = [0.0] * len(knots)
    if high <= low:
        return weights
    for index in range(len(knots) - 1):
        left, right = knots[index], knots[index + 1]
        a = max(low, left)
        b = min(high, right)
        if b <= a:
            continue
        width = right - left
        if width <= 0:
            continue
        local_a = a - left
        local_b = b - left
        # Integral of (1 - t/width) and (t/width) over [local_a, local_b].
        linear_integral = (local_b - local_a) - (
            (local_b * local_b - local_a * local_a) / (2.0 * width)
        )
        quadratic_integral = (
            (local_b * local_b - local_a * local_a) / (2.0 * width)
        )
        weights[index] += linear_integral
        weights[index + 1] += quadratic_integral
    return weights


def energy_step_wh(model: dict, start_soc: float, end_soc: float) -> float:
    low = min(float(start_soc), float(end_soc))
    high = max(float(start_soc), float(end_soc))
    weights = _capacity_interval_weights(
        low, high, tuple(model["capacity_soc_percent"])
    )
    return sum(
        weight * float(value)
        for weight, value in zip(weights, model["capacity_wh_per_percent"])
    )


def efficiency(model: dict, direction: str, current_a: float) -> float:
    branch = model[direction]
    return _interpolate_knots(
        model["current_a"], branch["efficiency"], float(abs(current_a))
    )


def ac_power_kw(model: dict, direction: str, current_a: float) -> float:
    branch = model[direction]
    return _interpolate_knots(
        model["current_a"], branch["ac_power_kw"], float(abs(current_a))
    )


def stored_efficiency(model: dict, direction: str, current_a: float) -> float:
    terminal = efficiency(model, direction, current_a)
    power = ac_power_kw(model, direction, current_a)
    active_kw = max(0.0, float(model.get("active_load_kw", 0.0)))
    if power <= 0:
        return 0.0
    if direction == "charge":
        value = terminal - active_kw / power
    else:
        value = terminal * power / (power + terminal * active_kw)
    return max(0.0, min(1.0, value))


def _round_curve(values: Iterable[float], digits: int = 6) -> list[float]:
    return [round(float(value), digits) for value in values]


def _normalise_model(model: dict) -> dict:
    result = copy_model(model)
    result["version"] = MODEL_VERSION
    result["capacity_soc_percent"] = list(SOC_KNOTS)
    result["current_a"] = list(CURRENT_KNOTS)
    result["capacity_wh_per_percent"] = _round_curve(
        result["capacity_wh_per_percent"], 3
    )
    result["active_load_kw"] = round(float(result["active_load_kw"]), 5)
    for direction in ("charge", "discharge"):
        branch = result[direction]
        branch["efficiency"] = _round_curve(branch["efficiency"], 6)
        branch["ac_power_kw"] = _round_curve(branch["ac_power_kw"], 6)
    return result


# -- linear algebra / robust regression ---------------------------------


def _solve_linear(matrix: list[list[float]], rhs: list[float]) -> Optional[list[float]]:
    n = len(rhs)
    aug = [list(matrix[i]) + [float(rhs[i])] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda row: abs(aug[row][col]))
        if abs(aug[pivot][col]) < 1e-12:
            return None
        if pivot != col:
            aug[col], aug[pivot] = aug[pivot], aug[col]
        divisor = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= divisor
        for row in range(n):
            if row == col:
                continue
            factor = aug[row][col]
            if factor == 0:
                continue
            for j in range(col, n + 1):
                aug[row][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _robust_weights(residuals: list[float], base_weights: list[float]) -> list[float]:
    if not residuals:
        return []
    median = statistics.median(residuals)
    deviations = [abs(value - median) for value in residuals]
    scale = 1.4826 * statistics.median(deviations)
    if scale <= 1e-12:
        nonzero = [abs(value) for value in residuals if abs(value) > 1e-12]
        if not nonzero:
            return list(base_weights)
        scale = 0.5 * statistics.median(nonzero)
    if scale <= 1e-12:
        return list(base_weights)
    cutoff = 1.5 * scale
    return [
        base * (1.0 if abs(value) <= cutoff else cutoff / abs(value))
        for value, base in zip(residuals, base_weights)
    ]


def _fit_curve_with_prior(
    knots: tuple[float, ...],
    observations: list[tuple[float, float, float]],
    prior: list[float],
    *,
    smooth_ratio: float = 0.15,
    prior_ratio: float = 0.05,
    iterations: int = 3,
) -> Optional[list[float]]:
    """Weighted ridge/smooth regression toward the prior curve."""
    if not observations:
        return None
    base_weights = [max(0.0, float(weight)) for _, _, weight in observations]
    total_weight = sum(base_weights)
    if total_weight <= 0:
        return None
    n = len(knots)
    rows = [_linear_basis_row(knots, float(x)) for x, _, _ in observations]
    ys = [float(y) for _, y, _ in observations]
    robust = list(base_weights)
    solution = list(prior)
    smooth_weight = smooth_ratio * total_weight
    prior_weight = prior_ratio * total_weight
    for iteration in range(max(1, iterations)):
        matrix = [[0.0] * n for _ in range(n)]
        rhs = [0.0] * n
        for row, y, weight in zip(rows, ys, robust):
            if weight <= 0:
                continue
            for i in range(n):
                if row[i] == 0:
                    continue
                rhs[i] += weight * row[i] * y
                for j in range(n):
                    if row[j] != 0:
                        matrix[i][j] += weight * row[i] * row[j]
        # Smoothness: second-difference penalty on the knot values.
        for index in range(1, n - 1):
            coefficients = (1.0, -2.0, 1.0)
            indices = (index - 1, index, index + 1)
            for i_pos, i in enumerate(indices):
                for j_pos, j in enumerate(indices):
                    matrix[i][j] += (
                        smooth_weight
                        * coefficients[i_pos]
                        * coefficients[j_pos]
                    )
        # Shrink toward the previous model.
        for i in range(n):
            matrix[i][i] += prior_weight
            rhs[i] += prior_weight * float(prior[i])
        solved = _solve_linear(matrix, rhs)
        if solved is None:
            return None
        residuals = [
            y - sum(a * b for a, b in zip(row, solved))
            for row, y in zip(rows, ys)
        ]
        solution = solved
        if iteration + 1 < max(1, iterations):
            robust = _robust_weights(residuals, base_weights)
    return solution


def _fit_capacity_and_auxiliary(
    observations: list[TransitionObservation],
    prior: dict,
    *,
    nominal_capacity_kwh: float,
) -> Optional[tuple[list[float], float]]:
    if len(observations) < MIN_DAILY_TRANSITIONS:
        return None
    prior_capacity = [float(value) for value in prior["capacity_wh_per_percent"]]
    prior_aux = float(prior["active_load_kw"])
    n_capacity = len(SOC_KNOTS)
    n_params = n_capacity + 1
    prior_vector = prior_capacity + [prior_aux]

    rows: list[list[float]] = []
    ys: list[float] = []
    base_weights: list[float] = []
    for item in observations:
        low = min(item.start_soc, item.end_soc)
        high = max(item.start_soc, item.end_soc)
        capacity_row = _capacity_interval_weights(low, high)
        duration_hours = item.duration_s / 3600.0
        aux_sign = 1.0 if item.direction == "charge" else -1.0
        rows.append(capacity_row + [aux_sign * duration_hours * 1000.0])
        observed = abs(item.energy_wh)
        ys.append(observed)
        base_weights.append(max(1.0, min(observed, 1000.0)))

    total_weight = sum(base_weights)
    if total_weight <= 0:
        return None
    robust = list(base_weights)
    smooth_weight = 0.02 * total_weight
    prior_weight = 0.02 * total_weight
    solution = list(prior_vector)
    for iteration in range(3):
        matrix = [[0.0] * n_params for _ in range(n_params)]
        rhs = [0.0] * n_params
        for row, y, weight in zip(rows, ys, robust):
            if weight <= 0:
                continue
            for i in range(n_params):
                if row[i] == 0:
                    continue
                rhs[i] += weight * row[i] * y
                for j in range(n_params):
                    if row[j] != 0:
                        matrix[i][j] += weight * row[i] * row[j]
        for index in range(1, n_capacity - 1):
            coefficients = (1.0, -2.0, 1.0)
            indices = (index - 1, index, index + 1)
            for i_pos, i in enumerate(indices):
                for j_pos, j in enumerate(indices):
                    matrix[i][j] += (
                        smooth_weight
                        * coefficients[i_pos]
                        * coefficients[j_pos]
                    )
        for i in range(n_params):
            matrix[i][i] += prior_weight
            rhs[i] += prior_weight * prior_vector[i]
        solved = _solve_linear(matrix, rhs)
        if solved is None:
            return None
        residuals = [
            y - sum(a * b for a, b in zip(row, solved))
            for row, y in zip(rows, ys)
        ]
        solution = solved
        if iteration < 2:
            robust = _robust_weights(residuals, base_weights)

    capacity_values = solution[:n_capacity]
    aux = solution[n_capacity]
    # Guards before low-pass blending.
    nominal_wh_per_percent = float(nominal_capacity_kwh) * 10.0
    lower_bound = 0.25 * nominal_wh_per_percent
    upper_bound = 1.00 * nominal_wh_per_percent
    guarded_capacity = []
    for value, previous in zip(capacity_values, prior_capacity):
        delta_limit = MAX_DAILY_CAPACITY_CHANGE * max(abs(previous), 1.0)
        clipped = max(previous - delta_limit, min(previous + delta_limit, value))
        clipped = max(lower_bound, min(upper_bound, clipped))
        guarded_capacity.append(clipped)
    aux = max(
        prior_aux - MAX_DAILY_ACTIVE_LOAD_CHANGE_KW,
        min(prior_aux + MAX_DAILY_ACTIVE_LOAD_CHANGE_KW, aux),
    )
    aux = max(0.0, min(MAX_ACTIVE_LOAD_KW, aux))
    return guarded_capacity, aux


def _fit_direction_curves(
    observations: list[SegmentObservation],
    prior: dict,
    direction: str,
) -> Optional[dict]:
    if len(observations) < MIN_DAILY_SEGMENTS_PER_DIRECTION:
        return None
    branch = prior[direction]
    prior_efficiency = [float(value) for value in branch["efficiency"]]
    prior_power = [float(value) for value in branch["ac_power_kw"]]
    efficiency_obs = [
        (item.current_a, item.efficiency, max(item.duration_s, 1.0))
        for item in observations
    ]
    power_obs = [
        (
            item.current_a,
            item.ac_power_kw,
            max(item.duration_s, 1.0) * max(item.ac_power_kw, 0.05),
        )
        for item in observations
    ]
    fitted_eff = _fit_curve_with_prior(
        CURRENT_KNOTS,
        efficiency_obs,
        prior_efficiency,
        smooth_ratio=0.15,
        prior_ratio=0.05,
    )
    fitted_power = _fit_curve_with_prior(
        CURRENT_KNOTS,
        power_obs,
        prior_power,
        smooth_ratio=0.15,
        prior_ratio=0.05,
    )
    if fitted_eff is None or fitted_power is None:
        return None

    guarded_eff = []
    for value, previous in zip(fitted_eff, prior_efficiency):
        clipped = max(
            previous - MAX_DAILY_EFFICIENCY_CHANGE,
            min(previous + MAX_DAILY_EFFICIENCY_CHANGE, value),
        )
        clipped = max(
            MIN_PLAUSIBLE_EFFICIENCY,
            min(MAX_PLAUSIBLE_EFFICIENCY, clipped),
        )
        guarded_eff.append(clipped)
    # Efficiency should not fall as current rises; enforce a monotonic smooth curve.
    for index in range(1, len(guarded_eff)):
        guarded_eff[index] = max(guarded_eff[index], guarded_eff[index - 1])

    guarded_power = []
    for value, previous in zip(fitted_power, prior_power):
        delta_limit = MAX_DAILY_POWER_CHANGE * max(abs(previous), 0.05)
        clipped = max(previous - delta_limit, min(previous + delta_limit, value))
        clipped = max(0.05, min(20.0, clipped))
        guarded_power.append(clipped)
    for index in range(1, len(guarded_power)):
        guarded_power[index] = max(
            guarded_power[index], guarded_power[index - 1]
        )
    return {
        "efficiency": guarded_eff,
        "ac_power_kw": guarded_power,
    }


def fit_daily_model(
    day_observations: DayObservations,
    prior: dict,
    *,
    nominal_capacity_kwh: float,
) -> Optional[dict]:
    """Fit one day's robust update model, using *prior* as the anchor."""
    if day_observations.empty:
        return None
    daily = copy_model(prior)
    updated = False
    cap_result = _fit_capacity_and_auxiliary(
        list(day_observations.transitions),
        prior,
        nominal_capacity_kwh=nominal_capacity_kwh,
    )
    if cap_result is not None:
        daily["capacity_wh_per_percent"], daily["active_load_kw"] = cap_result
        updated = True
    for direction in ("charge", "discharge"):
        direction_segments = [
            item
            for item in day_observations.segments
            if item.direction == direction
        ]
        curves = _fit_direction_curves(
            direction_segments, prior, direction
        )
        if curves is not None:
            daily[direction] = curves
            updated = True
    return _normalise_model(daily) if updated else None


def blend_models(old: dict, daily: dict, alpha: float) -> dict:
    """Low-pass blend all fitted model values."""
    alpha = max(0.0, min(1.0, float(alpha)))
    blended = copy_model(old)
    for key in ("capacity_wh_per_percent",):
        blended[key] = [
            (1.0 - alpha) * float(a) + alpha * float(b)
            for a, b in zip(old[key], daily[key])
        ]
    blended["active_load_kw"] = (
        (1.0 - alpha) * float(old.get("active_load_kw", 0.0))
        + alpha * float(daily.get("active_load_kw", 0.0))
    )
    for direction in ("charge", "discharge"):
        for key in ("efficiency", "ac_power_kw"):
            blended[direction][key] = [
                (1.0 - alpha) * float(a) + alpha * float(b)
                for a, b in zip(old[direction][key], daily[direction][key])
            ]
    # Keep the promoted curves well-formed.
    for direction in ("charge", "discharge"):
        for key in ("efficiency", "ac_power_kw"):
            values = blended[direction][key]
            for index in range(1, len(values)):
                values[index] = max(values[index], values[index - 1])
    return _normalise_model(blended)


def adaptive_alpha(
    updates: int,
    *,
    alpha_floor: float = DEFAULT_ALPHA_FLOOR,
    prior_updates: float = DEFAULT_PRIOR_UPDATES,
) -> float:
    floor = max(0.0, min(1.0, float(alpha_floor)))
    prior = max(1.0, float(prior_updates))
    return max(floor, 1.0 / (float(updates) + prior))


# -- scoring / validation ----------------------------------------------


def _empty_score() -> dict:
    return {
        "transition_error_wh": 0.0,
        "transition_weight_wh": 0.0,
        "efficiency_error_s": 0.0,
        "efficiency_weight_s": 0.0,
        "power_error_s": 0.0,
        "power_weight_s": 0.0,
        "transitions": 0,
        "segments": 0,
    }


def score_model(model: dict, observations: DayObservations) -> dict:
    """Accumulate raw prediction errors for out-of-sample comparison."""
    score = _empty_score()
    active_load = max(0.0, float(model.get("active_load_kw", 0.0)))
    for item in observations.transitions:
        stored = energy_step_wh(model, item.start_soc, item.end_soc)
        aux_wh = active_load * 1000.0 * item.duration_s / 3600.0
        if item.direction == "charge":
            dc_pred = stored + aux_wh
        else:
            dc_pred = max(0.0, stored - aux_wh)
        terminal = max(efficiency(model, item.direction, item.current_a), 1e-6)
        if item.direction == "charge":
            ac_pred = dc_pred / terminal
        else:
            ac_pred = dc_pred * terminal
        observed_ac = abs(item.ac_energy_wh)
        score["transition_error_wh"] += abs(ac_pred - observed_ac)
        score["transition_weight_wh"] += max(observed_ac, 50.0)
        score["transitions"] += 1
    for item in observations.segments:
        predicted_eta = efficiency(model, item.direction, item.current_a)
        score["efficiency_error_s"] += abs(predicted_eta - item.efficiency) * item.duration_s
        score["efficiency_weight_s"] += item.duration_s
        predicted_power = ac_power_kw(model, item.direction, item.current_a)
        observed_power = max(item.ac_power_kw, 0.05)
        relative_error = abs(predicted_power - item.ac_power_kw) / max(
            observed_power, 0.05
        )
        score["power_error_s"] += relative_error * item.duration_s
        score["power_weight_s"] += item.duration_s
        score["segments"] += 1
    return score


def metrics_from_scores(scores: Iterable[dict]) -> dict:
    totals = _empty_score()
    for score in scores:
        for key in totals:
            totals[key] += score.get(key, 0.0)
    transition_loss = (
        totals["transition_error_wh"] / totals["transition_weight_wh"]
        if totals["transition_weight_wh"] > 0
        else None
    )
    efficiency_loss = (
        totals["efficiency_error_s"] / totals["efficiency_weight_s"]
        if totals["efficiency_weight_s"] > 0
        else None
    )
    power_loss = (
        totals["power_error_s"] / totals["power_weight_s"]
        if totals["power_weight_s"] > 0
        else None
    )
    components = [
        value
        for value in (transition_loss, efficiency_loss, power_loss)
        if value is not None
    ]
    return {
        "combined": statistics.fmean(components) if components else None,
        "transition_loss": transition_loss,
        "efficiency_loss": efficiency_loss,
        "power_loss": power_loss,
        "transitions": int(totals["transitions"]),
        "segments": int(totals["segments"]),
        "transition_weight_wh": totals["transition_weight_wh"],
        "efficiency_weight_s": totals["efficiency_weight_s"],
        "power_weight_s": totals["power_weight_s"],
    }


# -- per-vehicle model state and daily processing ----------------------


def new_model_state(profile: dict) -> dict:
    initial = initial_model_from_profile(profile)
    return {
        "version": MODEL_VERSION,
        "vehicle_id": profile.get("id", "legacy"),
        "active": copy_model(initial),
        "candidate": copy_model(initial),
        "updates": 0,
        "last_fit_day": None,
        "last_processed_day": None,
        "validation_days": [],
        "promotions": [],
        "revisions": [],
    }


def last_processed_day(state: dict) -> Optional[date]:
    """Latest telemetry day already incorporated into a model state.

    Older states predate ``last_processed_day``; fall back to the latest day
    present in the fit, validation or promotion records so the daily worker
    remains incremental after an upgrade.
    """
    candidates: list[date] = []
    for key in ("last_processed_day", "last_fit_day"):
        raw = state.get(key)
        if not raw:
            continue
        try:
            candidates.append(date.fromisoformat(str(raw)[:10]))
        except (TypeError, ValueError):
            pass
    for entry in state.get("validation_days") or []:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("day")
        if not raw:
            continue
        try:
            candidates.append(date.fromisoformat(str(raw)[:10]))
        except (TypeError, ValueError):
            pass
    for promotion in state.get("promotions") or []:
        if not isinstance(promotion, dict):
            continue
        raw = promotion.get("day")
        if not raw:
            continue
        try:
            candidates.append(date.fromisoformat(str(raw)[:10]))
        except (TypeError, ValueError):
            pass
    return max(candidates) if candidates else None


def _public_day_score(
    day: date,
    observations: DayObservations,
    active_score: dict,
    candidate_score: dict,
) -> dict:
    return {
        "day": day.isoformat(),
        "transitions": len(observations.transitions),
        "segments": len(observations.segments),
        "active": active_score,
        "candidate": candidate_score,
    }


def promotion_decision(validation_days: list[dict]) -> dict:
    window = validation_days[-VALIDATION_WINDOW_DAYS:]
    if len(window) < PROMOTION_MIN_DAYS:
        return {"promote": False, "reason": "not_enough_days"}
    active_metrics = metrics_from_scores(
        [entry["active"] for entry in window]
    )
    candidate_metrics = metrics_from_scores(
        [entry["candidate"] for entry in window]
    )
    if active_metrics["transitions"] < PROMOTION_MIN_TRANSITIONS:
        return {"promote": False, "reason": "not_enough_transitions", "active": active_metrics, "candidate": candidate_metrics}
    if active_metrics["segments"] < PROMOTION_MIN_SEGMENTS:
        return {"promote": False, "reason": "not_enough_segments", "active": active_metrics, "candidate": candidate_metrics}
    active_combined = active_metrics["combined"]
    candidate_combined = candidate_metrics["combined"]
    if active_combined is None or candidate_combined is None:
        return {"promote": False, "reason": "no_metrics", "active": active_metrics, "candidate": candidate_metrics}
    components_ok = True
    for key in ("transition_loss", "efficiency_loss", "power_loss"):
        active_value = active_metrics[key]
        candidate_value = candidate_metrics[key]
        if active_value is None or candidate_value is None:
            continue
        allowed = (
            active_value * PROMOTION_COMPONENT_TOLERANCE
            + PROMOTION_COMPONENT_ABSOLUTE_TOLERANCE
        )
        if candidate_value > allowed:
            components_ok = False
            break
    improved = candidate_combined <= active_combined * (
        1.0 - PROMOTION_IMPROVEMENT_MARGIN
    )
    promote = bool(components_ok and improved)
    return {
        "promote": promote,
        "reason": "improved" if promote else (
            "component_degraded" if not components_ok else "insufficient_improvement"
        ),
        "active": active_metrics,
        "candidate": candidate_metrics,
    }


def process_day(
    state: dict,
    profile: dict,
    observations: DayObservations,
    *,
    alpha_floor: float = DEFAULT_ALPHA_FLOOR,
    prior_updates: float = DEFAULT_PRIOR_UPDATES,
) -> tuple[dict, dict]:
    """Score, optionally promote, then update the candidate for one day."""
    if observations.empty:
        return state, {"day": observations.day.isoformat(), "updated": False}
    state = json.loads(json.dumps(state))
    day_text = observations.day.isoformat()
    previous_day = state.get("last_processed_day")
    if not previous_day or str(previous_day) < day_text:
        state["last_processed_day"] = day_text
    active_score = score_model(state["active"], observations)
    candidate_score = score_model(state["candidate"], observations)
    state.setdefault("validation_days", []).append(
        _public_day_score(
            observations.day, observations, active_score, candidate_score
        )
    )
    decision = promotion_decision(state["validation_days"])
    promoted = False
    if decision["promote"]:
        previous_active = copy_model(state["active"])
        revisions = state.setdefault("revisions", [])
        revisions.append(previous_active)
        del revisions[:-3]
        state["active"] = copy_model(state["candidate"])
        state.setdefault("promotions", []).append(
            {
                "day": observations.day.isoformat(),
                "active": decision["active"],
                "candidate": decision["candidate"],
            }
        )
        state["validation_days"] = []
        promoted = True
    daily = fit_daily_model(
        observations,
        state["candidate"],
        nominal_capacity_kwh=float(
            profile.get("normalized_capacity_kwh")
            or profile.get("nominal_capacity_kwh")
            or 59.0
        ),
    )
    updated = daily is not None
    if updated:
        state["updates"] = int(state.get("updates", 0)) + 1
        alpha = adaptive_alpha(
            state["updates"],
            alpha_floor=alpha_floor,
            prior_updates=prior_updates,
        )
        state["candidate"] = blend_models(
            state["candidate"], daily, alpha
        )
        state["last_fit_day"] = observations.day.isoformat()
    result = {
        "day": observations.day.isoformat(),
        "updated": updated,
        "alpha": (
            adaptive_alpha(
                state["updates"],
                alpha_floor=alpha_floor,
                prior_updates=prior_updates,
            )
            if updated
            else None
        ),
        "promoted": promoted,
        "promotion_reason": decision.get("reason"),
    }
    return state, result


# -- telemetry extraction ----------------------------------------------


def _timestamp_on_or_after(timestamp: Any, started: Optional[datetime]) -> bool:
    if started is None:
        return True
    try:
        value = datetime.fromisoformat(str(timestamp))
    except (TypeError, ValueError):
        return False
    if value.tzinfo is not None and started.tzinfo is None:
        value = value.replace(tzinfo=None)
    elif value.tzinfo is None and started.tzinfo is not None:
        value = value.replace(tzinfo=started.tzinfo)
    return value >= started


def _profile_started_at(profile: dict) -> Optional[datetime]:
    text = profile.get("started_at")
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


def extract_day_observations(
    segments: Iterable[dict],
    transitions: Iterable[dict],
    *,
    started_at: Optional[datetime] = None,
    start_day: Optional[date] = None,
    end_day: Optional[date] = None,
) -> list[DayObservations]:
    """Filter raw telemetry into clean per-day observations."""
    by_day: dict[date, dict[str, list]] = {}

    def day_for(timestamp: Any) -> Optional[date]:
        if not _timestamp_on_or_after(timestamp, started_at):
            return None
        try:
            value = datetime.fromisoformat(str(timestamp)).date()
        except (TypeError, ValueError):
            return None
        if start_day is not None and value < start_day:
            return None
        if end_day is not None and value > end_day:
            return None
        return value

    for record in transitions:
        if record.get("skip_reason"):
            continue
        day = day_for(record.get("ts"))
        if day is None:
            continue
        try:
            start_soc = int(record.get("start_soc"))
            end_soc = int(record.get("end_soc"))
            energy = float(record.get("energy_wh"))
            ac_energy = float(record.get("ac_energy_wh"))
            duration = float(record.get("duration_s"))
            avg_dc = float(record.get("avg_dc_power_w"))
            current = abs(float(record.get("avg_setpoint_a") or 0.0))
        except (TypeError, ValueError):
            continue
        delta = end_soc - start_soc
        if abs(delta) != 1:
            continue
        direction = "charge" if delta > 0 else "discharge"
        if direction == "charge" and (energy <= 0 or ac_energy <= 0):
            continue
        if direction == "discharge" and (energy >= 0 or ac_energy >= 0):
            continue
        if duration < MIN_TRANSITION_DURATION_S:
            continue
        if abs(avg_dc) < MIN_ABS_DC_POWER_W:
            continue
        if abs(energy) < MIN_WH_PER_STEP or ac_energy == 0:
            continue
        if current < 0.5:
            continue
        entry = by_day.setdefault(day, {"segments": [], "transitions": []})
        entry["transitions"].append(
            TransitionObservation(
                day=day,
                start_soc=start_soc,
                end_soc=end_soc,
                direction=direction,
                energy_wh=energy,
                ac_energy_wh=ac_energy,
                duration_s=duration,
                current_a=current,
            )
        )

    for record in segments:
        day = day_for(record.get("ts"))
        if day is None:
            continue
        direction = str(record.get("direction") or "")
        if direction not in ("charge", "discharge"):
            setpoint = record.get("setpoint_a")
            try:
                setpoint = float(setpoint)
            except (TypeError, ValueError):
                continue
            if setpoint > 0.5:
                direction = "charge"
            elif setpoint < -0.5:
                direction = "discharge"
            else:
                continue
        try:
            setpoint = float(record.get("setpoint_a") or 0.0)
            duration = float(record.get("duration_s") or 0.0)
            ac_power = abs(float(record.get("ac_power_w") or 0.0))
            ac_energy = float(record.get("ac_energy_wh") or 0.0)
            dc_energy = float(record.get("dc_energy_wh") or 0.0)
            efficiency_pct = float(record.get("efficiency_pct") or 0.0)
        except (TypeError, ValueError):
            continue
        current = abs(setpoint)
        if current < 0.5 or duration <= 0 or ac_power < 50.0:
            continue
        if direction == "charge" and ac_energy > 0 and dc_energy > 0:
            eff = dc_energy / ac_energy
        elif direction == "discharge" and ac_energy < 0 and dc_energy < 0:
            eff = abs(ac_energy) / abs(dc_energy)
        else:
            eff = efficiency_pct / 100.0 if efficiency_pct else 0.0
        if not math.isfinite(eff) or not (
            MIN_PLAUSIBLE_EFFICIENCY <= eff <= MAX_PLAUSIBLE_EFFICIENCY
        ):
            continue
        entry = by_day.setdefault(day, {"segments": [], "transitions": []})
        entry["segments"].append(
            SegmentObservation(
                day=day,
                direction=direction,
                current_a=current,
                efficiency=eff,
                ac_power_kw=ac_power / 1000.0,
                duration_s=duration,
            )
        )

    return [
        DayObservations(
            day=day,
            transitions=tuple(entry["transitions"]),
            segments=tuple(entry["segments"]),
        )
        for day, entry in sorted(by_day.items())
        if entry["segments"] or entry["transitions"]
    ]


def load_telemetry_days(
    directory: Path | str,
    profile: dict,
    *,
    start_day: Optional[date] = None,
    end_day: Optional[date] = None,
) -> list[DayObservations]:
    store = BatteryTelemetryStore(directory)
    segments = store.power_segments(days=None)
    transitions = store.soc_transitions(days=None)
    return extract_day_observations(
        segments,
        transitions,
        started_at=_profile_started_at(profile),
        start_day=start_day,
        end_day=end_day,
    )


# -- persistence --------------------------------------------------------


class VehicleModelStore:
    """Store active/candidate models and validation history per vehicle."""

    def __init__(self, directory: Path | str | None = None):
        self._dir_override = Path(directory) if directory else None
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        if self._dir_override is not None:
            return self._dir_override
        return Path(config.VEHICLE_MODELS_DIR)

    def path(self, vehicle_id: str) -> Path:
        safe = "".join(
            char if char.isalnum() or char in "-_." else "_"
            for char in str(vehicle_id or "legacy")
        )
        return self.directory / f"{safe}.json"

    def load(self, vehicle_id: str) -> Optional[dict]:
        path = self.path(vehicle_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(data, dict) or "active" not in data:
            return None
        return data

    def save(self, state: dict) -> None:
        vehicle_id = str(state.get("vehicle_id") or "legacy")
        path = self.path(vehicle_id)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(
                json.dumps(state, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            temporary.replace(path)


def initialise_state_from_profile(profile: dict) -> dict:
    return new_model_state(profile)
