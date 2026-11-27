"""Whole-slot energy sessions, EV availability and scheduled control modes.

Six kinds of window are supported, all expressed in neutral terms rather than
one supplier's marketing names:

``free_import``
    The supplier makes import free for the window (a "Happy Hour").  The tariff
    must treat the import price as 0p so the ledger books the energy at what it
    actually cost.

``grid_support``
    The supplier asks for reduced grid demand (a "Saving Session").  For a
    battery-backed installation the useful response is to export at maximum
    for the window.  The reward for doing so is not a price the tariff can see,
    so it is deliberately not modelled as one.

``ev_away``
    The user expects the EV to be disconnected for the window.  This is a
    planning assumption, not a control override: the 23:30 projection leaves
    those slots out because the pack will not be available, but if the EV is
    still connected the normal heuristic keeps running and may charge or
    discharge it.

``home_only``
    Cover the house load from the pack, conservatively, without planning an
    export.  This is a temporary control override; the tariff keeps observing.

``bidirectional``
    Allow load-following charge and discharge.  The tariff keeps observing.

``solar_only``
    Charge only from solar surplus, with no grid import.  The tariff keeps
    observing.

``pause``
    Hold the Wallbox dormant.  The tariff keeps observing.

``ocpp``
    Hand the Wallbox to the supplier's OCPP schedule.  The tariff keeps
    observing so history and pricing continue.

Control windows are temporary overrides, not scheduled tariff switches.  A
manual dashboard command still outranks them.

Windows are quantised to the half-hour tariff slots: ``start`` is floored and
``end`` is ceiled to a slot boundary, and ``end`` is exclusive.  Utilities bill
and pay on half-hour settlement periods, so anything finer would be a fiction.

The module owns a process-wide :data:`session_store` so the web UI and the
tariff manager see the same windows without threading a reference through the
tariff construction path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as date_type, datetime, time, timedelta
import json
import math
import threading
import uuid

from evse_controller.utils.config import config
from evse_controller.utils.logging_config import error

FREE_IMPORT = "free_import"
GRID_SUPPORT = "grid_support"
EV_AWAY = "ev_away"
HOME_ONLY = "home_only"
BIDIRECTIONAL = "bidirectional"
SOLAR_ONLY = "solar_only"
PAUSE = "pause"
OCPP = "ocpp"

#: Kinds that temporarily own the Wallbox.  The tariff keeps observing.
CONTROL_SESSION_KINDS = frozenset(
    {HOME_ONLY, BIDIRECTIONAL, SOLAR_ONLY, PAUSE, OCPP}
)

#: Display labels.  Kept out of the stored data so the wording can change (or
#: be translated) without migrating the file.
SESSION_LABELS = {
    FREE_IMPORT: "Free Energy Session (Max Charge)",
    GRID_SUPPORT: "Save Energy Session (Max Discharge)",
    EV_AWAY: "EV Away",
    HOME_ONLY: "Home only",
    BIDIRECTIONAL: "Bidirectional",
    SOLAR_ONLY: "Solar only",
    PAUSE: "Pause",
    OCPP: "OCPP handoff",
}

SLOT_MINUTES = 30
SLOTS_PER_DAY = 48


def _optional_positive(value, label: str) -> float | None:
    """Return a strictly positive number, or ``None`` when blank."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number") from None
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{label} must be greater than zero")
    return number


