"""Tests for the logical frame lifecycle and non-resettable budgets."""

from __future__ import annotations

import unittest

from phase1.engine.frame import FrameAllocator, FrameBudgetExhausted, LogicalFrame
from phase1.engine.policy import Policy
from phase1.engine.state import FrameState, IllegalTransition, MemoryTrace
from phase1.tests.support import FakeClock


class LogicalFrameTests(unittest.TestCase):
    def test_happy_path_acknowledgement(self) -> None:
        clock = FakeClock(10.0)
        trace = MemoryTrace()
        frame = LogicalFrame("F0001", 1, trace=trace, now=clock.now)
        self.assertEqual(frame.state, FrameState.PENDING)
        self.assertTrue(frame.can_attempt_shutter)

        self.assertEqual(frame.consume_shutter_attempt(), 1)
        self.assertEqual(frame.api_requests, 1)
        clock.advance(0.5)
        frame.acknowledge("ok", postview_urls=["http://cam/1.jpg"])

        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)
        self.assertTrue(frame.is_finalized)
        self.assertFalse(frame.can_attempt_shutter)
        self.assertEqual(frame.postview_urls, ["http://cam/1.jpg"])
        self.assertEqual(frame.finalized_at, 10.5)
        self.assertEqual(
            trace.transitions("frame"),
            [("PENDING", "ACKNOWLEDGED", "ok")],
        )

    def test_post_ack_readiness_fault_preserves_ack_and_still_bounds_api_calls(self) -> None:
        policy = Policy(max_frame_requests=3)
        frame = LogicalFrame("F0002", 2, policy=policy)
        frame.consume_shutter_attempt()  # 1
        frame.acknowledge("ok")
        frame.consume_api_request("getEvent")  # 2
        frame.consume_api_request("getEvent")  # 3
        with self.assertRaises(FrameBudgetExhausted):
            frame.consume_api_request("getEvent")

        frame.note_post_ack_readiness_fault("waiting_ready budget exhausted")
        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)
        self.assertEqual(frame.readiness_fault_after_ack, "waiting_ready budget exhausted")

        # Cannot overwrite ACKNOWLEDGED with FAILED or AMBIGUOUS
        with self.assertRaises(IllegalTransition):
            frame.fail("readiness failed")
        with self.assertRaises(IllegalTransition):
            frame.mark_ambiguous("readiness lost")
        self.assertEqual(frame.state, FrameState.ACKNOWLEDGED)

    def test_retry_preserves_id_and_enforces_three_shutter_limit(self) -> None:
        trace = MemoryTrace()
        frame = LogicalFrame("F0003", 3, trace=trace)

        frame.consume_shutter_attempt()
        frame.record_retry("definitive 40401")
        frame.consume_shutter_attempt()
        frame.record_retry("definitive 40401")
        frame.consume_shutter_attempt()

        self.assertEqual(frame.frame_id, "F0003")
        self.assertEqual(frame.shutter_attempts, 3)
        self.assertEqual(frame.retries, 2)
        self.assertFalse(frame.can_attempt_shutter)

        with self.assertRaises(FrameBudgetExhausted):
            frame.record_retry("4th attempt disallowed")
        with self.assertRaises(FrameBudgetExhausted):
            frame.consume_shutter_attempt()

        frame.fail("shutter budget exhausted")
        self.assertEqual(frame.state, FrameState.FAILED)
        self.assertEqual(
            trace.transitions("frame"),
            [
                ("PENDING", "PENDING", "definitive 40401"),
                ("PENDING", "PENDING", "definitive 40401"),
                ("PENDING", "FAILED", "shutter budget exhausted"),
            ],
        )

    def test_api_budget_exhaustion_blocks_further_shutter_attempts(self) -> None:
        policy = Policy(max_frame_requests=4)
        frame = LogicalFrame("F0004", 4, policy=policy)
        frame.consume_api_request("getEvent")
        frame.consume_shutter_attempt()  # 2
        frame.consume_api_request("awaitTakePicture")  # 3
        frame.consume_api_request("getEvent")  # 4
        self.assertEqual(frame.remaining_api_requests, 0)
        self.assertFalse(frame.can_attempt_shutter)
        with self.assertRaises(FrameBudgetExhausted):
            frame.consume_shutter_attempt()

    def test_ambiguous_frame_cannot_be_retriggered_or_reclassified(self) -> None:
        frame = LogicalFrame("F0005", 5)
        frame.consume_shutter_attempt()
        frame.mark_ambiguous("actTakePicture timeout")
        self.assertEqual(frame.state, FrameState.AMBIGUOUS)
        self.assertFalse(frame.can_attempt_shutter)
        with self.assertRaises(FrameBudgetExhausted):
            frame.consume_shutter_attempt()
        with self.assertRaises(IllegalTransition):
            frame.acknowledge("late")
        with self.assertRaises(IllegalTransition):
            frame.fail("downgrade")

    def test_allocator_issues_unique_ids(self) -> None:
        alloc = FrameAllocator()
        ids = [alloc.allocate().frame_id for _ in range(5)]
        self.assertEqual(ids, ["F0001", "F0002", "F0003", "F0004", "F0005"])
        self.assertEqual(alloc.issued, 5)


if __name__ == "__main__":
    unittest.main()
