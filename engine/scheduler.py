"""Capture scheduler state machine (diagram 02-Reticle-Scheduler).

Responsibilities (requirements 1.2.1–1.2.7):
* Support ``INTERVAL`` and ``IMMEDIATE`` capture modes.
* Monotonic start-to-start interval deadlines without timing drift.
* Bounded queues: at most 1 pending request in interval mode, at most 5 in
  immediate mode (excluding any active capture).
* No catch-up bursts: missed interval slots advance to the next future slot.
* Rebase interval cadence after recovery while preserving remaining logical
  frame count.
* Suspend scheduling during recovery, user intervention, and termination.
"""

from __future__ import annotations

import enum
import math
from collections import deque
from dataclasses import dataclass

from .clock import Clock, MonotonicClock
from .policy import DEFAULT_POLICY, INTERVAL_PENDING_LIMIT, MAX_SESSION_FRAMES, Policy
from .state import SCHEDULER_TRANSITIONS, SchedulerState, StateMachine, Trace


class SchedulerMode(enum.Enum):
    INTERVAL = "INTERVAL"
    IMMEDIATE = "IMMEDIATE"


@dataclass(frozen=True)
class ScheduledSlot:
    """One dispatchable capture slot released by the scheduler."""

    scheduled_at: float
    dispatched_at: float
    late_by_s: float = 0.0
    skipped_slots: int = 0


