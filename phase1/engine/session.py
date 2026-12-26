"""Session lifecycle orchestrator (diagrams 04 and 06).

Coordinates the five independent Phase 1 state machines:
* ``Session``         (04) - lifecycle, accounting, safe shutdown, summary
* ``CaptureScheduler``(02) - interval / immediate cadence and queue bounds
* ``CaptureEngine``   (01) - single-transaction capture and readiness polling
* ``RecoveryManager`` (03) - bounded recovery and user intervention
* ``LogicalFrame``    (05) - unique IDs, non-resettable budgets, single outcome

Requirements covered: 1.4.1–1.4.8, NFR 1–8.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .camera import CameraIdentity, CameraLink, RawConfigResult, RawValidationStatus
from .clock import Clock, MonotonicClock
from .engine import CaptureEngine
from .frame import FrameAllocator, LogicalFrame
from .policy import DEFAULT_POLICY, MAX_SESSION_FRAMES, Policy
from .recovery import RecoveryManager, RecoveryOutcome, UserDecision
from .scheduler import CaptureScheduler, SchedulerMode
from .state import (
    EngineState,
    FrameState,
    SESSION_TRANSITIONS,
    SessionState,
    StateMachine,
    Trace,
)


@dataclass(frozen=True)
class InterventionRequest:
    """Notification payload delivered to the user when execution is suspended."""

    phase: str  # "init" | "running"
    reason: str
    critical: bool
    finalized_frames: int
    target_frames: int
    active_frame_id: str | None = None


@dataclass(frozen=True)
class FailureRecord:
    """Bounded diagnostic entry recorded in the session summary."""

    frame_id: str | None
    kind: str
    reason: str
    t: float


@dataclass
class SessionSummary:
    """Final session report (requirement 1.4.8)."""

    final_state: SessionState
    mode: SchedulerMode
    target_frames: int
    interval_s: float | None
    simulated: bool
    endpoint: str | None
    identity: dict[str, Any] | None
    raw_validation: dict[str, Any] | None = None

    acknowledged: int = 0
    failed: int = 0
    ambiguous: int = 0
    total_retries: int = 0
    total_api_requests: int = 0
    max_api_requests_per_frame: int = 0
    post_ack_readiness_faults: int = 0

    recovery_episodes: int = 0
    recovery_attempts: int = 0
    successful_recoveries: int = 0
    user_interventions: int = 0

    missed_slots: int = 0
    late_dispatches: int = 0
    rebased_count: int = 0
    rejected_enqueues: int = 0

    elapsed_s: float = 0.0
    termination_reason: str | None = None
    failures_recorded: list[dict[str, Any]] = field(default_factory=list)
    failures_dropped: int = 0

    @property
    def finalized(self) -> int:
        return self.acknowledged + self.failed + self.ambiguous

    def as_dict(self) -> dict[str, Any]:
        return {
            "final_state": self.final_state.value,
            "mode": self.mode.value,
            "target_frames": self.target_frames,
            "finalized_frames": self.finalized,
            "interval_s": self.interval_s,
            "provenance": "simulated" if self.simulated else "hardware",
            "simulated": self.simulated,
            "endpoint": self.endpoint,
            "identity": self.identity,
            "raw_validation": self.raw_validation,
            "outcomes": {
                "acknowledged": self.acknowledged,
                "failed": self.failed,
                "ambiguous": self.ambiguous,
            },
            "retries": self.total_retries,
            "total_api_requests": self.total_api_requests,
            "max_api_requests_per_frame": self.max_api_requests_per_frame,
            "post_ack_readiness_faults": self.post_ack_readiness_faults,
            "recovery": {
                "episodes": self.recovery_episodes,
                "attempts": self.recovery_attempts,
                "successful": self.successful_recoveries,
                "user_interventions": self.user_interventions,
            },
            "scheduling": {
                "missed_slots": self.missed_slots,
                "late_dispatches": self.late_dispatches,
                "rebased_count": self.rebased_count,
                "rejected_enqueues": self.rejected_enqueues,
            },
            "elapsed_s": round(self.elapsed_s, 3),
            "termination_reason": self.termination_reason,
            "failures": self.failures_recorded,
            "failures_dropped": self.failures_dropped,
        }


InterventionHandler = Callable[[InterventionRequest], UserDecision]
TerminationNotifier = Callable[[SessionSummary], None]


def _default_intervention_handler(_req: InterventionRequest) -> UserDecision:
    return UserDecision.TERMINATE


class CaptureSession:
    """Orchestrates one bounded capture session of 1–9,999 logical frames."""

    def __init__(
        self,
        camera: CameraLink,
        *,
        target_frames: int,
        mode: SchedulerMode = SchedulerMode.INTERVAL,
        interval_s: float | None = None,
        auto_refill_immediate: bool = True,
        require_raw: bool = True,
        enforce_raw: bool = True,
        raw_confirmed_on_camera: bool = False,
        policy: Policy = DEFAULT_POLICY,
        clock: Clock | None = None,
        trace: Trace | None = None,
        intervention_handler: InterventionHandler | None = None,
        on_abnormal_termination: TerminationNotifier | None = None,
        on_frame_finalized: Callable[[LogicalFrame], None] | None = None,
        on_frame_completed: Callable[[LogicalFrame], None] | None = None,
    ) -> None:
        if not (1 <= target_frames <= MAX_SESSION_FRAMES):
            raise ValueError(f"target_frames must be in [1, {MAX_SESSION_FRAMES}], got {target_frames}")
        self._camera = camera
        self._target_frames = target_frames
        self._mode = mode
        self._interval_s = interval_s
        self._auto_refill_immediate = auto_refill_immediate
        self._require_raw = require_raw
        self._enforce_raw = enforce_raw
        self._raw_confirmed_on_camera = raw_confirmed_on_camera
        self._policy = policy
        self._clock: Clock = clock or MonotonicClock()
        self._trace = trace
        self._intervention_handler: InterventionHandler = (
            intervention_handler or _default_intervention_handler
        )
        self._on_abnormal_termination = on_abnormal_termination
        self._on_frame_finalized = on_frame_finalized
        self._on_frame_completed = on_frame_completed

        self._cancel_event = threading.Event()
        self._wake_event = threading.Event()

        self._sm = StateMachine(
            "session",
            SessionState.INITIALIZING,
            SESSION_TRANSITIONS,
            trace=trace,
            now=self._clock.now,
        )
        self.engine = CaptureEngine(camera, policy=policy, clock=self._clock, trace=trace)
        self.scheduler = CaptureScheduler(
            mode,
            target_count=target_frames,
            interval_s=interval_s,
            policy=policy,
            clock=self._clock,
            trace=trace,
        )
        self.recovery = RecoveryManager(
            camera,
            self.engine,
            policy=policy,
            clock=self._clock,
            trace=trace,
        )
        self._allocator = FrameAllocator(policy=policy, trace=trace, now=self._clock.now)

        self._identity: CameraIdentity | None = None
        self._cached_endpoint: str | None = camera.endpoint or None
        self._raw_validation: RawConfigResult | None = None

        # Session accounting (strictly bounded memory for 1,000–9,999 frame runs)
        self._finalized_ids: set[str] = set()
        self._metrics_recorded_ids: set[str] = set()
        self._acknowledged = 0
        self._failed = 0
        self._ambiguous = 0
        self._total_retries = 0
        self._total_api_requests = 0
        self._max_api_requests_per_frame = 0
        self._post_ack_readiness_faults = 0
        self._failures: deque[FailureRecord] = deque(maxlen=policy.max_failure_records)
        self._failures_dropped = 0
        self._termination_reason: str | None = None
        self._started_at: float | None = None

    @property
    def state(self) -> SessionState:
        return self._sm.state

    @property
    def identity(self) -> CameraIdentity | None:
        return self._identity

    @property
    def finalized_count(self) -> int:
        return self._acknowledged + self._failed + self._ambiguous

    def cancel(self, reason: str = "cancelled by user") -> None:
        """Request safe cancellation from any thread or callback."""
        if self._termination_reason is None:
            self._termination_reason = reason
        self._cancel_event.set()
        self._wake_event.set()

    def submit_immediate(self) -> bool:
        """Enqueue one immediate capture request (for externally driven IMMEDIATE mode)."""
        accepted = self.scheduler.enqueue_immediate()
        if accepted:
            self._wake_event.set()
        return accepted

    # -------------------------------------------------------------- run loop

    def run(self) -> SessionSummary:
        """Execute the full session lifecycle and return the final summary."""
        self._started_at = self._clock.now()
        try:
            if not self._initialize():
                return self._finish_summary()

            self._run_loop()
            return self._finish_summary()
        finally:
            # Safe shutdown invariant: scheduler is always closed on exit.
            self.scheduler.stop("session exit")

    def _initialize(self) -> bool:
        if self._cancel_event.is_set():
            self._terminate("cancelled during initialization")
            return False

        ok, reason, critical = self._attempt_initial_connect()
        if ok:
            self._sm.transition(SessionState.RUNNING, "identity, configuration and readiness verified")
            return True

        self._record_failure(None, "init_failure", reason)
        self._sm.transition(SessionState.SUSPENDED, f"intervention needed: {reason}")
        # Notify user and allow reconnect or termination
        return self._handle_suspension(
            phase="init",
            reason=reason,
            critical=critical,
            active_frame_id=None,
            enter_recovery_await=True,
        )

    def _attempt_initial_connect(self) -> tuple[bool, str, bool]:
        endpoint = self._cached_endpoint
        if not endpoint:
            candidates = self._camera.discover()
            if not candidates:
                return False, "no camera discovered during initialization", False
            endpoint = candidates[0].endpoint
            self._cached_endpoint = endpoint

        self._camera.connect(endpoint)
        ident, err = self._camera.verify_identity()
        if ident is None:
            return False, err or "camera identity verification failed", False
        self._identity = ident
        self._cached_endpoint = ident.endpoint

        ok, snap = self.engine.verify_readiness(reason="initial readiness verification")
        if snap.critical_intervention_reason:
            return False, snap.critical_intervention_reason, True

        if not ok and snap.ok and snap.camera_status == "NotReady":
            rec_ok, rec_msg = self._camera.ensure_rec_mode()
            if not rec_ok:
                return False, rec_msg, False
            settle_deadline = self._clock.now() + self._policy.rec_mode_settle_timeout_s
            while not self._cancel_event.is_set():
                ok, snap = self.engine.verify_readiness(reason="readiness after startRecMode")
                if snap.critical_intervention_reason:
                    return False, snap.critical_intervention_reason, True
                if ok or not snap.ok:
                    break
                remaining = settle_deadline - self._clock.now()
                if remaining <= 0:
                    break
                self._clock.sleep(
                    min(self._policy.rec_mode_settle_interval_s, remaining),
                    wake=self._cancel_event,
                )

        if not ok:
            return (
                False,
                snap.transport_error or snap.error_message or f"camera not ready (status={snap.camera_status!r})",
                False,
            )

        if self.engine.last_exposure_s is None:
            _, exp_s = self._camera.read_shutter_speed()
            if exp_s is not None:
                self.engine.set_known_exposure(exp_s)

        raw_ok, raw_reason = self._validate_raw_configuration()
        if not raw_ok:
            return False, raw_reason, True

        return True, "", False

    def _validate_raw_configuration(self) -> tuple[bool, str]:
        """Enforce or explicitly validate RAW capture before starting a session (NFR 9)."""
        if not self._require_raw:
            self._raw_validation = RawConfigResult(
                status=RawValidationStatus.SKIPPED,
                detail="require_raw=False; operator opted out of RAW requirement",
            )
            return True, ""

        res = self._camera.ensure_raw_capture(enforce=self._enforce_raw)
        if res.status in (RawValidationStatus.VERIFIED, RawValidationStatus.ENFORCED):
            self._raw_validation = res
            if self._trace is not None:
                self._trace.event("raw_validation", **res.as_dict())
            return True, ""

        if res.status is RawValidationStatus.UNSUPPORTED_BY_API:
            if self._raw_confirmed_on_camera:
                confirmed = RawConfigResult(
                    status=RawValidationStatus.OPERATOR_CONFIRMED,
                    detail=f"operator confirmed RAW on camera ({res.detail})",
                )
                self._raw_validation = confirmed
                if self._trace is not None:
                    self._trace.event("raw_validation", **confirmed.as_dict())
                return True, ""
            self._raw_validation = res
            if self._trace is not None:
                self._trace.event("raw_validation", **res.as_dict())
            return False, (
                "RAW capture cannot be verified over the camera API; "
                "confirm RAW is configured on the camera before starting"
            )

        self._raw_validation = res
        if self._trace is not None:
            self._trace.event("raw_validation", **res.as_dict())
        return False, res.detail or f"RAW validation failed ({res.status.value})"

    def _run_loop(self) -> None:
        self.scheduler.start()

        while self.state is SessionState.RUNNING and self.finalized_count < self._target_frames:
            if self._cancel_event.is_set():
                self._terminate(self._termination_reason or "cancelled")
                return

            if (
                self._mode is SchedulerMode.IMMEDIATE
                and self._auto_refill_immediate
                and self.scheduler.pending_count == 0
                and self.scheduler.dispatched_count < self._target_frames
            ):
                self.scheduler.enqueue_immediate()

            wait_s = self.scheduler.seconds_until_due()
            if wait_s is None:
                # Externally-driven IMMEDIATE mode with empty queue: wait briefly for submit/cancel.
                self._wake_event.clear()
                if self._cancel_event.is_set():
                    self._terminate(self._termination_reason or "cancelled")
                    return
                self._clock.sleep(self._policy.idle_wait_s, wake=self._wake_event)
                continue

            if wait_s > 0:
                self._clock.sleep(wait_s, wake=self._cancel_event)
                if self._cancel_event.is_set():
                    self._terminate(self._termination_reason or "cancelled")
                    return

            gate_open = (
                self.engine.state is EngineState.IDLE
                and not self.engine.has_active_transaction
                and self.state is SessionState.RUNNING
                and self.recovery.is_inactive
            )
            slot = self.scheduler.try_dispatch(gate_open=gate_open)
            if slot is None:
                if not gate_open and self.engine.state is EngineState.UNKNOWN:
                    if not self._run_recovery_cycle("engine UNKNOWN before dispatch", critical=False, frame=None):
                        return
                    self.scheduler.rebase(immediate_next=True)
                    self.scheduler.start()
                continue

            frame = self._allocator.allocate(scheduled_at=slot.scheduled_at)
            frame.dispatched_at = slot.dispatched_at

            if not self._execute_logical_frame(frame):
                return

        if self.state is SessionState.RUNNING and self.finalized_count >= self._target_frames:
            self.scheduler.stop("count complete")
            self._sm.transition(
                SessionState.COMPLETED,
                "all N frames finalized; active work safely resolved",
                finalized=self.finalized_count,
            )

    def _execute_logical_frame(self, frame: LogicalFrame) -> bool:
        """Execute one logical frame through retries/recovery until finalized or terminated.

        Returns True to continue the session, False if session terminated.
        """
        recovered_during_frame = False

        while True:
            if self._cancel_event.is_set():
                self._resolve_in_flight_on_terminate(frame, self._termination_reason or "cancelled")
                self._terminate(self._termination_reason or "cancelled")
                return False

            step = self.engine.execute_capture(
                frame,
                on_acknowledged=self._on_engine_acknowledged,
                cancel_event=self._cancel_event,
            )

            if frame.is_finalized:
                self._finalize_frame_accounting(frame)

            if not step.needs_recovery:
                if self._cancel_event.is_set():
                    if not frame.is_finalized:
                        self._resolve_in_flight_on_terminate(
                            frame, self._termination_reason or step.reason or "cancelled"
                        )
                    else:
                        self._accumulate_frame_metrics(frame)
                    if self.finalized_count < self._target_frames or frame.state is FrameState.FAILED:
                        self._terminate(self._termination_reason or step.reason or "cancelled")
                        return False
                    return True
                self._accumulate_frame_metrics(frame)
                if recovered_during_frame and self.finalized_count < self._target_frames:
                    self.scheduler.rebase(immediate_next=False)
                    self.scheduler.start()
                return True

            # Record failure diagnostic for summary
            self._record_failure(frame.frame_id, "capture_fault", step.reason)

            # If this was the final frame of the session and it is already finalized
            # (e.g., ACK with post-ack readiness fault, or final frame FAILED/AMBIGUOUS),
            # we do not need to recover just to exit.
            if frame.is_finalized and self.finalized_count >= self._target_frames:
                self._accumulate_frame_metrics(frame)
                return True

            # Recovery required: suspend scheduler, block dispatch, run recovery manager.
            if not self._run_recovery_cycle(
                step.reason,
                critical=bool(step.critical_intervention),
                frame=frame,
            ):
                if frame.is_finalized:
                    self._accumulate_frame_metrics(frame)
                return False

            recovered_during_frame = True

            # Frame already finalized (ACKNOWLEDGED with post-ack fault, FAILED, or AMBIGUOUS):
            # never retrigger; rebase schedule and move on to the next logical frame.
            if frame.is_finalized:
                self._accumulate_frame_metrics(frame)
                self.scheduler.rebase(immediate_next=False)
                self.scheduler.start()
                return True

            # Frame is still PENDING: retry ONLY if not cancelled and budgets permit (never reset!).
            if self._cancel_event.is_set():
                self._resolve_in_flight_on_terminate(frame, self._termination_reason or "cancelled")
                self._terminate(self._termination_reason or "cancelled")
                return False
            if frame.can_attempt_shutter:
                if step.retryable_rejection:
                    frame.record_retry(step.reason)
                # Loop back to execute_capture with the SAME logical frame ID.
                continue

            # No safe retry remains -> finalize FAILED once, then resume scheduler.
            frame.fail(f"{step.reason}; no safe retry remains")
            self._finalize_frame_accounting(frame)
            self._accumulate_frame_metrics(frame)
            if self.finalized_count < self._target_frames:
                self.scheduler.rebase(immediate_next=False)
                self.scheduler.start()
            return True

    def _run_recovery_cycle(
        self,
        reason: str,
        *,
        critical: bool,
        frame: LogicalFrame | None,
    ) -> bool:
        """Pause scheduler and run bounded recovery (+ user suspension if exhausted).

        Returns True if camera identity and readiness were verified and session is
        back in RUNNING; False if session terminated.
        """
        self.scheduler.suspend("recovery required")
        self._sm.transition(
            SessionState.RUNNING,
            "automatic recovery: dispatch blocked",
            frame_id=frame.frame_id if frame else None,
        )

        rec = self.recovery.recover(
            reason,
            expected_identity=self._identity,
            cached_endpoint=self._cached_endpoint,
            critical=critical,
            cancel_event=self._cancel_event,
        )

        if rec.outcome is RecoveryOutcome.RECOVERED:
            self._identity = rec.identity or self._identity
            self._cached_endpoint = rec.endpoint or self._cached_endpoint
            return True

        if rec.outcome is RecoveryOutcome.TERMINATED:
            self._resolve_in_flight_on_terminate(frame, rec.reason)
            self._terminate(rec.reason)
            return False

        # RecoveryOutcome.AWAITING_USER -> suspend session and notify user
        self._record_failure(frame.frame_id if frame else None, "recovery_exhausted", rec.reason)
        self._sm.transition(
            SessionState.SUSPENDED,
            "recovery exhausted / critical failure",
            detail=rec.reason,
        )
        ok = self._handle_suspension(
            phase="running",
            reason=rec.reason,
            critical=rec.critical_intervention,
            active_frame_id=frame.frame_id if frame else None,
            enter_recovery_await=False,
        )
        if not ok:
            self._resolve_in_flight_on_terminate(frame, self._termination_reason or "user terminated")
        return ok

    def _handle_suspension(
        self,
        *,
        phase: str,
        reason: str,
        critical: bool,
        active_frame_id: str | None,
        enter_recovery_await: bool,
    ) -> bool:
        """Suspend execution in ``SUSPENDED`` until user authorizes reconnect or terminate."""
        if enter_recovery_await:
            # Place RecoveryManager in AWAITING_USER so its state stays synchronized with Session.
            self.recovery.recover(
                reason,
                expected_identity=self._identity,
                cached_endpoint=self._cached_endpoint,
                critical=True,
                cancel_event=self._cancel_event,
            )

        current_reason = reason
        current_critical = critical

        while self.state is SessionState.SUSPENDED:
            if self._cancel_event.is_set():
                self.recovery.terminate("cancelled while suspended")
                self._terminate(self._termination_reason or "cancelled while suspended")
                return False

            req = InterventionRequest(
                phase=phase,
                reason=current_reason,
                critical=current_critical,
                finalized_frames=self.finalized_count,
                target_frames=self._target_frames,
                active_frame_id=active_frame_id,
            )
            decision = self._intervention_handler(req)

            rec = self.recovery.handle_user_decision(
                decision,
                expected_identity=self._identity,
                cached_endpoint=self._cached_endpoint,
                cancel_event=self._cancel_event,
            )
            if rec.outcome is RecoveryOutcome.RECOVERED:
                self._identity = rec.identity or self._identity
                self._cached_endpoint = rec.endpoint or self._cached_endpoint
                if phase == "init":
                    raw_ok, raw_reason = self._validate_raw_configuration()
                    if not raw_ok:
                        current_reason = raw_reason
                        current_critical = True
                        self._record_failure(active_frame_id, "raw_validation_failed", raw_reason)
                        self.recovery.recover(
                            raw_reason,
                            expected_identity=self._identity,
                            cached_endpoint=self._cached_endpoint,
                            critical=True,
                            cancel_event=self._cancel_event,
                        )
                        continue
                self._sm.transition(
                    SessionState.RUNNING,
                    "user-authorized, verified recovery",
                    endpoint=self._cached_endpoint,
                )
                return True

            if rec.outcome is RecoveryOutcome.TERMINATED:
                self._terminate(rec.reason or "user terminated")
                return False

            # Still AWAITING_USER after reconnect attempt failed -> ask user again
            current_reason = rec.reason
            current_critical = rec.critical_intervention
            self._record_failure(active_frame_id, "user_reconnect_failed", rec.reason)

        return False

    # ------------------------------------------------------------ accounting

    def _on_engine_acknowledged(self, frame: LogicalFrame) -> None:
        """Called immediately when CaptureEngine receives ACK, before WAITING_READY."""
        self._finalize_frame_accounting(frame)

    def _finalize_frame_accounting(self, frame: LogicalFrame) -> None:
        if frame.frame_id in self._finalized_ids:
            # Already counted on ACK; update post-ack counters if WAITING_READY added API calls/faults.
            return
        if not frame.is_finalized:
            return
        self._finalized_ids.add(frame.frame_id)
        if frame.state is FrameState.ACKNOWLEDGED:
            self._acknowledged += 1
        elif frame.state is FrameState.FAILED:
            self._failed += 1
        elif frame.state is FrameState.AMBIGUOUS:
            self._ambiguous += 1

        self.scheduler.record_finalized()
        if self._on_frame_finalized is not None:
            self._on_frame_finalized(frame)

    def _accumulate_frame_metrics(self, frame: LogicalFrame) -> None:
        """Called once a frame's full transaction (including WAITING_READY) finishes."""
        if frame.frame_id in self._metrics_recorded_ids:
            return
        self._metrics_recorded_ids.add(frame.frame_id)
        self._total_retries += frame.retries
        self._total_api_requests += frame.api_requests
        if frame.api_requests > self._max_api_requests_per_frame:
            self._max_api_requests_per_frame = frame.api_requests
        if frame.readiness_fault_after_ack:
            self._post_ack_readiness_faults += 1
        if self._on_frame_completed is not None:
            self._on_frame_completed(frame)

    def _resolve_in_flight_on_terminate(self, frame: LogicalFrame | None, reason: str) -> None:
        if frame is not None and not frame.is_finalized:
            frame.fail(f"terminated before completion: {reason}")
            self._finalize_frame_accounting(frame)
            self._accumulate_frame_metrics(frame)

    def _record_failure(self, frame_id: str | None, kind: str, reason: str) -> None:
        if len(self._failures) >= self._policy.max_failure_records:
            self._failures_dropped += 1
        self._failures.append(
            FailureRecord(frame_id=frame_id, kind=kind, reason=reason, t=self._clock.now())
        )

    def _terminate(self, reason: str) -> None:
        self._termination_reason = reason
        self.scheduler.stop(reason)
        self.recovery.terminate(reason)
        if not self._sm.is_final:
            self._sm.transition(SessionState.TERMINATED, reason)

    def _finish_summary(self) -> SessionSummary:
        elapsed = (self._clock.now() - self._started_at) if self._started_at is not None else 0.0
        summary = SessionSummary(
            final_state=self.state,
            mode=self._mode,
            target_frames=self._target_frames,
            interval_s=self._interval_s,
            simulated=self._camera.is_simulated,
            endpoint=self._cached_endpoint,
            identity=self._identity.as_dict() if self._identity else None,
            raw_validation=self._raw_validation.as_dict() if self._raw_validation else None,
            acknowledged=self._acknowledged,
            failed=self._failed,
            ambiguous=self._ambiguous,
            total_retries=self._total_retries,
            total_api_requests=self._total_api_requests,
            max_api_requests_per_frame=self._max_api_requests_per_frame,
            post_ack_readiness_faults=self._post_ack_readiness_faults,
            recovery_episodes=self.recovery.episodes,
            recovery_attempts=self.recovery.total_attempts,
            successful_recoveries=self.recovery.successful_recoveries,
            user_interventions=self.recovery.user_interventions,
            missed_slots=self.scheduler.missed_slots,
            late_dispatches=self.scheduler.late_dispatches,
            rebased_count=self.scheduler.rebased_count,
            rejected_enqueues=self.scheduler.rejected_enqueues,
            elapsed_s=elapsed,
            termination_reason=self._termination_reason,
            failures_recorded=[
                {"frame_id": f.frame_id, "kind": f.kind, "reason": f.reason, "t": round(f.t, 3)}
                for f in self._failures
            ],
            failures_dropped=self._failures_dropped,
        )
        if self.state is SessionState.TERMINATED and self._on_abnormal_termination is not None:
            self._on_abnormal_termination(summary)
        return summary
