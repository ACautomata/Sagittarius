from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.posttooluse import PostToolUseHook
from adapters.rule_context import PythonRuleInjection, RuleContextCodec

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "posttooluse.py"
PYTHON_ASSET = PLUGIN_ROOT / "assets" / "rules" / "python.md"


@dataclass
class PostToolUseSandbox:
    base: Path

    @property
    def config_dir(self) -> Path:
        return self.base / "claude-config"

    @property
    def plugin_data_dir(self) -> Path:
        return self.base / "claude-plugin-data"

    @property
    def settings_file(self) -> Path:
        return self.config_dir / "settings.json"

    def setup(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.plugin_data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(
            json.dumps({"autoMode": {"soft_deny": ["$defaults"]}}),
            encoding="utf-8",
        )

    def settings_sha256(self) -> str:
        return hashlib.sha256(self.settings_file.read_bytes()).hexdigest()

    def make_repo(self, name: str) -> Path:
        repo = self.base / name
        repo.mkdir(parents=True, exist_ok=True)
        self.git_at(repo, "init", "-q", "-b", "feature/issue-5-rules")
        self.git_at(repo, "commit", "--allow-empty", "-m", "feat: initial commit")
        return repo

    def git_at(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Test User",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def git_status(self, repo: Path) -> str:
        return self.git_at(repo, "status", "--porcelain")

    def run_hook(
        self,
        cwd: Path,
        tool_input: dict[str, Any] | None,
        session_id: str = "session-py-1",
        agent_id: str | None = None,
        include_agent_key: bool = False,
        tool_name: str = "Edit",
        plugin_data_override: Path | None = None,
        unset_plugin_data: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        payload: dict[str, Any] = {
            "hook_event_name": "PostToolUse",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "cwd": str(cwd),
            "session_id": session_id,
        }
        if include_agent_key or agent_id is not None:
            payload["agent_id"] = agent_id
        env = dict(os.environ)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        if unset_plugin_data:
            env.pop("CLAUDE_PLUGIN_DATA", None)
        else:
            env["CLAUDE_PLUGIN_DATA"] = str(plugin_data_override or self.plugin_data_dir)
        return subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(self.base),
            env=env,
            timeout=30,
        )

    def run_concurrent_same_key(self, args: tuple[Path, str, str]) -> bool:
        cwd, session_id, agent_id = args
        proc = self.run_hook(cwd, {"file_path": "pkg/mod.py"}, session_id, agent_id)
        if proc.returncode != 0:
            raise AssertionError(f"hook failed ({proc.returncode}): {proc.stderr}")
        return bool(proc.stdout.strip() and json.loads(proc.stdout).get("additionalContext"))

    def state_texts(self) -> list[str]:
        return [
            path.read_text(encoding="utf-8")
            for path in self.plugin_data_dir.rglob("*")
            if path.is_file() and path.suffix == ".json"
        ]


class PostToolUseRuleHookTest(unittest.TestCase):
    def extract_context(self, proc: subprocess.CompletedProcess[str]) -> str | None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        if not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
        self.assertIsInstance(data, dict)
        if "additionalContext" not in data and not data.get("hookSpecificOutput", {}).get("additionalContext"):
            return None
        context = data.get("additionalContext")
        self.assertIsInstance(context, str)
        specific = data.get("hookSpecificOutput", {})
        self.assertEqual("PostToolUse", specific.get("hookEventName"))
        self.assertEqual(context, specific.get("additionalContext"))
        self.assertNotIn("permissionDecision", data)
        self.assertNotIn("permissionDecision", specific)
        return context

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = PostToolUseSandbox(Path(self.tmp.name))
        self.sandbox.setup()
        self.python_rules = PYTHON_ASSET.read_text(encoding="utf-8")

    def test_non_python_files_do_not_inject_or_write_state(self) -> None:
        repo = self.sandbox.make_repo("repo-non-py")
        before_status = self.sandbox.git_status(repo)
        settings_before = self.sandbox.settings_sha256()

        cases = [
            {"file_path": "README.md"},
            {"file_path": "pkg/mod.py.bak"},
            {"file_path": "pkg/mod.pyi"},
            {"file_path": str(repo / "script.sh")},
            {"path": "notes.md"},
            {"file_path": ""},
            {"file_path": 42},
            None,
        ]
        for tool_input in cases:
            with self.subTest(tool_input=tool_input):
                proc = self.sandbox.run_hook(repo, tool_input, tool_name="Read")
                self.assertIsNone(self.extract_context(proc))
                self.assertEqual([], list(self.sandbox.plugin_data_dir.iterdir()))

        self.assertEqual(settings_before, self.sandbox.settings_sha256())
        self.assertEqual(before_status, self.sandbox.git_status(repo))

    def test_first_py_touch_injects_python_full_text_and_records_in_plugin_data(self) -> None:
        repo = self.sandbox.make_repo("repo-first-py")
        before_status = self.sandbox.git_status(repo)
        settings_before = self.sandbox.settings_sha256()

        proc = self.sandbox.run_hook(repo, {"file_path": "pkg/brand_new_module.py"})
        context = self.extract_context(proc)
        self.assertIsNotNone(context)
        self.assertIn(self.python_rules, context or "")
        self.assertIn("# Python Rules: OOP First, Composition Over Inheritance", context or "")

        self.assertFalse((repo / "pkg").exists())
        state_files = [
            path
            for path in self.sandbox.plugin_data_dir.rglob("*")
            if path.is_file() and path.suffix == ".json"
        ]
        self.assertTrue(state_files, "expected dedup state JSON under CLAUDE_PLUGIN_DATA")
        self.assertTrue(any("session-py-1" in text for text in self.sandbox.state_texts()))

        self.assertEqual(settings_before, self.sandbox.settings_sha256())
        self.assertEqual(before_status, self.sandbox.git_status(repo))

    def test_same_session_main_agent_injects_only_once_over_three_calls(self) -> None:
        repo = self.sandbox.make_repo("repo-main-dedup")
        first = self.sandbox.run_hook(
            repo, {"file_path": "a.py"}, agent_id=None, include_agent_key=False
        )
        second = self.sandbox.run_hook(
            repo, {"file_path": "b.py"}, agent_id=None, include_agent_key=True
        )
        third = self.sandbox.run_hook(repo, {"file_path": "sub/c.py"}, agent_id="main")

        self.assertIsNotNone(self.extract_context(first))
        self.assertIsNone(self.extract_context(second))
        self.assertIsNone(self.extract_context(third))

    def test_distinct_agents_in_same_session_each_inject_once_and_persist(self) -> None:
        repo = self.sandbox.make_repo("repo-agents")
        for agent in ("agent-alpha", "agent-beta", None):
            first = self.sandbox.run_hook(
                repo, {"file_path": "x.py"}, session_id="shared-session", agent_id=agent
            )
            again = self.sandbox.run_hook(
                repo, {"file_path": "y.py"}, session_id="shared-session", agent_id=agent
            )
            with self.subTest(agent=agent):
                self.assertIsNotNone(self.extract_context(first))
                self.assertIsNone(self.extract_context(again))

        combined = "\n".join(self.sandbox.state_texts())
        self.assertIn("shared-session", combined)
        self.assertIn("agent-alpha", combined)
        self.assertIn("agent-beta", combined)

    def test_different_session_ids_reinject(self) -> None:
        repo = self.sandbox.make_repo("repo-sessions")
        for session_id, expected in (("session-A", True), ("session-B", True), ("session-A", False)):
            proc = self.sandbox.run_hook(
                repo, {"file_path": "mod.py"}, session_id=session_id, agent_id="worker-1"
            )
            self.assertEqual(expected, self.extract_context(proc) is not None)

    def test_path_key_fallback_is_supported(self) -> None:
        repo = self.sandbox.make_repo("repo-path-key")
        first = self.sandbox.run_hook(repo, {"path": "lib/helper_target.py"}, tool_name="Read")
        second = self.sandbox.run_hook(repo, {"path": "lib/helper_target.py"}, tool_name="Write")
        self.assertIsNotNone(self.extract_context(first))
        self.assertIsNone(self.extract_context(second))

    def test_unwritable_plugin_data_regular_file_degrades_nonblocking(self) -> None:
        repo = self.sandbox.make_repo("repo-bad-data")
        before_status = self.sandbox.git_status(repo)
        settings_before = self.sandbox.settings_sha256()
        blocker_file = self.sandbox.base / "not-a-directory"
        blocker_file.write_text("plain file blocking CLAUDE_PLUGIN_DATA", encoding="utf-8")

        proc = self.sandbox.run_hook(
            repo, {"file_path": "pkg/x.py"}, plugin_data_override=blocker_file
        )
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(settings_before, self.sandbox.settings_sha256())
        self.assertEqual(before_status, self.sandbox.git_status(repo))
        self.assertEqual(["plain file blocking CLAUDE_PLUGIN_DATA"], [blocker_file.read_text(encoding="utf-8")])

    def test_unset_plugin_data_env_does_not_write_repo_or_crash(self) -> None:
        repo = self.sandbox.make_repo("repo-unset-data")
        before_status = self.sandbox.git_status(repo)
        proc = self.sandbox.run_hook(
            repo, {"file_path": "pkg/y.py"}, unset_plugin_data=True
        )
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(before_status, self.sandbox.git_status(repo))

    def test_corrupt_state_json_recovers_nonblocking(self) -> None:
        repo = self.sandbox.make_repo("repo-corrupt")
        corrupt_path = self.sandbox.plugin_data_dir / "python-injection.json"
        corrupt_path.write_text("{ broken json", encoding="utf-8")
        settings_before = self.sandbox.settings_sha256()

        proc = self.sandbox.run_hook(repo, {"file_path": "z.py"})
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIsNotNone(self.extract_context(proc))
        self.assertEqual(settings_before, self.sandbox.settings_sha256())

    def test_concurrent_same_key_injects_exactly_once(self) -> None:
        repo = self.sandbox.make_repo("repo-race-same")
        jobs = [(repo, "race-session", "same-agent") for _ in range(8)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            injected = list(pool.map(self.sandbox.run_concurrent_same_key, jobs))
        self.assertEqual(1, sum(1 for item in injected if item))

    def test_concurrent_distinct_agents_all_recorded_without_lost_updates(self) -> None:
        repo = self.sandbox.make_repo("repo-race-distinct")
        agents = [f"subagent-{i}" for i in range(8)]
        jobs = [(repo, "parallel-session", agent) for agent in agents]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            injected = list(pool.map(self.sandbox.run_concurrent_same_key, jobs))
        self.assertEqual(8, sum(1 for item in injected if item))

        combined = "\n".join(self.sandbox.state_texts())
        for agent in agents:
            self.assertIn(agent, combined)
        self.assertIn("parallel-session", combined)

    def test_invalid_stdin_objects_exit_zero_without_output_or_traceback(self) -> None:
        repo = self.sandbox.make_repo("repo-bad-stdin")
        settings_before = self.sandbox.settings_sha256()
        env = dict(os.environ)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["CLAUDE_CONFIG_DIR"] = str(self.sandbox.config_dir)
        env["CLAUDE_PLUGIN_DATA"] = str(self.sandbox.plugin_data_dir)
        for raw in ("not-json", "[1, 2]", "null", "42"):
            with self.subTest(raw=raw):
                proc = subprocess.run(
                    [sys.executable, str(HOOK_ENTRY)],
                    input=raw,
                    text=True,
                    capture_output=True,
                    cwd=str(repo),
                    env=env,
                    timeout=30,
                )
                self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual("", proc.stdout.strip())
        self.assertEqual(settings_before, self.sandbox.settings_sha256())
        self.assertEqual([], list(self.sandbox.plugin_data_dir.iterdir()))

    def test_hooks_json_registers_posttooluse_and_keeps_others(self) -> None:
        config = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        hooks = config["hooks"]
        for key in ("PreToolUse", "SessionStart", "PostToolUse"):
            self.assertIn(key, hooks)
        entry = hooks["PostToolUse"][0]
        self.assertEqual("Read|Edit|Write", entry["matcher"])
        command = entry["hooks"][0]
        self.assertEqual(
            {
                "type": "command",
                "command": "python3",
                "args": ["${CLAUDE_PLUGIN_ROOT}/hooks/posttooluse.py"],
            },
            command,
        )


class FailingPythonAssetSource:
    def python_rules(self) -> str:
        raise OSError("simulated python.md read failure")

    def architecture(self) -> str:
        return "arch"


class RaisingInjectionLedger:
    def mark_once(self, session_id: str, agent_id: str) -> bool:
        raise OSError("simulated ledger write failure")


class FakeBundledAssets:
    def __init__(self, text: str) -> None:
        self.text = text

    def python_rules(self) -> str:
        return self.text

    def architecture(self) -> str:
        return self.text


class RecordingInjectionLedger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def mark_once(self, session_id: str, agent_id: str) -> bool:
        self.calls.append((session_id, agent_id))
        return True


class PostToolUseUseCaseTest(unittest.TestCase):
    def test_asset_oserror_fake_is_non_blocking(self) -> None:
        ledger = RecordingInjectionLedger()
        injection = PythonRuleInjection(FailingPythonAssetSource(), ledger)
        result = injection.evaluate("s1", None, "pkg/a.py", Path("/tmp"))
        self.assertIsNone(result)

        hook = PostToolUseHook(injection, RuleContextCodec())
        raw = json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": "pkg/a.py"},
                "cwd": "/tmp",
                "session_id": "s1",
            }
        )
        self.assertEqual("", hook.run(raw))
        self.assertEqual([("s1", "main"), ("s1", "main")], ledger.calls)

    def test_ledger_oserror_degrades_without_raising(self) -> None:
        injection = PythonRuleInjection(FakeBundledAssets("PY RULES"), RaisingInjectionLedger())
        result = injection.evaluate("s1", "agent-x", "pkg/a.py", Path("/tmp"))
        self.assertEqual("PY RULES", result)


if __name__ == "__main__":
    unittest.main()
