from __future__ import annotations

import json
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.config import GitFlowConfigLoader
from adapters.init_guard import GitFlowGuard
from adapters.process import SubprocessRunner
from bootstrap.model import (
    BootstrapError,
    BootstrapPortError,
    BootstrapUsageError,
    CheckResult,
    CheckState,
    InitOptions,
    InitStage,
    InitSummary,
    IssueInfo,
    LifecycleRequest,
    PermissionReport,
    PortErrorKind,
    PullRequestInfo,
    PullRequestState,
    RulesetDetails,
    RulesetSummary,
)
from bootstrap.repository import FlowGuard
from bootstrap.use_case import InitializeRepository, LocalInitProbe
from gitflow.model import GitFlowRules
from pythonlint.repository import CommandResult


@dataclass
class CallLog:
    entries: list[tuple[str, str, str]] = field(default_factory=list)

    def record(self, channel: str, name: str, detail: str = "") -> None:
        self.entries.append((channel, name, detail))

    def names(self) -> list[str]:
        return [f"{ch}.{name}" for ch, name, _ in self.entries]

    def count(self, channel: str, name: str) -> int:
        return sum(1 for ch, n, _ in self.entries if ch == channel and n == name)


@dataclass
class FakeState:
    git_root: Path = Path("/virtual/repo")
    remote_urls: tuple[str, ...] = ("https://github.com/acme/demo.git",)
    repo: str | None = "acme/demo"
    default_branch: str = "main"
    default_sha: str = "sha-main-1"
    develop_sha: str | None = None
    push_allowed: bool = True
    authenticated: bool = True
    issue: IssueInfo | None = None
    next_issue_number: int = 42
    pull_request: PullRequestInfo | None = None
    next_pr_number: int = 77
    check_results: list[CheckResult] = field(default_factory=lambda: [CheckResult(CheckState.SUCCESS, "ok")])
    branch_sha: dict[str, str] = field(default_factory=dict)
    ruleset_bodies: dict[str, dict] = field(default_factory=dict)
    ruleset_configs: dict[int, dict] = field(default_factory=dict)
    next_ruleset_id: int = 500
    fail_push: bool = False
    fail_rulesets_403: bool = False
    ref_files: set[tuple[str, str]] = field(default_factory=set)
    remote_default_files: set[tuple[str, str]] = field(default_factory=set)
    remote_file_contents: dict[tuple[str, str], str] = field(default_factory=dict)
    last_pushed_checkout: str = ""
    issue_candidates_override: list[IssueInfo] | None = None
    pr_candidates_override: list[PullRequestInfo] | None = None
    has_secret: bool = True
    fail_secret_403: bool = False


class FakeGit:
    def __init__(self, log: CallLog, state: FakeState, files: FakeRepoFiles) -> None:
        self.log = log
        self.state = state
        self.files = files

    def top_level(self, start: Path) -> Path | None:
        self.log.record("git", "top_level", str(start))
        return self.state.git_root

    def remote_urls(self, root: Path) -> list[str]:
        self.log.record("git", "remote_urls", str(root))
        return list(self.state.remote_urls)

    def current_branch(self, root: Path) -> str | None:
        return "main"

    def local_branch_exists(self, root: Path, branch: str) -> bool:
        self.log.record("git", "local_branch_exists", branch)
        return branch == "develop" and self.state.develop_sha is not None

    def ref_file_exists(self, root: Path, ref: str, rel_path: str) -> bool:
        self.log.record("git", "ref_file_exists", f"{ref}:{rel_path}")
        return (ref, rel_path) in self.state.ref_files

    def fetch_origin(self, root: Path) -> None:
        self.log.record("git", "fetch_origin", str(root))

    def prepare_feature_checkout(self, root: Path, branch: str, base_remote_ref: str) -> Path:
        self.log.record("git", "prepare_feature_checkout", f"{branch}@{base_remote_ref}")
        checkout = Path("/virtual/worktrees") / branch
        self.files.present.add((str(checkout), ".git"))
        return checkout

    def prepare_develop_checkout(self, root: Path, develop_ref: str) -> Path:
        self.log.record("git", "prepare_develop_checkout", develop_ref)
        checkout = Path("/virtual/develop-checkout")
        self.files.present.add((str(checkout), ".github/sagittarius/lifecycle.py"))
        return checkout

    def remove_worktree(self, root: Path, checkout: Path) -> None:
        self.log.record("git", "remove_worktree", str(checkout))

    def stage_and_commit(self, checkout: Path, rel_paths: Sequence[str], message: str) -> bool:
        self.log.record("git", "stage_and_commit", f"{message}|{','.join(rel_paths)}")
        return True

    def push_branch(self, checkout: Path, branch: str, remote: str = "origin") -> None:
        self.log.record("git", "push_branch", f"{remote}:{branch}")
        if self.state.fail_push:
            raise BootstrapPortError(
                "git push",
                "HTTP 403: refusing to allow an OAuth App to create or update workflow without `workflow` scope",
                status_code=403,
            )
        self.state.last_pushed_checkout = str(checkout)

    def sync_local_develop(self, root: Path, develop_branch: str) -> str:
        self.log.record("git", "sync_local_develop", develop_branch)
        return "local develop fast-forwarded"


