"""Detect and report a stalled controller loop.

The control loop is a single thread.  If one call blocks forever (a lock held
by a thread that is itself stuck, an I/O call that never returns, or an
accidental unbounded loop), the process still looks healthy: the web server
keeps answering and the hardware threads keep polling, but no plan is
refreshed and every queued override is ignored until someone restarts it.

This module keeps that failure from being silent.  The loop calls
:meth:`ControlLoopWatchdog.beat` on every pass; a daemon thread dumps every
live thread's stack when the loop makes no progress for a configured time.
The stack dump goes to the normal logger, so it lands in the rotated log file
next to the control messages.
"""

from __future__ import annotations

from collections import deque
import sys
import threading
import time
import traceback
from typing import Callable, Mapping, Optional

#: How long the loop may make no progress before stacks are dumped.
STALL_SECONDS = 120.0
#: Repeat the dump while the stall persists, but not on every check.
STALL_REPEAT_SECONDS = 300.0
#: How often the watchdog checks the heartbeat.
CHECK_INTERVAL_SECONDS = 5.0
#: Warn when one named phase takes at least this long.
SLOW_PHASE_SECONDS = 5.0
#: Number of completed phase timings kept for the stall report.
PHASE_HISTORY = 24


def thread_stack_dump(
    frames: Optional[Mapping[int, object]] = None,
    names: Optional[Mapping[int, str]] = None,
) -> str:
    """Return a human-readable stack for every live thread."""
    if frames is None:
        frames = sys._current_frames()
    if names is None:
        names = {
            thread.ident: thread.name
            for thread in threading.enumerate()
            if thread.ident is not None
        }
    parts = []
    for ident, frame in frames.items():
        name = names.get(ident, f"thread-{ident}")
        parts.append(f"--- thread {name} ({ident}) ---")
        parts.append("".join(traceback.format_stack(frame)).rstrip())
    return "\n".join(parts)


class ControlLoopWatchdog(threading.Thread):
    """Daemon thread that reports a control loop which stops beating."""

    def __init__(
        self,
        *,
        stall_seconds: float = STALL_SECONDS,
        repeat_seconds: float = STALL_REPEAT_SECONDS,
        interval: float = CHECK_INTERVAL_SECONDS,
        slow_phase_seconds: float = SLOW_PHASE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        report: Optional[Callable[[str], None]] = None,
        slow_report: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(name="ControlLoopWatchdog", daemon=True)
        self.stall_seconds = max(1.0, float(stall_seconds))
        self.repeat_seconds = max(self.stall_seconds, float(repeat_seconds))
        self.interval = max(0.1, float(interval))
        self.slow_phase_seconds = max(0.0, float(slow_phase_seconds))
        self.clock = clock
        self.report = report or (lambda text: print(text, file=sys.stderr))
        self.slow_report = slow_report or self.report
        self._stop = threading.Event()
        self._last_beat = clock()
        self._last_report_at: Optional[float] = None
        self._phase_name: Optional[str] = None
        self._phase_started: Optional[float] = None
        self._phase_history: deque[
            tuple[str, float, float, float]
        ] = deque(maxlen=PHASE_HISTORY)
        self._context: dict[str, object] = {}
        self._lock = threading.Lock()

    # -- heartbeat and phase context ------------------------------------

    def beat(self) -> None:
        """Mark that the loop completed a pass."""
        with self._lock:
            self._last_beat = self.clock()
            self._last_report_at = None

    def stalled_for(self) -> float:
        """Seconds since the last heartbeat."""
        with self._lock:
            return max(0.0, self.clock() - self._last_beat)

    def set_phase(self, name: str) -> None:
        """Name the control-loop phase that is about to run.

        Ends the previous phase and records its duration for the next stall
        report.  The clock is monotonic; the log line supplies wall time.
        """
        now = self.clock()
        slow_text = None
        with self._lock:
            if (
                self._phase_name is not None
                and self._phase_started is not None
            ):
                duration = max(0.0, now - self._phase_started)
                self._phase_history.append(
                    (
                        self._phase_name,
                        self._phase_started,
                        now,
                        duration,
                    )
                )
                if duration >= self.slow_phase_seconds:
                    slow_text = (
                        "CONTROL LOOP SLOW PHASE: "
                        f"{self._phase_name} took {duration:.1f}s"
                    )
            self._phase_name = str(name)
            self._phase_started = now
        if slow_text is not None:
            self.slow_report(slow_text)

    def set_context(self, **values: object) -> None:
        """Attach current slot/SoC/state values to a future stall report."""
        with self._lock:
            self._context.update(
                {str(key): value for key, value in values.items()}
            )

    def _report_details(self, now: float) -> str:
        with self._lock:
            phase_name = self._phase_name
            phase_started = self._phase_started
            history = list(self._phase_history)[-8:]
            context = dict(self._context)
        lines = []
        if phase_name is not None and phase_started is not None:
            age = max(0.0, now - phase_started)
            lines.append(
                f"current phase: {phase_name} "
                f"(started {age:.1f}s ago)"
            )
        else:
            lines.append("current phase: not set")
        if history:
            lines.append("recent phases:")
            for name, _started, ended, duration in reversed(history):
                lines.append(
                    f"  {max(0.0, now - ended):.1f}s ago  "
                    f"{name}  {duration:.2f}s"
                )
        if context:
            lines.append(
                "context: "
                + ", ".join(
                    f"{key}={value}"
                    for key, value in sorted(context.items())
                )
            )
        return "\n".join(lines)

    # -- lifecycle -------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    def check(self) -> Optional[str]:
        """Return a stall report when one is due, else ``None``.

        Separate from :meth:`run` so the threshold and repeat behaviour can be
        tested without real sleeping.
        """
        stalled = self.stalled_for()
        if stalled < self.stall_seconds:
            with self._lock:
                self._last_report_at = None
            return None
        with self._lock:
            if (
                self._last_report_at is not None
                and stalled - self._last_report_at < self.repeat_seconds
            ):
                return None
            self._last_report_at = stalled
        details = self._report_details(self.clock())
        return (
            "CONTROL LOOP STALLED for "
            f"{stalled:.0f}s without a tick; "
            "thread stacks follow:\n"
            f"{details}\n"
            + thread_stack_dump()
        )

    def run(self) -> None:
        while not self._stop.wait(self.interval):
            text = self.check()
            if text:
                self.report(text)
