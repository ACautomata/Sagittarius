"""Domain tests for review loop model: Ledger source/decoding, classification, and convergence."""

from __future__ import annotations

import base64
import json
import unittest

from adapters.review_ledger import LedgerMarkerCodec
from adapters.review_format import ReviewReportFormatter
from review.model import (
    ABSENT_RULES_FINGERPRINT,
    DEFAULT_MAX_NITS,
    DEFAULT_MAX_ROUNDS,
    CheckItem,
    LedgerFreshness,
    LedgerStatus,
    LoopStatus,
    PauseReason,
    ReviewIdentity,
    ReviewLedger,
    ReviewLoop,
    ReviewPolicy,
    ReviewPr,
    ReviewWaitPolicy,
    ResumePolicy,
    StatusDomainRules,
    IssueComment,
)

HEAD_A = "a" * 40
HEAD_B = "b" * 40
BOT = "github-actions[bot]"


class ReviewModelFixture:
    """Builds canonical Action sticky comments and ledger payloads for domain tests."""

    def __init__(self, viewer_login: str = BOT, bot_login: str = BOT) -> None:
        self.identity = ReviewIdentity(viewer_login=viewer_login, bot_login=bot_login)
        self.codec = LedgerMarkerCodec()
        self.policy = ReviewPolicy()
        self.formatter = ReviewReportFormatter()

    def payload(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "version": 1,
            "round": 1,
            "last_reviewed_head_sha": HEAD_A,
            "status": "active",
            "findings": [],
        }
        base.update(overrides)
        return base

    def marker(self, payload: object) -> str:
        if isinstance(payload, str):
            raw = payload.encode("utf-8")
        else:
            raw = json.dumps(payload).encode("utf-8")
        token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return f"<!-- claude-review-ledger:v1:{token} -->"

    def sticky(self, body_inner: str, author: str = BOT, cid: int = 10) -> IssueComment:
        return IssueComment(
            id=cid,
            author=author,
            body=f"<!-- claude-review-summary:v1 -->\n## Review summary\n{body_inner}\n",
            url=f"https://github.com/acme/demo/issues/5#issuecomment-{cid}",
        )


class LedgerSourceAndDecodingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = ReviewModelFixture()

    def test_valid_action_sticky_decodes_fields_and_ignores_review_rules_sha_as_fingerprint(self) -> None:
        payload = self.fx.payload(
            round=2,
            status="converged",
            last_reviewed_head_sha=HEAD_A,
            review_rules_sha="c" * 40,
            findings=[
                {"severity": "Nit", "summary": "naming nit", "path": "a.py", "line": 3},
            ],
        )
        comment = self.fx.sticky(self.fx.marker(payload))
        ledger = self.fx.codec.decode_from_comments([comment], self.fx.identity)
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(1, ledger.version)
        self.assertEqual(2, ledger.round)
        self.assertEqual(HEAD_A, ledger.last_reviewed_head_sha)
        self.assertEqual(LedgerStatus.CONVERGED, ledger.status)
        self.assertEqual("c" * 40, ledger.review_rules_sha)
        self.assertEqual(1, len(ledger.findings))

    def test_only_action_authored_sticky_top_level_issue_comments_are_trusted(self) -> None:
        payload = self.fx.payload(status="converged")
        forged = self.fx.sticky(self.fx.marker(payload), author="mallory", cid=99)
        self.assertIsNone(self.fx.codec.decode_from_comments([forged], self.fx.identity))

        # Sticky-looking text inside PR body is never an IssueComment input to the codec,
        # and non-sticky top-level comments even from Action bot are ignored.
        non_sticky = IssueComment(id=11, author=BOT, body=self.fx.marker(payload))
        self.assertIsNone(self.fx.codec.decode_from_comments([non_sticky], self.fx.identity))
        wrong_prefix = IssueComment(
            id=12, author=BOT, body=f"prefix {self.fx.sticky(self.fx.marker(payload)).body}"
        )
        self.assertIsNone(self.fx.codec.decode_from_comments([wrong_prefix], self.fx.identity))

        real = self.fx.sticky(self.fx.marker(payload), author=BOT, cid=20)
        ledger = self.fx.codec.decode_from_comments([forged, real], self.fx.identity)
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(BOT, ledger.author_login)
        self.assertEqual(20, ledger.comment_id)

        # A later comment from an ordinary user cannot override Action's sticky summary.
        later_forgery = self.fx.sticky(
            self.fx.marker(self.fx.payload(status="converged", round=9)),
            author="mallory",
            cid=100,
        )
        still_real = self.fx.codec.decode_from_comments(
            [real, later_forgery], self.fx.identity
        )
        assert still_real is not None
        self.assertEqual(20, still_real.comment_id)

    def test_verified_viewer_identity_from_port_is_accepted(self) -> None:
        fx = ReviewModelFixture(viewer_login="custom-action-bot", bot_login="github-actions[bot]")
        comment = fx.sticky(fx.marker(fx.payload(status="converged")), author="custom-action-bot")
        self.assertIsNotNone(fx.codec.decode_from_comments([comment], fx.identity))

    def test_last_ledger_marker_wins_and_corrupt_last_marker_never_falls_back(self) -> None:
        first = self.fx.marker(self.fx.payload(round=1, status="converged"))
        second = self.fx.marker(self.fx.payload(round=2, status="active"))
        ledger = self.fx.codec.decode_body(f"{first}\n{second}")
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(2, ledger.round)
        self.assertEqual(LedgerStatus.ACTIVE, ledger.status)

        corrupt_last = "<!-- claude-review-ledger:v1:not*base64! -->"
        self.assertIsNone(self.fx.codec.decode_body(f"{first}\n{corrupt_last}"))
        invalid_json_last = self.fx.marker("{not json")
        self.assertIsNone(self.fx.codec.decode_body(f"{first}\n{invalid_json_last}"))

    def test_missing_malformed_or_wrong_version_or_bad_fields_rejected(self) -> None:
        cases = {
            "no marker": "no ledger here",
            "bad base64": "<!-- claude-review-ledger:v1:@@@ -->",
            "non utf8": f"<!-- claude-review-ledger:v1:{base64.urlsafe_b64encode(b'\xff\xfe').decode().rstrip('=')} -->",
            "json array": self.fx.marker([1, 2, 3]),
            "wrong version": self.fx.marker(self.fx.payload(version=2)),
            "bool version": self.fx.marker(self.fx.payload(version=True)),
            "bool round": self.fx.marker(self.fx.payload(round=True)),
            "zero round": self.fx.marker(self.fx.payload(round=0)),
            "negative round": self.fx.marker(self.fx.payload(round=-1)),
            "empty sha": self.fx.marker(self.fx.payload(last_reviewed_head_sha="")),
            "bad status": self.fx.marker(self.fx.payload(status="passed")),
            "unknown status ok string": self.fx.marker(self.fx.payload(status="green")),
            "non list findings": self.fx.marker(self.fx.payload(findings="Important")),
        }
        for name, body in cases.items():
            with self.subTest(name=name):
                self.assertIsNone(self.fx.codec.decode_body(body))

        self.assertIsNone(self.fx.codec.decode_from_comments([], self.fx.identity))


class ConvergenceAndClassificationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = ReviewModelFixture()

    def ledger(self, **overrides: object) -> ReviewLedger:
        comment = self.fx.sticky(self.fx.marker(self.fx.payload(**overrides)))
        decoded = self.fx.codec.decode_from_comments([comment], self.fx.identity)
        assert decoded is not None
        return decoded

    def test_converged_requires_status_converged_and_matching_remote_and_expected_head(self) -> None:
        conv = self.ledger(status="converged")
        self.assertTrue(conv.is_converged_for(HEAD_A, HEAD_A))
        self.assertFalse(conv.is_converged_for(HEAD_B, HEAD_A))
        self.assertFalse(conv.is_converged_for(HEAD_A, HEAD_B))
        self.assertEqual(LedgerFreshness.STALE, conv.freshness_for(HEAD_B, HEAD_A))
        self.assertEqual(LedgerFreshness.STALE, conv.freshness_for(HEAD_A, HEAD_B))

        a = self.fx.policy.assess_ledger(conv, remote_head=HEAD_A, expected_head=HEAD_A)
        self.assertTrue(a.converged)
        self.assertIn("已收敛", self.fx.formatter.verdict_text(a))

        b = self.fx.policy.assess_ledger(conv, remote_head=HEAD_B, expected_head=HEAD_B)
        self.assertFalse(b.converged)
        self.assertEqual(LedgerFreshness.STALE, b.freshness)
        self.assertIn("过期评审", self.fx.formatter.verdict_text(b))
        self.assertFalse(b.can_drive_fix)

        # Missing ledger is never converged even if everything else looks green.
        missing = self.fx.policy.assess_ledger(None, remote_head=HEAD_A, expected_head=HEAD_A)
        self.assertFalse(missing.converged)
        self.assertEqual(LedgerFreshness.MISSING, missing.freshness)
        self.assertIn("无有效 Review Ledger", self.fx.formatter.verdict_text(missing))

    def test_only_open_unambiguous_non_conflicting_important_is_actionable(self) -> None:
        ledger = self.ledger(
            status="active",
            findings=[
                {"severity": "Important", "summary": "null check", "path": "src/a.py", "line": 12},
                {"severity": "important", "summary": "fix loop", "path": "src/b.py", "line": 4},
                {"severity": "Important", "summary": "unclear intent", "ambiguous": True},
                {"severity": "Important", "summary": "conflicts with human", "conflicting": True},
                {"severity": "Important", "summary": "already fixed", "status": "resolved"},
                {"severity": "Nit", "summary": "nit one"},
                {"severity": "Pre-existing", "summary": "legacy debt"},
            ],
        )
        c = ledger.classify(max_nits=DEFAULT_MAX_NITS)
        self.assertEqual(4, c.open_important_count)
        self.assertEqual(2, len(c.actionable_important))
        self.assertEqual(2, c.ambiguous_count)
        self.assertTrue(c.requires_confirmation)
        self.assertEqual(1, c.nit_total)
        self.assertEqual(1, c.pre_existing_count)

        assessment = self.fx.policy.assess_ledger(ledger, remote_head=HEAD_A, expected_head=HEAD_A)
        self.assertFalse(assessment.converged)
        self.assertFalse(assessment.can_drive_fix)
        self.assertTrue(assessment.needs_confirmation)
        self.assertIn("暂停确认", self.fx.formatter.verdict_text(assessment))

        clean_important = self.ledger(
            status="active",
            findings=[{"severity": "Important", "summary": "clear bug"}],
        )
        ok = self.fx.policy.assess_ledger(clean_important, remote_head=HEAD_A, expected_head=HEAD_A)
        self.assertTrue(ok.can_drive_fix)
        self.assertFalse(ok.converged)
        self.assertFalse(ok.needs_confirmation)

    def test_nit_cap_and_nit_or_preexisting_only_never_block_convergence(self) -> None:
        nits = [{"severity": "Nit", "summary": f"nit-{i}"} for i in range(7)]
        ledger = self.ledger(
            status="converged",
            findings=nits + [{"severity": "Pre-existing", "summary": "old code"}],
        )
        c = ledger.classify(max_nits=5)
        self.assertEqual(7, c.nit_total)
        self.assertEqual(5, c.nit_display_count)
        self.assertEqual("nit-0", c.nits[0].summary)
        self.assertEqual(1, c.pre_existing_count)
        a = self.fx.policy.assess_ledger(ledger, remote_head=HEAD_A, expected_head=HEAD_A)
        self.assertTrue(a.converged)
        self.assertFalse(a.can_drive_fix)

        active_nit_only = self.ledger(status="active", findings=nits)
        a2 = self.fx.policy.assess_ledger(active_nit_only, remote_head=HEAD_A, expected_head=HEAD_A)
        # Only Ledger status==converged marks converged; Nit never counts as open Important.
        self.assertFalse(a2.can_drive_fix)
        self.assertEqual(0, a2.classification.open_important_count)

    def test_round_cap_and_escalated_never_converge_or_auto_reset_even_with_zero_findings(self) -> None:
        esc_empty = self.ledger(status="escalated", round=2, findings=[])
        a = self.fx.policy.assess_ledger(esc_empty, remote_head=HEAD_A, expected_head=HEAD_A)
        self.assertFalse(a.converged)
        self.assertTrue(a.escalated)
        self.assertFalse(a.can_drive_fix)
        self.assertIn("escalated", self.fx.formatter.verdict_text(a))

        # Oscillation escalation may carry zero open Important findings.
        osc = self.ledger(status="escalated", round=1, findings=[], findings_oscillation=True)
        self.assertFalse(self.fx.policy.assess_ledger(osc, HEAD_A, HEAD_A).converged)

        capped = self.ledger(
            status="active",
            round=DEFAULT_MAX_ROUNDS,
            findings=[{"severity": "Important", "summary": "still open"}],
        )
        cap = self.fx.policy.assess_ledger(capped, HEAD_A, HEAD_A)
        self.assertTrue(cap.round_limit_reached)
        self.assertFalse(cap.converged)
        self.assertFalse(cap.can_drive_fix)

        unsubs = self.ledger(status="unsubscribed", findings=[])
        u = self.fx.policy.assess_ledger(unsubs, HEAD_A, HEAD_A)
        self.assertFalse(u.converged)
        self.assertFalse(u.can_drive_fix)


class RemoteRateLimitedSignalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = ReviewModelFixture()
        self.policy = ReviewWaitPolicy()
        self.loop = ReviewLoop(
            session_id="sess-1",
            repo="acme/demo",
            repo_root="/tmp/repo",
            worktree="/tmp/repo",
            pr_number=5,
            head_branch="feature/issue-5-x",
            base_branch="develop",
            head_sha=HEAD_A,
            created_at=1.0,
            updated_at=1.0,
            status=LoopStatus.WATCHING,
        )
        self.pr = ReviewPr(
            number=5,
            url="https://github.com/acme/demo/pull/5",
            repo="acme/demo",
            state="OPEN",
            is_draft=False,
            head_branch="feature/issue-5-x",
            base_branch="develop",
            head_sha=HEAD_A,
        )

    def ledger(self, **overrides: object) -> ReviewLedger:
        comment = self.fx.sticky(self.fx.marker(self.fx.payload(**overrides)))
        decoded = self.fx.codec.decode_from_comments([comment], self.fx.identity)
        assert decoded is not None
        return decoded

    def test_ledger_verdict_rate_limited_is_distinct_retryable_outcome_not_generic_error(self) -> None:
        ledger = self.ledger(verdict="rate_limited")
        sticky = self.fx.sticky(
            self.fx.marker(self.fx.payload(verdict="rate_limited"))
            + '\nreview_rate_limit: {"provider":"anthropic","status":429,"reset_at":"2027-01-02T03:00:00Z",'
            '"retry_after_seconds":120}'
        )
        signal = self.policy.remote_review_outcome_signal(self.pr, self.loop, ledger, sticky, True)
        assert signal is not None
        reason, detail, url = signal
        self.assertEqual(PauseReason.REMOTE_RATE_LIMITED, reason)
        self.assertIn("rate_limited", detail)
        self.assertIn("可重试", detail)
        self.assertIn("provider=anthropic", detail)
        self.assertIn("status=429", detail)
        self.assertIn("retry_after_seconds=120", detail)
        self.assertIn("reset_at=2027-01-02T03:00:00Z", detail)
        self.assertEqual("https://github.com/acme/demo/issues/5#issuecomment-10", url)

        err_signal = self.policy.remote_review_outcome_signal(
            self.pr, self.loop, self.ledger(verdict="error"), None, True
        )
        assert err_signal is not None
        self.assertEqual(PauseReason.REMOTE_REVIEW_ERROR, err_signal[0])

    def test_upstream_rate_limited_summary_classified_and_never_matches_generic_error(self) -> None:
        sticky = self.fx.sticky(
            "**Verdict:** `rate_limited`\n\n"
            "- Provider: `glm.example`\n"
            "- Status: `429`\n"
            "- Reset time: `2027-01-02T03:00:00.000Z`\n"
            "- Retry after: `120` seconds\n"
            "https://github.com/acme/demo/actions/runs/77"
        )
        signal = self.policy.remote_review_outcome_signal(self.pr, self.loop, None, sticky, False)
        assert signal is not None
        reason, detail, url = signal
        self.assertEqual(PauseReason.REMOTE_RATE_LIMITED, reason)
        self.assertIn("provider=glm.example", detail)
        self.assertIn("status=429", detail)
        self.assertIn("reset_at=2027-01-02T03:00:00.000Z", detail)
        self.assertEqual("https://github.com/acme/demo/actions/runs/77", url)

        error_sticky = self.fx.sticky("review_verdict: error")
        err_signal = self.policy.remote_review_outcome_signal(self.pr, self.loop, None, error_sticky, False)
        assert err_signal is not None
        self.assertEqual(PauseReason.REMOTE_REVIEW_ERROR, err_signal[0])

    def test_stale_head_rate_limited_ledger_verdict_is_ignored_until_current(self) -> None:
        ledger = self.ledger(verdict="rate_limited", last_reviewed_head_sha=HEAD_B)
        self.assertIsNone(
            self.policy.remote_review_outcome_signal(self.pr, self.loop, ledger, None, False)
        )

    def test_resume_from_rate_limited_pause_retries_same_round_once(self) -> None:
        resume = ResumePolicy()
        active_current = self.ledger(status="active", last_reviewed_head_sha=HEAD_A)
        self.assertEqual((False, True), resume.plan_review_trigger(PauseReason.REMOTE_RATE_LIMITED, active_current, HEAD_A))
        self.assertEqual((False, False), resume.plan_review_trigger(PauseReason.SESSION_CLOSED, active_current, HEAD_A))
        escalated_ledger = self.ledger(status="escalated", last_reviewed_head_sha=HEAD_A)
        self.assertEqual((True, True), resume.plan_review_trigger(PauseReason.REMOTE_RATE_LIMITED, escalated_ledger, HEAD_A))
        self.assertEqual(
            (False, True), resume.plan_review_trigger(PauseReason.REMOTE_RATE_LIMITED, None, HEAD_A)
        )


class PauseReasonAndSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = ReviewModelFixture()

    def test_all_required_pause_reasons_exist_and_have_chinese_labels(self) -> None:
        required = {
            "dirty-worktree",
            "unknown-head",
            "human-review",
            "merge-conflict",
            "needs-rebase",
            "verification-missing",
            "verification-failed",
            "review-standard-changed",
            "external-unsubscribe",
            "remote-stop",
            "escalated",
            "review-timeout",
            "remote-review-error",
            "remote-rate-limited",
            "branch-mismatch",
            "workspace-mismatch",
            "session-closed",
            "converted-to-draft",
            "superseded-by-attach",
            "secret-missing",
            "command-permission-denied",
        }
        values = {item.value for item in PauseReason}
        self.assertTrue(required.issubset(values), required - values)
        for item in PauseReason:
            self.assertTrue(item.label_zh(), item)
            self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in item.label_zh()), item)

    def test_loop_status_set_covers_all_states(self) -> None:
        expected = {
            "pending",
            "watching",
            "fixing",
            "paused",
            "converged",
            "stopped",
            "closed",
            "merged",
        }
        self.assertEqual(expected, {s.value for s in LoopStatus})
        self.assertTrue(LoopStatus.CONVERGED.is_terminal)
        self.assertTrue(LoopStatus.STOPPED.is_terminal)
        self.assertTrue(LoopStatus.CLOSED.is_terminal)
        self.assertTrue(LoopStatus.MERGED.is_terminal)
        for s in (LoopStatus.PENDING, LoopStatus.WATCHING, LoopStatus.FIXING, LoopStatus.PAUSED):
            self.assertFalse(s.is_terminal)

    def test_rules_fingerprint_uses_review_md_content_not_branch_commit_sha(self) -> None:
        policy = self.fx.policy
        snap1 = policy.build_snapshot("sha-action-1", None, "claude-fable-5-2", "rule one")
        self.assertEqual("claude-fable-5-2", snap1.review_model)
        self.assertNotEqual(ABSENT_RULES_FINGERPRINT, snap1.rules_fingerprint)

        # Ledger review_rules_sha changing (ordinary base branch commit) never affects fingerprint.
        ledger = self.fx.codec.decode_body(
            self.fx.marker(self.fx.payload(review_rules_sha="d" * 40))
        )
        assert ledger is not None
        snap_same_rules = policy.build_snapshot(
            "sha-action-1", "", "claude-fable-5-2", "rule one"
        )
        self.assertEqual((), snap1.diff(snap_same_rules))
        self.assertEqual(snap1.rules_fingerprint, policy.rules_fingerprint("rule one"))

        drift_rules = policy.build_snapshot("sha-action-1", None, "claude-fable-5-2", "rule two")
        self.assertEqual(("rules_fingerprint",), snap1.diff(drift_rules))
        drift_model = policy.build_snapshot(
            "sha-action-1", "claude-other-model", "claude-fable-5-2", "rule one"
        )
        self.assertEqual(("review_model",), snap1.diff(drift_model))
        drift_action = policy.build_snapshot("sha-action-2", None, "claude-fable-5-2", "rule one")
        self.assertEqual(("action_sha",), snap1.diff(drift_action))
        all_three = policy.build_snapshot("sha-action-2", "m2", "claude-fable-5-2", "r3")
        self.assertEqual(("action_sha", "review_model", "rules_fingerprint"), snap1.diff(all_three))

        absent = policy.rules_fingerprint(None)
        self.assertEqual(ABSENT_RULES_FINGERPRINT, absent)
        self.assertEqual(ABSENT_RULES_FINGERPRINT, policy.rules_fingerprint(None))


class RequiredCheckPartitionTest(unittest.TestCase):
    def test_git_flow_and_ai_review_are_both_required_checks(self) -> None:
        rules = StatusDomainRules()
        self.assertEqual(("git-flow", "AI review"), rules.required_checks())
        checks = [
            CheckItem("git-flow", state="SUCCESS", bucket="pass"),
            CheckItem("AI review", state="FAILURE", bucket="fail"),
            CheckItem("unit-tests", state="SUCCESS", bucket="pass"),
        ]
        required, other = rules.partition_checks(checks)
        self.assertEqual(["git-flow", "AI review"], [c.name for c in required])
        self.assertEqual(["unit-tests"], [c.name for c in other])


if __name__ == "__main__":
    unittest.main()
