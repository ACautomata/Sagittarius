from __future__ import annotations

import unittest
from pathlib import Path

from adapters.ci_assets import (
    AI_REVIEW_ACTION_REPO,
    AI_REVIEW_ACTION_SHA,
    CHECKOUT_ACTION_REPO,
    CHECKOUT_ACTION_SHA,
    DEFAULT_REVIEW_MODEL,
    CiAssetCatalog,
)
from review.model import SESSION_CLOSED_COST_NOTICE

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

    def test_agent_pretooluse_gate_and_delegation_package_documented(self) -> None:
        for phrase in (
            "Agent isolation gate (PreToolUse, matcher `Agent`)",
            "hooks/agent_pretooluse.py",
            "`subagent_type`",
            "`name`",
            "`description`",
            "`prompt`",
            "`model`",
            "capability-based",
            "read-only whitelist",
            "write-capable",
            "`Bash` counts as write",
            "`disallowedTools`",
            "`Read`",
            "`NotebookEdit`",
            "unknown custom subagent types",
            ".claude/agents",
            "plugins/cache",
            "`installed_plugins.json`",
            "`memory: user|project|local`",
            "namespace",
            "isolation=\"worktree\"",
            "`remote`",
            "fail-open",
            "permissionDecision",
            "permissionDecisionReason",
            "hookSpecificOutput",
            "ensure_ascii=False",
            "`0`",
            "`delegation`",
            "no `repository`",
        ):
            self.assertIn(phrase, self.text, phrase)
        self.assertIn("does not write `CLAUDE_PLUGIN_DATA`", self.text)
        for banned in ("RoleCategory", "`read_only`", "`merger`", "`implementer`"):
            section = self.text.split("### Agent isolation gate", 1)[1].split("\n---", 1)[0]
            self.assertNotIn(banned, section)

    def test_bash_tools_specifier_and_disallowed_tools_distinction_documented(self) -> None:
        section = self.text.split("### Agent isolation gate", 1)[1].split("\n---", 1)[0]
        for phrase in (
            "`Bash` counts as write",
            "`disallowedTools`",
            "removes the whole `Bash` tool",
            "`permissions.deny`",
        ):
            self.assertIn(phrase, section, phrase)
        self.assertNotIn("partial command restrictions", section)

    def test_ai_review_secret_gate_readonly_and_supply_chain_risk_docs(self) -> None:
        for phrase in (
            ".github/workflows/claude-review.yml",
            "ANTHROPIC_API_KEY",
            "gh secret list",
            "claude-review:auto",
            'review_max_turns: "100"',
            "glm-5.4[1m]",
            "https://open.bigmodel.cn/api/anthropic",
            "disabled: secret-missing",
            "skipped: init-exempt",
            "review_mode: enforce",
            "docs/code-review.md",
            "SAGITTARIUS_REVIEW_MODEL",
            "ACautomata/claude-code-action@fb9c25445318639cc4eb251e68a7f5ce141b6766",
            'review_rate_limit_max_wait_seconds: "300"',
            "rate_limited",
            "review_rate_limit",
            "remote-rate-limited",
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
        for banned in ("The exact 7 files", "no AI code review", "no `ANTHROPIC_API_KEY`", "claude-fable-5-2", "those steps skip cleanly and the job succeeds without calling the model", "5aa19aabb3e03f3ab659ee933eb053ebf9514e33", "v2.0.0", "1e09be844f3c33eb58c2c7262f10d8d6cc4b4937"):
            self.assertNotIn(banned, self.text)
        init_skill = (PLUGIN_ROOT / "skills" / "init" / "SKILL.md").read_text(encoding="utf-8")
        setup_skill = (PLUGIN_ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        for skill_text in (init_skill, setup_skill):
            self.assertIn(".github/workflows/claude-review.yml", skill_text)
            self.assertIn("ANTHROPIC_API_KEY", skill_text)
            self.assertNotIn("7 个 CI 资产文件", skill_text)
            self.assertNotIn("claude-fable-5-2", skill_text)
        self.assertIn("<!-- sagittarius-init -->", init_skill)
        self.assertIn("Secrets and variables", init_skill)
        self.assertIn("disabled: secret-missing", setup_skill)
        self.assertIn("skipped: fork-refused", setup_skill)
        self.assertIn("skipped: init-exempt", setup_skill)
        self.assertIn("skipped: init-exempt", init_skill)
        self.assertNotIn("远端评审步骤跳过", setup_skill)

    def test_ai_review_client_side_auto_mode_classifier_docs(self) -> None:
        for phrase in (
            'CLAUDE_CODE_AUTO_MODE_SERVER: "0"',
            "server-side safeguard",
            "client-side",
            "CLAUDE_CODE_AUTO_MODE_MODEL",
            "SAGITTARIUS_FAST_REVIEW_MODEL",
            "does not disable permission checks",
            "--permission-mode auto",
            'review_max_turns: "100"',
        ):
            self.assertIn(phrase, self.text, phrase)
        init_skill = (PLUGIN_ROOT / "skills" / "init" / "SKILL.md").read_text(encoding="utf-8")
        for phrase in (
            'CLAUDE_CODE_AUTO_MODE_SERVER: "0"',
            "server-side safeguard",
            "客户端",
            "CLAUDE_CODE_AUTO_MODE_MODEL",
            "SAGITTARIUS_FAST_REVIEW_MODEL",
            "不是关闭权限检查",
            "--permission-mode auto",
            'review_max_turns: "100"',
        ):
            self.assertIn(phrase, init_skill, phrase)

    def test_ai_review_docs_describe_opt_in_subscription_and_default_branch_command_path(self) -> None:
        init_skill = (PLUGIN_ROOT / "skills" / "init" / "SKILL.md").read_text(encoding="utf-8")
        docs_url = "https://github.com/ACautomata/claude-code-action/blob/fb9c25445318639cc4eb251e68a7f5ce141b6766/docs/code-review.md"
        for needle in (
            "glm-5.4[1m]",
            "v2.1.0",
            "https://open.bigmodel.cn/api/anthropic",
            "SAGITTARIUS_ANTHROPIC_BASE_URL",
            "SAGITTARIUS_REVIEW_MODEL",
            "disabled: secret-missing",
            "skipped: fork-refused",
            "always()",
            "fork",
            "@claude review always",
            "@claude review stop",
            "claude-review:auto",
            "review attach",
            "issue_comment",
            "默认分支",
            "skipped",
            "rate_limited",
            "review_rate_limit",
            "review_rate_limit_max_wait_seconds",
            docs_url,
        ):
            self.assertIn(needle, init_skill, needle)
            self.assertIn(needle, self.text, needle)
        for stale_ref in ("5aa19aabb3e03f3ab659ee933eb053ebf9514e33",):
            self.assertNotIn(stale_ref, init_skill)
            self.assertNotIn(stale_ref, self.text)
        for needle in ("显式", "opt-in", "首轮"):
            self.assertIn(needle, init_skill, needle)
        self.assertIn("review_mode: enforce", init_skill)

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
            "7 `soft_deny` + 1 `hard_deny`",
            "13 `permissions.deny`",
            "20-entry legacy whitelist",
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

    def test_dual_array_legacy_cleanup_and_remove_and_doctor_docs(self) -> None:
        guarantee = self.text.split("### Merge, cleanup, and write guarantees", 1)[1].split(
            "\n## ", 1
        )[0]
        self.assertIn("both `autoMode.soft_deny` and `autoMode.hard_deny`", guarantee)
        self.assertIn("20-entry legacy whitelist", guarantee)
        self.assertIn("legacy occurrences", guarantee)
        self.assertIn("legacy_soft_deny", guarantee)
        sync_skill = (PLUGIN_ROOT / "skills" / "sync" / "SKILL.md").read_text(encoding="utf-8")
        hard_bullet = next(
            line for line in sync_skill.splitlines() if line.startswith("- `autoMode.hard_deny`")
        )
        self.assertIn("20", hard_bullet)
        self.assertIn("白名单", hard_bullet)
        self.assertIn("File Write Roots", hard_bullet)
        self.assertIn("7+1+13", sync_skill)
        self.assertIn("legacy_soft_deny", sync_skill)
        setup_skill = (PLUGIN_ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("1 条 `autoMode.hard_deny`", setup_skill)
        self.assertIn("20 条", setup_skill)
        doctor_skill = (PLUGIN_ROOT / "skills" / "doctor" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("hard_deny", doctor_skill)
        self.assertIn("待清理旧条目", doctor_skill)
        self.assertIn("20 条 legacy 白名单", doctor_skill)

    def test_worktree_isolation_retirement_and_upgrade_order_documented(self) -> None:
        hard_section = self.text.split("### `autoMode.hard_deny`", 1)[1].split("\n### ", 1)[0]
        self.assertIn("File Write Roots", hard_section)
        self.assertNotIn("Worktree Isolation", hard_section)

        for phrase in (
            "7 `soft_deny`",
            "1 `hard_deny`",
            "13 `permissions.deny`",
            "20",
            "legacy_soft_deny",
            "`Worktree Isolation`",
            "Update the plugin first",
            "Immediately run `/sagittarius:sync` explicitly",
            "Verify with `/sagittarius:doctor`",
            "已全部同步",
            "deterministic Agent PreToolUse hook",
            "`setup`",
            "Stage 2",
            "before Step 2",
            "whether in `hard_deny` or manually moved to `soft_deny`",
            "never remove",
        ):
            self.assertIn(phrase, self.text, phrase)

        sync_section = self.text.split("### 5. `/sagittarius:sync`", 1)[1].split("### 6.", 1)[0]
        for phrase in (
            "7+1+13",
            "20-entry legacy whitelist",
            "`/sagittarius:sync`",
            "`/sagittarius:doctor`",
            "before Step 2",
            "whether in `hard_deny` or manually moved to `soft_deny`",
            "never remove",
        ):
            self.assertIn(phrase, sync_section, phrase)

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

    def test_review_four_commands_parameters_exit_codes_and_collaboration(self) -> None:
        for phrase in (
            "review status",
            "review attach",
            "review stop",
            "review resume",
            "https://github.com/<owner>/<repo>/pull/<N>",
            "--root",
            "--session-id",
            "CLAUDE_SESSION_ID",
            "review wait",
            "--wait-generation",
            "review prepare",
            "review verify",
            "review publish",
            "--files",
            "--message",
            "--no-wait",
            "review reconcile",
            "HEAD:refs/heads/",
        ):
            self.assertIn(phrase, self.text, phrase)
        self.assertRegex(self.text, r"status[^\n]{0,120}只读|只读[^\n]{0,120}status")
        self.assertIn("收敛", self.text)
        self.assertIn("可合并", self.text)
        for code_desc in ("退出码", "0", "1", "2"):
            self.assertIn(code_desc, self.text)

    def test_review_hooks_lifecycle_cost_and_security_contract_docs(self) -> None:
        for phrase in (
            "PostToolUse",
            "Bash",
            "asyncRewake",
            "gh pr create",
            "session_id",
            "agent_id",
            "MCP",
            "网页",
            "包装",
            "540",
            "600",
            "10 → 20 → 30",
            "30 分钟",
            "review-timeout",
            "SessionEnd",
            "session-closed",
            SESSION_CLOSED_COST_NOTICE,
            "issue_comment",
            "默认分支",
            "label 已移除、远端增量复审已停止；Ledger 状态文本待命令 workflow 在默认分支可用后同步",
            "unsubscribed",
            "escalated",
            "oscillation",
            "震荡",
            "review-standard-changed",
            "command-permission-denied",
            "remote-review-error",
            "remote-rate-limited",
            "rate_limited",
            "claude-review:auto",
            "REVIEW.md",
            "fork",
        ):
            self.assertIn(phrase, self.text, phrase)
        self.assertIn("exit 2", self.text)
        self.assertIn("exit 0", self.text)
        self.assertIn("不自动合并", self.text)
        self.assertIn("普通 CI", self.text)
        self.assertIn("人工", self.text)
        self.assertIn("设计稿", self.text)

    def test_live_opt_in_smoke_docs_and_no_credential_checklist(self) -> None:
        for phrase in (
            "SAGITTARIUS_LIVE_AI_REVIEW_TESTS",
            "SAGITTARIUS_LIVE_AI_REVIEW_REPO",
            "SAGITTARIUS_LIVE_AI_REVIEW_SECRET_READY",
            "tests.test_review_live_smoke",
            "一次性",
            "skip",
            "超时",
            "重试",
            "费用",
            "自担",
            "核对清单",
            "无凭证",
            "write",
            "maintain",
            "admin",
            "claude-review.yml",
            "stop",
        ):
            self.assertIn(phrase, self.text, phrase)
        self.assertNotIn("SAGITTARIUS_LIVE_AI_REVIEW_TESTS=1 make check", self.text)

    def test_readme_asset_file_list_matches_actual_asset_catalog_and_constants(self) -> None:
        catalog = CiAssetCatalog()
        target_files = catalog.target_files()
        section = self.text.split("### The exact 8 files", 1)[1].split("\n---", 1)[0]
        listed = []
        for line in section.splitlines():
            stripped = line.strip()
            if stripped.startswith("- `"):
                listed.append(stripped.split("`", 2)[1])
        self.assertEqual(sorted(target_files), sorted(listed), "README 8-file list must match CiAssetCatalog.target_files()")

        runner_dir = PLUGIN_ROOT / "assets" / "runner"
        runner_sources = sorted(
            p.name for p in runner_dir.iterdir()
            if p.is_file() and (p.suffix == ".py" or p.name == "gitflow.toml")
        )
        self.assertEqual(5, len(runner_sources))
        workflow_dir = PLUGIN_ROOT / "assets" / "workflows"
        workflow_sources = sorted(p.name for p in workflow_dir.iterdir() if p.is_file() and p.suffix == ".yml")
        self.assertEqual(3, len(workflow_sources))
        expected_assets = {f".github/workflows/{name}" for name in workflow_sources} | {
            f".github/sagittarius/{name}" for name in runner_sources
        }
        self.assertEqual(expected_assets, set(target_files))

        rulesets = catalog.rulesets()
        self.assertEqual({"protect-main-develop", "restrict-branch-creation"}, set(rulesets))
        for name in rulesets:
            self.assertNotIn(f".github/rulesets/{name}.json", target_files)

        for constant_ref in (
            f"{AI_REVIEW_ACTION_REPO}@{AI_REVIEW_ACTION_SHA}",
            f"{CHECKOUT_ACTION_REPO}@{CHECKOUT_ACTION_SHA}",
            DEFAULT_REVIEW_MODEL,
        ):
            self.assertIn(constant_ref, self.text, constant_ref)
        for sha in (AI_REVIEW_ACTION_SHA, CHECKOUT_ACTION_SHA):
            self.assertEqual(40, len(sha))
            int(sha, 16)
        for contract_phrase in (
            "personal fork",
            "review_mode: enforce",
            "both the `git-flow` and `AI review` status checks",
            "skipped: init-exempt",
            "steps.preflight.outputs.review_status == 'ready'",
            "env.ANTHROPIC_API_KEY != ''",
            "deploys a **read-only AI** review GitHub Actions workflow by default",
            "bun install",
            "install.sh",
        ):
            self.assertIn(contract_phrase, self.text, contract_phrase)


if __name__ == "__main__":
    unittest.main()
