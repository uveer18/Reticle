"""Deterministic tests for CaptureEngine (diagram 01)."""

from __future__ import annotations

import threading
import unittest

from phase1.engine.camera import CameraSnapshot, ShutterCallOutcome, ShutterResponse
from phase1.engine.engine import ActiveTransactionError, CaptureEngine
from phase1.engine.frame import LogicalFrame
from phase1.engine.policy import Policy
from phase1.engine.state import EngineState, FrameState, MemoryTrace
from phase1.tests.support import (
    DEFAULT_AVAILABLE_APIS,
    FakeClock,
    SimulatedCameraLink,
    busy_snapshot,
    disconnected_snapshot,
    ready_snapshot,
)


class CaptureEngineTests(unittest.TestCase):
    def test_initializes_in_unknown_and_requires_readiness_before_capture(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        trace = MemoryTrace()
        engine = CaptureEngine(cam, clock=clock, trace=trace)

        self.assertEqual(engine.state, EngineState.UNKNOWN)
        frame = LogicalFrame("F0001", 1, trace=trace, now=clock.now)
        res = engine.execute_capture(frame)
        self.assertTrue(res.needs_recovery)
        self.assertEqual(frame.state, FrameState.PENDING)
        self.assertEqual(cam.shots_taken, 0)

        ok, _ = engine.verify_readiness()
        self.assertTrue(ok)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertTrue(engine.is_readiness_fresh)

    def test_normal_short_capture_lifecycle(self) -> None:
        clock = FakeClock(10.0)
        cam = SimulatedCameraLink(clock, act_duration_s=0.05, snapshot_duration_s=0.01)
        trace = MemoryTrace()
        engine = CaptureEngine(cam, clock=clock, trace=trace)
        engine.verify_readiness()

        frame = LogicalFrame("F0001", 1, trace=trace, now=clock.now)
        ack_seen: list[str] = []
        res = engine.execute_capture(frame, on_acknowledged=lambda f: ack_seen.append(f.frame_id))

        self.assertEqual(res.frame_state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res.engine_state, EngineState.IDLE)
        self.assertFalse(res.needs_recovery)
        self.assertEqual(ack_seen, ["F0001"])
        self.assertEqual(frame.api_requests, 2)  # actTakePicture + 1 WAITING_READY snapshot
        self.assertEqual(
            [t[:2] for t in trace.transitions("engine")],
            [
                ("UNKNOWN", "IDLE"),
                ("IDLE", "CAPTURING"),
                ("CAPTURING", "WAITING_READY"),
                ("WAITING_READY", "IDLE"),
            ],
        )

    def test_long_exposure_30s_under_five_api_requests(self) -> None:
        """NFR 3: Handle a 30-second exposure within fewer than five normal-path API requests."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, shutter_speed='30"', exposure_s=30.0, act_duration_s=15.0, await_duration_s=16.0)
        cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.STILL_CAPTURING, error_code=40403))
        cam.await_script.append(
            ShutterResponse(outcome=ShutterCallOutcome.ACKNOWLEDGED, postview_urls=("http://cam/IMG0001.JPG",))
        )
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        # Even if readiness went stale (> 500 ms), total must still be < 5 calls.
        clock.advance(1.0)
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)

        self.assertEqual(res.frame_state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res.engine_state, EngineState.IDLE)
        self.assertLess(frame.api_requests, 5)
        self.assertEqual(frame.api_requests, 4)  # refresh + act + await + waiting_ready

    def test_stale_readiness_refreshed_and_lost_transitions_to_unknown(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        trace = MemoryTrace()
        engine = CaptureEngine(cam, clock=clock, trace=trace)
        engine.verify_readiness()

        # Advance past 500 ms freshness window
        clock.advance(0.6)
        self.assertFalse(engine.is_readiness_fresh)

        # Next snapshot shows StillSaving -> readiness lost, shutter never fired
        cam.snapshot_script.append(busy_snapshot("StillSaving"))
        frame = LogicalFrame("F0001", 1, trace=trace, now=clock.now)
        res = engine.execute_capture(frame)

        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertEqual(frame.state, FrameState.PENDING)
        self.assertEqual(frame.shutter_attempts, 0)
        self.assertTrue(res.needs_recovery)
        self.assertFalse(res.shutter_attempted)

    def test_definitive_retryable_rejection_leaves_frame_pending_for_recovery(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.take_script.append(
            ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=51, error_message="Busy")
        )
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)

        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertEqual(frame.state, FrameState.PENDING)
        self.assertTrue(res.needs_recovery)
        self.assertTrue(res.retryable_rejection)
        self.assertEqual(frame.shutter_attempts, 1)

    def test_definitive_rejection_on_final_shutter_attempt_finalizes_failed(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        policy = Policy(max_shutter_attempts=1)
        cam.take_script.append(
            ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=40401, error_message="Not Ready")
        )
        engine = CaptureEngine(cam, policy=policy, clock=clock)
        engine.verify_readiness()

        frame = LogicalFrame("F0001", 1, policy=policy, now=clock.now)
        res = engine.execute_capture(frame)

        self.assertEqual(frame.state, FrameState.FAILED)
        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertFalse(res.retryable_rejection)

    def test_ambiguous_act_and_await_never_retrigger(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.take_script.append(
            ShutterResponse(outcome=ShutterCallOutcome.AMBIGUOUS, transport_error="timeout", timed_out=True)
        )
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        f1 = LogicalFrame("F0001", 1, now=clock.now)
        res1 = engine.execute_capture(f1)
        self.assertEqual(f1.state, FrameState.AMBIGUOUS)
        self.assertEqual(res1.engine_state, EngineState.UNKNOWN)
        self.assertFalse(res1.retryable_rejection)

        # Now test 40403 followed by error on awaitTakePicture -> MUST be AMBIGUOUS, not retryable!
        engine.verify_readiness()
        cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.STILL_CAPTURING, error_code=40403))
        cam.await_script.append(ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=40401))

        f2 = LogicalFrame("F0002", 2, now=clock.now)
        res2 = engine.execute_capture(f2)
        self.assertEqual(f2.state, FrameState.AMBIGUOUS)
        self.assertEqual(res2.engine_state, EngineState.UNKNOWN)
        self.assertFalse(res2.retryable_rejection)

    def test_waiting_ready_capped_exponential_backoff_and_timeout_preserves_ack(self) -> None:
        clock = FakeClock(0.0)
        # Always busy during WAITING_READY
        cam = SimulatedCameraLink(clock, snapshot_duration_s=0.0, ready_polls_after_ack=100)
        # Allow enough frame requests so the 60s timeout hits before 20 calls?
        # With backoff 0.25, 0.5, 1, 2, 4, 4, ...: 1+1+1+1+15*4 = 63.75s in ~19 calls!
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)

        # ACK MUST be preserved even though WAITING_READY failed!
        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)
        self.assertIsNotNone(frame.readiness_fault_after_ack)
        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertTrue(res.needs_recovery)
        self.assertLessEqual(frame.api_requests, 20)
        # Verify backoff started at 0.25 and capped at 4.0
        self.assertEqual(clock.sleeps[0], 0.25)
        self.assertEqual(clock.sleeps[1], 0.5)
        self.assertEqual(clock.sleeps[2], 1.0)
        self.assertEqual(clock.sleeps[3], 2.0)
        self.assertEqual(clock.sleeps[4], 4.0)
        self.assertEqual(max(clock.sleeps), 4.0)

    def test_waiting_ready_contradictory_state_and_disconnect_preserve_ack(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        # Contradictory snapshot in WAITING_READY
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="StillSaving", available_apis=DEFAULT_AVAILABLE_APIS)
        )
        f1 = LogicalFrame("F0001", 1, now=clock.now)
        res1 = engine.execute_capture(f1)
        self.assertEqual(f1.state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res1.engine_state, EngineState.UNKNOWN)
        self.assertTrue(res1.needs_recovery)

        # Disconnect in WAITING_READY
        engine.verify_readiness()
        cam.snapshot_script.append(disconnected_snapshot())
        f2 = LogicalFrame("F0002", 2, now=clock.now)
        res2 = engine.execute_capture(f2)
        self.assertEqual(f2.state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res2.engine_state, EngineState.UNKNOWN)
        self.assertTrue(res2.needs_recovery)

    def test_single_active_transaction_enforced(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        nested_error: list[Exception] = []

        def _reenter() -> ShutterResponse:
            f2 = LogicalFrame("F0002", 2, now=clock.now)
            try:
                engine.execute_capture(f2)
            except Exception as exc:  # noqa: BLE001
                nested_error.append(exc)
            return ShutterResponse(outcome=ShutterCallOutcome.ACKNOWLEDGED, postview_urls=("http://cam/1.jpg",))

        cam.take_script.append(_reenter)
        f1 = LogicalFrame("F0001", 1, now=clock.now)
        engine.execute_capture(f1)

        self.assertEqual(len(nested_error), 1)
        self.assertIsInstance(nested_error[0], ActiveTransactionError)

    def test_cancellation_during_waiting_ready_exits_promptly(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, ready_polls_after_ack=50)
        cancel = threading.Event()
        clock.on_sleep = lambda _d, _t: cancel.set()

        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame, cancel_event=cancel)

        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertFalse(res.needs_recovery)
        self.assertEqual(len(clock.sleeps), 1)

    def test_repeated_immediate_40403_uses_exposure_aware_pacing_without_budget_exhaustion(self) -> None:
        """Audit finding 1: immediate 40403 responses must not spin-exhaust the 20-call budget."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(
            clock,
            shutter_speed='30"',
            exposure_s=30.0,
            act_duration_s=0.02,
            await_duration_s=0.01,
            snapshot_duration_s=0.01,
        )
        cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.STILL_CAPTURING, error_code=40403))

        # Camera returns immediate 40403 until virtual t >= 30.0s, then acknowledges.
        def _await_until_30s(*, timeout: float = 60.0) -> ShutterResponse:
            clock.advance(0.01)
            if clock.now() < 30.0:
                return ShutterResponse(outcome=ShutterCallOutcome.STILL_CAPTURING, error_code=40403)
            return ShutterResponse(
                outcome=ShutterCallOutcome.ACKNOWLEDGED,
                postview_urls=("http://cam/IMG0001.JPG",),
            )

        cam.await_picture = _await_until_30s  # type: ignore[method-assign]

        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)

        self.assertEqual(res.frame_state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res.engine_state, EngineState.IDLE)
        self.assertGreaterEqual(clock.now(), 30.0)
        self.assertLess(frame.api_requests, 20)
        self.assertGreater(len(clock.sleeps), 0)

    def test_immediate_40403_hits_capture_deadline_rather_than_burning_budget_early(self) -> None:
        """Audit finding 1: continuous immediate 40403 should hit the exposure-aware deadline, not exhaust budget at t<5s."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(
            clock,
            shutter_speed='30"',
            exposure_s=30.0,
            act_duration_s=0.02,
            await_duration_s=0.01,
        )
        cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.STILL_CAPTURING, error_code=40403))
        cam.await_picture = lambda *, timeout=60.0: (  # type: ignore[method-assign]
            clock.advance(0.01) and ShutterResponse(outcome=ShutterCallOutcome.STILL_CAPTURING, error_code=40403)
        )

        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)

        self.assertEqual(res.frame_state, FrameState.AMBIGUOUS)
        self.assertGreaterEqual(clock.now(), 100.0)  # exposure-aware deadline = 30 + 2.5*30 = 105s
        self.assertLessEqual(frame.api_requests, 20)

    def test_waiting_ready_caps_blocking_network_timeout_to_60s_deadline(self) -> None:
        """Audit finding 2: WAITING_READY must cap read_snapshot timeout so blocking I/O cannot overshoot 60s."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, act_duration_s=0.0, snapshot_duration_s=0.0)
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        t_ack_start = clock.now()
        observed_timeouts: list[float] = []

        # Each read_snapshot blocks for min(timeout, 9.0) seconds while returning StillSaving
        def _blocking_snapshot(*, timeout: float = 10.0) -> CameraSnapshot:
            observed_timeouts.append(timeout)
            clock.advance(min(timeout, 9.0))
            return busy_snapshot("StillSaving")

        cam.read_snapshot = _blocking_snapshot  # type: ignore[method-assign]
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)

        elapsed_waiting = clock.now() - t_ack_start
        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertTrue(res.needs_recovery)
        self.assertLessEqual(elapsed_waiting, 60.0 + 1e-6)
        # Final call near deadline must have received a capped timeout < 10.0s
        self.assertLess(observed_timeouts[-1], 10.0)

    def test_waiting_ready_rejects_late_ready_after_60s_deadline(self) -> None:
        """Audit finding 2: if a blocking call overshoots 60s, WAITING_READY must time out rather than succeed late."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, act_duration_s=0.0, snapshot_duration_s=0.0)
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        def _overshooting_ready(*, timeout: float = 10.0) -> CameraSnapshot:
            clock.advance(61.0)
            return ready_snapshot()

        cam.read_snapshot = _overshooting_ready  # type: ignore[method-assign]
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)

        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertTrue(res.needs_recovery)

    def test_critical_storage_overrides_idle_readiness_and_waiting_ready(self) -> None:
        """Audit finding 3: IDLE + actTakePicture with critical storage must never be treated as ready."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.storage_status = "Memory Full"
        engine = CaptureEngine(cam, clock=clock)

        ok, snap = engine.verify_readiness()
        self.assertFalse(ok)
        self.assertIsNotNone(snap.critical_intervention_reason)
        self.assertEqual(engine.state, EngineState.UNKNOWN)

        # Now start normal, fire frame 1, and card becomes full during WAITING_READY
        cam.storage_status = "Normal"
        ok, _ = engine.verify_readiness()
        self.assertTrue(ok)
        cam.snapshot_script.append(ready_snapshot(storage_status="Full"))

        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame)
        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)
        self.assertEqual(res.engine_state, EngineState.UNKNOWN)
        self.assertIsNotNone(res.critical_intervention)

    def test_cancellation_before_capture_prevents_shutter_admission(self) -> None:
        """Audit finding 4: pre-cancelled execution must never admit a shutter."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()

        cancel = threading.Event()
        cancel.set()
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame, cancel_event=cancel)

        self.assertFalse(res.shutter_attempted)
        self.assertEqual(frame.shutter_attempts, 0)
        self.assertEqual(cam.shots_taken, 0)

    def test_cancellation_during_stale_readiness_refresh_prevents_shutter_admission(self) -> None:
        """Audit finding 4: cancellation during readiness refresh must prevent entering CAPTURING."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        engine = CaptureEngine(cam, clock=clock)
        engine.verify_readiness()
        clock.advance(1.0)  # readiness now stale

        cancel = threading.Event()

        def _refresh_then_cancel() -> CameraSnapshot:
            cancel.set()
            return ready_snapshot()

        cam.snapshot_script.append(_refresh_then_cancel)
        frame = LogicalFrame("F0001", 1, now=clock.now)
        res = engine.execute_capture(frame, cancel_event=cancel)

        self.assertFalse(res.shutter_attempted)
        self.assertEqual(frame.shutter_attempts, 0)
        self.assertEqual(cam.shots_taken, 0)


if __name__ == "__main__":
    unittest.main()
