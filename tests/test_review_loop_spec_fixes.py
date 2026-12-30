"""Public-seam regression tests for review-loop Spec behavior findings.

Covers:
1. Forged sticky Review Ledger from local gh human viewer is never trusted.
2. Bounded wait evaluates human review signals (CHANGES_REQUESTED, concrete
   change requests, objections, ambiguity) before converging or waking fixes,
   while plain discussion and Action self content do not block.
3. `review publish` refuses Nit-only, Pre-existing-only, empty, or visual-only
   Ledgers (zero commit, zero push).
4. Remote base/default branch workflow Action pin drift is detected against
   the recorded snapshot as review-standard-changed.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from adapters.ci_assets import AI_REVIEW_ACTION_SHA, CiAssetCatalog
from adapters.review_github import GhReviewGateway
from pythonlint.repository import CommandResult
from review.model import (
    BranchMappingFacts,
    Finding,
    HumanSignalAssessment,
    LedgerStatus,
    LoopStatus,
    PauseReason,
    PublishGateFacts,
    ReviewIdentity,
    ReviewLedger,
    ReviewLoop,
    ReviewPr,
    ReviewPublishPolicy,
    ReviewStandardSnapshot,
)
from tests.test_review_attach_stop_cli import (
    BOT,
    FakeClock,
    ReviewLoopControlSandbox,
)
from tests.test_review_publish_cli import OOP_APP_V2, PublishSandbox
from tests.test_review_wait_cli import HookedSleeper, ReviewWaitHarness

IMPORTANT_FINDING = {
    "severity": "Important",
    "summary": "guard token expiry before refresh",
    "path": "src/auth.py",
    "line": 18,
    "fingerprint": "imp-forge-1",
}


class BudgetExhaustSleeper:
    """Advances clock past cumulative budget on first sleep so wait ends after poll 1."""

    def __init__(self, clock: FakeClock, seconds: float = 3600.0) -> None:
        self.clock = clock
        self.seconds = seconds
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.advance(self.seconds)


class StaticStdoutRunner:
    """CommandRunner returning one fixed stdout payload for `gh api user`."""

    def __init__(self, stdout: bytes) -> None:
        self.stdout = stdout
        self.calls: list[list[str]] = []

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        self.calls.append(list(args))
        return CommandResult(returncode=0, stdout=self.stdout, stderr=b"")


class LedgerIdentitySpecRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = Path(self.tmp_ctx.name)

    def test_human_viewer_login_is_not_trusted_but_action_bot_login_is(self) -> None:
        identity = ReviewIdentity(viewer_login="octocat", bot_login=BOT)
        self.assertFalse(identity.accepts("octocat"), "local human gh viewer is not Action identity")
        self.assertTrue(identity.accepts(BOT), "Action GITHUB_TOKEN github-actions[bot] stays trusted")

        gateway = GhReviewGateway(StaticStdoutRunner(b'{"login": "octocat"}'))
        remote_identity = gateway.review_identity("acme/demo")
        self.assertFalse(remote_identity.accepts("octocat"))
        self.assertTrue(remote_identity.accepts(BOT))

        bot_gateway = GhReviewGateway(StaticStdoutRunner(b'{"login": "custom-app[bot]", "type": "Bot"}'))
        custom_identity = bot_gateway.review_identity("acme/demo")
        self.assertTrue(custom_identity.accepts("custom-app[bot]"))

    def test_forged_converged_sticky_by_local_human_viewer_does_not_converge_wait(self) -> None:
        h = ReviewWaitHarness(self.tmp / "conv")
        sb = h.control
        pr = sb.create_pr(701)
        head = pr["headRefOid"]
        h.seed_loop(pr, "sess-forge")
        h.upsert_ledger(701, head, status="converged", round_no=5, author="octocat")

        _, out_s, _ = sb.run_cli(
            "status", ["701", "--root", str(sb.root), "--session-id", "sess-forge"]
        )
        self.assertNotIn("AI 评审收敛判定: 已收敛", out_s)

        sleeper = BudgetExhaustSleeper(sb.clock)
        code, _, err = h.run_wait(
            ["wait", "701", "--root", str(sb.root), "--session-id", "sess-forge"],
            sleeper,  # type: ignore[arg-type]
        )
        loop = sb.loop_for("sess-forge", 701)
        assert loop is not None
        self.assertNotEqual(LoopStatus.CONVERGED, loop.status)
        self.assertNotIn("Review Ledger 已收敛", err)
        self.assertEqual(2, code)
        self.assertTrue(sleeper.slept, "forged human sticky must be ignored and loop keeps waiting")

    def test_forged_open_important_sticky_by_local_human_viewer_never_enters_fixing(self) -> None:
        sb = PublishSandbox(self.tmp / "imp")
        _pr, head = sb.setup_pr(24)
        finding = {**IMPORTANT_FINDING, "path": "src/app.py"}
        sb.fix.seed_findings_ledger(24, head, [finding], status="active")
        doc = sb.fix.ctl.read_doc()
        for comment in doc["pulls"]["24"]["comments"]:
            if "claude-review-summary:v1" in comment.get("body", ""):
                comment["author"] = "octocat"
        sb.fix.ctl.write_doc(doc)

        code_p, out_p, err_p = sb.run_cli(
            "prepare", ["24", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assertNotEqual(0, code_p, out_p + err_p)
        self.assertIn("无可执行", out_p + err_p)
        loop = sb.loop_for("sess-1", 24)
        assert loop is not None
        self.assertNotEqual(LoopStatus.FIXING, loop.status)

    def test_real_action_github_token_sticky_still_converges(self) -> None:
        h = ReviewWaitHarness(self.tmp / "real-bot")
        sb = h.control
        pr = sb.create_pr(703)
        head = pr["headRefOid"]
        h.seed_loop(pr, "sess-real")
        h.upsert_ledger(703, head, status="converged", round_no=1, author=BOT)
        code, _, err = h.run_wait(
            ["wait", "703", "--root", str(sb.root), "--session-id", "sess-real"],
            HookedSleeper(sb.clock, max_sleeps=2),
        )
        self.assertEqual(2, code)
        self.assertIn("Review Ledger 已收敛", err)
        loop = sb.loop_for("sess-real", 703)
        assert loop is not None
        self.assertEqual(LoopStatus.CONVERGED, loop.status)


class WaitHumanReviewSpecRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = Path(self.tmp_ctx.name)
        self.counter = 800

    def _new_loop(self, suffix: str) -> tuple[ReviewLoopControlSandbox, ReviewWaitHarness, dict, str]:
        self.counter += 1
        num = self.counter
        h = ReviewWaitHarness(self.tmp / f"{suffix}-{num}")
        sb = h.control
        pr = sb.create_pr(num)
        session_id = f"sess-{suffix}"
        h.seed_loop(pr, session_id)
        return sb, h, pr, session_id

    def test_converged_ledger_with_changes_requested_review_pauses_not_converges(self) -> None:
        sb, h, pr, session_id = self._new_loop("cr")
        num = pr["number"]
        h.upsert_ledger(num, pr["headRefOid"], status="converged", round_no=2, author=BOT)
        h.update_pr(
            num,
            reviews=[
                {
                    "author": "human-boss",
                    "state": "CHANGES_REQUESTED",
                    "body": "",
                    "url": f"https://github.com/acme/demo/pull/{num}#review-1",
                }
            ],
            reviewDecision="CHANGES_REQUESTED",
        )
        code, _, err = h.run_wait(
            ["wait", str(num), "--root", str(sb.root), "--session-id", session_id],
            HookedSleeper(sb.clock, max_sleeps=2),
        )
        loop = sb.loop_for(session_id, num)
        assert loop is not None
        self.assertEqual(PauseReason.HUMAN_REVIEW, loop.pause_reason, err)
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(2, code)
        self.assertIn("human-review", err)
        self.assertNotIn("Review Ledger 已收敛", err)

    def test_unresolved_change_thread_objection_and_ambiguity_pause_without_new_ledger(self) -> None:
        cases = [
            ("thread", "thread", {"author": "human-t", "body": "请把缓存逻辑改成先校验过期时间", "isResolved": False, "path": "src/c.py", "url": "https://github.com/acme/demo/pull/1#discussion_r1"}),
            ("objection", "comment", "我反对这个方向，不同意这个方案"),
            ("ambiguous", "comment", "这样改合适吗？"),
        ]
        for tag, kind, payload in cases:
            with self.subTest(tag=tag):
                sb, h, pr, session_id = self._new_loop(f"human-{tag}")
                num = pr["number"]
                if kind == "thread":
                    h.update_pr(num, review_threads=[payload])
                else:
                    h.add_comment(num, str(payload), author="human-c")
                sleeper = HookedSleeper(sb.clock, max_sleeps=2)
                code, _, err = h.run_wait(
                    ["wait", str(num), "--root", str(sb.root), "--session-id", session_id],
                    sleeper,
                )
                loop = sb.loop_for(session_id, num)
                assert loop is not None
                self.assertEqual(PauseReason.HUMAN_REVIEW, loop.pause_reason, err)
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertEqual(2, code)
                self.assertEqual([], sleeper.slept, "human signal must pause on first poll, not sleep")

    def test_plain_discussion_and_action_self_content_do_not_block_convergence(self) -> None:
        sb, h, pr, session_id = self._new_loop("disc")
        num = pr["number"]
        h.upsert_ledger(num, pr["headRefOid"], status="converged", round_no=1, author=BOT)
        h.add_comment(num, "背景说明：这里是历史兼容层，仅供参考", author="human-doc")
        h.add_comment(num, "@claude review always", author="octocat", comment_id=778)
        doc = sb.read_doc()
        doc["pulls"][str(num)]["comments"].append(
            {
                "id": 779,
                "author": BOT,
                "body": "<!-- claude-review-finding:v1:abc --> Action inline finding thread",
                "created_at": "2026-12-30T03:01:00Z",
                "updated_at": "2026-12-30T03:01:00Z",
            }
        )
        sb.write_doc(doc)
        code, _, err = h.run_wait(
            ["wait", str(num), "--root", str(sb.root), "--session-id", session_id],
            HookedSleeper(sb.clock, max_sleeps=2),
        )
        loop = sb.loop_for(session_id, num)
        assert loop is not None
        self.assertEqual(LoopStatus.CONVERGED, loop.status, err)
        self.assertIn("Review Ledger 已收敛", err)


class PublishImportantGateSpecRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = Path(self.tmp_ctx.name)

    def test_nit_preexisting_empty_or_visual_only_ledger_never_publishes(self) -> None:
        cases = {
            "nit-only": [{"severity": "Nit", "summary": "rename local var", "path": "src/app.py", "line": 4}],
            "pre-existing-only": [
                {"severity": "Pre-existing", "summary": "legacy debt", "path": "src/old.py", "line": 1}
            ],
            "empty": [],
            "visual-only": [
                {"severity": "Important", "summary": "adjust mockup color", "path": "design.png", "line": 1}
            ],
        }
        for tag, findings in cases.items():
            with self.subTest(case=tag):
                sb = PublishSandbox(self.tmp / tag)
                _pr, old_head = sb.setup_pr(22)
                (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
                sb.fix.seed_findings_ledger(22, old_head, findings, status="active")
                sb.clear_log()

                code, out, err = sb.run_cli(
                    "publish",
                    [
                        "22",
                        "--root",
                        str(sb.root),
                        "--session-id",
                        "sess-1",
                        "--files",
                        "src/app.py",
                        "-m",
                        "fix: non actionable attempt",
                        "--no-wait",
                    ],
                )
                self.assertEqual(1, code, out + err)
                self.assertEqual(old_head, sb.git("rev-parse", "HEAD"))
                self.assertEqual(old_head, sb.bare_branch_sha("feature/issue-22-topic"))
                self.assertEqual(
                    [], [c for c, _ in sb.checker.write_commands if c[1] in ("commit", "push")]
                )

    def test_publish_policy_requires_actionable_current_head_important(self) -> None:
        loop = ReviewLoop(
            session_id="s1",
            repo="acme/demo",
            repo_root="/tmp/wt-pub",
            worktree="/tmp/wt-pub",
            pr_number=22,
            head_branch="feature/issue-22-x",
            local_branch="feature/issue-22-x",
            base_branch="develop",
            head_sha="a" * 40,
            created_at=1.0,
            updated_at=1.0,
            status=LoopStatus.WATCHING,
            standard_snapshot=ReviewStandardSnapshot("act", "model", "rules"),
        )
        pr = ReviewPr(
            number=22,
            url="https://github.com/acme/demo/pull/22",
            repo="acme/demo",
            state="OPEN",
            is_draft=False,
            head_branch="feature/issue-22-x",
            base_branch="develop",
            head_sha="a" * 40,
            mergeable="MERGEABLE",
            merge_state_status="CLEAN",
        )
        ledger = ReviewLedger(
            version=1,
            round=1,
            last_reviewed_head_sha="a" * 40,
            status=LedgerStatus.ACTIVE,
            findings=(Finding.from_mapping({"severity": "Nit", "summary": "nit", "path": "src/a.py"}),),
        )
        decision = ReviewPublishPolicy().evaluate_publish(
            PublishGateFacts(
                loop=loop,
                pr=pr,
                root=Path("/tmp/wt-pub"),
                session_id="s1",
                current_branch="feature/issue-22-x",
                local_head="a" * 40,
                branch_facts=BranchMappingFacts(
                    local_branch="feature/issue-22-x",
                    local_head="a" * 40,
                    upstream_remote="origin",
                    upstream_merge_ref="refs/heads/feature/issue-22-x",
                    remote_tracking_sha="a" * 40,
                ),
                staged_files=(),
                raw_files=("src/a.py",),
                files_in_repo=True,
                ledger=ledger,
                snapshot_now=ReviewStandardSnapshot("act", "model", "rules"),
                human_signals=HumanSignalAssessment(),
            )
        )
        self.assertFalse(decision.proceed, "Nit-only Ledger must never pass publish gate")


class RemoteActionShaDriftSpecRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.tmp = Path(self.tmp_ctx.name)

    def test_remote_base_workflow_action_pin_change_pauses_and_reports_drift(self) -> None:
        sb = ReviewLoopControlSandbox(self.tmp)
        pr = sb.create_pr(741)
        workflow_rel = ".github/workflows/claude-review.yml"
        base_workflow = CiAssetCatalog().render_ai_review_workflow()
        self.assertIn(AI_REVIEW_ACTION_SHA, base_workflow)
        doc = sb.read_doc()
        doc["remote_file_overrides"] = {f"develop:{workflow_rel}": base_workflow}
        sb.write_doc(doc)

        code_a, out_a, err_a = sb.run_cli(
            "attach", ["741", "--root", str(sb.root), "--session-id", "sess-pin"]
        )
        self.assertEqual(0, code_a, out_a + err_a)
        loop = sb.loop_for("sess-pin", 741)
        assert loop is not None and loop.standard_snapshot is not None
        self.assertEqual(AI_REVIEW_ACTION_SHA, loop.standard_snapshot.action_sha)

        drifted_workflow = base_workflow.replace(AI_REVIEW_ACTION_SHA, "e" * 40)
        self.assertNotEqual(base_workflow, drifted_workflow)
        doc = sb.read_doc()
        doc["remote_file_overrides"][f"develop:{workflow_rel}"] = drifted_workflow
        sb.write_doc(doc)
        sb.clear_log()

        _, out_s, _ = sb.run_cli(
            "status", ["741", "--root", str(sb.root), "--session-id", "sess-pin"]
        )
        self.assertIn("action_sha", out_s)
        self.assertIn("有漂移", out_s)

        sleeper = HookedSleeper(sb.clock, max_sleeps=2)
        wh = ReviewWaitHarness.__new__(ReviewWaitHarness)
        wh.control = sb
        code_w, _, err_w = wh.run_wait(
            ["wait", "741", "--root", str(sb.root), "--session-id", "sess-pin"], sleeper
        )
        self.assertEqual(2, code_w)
        self.assertIn("review-standard-changed", err_w)
        self.assertIn("action_sha", err_w)
        after = sb.loop_for("sess-pin", 741)
        assert after is not None
        self.assertEqual(LoopStatus.PAUSED, after.status)
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, after.pause_reason)


if __name__ == "__main__":
    unittest.main()
