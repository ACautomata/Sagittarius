"""External seam tests for #21 draft pending activation, PR lifecycle rules, and standard drift.

Seams exercised: PostToolUse Bash `prreview` hook entry (in-process with injected
Clock/Sleeper and real subprocess for silent exit paths), `cli.py review`
subcommands (`status`, `wait`, `resume`, `reconcile`, auto-detect `gh pr create`
hook), and persisted state / shared FakeGhCli write log / "not called" logs.
Zero real sleeps and zero real network access.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from adapters.ci_assets import CiAssetCatalog
from adapters.cli import main as cli_main
from adapters.prreview import main as prreview_main
from adapters.review_cli import ReviewCli
from adapters.review_readiness import CiReviewAssets
from review.model import (
    LoopStatus,
    PauseReason,
    ReviewLoop,
    ReviewPolicy,
    ReviewStandardSnapshot,
)
from tests.test_init_end_to_end import PLUGIN_ROOT
from tests.test_review_attach_stop_cli import LABEL
from tests.test_review_autodetect_hook import PrReviewHookSandbox
from tests.test_review_wait_cli import HookedSleeper

PRREVIEW_ENTRY = PLUGIN_ROOT / "hooks" / "prreview.py"

IMPORTANT_FINDING: dict[str, Any] = {
    "severity": "Important",
    "summary": "Check session token expiry before refresh",
    "path": "auth/session.py",
    "line": 42,
    "fingerprint": "imp-session-21",
}


class LifecycleRulesSandbox:
    """Shared composition sandbox for lifecycle hook and CLI tests."""

    def __init__(self, tmp: Path) -> None:
        self.h = PrReviewHookSandbox(tmp)
        self.sb = self.h.sb
        self.policy = ReviewPolicy()

    def current_snapshot(self, rules_text: str = "rule v1") -> ReviewStandardSnapshot:
        info = CiReviewAssets().info()
        return self.policy.build_snapshot(
            info.action_sha, None, info.default_review_model, rules_text
        )

    def seed_loop(
        self,
        pr: dict[str, Any],
        session_id: str = "sess-life",
        **overrides: Any,
    ) -> ReviewLoop:
        base: dict[str, Any] = {
            "status": LoopStatus.WATCHING,
            "standard_snapshot": self.current_snapshot(),
        }
        base.update(overrides)
        return self.h.wait_harness.seed_loop(pr, session_id, **base)

    def bash_payload(
        self,
        command: str = "git status --short",
        session_id: str = "sess-life",
        tool_use_id: str = "toolu-life-1",
    ) -> dict[str, Any]:
        return self.h.make_payload(
            command, session_id=session_id, tool_use_id=tool_use_id, cwd=self.sb.root
        )

    def run_prreview_inprocess(
        self, payload: dict[str, Any] | str, sleeper: Any = None
    ) -> tuple[int, str, str]:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        out, err = io.StringIO(), io.StringIO()
        env = dict(self.sb.env)
        active_sleeper = sleeper if sleeper is not None else HookedSleeper(self.sb.clock, max_sleeps=40)
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.sb.root)
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(sys, "stdin", io.StringIO(raw)),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = prreview_main(clock=self.sb.clock, sleeper=active_sleeper)
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()

    def run_prreview_subprocess(self, payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PRREVIEW_ENTRY)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(self.sb.root),
            env=dict(self.sb.env),
            timeout=20,
            check=False,
        )

    def run_cli(
        self,
        verb: str,
        args: list[str],
        sleeper: Any = None,
        asset_catalog: CiAssetCatalog | None = None,
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        active_sleeper = sleeper if sleeper is not None else HookedSleeper(self.sb.clock, max_sleeps=40)
        rc_cli = ReviewCli(
            asset_catalog=asset_catalog,
            clock=self.sb.clock,
            sleeper=active_sleeper,
        )
        env = dict(self.sb.env)
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.sb.root)
            with (
                mock.patch.dict(os.environ, env, clear=True),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = cli_main(["review", verb, *args], review_cli=rc_cli)
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()

    def run_wait(
        self, pr_number: int, session_id: str = "sess-life", sleeper: Any = None, asset_catalog: CiAssetCatalog | None = None
    ) -> tuple[int, str, str]:
        return self.run_cli(
            "wait",
            [str(pr_number), "--root", str(self.sb.root), "--session-id", session_id],
            sleeper=sleeper,
            asset_catalog=asset_catalog,
        )

    def run_resume(self, pr_number: int, session_id: str = "sess-life") -> tuple[int, str, str]:
        return self.run_cli(
            "resume",
            [str(pr_number), "--root", str(self.sb.root), "--session-id", session_id],
        )

    def run_reconcile(self, pr_number: int, session_id: str = "sess-life", no_wait: bool = True) -> tuple[int, str, str]:
        args = [str(pr_number), "--root", str(self.sb.root), "--session-id", session_id]
        if no_wait:
            args.append("--no-wait")
        return self.run_cli("reconcile", args)

    def assert_no_remote_forbidden_writes(self) -> None:
        for entry in self.sb.gh_log():
            args = entry["args"]
            joined = " ".join(args)
            if "@claude review stop" in joined:
                raise AssertionError(f"forbidden remote stop comment: {args}")
            if "dismiss" in joined.lower() or "resolveReviewThread" in joined:
                raise AssertionError(f"forbidden dismiss/resolve: {args}")
            if args[:2] in (["pr", "close"], ["pr", "merge"], ["pr", "edit"]):
                raise AssertionError(f"forbidden gh write: {args}")


class PendingDraftActivationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = LifecycleRulesSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.sb = self.box.sb

    def test_bash_pending_still_draft_throttled_by_min_interval_and_tool_use_dedup(self) -> None:
        pr = self.sb.create_pr(501, draft=True)
        loop = self.box.seed_loop(
            pr,
            "sess-life",
            status=LoopStatus.PENDING,
            subscription_requested=False,
            wait_started_at=None,
            wait_deadline_at=None,
        )
        label_count_before = list(self.sb.labels_for(501))
        settings_before = self.sb.sandbox.settings_path.read_bytes()
        self.sb.clear_log()

        code, out, err = self.box.run_prreview_inprocess(
            self.box.bash_payload(tool_use_id="toolu-draft-1")
        )
        self.assertEqual(0, code, out + err)
        self.assertEqual("", out)
        self.assertEqual("", err)
        self.assertEqual([], self.sb.gh_write_calls())
        view_calls = [e["args"] for e in self.sb.gh_log() if e["args"][:2] == ["pr", "view"]]
        self.assertEqual(1, len(view_calls), "one lightweight read-only PR query per check")
        self.assertEqual(len(self.sb.gh_log()), 1, f"only the single PR view should run, got {self.sb.gh_log()}")
        after1 = self.sb.loop_for("sess-life", 501)
        assert after1 is not None
        self.assertEqual(LoopStatus.PENDING, after1.status)
        self.assertFalse(after1.subscription_requested)
        self.assertEqual(self.sb.clock.now(), after1.last_lightweight_check_at)
        self.assertIn("toolu-draft-1", after1.processed_tool_use_ids)

        # Flip remote PR to ready within the minimum interval: hook must not query gh at all.
        self.box.h.update_pr_fields(501, {"isDraft": False})
        self.sb.clear_log()
        before_doc = after1.to_dict()
        code2, out2, err2 = self.box.run_prreview_inprocess(
            self.box.bash_payload(tool_use_id="toolu-draft-2")
        )
        self.assertEqual(0, code2, out2 + err2)
        self.assertEqual("", out2 + err2)
        self.assertEqual([], self.sb.gh_log(), "minimum interval must suppress network calls")
        self.assertEqual(before_doc, self.sb.loop_for("sess-life", 501).to_dict())  # type: ignore[union-attr]

        # Advance beyond min interval but reuse same tool_use_id -> dedup suppresses query.
        self.sb.clock.advance(120.0)
        code3, _, _ = self.box.run_prreview_inprocess(
            self.box.bash_payload(tool_use_id="toolu-draft-1")
        )
        self.assertEqual(0, code3)
        self.assertEqual([], self.sb.gh_log(), "duplicate tool_use_id must be deduplicated without gh calls")

        # Advance again past interval with a fresh tool_use_id, still ready -> activates subscription and bounded wait.
        self.box.h.wait_harness.upsert_ledger(
            501,
            pr["headRefOid"],
            status="active",
            round_no=1,
            findings=[dict(IMPORTANT_FINDING)],
        )
        self.sb.clock.advance(65.0)
        code4, out4, err4 = self.box.run_prreview_inprocess(
            self.box.bash_payload(tool_use_id="toolu-draft-3")
        )
        self.assertEqual(2, code4, out4 + err4)
        self.assertIn("review prepare", err4)
        after4 = self.sb.loop_for("sess-life", 501)
        assert after4 is not None
        self.assertEqual(LoopStatus.WATCHING, after4.status, "ready pending must enter watching via shared subscription")
        self.assertTrue(after4.subscription_requested)
        always_comments = [c for c in self.sb.comments_for(501) if c["body"] == "@claude review always"]
        self.assertEqual(1, len(always_comments), "exactly one @claude review always comment")
        self.assertIn(LABEL, self.sb.labels_for(501))
        self.assertNotEqual(label_count_before, self.sb.labels_for(501))
        self.assertEqual(settings_before, self.sb.sandbox.settings_path.read_bytes())
        self.assertNotIn("@claude review stop", "\n".join(c["body"] for c in self.sb.comments_for(501)))
        self.box.assert_no_remote_forbidden_writes()

        # Further Bash activity on a watching loop is not a reconcile candidate: zero gh calls, no duplicate always.
        self.sb.clear_log()
        code5, _, _ = self.box.run_prreview_inprocess(
            self.box.bash_payload(tool_use_id="toolu-draft-4")
        )
        self.assertEqual(0, code5)
        self.assertEqual([], self.sb.gh_log())
        always_after = [c for c in self.sb.comments_for(501) if c["body"] == "@claude review always"]
        self.assertEqual(1, len(always_after))
        self.assertIsNotNone(loop)

    def test_bash_pending_ready_with_label_workflow_subscribes_and_enters_bounded_wait_waking_important(self) -> None:
        self.box.h.enable_label_workflow(enabled=True)
        pr = self.sb.create_pr(502, draft=True)
        head = pr["headRefOid"]
        self.box.seed_loop(
            pr,
            "sess-life",
            status=LoopStatus.PENDING,
            subscription_requested=False,
            wait_started_at=None,
            wait_deadline_at=None,
        )
        self.box.h.update_pr_fields(502, {"isDraft": False})
        self.box.h.seed_ledger_now(
            502, head, "active", 1,
            [{"severity": "Important", "summary": IMPORTANT_FINDING["summary"], "path": IMPORTANT_FINDING["path"], "line": IMPORTANT_FINDING["line"], "fingerprint": IMPORTANT_FINDING["fingerprint"]}],
        )
        sleeper = HookedSleeper(self.sb.clock, max_sleeps=5)
        self.sb.clear_log()
        code, out, err = self.box.run_prreview_inprocess(
            self.box.bash_payload(command="git status", tool_use_id="toolu-ready-wake"), sleeper=sleeper
        )
        self.assertEqual(2, code, f"stdout={out}\nstderr={err}")
        self.assertEqual("", out)
        self.assertIn(IMPORTANT_FINDING["summary"], err)
        self.assertIn("review prepare", err)
        self.assertIn(head, err)
        self.assertEqual([], sleeper.slept, "open Important on current head wakes immediately on first wait poll without sleeping")
        loop = self.sb.loop_for("sess-life", 502)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertTrue(loop.subscription_requested)
        self.assertIn(LABEL, self.sb.labels_for(502))
        always = [c for c in self.sb.comments_for(502) if c["body"] == "@claude review always"]
        self.assertEqual(1, len(always))
        label_posts = [
            e["args"] for e in self.sb.gh_log()
            if e["args"] and e["args"][0] == "api" and "labels" in " ".join(e["args"]) and "POST" in " ".join(e["args"])
        ]
        self.assertEqual([], label_posts, "label workflow already added label; fallback label POST not needed")
        self.box.assert_no_remote_forbidden_writes()

    def test_explicit_reconcile_on_pending_ready_restores_watching_without_entering_wait(self) -> None:
        self.box.h.enable_label_workflow(enabled=True)
        pr = self.sb.create_pr(503, draft=True)
        self.box.seed_loop(
            pr,
            "sess-life",
            status=LoopStatus.PENDING,
            subscription_requested=False,
            wait_started_at=None,
            wait_deadline_at=None,
        )
        self.box.h.update_pr_fields(503, {"isDraft": False})
        self.sb.clear_log()
        code, out, err = self.box.run_reconcile(503)
        self.assertEqual(0, code, out + err)
        self.assertIn("watching", out)
        loop = self.sb.loop_for("sess-life", 503)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        always = [c for c in self.sb.comments_for(503) if c["body"] == "@claude review always"]
        self.assertEqual(1, len(always))
        self.assertIn(LABEL, self.sb.labels_for(503))


class LifecycleTransitionRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = LifecycleRulesSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.sb = self.box.sb

    def test_ready_to_draft_pauses_without_remote_stop_and_never_auto_leaves_pause_when_ready_again(self) -> None:
        pr = self.sb.create_pr(510)
        head = pr["headRefOid"]
        self.box.seed_loop(pr, "sess-life")
        self.box.h.wait_harness.upsert_ledger(510, head, status="active", round_no=1)
        self.box.h.update_pr_fields(510, {"isDraft": True})
        self.sb.clear_log()
        labels_before = list(self.sb.labels_for(510))

        code, out, err = self.box.run_wait(510)
        self.assertEqual(2, code, out + err)
        self.assertIn("converted-to-draft", err)
        loop = self.sb.loop_for("sess-life", 510)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.CONVERTED_TO_DRAFT, loop.pause_reason)
        self.assertEqual("", loop.lease_id)
        self.assertEqual(labels_before, self.sb.labels_for(510), "remote label must not be removed")
        self.assertEqual([], self.sb.gh_write_calls(), "no @claude review stop or remote writes allowed")

        # Ready again later: must stay paused across wait, reconcile, and Bash hook until explicit resume.
        self.box.h.update_pr_fields(510, {"isDraft": False})
        frozen = loop.to_dict()
        self.sb.clear_log()
        code_w, out_w, err_w = self.box.run_wait(510)
        self.assertEqual(0, code_w, out_w + err_w)
        self.assertEqual("", out_w + err_w)
        self.assertEqual([], self.sb.gh_log(), "paused wait must not query network")

        code_r, out_r, err_r = self.box.run_reconcile(510)
        self.assertEqual(0, code_r, out_r + err_r)
        self.assertEqual([], self.sb.gh_log())

        proc = self.box.run_prreview_subprocess(self.box.bash_payload(tool_use_id="toolu-ready-again"))
        self.assertEqual(0, proc.returncode)
        self.assertEqual("", proc.stderr)
        self.assertEqual([], self.sb.gh_log())
        still = self.sb.loop_for("sess-life", 510)
        assert still is not None
        self.assertEqual(frozen, still.to_dict(), "ready again must not clear converted-to-draft pause without resume")
        self.assertEqual([], self.sb.gh_write_calls())

        # Explicit resume restores watching (with label already present and active ledger aligned).
        code_resume, out_resume, err_resume = self.box.run_resume(510)
        self.assertEqual(0, code_resume, out_resume + err_resume)
        resumed = self.sb.loop_for("sess-life", 510)
        assert resumed is not None
        self.assertEqual(LoopStatus.WATCHING, resumed.status)
        self.assertIsNone(resumed.pause_reason)

    def test_closed_and_merged_become_terminal_release_slot_and_closed_releases_for_new_auto_register(self) -> None:
        self.box.h.enable_label_workflow(enabled=True)
        pr_c = self.sb.create_pr(520)
        self.box.seed_loop(pr_c, "sess-life")
        self.box.h.update_pr_fields(520, {"state": "CLOSED", "mergedAt": None})
        self.sb.clear_log()

        code, out, err = self.box.run_wait(520)
        self.assertEqual(0, code, out + err)
        self.assertEqual("", out + err)
        loop_c = self.sb.loop_for("sess-life", 520)
        assert loop_c is not None
        self.assertEqual(LoopStatus.CLOSED, loop_c.status)
        self.assertFalse(loop_c.occupies_slot)
        self.assertIsNone(self.sb.snapshot().owner_loop("sess-life"), "closed terminal must release session slot")
        self.assertEqual([], self.sb.gh_write_calls())

        pr_m = self.sb.create_pr(521)
        self.box.seed_loop(pr_m, "sess-other")
        self.box.h.update_pr_fields(521, {"state": "MERGED", "mergedAt": "2026-12-30T06:00:00Z"})
        code_m, _, err_m = self.box.run_wait(521, session_id="sess-other")
        self.assertEqual(0, code_m, err_m)
        loop_m = self.sb.loop_for("sess-other", 521)
        assert loop_m is not None
        self.assertEqual(LoopStatus.MERGED, loop_m.status)
        self.assertIsNone(self.sb.snapshot().owner_loop("sess-other"))
        code_s, out_s, _ = self.box.run_cli("status", ["521", "--root", str(self.sb.root), "--session-id", "sess-other"])
        self.assertEqual(0, code_s)
        self.assertIn("merged", out_s)

        # New gh pr create in same session after close releases slot -> auto-registers a new loop.
        info_new = self.box.h.create_pushed_pr("feature/issue-21-after-close-new")
        self.box.h.seed_ledger_now(info_new["number"], info_new["head"], "converged", 1, [])
        self.sb.clear_log()
        proc = self.box.h.run_hook_entry(
            self.box.h.make_payload(
                "gh pr create", stdout=info_new["url"], session_id="sess-life", tool_use_id="toolu-new-after-close"
            )
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        new_loop = self.sb.loop_for("sess-life", info_new["number"])
        assert new_loop is not None
        self.assertTrue(new_loop.subscription_requested, "new PR registered via auto-detect after slot release")
        self.assertEqual(LoopStatus.CONVERGED, new_loop.status)
        old_loop = self.sb.loop_for("sess-life", 520)
        assert old_loop is not None
        self.assertEqual(LoopStatus.CLOSED, old_loop.status, "old closed loop is never resurrected")
        self.box.assert_no_remote_forbidden_writes()

    def test_reopened_terminal_not_auto_revived_by_wait_reconcile_or_hook_but_explicit_resume_restores(self) -> None:
        pr = self.sb.create_pr(522)
        head = pr["headRefOid"]
        self.box.seed_loop(pr, "sess-life")
        self.box.h.wait_harness.upsert_ledger(522, head, status="active", round_no=1)
        self.box.h.update_pr_fields(522, {"state": "CLOSED"})
        code0, _, _ = self.box.run_wait(522)
        self.assertEqual(0, code0)
        closed_loop = self.sb.loop_for("sess-life", 522)
        assert closed_loop is not None
        self.assertEqual(LoopStatus.CLOSED, closed_loop.status)

        # Reopen PR remotely; loop must remain terminal closed on all automatic entries.
        self.box.h.update_pr_fields(522, {"state": "OPEN"})
        before_dict = closed_loop.to_dict()
        self.sb.clear_log()
        code_w, out_w, err_w = self.box.run_wait(522)
        self.assertEqual(0, code_w, out_w + err_w)
        self.assertEqual([], self.sb.gh_log(), "terminal closed wait must not query network")

        code_r, out_r, err_r = self.box.run_reconcile(522)
        self.assertEqual(0, code_r, out_r + err_r)
        self.assertEqual([], self.sb.gh_log())

        proc = self.box.run_prreview_subprocess(self.box.bash_payload(tool_use_id="toolu-reopened-bash"))
        self.assertEqual(0, proc.returncode)
        self.assertEqual("", proc.stderr)
        self.assertEqual([], self.sb.gh_log())
        unchanged = self.sb.loop_for("sess-life", 522)
        assert unchanged is not None
        self.assertEqual(before_dict, unchanged.to_dict(), "reopened must not auto-revive terminal loop")

        # Explicit resume restores watching.
        code_resume, out_resume, err_resume = self.box.run_resume(522)
        self.assertEqual(0, code_resume, out_resume + err_resume)
        resumed = self.sb.loop_for("sess-life", 522)
        assert resumed is not None
        self.assertEqual(LoopStatus.WATCHING, resumed.status)
        self.assertEqual(head, resumed.head_sha)
        self.assertEqual([], self.sb.gh_write_calls())

    def test_converged_terminal_after_new_head_push_not_auto_reopened_until_explicit_resume(self) -> None:
        pr = self.sb.create_pr(523)
        head = pr["headRefOid"]
        self.box.seed_loop(pr, "sess-life")
        self.box.h.wait_harness.upsert_ledger(523, head, status="converged", round_no=2)
        self.sb.clear_log()
        code0, _, err0 = self.box.run_wait(523)
        self.assertEqual(2, code0, err0)
        self.assertIn("converged", err0)
        conv_loop = self.sb.loop_for("sess-life", 523)
        assert conv_loop is not None
        self.assertEqual(LoopStatus.CONVERGED, conv_loop.status)
        self.assertIsNone(self.sb.snapshot().owner_loop("sess-life"))

        # User pushes a new head commit on the PR branch.
        self.sb.git("commit", "-q", "--allow-empty", "-m", "feat: user pushes new head after converge")
        self.sb.git("push", "-q", "origin", f"HEAD:refs/heads/{pr['headRefName']}")
        new_head = self.sb.git("rev-parse", "HEAD")
        self.assertNotEqual(head, new_head)

        frozen = conv_loop.to_dict()
        self.sb.clear_log()
        code_w, _, err_w = self.box.run_wait(523)
        self.assertEqual(0, code_w, err_w)
        code_r, out_r, err_r = self.box.run_reconcile(523)
        self.assertEqual(0, code_r, out_r + err_r)
        proc = self.box.run_prreview_subprocess(self.box.bash_payload(tool_use_id="toolu-conv-new-head"))
        self.assertEqual(0, proc.returncode)
        self.assertEqual("", proc.stderr)
        self.assertEqual([], self.sb.gh_log(), "converged terminal never auto-reopens or polls on automatic entries")
        after_auto = self.sb.loop_for("sess-life", 523)
        assert after_auto is not None
        self.assertEqual(frozen, after_auto.to_dict())
        self.assertEqual([], self.sb.gh_write_calls())

        # Explicit resume realigns and re-enters watching (may send one exact review trigger for new head).
        code_resume, out_resume, err_resume = self.box.run_resume(523)
        self.assertEqual(0, code_resume, out_resume + err_resume)
        resumed = self.sb.loop_for("sess-life", 523)
        assert resumed is not None
        self.assertEqual(LoopStatus.WATCHING, resumed.status)
        self.assertEqual(new_head, resumed.head_sha)
        self.assertNotIn("review prepare\n", out_resume)


    def test_session_closed_auto_resume_rejects_local_head_behind_and_worktree_root_mismatch(self) -> None:
        pr = self.sb.create_pr(524)
        head = pr["headRefOid"]
        loop = self.box.seed_loop(
            pr,
            "sess-life",
            status=LoopStatus.PAUSED,
            pause_reason=PauseReason.SESSION_CLOSED,
        )
        before_dict = loop.to_dict()
        self.assertIn(LABEL, self.sb.labels_for(524))

        # Local HEAD behind remote PR headRefOid (remote == recorded head, local differs).
        self.sb.git("reset", "-q", "--hard", "HEAD~1")
        self.sb.clear_log()
        code_r, out_r, err_r = self.box.run_reconcile(524)
        self.assertEqual(0, code_r, out_r + err_r)
        self.assertEqual([], self.sb.gh_write_calls())
        after_local = self.sb.loop_for("sess-life", 524)
        assert after_local is not None
        self.assertEqual(before_dict, after_local.to_dict())
        self.sb.git("reset", "-q", "--hard", head)

        # Worktree root mismatch (hook cwd / --root resolves to another worktree): zero gh calls.
        wt_other = self.box.h.add_detached_worktree("wt-other-life")
        self.sb.clear_log()
        proc = self.box.run_prreview_subprocess(
            self.box.h.make_payload("git status", session_id="sess-life", tool_use_id="toolu-wt-mm", cwd=wt_other)
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("", proc.stderr)
        self.assertEqual([], self.sb.gh_log(), "worktree root mismatch must not query gh at all")

        code_wt, _, err_wt = self.box.run_cli(
            "reconcile", ["524", "--root", str(wt_other), "--session-id", "sess-life", "--no-wait"]
        )
        self.assertEqual(0, code_wt, err_wt)
        self.assertEqual([], self.sb.gh_log(), "CLI --root worktree mismatch must not query gh")
        still = self.sb.loop_for("sess-life", 524)
        assert still is not None
        self.assertEqual(before_dict, still.to_dict())


class ReviewStandardDriftPollingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = LifecycleRulesSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.sb = self.box.sb

    def test_base_branch_ref_move_and_ledger_review_rules_sha_change_do_not_false_pause_wait(self) -> None:
        pr = self.sb.create_pr(530)
        head = pr["headRefOid"]
        loop = self.box.seed_loop(pr, "sess-life")
        self.box.h.wait_harness.upsert_ledger(
            530, head, status="active", round_no=1, extra_fields={"review_rules_sha": "c" * 40}
        )
        base_before = self.sb.git("rev-parse", "origin/develop")

        def on_sleep(count: int, seconds: float) -> None:
            if count == 1:
                # Normal base branch commit / ref movement plus changed ledger review_rules_sha field.
                self.sb.git("push", "-q", "origin", f"{head}:refs/heads/develop")
                self.box.h.wait_harness.upsert_ledger(
                    530, head, status="converged", round_no=2, extra_fields={"review_rules_sha": "d" * 40}
                )

        sleeper = HookedSleeper(self.sb.clock, on_sleep=on_sleep, max_sleeps=4)
        self.sb.clear_log()
        code, out, err = self.box.run_wait(530, sleeper=sleeper)
        self.assertEqual(2, code, out + err)
        self.assertIn("converged", err)
        self.assertNotIn("review-standard-changed", err)
        self.assertEqual([10.0], sleeper.slept, "must not pause on poll 1; only sleep once then converge on poll 2")
        self.assertNotEqual(base_before, self.sb.git("rev-parse", "origin/develop"))
        after = self.sb.loop_for("sess-life", 530)
        assert after is not None
        self.assertEqual(LoopStatus.CONVERGED, after.status)
        self.assertIsNone(after.pause_reason)
        self.assertEqual(loop.standard_snapshot, after.standard_snapshot)
        self.assertEqual([], self.sb.gh_write_calls())

    def test_review_md_change_pauses_review_standard_changed_and_only_explicit_resume_writes_new_snapshot(self) -> None:
        pr = self.sb.create_pr(531)
        head = pr["headRefOid"]
        loop = self.box.seed_loop(pr, "sess-life")
        self.box.h.wait_harness.upsert_ledger(531, head, status="active", round_no=1)

        def on_sleep(count: int, seconds: float) -> None:
            if count == 1:
                doc = self.sb.read_doc()
                doc["remote_file_overrides"] = {"develop:REVIEW.md": "rule v2 changed"}
                self.sb.write_doc(doc)

        sleeper = HookedSleeper(self.sb.clock, on_sleep=on_sleep, max_sleeps=4)
        self.sb.clear_log()
        code, out, err = self.box.run_wait(531, sleeper=sleeper)
        self.assertEqual(2, code, out + err)
        self.assertIn("review-standard-changed", err)
        self.assertIn("rules_fingerprint", err)
        self.assertEqual([10.0], sleeper.slept)
        paused = self.sb.loop_for("sess-life", 531)
        assert paused is not None
        self.assertEqual(LoopStatus.PAUSED, paused.status)
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, paused.pause_reason)
        self.assertEqual(loop.standard_snapshot, paused.standard_snapshot, "drift pause keeps old baseline until explicit resume")
        self.assertEqual([], self.sb.gh_write_calls())

        # While paused for drift, subsequent wait does zero network and never auto-resumes.
        self.sb.clear_log()
        code_w2, out_w2, err_w2 = self.box.run_wait(531)
        self.assertEqual(0, code_w2, out_w2 + err_w2)
        self.assertEqual("", out_w2 + err_w2)
        self.assertEqual([], self.sb.gh_log())

        # Explicit resume passes full validation and writes the new snapshot.
        code_r, out_r, err_r = self.box.run_resume(531)
        self.assertEqual(0, code_r, out_r + err_r)
        resumed = self.sb.loop_for("sess-life", 531)
        assert resumed is not None and resumed.standard_snapshot is not None
        assert loop.standard_snapshot is not None
        self.assertEqual(LoopStatus.WATCHING, resumed.status)
        self.assertNotEqual(loop.standard_snapshot.rules_fingerprint, resumed.standard_snapshot.rules_fingerprint)

    def test_review_model_variable_change_pauses_review_standard_changed_in_wait(self) -> None:
        pr = self.sb.create_pr(532)
        head = pr["headRefOid"]
        self.box.seed_loop(pr, "sess-life")
        self.box.h.wait_harness.upsert_ledger(532, head, status="active", round_no=1)

        def on_sleep(count: int, seconds: float) -> None:
            if count == 1:
                doc = self.sb.read_doc()
                doc["variables"] = {"SAGITTARIUS_REVIEW_MODEL": "claude-experimental-review"}
                self.sb.write_doc(doc)

        sleeper = HookedSleeper(self.sb.clock, on_sleep=on_sleep, max_sleeps=4)
        code, out, err = self.box.run_wait(532, sleeper=sleeper)
        self.assertEqual(2, code, out + err)
        self.assertIn("review-standard-changed", err)
        self.assertIn("review_model", err)
        after = self.sb.loop_for("sess-life", 532)
        assert after is not None
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, after.pause_reason)
        self.assertEqual([], self.sb.gh_write_calls())

    def test_action_sha_change_pauses_first_poll_without_sleep_and_local_state_upgrade_does_not_pause(self) -> None:
        pr = self.sb.create_pr(533)
        head = pr["headRefOid"]
        self.box.seed_loop(pr, "sess-life")
        self.box.h.wait_harness.upsert_ledger(533, head, status="active", round_no=1)

        sleeper = HookedSleeper(self.sb.clock, max_sleeps=2)
        code, out, err = self.box.run_wait(
            533, sleeper=sleeper, asset_catalog=CiAssetCatalog(action_sha="a" * 40)
        )
        self.assertEqual(2, code, out + err)
        self.assertIn("review-standard-changed", err)
        self.assertIn("action_sha", err)
        self.assertEqual([], sleeper.slept, "action_sha drift on poll 1 pauses immediately without sleeping")
        paused = self.sb.loop_for("sess-life", 533)
        assert paused is not None
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, paused.pause_reason)
        self.assertEqual([], self.sb.gh_write_calls())

        # Pure local watcher/storage bookkeeping update with identical 3 standard fields never triggers drift.
        pr2 = self.sb.create_pr(534)
        head2 = pr2["headRefOid"]
        loop2 = self.box.seed_loop(pr2, "sess-local")
        self.box.h.wait_harness.upsert_ledger(534, head2, status="active", round_no=1)

        def local_only_step(count: int, seconds: float) -> None:
            if count == 1:
                local = self.sb.store().snapshot().loop_by_key(loop2.loop_key)
                assert local is not None
                local.record_tool_use("toolu-local-watcher-restart")
                local.updated_at = self.sb.clock.now()
                self.sb.store().save_loop(local)
                self.box.h.wait_harness.upsert_ledger(534, head2, status="converged", round_no=2)

        sleeper2 = HookedSleeper(self.sb.clock, on_sleep=local_only_step, max_sleeps=4)
        code2, out2, err2 = self.box.run_wait(534, session_id="sess-local", sleeper=sleeper2)
        self.assertEqual(2, code2, out2 + err2)
        self.assertIn("converged", err2)
        self.assertNotIn("review-standard-changed", err2)
        after2 = self.sb.loop_for("sess-local", 534)
        assert after2 is not None
        self.assertEqual(LoopStatus.CONVERGED, after2.status)
        self.assertEqual(loop2.standard_snapshot, after2.standard_snapshot)
        self.assertIn("toolu-local-watcher-restart", after2.processed_tool_use_ids)


if __name__ == "__main__":
    unittest.main()
