from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests.test_pretooluse_hook import HookSandbox


class LocalBranchCleanupHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected deny stdout: {proc.stdout}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertNotEqual("", proc.stdout.strip(), "expected deny, got allow")
        data: dict[str, Any] = json.loads(proc.stdout)
        specific = data.get("hookSpecificOutput", {})
        self.assertEqual("deny", specific.get("permissionDecision"), proc.stdout)
        reason = specific.get("permissionDecisionReason", "")
        self.assertIsInstance(reason, str)
        return specific

    def test_local_short_lived_branch_delete_allowed(self) -> None:
        repo = self.sandbox.make_repo("local-cleanup", "feature/issue-42-login")
        commands = [
            "git branch -d feature/old-topic",
            "git branch -D feature/old-topic",
            "git branch --delete feature/old-topic",
            "git branch -df feature/old-topic",
            "git branch -d -f feature/old-topic",
            "git branch --delete --force feature/old-topic",
            "git branch feature/old-topic -D",
            "git branch -d release/1.0.0",
            "git branch -D release/1.0.0",
            "git branch -d hotfix/1.0.1",
            "git branch -D hotfix/1.0.1",
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assert_allowed(self.sandbox.run_hook(command, repo))

    def test_local_protected_branch_delete_denied(self) -> None:
        repo = self.sandbox.make_repo("local-protected", "feature/issue-42-login")
        for command in (
            "git branch -d main",
            "git branch -D main",
            "git branch main -D",
            "git branch -fd main",
            "git branch -d develop",
            "git branch -D develop",
            "git branch develop --delete",
        ):
            with self.subTest(command=command):
                specific = self.assert_denied(self.sandbox.run_hook(command, repo))
                self.assertIn("GF301", specific["permissionDecisionReason"])

    def test_local_protected_branch_abbreviated_delete_denied(self) -> None:
        repo = self.sandbox.make_repo("local-protected-abbrev", "feature/issue-42-login")
        for command in (
            "git branch --d main",
            "git branch --de main",
            "git branch --del develop",
            "git branch --dele develop",
            "git branch main --de",
            "git branch --de -f main",
        ):
            with self.subTest(command=command):
                specific = self.assert_denied(self.sandbox.run_hook(command, repo))
                self.assertIn("GF301", specific["permissionDecisionReason"])

    def test_local_non_protected_abbreviated_delete_allowed(self) -> None:
        repo = self.sandbox.make_repo("local-abbrev-cleanup", "feature/issue-42-login")
        for command in (
            "git branch --de feature/old-topic",
            "git branch --del release/1.0.0",
            "git branch --de hotfix/1.0.1",
            "git branch --de random-topic",
            "git branch --del legacy-cleanup",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.sandbox.run_hook(command, repo))

    def test_branch_double_dash_and_delete_merged_not_treated_as_delete(self) -> None:
        repo = self.sandbox.make_repo("double-dash", "feature/issue-42-login")
        for command in (
            "git branch -- main",
            "git branch -- develop",
            "git branch --delete-merged main",
            "git branch -D -- feature/old-topic",
            "git branch --de -- feature/old-topic",
        ):
            with self.subTest(allowed=command):
                self.assert_allowed(self.sandbox.run_hook(command, repo))
        for command in (
            "git branch --delete -- main",
            "git branch --de -- develop",
            "git branch -D -- main",
        ):
            with self.subTest(denied=command):
                specific = self.assert_denied(self.sandbox.run_hook(command, repo))
                self.assertIn("GF301", specific["permissionDecisionReason"])

    def test_remote_and_pr_merge_branch_delete_still_denied(self) -> None:
        repo = self.sandbox.make_repo("remote-delete", "feature/issue-42-login")
        for command in (
            "git push --delete origin feature/old-topic",
            "git push origin :feature/old-topic",
            "git push -d origin release/1.0.0",
            "git push origin :hotfix/1.0.1",
            "git push --delete origin main",
            "git push --delete origin develop",
            "gh pr merge --squash --delete-branch",
            "gh pr merge 123 --squash --delete-branch",
        ):
            with self.subTest(command=command):
                specific = self.assert_denied(self.sandbox.run_hook(command, repo))
                self.assertIn("GF301", specific["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