def _optional_percent(value, label: str) -> float | None:
    """Return a percentage in 0–100, or ``None`` when blank."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number") from None
    if not math.isfinite(number) or not 0 <= number <= 100:
        raise ValueError(f"{label} must be between 0 and 100%")
    return number


def floor_to_slot(when: datetime) -> datetime:
    """Start of the half-hour slot containing *when*."""
    minute = (when.minute // SLOT_MINUTES) * SLOT_MINUTES
    return when.replace(minute=minute, second=0, microsecond=0)


def ceil_to_slot(when: datetime) -> datetime:
    """First slot boundary at or after *when* (exclusive end convention)."""
    floored = floor_to_slot(when)
    return floored if when == floored else floored + timedelta(
        minutes=SLOT_MINUTES
    )


def session_from_slots(
    kind: str,
    start_slot,
    end_slot,
    day: date_type | None = None,
    now: datetime | None = None,
    *,
    miles: float | None = None,
    energy_kwh: float | None = None,
    miles_per_kwh: float | None = None,
    margin_percent: float | None = None,
) -> "EnergySession":
    """Build a session from half-hour slot indices.

    ``start_slot`` is inclusive and ``end_slot`` is exclusive, so selecting the
    last slot of the day gives ``end_slot == 48`` and an end at midnight.
    Validation messages are written for the person using the web form.
    """
    now = now or datetime.now()
    day = day or now.date()

    if kind not in SESSION_LABELS:
        raise ValueError("Choose a session type")

    try:
        first = int(start_slot)
        last = int(end_slot)
    except (TypeError, ValueError):
        raise ValueError("Select one or more half-hour slots") from None

    if not (0 <= first < last <= SLOTS_PER_DAY):
        raise ValueError("Selected slots are out of range")

    midnight = datetime.combine(day, time())
    start = midnight + timedelta(minutes=SLOT_MINUTES * first)
    end = midnight + timedelta(minutes=SLOT_MINUTES * last)
    if end <= now:
        raise ValueError("That window has already ended")
    return EnergySession(
        kind,
        start,
        end,
        miles=miles,
        energy_kwh=energy_kwh,
        miles_per_kwh=miles_per_kwh,
        margin_percent=margin_percent,
    )


def session_from_payload(data: dict, now: datetime | None = None) -> "EnergySession":
    """Validate an API payload into a snapped session.

    Slots are indices into the selected day's 48 half-hours.  ``end_slot`` is
    exclusive, so selecting the last slot of the day gives 48 and ends at
    midnight.  EV Away payloads may also carry ``miles`` or ``energy_kwh``;
    the configured consumption and safety margin are applied here.
    """
    day = None
    if data.get("day"):
        try:
            day = date_type.fromisoformat(str(data["day"]))
        except ValueError:
            raise ValueError("Invalid session day") from None
    kind = data.get("kind")
    if not isinstance(kind, str) or not kind:
        raise ValueError("Choose a session type")
    away = kind == EV_AWAY
    energy_kwh = data.get("energy_kwh") if away else None
    has_direct_energy = energy_kwh not in (None, "")
    return session_from_slots(
        kind,
        data.get("start_slot"),
        data.get("end_slot"),
        day=day,
        now=now,
        miles=data.get("miles") if away else None,
        energy_kwh=energy_kwh,
        miles_per_kwh=(
            config.EV_MILES_PER_KWH
            if away and not has_direct_energy
            else None
        ),
        margin_percent=config.EV_AWAY_MARGIN_PERCENT if away else None,
    )


@dataclass
class EnergySession:
    """A supplier-requested or EV-availability window, snapped to slots."""

    kind: str
    start: datetime
    end: datetime
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    #: True when the automatic OCPP scheduler created this window.
    auto: bool = False
    #: EV Away only: distance entered for the trip.
    miles: float | None = None
    #: EV Away only: canonical trip energy before the safety margin.  Stored
    #: so a later change to the configured mi/kWh does not rewrite the trip.
    energy_kwh: float | None = None
    #: EV Away only: the conversion used when the energy was calculated.
    miles_per_kwh: float | None = None
    #: EV Away only: safety margin applied on top of ``energy_kwh``.
    margin_percent: float | None = None

    def __post_init__(self) -> None:
        if self.kind not in SESSION_LABELS:
            raise ValueError(f"Unknown session kind: {self.kind!r}")
        if isinstance(self.start, str):
            self.start = datetime.fromisoformat(self.start)
        if isinstance(self.end, str):
            self.end = datetime.fromisoformat(self.end)
        self.start = floor_to_slot(self.start)
        self.end = ceil_to_slot(self.end)
        if self.end == self.start:
            raise ValueError("A session must cover at least one slot")
        if self.end < self.start:
            # An end clock-time earlier than the start means the window runs
            # past midnight, matching how the scheduler reads overnight
            # windows.
            self.end += timedelta(days=1)
        self._normalise_away_estimate()

    def _normalise_away_estimate(self) -> None:
        """Validate and canonicalise the EV Away energy estimate."""
        if self.kind != EV_AWAY:
            self.miles = None
            self.energy_kwh = None
            self.miles_per_kwh = None
            self.margin_percent = None
            return

        self.miles = _optional_positive(self.miles, "Expected miles")
        self.energy_kwh = _optional_positive(
            self.energy_kwh, "Expected energy"
        )
        self.miles_per_kwh = _optional_positive(
            self.miles_per_kwh, "Miles per kWh"
        )
        self.margin_percent = _optional_percent(
            self.margin_percent, "Safety margin"
        )

        if self.energy_kwh is None and self.miles is not None:
            if self.miles_per_kwh is None:
                raise ValueError(
                    "Set the EV consumption in miles per kWh before adding "
                    "an EV Away distance"
                )
            self.energy_kwh = self.miles / self.miles_per_kwh
        elif (
            self.energy_kwh is not None
            and self.miles is not None
            and self.miles_per_kwh is None
            and self.energy_kwh > 0
        ):
            self.miles_per_kwh = self.miles / self.energy_kwh

        if self.energy_kwh is None:
            self.margin_percent = None
        elif self.margin_percent is None:
            self.margin_percent = 0.0

    @property
    def label(self) -> str:
        return SESSION_LABELS[self.kind]

    @property
    def planned_energy_kwh(self) -> float | None:
        """Trip energy including the safety margin, or ``None``."""
        if self.energy_kwh is None:
            return None
        margin = max(0.0, float(self.margin_percent or 0.0))
        return self.energy_kwh * (1.0 + margin / 100.0)

    @property
    def slot_count(self) -> int:
        """Number of half-hour slots covered by the window."""
        return max(
            1,
            int(
                round(
                    (self.end - self.start).total_seconds()
                    / (SLOT_MINUTES * 60)
                )
            ),
        )

    def soc_loss_percent(self, capacity_kwh: float) -> float:
        """Estimated SoC loss over the whole trip, in percentage points."""
        planned = self.planned_energy_kwh
        if planned is None or capacity_kwh <= 0:
            return 0.0
        return min(100.0, planned / float(capacity_kwh) * 100.0)

    def slot_soc_loss_percent(self, capacity_kwh: float) -> float:
        """Estimated SoC loss attributed to each half-hour away slot."""
        return self.soc_loss_percent(capacity_kwh) / self.slot_count

    def covers(self, when: datetime) -> bool:
        return self.enabled and self.start <= when < self.end

    def slot_indices(self, day: date_type) -> list[int]:
        """Half-hour slots of *day* covered by this session."""
        midnight = datetime.combine(day, time())
        return [
            slot
            for slot in range(SLOTS_PER_DAY)
            if self.covers(midnight + timedelta(minutes=SLOT_MINUTES * slot))
        ]

    def overlaps(self, other: "EnergySession") -> bool:
        return self.start < other.end and other.start < self.end

    def to_dict(self) -> dict:
        data = {
            "id": self.id,
            "kind": self.kind,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "enabled": self.enabled,
            "auto": self.auto,
        }
        for key in ("miles", "energy_kwh", "miles_per_kwh", "margin_percent"):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "EnergySession":
        return cls(
            kind=data["kind"],
            start=data["start"],
            end=data["end"],
            enabled=data.get("enabled", True),
            id=data.get("id") or uuid.uuid4().hex[:12],
            auto=bool(data.get("auto", False)),
            miles=data.get("miles"),
            energy_kwh=data.get("energy_kwh"),
            miles_per_kwh=data.get("miles_per_kwh"),
            margin_percent=data.get("margin_percent"),
        )


class SessionStore:
    """Thread-safe, file-backed collection of energy sessions."""

    def __init__(self, path=None) -> None:
        self.path = path or config.SESSIONS_FILE
        self._lock = threading.Lock()
        self.sessions: list[EnergySession] = []
        self._load()

    # -- queries ---------------------------------------------------------

    def active(self, when: datetime) -> EnergySession | None:
        """The enabled session covering *when*, if any."""
        for session in self.sessions:
            if session.covers(when):
                return session
        return None

    def control_session(self, when: datetime) -> EnergySession | None:
        """The enabled control session covering *when*, if any.

        Supplier price windows and EV-availability windows are not control
        sessions: they change prices or the plan, not who owns the Wallbox.
        """
        session = self.active(when)
        if session is not None and session.kind in CONTROL_SESSION_KINDS:
            return session
        return None

    def upcoming(self, when: datetime) -> list[EnergySession]:
        """Sessions that have not finished yet, earliest first."""
        return sorted(
            (session for session in self.sessions if session.end > when),
            key=lambda session: session.start,
        )

    def slots_for_kind(self, day: date_type, kind: str) -> set[int]:
        """Slots of *day* covered by enabled sessions of *kind*."""
        slots: set[int] = set()
        for session in self.sessions:
            if session.kind == kind and session.enabled:
                slots.update(session.slot_indices(day))
        return slots

    def free_import_slots(self, day: date_type) -> set[int]:
        """Slots of *day* whose import price is zero."""
        return self.slots_for_kind(day, FREE_IMPORT)

    def away_slots(self, day: date_type) -> set[int]:
        """Slots of *day* during which the EV is planned to be away."""
        return self.slots_for_kind(day, EV_AWAY)

    def away_session_for_interval(
        self, start: datetime, end: datetime
    ) -> "EnergySession | None":
        """The enabled EV Away window overlapping ``[start, end)``."""
        for session in self.sessions:
            if (
                session.kind == EV_AWAY
                and session.enabled
                and session.start < end
                and start < session.end
            ):
                return session
        return None

    def away_estimate_for_interval(
        self, start: datetime, end: datetime
    ) -> dict:
        """Session metadata to attach to a reconnect event, for learning."""
        session = self.away_session_for_interval(start, end)
        if session is None:
            return {}
        return {
            "away_session_id": session.id,
            "away_miles": session.miles,
            "away_miles_per_kwh": session.miles_per_kwh,
            "away_energy_kwh": session.energy_kwh,
            "away_planned_energy_kwh": session.planned_energy_kwh,
            "away_margin_percent": session.margin_percent,
        }

    def is_free_import(self, when: datetime) -> bool:
        session = self.active(when)
        return session is not None and session.kind == FREE_IMPORT

    # -- mutation --------------------------------------------------------

    def end_away_on_return(self, when: datetime) -> EnergySession | None:
        """End the EV Away window covering *when* at the current slot start.

        The session's window is inclusive, so the likely return in its last
        slot is covered by design.  Once the car is confirmed back, the
        remaining away estimate must stop: trimming to the start of the
        current slot makes that slot (and every later one) plan as connected.
        A return during the first slot leaves nothing to plan away, so the
        session is removed.
        """
        session = self.away_session_for_interval(
            when, when + timedelta(seconds=1)
        )
        if session is None:
            session = self.away_session_for_interval(
                when - timedelta(seconds=1), when
            )
        if session is None:
            return None
        slot_start = floor_to_slot(when)
        if slot_start >= session.end:
            return None
        with self._lock:
            if slot_start <= session.start:
                if session in self.sessions:
                    self.sessions.remove(session)
            else:
                session.end = slot_start
            self._save()
        return session

    def add(self, session: EnergySession) -> EnergySession:
        with self._lock:
            for existing in self.sessions:
                if existing.overlaps(session):
                    raise ValueError(
                        f"{session.label} overlaps the existing "
                        f"{existing.label} at "
                        f"{existing.start:%Y-%m-%d %H:%M}"
                    )
            self.sessions.append(session)
            self.sessions.sort(key=lambda item: item.start)
            self._save()
        return session

    def remove(self, session_id: str) -> bool:
        with self._lock:
            for session in self.sessions:
                if session.id == session_id:
                    self.sessions.remove(session)
                    self._save()
                    return True
        return False

    def set_enabled(self, session_id: str, enabled: bool) -> bool:
        with self._lock:
            for session in self.sessions:
                if session.id == session_id:
                    session.enabled = bool(enabled)
                    self._save()
                    return True
        return False

    def clear(self) -> None:
        with self._lock:
            self.sessions = []
            self._save()

    # -- persistence -----------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            self.sessions = [
                EnergySession.from_dict(item) for item in data
            ]
            self.sessions.sort(key=lambda session: session.start)
        except (json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
            error(f"Error loading energy sessions: {exc}")
            self.sessions = []

    def _save(self) -> None:
        """Write the sessions out (call with the lock held)."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(
                    [session.to_dict() for session in self.sessions],
                    indent=2,
                )
            )
        except OSError as exc:
            error(f"Error saving energy sessions: {exc}")


#: Shared instance used by both the web app and the tariff manager.
session_store = SessionStore()
