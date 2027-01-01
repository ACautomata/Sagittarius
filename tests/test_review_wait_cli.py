"""Primary-seam CLI tests for `review wait` bounded waiting (Issue #17).

Uses real local git / bare origin + shared FakeGhCli + temp CLAUDE_PLUGIN_DATA
with injected fake Clock/Sleeper ports (zero real sleeps or network calls).
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from adapters.cli import main as cli_main
from adapters.review_cli import ReviewCli
from adapters.review_format import ReviewReportFormatter
from review.model import LoopStatus, PauseReason, PREPARE_SUBCOMMAND, ReviewLoop, ReviewWaitPolicy
from tests.test_init_end_to_end import PLUGIN_ROOT
from tests.test_review_attach_stop_cli import (
    BOT,
    LABEL,
    ReviewLoopControlSandbox,
)

PREPARE_TEMPLATE = (
    'python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review prepare '
    "{pr} --root {worktree} --session-id {session_id}"
)


class ReviewWaitHarness:
    """Composes ReviewLoopControlSandbox with Ledger seeding and wait helpers."""

    def __init__(self, tmp: Path) -> None:
        self.control = ReviewLoopControlSandbox(tmp)

    @property
    def root(self) -> Path:
        return self.control.root

    def loop_for(self, session_id: str, pr_number: int) -> ReviewLoop | None:
        return self.control.loop_for(session_id, pr_number)

    def seed_loop(self, pr: dict, session_id: str = "sess-1", **overrides: object) -> ReviewLoop:
        base: dict[str, object] = {
            "session_id": session_id,
            "repo": "acme/demo",
            "repo_root": str(self.root),
            "worktree": str(self.root),
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "head_branch": pr["headRefName"],
            "local_branch": self.control.git("symbolic-ref", "--short", "HEAD"),
            "base_branch": pr["baseRefName"],
            "head_sha": pr["headRefOid"],
            "status": LoopStatus.WATCHING,
            "created_at": self.control.clock.now(),
            "updated_at": self.control.clock.now(),
            "wait_started_at": self.control.clock.now(),
            "wait_deadline_at": self.control.clock.now() + 1800.0,
            "subscription_requested": True,
        }
        base.update(overrides)
        loop = ReviewLoop(**base)  # type: ignore[arg-type]
        self.control.store().save_loop(loop)
        if loop.subscription_requested:
            doc = self.control.read_doc()
            pr_entry = doc["pulls"][str(pr["number"])]
            names = [
                item.get("name") if isinstance(item, dict) else str(item)
                for item in pr_entry.get("labels", [])
            ]
            if LABEL not in names:
                pr_entry.setdefault("labels", []).append({"name": LABEL})
                self.control.write_doc(doc)
        return loop

    def upsert_ledger(
        self,
        pr_number: int,
        head: str,
        status: str = "active",
        round_no: int = 1,
        findings: list[dict] | None = None,
        author: str = BOT,
        extra_fields: dict | None = None,
        summary_lines: list[str] | None = None,
    ) -> None:
        payload: dict[str, object] = {
            "version": 1,
            "round": round_no,
            "last_reviewed_head_sha": head,
            "status": status,
            "findings": findings if findings is not None else [],
        }
        if extra_fields:
            payload.update(extra_fields)
        token = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        lines = ["<!-- claude-review-summary:v1 -->", "## AI Review Summary"]
        lines.extend(summary_lines or [])
        body = "\n".join(lines) + f"\n<!-- claude-review-ledger:v1:{token} -->\n"

        doc = self.control.read_doc()
        comments = doc["pulls"][str(pr_number)].setdefault("comments", [])
        replaced = False
        next_id = 1000 + sum(len(p.get("comments", [])) for p in doc["pulls"].values())
        for item in comments:
            if isinstance(item, dict) and str(item.get("body", "")).startswith("<!-- claude-review-summary:v1 -->"):
                item["body"] = body
                item["author"] = author
                item["updated_at"] = f"2026-12-30T02:{round_no:02d}:00Z"
                replaced = True
                break
        if not replaced:
            comments.append({
                "id": max(900, next_id),
                "author": author,
                "body": body,
                "created_at": "2026-12-30T01:00:00Z",
                "updated_at": f"2026-12-30T02:{round_no:02d}:00Z",
            })
        self.control.write_doc(doc)

    def add_comment(self, pr_number: int, body: str, author: str = "human-reviewer", comment_id: int = 777) -> None:
        doc = self.control.read_doc()
        items = doc["pulls"][str(pr_number)].setdefault("comments", [])
        items.append({
            "id": comment_id,
            "author": author,
            "body": body,
            "created_at": "2026-12-30T03:00:00Z",
            "updated_at": "2026-12-30T03:00:00Z",
        })
        self.control.write_doc(doc)

    def update_pr(self, pr_number: int, **fields: object) -> None:
        doc = self.control.read_doc()
        doc["pulls"][str(pr_number)].update(fields)
        self.control.write_doc(doc)

    def run_wait(
        self,
        args: list[str],
        sleeper: HookedSleeper,
        policy: ReviewWaitPolicy | None = None,
    ) -> tuple[int, str, str]:
        sb = self.control
        out, err = io.StringIO(), io.StringIO()
        rc_cli = ReviewCli(clock=sb.clock, sleeper=sleeper, wait_policy=policy)
        env = dict(sb.env)
        prev_cwd = Path.cwd()
        try:
            os.chdir(sb.root)
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
                code = cli_main(["review", *args], review_cli=rc_cli)
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()

    @staticmethod
    def extract_command(stderr_text: str, verb: str) -> list[str]:
        for line in stderr_text.splitlines():
            stripped = line.strip()
            if "cli.py" in stripped and f" review {verb} " in stripped:
                expanded = stripped.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN_ROOT))
                tokens = shlex.split(expanded)
                idx = tokens.index("review")
                return tokens[idx:]
        raise AssertionError(f"no exact {verb} command found in stderr:\n{stderr_text}")


class ReviewWaitImportantWakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_open_important_on_current_head_exits_2_with_prepare_guidance_and_cursor(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(170)
        head = pr["headRefOid"]
        self.h.seed_loop(pr, "sess-w1")
        self.h.upsert_ledger(
            170,
            head,
            status="active",
            round_no=1,
            findings=[
                {"severity": "Important", "summary": "SQL injection in query builder", "path": "app/db.py", "line": 42, "fingerprint": "imp-1"},
                {"severity": "Nit", "summary": "rename variable", "path": "app/db.py", "line": 3},
            ],
        )
        sb.clear_log()
        settings_before = sb.sandbox.settings_sha256()

        code, out, err = sb.run_cli(
            "wait", ["170", "--root", str(sb.root), "--session-id", "sess-w1"]
        )
        self.assertEqual(2, code, f"stdout={out}\nstderr={err}")
        self.assertIn("170", err)
        self.assertIn(head, err)
        self.assertIn("SQL injection in query builder", err)
        expected_cmd = PREPARE_TEMPLATE.format(pr=170, worktree=sb.root, session_id="sess-w1")
        self.assertIn(expected_cmd, err)
        self.assertIn("门禁", err)
        self.assertIn("提交", err)
        self.assertIn("推送", err)

        loop = self.h.loop_for("sess-w1", 170)
        assert loop is not None
        self.assertEqual(1, loop.cursor_round)
        self.assertEqual(head, loop.cursor_head_sha)

        self.assertEqual([], sb.gh_write_calls(), f"unexpected gh writes: {sb.gh_write_calls()}")
        self.assertEqual(settings_before, sb.sandbox.settings_sha256())

    def test_wake_guidance_aligns_with_review_prepare_contract(self) -> None:
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command", required=True)
        review_parser = sub.add_parser("review")
        ReviewCli().configure_parser(review_parser)
        review_action = next(
            a for a in review_parser._actions if getattr(a, "choices", None) and "status" in a.choices
        )
        self.assertIn("wait", review_action.choices)
        self.assertIn("prepare", review_action.choices)
        self.assertEqual("prepare", PREPARE_SUBCOMMAND)
        self.assertTrue((PLUGIN_ROOT / "cli.py").is_file())

        worktree = str(self.h.root)
        session_id = "sess-w1"
        formatter = ReviewReportFormatter()
        expected_cmd = formatter.prepare_command(170, worktree, session_id)
        self.assertEqual(expected_cmd, formatter.open_important_wakeup_guidance(170, worktree, session_id).split("`")[1])

        loop = ReviewLoop(
            session_id=session_id,
            repo="acme/demo",
            repo_root=worktree,
            worktree=worktree,
            pr_number=170,
            pr_url="https://github.com/acme/demo/pull/170",
            head_sha="a" * 40,
            head_branch="feature/test",
            base_branch="develop",
            created_at=100.0,
            updated_at=100.0,
        )
        wake_cmd = formatter.prepare_command(loop.pr_number, loop.worktree, loop.session_id)
        self.assertEqual(expected_cmd, wake_cmd)
        tokens = shlex.split(wake_cmd)
        ns = parser.parse_args(tokens[2:])
        self.assertEqual("review", ns.command)
        self.assertEqual("prepare", ns.review_command)
        self.assertEqual("170", ns.selector)
        self.assertEqual(worktree, ns.root)
        self.assertEqual(session_id, ns.session_id)


class HookedSleeper:
    """Instant Sleeper fake advancing FakeClock and running an optional callback."""

    def __init__(self, clock, on_sleep=None, max_sleeps: int = 40) -> None:
        self.clock = clock
        self.slept: list[float] = []
        self.on_sleep = on_sleep
        self.max_sleeps = max_sleeps

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.advance(seconds)
        if len(self.slept) > self.max_sleeps:
            raise AssertionError(f"wait exceeded expected sleep bound ({self.max_sleeps}): {self.slept[:30]}")
        if self.on_sleep is not None:
            self.on_sleep(len(self.slept), seconds)


class ReviewWaitSilentExitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        sb = self.h.control
        self.sleeper = HookedSleeper(sb.clock)
        sb.sleeper = self.sleeper

    def test_paused_terminal_missing_or_wrong_session_loop_exits_0_immediately_silent(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(171)
        cases = (
            {"status": LoopStatus.PAUSED, "pause_reason": PauseReason.DIRTY_WORKTREE},
            {"status": LoopStatus.PAUSED, "pause_reason": PauseReason.SESSION_CLOSED},
            {"status": LoopStatus.CONVERGED},
            {"status": LoopStatus.STOPPED},
        )
        for idx, overrides in enumerate(cases):
            sid = f"sess-s-{idx}"
            self.h.seed_loop(pr, sid, **overrides)
            sb.clear_log()
            code, out, err = sb.run_cli("wait", ["171", "--root", str(sb.root), "--session-id", sid])
            self.assertEqual(0, code, f"case {idx}: {out} {err}")
            self.assertEqual("", err, f"exit 0 must not write stderr, case {idx}")
            self.assertEqual([], sb.gh_log(), f"paused/terminal loop must not poll remote: case {idx}")

        self.h.seed_loop(pr, "sess-owner")
        sb.clear_log()
        code, out, err = sb.run_cli("wait", ["171", "--root", str(sb.root), "--session-id", "sess-other"])
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertEqual([], sb.gh_log())

        code, out, err = sb.run_cli("wait", ["999", "--root", str(sb.root), "--session-id", "sess-owner"])
        self.assertEqual(0, code)
        self.assertEqual("", err)

    def test_non_git_root_or_invalid_selector_never_exit_2(self) -> None:
        sb = self.h.control
        plain = Path(self.enterContext(tempfile.TemporaryDirectory()))
        code, out, err = sb.run_cli("wait", ["171", "--root", str(plain), "--session-id", "s"])
        self.assertNotEqual(2, code)
        self.assertEqual("", err) if code == 0 else self.assertTrue(err)

        pr = sb.create_pr(171)
        self.h.seed_loop(pr, "sess-badsel")
        code, out, err = sb.run_cli("wait", ["not-a-pr", "--root", str(sb.root), "--session-id", "sess-badsel"])
        self.assertNotEqual(2, code)
        self.assertNotEqual(0, code)

    def test_stale_ledger_ignored_and_same_round_duplicate_not_rewoken(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(172)
        head = pr["headRefOid"]
        stale_head = "0" * 40
        self.h.seed_loop(pr, "sess-stale")
        self.h.upsert_ledger(
            172,
            stale_head,
            status="active",
            round_no=1,
            findings=[{"severity": "Important", "summary": "old head issue", "path": "a.py", "line": 1}],
        )

        def stop_after_two_sleeps(count: int, seconds: float) -> None:
            if count == 2:
                loop = self.h.loop_for("sess-stale", 172)
                assert loop is not None
                loop.revoke_lease()
                sb.store().save_loop(loop)

        self.sleeper.on_sleep = stop_after_two_sleeps
        code, out, err = sb.run_cli("wait", ["172", "--root", str(sb.root), "--session-id", "sess-stale"])
        self.assertEqual(0, code, err)
        self.assertEqual("", err)
        self.assertEqual([10.0, 20.0], self.sleeper.slept)
        loop_after = self.h.loop_for("sess-stale", 172)
        assert loop_after is not None
        self.assertEqual(0, loop_after.cursor_round, "stale ledger must never advance cursor")

        # Now seed current head round 1 open Important and verify only ONE wake; a subsequent wait must not re-wake same round.
        self.h.upsert_ledger(
            172,
            head,
            status="active",
            round_no=1,
            findings=[{"severity": "Important", "summary": "current issue", "path": "b.py", "line": 9}],
        )
        self.sleeper.slept.clear()
        self.sleeper.on_sleep = None
        code1, out1, err1 = sb.run_cli("wait", ["172", "--root", str(sb.root), "--session-id", "sess-stale"])
        self.assertEqual(2, code1, err1)
        self.assertIn("current issue", err1)

        # Same round ledger unchanged -> duplicate is ignored (exit 0 silent).
        self.sleeper.slept.clear()

        def stop_once(count: int, seconds: float) -> None:
            if count == 1:
                loop = self.h.loop_for("sess-stale", 172)
                assert loop is not None
                loop.revoke_lease()
                sb.store().save_loop(loop)

        self.sleeper.on_sleep = stop_once
        code2, out2, err2 = sb.run_cli("wait", ["172", "--root", str(sb.root), "--session-id", "sess-stale"])
        self.assertEqual(0, code2, err2)
        self.assertEqual("", err2)

    def test_open_important_arriving_mid_wait_uses_first_10s_poll_and_wakes_once(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(173)
        head = pr["headRefOid"]
        self.h.seed_loop(pr, "sess-mid")

        def deliver_on_first_sleep(count: int, seconds: float) -> None:
            if count == 1:
                self.h.upsert_ledger(
                    173,
                    head,
                    status="active",
                    round_no=1,
                    findings=[{"severity": "Important", "summary": "late ledger finding", "path": "c.py", "line": 7}],
                )

        self.sleeper.on_sleep = deliver_on_first_sleep
        code, out, err = sb.run_cli("wait", ["173", "--root", str(sb.root), "--session-id", "sess-mid"])
        self.assertEqual(2, code, err)
        self.assertEqual([10.0], self.sleeper.slept, "first poll at t=0, then 10s sleep, then wake on new Ledger")
        self.assertIn("late ledger finding", err)
        self.assertIn("review prepare 173", err)


class ReviewWaitConvergedEscalatedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        sb = self.h.control
        self.sleeper = HookedSleeper(sb.clock, max_sleeps=2)
        sb.sleeper = self.sleeper

    def _seed_pr_metadata(self, pr_number: int) -> None:
        doc = self.h.control.read_doc()
        pr = doc["pulls"][str(pr_number)]
        pr["labels"] = [LABEL]
        doc["pr_checks"] = [
            {"name": "git-flow", "state": "SUCCESS", "bucket": "pass", "link": "https://github.com/acme/demo/runs/1"},
            {"name": "unit-tests", "state": "FAILURE", "bucket": "fail", "link": "https://github.com/acme/demo/runs/2"},
        ]
        pr["review_threads"] = [
            {
                "id": "t-human-1",
                "author": "human-reviewer",
                "body": "背景说明：边缘用例的背景讨论，仅供参考，无修改要求",
                "isResolved": False,
                "url": "https://github.com/acme/demo/pull/1#discussion_r1",
            }
        ]
        self.h.control.write_doc(doc)

    def test_converged_current_head_sets_terminal_wakes_once_and_reports_both_overviews(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(174)
        head = pr["headRefOid"]
        self._seed_pr_metadata(174)
        self.h.seed_loop(pr, "sess-conv")
        self.h.upsert_ledger(174, head, status="converged", round_no=2, findings=[])
        sb.clear_log()

        code, out, err = sb.run_cli("wait", ["174", "--root", str(sb.root), "--session-id", "sess-conv"])
        self.assertEqual(2, code, f"out={out}\nerr={err}")
        self.assertIn(head, err)
        self.assertIn("converged", err.lower())
        self.assertIn("收敛", err)
        self.assertIn("可合并", err)
        self.assertIn("status", err)
        self.assertIn("unit-tests", err)
        self.assertIn("人工", err)

        loop = self.h.loop_for("sess-conv", 174)
        assert loop is not None
        self.assertEqual(LoopStatus.CONVERGED, loop.status)
        self.assertEqual("", loop.lease_id)
        self.assertNotIn("sess-conv", sb.snapshot().session_owners)

        self.assertEqual([], sb.gh_write_calls(), f"converged must not write remotely: {sb.gh_write_calls()}")

        sb.clear_log()
        code2, out2, err2 = sb.run_cli("wait", ["174", "--root", str(sb.root), "--session-id", "sess-conv"])
        self.assertEqual(0, code2)
        self.assertEqual("", err2)
        self.assertEqual([], sb.gh_log())

    def test_stale_converged_ledger_does_not_converge_loop(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(175)
        self._seed_pr_metadata(175)
        self.h.seed_loop(pr, "sess-stale-conv")
        self.h.upsert_ledger(175, "f" * 40, status="converged", round_no=1)

        def revoke_after_sleep(count: int, seconds: float) -> None:
            if count == 1:
                loop = self.h.loop_for("sess-stale-conv", 175)
                assert loop is not None
                loop.revoke_lease()
                sb.store().save_loop(loop)

        self.sleeper.on_sleep = revoke_after_sleep
        code, out, err = sb.run_cli("wait", ["175", "--root", str(sb.root), "--session-id", "sess-stale-conv"])
        self.assertEqual(0, code)
        self.assertEqual("", err)
        loop = self.h.loop_for("sess-stale-conv", 175)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)

    def test_escalated_oscillation_label_removed_and_round_cap_pause_escalated_once(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(176)
        head = pr["headRefOid"]
        self._seed_pr_metadata(176)
        # Simulate A->B->A oscillation: Ledger escalated with 0 open Important AND Action removed label.
        self.h.seed_loop(pr, "sess-esc")
        self.h.upsert_ledger(176, head, status="escalated", round_no=3, findings=[])
        doc = sb.read_doc()
        doc["pulls"]["176"]["labels"] = []
        sb.write_doc(doc)
        sb.clear_log()

        code, out, err = sb.run_cli("wait", ["176", "--root", str(sb.root), "--session-id", "sess-esc"])
        self.assertEqual(2, code, f"out={out}\nerr={err}")
        self.assertIn("escalated", err)
        self.assertIn("resume", err)
        loop = self.h.loop_for("sess-esc", 176)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.ESCALATED, loop.pause_reason)
        self.assertEqual("", loop.lease_id)
        self.assertEqual("escalated", loop.notified_pause_reason)
        self.assertEqual([], sb.gh_write_calls(), f"must never resend always or re-add label: {sb.gh_write_calls()}")
        self.assertEqual([], sb.labels_for(176))

        sb.clear_log()
        code2, out2, err2 = sb.run_cli("wait", ["176", "--root", str(sb.root), "--session-id", "sess-esc"])
        self.assertEqual(0, code2)
        self.assertEqual("", err2)
        self.assertEqual([], sb.gh_log())

        # Round cap case: round=3 status active with open Important -> escalated pause, NOT fix wake.
        pr2 = sb.create_pr(177)
        head2 = pr2["headRefOid"]
        self._seed_pr_metadata(177)
        self.h.seed_loop(pr2, "sess-cap")
        self.h.upsert_ledger(
            177,
            head2,
            status="active",
            round_no=3,
            findings=[{"severity": "Important", "summary": "still broken on round 3", "path": "x.py"}],
        )
        sb.clear_log()
        code3, out3, err3 = sb.run_cli("wait", ["177", "--root", str(sb.root), "--session-id", "sess-cap"])
        self.assertEqual(2, code3, f"out={out3}\nerr={err3}")
        self.assertNotIn("review prepare", err3, "round-cap must escalate rather than start another fix round")
        loop3 = self.h.loop_for("sess-cap", 177)
        assert loop3 is not None
        self.assertEqual(LoopStatus.PAUSED, loop3.status)
        self.assertEqual(PauseReason.ESCALATED, loop3.pause_reason)
        self.assertEqual([], sb.gh_write_calls())


class ReviewWaitSegmentHandoffTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.sb = self.h.control

    def test_segment_540s_backoff_sequence_and_exact_rewait_handoff(self) -> None:
        sb = self.sb
        pr = sb.create_pr(180)
        head = pr["headRefOid"]
        self.h.seed_loop(pr, "sess-seg")
        before = self.h.loop_for("sess-seg", 180)
        assert before is not None

        s1 = HookedSleeper(sb.clock, max_sleeps=25)
        code1, out1, err1 = self.h.run_wait(
            ["wait", "180", "--root", str(sb.root), "--session-id", "sess-seg"], s1
        )
        self.assertEqual(2, code1, f"out={out1}\nerr={err1}")
        expected_sleeps = [10.0, 20.0] + [30.0] * 17
        self.assertEqual(expected_sleeps, s1.slept)
        self.assertAlmostEqual(540.0, sum(s1.slept))
        self.assertAlmostEqual(before.updated_at + 540.0, sb.clock.now())

        after1 = self.h.loop_for("sess-seg", 180)
        assert after1 is not None
        self.assertEqual(LoopStatus.WATCHING, after1.status)
        self.assertEqual(0, after1.cursor_round, "segment handoff must not consume review rounds or advance cursor")
        self.assertEqual(before.wait_deadline_at, after1.wait_deadline_at, "handoff must not reset cumulative 30m deadline")
        self.assertEqual("", after1.lease_id, "handoff releases lease for next segment")

        self.assertIn(head, err1)
        self.assertIn("wait_generation", err1)
        cmd_tokens = self.h.extract_command(err1, "wait")
        self.assertIn("--wait-generation", cmd_tokens)
        idx = cmd_tokens.index("--wait-generation")
        gen_token = int(cmd_tokens[idx + 1])
        self.assertEqual(after1.lease_generation, gen_token)

        # Execute exact continuation command in-process with fake clock: segment 2 gets new Ledger after 20s.
        sleeper2 = HookedSleeper(sb.clock, max_sleeps=20)

        def deliver_in_seg2(count: int, seconds: float) -> None:
            if count == 2:
                self.h.upsert_ledger(
                    180,
                    head,
                    status="active",
                    round_no=1,
                    findings=[{"severity": "Important", "summary": "seg2 finding", "path": "s2.py"}],
                )

        sleeper2.on_sleep = deliver_in_seg2
        code2, out2, err2 = self.h.run_wait(cmd_tokens[1:], sleeper2)
        self.assertEqual(2, code2, f"out={out2}\nerr={err2}")
        self.assertEqual([10.0, 20.0], sleeper2.slept)
        self.assertIn("seg2 finding", err2)
        after2 = self.h.loop_for("sess-seg", 180)
        assert after2 is not None
        self.assertEqual(1, after2.cursor_round)
        self.assertEqual(head, after2.cursor_head_sha)

    def test_stale_generation_and_paused_or_taken_over_rewait_exit_0_noop(self) -> None:
        sb = self.sb
        pr = sb.create_pr(181)
        self.h.seed_loop(pr, "sess-fence")

        s1 = HookedSleeper(sb.clock, max_sleeps=25)
        code1, _, err1 = self.h.run_wait(
            ["wait", "181", "--root", str(sb.root), "--session-id", "sess-fence"], s1
        )
        self.assertEqual(2, code1)
        cmd_tokens = self.h.extract_command(err1, "wait")
        args_part = cmd_tokens[1:]
        gen_idx = args_part.index("--wait-generation") + 1
        good_gen = int(args_part[gen_idx])

        for stale_gen in (good_gen - 1, good_gen + 5):
            args_copy = list(args_part)
            args_copy[gen_idx] = str(stale_gen)
            s = HookedSleeper(sb.clock, max_sleeps=2)
            code, out, err = self.h.run_wait(args_copy, s)
            self.assertEqual(0, code, f"stale gen {stale_gen} must no-op, got {code} {err}")
            self.assertEqual("", err)
            self.assertEqual([], s.slept)

        # Pause loop and verify continuation no-ops even with exact generation.
        loop = self.h.loop_for("sess-fence", 181)
        assert loop is not None
        loop.pause(PauseReason.SESSION_CLOSED, sb.clock.now())
        sb.store().save_loop(loop)
        s_paused = HookedSleeper(sb.clock, max_sleeps=2)
        code, _, err = self.h.run_wait(args_part, s_paused)
        self.assertEqual(0, code)
        self.assertEqual("", err)
        self.assertEqual([], s_paused.slept)


class ReviewWaitCumulativeTimeoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.sb = self.h.control

    def test_30m_cumulative_timeout_across_segments_pauses_once_then_exit_0(self) -> None:
        sb = self.sb
        pr = sb.create_pr(190)
        self.h.seed_loop(pr, "sess-to")
        start_now = sb.clock.now()
        base_args = ["wait", "190", "--root", str(sb.root), "--session-id", "sess-to"]
        sb.clear_log()

        # Segments 1..3 hit 540s natural boundaries; segment 4 hits cumulative 1800s deadline.
        for expected_elapsed in (540.0, 1080.0, 1620.0):
            s = HookedSleeper(sb.clock, max_sleeps=25)
            code, out, err = self.h.run_wait(base_args, s)
            self.assertEqual(2, code, f"out={out}\nerr={err}")
            self.assertIn("续等", err)
            self.assertNotIn("review-timeout", err)
            self.assertAlmostEqual(start_now + expected_elapsed, sb.clock.now())
            rewait = self.h.extract_command(err, "wait")
            base_args = rewait[1:]

        s4 = HookedSleeper(sb.clock, max_sleeps=25)
        code4, out4, err4 = self.h.run_wait(base_args, s4)
        self.assertEqual(2, code4, f"out={out4}\nerr={err4}")
        self.assertAlmostEqual(start_now + 1800.0, sb.clock.now())
        self.assertIn("review-timeout", err4)
        self.assertIn("resume", err4)
        self.assertIn("可合并", err4)
        self.assertIn("AI 评审收敛", err4)

        loop = self.h.loop_for("sess-to", 190)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.REVIEW_TIMEOUT, loop.pause_reason)
        self.assertEqual("review-timeout", loop.notified_pause_reason)
        self.assertEqual("", loop.lease_id)
        self.assertEqual(0, loop.cursor_round, "timeout never consumes or fabricates review rounds")
        self.assertEqual([], sb.gh_write_calls())

        for extra in ([], ["--wait-generation", str(loop.lease_generation)]):
            code_after, _, err_after = sb.run_cli(
                "wait", ["190", "--root", str(sb.root), "--session-id", "sess-to", *extra]
            )
            self.assertEqual(0, code_after)
            self.assertEqual("", err_after)
        self.assertFalse(loop.start_watching(sb.clock.now() + 500), "only explicit resume may leave pause")

    def test_head_switch_resets_30m_window_and_timer_only_resets_on_valid_current_ledger(self) -> None:
        sb = self.sb
        pr = sb.create_pr(191)
        head_a = pr["headRefOid"]
        start_now = sb.clock.now()
        self.h.seed_loop(pr, "sess-hs")

        new_sha = "b" * 40

        def push_remote_head_at_sleep(count: int, seconds: float) -> None:
            if count == 1:
                doc = sb.read_doc()
                doc.setdefault("pr_head_overrides", {})["191"] = new_sha
                sb.write_doc(doc)
            elif count == 2:
                loop = self.h.loop_for("sess-hs", 191)
                assert loop is not None
                loop.revoke_lease()
                sb.store().save_loop(loop)

        s = HookedSleeper(sb.clock, on_sleep=push_remote_head_at_sleep, max_sleeps=5)
        code, _, err = self.h.run_wait(
            ["wait", "191", "--root", str(sb.root), "--session-id", "sess-hs"], s
        )
        self.assertEqual(0, code, err)
        self.assertEqual("", err)
        self.assertNotEqual(head_a, new_sha)
        loop = self.h.loop_for("sess-hs", 191)
        assert loop is not None
        self.assertEqual(new_sha, loop.head_sha, "tracked head follows observed remote head change")
        self.assertEqual(start_now + 10.0, loop.wait_started_at, "head switch resets timer start to switch time")
        self.assertEqual(start_now + 10.0 + 1800.0, loop.wait_deadline_at)

        # Stale ledger (head_a now stale) must not advance cursor or extend new head timer.
        self.h.upsert_ledger(
            191,
            head_a,
            status="active",
            round_no=1,
            findings=[{"severity": "Important", "summary": "old A finding", "path": "a.py"}],
        )
        deadline_before = loop.wait_deadline_at

        def revoke_soon(count: int, seconds: float) -> None:
            if count == 1:
                l2 = self.h.loop_for("sess-hs", 191)
                assert l2 is not None
                l2.revoke_lease()
                sb.store().save_loop(l2)

        s2 = HookedSleeper(sb.clock, on_sleep=revoke_soon, max_sleeps=3)
        code2, _, err2 = self.h.run_wait(
            ["wait", "191", "--root", str(sb.root), "--session-id", "sess-hs"], s2
        )
        self.assertEqual(0, code2)
        self.assertEqual("", err2)
        l2 = self.h.loop_for("sess-hs", 191)
        assert l2 is not None
        self.assertEqual(deadline_before, l2.wait_deadline_at, "stale ledger must not extend 30m timer")
        self.assertEqual(0, l2.cursor_round)


class ReviewWaitLedgerWindowResetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_new_active_ledger_without_open_important_advances_cursor_and_resets_window(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(192)
        head = pr["headRefOid"]
        loop0 = self.h.seed_loop(pr, "sess-nit")
        initial_start = loop0.wait_started_at

        def post_ledger_then_revoke(count: int, seconds: float) -> None:
            if count == 1:
                self.h.upsert_ledger(
                    192,
                    head,
                    status="active",
                    round_no=1,
                    findings=[{"severity": "Nit", "summary": "optional nit only", "path": "z.py"}],
                )
            if count == 2:
                loop = self.h.loop_for("sess-nit", 192)
                assert loop is not None
                loop.revoke_lease()
                sb.store().save_loop(loop)

        s = HookedSleeper(sb.clock, on_sleep=post_ledger_then_revoke, max_sleeps=5)
        code, _, err = self.h.run_wait(
            ["wait", "192", "--root", str(sb.root), "--session-id", "sess-nit"], s
        )
        self.assertEqual(0, code, err)
        self.assertEqual("", err, "Nit-only non-converged active ledger must not trigger exit 2 wake")
        loop = self.h.loop_for("sess-nit", 192)
        assert loop is not None
        self.assertEqual(1, loop.cursor_round)
        self.assertEqual(10010.0, loop.wait_started_at, "new valid current-head Ledger resets 30m window")
        self.assertNotEqual(initial_start, loop.wait_started_at)
        self.assertEqual(10010.0 + 1800, loop.wait_deadline_at)


class ReviewWaitSingleFlightAndRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def kill_proc(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def test_two_concurrent_processes_single_flight_other_exits_0_fast_noop(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(200)
        head = pr["headRefOid"]
        self.h.seed_loop(
            pr,
            "sess-sf",
            wait_started_at=time.time(),
            wait_deadline_at=time.time() + 1800.0,
        )
        doc = sb.read_doc()
        barrier_dir = self.h.root.parent / "pr-view-barrier"
        doc["pr_view_barrier_dir"] = str(barrier_dir)
        sb.write_doc(doc)
        self.h.update_pr(200, labels=[{"name": LABEL}])
        sb.clear_log()

        argv = [
            sys.executable,
            str(PLUGIN_ROOT / "cli.py"),
            "review",
            "wait",
            "200",
            "--root",
            str(sb.root),
            "--session-id",
            "sess-sf",
        ]
        p1 = subprocess.Popen(argv, cwd=str(sb.root), env=dict(sb.env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.kill_proc, p1)

        lease_id = ""
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            cur = self.h.loop_for("sess-sf", 200)
            markers = list(barrier_dir.glob("started-*.marker")) if barrier_dir.exists() else []
            if cur is not None and cur.lease_id and markers:
                lease_id = cur.lease_id
                break
            time.sleep(0.025)
        self.assertTrue(lease_id, "first process must claim persisted lease and enter read barrier")

        p2 = subprocess.Popen(argv, cwd=str(sb.root), env=dict(sb.env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.kill_proc, p2)
        out2, err2 = p2.communicate(timeout=25)
        self.assertEqual(0, p2.returncode, f"second concurrent process must exit 0 no-op: {out2}\n{err2}")
        self.assertEqual("", out2)
        self.assertEqual("", err2, "exit 0 single-flight loser must be completely silent on stderr")

        still = self.h.loop_for("sess-sf", 200)
        assert still is not None
        self.assertEqual(lease_id, still.lease_id, "losing process must not overwrite winner lease")
        self.assertIsNone(p1.poll(), "winner process must remain the live waiter")

        self.h.upsert_ledger(
            200,
            head,
            status="active",
            round_no=1,
            findings=[{"severity": "Important", "summary": "fix null deref", "path": "src/a.py", "line": 7, "fingerprint": "i-1"}],
        )
        (barrier_dir / "release").write_text("go", encoding="utf-8")
        out1, err1 = p1.communicate(timeout=25)
        self.assertEqual(2, p1.returncode, f"winner must complete normally after loser exit: {out1}\n{err1}")
        self.assertIn("review prepare", err1)
        self.assertEqual([], sb.gh_write_calls(), "single-flight waiting must never perform remote writes")

    def test_stop_and_session_closed_revocation_mid_wait_exit_0_without_clobbering_state(self) -> None:
        for index, mode in enumerate(("stop", "session-closed", "takeover")):
            with self.subTest(mode=mode):
                sb = self.h.control
                pr_number = 201 + index
                pr = sb.create_pr(pr_number)
                sess = f"sess-rev-{mode}"
                self.h.seed_loop(pr, sess)

                def mutate_on_sleep(count: int, seconds: float, mode: str = mode, sess: str = sess, num: int = pr_number) -> None:
                    if count != 1:
                        return
                    loop = self.h.loop_for(sess, num)
                    assert loop is not None
                    if mode == "stop":
                        loop.stop(sb.clock.now())
                    elif mode == "session-closed":
                        loop.pause(PauseReason.SESSION_CLOSED, sb.clock.now())
                    else:
                        loop.claim_wait_lease("new-owner-lease", sb.clock.now())
                    sb.store().save_loop(loop)

                s = HookedSleeper(sb.clock, on_sleep=mutate_on_sleep, max_sleeps=3)
                code, out, err = self.h.run_wait(
                    ["wait", str(pr_number), "--root", str(sb.root), "--session-id", sess], s
                )
                self.assertEqual(0, code)
                self.assertEqual("", out)
                self.assertEqual("", err, f"{mode} lease revocation must exit 0 silently")
                loop = self.h.loop_for(sess, pr_number)
                assert loop is not None
                if mode == "stop":
                    self.assertEqual(LoopStatus.STOPPED, loop.status)
                    self.assertEqual("", loop.lease_id)
                elif mode == "session-closed":
                    self.assertEqual(LoopStatus.PAUSED, loop.status)
                    self.assertEqual(PauseReason.SESSION_CLOSED, loop.pause_reason)
                    self.assertEqual("", loop.lease_id)
                    code2, _, err2 = self.h.run_wait(
                        ["wait", str(pr_number), "--root", str(sb.root), "--session-id", sess, "--wait-generation", "999"],
                        HookedSleeper(sb.clock, max_sleeps=1),
                    )
                    self.assertEqual(0, code2)
                    self.assertEqual("", err2)
                else:
                    self.assertEqual("new-owner-lease", loop.lease_id)
                    self.assertEqual(LoopStatus.WATCHING, loop.status)

    def test_crash_reentry_reconciles_read_only_and_corrupted_state_refuses_write(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(202)
        head = pr["headRefOid"]
        loop = self.h.seed_loop(pr, "sess-crash")
        loop.lease_id = "orphan-crash-lease"
        loop.lease_generation = 7
        sb.store().save_loop(loop)
        self.h.upsert_ledger(
            202,
            head,
            status="active",
            round_no=2,
            findings=[{"severity": "Important", "summary": "resource leak", "path": "src/b.py", "line": 12}],
        )
        sb.clear_log()

        code, _, err = self.h.run_wait(
            ["wait", "202", "--root", str(sb.root), "--session-id", "sess-crash"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertEqual(2, code, err)
        self.assertIn("review prepare", err)
        self.assertEqual([], sb.gh_write_calls(), "crash re-entry must only reconcile read-only and never write remote")
        after = self.h.loop_for("sess-crash", 202)
        assert after is not None
        self.assertEqual(2, after.cursor_round)
        self.assertEqual("", after.lease_id)

        def revoke_first(count: int, seconds: float) -> None:
            cur = self.h.loop_for("sess-crash", 202)
            assert cur is not None
            cur.revoke_lease()
            sb.store().save_loop(cur)

        again, _, err_again = self.h.run_wait(
            ["wait", "202", "--root", str(sb.root), "--session-id", "sess-crash"],
            HookedSleeper(sb.clock, on_sleep=revoke_first, max_sleeps=2),
        )
        self.assertEqual(0, again, "same cursor round must not wake twice after crash recovery")
        self.assertEqual("", err_again)

        state_path = sb.data_dir / "review-loops.json"
        corrupt_bytes = b'{"version": 1, "loops": {"sess-crash#202": {"broken": true}}, "session_owners": {}}\n'
        state_path.write_bytes(corrupt_bytes)
        sb.clear_log()
        code_bad, _, err_bad = self.h.run_wait(
            ["wait", "202", "--root", str(sb.root), "--session-id", "sess-crash"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertNotEqual(2, code_bad, "state corruption is not an exit 2 wake signal")
        self.assertEqual(1, code_bad)
        self.assertNotEqual("", err_bad)
        self.assertEqual(corrupt_bytes, state_path.read_bytes(), "corrupted state must never be overwritten")
        self.assertEqual([], sb.gh_write_calls(), "state corruption must refuse before remote side effects")


class ReviewWaitExternalSignalsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def run_with_revoke_after(self, sess: str, pr_number: int, mutate, max_sleeps: int = 8) -> tuple[int, str, str, HookedSleeper]:
        sb = self.h.control

        def on_sleep(count: int, seconds: float) -> None:
            mutate(count, seconds)

        s = HookedSleeper(sb.clock, on_sleep=on_sleep, max_sleeps=max_sleeps)
        code, out, err = self.h.run_wait(
            ["wait", str(pr_number), "--root", str(sb.root), "--session-id", sess], s
        )
        return code, out, err, s

    def test_external_label_removal_pauses_once_never_readds_label_or_resends_always(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(210)
        self.h.seed_loop(pr, "sess-unsub")

        def remove_label(count: int, seconds: float) -> None:
            if count == 1:
                self.h.update_pr(210, labels=[])

        sb.clear_log()
        code, _, err, _ = self.run_with_revoke_after("sess-unsub", 210, remove_label)
        self.assertEqual(2, code, err)
        self.assertIn("external-unsubscribe", err)
        loop = self.h.loop_for("sess-unsub", 210)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.EXTERNAL_UNSUBSCRIBE, loop.pause_reason)
        self.assertEqual("external-unsubscribe", loop.notified_pause_reason)
        self.assertEqual("", loop.lease_id)
        self.assertTrue(loop.external_stop_detected)
        self.assertEqual([], sb.gh_write_calls(), "external unsubscribe must never be answered with remote writes")
        doc = sb.read_doc()
        self.assertEqual([], doc["pulls"]["210"]["labels"], "label must stay removed")

        code2, _, err2 = self.h.run_wait(
            ["wait", "210", "--root", str(sb.root), "--session-id", "sess-unsub"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertEqual(0, code2)
        self.assertEqual("", err2)
        self.assertEqual([], sb.gh_write_calls())

    def test_ledger_unsubscribed_status_pauses_external_unsubscribe_even_with_label_present(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(211)
        head = pr["headRefOid"]
        self.h.seed_loop(pr, "sess-ledger-unsub")

        def set_unsub(count: int, seconds: float) -> None:
            if count == 1:
                self.h.upsert_ledger(211, head, status="unsubscribed", round_no=1)

        sb.clear_log()
        code, _, err, _ = self.run_with_revoke_after("sess-ledger-unsub", 211, set_unsub)
        self.assertEqual(2, code, err)
        self.assertIn("external-unsubscribe", err)
        loop = self.h.loop_for("sess-ledger-unsub", 211)
        assert loop is not None
        self.assertEqual(PauseReason.EXTERNAL_UNSUBSCRIBE, loop.pause_reason)
        self.assertTrue(loop.external_stop_detected)
        self.assertEqual([], sb.gh_write_calls())

    def test_remote_non_local_stop_comment_pauses_remote_stop_but_exact_match_required(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(212)
        self.h.seed_loop(pr, "sess-rstop")

        def post_stop(count: int, seconds: float) -> None:
            if count == 1:
                self.h.add_comment(212, "@claude review stop", author="human-reviewer", comment_id=8801)

        sb.clear_log()
        code, _, err, _ = self.run_with_revoke_after("sess-rstop", 212, post_stop)
        self.assertEqual(2, code, err)
        self.assertIn("remote-stop", err)
        self.assertIn("sess-rstop", err)
        loop = self.h.loop_for("sess-rstop", 212)
        assert loop is not None
        self.assertEqual(PauseReason.REMOTE_STOP, loop.pause_reason)
        self.assertTrue(loop.external_stop_detected)
        self.assertEqual([], sb.gh_write_calls(), "remote stop must not trigger any comment or label write")

        code2, _, err2 = self.h.run_wait(
            ["wait", "212", "--root", str(sb.root), "--session-id", "sess-rstop"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertEqual(0, code2)
        self.assertEqual("", err2)

    def test_trailing_text_or_local_stop_comment_does_not_trigger_remote_stop(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(213)
        self.h.seed_loop(pr, "sess-rstop-neg")
        self.h.add_comment(213, "背景说明：讨论 @claude review stop please keep going 的含义，仅供参考", author="human-reviewer", comment_id=8802)
        self.h.add_comment(213, "@claude review stop", author=BOT, comment_id=8803)
        self.h.add_comment(213, "背景说明：讨论 please @claude review stop later 的用法，仅供参考", author="another-human", comment_id=8804)

        def revoke_first(count: int, seconds: float) -> None:
            loop = self.h.loop_for("sess-rstop-neg", 213)
            assert loop is not None
            loop.revoke_lease()
            sb.store().save_loop(loop)

        s = HookedSleeper(sb.clock, on_sleep=revoke_first, max_sleeps=3)
        code, _, err = self.h.run_wait(
            ["wait", "213", "--root", str(sb.root), "--session-id", "sess-rstop-neg"], s
        )
        self.assertEqual(0, code)
        self.assertEqual("", err)
        loop = self.h.loop_for("sess-rstop-neg", 213)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)

    def test_remote_review_error_pauses_once_keeps_diagnostic_url_and_never_retries(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(214)
        head = pr["headRefOid"]
        self.h.seed_loop(pr, "sess-rerr")
        run_url = "https://github.com/acme/demo/actions/runs/9876543210"

        def post_error(count: int, seconds: float) -> None:
            if count == 1:
                self.h.upsert_ledger(
                    214,
                    head,
                    status="active",
                    round_no=1,
                    summary_lines=["review_verdict: error", f"诊断运行: {run_url}"],
                )

        sb.clear_log()
        code, _, err, _ = self.run_with_revoke_after("sess-rerr", 214, post_error)
        self.assertEqual(2, code, err)
        self.assertIn("remote-review-error", err)
        self.assertIn(run_url, err)
        loop = self.h.loop_for("sess-rerr", 214)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.REMOTE_REVIEW_ERROR, loop.pause_reason)
        self.assertEqual("remote-review-error", loop.notified_pause_reason)
        self.assertEqual([], sb.gh_write_calls(), "remote review error must never resend trigger or toggle label")

        code2, _, err2 = self.h.run_wait(
            ["wait", "214", "--root", str(sb.root), "--session-id", "sess-rerr"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertEqual(0, code2)
        self.assertEqual("", err2)

    def test_remote_rate_limited_pauses_as_retryable_provider_limit_not_generic_error(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(216)
        head = pr["headRefOid"]
        self.h.seed_loop(pr, "sess-rl")
        run_url = "https://github.com/acme/demo/actions/runs/246813579"

        def post_rate_limited(count: int, seconds: float) -> None:
            if count == 1:
                self.h.upsert_ledger(
                    216,
                    head,
                    status="active",
                    round_no=1,
                    extra_fields={"verdict": "rate_limited"},
                    summary_lines=[
                        "review_verdict: rate_limited",
                        'review_rate_limit: {"provider":"anthropic","status":429,'
                        '"reset_at":"2027-01-02T03:00:00Z","retry_after_seconds":120}',
                        f"诊断运行: {run_url}",
                    ],
                )

        sb.clear_log()
        code, _, err, _ = self.run_with_revoke_after("sess-rl", 216, post_rate_limited)
        self.assertEqual(2, code, err)
        self.assertIn("remote-rate-limited", err)
        self.assertIn("rate_limited", err)
        self.assertIn("可重试", err)
        self.assertIn("provider=anthropic", err)
        self.assertIn("status=429", err)
        self.assertIn(run_url, err)
        self.assertNotIn("remote-review-error", err)
        loop = self.h.loop_for("sess-rl", 216)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.REMOTE_RATE_LIMITED, loop.pause_reason)
        self.assertEqual("remote-rate-limited", loop.notified_pause_reason)
        self.assertEqual([], sb.gh_write_calls(), "rate_limited outcome must never resend trigger or toggle label")

        code2, _, err2 = self.h.run_wait(
            ["wait", "216", "--root", str(sb.root), "--session-id", "sess-rl"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertEqual(0, code2)
        self.assertEqual("", err2)

    def test_stale_review_error_signal_ignored_and_ordinary_ci_failure_not_review_error(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(215)
        head = pr["headRefOid"]
        self.h.seed_loop(pr, "sess-stale-err")
        self.h.upsert_ledger(
            215,
            "0" * 40,
            status="active",
            round_no=1,
            summary_lines=["review_verdict: error", "https://github.com/acme/demo/actions/runs/111"],
        )
        doc = sb.read_doc()
        doc["pr_checks"] = [{"name": "unit-tests", "state": "FAILURE", "bucket": "fail", "link": "https://github.com/acme/demo/actions/runs/222"}]
        sb.write_doc(doc)

        def revoke_first(count: int, seconds: float) -> None:
            loop = self.h.loop_for("sess-stale-err", 215)
            assert loop is not None
            loop.revoke_lease()
            sb.store().save_loop(loop)

        code, _, err = self.h.run_wait(
            ["wait", "215", "--root", str(sb.root), "--session-id", "sess-stale-err"],
            HookedSleeper(sb.clock, on_sleep=revoke_first, max_sleeps=3),
        )
        self.assertEqual(0, code, err)
        self.assertEqual("", err)
        loop = self.h.loop_for("sess-stale-err", 215)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual("", loop.cursor_head_sha)
        self.assertEqual(0, loop.cursor_round)

    def test_ready_to_draft_pauses_once_without_sending_remote_stop(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(216)
        self.h.seed_loop(pr, "sess-draft")

        def make_draft(count: int, seconds: float) -> None:
            if count == 1:
                self.h.update_pr(216, isDraft=True)

        sb.clear_log()
        code, _, err, _ = self.run_with_revoke_after("sess-draft", 216, make_draft)
        self.assertEqual(2, code, err)
        self.assertIn("converted-to-draft", err)
        loop = self.h.loop_for("sess-draft", 216)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.CONVERTED_TO_DRAFT, loop.pause_reason)
        self.assertFalse(loop.external_stop_detected, "ready->draft pause must not mark external unsubscribe/stop")
        self.assertEqual([], sb.gh_write_calls(), "ready->draft must not send remote stop or label writes")

        code2, _, err2 = self.h.run_wait(
            ["wait", "216", "--root", str(sb.root), "--session-id", "sess-draft"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertEqual(0, code2)
        self.assertEqual("", err2)

    def test_pr_closed_and_merged_set_terminal_revoke_lease_and_release_session_slot(self) -> None:
        for index, (state, expected_status, merged_flag) in enumerate(
            (("CLOSED", LoopStatus.CLOSED, False), ("MERGED", LoopStatus.MERGED, True))
        ):
            with self.subTest(state=state):
                sb = self.h.control
                pr_number = 217 + index
                pr = sb.create_pr(pr_number)
                sess = f"sess-close-{index}"
                self.h.seed_loop(pr, sess)

                def close_pr(count: int, seconds: float, num: int = pr_number, st: str = state) -> None:
                    if count == 1:
                        self.h.update_pr(num, state=st, mergedAt="2026-12-30T04:00:00Z" if st == "MERGED" else None)

                sb.clear_log()
                code, _, err, _ = self.run_with_revoke_after(sess, pr_number, close_pr)
                self.assertEqual(0, code)
                self.assertEqual("", err, "closed/merged PR must exit 0 silently without wake")
                loop = self.h.loop_for(sess, pr_number)
                assert loop is not None
                self.assertEqual(expected_status, loop.status)
                self.assertEqual("", loop.lease_id)
                snap = sb.store().snapshot()
                self.assertIsNone(snap.session_owners.get(sess), "terminal loop must release session slot ownership")
                self.assertEqual([], sb.gh_write_calls(), "wait must never close or merge PR itself")


class ReviewWaitNetworkRetryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewWaitHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_transient_503_and_timeout_retry_with_backoff_then_recover_read_only(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(220)
        self.h.seed_loop(pr, "sess-net-recover")
        self.h.update_pr(220, labels=[{"name": LABEL}])
        doc = sb.read_doc()
        doc["transient_failures"] = [
            {"match": "pr view", "remaining": 2, "status": 503},
            {"match": "issues/220/comments", "remaining": 1, "returncode": 124, "status": None, "stderr": "gh: connection timed out"},
        ]
        sb.write_doc(doc)
        sb.clear_log()

        def revoke_on_poll_sleep(count: int, seconds: float) -> None:
            if seconds == 10.0:
                loop = self.h.loop_for("sess-net-recover", 220)
                assert loop is not None
                loop.revoke_lease()
                sb.store().save_loop(loop)

        s = HookedSleeper(sb.clock, on_sleep=revoke_on_poll_sleep, max_sleeps=8)
        code, _, err = self.h.run_wait(
            ["wait", "220", "--root", str(sb.root), "--session-id", "sess-net-recover"], s
        )
        self.assertEqual(0, code, err)
        self.assertEqual("", err)
        self.assertEqual([2.0, 4.0, 2.0, 10.0], s.slept, "503 retries 2s,4s then comments timeout retry 2s then normal 10s poll")
        pr_views = [entry["args"] for entry in sb.gh_log() if entry["args"][:2] == ["pr", "view"]]
        self.assertEqual(3, len(pr_views), "initial pr view plus exactly two retried pr view reads")
        self.assertEqual([], sb.gh_write_calls())
        loop = self.h.loop_for("sess-net-recover", 220)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)

    def test_persistent_http_5xx_pauses_network_error_once_and_never_writes(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(221)
        self.h.seed_loop(pr, "sess-net-fail")
        self.h.update_pr(221, labels=[{"name": LABEL}])
        doc = sb.read_doc()
        doc["transient_failures"] = [{"match": "pr view", "remaining": -1, "status": 503, "stderr": "gh: HTTP 503 Service Unavailable"}]
        sb.write_doc(doc)
        sb.clear_log()

        s = HookedSleeper(sb.clock, max_sleeps=10)
        code, _, err = self.h.run_wait(
            ["wait", "221", "--root", str(sb.root), "--session-id", "sess-net-fail"], s
        )
        self.assertEqual(2, code, err)
        self.assertIn("network-error", err)
        self.assertIn("503", err)
        self.assertEqual([2.0, 4.0, 8.0], s.slept, "persistent 5xx uses bounded retry backoff only")
        loop = self.h.loop_for("sess-net-fail", 221)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual("network-error", loop.pause_reason)
        self.assertEqual("network-error", loop.notified_pause_reason)
        self.assertEqual("", loop.lease_id)
        self.assertEqual([], sb.gh_write_calls(), "network failure handling must never issue remote writes")

        log_before = len(sb.gh_log())
        code2, _, err2 = self.h.run_wait(
            ["wait", "221", "--root", str(sb.root), "--session-id", "sess-net-fail"],
            HookedSleeper(sb.clock, max_sleeps=1),
        )
        self.assertEqual(0, code2)
        self.assertEqual("", err2)
        self.assertEqual(log_before, len(sb.gh_log()), "already notified network-error pause exits 0 without re-polling")

    def test_non_transient_404_not_retried_as_network_error_and_retry_respects_540_budget(self) -> None:
        sb = self.h.control
        pr = sb.create_pr(222)
        self.h.seed_loop(pr, "sess-404")
        doc = sb.read_doc()
        doc["transient_failures"] = [{"match": "pr view", "remaining": 1, "status": 404, "stderr": "PR not found (HTTP 404)"}]
        sb.write_doc(doc)
        sb.clear_log()
        s404 = HookedSleeper(sb.clock, max_sleeps=3)
        code404, _, _ = self.h.run_wait(
            ["wait", "222", "--root", str(sb.root), "--session-id", "sess-404"], s404
        )
        self.assertEqual(1, code404, "HTTP 404 is a deterministic not-found error, not a transient retryable network failure")
        self.assertEqual([], s404.slept, "404 must fail fast without retry backoff sleeps")
        loop404 = self.h.loop_for("sess-404", 222)
        assert loop404 is not None
        self.assertEqual(LoopStatus.WATCHING, loop404.status, "non-retryable error exits without mutating loop state")

        pr2 = sb.create_pr(223)
        self.h.seed_loop(pr2, "sess-budget-net")
        doc = sb.read_doc()
        doc["transient_failures"] = [
            {"match": "pr view", "remaining": -1, "returncode": 124, "status": None, "stderr": "gh: operation timed out"}
        ]
        sb.write_doc(doc)
        policy = ReviewWaitPolicy(retry_delays_seconds=(200.0, 200.0, 200.0))
        s_budget = HookedSleeper(sb.clock, max_sleeps=5)
        code_b, _, err_b = self.h.run_wait(
            ["wait", "223", "--root", str(sb.root), "--session-id", "sess-budget-net"], s_budget, policy=policy
        )
        self.assertEqual(2, code_b, err_b)
        self.assertIn("network-error", err_b)
        self.assertEqual([200.0, 200.0], s_budget.slept, "retry sleeps must never cross the 540s segment budget")
        self.assertLessEqual(sb.clock.now(), 10000.0 + 540.0)
        loop_b = self.h.loop_for("sess-budget-net", 223)
        assert loop_b is not None
        self.assertEqual("network-error", loop_b.pause_reason)
        self.assertEqual([], sb.gh_write_calls())


if __name__ == "__main__":
    unittest.main()