class FakeRepoFiles:
    def __init__(self, log: CallLog) -> None:
        self.log = log
        self.present: set[tuple[str, str]] = set()
        self.written: list[dict[str, str]] = []
        self.contents_by_checkout: dict[str, dict[str, str]] = {}

    def write_files(self, checkout: Path, files: Mapping[str, str]) -> None:
        self.log.record("files", "write_files", ",".join(sorted(files)))
        self.written.append(dict(files))
        self.contents_by_checkout.setdefault(str(checkout), {}).update(files)
        for rel in files:
            self.present.add((str(checkout), rel))

    def exists(self, root: Path, rel_path: str) -> bool:
        self.log.record("files", "exists", rel_path)
        return (str(root), rel_path) in self.present

    def read_text(self, root: Path, rel_path: str) -> str | None:
        self.log.record("files", "read_text", rel_path)
        if (str(root), rel_path) not in self.present:
            return None
        for files_map in reversed(self.contents_by_checkout.values()):
            if rel_path in files_map:
                return files_map[rel_path]
        return "# sagittarius-ai-review-asset-version: 1\n" if "claude-review" in rel_path else "name: ci\n"


class FakeGitHub:
    def __init__(self, log: CallLog, state: FakeState, files: FakeRepoFiles) -> None:
        self.log = log
        self.state = state
        self.files = files

    def resolve_repo(self, remote_urls: Sequence[str]) -> str | None:
        self.log.record("github", "resolve_repo", ",".join(remote_urls))
        return self.state.repo

    def check_auth(self) -> None:
        self.log.record("github", "check_auth")
        if not self.state.authenticated:
            raise BootstrapPortError(
                "gh auth status",
                "not logged in to any GitHub hosts",
                kind=PortErrorKind.AUTH_REQUIRED,
            )

    def permissions(self, repo: str) -> PermissionReport:
        self.log.record("github", "permissions", repo)
        return PermissionReport(push=self.state.push_allowed, admin=True, scopes=())

    def default_branch(self, repo: str) -> tuple[str, str]:
        self.log.record("github", "default_branch", repo)
        return self.state.default_branch, self.state.default_sha

    def remote_branch_sha(self, repo: str, branch: str) -> str | None:
        self.log.record("github", "remote_branch_sha", branch)
        if branch == "develop":
            return self.state.develop_sha
        return self.state.branch_sha.get(branch)

    def create_remote_ref(self, repo: str, ref: str, sha: str) -> None:
        self.log.record("github", "create_remote_ref", f"{ref}@{sha}")
        branch = ref.removeprefix("refs/heads/")
        self.state.branch_sha[branch] = sha
        if branch == "develop":
            self.state.develop_sha = sha
            source = self.state.default_branch
            copied_files = [rel for (b, rel) in self.state.remote_default_files if b == source]
            for rel in copied_files:
                self.state.remote_default_files.add(("develop", rel))
            for (b, rel), content in list(self.state.remote_file_contents.items()):
                if b == source:
                    self.state.remote_file_contents[("develop", rel)] = content

    def default_branch_file_exists(self, repo: str, branch: str, rel_path: str) -> bool:
        self.log.record("github", "default_branch_file_exists", f"{branch}:{rel_path}")
        return (branch, rel_path) in self.state.remote_default_files

    def branch_file_content(self, repo: str, branch: str, rel_path: str) -> str | None:
        self.log.record("github", "branch_file_content", f"{branch}:{rel_path}")
        return self.state.remote_file_contents.get((branch, rel_path))

    def has_actions_secret(self, repo: str, name: str) -> bool:
        self.log.record("github", "has_actions_secret", f"{repo}:{name}")
        if self.state.fail_secret_403:
            raise BootstrapPortError(
                "gh secret list",
                "Resource not accessible by integration (HTTP 403)",
                status_code=403,
            )
        return self.state.has_secret

    def issue_candidates(self, repo: str, marker: str) -> list[IssueInfo]:
        self.log.record("github", "issue_candidates", marker)
        if self.state.issue_candidates_override is not None:
            return list(self.state.issue_candidates_override)
        return [self.state.issue] if self.state.issue is not None else []

    def create_issue(self, repo: str, title: str, body: str) -> IssueInfo:
        self.log.record("github", "create_issue", title)
        self.state.issue = IssueInfo(
            number=self.state.next_issue_number,
            state="OPEN",
            url=f"https://github.com/{repo}/issues/{self.state.next_issue_number}",
        )
        return self.state.issue

    def issue_info(self, repo: str, number: int) -> IssueInfo:
        if self.state.issue is None:
            return IssueInfo(number=number, state="OPEN")
        return self.state.issue

    def pull_request_candidates(self, repo: str, head: str, base: str) -> list[PullRequestInfo]:
        self.log.record("github", "pull_request_candidates", f"{head}->{base}")
        if self.state.pr_candidates_override is not None:
            return list(self.state.pr_candidates_override)
        return [self.state.pull_request] if self.state.pull_request is not None else []

    def create_pull_request(
        self, repo: str, head: str, base: str, title: str, body: str
    ) -> PullRequestInfo:
        self.log.record("github", "create_pull_request", f"{head}->{base}:{body}")
        self.state.pull_request = PullRequestInfo(
            number=self.state.next_pr_number,
            state=PullRequestState.OPEN,
            head=head,
            base=base,
            url=f"https://github.com/{repo}/pull/{self.state.next_pr_number}",
        )
        self.state.branch_sha[head] = "sha-branch-tip"
        return self.state.pull_request

    def pull_request_info(self, repo: str, number: int) -> PullRequestInfo:
        pr = self.state.pull_request
        if pr is not None and pr.number == number:
            return pr
        return PullRequestInfo(number=number, state=PullRequestState.OPEN)

    def wait_for_check(
        self,
        repo: str,
        pr_number: int,
        check_name: str,
        timeout_seconds: int,
        poll_interval_seconds: float,
    ) -> CheckResult:
        self.log.record("github", "wait_for_check", f"{pr_number}:{check_name}:{timeout_seconds}")
        if self.state.check_results:
            return self.state.check_results.pop(0)
        return CheckResult(CheckState.SUCCESS, "ok")

    def merge_pull_request(
        self, repo: str, number: int, method: str, cwd: Path | None = None
    ) -> None:
        self.log.record("github", "merge_pull_request", f"{number}:{method}:cwd={cwd}")
        pr = self.state.pull_request
        head_branch = pr.head if pr is not None and pr.number == number else ""
        merged = PullRequestInfo(
            number=number,
            state=PullRequestState.MERGED,
            head=head_branch,
            base="develop",
            url=pr.url if pr is not None and pr.number == number else "",
        )
        self.state.pull_request = merged
        self.state.develop_sha = "sha-merged-develop"
        for rel, content in self.files.contents_by_checkout.get(self.state.last_pushed_checkout, {}).items():
            self.state.remote_default_files.add(("develop", rel))
            self.state.remote_file_contents[("develop", rel)] = content

    def set_delete_branch_on_merge(self, repo: str, enabled: bool) -> None:
        self.log.record("github", "set_delete_branch_on_merge", json.dumps({"delete_branch_on_merge": enabled}))

    def list_rulesets(self, repo: str) -> list[RulesetSummary]:
        self.log.record("github", "list_rulesets", repo)
        if self.state.fail_rulesets_403:
            raise BootstrapPortError("gh api rulesets", "HTTP 403 Resource not accessible", status_code=403)
        return [
            RulesetSummary(ruleset_id=rid, name=cfg["name"])
            for rid, cfg in self.state.ruleset_configs.items()
        ]

    def get_ruleset(self, repo: str, ruleset_id: int) -> RulesetDetails:
        self.log.record("github", "get_ruleset", str(ruleset_id))
        body = self.state.ruleset_configs[ruleset_id]
        return RulesetDetails(ruleset_id=ruleset_id, name=body["name"], body=body)

    def create_ruleset(self, repo: str, body: Mapping[str, object]) -> None:
        self.log.record("github", "create_ruleset", json.dumps(dict(body), sort_keys=True))
        if self.state.fail_rulesets_403:
            raise BootstrapPortError("gh api rulesets POST", "HTTP 403 Resource not accessible", status_code=403)
        parsed = dict(body)
        rid = self.state.next_ruleset_id
        self.state.next_ruleset_id += 1
        stored = dict(parsed)
        stored["id"] = rid
        self.state.ruleset_configs[rid] = stored

    def update_ruleset(self, repo: str, ruleset_id: int, body: Mapping[str, object]) -> None:
        self.log.record("github", "update_ruleset", f"{ruleset_id}:{json.dumps(dict(body), sort_keys=True)}")
        parsed = dict(body)
        parsed["id"] = ruleset_id
        self.state.ruleset_configs[ruleset_id] = parsed


