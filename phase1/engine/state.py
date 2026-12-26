"""Explicit state machines for Reticle Phase 1.

Every state machine in ``docs/architecture/01..05`` is declared here as an enum
plus a transition table copied from its diagram. A transition that is not in the
table raises ``IllegalTransition``: an undeclared transition is a bug, never a
recoverable runtime condition.

Self-loops are declared only where the diagram draws one (for example the
capture engine's "Refresh stale readiness" on IDLE). They are traced like any
other transition so the evidence log shows each refresh, backoff and retry.
"""

from __future__ import annotations

import enum
from collections import deque
from typing import Any, Callable, Generic, Mapping, Protocol, TypeVar


class Trace(Protocol):
    """Anything with ``event(kind, **fields)``; ``phase0.reticle0.recorder.Recorder`` qualifies."""

    def event(self, kind: str, **fields: Any) -> None: ...


class NullTrace:
    def event(self, kind: str, **fields: Any) -> None:
        return None


class MemoryTrace:
    """In-memory trace for tests and summaries. ``limit`` bounds memory if set."""

    def __init__(self, limit: int | None = None) -> None:
        self.records: deque[dict[str, Any]] = deque(maxlen=limit)

    def event(self, kind: str, **fields: Any) -> None:
        self.records.append({"kind": kind, **fields})

    def transitions(self, machine: str | None = None) -> list[tuple[str, str, str]]:
        """``(src, dst, reason)`` for every traced transition of ``machine``."""
        return [
            (r["src"], r["dst"], r["reason"])
            for r in self.records
            if r["kind"] == "transition" and (machine is None or r["machine"] == machine)
        ]


# --------------------------------------------------------------------- states


class EngineState(enum.Enum):
    """01 / Capture engine."""

    UNKNOWN = "UNKNOWN"
    IDLE = "IDLE"
    CAPTURING = "CAPTURING"
    WAITING_READY = "WAITING_READY"


class SchedulerState(enum.Enum):
    """02 / Capture scheduler."""

    INACTIVE = "INACTIVE"
    WAITING_DEADLINE = "WAITING_DEADLINE"
    WAITING_ENGINE = "WAITING_ENGINE"
    DISPATCH = "DISPATCH"


class RecoveryState(enum.Enum):
    """03 / Recovery manager."""

    INACTIVE = "INACTIVE"
    RECOVERING = "RECOVERING"
    AWAITING_USER = "AWAITING_USER"
    TERMINATED = "TERMINATED"


class SessionState(enum.Enum):
    """04 / Session lifecycle."""

    INITIALIZING = "INITIALIZING"
    RUNNING = "RUNNING"
    SUSPENDED = "SUSPENDED"
    COMPLETED = "COMPLETED"
    TERMINATED = "TERMINATED"


class FrameState(enum.Enum):
    """05 / Logical frame lifecycle."""

    PENDING = "PENDING"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    FAILED = "FAILED"
    AMBIGUOUS = "AMBIGUOUS"


# ---------------------------------------------------------- transition tables

_E = EngineState
ENGINE_TRANSITIONS: Mapping[EngineState, frozenset[EngineState]] = {
    _E.UNKNOWN: frozenset({_E.UNKNOWN, _E.IDLE}),  # recovery ongoing / readiness confirmed
    _E.IDLE: frozenset({_E.IDLE, _E.UNKNOWN, _E.CAPTURING}),  # refresh / lost / trigger
    _E.CAPTURING: frozenset({_E.CAPTURING, _E.WAITING_READY, _E.UNKNOWN}),
    _E.WAITING_READY: frozenset({_E.WAITING_READY, _E.IDLE, _E.UNKNOWN}),
}

_S = SchedulerState
SCHEDULER_TRANSITIONS: Mapping[SchedulerState, frozenset[SchedulerState]] = {
    _S.INACTIVE: frozenset({_S.WAITING_DEADLINE, _S.WAITING_ENGINE}),
    _S.WAITING_DEADLINE: frozenset({_S.WAITING_DEADLINE, _S.WAITING_ENGINE, _S.INACTIVE}),
    _S.WAITING_ENGINE: frozenset({_S.WAITING_ENGINE, _S.DISPATCH, _S.INACTIVE}),
    _S.DISPATCH: frozenset({_S.WAITING_DEADLINE, _S.WAITING_ENGINE, _S.INACTIVE}),
}

_R = RecoveryState
RECOVERY_TRANSITIONS: Mapping[RecoveryState, frozenset[RecoveryState]] = {
    _R.INACTIVE: frozenset({_R.RECOVERING, _R.AWAITING_USER, _R.TERMINATED}),
    _R.RECOVERING: frozenset({_R.RECOVERING, _R.INACTIVE, _R.AWAITING_USER, _R.TERMINATED}),
    _R.AWAITING_USER: frozenset({_R.RECOVERING, _R.TERMINATED}),
    _R.TERMINATED: frozenset(),
}

_X = SessionState
SESSION_TRANSITIONS: Mapping[SessionState, frozenset[SessionState]] = {
    _X.INITIALIZING: frozenset({_X.RUNNING, _X.SUSPENDED, _X.TERMINATED}),
    _X.RUNNING: frozenset({_X.RUNNING, _X.SUSPENDED, _X.COMPLETED, _X.TERMINATED}),
    _X.SUSPENDED: frozenset({_X.RUNNING, _X.TERMINATED}),
    _X.COMPLETED: frozenset(),
    _X.TERMINATED: frozenset(),
}

_F = FrameState
FRAME_TRANSITIONS: Mapping[FrameState, frozenset[FrameState]] = {
    _F.PENDING: frozenset({_F.PENDING, _F.ACKNOWLEDGED, _F.FAILED, _F.AMBIGUOUS}),
    _F.ACKNOWLEDGED: frozenset(),
    _F.FAILED: frozenset(),
    _F.AMBIGUOUS: frozenset(),
}


# ------------------------------------------------------------- state machine

S = TypeVar("S", bound=enum.Enum)


class IllegalTransition(RuntimeError):
    """An attempted transition that the behavioural model does not allow."""

    def __init__(self, machine: str, src: enum.Enum, dst: enum.Enum, reason: str) -> None:
        super().__init__(f"{machine}: illegal transition {src.value} -> {dst.value} ({reason})")
        self.machine = machine
        self.src = src
        self.dst = dst


class StateMachine(Generic[S]):
    """A current state guarded by a declared transition table."""

    def __init__(
        self,
        name: str,
        initial: S,
        table: Mapping[S, frozenset[S]],
        *,
        trace: Trace | None = None,
        now: Callable[[], float] | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        missing = set(type(initial)) - set(table)
        if missing:
            raise ValueError(f"{name}: transition table lacks states {sorted(s.value for s in missing)}")
        self.name = name
        self._state = initial
        self._table = table
        self._trace = trace or NullTrace()
        self._now = now
        self._context = dict(context or {})

    @property
    def state(self) -> S:
        return self._state

    @property
    def is_final(self) -> bool:
        return not self._table[self._state]

    def can(self, dst: S) -> bool:
        return dst in self._table[self._state]

    def transition(self, dst: S, reason: str, **fields: Any) -> None:
        src = self._state
        if dst not in self._table[src]:
            raise IllegalTransition(self.name, src, dst, reason)
        self._state = dst
        record: dict[str, Any] = {
            "machine": self.name,
            "src": src.value,
            "dst": dst.value,
            "reason": reason,
            **self._context,
            **fields,
        }
        if self._now is not None:
            record["t"] = round(self._now(), 6)
        self._trace.event("transition", **record)
