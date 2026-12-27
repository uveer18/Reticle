"""Time source for Phase 1.

All scheduling, deadlines and backoff read time through a ``Clock`` so tests
can substitute a manual clock and run deterministically. The production clock
is ``time.monotonic`` (requirement 1.2.2: no wall-clock drift).
"""

from __future__ import annotations

import threading
import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> float: ...

    def sleep(self, seconds: float, wake: threading.Event | None = None) -> None:
        """Sleep up to ``seconds``; return early once ``wake`` is set."""


class MonotonicClock:
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float, wake: threading.Event | None = None) -> None:
        if seconds <= 0:
            return
        if wake is None:
            time.sleep(seconds)
        else:
            wake.wait(seconds)
