from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.process import SubprocessRunner
from adapters.rule_context import BundledRuleAssets, RuleContextCodec, SessionStartInjection
from adapters.session_init import ReadOnlyGitRunner, SessionInitGuide
from adapters.sessionstart import SessionStartHook
from bootstrap.use_case import LocalInitProbe
from pythonlint.repository import CommandResult

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "sessionstart.py"
CLI_PATH = PLUGIN_ROOT / "cli.py"
ARCHITECTURE_TEXT = (PLUGIN_ROOT / "assets" / "rules" / "architecture.md").read_text(encoding="utf-8")

GUIDANCE_MARKER = "仅在做代码/分支写操作前执行"
WORKFLOW_FILES = (
    ".github/workflows/git-flow-lint.yml",
    ".github/workflows/issue-branch-lifecycle.yml",
)


class SessionStartInitSandbox:
    """Isolated temp dirs and git repositories for SessionStart auto-init probe tests."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.config_dir = base / "claude-config"
        self.data_dir = base / "plugin-data"
        self.home_dir = base / "home"
        for folder in (self.config_dir, self.data_dir, self.home_dir):
            folder.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.config_dir / "settings.json"
        self.settings_file.write_text(
            json.dumps({"permissions": {"deny": ["EnterPlanMode"]}, "env": {"K": "V"}}),
            encoding="utf-8",
        )
        self.gitconfig = base / "empty.gitconfig"
        self.gitconfig.write_text("", encoding="utf-8")
        self.no_gh_bin = self._build_no_gh_bin()
        self.settings_hash_before = self.settings_sha256()

    def _build_no_gh_bin(self) -> Path:
        bin_dir = self.base / "isolated-bin"
        bin_dir.mkdir(exist_ok=True)
        git_target = shutil.which("git") or "/usr/bin/git"
        link = bin_dir / "git"
        if not link.exists():
            link.symlink_to(git_target)
        return bin_dir

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        python_dir = str(Path(sys.executable).resolve().parent)
        env.update({
            "PATH": os.pathsep.join([str(self.no_gh_bin), python_dir, "/usr/bin", "/bin"]),
            "HOME": str(self.home_dir),
            "CLAUDE_CONFIG_DIR": str(self.config_dir),
            "CLAUDE_PLUGIN_DATA": str(self.data_dir),
            "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT),
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        return env

    def settings_sha256(self) -> str:
        return hashlib.sha256(self.settings_file.read_bytes()).hexdigest()

    def git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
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
            cwd=str(cwd),
            env=self.env(),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )

    def make_plain_dir(self, name: str) -> Path:
        path = self.base / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def make_repo(self, name: str, branch: str = "main") -> Path:
        repo = self.base / name
        repo.mkdir(parents=True, exist_ok=True)
        self.git(repo, "init", "-q", "-b", branch)
        (repo / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git(repo, "add", "README.md")
        self.git(repo, "commit", "-q", "-m", "feat: initial commit")
        return repo

    def add_develop_and_workflows(self, repo: Path, develop: bool, workflows: bool) -> None:
        if develop:
            self.git(repo, "branch", "develop")
        if workflows:
            for rel in WORKFLOW_FILES:
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("name: ci\n", encoding="utf-8")
            self.git(repo, "add", ".github")
            self.git(repo, "commit", "-q", "-m", "ci: add workflows")

    def run_hook(self, cwd: Path, source: str = "startup") -> subprocess.CompletedProcess[str]:
        payload = {
            "hook_event_name": "SessionStart",
            "source": source,
            "cwd": str(cwd),
            "session_id": "autoinit-session",
        }
        return subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(cwd),
            env=self.env(),
            timeout=30,
        )


class SessionStartAutoInitHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = SessionStartInitSandbox(Path(self.tmp.name))

    def decode_context(self, proc: subprocess.CompletedProcess[str]) -> str:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertNotIn("Traceback", proc.stderr)
        self.assertTrue(proc.stdout.strip(), "expected additionalContext JSON output")
        data = json.loads(proc.stdout)
        context = data.get("additionalContext")
        self.assertIsInstance(context, str)
        self.assertEqual(context, data["hookSpecificOutput"]["additionalContext"])
        self.assertIn(ARCHITECTURE_TEXT, context)
        self.assertIn("Git Flow Core Guards", context)
        self.assertLess(len(context), 10_000)
        self.assertLess(len(context), 8_000)
        return context

    def assert_clean(self, cwd: Path, before_status: str = "") -> None:
        self.assertEqual(self.sandbox.settings_hash_before, self.sandbox.settings_sha256())
        self.assertFalse((cwd / ".claude").exists())
        self.assertFalse((cwd / "CLAUDE.md").exists())
        if (cwd / ".git").exists():
            status = self.sandbox.git(cwd, "status", "--porcelain").stdout
            self.assertEqual(before_status, status)

    def test_uninitialized_git_repo_receives_bounded_local_init_guidance(self) -> None:
        repo = self.sandbox.make_repo("uninit-repo")
        context = self.decode_context(self.sandbox.run_hook(repo))

        self.assertIn(GUIDANCE_MARKER, context)
        self.assertIn("纯问答不执行", context)
        self.assertIn("本地 `develop`", context)
        for rel in WORKFLOW_FILES:
            self.assertIn(rel, context)
        self.assertIn("feature/issue-<N>-init", context)
        self.assertIn(f'python3 "{CLI_PATH}" init --root', context)
        self.assertIn("--confirm-master", context)
        self.assertIn("`master`", context)
        self.assertIn("gh pr create", context)
        self.assertIn("--base develop", context)
        self.assertIn("Closes #N", context)
        self.assertIn("--squash", context)
        self.assertIn("不带 `--delete-branch`", context)
        self.assertIn("settings.json", context)
        self.assertIn("不改用户 settings", context)
        self.assertNotIn("cli.py sync", context)
        self.assertNotIn("cli.py setup", context)
        self.assertNotIn("/sagittarius:sync", context)
        self.assertNotIn("/sagittarius:setup", context)
        for banned in ("pstack", "mattpocock", "pr-agent", "review:rethink", "AI review"):
            self.assertNotIn(banned.lower(), context.lower())

        guidance_part = context.split("## Git Flow 初始化指引", 1)[-1]
        self.assertLess(len(guidance_part), 1_600)
        self.assert_clean(repo)

    def test_non_git_directory_skips_init_guidance_and_injects_rules(self) -> None:
        plain = self.sandbox.make_plain_dir("plain-dir")
        context = self.decode_context(self.sandbox.run_hook(plain, source="compact"))
        self.assertNotIn(GUIDANCE_MARKER, context)
        self.assert_clean(plain)

    def test_ready_repository_omits_guidance_only_when_all_local_markers_present(self) -> None:
        ready_repo = self.sandbox.make_repo("ready-repo")
        self.sandbox.add_develop_and_workflows(ready_repo, develop=True, workflows=True)
        ready_context = self.decode_context(self.sandbox.run_hook(ready_repo))
        self.assertNotIn(GUIDANCE_MARKER, ready_context)
        self.assert_clean(ready_repo)

        for label, develop, workflows in (
            ("develop-only", True, False),
            ("workflows-only", False, True),
            ("neither", False, False),
        ):
            with self.subTest(case=label):
                repo = self.sandbox.make_repo(f"partial-{label}")
                self.sandbox.add_develop_and_workflows(repo, develop=develop, workflows=workflows)
                before = self.sandbox.git(repo, "status", "--porcelain").stdout
                context = self.decode_context(self.sandbox.run_hook(repo))
                self.assertIn(GUIDANCE_MARKER, context)
                self.assertIn("纯问答不执行", context)
                self.assert_clean(repo, before)

    def test_uninitialized_repo_works_in_subdirectory_cwd(self) -> None:
        repo = self.sandbox.make_repo("subdir-repo")
        sub = repo / "src"
        sub.mkdir()
        context = self.decode_context(self.sandbox.run_hook(sub))
        self.assertIn(GUIDANCE_MARKER, context)


class RecordingRunner:
    """Wraps a real runner and records every argv list passed through it."""

    def __init__(self, inner: SubprocessRunner) -> None:
        self.inner = inner
        self.calls: list[list[str]] = []

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        self.calls.append(list(args))
        return self.inner.run(args, cwd=cwd, input_bytes=input_bytes)


class BrokenInitGuide:
    def section_for(self, cwd: Path) -> str | None:
        raise RuntimeError(f"boom for {cwd}")


class SessionStartInitProbeUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = SessionStartInitSandbox(Path(self.tmp.name))

    def make_guide(self, runner: RecordingRunner | SubprocessRunner) -> SessionInitGuide:
        git = LocalInitGit(ReadOnlyGitRunner(runner), reader=LocalGitFlowGateway(ReadOnlyGitRunner(runner)))
        probe = LocalInitProbe(git, LocalRepoFiles())
        return SessionInitGuide(probe, CLI_PATH)

    def test_probe_issues_only_local_readonly_git_commands_and_never_gh_or_network(self) -> None:
        repo = self.sandbox.make_repo("probe-repo")
        self.sandbox.git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
        self.sandbox.git(repo, "branch", "develop")
        recorder = RecordingRunner(SubprocessRunner())

        section = self.make_guide(recorder).section_for(repo)
        self.assertIsNotNone(section)
        self.assertTrue(recorder.calls)
        for argv in recorder.calls:
            self.assertEqual("git", argv[0], argv)
            self.assertNotIn("-c", argv)
            subcommands = [
                tok for tok in argv[1:]
                if tok in ("rev-parse", "show-ref", "cat-file", "fetch", "push", "ls-remote")
            ]
            self.assertTrue(subcommands, f"unexpected git subcommand in {argv}")
            for tok in argv:
                self.assertNotIn(tok, ("fetch", "ls-remote", "push", "gh"))

        # Narrow read-only runner must refuse network/write subcommands without forwarding them.
        inner_recorder = RecordingRunner(SubprocessRunner())
        safe = ReadOnlyGitRunner(inner_recorder)
        refused = safe.run(["git", "-C", str(repo), "fetch", "origin"], cwd=repo)
        self.assertNotEqual(0, refused.returncode)
        refused_gh = safe.run(["gh", "repo", "view"], cwd=repo)
        self.assertNotEqual(0, refused_gh.returncode)
        refused_rev_parse_network = safe.run(
            ["git", "-c", "alias.p=!echo", "rev-parse"], cwd=repo
        )
        self.assertIsNotNone(refused_rev_parse_network)
        self.assertEqual([], inner_recorder.calls)

    def test_session_start_hook_appends_guide_section_and_survives_guide_errors(self) -> None:
        repo = self.sandbox.make_repo("unit-hook-repo")
        injection = SessionStartInjection(BundledRuleAssets())
        codec = RuleContextCodec()
        raw = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(repo)})

        default_out = SessionStartHook(injection, codec).run(raw)
        self.assertNotIn(GUIDANCE_MARKER, default_out)

        guided_raw = SessionStartHook(injection, codec, self.make_guide(SubprocessRunner())).run(raw)
        guided_out = json.loads(guided_raw)["additionalContext"]
        self.assertIn(GUIDANCE_MARKER, guided_out)
        self.assertIn(ARCHITECTURE_TEXT, guided_out)

        broken_raw = SessionStartHook(injection, codec, BrokenInitGuide()).run(raw)
        broken_out = json.loads(broken_raw)["additionalContext"]
        self.assertIn(ARCHITECTURE_TEXT, broken_out)
        self.assertNotIn(GUIDANCE_MARKER, broken_out)

        non_git = self.sandbox.make_plain_dir("unit-plain")
        non_git_raw = SessionStartHook(
            injection, codec, self.make_guide(SubprocessRunner())
        ).run(json.dumps({"hook_event_name": "SessionStart", "cwd": str(non_git)}))
        non_git_out = json.loads(non_git_raw)["additionalContext"]
        self.assertIn(ARCHITECTURE_TEXT, non_git_out)
        self.assertNotIn(GUIDANCE_MARKER, non_git_out)


if __name__ == "__main__":
    unittest.main()
