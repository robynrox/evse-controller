"""Vehicle profiles and the explicit vehicle-change timeline.

Site data (load profiles, solar/heat-pump models, tariffs, planner history)
belongs to the house, not to the car.  Battery-specific calibration and state
belongs to a vehicle profile.  The controller starts with one legacy profile
covering all existing history, and an explicit, guarded change archives ended
profiles and starts a new one.

Nominal Leaf/e-NV200 capacities are normalised to the reference pack classes
30, 39 and 59 kWh (40 -> 39, 62/60 -> 59).  A new profile starts from a
provisional effective dashboard capacity equal to 80% of that normalised
nominal size until live telemetry measures the real value.  When LeafSpy SOH
is supplied, the prior is scaled by the measured legacy relationship
(``effective = normalised * 0.8846 * SOH``) instead.  Other entered capacities
are accepted and scaled directly.
"""

from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import threading
from typing import Any, Optional
import uuid

from evse_controller.utils.config import config
from evse_controller.utils.logging_config import warning


STORE_VERSION = 1
#: Starting effective capacity for a new vehicle: 80% of normalised nominal.
PROVISIONAL_EFFECTIVE_FRACTION = 0.80
#: Effective dashboard capacity per unit of normalised usable capacity at
#: 100% SOH, calibrated from the measured legacy Leaf: 48.292 / (59 * 0.9253).
SOH_EFFECTIVE_CAPACITY_FRACTION = 0.8846
#: Nominal Leaf/e-NV200 aliases mapped to their reference usable pack class.
NOMINAL_CAPACITY_ALIASES = {
    30.0: 30.0,
    39.0: 39.0,
    40.0: 39.0,
    59.0: 59.0,
    60.0: 59.0,
    62.0: 59.0,
}


def normalize_nominal_capacity(value: float) -> float:
    """Map Leaf/e-NV200 nominal marketing sizes to 30/39/59 kWh classes."""
    nominal = float(value)
    if not math.isfinite(nominal) or nominal <= 0:
        raise ValueError("Nominal battery capacity must be positive")
    key = round(nominal, 3)
    return float(NOMINAL_CAPACITY_ALIASES.get(key, key))


def provisional_effective_capacity(value: float) -> float:
    """Initial effective dashboard capacity for a new vehicle without SOH."""
    return round(
        normalize_nominal_capacity(value) * PROVISIONAL_EFFECTIVE_FRACTION,
        3,
    )


def _validated_soh(soh_percent) -> float:
    soh = float(soh_percent)
    if not math.isfinite(soh) or soh <= 0.0 or soh > 100.0:
        raise ValueError("SOH percentage must be greater than 0 and at most 100")
    return soh


def soh_effective_capacity(value: float, soh_percent) -> float:
    """Effective dashboard capacity seeded from normalised size and SOH."""
    normalized = normalize_nominal_capacity(value)
    soh = _validated_soh(soh_percent)
    return round(
        normalized * SOH_EFFECTIVE_CAPACITY_FRACTION * soh / 100.0,
        3,
    )


def _battery_model_class():
    # Lazy: importing the tariffs package initialises the tariff manager,
    # which imports this module while building the live tariff.
    from evse_controller.tariffs.octopus.battery_efficiency import (
        BatteryEfficiencyModel,
    )

    return BatteryEfficiencyModel


def _dashboard_capacity_kwh() -> float:
    from evse_controller.tariffs.octopus.battery_efficiency import (
        DASHBOARD_SOC_CAPACITY_KWH,
    )

    return float(DASHBOARD_SOC_CAPACITY_KWH)


def _efficiency_model_payload(
    previous_profile: Optional[dict], capacity_kwh: float
) -> dict:
    points = None
    if isinstance(previous_profile, dict):
        model = previous_profile.get("efficiency_model")
        if isinstance(model, dict):
            points = model.get("points")
    if isinstance(points, list) and points:
        return {
            "capacity_kwh": float(capacity_kwh),
            "points": [dict(point) for point in points],
        }
    return _battery_model_class()(capacity_kwh=capacity_kwh).as_dict()


