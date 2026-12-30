"""Contract tests for CI workflow templates, ruleset templates and CiAssetCatalog."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from adapters.ci_assets import (
    AI_REVIEW_ACTION_REPO,
    AI_REVIEW_ACTION_SHA,
    AI_REVIEW_ASSET_VERSION,
    CHECKOUT_ACTION_SHA,
    DEFAULT_REVIEW_MODEL,
    CiAssetCatalog,
)
from adapters.config import GitFlowConfigLoader, PythonRulesLoader
from adapters.init_guard import GitFlowGuard
from bootstrap.model import AI_REVIEW_WORKFLOW_REL, BootstrapPolicy
from gitflow.model import GitFlowRules
from pythonlint.model import PythonRules

ROOT = Path(__file__).resolve().parents[1]
RUNNER_SUBDIR = ".github/sagittarius"
EXPECTED_WORKFLOWS = {
    ".github/workflows/git-flow-lint.yml",
    ".github/workflows/issue-branch-lifecycle.yml",
    AI_REVIEW_WORKFLOW_REL,
}
PINNED_ACTION_REF = "ACautomata/claude-code-action@5aa19aabb3e03f3ab659ee933eb053ebf9514e33"
PINNED_CHECKOUT_REF = "actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd"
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

    def block_lines(self, text: str, indent: str, key: str) -> list[str]:
        target = f"{indent}{key}:"
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if line.strip().startswith("#"):
                continue
            if line == target or line.startswith(f"{target} "):
                collected = []
                for follow in lines[index + 1:]:
                    if not follow.strip() or follow.strip().startswith("#"):
                        continue
                    current_indent = len(follow) - len(follow.lstrip(" "))
                    if current_indent <= len(indent):
                        break
                    collected.append(follow)
                return collected
        self.fail(f"missing YAML block {target!r}")

    def mapping_under(self, text: str, indent: str, key: str) -> dict[str, str]:
        result: dict[str, str] = {}
        width = len(indent) + 2
        for line in self.block_lines(text, indent, key):
            current = len(line) - len(line.lstrip(" "))
            if current != width or line.lstrip().startswith("- ") or ":" not in line:
                continue
            raw_key, _, raw_val = line.strip().partition(":")
            result[raw_key.strip()] = raw_val.strip()
        return result

    def job_block(self, text: str) -> str:
        lines = text.splitlines()
        jobs_index = next(i for i, line in enumerate(lines) if line == "jobs:")
        return "\n".join(lines[jobs_index + 1:])

    def job_if_line(self, job_text: str) -> str:
        for line in job_text.splitlines():
            if line.startswith("    if:"):
                return line.strip()
        self.fail("missing job-level if condition")

    def step_blocks(self, job_text: str) -> list[list[str]]:
        blocks: list[list[str]] = []
        current: list[str] = []
        for line in job_text.splitlines():
            if line.startswith("      - "):
                if current:
                    blocks.append(current)
                current = [line]
            elif current and (not line.strip() or line.startswith("        ")):
                current.append(line)
        if current:
            blocks.append(current)
        return blocks

    def mapping_or_list(self, text: str, indent: str, key: str) -> str:
        return "\n".join(self.block_lines(text, indent, key))

    def review_step_lines(self, text: str) -> list[str]:
        for block in self.step_blocks(self.job_block(text)):
            if f"uses: {PINNED_ACTION_REF}" in "\n".join(block):
                return block
        self.fail("missing pinned AI review action step")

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
        for forbidden in (".github/rulesets/protect-main-develop.json", "REVIEW.md"):
            self.assertNotIn(forbidden, self.files)

    def test_ai_review_workflow_supply_chain_triggers_concurrency_and_checkout(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        self.assertIn(f"uses: {PINNED_ACTION_REF}", text)
        self.assertIn(f"uses: {PINNED_CHECKOUT_REF}", text)
        self.assertIn("fetch-depth: 0", text)
        for line in text.splitlines():
            if line.strip().startswith("uses:"):
                self.assertRegex(line.strip(), r"^uses: [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")

        on_block = "\n".join(self.block_lines(text, "", "on"))
        self.assertIn("types: [opened, synchronize, reopened, ready_for_review]", on_block)
        self.assertIn("issue_comment:", on_block)
        self.assertIn("types: [created]", self.mapping_or_list(text, "  ", "issue_comment"))
        self.assertNotIn("pull_request_target", text)
        self.assertNotIn("branches:", text)
        self.assertNotIn("paths:", text)
        self.assertNotIn("paths-ignore", text)

        self.assertIn(
            "group: claude-review-${{ github.event.pull_request.number || github.event.issue.number }}",
            text,
        )
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn(
            "ref: ${{ github.event.pull_request.head.sha || github.event.repository.default_branch }}",
            text,
        )
        self.assertIn(f"sagittarius-ai-review-asset-version: {AI_REVIEW_ASSET_VERSION}", text)

    def test_ai_review_workflow_permissions_auth_inputs_and_readonly(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        perms = self.mapping_under(text, "", "permissions")
        self.assertEqual(
            {
                "contents": "read",
                "pull-requests": "write",
                "issues": "write",
            },
            perms,
        )
        for forbidden in (
            "id-token",
            "write-all",
            "plugin_marketplaces",
            "plugins:",
            "fallback-model",
            "approve",
            "request-changes",
            "git push",
            "gh pr review",
            "gh pr merge",
            "REVIEW.md",
        ):
            self.assertNotIn(forbidden, text)

        step_text = "\n".join(self.review_step_lines(text))
        with_block: dict[str, str] = {}
        with_lines = self.block_lines(step_text, "        ", "with")
        for line in with_lines:
            if len(line) - len(line.lstrip(" ")) == 10 and ":" in line:
                key, _, val = line.strip().partition(":")
                with_block[key] = val.strip()

        self.assertEqual("${{ secrets.ANTHROPIC_API_KEY }}", with_block.get("anthropic_api_key"))
        self.assertEqual("${{ secrets.GITHUB_TOKEN }}", with_block.get("github_token"))
        self.assertEqual("true", with_block.get("review"))
        self.assertEqual("observe", with_block.get("review_mode"))
        self.assertEqual("true", with_block.get("review_post_inline"))
        self.assertEqual('"3"', with_block.get("review_max_rounds"))
        self.assertEqual('"5"', with_block.get("review_max_nits"))
        self.assertEqual('"claude-review:auto"', with_block.get("review_subscription_label"))
        self.assertEqual('"false"', with_block.get("allow_fork_prs"))
        self.assertEqual('"true"', with_block.get("restrict_untrusted_prs"))
        self.assertIn(DEFAULT_REVIEW_MODEL, with_block["claude_args"])
        self.assertIn("--permission-mode auto", with_block["claude_args"])
        self.assertIn("--model", with_block["claude_args"])
        self.assertIn("vars.SAGITTARIUS_REVIEW_MODEL", with_block["claude_args"])

    def test_ai_review_workflow_init_exemption_and_secret_step_gate(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        job_text = self.job_block(text)
        job_if = self.job_if_line(job_text)
        self.assertNotIn("secrets", job_if)
        self.assertNotIn("draft", job_if)
        self.assertIn("github.event.pull_request.head.ref", job_if)
        self.assertIn("feature/issue-", job_if)
        self.assertIn("-init", job_if)
        self.assertIn("<!-- sagittarius-init -->", job_if)
        self.assertIn("github.event.issue.body", job_if)

        job_env = self.mapping_under(job_text, "    ", "env")
        self.assertEqual("${{ secrets.ANTHROPIC_API_KEY }}", job_env.get("ANTHROPIC_API_KEY"))

        step_text = "\n".join(self.review_step_lines(text))
        self.assertIn("if: ${{ env.ANTHROPIC_API_KEY != '' }}", step_text)

        for line in text.splitlines():
            if line.strip().startswith("if:"):
                self.assertNotIn("secrets.", line)
            if line.strip().startswith("run:"):
                self.assertNotIn("secrets.", line)
                self.assertNotIn("$ANTHROPIC_API_KEY", line)

        skip_condition_lines = [
            line for line in text.splitlines()
            if line.strip() == "if: ${{ env.ANTHROPIC_API_KEY == '' }}"
        ]
        self.assertEqual(1, len(skip_condition_lines))

    def test_centralized_supply_chain_constants_and_mirror_seam(self) -> None:
        self.assertEqual("ACautomata/claude-code-action", AI_REVIEW_ACTION_REPO)
        self.assertEqual("5aa19aabb3e03f3ab659ee933eb053ebf9514e33", AI_REVIEW_ACTION_SHA)
        self.assertEqual("de0fac2e4500dabe0009e67214ff5f5447ce83dd", CHECKOUT_ACTION_SHA)
        self.assertEqual("claude-fable-5-2", DEFAULT_REVIEW_MODEL)

        policy = BootstrapPolicy(GitFlowGuard(GitFlowRules(GitFlowConfigLoader().load())))
        master_files = policy.target_assets(self.catalog.target_files(), "master")
        self.assertEqual(self.files[AI_REVIEW_WORKFLOW_REL], master_files[AI_REVIEW_WORKFLOW_REL])
        self.assertNotIn("branches:", master_files[AI_REVIEW_WORKFLOW_REL])

        mirror_catalog = CiAssetCatalog(action_repo="my-org/claude-code-action")
        mirror_text = mirror_catalog.target_files()[AI_REVIEW_WORKFLOW_REL]
        self.assertIn(f"uses: my-org/claude-code-action@{AI_REVIEW_ACTION_SHA}", mirror_text)
        self.assertNotIn(AI_REVIEW_ACTION_REPO, mirror_text)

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
