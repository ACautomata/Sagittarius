"""Regression tests for review findings S1-S7, P4 (local probe), and P6 (master role)."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from adapters.ci_assets import CiAssetCatalog
from adapters.doctor import LocalRepoReadiness
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.init_github import GhInitGateway
from adapters.process import SubprocessRunner
from adapters.session_init import ReadOnlyGitRunner, SessionInitGuide
from adapters.setup_cli import SetupCli
from bootstrap.model import (
    LIFECYCLE_SCRIPT_REL,
    LIFECYCLE_WORKFLOW_REL,
    LINT_WORKFLOW_REL,
    BootstrapPolicy,
    BootstrapPortError,
    InitStage,
    PortErrorKind,
    PullRequestInfo,
    PullRequestState,
    IssueInfo,
)
from bootstrap.use_case import LocalInitProbe
from pythonlint.repository import CommandResult

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
INNER_PACKAGES = ("gitflow", "pythonlint", "settings", "bootstrap", "review", "delegation")


class StaticPolicyGuard:
    """FlowGuard fake returning no rule violations."""

    def is_github_url(self, url: str) -> bool:
        return "github.com" in url

    def check_branch(self, branch: str) -> list[str]:
        return []

    def check_commit(self, branch: str, message: str) -> list[str]:
        return []

    def check_push(self, branch: str, remote_branch: str) -> list[str]:
        return []

    def check_pull_request(self, head: str, base: str, body: str) -> list[str]:
        return []

    def check_merge(self, head: str, base: str, method: str, delete_branch: bool) -> list[str]:
        return []


class StubGhRunner:
    """Scripted CommandRunner fake returning (returncode, stdout, stderr) tuples."""

    def __init__(self, results: list[tuple[int, bytes, bytes]]) -> None:
        self.results = list(results)
        self.calls: list[list[str]] = []
        self.inputs: list[bytes | None] = []

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        self.calls.append(list(args))
        self.inputs.append(input_bytes)
        code, out, err = self.results.pop(0)
        return CommandResult(returncode=code, stdout=out, stderr=err)


class NullSettingsStore:
    """SettingsStore fake used to run stage-1 of setup without touching disk."""

    def settings_path(self) -> Path:
        return Path("/virtual/settings.json")

    def read(self) -> dict[str, Any] | None:
        return None

    def write(self, settings: Mapping[str, Any]) -> None:
        pass


class InnerPackageBoundaryTest(unittest.TestCase):
    def test_inner_packages_never_import_sibling_inner_packages(self) -> None:
        offenders: list[str] = []
        for pkg in INNER_PACKAGES:
            for py_file in sorted((PLUGIN_ROOT / pkg).glob("*.py")):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    names: list[str] = []
                    if isinstance(node, ast.ImportFrom) and node.module:
                        names.append(node.module.split(".")[0])
                    elif isinstance(node, ast.Import):
                        names.extend(alias.name.split(".")[0] for alias in node.names)
                    for top in names:
                        if top in INNER_PACKAGES and top != pkg:
                            offenders.append(f"{py_file.relative_to(PLUGIN_ROOT)}:{node.lineno} -> {top}")
        self.assertEqual([], offenders)

    def test_review_inner_package_never_imports_adapters_or_third_party(self) -> None:
        stdlib_names = set(sys.stdlib_module_names)
        allowed_roots = stdlib_names | {"review", "__future__"}
        offenders: list[str] = []
        for py_file in sorted((PLUGIN_ROOT / "review").glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                roots: list[str] = []
                if isinstance(node, ast.ImportFrom):
                    if node.level:
                        offenders.append(f"{py_file.name}:{node.lineno} relative import")
                    elif node.module:
                        roots.append(node.module.split(".")[0])
                elif isinstance(node, ast.Import):
                    roots.extend(alias.name.split(".")[0] for alias in node.names)
                for root in roots:
                    if root not in allowed_roots or root == "adapters":
                        offenders.append(f"{py_file.relative_to(PLUGIN_ROOT)}:{node.lineno} -> {root}")
        self.assertEqual([], offenders)

    def test_delegation_inner_package_uses_only_stdlib_and_itself(self) -> None:
        stdlib_names = set(sys.stdlib_module_names)
        allowed_roots = stdlib_names | {"delegation", "__future__"}
        offenders: list[str] = []
        for py_file in sorted((PLUGIN_ROOT / "delegation").glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                roots: list[str] = []
                if isinstance(node, ast.ImportFrom):
                    if node.level:
                        offenders.append(f"{py_file.name}:{node.lineno} relative import")
                    elif node.module:
                        roots.append(node.module.split(".")[0])
                elif isinstance(node, ast.Import):
                    roots.extend(alias.name.split(".")[0] for alias in node.names)
                for root in roots:
                    if root not in allowed_roots:
                        offenders.append(f"{py_file.relative_to(PLUGIN_ROOT)}:{node.lineno} -> {root}")
        self.assertEqual([], offenders)

    def test_adapter_constructors_annotate_protocols_not_concrete_collaborators(self) -> None:
        banned_concrete_names = {
            "LocalGitFlowGateway",
            "SessionStartInjection",
            "PythonRuleInjection",
            "RuleContextCodec",
            "GitFlowRules",
        }
        targets = ("init_git.py", "sessionstart.py", "posttooluse.py", "init_guard.py", "agent_pretooluse.py")
        problems: list[str] = []
        for name in targets:
            path = PLUGIN_ROOT / "adapters" / name
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "__init__":
                    for arg in list(node.args.args) + list(node.args.kwonlyargs):
                        if arg.annotation is None:
                            continue
                        for sub in ast.walk(arg.annotation):
                            if isinstance(sub, ast.Name) and sub.id in banned_concrete_names:
                                problems.append(f"{name}:{arg.arg}:{sub.id}")
            if name == "init_git.py":
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                        if node.func.id == "LocalGitFlowGateway":
                            problems.append(f"init_git.py constructs {node.func.id}")
        self.assertEqual([], problems)

    def test_doctor_has_single_workflow_constant_source_and_uses_probe(self) -> None:
        source = (PLUGIN_ROOT / "adapters" / "doctor.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn(".github/workflows/", node.value, node.value)
        self.assertTrue("LocalInitProbe" in source or "InitProbePort" in source)


class BootstrapPolicyDomainTest(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = BootstrapPolicy(StaticPolicyGuard())

    def test_pull_request_mark_merged_returns_new_state_instance(self) -> None:
        pr = PullRequestInfo(
            number=7,
            state=PullRequestState.OPEN,
            head="feature/issue-7-init",
            base="develop",
            url="https://github.com/acme/demo/pull/7",
        )
        merged = pr.mark_merged()
        self.assertEqual(PullRequestState.OPEN, pr.state)
        self.assertEqual(PullRequestState.MERGED, merged.state)
        self.assertTrue(merged.is_merged)
        self.assertEqual(
            (pr.number, pr.head, pr.base, pr.url),
            (merged.number, merged.head, merged.base, merged.url),
        )

    def test_lifecycle_request_is_structured_and_argv_built_outside_model(self) -> None:
        self.assertFalse(hasattr(self.policy, "lifecycle_argv"))
        checkout = Path("/tmp/checkout dir")
        root = Path("/tmp/repo root")
        request = self.policy.lifecycle_request(
            checkout, LIFECYCLE_SCRIPT_REL, 17, "o/r", root, "python3"
        )
        self.assertEqual(17, request.pr_number)
        self.assertEqual("o/r", request.repo)
        self.assertEqual(root, request.root)
        self.assertEqual(checkout, request.checkout)
        argv = SubprocessRunner().lifecycle_argv(request)
        self.assertEqual(
            [
                "python3",
                str(checkout / LIFECYCLE_SCRIPT_REL),
                "--pr",
                "17",
                "--repo",
                "o/r",
                "--root",
                str(root),
            ],
            argv,
        )
        self.assertNotIn("--delete-branch", argv)
        with self.assertRaises(ValueError):
            self.policy.lifecycle_request(checkout, LIFECYCLE_SCRIPT_REL, 0, "o/r", root, "python3")

    def test_classify_port_error_uses_typed_kind_not_stderr_substrings(self) -> None:
        workflow_err = BootstrapPortError(
            "git push",
            "opaque remote rejection",
            status_code=403,
            kind=PortErrorKind.PERMISSION_DENIED,
        )
        push_remedy = self.policy.classify_port_error(InitStage.PUSH, workflow_err).remedy
        self.assertIn("workflow", push_remedy)

        misleading_text = BootstrapPortError(
            "gh api contents",
            "HTTP 403 workflow ruleset auth administration text",
            status_code=404,
            kind=PortErrorKind.NOT_FOUND,
        )
        other_stage_remedy = self.policy.classify_port_error(InitStage.ASSETS, misleading_text).remedy
        self.assertNotIn("workflow scope", other_stage_remedy)
        self.assertNotIn("gh auth login", other_stage_remedy)
        self.assertNotIn("Administration: Read and write", other_stage_remedy)

        auth_err = BootstrapPortError(
            "gh auth status",
            "opaque auth failure",
            kind=PortErrorKind.AUTH_REQUIRED,
        )
        auth_remedy = self.policy.classify_port_error(InitStage.PREFLIGHT, auth_err).remedy
        self.assertIn("gh auth login", auth_remedy)

    def test_ruleset_needs_update_compares_mappings_without_json_parsing(self) -> None:
        target = {
            "name": "protect-main-develop",
            "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        }
        existing = dict(target)
        existing["id"] = 99
        self.assertFalse(self.policy.ruleset_needs_update(existing, target))
        drifted = dict(target)
        drifted["enforcement"] = "disabled"
        self.assertTrue(self.policy.ruleset_needs_update(existing, drifted))

    def test_select_issue_and_pull_request_priorities_live_in_policy(self) -> None:
        issues = [
            IssueInfo(number=5, state="CLOSED"),
            IssueInfo(number=3, state="OPEN"),
            IssueInfo(number=8, state="OPEN"),
            IssueInfo(number=11, state="CLOSED"),
        ]
        selected = self.policy.select_issue(issues)
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(8, selected.number)
        self.assertIsNone(self.policy.select_issue([]))

        prs = [
            PullRequestInfo(number=12, state=PullRequestState.CLOSED),
            PullRequestInfo(number=9, state=PullRequestState.MERGED),
            PullRequestInfo(number=4, state=PullRequestState.OPEN),
            PullRequestInfo(number=10, state=PullRequestState.OPEN),
        ]
        best_pr = self.policy.select_pull_request(prs)
        self.assertIsNotNone(best_pr)
        assert best_pr is not None
        self.assertEqual(10, best_pr.number)
        self.assertIsNone(self.policy.select_pull_request([]))

    def test_master_role_maps_rulesets_and_workflow_branch_lines_only(self) -> None:
        catalog = CiAssetCatalog()
        default_rulesets = catalog.rulesets()
        for name in ("protect-main-develop", "restrict-branch-creation"):
            raw = (PLUGIN_ROOT / "assets" / "rulesets" / f"{name}.json").read_text(encoding="utf-8")
            self.assertEqual(raw, default_rulesets[name])

        protect = catalog.rulesets("master")["protect-main-develop"]
        protect_data = json.loads(protect)
        self.assertEqual(
            ["refs/heads/master", "refs/heads/develop"],
            protect_data["conditions"]["ref_name"]["include"],
        )
        restrict_data = json.loads(catalog.rulesets("master")["restrict-branch-creation"])
        excludes = restrict_data["conditions"]["ref_name"]["exclude"]
        self.assertIn("refs/heads/master", excludes)
        self.assertIn("refs/heads/develop", excludes)
        self.assertNotIn("refs/heads/main", excludes)
        self.assertFalse(any("worktree" in item for item in excludes))

        mappings = catalog.ruleset_mappings("master")
        self.assertEqual(protect_data, dict(mappings["protect-main-develop"]))
        default_mappings = catalog.ruleset_mappings()
        self.assertEqual(
            json.loads(default_rulesets["protect-main-develop"]),
            default_mappings["protect-main-develop"],
        )

        files = catalog.target_files()
        same = self.policy.target_assets(files, "main")
        self.assertEqual(files, same)
        master_files = self.policy.target_assets(files, "master")
        for rel in (LINT_WORKFLOW_REL, LIFECYCLE_WORKFLOW_REL):
            self.assertIn("branches: [master, develop]", master_files[rel])
            self.assertNotIn("branches: [main, develop]", master_files[rel])
        for key in files:
            if key not in (LINT_WORKFLOW_REL, LIFECYCLE_WORKFLOW_REL):
                self.assertEqual(files[key], master_files[key])


class GhGatewayPortsTest(unittest.TestCase):
    def test_issue_and_pr_candidates_return_all_matches_without_policy_ranking(self) -> None:
        issues = [
            {"number": 3, "body": "mark", "state": "OPEN", "url": "u3"},
            {"number": 8, "body": "mark", "state": "OPEN", "url": "u8"},
            {"number": 11, "body": "mark", "state": "CLOSED", "url": "u11"},
        ]
        prs = [
            {"number": 4, "state": "CLOSED", "mergedAt": None, "headRefName": "feature/x", "baseRefName": "develop"},
            {"number": 2, "state": "OPEN", "mergedAt": None, "headRefName": "feature/x", "baseRefName": "develop"},
            {"number": 9, "state": "MERGED", "mergedAt": "2026-01-01", "headRefName": "feature/x", "baseRefName": "develop"},
        ]
        runner = StubGhRunner([
            (0, json.dumps(issues).encode(), b""),
            (0, json.dumps(prs).encode(), b""),
        ])
        gw = GhInitGateway(runner, cwd=Path("/tmp"))
        candidates = gw.issue_candidates("acme/demo", "mark")
        self.assertEqual([3, 8, 11], [c.number for c in candidates])
        policy = BootstrapPolicy(StaticPolicyGuard())
        selected = policy.select_issue(candidates)
        assert selected is not None
        self.assertEqual(8, selected.number)

        pr_candidates = gw.pull_request_candidates("acme/demo", "feature/x", "develop")
        self.assertEqual([4, 2, 9], [p.number for p in pr_candidates])
        best = policy.select_pull_request(pr_candidates)
        assert best is not None
        self.assertEqual(2, best.number)

    def test_ruleset_crud_takes_mapping_and_gateway_classifies_errors(self) -> None:
        runner = StubGhRunner([
            (0, b"{}", b""),
            (1, b"", b"HTTP 401 Bad credentials"),
            (1, b"", b"gh: Resource not accessible (HTTP 403)"),
            (1, b"", b"gh: Not Found (HTTP 404)"),
        ])
        gw = GhInitGateway(runner, cwd=Path("/tmp"))
        gw.create_ruleset("acme/demo", {"name": "protect-main-develop"})
        assert runner.inputs[0] is not None
        self.assertEqual(
            {"name": "protect-main-develop"},
            json.loads(runner.inputs[0].decode("utf-8")),
        )
        with self.assertRaises(BootstrapPortError) as auth_ctx:
            gw.check_auth()
        self.assertEqual(PortErrorKind.AUTH_REQUIRED, auth_ctx.exception.kind)
        with self.assertRaises(BootstrapPortError) as perm_ctx:
            gw.get_ruleset("acme/demo", 11)
        self.assertEqual(PortErrorKind.PERMISSION_DENIED, perm_ctx.exception.kind)
        self.assertFalse(gw.default_branch_file_exists("acme/demo", "main", LINT_WORKFLOW_REL))

    def test_default_branch_file_exists_checks_contents_api(self) -> None:
        runner = StubGhRunner([
            (0, b'{"type": "file"}', b""),
            (1, b"", b"gh: Not Found (HTTP 404)"),
        ])
        gw = GhInitGateway(runner, cwd=Path("/tmp"))
        self.assertTrue(gw.default_branch_file_exists("acme/demo", "main", LINT_WORKFLOW_REL))
        self.assertIn("contents/", " ".join(runner.calls[0]))
        self.assertFalse(gw.default_branch_file_exists("acme/demo", "main", LIFECYCLE_WORKFLOW_REL))


class LocalProbeAndDoctorIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.runner = SubprocessRunner()

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            [
                "git", "-c", "commit.gpgsign=false", "-c", "user.name=T",
                "-c", "user.email=t@example.com", *args,
            ],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def make_repo_with_workflows_only_on_develop(self, only_one_workflow: bool = False) -> Path:
        repo = self.base / ("partial" if only_one_workflow else "ready")
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("# base\n", encoding="utf-8")
        self.git(repo, "add", "README.md")
        self.git(repo, "commit", "-q", "-m", "feat: base")
        self.git(repo, "branch", "develop")
        self.git(repo, "switch", "-q", "develop")
        rels = [LINT_WORKFLOW_REL] if only_one_workflow else [LINT_WORKFLOW_REL, LIFECYCLE_WORKFLOW_REL]
        for rel in rels:
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("name: ci\n", encoding="utf-8")
        self.git(repo, "add", ".github")
        self.git(repo, "commit", "-q", "-m", "ci: workflows on develop")
        self.git(repo, "switch", "-q", "main")
        self.assertFalse((repo / LINT_WORKFLOW_REL).exists())
        return repo

    def test_probe_and_sessionstart_recognize_develop_tree_while_on_main(self) -> None:
        repo = self.make_repo_with_workflows_only_on_develop(False)
        git = LocalInitGit(self.runner, reader=LocalGitFlowGateway(self.runner))
        probe = LocalInitProbe(git, LocalRepoFiles())
        snap = probe.inspect(repo)
        self.assertTrue(snap.has_develop)
        self.assertTrue(snap.has_lint_workflow)
        self.assertTrue(snap.has_lifecycle_workflow)
        self.assertTrue(snap.is_ready)
        self.assertIsNone(SessionInitGuide(probe).section_for(repo))

        partial = self.make_repo_with_workflows_only_on_develop(True)
        self.assertFalse(probe.inspect(partial).is_ready)
        self.assertIsNotNone(SessionInitGuide(probe).section_for(partial))

    def test_sessionstart_subprocess_on_main_after_init_omits_guidance(self) -> None:
        repo = self.make_repo_with_workflows_only_on_develop(False)
        env = dict(os.environ)
        env["HOME"] = str(self.base / "home")
        env["CLAUDE_CONFIG_DIR"] = str(self.base / "cfg")
        env["CLAUDE_PLUGIN_DATA"] = str(self.base / "data")
        payload = json.dumps({
            "hook_event_name": "SessionStart",
            "source": "startup",
            "cwd": str(repo),
            "session_id": "review-p4",
        })
        proc = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / "sessionstart.py")],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            cwd=str(repo),
            timeout=30,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        context = json.loads(proc.stdout)["additionalContext"]
        self.assertNotIn("仅在做代码/分支写操作前执行", context)
        self.assertEqual("main", self.git(repo, "symbolic-ref", "--short", "HEAD"))

    def test_readonly_git_runner_allows_cat_file_e_and_blocks_injection_and_network(self) -> None:
        repo = self.make_repo_with_workflows_only_on_develop(False)
        safe = ReadOnlyGitRunner(self.runner)
        allowed = safe.run(
            ["git", "cat-file", "-e", f"refs/heads/develop:{LINT_WORKFLOW_REL}"], cwd=repo
        )
        self.assertEqual(0, allowed.returncode)
        refused = (
            ["git", "-c", "alias.x=!touch /tmp/pwn", "rev-parse"],
            ["git", "--upload-pack=touch /tmp/pwn", "rev-parse"],
            ["git", "ls-remote", "https://github.com/acme/demo.git"],
            ["git", "fetch", "origin"],
            ["git", "cat-file", "blob", "refs/heads/develop:README.md"],
            ["git", "cat-file", "-e", "refs/heads/develop:http://x"],
        )
        for argv in refused:
            with self.subTest(argv=argv):
                self.assertNotEqual(0, safe.run(list(argv), cwd=repo).returncode)

    def test_doctor_reports_ready_from_same_probe_when_workflows_on_develop(self) -> None:
        repo = self.make_repo_with_workflows_only_on_develop(False)
        readiness = LocalRepoReadiness(self.runner, repo)
        lines = "\n".join(readiness.lines())
        self.assertIn("已就绪", lines)
        self.assertNotIn("仓库未就绪", lines)


class SetupGuidanceSourceTest(unittest.TestCase):
    def test_setup_failure_report_uses_single_bootstrap_guidance_source(self) -> None:
        guidance = BootstrapPolicy(StaticPolicyGuard()).permission_guidance()
        err = io.StringIO()
        args = argparse.Namespace(root="/tmp/definitely-missing-review-root-xyz", timeout=600, confirm_master=False)
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = SetupCli(store=NullSettingsStore()).execute(args)
        self.assertNotEqual(0, code)
        unique_fragment = "通常不返回 `X-OAuth-Scopes`"
        self.assertIn(unique_fragment, guidance)
        self.assertIn(unique_fragment, err.getvalue())


if __name__ == "__main__":
    unittest.main()
