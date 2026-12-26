"""Shared deterministic test doubles for Phase 1."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Callable

PHASE1 = Path(__file__).resolve().parents[1]
PHASE0 = PHASE1.parent / "phase0"
for p in (PHASE1, PHASE0):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


class FakeClock:
    """Deterministic manual/auto-advancing monotonic clock for tests.

    ``sleep(seconds, wake)`` advances time by ``seconds`` immediately (unless
    ``wake`` is already set), optionally invoking ``on_sleep`` hooks so tests
    can inject asynchronous events (such as cancellation or queued frames)
    at exact virtual timestamps.
    """

    def __init__(
        self,
        start: float = 100.0,
        *,
        on_sleep: Callable[[float, float], None] | None = None,
    ) -> None:
        self._now = float(start)
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        if seconds < 0:
            raise ValueError("monotonic clock cannot move backwards")
        self._now += seconds
        return self._now

    def sleep(self, seconds: float, wake: threading.Event | None = None) -> None:
        if seconds <= 0:
            return
        if wake is not None and wake.is_set():
            return
        self.sleeps.append(seconds)
        self._now += seconds
        if self.on_sleep is not None:
            self.on_sleep(seconds, self._now)
