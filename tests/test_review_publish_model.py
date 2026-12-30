"""Domain tests for #22 publish policy guards, file/refspec rules, and fixing->watching."""

from __future__ import annotations

import unittest
from pathlib import Path

from review.model import (
    BranchMappingFacts,
    Finding,
    HumanSignalAssessment,
    LedgerStatus,
    LoopStatus,
    PauseReason,
    PublishGateFacts,
    ReviewLedger,
    ReviewLoop,
    ReviewPr,
    ReviewPublishPolicy,
    ReviewStandardSnapshot,
)

HEAD_A = "a" * 40
HEAD_B = "b" * 40


class ReviewPublishModelFixture:
    def make_loop(self, status: LoopStatus = LoopStatus.FIXING) -> ReviewLoop:
        return ReviewLoop(
            session_id="sess-1",
            repo="acme/demo",
            repo_root="/tmp/wt",
            worktree="/tmp/wt",
            pr_number=22,
            head_branch="feature/issue-22-fix",
            local_branch="worktree-agent-x",
            base_branch="develop",
            head_sha=HEAD_A,
            created_at=100.0,
            updated_at=100.0,
            status=status,
            cursor_round=1,
            cursor_head_sha=HEAD_A,
            cursor_fingerprint="fp-1",
            lease_id="lease-old",
            lease_generation=4,
            standard_snapshot=ReviewStandardSnapshot("act-sha", "claude-fable-5-2", "rules-fp"),
        )

    def make_pr(self, **overrides: object) -> ReviewPr:
        base: dict[str, object] = {
            "number": 22,
            "url": "https://github.com/acme/demo/pull/22",
            "repo": "acme/demo",
            "state": "OPEN",
            "is_draft": False,
            "head_branch": "feature/issue-22-fix",
            "base_branch": "develop",
            "head_sha": HEAD_A,
            "mergeable": "MERGEABLE",
            "merge_state_status": "CLEAN",
        }
        base.update(overrides)
        return ReviewPr(**base)  # type: ignore[arg-type]

    def make_ledger(self, **overrides: object) -> ReviewLedger:
        finding = Finding.from_mapping(
            {"severity": "Important", "summary": "guard None", "path": "src/app.py", "line": 3, "fingerprint": "f1"}
        )
        base: dict[str, object] = {
            "version": 1,
            "round": 1,
            "last_reviewed_head_sha": HEAD_A,
            "status": LedgerStatus.ACTIVE,
            "findings": (finding,) if finding is not None else (),
        }
        base.update(overrides)
        return ReviewLedger(**base)  # type: ignore[arg-type]


class PublishRefSpecAndFilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ReviewPublishPolicy()

    def test_explicit_refspec_targets_pr_remote_branch_not_worktree_local_branch(self) -> None:
        self.assertEqual(
            "HEAD:refs/heads/feature/issue-22-fix",
            self.policy.refspec("feature/issue-22-fix"),
        )
        for bad in ("", "worktree-agent-x", "worktree/foo", "main", "-f", ":refs/heads/x"):
            with self.subTest(bad=bad):
                with self.assertRaises(Exception):
                    self.policy.refspec(bad)

    def test_normalize_files_dedupes_comma_and_space_forms_and_rejects_escape(self) -> None:
        files, errors = self.policy.normalize_files(("./src/a.py", "src/a.py,src/b.py"))
        self.assertEqual((), errors)
        self.assertEqual(("src/a.py", "src/b.py"), files)

        for bad in ((), ("",), ("../x.py",), ("/abs.py",), (".git/config",), ("REVIEW.md",), (".claude/settings.json",), ("img.png",), ("-f.py",)):
            with self.subTest(bad=bad):
                _norm, errs = self.policy.normalize_files(bad)
                self.assertTrue(errs)


class PublishGatePolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = ReviewPublishModelFixture()
        self.policy = ReviewPublishPolicy()

    def make_facts(self, **overrides: object) -> PublishGateFacts:
        loop = self.fx.make_loop()
        branch_facts = BranchMappingFacts(
            local_branch="worktree-agent-x",
            local_head=HEAD_A,
            upstream_remote="origin",
            upstream_merge_ref="refs/heads/feature/issue-22-fix",
            remote_tracking_sha=HEAD_A,
        )
        base: dict[str, object] = {
            "loop": loop,
            "pr": self.fx.make_pr(),
            "root": Path("/tmp/wt"),
            "session_id": "sess-1",
            "current_branch": "worktree-agent-x",
            "local_head": HEAD_A,
            "branch_facts": branch_facts,
            "staged_files": (),
            "raw_files": ("src/app.py",),
            "files_in_repo": True,
            "ledger": self.fx.make_ledger(),
            "snapshot_now": ReviewStandardSnapshot("act-sha", "claude-fable-5-2", "rules-fp"),
            "human_signals": HumanSignalAssessment(),
        }
        base.update(overrides)
        return PublishGateFacts(**base)  # type: ignore[arg-type]

    def test_proceeds_for_fixing_or_prepared_watching_with_clean_index_list(self) -> None:
        decision = self.policy.evaluate_publish(self.make_facts())
        self.assertTrue(decision.proceed, decision.failures)
        self.assertEqual(("src/app.py",), decision.files)

        watching = self.fx.make_loop(LoopStatus.WATCHING)
        decision2 = self.policy.evaluate_publish(self.make_facts(loop=watching))
        self.assertTrue(decision2.proceed, decision2.failures)

    def test_paused_loop_is_never_implicitly_resumed_or_committed(self) -> None:
        paused = self.fx.make_loop(LoopStatus.PAUSED)
        paused.pause_reason = PauseReason.VERIFICATION_FAILED
        decision = self.policy.evaluate_publish(self.make_facts(loop=paused))
        self.assertFalse(decision.proceed)
        self.assertIsNone(decision.pause_reason, "publish must not overwrite existing pause reason")
        self.assertTrue(decision.failures)

    def test_extra_staged_files_outside_explicit_list_pause_without_cleanup(self) -> None:
        decision = self.policy.evaluate_publish(
            self.make_facts(staged_files=("src/other.py", "docs/note.md"))
        )
        self.assertFalse(decision.proceed)
        self.assertEqual(PauseReason.DIRTY_WORKTREE, decision.pause_reason)
        joined = " ".join(decision.failures)
        self.assertIn("src/other.py", joined)
        self.assertIn("docs/note.md", joined)

    def test_invalid_files_remote_head_round_cap_and_snapshot_drift_pause_reasons(self) -> None:
        cases = [
            ({"raw_files": ()}, PauseReason.INVALID_FIX_FILES),
            ({"files_in_repo": False}, PauseReason.INVALID_FIX_FILES),
            ({"pr": self.fx.make_pr(head_sha=HEAD_B)}, PauseReason.UNKNOWN_HEAD),
            ({"local_head": HEAD_B}, PauseReason.UNKNOWN_HEAD),
            ({"ledger": self.fx.make_ledger(round=3)}, PauseReason.ESCALATED),
            ({"ledger": self.fx.make_ledger(status=LedgerStatus.ESCALATED)}, PauseReason.ESCALATED),
            (
                {"snapshot_now": ReviewStandardSnapshot("other-act", "claude-fable-5-2", "rules-fp")},
                PauseReason.REVIEW_STANDARD_CHANGED,
            ),
            ({"pr": self.fx.make_pr(head_branch="feature/issue-22-other")}, PauseReason.BRANCH_MISMATCH),
        ]
        for overrides, expected in cases:
            with self.subTest(expected=expected):
                decision = self.policy.evaluate_publish(self.make_facts(**overrides))
                self.assertFalse(decision.proceed)
                self.assertEqual(expected, decision.pause_reason)


if __name__ == "__main__":
    unittest.main()
