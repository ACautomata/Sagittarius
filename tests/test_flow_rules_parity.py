from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from typing import Any

from adapters.config import GitFlowConfigLoader
from gitflow.model import GitFlowRules

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
RUNNER_FLOWRULES_PATH = PLUGIN_ROOT / "assets" / "runner" / "flowrules.py"
RUNNER_GITFLOW_TOML_PATH = PLUGIN_ROOT / "assets" / "runner" / "gitflow.toml"

BRANCH_NAME_CASES = (
    "feature/add-login",
    "feature/issue-8-init-orchestration",
    "release/1.2.3",
    "hotfix/0.1.2",
    "support/1.x",
    "feature/" + "a" * 64,
    "feature/" + "a" * 65,
    "feature/UPPERCASE",
    "feature/under_score",
    "random-branch",
    "chore/thing",
    "worktree-agent-123",
)

PROTECTED_BRANCH_CASES = ("main", "develop", "refs/heads/main", "refs/heads/develop")

SHORT_LIVED_DELETION_CASES = (
    "feature/issue-8-init",
    "release/1.0.0",
    "hotfix/2.1.0",
    "support/1.x",
    "support/2.x",
    "main",
    "develop",
    "non-flow-branch",
)

COMMIT_MESSAGE_CASES = (
    "feat(ci): initialize git flow workflows (#8)",
    "fix: simple bug fix",
    "chore: no scope message",
    "feat!: breaking change",
    "feat(api)!: breaking with scope",
    "unknown: type not in whitelist",
    "feat: ",
    "feat: trailing period.",
    "feat(Scope): uppercase scope",
    "feat(BadScope!): bad scope",
    "feat(no scope): space in scope",
    "leading space",
    " leading space",
    "trailing space ",
    "",
    "# only comment",
    "Merge branch 'feature/x' into develop",
    "Merge pull request #12 from owner/feature/x",
    'Revert "feat: change"',
    "feat: valid header\n\nBody paragraph with detail.",
    "feat: valid header\nsecond line without blank separator",
    "feat: " + "x" * 94,
    "feat: " + "x" * 95,
)

PR_CASES = (
    ("feature/issue-8-init", "develop", "Closes #8"),
    ("feature/issue-8-init", "main", "Closes #8"),
    ("feature/add-login", "develop", "Fixes #12"),
    ("feature/add-login", "develop", "See https://github.com/acme/demo/issues/44 for details"),
    ("feature/add-login", "develop", "owner/repo#9 reference only without keyword"),
    ("feature/add-login", "develop", "Refs https://github.com/acme/demo/issues/9"),
    ("feature/add-login", "develop", "No issue reference here"),
    ("release/1.2.3", "main", "Closes #5"),
    ("release/1.2.3", "develop", "Closes #5"),
    ("hotfix/1.0.1", "main", "Fixes #7"),
    ("hotfix/1.0.1", "develop", "Fixes #7"),
    ("main", "develop", "Refs https://github.com/acme/demo/issues/1"),
    ("main", "develop", "Syncing branches"),
    ("main", "main", "Closes #1"),
    ("develop", "main", "Closes #1"),
    ("feature/" + "a" * 65, "develop", "Closes #3"),
    ("bad-branch", "develop", "Closes #3"),
    ("worktree-agent-x", "develop", "Closes #3"),
)


