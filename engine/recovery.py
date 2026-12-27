"""Recovery manager state machine (diagram 03-Reticle-Recovery-Manager).

Responsibilities (requirements 1.3.1–1.3.2, 1.3.7–1.3.10):
* Bounded automatic recovery: at most 3 attempts within 60 seconds.
* Endpoint recovery prioritizes the previously known (cached) endpoint,
  falling back to camera rediscovery only if required.
* Verify camera identity AND capture readiness (via ``CaptureEngine``) before
  resuming.
* Critical failures requiring physical intervention suspend immediately in
  ``AWAITING_USER`` without burning automatic retries.
* Notify user when recovery is exhausted; wait for explicit authorization to
  reconnect or terminate. No unbounded background retries.
* Never touch or reset any logical frame's retry/API budgets.
"""

from __future__ import annotations

import enum
import threading
from dataclasses import dataclass

from .camera import CameraIdentity, CameraLink
from .clock import Clock, MonotonicClock
from .engine import CaptureEngine
from .policy import DEFAULT_POLICY, Policy
from .state import EngineState, RECOVERY_TRANSITIONS, RecoveryState, StateMachine, Trace


class UserDecision(enum.Enum):
    RECONNECT = "RECONNECT"
    TERMINATE = "TERMINATE"


class RecoveryOutcome(enum.Enum):
    RECOVERED = "RECOVERED"
    AWAITING_USER = "AWAITING_USER"
    TERMINATED = "TERMINATED"


@dataclass(frozen=True)
class RecoveryResult:
    outcome: RecoveryOutcome
    identity: CameraIdentity | None = None
    endpoint: str | None = None
    attempts: int = 0
    elapsed_s: float = 0.0
    reason: str = ""
    critical_intervention: bool = False


