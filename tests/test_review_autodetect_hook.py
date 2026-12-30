"""Vertical-slice hook stdin -> subprocess tests for auto-detect after `gh pr create` (#20).

Uses the shared FakeGhCli JSON state, real local git/bare origin/worktrees from
ReviewLoopControlSandbox, and injected FakeClock/Sleeper ports (zero real sleeps).
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from adapters.prreview import PrCreateReviewHook
from adapters.process import SubprocessRunner
from adapters.review_github import GhReviewGateway
from adapters.review_ledger import LedgerMarkerCodec
from adapters.review_git import LocalReviewGit
from adapters.review_readiness import CiReviewAssets
from adapters.review_store import FileLoopStateStore, FileWaitLockStore
from adapters.secret_gate import FileSecretGateStore
from adapters.shell_parse import GhPrCreateParser, ShellCommandParser
from review.model import (
    AutoDetectPolicy,
    AutoRegisterQuery,
    LoopStatus,
    PauseReason,
    ReviewLoop,
    ReviewPr,
)
from review.use_case import (
    AutoRegisterReviewLoop,
    EnsureReviewSubscription,
    WaitReviewLoop,
)
from tests.test_init_end_to_end import PLUGIN_ROOT
from tests.test_review_attach_stop_cli import (
    LABEL,
    FakeClock,
    RecordingSleeper,
)
from tests.test_review_wait_cli import ReviewWaitHarness

HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "prreview.py"
HOOKS_JSON = PLUGIN_ROOT / "hooks" / "hooks.json"
RULE_POSTTOOLUSE_ENTRY = PLUGIN_ROOT / "hooks" / "posttooluse.py"

FAKE_CLOCK_DRIVER = """
import json
import os
import sys
from pathlib import Path

root = sys.argv[1]
sys.path.insert(0, root)
from tests.test_review_attach_stop_cli import FakeClock, RecordingSleeper
from adapters.prreview import main

clock = FakeClock(float(sys.argv[3]))
base_sleeper = RecordingSleeper(clock)
plan = json.loads(Path(sys.argv[4]).read_text(encoding="utf-8"))

class ScriptedSleeper:
    def __init__(self):
        self.slept = []

    def sleep(self, seconds):
        self.slept.append(seconds)
        base_sleeper.sleep(seconds)
        idx = len(self.slept)
        for step in plan.get("on_sleep", []):
            if int(step["sleep_index"]) != idx:
                continue
            if step.get("pr_number") is not None:
                doc_path = Path(os.environ["FAKE_GH_STATE"])
                doc = json.loads(doc_path.read_text(encoding="utf-8"))
                pr = doc["pulls"][str(step["pr_number"])]
                if "ledger_comment" in step:
                    entry = dict(step["ledger_comment"])
                    comments = pr.setdefault("comments", [])
                    replaced = False
                    for i, c in enumerate(comments):
                        if str(c.get("body", "")).startswith("<!-- claude-review-summary:v1 -->"):
                            comments[i] = entry
                            replaced = True
                            break
                    if not replaced:
                        comments.append(entry)
                if "set_fields" in step:
                    pr.update(step["set_fields"])
                doc_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
            if "set_loop_fields" in step:
                store_path = Path(os.environ["CLAUDE_PLUGIN_DATA"]) / "review-loops.json"
                if store_path.exists():
                    state = json.loads(store_path.read_text(encoding="utf-8"))
                    for rec in state.get("loops", {}).values():
                        rec.update(step["set_loop_fields"])
                    store_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

