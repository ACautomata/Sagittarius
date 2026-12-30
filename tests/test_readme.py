from __future__ import annotations

import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class ReadmeDocumentationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")

    def test_what_it_is_and_installation_scope_decoupling(self) -> None:
        for phrase in (
            "self-contained",
            "read-only AI",
            "ANTHROPIC_API_KEY",
            ".claude/rules/",
            "CLAUDE.md",
            "--plugin-dir",
            "/plugin marketplace add",
            "/plugin install sagittarius@sagittarius",
            "$CLAUDE_CONFIG_DIR/settings.json",
            "~/.claude/settings.json",
            "user",
            "project",
            "local",
        ):
            self.assertIn(phrase, self.text, phrase)
        for banned in ("pr-agent:", "review:rethink", "pstack", "mattpocock"):
            self.assertNotIn(banned, self.text)

    def test_all_six_entry_commands_documented(self) -> None:
        for cmd in (
            "/sagittarius:gitflow",
            "/sagittarius:init",
            "/sagittarius:lint",
            "/sagittarius:doctor",
            "/sagittarius:sync",
            "/sagittarius:setup",
            "/sagittarius:sync remove",
        ):
            self.assertIn(cmd, self.text, cmd)
        for option in ("--root", "--timeout", "--confirm-master"):
            self.assertIn(option, self.text, option)
        self.assertIn("disable-model-invocation", self.text)
        self.assertIn("9-step", self.text)

    def test_auto_init_boundary_and_eight_target_files(self) -> None:
        self.assertIn("The exact 8 files", self.text)
        self.assertNotIn("The exact 7 files", self.text)
        for phrase in (
            ".github/workflows/git-flow-lint.yml",
            ".github/workflows/issue-branch-lifecycle.yml",
            ".github/workflows/claude-review.yml",
            ".github/sagittarius/flowrules.py",
            ".github/sagittarius/gitflow.toml",
            ".github/sagittarius/lifecycle.py",
            ".github/sagittarius/lifecycle_core.py",
            ".github/sagittarius/pr_lint.py",
            "feature/issue-<N>-init",
            "Only before",
            "pure Q&A",
            "CLAUDE_PLUGIN_ROOT",
            "CLAUDE_PLUGIN_DATA",
            "python-injection.json",
            "Read|Edit|Write",
            "config/gitflow.toml",
            "config/python-rules.toml",
            "config/settings-rules.json",
            ".github/sagittarius/gitflow.toml",
        ):
            self.assertIn(phrase, self.text, phrase)
        self.assertIn(".github/sagittarius/gitflow.toml", self.text)

    def test_ai_review_secret_gate_readonly_and_supply_chain_risk_docs(self) -> None:
        for phrase in (
            ".github/workflows/claude-review.yml",
            "ANTHROPIC_API_KEY",
            "gh secret list",
            "claude-review:auto",
            "claude-fable-5-2",
            "SAGITTARIUS_REVIEW_MODEL",
            "ACautomata/claude-code-action@5aa19aabb3e03f3ab659ee933eb053ebf9514e33",
            "actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd",
            "feature/issue-*-init",
            "<!-- sagittarius-init -->",
            "Git Flow readiness",
            "AI review readiness",
            "bun install --production",
            "--frozen-lockfile",
            "install.sh",
            "curl",
            "ubuntu-latest",
            "adapters/ci_assets.py",
            "Secrets and variables",
        ):
            self.assertIn(phrase, self.text, phrase)
        for banned in ("The exact 7 files", "no AI code review", "no `ANTHROPIC_API_KEY`"):
            self.assertNotIn(banned, self.text)
        init_skill = (PLUGIN_ROOT / "skills" / "init" / "SKILL.md").read_text(encoding="utf-8")
        setup_skill = (PLUGIN_ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        for skill_text in (init_skill, setup_skill):
            self.assertIn(".github/workflows/claude-review.yml", skill_text)
            self.assertIn("ANTHROPIC_API_KEY", skill_text)
            self.assertNotIn("7 个 CI 资产文件", skill_text)
        self.assertIn("<!-- sagittarius-init -->", init_skill)
        self.assertIn("Secrets and variables", init_skill)

    def test_worktree_mapping_and_native_permission_rule_details(self) -> None:
        for phrase in (
            "worktree-*",
            "worktree/*",
            "HEAD:refs/heads/feature/issue-<N>-<slug>",
            "support/*",
            "Depend on Ports",
            "Layout",
            "Class Shape",
            "Model Owns Rules",
            "Task Logic",
            "No Scripts Directory",
            "Explicit Imports",
            "Worktree Isolation",
            "File Write Roots",
            '"$defaults"',
            "17",
            "cmake",
            "CTest",
            "symlink",
            "find_spec",
            "sys.modules",
            "master",
        ):
            self.assertIn(phrase, self.text, phrase)
        for tool in (
            "EnterPlanMode",
            "ExitPlanMode",
            "DesignSync",
            "NotebookEdit",
            "RemoteTrigger",
            "ReportFindings",
            "ScheduleWakeup",
            "AskUserQuestion",
            "CronCreate",
            "ExitWorktree",
            "EnterWorktree",
            "CronDelete",
            "CronList",
        ):
            self.assertIn(tool, self.text, tool)

    def test_uninstall_order_and_development_self_checks(self) -> None:
        remove_pos = self.text.index("/sagittarius:sync remove")
        plugin_pos = self.text.index("/plugin uninstall")
        self.assertLess(remove_pos, plugin_pos)
        for phrase in (
            "~/.claude/rules/",
            "architecture.md",
            "python.md",
            "rulesets",
            "make help",
            "make lint",
            "make test",
            "make check",
            "plugin validate",
            "Non-GitHub",
        ):
            self.assertIn(phrase, self.text, phrase)


if __name__ == "__main__":
    unittest.main()