def model_for_profile(profile: dict):
    model_class = _battery_model_class()
    payload = profile.get("efficiency_model")
    if isinstance(payload, dict):
        try:
            model = model_class.from_dict(payload)
            model.capacity_kwh = float(profile["effective_soc_capacity_kwh"])
            return model
        except (KeyError, TypeError, ValueError):
            pass
    return model_class(
        capacity_kwh=float(profile["effective_soc_capacity_kwh"])
    )


class VehicleProfileStore:
    """Persistent vehicle timeline and guarded change requests."""

    def __init__(self, path: Path | str | None = None):
        self._path_override = Path(path) if path else None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        if self._path_override is not None:
            return self._path_override
        return Path(config.VEHICLE_PROFILES_FILE)

    def set_path(self, path: Path | str | None) -> None:
        self._path_override = Path(path) if path else None

    # -- profile access -------------------------------------------------

    def profiles(self) -> list[dict]:
        """All vehicle profiles, oldest first."""
        data = self._read()
        return [dict(item) for item in data.get("vehicles") or []]

    def current_profile(self) -> dict:
        data = self._read()
        current_id = data.get("current_vehicle_id")
        for profile in data.get("vehicles") or []:
            if profile.get("id") == current_id:
                return dict(profile)
        return dict(data["vehicles"][0])

    @staticmethod
    def _profile_is_configured(profile: dict) -> bool:
        """Whether a profile was explicitly set up, calibrated or changed."""
        if profile.get("configured_at"):
            return True
        if str(profile.get("id") or "") != "legacy":
            return True
        return profile.get("soh_percent") is not None

    def first_vehicle_configured(self) -> bool:
        """True once the first vehicle has explicit user-supplied details."""
        data = self._read()
        if data.get("pending_change"):
            return True
        return self._profile_is_configured(
            self._current_in_data(data)
        )

    def pending_change(self) -> Optional[dict]:
        data = self._read()
        pending = data.get("pending_change")
        return dict(pending) if isinstance(pending, dict) else None

    # -- change workflow ------------------------------------------------

    def request_change(
        self,
        *,
        label: str,
        nominal_capacity_kwh: float,
        notes: str = "",
        soh_percent: Optional[float] = None,
        requested_at: Optional[datetime] = None,
    ) -> dict:
        """Record a guarded change request to apply on reconnect."""
        clean_label = str(label or "").strip()
        if not clean_label:
            raise ValueError("Enter a label for the new vehicle")
        nominal = float(nominal_capacity_kwh)
        if not math.isfinite(nominal) or nominal <= 0:
            raise ValueError("Nominal battery capacity must be positive")
        normalized = normalize_nominal_capacity(nominal)
        soh = None
        if soh_percent is not None and str(soh_percent).strip() != "":
            soh = _validated_soh(soh_percent)
        effective = (
            soh_effective_capacity(nominal, soh)
            if soh is not None
            else provisional_effective_capacity(nominal)
        )
        requested_at = requested_at or datetime.now()
        with self._lock:
            data = self._read()
            if data.get("pending_change"):
                raise ValueError(
                    "A vehicle change is already pending; cancel it first"
                )
            previous = self._current_in_data(data)
            profile_id = (
                "vehicle-"
                + requested_at.strftime("%Y%m%dT%H%M%S")
                + "-"
                + uuid.uuid4().hex[:4]
            )
            pending = {
                "id": profile_id,
                "label": clean_label,
                "nominal_capacity_kwh": nominal,
                "normalized_capacity_kwh": normalized,
                "effective_soc_capacity_kwh": effective,
                "soh_percent": soh,
                "calibration_status": "provisional",
                "notes": str(notes or "").strip(),
                "requested_at": requested_at.isoformat(),
                "efficiency_model": _efficiency_model_payload(
                    previous, effective
                ),
            }
            data["pending_change"] = pending
            self._write(data)
            return dict(pending)

    def cancel_pending_change(self) -> bool:
        with self._lock:
            data = self._read()
            if not data.get("pending_change"):
                return False
            data["pending_change"] = None
            self._write(data)
            return True

    def configure_first_vehicle(
        self,
        *,
        label: str = "",
        nominal_capacity_kwh: float,
        notes: str = "",
        soh_percent: Optional[float] = None,
        configured_at: Optional[datetime] = None,
    ) -> dict:
        """Set up the initial vehicle profile from first-run answers.

        Unlike a guarded vehicle change this updates the existing legacy
        profile in place: there is no previous car to archive, and any
        existing history or stored-energy ledger stays attached to it.  Once
        configured, later edits use calibration or the guarded change.
        """
        with self._lock:
            data = self._read()
            if data.get("pending_change"):
                raise ValueError(
                    "Cancel the pending vehicle change before configuring "
                    "the first vehicle"
                )
            profile = self._current_in_data(data)
            if self._profile_is_configured(profile):
                raise ValueError(
                    "The first vehicle is already configured; use the "
                    "vehicle profile form to change it"
                )
            clean_label = str(label or "").strip() or str(
                profile.get("label") or "Vehicle 1"
            )
            if len(clean_label) > 80:
                raise ValueError(
                    "Vehicle label must be at most 80 characters"
                )
            nominal = float(nominal_capacity_kwh)
            if not math.isfinite(nominal) or nominal <= 0:
                raise ValueError("Nominal battery capacity must be positive")
            normalized = normalize_nominal_capacity(nominal)
            soh = None
            if soh_percent is not None and str(soh_percent).strip() != "":
                soh = _validated_soh(soh_percent)
            effective = (
                soh_effective_capacity(nominal, soh)
                if soh is not None
                else provisional_effective_capacity(nominal)
            )
            clean_notes = str(notes or "").strip()
            if len(clean_notes) > 500:
                raise ValueError(
                    "Vehicle notes must be at most 500 characters"
                )
            stamp = (configured_at or datetime.now()).isoformat()
            profile["label"] = clean_label
            profile["nominal_capacity_kwh"] = nominal
            profile["normalized_capacity_kwh"] = normalized
            profile["effective_soc_capacity_kwh"] = effective
            profile["soh_percent"] = soh
            profile["calibration_status"] = "provisional"
            profile["notes"] = clean_notes
            profile["efficiency_model"] = _efficiency_model_payload(
                profile, effective
            )
            profile["configured_at"] = stamp
            profile["capacity_updated_at"] = stamp
            self._write(data)
            return dict(profile)

    def update_current_capacity(
        self,
        *,
        soh_percent: float,
        updated_at: Optional[datetime] = None,
    ) -> dict:
        """Recalculate the active profile's effective capacity from SOH."""
        soh = _validated_soh(soh_percent)
        with self._lock:
            data = self._read()
            if data.get("pending_change"):
                raise ValueError(
                    "Cancel the pending vehicle change before recalibrating "
                    "the current vehicle"
                )
            profile = self._current_in_data(data)
            nominal = float(
                profile.get("nominal_capacity_kwh")
                or profile.get("normalized_capacity_kwh")
                or 59.0
            )
            normalized = normalize_nominal_capacity(nominal)
            effective = soh_effective_capacity(nominal, soh)
            profile["nominal_capacity_kwh"] = nominal
            profile["normalized_capacity_kwh"] = normalized
            profile["soh_percent"] = soh
            profile["effective_soc_capacity_kwh"] = effective
            profile["efficiency_model"] = _efficiency_model_payload(
                profile, effective
            )
            stamp = (updated_at or datetime.now()).isoformat()
            profile["capacity_updated_at"] = stamp
            profile.setdefault("configured_at", stamp)
            self._write(data)
            return dict(profile)

    def complete_pending_change(
        self,
        *,
        applied_at: Optional[datetime] = None,
        archived_ledger: Optional[dict] = None,
    ) -> Optional[dict]:
        """Apply a pending change, archiving the old profile and ledger."""
        applied_at = applied_at or datetime.now()
        with self._lock:
            data = self._read()
            pending = data.get("pending_change")
            if not isinstance(pending, dict):
                return None
            previous = self._current_in_data(data)
            previous["ended_at"] = applied_at.isoformat()
            if archived_ledger is not None:
                previous["archived_ledger"] = archived_ledger
            profile = {
                "id": pending["id"],
                "label": pending["label"],
                "nominal_capacity_kwh": float(
                    pending["nominal_capacity_kwh"]
                ),
                "normalized_capacity_kwh": float(
                    pending["normalized_capacity_kwh"]
                ),
                "effective_soc_capacity_kwh": float(
                    pending["effective_soc_capacity_kwh"]
                ),
                "soh_percent": pending.get("soh_percent"),
                "calibration_status": pending.get(
                    "calibration_status", "provisional"
                ),
                "notes": pending.get("notes", ""),
                "requested_at": pending.get("requested_at"),
                "started_at": applied_at.isoformat(),
                "ended_at": None,
                "configured_at": applied_at.isoformat(),
                "efficiency_model": pending.get("efficiency_model")
                or _efficiency_model_payload(
                    previous,
                    float(pending["effective_soc_capacity_kwh"]),
                ),
            }
            data.setdefault("vehicles", []).append(profile)
            data["current_vehicle_id"] = profile["id"]
            data["pending_change"] = None
            self._write(data)
            return dict(profile)

    # -- persistence ----------------------------------------------------

    def _legacy_profile(self) -> dict:
        nominal = float(getattr(config, "IOCTGO_BATTERY_CAPACITY_KWH", 59))
        if not math.isfinite(nominal) or nominal <= 0:
            nominal = 59.0
        normalized = normalize_nominal_capacity(nominal)
        effective = _dashboard_capacity_kwh()
        return {
            "id": "legacy",
            "label": "Vehicle 1",
            "nominal_capacity_kwh": nominal,
            "normalized_capacity_kwh": normalized,
            "effective_soc_capacity_kwh": effective,
            "calibration_status": "measured",
            "notes": "Existing vehicle history and calibration",
            "requested_at": None,
            "started_at": None,
            "ended_at": None,
            "configured_at": None,
            "efficiency_model": _battery_model_class()(
                capacity_kwh=effective
            ).as_dict(),
        }

    def _default_data(self) -> dict:
        return {
            "version": STORE_VERSION,
            "current_vehicle_id": "legacy",
            "vehicles": [self._legacy_profile()],
            "pending_change": None,
        }

    def _read(self) -> dict:
        path = self.path
        if not path.exists():
            return self._default_data()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            warning(f"VEHICLE_PROFILES: Ignoring unreadable {path}: {exc}")
            return self._default_data()
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("vehicles"), list)
            or not data["vehicles"]
        ):
            warning(f"VEHICLE_PROFILES: Ignoring invalid profile file {path}")
            return self._default_data()
        data.setdefault("version", STORE_VERSION)
        data.setdefault("pending_change", None)
        if not isinstance(data.get("current_vehicle_id"), str):
            data["current_vehicle_id"] = data["vehicles"][0].get("id")
        return data

    def _write(self, data: dict) -> None:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)

    @staticmethod
    def _current_in_data(data: dict) -> dict:
        current_id = data.get("current_vehicle_id")
        for profile in data.get("vehicles") or []:
            if profile.get("id") == current_id:
                return profile
        return data["vehicles"][0]


vehicle_profiles = VehicleProfileStore()
