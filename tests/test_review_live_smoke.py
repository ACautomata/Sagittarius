"""Opt-in real GitHub + Anthropic review-loop smoke tests (Issue #23).

Default discovery / `make test` / `make check` ALWAYS skip `LiveAiReviewSmokeTest`
cleanly unless ALL three dedicated opt-in variables are explicitly set:
- SAGITTARIUS_LIVE_AI_REVIEW_TESTS=1
- SAGITTARIUS_LIVE_AI_REVIEW_REPO=<owner>/<disposable-repo>
- SAGITTARIUS_LIVE_AI_REVIEW_SECRET_READY=1 (user confirms they configured the
  ANTHROPIC_API_KEY secret on GitHub themselves; never an API key value)

Offline sentinel and unit tests in this module never skip and enforce that the
default path makes zero subprocess/network calls, creates zero files, never
reads ANTHROPIC_API_KEY values, and stays out of Makefile/CI defaults.
"""

from __future__ import annotations

import ast
import base64
import io
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest import mock

from adapters.review_github import GhReviewGateway
from adapters.review_ledger import LedgerMarkerCodec
from adapters.review_store import FileLoopStateStore
from adapters.redaction import SecretRedactor
from pythonlint.repository import CommandResult
from review.model import (
    SUMMARY_MARKER,
    IssueComment,
    LedgerStatus,
    LoopStatus,
    ReviewIdentity,
    ReviewLedger,
    ReviewLoop,
    ReviewPr,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = PLUGIN_ROOT / "cli.py"
MODULE_PATH = Path(__file__).resolve()

LIVE_FLAG_VAR = "SAGITTARIUS_LIVE_AI_REVIEW_TESTS"
LIVE_REPO_VAR = "SAGITTARIUS_LIVE_AI_REVIEW_REPO"
LIVE_SECRET_VAR = "SAGITTARIUS_LIVE_AI_REVIEW_SECRET_READY"
LIVE_TIMEOUT_VAR = "SAGITTARIUS_LIVE_AI_REVIEW_TIMEOUT_SECONDS"
LIVE_VARS = (LIVE_FLAG_VAR, LIVE_REPO_VAR, LIVE_SECRET_VAR, LIVE_TIMEOUT_VAR)

REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PR_URL_RE = re.compile(r"https://github\.com/[^\s]+/pull/([1-9][0-9]*)")
ISSUE_URL_RE = re.compile(r"https://github\.com/[^\s]+/issues/([1-9][0-9]*)")
PUSH_REFSPEC_RE = re.compile(r"^(?:HEAD|[A-Za-z0-9._/-]+):refs/heads/feature/issue-[0-9]+-live-smoke$")
ALLOWED_GIT_SUBCOMMANDS = frozenset(
    {"fetch", "switch", "add", "commit", "push", "rev-parse", "status", "ls-remote", "config", "diff"}
)
ALLOWED_GH_PAIRS = frozenset(
    {
        ("auth", "status"),
        ("repo", "view"),
        ("repo", "clone"),
        ("secret", "list"),
        ("issue", "create"),
        ("pr", "create"),
        ("pr", "view"),
        ("pr", "checks"),
        ("run", "list"),
    }
)
ALLOWED_REVIEW_VERBS = frozenset(
    {"status", "attach", "stop", "resume", "prepare", "verify", "publish", "wait", "reconcile"}
)

WORKFLOW_REL = ".github/workflows/claude-review.yml"
SUBSCRIPTION_LABEL = "claude-review:auto"
SEEDED_REL_PATH = "src/live_smoke_handler.py"
SEEDED_TEST_REL_PATH = "src/test_live_smoke_handler.py"
SMOKE_MAKEFILE = (
    ".PHONY: test\n"
    "test:\n"
    "\tpython3 -m unittest discover -s src -p 'test_*.py'\n"
)
SEEDED_HANDLER_V1 = (
    "from dataclasses import dataclass\n\n\n"
    "@dataclass\n"
    "class DiscountPolicy:\n"
    "    rate_percent: int = 10\n\n"
    "    def final_price(self, amount_cents: int) -> int:\n"
    "        return amount_cents - (amount_cents * self.rate_percent)\n"
)
SEEDED_HANDLER_V2 = (
    "from dataclasses import dataclass\n\n\n"
    "@dataclass\n"
    "class DiscountPolicy:\n"
    "    rate_percent: int = 10\n\n"
    "    def final_price(self, amount_cents: int) -> int:\n"
    "        if self.rate_percent < 0 or self.rate_percent > 100:\n"
    '            raise ValueError("rate_percent must be between 0 and 100")\n'
    "        return amount_cents - (amount_cents * self.rate_percent) // 100\n"
)
SEEDED_TEST_PY = (
    "import unittest\n\n"
    "from live_smoke_handler import DiscountPolicy\n\n\n"
    "class DiscountPolicyTest(unittest.TestCase):\n"
    "    def test_ten_percent_discount(self) -> None:\n"
    "        self.assertEqual(900, DiscountPolicy(rate_percent=10).final_price(1000))\n\n"
    "    def test_zero_discount(self) -> None:\n"
    "        self.assertEqual(1000, DiscountPolicy(rate_percent=0).final_price(1000))\n\n"
    'if __name__ == "__main__":\n'
    "    unittest.main()\n"
)


class LiveSmokeSafetyError(Exception):
    """Raised before spawning any process when argv violates smoke safety rules."""


class LiveSmokeTimeoutError(Exception):
    """Raised when a hard wall-clock timeout elapses (never auto-retried)."""


class LiveSmokeStepError(Exception):
    """Raised when a live smoke stage fails with preserved diagnostics."""


@dataclass(frozen=True)
class LiveSmokeOutput:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class LiveSmokeConfig:
    repo: str
    total_seconds: float = 1800.0
    ledger_seconds: float = 900.0
    converge_seconds: float = 900.0
    command_seconds: float = 90.0


@dataclass(frozen=True)
class LiveSmokePaths:
    root: Path
    worktree: Path
    data_dir: Path
    config_dir: Path


@dataclass
class LiveSmokeRefs:
    issue_number: int = 0
    issue_url: str = ""
    pr_number: int = 0
    pr_url: str = ""
    branch: str = ""
    initial_head_sha: str = ""
    fixed_head_sha: str = ""
    default_branch: str = ""
    workflow_on_default_branch: bool = False
    notes: list[str] = field(default_factory=list)


class LiveSmokeGate:
    """Pure opt-in gate and environment isolation policy (zero side effects)."""

    def skip_reason(self, env: Mapping[str, str]) -> str | None:
        if env.get(LIVE_FLAG_VAR, "") != "1":
            return f"opt-in disabled: set {LIVE_FLAG_VAR}=1 to enable real GitHub+Anthropic smoke"
        repo = env.get(LIVE_REPO_VAR, "").strip()
        if not repo or not REPO_SLUG_RE.fullmatch(repo):
            return f"opt-in incomplete: set {LIVE_REPO_VAR}=<owner>/<disposable-repo>"
        if env.get(LIVE_SECRET_VAR, "") != "1":
            return (
                f"opt-in incomplete: set {LIVE_SECRET_VAR}=1 only after you have configured "
                "the ANTHROPIC_API_KEY secret yourself in the disposable repository"
            )
        return None

    def config_from_env(self, env: Mapping[str, str]) -> LiveSmokeConfig:
        repo = env.get(LIVE_REPO_VAR, "").strip()
        total = self._parse_timeout(env.get(LIVE_TIMEOUT_VAR, ""))
        stage_budget = min(900.0, total * 0.5)
        return LiveSmokeConfig(
            repo=repo,
            total_seconds=total,
            ledger_seconds=stage_budget,
            converge_seconds=stage_budget,
        )

    def isolated_env(
        self,
        base_env: Mapping[str, str],
        paths: LiveSmokePaths,
    ) -> dict[str, str]:
        env = dict(base_env)
        env["CLAUDE_PLUGIN_DATA"] = str(paths.data_dir)
        env["CLAUDE_CONFIG_DIR"] = str(paths.config_dir)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GH_NO_UPDATE_NOTIFIER"] = "1"
        env["CI"] = "true"
        for key in LIVE_VARS:
            env.pop(key, None)
        env.pop("ANTHROPIC_API_KEY", None)
        return env

    def paths_for(self, tmp_root: Path) -> LiveSmokePaths:
        return LiveSmokePaths(
            root=tmp_root,
            worktree=tmp_root / "repo",
            data_dir=tmp_root / "plugin-data",
            config_dir=tmp_root / "claude-config",
        )

    def _parse_timeout(self, raw: str) -> float:
        default = 1800.0
        try:
            value = float(raw) if raw.strip() else default
        except ValueError:
            value = default
        if not math.isfinite(value) or value <= 0:
            value = default
        return max(600.0, min(3600.0, value))


class LiveSmokeProcessRunner:
    """Only process launcher for smoke commands: hard timeout, group kill, strict argv guard."""

    def __init__(self, env: Mapping[str, str], max_timeout_seconds: float = 600.0) -> None:
        self.env = dict(env)
        self.calls: list[list[str]] = []
        self.max_timeout_seconds = max_timeout_seconds

    def run(
        self,
        argv: list[str],
        cwd: Path,
        timeout_seconds: float,
        input_bytes: bytes | None = None,
    ) -> LiveSmokeOutput:
        self.assert_safe_argv(argv)
        self._validate_timeout(timeout_seconds)
        self.calls.append(list(argv))
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(input=input_bytes, timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            self._kill_group(proc)
            proc.communicate(timeout=10)
            raise LiveSmokeTimeoutError(
                f"command exceeded hard timeout {timeout_seconds:.1f}s and was killed (no auto-retry): {argv[:4]}"
            ) from exc
        return LiveSmokeOutput(
            returncode=int(proc.returncode or 0),
            stdout=(out or b"").decode("utf-8", errors="replace"),
            stderr=(err or b"").decode("utf-8", errors="replace"),
        )

    def assert_safe_argv(self, argv: list[str]) -> None:
        if not argv or not all(isinstance(item, str) and item for item in argv):
            raise LiveSmokeSafetyError("empty or non-string argv rejected")
        program = Path(argv[0]).name
        if program == "git":
            self._check_git(argv)
            return
        if program == "gh":
            self._check_gh(argv)
            return
        if program.startswith("python") or argv[0] == sys.executable:
            self._check_python_cli(argv)
            return
        raise LiveSmokeSafetyError(f"program not allowed by smoke process runner: {program}")

    def _check_git(self, argv: list[str]) -> None:
        if len(argv) < 2 or argv[1] not in ALLOWED_GIT_SUBCOMMANDS:
            raise LiveSmokeSafetyError(f"git subcommand not allowed by smoke runner: {argv[1:3]}")
        sub = argv[1]
        if sub == "config":
            if "--global" in argv or "--system" in argv:
                raise LiveSmokeSafetyError("git config may only touch local temp clone config")
            return
        if sub == "commit":
            if "--amend" in argv or "--no-verify" in argv or "-n" in argv:
                raise LiveSmokeSafetyError("commit --amend/--no-verify forbidden in smoke")
            return
        if sub == "push":
            for token in argv[2:]:
                if token.startswith("-") and token not in ("-u", "--set-upstream"):
                    raise LiveSmokeSafetyError(f"git push flag forbidden by smoke guard: {token}")
            operands = [t for t in argv[2:] if not t.startswith("-")]
            if len(operands) != 2 or operands[0] != "origin":
                raise LiveSmokeSafetyError("git push must target origin with exactly one explicit refspec")
            if not PUSH_REFSPEC_RE.fullmatch(operands[1]) or operands[1].startswith("+"):
                raise LiveSmokeSafetyError(f"git push refspec not allowed by smoke guard: {operands[1]}")

    def _check_gh(self, argv: list[str]) -> None:
        if len(argv) < 2:
            raise LiveSmokeSafetyError("incomplete gh invocation rejected")
        group = argv[1]
        if group == "api":
            self._check_gh_api_get(argv)
            return
        sub = argv[2] if len(argv) > 2 else ""
        if (group, sub) not in ALLOWED_GH_PAIRS:
            raise LiveSmokeSafetyError(
                f"gh subcommand not in read/fixture allowlist (never close/merge/force or set secrets): {group} {sub}"
            )
        if (group, sub) == ("issue", "create") and ("--repo" not in argv and "-R" not in argv):
            raise LiveSmokeSafetyError("gh issue create must specify --repo explicitly")

    def _check_gh_api_get(self, argv: list[str]) -> None:
        for index, token in enumerate(argv):
            if token in ("-f", "-F", "--field", "--raw-field", "--input"):
                raise LiveSmokeSafetyError(f"gh api write field/input flag forbidden in smoke: {token}")
            if token.startswith(("--field=", "--raw-field=", "--input=")):
                raise LiveSmokeSafetyError(f"gh api write field flag forbidden in smoke: {token}")
            if token in ("-X", "--method"):
                if index + 1 >= len(argv) or argv[index + 1].upper() != "GET":
                    raise LiveSmokeSafetyError("gh api only allows GET method in smoke")
            if token.startswith(("--method=", "-X")) and token != "-X":
                method = token.split("=", 1)[1] if "=" in token else token[2:]
                if method.upper() != "GET":
                    raise LiveSmokeSafetyError("gh api only allows GET method in smoke")
        if len(argv) < 3 or argv[2] == "-X" or argv[2].startswith("-"):
            raise LiveSmokeSafetyError("gh api requires an explicit read endpoint path")

    def _check_python_cli(self, argv: list[str]) -> None:
        if "-c" in argv:
            return
        if str(CLI_PATH) not in argv or "review" not in argv:
            raise LiveSmokeSafetyError("python CLI allowed only for cli.py review subcommands")
        idx = argv.index("review")
        verb = argv[idx + 1] if idx + 1 < len(argv) else ""
        if verb not in ALLOWED_REVIEW_VERBS:
            raise LiveSmokeSafetyError(f"review verb not allowed in smoke: {verb}")
        if "--root" not in argv or "--session-id" not in argv:
            raise LiveSmokeSafetyError("review CLI in smoke must pass explicit --root and --session-id")
        if verb == "publish" and "--no-wait" not in argv:
            raise LiveSmokeSafetyError("review publish in smoke must pass --no-wait")

    def _validate_timeout(self, timeout_seconds: float) -> None:
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool):
            raise ValueError("timeout_seconds must be a positive finite number")
        if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive and finite")
        if float(timeout_seconds) > self.max_timeout_seconds:
            raise ValueError(f"timeout_seconds exceeds runner cap {self.max_timeout_seconds}")

    def _kill_group(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                return


class GhPortRunner:
    """Adapts LiveSmokeProcessRunner to pythonlint CommandRunner for read-only GhReviewGateway."""

    def __init__(self, process_runner: LiveSmokeProcessRunner, timeout_seconds: float) -> None:
        self.process_runner = process_runner
        self.timeout_seconds = timeout_seconds

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        try:
            out = self.process_runner.run(
                args, cwd=cwd, timeout_seconds=self.timeout_seconds, input_bytes=input_bytes
            )
        except LiveSmokeTimeoutError as exc:
            return CommandResult(returncode=124, stderr=str(exc).encode("utf-8", errors="replace"))
        return CommandResult(
            returncode=out.returncode,
            stdout=out.stdout.encode("utf-8"),
            stderr=out.stderr.encode("utf-8"),
        )


class LiveSmokeSession:
    """Orchestrates one opt-in live smoke flow via public plugin CLI and read-only gateway."""

    def __init__(
        self,
        config: LiveSmokeConfig,
        paths: LiveSmokePaths,
        runner: LiveSmokeProcessRunner,
        clock: Callable[[], float],
        github: GhReviewGateway | None = None,
    ) -> None:
        self.config = config
        self.paths = paths
        self.runner = runner
        self.clock = clock
        self.session_id = f"live-smoke-{uuid.uuid4().hex[:12]}"
        self.deadline = clock() + config.total_seconds
        self.refs = LiveSmokeRefs()
        self.stop_attempted = False
        self.github = (
            github
            if github is not None
            else GhReviewGateway(GhPortRunner(runner, config.command_seconds))
        )

    def now(self) -> float:
        return self.clock()

    def budget_for(self, cap_seconds: float) -> float:
        remaining = self.deadline - self.now()
        if remaining <= 3.0:
            raise LiveSmokeTimeoutError(
                f"overall live smoke budget exhausted (remaining={remaining:.1f}s)\n{self.diagnostics_text()}"
            )
        return max(1.0, min(cap_seconds, remaining))

    def run_cmd(
        self,
        argv: list[str],
        cwd: Path | None = None,
        cap_seconds: float | None = None,
        check: bool = True,
    ) -> LiveSmokeOutput:
        target_cwd = cwd if cwd is not None else (
            self.paths.worktree if self.paths.worktree.is_dir() else self.paths.root
        )
        cap = self.config.command_seconds if cap_seconds is None else cap_seconds
        out = self.runner.run(argv, cwd=target_cwd, timeout_seconds=self.budget_for(cap))
        if check and out.returncode != 0:
            redactor = SecretRedactor()
            tail = redactor.redact((out.stdout[-1500:] + "\n" + out.stderr[-1500:]).strip())
            raise LiveSmokeStepError(
                f"command failed rc={out.returncode}: {argv[:5]}\n{tail}\n{self.diagnostics_text()}"
            )
        return out

    def review_cli(
        self,
        verb: str,
        args: list[str],
        cap_seconds: float | None = None,
        check: bool = True,
    ) -> LiveSmokeOutput:
        argv = [
            sys.executable,
            str(CLI_PATH),
            "review",
            verb,
            *args,
            "--root",
            str(self.paths.worktree),
            "--session-id",
            self.session_id,
        ]
        return self.run_cmd(argv, cap_seconds=cap_seconds, check=check)

    def preflight(self) -> None:
        identity = self.github.check_auth()
        if not identity.viewer_login:
            raise LiveSmokeStepError("gh auth identity has empty login")
        permission = self.github.viewer_permission(self.config.repo, identity.viewer_login).lower()
        if permission not in ("admin", "maintain", "write"):
            raise LiveSmokeStepError(
                f"viewer {identity.viewer_login} permission={permission} insufficient: "
                "Action review commands require write/maintain/admin non-bot author"
            )
        secret_out = self.run_cmd(
            ["gh", "secret", "list", "--repo", self.config.repo, "--json", "name"],
            cwd=self.paths.root,
        )
        try:
            secret_items = json.loads(secret_out.stdout or "[]")
        except ValueError as exc:
            raise LiveSmokeStepError(f"gh secret list JSON decode failed: {exc}") from exc
        names = [
            str(it.get("name", "")) for it in secret_items if isinstance(it, dict)
        ] if isinstance(secret_items, list) else []
        if "ANTHROPIC_API_KEY" not in names:
            raise LiveSmokeStepError(
                f"repository {self.config.repo} has no ANTHROPIC_API_KEY secret name; "
                "configure it yourself on GitHub (Settings -> Secrets and variables -> Actions) — smoke never sets secrets"
            )
        repo_out = self.run_cmd(
            ["gh", "repo", "view", self.config.repo, "--json", "nameWithOwner,defaultBranchRef"],
            cwd=self.paths.root,
        )
        repo_info = json.loads(repo_out.stdout or "{}")
        if str(repo_info.get("nameWithOwner", "")).lower() != self.config.repo.lower():
            raise LiveSmokeStepError(f"repo slug mismatch from gh repo view: {repo_info.get('nameWithOwner')}")
        default_branch = str((repo_info.get("defaultBranchRef") or {}).get("name") or "main")
        self.refs.default_branch = default_branch
        self.run_cmd(["gh", "api", f"repos/{self.config.repo}/branches/develop"], cwd=self.paths.root)
        try:
            self.run_cmd(
                ["gh", "api", f"repos/{self.config.repo}/contents/{WORKFLOW_REL}?ref=develop"],
                cwd=self.paths.root,
            )
        except LiveSmokeStepError as exc:
            raise LiveSmokeStepError(
                "disposable repo must already have claude-review.yml on develop (run /sagittarius:init first)"
            ) from exc
        default_wf = self.run_cmd(
            ["gh", "api", f"repos/{self.config.repo}/contents/{WORKFLOW_REL}?ref={default_branch}"],
            cwd=self.paths.root,
            check=False,
        )
        self.refs.workflow_on_default_branch = default_wf.returncode == 0
        if self.refs.workflow_on_default_branch:
            self.refs.notes.append(f"默认分支 {default_branch} 已包含 {WORKFLOW_REL}，issue_comment 命令 workflow 可同步 Ledger")
        else:
            self.refs.notes.append(
                f"默认分支 {default_branch} 尚未包含 {WORKFLOW_REL}：label 层订阅/停止立即生效，"
                "sticky Ledger status 文本（如 unsubscribed）待命令 workflow 同步到默认分支后更新"
            )

    def clone_workspace(self) -> None:
        self.run_cmd(
            ["gh", "repo", "clone", self.config.repo, str(self.paths.worktree)],
            cwd=self.paths.root,
            cap_seconds=180,
        )
        cwd = self.paths.worktree
        self.run_cmd(["git", "config", "--local", "user.name", "Sagittarius Live Smoke"], cwd=cwd)
        self.run_cmd(
            ["git", "config", "--local", "user.email", "sagittarius-smoke@users.noreply.github.com"],
            cwd=cwd,
        )
        self.run_cmd(["git", "fetch", "origin", "develop"], cwd=cwd, cap_seconds=120)
        status = self.run_cmd(["git", "status", "--porcelain"], cwd=cwd)
        if status.stdout.strip():
            raise LiveSmokeStepError(f"fresh clone worktree not clean: {status.stdout[:400]}")

    def open_smoke_pr(self) -> None:
        issue_out = self.run_cmd(
            [
                "gh",
                "issue",
                "create",
                "--repo",
                self.config.repo,
                "--title",
                "test(smoke): Sagittarius live AI review smoke fixture",
                "--body",
                "Disposable one-off test issue created by Sagittarius opt-in live smoke. "
                "Automation never closes or merges PRs; inspect and clean up manually.",
            ],
            cwd=self.paths.worktree,
        )
        issue_match = ISSUE_URL_RE.search(issue_out.stdout)
        if issue_match is None:
            raise LiveSmokeStepError(f"cannot parse issue URL from gh issue create: {issue_out.stdout[:300]}")
        self.refs.issue_url = issue_match.group(0).rstrip(").,;")
        self.refs.issue_number = int(issue_match.group(1))
        branch = f"feature/issue-{self.refs.issue_number}-live-smoke"
        if len(branch) > 72:
            raise LiveSmokeStepError(f"generated smoke branch exceeds 72 chars: {branch}")
        self.refs.branch = branch
        cwd = self.paths.worktree
        self.run_cmd(["git", "switch", "-c", branch, "origin/develop"], cwd=cwd)
        (cwd / "src").mkdir(parents=True, exist_ok=True)
        (cwd / "Makefile").write_text(SMOKE_MAKEFILE, encoding="utf-8")
        (cwd / SEEDED_REL_PATH).write_text(SEEDED_HANDLER_V1, encoding="utf-8")
        (cwd / SEEDED_TEST_REL_PATH).write_text(SEEDED_TEST_PY, encoding="utf-8")
        self.run_cmd(["git", "add", "Makefile", SEEDED_REL_PATH, SEEDED_TEST_REL_PATH], cwd=cwd)
        self.run_cmd(
            ["git", "commit", "-m", "feat(smoke): add discount fixture for live review smoke"],
            cwd=cwd,
        )
        self.refs.initial_head_sha = self.run_cmd(["git", "rev-parse", "HEAD"], cwd=cwd).stdout.strip()
        self.run_cmd(
            ["git", "push", "-u", "origin", f"HEAD:refs/heads/{branch}"],
            cwd=cwd,
            cap_seconds=120,
        )
        pr_out = self.run_cmd(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                self.config.repo,
                "--base",
                "develop",
                "--head",
                branch,
                "--title",
                "feat(smoke): live review discount fixture",
                "--body",
                f"Closes #{self.refs.issue_number}",
            ],
            cwd=cwd,
            cap_seconds=90,
        )
        pr_match = PR_URL_RE.search(pr_out.stdout)
        if pr_match is None:
            raise LiveSmokeStepError(f"cannot parse PR URL from gh pr create: {pr_out.stdout[:300]}")
        self.refs.pr_url = pr_match.group(0).rstrip(").,;")
        self.refs.pr_number = int(pr_match.group(1))

    def verify_subscription(self) -> None:
        self.review_cli("attach", [self.refs.pr_url], cap_seconds=180, check=True)
        pr = self.github.pull_request(self.config.repo, str(self.refs.pr_number))
        if SUBSCRIPTION_LABEL not in pr.labels:
            raise LiveSmokeStepError(f"attach exit 0 but {SUBSCRIPTION_LABEL} label missing")
        identity = self.github.review_identity(self.config.repo)
        comments = self.github.issue_comments(self.config.repo, self.refs.pr_number)
        always_count = sum(
            1
            for c in comments
            if c.author == identity.viewer_login and c.body.strip() == "@claude review always"
        )
        if always_count != 1:
            raise LiveSmokeStepError(f"expected exactly 1 exact @claude review always comment, got {always_count}")
        self.review_cli("status", [self.refs.pr_url], cap_seconds=60, check=True)

    def read_ledger_state(
        self,
    ) -> tuple[ReviewPr, IssueComment | None, ReviewLedger | None, ReviewIdentity]:
        pr = self.github.pull_request(self.config.repo, str(self.refs.pr_number))
        identity = self.github.review_identity(self.config.repo)
        comments = self.github.issue_comments(self.config.repo, self.refs.pr_number)
        codec = LedgerMarkerCodec()
        sticky = codec.select_sticky_comment(comments, identity)
        ledger = codec.decode_from_comments(comments, identity)
        return pr, sticky, ledger, identity

    def assert_valid_ledger(
        self,
        ledger: ReviewLedger | None,
        sticky: IssueComment | None,
        head_sha: str,
        identity: ReviewIdentity,
    ) -> ReviewLedger:
        if ledger is None or sticky is None:
            raise LiveSmokeStepError("expected valid Action sticky Review Ledger, got none")
        ok = (
            ledger.version == 1
            and ledger.round >= 1
            and isinstance(ledger.status, LedgerStatus)
            and isinstance(ledger.findings, tuple)
            and bool(ledger.last_reviewed_head_sha)
            and ledger.last_reviewed_head_sha == head_sha
            and ledger.author_login in identity.trusted_logins()
            and sticky.author == ledger.author_login
            and sticky.body.startswith(SUMMARY_MARKER)
        )
        if not ok:
            raise LiveSmokeStepError(
                f"decoded Ledger failed field/identity/freshness validation: status={ledger.status} "
                f"round={ledger.round} head={ledger.last_reviewed_head_sha} expected={head_sha} author={ledger.author_login}"
            )
        return ledger

    def loop_for_session(self) -> ReviewLoop | None:
        snap = FileLoopStateStore(self.paths.data_dir).snapshot()
        for loop in snap.loops:
            if loop.session_id == self.session_id and loop.pr_number == self.refs.pr_number:
                return loop
        return None

    def raise_if_paused(self, context_label: str) -> None:
        loop = self.loop_for_session()
        if loop is not None and loop.status == LoopStatus.PAUSED:
            reason = loop.pause_reason.value if loop.pause_reason is not None else "unknown"
            raise LiveSmokeStepError(
                f"{context_label}: loop paused ({reason}, {loop.pause_reason.label_zh() if loop.pause_reason else ''}); "
                f"smoke never auto-resumes or re-triggers paid reviews\n{self.diagnostics_text()}"
            )

    def wait_segment(self, cap_seconds: float) -> LiveSmokeOutput:
        seg_cap = max(1.0, min(585.0, cap_seconds))
        return self.review_cli("wait", [str(self.refs.pr_number)], cap_seconds=seg_cap, check=False)

    def await_current_ledger(self, budget_seconds: float) -> tuple[ReviewPr, ReviewLedger]:
        stage_deadline = min(self.deadline, self.now() + budget_seconds)
        for _ in range(20):
            if self.now() >= stage_deadline:
                break
            pr, sticky, ledger, identity = self.read_ledger_state()
            if ledger is not None and ledger.last_reviewed_head_sha == pr.head_sha:
                valid = self.assert_valid_ledger(ledger, sticky, pr.head_sha, identity)
                if valid.status == LedgerStatus.ESCALATED:
                    raise LiveSmokeStepError(
                        f"Ledger escalated before local fix (round={valid.round}); never auto-reset\n{self.diagnostics_text()}"
                    )
                self.raise_if_paused("initial review")
                return pr, valid
            self.raise_if_paused("initial review wait")
            self.wait_segment(max(1.0, stage_deadline - self.now()))
        raise LiveSmokeTimeoutError(
            f"no current-head Review Ledger within budget {budget_seconds:.0f}s\n{self.diagnostics_text()}"
        )

    def fix_and_converge(
        self, first_pr: ReviewPr, first_ledger: ReviewLedger
    ) -> tuple[ReviewLedger, str]:
        classification = first_ledger.classify()
        if first_ledger.status == LedgerStatus.CONVERGED and not classification.open_important:
            self.refs.notes.append(
                "首轮 AI 评审即返回 converged（模型非确定性，无 open Important），已如实记录并验证当前 head converged，未追加付费触发"
            )
            return first_ledger, first_pr.head_sha
        if first_ledger.status == LedgerStatus.ESCALATED:
            raise LiveSmokeStepError("cannot fix an escalated Ledger without explicit human resume")

        if classification.open_important:
            self.review_cli("prepare", [str(self.refs.pr_number)], cap_seconds=120, check=True)
            handler_path = self.paths.worktree / SEEDED_REL_PATH
            handler_path.write_text(SEEDED_HANDLER_V2, encoding="utf-8")
            diff_out = self.run_cmd(["git", "diff", "--name-only"], cwd=self.paths.worktree)
            changed = tuple(
                line.strip() for line in diff_out.stdout.splitlines() if line.strip()
            )
            if SEEDED_REL_PATH not in changed or any(
                Path(p).is_absolute() or ".." in Path(p).parts for p in changed
            ):
                raise LiveSmokeStepError(f"unexpected changed file set after seeded fix: {changed}")
            self.review_cli("verify", [str(self.refs.pr_number)], cap_seconds=240, check=True)
            self.review_cli(
                "publish",
                [
                    str(self.refs.pr_number),
                    "--files",
                    *changed,
                    "--message",
                    "fix(smoke): correct percentage discount calculation",
                    "--no-wait",
                ],
                cap_seconds=360,
                check=True,
            )
            new_sha = self.run_cmd(["git", "rev-parse", "HEAD"], cwd=self.paths.worktree).stdout.strip()
            pr_after = self.github.pull_request(self.config.repo, str(self.refs.pr_number))
            if pr_after.head_sha != new_sha or new_sha == first_pr.head_sha:
                raise LiveSmokeStepError(
                    f"publish exit 0 but remote head did not advance to local HEAD: remote={pr_after.head_sha} local={new_sha}"
                )
            self.refs.fixed_head_sha = new_sha

        expected_head = self.refs.fixed_head_sha or self.refs.initial_head_sha
        stage_deadline = min(self.deadline, self.now() + self.config.converge_seconds)
        for _ in range(20):
            if self.now() >= stage_deadline:
                break
            pr, sticky, ledger, identity = self.read_ledger_state()
            if ledger is not None and ledger.is_converged_for(pr.head_sha, expected_head):
                valid = self.assert_valid_ledger(ledger, sticky, pr.head_sha, identity)
                if not valid.classify().open_important:
                    self.refs.notes.append(
                        f"增量复审已对齐当前 head {pr.head_sha} 至 converged（round={valid.round}）"
                    )
                    return valid, pr.head_sha
            self.raise_if_paused("converge review")
            if ledger is not None and ledger.last_reviewed_head_sha == pr.head_sha and ledger.status == LedgerStatus.ESCALATED:
                raise LiveSmokeStepError(
                    f"incremental Ledger escalated on head {pr.head_sha}; stopping without retry/auto-reset\n{self.diagnostics_text()}"
                )
            self.wait_segment(min(585.0, stage_deadline - self.now()))
        raise LiveSmokeTimeoutError(
            f"incremental review did not converge within budget {self.config.converge_seconds:.0f}s\n{self.diagnostics_text()}"
        )

    def verify_stop(self) -> str:
        self.stop_attempted = True
        stop_res = self.review_cli("stop", [str(self.refs.pr_number)], cap_seconds=120, check=False)
        if stop_res.returncode != 0:
            raise LiveSmokeStepError(
                f"review stop failed rc={stop_res.returncode}: {stop_res.stdout[-1000:]}\n{stop_res.stderr[-1000:]}\n{self.diagnostics_text()}"
            )
        status_res = self.review_cli("status", [str(self.refs.pr_number)], cap_seconds=60, check=True)
        if "本地循环状态: stopped" not in status_res.stdout:
            raise LiveSmokeStepError(f"review status does not show stopped loop after stop: {status_res.stdout[-600:]}")
        loop = self.loop_for_session()
        if loop is not None and (loop.status != LoopStatus.STOPPED or loop.occupies_slot):
            raise LiveSmokeStepError("local persisted loop not released after stop")

        pr = self.github.pull_request(self.config.repo, str(self.refs.pr_number))
        identity = self.github.review_identity(self.config.repo)
        comments = self.github.issue_comments(self.config.repo, self.refs.pr_number)
        stop_comments = [
            c for c in comments if c.author == identity.viewer_login and c.body.strip() == "@claude review stop"
        ]
        if not stop_comments:
            raise LiveSmokeStepError("missing exact single-line @claude review stop top-level comment after stop")
        if SUBSCRIPTION_LABEL in pr.labels:
            raise LiveSmokeStepError(f"{SUBSCRIPTION_LABEL} label still present after stop exit 0")
        if pr.state != "OPEN":
            raise LiveSmokeStepError(f"PR state changed to {pr.state}: smoke/stop must never close or merge PR")

        ledger = LedgerMarkerCodec().decode_from_comments(comments, identity)
        if ledger is not None and ledger.status == LedgerStatus.UNSUBSCRIBED:
            sync_line = "远端 sticky Ledger 已确认为 unsubscribed"
            if "unsubscribed" not in stop_res.stdout:
                raise LiveSmokeStepError("Ledger unsubscribed but stop output omitted status detail")
        else:
            sync_line = "label 已移除、远端增量复审已停止；Ledger 状态文本待命令 workflow 在默认分支可用后同步"
            if "label 已移除" not in stop_res.stdout:
                raise LiveSmokeStepError(f"stop output did not honestly report label/Ledger sync state: {stop_res.stdout[-500:]}")

        lines = [
            "=== Live GitHub + Anthropic review-loop smoke PASSED ===",
            f"PR: #{pr.number} {pr.url} (state={pr.state}, head_branch={pr.head_branch}, labels={list(pr.labels)})",
            f"Initial head: {self.refs.initial_head_sha} -> Final converged head: {self.refs.fixed_head_sha or self.refs.initial_head_sha}",
            f"Subscription: exact single-line @claude review always x1 verified; {SUBSCRIPTION_LABEL} label present after attach and removed by stop",
            f"Stop: local loop stopped and slot released verified; exact @claude review stop comment count={len(stop_comments)}",
            f"Ledger sync status: {sync_line} (default_branch={self.refs.default_branch}, workflow_on_default_branch={self.refs.workflow_on_default_branch})",
            f"Isolated dirs: CLAUDE_PLUGIN_DATA={self.paths.data_dir}, CLAUDE_CONFIG_DIR={self.paths.config_dir} (settings.json untouched)",
            "Notes:",
            *(f"  - {note}" for note in self.refs.notes),
            "Left open for manual inspection (never closed/merged, branch never deleted, never force-pushed):",
            f"  PR URL: {self.refs.pr_url}; issue URL: {self.refs.issue_url}; stop comment URL: {stop_comments[-1].url}",
        ]
        return "\n".join(lines)

    def assert_settings_untouched(self) -> None:
        if (self.paths.config_dir / "settings.json").exists():
            raise LiveSmokeStepError("isolated CLAUDE_CONFIG_DIR/settings.json must never be created or modified")

    def cleanup_stop_once(self) -> None:
        if self.refs.pr_number <= 0 or self.stop_attempted:
            return
        self.stop_attempted = True
        try:
            self.review_cli("stop", [str(self.refs.pr_number)], cap_seconds=45, check=False)
            sys.stderr.write("\n[live smoke cleanup] 已尝试一次有界 review stop 以停止远端订阅；不重试、不关/合 PR。\n")
        except Exception as exc:
            sys.stderr.write(
                f"\n[live smoke cleanup] 单次 review stop 未成功（不重试）: {SecretRedactor().redact(str(exc))[:300]}\n"
            )

    def diagnostics_text(self) -> str:
        lines = [
            "[diagnostic links — preserved on failure/timeout, no paid trigger retries]",
            f"  repo={self.config.repo} session_id={self.session_id}",
            f"  PR URL: {self.refs.pr_url or 'not created'} (number={self.refs.pr_number or '-'})",
            f"  issue URL: {self.refs.issue_url or 'not created'}",
        ]
        short_gateway = GhReviewGateway(GhPortRunner(self.runner, 15.0))
        try:
            pr = short_gateway.pull_request(self.config.repo, str(self.refs.pr_number))
            comments = short_gateway.issue_comments(self.config.repo, self.refs.pr_number)
            identity = short_gateway.review_identity(self.config.repo)
            codec = LedgerMarkerCodec()
            sticky = codec.select_sticky_comment(comments, identity)
            ledger = codec.decode_from_comments(comments, identity)
            lines.append(f"  PR headRefOid={pr.head_sha} state={pr.state} labels={list(pr.labels)}")
            if sticky is not None:
                lines.append(f"  sticky Ledger comment URL: {sticky.url} (author={sticky.author})")
            if ledger is not None:
                lines.append(
                    f"  latest Ledger: round={ledger.round} status={ledger.status.value} "
                    f"head={ledger.last_reviewed_head_sha} open_important={len(ledger.classify().open_important)}"
                )
            try:
                checks = short_gateway.pr_checks(self.config.repo, self.refs.pr_number)
                for item in checks[:8]:
                    lines.append(f"  check/run link: {item.name} state={item.state} url={item.url}")
            except Exception:
                pass
        except Exception as exc:
            lines.append(f"  (remote diagnostic read unavailable: {SecretRedactor().redact(str(exc))[:200]})")
        try:
            runs = self.runner.run(
                [
                    "gh",
                    "run",
                    "list",
                    "--repo",
                    self.config.repo,
                    "--limit",
                    "5",
                    "--json",
                    "url,name,status,conclusion",
                ],
                cwd=self.paths.root if self.paths.root.is_dir() else Path.cwd(),
                timeout_seconds=15.0,
            )
            if runs.returncode == 0 and runs.stdout.strip():
                for item in json.loads(runs.stdout)[:5]:
                    if isinstance(item, dict):
                        lines.append(f"  workflow run: {item.get('name')} {item.get('status')}/{item.get('conclusion')} {item.get('url')}")
        except Exception:
            pass
        return "\n".join(lines)


class LiveAiReviewSmokeTest(unittest.TestCase):
    """Opt-in real GitHub + Anthropic smoke tests. Skipped cleanly unless gate passes."""

    def setUp(self) -> None:
        gate = LiveSmokeGate()
        reason = gate.skip_reason(os.environ)
        if reason is not None:
            self.skipTest(reason)
        self._tmp = tempfile.TemporaryDirectory(prefix="sagittarius-live-smoke-")
        self.addCleanup(self._tmp.cleanup)
        self.gate = gate
        self.paths = gate.paths_for(Path(self._tmp.name))
        for directory in (self.paths.root, self.paths.data_dir, self.paths.config_dir):
            directory.mkdir(parents=True, exist_ok=True)
        config = gate.config_from_env(os.environ)
        env = gate.isolated_env(os.environ, self.paths)
        self.runner = LiveSmokeProcessRunner(env, max_timeout_seconds=600.0)
        self.session = LiveSmokeSession(config, self.paths, self.runner, time.monotonic)
        self._stop_cleanup_added = False

    def _ensure_cleanup_registered(self) -> None:
        if not self._stop_cleanup_added:
            self.addCleanup(self.session.cleanup_stop_once)
            self._stop_cleanup_added = True

    def test_live_preflight_secret_name_and_workflow_readiness_read_only(self) -> None:
        self.session.preflight()
        self.assertFalse((self.paths.config_dir / "settings.json").exists())
        self.assertTrue(self.session.refs.default_branch)
        self.assertIsInstance(self.session.refs.workflow_on_default_branch, bool)

    def test_live_full_review_loop_smoke(self) -> None:
        self._ensure_cleanup_registered()
        session = self.session
        try:
            session.preflight()
            session.clone_workspace()
            session.open_smoke_pr()
            session.verify_subscription()
            first_pr, first_ledger = session.await_current_ledger(session.config.ledger_seconds)
            converged_ledger, converged_head = session.fix_and_converge(first_pr, first_ledger)
            report = session.verify_stop()
            session.assert_settings_untouched()
        except Exception as exc:
            self.fail(str(exc))
            return
        print("\n" + report + "\n")
        self.assertTrue(converged_ledger.is_converged_for(converged_head, converged_head))
        self.assertIn("converged", report)
        self.assertIn("unsubscribed", report)


class LiveSmokeOfflineUnitTest(unittest.TestCase):
    """Always-on offline unit tests for gate, env isolation, process runner, and safety guard."""

    def setUp(self) -> None:
        self.gate = LiveSmokeGate()

    def test_gate_requires_exact_flag_repo_and_secret_confirmation(self) -> None:
        valid = {
            LIVE_FLAG_VAR: "1",
            LIVE_REPO_VAR: "acme/disposable-demo",
            LIVE_SECRET_VAR: "1",
        }
        self.assertIsNone(self.gate.skip_reason(valid))
        for scenario in (
            {},
            {LIVE_FLAG_VAR: "1"},
            {LIVE_FLAG_VAR: "1", LIVE_REPO_VAR: "acme/disposable-demo"},
            {**valid, LIVE_FLAG_VAR: "true"},
            {**valid, LIVE_FLAG_VAR: "0"},
            {**valid, LIVE_SECRET_VAR: "true"},
            {**valid, LIVE_SECRET_VAR: "0"},
            {**valid, LIVE_REPO_VAR: "not-a-slug"},
            {**valid, LIVE_REPO_VAR: "a/b/c"},
            {**valid, LIVE_REPO_VAR: ""},
        ):
            with self.subTest(scenario=scenario):
                self.assertIsNotNone(self.gate.skip_reason(scenario))

    def test_config_timeout_bounds_clamp_never_zero_or_unbounded(self) -> None:
        base = {LIVE_FLAG_VAR: "1", LIVE_REPO_VAR: "acme/disposable-demo", LIVE_SECRET_VAR: "1"}
        self.assertEqual(1800.0, self.gate.config_from_env(base).total_seconds)
        for raw, expected in (("50", 600.0), ("0", 1800.0), ("-5", 1800.0), ("99999", 3600.0), ("abc", 1800.0), ("nan", 1800.0)):
            cfg = self.gate.config_from_env({**base, LIVE_TIMEOUT_VAR: raw})
            self.assertEqual(expected, cfg.total_seconds, raw)
            self.assertGreater(cfg.ledger_seconds, 0)

    def test_isolated_env_never_touches_real_settings_or_anthropic_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = self.gate.paths_for(root)
            base = dict(os.environ)
            base["ANTHROPIC_API_KEY"] = "sk-ant-should-not-be-passed"
            base[LIVE_FLAG_VAR] = "1"
            env = self.gate.isolated_env(base, paths)
            self.assertEqual(str(paths.data_dir), env["CLAUDE_PLUGIN_DATA"])
            self.assertEqual(str(paths.config_dir), env["CLAUDE_CONFIG_DIR"])
            self.assertEqual(str(PLUGIN_ROOT), env["CLAUDE_PLUGIN_ROOT"])
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            for var in LIVE_VARS:
                self.assertNotIn(var, env)
            self.assertNotIn(str(Path.home() / ".claude"), env["CLAUDE_CONFIG_DIR"])
            self.assertFalse((paths.config_dir / "settings.json").exists())

    def test_runner_rejects_nonpositive_or_nan_timeouts_before_spawning(self) -> None:
        runner = LiveSmokeProcessRunner(dict(os.environ))
        for bad in (0, -1.5, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                runner.run([sys.executable, "-c", "print(1)"], cwd=PLUGIN_ROOT, timeout_seconds=bad)
        self.assertEqual([], runner.calls)

    def test_runner_enforces_hard_timeout_and_kills_sleep_process(self) -> None:
        runner = LiveSmokeProcessRunner(dict(os.environ))
        start = time.monotonic()
        with self.assertRaises(LiveSmokeTimeoutError):
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=PLUGIN_ROOT,
                timeout_seconds=0.3,
            )
        self.assertLess(time.monotonic() - start, 10.0)

    def test_runner_guard_blocks_force_push_close_merge_secrets_and_billing_bypass(self) -> None:
        runner = LiveSmokeProcessRunner(dict(os.environ))
        forbidden = [
            ["git", "push", "--force", "origin", "HEAD:refs/heads/feature/issue-1-live-smoke"],
            ["git", "push", "--force-with-lease", "origin", "HEAD:refs/heads/feature/issue-1-live-smoke"],
            ["git", "push", "origin", "HEAD:refs/heads/develop"],
            ["git", "push", "origin", "HEAD"],
            ["git", "push", "--delete", "origin", "feature/issue-1-live-smoke"],
            ["git", "reset", "--hard", "HEAD~1"],
            ["git", "stash"],
            ["git", "commit", "--amend", "-m", "fix: amend"],
            ["gh", "pr", "close", "1"],
            ["gh", "pr", "merge", "1", "--squash"],
            ["gh", "pr", "comment", "1", "--body", "@claude review"],
            ["gh", "issue", "close", "1"],
            ["gh", "secret", "set", "ANTHROPIC_API_KEY"],
            ["gh", "api", "-X", "DELETE", "repos/acme/demo/pulls/1"],
            ["gh", "api", "-f", "body=@claude review", "repos/acme/demo/issues/1/comments"],
            ["python3", str(CLI_PATH), "sync"],
            ["python3", str(CLI_PATH), "review", "publish", "1"],
            ["python3", str(CLI_PATH), "review", "publish", "1", "--root", "/tmp", "--session-id", "s"],
        ]
        for argv in forbidden:
            with self.subTest(argv=argv):
                with self.assertRaises(LiveSmokeSafetyError):
                    runner.run(argv, cwd=PLUGIN_ROOT, timeout_seconds=5.0)
        self.assertEqual([], runner.calls)

        allowed = [
            ["git", "push", "-u", "origin", "HEAD:refs/heads/feature/issue-42-live-smoke"],
            ["gh", "pr", "create", "--repo", "acme/demo", "--base", "develop"],
            ["gh", "secret", "list", "--repo", "acme/demo", "--json", "name"],
            ["gh", "api", "user"],
            [sys.executable, str(CLI_PATH), "review", "publish", "1", "--root", "/tmp", "--session-id", "s", "--no-wait"],
        ]
        for argv in allowed:
            runner.assert_safe_argv(argv)


class LiveSmokeStaticContractTest(unittest.TestCase):
    """Always-on static guarantees: switch never in Makefile/CI, no secret reads, AST timeouts."""

    def test_live_switch_never_wired_into_makefile_or_ci_workflows(self) -> None:
        makefile = (PLUGIN_ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertNotIn("SAGITTARIUS_LIVE", makefile)
        yaml_paths = list((PLUGIN_ROOT / ".github" / "workflows").glob("*.yml")) + list(
            (PLUGIN_ROOT / "assets" / "workflows").glob("*.yml")
        )
        self.assertTrue(yaml_paths)
        for path in yaml_paths:
            self.assertNotIn("SAGITTARIUS_LIVE", path.read_text(encoding="utf-8"), str(path))

    def test_module_ast_has_explicit_timeouts_no_shell_and_no_anthropic_key_reads(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(MODULE_PATH))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    self.assertNotEqual(kw.arg, "shell", "shell keyword forbidden in smoke module")
                if (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                ):
                    if node.func.attr == "Popen":
                        self.assertTrue(
                            any(k.arg == "start_new_session" for k in node.keywords),
                            "subprocess.Popen must use start_new_session=True for group-kill timeouts",
                        )
                    elif node.func.attr in ("run", "call", "check_call", "check_output"):
                        self.assertTrue(
                            any(k.arg == "timeout" for k in node.keywords),
                            f"subprocess.{node.func.attr} without explicit timeout keyword",
                        )
                if isinstance(node.func, ast.Attribute) and node.func.attr == "communicate":
                    self.assertTrue(
                        any(k.arg == "timeout" for k in node.keywords),
                        "Popen.communicate must pass explicit timeout keyword",
                    )
                if isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "getenv"):
                    if node.args and isinstance(node.args[0], ast.Constant):
                        self.assertNotEqual("ANTHROPIC_API_KEY", node.args[0].value)
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and isinstance(node.slice, ast.Constant):
                self.assertNotEqual("ANTHROPIC_API_KEY", node.slice.value)
        self.assertNotIn(("secret", "set"), ALLOWED_GH_PAIRS)


class LiveAiReviewDefaultSentinelTest(unittest.TestCase):
    """Proves default/partial opt-in environments skip all live tests with zero side effects."""

    def _run_live_suite(self, overrides: dict[str, str]) -> tuple[unittest.TestResult, dict[str, mock.Mock]]:
        clean = {k: v for k, v in os.environ.items() if not k.startswith("SAGITTARIUS_LIVE_")}
        clean.update(overrides)
        mocks = {
            "popen": mock.Mock(side_effect=AssertionError("Popen forbidden on skipped path")),
            "run": mock.Mock(side_effect=AssertionError("subprocess.run forbidden on skipped path")),
            "socket": mock.Mock(side_effect=AssertionError("socket.socket forbidden on skipped path")),
            "connect": mock.Mock(side_effect=AssertionError("socket.create_connection forbidden on skipped path")),
            "urlopen": mock.Mock(side_effect=AssertionError("urlopen forbidden on skipped path")),
            "tmpdir": mock.Mock(side_effect=AssertionError("TemporaryDirectory forbidden on skipped path")),
            "open": mock.Mock(side_effect=AssertionError("builtins.open forbidden on skipped path")),
            "io_open": mock.Mock(side_effect=AssertionError("io.open forbidden on skipped path")),
        }
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(LiveAiReviewSmokeTest)
        with mock.patch.dict(os.environ, clean, clear=True):
            with (
                mock.patch("subprocess.Popen", mocks["popen"]),
                mock.patch("subprocess.run", mocks["run"]),
                mock.patch("socket.socket", mocks["socket"]),
                mock.patch("socket.create_connection", mocks["connect"]),
                mock.patch("urllib.request.urlopen", mocks["urlopen"]),
                mock.patch("tempfile.TemporaryDirectory", mocks["tmpdir"]),
                mock.patch("builtins.open", mocks["open"]),
                mock.patch("io.open", mocks["io_open"]),
            ):
                result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        return result, mocks

    def test_sentinel_mocks_themselves_are_live_and_raise(self) -> None:
        with mock.patch("socket.create_connection", mock.Mock(side_effect=AssertionError("boom"))):
            with self.assertRaises(AssertionError):
                socket.create_connection(("127.0.0.1", 1))

    def test_all_unconfirmed_scenarios_skip_cleanly_with_zero_subprocess_network_or_io(self) -> None:
        expected_count = len(unittest.defaultTestLoader.getTestCaseNames(LiveAiReviewSmokeTest))
        self.assertGreaterEqual(expected_count, 2)
        scenarios = (
            {},
            {LIVE_FLAG_VAR: "1"},
            {LIVE_FLAG_VAR: "1", LIVE_REPO_VAR: "acme/disposable"},
            {LIVE_FLAG_VAR: "1", LIVE_REPO_VAR: "acme/disposable", LIVE_SECRET_VAR: "true"},
            {LIVE_FLAG_VAR: "yes", LIVE_REPO_VAR: "acme/disposable", LIVE_SECRET_VAR: "1"},
            {LIVE_FLAG_VAR: "1", LIVE_REPO_VAR: "bad-slug", LIVE_SECRET_VAR: "1"},
        )
        env_before = dict(os.environ)
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                result, mocks = self._run_live_suite(scenario)
                self.assertEqual(expected_count, result.testsRun)
                self.assertEqual(expected_count, len(result.skipped))
                self.assertEqual([], result.failures)
                self.assertEqual([], result.errors)
                for name, sentinel in mocks.items():
                    self.assertFalse(sentinel.called, f"sentinel {name} was called for {scenario}")
        self.assertEqual(env_before, dict(os.environ))

    def test_unittest_discover_cli_default_discovery_skips_without_invoking_gh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh_log = root / "gh-called.log"
            fake_gh = bin_dir / "gh"
            fake_gh.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$@\" >> {gh_log}\n"
                "exit 99\n",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if not k.startswith("SAGITTARIUS_LIVE_")}
            env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "/usr/bin:/bin")
            env["CLAUDE_PLUGIN_DATA"] = str(root / "data")
            env["CLAUDE_CONFIG_DIR"] = str(root / "cfg")
            env["HOME"] = str(root / "home")
            Path(env["CLAUDE_PLUGIN_DATA"]).mkdir()
            Path(env["CLAUDE_CONFIG_DIR"]).mkdir()
            Path(env["HOME"]).mkdir()
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    "tests",
                    "-t",
                    ".",
                    "-p",
                    "test_review_live_smoke.py",
                    "-k",
                    "LiveAiReviewSmokeTest",
                    "-v",
                ],
                cwd=str(PLUGIN_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
            self.assertIn("OK (skipped=", proc.stderr + proc.stdout)
            self.assertFalse(gh_log.exists(), "fake gh must never be invoked in default discovery")
            self.assertFalse((Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json").exists())
            self.assertFalse((Path(env["CLAUDE_PLUGIN_DATA"]) / "review-loops.json").exists())


HEAD_ONE = "1" * 40
HEAD_TWO = "2" * 40


class ScriptedClock:
    def __init__(self) -> None:
        self.value = 100_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class ScriptedRunner:
    """Offline fake process port that still runs the real safety argv guard on every call."""

    def __init__(self, handler: Callable[[list[str]], LiveSmokeOutput]) -> None:
        self.handler = handler
        self.calls: list[tuple[list[str], float]] = []
        self.guard = LiveSmokeProcessRunner({}, max_timeout_seconds=600.0)

    def run(
        self,
        argv: list[str],
        cwd: Path,
        timeout_seconds: float,
        input_bytes: bytes | None = None,
    ) -> LiveSmokeOutput:
        self.guard.assert_safe_argv(argv)
        if timeout_seconds <= 0 or timeout_seconds > 600:
            raise ValueError(f"scripted runner got invalid timeout {timeout_seconds}")
        self.calls.append((list(argv), float(timeout_seconds)))
        return self.handler(list(argv))

    def review_verbs(self) -> list[str]:
        verbs: list[str] = []
        for argv, _ in self.calls:
            if str(CLI_PATH) in argv and "review" in argv:
                idx = argv.index("review")
                verbs.append(argv[idx + 1])
        return verbs


class ScriptedGateway:
    """Offline fake read-only gateway returning mutable in-memory PR/comment fixtures."""

    def __init__(self) -> None:
        self.pr = ReviewPr(
            number=7,
            url="https://github.com/acme/disposable/pull/7",
            repo="acme/disposable",
            state="OPEN",
            is_draft=False,
            head_branch="feature/issue-99-live-smoke",
            base_branch="develop",
            head_sha=HEAD_ONE,
            head_repo="acme/disposable",
            labels=(SUBSCRIPTION_LABEL,),
        )
        self.comments: list[IssueComment] = []
        self.identity = ReviewIdentity(viewer_login="octocat", bot_login="github-actions[bot]")

    def pull_request(self, repo: str, target: str) -> ReviewPr:
        return self.pr

    def issue_comments(self, repo: str, pr_number: int) -> list[IssueComment]:
        return list(self.comments)

    def review_identity(self, repo: str) -> ReviewIdentity:
        return self.identity

    def check_auth(self) -> ReviewIdentity:
        return self.identity

    def viewer_permission(self, repo: str, login: str) -> str:
        return "admin"

    def pr_checks(self, repo: str, pr_number: int) -> list:
        return []


class LiveSmokeOrchestrationOfflineTest(unittest.TestCase):
    """Offline simulated orchestration proving timeout, single-fix, and stop-once guards."""

    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        gate = LiveSmokeGate()
        self.paths = gate.paths_for(Path(self.tmp_ctx.name))
        for d in (self.paths.root, self.paths.worktree, self.paths.data_dir, self.paths.config_dir, self.paths.worktree / "src"):
            d.mkdir(parents=True, exist_ok=True)
        (self.paths.worktree / SEEDED_REL_PATH).write_text(SEEDED_HANDLER_V1, encoding="utf-8")
        self.gw = ScriptedGateway()
        self.clock_box = ScriptedClock()
        self.stopped = False
        self.config = LiveSmokeConfig(
            repo="acme/disposable",
            total_seconds=1200.0,
            ledger_seconds=600.0,
            converge_seconds=600.0,
        )

    def seed_sticky(self, head_sha: str, status: str, findings: list[dict] | None = None) -> None:
        payload = {
            "version": 1,
            "round": 1 if head_sha == HEAD_ONE else 2,
            "last_reviewed_head_sha": head_sha,
            "status": status,
            "findings": findings if findings is not None else [],
            "review_rules_sha": head_sha,
        }
        token = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
        body = f"{SUMMARY_MARKER}\n## AI Review Summary\n<!-- claude-review-ledger:v1:{token} -->\n"
        self.gw.comments = [
            c for c in self.gw.comments if not c.body.startswith(SUMMARY_MARKER)
        ] + [
            IssueComment(
                id=900,
                author="github-actions[bot]",
                body=body,
                url="https://github.com/acme/disposable/pull/7#issuecomment-900",
            )
        ]

    def make_session(self, handler: Callable[[list[str]], LiveSmokeOutput]) -> LiveSmokeSession:
        runner = ScriptedRunner(handler)
        session = LiveSmokeSession(
            self.config, self.paths, runner, self.clock_box, github=self.gw  # type: ignore[arg-type]
        )
        session.refs.pr_number = 7
        session.refs.pr_url = self.gw.pr.url
        session.refs.branch = self.gw.pr.head_branch
        session.refs.initial_head_sha = HEAD_ONE
        return session

    def common_cli_response(self, argv: list[str]) -> LiveSmokeOutput | None:
        if str(CLI_PATH) not in argv:
            return None
        verb = argv[argv.index("review") + 1]
        if verb == "status":
            text = "本地循环状态: stopped（已停止终态）" if self.stopped else "本地循环状态: watching（评审等待中）"
            return LiveSmokeOutput(0, text)
        if verb == "stop":
            self.stopped = True
            self.gw.pr = replace(self.gw.pr, labels=())
            self.gw.comments = list(self.gw.comments) + [
                IssueComment(
                    id=901,
                    author="octocat",
                    body="@claude review stop",
                    url="https://github.com/acme/disposable/pull/7#issuecomment-901",
                )
            ]
            current_head = self.gw.pr.head_sha
            self.seed_sticky(current_head, "unsubscribed")
            return LiveSmokeOutput(
                0,
                "label 已移除（claude-review:auto 已确认不在 PR 上）、远端增量复审已停止；远端 sticky Ledger 已确认为 unsubscribed",
            )
        return None

    def happy_handler(self, argv: list[str]) -> LiveSmokeOutput:
        common = self.common_cli_response(argv)
        if common is not None:
            return common
        if argv[:2] == ["git", "diff"]:
            return LiveSmokeOutput(0, f"{SEEDED_REL_PATH}\n")
        if argv[:2] == ["git", "rev-parse"]:
            return LiveSmokeOutput(0, self.gw.pr.head_sha + "\n")
        verb = argv[argv.index("review") + 1]
        if verb == "attach":
            self.gw.comments = list(self.gw.comments) + [
                IssueComment(
                    id=100,
                    author="octocat",
                    body="@claude review always",
                    url="https://github.com/acme/disposable/pull/7#issuecomment-100",
                )
            ]
            return LiveSmokeOutput(0, "attached")
        if verb == "wait" and self.gw.pr.head_sha == HEAD_ONE:
            self.seed_sticky(
                HEAD_ONE,
                "active",
                [{"severity": "Important", "summary": "discount percent not divided by 100", "path": SEEDED_REL_PATH, "line": 8}],
            )
            return LiveSmokeOutput(2, "", "open Important wake")
        if verb == "prepare":
            return LiveSmokeOutput(0, "是否进入 fixing: 是")
        if verb == "verify":
            return LiveSmokeOutput(0, "verification ok")
        if verb == "publish":
            self.gw.pr = replace(self.gw.pr, head_sha=HEAD_TWO)
            self.seed_sticky(HEAD_TWO, "converged")
            return LiveSmokeOutput(0, "published")
        return LiveSmokeOutput(0, "")

    def escalated_handler(self, argv: list[str]) -> LiveSmokeOutput:
        common = self.common_cli_response(argv)
        if common is not None:
            return common
        if argv[:2] == ["git", "diff"]:
            return LiveSmokeOutput(0, f"{SEEDED_REL_PATH}\n")
        if argv[:2] == ["git", "rev-parse"]:
            return LiveSmokeOutput(0, self.gw.pr.head_sha + "\n")
        verb = argv[argv.index("review") + 1]
        if verb == "attach":
            self.gw.comments = list(self.gw.comments) + [
                IssueComment(id=100, author="octocat", body="@claude review always")
            ]
            return LiveSmokeOutput(0, "attached")
        if verb == "wait" and self.gw.pr.head_sha == HEAD_ONE:
            self.seed_sticky(
                HEAD_ONE,
                "active",
                [{"severity": "Important", "summary": "bug", "path": SEEDED_REL_PATH, "line": 8}],
            )
            return LiveSmokeOutput(2, "", "important wake")
        if verb == "publish":
            self.gw.pr = replace(self.gw.pr, head_sha=HEAD_TWO)
            self.seed_sticky(HEAD_TWO, "escalated")
            return LiveSmokeOutput(0, "published")
        return LiveSmokeOutput(0, "ok")

    def test_simulated_happy_path_runs_chain_once_and_stop_is_not_repeated(self) -> None:
        session = self.make_session(self.happy_handler)
        session.verify_subscription()
        first_pr, first_ledger = session.await_current_ledger(self.config.ledger_seconds)
        self.assertEqual(HEAD_ONE, first_ledger.last_reviewed_head_sha)
        converged_ledger, converged_head = session.fix_and_converge(first_pr, first_ledger)
        report = session.verify_stop()
        with mock.patch("sys.stderr", new=io.StringIO()):
            session.cleanup_stop_once()
            session.cleanup_stop_once()

        self.assertEqual(HEAD_TWO, converged_head)
        self.assertTrue(converged_ledger.is_converged_for(HEAD_TWO, HEAD_TWO))
        verbs = session.runner.review_verbs()  # type: ignore[attr-defined]
        self.assertEqual(1, verbs.count("attach"))
        self.assertEqual(1, verbs.count("prepare"))
        self.assertEqual(1, verbs.count("verify"))
        self.assertEqual(1, verbs.count("publish"))
        self.assertEqual(1, verbs.count("stop"))
        self.assertLess(verbs.index("prepare"), verbs.index("verify"))
        self.assertLess(verbs.index("verify"), verbs.index("publish"))
        self.assertLess(verbs.index("publish"), verbs.index("stop"))
        self.assertEqual("OPEN", self.gw.pr.state)
        self.assertIn("unsubscribed", report)
        self.assertIn("converged", report)

    def test_simulated_escalation_after_single_fix_never_retries_and_cleanup_stops_once(self) -> None:
        session = self.make_session(self.escalated_handler)
        session.verify_subscription()
        first_pr, first_ledger = session.await_current_ledger(self.config.ledger_seconds)
        with self.assertRaises(LiveSmokeStepError):
            session.fix_and_converge(first_pr, first_ledger)
        with mock.patch("sys.stderr", new=io.StringIO()):
            session.cleanup_stop_once()
            session.cleanup_stop_once()

        runner = session.runner  # type: ignore[assignment]
        verbs = runner.review_verbs()
        self.assertEqual(1, verbs.count("publish"))
        self.assertEqual(1, verbs.count("prepare"))
        self.assertEqual(1, verbs.count("stop"), "cleanup must attempt stop at most once without retry")
        self.assertEqual("OPEN", self.gw.pr.state)
        self.assertEqual(SUBSCRIPTION_LABEL in self.gw.pr.labels, False)

    def test_overall_deadline_blocks_new_stages_and_diagnostics_never_trigger_paid_commands(self) -> None:
        session = self.make_session(self.happy_handler)
        session.refs.pr_number = 7
        self.clock_box.advance(99999.0)
        with self.assertRaises(LiveSmokeTimeoutError):
            session.run_cmd(["git", "status"])
        runner = session.runner  # type: ignore[assignment]
        with mock.patch("sys.stderr", new=io.StringIO()):
            session.cleanup_stop_once()
            session.cleanup_stop_once()
        self.assertEqual([], runner.review_verbs(), "after deadline only read-only diagnostics run; no paid CLI calls")
        for argv, timeout_s in runner.calls:
            self.assertGreater(timeout_s, 0)
            self.assertNotIn("publish", argv)


class PreflightJsonRunner:
    """Offline process fake returning JSON for the real GhReviewGateway + GhPortRunner path."""

    def __init__(self) -> None:
        self.guard = LiveSmokeProcessRunner({}, max_timeout_seconds=600.0)
        self.calls: list[list[str]] = []

    def run(
        self,
        argv: list[str],
        cwd: Path | None,
        timeout_seconds: float,
        input_bytes: bytes | None = None,
    ) -> LiveSmokeOutput:
        self.guard.assert_safe_argv(argv)
        if timeout_seconds <= 0 or timeout_seconds > 600:
            raise ValueError(f"bad timeout {timeout_seconds}")
        self.calls.append(list(argv))
        rest = argv[1:]
        if rest[:1] == ["auth"]:
            return LiveSmokeOutput(0, "Logged in to github.com")
        if rest == ["api", "user"]:
            return LiveSmokeOutput(0, json.dumps({"login": "octocat"}))
        if any("collaborators/" in part for part in rest):
            return LiveSmokeOutput(0, json.dumps({"permission": "admin"}))
        if rest[:1] == ["secret"]:
            return LiveSmokeOutput(0, json.dumps([{"name": "ANTHROPIC_API_KEY"}]))
        if rest[:1] == ["repo"]:
            return LiveSmokeOutput(
                0,
                json.dumps({"nameWithOwner": "acme/disposable", "defaultBranchRef": {"name": "main"}}),
            )
        if rest and rest[0] == "api":
            if "branches/develop" in rest[1]:
                return LiveSmokeOutput(0, json.dumps({"name": "develop"}))
            if "ref=develop" in rest[1]:
                return LiveSmokeOutput(0, json.dumps({"name": "claude-review.yml"}))
            return LiveSmokeOutput(1, "", "HTTP 404 Not Found")
        return LiveSmokeOutput(1, "", f"unexpected argv in offline preflight fake: {argv}")


class LiveSmokeGatewayAdapterOfflineTest(unittest.TestCase):
    def test_preflight_via_real_gh_gateway_and_runner_guard_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = LiveSmokeGate().paths_for(Path(tmp))
            paths.root.mkdir(parents=True, exist_ok=True)
            config = LiveSmokeConfig(repo="acme/disposable")
            runner = PreflightJsonRunner()
            gateway = GhReviewGateway(GhPortRunner(runner, 20.0))  # type: ignore[arg-type]
            session = LiveSmokeSession(
                config, paths, runner, time.monotonic, github=gateway  # type: ignore[arg-type]
            )
            session.preflight()
            session.assert_settings_untouched()
            self.assertEqual("main", session.refs.default_branch)
            self.assertFalse(session.refs.workflow_on_default_branch)
            self.assertTrue(any("待命令 workflow 同步" in note for note in session.refs.notes))
            self.assertTrue(any(argv[1:2] == ["secret"] for argv in runner.calls))
            self.assertTrue(all("--json" in argv or argv[1] == "api" or argv[1] == "auth" or argv[1] == "repo" for argv in runner.calls))
            self.assertFalse(any("ANTHROPIC_API_KEY=" in " ".join(argv) for argv in runner.calls))


if __name__ == "__main__":
    unittest.main()

