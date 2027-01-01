"""Primary-seam CLI tests for `review publish` (Issue #22).

All tests run against temporary real git repos/worktrees + a local bare origin +
the shared FakeGhCli JSON state, wrapped by PreToolUseCheckingRunner and a process
audit asserting only git / gh / native verification (+ plugin hook python) run.
Zero real GitHub network calls, zero LLM/agent processes, zero real sleeping.
"""

from __future__ import annotations

import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from adapters.cli import main as cli_main
from adapters.process import SubprocessRunner
from adapters.review_cli import ReviewCli
from adapters.review_store import FileLoopStateStore, FileWaitLockStore
from adapters.review_format import ReviewReportFormatter
from review.model import LoopStatus, PauseReason, ReviewLoop, ReviewWaitPolicy
from tests.test_init_end_to_end import PLUGIN_ROOT, PreToolUseCheckingRunner
from tests.test_review_attach_stop_cli import FakeClock, RecordingSleeper
from tests.test_review_prepare_cli import ReviewFixSandbox

OOP_APP_V1 = (
    "from dataclasses import dataclass\n\n"
    "@dataclass\n"
    "class Handler:\n"
    "    value: int | None = None\n\n"
    "    def is_positive(self) -> bool:\n"
    "        return bool(self.value and self.value > 0)\n"
)

OOP_APP_V2 = (
    "from dataclasses import dataclass\n\n"
    "@dataclass\n"
    "class Handler:\n"
    "    value: int | None = None\n\n"
    "    def is_positive(self) -> bool:\n"
    "        if self.value is None:\n"
    "            return False\n"
    "        return self.value > 0\n"
)


