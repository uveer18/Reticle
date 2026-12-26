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
            endpoint=wrong_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-6000",
            udn="uuid:00000000-0000-1000-8000-600000000000",
        )
        cam.endpoint_identities[new_ep] = CameraIdentity(
            endpoint=new_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-720000000001",
        )
        cam.discovered_candidates = [
            EndpointCandidate(endpoint=wrong_ep, model_name="ILCE-6000"),
            EndpointCandidate(endpoint=new_ep, model_name="ILCE-7M2"),
        ]

        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)
        expected = CameraIdentity(
            endpoint=old_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-720000000001",
        )

        res = mgr.recover("ip changed", expected_identity=expected, cached_endpoint=old_ep)
        self.assertEqual(res.outcome, RecoveryOutcome.RECOVERED)
        self.assertEqual(res.endpoint, new_ep)
        self.assertEqual(cam.endpoint, new_ep)
        self.assertEqual(engine.state, EngineState.IDLE)

    def test_rediscovery_rejects_different_camera_of_same_model_without_matching_udn(self) -> None:
        """Audit finding 5: recovery must reject another ILCE-7M2 whose UDN differs (or lacks UDN on a new IP)."""
        clock = FakeClock(0.0)
        old_ep = "http://192.168.122.1:8080/sony/camera"
        impostor_ep = "http://192.168.122.8:8080/sony/camera"
        real_new_ep = "http://192.168.122.2:8080/sony/camera"

        cam = SimulatedCameraLink(clock, endpoint=old_ep, model_name="ILCE-7M2")
        cam.unreachable_endpoints.add(old_ep)
        cam.endpoint_identities[impostor_ep] = CameraIdentity(
            endpoint=impostor_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-bbbbbbbbbbbb",
        )
        cam.endpoint_identities[real_new_ep] = CameraIdentity(
            endpoint=real_new_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-aaaaaaaaaaaa",
        )
        cam.discovered_candidates = [
            EndpointCandidate(endpoint=impostor_ep, model_name="ILCE-7M2"),
            EndpointCandidate(endpoint=real_new_ep, model_name="ILCE-7M2"),
        ]

        expected = CameraIdentity(
            endpoint=old_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-aaaaaaaaaaaa",
        )
        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)

        res = mgr.recover("ip changed", expected_identity=expected, cached_endpoint=old_ep)
        self.assertEqual(res.outcome, RecoveryOutcome.RECOVERED)
        self.assertEqual(res.endpoint, real_new_ep)

        # Now test when ONLY an impostor same-model camera exists -> must NOT recover!
        cam2 = SimulatedCameraLink(clock, endpoint=old_ep, model_name="ILCE-7M2")
        cam2.unreachable_endpoints.add(old_ep)
        cam2.endpoint_identities[impostor_ep] = CameraIdentity(
            endpoint=impostor_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
        )
        cam2.discovered_candidates = [EndpointCandidate(endpoint=impostor_ep, model_name="ILCE-7M2")]
        weak_expected = CameraIdentity(
            endpoint=old_ep,
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
        )
        engine2 = CaptureEngine(cam2, clock=clock)
        mgr2 = RecoveryManager(cam2, engine2, clock=clock)
        res2 = mgr2.recover("ip changed without udn", expected_identity=weak_expected, cached_endpoint=old_ep)
        self.assertEqual(res2.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertEqual(engine2.state, EngineState.UNKNOWN)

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

    def test_recovery_strict_60s_deadline_across_blocking_network_calls(self) -> None:
        """Audit finding 2: blocking network probes in recovery must be bounded to 60s and stop before rediscovery if expired."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        cam.discovered_candidates = [
            EndpointCandidate(endpoint="http://192.168.122.2:8080/sony/camera", model_name="ILCE-7M2")
        ]
        discover_called = 0
        observed_timeouts: list[float] = []

        def _slow_verify_identity(*, timeout: float = 10.0):
            observed_timeouts.append(timeout)
            clock.advance(min(timeout, 40.0))
            return None, "timeout"

        def _slow_discover(*, timeout: float = 10.0):
            nonlocal discover_called
            discover_called += 1
            observed_timeouts.append(timeout)
            clock.advance(min(timeout, 25.0))
            return list(cam.discovered_candidates)

        cam.verify_identity = _slow_verify_identity  # type: ignore[method-assign]
        cam.discover = _slow_discover  # type: ignore[method-assign]

        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)
        res = mgr.recover("stalled link", expected_identity=None, cached_endpoint=cam.endpoint)

        self.assertEqual(res.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertEqual(mgr.state, RecoveryState.AWAITING_USER)
        self.assertLessEqual(res.elapsed_s, 60.0 + 1e-6)
        self.assertTrue(all(t <= 10.0 for t in observed_timeouts))
        # Final call near the 60s boundary must be capped below status_timeout_s (10s)
        self.assertLess(observed_timeouts[-1], 10.0)
        # 60s window elapsed during attempt 2, so attempt 3 must not run
        self.assertEqual(res.attempts, 2)

    def test_recovery_skips_rediscovery_when_cached_probe_exhausts_60s_window(self) -> None:
        """Audit finding 2: if cached-endpoint probe consumes the 60s window, rediscovery must not start."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)
        discover_called = 0

        def _huge_verify(*, timeout: float = 10.0):
            clock.advance(60.0)
            return None, "timeout"

        def _count_discover(*, timeout: float = 10.0):
            nonlocal discover_called
            discover_called += 1
            return []

        cam.verify_identity = _huge_verify  # type: ignore[method-assign]
        cam.discover = _count_discover  # type: ignore[method-assign]

        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)
        res = mgr.recover("cached stall", expected_identity=None, cached_endpoint=cam.endpoint)

        self.assertEqual(res.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertEqual(discover_called, 0)
        self.assertEqual(res.attempts, 1)

    def test_recovery_rejects_late_success_past_60s_deadline(self) -> None:
        """Audit finding 2: if a blocking call overshoots 60s, recovery must NOT succeed late."""
        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock)

        orig_verify = cam.verify_identity

        def _late_verify(*, timeout: float = 10.0):
            clock.advance(61.0)
            return orig_verify()

        cam.verify_identity = _late_verify  # type: ignore[method-assign]
        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)
        res = mgr.recover("very slow reconnect", expected_identity=None, cached_endpoint=cam.endpoint)

        self.assertEqual(res.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertEqual(engine.state, EngineState.UNKNOWN)

    def test_a7ii_start_rec_mode_settles_within_single_recovery_attempt(self) -> None:
        """Recorded A7 II 09-wifi-drop-idle sequence: NotReady -> startRecMode -> IDLE(act=False) -> IDLE(act=True).

        Settling must succeed inside the SAME recovery attempt (attempts == 1, no RECOVERING self-loop).
        """
        from phase1.engine.camera import CameraSnapshot
        from phase1.tests.support import ready_snapshot

        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, snapshot_duration_s=0.05)
        trace = MemoryTrace()
        # Exact recorded sequence from 09-wifi-drop-idle-trace.jsonl:
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="NotReady", available_apis=frozenset({"startRecMode", "getEvent"}))
        )
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="IDLE", available_apis=frozenset({"getEvent", "stopRecMode"}))  # nApi=29, act=False
        )
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="IDLE", available_apis=frozenset({"getEvent", "stopRecMode"}))  # still warming
        )
        cam.snapshot_script.append(ready_snapshot())  # nApi=68, act=True

        engine = CaptureEngine(cam, clock=clock, trace=trace)
        mgr = RecoveryManager(cam, engine, clock=clock, trace=trace)
        res = mgr.recover("wifi reconnect", expected_identity=None, cached_endpoint=cam.endpoint)

        self.assertEqual(res.outcome, RecoveryOutcome.RECOVERED)
        self.assertEqual(res.attempts, 1)  # MUST NOT start a new recovery attempt
        self.assertEqual(mgr.total_attempts, 1)
        self.assertEqual(engine.state, EngineState.IDLE)
        self.assertEqual(
            [t[:2] for t in trace.transitions("recovery")],
            [("INACTIVE", "RECOVERING"), ("RECOVERING", "INACTIVE")],
        )

    def test_start_rec_mode_settle_respects_60s_recovery_deadline(self) -> None:
        """Post-startRecMode settling must remain strictly bounded by the 60s recovery window."""
        from phase1.engine.camera import CameraSnapshot

        clock = FakeClock(0.0)
        cam = SimulatedCameraLink(clock, snapshot_duration_s=0.05)

        # Simulate attempt 1 identity taking 59s so only 1s remains for startRecMode + settle
        orig_verify = cam.verify_identity

        def _slow_ident(*, timeout: float = 10.0):
            clock.advance(59.0)
            return orig_verify(timeout=timeout)

        cam.verify_identity = _slow_ident  # type: ignore[method-assign]
        cam.snapshot_script.append(
            CameraSnapshot(camera_status="NotReady", available_apis=frozenset({"startRecMode", "getEvent"}))
        )
        # Camera stays warming (IDLE without actTakePicture) forever
        cam.camera_status = "IDLE"
        cam.available_apis = {"getEvent", "stopRecMode"}

        engine = CaptureEngine(cam, clock=clock)
        mgr = RecoveryManager(cam, engine, clock=clock)
        res = mgr.recover("late reconnect", expected_identity=None, cached_endpoint=cam.endpoint)

        self.assertEqual(res.outcome, RecoveryOutcome.AWAITING_USER)
        self.assertEqual(res.attempts, 1)
        self.assertLessEqual(res.elapsed_s, 60.0 + 1e-6)


if __name__ == "__main__":
    unittest.main()