class FlowRulesParityTest(unittest.TestCase):
    def runner_module(self) -> Any:
        spec = importlib.util.spec_from_file_location("sagittarius_runner_flowrules_parity", RUNNER_FLOWRULES_PATH)
        if spec is None or spec.loader is None:
            self.fail(f"cannot build import spec for {RUNNER_FLOWRULES_PATH}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def both_rules(self) -> tuple[GitFlowRules, Any]:
        plugin_rules = GitFlowRules(GitFlowConfigLoader().load())
        module = self.runner_module()
        flow_config = module.FlowConfigParser().from_file(RUNNER_GITFLOW_TOML_PATH)
        return plugin_rules, module.FlowRules(flow_config)

    @staticmethod
    def codes(violations: Any) -> set[str]:
        return {v.code for v in violations}

    def test_configs_have_matching_shared_rule_values(self) -> None:
        plugin_cfg = GitFlowConfigLoader().load()
        module = self.runner_module()
        runner_cfg = module.FlowConfigParser().from_file(RUNNER_GITFLOW_TOML_PATH)
        self.assertEqual(plugin_cfg.protected, runner_cfg.protected)
        self.assertEqual(plugin_cfg.max_branch_length, runner_cfg.max_branch_length)
        self.assertEqual(plugin_cfg.commit_types, runner_cfg.commit_types)
        self.assertEqual(plugin_cfg.scope_pattern, runner_cfg.scope_pattern)
        self.assertEqual(plugin_cfg.max_header_length, runner_cfg.max_header_length)
        self.assertEqual(plugin_cfg.forbid_trailing_period, runner_cfg.forbid_trailing_period)
        self.assertEqual(plugin_cfg.issue_link_patterns, runner_cfg.issue_link_patterns)
        self.assertEqual(plugin_cfg.branch_issue_patterns, runner_cfg.branch_issue_patterns)
        plugin_targets = [(r.name, r.pattern, r.source, r.target, r.short_lived) for r in plugin_cfg.branch_types]
        runner_targets = [(r.name, r.pattern, r.source, r.target, r.short_lived) for r in runner_cfg.branch_types]
        self.assertEqual(plugin_targets, runner_targets)

    def test_remote_branch_naming_and_length_parity(self) -> None:
        plugin, runner = self.both_rules()
        for name in BRANCH_NAME_CASES:
            with self.subTest(branch=name):
                self.assertEqual(
                    self.codes(plugin.check_remote_branch_name(name)),
                    self.codes(runner.check_remote_branch_name(name)),
                )
        # Sanity check explicit expected codes for boundary cases.
        self.assertEqual(set(), self.codes(runner.check_remote_branch_name("feature/" + "a" * 64)))
        self.assertEqual({"GF103"}, self.codes(runner.check_remote_branch_name("feature/" + "a" * 65)))
        self.assertEqual({"GF102"}, self.codes(runner.check_remote_branch_name("random-branch")))

    def test_protected_branch_rules_parity(self) -> None:
        plugin, runner = self.both_rules()
        for name in PROTECTED_BRANCH_CASES:
            with self.subTest(branch=name):
                self.assertTrue(plugin.is_protected(name))
                self.assertEqual(plugin.is_protected(name), runner.is_protected(name))
                self.assertEqual(
                    self.codes(plugin.check_remote_branch_name(name)),
                    self.codes(runner.check_remote_branch_name(name)),
                )
        self.assertEqual({"GF105"}, self.codes(plugin.check_remote_branch_name("main")))

    def test_short_lived_branch_deletion_and_support_exception_parity(self) -> None:
        plugin, runner = self.both_rules()
        for branch in SHORT_LIVED_DELETION_CASES:
            with self.subTest(branch=branch):
                plugin_short = plugin.is_short_lived(branch)
                runner_short = runner.is_short_lived(branch)
                self.assertEqual(plugin_short, runner_short)
                plugin_codes = self.codes(plugin.check_deletion(branch))
                if runner_short or plugin.is_protected(branch):
                    self.assertIn("GF301", plugin_codes)
                else:
                    self.assertNotIn("GF301", plugin_codes)
        self.assertFalse(runner.is_short_lived("support/1.x"))
        self.assertTrue(runner.is_short_lived("feature/issue-8-init"))

    def test_conventional_commit_message_parity(self) -> None:
        plugin, runner = self.both_rules()
        for message in COMMIT_MESSAGE_CASES:
            with self.subTest(message=message):
                self.assertEqual(
                    self.codes(plugin.check_message(message)),
                    self.codes(runner.check_message(message)),
                )
        exact_100 = "feat: " + "x" * 94
        over_100 = "feat: " + "x" * 95
        self.assertEqual(100, len(exact_100))
        self.assertEqual(101, len(over_100))
        self.assertEqual(set(), self.codes(runner.check_message(exact_100)))
        self.assertEqual({"GF203"}, self.codes(runner.check_message(over_100)))

    def test_pr_flow_target_and_issue_link_parity(self) -> None:
        plugin, runner = self.both_rules()
        for head, base, body in PR_CASES:
            with self.subTest(head=head, base=base, body=body):
                plugin_codes = self.codes(
                    plugin.check_pull_request(head, base, body, check_commits=False, is_github=True)
                )
                runner_codes = self.codes(
                    runner.check_pull_request(head, base, body, check_commits=False)
                )
                self.assertEqual(plugin_codes, runner_codes)
                self.assertEqual(plugin.is_sync_pr(head, base), runner.is_sync_pr(head, base))
        self.assertEqual(set(), self.codes(runner.check_pull_request("feature/a", "develop", "Closes #1", check_commits=False)))
        self.assertEqual({"GF401"}, self.codes(runner.check_pull_request("feature/a", "develop", "no link", check_commits=False)))
        self.assertIn("GF104", self.codes(runner.check_pull_request("feature/a", "main", "Closes #1", check_commits=False)))
        self.assertEqual({"GF401"}, self.codes(runner.check_issue_link("")))


if __name__ == "__main__":
    unittest.main()
