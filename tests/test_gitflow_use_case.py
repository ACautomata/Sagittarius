from __future__ import annotations

import unittest
from pathlib import Path

from adapters.config import GitFlowConfigLoader
from gitflow.model import CommitRecord, GitFlowError, PushSpec
from gitflow.use_case import GitFlowLint


class FakeGitGateway:
    def __init__(self) -> None:
        self.branch: str | None = "feature/login"
        self.refs: dict[str, str] = {"develop": "develop", "origin/develop": "origin/develop"}
        self.commits_by_range: dict[str, list[CommitRecord]] = {}
        self.merge_bases: dict[tuple[str, str], str | None] = {}
        self.ahead: dict[str, int] = {}
        self.remote_urls_value: list[str] = ["https://github.com/o/r.git"]
        self.calls: list[tuple] = []
        self.commit_objects: set[str] = set()
        self.local_branches_value: list[str] = ["feature/login"]

    def local_branches(self, root: Path) -> list[str]:
        self.calls.append(("local_branches", root))
        return list(self.local_branches_value)

    def current_branch(self, root: Path) -> str:
        self.calls.append(("current_branch", root))
        if self.branch is None:
            raise GitFlowError("HEAD is detached; pass an explicit branch name")
        return self.branch

    def resolve_ref(self, root: Path, ref: str) -> str | None:
        self.calls.append(("resolve_ref", ref))
        return self.refs.get(ref)

    def has_commit(self, root: Path, sha: str) -> bool:
        return sha in self.commit_objects

    def merge_base(self, root: Path, ref_a: str, ref_b: str) -> str | None:
        self.calls.append(("merge_base", ref_a, ref_b))
        return self.merge_bases.get((ref_a, ref_b), "abc123")

    def ahead_count(self, root: Path, rev_range: str) -> int:
        self.calls.append(("ahead_count", rev_range))
        return self.ahead.get(rev_range, 2)

    def commit_messages(self, root: Path, rev_range: str) -> list[CommitRecord]:
        self.calls.append(("commit_messages", rev_range))
        if rev_range not in self.commits_by_range:
            raise GitFlowError(f'cannot read commit range "{rev_range}"')
        return self.commits_by_range[rev_range]

    def remote_urls(self, root: Path) -> list[str]:
        return list(self.remote_urls_value)

    def top_level(self, start: Path) -> Path | None:
        return start


class GitFlowUseCaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path("/tmp/fake-repo")
        self.git = FakeGitGateway()
        self.lint = GitFlowLint(GitFlowConfigLoader().load(), self.git)

    def codes(self, report) -> list[str]:
        return [v.code for v in report.violations]

    def test_branch_defaults_to_current_branch_and_checks_names(self) -> None:
        self.assertEqual(0, self.lint.check_branch(self.root).exit_code)
        self.git.branch = "main"
        report = self.lint.check_branch(self.root)
        self.assertEqual(1, report.exit_code)
        self.assertIn("GF101", self.codes(report))
        self.assertEqual(0, self.lint.check_branch(self.root, protected_only=True).exit_code)
        self.git.branch = "feature/x"
        bad = self.lint.check_branch(self.root, protected_only=True)
        self.assertEqual(1, bad.exit_code)

    def test_detached_head_yields_environment_exit_code_2(self) -> None:
        self.git.branch = None
        report = self.lint.check_branch(self.root)
        self.assertEqual(2, report.exit_code)
        self.assertTrue(report.errors)
        self.assertEqual([], report.violations)

    def test_base_uses_explicit_branch_ref_not_head(self) -> None:
        self.git.branch = "feature/other"
        self.git.merge_bases = {("develop", "feature/verify"): "base123"}
        self.git.ahead = {"base123..feature/verify": 3}
        report = self.lint.check_base(self.root, "feature/verify")
        self.assertEqual(0, report.exit_code, report.violations)
        self.assertIn(("merge_base", "develop", "feature/verify"), self.git.calls)
        self.git.ahead = {"base123..feature/verify": 0}
        empty_report = self.lint.check_base(self.root, "feature/verify")
        self.assertEqual(["GF106"], self.codes(empty_report))

    def test_base_missing_develop_reports_gf106(self) -> None:
        self.git.refs = {}
        report = self.lint.check_base(self.root, "feature/verify")
        self.assertIn("GF106", self.codes(report))

    def test_commits_range_and_default_range(self) -> None:
        self.git.commits_by_range["develop..feature/login"] = [
            CommitRecord("c" * 40, "bad message")
        ]
        report = self.lint.check_commits(self.root)
        self.assertEqual(1, report.exit_code)
        self.assertIn("GF201", self.codes(report))
        self.git.commits_by_range["origin/main..abc123"] = [CommitRecord("d" * 40, "feat: ok")]
        ok = self.lint.check_commits(self.root, "origin/main..abc123")
        self.assertEqual(0, ok.exit_code)

    def test_check_commit_gate_combines_branch_and_message(self) -> None:
        self.git.branch = "develop"
        report = self.lint.check_commit(self.root, message="feat: ok")
        self.assertEqual(["GF101"], self.codes(report))
        worktree_report = self.lint.check_commit(
            self.root, branch="worktree-agent-1", message="bad msg"
        )
        self.assertEqual(["GF201"], self.codes(worktree_report))

    def test_pull_request_auto_detects_non_github_remote(self) -> None:
        self.git.remote_urls_value = ["https://gitlab.com/o/r.git"]
        report = self.lint.check_pull_request(
            self.root, "weird-head", "main", "no issue", check_commits=False
        )
        self.assertEqual(0, report.exit_code)
        self.git.remote_urls_value = ["git@github.com:o/r.git"]
        bad = self.lint.check_pull_request(
            self.root, "weird-head", "main", "no issue", check_commits=False
        )
        self.assertEqual(1, bad.exit_code)
        self.assertIn("GF401", self.codes(bad))

    def test_pull_request_uses_head_branch_range_not_head_alone(self) -> None:
        self.git.refs.update({"feature/login": "feature/login"})
        self.git.commits_by_range["develop..feature/login"] = [
            CommitRecord("a" * 40, "feat: good commit")
        ]
        report = self.lint.check_pull_request(self.root, "feature/login", "develop", "Closes #7")
        self.assertEqual(0, report.exit_code, report.violations)
        self.assertIn(("commit_messages", "develop..feature/login"), self.git.calls)

    def test_pull_request_infers_base_and_supports_skip_commits(self) -> None:
        self.git.refs["origin/main"] = "origin/main"
        self.git.commits_by_range["origin/main..HEAD"] = [
            CommitRecord("a" * 40, "Initial commit")
        ]
        report = self.lint.check_pull_request(
            self.root, "hotfix/1.2.3", "main", "Closes #9", check_commits=False
        )
        self.assertEqual(0, report.exit_code)
        inferred = self.lint.check_pull_request(
            self.root, "hotfix/1.2.3", None, "Closes #9", check_commits=False
        )
        self.assertEqual(0, inferred.exit_code)

    def test_push_precheck_rejects_protected_push_and_checks_pushed_commits(self) -> None:
        protected_push = [PushSpec.from_refspec("HEAD:main")]
        report = self.lint.check_push(self.root, protected_push)
        self.assertEqual(["GF105"], self.codes(report))

        sha = "1" * 40
        self.git.commit_objects.add(sha)
        self.git.commits_by_range[f"develop..{sha}"] = [CommitRecord(sha, "not conventional")]
        push_spec = PushSpec(
            source="refs/heads/feature/x",
            target_ref="refs/heads/feature/x",
            local_sha=sha,
            remote_sha="0" * 40,
        )
        feature_report = self.lint.check_push(self.root, [push_spec])
        self.assertIn("GF201", self.codes(feature_report))


if __name__ == "__main__":
    unittest.main()
