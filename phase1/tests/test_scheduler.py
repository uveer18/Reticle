"""Deterministic tests for CaptureScheduler (diagram 02)."""

from __future__ import annotations

import unittest

from phase1.engine.policy import Policy
from phase1.engine.scheduler import CaptureScheduler, SchedulerMode
from phase1.engine.state import MemoryTrace, SchedulerState
from phase1.tests.support import FakeClock


class CaptureSchedulerTests(unittest.TestCase):
    def test_interval_monotonic_start_to_start_no_drift(self) -> None:
        clock = FakeClock(100.0)
        trace = MemoryTrace()
        sched = CaptureScheduler(
            SchedulerMode.INTERVAL,
            target_count=4,
            interval_s=10.0,
            clock=clock,
            trace=trace,
        )
        self.assertEqual(sched.state, SchedulerState.INACTIVE)
        sched.start()
        self.assertEqual(sched.state, SchedulerState.WAITING_DEADLINE)

        dispatched_times: list[float] = []
        for expected_t in (100.0, 110.0, 120.0, 130.0):
            wait = sched.seconds_until_due()
            self.assertAlmostEqual(wait, max(0.0, expected_t - clock.now()))
            clock.sleep(wait)
            slot = sched.try_dispatch(gate_open=True)
            self.assertIsNotNone(slot)
            dispatched_times.append(slot.dispatched_at)
            # Simulate a 3.2s capture taking place; next slot must stay anchored at +10s
            clock.advance(3.2)
            sched.record_finalized()

        self.assertEqual(dispatched_times, [100.0, 110.0, 120.0, 130.0])
        self.assertEqual(sched.missed_slots, 0)
        self.assertEqual(sched.state, SchedulerState.INACTIVE)

    def test_interval_overrun_skips_missed_slots_without_burst(self) -> None:
        clock = FakeClock(0.0)
        sched = CaptureScheduler(SchedulerMode.INTERVAL, target_count=5, interval_s=10.0, clock=clock)
        sched.start()

        # Slot 0 at t=0
        s0 = sched.try_dispatch(gate_open=True)
        self.assertEqual(s0.scheduled_at, 0.0)
        self.assertEqual(sched.next_due_at, 10.0)

        # Camera is busy for 25s (misses t=10 and t=20 slots).
        clock.advance(25.0)
        # Gate closed at t=25 -> transitions to WAITING_ENGINE with 1 pending request
        self.assertIsNone(sched.try_dispatch(gate_open=False))
        self.assertEqual(sched.state, SchedulerState.WAITING_ENGINE)
        self.assertEqual(sched.pending_count, 1)

        # Gate opens at t=25 -> dispatches 1 frame, next slot jumps to t=30 (no burst!)
        s1 = sched.try_dispatch(gate_open=True)
        self.assertIsNotNone(s1)
        self.assertEqual(s1.dispatched_at, 25.0)
        self.assertEqual(s1.skipped_slots, 1)  # t=20 was skipped (t=10 was dispatched late at 25)
        self.assertEqual(sched.next_due_at, 30.0)
        self.assertEqual(sched.late_dispatches, 1)
        self.assertEqual(sched.pending_count, 0)

    def test_interval_rebase_after_recovery_preserves_remaining_count(self) -> None:
        clock = FakeClock(0.0)
        sched = CaptureScheduler(SchedulerMode.INTERVAL, target_count=5, interval_s=10.0, clock=clock)
        sched.start()
        sched.try_dispatch(gate_open=True)
        sched.record_finalized()

        # Suspend during recovery for 47 seconds
        sched.suspend("recovery")
        self.assertEqual(sched.state, SchedulerState.INACTIVE)
        clock.advance(47.0)

        # Rebase at t=47 -> next slot is 57 (or 47 if immediate_next=True), NOT 10/20/30/40
        sched.rebase(immediate_next=False)
        self.assertEqual(sched.next_due_at, 57.0)
        self.assertEqual(sched.remaining_count, 4)
        self.assertEqual(sched.rebased_count, 1)

        sched.start()
        self.assertEqual(sched.seconds_until_due(), 10.0)

    def test_immediate_mode_enforces_five_pending_queue_bound(self) -> None:
        clock = FakeClock(0.0)
        sched = CaptureScheduler(SchedulerMode.IMMEDIATE, target_count=10, clock=clock)
        sched.start()
        self.assertEqual(sched.state, SchedulerState.WAITING_ENGINE)

        # Enqueue 5 requests -> all accepted
        for _ in range(5):
            self.assertTrue(sched.enqueue_immediate())
        self.assertEqual(sched.pending_count, 5)

        # 6th pending request MUST be rejected
        self.assertFalse(sched.enqueue_immediate())
        self.assertEqual(sched.pending_count, 5)
        self.assertEqual(sched.rejected_enqueues, 1)

        # Dispatch one -> active capture is excluded from queue, so 1 slot frees up
        slot = sched.try_dispatch(gate_open=True)
        self.assertIsNotNone(slot)
        self.assertEqual(sched.pending_count, 4)
        self.assertTrue(sched.enqueue_immediate())
        self.assertEqual(sched.pending_count, 5)

    def test_validation_bounds_on_target_count_and_interval(self) -> None:
        with self.assertRaises(ValueError):
            CaptureScheduler(SchedulerMode.INTERVAL, target_count=0, interval_s=5.0)
        with self.assertRaises(ValueError):
            CaptureScheduler(SchedulerMode.INTERVAL, target_count=10000, interval_s=5.0)
        with self.assertRaises(ValueError):
            CaptureScheduler(SchedulerMode.INTERVAL, target_count=5, interval_s=0.0)
        with self.assertRaises(ValueError):
            CaptureScheduler(SchedulerMode.INTERVAL, target_count=5, interval_s=None)


if __name__ == "__main__":
    unittest.main()
