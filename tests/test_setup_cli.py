from __future__ import annotations

import argparse
import hashlib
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

from adapters.config import SettingsRulesLoader
from adapters.setup_cli import RepositoryInitializer, SetupCli
from bootstrap.model import InitOptions, InitSummary
from settings.model import DEFAULTS_MARKER, SettingsError
from settings.repository import SettingsStore
from tests.test_init_end_to_end import E2ERepoSandbox, PLUGIN_ROOT


class RecordingSettingsStore(SettingsStore):
    def __init__(
        self,
        payload: dict[str, Any] | None,
        events: list[str],
        write_error: SettingsError | None = None,
    ) -> None:
        self.payload = payload
        self.events = events
        self.write_error = write_error
        self.path = Path("/virtual/user-settings/settings.json")

    def settings_path(self) -> Path:
        return self.path

    def read(self) -> dict[str, Any] | None:
        self.events.append("settings.read")
        return None if self.payload is None else dict(self.payload)

    def write(self, settings: Mapping[str, Any]) -> None:
        self.events.append("settings.write")
        if self.write_error is not None:
            raise self.write_error
        self.payload = dict(settings)


class RecordingRepositoryInitializer(RepositoryInitializer):
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def execute(self, params: InitOptions) -> InitSummary:
        self.events.append("init.execute")
        return InitSummary(
            root=params.root,
            repo="acme/demo",
            default_branch="main",
            develop_created=False,
            issue_number=1,
            branch="feature/issue-1-init",
            pull_request_number=1,
            pull_request_url="https://github.com/acme/demo/pull/1",
            merged_now=False,
            files_written=0,
            rulesets_created=(),
            rulesets_updated=(),
            steps=(),
            notes=(),
        )


class SetupCliUnitOrderTest(unittest.TestCase):
    def test_settings_sync_completes_before_repository_init(self) -> None:
        events: list[str] = []
        store = RecordingSettingsStore({"autoMode": {"soft_deny": [DEFAULTS_MARKER]}}, events)
        initializer = RecordingRepositoryInitializer(events)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = SetupCli(store=store, initializer=initializer).execute(
                argparse.Namespace(root=None, timeout=600, confirm_master=False)
            )
        self.assertEqual(0, code, out.getvalue())
        self.assertEqual(["settings.read", "settings.write", "init.execute"], events)

    def test_stage1_shape_or_write_error_stops_before_init(self) -> None:
        bad_payloads: list[tuple[dict[str, Any], SettingsError | None]] = [
            ({"autoMode": {"soft_deny": [123]}}, None),
            ({}, SettingsError("simulated atomic write failure")),
        ]
        for payload, write_error in bad_payloads:
            with self.subTest(error=write_error):
                events: list[str] = []
                store = RecordingSettingsStore(payload, events, write_error)
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    code = SetupCli(
                        store=store,
                        initializer=RecordingRepositoryInitializer(events),
                    ).execute(argparse.Namespace(root=None, timeout=600, confirm_master=False))
                self.assertEqual(1, code)
                self.assertIn("阶段 1 用户 settings 同步失败，未执行仓库初始化", err.getvalue())
                self.assertNotIn("init.execute", events)

    def test_direct_execute_invalid_timeout_returns_2_before_settings(self) -> None:
        events: list[str] = []
        store = RecordingSettingsStore({}, events)
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = SetupCli(store=store, initializer=RecordingRepositoryInitializer(events)).execute(
                argparse.Namespace(root=None, timeout=0, confirm_master=False)
            )
        self.assertEqual(2, code)
        self.assertEqual([], events)

    def test_stage1_cleans_legacy_from_both_arrays_and_reports_total(self) -> None:
        rules = SettingsRulesLoader().load()
        legacy_a = rules.legacy_soft_deny[0]
        legacy_b = rules.legacy_soft_deny[1]
        events: list[str] = []
        store = RecordingSettingsStore(
            {
                "env": {"SECRET": "SETUP_SECRET_NOT_PRINTED"},
                "autoMode": {
                    "soft_deny": [DEFAULTS_MARKER, legacy_a, "keep-soft"],
                    "hard_deny": [legacy_a, legacy_b, legacy_b, "keep-hard"],
                },
            },
            events,
        )
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = SetupCli(
                store=store, initializer=RecordingRepositoryInitializer(events)
            ).execute(argparse.Namespace(root=None, timeout=600, confirm_master=False))
        self.assertEqual(0, code, out.getvalue())
        self.assertEqual(["settings.read", "settings.write", "init.execute"], events)
        self.assertIn("精确清理旧规则 4 条", out.getvalue())
        self.assertNotIn("SETUP_SECRET_NOT_PRINTED", out.getvalue())
        assert store.payload is not None
        soft = store.payload["autoMode"]["soft_deny"]
        hard = store.payload["autoMode"]["hard_deny"]
        self.assertNotIn(legacy_a, soft)
        self.assertNotIn(legacy_a, hard)
        self.assertNotIn(legacy_b, hard)
        self.assertEqual([DEFAULTS_MARKER, "keep-soft", *rules.soft_deny], soft)
        self.assertEqual(["keep-hard", *rules.hard_deny], hard)

    def test_stage1_removes_retired_worktree_rule_from_hard_and_soft(self) -> None:
        rules = SettingsRulesLoader().load()
        retired = rules.legacy_soft_deny[-1]
        self.assertTrue(retired.startswith("Worktree Isolation: "))
        self.assertNotIn(retired, rules.hard_deny)
        events: list[str] = []
        store = RecordingSettingsStore(
            {
                "env": {"TOKEN": "STAGE1_RETIRED_SECRET"},
                "autoMode": {
                    "soft_deny": [DEFAULTS_MARKER, retired, "keep-soft"],
                    "hard_deny": [retired, retired, "keep-hard"],
                },
            },
            events,
        )
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = SetupCli(
                store=store, initializer=RecordingRepositoryInitializer(events)
            ).execute(argparse.Namespace(root=None, timeout=600, confirm_master=False))
        self.assertEqual(0, code, out.getvalue())
        self.assertIn("精确清理旧规则 3 条", out.getvalue())
        self.assertNotIn("STAGE1_RETIRED_SECRET", out.getvalue())
        assert store.payload is not None
        soft = store.payload["autoMode"]["soft_deny"]
        hard = store.payload["autoMode"]["hard_deny"]
        self.assertNotIn(retired, soft)
        self.assertNotIn(retired, hard)
        self.assertEqual(1, hard.count(rules.hard_deny[0]))
        self.assertEqual(["keep-hard", *rules.hard_deny], hard)