class FakeCommandRunner:
    def __init__(self, log: CallLog, returncode: int = 0) -> None:
        self.log = log
        self.returncode = returncode
        self.argvs: list[list[str]] = []
        self.argv_builder = SubprocessRunner()

    def run_lifecycle(self, request: LifecycleRequest) -> CommandResult:
        args = self.argv_builder.lifecycle_argv(request)
        self.log.record("runner", "run", " ".join(args))
        self.argvs.append(args)
        return CommandResult(returncode=self.returncode, stdout=b"", stderr=b"boom" if self.returncode else b"")


class FakeSecretGateStore:
    def __init__(self) -> None:
        self.disabled: dict[str, bool] = {}
        self.writes: list[tuple[str, bool]] = []

    def set_secret_disabled(self, repo: str, disabled: bool) -> None:
        self.disabled[repo] = disabled
        self.writes.append((repo, disabled))

    def is_secret_disabled(self, repo: str) -> bool:
        return self.disabled.get(repo, False)


class FakeViolatingGuard:
    def is_github_url(self, url: str) -> bool:
        return True

    def check_branch(self, branch: str) -> list[str]:
        return []

    def check_commit(self, branch: str, message: str) -> list[str]:
        return []

    def check_push(self, branch: str, remote_branch: str) -> list[str]:
        return []

    def check_pull_request(self, head: str, base: str, body: str) -> list[str]:
        return ["GF401 simulated missing link"]

    def check_merge(self, head: str, base: str, method: str, delete_branch: bool) -> list[str]:
        return []


