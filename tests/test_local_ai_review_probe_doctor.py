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

from adapters.ci_assets import AI_REVIEW_ASSET_VERSION, CiAssetCatalog
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.process import SubprocessRunner
from adapters.secret_gate import FileSecretGateStore
from adapters.session_init import ReadOnlyGitRunner, SessionInitGuide
from bootstrap.model import (
    AI_REVIEW_WORKFLOW_REL,
    LIFECYCLE_WORKFLOW_REL,
    LINT_WORKFLOW_REL,
)
from bootstrap.use_case import LocalInitProbe
from pythonlint.repository import CommandResult
from tests.test_init_end_to_end import E2ERepoSandbox

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class RecordingInnerRunner:
    """Wraps SubprocessRunner and records every argv forwarded by ReadOnlyGitRunner."""

    def __init__(self) -> None:
        self.inner = SubprocessRunner()
        self.calls: list[list[str]] = []

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        self.calls.append(list(args))
        return self.inner.run(args, cwd=cwd, input_bytes=input_bytes)


class LocalAiReviewProbeDoctorTest(unittest.TestCase):
    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            [
                "git", "-c", "commit.gpgsign=false", "-c", "user.name=T",
                "-c", "user.email=t@example.com", *args,
            ],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return proc.stdout.strip()

    def make_repo(self, base: Path, with_ai_on_develop: bool, ai_in_worktree: bool = False) -> Path:
        repo = base / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git(repo, "add", "README.md")
        self.git(repo, "commit", "-q", "-m", "feat: base")
        self.git(repo, "branch", "develop")
        self.git(repo, "switch", "-q", "develop")
        rels = [LINT_WORKFLOW_REL, LIFECYCLE_WORKFLOW_REL]
        if with_ai_on_develop:
            rels.append(AI_REVIEW_WORKFLOW_REL)
        for rel in rels:
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            content = (
                CiAssetCatalog().render_ai_review_workflow()
                if rel == AI_REVIEW_WORKFLOW_REL
                else "name: ci\n"
            )
            target.write_text(content, encoding="utf-8")
        self.git(repo, "add", ".github")
        self.git(repo, "commit", "-q", "-m", "ci: workflows on develop")
        self.git(repo, "switch", "-q", "main")
        if ai_in_worktree:
            target = repo / AI_REVIEW_WORKFLOW_REL
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(CiAssetCatalog().render_ai_review_workflow(), encoding="utf-8")
        return repo

    def isolated_hook_env(self, base: Path) -> dict[str, str]:
        bin_dir = base / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        git_link = bin_dir / "git"
        if not git_link.exists():
            git_link.symlink_to(shutil.which("git") or "/usr/bin/git")
        python_dir = str(Path(sys.executable).resolve().parent)
        cfg = base / "cfg"
        data = base / "data"
        home = base / "home"
        for folder in (cfg, data, home):
            folder.mkdir(parents=True, exist_ok=True)
        (cfg / "settings.json").write_text('{"sentinel": true}\n', encoding="utf-8")
        env = dict(os.environ)
        env.update({
            "PATH": os.pathsep.join([str(bin_dir), python_dir, "/usr/bin", "/bin"]),
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(cfg),
            "CLAUDE_PLUGIN_DATA": str(data),
            "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT),
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        return env

    def test_probe_reports_ai_review_presence_and_worktree_version_clue_within_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self.make_repo(base, with_ai_on_develop=True)
            recorder = RecordingInnerRunner()
            safe = ReadOnlyGitRunner(recorder)
            git = LocalInitGit(safe, reader=LocalGitFlowGateway(safe))
            files = LocalRepoFiles()
            probe = LocalInitProbe(git, files)

            snap = probe.inspect(repo)
            self.assertTrue(snap.is_git_repo)
            self.assertTrue(snap.is_ready)
            self.assertTrue(snap.has_ai_review_workflow)
            self.assertIsNone(snap.ai_review_asset_version)
            self.assertTrue(recorder.calls, "expected local git commands")
            for argv in recorder.calls:
                self.assertEqual("git", argv[0])
                self.assertNotIn("-c", argv)
                self.assertTrue(
                    any(sub in argv for sub in ("rev-parse", "show-ref", "cat-file")),
                    argv,
                )
                if "cat-file" in argv:
                    idx = argv.index("cat-file")
                    self.assertEqual("-e", argv[idx + 1])
                for forbidden in ("fetch", "push", "ls-remote", "config", "show", "gh"):
                    self.assertNotIn(forbidden, argv)

            self.assertFalse(safe.is_allowed(["git", "cat-file", "blob", f"refs/heads/develop:{AI_REVIEW_WORKFLOW_REL}"]))
            self.assertTrue(safe.is_allowed(["git", "cat-file", "-e", f"refs/heads/develop:{AI_REVIEW_WORKFLOW_REL}"]))

            (repo / AI_REVIEW_WORKFLOW_REL).parent.mkdir(parents=True, exist_ok=True)
            (repo / AI_REVIEW_WORKFLOW_REL).write_text(CiAssetCatalog().render_ai_review_workflow(), encoding="utf-8")
            snap_wt = probe.inspect(repo)
            self.assertTrue(snap_wt.has_ai_review_workflow)
            self.assertEqual(AI_REVIEW_ASSET_VERSION, snap_wt.ai_review_asset_version)
            self.assertEqual(
                CiAssetCatalog().render_ai_review_workflow(),
                files.read_text(repo, AI_REVIEW_WORKFLOW_REL),
            )
            self.assertIsNone(files.read_text(repo, "Makefile"))

            repo_no_ai = self.make_repo(base / "second", with_ai_on_develop=False)
            snap_none = LocalInitProbe(git, LocalRepoFiles()).inspect(repo_no_ai)
            self.assertTrue(snap_none.is_ready)
            self.assertFalse(snap_none.has_ai_review_workflow)
            self.assertIsNone(snap_none.ai_review_asset_version)

            guide = SessionInitGuide(probe)
            self.assertIsNone(guide.section_for(repo_no_ai))

    def test_doctor_separate_sections_show_ai_review_clue_and_secret_disable_reason_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            repo = self.make_repo_in_sandbox(sandbox)

            # Without secret-disable marker: doctor reads only and creates no marker file.
            env = dict(sandbox.env)
            proc_plain = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "doctor", "--root", str(repo)],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, proc_plain.returncode, proc_plain.stderr)
            self.assertIn("Git Flow readiness", proc_plain.stdout)
            self.assertIn("AI review", proc_plain.stdout)
            self.assertIn(".github/workflows/claude-review.yml", proc_plain.stdout)
            self.assertIn("版本", proc_plain.stdout)
            self.assertIn("1", proc_plain.stdout)
            self.assertFalse(FileSecretGateStore(sandbox.data_dir).is_secret_disabled("acme/demo"))
            self.assertFalse((sandbox.data_dir / "ai-review-secret-gate.json").exists())
            self.assertEqual([], sandbox.read_gh_log(), "doctor must not call gh at all")
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())

            # Persist disable marker as init does when secret is missing; doctor surfaces reason and init remedy.
            gate = FileSecretGateStore(sandbox.data_dir)
            gate.set_secret_disabled("acme/demo", True)
            sandbox.clear_gh_log()
            proc_disabled = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "doctor", "--root", str(repo)],
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, proc_disabled.returncode, proc_disabled.stderr)
            self.assertIn("本地 Git Flow", proc_disabled.stdout)
            self.assertIn("AI review", proc_disabled.stdout)
            self.assertIn("禁用", proc_disabled.stdout)
            self.assertIn("secret-missing", proc_disabled.stdout)
            self.assertIn("配好 secret", proc_disabled.stdout)
            self.assertIn("重跑", proc_disabled.stdout)
            self.assertIn("init", proc_disabled.stdout)
            self.assertIn("secrets", proc_disabled.stdout.lower())
            self.assertEqual([], sandbox.read_gh_log(), "doctor with disable marker must not call gh")
            self.assertTrue(gate.is_secret_disabled("acme/demo"))
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())

    def make_repo_in_sandbox(self, sandbox: E2ERepoSandbox) -> Path:
        repo = self.make_repo(sandbox.tmp / "probe-local", with_ai_on_develop=True, ai_in_worktree=True)
        self.git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
        return repo

    def test_sessionstart_keeps_git_flow_guidance_boundary_and_context_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = self.isolated_hook_env(base)
            settings_path = Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json"
            hash_before = hashlib.sha256(settings_path.read_bytes()).hexdigest()

            git_ready_no_ai = self.make_repo(base / "ready-no-ai", with_ai_on_develop=False)
            proc_ready = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "sessionstart.py")],
                input=json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(git_ready_no_ai)}),
                cwd=str(git_ready_no_ai),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, proc_ready.returncode, proc_ready.stderr)
            context_ready = json.loads(proc_ready.stdout)["additionalContext"]
            self.assertNotIn("仅在做代码/分支写操作前执行", context_ready)
            self.assertNotIn("ai review", context_ready.lower())
            self.assertLess(len(context_ready), 8000)
            self.assertFalse((Path(env["CLAUDE_PLUGIN_DATA"]) / "ai-review-secret-gate.json").exists())

            uninit = base / "uninit"
            uninit.mkdir()
            self.git(uninit, "init", "-q", "-b", "main")
            (uninit / "README.md").write_text("# u\n", encoding="utf-8")
            self.git(uninit, "add", "README.md")
            self.git(uninit, "commit", "-q", "-m", "feat: u")
            proc_uninit = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "sessionstart.py")],
                input=json.dumps({"hook_event_name": "SessionStart", "source": "resume", "cwd": str(uninit)}),
                cwd=str(uninit),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, proc_uninit.returncode, proc_uninit.stderr)
            context_uninit = json.loads(proc_uninit.stdout)["additionalContext"]
            self.assertIn("仅在做代码/分支写操作前执行", context_uninit)
            self.assertNotIn("ai review", context_uninit.lower())
            self.assertLess(len(context_uninit), 8000)
            guidance_part = context_uninit.split("## Git Flow 初始化指引", 1)[-1]
            self.assertLess(len(guidance_part), 1600)
            self.assertEqual(hash_before, hashlib.sha256(settings_path.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
