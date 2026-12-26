"""Capture engine state machine (diagram 01-Reticle-Capture-Engine).

Responsibilities (requirements 1.1.1–1.1.8, 1.3.3–1.3.6, 1.4.6):
* Maintain four explicit states: ``UNKNOWN``, ``IDLE``, ``CAPTURING``,
  ``WAITING_READY``, initializing in ``UNKNOWN``.
* Enforce at most one active capture transaction at any given time.
* Initiate a capture only when ``IDLE``, readiness is fresh (<= 500 ms default,
  refreshed on demand), camera reports ``IDLE`` and ``actTakePicture`` is
  available.
* Handle short and long exposures (40403 -> exposure-aware ``awaitTakePicture``
  loop) within bounded deadlines and frame API budgets.
* Finalize ``ACKNOWLEDGED`` immediately upon capture acknowledgement, then wait
  for next-capture readiness in ``WAITING_READY`` with capped exponential
  backoff up to 60 s. Later readiness faults never invalidate ``ACKNOWLEDGED``.
* Never automatically retrigger an ``AMBIGUOUS`` capture.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable

from .camera import CameraLink, CameraSnapshot, ShutterCallOutcome
from .clock import Clock, MonotonicClock
from .frame import LogicalFrame
from .policy import DEFAULT_POLICY, Policy
from .state import ENGINE_TRANSITIONS, EngineState, FrameState, StateMachine, Trace


class ActiveTransactionError(RuntimeError):
    """Raised if a second capture transaction is attempted while one is active."""


@dataclass(frozen=True)
class CaptureStepResult:
    """Outcome returned by ``CaptureEngine.execute_capture`` to the orchestrator."""

    frame_id: str
    frame_state: FrameState
    engine_state: EngineState
    needs_recovery: bool = False
    retryable_rejection: bool = False
    critical_intervention: str | None = None
    reason: str = ""
    shutter_attempted: bool = False


class CaptureEngine:
    """Single-transaction capture engine implementing diagram 01."""

    def __init__(
        self,
        camera: CameraLink,
        *,
        policy: Policy = DEFAULT_POLICY,
        clock: Clock | None = None,
        trace: Trace | None = None,
    ) -> None:
        self._camera = camera
        self._policy = policy
        self._clock: Clock = clock or MonotonicClock()
        self._trace = trace
        self._sm = StateMachine(
            "engine",
            EngineState.UNKNOWN,
            ENGINE_TRANSITIONS,
            trace=trace,
            now=self._clock.now,
        )
        self._tx_lock = threading.Lock()
        self._active_frame: LogicalFrame | None = None
        self._readiness_verified_at: float | None = None
        self._last_exposure_s: float | None = None
        self._last_snapshot: CameraSnapshot | None = None

    @property
    def state(self) -> EngineState:
        return self._sm.state

    @property
    def active_frame(self) -> LogicalFrame | None:
        return self._active_frame

    @property
    def has_active_transaction(self) -> bool:
        return self._active_frame is not None

    @property
    def last_exposure_s(self) -> float | None:
        return self._last_exposure_s

    @property
    def last_snapshot(self) -> CameraSnapshot | None:
        return self._last_snapshot

    @property
    def is_readiness_fresh(self) -> bool:
        if self._sm.state is not EngineState.IDLE or self._readiness_verified_at is None:
            return False
        age = self._clock.now() - self._readiness_verified_at
        return 0.0 <= age <= self._policy.readiness_freshness_s

    def set_known_exposure(self, exposure_s: float | None) -> None:
        """Record the camera's current shutter duration for exposure-aware waits."""
        self._last_exposure_s = exposure_s

    def _update_exposure_from_snapshot(self, snap: CameraSnapshot) -> None:
        if snap.exposure_s is not None:
            self._last_exposure_s = snap.exposure_s

    # ------------------------------------------------------------ readiness

    def confirm_readiness(self, snapshot: CameraSnapshot, *, reason: str = "readiness confirmed") -> bool:
        """Validate a snapshot and transition ``UNKNOWN -> IDLE`` (or ``IDLE -> IDLE``).

        Returns True iff the engine is ``IDLE`` with fresh verified readiness.
        """
        self._last_snapshot = snapshot
        if snapshot.is_ready_for_capture:
            self._update_exposure_from_snapshot(snapshot)
            self._readiness_verified_at = self._clock.now()
            if self._sm.state is EngineState.UNKNOWN:
                self._sm.transition(EngineState.IDLE, reason, camera_status=snapshot.camera_status)
            elif self._sm.state is EngineState.IDLE:
                self._sm.transition(EngineState.IDLE, reason, camera_status=snapshot.camera_status)
            else:
                raise RuntimeError(f"confirm_readiness invalid in engine state {self._sm.state.value}")
            return True

        self._readiness_verified_at = None
        if self._sm.state is EngineState.IDLE:
            self._sm.transition(
                EngineState.UNKNOWN,
                "readiness lost",
                camera_status=snapshot.camera_status,
                contradictory=snapshot.is_contradictory,
                error=snapshot.transport_error or snapshot.error_message,
            )
        elif self._sm.state is EngineState.UNKNOWN:
            self._sm.transition(
                EngineState.UNKNOWN,
                "recovery ongoing",
                camera_status=snapshot.camera_status,
                contradictory=snapshot.is_contradictory,
                error=snapshot.transport_error or snapshot.error_message,
            )
        return False

    def verify_readiness(
        self,
        *,
        reason: str = "readiness check",
        timeout: float | None = None,
    ) -> tuple[bool, CameraSnapshot]:
        """Read a fresh camera snapshot and update engine readiness."""
        effective_timeout = self._policy.status_timeout_s if timeout is None else timeout
        snap = self._camera.read_snapshot(timeout=effective_timeout)
        ok = self.confirm_readiness(snap, reason=reason)
        return ok, snap

    def mark_unknown(self, reason: str) -> None:
        """Force the engine to ``UNKNOWN`` (e.g., external fault or recovery start)."""
        self._readiness_verified_at = None
        if self._sm.state is EngineState.UNKNOWN:
            self._sm.transition(EngineState.UNKNOWN, reason)
        elif self._sm.state is EngineState.IDLE:
            self._sm.transition(EngineState.UNKNOWN, reason)
        else:
            raise RuntimeError(f"cannot externally mark UNKNOWN while in {self._sm.state.value}")

    # -------------------------------------------------------------- capture

    def execute_capture(
        self,
        frame: LogicalFrame,
        *,
        on_acknowledged: Callable[[LogicalFrame], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> CaptureStepResult:
        """Execute one capture transaction for ``frame``.

        Enforces:
        * Single active transaction (req 1.1.4).
        * Engine must be ``IDLE``; refreshes stale readiness (> 500 ms) first.
        * At most one ``actTakePicture`` call per invocation; retries happen only
          after re-establishing readiness through ``UNKNOWN``.
        * ``on_acknowledged`` fires immediately when the camera acknowledges the
          capture, before ``WAITING_READY`` polling starts (diagram 06).
        """
        if not self._tx_lock.acquire(blocking=False):
            raise ActiveTransactionError(
                f"cannot start {frame.frame_id}: capture transaction already active"
            )
        try:
            if self._active_frame is not None:
                raise ActiveTransactionError(
                    f"cannot start {frame.frame_id}: {self._active_frame.frame_id} is active"
                )
            self._active_frame = frame
            return self._run_transaction(
                frame,
                on_acknowledged=on_acknowledged,
                cancel_event=cancel_event,
            )
        finally:
            self._active_frame = None
            self._tx_lock.release()

    def _run_transaction(
        self,
        frame: LogicalFrame,
        *,
        on_acknowledged: Callable[[LogicalFrame], None] | None,
        cancel_event: threading.Event | None,
    ) -> CaptureStepResult:
        if cancel_event is not None and cancel_event.is_set():
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                needs_recovery=False,
                reason="cancelled before shutter",
                shutter_attempted=False,
            )

        if self._sm.state is not EngineState.IDLE:
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                needs_recovery=True,
                reason=f"engine not IDLE (state={self._sm.state.value})",
            )

        if not frame.can_attempt_shutter:
            if frame.state is FrameState.PENDING:
                frame.fail("frame budget exhausted before shutter")
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                reason="frame budget exhausted",
            )

        # Refresh stale readiness before entering CAPTURING (diagram 01).
        if not self.is_readiness_fresh:
            if frame.remaining_api_requests < 2:
                frame.fail("frame API budget insufficient for readiness refresh + shutter")
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    reason="frame API budget insufficient before shutter",
                )
            frame.consume_api_request("getEvent(refresh)")
            snap = self._camera.read_snapshot(timeout=self._policy.status_timeout_s)
            if not self.confirm_readiness(snap, reason="refresh stale readiness"):
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    critical_intervention=snap.critical_intervention_reason,
                    reason=(
                        snap.critical_intervention_reason
                        or snap.transport_error
                        or snap.error_message
                        or f"readiness lost (status={snap.camera_status!r})"
                    ),
                )
            if cancel_event is not None and cancel_event.is_set():
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=False,
                    reason="cancelled during readiness refresh",
                    shutter_attempted=False,
                )

        # Final guard before shutter admission
        if cancel_event is not None and cancel_event.is_set():
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                needs_recovery=False,
                reason="cancelled before shutter",
                shutter_attempted=False,
            )

        # Admit capture: IDLE -> CAPTURING
        self._readiness_verified_at = None
        frame.consume_shutter_attempt()
        self._sm.transition(
            EngineState.CAPTURING,
            "valid trigger + fresh readiness",
            frame_id=frame.frame_id,
            attempt=frame.shutter_attempts,
        )

        started = self._clock.now()
        capture_deadline = started + self._policy.capture_deadline_s(self._last_exposure_s)
        act_timeout = min(40.0, max(1.0, capture_deadline - self._clock.now()))
        act = self._camera.take_picture(timeout=act_timeout)

        # ---- Outcome of actTakePicture
        if act.outcome is ShutterCallOutcome.ACKNOWLEDGED:
            return self._handle_acknowledged(
                frame,
                list(act.postview_urls),
                on_acknowledged=on_acknowledged,
                cancel_event=cancel_event,
            )

        if act.outcome is ShutterCallOutcome.DEFINITIVE_RETRYABLE:
            reason = f"definitive retryable rejection (code={act.error_code}: {act.error_message})"
            self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
            if not frame.can_attempt_shutter:
                frame.fail(f"{reason}; retry budget exhausted")
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=f"{reason}; retry budget exhausted",
                    shutter_attempted=True,
                )
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                needs_recovery=True,
                retryable_rejection=True,
                reason=reason,
                shutter_attempted=True,
            )

        if act.outcome is ShutterCallOutcome.DEFINITIVE_NON_RETRYABLE:
            reason = f"definitive non-retryable rejection (code={act.error_code}: {act.error_message})"
            frame.fail(reason)
            self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                needs_recovery=True,
                reason=reason,
                shutter_attempted=True,
            )

        if act.outcome is ShutterCallOutcome.AMBIGUOUS:
            reason = f"ambiguous actTakePicture outcome ({act.transport_error or act.error_message})"
            frame.mark_ambiguous(reason)
            self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                needs_recovery=True,
                reason=reason,
                shutter_attempted=True,
            )

        # ---- act.outcome is STILL_CAPTURING (40403): exposure-aware await loop.
        # The shutter has ALREADY fired, so any failure/timeout/budget exhaustion
        # from here onward MUST classify the frame as AMBIGUOUS (never retrigger).
        return self._await_long_exposure(
            frame,
            started=started,
            capture_deadline=capture_deadline,
            on_acknowledged=on_acknowledged,
            cancel_event=cancel_event,
        )

    def _await_long_exposure(
        self,
        frame: LogicalFrame,
        *,
        started: float,
        capture_deadline: float,
        on_acknowledged: Callable[[LogicalFrame], None] | None,
        cancel_event: threading.Event | None,
    ) -> CaptureStepResult:
        await_calls = 0
        fast_40403_streak = 0
        while True:
            now = self._clock.now()
            if now >= capture_deadline:
                reason = "exposure-aware capture deadline exhausted during awaitTakePicture"
                frame.mark_ambiguous(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=reason,
                    shutter_attempted=True,
                )

            if not frame.can_make_api_request:
                reason = "frame API budget exhausted during awaitTakePicture"
                frame.mark_ambiguous(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=reason,
                    shutter_attempted=True,
                )

            await_calls += 1
            frame.consume_api_request("awaitTakePicture")
            self._sm.transition(
                EngineState.CAPTURING,
                "exposure-aware await",
                frame_id=frame.frame_id,
                await_call=await_calls,
            )
            call_started = self._clock.now()
            remaining = capture_deadline - call_started
            call_timeout = min(self._policy.await_call_timeout_s, max(0.001, remaining))
            awaited = self._camera.await_picture(timeout=call_timeout)
            call_elapsed = self._clock.now() - call_started

            if awaited.outcome is ShutterCallOutcome.ACKNOWLEDGED:
                return self._handle_acknowledged(
                    frame,
                    list(awaited.postview_urls),
                    on_acknowledged=on_acknowledged,
                    cancel_event=cancel_event,
                )

            if awaited.outcome is ShutterCallOutcome.STILL_CAPTURING:
                if cancel_event is not None and cancel_event.is_set():
                    reason = "cancelled while exposure still running"
                    frame.mark_ambiguous(reason)
                    self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                    return CaptureStepResult(
                        frame_id=frame.frame_id,
                        frame_state=frame.state,
                        engine_state=self._sm.state,
                        needs_recovery=False,
                        reason=reason,
                        shutter_attempted=True,
                    )
                if call_elapsed < self._policy.await_min_block_s:
                    now_after = self._clock.now()
                    pace_s = self._policy.await_40403_pace(
                        fast_40403_streak,
                        exposure_s=self._last_exposure_s,
                        elapsed_s=now_after - started,
                        remaining_deadline_s=max(0.0, capture_deadline - now_after),
                        remaining_api_requests=frame.remaining_api_requests,
                    )
                    fast_40403_streak += 1
                    if pace_s > 0:
                        self._clock.sleep(pace_s, wake=cancel_event)
                        if cancel_event is not None and cancel_event.is_set():
                            reason = "cancelled while exposure still running"
                            frame.mark_ambiguous(reason)
                            self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                            return CaptureStepResult(
                                frame_id=frame.frame_id,
                                frame_state=frame.state,
                                engine_state=self._sm.state,
                                needs_recovery=False,
                                reason=reason,
                                shutter_attempted=True,
                            )
                else:
                    fast_40403_streak = 0
                continue

            # Any error or transport ambiguity after 40403 is AMBIGUOUS because
            # the shutter was already released.
            reason = (
                f"ambiguous awaitTakePicture outcome "
                f"(outcome={awaited.outcome.value}, code={awaited.error_code}, "
                f"error={awaited.transport_error or awaited.error_message})"
            )
            frame.mark_ambiguous(reason)
            self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
            return CaptureStepResult(
                frame_id=frame.frame_id,
                frame_state=frame.state,
                engine_state=self._sm.state,
                needs_recovery=True,
                reason=reason,
                shutter_attempted=True,
            )

    def _handle_acknowledged(
        self,
        frame: LogicalFrame,
        postview_urls: list[str],
        *,
        on_acknowledged: Callable[[LogicalFrame], None] | None,
        cancel_event: threading.Event | None,
    ) -> CaptureStepResult:
        # Finalize frame as ACKNOWLEDGED immediately (req 1.4.6, diagram 06).
        frame.acknowledge("capture acknowledged", postview_urls=postview_urls)
        if on_acknowledged is not None:
            on_acknowledged(frame)

        self._sm.transition(EngineState.WAITING_READY, "capture acknowledged", frame_id=frame.frame_id)
        return self._wait_until_ready(frame, cancel_event=cancel_event)

    def _wait_until_ready(
        self,
        frame: LogicalFrame,
        *,
        cancel_event: threading.Event | None,
    ) -> CaptureStepResult:
        """Bounded readiness polling with capped exponential backoff (req 1.1.7)."""
        deadline = self._clock.now() + self._policy.ready_timeout_s
        poll_index = 0

        while True:
            if cancel_event is not None and cancel_event.is_set():
                reason = "cancelled during WAITING_READY"
                frame.note_post_ack_readiness_fault(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=False,
                    reason=reason,
                    shutter_attempted=True,
                )

            remaining_before = deadline - self._clock.now()
            if remaining_before <= 0:
                reason = f"WAITING_READY timeout after {self._policy.ready_timeout_s:.0f}s"
                frame.note_post_ack_readiness_fault(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=reason,
                    shutter_attempted=True,
                )

            if not frame.can_make_api_request:
                reason = "WAITING_READY frame API budget exhausted"
                frame.note_post_ack_readiness_fault(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=reason,
                    shutter_attempted=True,
                )

            frame.consume_api_request("getEvent(waiting_ready)")
            call_timeout = min(self._policy.status_timeout_s, remaining_before)
            snap = self._camera.read_snapshot(timeout=call_timeout)
            self._last_snapshot = snap

            # Strictly enforce the 60s bound even if a blocking network call overshot.
            if self._clock.now() > deadline:
                reason = f"WAITING_READY timeout after {self._policy.ready_timeout_s:.0f}s"
                frame.note_post_ack_readiness_fault(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=reason,
                    shutter_attempted=True,
                )

            if snap.is_ready_for_capture:
                self._update_exposure_from_snapshot(snap)
                self._readiness_verified_at = self._clock.now()
                self._sm.transition(
                    EngineState.IDLE,
                    "camera IDLE and actTakePicture available",
                    frame_id=frame.frame_id,
                    polls=poll_index + 1,
                )
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=False,
                    reason="acknowledged and ready",
                    shutter_attempted=True,
                )

            if snap.critical_intervention_reason:
                reason = snap.critical_intervention_reason
                frame.note_post_ack_readiness_fault(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    critical_intervention=reason,
                    reason=reason,
                    shutter_attempted=True,
                )

            if snap.is_ambiguous or not snap.ok or snap.is_contradictory:
                reason = (
                    f"WAITING_READY fault: "
                    f"{snap.transport_error or snap.error_message or 'contradictory camera state'}"
                )
                frame.note_post_ack_readiness_fault(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=reason,
                    shutter_attempted=True,
                )

            now = self._clock.now()
            if now >= deadline:
                reason = f"WAITING_READY timeout after {self._policy.ready_timeout_s:.0f}s"
                frame.note_post_ack_readiness_fault(reason)
                self._sm.transition(EngineState.UNKNOWN, reason, frame_id=frame.frame_id)
                return CaptureStepResult(
                    frame_id=frame.frame_id,
                    frame_state=frame.state,
                    engine_state=self._sm.state,
                    needs_recovery=True,
                    reason=reason,
                    shutter_attempted=True,
                )

            delay = min(self._policy.ready_backoff(poll_index), max(0.0, deadline - now))
            self._sm.transition(
                EngineState.WAITING_READY,
                "capped exponential backoff",
                frame_id=frame.frame_id,
                poll=poll_index + 1,
                backoff_s=round(delay, 3),
                camera_status=snap.camera_status,
            )
            self._clock.sleep(delay, wake=cancel_event)
            poll_index += 1
