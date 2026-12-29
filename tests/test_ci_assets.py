"""Contract tests for CI workflow templates, ruleset templates and CiAssetCatalog."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.config import GitFlowConfigLoader, PythonRulesLoader
from pythonlint.model import PythonRules

ROOT = Path(__file__).resolve().parents[1]
RUNNER_SUBDIR = ".github/sagittarius"
EXPECTED_WORKFLOWS = {
    ".github/workflows/git-flow-lint.yml",
    ".github/workflows/issue-branch-lifecycle.yml",
}
EXPECTED_RUNNER_NAMES = {
    "flowrules.py",
    "pr_lint.py",
    "lifecycle_core.py",
    "lifecycle.py",
    "gitflow.toml",
}


class CiAssetTemplateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = CiAssetCatalog()
        self.files = self.catalog.target_files()

    def test_target_files_mapping_is_exact_and_never_writes_forbidden_paths(self) -> None:
        expected = set(EXPECTED_WORKFLOWS) | {
            f"{RUNNER_SUBDIR}/{name}" for name in EXPECTED_RUNNER_NAMES
        }
        self.assertEqual(expected, set(self.files))
        for path, content in self.files.items():
            self.assertIsInstance(content, str)
            self.assertTrue(content.strip(), path)
            parts = Path(path).parts
            self.assertEqual(parts[0], ".github")
            self.assertNotEqual(parts[-1], "Makefile")
            self.assertNotIn("scripts", parts)
            self.assertNotIn(".githooks", parts)
            self.assertNotIn(".claude", parts)
            self.assertNotEqual(path, "gitflow.toml")
            self.assertNotEqual(path, "python-rules.toml")
            self.assertNotEqual(path, "AGENTS.md")
        for forbidden in (".github/rulesets/protect-main-develop.json",):
            self.assertNotIn(forbidden, self.files)

    def test_runner_config_copy_matches_single_source_config(self) -> None:
        bundled = (ROOT / "config" / "gitflow.toml").read_text(encoding="utf-8")
        self.assertEqual(bundled, self.files[f"{RUNNER_SUBDIR}/gitflow.toml"])
        config = GitFlowConfigLoader().load()
        self.assertEqual(("main", "develop"), tuple(config.protected))

    def test_runner_python_sources_pass_plugin_pythonlint_ast_rules(self) -> None:
        config = PythonRulesLoader().load()
        sources = {
            path: content
            for path, content in self.files.items()
            if path.endswith(".py")
        }
        violations = PythonRules(config).check_sources(sources, sources, sorted(sources))
        self.assertEqual([], [v.format() for v in violations])

    def test_git_flow_lint_workflow_structure_and_forbidden_steps(self) -> None:
        text = self.files[".github/workflows/git-flow-lint.yml"]
        self.assertRegex(text, r"(?m)^  git-flow:\s*$")
        self.assertRegex(text, r"(?m)^    branches: \[main, develop\]\s*$")
        self.assertIn("ref: ${{ github.event.pull_request.head.sha }}", text)
        self.assertIn("fetch-depth: 0", text)
        self.assertIn('git fetch origin "$BASE_BRANCH:refs/remotes/origin/$BASE_BRANCH"', text)
        self.assertIn(f"python3 {RUNNER_SUBDIR}/pr_lint.py", text)
        self.assertIn("PR_BODY: ${{ github.event.pull_request.body }}", text)
        self.assertIn("HEAD_BRANCH: ${{ github.event.pull_request.head.ref }}", text)
        self.assertIn("BASE_BRANCH: ${{ github.event.pull_request.base.ref }}", text)
        self.assertIn("contents: read", text)
        for forbidden in (
            "make",
            "unittest",
            "discover",
            "lint-python",
            "ANTHROPIC_API_KEY",
            "CLAUDE_PLUGIN_ROOT",
            "pr-agent",
            "pull_request.title",
        ):
            self.assertNotIn(forbidden, text, forbidden)
        run_lines = [line for line in text.splitlines() if line.strip().startswith("run:")]
        for line in run_lines:
            self.assertNotIn("${{", line, "run lines must not interpolate GitHub expressions")
        body_lines = text.split("run: |", 1)[1].splitlines()
        self.assertFalse(any("${{" in line for line in body_lines), body_lines)

    def test_issue_lifecycle_workflow_triggers_permissions_concurrency_and_env(self) -> None:
        text = self.files[".github/workflows/issue-branch-lifecycle.yml"]
        self.assertIn("types: [closed]", text)
        self.assertRegex(text, r"(?m)^    branches: \[main, develop\]\s*$")
        self.assertRegex(text, r"(?m)^  issues:\s*$")
        self.assertRegex(text, r"(?m)^  delete:\s*$")
        self.assertIn('cron: "17 * * * *"', text)
        self.assertRegex(text, r"(?m)^  workflow_dispatch:\s*$")
        for permission in ("contents: write", "issues: write", "pull-requests: read"):
            self.assertIn(permission, text)
        self.assertIn(
            "group: ${{ github.event_name == 'delete' && format('issue-branch-watchdog-{0}', github.event.ref) || 'issue-branch-lifecycle' }}",
            text,
        )
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn(
            "if: github.event_name != 'pull_request' || github.event.pull_request.merged == true",
            text,
        )
        self.assertIn("ref: ${{ github.event.pull_request.base.ref || github.event.repository.default_branch }}", text)
        for env_line in (
            "GH_TOKEN: ${{ github.token }}",
            "EVENT_NAME: ${{ github.event_name }}",
            "PR_NUMBER: ${{ github.event.pull_request.number }}",
            "ISSUE_NUMBER: ${{ github.event.issue.number }}",
            "DELETED_REF: ${{ github.event.ref }}",
            "DELETED_REF_TYPE: ${{ github.event.ref_type }}",
        ):
            self.assertIn(env_line, text)
        self.assertIn(f"run: python3 {RUNNER_SUBDIR}/lifecycle.py", text)
        for forbidden in (
            "make",
            "CLAUDE_PLUGIN_ROOT",
            "ANTHROPIC_API_KEY",
            "GH_ADMIN_TOKEN",
            "unittest",
            "pr-agent",
            "triage",
        ):
            self.assertNotIn(forbidden, text, forbidden)
        self.assertIsNone(re.search(r"\$\{\{[^}]+\}\}", text.split("run: python3", 1)[1]))

    def test_protect_main_develop_ruleset(self) -> None:
        rulesets = self.catalog.rulesets()
        self.assertEqual({"protect-main-develop", "restrict-branch-creation"}, set(rulesets))
        data = json.loads(rulesets["protect-main-develop"])
        self.assertEqual("protect-main-develop", data["name"])
        self.assertEqual("branch", data["target"])
        self.assertEqual("active", data["enforcement"])
        self.assertEqual(
            {"include": ["refs/heads/main", "refs/heads/develop"], "exclude": []},
            data["conditions"]["ref_name"],
        )
        by_type = {rule["type"]: rule for rule in data["rules"]}
        self.assertEqual(
            {"deletion", "non_fast_forward", "pull_request", "required_status_checks"},
            set(by_type),
        )
        pr_params = by_type["pull_request"]["parameters"]
        self.assertEqual(0, pr_params["required_approving_review_count"])
        self.assertIs(True, pr_params["required_review_thread_resolution"])
        self.assertIs(False, pr_params["require_code_owner_review"])
        checks = by_type["required_status_checks"]["parameters"]["required_status_checks"]
        self.assertEqual([{"context": "git-flow", "integration_id": 15368}], checks)
        self.assertNotIn("label", json.dumps(data).lower())

    def test_restrict_branch_creation_ruleset_whitelist_only(self) -> None:
        data = json.loads(self.catalog.rulesets()["restrict-branch-creation"])
        self.assertEqual("restrict-branch-creation", data["name"])
        self.assertEqual("branch", data["target"])
        self.assertEqual("active", data["enforcement"])
        self.assertEqual(["~ALL"], data["conditions"]["ref_name"]["include"])
        self.assertEqual(
            {
                "refs/heads/main",
                "refs/heads/develop",
                "refs/heads/feature/*",
                "refs/heads/release/*",
                "refs/heads/hotfix/*",
                "refs/heads/support/*",
            },
            set(data["conditions"]["ref_name"]["exclude"]),
        )
        self.assertEqual([{"type": "creation"}], data["rules"])
        lowered = json.dumps(data).lower()
        for forbidden in ("worktree", "triage", "review", "label"):
            self.assertNotIn(forbidden, lowered)