class Harness:
    def __init__(self) -> None:
        self.log = CallLog()
        self.state = FakeState()
        self.files = FakeRepoFiles(self.log)
        self.git = FakeGit(self.log, self.state, self.files)
        self.github = FakeGitHub(self.log, self.state, self.files)
        self.runner = FakeCommandRunner(self.log)
        self.catalog = CiAssetCatalog()
        self.secret_gate = FakeSecretGateStore()

    def use_case(self, guard: FlowGuard | None = None, progress=None) -> InitializeRepository:
        return InitializeRepository(
            self.git,
            self.github,
            self.catalog,
            self.files,
            self.runner,
            guard if guard is not None else GitFlowGuard(GitFlowRules(GitFlowConfigLoader().load())),
            progress=progress,
            secret_gate=self.secret_gate,
        )


class InitializeRepositoryTest(unittest.TestCase):
    EXPECTED_FILES = {
        ".github/workflows/git-flow-lint.yml",
        ".github/workflows/issue-branch-lifecycle.yml",
        ".github/workflows/claude-review.yml",
        ".github/sagittarius/flowrules.py",
        ".github/sagittarius/gitflow.toml",
        ".github/sagittarius/lifecycle.py",
        ".github/sagittarius/lifecycle_core.py",
        ".github/sagittarius/pr_lint.py",
    }

    def setUp(self) -> None:
        self.harness = Harness()

    def execute(self, **kwargs) -> InitSummary:
        options_map = {"root": Path("/virtual/repo/subdir"), "timeout_seconds": 600}
        options_map.update(kwargs)
        return self.harness.use_case().execute(InitOptions(**options_map))

    def assert_before(self, names: list[str], earlier: str, later: str) -> None:
        self.assertIn(earlier, names)
        self.assertIn(later, names)
        self.assertLess(names.index(earlier), names.index(later), f"{earlier} should precede {later}")

    def test_fresh_full_sequence_and_parameters(self) -> None:
        progress: list[tuple[InitStage, str]] = []
        h = self.harness
        params = InitOptions(root=Path("/virtual/repo/subdir"), timeout_seconds=600)
        summary = h.use_case(progress=lambda stage, msg: progress.append((stage, msg))).execute(params)

        self.assertEqual(8, len(self.EXPECTED_FILES))
        self.assertEqual(self.EXPECTED_FILES, set(h.files.written[0].keys()))
        self.assertEqual(8, summary.files_written)
        self.assertEqual(42, summary.issue_number)
        self.assertEqual("feature/issue-42-init", summary.branch)
        self.assertEqual(77, summary.pull_request_number)
        self.assertTrue(summary.merged_now)

        names = h.log.names()
        self.assert_before(names, "github.create_remote_ref", "github.create_issue")
        details = [d for ch, n, d in h.log.entries if n == "create_remote_ref"]
        self.assertEqual(["refs/heads/develop@sha-main-1"], details)
        self.assert_before(names, "github.create_issue", "git.prepare_feature_checkout")
        self.assertIn("git.prepare_feature_checkout", names)
        prep_args = [d for ch, n, d in h.log.entries if n == "prepare_feature_checkout"][0]
        self.assertEqual("feature/issue-42-init@origin/develop", prep_args)
        self.assert_before(names, "git.prepare_feature_checkout", "files.write_files")
        self.assert_before(names, "files.write_files", "git.stage_and_commit")
        self.assert_before(names, "git.stage_and_commit", "git.push_branch")
        self.assert_before(names, "git.push_branch", "github.create_pull_request")
        self.assert_before(names, "github.create_pull_request", "github.wait_for_check")
        self.assert_before(names, "github.wait_for_check", "github.merge_pull_request")
        self.assert_before(names, "github.merge_pull_request", "runner.run")
        self.assert_before(names, "runner.run", "github.set_delete_branch_on_merge")
        self.assert_before(names, "github.set_delete_branch_on_merge", "github.list_rulesets")
        self.assert_before(names, "github.list_rulesets", "github.create_ruleset")

        # No forbidden paths and lifecycle argv exact list form.
        forbidden = {"Makefile", "gitflow.toml", "python-rules.toml", "AGENTS.md", "CLAUDE.md", ".claude/settings.json"}
        self.assertFalse(set(h.files.written[0]) & forbidden)
        self.assertEqual(1, len(h.runner.argvs))
        lifecycle_argv = h.runner.argvs[0]
        self.assertEqual("python3", lifecycle_argv[0])
        self.assertTrue(lifecycle_argv[1].endswith("/.github/sagittarius/lifecycle.py"))
        self.assertEqual(["--pr", "77", "--repo", "acme/demo", "--root", str(h.state.git_root)], lifecycle_argv[2:])

        pr_details = [d for ch, n, d in h.log.entries if n == "create_pull_request"]
        self.assertIn("feature/issue-42-init->develop", pr_details[0])
        self.assertIn("Closes #42", pr_details[0])
        merges = [d for ch, n, d in h.log.entries if n == "merge_pull_request"]
        self.assertEqual(1, len(merges))
        self.assertIn(":squash:", merges[0])
        self.assertNotIn("delete", merges[0])
        self.assertEqual(2, h.log.count("github", "create_ruleset"))
        self.assertEqual(0, h.log.count("github", "update_ruleset"))
        self.assertTrue(progress)
        self.assertEqual(InitStage.DONE, progress[-1][0])

        # Final local develop sync happens after rulesets.
        sync_indices = [i for i, (ch, n, _) in enumerate(h.log.entries) if n == "sync_local_develop"]
        rules_indices = [i for i, (ch, n, _) in enumerate(h.log.entries) if n in ("create_ruleset", "update_ruleset")]
        self.assertGreater(max(sync_indices), max(rules_indices))

    def test_missing_secret_deploys_assets_writes_disable_marker_and_reports_dual_readiness(self) -> None:
        h = self.harness
        h.state.has_secret = False
        summary = self.execute()

        self.assertTrue(summary.merged_now)
        self.assertIn(".github/workflows/claude-review.yml", h.files.written[0])
        self.assertTrue(h.secret_gate.is_secret_disabled("acme/demo"))
        text = "\n".join(summary.format_lines())
        self.assertIn("Git Flow readiness", text)
        self.assertIn("AI review readiness", text)
        self.assertIn("禁用", text)
        self.assertIn("ANTHROPIC_API_KEY", text)
        self.assertIn(".github/workflows/claude-review.yml", text)
        self.assertFalse(h.secret_gate.is_secret_disabled("other/repo"))

    def test_present_secret_clears_prior_disable_marker_and_reports_enabled(self) -> None:
        h = self.harness
        h.secret_gate.set_secret_disabled("acme/demo", True)
        h.state.has_secret = True
        summary = self.execute()

        self.assertFalse(h.secret_gate.is_secret_disabled("acme/demo"))
        text = "\n".join(summary.format_lines())
        self.assertIn("Git Flow readiness", text)
        self.assertIn("AI review readiness", text)
        self.assertIn("已启用", text)
        self.assertNotIn("因缺 ANTHROPIC_API_KEY", text)

    def test_secret_list_403_aborts_preflight_without_remote_writes_or_marker(self) -> None:
        h = self.harness
        h.secret_gate.set_secret_disabled("acme/demo", False)
        h.state.fail_secret_403 = True
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()

        self.assertEqual(InitStage.PREFLIGHT, ctx.exception.stage)
        self.assertIn("secret", (str(ctx.exception) + ctx.exception.remedy).lower())
        self.assertEqual(0, h.log.count("github", "create_remote_ref"))
        self.assertEqual(0, h.log.count("github", "create_issue"))
        self.assertEqual(0, h.log.count("github", "create_pull_request"))
        self.assertEqual(0, h.log.count("git", "push_branch"))
        self.assertEqual([( "acme/demo", False )], h.secret_gate.writes)

    def test_init_pr_body_carries_marker_and_closes_link(self) -> None:
        summary = self.execute()
        self.assertTrue(summary.merged_now)
        bodies = [
            d for ch, n, d in self.harness.log.entries if n == "create_pull_request"
        ]
        self.assertTrue(bodies)
        self.assertIn("<!-- sagittarius-init -->", bodies[0])
        self.assertIn("Closes #42", bodies[0])

    def test_reuse_existing_open_issue_branch_and_open_pr(self) -> None:
        h = self.harness
        h.state.develop_sha = "existing-develop-sha"
        h.state.issue = IssueInfo(number=19, state="OPEN", url="https://github.com/acme/demo/issues/19")
        h.state.pull_request = PullRequestInfo(
            number=31, state=PullRequestState.OPEN, head="feature/issue-19-init", base="develop", url="https://github.com/acme/demo/pull/31"
        )
        summary = self.execute()
        self.assertEqual(19, summary.issue_number)
        self.assertEqual(31, summary.pull_request_number)
        self.assertFalse(summary.develop_created)
        self.assertEqual(0, h.log.count("github", "create_remote_ref"))
        self.assertEqual(0, h.log.count("github", "create_issue"))
        self.assertEqual(0, h.log.count("github", "create_pull_request"))
        self.assertEqual(1, h.log.count("git", "prepare_feature_checkout"))
        self.assertEqual(1, h.log.count("github", "merge_pull_request"))
        self.assertEqual(1, h.log.count("runner", "run"))

    def test_check_failure_then_retry_reuses_issue_branch_and_pr(self) -> None:
        h = self.harness
        h.state.check_results = [
            CheckResult(CheckState.FAILURE, "git-flow failed: GF104"),
            CheckResult(CheckState.SUCCESS, "git-flow passed"),
        ]
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertEqual(InitStage.CHECKS, ctx.exception.stage)
        self.assertEqual(0, h.log.count("github", "merge_pull_request"))

        summary = self.execute()
        self.assertTrue(summary.merged_now)
        self.assertEqual(1, h.log.count("github", "create_issue"))
        self.assertEqual(1, h.log.count("github", "create_pull_request"))
        self.assertEqual(1, h.log.count("github", "merge_pull_request"))
        self.assertGreaterEqual(h.log.count("github", "pull_request_candidates"), 2)

    def test_check_timeout_returns_failure_without_merge(self) -> None:
        self.harness.state.check_results = [CheckResult(CheckState.PENDING, "timeout after 600 seconds")]
        with self.assertRaises(BootstrapError) as ctx:
            self.execute(timeout_seconds=3)
        self.assertEqual(InitStage.CHECKS, ctx.exception.stage)
        self.assertEqual(0, self.harness.log.count("github", "merge_pull_request"))

    def test_waits_for_every_required_check_in_ruleset_order(self) -> None:
        h = self.harness
        self.execute()
        waits = [d for ch, n, d in h.log.entries if n == "wait_for_check"]
        self.assertEqual(2, len(waits), waits)
        self.assertTrue(waits[0].startswith("77:git-flow:"), waits[0])
        self.assertTrue(waits[1].startswith("77:AI review:"), waits[1])

    def test_ai_review_required_check_failure_blocks_merge_and_names_check(self) -> None:
        h = self.harness
        h.state.check_results = [
            CheckResult(CheckState.SUCCESS, "git-flow passed"),
            CheckResult(CheckState.FAILURE, "AI review failed: open Important findings"),
        ]
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertEqual(InitStage.CHECKS, ctx.exception.stage)
        self.assertIn("AI review", str(ctx.exception))
        self.assertIn("AI review", ctx.exception.remedy)
        self.assertEqual(0, h.log.count("github", "merge_pull_request"))

    def seed_expected_develop_assets(self, h: Harness, include_ai: bool = True) -> None:
        catalog_files = h.catalog.target_files()
        for rel, content in catalog_files.items():
            if rel == ".github/workflows/claude-review.yml" and not include_ai:
                continue
            h.state.remote_default_files.add(("develop", rel))
            if rel == ".github/workflows/claude-review.yml":
                h.state.remote_file_contents[("develop", rel)] = content

    def test_pr_already_merged_with_assets_on_develop_converges_short_circuit(self) -> None:
        h = self.harness
        self.seed_expected_develop_assets(h, include_ai=True)
        h.state.develop_sha = "merged-develop-sha"
        h.state.issue = IssueInfo(number=9, state="OPEN")
        h.state.pull_request = PullRequestInfo(
            number=14, state=PullRequestState.MERGED, head="feature/issue-9-init", base="develop"
        )
        summary = self.execute()
        self.assertFalse(summary.merged_now)
        self.assertEqual(0, summary.files_written)
        for forbidden_call in (
            "prepare_feature_checkout",
            "write_files",
            "stage_and_commit",
            "push_branch",
            "create_issue",
            "create_pull_request",
            "wait_for_check",
            "merge_pull_request",
        ):
            self.assertEqual(0, h.log.count("git", forbidden_call), forbidden_call)
            self.assertEqual(0, h.log.count("github", forbidden_call), forbidden_call)
            self.assertEqual(0, h.log.count("files", forbidden_call), forbidden_call)
        self.assertEqual(1, h.log.count("github", "set_delete_branch_on_merge"))
        self.assertEqual(2, h.log.count("github", "create_ruleset"))

    def test_open_issue_with_merged_old_pr_still_runs_full_upgrade_pr_steps(self) -> None:
        h = self.harness
        self.seed_expected_develop_assets(h, include_ai=False)
        h.state.develop_sha = "existing-develop-sha"
        h.state.issue = IssueInfo(number=9, state="OPEN")
        h.state.pull_request = PullRequestInfo(
            number=14, state=PullRequestState.MERGED, head="feature/issue-9-init", base="develop"
        )
        h.state.branch_sha["feature/issue-9-init"] = "old-tip"
        summary = self.execute()

        self.assertTrue(summary.merged_now)
        self.assertEqual(1, summary.files_written)
        self.assertEqual({".github/workflows/claude-review.yml"}, set(h.files.written[0]))
        self.assertEqual(1, h.log.count("git", "prepare_feature_checkout"))
        self.assertEqual(1, h.log.count("git", "stage_and_commit"))
        self.assertEqual(1, h.log.count("git", "push_branch"))
        # Historical MERGED PR on feature/issue-9-init is not reused: a fresh PR is created and merged.
        self.assertEqual(1, h.log.count("github", "create_pull_request"))
        self.assertEqual(1, h.log.count("github", "merge_pull_request"))
        self.assertEqual(9, summary.issue_number)

    def test_second_completed_run_is_idempotent_no_post_no_new_issue_or_pr(self) -> None:
        first = self.execute()
        self.assertTrue(first.merged_now)
        # Simulate post-lifecycle state: issue closed by lifecycle, remote feature branch deleted.
        self.harness.state.issue = IssueInfo(number=42, state="CLOSED")
        self.harness.state.branch_sha.pop("feature/issue-42-init", None)
        h = self.harness
        h.log.entries.clear()

        summary = self.execute()
        self.assertEqual(0, summary.issue_number)
        self.assertFalse(summary.merged_now)
        self.assertEqual(0, summary.files_written)
        self.assertEqual(0, h.log.count("github", "create_issue"))
        self.assertEqual(0, h.log.count("github", "create_pull_request"))
        self.assertEqual(0, h.log.count("github", "create_ruleset"))
        self.assertEqual(0, h.log.count("github", "update_ruleset"))
        self.assertEqual(0, h.log.count("github", "merge_pull_request"))
        self.assertEqual(0, h.log.count("github", "create_remote_ref"))

    def test_drifted_existing_ruleset_updated_via_put_not_post(self) -> None:
        h = self.harness
        desired = h.catalog.ruleset_mappings()
        parsed = dict(desired["protect-main-develop"])
        parsed["enforcement"] = "disabled"
        h.state.ruleset_configs[5] = parsed
        self.execute()
        self.assertEqual(1, h.log.count("github", "create_ruleset"))
        self.assertEqual(1, h.log.count("github", "update_ruleset"))

    def test_non_git_directory_raises_usage_error(self) -> None:
        self.harness.state.git_root = None  # type: ignore[assignment]
        with self.assertRaises(BootstrapUsageError):
            self.execute()
        self.assertEqual(0, self.harness.log.count("github", "create_issue"))

    def test_non_github_remote_fails_explicitly_without_skipping(self) -> None:
        self.harness.state.repo = None
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertIn("GitHub", str(ctx.exception))
        self.assertEqual(0, self.harness.log.count("github", "create_issue"))

    def test_auth_failure_raises_and_does_not_mutate_remote(self) -> None:
        self.harness.state.authenticated = False
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertEqual(InitStage.PREFLIGHT, ctx.exception.stage)
        self.assertEqual(0, self.harness.log.count("github", "create_remote_ref"))

    def test_missing_push_permission_gives_specific_permission_remedy(self) -> None:
        self.harness.state.push_allowed = False
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertIn("workflow", ctx.exception.remedy)
        self.assertIn("Administration", ctx.exception.remedy)
        self.assertEqual(0, self.harness.log.count("github", "create_issue"))

    def test_push_workflow_403_fails_with_workflow_scope_remedy(self) -> None:
        self.harness.state.fail_push = True
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertEqual(InitStage.PUSH, ctx.exception.stage)
        self.assertIn("workflow", ctx.exception.remedy)
        self.assertEqual(0, self.harness.log.count("github", "create_pull_request"))

    def test_rulesets_403_raises_with_admin_remedy_and_not_swallowed(self) -> None:
        self.harness.state.fail_rulesets_403 = True
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertEqual(InitStage.RULESETS, ctx.exception.stage)
        self.assertIn("Administration", ctx.exception.remedy)

    def test_master_requires_confirmation_then_uses_master_as_base_without_renaming(self) -> None:
        h = self.harness
        h.state.default_branch = "master"
        h.state.default_sha = "sha-master-9"
        with self.assertRaises(BootstrapError) as ctx:
            self.execute(confirm_master=False)
        self.assertIn("--confirm-master", str(ctx.exception) + ctx.exception.remedy)
        self.assertEqual(0, h.log.count("github", "create_remote_ref"))

        summary = self.execute(confirm_master=True)
        self.assertEqual("master", summary.default_branch)
        created_refs = [d for _, n, d in h.log.entries if n == "create_remote_ref"]
        self.assertEqual(["refs/heads/develop@sha-master-9"], created_refs)
        pr_details = [d for _, n, d in h.log.entries if n == "create_pull_request"][0]
        self.assertIn("feature/issue-42-init->develop", pr_details)

    def test_flow_guard_violation_blocks_pr_creation(self) -> None:
        h = self.harness
        use_case = h.use_case(guard=FakeViolatingGuard())
        with self.assertRaises(BootstrapError):
            use_case.execute(InitOptions(root=Path("/virtual/repo")))
        self.assertEqual(0, h.log.count("github", "create_pull_request"))
        self.assertEqual(1, h.log.count("github", "create_issue"))

    def test_lifecycle_nonzero_exit_is_not_swallowed(self) -> None:
        self.harness.runner.returncode = 1
        with self.assertRaises(BootstrapError) as ctx:
            self.execute()
        self.assertEqual(InitStage.LIFECYCLE, ctx.exception.stage)

    def test_local_init_probe_pure_local_snapshot(self) -> None:
        h = self.harness
        probe = LocalInitProbe(h.git, h.files)
        self.assertFalse(probe.inspect(Path("/virtual/repo")).is_ready)

        h.files.present.add((str(h.state.git_root), ".github/workflows/git-flow-lint.yml"))
        h.files.present.add((str(h.state.git_root), ".github/workflows/issue-branch-lifecycle.yml"))
        self.assertFalse(probe.inspect(Path("/virtual/repo")).is_ready)
        h.state.develop_sha = "dev-sha"
        snap = probe.inspect(Path("/virtual/repo"))
        self.assertTrue(snap.is_git_repo)
        self.assertTrue(snap.has_develop)
        self.assertTrue(snap.has_lint_workflow)
        self.assertTrue(snap.has_lifecycle_workflow)
        self.assertTrue(snap.is_ready)
        # Zero network/github port interaction.
        self.assertEqual(0, h.log.count("github", "permissions"))

    def test_local_init_probe_reads_workflows_from_develop_tree_ref(self) -> None:
        h = self.harness
        probe = LocalInitProbe(h.git, h.files)
        h.state.develop_sha = "dev-sha"
        h.state.ref_files.add(("refs/heads/develop", ".github/workflows/git-flow-lint.yml"))
        self.assertFalse(probe.inspect(Path("/virtual/repo")).is_ready)
        h.state.ref_files.add(("refs/heads/develop", ".github/workflows/issue-branch-lifecycle.yml"))
        self.assertTrue(probe.inspect(Path("/virtual/repo")).is_ready)
        self.assertEqual(0, h.log.count("github", "default_branch_file_exists"))

    def test_init_skips_duplicate_issue_when_remote_default_already_has_workflows(self) -> None:
        h = self.harness
        h.state.develop_sha = "existing-develop-sha"
        expected_ai = h.catalog.target_files()[".github/workflows/claude-review.yml"]
        h.state.remote_default_files.update({
            ("main", ".github/workflows/git-flow-lint.yml"),
            ("main", ".github/workflows/issue-branch-lifecycle.yml"),
            ("develop", ".github/workflows/git-flow-lint.yml"),
            ("develop", ".github/workflows/issue-branch-lifecycle.yml"),
        })
        h.state.remote_file_contents[("develop", ".github/workflows/claude-review.yml")] = expected_ai
        summary = self.execute()
        self.assertFalse(summary.merged_now)
        self.assertEqual(0, h.log.count("github", "create_issue"))
        self.assertEqual(0, h.log.count("github", "create_pull_request"))
        self.assertEqual(0, h.log.count("github", "merge_pull_request"))
        self.assertGreaterEqual(h.log.count("git", "sync_local_develop"), 1)
        self.assertEqual(1, h.log.count("github", "set_delete_branch_on_merge"))

    def test_remote_git_flow_ready_but_missing_ai_review_writes_only_ai_workflow(self) -> None:
        h = self.harness
        self.seed_expected_develop_assets(h, include_ai=False)
        h.state.develop_sha = "existing-develop-sha"
        h.state.has_secret = False
        summary = self.execute()
        self.assertTrue(summary.merged_now)
        self.assertEqual(1, summary.files_written)
        self.assertEqual({".github/workflows/claude-review.yml"}, set(h.files.written[0]))
        stage_details = [d for ch, n, d in h.log.entries if n == "stage_and_commit"]
        self.assertEqual(1, len(stage_details))
        self.assertTrue(stage_details[0].endswith("|.github/workflows/claude-review.yml"))
        self.assertTrue(h.secret_gate.is_secret_disabled("acme/demo"))

    def test_model_selects_reused_issue_and_pr_from_unordered_candidates(self) -> None:
        h = self.harness
        h.state.develop_sha = "existing-develop-sha"
        h.state.issue_candidates_override = [
            IssueInfo(number=20, state="CLOSED"),
            IssueInfo(number=7, state="OPEN"),
            IssueInfo(number=9, state="OPEN"),
        ]
        h.state.pr_candidates_override = [
            PullRequestInfo(number=50, state=PullRequestState.CLOSED),
            PullRequestInfo(number=31, state=PullRequestState.OPEN, head="feature/issue-9-init"),
            PullRequestInfo(number=40, state=PullRequestState.MERGED, head="feature/issue-9-init"),
        ]
        summary = self.execute()
        self.assertEqual(9, summary.issue_number)
        self.assertEqual(31, summary.pull_request_number)
        self.assertEqual(0, h.log.count("github", "create_issue"))


if __name__ == "__main__":
    unittest.main()
