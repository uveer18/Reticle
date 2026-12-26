"""Integration tests across all five state machines via CaptureSession."""

from __future__ import annotations

import unittest

from phase1.engine.camera import ShutterCallOutcome, ShutterResponse
from phase1.engine.policy import Policy
from phase1.engine.recovery import UserDecision
from phase1.engine.scheduler import SchedulerMode
from phase1.engine.session import CaptureSession, InterventionRequest
from phase1.engine.state import EngineState, FrameState, MemoryTrace, RecoveryState, SchedulerState, SessionState
from phase1.tests.support import FakeClock, SimulatedCameraLink, busy_snapshot, disconnected_snapshot, ready_snapshot


class CaptureSessionIntegrationTests(unittest.TestCase):
    def test_normal_interval_session_completes_cleanly(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, act_duration_s=0.1, snapshot_duration_s=0.01)
        trace = MemoryTrace()
        finalized: list[tuple[str, FrameState]] = []

        session = CaptureSession(
            cam,
            target_frames=5,
            mode=SchedulerMode.INTERVAL,
            interval_s=10.0,
            clock=clock,
            trace=trace,
            on_frame_finalized=lambda f: finalized.append((f.frame_id, f.state)),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 5)
        self.assertEqual(summary.failed, 0)
        self.assertEqual(summary.ambiguous, 0)
        self.assertEqual(summary.finalized, 5)
        self.assertEqual(summary.missed_slots, 0)
        self.assertEqual(summary.total_retries, 0)
        self.assertEqual(len(finalized), 5)
        self.assertEqual([fid for fid, _ in finalized], ["F0001", "F0002", "F0003", "F0004", "F0005"])
        self.assertEqual(session.scheduler.state, SchedulerState.INACTIVE)
        self.assertEqual(session.engine.state, EngineState.IDLE)

    def test_retryable_rejection_recovers_via_unknown_and_retains_frame_id(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        # First two attempts of F0001 return retryable 51, third succeeds!
        cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=51))
        cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=40401))
        trace = MemoryTrace()
        finalized = []

        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=10.0,
            clock=clock,
            trace=trace,
            on_frame_finalized=lambda f: finalized.append(f),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 2)
        self.assertEqual(summary.total_retries, 2)
        self.assertEqual(finalized[0].frame_id, "F0001")
        self.assertEqual(finalized[0].shutter_attempts, 3)
        self.assertEqual(finalized[1].frame_id, "F0002")
        self.assertEqual(finalized[1].shutter_attempts, 1)
        self.assertGreaterEqual(summary.rebased_count, 1)

    def test_retry_exhaustion_finalizes_failed_and_counts_toward_n(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        # 3 definitive rejections exhaust F0001's shutter budget; F0002 succeeds.
        for _ in range(3):
            cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=51))

        finalized = []
        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
            on_frame_finalized=lambda f: finalized.append(f),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.acknowledged, 1)
        self.assertEqual(summary.finalized, 2)
        self.assertEqual(finalized[0].frame_id, "F0001")
        self.assertEqual(finalized[0].state, FrameState.FAILED)
        self.assertEqual(finalized[0].shutter_attempts, 3)

    def test_ambiguous_capture_never_retriggered_and_counts_toward_n(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.take_script.append(
            ShutterResponse(outcome=ShutterCallOutcome.AMBIGUOUS, transport_error="timeout", timed_out=True)
        )
        finalized = []
        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
            on_frame_finalized=lambda f: finalized.append(f),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.ambiguous, 1)
        self.assertEqual(summary.acknowledged, 1)
        self.assertEqual(finalized[0].frame_id, "F0001")
        self.assertEqual(finalized[0].state, FrameState.AMBIGUOUS)
        self.assertEqual(finalized[0].shutter_attempts, 1)  # NEVER retriggered!
        self.assertEqual(finalized[1].frame_id, "F0002")
        self.assertEqual(finalized[1].state, FrameState.ACKNOWLEDGED)

    def test_post_ack_readiness_failure_preserves_ack_and_recovers_for_next_frame(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        # Init snapshot succeeds (default), then after F0001 ACK, WAITING_READY gets disconnect!
        cam.take_script.append(
            ShutterResponse(outcome=ShutterCallOutcome.ACKNOWLEDGED, postview_urls=("http://cam/1.jpg",))
        )
        # Snapshot 1 = init (ready), Snapshot 2 = WAITING_READY (disconnect), Snapshot 3+ = recovery/normal (ready)
        cam.snapshot_script.append(
            cam.read_snapshot()  # Note: advances clock 0.01; let's instead just use ready_snapshot
        )
        # Reset cleanly with explicit script
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)

        cam.snapshot_script.append(ready_snapshot())       # init
        cam.snapshot_script.append(disconnected_snapshot())  # WAITING_READY after F0001 ACK
        cam.snapshot_script.append(ready_snapshot())       # recovery verifies readiness

        finalized = []
        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
            on_frame_finalized=lambda f: finalized.append(f),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 2)
        self.assertEqual(summary.post_ack_readiness_faults, 1)
        self.assertEqual(summary.successful_recoveries, 1)
        self.assertEqual(finalized[0].state, FrameState.ACKNOWLEDGED)

    def test_recovery_exhaustion_suspends_and_resumes_after_user_authorization_without_resetting_budgets(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        # F0001 attempt 1 returns retryable 51, AND camera disconnects so auto-recovery exhausts!
        def _reject_and_drop() -> ShutterResponse:
            cam.disconnected = True
            cam.discovered_candidates = []
            return ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=51)

        cam.take_script.append(_reject_and_drop)

        interventions: list[InterventionRequest] = []

        def _user_handler(req: InterventionRequest) -> UserDecision:
            interventions.append(req)
            # User fixes Wi-Fi and authorizes reconnect
            cam.disconnected = False
            return UserDecision.RECONNECT

        finalized = []
        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=10.0,
            clock=clock,
            intervention_handler=_user_handler,
            on_frame_finalized=lambda f: finalized.append(f),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(len(interventions), 1)
        self.assertEqual(interventions[0].active_frame_id, "F0001")
        self.assertEqual(summary.acknowledged, 2)
        # Frame budget was NOT reset across suspension/recovery: attempt 1 + attempt 2 = 2
        self.assertEqual(finalized[0].frame_id, "F0001")
        self.assertEqual(finalized[0].shutter_attempts, 2)
        self.assertEqual(finalized[0].retries, 1)

    def test_user_termination_while_suspended_notifies_and_resolves_in_flight(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)

        def _reject_and_drop() -> ShutterResponse:
            cam.disconnected = True
            cam.discovered_candidates = []
            return ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=51)

        cam.take_script.append(_reject_and_drop)

        notified: list = []
        session = CaptureSession(
            cam,
            target_frames=3,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
            intervention_handler=lambda _req: UserDecision.TERMINATE,
            on_abnormal_termination=lambda s: notified.append(s),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.TERMINATED)
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.acknowledged, 0)
        self.assertEqual(len(notified), 1)
        self.assertEqual(session.scheduler.state, SchedulerState.INACTIVE)
        self.assertEqual(session.recovery.state, RecoveryState.TERMINATED)

    def test_critical_storage_failure_suspends_immediately(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.storage_status = "No Media"

        seen: list[InterventionRequest] = []

        def _handler(req: InterventionRequest) -> UserDecision:
            seen.append(req)
            if len(seen) == 1:
                cam.storage_status = "Normal"
                return UserDecision.RECONNECT
            return UserDecision.TERMINATE

        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
            intervention_handler=_handler,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].critical)
        self.assertEqual(summary.acknowledged, 2)

    def test_mid_session_cancellation_prevents_further_captures(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        session: CaptureSession | None = None

        def _after_two(frame) -> None:
            if frame.sequence == 2 and session is not None:
                session.cancel("operator stop")

        session = CaptureSession(
            cam,
            target_frames=10,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
            on_frame_finalized=_after_two,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.TERMINATED)
        self.assertEqual(summary.acknowledged, 2)
        self.assertEqual(cam.shots_taken, 2)
        self.assertEqual(session.scheduler.state, SchedulerState.INACTIVE)

    def test_interval_overrun_produces_no_burst_and_completes_n_frames(self) -> None:
        clock = FakeClock(0.0)
        # Each shot takes 12s while interval is 5s -> overruns every slot, no burst!
        cam = SimulatedCameraLink(clock, act_duration_s=12.0, snapshot_duration_s=0.01)
        session = CaptureSession(
            cam,
            target_frames=4,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 4)
        self.assertGreater(summary.missed_slots, 0)
        self.assertGreater(summary.late_dispatches, 0)

    def test_mid_session_critical_storage_during_waiting_ready_suspends_without_retries(self) -> None:
        """Audit finding 3: card filling up mid-session while camera is IDLE must suspend immediately."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.snapshot_script.append(ready_snapshot(storage_status="Normal"))  # init
        cam.snapshot_script.append(ready_snapshot(storage_status="Full"))    # WAITING_READY after F0001

        seen: list[InterventionRequest] = []

        def _handler(req: InterventionRequest) -> UserDecision:
            seen.append(req)
            cam.storage_status = "Normal"
            return UserDecision.RECONNECT

        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
            intervention_handler=_handler,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].critical)
        self.assertEqual(summary.acknowledged, 2)
        self.assertEqual(summary.recovery_attempts, 1)  # only the user-authorized reconnect attempt

    def test_cancellation_during_readiness_refresh_terminates_without_shutter(self) -> None:
        """Audit finding 4: cancellation arriving during stale readiness refresh must prevent shutter."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        session: CaptureSession | None = None

        # Init ready, F0001 WAITING_READY ready, then before F0002 (5s later, stale) refresh triggers cancel
        cam.snapshot_script.append(ready_snapshot())  # init
        cam.snapshot_script.append(ready_snapshot())  # WAITING_READY for F0001

        def _refresh_and_cancel():
            assert session is not None
            session.cancel("cancelled during refresh")
            return ready_snapshot()

        cam.snapshot_script.append(_refresh_and_cancel)  # stale refresh for F0002

        session = CaptureSession(
            cam,
            target_frames=3,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.TERMINATED)
        self.assertEqual(cam.shots_taken, 1)
        self.assertEqual(summary.acknowledged, 1)
        self.assertEqual(summary.failed, 1)  # unattempted F0002 resolved cleanly on termination

    def test_cancellation_during_recovery_probe_prevents_retry_shutter(self) -> None:
        """Audit finding 4: cancellation arriving during recovery verification must prevent retry shutter."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        session: CaptureSession | None = None
        take_calls = 0

        orig_take = cam.take_picture

        def _take_once_retryable(*, timeout: float = 40.0) -> ShutterResponse:
            nonlocal take_calls
            take_calls += 1
            if take_calls == 1:
                return ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=51)
            return orig_take(timeout=timeout)

        cam.take_picture = _take_once_retryable  # type: ignore[method-assign]
        cam.snapshot_script.append(ready_snapshot())  # init

        def _cancel_during_recovery_readiness():
            assert session is not None
            session.cancel("cancelled during recovery")
            return ready_snapshot()

        cam.snapshot_script.append(_cancel_during_recovery_readiness)

        session = CaptureSession(
            cam,
            target_frames=2,
            mode=SchedulerMode.INTERVAL,
            interval_s=5.0,
            clock=clock,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.TERMINATED)
        self.assertEqual(take_calls, 1)  # retry shutter MUST NOT be admitted after cancel
        self.assertEqual(session.recovery.state, RecoveryState.TERMINATED)
        self.assertEqual(session.scheduler.state, SchedulerState.INACTIVE)
        self.assertEqual(summary.failed, 1)

    def test_raw_capture_enforced_when_camera_is_jpeg_and_settable(self) -> None:
        """Audit finding 7: session enforces RAW when camera starts in JPEG-only and supports setStillQuality."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.still_quality = "Fine"
        cam.available_still_qualities = ("RAW+JPEG", "Fine", "Standard")
        cam.can_set_still_quality = True

        session = CaptureSession(cam, target_frames=1, mode=SchedulerMode.IMMEDIATE, clock=clock)
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(cam.still_quality, "RAW+JPEG")
        self.assertEqual(summary.raw_validation["status"], "ENFORCED")

    def test_raw_capture_blocks_session_when_jpeg_only_cannot_be_changed(self) -> None:
        """Audit finding 7: session refuses to start if camera is JPEG-only and RAW cannot be set."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.still_quality = "Fine"
        cam.available_still_qualities = ("Fine", "Standard")
        cam.can_set_still_quality = False

        seen: list[InterventionRequest] = []
        session = CaptureSession(
            cam,
            target_frames=1,
            mode=SchedulerMode.IMMEDIATE,
            clock=clock,
            intervention_handler=lambda req: (seen.append(req) or UserDecision.TERMINATE),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.TERMINATED)
        self.assertEqual(cam.shots_taken, 0)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].critical)
        self.assertEqual(summary.raw_validation["status"], "NOT_RAW")

    def test_raw_capture_requires_explicit_confirmation_when_api_lacks_still_quality(self) -> None:
        """Audit finding 7: when firmware lacks stillQuality API (e.g. A7 II), require explicit operator confirmation."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.still_quality = None  # API does not expose stillQuality (matches A7 II probe)
        cam.available_still_qualities = ()

        # Without explicit confirmation -> refuses to start
        session1 = CaptureSession(
            cam,
            target_frames=1,
            mode=SchedulerMode.IMMEDIATE,
            clock=clock,
            intervention_handler=lambda _req: UserDecision.TERMINATE,
        )
        summary1 = session1.run()
        self.assertEqual(summary1.final_state, SessionState.TERMINATED)
        self.assertEqual(cam.shots_taken, 0)
        self.assertEqual(summary1.raw_validation["status"], "UNSUPPORTED_BY_API")

        # With explicit on-camera confirmation -> starts and records provenance clearly
        session2 = CaptureSession(
            cam,
            target_frames=1,
            mode=SchedulerMode.IMMEDIATE,
            clock=clock,
            raw_confirmed_on_camera=True,
        )
        summary2 = session2.run()
        self.assertEqual(summary2.final_state, SessionState.COMPLETED)
        self.assertEqual(cam.shots_taken, 1)
        self.assertEqual(summary2.raw_validation["status"], "OPERATOR_CONFIRMED")

    def test_a7ii_nested_no_media_payload_suspends_session_without_triggering_shutter(self) -> None:
        """Recorded A7 II No Media payload must suspend capture and notify user with 0 shutter calls."""
        from phase0.reticle0.rpc import RpcResult
        from phase1.engine.camera import SonyCameraLink

        def _rpc(method: str, payload: dict) -> RpcResult:
            return RpcResult(
                method=method,
                endpoint="http://127.0.0.1:10000/sony/camera",
                http_status=200,
                latency_ms=5.0,
                payload=payload,
            )

        no_media_event = [
            {"type": "availableApiList", "names": ["actTakePicture", "awaitTakePicture", "getEvent"]},
            {"type": "cameraStatus", "cameraStatus": "IDLE"},
            [
                {
                    "type": "storageInformation",
                    "storageID": "No Media",
                    "recordTarget": True,
                    "numberOfRecordableImages": -1,
                    "recordableTime": -1,
                    "storageDescription": "Storage Media",
                }
            ],
        ]
        calls: list[str] = []
        responses = [
            _rpc("getApplicationInfo", {"result": ["Smart Remote Control SR/4.30 __SAK__", "2.1.4"]}),
            _rpc("getVersions", {"result": [["1.0"]]}),
            _rpc("getMethodTypes", {"results": [["actTakePicture", [], ["string*"], "1.0"]]}),
            _rpc("getAvailableApiList", {"result": [["actTakePicture", "getEvent"]]}),
            _rpc("getEvent", {"result": no_media_event}),
        ]

        class _StubRpc:
            is_simulated = True

            def call(self, method, params=None, *, version="1.0", timeout=10.0):
                calls.append(method)
                return responses.pop(0)

        link = SonyCameraLink("http://127.0.0.1:10000/sony/camera", client_factory=lambda _ep: _StubRpc())
        seen: list[InterventionRequest] = []

        session = CaptureSession(
            link,
            target_frames=1,
            mode=SchedulerMode.IMMEDIATE,
            raw_confirmed_on_camera=True,
            intervention_handler=lambda req: (seen.append(req) or UserDecision.TERMINATE),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.TERMINATED)
        self.assertNotIn("actTakePicture", calls)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].critical)
        self.assertIn("No Media", seen[0].reason)

    def test_a7ii_init_start_rec_mode_settle_and_mid_session_recovery_preserves_frame_budgets(self) -> None:
        """Recorded A7 II NotReady->startRecMode->warming IDLE->ready IDLE at init and during mid-session recovery."""
        from phase1.engine.camera import CameraSnapshot

        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, snapshot_duration_s=0.05)

        # Init: NotReady -> startRecMode -> IDLE(act=False) -> IDLE(act=True)
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="NotReady", available_apis=frozenset({"startRecMode", "getEvent"}))
        )
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="IDLE", available_apis=frozenset({"getEvent", "stopRecMode"}))
        )
        cam.snapshot_script.append(ready_snapshot())

        # Frame 1 attempt 1 returns definitive retryable 51; during recovery camera is NotReady -> warms up -> ready!
        cam.take_script.append(ShutterResponse(outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE, error_code=51))
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="NotReady", available_apis=frozenset({"startRecMode", "getEvent"}))
        )
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="IDLE", available_apis=frozenset({"getEvent", "stopRecMode"}))
        )
        cam.snapshot_script.append(ready_snapshot())

        completed = []
        session = CaptureSession(
            cam,
            target_frames=1,
            mode=SchedulerMode.IMMEDIATE,
            clock=clock,
            on_frame_completed=lambda f: completed.append(f),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 1)
        self.assertEqual(summary.recovery_attempts, 1)  # single recovery attempt settled without re-attempting
        # Frame budget was NOT reset across startRecMode settling: attempt 1 (51) + attempt 2 (ACK) = 2
        self.assertEqual(completed[0].frame_id, "F0001")
        self.assertEqual(completed[0].shutter_attempts, 2)
        self.assertEqual(completed[0].retries, 1)


if __name__ == "__main__":
    unittest.main()
