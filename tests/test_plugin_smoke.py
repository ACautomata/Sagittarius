from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adapters.config import SettingsRulesLoader
from adapters.process import SubprocessRunner
from bootstrap.model import InitOptions
from tests.test_init_end_to_end import E2ERepoSandbox, PreToolUseCheckingRunner

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SESSIONSTART_HOOK = PLUGIN_ROOT / "hooks" / "sessionstart.py"
POSTTOOLUSE_HOOK = PLUGIN_ROOT / "hooks" / "posttooluse.py"
PRETOOLUSE_HOOK = PLUGIN_ROOT / "hooks" / "pretooluse.py"
CLI_PATH = PLUGIN_ROOT / "cli.py"
LINT_WORKFLOW_REL = ".github/workflows/git-flow-lint.yml"
LIFECYCLE_WORKFLOW_REL = ".github/workflows/issue-branch-lifecycle.yml"


class PluginEndToEndSmokeTest(unittest.TestCase):
    def sha256(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def run_script(
        self,
        script: Path,
        args: list[str],
        env: dict[str, str],
        cwd: Path,
        stdin_text: str = "",
        timeout: int = 90,
    ) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [sys.executable, str(script), *args],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
            cwd=str(cwd),
            timeout=timeout,
        )
        self.assertEqual(0, proc.returncode, f"{script} failed: {proc.stdout}\n{proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        return proc

    def session_start_context(self, sandbox: E2ERepoSandbox, source: str = "startup") -> str:
        payload = {
            "hook_event_name": "SessionStart",
            "source": source,
            "cwd": str(sandbox.root),
            "session_id": "smoke-session",
        }
        proc = self.run_script(
            SESSIONSTART_HOOK, [], sandbox.env, sandbox.root, json.dumps(payload)
        )
        self.assertTrue(proc.stdout.strip(), "SessionStart must emit context JSON")
        data = json.loads(proc.stdout)
        return data["hookSpecificOutput"]["additionalContext"]

    def post_tooluse_read_py(
        self, sandbox: E2ERepoSandbox, py_file: Path, agent_id: str | None = None
    ) -> dict:
        payload = {
            "session_id": "smoke-session",
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "cwd": str(sandbox.root),
            "tool_input": {"file_path": str(py_file)},
        }
        if agent_id is not None:
            payload["agent_id"] = agent_id
        proc = self.run_script(
            POSTTOOLUSE_HOOK, [], sandbox.env, sandbox.root, json.dumps(payload)
        )
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def pretooluse_decision(self, sandbox: E2ERepoSandbox, command: str) -> dict:
        payload = {
            "session_id": "smoke-session",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": str(sandbox.root),
            "tool_input": {"command": command},
        }
        proc = self.run_script(
            PRETOOLUSE_HOOK, [], sandbox.env, sandbox.root, json.dumps(payload)
        )
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def test_full_isolated_smoke_session_init_hooks_sync_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            rules = SettingsRulesLoader().load()
            retired_rule = rules.legacy_soft_deny[-1]
            self.assertTrue(retired_rule.startswith("Worktree Isolation: "))
            seed = {
                "env": {"SENTINEL": "keep-secret-unprinted"},
                "autoMode": {
                    "soft_deny": ["$defaults", "user custom soft rule", retired_rule],
                    "hard_deny": ["user custom hard rule", retired_rule],
                },
                "permissions": {
                    "deny": ["UserCustomTool"],
                    "allow": ["Bash(git status)"],
                },
            }
            sandbox.settings_path.write_text(json.dumps(seed, indent=2), encoding="utf-8")
            settings_initial_hash = self.sha256(sandbox.settings_path)

            # 1) Uninitialized SessionStart emits auto-init guidance; hooks never write settings.
            ctx_first = self.session_start_context(sandbox, "startup")
            self.assertIn("仅在做代码/分支写操作前执行", ctx_first)
            self.assertIn("纯问答不执行", ctx_first)
            self.assertLess(len(ctx_first), 8_000)
            self.assertEqual(settings_initial_hash, self.sha256(sandbox.settings_path))

            ctx_compact = self.session_start_context(sandbox, "compact")
            self.assertEqual(ctx_first, ctx_compact)

            # PostToolUse injects python.md once per (session_id, agent_id) and writes only CLAUDE_PLUGIN_DATA.
            sample_py = sandbox.root / "sample.py"
            sample_py.write_text("VALUE = 1\n", encoding="utf-8")

            injected_main_1 = self.post_tooluse_read_py(sandbox, sample_py)
            self.assertTrue(injected_main_1, "first .py touch should inject python.md")
            injected_main_2 = self.post_tooluse_read_py(sandbox, sample_py)
            self.assertEqual({}, injected_main_2, "duplicate .py touch must not re-inject")
            injected_agent = self.post_tooluse_read_py(sandbox, sample_py, agent_id="sub-agent-1")
            self.assertTrue(injected_agent, "distinct subagent must receive python.md once")
            ledger_file = sandbox.data_dir / "python-injection.json"
            self.assertTrue(ledger_file.is_file())
            self.assertFalse((sandbox.root / "python-injection.json").exists())
            self.assertFalse((PLUGIN_ROOT / "python-injection.json").exists())
            self.assertEqual(settings_initial_hash, self.sha256(sandbox.settings_path))

            # PreToolUse allows safe commands and denies bypasses without touching settings.
            self.assertEqual({}, self.pretooluse_decision(sandbox, "git status"))
            denied = self.pretooluse_decision(sandbox, "git push origin main")
            self.assertEqual("deny", denied.get("permissionDecision"))
            self.assertEqual(settings_initial_hash, self.sha256(sandbox.settings_path))
            self.assertFalse((sandbox.root / ".claude").exists())
            self.assertFalse((sandbox.root / "CLAUDE.md").exists())

            # 2) Init use case executes compliant closed loop gated by PreToolUse hooks.
            runner = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
            with mock.patch.dict("os.environ", sandbox.env, clear=True):
                use_case = sandbox.build_use_case(runner)
                summary = use_case.execute(
                    InitOptions(root=sandbox.root, timeout_seconds=30, poll_interval_seconds=0.05)
                )
            self.assertEqual([], runner.denials)
            self.assertTrue(summary.merged_now)
            self.assertEqual("feature/issue-1-init", summary.branch)
            self.assertEqual(settings_initial_hash, self.sha256(sandbox.settings_path))

            # 3) Stay on main (init never switches user branch): SessionStart still recognizes
            # local develop + workflows inside the local develop tree without any checkout.
            self.assertEqual("main", sandbox.git_at(sandbox.root, "symbolic-ref", "--short", "HEAD"))
            self.assertFalse((sandbox.root / LINT_WORKFLOW_REL).is_file())
            ctx_ready = self.session_start_context(sandbox, "startup")
            self.assertNotIn("仅在做代码/分支写操作前执行", ctx_ready)
            self.assertNotIn("--confirm-master", ctx_ready)
            self.assertIn("Git Flow Core Guards", ctx_ready)
            self.assertEqual("main", sandbox.git_at(sandbox.root, "symbolic-ref", "--short", "HEAD"))

            # And when user also switches to synced local develop, guidance stays absent.
            sandbox.git_at(sandbox.root, "switch", "develop")
            self.assertTrue((sandbox.root / LINT_WORKFLOW_REL).is_file())
            self.assertTrue((sandbox.root / LIFECYCLE_WORKFLOW_REL).is_file())
            self.assertEqual(
                sandbox.git_at(sandbox.root, "rev-parse", "HEAD"),
                sandbox.git_at(sandbox.root, "rev-parse", "origin/develop"),
            )
            ctx_on_develop = self.session_start_context(sandbox, "startup")
            self.assertNotIn("仅在做代码/分支写操作前执行", ctx_on_develop)
            self.assertEqual(settings_initial_hash, self.sha256(sandbox.settings_path))

            # 4) Only explicit sync CLI writes user settings; remove restores plugin entries exactly.
            self.assertEqual((7, 1, 13, 20), (
                len(rules.soft_deny),
                len(rules.hard_deny),
                len(rules.permissions_deny),
                len(rules.legacy_soft_deny),
            ))

            doctor_before = self.run_script(
                CLI_PATH, ["doctor"], sandbox.env, sandbox.root, timeout=30
            )
            self.assertIn("存在 1 条待清理旧条目", doctor_before.stdout)
            self.assertNotIn("已全部同步\n", doctor_before.stdout)
            self.assertEqual(settings_initial_hash, self.sha256(sandbox.settings_path))

            sync_proc = self.run_script(
                CLI_PATH, ["sync"], sandbox.env, sandbox.root, timeout=30
            )
            self.assertIn("精确清理旧规则 2 条", sync_proc.stdout)
            self.assertNotIn("keep-secret-unprinted", sync_proc.stdout + sync_proc.stderr)
            synced_text = sandbox.settings_path.read_text(encoding="utf-8")
            synced = json.loads(synced_text)
            self.assertEqual("keep-secret-unprinted", synced["env"]["SENTINEL"])
            soft = synced["autoMode"]["soft_deny"]
            self.assertEqual("$defaults", soft[0])
            self.assertIn("user custom soft rule", soft)
            for rule in rules.soft_deny:
                self.assertIn(rule, soft)
            hard = synced["autoMode"]["hard_deny"]
            self.assertNotIn("$defaults", hard)
            self.assertIn("user custom hard rule", hard)
            self.assertNotIn(retired_rule, soft)
            self.assertNotIn(retired_rule, hard)
            self.assertEqual(1, hard.count(rules.hard_deny[0]))
            self.assertEqual(["user custom hard rule", rules.hard_deny[0]], hard)
            perm = synced["permissions"]["deny"]
            self.assertIn("UserCustomTool", perm)
            self.assertEqual(14, len(perm))
            self.assertNotIn("$defaults", perm)
            for tool in rules.permissions_deny:
                self.assertIn(tool, perm)
            self.assertEqual(
                ["Bash(git status)"], synced["permissions"]["allow"]
            )

            # Hooks after sync still do not modify settings.
            synced_hash = self.sha256(sandbox.settings_path)
            self.session_start_context(sandbox, "startup")
            self.assertEqual(synced_hash, self.sha256(sandbox.settings_path))

            remove_proc = self.run_script(
                CLI_PATH, ["sync", "remove"], sandbox.env, sandbox.root, timeout=30
            )
            self.assertNotIn("keep-secret-unprinted", remove_proc.stdout + remove_proc.stderr)
            removed = json.loads(sandbox.settings_path.read_text(encoding="utf-8"))
            self.assertEqual(["$defaults", "user custom soft rule"], removed["autoMode"]["soft_deny"])
            self.assertEqual(["user custom hard rule"], removed["autoMode"]["hard_deny"])
            self.assertEqual(["UserCustomTool"], removed["permissions"]["deny"])
            self.assertNotIn(retired_rule, sandbox.settings_path.read_text(encoding="utf-8"))
            self.assertEqual("keep-secret-unprinted", removed["env"]["SENTINEL"])
            self.assertEqual(["Bash(git status)"], removed["permissions"]["allow"])


class PluginCompositionContractTest(unittest.TestCase):
    def test_manifest_has_no_dependencies_or_user_config_and_skills_are_single_word(self) -> None:
        manifest = json.loads(
            (PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        marketplace = json.loads(
            (PLUGIN_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
        )
        for forbidden in ("dependencies", "enabledPlugins", "extraKnownMarketplaces", "userConfig"):
            self.assertNotIn(forbidden, manifest)
            self.assertNotIn(forbidden, marketplace)
        self.assertFalse((PLUGIN_ROOT / "commands").exists())

        skills_dir = PLUGIN_ROOT / "skills"
        names = []
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            self.assertRegex(entry.name, r"^[a-z]+$")
            skill_md = entry / "SKILL.md"
            self.assertTrue(skill_md.is_file(), skill_md)
            text = skill_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"))
            _, frontmatter, _ = text.split("---\n", 2)
            fields = dict(
                line.split(":", 1)
                for line in frontmatter.splitlines()
                if ":" in line
            )
            self.assertTrue(fields.get("description", "").strip(), entry.name)
            names.append(entry.name)

        for expected in ("gitflow", "init", "lint", "doctor", "sync"):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
