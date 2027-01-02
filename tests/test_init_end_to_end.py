from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from adapters.ci_assets import CiAssetCatalog
from adapters.config import GitFlowConfigLoader, PythonRulesLoader
from adapters.files import LocalFileStore
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.init_github import GhInitGateway
from adapters.init_guard import GitFlowGuard
from adapters.pretooluse import PreToolUseGate
from adapters.pr_lookup import GhPrLookup
from adapters.process import SubprocessRunner
from adapters.secret_gate import FileSecretGateStore
from adapters.workspace import GitWorkspace
from bootstrap.model import BootstrapError, InitOptions, InitStage, InitSummary, LifecycleRequest
from bootstrap.use_case import InitializeRepository
from gitflow.model import GitFlowRules
from pythonlint.repository import CommandResult, CommandRunner

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_8_FILES = {
    ".github/workflows/git-flow-lint.yml",
    ".github/workflows/issue-branch-lifecycle.yml",
    ".github/workflows/claude-review.yml",
    ".github/sagittarius/flowrules.py",
    ".github/sagittarius/gitflow.toml",
    ".github/sagittarius/lifecycle.py",
    ".github/sagittarius/lifecycle_core.py",
    ".github/sagittarius/pr_lint.py",
}


@dataclass(frozen=True)
class SandboxPaths:
    tmp: Path
    bare: Path
    root: Path
    bin_dir: Path
    cfg_dir: Path
    home_dir: Path
    data_dir: Path
    settings_path: Path
    state_path: Path
    log_path: Path


