"""Vertical-slice external behavior tests for #21 session lifecycle & alignment.

Covers SessionEnd command hook, sleeping-waiter lease fencing, SessionStart pure
local read-only recovery guidance, status cost/pending hints, and strict context
alignment on subsequent lightweight reconciliation / public reconcile entry.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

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
from tests.test_review_attach_stop_cli import (
    LABEL,
    ReviewLoopControlSandbox,
)
from tests.test_review_wait_cli import HookedSleeper, ReviewWaitHarness

SESSIONEND_ENTRY = PLUGIN_ROOT / "hooks" / "sessionend.py"
SESSIONSTART_ENTRY = PLUGIN_ROOT / "hooks" / "sessionstart.py"
PRREVIEW_ENTRY = PLUGIN_ROOT / "hooks" / "prreview.py"
HOOKS_JSON = PLUGIN_ROOT / "hooks" / "hooks.json"

COST_PHRASE_PARTS = (
    "本地自动化已暂停",
    "远端评审订阅仍保留",
    "Anthropic API 费用",
    "review stop",
    "@claude review stop",
)


class ReviewSessionLifecycleSandbox:
    """Shared sandbox composer reusing ReviewLoopControlSandbox and FakeGhCli."""

    def __init__(self, tmp: Path) -> None:
        self.harness = ReviewWaitHarness(tmp)
        self.sb = self.harness.control

    def settings_sha(self) -> str:
        return hashlib.sha256(self.sb.sandbox.settings_path.read_bytes()).hexdigest()

    def current_snapshot(self, rules_text: str = "rule v1", action_sha: str | None = None) -> ReviewStandardSnapshot:
        asset = CiReviewAssets().info()
        sha = action_sha if action_sha is not None else asset.action_sha
        return ReviewStandardSnapshot(
            action_sha=sha,
            review_model=asset.default_review_model,
            rules_fingerprint=ReviewPolicy().rules_fingerprint(rules_text),
        )

    def run_session_end(
        self, payload: dict[str, Any] | str | None = None, session_id: str = "sess-life", timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        if payload is None:
            payload = {
                "hook_event_name": "SessionEnd",
                "session_id": session_id,
                "cwd": str(self.sb.root),
                "reason": "prompt_input_exit",
            }
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            [sys.executable, str(SESSIONEND_ENTRY)],
            input=raw,
            text=True,
            capture_output=True,
            cwd=str(self.sb.root),
            env=dict(self.sb.env),
            timeout=timeout,
            check=False,
        )

    def run_session_start(
        self, source: str = "resume", session_id: str = "sess-life", env_extra: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        payload = {
            "hook_event_name": "SessionStart",
            "source": source,
            "session_id": session_id,
            "cwd": str(self.sb.root),
        }
        env = dict(self.sb.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(SESSIONSTART_ENTRY)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(self.sb.root),
            env=env,
            timeout=15,
            check=False,
        )

    def seed_loop(
        self,
        pr: dict[str, Any],
        session_id: str = "sess-life",
        status: LoopStatus = LoopStatus.WATCHING,
        **overrides: Any,
    ) -> ReviewLoop:
        return self.harness.seed_loop(pr, session_id, status=status, **overrides)


    def make_bash_payload(
        self,
        command: str = "git status --short",
        session_id: str = "sess-life",
        tool_use_id: str = "toolu-bash-1",
        cwd: Path | None = None,
    ) -> dict[str, Any]:
        return {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": session_id,
            "cwd": str(cwd or self.sb.root),
            "tool_input": {"command": command},
            "tool_response": {"stdout": "", "stderr": "", "exitCode": 0, "interrupted": False},
            "tool_use_id": tool_use_id,
        }

    def run_prreview_hook(
        self,
        payload: dict[str, Any] | str,
        sleeper: Any = None,
    ) -> tuple[int, str, str]:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        out, err = io.StringIO(), io.StringIO()
        env = dict(self.sb.env)
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.sb.root)
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(sys, "stdin", io.StringIO(raw)),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = prreview_main(
                    clock=self.sb.clock,
                    sleeper=sleeper or HookedSleeper(self.sb.clock, max_sleeps=30),
                )
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()

    def run_prreview_subprocess(self, payload: dict[str, Any] | str) -> subprocess.CompletedProcess[str]:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            [sys.executable, str(PRREVIEW_ENTRY)],
            input=raw,
            text=True,
            capture_output=True,
            cwd=str(self.sb.root),
            env=dict(self.sb.env),
            timeout=20,
            check=False,
        )

    def run_reconcile_cli(self, args: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        rc_cli = ReviewCli(clock=self.sb.clock, sleeper=self.sb.sleeper)
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.sb.root)
            with (
                mock.patch.dict(os.environ, dict(self.sb.env), clear=True),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = cli_main(["review", "reconcile", *args], review_cli=rc_cli)
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()


class SessionEndHookContractTest(unittest.TestCase):
    def test_hooks_json_registers_plain_command_sessionend_without_stop_or_async_rewake(self) -> None:
        config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        hooks = config["hooks"]
        self.assertNotIn("Stop", hooks)
        self.assertIn("SessionEnd", hooks)
        entries = hooks["SessionEnd"]
        self.assertIsInstance(entries, list)
        self.assertGreaterEqual(len(entries), 1)
        for entry in entries:
            self.assertNotEqual("Stop", entry.get("matcher"))
            for cmd in entry["hooks"]:
                self.assertEqual("command", cmd["type"])
                self.assertNotIn("asyncRewake", cmd)
                self.assertNotIn("async", cmd)
                args = " ".join(cmd.get("args", []))
                self.assertIn("sessionend.py", args)
        self.assertTrue(SESSIONEND_ENTRY.is_file(), "hooks/sessionend.py entry must exist")

    def test_sessionend_pauses_session_loops_revokes_lease_keeps_remote_and_prints_cost_notice(self) -> None:
        env_box = ReviewSessionLifecycleSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        sb = env_box.sb
        pr_p = sb.create_pr(401, draft=True)
        pr_w = sb.create_pr(402)
        pr_f = sb.create_pr(403)
        pr_paused = sb.create_pr(404)
        pr_conv = sb.create_pr(405)
        pr_other = sb.create_pr(406)

        loop_p = env_box.seed_loop(pr_p, "sess-life", status=LoopStatus.PENDING, subscription_requested=False)
        loop_w = env_box.seed_loop(pr_w, "sess-life", status=LoopStatus.WATCHING, lease_id="lease-live", lease_generation=7)
        loop_f = env_box.seed_loop(pr_f, "sess-life", status=LoopStatus.FIXING)
        loop_paused = env_box.seed_loop(
            pr_paused, "sess-life", status=LoopStatus.PAUSED, pause_reason=PauseReason.HUMAN_REVIEW
        )
        loop_conv = env_box.seed_loop(pr_conv, "sess-life", status=LoopStatus.CONVERGED)
        loop_other = env_box.seed_loop(pr_other, "sess-other", status=LoopStatus.WATCHING, lease_id="other-lease", lease_generation=2)
        # Keep session_owners pointing to one of session-life's loops (loop_conv seeded last).
        self.assertIsNotNone(sb.snapshot().owner_loop("sess-life"))

        labels_before = {n: sb.labels_for(n) for n in (401, 402, 403, 404, 405, 406)}
        settings_before = env_box.settings_sha()
        review_md_before = (sb.root / "REVIEW.md").read_bytes()
        gen_before = loop_w.lease_generation

        sb.clear_log()
        started = time.monotonic()
        proc = env_box.run_session_end()
        elapsed = time.monotonic() - started
        self.assertEqual(0, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertLess(elapsed, 10.0)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual([], sb.gh_log(), f"SessionEnd must make zero gh calls, got {sb.gh_log()}")
        self.assertEqual(settings_before, env_box.settings_sha())
        self.assertEqual(review_md_before, (sb.root / "REVIEW.md").read_bytes())

        parsed = json.loads(proc.stdout.strip())
        self.assertIsInstance(parsed, dict)
        message = str(parsed.get("systemMessage") or "")
        for part in COST_PHRASE_PARTS:
            self.assertIn(part, message, f"missing cost phrase {part!r} in {message!r}")

        after_p = sb.loop_for("sess-life", 401)
        after_w = sb.loop_for("sess-life", 402)
        after_f = sb.loop_for("sess-life", 403)
        after_paused = sb.loop_for("sess-life", 404)
        after_conv = sb.loop_for("sess-life", 405)
        after_other = sb.loop_for("sess-other", 406)
        for item in (after_p, after_w, after_f):
            assert item is not None
            self.assertEqual(LoopStatus.PAUSED, item.status)
            self.assertEqual(PauseReason.SESSION_CLOSED, item.pause_reason)
            self.assertEqual("", item.lease_id)
        assert after_w is not None
        self.assertGreater(after_w.lease_generation, gen_before)
        assert after_paused is not None
        self.assertEqual(PauseReason.HUMAN_REVIEW, after_paused.pause_reason)
        assert after_conv is not None
        self.assertEqual(LoopStatus.CONVERGED, after_conv.status)
        assert after_other is not None
        self.assertEqual(LoopStatus.WATCHING, after_other.status)
        self.assertEqual("other-lease", after_other.lease_id)

        # Session slot retained for session-closed loop (paused still occupies slot).
        self.assertIsNotNone(sb.snapshot().owner_loop("sess-life"))
        for num, labels in labels_before.items():
            self.assertEqual(labels, sb.labels_for(num))
        self.assertEqual([], sb.gh_write_calls())

        # status reports session-closed and cost notice and stays strictly read-only.
        sb.clear_log()
        data_before = sb.data_tree()
        code, out, err = sb.run_cli("status", ["402", "--root", str(sb.root), "--session-id", "sess-life"])
        self.assertEqual(0, code, out + err)
        self.assertIn("session-closed", out)
        for part in COST_PHRASE_PARTS:
            self.assertIn(part, out)
        self.assertEqual(data_before, sb.data_tree())
        self.assertEqual([], sb.gh_write_calls())

    def test_sessionend_non_normal_session_reason_still_local_cleanup_and_bad_input_exit_0(self) -> None:
        env_box = ReviewSessionLifecycleSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        sb = env_box.sb
        pr = sb.create_pr(411)
        env_box.seed_loop(pr, "sess-clear")
        sb.clear_log()
        proc = env_box.run_session_end(
            {"hook_event_name": "SessionEnd", "session_id": "sess-clear", "reason": "clear", "cwd": str(sb.root)}
        )
        self.assertEqual(0, proc.returncode)
        loop = sb.loop_for("sess-clear", 411)
        assert loop is not None
        self.assertEqual(PauseReason.SESSION_CLOSED, loop.pause_reason)
        self.assertEqual([], sb.gh_log())

        for raw in ("", "not json", "[]", json.dumps({"session_id": ""}), json.dumps({"reason": "other"})):
            with self.subTest(raw=raw):
                before = sb.data_tree()
                sb.clear_log()
                bad = env_box.run_session_end(raw, timeout=10.0)
                self.assertEqual(0, bad.returncode)
                self.assertNotIn("Traceback", bad.stderr)
                self.assertEqual(before, sb.data_tree())
                self.assertEqual([], sb.gh_log())


class SessionEndWaiterAndStatusHintTest(unittest.TestCase):
    def test_sleeping_waiter_exits_zero_on_next_wake_after_sessionend_without_long_sleep(self) -> None:
        env_box = ReviewSessionLifecycleSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        sb = env_box.sb
        pr = sb.create_pr(420)
        head = pr["headRefOid"]
        env_box.harness.upsert_ledger(420, head, status="active", round_no=1)
        loop = env_box.seed_loop(
            pr,
            "sess-life",
            status=LoopStatus.WATCHING,
            cursor_round=1,
            cursor_head_sha=head,
            standard_snapshot=env_box.current_snapshot(),
        )
        calls: list[float] = []
        session_end_codes: list[int] = []

        def on_sleep(count: int, seconds: float) -> None:
            if count == 1:
                proc = env_box.run_session_end(session_id="sess-life")
                session_end_codes.append(proc.returncode)
            else:
                raise AssertionError(f"waiter kept sleeping after SessionEnd: call {count} ({seconds}s)")

        sleeper = HookedSleeper(sb.clock, on_sleep=on_sleep, max_sleeps=4)
        rc_cli = ReviewCli(clock=sb.clock, sleeper=sleeper)

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, dict(sb.env), clear=True),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli_main(
                ["review", "wait", "420", "--root", str(sb.root), "--session-id", "sess-life"],
                review_cli=rc_cli,
            )
        self.assertEqual(0, code, f"out={out.getvalue()} err={err.getvalue()}")
        self.assertEqual("", out.getvalue())
        self.assertEqual("", err.getvalue())
        self.assertEqual([0], session_end_codes)
        self.assertEqual(1, len(sleeper.slept), f"must exit on first wake after SessionEnd: {sleeper.slept}")
        self.assertLessEqual(sum(sleeper.slept), 30.0)
        self.assertLess(loop.lease_generation, sb.loop_for("sess-life", 420).lease_generation)  # type: ignore[union-attr]
        after = sb.loop_for("sess-life", 420)
        assert after is not None
        self.assertEqual(LoopStatus.PAUSED, after.status)
        self.assertEqual(PauseReason.SESSION_CLOSED, after.pause_reason)
        self.assertEqual("", after.lease_id)
        self.assertEqual([], sb.gh_write_calls())

    def test_status_on_ready_pending_loop_shows_hint_and_writes_nothing(self) -> None:
        env_box = ReviewSessionLifecycleSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        sb = env_box.sb
        pr = sb.create_pr(421, draft=True)
        env_box.seed_loop(pr, "sess-life", status=LoopStatus.PENDING, subscription_requested=False)
        env_box.harness.update_pr(421, isDraft=False)
        sb.clear_log()
        before_tree = sb.data_tree()
        before_doc = sb.read_doc()

        code, out, err = sb.run_cli("status", ["421", "--root", str(sb.root), "--session-id", "sess-life"])
        self.assertEqual(0, code, out + err)
        self.assertIn("draft 已转 ready 待订阅", out)
        self.assertEqual(before_tree, sb.data_tree(), "status must never write local loop state")
        self.assertEqual(before_doc, sb.read_doc(), "status must never change labels or comments")
        self.assertEqual([], sb.gh_write_calls())
        loop = sb.loop_for("sess-life", 421)
        assert loop is not None
        self.assertEqual(LoopStatus.PENDING, loop.status)
        self.assertFalse(loop.subscription_requested)

        code2, out2, _ = sb.run_cli("status", ["--root", str(sb.root), "--session-id", "sess-life"])
        self.assertEqual(0, code2)
        self.assertIn("保留", out2 + out)
        self.assertIn("不活跃", out2 + out)


class SessionStartReviewLocalTest(unittest.TestCase):
    def test_sessionstart_is_pure_local_zero_network_and_injects_short_recovery_guide(self) -> None:
        env_box = ReviewSessionLifecycleSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        sb = env_box.sb
        pr = sb.create_pr(430)
        env_box.seed_loop(
            pr, "sess-life", status=LoopStatus.PAUSED,
            pause_reason=PauseReason.SESSION_CLOSED, lease_id="", lease_generation=4,
        )
        sentinel_dir = sb.root.parent / "sentinel-bin"
        sentinel_dir.mkdir(parents=True, exist_ok=True)
        sentinel_log = sb.root.parent / "sentinel-gh-called.log"
        fake_gh = sentinel_dir / "gh"
        fake_gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{sentinel_log}"\nexit 99\n', encoding="utf-8")
        fake_gh.chmod(0o755)

        settings_before = env_box.settings_sha()
        data_before = sb.data_tree()
        for source in ("resume", "startup", "clear", "compact", "fork"):
            with self.subTest(source=source):
                proc = env_box.run_session_start(
                    source=source,
                    session_id="sess-life",
                    env_extra={"PATH": f"{sentinel_dir}{os.pathsep}{sb.env['PATH']}"},
                )
                self.assertEqual(0, proc.returncode, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                payload = json.loads(proc.stdout)
                context = payload["additionalContext"]
                self.assertIn("session-closed", context)
                self.assertIn("review resume", context)
                self.assertIn("Anthropic API", context)
                self.assertLess(len(context), 10_000)
                self.assertFalse(sentinel_log.exists(), f"SessionStart must never invoke gh/network: {sentinel_log}")
                self.assertEqual(settings_before, env_box.settings_sha())
                self.assertEqual(data_before, sb.data_tree(), "SessionStart must not write loop state")

        loop = sb.loop_for("sess-life", 430)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.SESSION_CLOSED, loop.pause_reason)
        self.assertEqual("", loop.lease_id)


class SessionClosedAutoResumeAlignmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env_box = ReviewSessionLifecycleSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.sb = self.env_box.sb

    def seed_session_closed(self, num: int, session_id: str = "sess-life", **overrides: Any) -> dict[str, Any]:
        pr = self.sb.create_pr(num)
        base: dict[str, Any] = {
            "status": LoopStatus.PAUSED,
            "pause_reason": PauseReason.SESSION_CLOSED,
            "standard_snapshot": self.env_box.current_snapshot(),
        }
        base.update(overrides)
        self.env_box.seed_loop(pr, session_id, **base)
        self.env_box.harness.update_pr(num, labels=[{"name": LABEL}])
        self.sb.clear_log()
        return pr

    def assert_stays_paused_unchanged(self, num: int, session_id: str = "sess-life", expected_reason: PauseReason = PauseReason.SESSION_CLOSED) -> None:
        before = self.sb.loop_for(session_id, num)
        assert before is not None
        before_dict = before.to_dict()
        self.sb.clear_log()

        proc = self.env_box.run_prreview_subprocess(
            self.env_box.make_bash_payload(session_id=session_id, tool_use_id=f"toolu-mismatch-{num}")
        )
        self.assertEqual(0, proc.returncode, f"stdout={proc.stdout} stderr={proc.stderr}")
        self.assertEqual("", proc.stderr, f"non-resume hook must be silent on stderr: {proc.stderr}")

        code, out, err = self.env_box.run_reconcile_cli(
            [str(num), "--root", str(self.sb.root), "--session-id", session_id, "--no-wait"]
        )
        self.assertNotEqual(2, code, f"reconcile must not wake on mismatch: {out} {err}")
        after = self.sb.loop_for(session_id, num)
        assert after is not None
        self.assertEqual(LoopStatus.PAUSED, after.status)
        self.assertEqual(expected_reason, after.pause_reason)
        self.assertEqual(before_dict, after.to_dict(), "failed auto-resume must leave paused loop state unchanged")
        self.assertEqual([], self.sb.gh_write_calls(), "failed auto-resume must send zero comments/labels")

    def test_hook_auto_resumes_aligned_session_closed_loop_and_enters_wait_waking_open_important(self) -> None:
        pr = self.seed_session_closed(440)
        head = pr["headRefOid"]
        self.env_box.harness.upsert_ledger(
            440,
            head,
            status="active",
            round_no=1,
            findings=[
                {"severity": "Important", "summary": "Guard token expiry check", "path": "auth.py", "line": 9, "fingerprint": "imp-1"}
            ],
        )
        self.sb.clear_log()
        proc = self.env_box.run_prreview_subprocess(
            self.env_box.make_bash_payload(command="git status", tool_use_id="toolu-resume-ok-1")
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("Guard token expiry check", proc.stderr)
        self.assertIn("review prepare", proc.stderr)
        self.assertIn(head, proc.stderr)
        loop = self.sb.loop_for("sess-life", 440)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual([], self.sb.gh_write_calls(), "aligned auto-resume with label present must not send always/stop comments")

    def test_public_reconcile_resumes_aligned_session_closed_loop_without_remote_writes(self) -> None:
        pr = self.seed_session_closed(441)
        head = pr["headRefOid"]
        self.env_box.harness.upsert_ledger(441, head, status="active", round_no=1)
        self.sb.clear_log()
        code, out, err = self.env_box.run_reconcile_cli(
            ["441", "--root", str(self.sb.root), "--session-id", "sess-life", "--no-wait"]
        )
        self.assertEqual(0, code, out + err)
        loop = self.sb.loop_for("sess-life", 441)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual(1, loop.cursor_round)
        self.assertEqual([], self.sb.gh_write_calls())

    def test_auto_resume_stays_paused_when_remote_or_local_head_mismatches(self) -> None:
        self.seed_session_closed(442)
        doc = self.sb.read_doc()
        doc["pr_head_overrides"] = {"442": "f" * 40}
        self.sb.write_doc(doc)
        self.assert_stays_paused_unchanged(442)

        # New session in same store: local and remote advanced together to new commit (head != recorded).
        pr2 = self.seed_session_closed(443)
        self.sb.git("commit", "-q", "--allow-empty", "-m", "feat: advance head")
        self.sb.git("push", "-q", "origin", f"HEAD:refs/heads/{pr2['headRefName']}")
        self.assert_stays_paused_unchanged(443)

    def test_auto_resume_stays_paused_on_branch_mismatch_with_zero_network(self) -> None:
        self.seed_session_closed(444)
        self.sb.git("switch", "-q", "-c", "feature/other-branch")
        before = self.sb.loop_for("sess-life", 444)
        assert before is not None
        before_dict = before.to_dict()
        self.sb.clear_log()

        proc = self.env_box.run_prreview_subprocess(
            self.env_box.make_bash_payload(tool_use_id="toolu-branch-mm")
        )
        self.assertEqual(0, proc.returncode)
        self.assertEqual("", proc.stderr)
        self.assertEqual([], self.sb.gh_log(), "pure local context mismatch must not call gh at all")
        code, _, _ = self.env_box.run_reconcile_cli(
            ["444", "--root", str(self.sb.root), "--session-id", "sess-life", "--no-wait"]
        )
        self.assertEqual(0, code)
        after = self.sb.loop_for("sess-life", 444)
        assert after is not None
        self.assertEqual(before_dict, after.to_dict())
        self.assertEqual([], self.sb.gh_log(), "local branch mismatch reconcile must not call gh")

    def test_auto_resume_stays_paused_when_remote_subscription_lost_or_ledger_stopped(self) -> None:
        # Label removed externally during session close.
        self.seed_session_closed(445)
        self.env_box.harness.update_pr(445, labels=[])
        self.assert_stays_paused_unchanged(445)
        self.assertNotIn(LABEL, self.sb.labels_for(445))

        # Ledger status unsubscribed while label still present.
        pr2 = self.seed_session_closed(446)
        self.env_box.harness.upsert_ledger(446, pr2["headRefOid"], status="unsubscribed", round_no=2)
        self.assert_stays_paused_unchanged(446)

        # Ledger status escalated.
        pr3 = self.seed_session_closed(447)
        self.env_box.harness.upsert_ledger(447, pr3["headRefOid"], status="escalated", round_no=3)
        self.assert_stays_paused_unchanged(447)

        # Standard snapshot drifted while session closed -> never auto-resume into new standard.
        self.seed_session_closed(448)
        doc = self.sb.read_doc()
        doc["remote_file_overrides"] = {"develop:REVIEW.md": "rule v2 changed"}
        self.sb.write_doc(doc)
        self.assert_stays_paused_unchanged(448)

    def test_auto_resume_stays_paused_for_other_pause_reasons(self) -> None:
        pr = self.sb.create_pr(449)
        self.env_box.seed_loop(
            pr, "sess-life", status=LoopStatus.PAUSED, pause_reason=PauseReason.HUMAN_REVIEW
        )
        self.env_box.harness.update_pr(449, labels=[{"name": LABEL}])
        self.assert_stays_paused_unchanged(449, expected_reason=PauseReason.HUMAN_REVIEW)

        # Loop owned by a different session_id must never be auto-resumed by this session's Bash activity.
        pr2 = self.sb.create_pr(450)
        self.env_box.seed_loop(
            pr2, "sess-owner", status=LoopStatus.PAUSED, pause_reason=PauseReason.SESSION_CLOSED,
            standard_snapshot=self.env_box.current_snapshot(),
        )
        self.env_box.harness.update_pr(450, labels=[{"name": LABEL}])
        sb = self.sb
        sb.clear_log()
        proc = self.env_box.run_prreview_subprocess(
            self.env_box.make_bash_payload(session_id="sess-intruder", tool_use_id="toolu-other-sess")
        )
        self.assertEqual(0, proc.returncode)
        self.assertEqual([], sb.gh_log())
        other = sb.loop_for("sess-owner", 450)
        assert other is not None
        self.assertEqual(LoopStatus.PAUSED, other.status)


if __name__ == "__main__":
    unittest.main()