class SetupCliIntegrationTest(unittest.TestCase):
    def run_setup(
        self, sandbox: E2ERepoSandbox, args: list[str], cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "cli.py"), "setup", *args],
            cwd=str(cwd if cwd is not None else sandbox.root),
            env=sandbox.env,
            input="",
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )

    def remote_writes(self, sandbox: E2ERepoSandbox) -> list[list[str]]:
        writes: list[list[str]] = []
        for entry in sandbox.read_gh_log():
            argv = entry["args"]
            if argv[:2] in (["issue", "create"], ["pr", "create"]):
                writes.append(argv)
            elif any(flag in argv for flag in ("POST", "PATCH", "PUT", "DELETE")):
                writes.append(argv)
        return writes

    def test_stage1_corrupt_settings_aborts_before_any_repo_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            bad_bytes = b'{"env": {"TOKEN": "SECRET_SENTINEL"}, "broken":'
            sandbox.settings_path.write_bytes(bad_bytes)

            proc = self.run_setup(sandbox, ["--root", str(sandbox.root)])
            self.assertNotEqual(0, proc.returncode)
            self.assertEqual(1, proc.returncode)
            self.assertIn("阶段 1 用户 settings 同步失败，未执行仓库初始化", proc.stderr)
            self.assertIn("settings.json", proc.stderr)
            self.assertNotIn("SECRET_SENTINEL", proc.stdout + proc.stderr)
            self.assertEqual(bad_bytes, sandbox.settings_path.read_bytes())
            self.assertEqual([], self.remote_writes(sandbox))
            self.assertEqual({}, sandbox.read_state()["issues"])

    def test_setup_success_syncs_settings_initializes_repo_and_is_idempotent(self) -> None:
        rules = SettingsRulesLoader().load()
        legacy = rules.legacy_soft_deny[0]
        custom_soft = "Custom team soft rule: keep exact wording."
        custom_hard = "Custom team hard rule: keep exact wording."
        custom_tool = "CustomDenyTool"
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            other_cwd = Path(tmp) / "caller-cwd"
            other_cwd.mkdir()
            seed = {
                "env": {"API_TOKEN": "TOP_SECRET_SETUP_TOKEN"},
                "autoMode": {
                    "soft_deny": [DEFAULTS_MARKER, legacy, custom_soft],
                    "hard_deny": [DEFAULTS_MARKER, legacy, custom_hard],
                },
                "permissions": {"allow": ["Read"], "deny": [custom_tool]},
            }
            sandbox.settings_path.write_text(
                json.dumps(seed, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            first = self.run_setup(sandbox, ["--root", str(sandbox.root)], cwd=other_cwd)
            self.assertEqual(0, first.returncode, first.stderr)
            self.assertIn("阶段 1：用户 settings 同步已完成", first.stdout)
            self.assertIn("精确清理旧规则 2 条", first.stdout)
            self.assertIn("阶段 2", first.stdout)
            self.assertIn("init 完成", first.stdout)
            self.assertNotIn("TOP_SECRET_SETUP_TOKEN", first.stdout + first.stderr)

            synced_bytes = sandbox.settings_path.read_bytes()
            synced = json.loads(synced_bytes.decode("utf-8"))
            self.assertEqual({"API_TOKEN": "TOP_SECRET_SETUP_TOKEN"}, synced["env"])
            self.assertEqual(
                [DEFAULTS_MARKER, custom_soft, *rules.soft_deny],
                synced["autoMode"]["soft_deny"],
            )
            self.assertEqual(
                [DEFAULTS_MARKER, custom_hard, *rules.hard_deny],
                synced["autoMode"]["hard_deny"],
            )
            self.assertEqual([custom_tool, *rules.permissions_deny], synced["permissions"]["deny"])
            self.assertEqual(["Read"], synced["permissions"]["allow"])

            tree_files = sandbox.bare_tree_files("develop")
            for rel in (
                ".github/workflows/git-flow-lint.yml",
                ".github/workflows/issue-branch-lifecycle.yml",
                ".github/sagittarius/lifecycle.py",
                ".github/sagittarius/gitflow.toml",
            ):
                self.assertIn(rel, tree_files)
            self.assertNotIn(".claude/settings.json", tree_files)
            self.assertFalse((sandbox.root / ".claude" / "settings.json").exists())
            state = sandbox.read_state()
            self.assertEqual(1, len(state["issues"]))
            self.assertEqual("CLOSED", state["issues"]["1"]["state"])
            self.assertEqual(2, len(state["rulesets"]))
            self.assertFalse(sandbox.bare_has_branch("feature/issue-1-init"))

            sandbox.clear_gh_log()
            second = self.run_setup(sandbox, ["--root", str(sandbox.root)], cwd=other_cwd)
            self.assertEqual(0, second.returncode, second.stderr)
            self.assertIn("changed=False", second.stdout)
            self.assertEqual(synced_bytes, sandbox.settings_path.read_bytes())
            second_log = sandbox.read_gh_log()
            self.assertFalse(any(item["args"][:2] == ["issue", "create"] for item in second_log))
            self.assertFalse(any(item["args"][:2] == ["pr", "create"] for item in second_log))
            self.assertEqual(1, len(sandbox.read_state()["issues"]))

    def test_help_lists_flags_two_phases_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["CLAUDE_CONFIG_DIR"] = str(Path(tmp) / "cfg")
            env["HOME"] = str(Path(tmp) / "home")
            env["CLAUDE_PLUGIN_DATA"] = str(Path(tmp) / "data")
            proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "setup", "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        self.assertEqual(0, proc.returncode)
        for token in ("--root", "--timeout", "--confirm-master", "settings.json", "0", "1", "2"):
            self.assertIn(token, proc.stdout)

    def test_invalid_timeout_cli_returns_2_without_touching_settings_or_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            before = sandbox.settings_path.read_bytes()
            for bad in ("0", "-3", "not-a-number"):
                proc = self.run_setup(sandbox, ["--root", str(sandbox.root), "--timeout", bad])
                self.assertEqual(2, proc.returncode, proc.stderr)
                self.assertEqual(before, sandbox.settings_path.read_bytes())
                self.assertEqual([], sandbox.read_gh_log())
            self.assertEqual({}, sandbox.read_state()["issues"])

    def test_stage2_non_github_and_auth_failures_keep_stage1_and_explain_permissions(self) -> None:
        rules = SettingsRulesLoader().load()
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            sandbox.git_at(
                sandbox.root, "remote", "set-url", "origin", "https://gitlab.com/acme/demo.git"
            )
            proc = self.run_setup(sandbox, ["--root", str(sandbox.root)])
            self.assertEqual(1, proc.returncode)
            for stream in (proc.stdout, proc.stderr):
                self.assertIn("阶段 1：用户 settings 同步已完成（保留不回滚）", stream)
                self.assertIn("阶段 2：仓库初始化失败", stream)
                self.assertIn("workflow", stream)
                self.assertIn("repo", stream)
                self.assertIn("admin", stream)
            self.assertIn("GitHub", proc.stderr)
            self.assertEqual({}, sandbox.read_state()["issues"])

            synced = json.loads(sandbox.settings_path.read_text(encoding="utf-8"))
            self.assertTrue(set(rules.soft_deny).issubset(set(synced["autoMode"]["soft_deny"])))
            self.assertTrue(set(rules.hard_deny).issubset(set(synced["autoMode"]["hard_deny"])))
            self.assertTrue(set(rules.permissions_deny).issubset(set(synced["permissions"]["deny"])))

            sandbox.git_at(
                sandbox.root, "remote", "set-url", "origin", "https://github.com/acme/demo.git"
            )
            state = sandbox.read_state()
            state["auth_ok"] = False
            sandbox.write_state(state)
            sandbox.clear_gh_log()
            auth_proc = self.run_setup(sandbox, ["--root", str(sandbox.root)])
            self.assertEqual(1, auth_proc.returncode)
            self.assertIn("阶段 1：用户 settings 同步已完成（保留不回滚）", auth_proc.stdout)
            self.assertIn("阶段 2：仓库初始化失败", auth_proc.stdout)
            self.assertIn("gh auth login", auth_proc.stderr)
            self.assertEqual({}, sandbox.read_state()["issues"])
            self.assertFalse(
                any(i["args"][:2] == ["issue", "create"] for i in sandbox.read_gh_log())
            )

    def test_non_git_root_returns_2_after_stage1_and_master_confirm_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp) / "fixture", "master")
            plain = Path(tmp) / "plain"
            plain.mkdir()
            ng = self.run_setup(sandbox, ["--root", str(plain)])
            self.assertEqual(2, ng.returncode)
            self.assertIn("阶段 1：用户 settings 同步已完成（保留不回滚）", ng.stdout)
            self.assertIn("阶段 2：仓库初始化失败", ng.stderr)
            self.assertFalse(sandbox.bare_has_branch("develop"))

            master = self.run_setup(sandbox, ["--root", str(sandbox.root)])
            self.assertEqual(1, master.returncode)
            self.assertIn("--confirm-master", master.stderr)
            self.assertIn("阶段 1：用户 settings 同步已完成（保留不回滚）", master.stderr)
            self.assertFalse(sandbox.bare_has_branch("main"))

            confirmed = self.run_setup(
                sandbox, ["--root", str(sandbox.root), "--confirm-master"]
            )
            self.assertEqual(0, confirmed.returncode, confirmed.stderr)
            self.assertTrue(sandbox.bare_has_branch("develop"))
            self.assertFalse(sandbox.bare_has_branch("main"))

    def test_init_cli_and_sessionstart_hook_never_change_user_settings_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            seeded = json.dumps(
                {"env": {"KEEP": "sentinel"}, "autoMode": {"soft_deny": ["custom"]}},
                indent=2,
            ).encode("utf-8")
            sandbox.settings_path.write_bytes(seeded)
            sha_before = hashlib.sha256(sandbox.settings_path.read_bytes()).hexdigest()

            payload = json.dumps({
                "session_id": "setup-boundary-s",
                "hook_event_name": "SessionStart",
                "source": "startup",
                "cwd": str(sandbox.root),
            })
            hook_before = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "sessionstart.py")],
                input=payload,
                cwd=str(sandbox.root),
                env=sandbox.env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, hook_before.returncode, hook_before.stderr)

            init_proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "init", "--root", str(sandbox.root)],
                cwd=str(sandbox.root),
                env=sandbox.env,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            self.assertEqual(0, init_proc.returncode, init_proc.stderr)

            hook_after = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "sessionstart.py")],
                input=payload,
                cwd=str(sandbox.root),
                env=sandbox.env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, hook_after.returncode, hook_after.stderr)
            sha_after = hashlib.sha256(sandbox.settings_path.read_bytes()).hexdigest()
            self.assertEqual(sha_before, sha_after)
            self.assertFalse((sandbox.root / ".claude" / "settings.json").exists())


