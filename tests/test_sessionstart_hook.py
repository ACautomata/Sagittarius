from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from adapters.rule_context import BundledRuleAssets, RuleContextCodec, SessionStartInjection
from adapters.sessionstart import SessionStartHook

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "sessionstart.py"
ARCHITECTURE_ASSET = PLUGIN_ROOT / "assets" / "rules" / "architecture.md"
PYTHON_ASSET = PLUGIN_ROOT / "assets" / "rules" / "python.md"


@dataclass
class SessionStartSandbox:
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
            json.dumps({"permissions": {"deny": ["EnterPlanMode"]}}),
            encoding="utf-8",
        )

    def settings_sha256(self) -> str:
        return hashlib.sha256(self.settings_file.read_bytes()).hexdigest()

    def make_repo(self, name: str) -> Path:
        repo = self.base / name
        repo.mkdir(parents=True, exist_ok=True)
        self.git_at(repo, "init", "-q", "-b", "main")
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

    def isolated_path_without_gh(self) -> str:
        python_dir = str(Path(sys.executable).resolve().parent)
        git_bin = shutil.which("git") or "/usr/bin/git"
        isolated_bin = self.base / "isolated-bin"
        isolated_bin.mkdir(exist_ok=True)
        git_link = isolated_bin / "git"
        if not git_link.exists():
            git_link.symlink_to(git_bin)
        return os.pathsep.join([str(isolated_bin), python_dir, "/usr/bin", "/bin"])

    def run_hook(
        self,
        source: str,
        cwd: Path,
        raw_stdin: str | None = None,
        without_gh: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        payload = {
            "hook_event_name": "SessionStart",
            "source": source,
            "cwd": str(cwd),
            "session_id": "session-start-test",
        }
        env = dict(os.environ)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        env["CLAUDE_PLUGIN_DATA"] = str(self.plugin_data_dir)
        if without_gh:
            env["PATH"] = self.isolated_path_without_gh()
        return subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=json.dumps(payload) if raw_stdin is None else raw_stdin,
            text=True,
            capture_output=True,
            cwd=str(self.base),
            env=env,
            timeout=30,
        )


class SessionStartHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = SessionStartSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def decode_context(self, proc: subprocess.CompletedProcess[str]) -> str:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        data = json.loads(proc.stdout)
        context = data.get("additionalContext")
        self.assertIsInstance(context, str)
        self.assertTrue(context)
        specific = data.get("hookSpecificOutput", {})
        self.assertEqual("SessionStart", specific.get("hookEventName"))
        self.assertEqual(context, specific.get("additionalContext"))
        return context

    def assert_guard_phrases(self, context: str) -> None:
        for phrase in (
            "`main`",
            "`develop`",
            "`feature/`",
            "`release/`",
            "`hotfix/`",
            "`support/`",
            "72",
            "Conventional Commits",
            "issue",
            "worktree-",
            "feature/issue-<N>-<slug>",
        ):
            self.assertIn(phrase, context)

    def assert_clean_target_and_settings(self, cwd: Path, settings_before: str) -> None:
        self.assertEqual(settings_before, self.sandbox.settings_sha256())
        self.assertFalse((cwd / ".claude").exists())
        self.assertFalse((cwd / "CLAUDE.md").exists())

    def test_startup_injects_architecture_full_text_and_gitflow_guards(self) -> None:
        repo = self.sandbox.make_repo("repo-startup")
        before_status = self.sandbox.git_status(repo)
        settings_before = self.sandbox.settings_sha256()
        architecture = ARCHITECTURE_ASSET.read_text(encoding="utf-8")

        proc = self.sandbox.run_hook("startup", repo)
        context = self.decode_context(proc)

        self.assertIn(architecture, context)
        self.assertIn("Module Placement: Inner/Outer Separation", context)
        self.assertIn("Rich Domain Models", context)
        self.assertIn("Task Runners, Not `scripts/`", context)
        self.assert_guard_phrases(context)
        self.assertLess(len(context), 10_000)
        self.assertLess(len(context), 8_000)
        guard_part = context.replace(architecture, "")
        for banned in ("pstack", "mattpocock", "pr-agent", "AI review"):
            self.assertNotIn(banned.lower(), guard_part.lower())

        self.assert_clean_target_and_settings(repo, settings_before)
        self.assertEqual(before_status, self.sandbox.git_status(repo))

    def test_gitflow_guards_distinguish_remote_deletion_ban_from_local_cleanup(self) -> None:
        repo = self.sandbox.make_repo("repo-guard-deletion")
        proc = self.sandbox.run_hook("startup", repo)
        context = self.decode_context(proc)

        self.assertIn("Never delete short-lived remote branches manually", context)
        self.assertNotIn("Never delete short-lived branches manually", context)
        self.assertIn("`git push --delete`", context)
        self.assertIn("refspec", context)
        self.assertIn("`--delete-branch`", context)
        self.assertIn("`git branch -D <branch>`", context)
        self.assertIn("never delete local `main`/`develop`", context)

        remote_sentence = next(
            sentence for sentence in context.split(". ") if "Never delete short-lived" in sentence
        )
        self.assertNotIn("git branch -D", remote_sentence)

    def test_all_sources_and_compact_reinject_in_git_and_non_git_dirs(self) -> None:
        repo = self.sandbox.make_repo("repo-sources")
        plain_dir = self.sandbox.base / "plain-non-git"
        plain_dir.mkdir()
        architecture = ARCHITECTURE_ASSET.read_text(encoding="utf-8")
        settings_before = self.sandbox.settings_sha256()

        for cwd in (repo, plain_dir):
            contexts: dict[str, str] = {}
            for source in ("startup", "resume", "clear", "compact", "fork"):
                with self.subTest(cwd=cwd.name, source=source):
                    proc = self.sandbox.run_hook(source, cwd, without_gh=True)
                    context = self.decode_context(proc)
                    self.assertIn(architecture, context)
                    self.assert_guard_phrases(context)
                    self.assertLess(len(context), 10_000)
                    contexts[source] = context
            self.assertEqual(contexts["startup"], contexts["compact"])
            self.assert_clean_target_and_settings(cwd, settings_before)

    def test_hooks_json_registers_sessionstart_alongside_pretooluse(self) -> None:
        config = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        hooks = config["hooks"]
        self.assertIn("PreToolUse", hooks)
        session_entries = hooks["SessionStart"]
        self.assertEqual("startup|resume|clear|compact|fork", session_entries[0]["matcher"])
        commands = session_entries[0]["hooks"]
        self.assertEqual("command", commands[0]["type"])
        self.assertEqual("python3", commands[0]["command"])
        self.assertEqual(
            ["${CLAUDE_PLUGIN_ROOT}/hooks/sessionstart.py"], commands[0]["args"]
        )

    def test_invalid_stdin_exits_zero_without_blocking(self) -> None:
        settings_before = self.sandbox.settings_sha256()
        for raw in ("not-json", "[1, 2, 3]", "", "null"):
            with self.subTest(raw=raw):
                proc = self.sandbox.run_hook("startup", self.sandbox.base, raw_stdin=raw)
                self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
                self.assertNotIn("Traceback", proc.stderr)
                if proc.stdout.strip():
                    self.assertIsInstance(json.loads(proc.stdout), dict)
        self.assertEqual(settings_before, self.sandbox.settings_sha256())

    def test_bundled_rule_assets_are_self_contained_and_match_sources(self) -> None:
        arch_text = ARCHITECTURE_ASSET.read_bytes()
        py_text = PYTHON_ASSET.read_bytes()
        self.assertGreater(len(arch_text), 4000)
        self.assertGreater(len(py_text), 4000)
        arch_str = arch_text.decode("utf-8")
        py_str = py_text.decode("utf-8")
        self.assertIn("## Module Placement: Inner/Outer Separation", arch_str)
        self.assertIn("## Rich Domain Models", arch_str)
        self.assertIn("# Python Rules: OOP First, Composition Over Inheritance", py_str)
        self.assertIn("## 6. Import Rules", py_str)

        for bundled, name in ((arch_text, "architecture.md"), (py_text, "python.md")):
            home_source = Path.home() / ".claude" / "rules" / name
            if home_source.is_file():
                self.assertEqual(home_source.read_bytes(), bundled)


class FailingRuleAssetSource:
    def __init__(self, message: str = "simulated asset read failure") -> None:
        self.message = message

    def architecture(self) -> str:
        raise OSError(self.message)

    def python_rules(self) -> str:
        raise OSError(self.message)


class SessionStartUseCaseTest(unittest.TestCase):
    def test_asset_oserror_is_non_blocking_and_does_not_raise(self) -> None:
        injection = SessionStartInjection(FailingRuleAssetSource())
        result = injection.run()
        self.assertEqual("", result.context)

        hook = SessionStartHook(injection, RuleContextCodec())
        raw = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": "/tmp"})
        self.assertEqual("", hook.run(raw))

    def test_result_supports_extra_sections_for_ticket_9_init_guidance(self) -> None:
        injection = SessionStartInjection(BundledRuleAssets())
        guidance = "Sagittarius init guidance: run /sagittarius:init when ready."
        base_result = injection.run()
        appended = base_result.with_section(guidance)
        self.assertIn(guidance, appended.context)
        self.assertIn(BundledRuleAssets().architecture(), appended.context)

        via_param = injection.run(extra_sections=(guidance,))
        self.assertEqual(appended.context, via_param.context)


if __name__ == "__main__":
    unittest.main()
