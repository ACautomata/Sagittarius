"""Domain tests for ReviewLoop state machine guards, cursor, lease, and storage shape."""

from __future__ import annotations

import json
import unittest

from review.model import (
    LoopStatus,
    PauseReason,
    ReviewLedger,
    ReviewLoop,
    ReviewPolicy,
    ReviewStandardSnapshot,
    LedgerStatus,
)

HEAD_A = "a" * 40
HEAD_B = "b" * 40


class ReviewLoopStateMachineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ReviewPolicy()
        self.now = 1000.0

    def make_loop(self, status: LoopStatus = LoopStatus.WATCHING) -> ReviewLoop:
        return ReviewLoop(
            session_id="root-session-1",
            agent_id="agent-1",
            repo="acme/demo",
            repo_root="/tmp/wt/repo",
            worktree="/tmp/wt/repo",
            pr_number=42,
            pr_url="https://github.com/acme/demo/pull/42",
            head_branch="feature/issue-42-login",
            local_branch="worktree-abc",
            base_branch="develop",
            head_sha=HEAD_A,
            status=status,
            created_at=self.now,
            updated_at=self.now,
            standard_snapshot=ReviewStandardSnapshot("act-sha", "claude-fable-5-2", "rules-hash"),
        )

    def test_pending_to_watching_to_fixing_to_watching_cycle(self) -> None:
        loop = self.make_loop(LoopStatus.PENDING)
        self.assertEqual(LoopStatus.PENDING, loop.status)
        self.assertTrue(loop.occupies_slot)
        self.assertFalse(loop.begin_fixing(self.now))

        self.assertTrue(loop.start_watching(self.now + 10, wait_budget_seconds=1800))
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual(self.now + 10, loop.wait_started_at)
        self.assertEqual(self.now + 1810, loop.wait_deadline_at)

        self.assertTrue(loop.begin_fixing(self.now + 20))
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertFalse(loop.begin_fixing(self.now + 21), "cannot start two fix rounds concurrently")

        self.assertTrue(loop.finish_fixing(HEAD_B, self.now + 30, wait_budget_seconds=1800))
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual(HEAD_B, loop.head_sha)
        self.assertEqual(self.now + 1830, loop.wait_deadline_at)
        self.assertFalse(loop.finish_fixing(HEAD_A, self.now + 40))

    def test_pause_blocks_implicit_resume_and_only_explicit_verified_resume_leaves(self) -> None:
        for initial in (LoopStatus.PENDING, LoopStatus.WATCHING, LoopStatus.FIXING):
            with self.subTest(initial=initial):
                loop = self.make_loop(initial)
                loop.lease_id = "lease-old"
                loop.lease_generation = 3
                self.assertTrue(loop.pause(PauseReason.HUMAN_REVIEW, self.now + 5))
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertEqual(PauseReason.HUMAN_REVIEW, loop.pause_reason)
                self.assertEqual("", loop.lease_id)
                self.assertGreater(loop.lease_generation, 3, "pause must fence in-flight waiters")
                self.assertTrue(loop.should_notify_pause())
                self.assertTrue(loop.mark_pause_notified(PauseReason.HUMAN_REVIEW, self.now + 6))
                self.assertFalse(loop.should_notify_pause())
                self.assertFalse(loop.mark_pause_notified(PauseReason.HUMAN_REVIEW, self.now + 7))

                # Implicit transitions must never leave Pause (GLOSSARY invariant).
                self.assertFalse(loop.start_watching(self.now + 10))
                self.assertFalse(loop.begin_fixing(self.now + 11))
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertFalse(loop.acquire_lease("lease-new", self.now + 12))

                # Explicit resume without passing context validation still stays paused.
                self.assertFalse(loop.resume_to(LoopStatus.WATCHING, self.now + 13, context_verified=False))
                self.assertFalse(
                    loop.resume_to(LoopStatus.WATCHING, self.now + 14, context_verified=True, explicit=False)
                )
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertEqual(PauseReason.HUMAN_REVIEW, loop.pause_reason)

                self.assertTrue(loop.resume_to(LoopStatus.WATCHING, self.now + 15, context_verified=True))
                self.assertEqual(LoopStatus.WATCHING, loop.status)
                self.assertIsNone(loop.pause_reason)
                self.assertFalse(loop.should_notify_pause())

    def test_pause_is_idempotent_for_same_reason_and_terminals_refuse_pause(self) -> None:
        loop = self.make_loop(LoopStatus.WATCHING)
        self.assertTrue(loop.pause(PauseReason.DIRTY_WORKTREE, self.now))
        gen = loop.lease_generation
        self.assertTrue(loop.pause(PauseReason.DIRTY_WORKTREE, self.now + 50))
        self.assertEqual(gen, loop.lease_generation)
        self.assertEqual(self.now, loop.updated_at)

        for term in (LoopStatus.CONVERGED, LoopStatus.STOPPED, LoopStatus.CLOSED, LoopStatus.MERGED):
            t = self.make_loop(term)
            self.assertFalse(t.pause(PauseReason.UNKNOWN_HEAD, self.now + 1))
            self.assertFalse(t.begin_fixing(self.now + 1))
            self.assertFalse(t.start_watching(self.now + 1))
            self.assertEqual(term, t.status)
            self.assertFalse(t.occupies_slot)

    def test_terminal_transitions_and_converged_only_via_explicit_terminal_rule(self) -> None:
        loop = self.make_loop(LoopStatus.WATCHING)
        self.assertTrue(loop.mark_converged(self.now))
        self.assertEqual(LoopStatus.CONVERGED, loop.status)
        self.assertEqual("", loop.lease_id)
        self.assertFalse(loop.begin_fixing(self.now + 1))
        self.assertFalse(loop.start_watching(self.now + 2), "new head after converged needs explicit resume/attach")

        stopped = self.make_loop(LoopStatus.FIXING)
        self.assertTrue(stopped.stop(self.now))
        self.assertEqual(LoopStatus.STOPPED, stopped.status)
        self.assertFalse(stopped.occupies_slot)
        self.assertTrue(stopped.stop(self.now + 1), "stop is idempotent")

        merged = self.make_loop(LoopStatus.WATCHING)
        self.assertTrue(merged.close(merged=True, now=self.now))
        self.assertEqual(LoopStatus.MERGED, merged.status)
        closed = self.make_loop(LoopStatus.PENDING)
        self.assertTrue(closed.close(merged=False, now=self.now))
        self.assertEqual(LoopStatus.CLOSED, closed.status)

        # Explicit verified resume (after caller verified PR reopened / context aligned) can resume terminal.
        self.assertTrue(closed.resume_to(LoopStatus.WATCHING, self.now + 10, context_verified=True))
        self.assertEqual(LoopStatus.WATCHING, closed.status)
        self.assertFalse(stopped.resume_to(LoopStatus.FIXING, self.now + 10, context_verified=True))

    def test_lease_single_flight_and_revocation(self) -> None:
        loop = self.make_loop(LoopStatus.WATCHING)
        self.assertTrue(loop.acquire_lease("lease-1", self.now))
        gen = loop.lease_generation
        self.assertTrue(loop.lease_valid("lease-1", gen))
        self.assertFalse(loop.lease_valid("lease-1", gen + 1))
        self.assertFalse(loop.acquire_lease("lease-2", self.now + 1), "one waiter lease per loop")
        self.assertTrue(loop.lease_valid("lease-1", gen))
        loop.revoke_lease()
        self.assertFalse(loop.lease_valid("lease-1", gen))
        self.assertTrue(loop.acquire_lease("lease-2", self.now + 2))

    def test_cursor_idempotence_and_stale_ledger_never_resets_wait_timer(self) -> None:
        loop = self.make_loop(LoopStatus.WATCHING)
        loop.start_watching(self.now)
        ledger_new = ReviewLedger(
            version=1,
            round=2,
            last_reviewed_head_sha=HEAD_A,
            status=LedgerStatus.ACTIVE,
            content_fingerprint="fp-1",
        )
        self.assertTrue(loop.advance_cursor(ledger_new, self.now + 100, wait_budget_seconds=1800))
        gen = loop.cursor_generation
        self.assertEqual(2, loop.cursor_round)
        self.assertEqual(HEAD_A, loop.cursor_head_sha)
        self.assertEqual("fp-1", loop.cursor_fingerprint)
        self.assertEqual(self.now + 100 + 1800, loop.wait_deadline_at)

        # Duplicate cursor read is an idempotent no-op.
        self.assertFalse(loop.advance_cursor(ledger_new, self.now + 200, wait_budget_seconds=1800))
        self.assertEqual(gen, loop.cursor_generation)
        self.assertEqual(self.now + 100 + 1800, loop.wait_deadline_at)

        # Ledger for a different (old) head is stale: must not update cursor or reset timer.
        stale = ReviewLedger(
            version=1,
            round=3,
            last_reviewed_head_sha=HEAD_B,
            status=LedgerStatus.CONVERGED,
            content_fingerprint="fp-stale",
        )
        self.assertFalse(loop.advance_cursor(stale, self.now + 300, wait_budget_seconds=1800))
        self.assertEqual(gen, loop.cursor_generation)
        self.assertEqual(2, loop.cursor_round)
        self.assertEqual(self.now + 100 + 1800, loop.wait_deadline_at)
        self.assertFalse(loop.wait_timed_out(self.now + 1899))
        self.assertTrue(loop.wait_timed_out(self.now + 1900))

    def test_align_head_guard_and_tool_use_dedup_and_agent_attribution(self) -> None:
        loop = self.make_loop(LoopStatus.WATCHING)
        self.assertFalse(loop.align_head(HEAD_B, self.now + 10, expected_old="wrong-sha"))
        self.assertEqual(HEAD_A, loop.head_sha)
        self.assertTrue(loop.align_head(HEAD_B, self.now + 10, expected_old=HEAD_A))
        self.assertEqual(HEAD_B, loop.head_sha)
        self.assertEqual(self.now + 10, loop.wait_started_at)
        self.assertFalse(loop.align_head(HEAD_B, self.now + 20), "same head is a no-op")

        self.assertTrue(loop.record_tool_use("tu-1", limit=2))
        self.assertFalse(loop.record_tool_use("tu-1", limit=2))
        self.assertTrue(loop.record_tool_use("tu-2", limit=2))
        self.assertTrue(loop.record_tool_use("tu-3", limit=2))
        self.assertEqual(("tu-2", "tu-3"), loop.processed_tool_use_ids)

        loop.record_agent_source("sub-agent-99", self.now + 30)
        self.assertEqual("sub-agent-99", loop.agent_id)
        self.assertEqual("root-session-1", loop.session_id)

    def test_resume_to_fixing_only_from_paused_verification_failed(self) -> None:
        for initial in (LoopStatus.PENDING, LoopStatus.WATCHING, LoopStatus.FIXING):
            with self.subTest(initial=initial):
                loop = self.make_loop(initial)
                self.assertFalse(loop.resume_to_fixing(self.now + 1))

        for reason in (PauseReason.DIRTY_WORKTREE, PauseReason.HUMAN_REVIEW, PauseReason.VERIFICATION_MISSING):
            with self.subTest(pause_reason=reason):
                loop = self.make_loop(LoopStatus.PAUSED)
                loop.pause_reason = reason
                self.assertFalse(loop.resume_to_fixing(self.now + 2))

        loop = self.make_loop(LoopStatus.PAUSED)
        loop.pause_reason = PauseReason.VERIFICATION_FAILED
        loop.notified_pause_reason = "verification-failed"
        loop.lease_id = "lease-old"
        loop.lease_generation = 4
        self.assertTrue(loop.resume_to_fixing(self.now + 10))
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual("", loop.notified_pause_reason)
        self.assertEqual(self.now + 10, loop.updated_at)
        self.assertEqual("", loop.lease_id)
        self.assertGreater(loop.lease_generation, 4)
        self.assertFalse(loop.resume_to_fixing(self.now + 11), "not paused after retry transition")

    def test_serialization_round_trip_has_cursor_fields_only_and_no_findings_ledger(self) -> None:
        loop = self.make_loop(LoopStatus.PAUSED)
        loop.pause_reason = PauseReason.VERIFICATION_FAILED
        loop.notified_pause_reason = "verification-failed"
        loop.cursor_round = 3
        loop.cursor_head_sha = HEAD_A
        loop.cursor_generation = 4
        loop.cursor_fingerprint = "abc"
        loop.subscription_requested = True
        loop.external_stop_detected = False
        loop.wait_started_at = 10.0
        loop.wait_deadline_at = 1810.0
        loop.lease_id = ""
        loop.lease_generation = 7
        loop.processed_tool_use_ids = ("tu-1", "tu-2")
        loop.acknowledged_ledger_fingerprint = "ack-fp"
        loop.acknowledged_stop_comment_ids = (11, 12)
        data = loop.to_dict()
        restored = ReviewLoop.from_dict(data)
        self.assertEqual(loop, restored)

        serialized = json.dumps(data, ensure_ascii=False)
        for forbidden_key in ("findings", "open_important", "nits", "pre_existing", "pass_fail", "verdict"):
            self.assertNotIn(forbidden_key, data)
            self.assertNotIn(forbidden_key, serialized)
        required_keys = {
            "session_id",
            "agent_id",
            "repo",
            "repo_root",
            "worktree",
            "pr_number",
            "pr_url",
            "head_branch",
            "local_branch",
            "base_branch",
            "head_sha",
            "status",
            "pause_reason",
            "cursor_round",
            "cursor_head_sha",
            "cursor_generation",
            "cursor_fingerprint",
            "notified_pause_reason",
            "subscription_requested",
            "external_stop_detected",
            "wait_started_at",
            "wait_deadline_at",
            "last_lightweight_check_at",
            "lease_id",
            "lease_generation",
            "standard_snapshot",
            "processed_tool_use_ids",
            "acknowledged_ledger_fingerprint",
            "acknowledged_stop_comment_ids",
            "created_at",
            "updated_at",
        }
        self.assertEqual(required_keys, set(data))

        # Standard snapshot round trip equality.
        self.assertEqual(loop.standard_snapshot, restored.standard_snapshot)

        bad = dict(data, status="not-a-status")
        with self.assertRaises(ValueError):
            ReviewLoop.from_dict(bad)
        bad2 = dict(data, pause_reason="not-a-reason")
        with self.assertRaises(ValueError):
            ReviewLoop.from_dict(bad2)
        bad3 = dict(data, pr_number=0)
        with self.assertRaises(ValueError):
            ReviewLoop.from_dict(bad3)


if __name__ == "__main__":
    unittest.main()
