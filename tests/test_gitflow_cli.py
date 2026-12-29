from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = PLUGIN_ROOT / "cli.py"
DECOY_TOML = """[branches]
protected = []
max_length = 9999

[pull_request]
require_issue_link = false
"""


class GitFlowCliTest(unittest.TestCase):
    def run_git(self, root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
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
            cwd=root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, proc.returncode, f"git {args} failed: {proc.stderr}")
        return proc

    def run_cli(self, args: list[str], cwd: Path, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI_PATH), "gitflow", *args],
            cwd=cwd,
            input=stdin,
            capture_output=True,
            text=True,
        )

    def make_repo(self, tmp: str) -> Path:
        root = Path(tmp) / "repo"
        root.mkdir(parents=True)
        self.run_git(root, "init", "-q", "-b", "main")
        (root / "README.md").write_text("hello\n", encoding="utf-8")
        self.run_git(root, "add", "README.md")
        self.run_git(root, "commit", "-q", "-m", "feat: initial commit")
        self.run_git(root, "branch", "develop")
        self.run_git(root, "switch", "-q", "-c", "feature/good")
        (root / "feature.txt").write_text("work\n", encoding="utf-8")
        self.run_git(root, "add", "feature.txt")
        self.run_git(root, "commit", "-q", "-m", "feat(gitflow): add feature work")
        (root / "gitflow.toml").write_text(DECOY_TOML, encoding="utf-8")
        self.run_git(root, "add", "gitflow.toml")
        self.run_git(root, "commit", "-q", "-m", "chore: commit decoy gitflow config")
        return root

    def test_branch_rules_ignore_repo_gitflow_toml_and_support_root_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            outside = Path(tmp)
            self.assertEqual(0, self.run_cli(["branch", "feature/login", "--root", str(root)], outside).returncode)
            rc = self.run_cli(["branch", "main", "--root", str(root)], outside)
            self.assertEqual(1, rc.returncode)
            self.assertIn("GF101", rc.stderr)
            rc_c = self.run_cli(["-C", str(root), "branch", "feature/bad_name"], outside)
            self.assertEqual(1, rc_c.returncode)
            self.assertIn("GF102", rc_c.stderr)
            long_branch = "feature/" + "a" * 70
            rc_len = self.run_cli(["branch", long_branch, "--root", str(root)], outside)
            self.assertEqual(1, rc_len.returncode)
            self.assertIn("GF103", rc_len.stderr)
            self.run_git(root, "switch", "-q", "-c", "worktree-agent-test")
            rc_wt = self.run_cli(["branch", "--root", str(root)], outside)
            self.assertEqual(0, rc_wt.returncode, rc_wt.stderr)

    def test_target_base_deletion_and_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            self.assertEqual(0, self.run_cli(["target", "feature/good", "develop"], root).returncode)
            bad_target = self.run_cli(["target", "feature/good", "main"], root)
            self.assertEqual(1, bad_target.returncode)
            self.assertIn("GF104", bad_target.stderr)

            self.assertEqual(0, self.run_cli(["base"], root).returncode)
            self.run_git(root, "switch", "-q", "-c", "feature/noahead", "develop")
            no_ahead = self.run_cli(["base"], root)
            self.assertEqual(1, no_ahead.returncode)
            self.assertIn("GF106", no_ahead.stderr)
            explicit_ok = self.run_cli(["base", "--branch", "feature/good"], root)
            self.assertEqual(0, explicit_ok.returncode, explicit_ok.stderr)

            self.assertEqual(1, self.run_cli(["deletion", "feature/good"], root).returncode)
            self.assertEqual(1, self.run_cli(["deletion", "main"], root).returncode)
            self.assertEqual(0, self.run_cli(["deletion", "support/1.x"], root).returncode)

            self.run_git(root, "switch", "-q", "feature/good")
            self.assertEqual(0, self.run_cli(["check"], root).returncode)
            self.run_git(root, "switch", "-q", "main")
            check_main = self.run_cli(["check"], root)
            self.assertEqual(1, check_main.returncode)
            self.assertIn("GF101", check_main.stderr)

    def test_commits_and_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            self.assertEqual(0, self.run_cli(["commits", "develop..HEAD"], root).returncode)
            self.run_git(root, "commit", "-q", "--allow-empty", "-m", "bad message without type")
            bad_range = self.run_cli(["commits", "develop..HEAD"], root)
            self.assertEqual(1, bad_range.returncode)
            self.assertIn("GF201", bad_range.stderr)

            msg_file = root / "msg.txt"
            msg_file.write_text("feat: valid subject\n", encoding="utf-8")
            self.assertEqual(0, self.run_cli(["message", str(msg_file)], root).returncode)
            msg_file.write_text("feat: ends with period.\n", encoding="utf-8")
            bad_file = self.run_cli(["message", str(msg_file)], root)
            self.assertEqual(1, bad_file.returncode)
            self.assertIn("GF204", bad_file.stderr)
            missing = self.run_cli(["message", str(root / "does-not-exist.txt")], root)
            self.assertEqual(2, missing.returncode)
            self.assertEqual(0, self.run_cli(["message", "--text", "feat(api)!: v2"], root).returncode)
            self.assertEqual(1, self.run_cli(["message", "--text", "feat(Bad Scope): x"], root).returncode)

    def test_pull_request_and_non_github_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            ok = self.run_cli(
                ["pull-request", "feature/good", "develop", "--body", "Closes #3"], root
            )
            self.assertEqual(0, ok.returncode, ok.stderr)

            no_link = self.run_cli(
                ["pull-request", "feature/good", "develop", "--body", "nothing here"], root
            )
            self.assertEqual(1, no_link.returncode)
            self.assertEqual(1, no_link.stderr.count("GF401"), no_link.stderr)

            wrong_base = self.run_cli(
                ["pull-request", "feature/good", "main", "--body", "Closes #3", "--skip-commits"], root
            )
            self.assertEqual(1, wrong_base.returncode)
            self.assertIn("GF104", wrong_base.stderr)

            sync = self.run_cli(
                [
                    "pull-request", "main", "develop",
                    "--body", "Sync. Refs https://github.com/o/r/issues/3",
                    "--range", "missing-base..missing-head",
                ],
                root,
            )
            self.assertEqual(0, sync.returncode, sync.stderr)

            self.run_git(root, "remote", "add", "origin", "https://gitlab.com/o/r.git")
            non_gh = self.run_cli(
                ["pull-request", "feature/good", "develop", "--body", "nothing"], root
            )
            self.assertEqual(0, non_gh.returncode, non_gh.stderr)

            self.run_git(root, "remote", "set-url", "origin", "git@github.com:o/r.git")
            gh_bad = self.run_cli(
                ["pull-request", "feature/good", "develop", "--body", "nothing"], root
            )
            self.assertEqual(1, gh_bad.returncode)
            self.assertIn("GF401", gh_bad.stderr)

            body_file = root / "pr-body.md"
            body_file.write_text("Fixes other/repo#12\n", encoding="utf-8")
            via_file = self.run_cli(
                ["pull-request", "--base", "develop", "--body-file", str(body_file)], root
            )
            self.assertEqual(0, via_file.returncode, via_file.stderr)

    def test_pre_push_push_and_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            sha = self.run_git(root, "rev-parse", "HEAD").stdout.strip()
            zero = "0" * 40
            direct_main = self.run_cli(
                ["pre-push"], root, stdin=f"refs/heads/main {sha} refs/heads/main {zero}\n"
            )
            self.assertEqual(1, direct_main.returncode)
            self.assertIn("GF105", direct_main.stderr)

            del_feature = self.run_cli(
                ["pre-push"], root, stdin=f"delete {zero} refs/heads/feature/old {sha}\n"
            )
            self.assertEqual(1, del_feature.returncode)
            self.assertIn("GF301", del_feature.stderr)
            del_support = self.run_cli(
                ["pre-push"], root, stdin=f"delete {zero} refs/heads/support/1.x {sha}\n"
            )
            self.assertEqual(0, del_support.returncode, del_support.stderr)
            push_ok = self.run_cli(
                ["pre-push"],
                root,
                stdin=f"refs/heads/feature/good {sha} refs/heads/feature/good {zero}\n",
            )
            self.assertEqual(0, push_ok.returncode, push_ok.stderr)

            self.run_git(root, "switch", "-q", "-c", "worktree-push-test")
            (root / "wt.txt").write_text("wt\n", encoding="utf-8")
            self.run_git(root, "add", "wt.txt")
            self.run_git(root, "commit", "-q", "-m", "feat: worktree local commit")
            wt_push_bad = self.run_cli(
                ["push", "HEAD:refs/heads/worktree-push-test"], root
            )
            self.assertEqual(1, wt_push_bad.returncode)
            self.assertIn("GF501", wt_push_bad.stderr)
            wt_push_ok = self.run_cli(
                ["push", "HEAD:refs/heads/feature/issue-3-gitflow-model-skill"], root
            )
            self.assertEqual(0, wt_push_ok.returncode, wt_push_ok.stderr)

            self.assertEqual(0, self.run_cli(["merge", "feature/good", "develop", "--squash"], root).returncode)
            merge_wrong = self.run_cli(["merge", "feature/good", "develop", "--merge"], root)
            self.assertEqual(1, merge_wrong.returncode)
            self.assertIn("GF402", merge_wrong.stderr)
            self.assertEqual(0, self.run_cli(["merge", "main", "develop", "--merge"], root).returncode)
            self.assertEqual(1, self.run_cli(["merge", "main", "develop", "--squash"], root).returncode)
            self.assertEqual(
                1,
                self.run_cli(["merge", "feature/good", "develop", "--squash", "--delete-branch"], root).returncode,
            )

    def test_environment_errors_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp)
            proc = self.run_cli(["branch"], plain)
            self.assertEqual(2, proc.returncode)
            self.assertTrue(proc.stderr.strip())

    def test_pythonlint_subcommand_still_coexists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_repo(tmp)
            proc = subprocess.run(
                [sys.executable, str(CLI_PATH), "pythonlint", "--root", str(root)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)


if __name__ == "__main__":
    unittest.main()
