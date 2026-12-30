from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.config import SettingsRulesLoader
from settings.model import SettingsError, SettingsRuleSet
from settings.use_case import DiagnoseSettings

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class FakeReadOnlyStore:
    """Recording SettingsStore fake proving read-only use cases never write."""

    def __init__(self, payload: dict[str, Any] | None) -> None:
        self.payload = payload
        self.write_calls = 0

    def settings_path(self) -> Path:
        return Path("/virtual/settings.json")

    def read(self) -> dict[str, Any] | None:
        return self.payload

    def write(self, settings: Mapping[str, Any]) -> None:
        self.write_calls += 1
        raise SettingsError("read-only store must not be written")


class SettingsBoundaryTest(unittest.TestCase):
    def isolated_env(self, tmp: Path) -> tuple[dict[str, str], Path]:
        cfg = tmp / "cfg"
        home = tmp / "home"
        data = tmp / "data"
        work = tmp / "work"
        for p in (cfg, home, data, work):
            p.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["CLAUDE_CONFIG_DIR"] = str(cfg)
        env["HOME"] = str(home)
        env["CLAUDE_PLUGIN_DATA"] = str(data)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        return env, cfg / "settings.json"

    def run_script(
        self, script: Path, args: list[str], stdin_text: str, env: dict[str, str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=str(cwd),
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_hooks_and_doctor_never_change_settings_sha256_or_create_project_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env, settings_path = self.isolated_env(tmp_path)
            legacy = SettingsRulesLoader().load().legacy_soft_deny
            seed = {
                "env": {"SENTINEL": "read-only-check"},
                "autoMode": {
                    "soft_deny": ["one-custom-rule", legacy[0]],
                    "hard_deny": [legacy[1], legacy[0]],
                },
                "permissions": {"allow": ["Read"]},
            }
            settings_path.write_text(json.dumps(seed, indent=2), encoding="utf-8")
            hash_before = hashlib.sha256(settings_path.read_bytes()).hexdigest()

            doctor = self.run_script(
                PLUGIN_ROOT / "cli.py", ["doctor", "--root", str(tmp_path)], "", env, tmp_path / "work"
            )
            self.assertEqual(0, doctor.returncode, doctor.stderr)

            sample_py = tmp_path / "work" / "sample.py"
            sample_py.write_text("VALUE = 1\n", encoding="utf-8")

            sessionstart_in = json.dumps({
                "session_id": "s-boundary",
                "hook_event_name": "SessionStart",
                "source": "startup",
                "cwd": str(tmp_path / "work"),
            })
            sessionstart = self.run_script(
                PLUGIN_ROOT / "hooks" / "sessionstart.py", [], sessionstart_in, env, tmp_path / "work"
            )
            self.assertEqual(0, sessionstart.returncode, sessionstart.stderr)

            posttooluse_in = json.dumps({
                "session_id": "s-boundary",
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(sample_py)},
                "cwd": str(tmp_path / "work"),
            })
            posttooluse = self.run_script(
                PLUGIN_ROOT / "hooks" / "posttooluse.py", [], posttooluse_in, env, tmp_path / "work"
            )
            self.assertEqual(0, posttooluse.returncode, posttooluse.stderr)

            pretooluse_in = json.dumps({
                "session_id": "s-boundary",
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "git status"},
                "cwd": str(tmp_path / "work"),
            })
            pretooluse = self.run_script(
                PLUGIN_ROOT / "hooks" / "pretooluse.py", [], pretooluse_in, env, tmp_path / "work"
            )
            self.assertEqual(0, pretooluse.returncode, pretooluse.stderr)

            agent_pretooluse_in = json.dumps({
                "session_id": "s-boundary",
                "hook_event_name": "PreToolUse",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "feature"},
                "cwd": str(tmp_path / "work"),
            })
            agent_pretooluse = self.run_script(
                PLUGIN_ROOT / "hooks" / "agent_pretooluse.py", [], agent_pretooluse_in, env, tmp_path / "work"
            )
            self.assertEqual(0, agent_pretooluse.returncode, agent_pretooluse.stderr)
            self.assertEqual("deny", json.loads(agent_pretooluse.stdout)["permissionDecision"])

            hash_after = hashlib.sha256(settings_path.read_bytes()).hexdigest()
            self.assertEqual(hash_before, hash_after)
            self.assertFalse((tmp_path / "work" / ".claude" / "settings.json").exists())
            self.assertFalse((tmp_path / "work" / ".claude" / "settings.local.json").exists())

    def test_diagnose_use_case_never_calls_store_write(self) -> None:
        rules = SettingsRulesLoader().load()
        legacy = rules.legacy_soft_deny[0]
        for payload in (
            None,
            {},
            {"autoMode": {"soft_deny": []}},
            {
                "env": {"TOKEN": "boundary-secret"},
                "autoMode": {"soft_deny": [legacy], "hard_deny": [legacy, legacy]},
            },
        ):
            store = FakeReadOnlyStore(payload)
            diagnosis = DiagnoseSettings(store, rules).execute()
            self.assertEqual(0, store.write_calls)
            if payload and "hard_deny" in payload.get("autoMode", {}):
                self.assertEqual(1, diagnosis.hard_stale)

    def test_settings_writer_only_referenced_from_explicit_sync_and_setup_cli_paths(self) -> None:
        allowed_files = {
            PLUGIN_ROOT / "adapters" / "settings_file.py",
            PLUGIN_ROOT / "adapters" / "settings_cli.py",
            PLUGIN_ROOT / "adapters" / "setup_cli.py",
        }
        scan_roots = ("adapters", "hooks", "gitflow", "pythonlint", "settings", "bootstrap", "review", "delegation")
        for folder in scan_roots:
            for py_file in (PLUGIN_ROOT / folder).rglob("*.py"):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                referenced_names = {
                    node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
                } | {
                    node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                }
                if py_file not in allowed_files:
                    self.assertNotIn("UserSettingsFileStore", referenced_names, str(py_file))
                    self.assertNotIn("SyncSettings", referenced_names, str(py_file))
                    self.assertNotIn("SettingsRulesLoader", referenced_names, str(py_file))

        # Inside settings_cli.py, SyncSettings may only appear in execute_sync (not execute_doctor).
        cli_tree = ast.parse(
            (PLUGIN_ROOT / "adapters" / "settings_cli.py").read_text(encoding="utf-8")
        )
        for node in ast.walk(cli_tree):
            if isinstance(node, ast.FunctionDef):
                names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                if node.name != "execute_sync":
                    self.assertNotIn("SyncSettings", names)
                    self.assertNotIn("write", {
                        n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)
                    })

    def test_bootstrap_init_and_all_hooks_never_reference_user_settings_writer(self) -> None:
        targets = list((PLUGIN_ROOT / "bootstrap").rglob("*.py"))
        targets.extend((PLUGIN_ROOT / "adapters").glob("init_*.py"))
        for name in ("pretooluse.py", "agent_pretooluse.py", "sessionstart.py", "posttooluse.py"):
            targets.append(PLUGIN_ROOT / "adapters" / name)
        targets.extend((PLUGIN_ROOT / "hooks").rglob("*.py"))

        self.assertTrue(any(p.name == "use_case.py" for p in targets))
        self.assertTrue(any(p.name == "init_cli.py" for p in targets))
        self.assertTrue(any(p.parent.name == "hooks" for p in targets))

        for py_file in targets:
            self.assertTrue(py_file.is_file(), str(py_file))
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            referenced_names = {
                node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
            } | {
                node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            }
            self.assertNotIn("UserSettingsFileStore", referenced_names, str(py_file))
            self.assertNotIn("SyncSettings", referenced_names, str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn("settings_file", alias.name, str(py_file))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn("settings_file", node.module, str(py_file))

    def test_sync_skill_frontmatter_and_explicit_only_safe_invocation(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "sync" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        _, raw_fm, body = text.split("---\n", 2)
        fields = {}
        for line in raw_fm.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                fields[k.strip()] = v.strip()
        self.assertEqual("sync", fields.get("name"))
        self.assertEqual("true", fields.get("disable-model-invocation"))
        self.assertTrue(fields.get("description"))
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" sync', body)
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" sync remove', body)
        self.assertNotIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" sync $ARGUMENTS', body)
        self.assertIn("$CLAUDE_CONFIG_DIR/settings.json", body)
        self.assertIn("$ARGUMENTS", body)
        self.assertIn("env", body)
        self.assertNotIn("not wired yet", body)

    def test_doctor_skill_frontmatter_and_readonly_invocation(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "doctor" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        _, raw_fm, body = text.split("---\n", 2)
        fields = {}
        for line in raw_fm.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                fields[k.strip()] = v.strip()
        self.assertEqual("doctor", fields.get("name"))
        self.assertEqual("true", fields.get("disable-model-invocation"))
        self.assertTrue(fields.get("description"))
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" doctor', body)
        self.assertIn("/sagittarius:sync", body)
        self.assertNotIn("not wired yet", body)

    def test_rules_asset_never_references_tmp_notes_or_ordo_paths(self) -> None:
        text = (PLUGIN_ROOT / "config" / "settings-rules.json").read_text(encoding="utf-8")
        self.assertNotIn("/tmp/sagittarius-notes", text)
        self.assertNotIn("/ordo-src", text)
        self.assertFalse((PLUGIN_ROOT / "rules" / "settings-rules.json").exists())
        parsed = json.loads(text)
        self.assertEqual(
            ["soft_deny", "hard_deny", "permissions_deny", "legacy_soft_deny"],
            list(parsed.keys()),
        )


if __name__ == "__main__":
    unittest.main()
