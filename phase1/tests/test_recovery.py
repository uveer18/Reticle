"""Deterministic tests for RecoveryManager (diagram 03)."""

from __future__ import annotations

import threading
import unittest

from phase1.engine.camera import CameraIdentity, EndpointCandidate
from phase1.engine.engine import CaptureEngine
from phase1.engine.policy import Policy
from phase1.engine.recovery import RecoveryManager, RecoveryOutcome, UserDecision
from phase1.engine.state import EngineState, MemoryTrace, RecoveryState
from phase1.tests.support import FakeClock, SimulatedCameraLink


class RecoveryManagerTests(unittest.TestCase):
    def test_cached_endpoint_tried_first_and_recovers_without_discovery(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        trace = MemoryTrace()
        engine = CaptureEngine(cam, clock=clock, trace=trace)
        mgr = RecoveryManager(cam, engine, clock=clock, trace=trace)

        expected = CameraIdentity(
            endpoint=cam.endpoint,
            application_name=cam.application_name,
            model_name=cam.model_name,
        )
        res = mgr.recover("transient fault", expected_identity=expected, cached_endpoint=cam.endpoint)

        self.assertEqual(res.outcome, RecoveryOutcome.RECOVERED)
        self.assertEqual(res.attempts, 1)
        self.assertEqual(mgr.state, RecoveryState.INACTIVE)
        self.assertEqual(engine.state, EngineState.IDLE)
        # No SSDP discovery needed when cached endpoint succeeds
        self.assertFalse(any(c["op"] == "discover" for c in cam.calls))

    def test_falls_back_to_rediscovery_and_verifies_camera_identity(self) -> None:
        clock = FakeClock(0.0)
        old_ep = "http://192.168.122.1:8080/sony/camera"
        wrong_ep = "http://192.168.122.9:8080/sony/camera"
        new_ep = "http://192.168.122.2:8080/sony/camera"

        cam = SimulatedCameraLink(clock, endpoint=old_ep, model_name="ILCE-7M2")
        cam.unreachable_endpoints.add(old_ep)
        cam.endpoint_identities[wrong_ep] = CameraIdentity(
            endpoint=wrong_ep, application_name="Smart Remote Control", model_name="ILCE-6000"
        )
        cam.endpoint_identities[new_ep] = CameraIdentity(
            endpoint=new_ep, application_name="Smart Remote Control", model_name="ILCE-7M2"
        )
        cam.discovered_candidates = [
            EndpointCandidate(endpoint=wrong_ep, model_name="ILCE-6000"),
            EndpointCandidate(endpoint=new_ep, model_name="ILCE-7M2"),
        ]

        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)
        expected = CameraIdentity(endpoint=old_ep, application_name="Smart Remote Control", model_name="ILCE-7M2")

        res = mgr.recover("ip changed", expected_identity=expected, cached_endpoint=old_ep)
        self.assertEqual(res.outcome, RecoveryOutcome.RECOVERED)
        self.assertEqual(res.endpoint, new_ep)
        self.assertEqual(cam.endpoint, new_ep)
        self.assertEqual(engine.state, EngineState.IDLE)

    def test_exhausts_after_three_attempts_and_awaits_user(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.disconnected = True
        cam.discovered_candidates = []
        trace = MemoryTrace()
        engine = CaptureEngine(cam, clock=clock, trace=trace)
        mgr = RecoveryManager(cam, engine, clock=clock, trace=trace)

        res = mgr.recover("wifi drop", expected_identity=None, cached_endpoint=cam.endpoint)
        self.assertEqual(res.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertEqual(res.attempts, 3)
        self.assertEqual(mgr.state, RecoveryState.AWAITING_USER)
        self.assertLessEqual(res.elapsed_s, 60.0)
        self.assertEqual(
            [t[:2] for t in trace.transitions("recovery")],
            [
                ("INACTIVE", "RECOVERING"),
                ("RECOVERING", "RECOVERING"),
                ("RECOVERING", "RECOVERING"),
                ("RECOVERING", "AWAITING_USER"),
            ],
        )

        # User fixes Wi-Fi and authorizes reconnect
        cam.disconnected = False
        res2 = mgr.handle_user_decision(
            UserDecision.RECONNECT,
            expected_identity=None,
            cached_endpoint=cam.endpoint,
        )
        self.assertEqual(res2.outcome, RecoveryOutcome.RECOVERED)
        self.assertEqual(mgr.state, RecoveryState.INACTIVE)
        self.assertEqual(engine.state, EngineState.IDLE)

    def test_respects_60_second_window_even_if_fewer_than_three_attempts(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.disconnected = True
        cam.discovered_candidates = []
        # Delays (0, 35, 35) mean attempt 3 would exceed 60s window!
        policy = Policy(recovery_attempt_delays_s=(0.0, 35.0, 35.0))
        engine = CaptureEngine(cam, policy=policy, clock=clock)
        mgr = RecoveryManager(cam, engine, policy=policy, clock=clock)

        res = mgr.recover("slow outage", expected_identity=None, cached_endpoint=cam.endpoint)
        self.assertEqual(res.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertEqual(res.attempts, 2)
        self.assertLess(res.elapsed_s, 60.0)

    def test_critical_intervention_suspends_immediately_without_retries(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)

        res = mgr.recover(
            "storage requires intervention: No Media",
            expected_identity=None,
            cached_endpoint=cam.endpoint,
            critical=True,
        )
        self.assertEqual(res.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertTrue(res.critical_intervention)
        self.assertEqual(res.attempts, 0)
        self.assertEqual(mgr.state, RecoveryState.AWAITING_USER)

        # User chooses terminate
        res2 = mgr.handle_user_decision(
            UserDecision.TERMINATE,
            expected_identity=None,
            cached_endpoint=cam.endpoint,
        )
        self.assertEqual(res2.outcome, RecoveryOutcome.TERMINATED)
        self.assertEqual(mgr.state, RecoveryState.TERMINATED)

    def test_cancellation_during_recovery_terminates_cleanly(self) -> None:
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.disconnected = True
        cam.discovered_candidates = []
        cancel = threading.Event()
        clock.on_sleep = lambda _d, _t: cancel.set()

        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)
        res = mgr.recover("disconnect", expected_identity=None, cached_endpoint=cam.endpoint, cancel_event=cancel)

        self.assertEqual(res.outcome, RecoveryOutcome.TERMINATED)
        self.assertEqual(mgr.state, RecoveryState.TERMINATED)
        self.assertEqual(res.attempts, 1)


if __name__ == "__main__":
    unittest.main()
