from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.process import SubprocessRunner
from bootstrap.use_case import LocalInitProbe
from tests.test_init_end_to_end import E2ERepoSandbox

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PRETOOLUSE_HOOK = PLUGIN_ROOT / "hooks" / "pretooluse.py"


class AutoInitGateSynergyTest(unittest.TestCase):
    def run_pretooluse(
        self, sandbox: E2ERepoSandbox, command: str, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        target_cwd = cwd if cwd is not None else sandbox.root
        payload = {
            "session_id": "autoinit-gate-session",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": str(target_cwd),
            "tool_input": {"command": command},
        }
        proc = subprocess.run(
            [sys.executable, str(PRETOOLUSE_HOOK)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=sandbox.env,
            cwd=str(target_cwd),
            timeout=30,
        )
        self.assertEqual(0, proc.returncode, f"hook failed for {command}: {proc.stderr}")
        return proc

    def assert_allowed(
        self, sandbox: E2ERepoSandbox, command: str, cwd: Path | None = None
    ) -> None:
        proc = self.run_pretooluse(sandbox, command, cwd=cwd)
        self.assertEqual("", proc.stdout.strip(), f"unexpected deny for {command}: {proc.stdout}")

    def assert_denied(
        self, sandbox: E2ERepoSandbox, command: str, cwd: Path | None = None
    ) -> str:
        proc = self.run_pretooluse(sandbox, command, cwd=cwd)
        self.assertTrue(proc.stdout.strip(), f"expected deny for {command}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"), command)
        self.assertEqual("deny", data["hookSpecificOutput"]["permissionDecision"])
        return str(data.get("permissionDecisionReason", ""))

    def run_git_real(self, sandbox: E2ERepoSandbox, *args: str) -> None:
        proc = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=str(sandbox.root),
            env=sandbox.env,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)

    def test_compliant_init_sequence_passes_pretooluse_in_uninitialized_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            # Confirm repository starts uninitialized by local probe standards.
            self.assertFalse(sandbox.bare_has_branch("develop"))
            probe = LocalInitProbe(
                LocalInitGit(SubprocessRunner(), reader=LocalGitFlowGateway(SubprocessRunner())),
                LocalRepoFiles(),
            )
            snapshot = probe.inspect(sandbox.root)
            self.assertTrue(snapshot.is_git_repo)
            self.assertFalse(snapshot.is_ready)

            # Simulate remote develop ref existing on origin (as init step 2 does via API, without local checkout).
            subprocess.run(
                ["git", "--git-dir", str(sandbox.bare), "branch", "develop", "main"],
                check=True,
                env=sandbox.env,
            )
            self.run_git_real(sandbox, "fetch", "origin", "develop")

            branch_cmd = "git switch -c feature/issue-1-init origin/develop"
            self.assert_allowed(sandbox, branch_cmd)
            self.run_git_real(sandbox, "switch", "-c", "feature/issue-1-init", "origin/develop")

            for rel, content in CiAssetCatalog().target_files().items():
                target = sandbox.root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            self.run_git_real(sandbox, "add", ".github")

            commit_cmd = "git commit -m 'ci: add git flow initialization assets'"
            self.assert_allowed(sandbox, commit_cmd)
            self.run_git_real(sandbox, "commit", "-m", "ci: add git flow initialization assets")

            self.assert_allowed(sandbox, "git push origin feature/issue-1-init")
            push_u = "git push -u origin feature/issue-1-init"
            self.assert_allowed(sandbox, push_u)
            self.run_git_real(sandbox, "push", "-u", "origin", "feature/issue-1-init")

            self.assert_allowed(
                sandbox,
                'gh pr create --base develop --head feature/issue-1-init --body "Closes #1"',
            )
            self.assert_allowed(
                sandbox,
                'gh pr create --base develop --head feature/issue-1-init --title "ci: init" --body "Closes #1"',
            )
            doc = sandbox.read_state()
            doc["pulls"]["1"] = {
                "number": 1,
                "state": "OPEN",
                "url": "https://github.com/acme/demo/pull/1",
                "title": "ci: init",
                "body": "Closes #1",
                "mergedAt": None,
                "headRefName": "feature/issue-1-init",
                "baseRefName": "develop",
                "headRefOid": "",
                "isCrossRepository": False,
            }
            sandbox.write_state(doc)
            self.assert_allowed(sandbox, "gh pr merge 1 --squash")
            self.assert_allowed(sandbox, "gh pr merge --squash")

            # Compound Bash chaining of compliant commands is also allowed.
            self.assert_allowed(sandbox, f"git status && git push origin feature/issue-1-init")

    def test_bypass_commands_remain_denied_in_uninitialized_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            hash_before = hashlib.sha256(sandbox.settings_path.read_bytes()).hexdigest()

            # Direct commit/push on protected main.
            self.assert_denied(sandbox, "git commit -m 'feat: direct main'")
            self.assert_denied(sandbox, "git push origin main")
            self.assert_denied(sandbox, "git status && git push origin main")

            # Direct commit/push on local develop.
            self.run_git_real(sandbox, "branch", "develop")
            self.run_git_real(sandbox, "switch", "develop")
            self.assert_denied(sandbox, "git commit -m 'ci: direct develop'")
            self.assert_denied(sandbox, "git push origin develop")
            self.run_git_real(sandbox, "switch", "main")

            # Arbitrary non-compliant branch commit / push.
            self.run_git_real(sandbox, "switch", "-c", "random-tmp")
            self.assert_denied(sandbox, "git commit -m 'feat: random branch'")
            self.run_git_real(sandbox, "switch", "main")
            self.assert_denied(sandbox, "git push origin main:random-tmp")

            # worktree-* local commit exemption still requires mapped remote branch and PR head.
            self.run_git_real(sandbox, "switch", "-c", "worktree-xyz")
            self.assert_allowed(sandbox, "git commit -m 'feat: local worktree commit'")
            push_deny_reason = self.assert_denied(sandbox, "git push origin worktree-xyz")
            self.assertIn("feature/issue-", push_deny_reason)
            self.assert_denied(
                sandbox,
                'gh pr create --base develop --head worktree-xyz --body "Closes #1"',
            )

            # Non-compliant PR flow / missing Closes / manual branch deletion / merge flags.
            self.run_git_real(sandbox, "switch", "-c", "feature/issue-9-bypass")
            self.assert_denied(
                sandbox,
                'gh pr create --base develop --head feature/issue-9-bypass --body "no issue ref"',
            )
            self.assert_denied(
                sandbox,
                'gh pr create --base main --head feature/issue-9-bypass --body "Closes #1"',
            )
            self.assert_denied(sandbox, "git push --delete origin feature/issue-9-bypass")
            doc = sandbox.read_state()
            doc["pulls"]["1"] = {
                "number": 1,
                "state": "OPEN",
                "url": "https://github.com/acme/demo/pull/1",
                "title": "ci: init",
                "body": "Closes #1",
                "mergedAt": None,
                "headRefName": "feature/issue-1-init",
                "baseRefName": "develop",
                "headRefOid": "",
                "isCrossRepository": False,
            }
            sandbox.write_state(doc)
            self.assert_denied(sandbox, "gh pr merge 1 --squash --delete-branch")

            self.assertEqual(
                hash_before, hashlib.sha256(sandbox.settings_path.read_bytes()).hexdigest()
            )


if __name__ == "__main__":
    unittest.main()