class CaptureScheduler:
    """Interval and immediate scheduler implementing diagram 02."""

    def __init__(
        self,
        mode: SchedulerMode,
        *,
        target_count: int,
        interval_s: float | None = None,
        policy: Policy = DEFAULT_POLICY,
        clock: Clock | None = None,
        trace: Trace | None = None,
    ) -> None:
        if not (1 <= target_count <= MAX_SESSION_FRAMES):
            raise ValueError(f"target_count must be in [1, {MAX_SESSION_FRAMES}], got {target_count}")
        if mode is SchedulerMode.INTERVAL:
            if interval_s is None or interval_s <= 0:
                raise ValueError("interval mode requires interval_s > 0")
        self.mode = mode
        self.target_count = target_count
        self.interval_s = float(interval_s) if interval_s is not None else None
        self._policy = policy
        self._clock: Clock = clock or MonotonicClock()
        self._trace = trace
        self._sm = StateMachine(
            "scheduler",
            SchedulerState.INACTIVE,
            SCHEDULER_TRANSITIONS,
            trace=trace,
            now=self._clock.now,
            context={"mode": mode.value},
        )

        # Interval cadence state
        self._anchor_t: float | None = None
        self._next_due_t: float | None = None
        self._interval_pending_slot_t: float | None = None

        # Immediate queue (strictly bounded to policy.immediate_queue_limit = 5)
        self._immediate_queue: deque[float] = deque()

        # Accounting
        self._dispatched_count = 0
        self._finalized_count = 0
        self._missed_slots = 0
        self._late_dispatches = 0
        self._rejected_enqueues = 0
        self._rebased_count = 0

    @property
    def state(self) -> SchedulerState:
        return self._sm.state

    @property
    def is_active(self) -> bool:
        return self._sm.state is not SchedulerState.INACTIVE

    @property
    def pending_count(self) -> int:
        """Number of queued pending requests (excluding any active capture)."""
        if self.mode is SchedulerMode.INTERVAL:
            return 1 if self._interval_pending_slot_t is not None else 0
        return len(self._immediate_queue)

    @property
    def queue_limit(self) -> int:
        if self.mode is SchedulerMode.INTERVAL:
            return INTERVAL_PENDING_LIMIT
        return self._policy.immediate_queue_limit

    @property
    def next_due_at(self) -> float | None:
        return self._next_due_t

    @property
    def dispatched_count(self) -> int:
        return self._dispatched_count

    @property
    def finalized_count(self) -> int:
        return self._finalized_count

    @property
    def remaining_count(self) -> int:
        return max(0, self.target_count - self._finalized_count)

    @property
    def missed_slots(self) -> int:
        return self._missed_slots

    @property
    def late_dispatches(self) -> int:
        return self._late_dispatches

    @property
    def rejected_enqueues(self) -> int:
        return self._rejected_enqueues

    @property
    def rebased_count(self) -> int:
        return self._rebased_count

    def record_finalized(self) -> None:
        """Notify scheduler that one logical frame reached a terminal outcome."""
        self._finalized_count += 1
        if self._finalized_count >= self.target_count and self.is_active:
            self.stop("count complete")

    # ------------------------------------------------------------ lifecycle

    def start(self, *, now: float | None = None) -> None:
        """Enable scheduling from ``INACTIVE``."""
        if self._finalized_count >= self.target_count:
            return
        t = self._clock.now() if now is None else now
        if self.mode is SchedulerMode.INTERVAL:
            if self._anchor_t is None:
                self._anchor_t = t
                self._next_due_t = t
            self._sm.transition(
                SchedulerState.WAITING_DEADLINE,
                "start/resume interval mode",
                next_due=round(self._next_due_t or t, 6),
            )
        else:
            self._sm.transition(
                SchedulerState.WAITING_ENGINE,
                "start/resume immediate mode",
                queued=len(self._immediate_queue),
            )

    def suspend(self, reason: str = "suspended") -> None:
        """Suspend scheduling (recovery or user intervention); preserves counts."""
        if self._sm.state is not SchedulerState.INACTIVE:
            self._sm.transition(SchedulerState.INACTIVE, reason)

    def stop(self, reason: str = "stopped") -> None:
        """Close scheduling admission and clear pending unstarted slots."""
        self._interval_pending_slot_t = None
        self._immediate_queue.clear()
        if self._sm.state is not SchedulerState.INACTIVE:
            self._sm.transition(SchedulerState.INACTIVE, reason)

    def rebase(self, *, now: float | None = None, immediate_next: bool = False) -> None:
        """Rebase interval cadence after recovery without reproducing missed slots (req 1.2.6).

        Preserves remaining logical capture count.
        """
        if self.mode is not SchedulerMode.INTERVAL:
            return
        assert self.interval_s is not None
        t = self._clock.now() if now is None else now
        self._interval_pending_slot_t = None
        self._anchor_t = t
        self._next_due_t = t if immediate_next else t + self.interval_s
        self._rebased_count += 1
        if self._trace is not None:
            self._trace.event(
                "scheduler_rebased",
                t=round(t, 6),
                next_due=round(self._next_due_t, 6),
                remaining=self.remaining_count,
            )

    # ---------------------------------------------------------- immediate API

    def enqueue_immediate(self, *, now: float | None = None) -> bool:
        """Enqueue one immediate capture request, respecting the 5-item bound (req 1.2.3).

        Returns True if accepted, False if the queue is full or session target
        is already accounted for.
        """
        if self.mode is not SchedulerMode.IMMEDIATE:
            raise RuntimeError("enqueue_immediate is only valid in IMMEDIATE mode")
        if len(self._immediate_queue) >= self._policy.immediate_queue_limit:
            self._rejected_enqueues += 1
            return False
        if self._dispatched_count + len(self._immediate_queue) >= self.target_count:
            self._rejected_enqueues += 1
            return False
        t = self._clock.now() if now is None else now
        self._immediate_queue.append(t)
        return True

    # ------------------------------------------------------------- stepping

    def seconds_until_due(self, *, now: float | None = None) -> float | None:
        """Seconds until the next interval deadline, or 0.0 if due/immediate, or None if idle."""
        if not self.is_active:
            return None
        t = self._clock.now() if now is None else now
        if self.mode is SchedulerMode.INTERVAL:
            if self._sm.state is SchedulerState.WAITING_ENGINE:
                return 0.0
            if self._next_due_t is None:
                return 0.0
            return max(0.0, self._next_due_t - t)
        # IMMEDIATE mode
        return 0.0 if self._immediate_queue else None

    def poll_deadline(self, *, now: float | None = None) -> bool:
        """Advance ``WAITING_DEADLINE -> WAITING_ENGINE`` when the slot is due.

        Returns True if a pending request is ready to wait for the engine.
        """
        if self.mode is not SchedulerMode.INTERVAL or self._sm.state is not SchedulerState.WAITING_DEADLINE:
            return self._sm.state is SchedulerState.WAITING_ENGINE
        t = self._clock.now() if now is None else now
        assert self._next_due_t is not None
        if t < self._next_due_t:
            self._sm.transition(
                SchedulerState.WAITING_DEADLINE,
                "await deadline",
                remaining_s=round(self._next_due_t - t, 6),
            )
            return False
        # Slot is due: keep at most 1 pending request (req 1.2.4).
        self._interval_pending_slot_t = self._next_due_t
        self._sm.transition(
            SchedulerState.WAITING_ENGINE,
            "due",
            slot_t=round(self._interval_pending_slot_t, 6),
        )
        return True

    def try_dispatch(self, *, gate_open: bool, now: float | None = None) -> ScheduledSlot | None:
        """Attempt to dispatch one logical frame if work is pending and the gate is open.

        ``gate_open`` must be True only when: engine is IDLE with fresh readiness,
        session is RUNNING, recovery is INACTIVE, and no active capture is in flight.
        """
        if not self.is_active:
            return None
        if self._dispatched_count >= self.target_count or self._finalized_count >= self.target_count:
            self.stop("count complete")
            return None

        t = self._clock.now() if now is None else now

        if self.mode is SchedulerMode.INTERVAL:
            if self._sm.state is SchedulerState.WAITING_DEADLINE:
                if not self.poll_deadline(now=t):
                    return None
            if self._sm.state is not SchedulerState.WAITING_ENGINE:
                return None
            if not gate_open:
                self._sm.transition(SchedulerState.WAITING_ENGINE, "not ready / gate closed")
                return None

            slot_t = self._interval_pending_slot_t if self._interval_pending_slot_t is not None else t
            self._interval_pending_slot_t = None
            late_by = max(0.0, t - slot_t)
            if late_by > self._policy.schedule_late_tolerance_s:
                self._late_dispatches += 1

            self._sm.transition(
                SchedulerState.DISPATCH,
                "engine IDLE + fresh readiness; session running; recovery inactive",
                slot_t=round(slot_t, 6),
                late_by_s=round(late_by, 6),
            )
            self._dispatched_count += 1

            # Advance cadence to the next strictly-future slot; never catch-up burst (req 1.2.5).
            assert self.interval_s is not None and self._anchor_t is not None
            k = math.floor((t - self._anchor_t) / self.interval_s) + 1
            next_due = self._anchor_t + k * self.interval_s
            expected_next = slot_t + self.interval_s
            skipped = max(0, round((next_due - expected_next) / self.interval_s))
            self._missed_slots += skipped
            self._next_due_t = next_due

            self._sm.transition(
                SchedulerState.WAITING_DEADLINE,
                "interval: advance cadence; no catch-up burst",
                next_due=round(next_due, 6),
                skipped_slots=skipped,
            )
            return ScheduledSlot(
                scheduled_at=slot_t,
                dispatched_at=t,
                late_by_s=late_by,
                skipped_slots=skipped,
            )

        # IMMEDIATE mode
        if self._sm.state is not SchedulerState.WAITING_ENGINE:
            return None
        if not self._immediate_queue or not gate_open:
            self._sm.transition(
                SchedulerState.WAITING_ENGINE,
                "not ready / gate closed" if not gate_open else "no queued frame",
            )
            return None

        enqueued_t = self._immediate_queue.popleft()
        self._sm.transition(
            SchedulerState.DISPATCH,
            "engine IDLE + fresh readiness; session running; recovery inactive",
            remaining_queue=len(self._immediate_queue),
        )
        self._dispatched_count += 1
        self._sm.transition(
            SchedulerState.WAITING_ENGINE,
            "immediate: next queued frame",
            remaining_queue=len(self._immediate_queue),
        )
        return ScheduledSlot(
            scheduled_at=enqueued_t,
            dispatched_at=t,
            late_by_s=max(0.0, t - enqueued_t),
            skipped_slots=0,
        )
