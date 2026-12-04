"""Randomised OCPP switch-in and switch-out times for idle windows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import random
from typing import Optional, Sequence, Tuple


@dataclass(frozen=True)
class OcppSwitchWindow:
    start: datetime
    end: datetime
    switch_in: datetime
    switch_out: datetime

    def active(self, when: datetime) -> bool:
        return self.switch_in <= when < self.switch_out

    def continues_into(
        self, other: "OcppSwitchWindow", when: datetime
    ) -> bool:
        """Whether *other* is a later view of this active idle run.

        The tariff rebuilds the idle-run window at each slot boundary, and
        its start advances with the slot.  That changes the window key even
        though the plan is still one continuous idle run.  Treating the new
        window's randomised switch-in as a fresh handoff would switch OCPP
        off and immediately back on at every boundary.
        """
        return (
            self.active(when)
            and other.start <= when < other.switch_out
        )


def idle_run_key(window: Tuple[datetime, datetime]) -> datetime:
    """Stable identity for a contiguous idle run.

    The tariff's window start advances with the current slot because a new
    plan only contains the remaining horizon.  The end is the part that
    identifies the run, so keying on it avoids treating every slot boundary
    as a fresh OCPP handoff.
    """
    return window[1]


def switch_window(
    start: datetime,
    end: datetime,
    *,
    randomise: bool = True,
    switch_in_seconds: Sequence[float] = (0.0, 120.0),
    switch_out_seconds: Sequence[float] = (60.0, 180.0),
    rng: Optional[random.Random] = None,
) -> OcppSwitchWindow:
    """Return start/end plus the randomised in and out instants.

    Both delays are independent.  A very short window is clamped so the
    switch-out instant never comes before the switch-in instant.
    """
    if end <= start:
        raise ValueError("an OCPP window must end after it starts")
    if not randomise:
        return OcppSwitchWindow(start, end, start, end)

    generator = rng or random.Random()
    in_low, in_high = (float(value) for value in switch_in_seconds)
    out_low, out_high = (float(value) for value in switch_out_seconds)
    in_delay = generator.uniform(min(in_low, in_high), max(in_low, in_high))
    out_lead = generator.uniform(min(out_low, out_high), max(out_low, out_high))
    switch_in = start + timedelta(seconds=in_delay)
    switch_out = end - timedelta(seconds=out_lead)
    if switch_in >= end:
        switch_in = start
    if switch_out <= switch_in:
        switch_out = end
    return OcppSwitchWindow(start, end, switch_in, switch_out)