class E2ERepoSandbox:
    def __init__(self, tmp: Path, default_branch: str = "main") -> None:
        self.default_branch = default_branch
        self.paths = SandboxPaths(
            tmp=tmp,
            bare=tmp / "origin.git",
            root=tmp / "repo",
            bin_dir=tmp / "bin",
            cfg_dir=tmp / "claude-config",
            home_dir=tmp / "home",
            data_dir=tmp / "plugin-data",
            settings_path=tmp / "claude-config" / "settings.json",
            state_path=tmp / "gh-state.json",
            log_path=tmp / "gh-calls.jsonl",
        )
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        for p in (self.cfg_dir, self.home_dir, self.data_dir):
            p.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(
            json.dumps({"permissions": {"deny": ["EnterPlanMode"]}, "autoMode": {"soft_deny": ["sentinel"]}}),
            encoding="utf-8",
        )
        self.settings_hash_before = hashlib.sha256(self.settings_path.read_bytes()).hexdigest()

        self.state_path.write_text(
            json.dumps(self.default_state(default_branch)), encoding="utf-8"
        )

        gh_script = self.bin_dir / "gh"
        gh_script.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{PLUGIN_ROOT / "tests" / "fake_gh_script.py"}" "$@"\n',
            encoding="utf-8",
        )
        gh_script.chmod(0o755)

        self.git_at(tmp, "init", "--bare", "-b", default_branch, str(self.bare))
        self.git_at(tmp, "init", "-b", default_branch, str(self.root))
        self.git_at(self.root, "config", "user.name", "Test User")
        self.git_at(self.root, "config", "user.email", "test@example.com")
        self.git_at(self.root, "config", "commit.gpgsign", "false")
        self.git_at(self.root, "remote", "add", "origin", "https://github.com/acme/demo.git")
        self.git_at(self.root, "config", f"url.{self.bare}.insteadOf", "https://github.com/acme/demo.git")
        (self.root / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git_at(self.root, "add", "README.md")
        self.git_at(self.root, "commit", "-m", "feat: initial commit")
        self.git_at(self.root, "push", "-u", "origin", default_branch)
        self.git_at(self.root, "fetch", "origin")
        (tmp / "empty-gitconfig").write_text("", encoding="utf-8")

        self.env = dict(os.environ)
        self.env.update({
            "PATH": f"{self.bin_dir}{os.pathsep}{self.env.get('PATH', '')}",
            "FAKE_GH_STATE": str(self.state_path),
            "FAKE_GH_LOG": str(self.log_path),
            "FAKE_GH_BARE": str(self.bare),
            "CLAUDE_CONFIG_DIR": str(self.cfg_dir),
            "HOME": str(self.home_dir),
            "CLAUDE_PLUGIN_DATA": str(self.data_dir),
            "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT),
            "GIT_CONFIG_GLOBAL": str(tmp / "empty-gitconfig"),
        })

    @property
    def tmp(self) -> Path:
        return self.paths.tmp

    @property
    def bare(self) -> Path:
        return self.paths.bare

    @property
    def root(self) -> Path:
        return self.paths.root

    @property
    def bin_dir(self) -> Path:
        return self.paths.bin_dir

    @property
    def cfg_dir(self) -> Path:
        return self.paths.cfg_dir

    @property
    def home_dir(self) -> Path:
        return self.paths.home_dir

    @property
    def data_dir(self) -> Path:
        return self.paths.data_dir

    @property
    def settings_path(self) -> Path:
        return self.paths.settings_path

    @property
    def state_path(self) -> Path:
        return self.paths.state_path

    @property
    def log_path(self) -> Path:
        return self.paths.log_path

    def default_state(self, default_branch: str) -> dict:
        return {
            "repo": "acme/demo",
            "default_branch": default_branch,
            "delete_branch_on_merge": True,
            "permissions": {"push": True, "admin": True, "maintain": True},
            "scopes": None,
            "auth_ok": True,
            "rulesets_403": False,
            "secrets_403": False,
            "secrets": [],
            "pr_checks_mode": "pass",
            "check_failures_remaining": 0,
            "issues": {},
            "next_issue": 1,
            "pulls": {},
            "next_pull": 1,
            "rulesets": {},
            "next_ruleset_id": 900,
            "closed_issues": [],
            "deleted_remote_branches": [],
        }

    def git_at(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Test User",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def read_state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_state(self, doc: dict) -> None:
        self.state_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")

    def read_gh_log(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def clear_gh_log(self) -> None:
        self.log_path.write_text("", encoding="utf-8")

    def bare_tree_files(self, branch: str) -> set[str]:
        out = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only", branch],
            capture_output=True,
            text=True,
            check=True,
        )
        return {line for line in out.stdout.splitlines() if line}

    def bare_has_branch(self, branch: str) -> bool:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.bare), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            check=False,
        )
        return proc.returncode == 0

    def bare_rev(self, ref: str) -> str:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.bare), "rev-parse", ref],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def settings_sha256(self) -> str:
        return hashlib.sha256(self.settings_path.read_bytes()).hexdigest()

    def build_use_case(self, checking_runner: PreToolUseCheckingRunner | None = None) -> InitializeRepository:
        inner: CommandRunner = checking_runner if checking_runner is not None else SubprocessRunner()
        git = LocalInitGit(inner, reader=LocalGitFlowGateway(inner))
        github = GhInitGateway(inner, cwd=self.root)
        guard = GitFlowGuard(GitFlowRules(GitFlowConfigLoader().load()))
        return InitializeRepository(
            git,
            github,
            CiAssetCatalog(),
            LocalRepoFiles(),
            inner,
            guard,
            secret_gate=FileSecretGateStore(self.data_dir),
        )


class PreToolUseCheckingRunner:
    """Wraps real SubprocessRunner: checks every write command through PreToolUse gate + hook subprocess first."""

    def __init__(self, inner: CommandRunner, env: dict[str, str]) -> None:
        self.inner = inner
        self.env = dict(env)
        self.denials: list[str] = []
        self.write_commands: list[tuple[list[str], str]] = []

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        if self.is_write_command(args):
            self.write_commands.append((list(args), str(cwd)))
            self.check_gate(args, cwd)
        return self.inner.run(args, cwd=cwd, input_bytes=input_bytes)

    def run_lifecycle(self, request: LifecycleRequest) -> CommandResult:
        return self.inner.run_lifecycle(request)

    def is_write_command(self, args: list[str]) -> bool:
        if not args:
            return False
        if args[0] == "git":
            i = 1
            while i < len(args):
                tok = args[i]
                if tok in ("-c", "-C") and i + 1 < len(args):
                    i += 2
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                return tok in ("commit", "push", "branch")
            return False
        if args[0] == "gh":
            return "pr" in args and ("create" in args or "merge" in args)
        return False

    def check_gate(self, args: list[str], cwd: Path) -> None:
        command_str = shlex.join(args)
        runner = self.inner
        gate = PreToolUseGate(
            LocalGitFlowGateway(runner),
            GitWorkspace(runner, LocalFileStore()),
            GitFlowConfigLoader().load(),
            PythonRulesLoader().load(),
            pr_lookup=GhPrLookup(env=self.env, cwd=cwd),
        )
        reasons = gate.evaluate(command_str, cwd)
        if reasons:
            self.denials.append(f"gate denied {command_str}: {reasons}")

        payload = {
            "session_id": "init-self-gate",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": str(cwd),
            "tool_input": {"command": command_str},
        }
        proc = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "pretooluse.py")],
            input=json.dumps(payload),
            env=self.env,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            self.denials.append(f"hook exited {proc.returncode}: {proc.stderr}")
        elif proc.stdout.strip():
            data = json.loads(proc.stdout)
            decision = data.get("permissionDecision") or data.get("hookSpecificOutput", {}).get("permissionDecision")
            if decision == "deny":
                self.denials.append(f"hook denied {command_str}: {data.get('permissionDecisionReason')}")