sleeper = ScriptedSleeper()
rc = main(clock=clock, sleeper=sleeper)
Path(sys.argv[2]).write_text(json.dumps({"slept": sleeper.slept, "now": clock.now()}), encoding="utf-8")
sys.exit(rc)
"""


class PrReviewHookSandbox:
    """Composes the shared review sandbox with PostToolUse hook payload runners."""

    def __init__(self, tmp: Path) -> None:
        self.wait_harness = ReviewWaitHarness(tmp)
        self.sb = self.wait_harness.control

    def settings_sha256(self) -> str:
        return hashlib.sha256(self.sb.sandbox.settings_path.read_bytes()).hexdigest()

    def run_gh_pr_create(self, args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["gh", "pr", "create", *args],
            cwd=str(cwd or self.sb.root),
            env=dict(self.sb.env),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def make_payload(
        self,
        command: str,
        stdout: str = "",
        exit_code: int = 0,
        session_id: str = "sess-root",
        tool_use_id: str = "toolu-1",
        agent_id: str | None = None,
        tool_name: str = "Bash",
        cwd: Path | None = None,
        response_key: str = "exitCode",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "hook_event_name": "PostToolUse",
            "tool_name": tool_name,
            "session_id": session_id,
            "cwd": str(cwd or self.sb.root),
            "tool_input": {"command": command},
            "tool_response": {
                "stdout": stdout,
                "stderr": "",
                response_key: exit_code,
                "interrupted": exit_code != 0,
            },
            "tool_use_id": tool_use_id,
        }
        if agent_id is not None:
            payload["agent_id"] = agent_id
        return payload

    def run_hook_entry(self, payload_or_raw: dict[str, Any] | str) -> subprocess.CompletedProcess[str]:
        raw = payload_or_raw if isinstance(payload_or_raw, str) else json.dumps(payload_or_raw)
        return subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=raw,
            cwd=str(self.sb.root),
            env=dict(self.sb.env),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def run_hook_fake_clock(
        self, payload: dict[str, Any], plan: dict[str, Any], clock_start: float = 10_000.0
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        base = self.sb.root.parent
        tag = str(time.monotonic_ns())
        log_path = base / f"sleeps-{tag}.json"
        plan_path = base / f"plan-{tag}.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-c", FAKE_CLOCK_DRIVER, str(PLUGIN_ROOT), str(log_path), str(clock_start), str(plan_path)],
            input=json.dumps(payload),
            cwd=str(self.sb.root),
            env=dict(self.sb.env),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        info = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else {}
        return proc, info

    def create_pushed_pr(
        self,
        local_branch: str,
        remote_branch: str | None = None,
        draft: bool = False,
        body: str = "Closes #555",
        pr_args: list[str] | None = None,
        upstream: bool = True,
        base: str = "develop",
        cwd: Path | None = None,
    ) -> dict[str, Any]:
        sb = self.sb
        work = cwd or sb.root
        remote = remote_branch or local_branch
        sb.git("switch", "-q", "-c", local_branch, "develop", cwd=work)
        target = work / f"file-{local_branch.replace('/', '-')}.txt"
        target.write_text(f"content for {local_branch}\n", encoding="utf-8")
        sb.git("add", target.name, cwd=work)
        sb.git("commit", "-q", "-m", f"feat: add {local_branch} change", cwd=work)
        refspec = f"HEAD:refs/heads/{remote}" if local_branch == remote else f"{local_branch}:refs/heads/{remote}"
        push_args = ["push", "-q", "-u", "origin", refspec] if upstream else ["push", "-q", "origin", refspec]
        sb.git(*push_args, cwd=work)
        head = sb.git("rev-parse", "HEAD", cwd=work)
        args = ["--base", base, "--title", f"feat: {local_branch}", "--body", body]
        if draft:
            args.append("--draft")
        if local_branch != remote:
            args.extend(["--head", remote])
        if pr_args:
            args.extend(pr_args)
        proc = self.run_gh_pr_create(args, cwd=work)
        assert proc.returncode == 0, f"fake gh pr create failed: {proc.stderr}"
        url = proc.stdout.strip().splitlines()[-1]
        number = int(url.rstrip("/").rsplit("/", 1)[1])
        return {
            "url": url,
            "number": number,
            "head": head,
            "head_branch": remote,
            "local_branch": local_branch,
        }

    def ledger_comment(
        self,
        head: str,
        status: str,
        round_no: int,
        findings: list[dict] | None = None,
        author: str = "github-actions[bot]",
    ) -> dict[str, Any]:
        payload = {
            "version": 1,
            "round": round_no,
            "last_reviewed_head_sha": head,
            "status": status,
            "findings": findings or [],
        }
        token = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        body = (
            "<!-- claude-review-summary:v1 -->\n## AI Review Summary\n"
            f"<!-- claude-review-ledger:v1:{token} -->\n"
        )
        return {
            "id": 5000 + round_no,
            "author": author,
            "body": body,
            "created_at": "2026-12-30T01:00:00Z",
            "updated_at": "2026-12-30T01:00:00Z",
        }

    def seed_ledger_now(
        self, pr_number: int, head: str, status: str, round_no: int, findings: list[dict] | None = None
    ) -> None:
        doc = self.sb.read_doc()
        pr = doc["pulls"][str(pr_number)]
        pr["comments"] = [
            c for c in pr.get("comments", [])
            if not str(c.get("body", "")).startswith("<!-- claude-review-summary:v1 -->")
        ]
        pr.setdefault("comments", []).append(self.ledger_comment(head, status, round_no, findings))
        self.sb.write_doc(doc)

    def enable_label_workflow(self, enabled: bool = True, permission: str = "write") -> None:
        doc = self.sb.read_doc()
        doc["command_workflow"] = {"on_always_add_label": enabled}
        doc["viewer_permission"] = permission
        self.sb.write_doc(doc)

    def update_pr_fields(self, number: int, fields: dict[str, Any], remove: tuple[str, ...] = ()) -> None:
        doc = self.sb.read_doc()
        pr = doc["pulls"][str(number)]
        for key in remove:
            pr.pop(key, None)
        pr.update(fields)
        self.sb.write_doc(doc)

    def add_detached_worktree(self, dir_name: str) -> Path:
        wt = self.sb.root.parent / dir_name
        self.sb.git("worktree", "add", "-q", "--detach", str(wt), "develop")
        return wt


class PrReviewHookStaticContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))

    def test_posttooluse_adds_standalone_bash_async_rewake_entry_and_keeps_rule_entry_verbatim(self) -> None:
        post = self.config["hooks"]["PostToolUse"]
        self.assertEqual(2, len(post), f"expected Read|Edit|Write plus standalone Bash entry, got {post}")
        first = post[0]
        self.assertEqual("Read|Edit|Write", first["matcher"])
        self.assertEqual(
            [
                {
                    "type": "command",
                    "command": "python3",
                    "args": ["${CLAUDE_PLUGIN_ROOT}/hooks/posttooluse.py"],
                }
            ],
            first["hooks"],
        )
        self.assertNotIn("async", first["hooks"][0])
        self.assertNotIn("asyncRewake", first["hooks"][0])

        matches = [entry for entry in post if entry.get("matcher") == "Bash"]
        self.assertEqual(1, len(matches), "must have exactly one PostToolUse Bash matcher entry")
        entry = matches[0]
        self.assertEqual("Bash", entry["matcher"])
        hooks = entry["hooks"]
        self.assertEqual(1, len(hooks))
        command = hooks[0]
        self.assertEqual("command", command["type"])
        self.assertIs(True, command["asyncRewake"])
        self.assertNotIn("async", command)
        self.assertEqual(600, command["timeout"])
        rewake_message = command.get("rewakeMessage")
        self.assertIsInstance(rewake_message, str)
        self.assertTrue(rewake_message.strip())
        self.assertLessEqual(len(rewake_message), 200)
        self.assertTrue(command["args"])
        self.assertIn("prreview.py", command["args"][0])

    def test_no_stop_spin_or_sessionend_in_this_slice_and_hook_entry_is_thin_bootstrap(self) -> None:
        hooks = self.config["hooks"]
        self.assertNotIn("Stop", hooks)
        self.assertIn("SessionEnd", hooks)
        for entry in hooks["SessionEnd"]:
            self.assertNotEqual("Stop", entry.get("matcher"))
            for cmd in entry["hooks"]:
                self.assertEqual("command", cmd["type"])
                self.assertNotIn("asyncRewake", cmd)
                self.assertNotIn("async", cmd)
                self.assertIn("sessionend.py", " ".join(cmd.get("args", [])))
        self.assertTrue(HOOK_ENTRY.is_file(), "hooks/prreview.py must exist")
        source = HOOK_ENTRY.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(HOOK_ENTRY))
        defs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        self.assertEqual([], defs, "entry script must not define functions/classes; only bootstrap and call main()")
        self.assertIn("sys.path", source)
        self.assertIn("from adapters.prreview import main", source)


import ast


class AutoDetectPolicyModelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = AutoDetectPolicy()
        self.parser = ShellCommandParser()
        self.pr_parser = GhPrCreateParser(self.parser)

    def test_unique_pr_url_extraction_is_strict(self) -> None:
        url = "https://github.com/acme/demo/pull/42"
        self.assertEqual(url, self.pr_parser.extract_unique_pr_url(f"Creating PR...\n{url}\n"))
        self.assertEqual(url, self.pr_parser.extract_unique_pr_url(f"{url}\n{url}/\n"))
        self.assertIsNone(self.pr_parser.extract_unique_pr_url(f"{url}\nhttps://github.com/acme/demo/pull/43\n"))
        self.assertIsNone(self.pr_parser.extract_unique_pr_url("no url here"))
        self.assertIsNone(self.pr_parser.extract_unique_pr_url("https://github.com/acme/demo/pull/0"))
        self.assertIsNone(self.pr_parser.extract_unique_pr_url("https://gitlab.com/acme/demo/pull/42"))
        self.assertIsNone(self.pr_parser.extract_unique_pr_url(f"{url}/files\n"))

    def test_pr_create_invocation_handles_repo_base_env_cd_and_rejects_wrappers(self) -> None:
        base = Path("/repo/sub")
        c1 = self.pr_parser.parse_invocation_command("gh pr create --title x --base develop", base)
        self.assertIsNotNone(c1)
        assert c1 is not None
        self.assertIsNone(c1.repo_option)
        self.assertEqual("develop", c1.base_option)

        c2 = self.pr_parser.parse_invocation_command(
            "FOO=1 env BAR=2 gh -R acme/demo pr create -B develop --head feature/x", base
        )
        self.assertIsNotNone(c2)
        assert c2 is not None
        self.assertEqual("acme/demo", c2.repo_option)
        self.assertEqual("develop", c2.base_option)
        self.assertEqual("feature/x", c2.head_option)

        c3 = self.pr_parser.parse_invocation_command(
            f"cd {base}/child && /usr/local/bin/gh --repo=acme/demo pr create --base=main -R acme/demo", base
        )
        self.assertIsNotNone(c3)
        assert c3 is not None
        self.assertEqual(str((base / "child").resolve()), c3.cwd)
        self.assertEqual("main", c3.base_option)
        self.assertEqual("acme/demo", c3.repo_option)

        for cmd in (
            'echo "gh pr create"',
            "gh pr list",
            "gh api repos/acme/demo/pulls",
            "gh pr create --help",
            "bash -c 'gh pr create'",
            "my-gh pr create",
            "gh() { :; }; gh pr create",
            "alias gh='gh'; gh pr create",
            "# gh pr create --title commented\ngh pr list",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.pr_parser.parse_invocation_command(cmd, base))

    def test_registration_target_consumes_structured_facts_not_strings(self) -> None:
        base_query = AutoRegisterQuery(
            session_id="s1",
            start=Path("/repo"),
            pr_url="https://github.com/acme/demo/pull/42",
            pr_repo="acme/demo",
            pr_number=42,
        )
        self.assertEqual(("acme/demo", 42), self.policy.registration_target(base_query))

        given_ok = AutoRegisterQuery(
            session_id="s1",
            start=Path("/repo"),
            pr_url="https://github.com/acme/demo/pull/42",
            pr_repo="acme/demo",
            pr_number=42,
            option_repo_slug="ACME/demo",
            option_repo_given=True,
        )
        self.assertEqual(("acme/demo", 42), self.policy.registration_target(given_ok))

        mismatch = AutoRegisterQuery(
            session_id="s1",
            start=Path("/repo"),
            pr_url="https://github.com/acme/demo/pull/42",
            pr_repo="acme/demo",
            pr_number=42,
            option_repo_slug="other/repo",
            option_repo_given=True,
        )
        self.assertIsNone(self.policy.registration_target(mismatch))

        invalid_option = AutoRegisterQuery(
            session_id="s1",
            start=Path("/repo"),
            pr_url="https://github.com/acme/demo/pull/42",
            pr_repo="acme/demo",
            pr_number=42,
            option_repo_slug=None,
            option_repo_given=True,
        )
        self.assertIsNone(self.policy.registration_target(invalid_option))

    def test_comment_stripper_and_override_guard(self) -> None:
        stripped = self.parser.strip_shell_comments("echo '# literal'; # gh pr create --body ';'\ngh pr create")
        self.assertNotIn("# gh pr create --body", stripped)
        self.assertIn("# literal", stripped)
        self.assertIn("\ngh pr create", stripped)
        self.assertTrue(self.parser.has_shell_gh_override("gh() { :; }; gh pr create"))
        self.assertTrue(self.parser.has_shell_gh_override("function gh() { :; }"))
        self.assertTrue(self.parser.has_shell_gh_override("alias gh='foo'"))
        self.assertFalse(self.parser.has_shell_gh_override("gh pr create --title 'function gh'"))


class PrReviewHookNonCandidateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = PrReviewHookSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def assert_silent_noop(self, payload_or_raw: dict[str, Any] | str) -> None:
        sb = self.h.sb
        before_tree = sb.data_tree()
        before_settings = self.h.settings_sha256()
        sb.clear_log()
        proc = self.h.run_hook_entry(payload_or_raw)
        self.assertEqual(0, proc.returncode, f"stdout={proc.stdout} stderr={proc.stderr}")
        self.assertEqual("", proc.stdout, "non-candidates must be silent on stdout")
        self.assertEqual("", proc.stderr, "non-candidates must be silent on stderr")
        self.assertEqual([], sb.gh_write_calls(), f"unexpected gh writes: {sb.gh_write_calls()}")
        self.assertEqual([], sb.gh_log(), f"non-candidates must not even call gh: {sb.gh_log()}")
        self.assertEqual(before_tree, sb.data_tree(), "non-candidates must write no state files")
        self.assertEqual(before_settings, self.h.settings_sha256(), "settings.json hash must not change")
        self.assertEqual((), tuple(sb.snapshot().loops), "non-candidates must persist no loop records")
        self.assertEqual({}, dict(sb.snapshot().session_owners), "non-candidates must persist no slot mapping")

    def test_unrelated_and_indirect_shell_commands_exit_0_silently(self) -> None:
        url = "https://github.com/acme/demo/pull/31"
        for idx, command in enumerate([
            "git status",
            'echo "gh pr create --base develop"',
            f'echo gh pr create; echo {url}',
            f"# comment with separator; gh pr create --title x\nprintf '%s\\n' {url}",
            f"true && # gh pr create\nprintf '%s\\n' {url}",
            "gh() { echo https://github.com/acme/demo/pull/31; }; gh pr create --base develop",
            "function gh { echo hi; }; gh pr create",
            "alias gh='gh pr create'; gh pr create",
            "bash -c 'gh pr create --base develop'",
            "./create-pr-wrapper.sh --title x",
            "gh api repos/acme/demo/pulls -f title=x",
            f"printf '%s\\n' '{url}; gh pr create'",
        ]):
            with self.subTest(command=command):
                pr = self.h.sb.create_pr(300 + idx)
                stdout = f"{pr['url']}\n" if ("printf" in command or "function" in command or "alias" in command or "gh()" in command) else url + "\n"
                payload = self.h.make_payload(command, stdout=stdout, tool_use_id=f"toolu-neg-{idx}")
                self.assert_silent_noop(payload)

    def test_mcp_or_non_bash_tool_name_nonzero_exit_bad_stdin_and_missing_url_exit_0(self) -> None:
        url = "https://github.com/acme/demo/pull/61"
        payloads: list[dict[str, Any] | str] = [
            self.h.make_payload("gh pr create", stdout=url, tool_name="mcp__github__create_pull_request"),
            self.h.make_payload("gh pr create", stdout=url, exit_code=1),
            self.h.make_payload("gh pr create", stdout=url, exit_code=2, response_key="exit_code"),
            "not json at all",
            "[1, 2, 3]",
            "",
            json.dumps({"tool_input": {"command": "gh pr create"}, "tool_response": {"stdout": url, "exitCode": 0}}),
            self.h.make_payload("gh pr create", stdout=""),
            self.h.make_payload("gh pr create", stdout="https://github.com/acme/demo/pull/61\nhttps://github.com/acme/demo/pull/62\n"),
            self.h.make_payload("gh pr create", stdout="https://github.com/acme/demo/pull/62abc"),
        ]
        for idx, payload in enumerate(payloads):
            with self.subTest(idx=idx):
                self.assert_silent_noop(payload)

    def test_missing_session_id_and_non_pr_url_exit_0_silently(self) -> None:
        self.h.sb.create_pr(63)
        payload = self.h.make_payload("gh pr create", stdout="https://github.com/acme/demo/pull/63", session_id="")
        self.assert_silent_noop(payload)
        payload2 = self.h.make_payload("gh pr create", stdout="https://github.com/acme/demo/pull/63/extra-not-pr")
        self.assert_silent_noop(payload2)


class PrReviewHookAutoDetectHappyPathTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = PrReviewHookSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_direct_gh_pr_create_registers_sends_always_once_and_wakes_on_open_important(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True, permission="write")
        info = self.h.create_pushed_pr("feature/issue-20-auto", pr_args=["-R", "acme/demo"])
        findings = [
            {"severity": "Important", "summary": "validate null token before signing", "path": "auth.py", "line": 12, "fingerprint": "imp-auth"},
            {"severity": "Nit", "summary": "rename local", "path": "auth.py"},
        ]
        self.h.seed_ledger_now(info["number"], info["head"], "active", 1, findings)
        sb.clear_log()
        settings_before = self.h.settings_sha256()
        payload = self.h.make_payload(
            "FOO=bar env X=1 gh pr create -R acme/demo --base develop",
            stdout=f"{info['url']}\n",
            session_id="sess-root-happy",
            agent_id="sub-agent-7",
            tool_use_id="toolu-happy-1",
            cwd=sb.root,
        )
        proc = self.h.run_hook_entry(payload)
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertEqual("", proc.stdout, "exit 2 wake must not emit stdout context")
        self.assertIn(info["url"], proc.stderr)
        self.assertIn(info["head"], proc.stderr)
        self.assertIn("round=1", proc.stderr)
        self.assertIn("validate null token before signing", proc.stderr)
        self.assertIn("review prepare", proc.stderr)

        loop = sb.loop_for("sess-root-happy", info["number"])
        self.assertIsNotNone(loop)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual("sub-agent-7", loop.agent_id)
        self.assertEqual(info["head"], loop.head_sha)
        self.assertEqual(1, loop.cursor_round)
        self.assertEqual(info["head"], loop.cursor_head_sha)
        self.assertIn("toolu-happy-1", loop.processed_tool_use_ids)
        self.assertTrue(loop.subscription_requested)
        owner = sb.snapshot().owner_loop("sess-root-happy")
        self.assertIsNotNone(owner)
        assert owner is not None
        self.assertEqual(info["number"], owner.pr_number)

        writes = sb.gh_write_calls()
        comments = [w for w in writes if w[:2] == ["pr", "comment"]]
        self.assertEqual(1, len(comments), f"always must be posted exactly once, writes={writes}")
        body_idx = comments[0].index("--body")
        self.assertEqual("@claude review always", comments[0][body_idx + 1])
        self.assertIn(LABEL, sb.labels_for(info["number"]))
        self.assertEqual(settings_before, self.h.settings_sha256())
        self.assertEqual("", sb.git("status", "--porcelain"))
        self.assertFalse(any("view" == w[1] and False for w in []))

        view_calls = [e["args"] for e in sb.gh_log() if e["args"][:2] == ["pr", "view"]]
        self.assertTrue(any("--repo" in args and "acme/demo" in args for args in view_calls))

        sb.clear_log()
        state_before = (sb.data_dir / "review-loops.json").read_bytes()
        replay = self.h.run_hook_entry(payload)
        self.assertEqual(0, replay.returncode)
        self.assertEqual("", replay.stdout)
        self.assertEqual("", replay.stderr)
        self.assertEqual([], sb.gh_log(), "tool_use_id replay must not even query gh")
        self.assertEqual(state_before, (sb.data_dir / "review-loops.json").read_bytes())

        replay2 = self.h.run_hook_entry({**payload, "tool_use_id": "toolu-happy-different"})
        self.assertEqual(0, replay2.returncode)
        self.assertEqual("", replay2.stderr)
        self.assertEqual([], [w for w in sb.gh_write_calls() if w[:2] == ["pr", "comment"]])

    def test_label_fallback_adds_label_when_issue_comment_workflow_not_running_zero_real_sleep(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=False, permission="maintain")
        info = self.h.create_pushed_pr("feature/issue-20-label-fallback", pr_args=["--repo=acme/demo"])
        self.h.seed_ledger_now(
            info["number"], info["head"], "active", 1,
            [{"severity": "Important", "summary": "guard division by zero", "path": "calc.py", "line": 3}],
        )
        sb.clear_log()
        t0 = time.monotonic()
        proc, info_clock = self.h.run_hook_fake_clock(
            self.h.make_payload(
                "cd . && gh pr create --repo=acme/demo --base develop",
                stdout=info["url"] + "\n",
                session_id="sess-label-fallback",
                tool_use_id="toolu-lf-1",
            ),
            plan={},
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertLess(elapsed, 15.0, "must use fake clock/sleeper rather than real 15s label observation sleep")
        self.assertTrue(info_clock["slept"], "label observation window must have advanced via Sleeper port")
        self.assertIn("guard division by zero", proc.stderr)
        writes = sb.gh_write_calls()
        comments = [w for w in writes if w[:2] == ["pr", "comment"]]
        self.assertEqual(1, len(comments))
        label_posts = [w for w in writes if w[0] == "api" and "-X" in w and "labels" in " ".join(w)]
        self.assertTrue(label_posts, f"expected direct label fallback write, got {writes}")
        self.assertIn(LABEL, sb.labels_for(info["number"]))

    def test_cd_env_and_converged_ledger_marks_converged_and_releases_slot(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-conv", pr_args=[])
        self.h.seed_ledger_now(info["number"], info["head"], "converged", 2, [])
        sb.clear_log()
        subdir = sb.root / "sub"
        subdir.mkdir(exist_ok=True)
        command = f"cd {subdir} && env A=1 gh --repo acme/demo pr create --base develop"
        proc = self.h.run_hook_entry(
            self.h.make_payload(command, stdout=info["url"], session_id="sess-conv", tool_use_id="toolu-conv-1")
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("converged", proc.stderr)
        self.assertIn(info["head"], proc.stderr)
        loop = sb.loop_for("sess-conv", info["number"])
        assert loop is not None
        self.assertEqual(LoopStatus.CONVERGED, loop.status)
        self.assertEqual("", loop.lease_id)
        self.assertIsNone(sb.snapshot().owner_loop("sess-conv"), "converged terminal loop releases session active slot")

    def test_rule_injection_dedup_file_untouched_by_pr_review_hook(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        py_file = sb.root / "sample.py"
        py_file.write_text("VALUE = 1\n", encoding="utf-8")
        rule_payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "session_id": "sess-rule-dedup",
            "cwd": str(sb.root),
            "tool_input": {"file_path": str(py_file)},
        }
        subprocess.run(
            [sys.executable, str(RULE_POSTTOOLUSE_ENTRY)],
            input=json.dumps(rule_payload), cwd=str(sb.root), env=dict(sb.env),
            capture_output=True, text=True, check=True, timeout=20,
        )
        ledger_file = sb.data_dir / "python-injection.json"
        self.assertTrue(ledger_file.is_file())
        ledger_before = ledger_file.read_bytes()

        info = self.h.create_pushed_pr("feature/issue-20-rule-untouched")
        self.h.seed_ledger_now(info["number"], info["head"], "converged", 1, [])
        proc = self.h.run_hook_entry(self.h.make_payload("gh pr create", stdout=info["url"]))
        self.assertEqual(2, proc.returncode)
        self.assertEqual(ledger_before, ledger_file.read_bytes(), "python.md (session_id, agent_id) ledger must be untouched")


class FailingRegisterUseCase:
    """Test double simulating an unexpected internal exception in execute."""

    def __init__(self, inner: AutoRegisterReviewLoop) -> None:
        self.inner = inner

    def execute(self, query: Any) -> Any:
        raise RuntimeError("simulated internal boom token=ghp_supersecretvalue")

    def pause_for_safety(self, session_id: str) -> None:
        self.inner.pause_for_safety(session_id)


class PrReviewHookBranchesAndOwnershipTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = PrReviewHookSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_subagents_share_root_slot_and_second_pr_does_not_preempt(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        first = self.h.create_pushed_pr("feature/issue-20-sub-a")
        self.h.seed_ledger_now(
            first["number"], first["head"], "active", 1,
            [{"severity": "Important", "summary": "fix first PR issue", "path": "a.py", "line": 5}],
        )
        sb.clear_log()
        proc1 = self.h.run_hook_entry(
            self.h.make_payload(
                "gh pr create", stdout=first["url"], session_id="sess-shared-root",
                agent_id="agent-a", tool_use_id="toolu-sub-a",
            )
        )
        self.assertEqual(2, proc1.returncode, proc1.stderr)
        loop1 = sb.loop_for("sess-shared-root", first["number"])
        assert loop1 is not None
        self.assertEqual("agent-a", loop1.agent_id)
        owner_worktree_before = loop1.worktree

        wt2 = self.h.add_detached_worktree("wt-second")
        second = self.h.create_pushed_pr("feature/issue-20-sub-b", cwd=wt2)
        sb.clear_log()
        settings_before = self.h.settings_sha256()
        proc2 = self.h.run_hook_entry(
            self.h.make_payload(
                f"cd {wt2} && gh pr create", stdout=second["url"], session_id="sess-shared-root",
                agent_id="agent-b", tool_use_id="toolu-sub-b", cwd=wt2,
            )
        )
        self.assertEqual(0, proc2.returncode, f"stdout={proc2.stdout} stderr={proc2.stderr}")
        self.assertEqual("", proc2.stderr)
        self.assertTrue(proc2.stdout.strip(), "slot-occupied must emit non-blocking notice on stdout")
        self.assertIn(first["url"], proc2.stdout)
        self.assertIn(str(first["number"]), proc2.stdout)
        self.assertIn("attach", proc2.stdout)
        decoded = json.loads(proc2.stdout)
        self.assertIn("hookSpecificOutput", decoded)

        self.assertEqual([], sb.gh_log(), "non-preempted second PR must not even query gh")
        self.assertIsNone(sb.loop_for("sess-shared-root", second["number"]))
        self.assertEqual(settings_before, self.h.settings_sha256())
        snap = sb.snapshot()
        occupying = [l for l in snap.loops if l.session_id == "sess-shared-root" and l.occupies_slot]
        self.assertEqual(1, len(occupying), "at most one occupying loop per root session")
        owner = snap.owner_loop("sess-shared-root")
        assert owner is not None
        self.assertEqual(first["number"], owner.pr_number)
        self.assertEqual(owner_worktree_before, owner.worktree, "worktree ownership must not change")
        self.assertEqual(sb.root.resolve(), Path(owner.worktree).resolve())
        self.assertEqual("agent-a", owner.agent_id)

    def test_paused_existing_loop_also_blocks_auto_detect_second_pr(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        first = self.h.create_pushed_pr("feature/issue-20-paused-owner")
        self.h.seed_ledger_now(first["number"], first["head"], "converged", 1, [])
        proc1 = self.h.run_hook_entry(
            self.h.make_payload("gh pr create", stdout=first["url"], session_id="sess-paused-slot", tool_use_id="toolu-p1")
        )
        self.assertEqual(2, proc1.returncode)
        loop1 = sb.loop_for("sess-paused-slot", first["number"])
        assert loop1 is not None
        # converged released slot; verify with a genuinely paused non-terminal loop instead
        loop1.status = LoopStatus.WATCHING
        loop1.pause(PauseReason.HUMAN_REVIEW, 10_500.0)
        sb.store().save_loop(loop1)
        self.assertTrue(sb.snapshot().owner_loop("sess-paused-slot"))

        wt2 = self.h.add_detached_worktree("wt-paused-second")
        second = self.h.create_pushed_pr("feature/issue-20-paused-second", cwd=wt2)
        sb.clear_log()
        proc2 = self.h.run_hook_entry(
            self.h.make_payload("gh pr create", stdout=second["url"], session_id="sess-paused-slot", tool_use_id="toolu-p2")
        )
        self.assertEqual(0, proc2.returncode)
        self.assertIn("attach", proc2.stdout)
        self.assertEqual("", proc2.stderr)
        self.assertEqual([], sb.gh_write_calls())
        refreshed = sb.loop_for("sess-paused-slot", first["number"])
        assert refreshed is not None
        self.assertEqual(LoopStatus.PAUSED, refreshed.status)

    def test_draft_pr_registers_pending_without_subscription_label_or_waiter(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-draft", draft=True)
        sb.clear_log()
        before_settings = self.h.settings_sha256()
        proc = self.h.run_hook_entry(
            self.h.make_payload("gh pr create --draft", stdout=info["url"], session_id="sess-draft", tool_use_id="toolu-draft")
        )
        self.assertEqual(0, proc.returncode, f"stdout={proc.stdout} stderr={proc.stderr}")
        self.assertEqual("", proc.stderr)
        self.assertEqual("", proc.stdout)
        loop = sb.loop_for("sess-draft", info["number"])
        self.assertIsNotNone(loop)
        assert loop is not None
        self.assertEqual(LoopStatus.PENDING, loop.status)
        self.assertFalse(loop.subscription_requested)
        self.assertEqual("", loop.lease_id)
        self.assertIn("toolu-draft", loop.processed_tool_use_ids)
        self.assertEqual([], sb.gh_write_calls(), "draft registration must not write comments or labels")
        self.assertNotIn(LABEL, sb.labels_for(info["number"]))
        self.assertEqual(before_settings, self.h.settings_sha256())

    def test_fork_and_cross_repo_prs_rejected_with_explanation_and_zero_writes(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-fork")
        for idx, fields in enumerate([
            {"isCrossRepository": True, "headRepositoryNameWithOwner": "forker/demo", "headRepositoryOwner": {"login": "forker"}, "headRepository": {"name": "demo", "nameWithOwner": "forker/demo"}},
            {"headRepositoryOwner": {"login": "forker"}, "headRepository": {"name": "demo", "nameWithOwner": "forker/demo"}},
        ]):
            with self.subTest(case=idx):
                remove = ("headRepositoryNameWithOwner",) if idx == 1 else ()
                self.h.update_pr_fields(info["number"], fields, remove=remove)
                sb.clear_log()
                proc = self.h.run_hook_entry(
                    self.h.make_payload("gh pr create", stdout=info["url"], tool_use_id=f"toolu-fork-{idx}")
                )
                self.assertEqual(0, proc.returncode)
                self.assertEqual("", proc.stderr)
                self.assertIn("fork", proc.stdout.lower() + proc.stdout)
                self.assertEqual([], sb.gh_write_calls())
                self.assertIsNone(sb.loop_for("sess-root", info["number"]))
                self.assertEqual((), tuple(sb.snapshot().loops))

        cross_url = "https://github.com/other/repo/pull/999"
        sb.clear_log()
        proc3 = self.h.run_hook_entry(self.h.make_payload("gh pr create -R other/repo", stdout=cross_url))
        self.assertEqual(0, proc3.returncode)
        self.assertEqual("", proc3.stderr)
        self.assertEqual([], sb.gh_write_calls())
        self.assertEqual((), tuple(sb.snapshot().loops))

    def test_init_branch_and_init_html_marker_excluded_silently(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        by_branch = self.h.create_pushed_pr("feature/issue-888-init")
        by_marker = self.h.create_pushed_pr(
            "feature/issue-889-normal", body="Closes #1\n<!-- sagittarius-init -->\n"
        )
        for idx, info in enumerate((by_branch, by_marker)):
            with self.subTest(case=idx):
                sb.clear_log()
                proc = self.h.run_hook_entry(
                    self.h.make_payload("gh pr create", stdout=info["url"], tool_use_id=f"toolu-init-{idx}")
                )
                self.assertEqual(0, proc.returncode)
                self.assertEqual("", proc.stdout)
                self.assertEqual("", proc.stderr)
                self.assertEqual([], sb.gh_write_calls())
                self.assertEqual((), tuple(sb.snapshot().loops))

    def test_secret_disabled_marker_short_circuits_with_zero_state_and_remote_writes(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-secret-disabled")
        FileSecretGateStore(sb.data_dir).set_secret_disabled("acme/demo", True)
        before_tree = sb.data_tree()
        before_settings = self.h.settings_sha256()
        sb.clear_log()

        for runner in ("entry", "fake-clock"):
            with self.subTest(runner=runner):
                payload = self.h.make_payload("gh pr create", stdout=info["url"], tool_use_id=f"toolu-sec-{runner}")
                proc = self.h.run_hook_entry(payload) if runner == "entry" else self.h.run_hook_fake_clock(payload, {})[0]
                self.assertEqual(0, proc.returncode)
                self.assertEqual("", proc.stderr)
                self.assertIn("init", proc.stdout)
                self.assertEqual([], sb.gh_log(), "secret-disabled must short-circuit before gh calls")
                self.assertEqual(before_tree, sb.data_tree(), "secret-disabled must write zero subscription/loop state")
                self.assertEqual(before_settings, self.h.settings_sha256())

    def test_cross_check_head_url_state_base_and_branch_mismatches_not_registered(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)

        # 1. local HEAD diverges from remote headRefOid (unpushed local commit)
        a = self.h.create_pushed_pr("feature/issue-20-head-mismatch")
        (sb.root / "unpushed.txt").write_text("local only\n", encoding="utf-8")
        sb.git("add", "unpushed.txt")
        sb.git("commit", "-q", "-m", "feat: unpushed local commit")
        sb.clear_log()
        p1 = self.h.run_hook_entry(self.h.make_payload("gh pr create", stdout=a["url"]))
        self.assertEqual(0, p1.returncode)
        self.assertEqual("", p1.stderr)
        self.assertEqual([], sb.gh_write_calls())
        self.assertIsNone(sb.loop_for("sess-root", a["number"]))

        # 2. base flag mismatch and closed state and mismatched URL/number in FakeGh response
        b = self.h.create_pushed_pr("feature/issue-20-base-mismatch", base="develop")
        p2 = self.h.run_hook_entry(
            self.h.make_payload("gh pr create --base main", stdout=b["url"], tool_use_id="toolu-base-mm")
        )
        self.assertEqual(0, p2.returncode)
        self.assertIsNone(sb.loop_for("sess-root", b["number"]))

        self.h.update_pr_fields(b["number"], {"state": "CLOSED"})
        p3 = self.h.run_hook_entry(
            self.h.make_payload("gh pr create", stdout=b["url"], tool_use_id="toolu-closed")
        )
        self.assertEqual(0, p3.returncode)
        self.assertIsNone(sb.loop_for("sess-root", b["number"]))

        self.h.update_pr_fields(b["number"], {"state": "OPEN", "url": f"{b['url']}99"})
        p4 = self.h.run_hook_entry(
            self.h.make_payload("gh pr create", stdout=b["url"], tool_use_id="toolu-url-mm")
        )
        self.assertEqual(0, p4.returncode)
        self.assertIsNone(sb.loop_for("sess-root", b["number"]))
        self.assertEqual((), tuple(sb.snapshot().loops))

    def test_worktree_local_branch_requires_verified_upstream_mapping(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        wt_ok = self.h.add_detached_worktree("wt-upstream-ok")
        ok_info = self.h.create_pushed_pr(
            "worktree-agent-mapok", remote_branch="feature/issue-20-map-ok", cwd=wt_ok, upstream=True
        )
        self.h.seed_ledger_now(ok_info["number"], ok_info["head"], "converged", 1, [])
        sb.clear_log()
        proc_ok = self.h.run_hook_entry(
            self.h.make_payload(
                f"cd {wt_ok} && gh pr create --base develop --head feature/issue-20-map-ok",
                stdout=ok_info["url"], session_id="sess-wt-map", tool_use_id="toolu-wt-ok", cwd=wt_ok,
            )
        )
        self.assertEqual(2, proc_ok.returncode, f"stdout={proc_ok.stdout}\nstderr={proc_ok.stderr}")
        loop = sb.loop_for("sess-wt-map", ok_info["number"])
        assert loop is not None
        self.assertEqual("worktree-agent-mapok", loop.local_branch)
        self.assertEqual("feature/issue-20-map-ok", loop.head_branch)
        self.assertEqual(wt_ok.resolve(), Path(loop.worktree).resolve())

        # Unverified worktree-* without upstream push mapping must not be guessed by name alone
        wt_bad = self.h.add_detached_worktree("wt-upstream-missing")
        bad_info = self.h.create_pushed_pr(
            "worktree-agent-mapbad", remote_branch="feature/issue-20-map-bad", cwd=wt_bad, upstream=False
        )
        proc_bad = self.h.run_hook_entry(
            self.h.make_payload(
                f"cd {wt_bad} && gh pr create --base develop --head feature/issue-20-map-bad",
                stdout=bad_info["url"], session_id="sess-wt-map-bad", tool_use_id="toolu-wt-bad", cwd=wt_bad,
            )
        )
        self.assertEqual(0, proc_bad.returncode)
        self.assertEqual("", proc_bad.stderr)
        self.assertIsNone(sb.loop_for("sess-wt-map-bad", bad_info["number"]))
        self.assertNotIn(
            ["pr", "comment"], [w[:2] for w in sb.gh_write_calls() if w[:2] == ["pr", "comment"] and w[2] == str(bad_info["number"])]
        )

    def test_command_permission_denied_pauses_and_wakes_exit_2_once_then_exit_0(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=False, permission="read")
        info = self.h.create_pushed_pr("feature/issue-20-perm-denied")
        sb.clear_log()
        payload = self.h.make_payload("gh pr create", stdout=info["url"], session_id="sess-perm", tool_use_id="toolu-perm-1")
        proc = self.h.run_hook_entry(payload)
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertEqual("", proc.stdout)
        self.assertIn("command-permission-denied", proc.stderr)
        self.assertIn("write/maintain/admin", proc.stderr)
        self.assertIn(info["head"], proc.stderr)
        loop = sb.loop_for("sess-perm", info["number"])
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.COMMAND_PERMISSION_DENIED, loop.pause_reason)
        self.assertEqual(PauseReason.COMMAND_PERMISSION_DENIED.value, loop.notified_pause_reason)
        self.assertEqual([], sb.gh_write_calls(), "read-only role must not even attempt comment post")

        # Second distinct hook callback (different tool_use_id) must not re-notify or re-write
        sb.clear_log()
        proc2 = self.h.run_hook_entry({**payload, "tool_use_id": "toolu-perm-2"})
        self.assertEqual(0, proc2.returncode)
        self.assertEqual("", proc2.stdout)
        self.assertEqual("", proc2.stderr)
        self.assertEqual([], sb.gh_write_calls())

        # CLI review wait on the paused loop must also exit 0 silently
        wait_rc, wait_out, wait_err = sb.run_cli("wait", [str(info["number"]), "--root", str(sb.root), "--session-id", "sess-perm"])
        self.assertEqual(0, wait_rc)
        self.assertEqual("", wait_out)
        self.assertEqual("", wait_err)

    def test_comment_403_permission_denied_pauses_command_permission_denied(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=False, permission="write")
        doc = sb.read_doc()
        doc["comment_write_403"] = True
        sb.write_doc(doc)
        info = self.h.create_pushed_pr("feature/issue-20-comment-403")
        sb.clear_log()
        proc = self.h.run_hook_entry(
            self.h.make_payload("gh pr create", stdout=info["url"], session_id="sess-403", tool_use_id="toolu-403")
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("command-permission-denied", proc.stderr)
        loop = sb.loop_for("sess-403", info["number"])
        assert loop is not None
        self.assertEqual(PauseReason.COMMAND_PERMISSION_DENIED, loop.pause_reason)

    def test_corrupted_state_file_not_overwritten_and_internal_exception_pauses_owned_loop(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-corrupt")
        state_path = sb.data_dir / "review-loops.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text("{corrupted-not-json", encoding="utf-8")
        sb.clear_log()
        proc = self.h.run_hook_entry(self.h.make_payload("gh pr create", stdout=info["url"]))
        self.assertEqual(0, proc.returncode)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual([], sb.gh_write_calls())
        self.assertEqual("{corrupted-not-json", state_path.read_text(encoding="utf-8"), "corrupted state must never be blindly overwritten")

        # Internal exception path after a loop is held -> pause for safety, exit 0, no traceback/secret
        state_path.unlink()
        clock = FakeClock()
        sleeper = RecordingSleeper(clock)
        store = FileLoopStateStore(sb.data_dir)
        locks = FileWaitLockStore(sb.data_dir)
        runner = SubprocessRunner()
        github = GhReviewGateway(runner, cwd=sb.root)
        git = LocalReviewGit(runner)
        assets = CiReviewAssets()
        policy = AutoDetectPolicy()
        codec = LedgerMarkerCodec()
        inner = AutoRegisterReviewLoop(
            store=store,
            github=github,
            git=git,
            secret_gate=FileSecretGateStore(sb.data_dir),
            assets=assets,
            clock=clock,
            sleeper=sleeper,
            subscription=EnsureReviewSubscription(store, github, clock, sleeper, policy.attach_rules),
            waiter=WaitReviewLoop(
                store=store,
                github=github,
                git=git,
                clock=clock,
                sleeper=sleeper,
                locks=locks,
                policy=policy.wait_policy,
                codec=codec,
                assets=assets,
            ),
            codec=codec,
            policy=policy,
        )
        pr_model = ReviewPr(
            number=777, url="https://github.com/acme/demo/pull/777", repo="acme/demo", state="OPEN",
            is_draft=False, head_branch="feature/issue-20-held", base_branch="develop", head_sha="abc123",
        )
        owned = ReviewLoop.for_attach("sess-held", "acme/demo", str(sb.root), pr_model, "feature/issue-20-held", clock.now())
        owned.start_watching(clock.now())
        store.save_loop(owned)

        hook = PrCreateReviewHook(FailingRegisterUseCase(inner), AutoDetectPolicy())
        payload = self.h.make_payload("gh pr create", stdout="https://github.com/acme/demo/pull/778", session_id="sess-held")
        result = hook.run(json.dumps(payload))
        self.assertEqual(0, result.exit_code)
        self.assertEqual("", result.stdout)
        self.assertEqual("", result.stderr)
        fresh = sb.loop_for("sess-held", 777)
        assert fresh is not None
        self.assertEqual(LoopStatus.PAUSED, fresh.status)
        self.assertEqual(PauseReason.INTERNAL_ERROR, fresh.pause_reason)


class PrReviewHookBoundedWaitContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = PrReviewHookSandbox(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_polling_backoff_10_20_30_then_new_important_ledger_wakes_exit_2(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-backoff")
        sb.clear_log()
        findings = [{"severity": "Important", "summary": "late arriving important finding", "path": "late.py", "line": 9}]
        comment = self.h.ledger_comment(info["head"], "active", 1, findings)
        plan = {"on_sleep": [{"sleep_index": 3, "pr_number": info["number"], "ledger_comment": comment}]}
        t0 = time.monotonic()
        proc, clock_info = self.h.run_hook_fake_clock(
            self.h.make_payload(
                "gh pr create", stdout=info["url"], session_id="sess-backoff", tool_use_id="toolu-backoff-1"
            ),
            plan=plan,
            clock_start=50_000.0,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertLess(elapsed, 15.0, "fake-clock backoff test must not really sleep 60s")
        self.assertEqual([10.0, 20.0, 30.0], clock_info["slept"])
        self.assertAlmostEqual(50_060.0, clock_info["now"])
        self.assertIn("late arriving important finding", proc.stderr)
        self.assertIn(info["head"], proc.stderr)
        loop = sb.loop_for("sess-backoff", info["number"])
        assert loop is not None
        self.assertEqual(1, loop.cursor_round)
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        comment_writes = [w for w in sb.gh_write_calls() if w[:2] == ["pr", "comment"]]
        self.assertEqual(1, len(comment_writes), "no extra comments during bounded wait")
        self.assertEqual("@claude review always", comment_writes[0][comment_writes[0].index("--body") + 1])

    def test_segment_540s_rewait_wake_exact_command_and_stale_generation_noop(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-rewait")
        sb.clear_log()
        proc, clock_info = self.h.run_hook_fake_clock(
            self.h.make_payload("gh pr create", stdout=info["url"], session_id="sess-rewait", tool_use_id="toolu-rw-1"),
            plan={},
            clock_start=20_000.0,
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertEqual("", proc.stdout)
        self.assertAlmostEqual(540.0, sum(clock_info["slept"]), places=6)
        self.assertAlmostEqual(20_540.0, clock_info["now"])

        match = re.search(r"--wait-generation\s+(\d+)", proc.stderr)
        self.assertIsNotNone(match, f"rewait stderr must contain --wait-generation: {proc.stderr}")
        assert match is not None
        gen = int(match.group(1))
        self.assertIn("review wait", proc.stderr)
        self.assertIn(str(info["number"]), proc.stderr)
        self.assertIn("--session-id", proc.stderr)
        loop = sb.loop_for("sess-rewait", info["number"])
        assert loop is not None
        self.assertEqual("", loop.lease_id)
        self.assertEqual(gen, loop.lease_generation)
        self.assertEqual(LoopStatus.WATCHING, loop.status)

        cmd_line = next(line.strip() for line in proc.stderr.splitlines() if "cli.py" in line and " review wait " in line)
        expanded = cmd_line.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN_ROOT))
        tokens = shlex.split(expanded)
        review_idx = tokens.index("review")
        cli_args = tokens[review_idx:]

        # Stale generation must exit 0 no-op with empty stdout/stderr
        stale_args = list(cli_args)
        stale_args[stale_args.index("--wait-generation") + 1] = str(gen - 1)
        stale = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "cli.py"), *stale_args],
            cwd=str(sb.root), env=dict(sb.env), capture_output=True, text=True, check=False, timeout=20,
        )
        self.assertEqual(0, stale.returncode, stale.stderr)
        self.assertEqual("", stale.stdout)
        self.assertEqual("", stale.stderr)

        # Exact continuation command enters next segment; converged Ledger wakes exit 2 immediately
        self.h.seed_ledger_now(info["number"], info["head"], "converged", 1, [])
        cont = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "cli.py"), *cli_args],
            cwd=str(sb.root), env=dict(sb.env), capture_output=True, text=True, check=False, timeout=20,
        )
        self.assertEqual(2, cont.returncode, f"stdout={cont.stdout}\nstderr={cont.stderr}")
        self.assertIn("converged", cont.stderr)

    def test_cumulative_timeout_pauses_review_timeout_and_notifies_once(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-cum-timeout")
        sb.clear_log()
        plan = {"on_sleep": [{"sleep_index": 2, "set_loop_fields": {"wait_deadline_at": 30_120.0}}]}
        proc, clock_info = self.h.run_hook_fake_clock(
            self.h.make_payload("gh pr create", stdout=info["url"], session_id="sess-cum", tool_use_id="toolu-cum-1"),
            plan=plan,
            clock_start=30_000.0,
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("review-timeout", proc.stderr)
        self.assertAlmostEqual(30_120.0, clock_info["now"])
        loop = sb.loop_for("sess-cum", info["number"])
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.REVIEW_TIMEOUT, loop.pause_reason)
        self.assertEqual("", loop.lease_id)
        self.assertEqual(["@claude review always"], [
            w[w.index("--body") + 1] for w in sb.gh_write_calls() if w[:2] == ["pr", "comment"]
        ])

        # Subsequent wait entry exits 0 (paused + already notified); hook with new tool_use_id also exits 0
        rc_wait, _, err_wait = sb.run_cli("wait", [str(info["number"]), "--root", str(sb.root), "--session-id", "sess-cum"])
        self.assertEqual(0, rc_wait)
        self.assertEqual("", err_wait)
        again = self.h.run_hook_entry(
            self.h.make_payload("gh pr create", stdout=info["url"], session_id="sess-cum", tool_use_id="toolu-cum-2")
        )
        self.assertEqual(0, again.returncode)
        self.assertEqual("", again.stderr)

    def test_escalated_ledger_wakes_exit_2_once_and_tool_use_dedup_set_is_bounded(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-escalated")
        self.h.seed_ledger_now(info["number"], info["head"], "escalated", 3, [])
        sb.clear_log()
        proc = self.h.run_hook_entry(
            self.h.make_payload("gh pr create", stdout=info["url"], session_id="sess-esc", tool_use_id="toolu-esc-1")
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("escalated", proc.stderr.lower())
        loop = sb.loop_for("sess-esc", info["number"])
        assert loop is not None
        self.assertTrue(loop.is_terminal or loop.status == LoopStatus.PAUSED)
        self.assertEqual("", loop.lease_id)

        rc_wait, out_wait, err_wait = sb.run_cli("wait", [str(info["number"]), "--root", str(sb.root), "--session-id", "sess-esc"])
        self.assertEqual(0, rc_wait)
        self.assertEqual("", err_wait)
        del out_wait

    def test_processed_tool_use_ids_keeps_bounded_fifo_window(self) -> None:
        sb = self.h.sb
        pr_dict = sb.create_pr(4242, head_branch="feature/issue-20-bounded")
        loop = self.h.wait_harness.seed_loop(pr_dict, session_id="sess-bounded")
        for i in range(300):
            loop.record_tool_use(f"toolu-{i}")
        self.assertEqual(256, len(loop.processed_tool_use_ids))
        self.assertEqual("toolu-44", loop.processed_tool_use_ids[0])
        self.assertEqual("toolu-299", loop.processed_tool_use_ids[-1])
        self.assertFalse(loop.record_tool_use("toolu-299"))

    def test_payload_cwd_post_cd_and_pre_cd_both_resolve_worktree_without_double_cd(self) -> None:
        sb = self.h.sb
        self.h.enable_label_workflow(enabled=True)
        info = self.h.create_pushed_pr("feature/issue-20-cwd-cd")
        self.h.seed_ledger_now(info["number"], info["head"], "converged", 1, [])
        # Simulate Claude Code reporting post-cd session cwd (already inside subdir):
        # applying relative `cd sub` again would point to nonexistent sub/sub; fallback must not break.
        # And a nonexistent match.cwd must not cause false rejection when fallback_start cross-checks clean.
        subdir = sb.root / "sub" / "deep"
        subdir.mkdir(parents=True)
        proc = self.h.run_hook_entry(
            self.h.make_payload(
                f"cd {subdir} && gh pr create",
                stdout=info["url"],
                cwd=sb.root,
                session_id="sess-cwd-pre",
                tool_use_id="toolu-cwd-1",
            )
        )
        self.assertEqual(2, proc.returncode, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        loop = sb.loop_for("sess-cwd-pre", info["number"])
        assert loop is not None
        self.assertEqual(sb.root.resolve(), Path(loop.worktree).resolve())

        # Cross-repo option mismatch must still short-circuit
        proc_mm = self.h.run_hook_entry(
            self.h.make_payload(
                "gh pr create -R other/repo", stdout=info["url"], tool_use_id="toolu-opt-mm"
            )
        )
        self.assertEqual(0, proc_mm.returncode)
        self.assertEqual("", proc_mm.stderr)
        self.assertIsNone(sb.loop_for("sess-root", info["number"]))


if __name__ == "__main__":
    unittest.main()
