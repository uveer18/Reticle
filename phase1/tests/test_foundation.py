"""Tests for state machines, transition tables, policy bounds, and clock."""

from __future__ import annotations

import threading
import unittest

from phase1.engine.clock import MonotonicClock
from phase1.engine.policy import (
    DEFAULT_POLICY,
    IMMEDIATE_QUEUE_LIMIT,
    MAX_FRAME_REQUESTS,
    MAX_SHUTTER_ATTEMPTS,
    READINESS_FRESHNESS_S,
    READY_TIMEOUT_S,
    RECOVERY_MAX_ATTEMPTS,
    RECOVERY_WINDOW_S,
    Policy,
)
from phase1.engine.state import (
    ENGINE_TRANSITIONS,
    FRAME_TRANSITIONS,
    RECOVERY_TRANSITIONS,
    SCHEDULER_TRANSITIONS,
    SESSION_TRANSITIONS,
    EngineState,
    FrameState,
    IllegalTransition,
    MemoryTrace,
    RecoveryState,
    SchedulerState,
    SessionState,
    StateMachine,
)
from phase1.tests.support import FakeClock


class StateMachineTests(unittest.TestCase):
    def test_all_tables_cover_every_enum_member(self) -> None:
        tables = [
            ("engine", EngineState, ENGINE_TRANSITIONS),
            ("scheduler", SchedulerState, SCHEDULER_TRANSITIONS),
            ("recovery", RecoveryState, RECOVERY_TRANSITIONS),
            ("session", SessionState, SESSION_TRANSITIONS),
            ("frame", FrameState, FRAME_TRANSITIONS),
        ]
        for name, enum_cls, table in tables:
            with self.subTest(machine=name):
                self.assertEqual(set(enum_cls), set(table.keys()))
                for src, dsts in table.items():
                    for dst in dsts:
                        self.assertIsInstance(dst, enum_cls)

    def test_valid_transitions_update_state_and_trace(self) -> None:
        clock = FakeClock(10.0)
        trace = MemoryTrace()
        sm = StateMachine(
            "engine",
            EngineState.UNKNOWN,
            ENGINE_TRANSITIONS,
            trace=trace,
            now=clock.now,
            context={"session": "s1"},
        )
        self.assertEqual(sm.state, EngineState.UNKNOWN)
        self.assertFalse(sm.is_final)

        sm.transition(EngineState.IDLE, "readiness confirmed")
        self.assertEqual(sm.state, EngineState.IDLE)
        clock.advance(1.5)
        sm.transition(EngineState.CAPTURING, "valid trigger", frame_id="F0001")
        self.assertEqual(sm.state, EngineState.CAPTURING)

        self.assertEqual(
            trace.transitions("engine"),
            [
                ("UNKNOWN", "IDLE", "readiness confirmed"),
                ("IDLE", "CAPTURING", "valid trigger"),
            ],
        )
        self.assertEqual(trace.records[1]["frame_id"], "F0001")
        self.assertEqual(trace.records[1]["session"], "s1")
        self.assertEqual(trace.records[1]["t"], 11.5)

    def test_illegal_transition_raises_and_preserves_state(self) -> None:
        trace = MemoryTrace()
        sm = StateMachine("engine", EngineState.UNKNOWN, ENGINE_TRANSITIONS, trace=trace)
        with self.assertRaises(IllegalTransition) as ctx:
            sm.transition(EngineState.CAPTURING, "bypass readiness")
        self.assertEqual(ctx.exception.src, EngineState.UNKNOWN)
        self.assertEqual(ctx.exception.dst, EngineState.CAPTURING)
        self.assertEqual(sm.state, EngineState.UNKNOWN)
        self.assertEqual(len(trace.records), 0)

    def test_terminal_states_are_final_and_reject_transitions(self) -> None:
        # Frame terminal states
        for terminal in (FrameState.ACKNOWLEDGED, FrameState.FAILED, FrameState.AMBIGUOUS):
            sm = StateMachine("frame", FrameState.PENDING, FRAME_TRANSITIONS)
            sm.transition(terminal, "finalize")
            self.assertTrue(sm.is_final)
            for dst in FrameState:
                with self.assertRaises(IllegalTransition):
                    sm.transition(dst, "mutate after final")

        # Recovery terminal state
        rsm = StateMachine("recovery", RecoveryState.INACTIVE, RECOVERY_TRANSITIONS)
        rsm.transition(RecoveryState.TERMINATED, "cancel")
        self.assertTrue(rsm.is_final)
        self.assertFalse(rsm.can(RecoveryState.INACTIVE))

        # Session terminal states
        for terminal in (SessionState.COMPLETED, SessionState.TERMINATED):
            ssm = StateMachine("session", SessionState.INITIALIZING, SESSION_TRANSITIONS)
            if terminal == SessionState.COMPLETED:
                ssm.transition(SessionState.RUNNING, "init ok")
            ssm.transition(terminal, "done")
            self.assertTrue(ssm.is_final)

    def test_engine_diagram_specific_forbiddens(self) -> None:
        # CAPTURING cannot jump directly to IDLE without WAITING_READY
        sm = StateMachine("engine", EngineState.CAPTURING, ENGINE_TRANSITIONS)
        self.assertFalse(sm.can(EngineState.IDLE))
        # WAITING_READY cannot jump directly to CAPTURING
        sm = StateMachine("engine", EngineState.WAITING_READY, ENGINE_TRANSITIONS)
        self.assertFalse(sm.can(EngineState.CAPTURING))
        # UNKNOWN cannot jump directly to WAITING_READY or CAPTURING
        sm = StateMachine("engine", EngineState.UNKNOWN, ENGINE_TRANSITIONS)
        self.assertFalse(sm.can(EngineState.WAITING_READY))
        self.assertFalse(sm.can(EngineState.CAPTURING))

    def test_memory_trace_limit_bounds_records(self) -> None:
        trace = MemoryTrace(limit=3)
        for i in range(10):
            trace.event("note", n=i)
        self.assertEqual(len(trace.records), 3)
        self.assertEqual([r["n"] for r in trace.records], [7, 8, 9])