class InitEndToEndTest(unittest.TestCase):
    def run_use_case(self, sandbox: E2ERepoSandbox, runner: PreToolUseCheckingRunner, timeout: int = 30) -> InitSummary:
        with mock.patch.dict(os.environ, sandbox.env, clear=True):
            use_case = sandbox.build_use_case(runner)
            return use_case.execute(
                InitOptions(root=sandbox.root, timeout_seconds=timeout, poll_interval_seconds=0.05)
            )

    def test_full_init_with_real_git_lifecycle_and_pretooluse_self_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            runner = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            summary = self.run_use_case(sandbox, runner)

            self.assertEqual([], runner.denials)
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())
            self.assertEqual(1, summary.issue_number)
            self.assertTrue(summary.merged_now)

            tree_files = sandbox.bare_tree_files("develop")
            self.assertEqual(EXPECTED_8_FILES | {"README.md"}, tree_files)

            catalog = CiAssetCatalog().target_files()
            for rel, content in catalog.items():
                got = subprocess.run(
                    ["git", "--git-dir", str(sandbox.bare), "show", f"develop:{rel}"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                self.assertEqual(content, got, rel)

            state = sandbox.read_state()
            self.assertEqual("CLOSED", state["issues"]["1"]["state"])
            self.assertIn(1, state["closed_issues"])
            self.assertEqual("MERGED", state["pulls"]["1"]["state"])
            self.assertIn("Closes #1", state["pulls"]["1"]["body"])
            self.assertFalse(sandbox.bare_has_branch("feature/issue-1-init"))
            self.assertIn("feature/issue-1-init", state["deleted_remote_branches"])
            self.assertFalse(state["delete_branch_on_merge"])
            ruleset_names = sorted(r["name"] for r in state["rulesets"].values())
            self.assertEqual(["protect-main-develop", "restrict-branch-creation"], ruleset_names)

            gh_log = sandbox.read_gh_log()
            patches = [
                json.loads(item["stdin"])
                for item in gh_log
                if item["args"][:4] == ["api", "-X", "PATCH", "repos/acme/demo"]
            ]
            self.assertIn({"delete_branch_on_merge": False}, patches)
            self.assertTrue(any("rulesets" in " ".join(item["args"]) and "POST" in item["args"] for item in gh_log))

            # Local develop ref synced and original branch untouched; no delete push or delete-branch flag.
            self.assertEqual(
                sandbox.git_at(sandbox.root, "rev-parse", "origin/develop"),
                sandbox.git_at(sandbox.root, "rev-parse", "refs/heads/develop"),
            )
            self.assertEqual("main", sandbox.git_at(sandbox.root, "symbolic-ref", "--short", "HEAD"))
            for args, _cwd in runner.write_commands:
                self.assertNotIn("--delete", args)
                self.assertNotIn("--delete-branch", args)
                self.assertNotIn("--force", args)
                self.assertNotIn("--admin", args)

            # Also run a real hook subprocess against a forbidden push command to prove the gate is active (non-vacuous).
            bad_hook = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "pretooluse.py")],
                input=json.dumps({
                    "session_id": "non-vacuous",
                    "tool_name": "Bash",
                    "cwd": str(sandbox.root),
                    "tool_input": {"command": "git push --delete origin feature/issue-1-init"},
                }),
                env=sandbox.env,
                cwd=str(sandbox.root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertIn('"permissionDecision": "deny"', bad_hook.stdout)
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())

    def test_second_init_run_is_idempotent_convergence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            runner = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            self.run_use_case(sandbox, runner)
            sandbox.clear_gh_log()

            summary2 = self.run_use_case(sandbox, runner)
            self.assertFalse(summary2.merged_now)
            self.assertEqual([], runner.denials)
            gh_log = sandbox.read_gh_log()
            self.assertFalse(any(item["args"][:2] == ["issue", "create"] for item in gh_log))
            self.assertFalse(any(item["args"][:2] == ["pr", "create"] for item in gh_log))
            self.assertFalse(any("POST" in item["args"] and "rulesets" in " ".join(item["args"]) for item in gh_log))
            self.assertFalse(any("PUT" in item["args"] and "rulesets" in " ".join(item["args"]) for item in gh_log))
            state = sandbox.read_state()
            self.assertEqual(1, len(state["issues"]))
            self.assertEqual(1, len(state["pulls"]))
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())

    def test_failed_check_first_then_successful_rerun_same_issue_and_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            state = sandbox.read_state()
            state["pr_checks_mode"] = "fail"
            sandbox.write_state(state)

            runner = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            with self.assertRaises(BootstrapError) as ctx:
                self.run_use_case(sandbox, runner)
            self.assertEqual(InitStage.CHECKS, ctx.exception.stage)
            self.assertEqual([], runner.denials)

            state = sandbox.read_state()
            self.assertEqual("OPEN", state["issues"]["1"]["state"])
            self.assertEqual("OPEN", state["pulls"]["1"]["state"])
            self.assertEqual(1, len(state["issues"]))
            self.assertEqual(1, len(state["pulls"]))

            state["pr_checks_mode"] = "pass"
            sandbox.write_state(state)
            runner2 = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            summary2 = self.run_use_case(sandbox, runner2)
            self.assertTrue(summary2.merged_now)
            self.assertEqual([], runner2.denials)
            final_state = sandbox.read_state()
            self.assertEqual(1, len(final_state["issues"]))
            self.assertEqual(1, len(final_state["pulls"]))
            self.assertEqual("CLOSED", final_state["issues"]["1"]["state"])
            self.assertFalse(sandbox.bare_has_branch("feature/issue-1-init"))


    def test_ai_review_required_check_failure_blocks_init_merge_until_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            state = sandbox.read_state()
            state["pr_checks"] = {
                "default": [
                    {"name": "git-flow", "bucket": "pass", "state": "SUCCESS"},
                    {"name": "AI review", "bucket": "fail", "state": "FAILURE"},
                ]
            }
            sandbox.write_state(state)

            runner = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            with self.assertRaises(BootstrapError) as ctx:
                self.run_use_case(sandbox, runner)
            self.assertEqual(InitStage.CHECKS, ctx.exception.stage)
            self.assertIn("AI review", str(ctx.exception))
            self.assertEqual(0, sandbox.read_state()["pulls"]["1"].get("mergedAt") or 0)
            self.assertEqual("OPEN", sandbox.read_state()["pulls"]["1"]["state"])

            state = sandbox.read_state()
            state["pr_checks"] = {
                "default": [
                    {"name": "git-flow", "bucket": "pass", "state": "SUCCESS"},
                    {"name": "AI review", "bucket": "pass", "state": "SUCCESS"},
                ]
            }
            sandbox.write_state(state)
            runner2 = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            summary2 = self.run_use_case(sandbox, runner2)
            self.assertTrue(summary2.merged_now)
            self.assertEqual("MERGED", sandbox.read_state()["pulls"]["1"]["state"])

    def test_fresh_local_clone_with_remote_workflows_does_not_recreate_init_issue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            runner = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            self.run_use_case(sandbox, runner)
            # Put both workflows on remote default branch (e.g. develop merged to main),
            # then drop local develop ref to simulate a fresh local clone missing develop.
            sandbox.git_at(sandbox.root, "push", "origin", "origin/develop:refs/heads/main")
            sandbox.git_at(sandbox.root, "update-ref", "-d", "refs/heads/develop")
            self.assertNotIn("refs/heads/develop", sandbox.git_at(sandbox.root, "show-ref"))
            sandbox.clear_gh_log()

            summary = self.run_use_case(sandbox, runner)
            self.assertFalse(summary.merged_now)
            gh_log = sandbox.read_gh_log()
            self.assertFalse(any(item["args"][:2] == ["issue", "create"] for item in gh_log))
            self.assertFalse(any(item["args"][:2] == ["pr", "create"] for item in gh_log))
            self.assertEqual(
                sandbox.bare_rev("refs/heads/develop"),
                sandbox.git_at(sandbox.root, "rev-parse", "refs/heads/develop"),
            )