class SetupSkillTest(unittest.TestCase):
    def test_setup_skill_frontmatter_two_phase_guidance_and_safe_arguments(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        _, raw_fm, body = text.split("---\n", 2)
        fields: dict[str, str] = {}
        for line in raw_fm.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                fields[key.strip()] = value.strip()
        self.assertEqual("setup", fields.get("name"))
        self.assertEqual("true", fields.get("disable-model-invocation"))
        self.assertTrue(fields.get("description"))

        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup', body)
        self.assertIn("$CLAUDE_CONFIG_DIR/settings.json", body)
        self.assertIn("$ARGUMENTS", body)
        self.assertIn("--root", body)
        self.assertIn("--confirm-master", body)
        self.assertIn("master", body)
        self.assertIn("issue", body)
        self.assertIn("分支", body)
        self.assertIn("PR", body)
        self.assertIn("ruleset", body)
        self.assertIn("保留", body)
        self.assertNotIn("setup $ARGUMENTS", body)
        self.assertNotIn('setup "$ARGUMENTS"', body)
        self.assertNotIn("not wired yet", body)

        bash_blocks = body.split("```bash")[1:]
        self.assertTrue(bash_blocks)
        for block in bash_blocks:
            code = block.split("```", 1)[0]
            self.assertNotIn("$ARGUMENTS", code)


if __name__ == "__main__":
    unittest.main()
