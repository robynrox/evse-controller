"""Randomised OCPP switch windows."""

from datetime import datetime, timedelta
import random

import pytest

from evse_controller.ocpp_timing import idle_run_key, switch_window


START = datetime(2026, 11, 25, 12, 0)
END = START + timedelta(minutes=30)


def test_switch_window_without_randomisation_uses_the_boundaries():
    window = switch_window(START, END, randomise=False)

    assert window.switch_in == START
    assert window.switch_out == END


def test_switch_window_respects_the_delay_ranges():
    window = switch_window(START, END, rng=random.Random(7))

    assert START <= window.switch_in <= START + timedelta(seconds=120)
    assert END - timedelta(seconds=180) <= window.switch_out <= END
    assert window.switch_in < window.switch_out


def test_switch_window_clamps_a_very_short_window():
    window = switch_window(
        START,
        START + timedelta(seconds=30),
        rng=random.Random(1),
    )

    assert window.switch_out == START + timedelta(seconds=30)
    assert window.switch_in <= window.switch_out


def test_switch_window_rejects_an_empty_window():
    with pytest.raises(ValueError):
        switch_window(START, START)


def test_a_slot_rebuilt_idle_window_keeps_the_same_run_key():
    end = datetime(2026, 12, 3, 23, 30)

    first = (datetime(2026, 12, 3, 19, 30), end)
    rebuilt = (datetime(2026, 12, 3, 20, 0), end)
    later = (datetime(2026, 12, 3, 21, 0), end)

    assert idle_run_key(first) == idle_run_key(rebuilt)
    assert idle_run_key(rebuilt) == idle_run_key(later)
    assert idle_run_key((first[0], datetime(2026, 12, 3, 22, 0))) != (
        idle_run_key(first)
    )


def test_a_slot_rebuilt_idle_window_continues_the_active_run():
    old_start = datetime(2026, 12, 3, 19, 30)
    end = datetime(2026, 12, 3, 23, 30)
    previous = switch_window(
        old_start, end, rng=random.Random(4)
    )
    rebuilt = switch_window(
        datetime(2026, 12, 3, 20, 0), end, rng=random.Random(9)
    )
    now = datetime(2026, 12, 3, 20, 0, 6)

    assert previous.active(now)
    assert not rebuilt.active(now)
    assert previous.continues_into(rebuilt, now)


def test_a_window_that_has_switched_out_does_not_continue():
    start = datetime(2026, 12, 3, 19, 30)
    end = datetime(2026, 12, 3, 23, 30)
    previous = switch_window(start, end, rng=random.Random(4))
    rebuilt = switch_window(start, end, rng=random.Random(9))

    after_switch_out = previous.switch_out + timedelta(seconds=1)

    assert not previous.active(after_switch_out)
    assert not previous.continues_into(rebuilt, after_switch_out)
