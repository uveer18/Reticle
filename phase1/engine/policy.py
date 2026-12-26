"""Numerical limits and tunables for Phase 1.

The first block restates limits fixed by ``docs/architecture/requirements.md``
and the diagrams; ``Policy.__post_init__`` refuses values that would loosen
them. The second block holds tunables that the specification leaves open; each
is documented in ``docs/architecture/phase1-implementation-notes.md``.
"""

from __future__ import annotations

from dataclasses import dataclass

# Fixed by the specification.
MAX_SHUTTER_ATTEMPTS = 3            # 1.3.3, diagram 05
MAX_FRAME_REQUESTS = 20             # 1.3.3, diagram 05
READY_TIMEOUT_S = 60.0              # 1.1.7, diagram 01
READINESS_FRESHNESS_S = 0.5         # diagram 01 ("500 ms default")
RECOVERY_MAX_ATTEMPTS = 3           # 1.3.2, diagram 03
RECOVERY_WINDOW_S = 60.0            # 1.3.2, diagram 03
IMMEDIATE_QUEUE_LIMIT = 5           # 1.2.3
INTERVAL_PENDING_LIMIT = 1          # 1.2.4
MAX_SESSION_FRAMES = 9999           # 1.4.1


@dataclass(frozen=True)
class Policy:
    # --- specification limits (may be tightened, never loosened)
    max_shutter_attempts: int = MAX_SHUTTER_ATTEMPTS
    max_frame_requests: int = MAX_FRAME_REQUESTS
    ready_timeout_s: float = READY_TIMEOUT_S
    readiness_freshness_s: float = READINESS_FRESHNESS_S
    recovery_max_attempts: int = RECOVERY_MAX_ATTEMPTS
    recovery_window_s: float = RECOVERY_WINDOW_S
    immediate_queue_limit: int = IMMEDIATE_QUEUE_LIMIT

    # --- tunables the specification leaves open
    # WAITING_READY: capped exponential backoff between readiness reads.
    ready_backoff_initial_s: float = 0.25
    ready_backoff_cap_s: float = 4.0
    # CAPTURING: exposure-aware deadline = base + factor * exposure. The factor
    # covers long-exposure noise reduction (a dark frame as long as the exposure).
    capture_base_timeout_s: float = 30.0
    capture_exposure_factor: float = 2.5
    # Exposure assumed when the shutter speed is unknown (BULB / unreadable);
    # 30 s is the slowest timed shutter the A7 II offers.
    unknown_exposure_s: float = 30.0
    # Upper bound on a single awaitTakePicture HTTP call.
    await_call_timeout_s: float = 60.0
    # Exposure-aware pacing when awaitTakePicture returns 40403 rapidly
    # (non-blocking) rather than parking on the camera.
    await_min_block_s: float = 0.5
    await_backoff_initial_s: float = 0.5
    await_backoff_cap_s: float = 8.0
    # Timeout for a single readiness (status) read.
    status_timeout_s: float = 10.0
    # Bounded settle window after startRecMode while the camera finishes
    # bringing up its full shooting API set (e.g. A7 II NotReady -> IDLE(29) -> IDLE(68)).
    rec_mode_settle_timeout_s: float = 4.0
    rec_mode_settle_interval_s: float = 0.4
    # Delay before recovery attempt 1, 2, 3 within one episode.
    recovery_attempt_delays_s: tuple[float, ...] = (0.0, 5.0, 15.0)
    # Maximum rediscovered candidates verified within one recovery attempt.
    recovery_max_candidates: int = 3
    # A dispatch later than its slot by more than this counts as late.
    schedule_late_tolerance_s: float = 0.5
    # Idle wait slice while immediate mode has no queued request.
    idle_wait_s: float = 1.0
    # Cap on failure records kept for the summary (older ones are counted, not kept).
    max_failure_records: int = 2000

    def __post_init__(self) -> None:
        limits = (
            ("max_shutter_attempts", self.max_shutter_attempts, MAX_SHUTTER_ATTEMPTS),
            ("max_frame_requests", self.max_frame_requests, MAX_FRAME_REQUESTS),
            ("ready_timeout_s", self.ready_timeout_s, READY_TIMEOUT_S),
            ("readiness_freshness_s", self.readiness_freshness_s, READINESS_FRESHNESS_S),
            ("recovery_max_attempts", self.recovery_max_attempts, RECOVERY_MAX_ATTEMPTS),
            ("recovery_window_s", self.recovery_window_s, RECOVERY_WINDOW_S),
            ("immediate_queue_limit", self.immediate_queue_limit, IMMEDIATE_QUEUE_LIMIT),
        )
        for name, value, ceiling in limits:
            if not 0 < value <= ceiling:
                raise ValueError(f"{name}={value} must be in (0, {ceiling}]")
        if not 0 < self.ready_backoff_initial_s <= self.ready_backoff_cap_s:
            raise ValueError("ready backoff must satisfy 0 < initial <= cap")
        if not 0 < self.await_backoff_initial_s <= self.await_backoff_cap_s:
            raise ValueError("await backoff must satisfy 0 < initial <= cap")
        if self.await_min_block_s < 0:
            raise ValueError("await_min_block_s must be non-negative")
        if not 0 < self.rec_mode_settle_interval_s <= self.rec_mode_settle_timeout_s:
            raise ValueError("rec_mode_settle must satisfy 0 < interval <= timeout")
        if len(self.recovery_attempt_delays_s) < self.recovery_max_attempts:
            raise ValueError("recovery_attempt_delays_s needs one delay per attempt")
        if any(delay < 0 for delay in self.recovery_attempt_delays_s):
            raise ValueError("recovery delays must be non-negative")

    def capture_deadline_s(self, exposure_s: float | None) -> float:
        """Exposure-aware bound on the whole CAPTURING state."""
        exposure = self.unknown_exposure_s if exposure_s is None else max(0.0, exposure_s)
        return self.capture_base_timeout_s + self.capture_exposure_factor * exposure

    def ready_backoff(self, poll_index: int) -> float:
        """Delay before WAITING_READY poll ``poll_index`` (0-based)."""
        return min(self.ready_backoff_cap_s, self.ready_backoff_initial_s * (2 ** min(poll_index, 32)))

    def await_40403_pace(
        self,
        streak: int,
        *,
        exposure_s: float | None,
        elapsed_s: float,
        remaining_deadline_s: float,
        remaining_api_requests: int,
    ) -> float:
        """Exposure-aware sleep after a rapid (non-blocking) 40403 awaitTakePicture.

        Prevents spin-exhausting the 20-call frame API budget before a long
        exposure or dark-frame noise reduction finishes, while reserving calls
        for post-ACK WAITING_READY polling.
        """
        if remaining_deadline_s <= 0:
            return 0.0
        backoff = min(self.await_backoff_cap_s, self.await_backoff_initial_s * (2 ** min(streak, 16)))
        # Reserve up to 2 API calls for post-ACK WAITING_READY when possible.
        usable_calls = max(1, remaining_api_requests - 2)
        if exposure_s is not None and exposure_s > 0 and elapsed_s < exposure_s:
            rem_exp = exposure_s - elapsed_s
            pace = min(rem_exp, max(backoff, rem_exp / 3.0))
            if usable_calls <= 4:
                pace = max(pace, remaining_deadline_s / usable_calls)
        else:
            pace = max(backoff, remaining_deadline_s / usable_calls)
        return min(pace, remaining_deadline_s)


DEFAULT_POLICY = Policy()