class InitAiReviewEndToEndTest(unittest.TestCase):
    def run_cli(self, sandbox: E2ERepoSandbox, subcommand: str, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "cli.py"), subcommand, *args],
            cwd=str(sandbox.root),
            env=sandbox.env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )

    def assert_readonly_secret_log(self, sandbox: E2ERepoSandbox) -> None:
        gh_log = sandbox.read_gh_log()
        secret_calls = [item["args"] for item in gh_log if item["args"] and item["args"][0] == "secret"]
        self.assertTrue(secret_calls, "expected gh secret list call")
        for argv in secret_calls:
            self.assertEqual("list", argv[1], argv)
            self.assertNotIn("--value", argv)
        for item in gh_log:
            self.assertNotIn("actions/secrets", " ".join(item["args"]))
            self.assertNotIn("--admin", item["args"])
            self.assertNotIn("--force", item["args"])
            self.assertNotIn("--delete-branch", item["args"])

    def assert_deployed_eight_files_and_ruleset(self, sandbox: E2ERepoSandbox, main_role: str) -> None:
        tree_files = sandbox.bare_tree_files("develop")
        self.assertEqual(EXPECTED_8_FILES | {"README.md"}, tree_files)
        expected_review = CiAssetCatalog().target_files()[".github/workflows/claude-review.yml"]
        actual_review = subprocess.run(
            ["git", "--git-dir", str(sandbox.bare), "show", "develop:.github/workflows/claude-review.yml"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(expected_review, actual_review)
        self.assertNotIn("branches:", actual_review)

        for runner_name in ("flowrules.py", "gitflow.toml", "lifecycle.py", "lifecycle_core.py", "pr_lint.py"):
            rel = f".github/sagittarius/{runner_name}"
            bundled = (PLUGIN_ROOT / "assets" / "runner" / runner_name).read_bytes()
            deployed = subprocess.run(
                ["git", "--git-dir", str(sandbox.bare), "show", f"develop:{rel}"],
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(bundled, deployed, rel)

        state = sandbox.read_state()
        protect = next(r for r in state["rulesets"].values() if r["name"] == "protect-main-develop")
        by_type = {rule["type"]: rule for rule in protect["rules"]}
        self.assertEqual(0, by_type["pull_request"]["parameters"]["required_approving_review_count"])
        self.assertTrue(by_type["pull_request"]["parameters"]["required_review_thread_resolution"])
        checks = by_type["required_status_checks"]["parameters"]["required_status_checks"]
        self.assertEqual(
            [
                {"context": "git-flow", "integration_id": 15368},
                {"context": "AI review", "integration_id": 15368},
            ],
            checks,
        )
        refs = protect["conditions"]["ref_name"]["include"]
        self.assertEqual([f"refs/heads/{main_role}", "refs/heads/develop"], refs)

        hooks_path = subprocess.run(
            ["git", "config", "--get", "core.hooksPath"],
            cwd=str(sandbox.root),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(0, hooks_path.returncode)

    def test_init_with_secret_deploys_workflow_enabled_and_marker_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            state = sandbox.read_state()
            state["secrets"] = ["ANTHROPIC_API_KEY"]
            sandbox.write_state(state)

            proc = self.run_cli(sandbox, "init", ["--root", str(sandbox.root)])
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("Git Flow readiness", proc.stdout)
            self.assertIn("AI review readiness", proc.stdout)
            self.assertIn("已启用", proc.stdout)
            self.assertFalse(FileSecretGateStore(sandbox.data_dir).is_secret_disabled("acme/demo"))
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())
            self.assert_readonly_secret_log(sandbox)
            self.assert_deployed_eight_files_and_ruleset(sandbox, "main")

            pull = sandbox.read_state()["pulls"]["1"]
            self.assertIn("<!-- sagittarius-init -->", pull["body"])
            self.assertIn("Closes #1", pull["body"])

    def test_init_without_secret_still_deploys_and_persists_repo_disable_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            proc = self.run_cli(sandbox, "init", ["--root", str(sandbox.root)])
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("Git Flow readiness", proc.stdout)
            self.assertIn("AI review readiness", proc.stdout)
            self.assertIn("禁用", proc.stdout)
            self.assertIn("自行配置 ANTHROPIC_API_KEY", proc.stdout)
            self.assertNotIn("ANTHROPIC_API_KEY=", proc.stdout)
            self.assertTrue(FileSecretGateStore(sandbox.data_dir).is_secret_disabled("acme/demo"))
            self.assertFalse(FileSecretGateStore(sandbox.data_dir).is_secret_disabled("other/repo"))
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())
            self.assert_readonly_secret_log(sandbox)
            self.assert_deployed_eight_files_and_ruleset(sandbox, "main")
            self.assertFalse((sandbox.root / "REVIEW.md").exists())

    def test_init_secret_list_403_exits_1_before_remote_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            state = sandbox.read_state()
            state["secrets_403"] = True
            sandbox.write_state(state)

            proc = self.run_cli(sandbox, "init", ["--root", str(sandbox.root)])
            self.assertEqual(1, proc.returncode, proc.stdout + proc.stderr)
            self.assertIn("secret", proc.stderr.lower())
            self.assertIn("403", proc.stderr)
            self.assertIn("Secrets", proc.stderr)
            self.assertNotIn("缺 ANTHROPIC_API_KEY secret 而禁用", proc.stdout)
            state = sandbox.read_state()
            self.assertEqual({}, state["issues"])
            self.assertEqual({}, state["pulls"])
            self.assertFalse(sandbox.bare_has_branch("develop"))
            self.assertFalse((sandbox.data_dir / "ai-review-secret-gate.json").exists())
            self.assertFalse(FileSecretGateStore(sandbox.data_dir).is_secret_disabled("acme/demo"))
            self.assert_readonly_secret_log(sandbox)

    def test_setup_delivers_ai_review_assets_and_reports_secret_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            proc = self.run_cli(sandbox, "setup", ["--root", str(sandbox.root)])
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("阶段 1：用户 settings 同步已完成", proc.stdout)
            self.assertIn("Git Flow readiness", proc.stdout)
            self.assertIn("AI review readiness", proc.stdout)
            self.assertIn("禁用", proc.stdout)
            self.assertTrue(FileSecretGateStore(sandbox.data_dir).is_secret_disabled("acme/demo"))
            self.assert_readonly_secret_log(sandbox)
            self.assert_deployed_eight_files_and_ruleset(sandbox, "main")

    def test_master_confirm_deploys_ai_review_without_branches_filter_or_main_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "master")
            master_sha = sandbox.bare_rev("refs/heads/master")
            proc = self.run_cli(sandbox, "init", ["--root", str(sandbox.root), "--confirm-master"])
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("AI review readiness", proc.stdout)
            self.assertFalse(sandbox.bare_has_branch("main"))
            self.assertEqual(master_sha, sandbox.bare_rev("refs/heads/master"))
            self.assertTrue(FileSecretGateStore(sandbox.data_dir).is_secret_disabled("acme/demo"))
            self.assert_readonly_secret_log(sandbox)
            self.assert_deployed_eight_files_and_ruleset(sandbox, "master")

    def test_secret_gate_store_clears_only_target_repo_and_survives_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            store = FileSecretGateStore(data_dir)
            store.set_secret_disabled("acme/one", True)
            store.set_secret_disabled("acme/two", True)
            store.set_secret_disabled("acme/one", False)

            reloaded = FileSecretGateStore(data_dir)
            self.assertFalse(reloaded.is_secret_disabled("acme/one"))
            self.assertTrue(reloaded.is_secret_disabled("acme/two"))


if __name__ == "__main__":
    unittest.main()