class PublishSandbox:
    """Composition sandbox over ReviewFixSandbox with PreToolUse self-gate and process audit."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.fix = ReviewFixSandbox(tmp)
        self.clock = FakeClock(10_000.0)
        self.sleeper = RecordingSleeper(self.clock)
        self.verify_audit = tmp / "verify-audit.log"
        self.env["VERIFY_AUDIT"] = str(self.verify_audit)
        self.checker = PreToolUseCheckingRunner(SubprocessRunner(), dict(self.env))
        self.spawned: list[list[str]] = []

    @property
    def root(self) -> Path:
        return self.fix.root

    @property
    def data_dir(self) -> Path:
        return self.fix.ctl.data_dir

    @property
    def env(self) -> dict[str, str]:
        return self.fix.env

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return self.fix.git(*args, cwd=cwd)

    def loop_for(self, session_id: str = "sess-1", pr_number: int = 22) -> ReviewLoop | None:
        return self.fix.loop_for(session_id, pr_number)

    def gh_log(self) -> list[dict]:
        return self.fix.gh_log()

    def clear_log(self) -> None:
        self.fix.clear_log()
        self.checker.write_commands.clear()
        self.checker.denials.clear()
        self.spawned.clear()

    def remote_mutations(self) -> list[list[str]]:
        return self.fix.remote_mutations()

    def bare_branch_sha(self, branch: str) -> str:
        return self.git("--git-dir", str(self.fix.ctl.sandbox.bare), "rev-parse", f"refs/heads/{branch}")

    def bare_has_branch(self, branch: str) -> bool:
        return self.fix.ctl.sandbox.bare_has_branch(branch)

    def store(self) -> FileLoopStateStore:
        return FileLoopStateStore(self.data_dir)

    def setup_pr(
        self,
        number: int = 22,
        head_branch: str | None = None,
        local_branch: str | None = None,
        upstream: bool = True,
        cwd: Path | None = None,
        makefile_text: str | None = None,
        include_makefile: bool = True,
        **extra: object,
    ) -> tuple[dict, str]:
        work = cwd or self.root
        remote_branch = head_branch or f"feature/issue-{number}-topic"
        local = local_branch or remote_branch
        cur = self.git("symbolic-ref", "--short", "HEAD", cwd=work)
        if cur != local:
            self.git("switch", "-q", "-c", local, "develop", cwd=work)
        (work / "src").mkdir(exist_ok=True)
        (work / "src" / "app.py").write_text(OOP_APP_V1, encoding="utf-8")
        files = ["src/app.py"]
        if include_makefile:
            (work / "Makefile").write_text(
                makefile_text
                or (
                    ".PHONY: test\n"
                    "test:\n"
                    "\t@printf 'staged-count=%s head=%s\\n' \"$$(git diff --cached --name-only | wc -l | tr -d ' ')\" \"$$(git rev-parse HEAD)\" >> \"$(VERIFY_AUDIT)\"\n"
                    "\t@echo fixture-native-verification-ok\n"
                ),
                encoding="utf-8",
            )
            files.append("Makefile")
        self.git("add", *files, cwd=work)
        self.git("commit", "-q", "-m", "feat: add handler and native Makefile check", cwd=work)
        push_spec = f"{local}:refs/heads/{remote_branch}" if local != remote_branch else f"HEAD:refs/heads/{remote_branch}"
        self.git("push", "-q", *(("-u",) if upstream else ()), "origin", push_spec, cwd=work)
        sha = self.git("rev-parse", "HEAD", cwd=work)
        repo = "acme/demo"
        pr = {
            "number": number,
            "state": "OPEN",
            "url": f"https://github.com/{repo}/pull/{number}",
            "title": "fix: handler None guard",
            "body": f"Closes #{number + 100}",
            "mergedAt": None,
            "headRefName": remote_branch,
            "headRefOid": sha,
            "baseRefName": "develop",
            "headRepositoryNameWithOwner": repo,
            "isCrossRepository": False,
            "isDraft": False,
            "labels": [],
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "",
            "reviews": [],
            "comments": [],
            "review_threads": [],
        }
        pr.update(extra)
        doc = self.fix.ctl.read_doc()
        doc["pulls"][str(number)] = pr
        doc["next_pull"] = max(int(doc.get("next_pull", 1)), number + 1)
        self.fix.ctl.write_doc(doc)
        args = [str(number), "--root", str(work), "--session-id", "sess-1"]
        code, out, err = self.run_cli("attach", args, cwd=work)
        if code != 0:
            raise AssertionError(f"attach failed: {code} {out} {err}")
        self.fix.seed_findings_ledger(number, sha, self.fix.default_findings("src/app.py"))
        return self.fix.ctl.read_doc()["pulls"][str(number)], sha

    def run_cli(
        self,
        verb: str,
        args: list[str],
        cwd: Path | None = None,
        subprocess_mode: bool = False,
    ) -> tuple[int, str, str]:
        work = cwd or self.root
        env = dict(self.env)
        argv = ["review", verb, *args]
        if subprocess_mode:
            with self._audited_spawn():
                proc = subprocess.run(
                    [sys.executable, str(PLUGIN_ROOT / "cli.py"), *argv],
                    cwd=str(work),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            return proc.returncode, proc.stdout, proc.stderr

        out, err = io.StringIO(), io.StringIO()
        review_cli = ReviewCli(
            clock=self.clock,
            sleeper=self.sleeper,
            store=self.store(),
            wait_lock=FileWaitLockStore(self.data_dir),
            wait_policy=ReviewWaitPolicy(),
            runner=self.checker,
        )
        prev_cwd = Path.cwd()
        real_run = subprocess.run

        def audited_run(cmd, *pargs, **kwargs):  # type: ignore[no-untyped-def]
            self.spawned.append([str(x) for x in cmd])
            return real_run(cmd, *pargs, **kwargs)

        try:
            os.chdir(work)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch("subprocess.run", side_effect=audited_run):
                with redirect_stdout(out), redirect_stderr(err):
                    try:
                        code = cli_main(argv, review_cli=review_cli)
                    except SystemExit as exc:
                        code = int(exc.code) if isinstance(exc.code, int) else 2
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()

    @contextmanager
    def _audited_spawn(self):
        real_run = subprocess.run

        def audited(cmd, *pargs, **kwargs):  # type: ignore[no-untyped-def]
            self.spawned.append([str(x) for x in cmd])
            return real_run(cmd, *pargs, **kwargs)

        with mock.patch("subprocess.run", side_effect=audited):
            yield

    def verify_audit_lines(self) -> list[str]:
        if not self.verify_audit.exists():
            return []
        return [l for l in self.verify_audit.read_text(encoding="utf-8").splitlines() if l.strip()]

    def assert_only_allowed_processes(self) -> None:
        py_name = Path(sys.executable).name
        allowed = {"git", "gh", "make", py_name, "python3", "python"}
        seen = set()
        for argv in self.spawned:
            exe = Path(argv[0]).name
            seen.add(exe)
            if exe not in allowed:
                raise AssertionError(f"unexpected process spawned by plugin: {argv}")
            if exe in (py_name, "python3", "python"):
                joined = " ".join(argv)
                allowed_scripts = ("pretooluse.py", "fake_gh_script.py", str(PLUGIN_ROOT / "cli.py"))
                if not any(script in joined for script in allowed_scripts):
                    raise AssertionError(f"python process not a plugin cli/gate/fake gh script: {argv}")
        for forbidden in ("claude", "anthropic", "agent", "llm", "codex"):
            if forbidden in seen:
                raise AssertionError(f"forbidden LLM/agent process spawned: {forbidden}")


class PublishHappyPathCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = PublishSandbox(Path(self.tmp_ctx.name))

    def test_publish_after_prepare_verifies_stages_explicit_commit_push_watches_and_waits(self) -> None:
        sb = self.sb
        pr, old_head = sb.setup_pr(22)
        code, out, err = sb.run_cli("prepare", ["22", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, code, out + err)
        self.assertEqual(LoopStatus.FIXING, sb.loop_for().status)  # type: ignore[union-attr]

        # Current session model edits code with regular file edit (never via plugin LLM).
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        sb.clear_log()
        settings_before = sb.fix.ctl.sandbox.settings_sha256()

        code, out, err = sb.run_cli(
            "publish",
            [
                "22",
                "--root", str(sb.root),
                "--session-id", "sess-1",
                "--files", "src/app.py",
                "--message", "fix(handler): guard None before comparing value",
            ],
        )
        self.assertEqual(0, code, out + err)
        sb.assert_only_allowed_processes()
        self.assertEqual([], sb.checker.denials, f"PreToolUse gate denials: {sb.checker.denials}")

        new_head = sb.git("rev-parse", "HEAD")
        self.assertNotEqual(old_head, new_head)
        # Remote bare branch updated to new commit; origin branch ref equals new head.
        self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        # Exactly one new commit on branch beyond old head.
        self.assertEqual("1", sb.git("rev-list", "--count", f"{old_head}..{new_head}"))
        self.assertEqual("fix(handler): guard None before comparing value", sb.git("log", "-1", "--format=%s"))

        # Verification ran BEFORE any staging (staged-count=0 recorded during make test).
        audit = sb.verify_audit_lines()
        self.assertTrue(audit, "native verification must run")
        self.assertTrue(all("staged-count=0" in line for line in audit), audit)
        self.assertTrue(all(f"head={old_head}" in line for line in audit), audit)

        # Only explicit file committed; worktree clean after commit.
        self.assertEqual("src/app.py", sb.git("show", "--name-only", "--format=", "HEAD").strip())
        self.assertEqual("", sb.git("status", "--porcelain"))

        # Git argv audit: explicit git add (no -A/.), single git commit -m, explicit refspec push without force.
        git_argvs = [argv for argv in sb.spawned if Path(argv[0]).name == "git"]
        push_calls = [a for a in git_argvs if "push" in a]
        commit_calls = [a for a in git_argvs if "commit" in a and "-m" in a]
        self.assertEqual(1, len(commit_calls), commit_calls)
        self.assertEqual(1, len(push_calls), push_calls)
        self.assertEqual(["git", "push", "origin", "HEAD:refs/heads/feature/issue-22-topic"], push_calls[0])
        for bad_flag in ("--force", "--force-with-lease", "--delete", "--all", "--mirror", "-a", "--all"):
            self.assertNotIn(bad_flag, push_calls[0])
        add_calls = [a for a in git_argvs if "add" in a]
        self.assertTrue(add_calls)
        self.assertTrue(all("-A" not in a and "." not in a[2:] for a in add_calls), add_calls)

        # PreToolUseCheckingRunner observed commit and push commands pass through gate.
        kinds = [cmd[1] for cmd, _cwd in sb.checker.write_commands if len(cmd) > 1 and cmd[0] == "git"]
        self.assertEqual(["commit", "push"], kinds, sb.checker.write_commands)

        # Loop atomically back to watching with new head, reset 30m window and cursor, shared wait entered.
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual(new_head, loop.head_sha)
        self.assertEqual("", loop.cursor_head_sha, "ledger cursor reset for new head")
        self.assertEqual(30 * 60, (loop.wait_deadline_at or 0) - (loop.wait_started_at or 0))
        self.assertIn("HEAD:refs/heads/feature/issue-22-topic", out)
        self.assertIn("watching", out)
        self.assertIn("--wait-generation", out, f"shared wait segment handoff command must appear: {out}")

        # Zero GitHub write calls (only read-only gh for PR/ledger/human signals).
        self.assertEqual([], sb.remote_mutations(), sb.gh_log())
        self.assertEqual(settings_before, sb.fix.ctl.sandbox.settings_sha256())
        self.assertFalse((sb.root / "scripts").exists())
        self.assertEqual(settings_before, sb.fix.ctl.sandbox.settings_sha256())
        self.assertFalse((sb.root / "scripts").exists())


class PublishWithoutPrepareAndWorktreeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = PublishSandbox(Path(self.tmp_ctx.name))

    def test_publish_without_prepare_reruns_gates_and_verify_and_stages_only_explicit_files(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        # Model edits explicit fix file directly (without prior `review prepare`); other untracked/unstaged files exist.
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        (sb.root / "notes-unrelated.txt").write_text("untracked note keep out of commit\n", encoding="utf-8")
        (sb.root / "README.md").write_text("# demo\nuser unstaged doc edit\n", encoding="utf-8")
        sb.clear_log()

        code, out, err = sb.run_cli(
            "publish",
            [
                "22",
                "--root", str(sb.root),
                "--session-id", "sess-1",
                "--files", "src/app.py",
                "-m", "fix(handler): guard None with explicit branch",
                "--no-wait",
            ],
        )
        self.assertEqual(0, code, out + err)
        sb.assert_only_allowed_processes()
        self.assertEqual([], sb.checker.denials)
        # Native verification ran internally despite no prior prepare, before staging.
        audit = sb.verify_audit_lines()
        self.assertTrue(audit and all(f"head={old_head}" in line and "staged-count=0" in line for line in audit), audit)
        # Only explicit file in commit; README.md unstaged edit and untracked note NOT committed and NOT staged.
        self.assertEqual("src/app.py", sb.git("show", "--name-only", "--format=", "HEAD").strip())
        status = sb.git("status", "--porcelain")
        self.assertIn("README.md", status)
        self.assertIn("?? notes-unrelated.txt", status)
        self.assertNotIn("app.py", status)
        self.assertEqual("README.md", sb.git("diff", "--name-only").strip())
        self.assertEqual("", sb.git("diff", "--cached", "--name-only").strip())
        # Explicit push ran once with exact refspec.
        kinds = [cmd[1] for cmd, _ in sb.checker.write_commands if cmd and cmd[0] == "git"]
        self.assertEqual(["commit", "push"], kinds, sb.checker.write_commands)
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual(sb.git("rev-parse", "HEAD"), loop.head_sha)
        self.assertEqual(loop.head_sha, sb.bare_branch_sha("feature/issue-22-topic"))

    def test_worktree_branch_pushes_only_pr_remote_branch_and_never_remote_worktree(self) -> None:
        sb = self.sb
        wt = sb.root.parent / "wt-33"
        local_wt = "worktree-agent-33"
        remote_branch = "feature/issue-33-real"
        sb.git("worktree", "add", str(wt), "-b", local_wt, "develop")
        _pr, old_head = sb.setup_pr(
            33,
            head_branch=remote_branch,
            local_branch=local_wt,
            cwd=wt,
            upstream=True,
        )
        (wt / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        sb.clear_log()

        code, out, err = sb.run_cli(
            "publish",
            [
                "33",
                "--root", str(wt),
                "--session-id", "sess-1",
                "--files", "src/app.py",
                "--message", "refactor(handler): explicit None guard in worktree",
                "--no-wait",
            ],
            cwd=wt,
        )
        self.assertEqual(0, code, out + err)
        sb.assert_only_allowed_processes()
        self.assertEqual([], sb.checker.denials, f"PreToolUse gate denials on worktree publish: {sb.checker.denials}")
        new_head = sb.git("rev-parse", "HEAD", cwd=wt)
        self.assertNotEqual(old_head, new_head)
        self.assertEqual(new_head, sb.bare_branch_sha(remote_branch))
        self.assertFalse(sb.bare_has_branch(local_wt), "remote worktree-* branch must never be created")
        self.assertEqual(local_wt, sb.git("symbolic-ref", "--short", "HEAD", cwd=wt))
        push_cmds = [cmd for cmd, _cwd in sb.checker.write_commands if cmd and cmd[1] == "push"]
        self.assertEqual([["git", "push", "origin", f"HEAD:refs/heads/{remote_branch}"]], push_cmds)
        loop = sb.loop_for("sess-1", 33)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual(new_head, loop.head_sha)

    def test_staged_outside_explicit_list_pauses_before_verify_and_never_unstages(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        (sb.root / "extra.txt").write_text("staged by user or hook\n", encoding="utf-8")
        sb.git("add", "extra.txt")
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        sb.clear_log()

        code, out, err = sb.run_cli(
            "publish",
            [
                "22", "--root", str(sb.root), "--session-id", "sess-1",
                "--files", "src/app.py", "--message", "fix: handler guard",
            ],
        )
        self.assertEqual(1, code, out + err)
        self.assertIn("dirty-worktree", out)
        self.assertIn("extra.txt", out)
        self.assertEqual([], sb.verify_audit_lines(), "staged contamination must pause before running verification")
        self.assertEqual("extra.txt", sb.git("diff", "--cached", "--name-only").strip(), "plugin must not unstage user files")
        self.assertEqual("staged by user or hook\n", (sb.root / "extra.txt").read_text(encoding="utf-8"))
        self.assertEqual(old_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(old_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual("", sb.git("stash", "list"))
        self.assertEqual([], [c for c, _ in sb.checker.write_commands if len(c) > 1 and c[1] in ("commit", "push")])
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.DIRTY_WORKTREE, loop.pause_reason)


class PublishVerificationAndGateFailureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = PublishSandbox(Path(self.tmp_ctx.name))

    def assert_no_commit_or_push(self, sb: PublishSandbox, old_head: str, remote_branch: str) -> None:
        self.assertEqual(old_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(old_head, sb.bare_branch_sha(remote_branch))
        self.assertEqual(
            [],
            [c for c, _ in sb.checker.write_commands if len(c) > 1 and c[1] in ("commit", "push")],
        )
        self.assertEqual([], sb.remote_mutations(), "GitHub write calls are forbidden")
        self.assertEqual("", sb.git("stash", "list"))

    def test_verification_missing_pauses_and_preserves_uncommitted_scene(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22, include_makefile=False)
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        sb.clear_log()

        code, out, err = sb.run_cli(
            "publish",
            [
                "22", "--root", str(sb.root), "--session-id", "sess-1",
                "--files", "src/app.py", "--message", "fix: handler guard",
            ],
        )
        self.assertEqual(1, code, out + err)
        self.assertIn("verification-missing", out)
        self.assertIn("缺少可识别验证方式", out)
        self.assertIn("resume", out)
        self.assert_no_commit_or_push(sb, old_head, "feature/issue-22-topic")
        self.assertEqual("", sb.git("diff", "--cached", "--name-only"), "missing verification must run before git add")
        self.assertEqual(OOP_APP_V2, (sb.root / "src" / "app.py").read_text(encoding="utf-8"))
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.VERIFICATION_MISSING, loop.pause_reason)
        self.assertFalse((sb.root / "scripts").exists())
        self.assertFalse((sb.root / "Makefile").exists(), "publish must never create Makefile")

    def test_verification_failed_pauses_preserves_scene_and_blocks_publish_until_resume(self) -> None:
        sb = self.sb
        bad_make = ".PHONY: test\ntest:\n\t@echo boom-native-test-failed >&2; exit 7\n"
        _pr, old_head = sb.setup_pr(22, makefile_text=bad_make)
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        original_bytes = (sb.root / "src" / "app.py").read_bytes()
        sb.clear_log()

        code, out, err = sb.run_cli(
            "publish",
            [
                "22", "--root", str(sb.root), "--session-id", "sess-1",
                "--files", "src/app.py", "--message", "fix: handler guard",
            ],
        )
        self.assertEqual(1, code, out + err)
        self.assertIn("verification-failed", out)
        self.assertIn("make test", out)
        self.assertIn("boom-native-test-failed", out)
        self.assertIn("未提交现场原样保留", out)
        self.assertIn("paused(verification-failed) 可由显式 `review resume` 校验通过后回到 fixing", out)
        self.assert_no_commit_or_push(sb, old_head, "feature/issue-22-topic")
        self.assertEqual(original_bytes, (sb.root / "src" / "app.py").read_bytes(), "failed verification must not alter scene bytes")
        self.assertEqual("", sb.git("diff", "--cached", "--name-only"))
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.VERIFICATION_FAILED, loop.pause_reason)

        # Retry without explicit resume must refuse and keep original pause_reason unchanged.
        sb.clear_log()
        code2, out2, err2 = sb.run_cli(
            "publish",
            [
                "22", "--root", str(sb.root), "--session-id", "sess-1",
                "--files", "src/app.py", "--message", "fix: handler guard",
            ],
        )
        self.assertEqual(1, code2, out2 + err2)
        self.assertIn("verification-failed", out2)
        self.assertIn("resume", out2)
        self.assert_no_commit_or_push(sb, old_head, "feature/issue-22-topic")
        again = sb.loop_for()
        assert again is not None
        self.assertEqual(PauseReason.VERIFICATION_FAILED, again.pause_reason)

    def test_invalid_conventional_messages_rejected_before_add_without_pause(self) -> None:
        for msg, code_hint in (
            ("bad message", "GF201"),
            ("fix: trailing period.", "GF204"),
            ("feat(BadScope): bad scope", "GF202"),
            ("Merge branch 'x' into y", "GF201"),
        ):
            with self.subTest(msg=msg):
                sb = PublishSandbox(Path(self.tmp_ctx.name) / f"m-{abs(hash(msg)) % 100000}")
                _pr, old_head = sb.setup_pr(22)
                (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
                sb.clear_log()
                code, out, err = sb.run_cli(
                    "publish",
                    ["22", "--root", str(sb.root), "--session-id", "sess-1", "--files", "src/app.py", "-m", msg],
                )
                self.assertEqual(1, code, out + err)
                self.assertIn(code_hint, out)
                self.assert_no_commit_or_push(sb, old_head, "feature/issue-22-topic")
                self.assertEqual("", sb.git("diff", "--cached", "--name-only"), "bad message rejected before git add")
                self.assertEqual([], sb.verify_audit_lines(), "bad message rejected before staging/verification")
                loop = sb.loop_for()
                assert loop is not None
                self.assertNotEqual(LoopStatus.PAUSED, loop.status)

    def test_python_oop_ast_gate_blocks_bad_code_then_model_edits_and_retries(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        bad_src = OOP_APP_V2 + "\ndef free_helper_value(x):\n    return x + 1\n"
        (sb.root / "src" / "app.py").write_text(bad_src, encoding="utf-8")
        sb.clear_log()

        code, out, err = sb.run_cli(
            "publish",
            ["22", "--root", str(sb.root), "--session-id", "sess-1", "--files", "src/app.py", "-m", "fix: add guard"],
        )
        self.assertEqual(1, code, out + err)
        self.assertIn("PY101", out)
        self.assert_no_commit_or_push(sb, old_head, "feature/issue-22-topic")
        self.assertEqual("src/app.py", sb.git("diff", "--cached", "--name-only").strip())
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertIsNone(loop.pause_reason)

        # Current session model fixes the Python OOP issue with Edit/Write and replays publish -> green.
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        code2, out2, err2 = sb.run_cli(
            "publish",
            [
                "22", "--root", str(sb.root), "--session-id", "sess-1",
                "--files", "src/app.py", "-m", "fix: add None guard", "--no-wait",
            ],
        )
        self.assertEqual(0, code2, out2 + err2)
        self.assertEqual([], sb.checker.denials)
        new_head = sb.git("rev-parse", "HEAD")
        self.assertNotEqual(old_head, new_head)
        self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual("1", sb.git("rev-list", "--count", f"{old_head}..{new_head}"))


class PublishPreGatesAndUsageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = PublishSandbox(Path(self.tmp_ctx.name))

    def new_sandbox(self, tag: str) -> PublishSandbox:
        return PublishSandbox(Path(self.tmp_ctx.name) / tag)

    def test_invalid_files_pause_invalid_fix_files_without_commit_or_push(self) -> None:
        bad_lists = [
            ["../outside.py"],
            ["/abs/escape.py"],
            ["REVIEW.md"],
            [".claude/settings.json"],
            ["assets/design.png"],
            [""],
            ["src/does_not_exist.py"],
        ]
        for idx, files in enumerate(bad_lists):
            with self.subTest(files=files):
                sb = self.new_sandbox(f"badfiles-{idx}")
                _pr, old_head = sb.setup_pr(22)
                (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
                sb.clear_log()
                code, out, err = sb.run_cli(
                    "publish",
                    ["22", "--root", str(sb.root), "--session-id", "sess-1",
                     "--files", *files, "-m", "fix: bad file list", "--no-wait"],
                )
                self.assertEqual(1, code, out + err)
                self.assertIn("invalid-fix-files", out)
                self.assertEqual(old_head, sb.git("rev-parse", "HEAD"))
                self.assertEqual(old_head, sb.bare_branch_sha("feature/issue-22-topic"))
                self.assertEqual([], [c for c, _ in sb.checker.write_commands if c[1] in ("commit", "push")])
                self.assertEqual([], sb.verify_audit_lines())
                loop = sb.loop_for()
                assert loop is not None
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertEqual(PauseReason.INVALID_FIX_FILES, loop.pause_reason)

    def test_usage_errors_exit_2(self) -> None:
        _pr, old_head = self.sb.setup_pr(22)
        root_str = str(self.sb.root)

        for args in (
            ["22", "--root", root_str, "--session-id", "sess-1", "-m", "fix: x"],
            ["22", "--root", root_str, "--session-id", "sess-1", "--files", "src/app.py"],
        ):
            code, _out, err = self.sb.run_cli("publish", args)
            self.assertEqual(2, code, err)

        non_git = Path(self.tmp_ctx.name) / "plain-dir"
        non_git.mkdir()
        code_ng, _o, err_ng = self.sb.run_cli(
            "publish",
            ["22", "--root", str(non_git), "--session-id", "sess-1", "--files", "src/app.py", "-m", "fix: x"],
        )
        self.assertEqual(2, code_ng, err_ng)

        missing_dir = Path(self.tmp_ctx.name) / "missing-dir"
        code_md, _o, _e = self.sb.run_cli(
            "publish",
            ["22", "--root", str(missing_dir), "--session-id", "sess-1", "--files", "src/app.py", "-m", "fix: x"],
        )
        self.assertEqual(2, code_md)

        self.sb.env["CLAUDE_SESSION_ID"] = ""
        self.sb.env["CLAUDE_CODE_SESSION_ID"] = ""
        code_ns, _o, err_ns = self.sb.run_cli(
            "publish",
            ["22", "--root", root_str, "--session-id", "", "--files", "src/app.py", "-m", "fix: x"],
        )
        self.assertEqual(2, code_ns, err_ns)
        self.assertIn("session", err_ns)

        self.assertEqual(old_head, self.sb.git("rev-parse", "HEAD"))
        self.assertEqual(old_head, self.sb.bare_branch_sha("feature/issue-22-topic"))

    def test_prepublish_gate_matrix_pauses_or_refuses_with_zero_commit_push(self) -> None:
        def set_pr(doc: dict, **fields: object) -> None:
            doc["pulls"]["22"].update(fields)

        def apply_human(sb: PublishSandbox, doc: dict) -> None:
            set_pr(
                doc,
                reviews=[{"author": "reviewer-a", "state": "CHANGES_REQUESTED", "body": "请修改这里", "url": "https://github.com/acme/demo/pull/22#prr-9"}],
                reviewDecision="CHANGES_REQUESTED",
            )

        cases: list[tuple[str, object, PauseReason | None, str]] = [
            ("human-review", apply_human, PauseReason.HUMAN_REVIEW, "human-review"),
            (
                "merge-conflict",
                lambda sb, doc: set_pr(doc, mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
                PauseReason.MERGE_CONFLICT,
                "merge-conflict",
            ),
            (
                "needs-rebase",
                lambda sb, doc: set_pr(doc, mergeable="MERGEABLE", mergeStateStatus="BEHIND"),
                PauseReason.NEEDS_REBASE,
                "needs-rebase",
            ),
            ("converted-to-draft", lambda sb, doc: set_pr(doc, isDraft=True), PauseReason.CONVERTED_TO_DRAFT, "converted-to-draft"),
            (
                "branch-mismatch-detached",
                lambda sb, doc: sb.git("switch", "--detach", "HEAD"),
                PauseReason.BRANCH_MISMATCH,
                "branch-mismatch",
            ),
            (
                "workspace-mismatch",
                lambda sb, doc: None,
                PauseReason.WORKSPACE_MISMATCH,
                "workspace-mismatch",
            ),
            (
                "review-standard-changed",
                lambda sb, doc: doc.__setitem__("variables", {"SAGITTARIUS_REVIEW_MODEL": "other-review-model"}),
                PauseReason.REVIEW_STANDARD_CHANGED,
                "review-standard-changed",
            ),
            (
                "escalated-round-3",
                lambda sb, doc: sb.fix.seed_findings_ledger(22, sb.git("rev-parse", "HEAD"), sb.fix.default_findings("src/app.py"), round_no=3),
                PauseReason.ESCALATED,
                "escalated",
            ),
            (
                "escalated-status",
                lambda sb, doc: sb.fix.seed_findings_ledger(22, sb.git("rev-parse", "HEAD"), sb.fix.default_findings("src/app.py"), status="escalated"),
                PauseReason.ESCALATED,
                "escalated",
            ),
        ]
        for tag, mutate, expected_reason, label in cases:
            with self.subTest(case=tag):
                sb = self.new_sandbox(f"gate-{tag}")
                _pr, old_head = sb.setup_pr(22)
                (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
                doc = sb.fix.ctl.read_doc()
                assert callable(mutate)
                mutate(sb, doc)
                if not tag.startswith("escalated-"):
                    sb.fix.ctl.write_doc(doc)

                publish_root = sb.root
                if tag == "workspace-mismatch":
                    wt2 = Path(self.tmp_ctx.name) / f"wt2-{tag}"
                    sb.git("worktree", "add", "--detach", str(wt2), "HEAD")
                    publish_root = wt2

                sb.clear_log()
                code, out, err = sb.run_cli(
                    "publish",
                    ["22", "--root", str(publish_root), "--session-id", "sess-1",
                     "--files", "src/app.py", "-m", "fix: guarded attempt", "--no-wait"],
                )
                self.assertEqual(1, code, out + err)
                self.assertIn(label, out)
                self.assertEqual(old_head, sb.git("rev-parse", "HEAD"))
                self.assertEqual(old_head, sb.bare_branch_sha("feature/issue-22-topic"))
                self.assertEqual([], [c for c, _ in sb.checker.write_commands if c[1] in ("commit", "push")])
                self.assertEqual([], sb.verify_audit_lines(), f"{tag}: must pause before native verification")
                self.assertEqual([], sb.remote_mutations())
                self.assertEqual("", sb.git("stash", "list"))
                loop = sb.loop_for()
                assert loop is not None
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertEqual(expected_reason, loop.pause_reason)

    def test_closed_pr_moves_loop_to_closed_terminal_without_publish(self) -> None:
        _pr, old_head = self.sb.setup_pr(22)
        (self.sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        doc = self.sb.fix.ctl.read_doc()
        doc["pulls"]["22"]["state"] = "CLOSED"
        self.sb.fix.ctl.write_doc(doc)
        self.sb.clear_log()
        code, out, err = self.sb.run_cli(
            "publish",
            ["22", "--root", str(self.sb.root), "--session-id", "sess-1", "--files", "src/app.py", "-m", "fix: closed", "--no-wait"],
        )
        self.assertEqual(1, code, out + err)
        loop = self.sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.CLOSED, loop.status)
        self.assertEqual(old_head, self.sb.git("rev-parse", "HEAD"))
        self.assertEqual(old_head, self.sb.bare_branch_sha("feature/issue-22-topic"))

    def test_other_session_cannot_publish_loop_and_unregistered_pr_refuses(self) -> None:
        _pr, old_head = self.sb.setup_pr(22)
        (self.sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        self.sb.clear_log()
        code, out, err = self.sb.run_cli(
            "publish",
            ["22", "--root", str(self.sb.root), "--session-id", "intruder-session",
             "--files", "src/app.py", "-m", "fix: cross session", "--no-wait"],
        )
        self.assertEqual(1, code, out + err)
        self.assertEqual(old_head, self.sb.git("rev-parse", "HEAD"))
        loop = self.sb.loop_for()
        assert loop is not None
        self.assertNotEqual(LoopStatus.PAUSED, loop.status)

    def test_wakeup_guidance_names_publish_entry_and_parser_accepts_its_flags(self) -> None:
        formatter = ReviewReportFormatter()
        guidance = formatter.open_important_wakeup_guidance(22, "/tmp/wt-demo", "sess-1")
        self.assertIn(formatter.publish_command(22, "/tmp/wt-demo", "sess-1"), guidance)
        self.assertIn("--files", guidance)
        self.assertIn("--message", guidance)
        self.assertIn("review publish", inspect.getsource(ReviewReportFormatter.important_wake_lines))

        hcode, hout, herr = self.sb.run_cli("publish", ["--help"])
        self.assertEqual(0, hcode, herr)
        self.assertIn("--files", hout)
        self.assertIn("--message", hout)


class PublishHeadReplayWaitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = PublishSandbox(Path(self.tmp_ctx.name))

    def test_remote_head_advanced_during_verification_pauses_unknown_head_no_push(self) -> None:
        sb = self.sb
        other = Path(self.tmp_ctx.name) / "external-actor-clone"
        makefile = (
            ".PHONY: test\n"
            "test:\n"
            "\t@git -C \"$(OTHER_CLONE)\" -c user.name=External -c user.email=ext@example.com commit --allow-empty -q -m \"fix: external actor commit\"\n"
            "\t@git -C \"$(OTHER_CLONE)\" push -q origin HEAD:refs/heads/feature/issue-22-topic\n"
            "\t@printf 'staged-count=%s head=%s\\n' \"$$(git diff --cached --name-only | wc -l | tr -d ' ')\" \"$$(git rev-parse HEAD)\" >> \"$(VERIFY_AUDIT)\"\n"
            "\t@echo verification-ok-after-external-push\n"
        )
        _pr, old_head = sb.setup_pr(22, makefile_text=makefile)
        bare = str(sb.fix.ctl.sandbox.bare)
        subprocess.run(["git", "clone", "-q", "--branch", "feature/issue-22-topic", bare, str(other)], check=True, capture_output=True)
        sb.env["OTHER_CLONE"] = str(other)

        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        sb.clear_log()
        code, out, err = sb.run_cli(
            "publish",
            ["22", "--root", str(sb.root), "--session-id", "sess-1",
             "--files", "src/app.py", "-m", "fix: local None guard", "--no-wait"],
        )
        self.assertEqual(1, code, out + err)
        self.assertIn("unknown-head", out)
        self.assertIn("绝不强推", out)
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.UNKNOWN_HEAD, loop.pause_reason)

        external_sha = sb.bare_branch_sha("feature/issue-22-topic")
        self.assertNotEqual(old_head, external_sha)
        local_head = sb.git("rev-parse", "HEAD")
        self.assertNotEqual(external_sha, local_head)
        self.assertEqual("1", sb.git("rev-list", "--count", f"{old_head}..{local_head}"))
        self.assertEqual([], [c for c, _ in sb.checker.write_commands if c[1] == "push"], "plugin must never push when remote advanced")
        self.assertEqual([], sb.remote_mutations())
        self.assertEqual("1", sb.git("rev-list", "--count", f"{old_head}..{external_sha}", cwd=other))
        self.assertTrue(sb.verify_audit_lines(), "native verification ran and passed before local commit")
        sb.assert_only_allowed_processes()

    def test_external_staging_during_verification_pauses_dirty_worktree_without_unstage(self) -> None:
        sb = self.sb
        makefile = (
            ".PHONY: test\n"
            "test:\n"
            "\t@git add other-race.txt\n"
            "\t@echo native-check-passed\n"
        )
        _pr, old_head = sb.setup_pr(22, makefile_text=makefile)
        (sb.root / "other-race.txt").write_text("unrelated race content\n", encoding="utf-8")
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        sb.clear_log()

        code, out, err = sb.run_cli(
            "publish",
            ["22", "--root", str(sb.root), "--session-id", "sess-1",
             "--files", "src/app.py", "-m", "fix: local None guard", "--no-wait"],
        )
        self.assertEqual(1, code, out + err)
        self.assertIn("dirty-worktree", out)
        self.assertEqual("other-race.txt", sb.git("diff", "--cached", "--name-only").strip(), "race-staged file left staged, never unstaged by plugin")
        self.assertEqual(old_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(old_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual([], [c for c, _ in sb.checker.write_commands if c[1] in ("commit", "push")])
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(PauseReason.DIRTY_WORKTREE, loop.pause_reason)

    def test_empty_change_makes_no_empty_commit_and_no_push(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        code_p, out_p, err_p = sb.run_cli("prepare", ["22", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, code_p, out_p + err_p)
        self.assertEqual(LoopStatus.FIXING, sb.loop_for().status)  # type: ignore[union-attr]
        sb.clear_log()
        sb.sleeper.slept.clear()

        code, out, err = sb.run_cli(
            "publish",
            ["22", "--root", str(sb.root), "--session-id", "sess-1",
             "--files", "src/app.py", "-m", "fix: empty attempt"],
        )
        self.assertEqual(0, code, out + err)
        self.assertIn("无改动", out)
        self.assertIn("空提交", out)
        self.assertEqual(old_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(old_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual([], [c for c, _ in sb.checker.write_commands if c[1] in ("commit", "push")])
        self.assertEqual([], sb.sleeper.slept)
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertTrue(sb.verify_audit_lines(), "verification still ran before concluding no change")

    def test_replay_after_publish_is_idempotent_no_second_commit_or_push(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")

        code1, out1, err1 = sb.run_cli(
            "publish",
            ["22", "--root", str(sb.root), "--session-id", "sess-1",
             "--files", "src/app.py", "-m", "fix: guard None", "--no-wait"],
        )
        self.assertEqual(0, code1, out1 + err1)
        new_head = sb.git("rev-parse", "HEAD")
        self.assertNotEqual(old_head, new_head)
        self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual(LoopStatus.WATCHING, sb.loop_for().status)  # type: ignore[union-attr]

        sb.clear_log()
        sb.sleeper.slept.clear()
        audit_before = list(sb.verify_audit_lines())
        for _attempt in range(2):
            code2, out2, err2 = sb.run_cli(
                "publish",
                ["22", "--root", str(sb.root), "--session-id", "sess-1",
                 "--files", "src/app.py", "-m", "fix: guard None"],
            )
            self.assertEqual(0, code2, out2 + err2)
            self.assertIn("幂等已完成结果", out2)
        self.assertEqual(new_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual("1", sb.git("rev-list", "--count", f"{old_head}..{new_head}"))
        self.assertEqual([], [c for c, _ in sb.checker.write_commands if c[1] in ("commit", "push")])
        self.assertEqual([], sb.sleeper.slept, "idempotent replay must not enter sleeping wait")
        self.assertEqual(audit_before, sb.verify_audit_lines(), "idempotent replay must not rerun verification")
        self.assertEqual([], sb.remote_mutations())

    def test_single_flight_lock_held_by_other_waiter_publish_pushes_once_and_skips_second_waiter(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        external_locks = FileWaitLockStore(sb.data_dir)
        self.assertTrue(external_locks.acquire("sess-1#22"))
        try:
            sb.clear_log()
            sb.sleeper.slept.clear()
            code, out, err = sb.run_cli(
                "publish",
                ["22", "--root", str(sb.root), "--session-id", "sess-1",
                 "--files", "src/app.py", "-m", "fix: guard None"],
            )
            self.assertEqual(0, code, out + err)
            new_head = sb.git("rev-parse", "HEAD")
            self.assertNotEqual(old_head, new_head)
            self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
            self.assertEqual(LoopStatus.WATCHING, sb.loop_for().status)  # type: ignore[union-attr]
            self.assertEqual([], sb.sleeper.slept, "another live waiter holds single-flight lock: zero sleeps")
            self.assertEqual(1, len([c for c, _ in sb.checker.write_commands if c[1] == "push"]))

            sb.clear_log()
            wcode, _wout, werr = sb.run_cli("wait", ["22", "--root", str(sb.root), "--session-id", "sess-1"])
            self.assertEqual(0, wcode, werr)
            self.assertEqual([], sb.sleeper.slept)
            self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        finally:
            external_locks.release("sess-1#22")

    def test_shared_wait_segment_handoff_rewait_command_continues_same_head(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        code, out, err = sb.run_cli(
            "publish",
            ["22", "--root", str(sb.root), "--session-id", "sess-1",
             "--files", "src/app.py", "-m", "fix: guard None"],
        )
        self.assertEqual(0, code, out + err)
        self.assertIn("--wait-generation", out)
        new_head = sb.git("rev-parse", "HEAD")
        self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        loop = sb.loop_for()
        assert loop is not None
        gen = loop.cursor_generation
        round_before = loop.cursor_round

        # Next segment enters with the handed-off generation via the exact shared `review wait` entry.
        sb.clear_log()
        sb.sleeper.slept.clear()
        wcode, wout, werr = sb.run_cli(
            "wait",
            ["22", "--root", str(sb.root), "--session-id", "sess-1", "--wait-generation", str(gen)],
        )
        self.assertIn(wcode, (0, 2), wout + werr)
        self.assertEqual(new_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual([], [c for c, _ in sb.checker.write_commands if c[1] in ("commit", "push")])
        after = sb.loop_for()
        assert after is not None
        self.assertEqual(round_before, after.cursor_round, "wait segments never consume review fix rounds")

    def test_subprocess_cli_publish_e2e_updates_bare_and_state_file(self) -> None:
        sb = self.sb
        _pr, old_head = sb.setup_pr(22)
        (sb.root / "src" / "app.py").write_text(OOP_APP_V2, encoding="utf-8")
        settings_before = sb.fix.ctl.sandbox.settings_sha256()
        external_locks = FileWaitLockStore(sb.data_dir)
        self.assertTrue(external_locks.acquire("sess-1#22"))
        try:
            sb.clear_log()
            code, out, err = sb.run_cli(
                "publish",
                ["22", "--root", str(sb.root), "--session-id", "sess-1",
                 "--files", "src/app.py", "-m", "fix: guard None in handler"],
                subprocess_mode=True,
            )
        finally:
            external_locks.release("sess-1#22")
        self.assertEqual(0, code, out + err)
        new_head = sb.git("rev-parse", "HEAD")
        self.assertNotEqual(old_head, new_head)
        self.assertEqual(new_head, sb.bare_branch_sha("feature/issue-22-topic"))
        self.assertEqual("fix: guard None in handler", sb.git("log", "-1", "--pretty=%s"))
        self.assertIn("HEAD:refs/heads/feature/issue-22-topic", out)
        loop = sb.loop_for()
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual(new_head, loop.head_sha)
        self.assertEqual(settings_before, sb.fix.ctl.sandbox.settings_sha256())
        self.assertFalse((sb.root / "scripts").exists())
        self.assertEqual("", sb.git("stash", "list"))
        self.assertEqual(1, len(sb.spawned), f"expected single child cli process, got {sb.spawned}")
        sb.assert_only_allowed_processes()


if __name__ == "__main__":
    unittest.main()
