"""1,000-frame endurance tests (NFR 1) and Phase 0 HTTP simulator integration tests.

All tests in this module are explicitly SIMULATED validations and do not replace
physical Sony A7 II hardware validation.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from phase0.reticle0 import sim as phase0_sim
from phase0.reticle0.recorder import Recorder
from phase1.engine.camera import ShutterCallOutcome, ShutterResponse, SonyCameraLink
from phase1.engine.policy import Policy
from phase1.engine.scheduler import SchedulerMode
from phase1.engine.session import CaptureSession
from phase1.engine.state import FrameState, MemoryTrace, SessionState
from phase1.tests.support import FakeClock, SimulatedCameraLink


class EnduranceTests(unittest.TestCase):
    def test_1000_frame_interval_endurance_with_injected_faults(self) -> None:
        """NFR 1: 1,000 consecutive logical frames with periodic retries, ambiguity, and post-ACK polling."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(
            clock,
            act_duration_s=0.05,
            snapshot_duration_s=0.005,
            ready_polls_after_ack=2,
        )
        # Bounded trace (500 records) verifies bounded memory over long runs.
        trace = MemoryTrace(limit=500)
        finalized_ids: set[str] = set()
        completed_api_counts: dict[str, int] = {}
        pre_ack_api_counts: dict[str, int] = {}

        # Deterministic fault injection on take_picture:
        # - Every 100th call: definitive retryable 51 (recovers and succeeds on attempt 2)
        # - Every 250th call: ambiguous transport timeout (finalized AMBIGUOUS, never retriggered)
        call_counter = 0
        orig_take = cam.take_picture

        def _faulty_take(*, timeout: float = 40.0) -> ShutterResponse:
            nonlocal call_counter
            call_counter += 1
            if call_counter % 250 == 0:
                return ShutterResponse(
                    outcome=ShutterCallOutcome.AMBIGUOUS,
                    transport_error="simulated timeout",
                    timed_out=True,
                )
            if call_counter % 100 == 0:
                return ShutterResponse(
                    outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE,
                    error_code=51,
                    error_message="simulated busy",
                )
            return orig_take(timeout=timeout)

        cam.take_picture = _faulty_take  # type: ignore[method-assign]

        def _on_finalized(frame) -> None:
            self.assertNotIn(frame.frame_id, finalized_ids)
            finalized_ids.add(frame.frame_id)
            pre_ack_api_counts[frame.frame_id] = frame.api_requests

        def _on_completed(frame) -> None:
            self.assertNotIn(frame.frame_id, completed_api_counts)
            completed_api_counts[frame.frame_id] = frame.api_requests

        session = CaptureSession(
            cam,
            target_frames=1000,
            mode=SchedulerMode.INTERVAL,
            interval_s=2.0,
            clock=clock,
            trace=trace,
            on_frame_finalized=_on_finalized,
            on_frame_completed=_on_completed,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.finalized, 1000)
        self.assertEqual(len(finalized_ids), 1000)
        self.assertEqual(len(completed_api_counts), 1000)
        self.assertEqual(summary.failed, 0)
        self.assertGreater(summary.ambiguous, 0)
        self.assertGreater(summary.total_retries, 0)
        self.assertEqual(summary.acknowledged + summary.ambiguous + summary.failed, 1000)

        # Audit finding 6: complete per-frame API consumption MUST include post-ACK WAITING_READY polls.
        max_api_per_frame = max(completed_api_counts.values())
        self.assertEqual(sum(completed_api_counts.values()), summary.total_api_requests)
        self.assertEqual(max_api_per_frame, summary.max_api_requests_per_frame)
        self.assertLessEqual(max_api_per_frame, 20)
        # With ready_polls_after_ack=2, every ACK frame spent >= 3 additional post-ACK readiness polls
        ack_post_deltas = [
            completed_api_counts[fid] - pre_ack_api_counts[fid]
            for fid in completed_api_counts
            if completed_api_counts[fid] > pre_ack_api_counts[fid]
        ]
        self.assertEqual(len(ack_post_deltas), summary.acknowledged)
        self.assertTrue(all(delta >= 3 for delta in ack_post_deltas))
        self.assertLessEqual(len(trace.records), 500)
        self.assertTrue(summary.simulated)

    def test_1000_frame_immediate_mode_endurance(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(
            clock,
            act_duration_s=0.02,
            snapshot_duration_s=0.002,
            ready_polls_after_ack=1,
        )
        completed_api: list[int] = []
        session = CaptureSession(
            cam,
            target_frames=1000,
            mode=SchedulerMode.IMMEDIATE,
            auto_refill_immediate=True,
            clock=clock,
            on_frame_completed=lambda f: completed_api.append(f.api_requests),
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 1000)
        self.assertEqual(summary.finalized, 1000)
        self.assertEqual(summary.failed, 0)
        self.assertEqual(summary.ambiguous, 0)
        self.assertEqual(cam.shots_taken, 1000)
        self.assertEqual(len(completed_api), 1000)
        self.assertEqual(sum(completed_api), summary.total_api_requests)
        # 1 actTakePicture + 2 WAITING_READY snapshots (1 busy + 1 idle) = 3 calls per frame
        self.assertTrue(all(calls >= 3 for calls in completed_api))
        self.assertLessEqual(summary.max_api_requests_per_frame, 20)


class Phase0HttpSimulatorIntegrationTests(unittest.TestCase):
    """End-to-end test over real HTTP using Phase 0's ``reticle0.sim`` server."""

    def setUp(self) -> None:
        phase0_sim.CAMERA.reset()
        phase0_sim.CAMERA.fast_mode = True
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), phase0_sim.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.tmp.cleanup()

    def test_sony_camera_link_runs_session_over_http_against_phase0_sim(self) -> None:
        endpoint = f"http://127.0.0.1:{self.port}/sony/camera"
        trace_path = Path(self.tmp.name) / "trace.jsonl"
        recorder = Recorder(trace_path, echo=False, simulated=True)
        link = SonyCameraLink(endpoint, recorder=recorder)

        # Phase 0's A7 II simulator does not expose stillQuality API: without explicit
        # on-camera RAW confirmation, session must refuse to start.
        unconfirmed = CaptureSession(
            link,
            target_frames=1,
            mode=SchedulerMode.IMMEDIATE,
            auto_refill_immediate=True,
            trace=recorder,
        )
        unconfirmed_summary = unconfirmed.run()
        self.assertEqual(unconfirmed_summary.final_state, SessionState.TERMINATED)
        self.assertEqual(unconfirmed_summary.raw_validation["status"], "UNSUPPORTED_BY_API")

        session = CaptureSession(
            link,
            target_frames=3,
            mode=SchedulerMode.IMMEDIATE,
            auto_refill_immediate=True,
            raw_confirmed_on_camera=True,
            trace=recorder,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 3)
        self.assertEqual(summary.finalized, 3)
        self.assertEqual(summary.raw_validation["status"], "OPERATOR_CONFIRMED")
        self.assertTrue(summary.simulated)
        self.assertTrue(trace_path.exists())
        lines = trace_path.read_text(encoding="utf-8").splitlines()
        self.assertGreater(len(lines), 10)

    def test_sony_camera_link_handles_long_exposure_40403_over_http(self) -> None:
        phase0_sim.CAMERA.shutter = '2"'
        endpoint = f"http://127.0.0.1:{self.port}/sony/camera"
        recorder = Recorder(Path(self.tmp.name) / "long.jsonl", echo=False, simulated=True)
        link = SonyCameraLink(endpoint, recorder=recorder)

        session = CaptureSession(
            link,
            target_frames=1,
            mode=SchedulerMode.IMMEDIATE,
            auto_refill_immediate=True,
            raw_confirmed_on_camera=True,
            trace=recorder,
        )
        summary = session.run()

        self.assertEqual(summary.final_state, SessionState.COMPLETED)
        self.assertEqual(summary.acknowledged, 1)
        # 1 actTakePicture (40403) + 3 awaitTakePicture (sim pending_awaits=3) + 1 WAITING_READY snapshot = 5
        self.assertLessEqual(summary.total_api_requests, 6)


if __name__ == "__main__":
    unittest.main()
