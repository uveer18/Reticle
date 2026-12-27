"""Logical frame lifecycle and per-frame retry/request budgets.

Implements diagram ``05-Reticle-Frame-Lifecycle`` and requirements 1.3.3–1.3.6
and 1.4.2–1.4.6:

* Unique logical frame identifier preserved across all retries.
* States: ``PENDING`` -> ``ACKNOWLEDGED`` | ``FAILED`` | ``AMBIGUOUS`` (plus
  the ``PENDING -> PENDING`` self-loop on definitive retryable rejection).
* Strict, non-resettable budgets: at most ``max_shutter_attempts`` (3) shutter
  triggers and ``max_frame_requests`` (20) cumulative API requests.
* Finalized exactly once. A post-acknowledgement readiness failure records a
  diagnostic note without ever invalidating ``ACKNOWLEDGED``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .policy import DEFAULT_POLICY, Policy
from .state import FRAME_TRANSITIONS, FrameState, StateMachine, Trace


class FrameBudgetExhausted(RuntimeError):
    """Raised when a caller attempts to exceed a frame's shutter or API budget."""


@dataclass
class LogicalFrame:
    """One logical capture request tracked from dispatch to terminal outcome."""

    frame_id: str
    sequence: int
    policy: Policy = DEFAULT_POLICY
    trace: Trace | None = None
    now: Callable[[], float] | None = None
    scheduled_at: float | None = None
    dispatched_at: float | None = None

    shutter_attempts: int = 0
    api_requests: int = 0
    retries: int = 0
    postview_urls: list[str] = field(default_factory=list)
    outcome_reason: str | None = None
    finalized_at: float | None = None
    readiness_fault_after_ack: str | None = None

    def __post_init__(self) -> None:
        if not self.frame_id:
            raise ValueError("frame_id must be non-empty")
        if self.sequence <= 0:
            raise ValueError("sequence must be >= 1")
        self._sm = StateMachine(
            "frame",
            FrameState.PENDING,
            FRAME_TRANSITIONS,
            trace=self.trace,
            now=self.now,
            context={"frame_id": self.frame_id, "sequence": self.sequence},
        )
        self.created_at: float | None = self.now() if self.now is not None else None

    @property
    def state(self) -> FrameState:
        return self._sm.state

    @property
    def is_finalized(self) -> bool:
        return self._sm.is_final

    @property
    def remaining_shutter_attempts(self) -> int:
        return max(0, self.policy.max_shutter_attempts - self.shutter_attempts)

    @property
    def remaining_api_requests(self) -> int:
        return max(0, self.policy.max_frame_requests - self.api_requests)

    @property
    def can_make_api_request(self) -> bool:
        return self.api_requests < self.policy.max_frame_requests

    @property
    def can_attempt_shutter(self) -> bool:
        """True only while PENDING and both budgets permit another shutter call."""
        return (
            self.state is FrameState.PENDING
            and self.shutter_attempts < self.policy.max_shutter_attempts
            and self.api_requests < self.policy.max_frame_requests
        )

    def consume_api_request(self, method: str = "") -> int:
        """Charge one API request against the cumulative frame budget.

        Allowed even after ``ACKNOWLEDGED`` so ``WAITING_READY`` polling remains
        bounded by the 20-request frame cap without altering the outcome.
        """
        if self.api_requests >= self.policy.max_frame_requests:
            raise FrameBudgetExhausted(
                f"{self.frame_id}: API request budget exhausted "
                f"({self.api_requests}/{self.policy.max_frame_requests})"
                + (f" before {method}" if method else "")
            )
        self.api_requests += 1
        return self.api_requests

    def consume_shutter_attempt(self) -> int:
        """Charge one shutter attempt (and its API request) against frame budgets.

        Refused once finalized (prevents retriggering AMBIGUOUS/ACKNOWLEDGED/FAILED)
        or when either budget is exhausted.
        """
        if self.state is not FrameState.PENDING:
            raise FrameBudgetExhausted(
                f"{self.frame_id}: cannot trigger shutter in terminal state {self.state.value}"
            )
        if self.shutter_attempts >= self.policy.max_shutter_attempts:
            raise FrameBudgetExhausted(
                f"{self.frame_id}: shutter attempt budget exhausted "
                f"({self.shutter_attempts}/{self.policy.max_shutter_attempts})"
            )
        if self.api_requests >= self.policy.max_frame_requests:
            raise FrameBudgetExhausted(
                f"{self.frame_id}: API request budget exhausted "
                f"({self.api_requests}/{self.policy.max_frame_requests})"
            )
        self.shutter_attempts += 1
        self.api_requests += 1
        return self.shutter_attempts

    def record_retry(self, reason: str) -> None:
        """Record a definitive retryable rejection (PENDING -> PENDING).

        Caller must verify ``can_attempt_shutter`` before retrying; this enforces
        both budgets and preserves the original logical frame identifier.
        """
        if not self.can_attempt_shutter:
            raise FrameBudgetExhausted(
                f"{self.frame_id}: cannot retry (state={self.state.value}, "
                f"shutter={self.shutter_attempts}/{self.policy.max_shutter_attempts}, "
                f"api={self.api_requests}/{self.policy.max_frame_requests})"
            )
        self.retries += 1
        self._sm.transition(
            FrameState.PENDING,
            reason,
            retry=self.retries,
            shutter_attempts=self.shutter_attempts,
            api_requests=self.api_requests,
        )

    def acknowledge(self, reason: str = "capture acknowledged", *, postview_urls: list[str] | None = None) -> None:
        """Finalize as ACKNOWLEDGED. Cannot be undone by later readiness faults."""
        if postview_urls:
            self.postview_urls = list(postview_urls)
        self.outcome_reason = reason
        self.finalized_at = self.now() if self.now is not None else None
        self._sm.transition(
            FrameState.ACKNOWLEDGED,
            reason,
            shutter_attempts=self.shutter_attempts,
            api_requests=self.api_requests,
            postview_count=len(self.postview_urls),
        )

    def fail(self, reason: str) -> None:
        """Finalize as FAILED (definitively not captured or budget exhausted)."""
        self.outcome_reason = reason
        self.finalized_at = self.now() if self.now is not None else None
        self._sm.transition(
            FrameState.FAILED,
            reason,
            shutter_attempts=self.shutter_attempts,
            api_requests=self.api_requests,
        )

    def mark_ambiguous(self, reason: str) -> None:
        """Finalize as AMBIGUOUS (shutter outcome cannot be established; never retrigger)."""
        self.outcome_reason = reason
        self.finalized_at = self.now() if self.now is not None else None
        self._sm.transition(
            FrameState.AMBIGUOUS,
            reason,
            shutter_attempts=self.shutter_attempts,
            api_requests=self.api_requests,
        )

    def note_post_ack_readiness_fault(self, reason: str) -> None:
        """Record a WAITING_READY fault after ACK without altering the ACK outcome."""
        if self.state is not FrameState.ACKNOWLEDGED:
            raise RuntimeError(
                f"{self.frame_id}: post-ack readiness fault only valid in ACKNOWLEDGED, got {self.state.value}"
            )
        self.readiness_fault_after_ack = reason

    def as_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "sequence": self.sequence,
            "state": self.state.value,
            "shutter_attempts": self.shutter_attempts,
            "api_requests": self.api_requests,
            "retries": self.retries,
            "postview_urls": list(self.postview_urls),
            "outcome_reason": self.outcome_reason,
            "readiness_fault_after_ack": self.readiness_fault_after_ack,
            "created_at": self.created_at,
            "scheduled_at": self.scheduled_at,
            "dispatched_at": self.dispatched_at,
            "finalized_at": self.finalized_at,
        }


class FrameAllocator:
    """Issues unique, monotonic logical frame identifiers within a session."""

    def __init__(
        self,
        *,
        policy: Policy = DEFAULT_POLICY,
        trace: Trace | None = None,
        now: Callable[[], float] | None = None,
        prefix: str = "F",
    ) -> None:
        self._policy = policy
        self._trace = trace
        self._now = now
        self._prefix = prefix
        self._next_seq = 0

    @property
    def issued(self) -> int:
        return self._next_seq

    def allocate(self, *, scheduled_at: float | None = None) -> LogicalFrame:
        self._next_seq += 1
        frame_id = f"{self._prefix}{self._next_seq:04d}"
        return LogicalFrame(
            frame_id=frame_id,
            sequence=self._next_seq,
            policy=self._policy,
            trace=self._trace,
            now=self._now,
            scheduled_at=scheduled_at,
        )