class PolicyTests(unittest.TestCase):
    def test_default_policy_matches_spec_constants(self) -> None:
        self.assertEqual(DEFAULT_POLICY.max_shutter_attempts, MAX_SHUTTER_ATTEMPTS)
        self.assertEqual(DEFAULT_POLICY.max_frame_requests, MAX_FRAME_REQUESTS)
        self.assertEqual(DEFAULT_POLICY.ready_timeout_s, READY_TIMEOUT_S)
        self.assertEqual(DEFAULT_POLICY.readiness_freshness_s, READINESS_FRESHNESS_S)
        self.assertEqual(DEFAULT_POLICY.recovery_max_attempts, RECOVERY_MAX_ATTEMPTS)
        self.assertEqual(DEFAULT_POLICY.recovery_window_s, RECOVERY_WINDOW_S)
        self.assertEqual(DEFAULT_POLICY.immediate_queue_limit, IMMEDIATE_QUEUE_LIMIT)

    def test_policy_rejects_loosened_spec_limits(self) -> None:
        invalid_kwargs = [
            {"max_shutter_attempts": MAX_SHUTTER_ATTEMPTS + 1},
            {"max_shutter_attempts": 0},
            {"max_frame_requests": MAX_FRAME_REQUESTS + 1},
            {"ready_timeout_s": READY_TIMEOUT_S + 1.0},
            {"readiness_freshness_s": READINESS_FRESHNESS_S + 0.1},
            {"recovery_max_attempts": RECOVERY_MAX_ATTEMPTS + 1},
            {"recovery_window_s": RECOVERY_WINDOW_S + 1.0},
            {"immediate_queue_limit": IMMEDIATE_QUEUE_LIMIT + 1},
            {"ready_backoff_initial_s": 5.0, "ready_backoff_cap_s": 2.0},
            {"recovery_attempt_delays_s": (0.0, 5.0)},
            {"recovery_attempt_delays_s": (0.0, -1.0, 5.0)},
        ]
        for kwargs in invalid_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    Policy(**kwargs)

    def test_capture_deadline_is_exposure_aware(self) -> None:
        self.assertGreater(DEFAULT_POLICY.capture_deadline_s(30.0), 30.0)
        self.assertGreater(
            DEFAULT_POLICY.capture_deadline_s(30.0),
            DEFAULT_POLICY.capture_deadline_s(0.01),
        )
        self.assertEqual(
            DEFAULT_POLICY.capture_deadline_s(None),
            DEFAULT_POLICY.capture_deadline_s(DEFAULT_POLICY.unknown_exposure_s),
        )

    def test_ready_backoff_is_exponential_and_capped(self) -> None:
        delays = [DEFAULT_POLICY.ready_backoff(i) for i in range(10)]
        self.assertEqual(delays[0], DEFAULT_POLICY.ready_backoff_initial_s)
        self.assertEqual(delays[1], DEFAULT_POLICY.ready_backoff_initial_s * 2)
        self.assertEqual(delays[-1], DEFAULT_POLICY.ready_backoff_cap_s)
        self.assertEqual(delays, sorted(delays))


class ClockTests(unittest.TestCase):
    def test_fake_clock_advances_on_sleep_and_respects_wake(self) -> None:
        clock = FakeClock(50.0)
        clock.sleep(2.5)
        self.assertEqual(clock.now(), 52.5)
        wake = threading.Event()
        wake.set()
        clock.sleep(10.0, wake=wake)
        self.assertEqual(clock.now(), 52.5)

    def test_monotonic_clock_smoke(self) -> None:
        clock = MonotonicClock()
        t0 = clock.now()
        wake = threading.Event()
        wake.set()
        clock.sleep(1.0, wake=wake)
        self.assertGreaterEqual(clock.now(), t0)


if __name__ == "__main__":
    unittest.main()
