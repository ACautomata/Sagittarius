from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from adapters.files import LocalFileStore
from adapters.process import SubprocessRunner
from adapters.workspace import GitWorkspace
from pythonlint.model import PythonRulesConfig
from pythonlint.repository import CommandResult
from pythonlint.use_case import LintWorkspace


class BrokenIndexRunner:
    def __init__(self, delegate: SubprocessRunner) -> None:
        self.delegate = delegate

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        if args[:3] == ["git", "ls-files", "--stage"]:
            return CommandResult(returncode=128, stderr=b"simulated index failure")
        return self.delegate.run(args, cwd, input_bytes)


class GitWorkspaceEdgeTest(unittest.TestCase):
    def run_git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test User",
                *args,
            ],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_resolve_root_from_linked_worktree_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self.run_git(repo, "init", "-q", "-b", "main")
            (repo / "clean.py").write_text("class Clean:\n    pass\n", encoding="utf-8")
            self.run_git(repo, "add", ".")
            self.run_git(repo, "commit", "-qm", "init")
            wt = base / "linked-wt"
            self.run_git(repo, "worktree", "add", "-q", "-b", "worktree-test", str(wt))
            nested = wt / "pkg"
            nested.mkdir()
            (nested / "bad.py").write_text("def bad():\n    pass\n", encoding="utf-8")

            runner = SubprocessRunner()
            ws = GitWorkspace(runner, LocalFileStore())
            resolved = ws.resolve_root(nested)
            self.assertEqual(wt.resolve(), resolved)

            report = LintWorkspace(PythonRulesConfig(), ws).execute(resolved, [], False)
            self.assertEqual(1, report.exit_code)
            self.assertEqual("pkg/bad.py", report.violations[0].path)

    def test_index_listing_failure_fails_closed_with_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.run_git(root, "init", "-q", "-b", "main")
            (root / "a.py").write_text("class Clean:\n    pass\n", encoding="utf-8")
            self.run_git(root, "add", "a.py")

            ws = GitWorkspace(BrokenIndexRunner(SubprocessRunner()), LocalFileStore())
            report = LintWorkspace(PythonRulesConfig(), ws).execute(root, ["a.py"], True)
            self.assertEqual(2, report.exit_code)
            self.assertEqual(["a.py"], report.missing)


if __name__ == "__main__":
    unittest.main()