class RecoveryManager:
    """Bounded automatic recovery and user-intervention state machine (diagram 03)."""

    def __init__(
        self,
        camera: CameraLink,
        engine: CaptureEngine,
        *,
        policy: Policy = DEFAULT_POLICY,
        clock: Clock | None = None,
        trace: Trace | None = None,
    ) -> None:
        self._camera = camera
        self._engine = engine
        self._policy = policy
        self._clock: Clock = clock or MonotonicClock()
        self._trace = trace
        self._sm = StateMachine(
            "recovery",
            RecoveryState.INACTIVE,
            RECOVERY_TRANSITIONS,
            trace=trace,
            now=self._clock.now,
        )
        self._episodes = 0
        self._total_attempts = 0
        self._successful_recoveries = 0
        self._user_interventions = 0

    @property
    def state(self) -> RecoveryState:
        return self._sm.state

    @property
    def is_inactive(self) -> bool:
        return self._sm.state is RecoveryState.INACTIVE

    @property
    def episodes(self) -> int:
        return self._episodes

    @property
    def total_attempts(self) -> int:
        return self._total_attempts

    @property
    def successful_recoveries(self) -> int:
        return self._successful_recoveries

    @property
    def user_interventions(self) -> int:
        return self._user_interventions

    def terminate(self, reason: str = "terminated") -> None:
        """Transition to terminal ``TERMINATED`` from any non-terminal state."""
        if self._sm.state is not RecoveryState.TERMINATED:
            self._sm.transition(RecoveryState.TERMINATED, reason)

    def recover(
        self,
        reason: str,
        *,
        expected_identity: CameraIdentity | None,
        cached_endpoint: str | None,
        critical: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> RecoveryResult:
        """Handle a recoverable failure or critical intervention from ``INACTIVE``."""
        if cancel_event is not None and cancel_event.is_set():
            self.terminate("cancelled before recovery")
            return RecoveryResult(outcome=RecoveryOutcome.TERMINATED, reason="cancelled")

        if self._engine.state is EngineState.IDLE:
            self._engine.mark_unknown(f"recovery entered: {reason}")

        if critical:
            self._user_interventions += 1
            self._sm.transition(RecoveryState.AWAITING_USER, f"critical intervention: {reason}")
            return RecoveryResult(
                outcome=RecoveryOutcome.AWAITING_USER,
                reason=reason,
                critical_intervention=True,
            )

        self._episodes += 1
        self._sm.transition(RecoveryState.RECOVERING, f"recoverable failure: {reason}")
        return self._run_episode(
            expected_identity=expected_identity,
            cached_endpoint=cached_endpoint,
            cancel_event=cancel_event,
        )

    def handle_user_decision(
        self,
        decision: UserDecision,
        *,
        expected_identity: CameraIdentity | None,
        cached_endpoint: str | None,
        cancel_event: threading.Event | None = None,
    ) -> RecoveryResult:
        """Act on user authorization while in ``AWAITING_USER``."""
        if self._sm.state is not RecoveryState.AWAITING_USER:
            raise RuntimeError(
                f"handle_user_decision only valid in AWAITING_USER, got {self._sm.state.value}"
            )
        if decision is UserDecision.TERMINATE or (cancel_event is not None and cancel_event.is_set()):
            self._sm.transition(RecoveryState.TERMINATED, "user terminates")
            return RecoveryResult(outcome=RecoveryOutcome.TERMINATED, reason="user terminated")

        self._episodes += 1
        self._sm.transition(RecoveryState.RECOVERING, "user authorizes reconnect/resume")
        return self._run_episode(
            expected_identity=expected_identity,
            cached_endpoint=cached_endpoint,
            cancel_event=cancel_event,
        )

    # ------------------------------------------------------------ internals

    def _run_episode(
        self,
        *,
        expected_identity: CameraIdentity | None,
        cached_endpoint: str | None,
        cancel_event: threading.Event | None,
    ) -> RecoveryResult:
        started = self._clock.now()
        deadline = started + self._policy.recovery_window_s
        attempts = 0
        last_error = "recovery failed"

        for idx in range(self._policy.recovery_max_attempts):
            if cancel_event is not None and cancel_event.is_set():
                self._sm.transition(RecoveryState.TERMINATED, "fatal / cancel during recovery")
                return RecoveryResult(
                    outcome=RecoveryOutcome.TERMINATED,
                    attempts=attempts,
                    elapsed_s=self._clock.now() - started,
                    reason="cancelled during recovery",
                )

            delay = self._policy.recovery_attempt_delays_s[idx]
            now = self._clock.now()
            if idx > 0:
                if now >= deadline or now + delay >= deadline:
                    last_error = f"recovery 60s window elapsed before attempt {idx + 1}"
                    break
                self._sm.transition(
                    RecoveryState.RECOVERING,
                    "retry while both limits permit",
                    attempt=idx + 1,
                    delay_s=delay,
                )
                if delay > 0:
                    self._clock.sleep(delay, wake=cancel_event)
                    if cancel_event is not None and cancel_event.is_set():
                        self._sm.transition(RecoveryState.TERMINATED, "fatal / cancel during recovery")
                        return RecoveryResult(
                            outcome=RecoveryOutcome.TERMINATED,
                            attempts=attempts,
                            elapsed_s=self._clock.now() - started,
                            reason="cancelled during recovery backoff",
                        )

            if self._clock.now() >= deadline:
                last_error = "recovery window elapsed"
                break

            attempts += 1
            self._total_attempts += 1

            ok, ident, ep, err, critical_reason = self._probe_once(
                expected_identity=expected_identity,
                cached_endpoint=cached_endpoint,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            if cancel_event is not None and cancel_event.is_set():
                if self._engine.state is EngineState.IDLE:
                    self._engine.mark_unknown("cancelled during recovery")
                self._sm.transition(RecoveryState.TERMINATED, "fatal / cancel during recovery")
                return RecoveryResult(
                    outcome=RecoveryOutcome.TERMINATED,
                    attempts=attempts,
                    elapsed_s=self._clock.now() - started,
                    reason="cancelled during recovery",
                )
            if self._clock.now() > deadline:
                if self._engine.state is EngineState.IDLE:
                    self._engine.mark_unknown("recovery 60s window exceeded during probe")
                last_error = f"recovery {self._policy.recovery_window_s:.0f}s window elapsed"
                break
            if ok and ident is not None:
                self._successful_recoveries += 1
                self._sm.transition(
                    RecoveryState.INACTIVE,
                    "identity + readiness verified",
                    attempts=attempts,
                    endpoint=ep,
                )
                return RecoveryResult(
                    outcome=RecoveryOutcome.RECOVERED,
                    identity=ident,
                    endpoint=ep,
                    attempts=attempts,
                    elapsed_s=self._clock.now() - started,
                    reason="identity and readiness verified",
                )

            if critical_reason:
                self._user_interventions += 1
                self._sm.transition(
                    RecoveryState.AWAITING_USER,
                    f"critical intervention during recovery: {critical_reason}",
                    attempts=attempts,
                )
                return RecoveryResult(
                    outcome=RecoveryOutcome.AWAITING_USER,
                    attempts=attempts,
                    elapsed_s=self._clock.now() - started,
                    reason=critical_reason,
                    critical_intervention=True,
                )

            last_error = err or last_error
            if self._clock.now() >= deadline:
                break

        self._user_interventions += 1
        self._sm.transition(
            RecoveryState.AWAITING_USER,
            "3 attempts or 60 s elapsed",
            attempts=attempts,
            elapsed_s=round(self._clock.now() - started, 3),
            last_error=last_error,
        )
        return RecoveryResult(
            outcome=RecoveryOutcome.AWAITING_USER,
            attempts=attempts,
            elapsed_s=self._clock.now() - started,
            reason=f"automatic recovery exhausted ({attempts} attempts): {last_error}",
        )

    def _probe_once(
        self,
        *,
        expected_identity: CameraIdentity | None,
        cached_endpoint: str | None,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> tuple[bool, CameraIdentity | None, str | None, str, str | None]:
        """Try cached endpoint first, then rediscover up to N candidates (req 1.3.7, 1.3.10)."""
        tried: set[str] = set()
        last_error = "no reachable endpoint"

        # 1. Prioritize previously known endpoint
        if cached_endpoint and self._clock.now() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return False, None, None, "cancelled", None
            tried.add(cached_endpoint)
            ok, ident, err, critical = self._verify_endpoint(
                cached_endpoint,
                expected_identity,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            if ok or critical:
                return ok, ident, cached_endpoint, err, critical
            last_error = err

        # 2. Fallback to SSDP rediscovery only if recovery window remains
        remaining = deadline - self._clock.now()
        if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
            return False, None, None, last_error, None

        candidates = self._camera.discover(timeout=min(self._policy.status_timeout_s, remaining))
        checked = 0
        for candidate in candidates:
            if self._clock.now() >= deadline or (cancel_event is not None and cancel_event.is_set()):
                break
            if candidate.endpoint in tried:
                continue
            if checked >= self._policy.recovery_max_candidates:
                break
            tried.add(candidate.endpoint)
            checked += 1
            ok, ident, err, critical = self._verify_endpoint(
                candidate.endpoint,
                expected_identity,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            if ok or critical:
                return ok, ident, candidate.endpoint, err, critical
            last_error = err

        return False, None, None, last_error, None

    def _verify_endpoint(
        self,
        endpoint: str,
        expected_identity: CameraIdentity | None,
        *,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> tuple[bool, CameraIdentity | None, str, str | None]:
        remaining = deadline - self._clock.now()
        if remaining <= 0:
            return False, None, "recovery window elapsed", None
        if cancel_event is not None and cancel_event.is_set():
            return False, None, "cancelled", None

        self._camera.connect(endpoint)
        ident, err = self._camera.verify_identity(timeout=min(self._policy.status_timeout_s, remaining))
        if ident is None:
            return False, None, err or f"identity check failed for {endpoint}", None
        if self._clock.now() > deadline:
            return False, None, "recovery window elapsed during identity check", None
        if cancel_event is not None and cancel_event.is_set():
            return False, None, "cancelled", None
        if expected_identity is not None and not expected_identity.matches(ident):
            return (
                False,
                None,
                f"camera identity mismatch at {endpoint}: got {ident.model_name or ident.application_name!r}",
                None,
            )

        remaining = deadline - self._clock.now()
        if remaining <= 0:
            return False, ident, "recovery window elapsed before readiness check", None

        ok, snap = self._engine.verify_readiness(
            reason="recovery readiness verification",
            timeout=min(self._policy.status_timeout_s, remaining),
        )
        if self._clock.now() > deadline:
            if self._engine.state is EngineState.IDLE:
                self._engine.mark_unknown("recovery window elapsed during readiness check")
            return False, ident, "recovery window elapsed during readiness check", None
        if snap.critical_intervention_reason:
            return False, ident, snap.critical_intervention_reason, snap.critical_intervention_reason
        if ok:
            return True, ident, "", None

        # If camera is NotReady after reconnect, attempt startRecMode once then settle
        # within the same recovery attempt (bounded by both settle timeout and 60s deadline).
        if snap.ok and snap.camera_status == "NotReady":
            remaining = deadline - self._clock.now()
            if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                return False, ident, "recovery window elapsed before startRecMode", None
            rec_ok, rec_msg = self._camera.ensure_rec_mode(timeout=min(self._policy.status_timeout_s, remaining))
            if not rec_ok:
                return False, ident, rec_msg, None
            return self._settle_after_rec_mode(ident, deadline=deadline, cancel_event=cancel_event)

        return (
            False,
            ident,
            snap.transport_error or snap.error_message or f"camera not ready (status={snap.camera_status!r})",
            None,
        )

    def _settle_after_rec_mode(
        self,
        ident: CameraIdentity,
        *,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> tuple[bool, CameraIdentity | None, str, str | None]:
        """Wait bounded time for camera to expose full shooting APIs after startRecMode.

        Runs inside the current recovery attempt without incrementing attempt
        counters, resetting frame budgets, or exceeding the 60 s recovery deadline.
        """
        settle_deadline = min(deadline, self._clock.now() + self._policy.rec_mode_settle_timeout_s)
        last_err = "camera not ready after startRecMode"

        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False, ident, "cancelled during startRecMode settle", None
            now = self._clock.now()
            remaining_hard = deadline - now
            if remaining_hard <= 0 or now >= settle_deadline:
                return False, ident, last_err, None

            ok, snap = self._engine.verify_readiness(
                reason="recovery readiness after startRecMode",
                timeout=min(self._policy.status_timeout_s, remaining_hard),
            )
            if self._clock.now() > deadline:
                if self._engine.state is EngineState.IDLE:
                    self._engine.mark_unknown("recovery window elapsed during startRecMode settle")
                return False, ident, "recovery window elapsed after startRecMode", None
            if snap.critical_intervention_reason:
                return False, ident, snap.critical_intervention_reason, snap.critical_intervention_reason
            if ok:
                return True, ident, "", None
            if not snap.ok:
                return False, ident, snap.transport_error or snap.error_message or last_err, None

            last_err = f"camera still settling after startRecMode (status={snap.camera_status!r})"
            now_after = self._clock.now()
            sleep_s = min(self._policy.rec_mode_settle_interval_s, max(0.0, settle_deadline - now_after))
            if sleep_s <= 0:
                return False, ident, last_err, None
            self._clock.sleep(sleep_s, wake=cancel_event)
