"""Regression tests for hook review findings P1, P2, P3, P5, and P7 (real git + fake gh)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from adapters.git_argv import GitArgvParser
from adapters.pr_lookup import GhPrLookup, PrLookupError
from tests.test_pretooluse_hook import HookSandbox

CLEAN_PY = "class Widget:\n    def __init__(self):\n        self.value = 1\n"
BAD_PY = "def broken_free_function():\n    return 42\n"
BAD_PY_V2 = "def another_free_function():\n    return 99\n"


class PrLookupAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.log_path = self.base / "gh-argv.log"
        self.write_fake_gh(
            "#!/bin/sh\n"
            'printf "%s\\n" "$@" >> "$GH_TEST_ARGV_LOG"\n'
            'if [ "$GH_TEST_FAIL" = "1" ]; then\n'
            '  echo "HTTP 401 Bad credentials token=super-secret-gh-token" >&2\n'
            "  exit 1\n"
            "fi\n"
            'if [ "$GH_TEST_SLEEP" = "1" ]; then\n'
            "  exec sleep 5\n"
            "fi\n"
            'echo \'{"headRefName":"feature/issue-42-login","baseRefName":"develop","other":"ignored"}\'\n'
        )
        self.env = dict(os.environ)
        self.env["PATH"] = str(self.bin_dir)
        self.env["GH_TEST_ARGV_LOG"] = str(self.log_path)

    def write_fake_gh(self, content: str) -> None:
        path = self.bin_dir / "gh"
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def read_logged_args(self) -> list[str]:
        return self.log_path.read_text(encoding="utf-8").splitlines()

    def test_pull_request_refs_queries_view_with_repo_and_parses_refs(self) -> None:
        refs = GhPrLookup(env=self.env).pull_request_refs("42", "acme/example")
        self.assertEqual(("feature/issue-42-login", "develop"), refs)
        logged = self.read_logged_args()
        self.assertIn("view", logged)
        self.assertIn("42", logged)
        self.assertIn("--json", logged)
        self.assertIn("headRefName,baseRefName", logged)
        self.assertIn("--repo", logged)
        self.assertIn("acme/example", logged)

    def test_pull_request_refs_omits_repo_flag_when_repo_is_none(self) -> None:
        url = "https://github.com/acme/example/pull/9"
        refs = GhPrLookup(env=self.env).pull_request_refs(url, None)
        self.assertEqual(("feature/issue-42-login", "develop"), refs)
        logged = self.read_logged_args()
        self.assertNotIn("--repo", logged)
        self.assertIn(url, logged)

    def test_missing_gh_raises_lookup_error(self) -> None:
        env = dict(self.env)
        env["PATH"] = str(self.base / "empty-bin")
        with self.assertRaises(PrLookupError):
            GhPrLookup(env=env).pull_request_refs("42", None)

    def test_gh_failure_raises_lookup_error_without_leaking_tokens(self) -> None:
        env = dict(self.env)
        env["GH_TEST_FAIL"] = "1"
        with self.assertRaises(PrLookupError) as ctx:
            GhPrLookup(env=env).pull_request_refs("42", None)
        self.assertNotIn("super-secret-gh-token", str(ctx.exception))

    def test_timeout_raises_lookup_error(self) -> None:
        env = dict(self.env)
        env["GH_TEST_SLEEP"] = "1"
        with self.assertRaises(PrLookupError):
            GhPrLookup(env=env, timeout=0.4).pull_request_refs("42", None)


class GitArgvReviewParsingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = GitArgvParser()
        self.cwd = Path("/tmp")

    def test_push_options_parse_all_branches_mirror_and_negations(self) -> None:
        self.assertTrue(self.parser.push_options(("--all",)).all_refs)
        self.assertTrue(self.parser.push_options(("--branches",)).all_refs)
        opts = self.parser.push_options(("-u", "--all", "origin"))
        self.assertTrue(opts.all_refs)
        self.assertFalse(opts.mirror)
        self.assertEqual((), opts.refspecs)
        mirror = self.parser.push_options(("--mirror", "origin", "--tags"))
        self.assertTrue(mirror.mirror)
        self.assertFalse(mirror.all_refs)
        self.assertFalse(self.parser.push_options(("--all", "--no-all")).all_refs)
        plain = self.parser.push_options(("origin", "feature/x"))
        self.assertFalse(plain.all_refs)
        self.assertFalse(plain.mirror)

    def test_commit_options_skips_flag_values_and_extracts_pathspecs(self) -> None:
        opts = self.parser.commit_options(
            (
                "-am",
                "fix: msg",
                "--author",
                "A U <a@example.com>",
                "--date=2026-01-01",
                "--cleanup",
                "whitespace",
                "--",
                "src/a.py",
                "pkg",
            )
        )
        self.assertTrue(opts.all_tracked)
        self.assertEqual(("src/a.py", "pkg"), opts.pathspecs)

        tricky = self.parser.commit_options(
            (
                "-a",
                "-m",
                "mention bad.py in text",
                "-F",
                "msg.txt",
                "-t",
                "template.py",
                "--pathspec-from-file",
                "specs.txt",
                "--trailer",
                "Closes: #1",
            )
        )
        self.assertTrue(tricky.all_tracked)
        self.assertEqual((), tricky.pathspecs)

        path_only = self.parser.commit_options(("bad.py", "-m", "fix: x"))
        self.assertFalse(path_only.all_tracked)
        self.assertEqual(("bad.py",), path_only.pathspecs)

        cluster = self.parser.commit_options(("-qamfix: x", "-C", "HEAD~1"))
        self.assertTrue(cluster.all_tracked)
        self.assertEqual((), cluster.pathspecs)

        long_all = self.parser.commit_options(("--all", "--", "*.py"))
        self.assertTrue(long_all.all_tracked)
        self.assertEqual(("*.py",), long_all.pathspecs)

    def test_pr_merge_and_gh_invocation_repo_parsing(self) -> None:
        inv1 = self.parser.gh_invocation(["gh", "--repo", "acme/other", "pr", "merge", "42", "--rebase"], self.cwd)
        self.assertIsNotNone(inv1)
        assert inv1 is not None
        self.assertEqual("merge", inv1.action)
        self.assertEqual("acme/other", inv1.repo)
        self.assertEqual("42", self.parser.pr_merge_options(inv1.args).target)

        inv2 = self.parser.gh_invocation(
            ["gh", "pr", "-Racme/second", "merge", "--repo=acme/third", "99", "--squash"], self.cwd
        )
        assert inv2 is not None
        self.assertEqual("acme/second", inv2.repo)
        opts2 = self.parser.pr_merge_options(inv2.args)
        self.assertEqual("acme/third", opts2.repo)
        self.assertEqual("99", opts2.target)
        self.assertEqual("acme/third", opts2.repo or inv2.repo)

        inv3 = self.parser.gh_invocation(
            ["gh", "pr", "merge", "--repo", "acme/example", "--rebase", "--delete-branch"], self.cwd
        )
        assert inv3 is not None
        opts3 = self.parser.pr_merge_options(inv3.args)
        self.assertIsNone(opts3.target)
        self.assertEqual("acme/example", opts3.repo or inv3.repo)
        self.assertEqual("rebase", opts3.method)
        self.assertTrue(opts3.delete_branch)

        inv4 = self.parser.gh_invocation(["gh", "-R", "acme/global", "pr", "merge", "55", "-Racme/local"], self.cwd)
        assert inv4 is not None
        self.assertEqual("acme/global", inv4.repo)
        opts4 = self.parser.pr_merge_options(inv4.args)
        self.assertEqual("acme/local", opts4.repo)
        self.assertEqual("55", opts4.target)

    def test_new_branch_name_extraction_forms_and_non_create_modes(self) -> None:
        expected = {
            ("switch", ("-c", "feature/a")): "feature/a",
            ("switch", ("-C", "feature/b", "origin/develop")): "feature/b",
            ("switch", ("--create=feature/c",)): "feature/c",
            ("switch", ("--force-create", "feature/c2")): "feature/c2",
            ("switch", ("-cfeature/d",)): "feature/d",
            ("switch", ("-qc", "random-topic", "develop")): "random-topic",
            ("checkout", ("-b", "feature/e")): "feature/e",
            ("checkout", ("-B", "feature/f", "origin/main")): "feature/f",
            ("checkout", ("-qb", "feature/g")): "feature/g",
            ("checkout", ("--branch=feature/h",)): "feature/h",
            ("checkout", ("--branch", "random-topic")): "random-topic",
            ("branch", ("random-topic",)): "random-topic",
            ("branch", ("random-topic", "develop")): "random-topic",
            ("branch", ("-q", "feature/i", "start")): "feature/i",
            ("branch", ("--", "feature/j")): "feature/j",
            ("branch", ("--sort=-committerdate", "feature/k")): "feature/k",
        }
        for (sub, args), name in expected.items():
            with self.subTest(sub=sub, args=args):
                self.assertEqual(name, self.parser.new_branch_name(sub, args))

        non_create = [
            ("switch", ("main",)),
            ("switch", ("-d", "feature/x")),
            ("checkout", ("main",)),
            ("checkout", ("--", "src/a.py")),
            ("checkout", ("--pathspec-from-file", "paths.txt")),
            ("branch", ("-d", "random-topic")),
            ("branch", ("-D", "random-topic")),
            ("branch", ("-m", "old", "new")),
            ("branch", ("-M", "old", "new")),
            ("branch", ("-c", "old", "new")),
            ("branch", ("-C", "old", "new")),
            ("branch", ("-l", "random-topic")),
            ("branch", ("-a",)),
            ("branch", ("-r",)),
            ("branch", ("-v",)),
            ("branch", ("--list", "random-topic")),
            ("branch", ("--show-current",)),
            ("branch", ("--contains", "main", "random-topic")),
            ("branch", ("--format=%(refname)",)),
            ("branch", ()),
        ]
        for sub, args in non_create:
            with self.subTest(non_create=sub, args=args):
                self.assertIsNone(self.parser.new_branch_name(sub, args))


class PushAllMirrorHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, command: str, cwd: Path) -> None:
        proc = self.sandbox.run_hook(command, cwd)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("", proc.stdout.strip(), f"expected allow for {command}: {proc.stdout}")

    def assert_denied(self, command: str, cwd: Path) -> str:
        proc = self.sandbox.run_hook(command, cwd)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(proc.stdout.strip(), f"expected deny for {command}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        reason = str(data["permissionDecisionReason"])
        return reason

    def test_mirror_push_is_denied_with_explicit_refspec_guidance(self) -> None:
        repo = self.sandbox.make_repo("mirror-repo", "feature/mirror-safe")
        for command in ("git push --mirror origin", "git push origin --mirror", "git push --mirror"):
            with self.subTest(command=command):
                reason = self.assert_denied(command, repo)
                self.assertIn("--mirror", reason)
                self.assertIn("git push origin", reason)
        self.assert_allowed("git push origin feature/mirror-safe", repo)

    def test_push_all_with_protected_local_branches_denied_with_branch_push_hint(self) -> None:
        repo = self.sandbox.make_repo("all-protected", "main")
        self.sandbox.git_at(repo, "branch", "develop")
        self.sandbox.switch_new_branch(repo, "feature/clean-work")
        for command in (
            "git push --all origin",
            "git push -u --all origin",
            "git push origin --branches",
        ):
            with self.subTest(command=command):
                reason = self.assert_denied(command, repo)
                self.assertIn("main", reason)
                self.assertIn("git push origin feature/clean-work", reason)
        self.assert_allowed("git push origin feature/clean-work", repo)

    def test_push_all_clean_branches_allowed_and_bad_commit_message_denied(self) -> None:
        repo = self.sandbox.make_repo("all-clean", "feature/first-topic")
        self.sandbox.git_at(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
        self.sandbox.git_at(repo, "branch", "feature/second-topic")
        self.assert_allowed("git push --all origin", repo)
        self.assert_allowed("git push -u --all origin", repo)

        self.sandbox.git_at(repo, "commit", "--allow-empty", "-q", "-m", "bad unpushed message")
        reason = self.assert_denied("git push --all origin", repo)
        self.assertIn("GF201", reason)

    def test_normal_push_and_tag_push_behavior_unchanged(self) -> None:
        repo = self.sandbox.make_repo("normal-push", "feature/normal-push")
        self.assert_allowed("git push origin feature/normal-push", repo)
        self.assert_allowed("git push origin refs/tags/v1.0.0", repo)
        self.assert_allowed("git push origin --tags", repo)
        reason = self.assert_denied("git push origin main", repo)
        self.assertIn("GF105", reason)


class GhMergeLookupHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, command: str, cwd: Path) -> None:
        proc = self.sandbox.run_hook(command, cwd)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("", proc.stdout.strip(), f"expected allow for {command}: {proc.stdout}")

    def assert_denied(self, command: str, cwd: Path) -> str:
        proc = self.sandbox.run_hook(command, cwd)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(proc.stdout.strip(), f"expected deny for {command}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        return str(data["permissionDecisionReason"])

    def test_numeric_and_url_merge_targets_use_real_head_and_base_not_current_branch(self) -> None:
        repo = self.sandbox.make_repo("merge-numeric-main", "main")
        self.sandbox.write_gh_map(
            {
                "42": {"headRefName": "feature/issue-42-login", "baseRefName": "develop"},
                "7": {"headRefName": "main", "baseRefName": "develop"},
            }
        )
        self.sandbox.clear_gh_log()
        reason = self.assert_denied("gh pr merge 42 --merge", repo)
        self.assertIn("GF402", reason)
        self.assertIn("feature/issue-42-login", reason)
        self.assert_allowed("gh pr merge 42 --squash", repo)
        self.assert_denied("gh pr merge https://github.com/acme/example/pull/42 --merge", repo)
        view_calls = [c for c in self.sandbox.read_gh_calls() if "view" in c]
        self.assertTrue(view_calls, "expected gh pr view lookups for explicit targets")
        flat = [tok for call in view_calls for tok in call]
        self.assertIn("42", flat)
        self.assertIn("https://github.com/acme/example/pull/42", flat)

        self.assert_allowed("gh pr merge 7 --merge", repo)
        self.assertIn("GF402", self.assert_denied("gh pr merge 7 --squash", repo))

    def test_feature_merge_method_and_delete_branch_rules_from_real_refs(self) -> None:
        repo = self.sandbox.make_repo("merge-rules-feature", "main")
        self.sandbox.write_gh_map(
            {
                "9": {"headRefName": "feature/issue-9-x", "baseRefName": "develop"},
                "11": {"headRefName": "release/1.2.3", "baseRefName": "main"},
            }
        )
        self.assertIn("GF402", self.assert_denied("gh pr merge 11 --merge", repo))
        self.assert_allowed("gh pr merge 11 --squash", repo)
        self.assertIn("GF301", self.assert_denied("gh pr merge 9 --squash --delete-branch", repo))

    def test_lookup_failure_and_missing_gh_fail_closed_without_token_leak(self) -> None:
        repo = self.sandbox.make_repo("merge-fail-closed", "main")
        self.sandbox.write_gh_map({"42": {"error": "HTTP 401 token=leak-me-token"}})
        reason = self.assert_denied("gh pr merge 42 --merge", repo)
        self.assertNotIn("leak-me-token", reason)
        self.assertIn("42", reason)

        proc_missing = self.sandbox.run_hook("gh pr merge 42 --squash", repo, strip_gh=True)
        self.assertEqual(0, proc_missing.returncode, proc_missing.stderr)
        self.assertTrue(proc_missing.stdout.strip(), "missing gh must fail closed for explicit PR target")
        self.assertEqual("deny", json.loads(proc_missing.stdout)["permissionDecision"])

        feat = self.sandbox.make_repo("merge-feat-local", "feature/local-head")
        self.assert_allowed("gh pr merge --squash", feat)

    def test_repo_flags_not_treated_as_target_and_repo_forwarded_to_lookup(self) -> None:
        repo = self.sandbox.make_repo("merge-repo-flags", "feature/current-local")
        self.sandbox.write_gh_map(
            {
                "55": {"headRefName": "feature/issue-55-remote", "baseRefName": "develop"},
            }
        )
        self.sandbox.clear_gh_log()
        reason = self.assert_denied(
            "gh pr merge -R acme/example 55 --rebase", repo
        )
        self.assertIn("GF402", reason)
        self.assertIn("feature/issue-55-remote", reason)
        view_calls = [c for c in self.sandbox.read_gh_calls() if "view" in c]
        self.assertTrue(view_calls)
        for call in view_calls:
            self.assertIn("--repo", call)
            self.assertIn("acme/example", call)
            self.assertIn("55", call)
            self.assertNotIn("acme/example", call[: call.index("view")])

        self.sandbox.clear_gh_log()
        self.assert_allowed("gh pr merge --repo=acme/example --squash", repo)
        self.assertFalse(
            any("view" in c for c in self.sandbox.read_gh_calls()),
            "repo value must not be passed as PR target",
        )

    def test_gh_pr_create_and_git_commands_make_zero_gh_calls(self) -> None:
        repo = self.sandbox.make_repo("zero-gh-calls", "feature/no-gh")
        self.sandbox.clear_gh_log()
        self.assert_allowed('gh pr create --base develop --body "Closes #1"', repo)
        self.assert_allowed("gh pr merge feature/no-gh --squash", repo)
        self.sandbox.run_hook('git commit -m "feat: clean message"', repo)
        self.assert_allowed("git status", repo)
        self.assertEqual([], self.sandbox.read_gh_calls())

    def test_non_github_remote_skips_gh_lookup_completely(self) -> None:
        repo = self.sandbox.make_repo("non-gh-remote-merge", "feature/non-gh")
        self.sandbox.git_at(repo, "remote", "set-url", "origin", "https://gitlab.com/acme/repo.git")
        self.sandbox.clear_gh_log()
        self.assert_allowed("gh pr merge 42 --merge --delete-branch", repo)
        self.assertEqual([], self.sandbox.read_gh_calls())


class CommitAllPathspecHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()
        self.repo = self.sandbox.make_repo("commit-sources", "feature/commit-sources")
        (self.repo / "a.py").write_text(CLEAN_PY, encoding="utf-8")
        (self.repo / "b.py").write_text(CLEAN_PY, encoding="utf-8")
        self.sandbox.git_at(self.repo, "add", "a.py", "b.py")
        self.sandbox.git_at(self.repo, "commit", "-q", "-m", "feat: seed python files")

    def assert_allowed(self, command: str) -> None:
        proc = self.sandbox.run_hook(command, self.repo)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("", proc.stdout.strip(), f"expected allow for {command}: {proc.stdout}")

    def assert_denied_py101(self, command: str, expected_file: str) -> None:
        proc = self.sandbox.run_hook(command, self.repo)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(proc.stdout.strip(), f"expected deny for {command}")
        reason = str(json.loads(proc.stdout)["permissionDecisionReason"])
        self.assertIn("PY101", reason)
        self.assertIn(expected_file, reason)

    def test_commit_a_checks_worktree_version_of_partially_staged_file(self) -> None:
        # Real git behavior (verified via temp repos): `git commit -a` records worktree content,
        # not the earlier staged blob.
        (self.repo / "a.py").write_text(CLEAN_PY + "# staged clean layer\n", encoding="utf-8")
        self.sandbox.git_at(self.repo, "add", "a.py")
        (self.repo / "a.py").write_text(BAD_PY, encoding="utf-8")
        self.assert_denied_py101('git commit -a -m "fix: update"', "a.py")
        self.assert_denied_py101('git commit --all -m "fix: update"', "a.py")
        self.assert_denied_py101('git commit -am "fix: update"', "a.py")

        (self.repo / "a.py").write_text(CLEAN_PY + "# clean worktree\n", encoding="utf-8")
        self.sandbox.git_at(self.repo, "add", "a.py")
        self.assert_allowed('git commit -a -m "fix: update"')

    def test_normal_commit_still_uses_index_blob_and_ignores_unstaged_worktree(self) -> None:
        (self.repo / "a.py").write_text(BAD_PY, encoding="utf-8")
        # Index still has clean a.py; unstaged dirty worktree must not block normal commit.
        self.assert_allowed('git commit -m "fix: staged only"')
        # -m argument mentioning a.py is NOT a pathspec, so dirty unstaged a.py is not checked.
        self.assert_allowed('git commit -m "fix: touch a.py in docs"')

    def test_pathspec_commit_checks_matched_worktree_content_only(self) -> None:
        # Verified real git behavior: `git commit <pathspec>` commits worktree content of tracked/staged
        # files matching pathspec only; other staged files and unstaged dirty files are NOT committed.
        (self.repo / "a.py").write_text(BAD_PY, encoding="utf-8")
        self.sandbox.git_at(self.repo, "add", "a.py")
        (self.repo / "b.py").write_text(BAD_PY_V2, encoding="utf-8")
        (self.repo / "c_dirty.py").write_text(BAD_PY, encoding="utf-8")
        # c_dirty.py is untracked: not matched by --cached expansion; b.py not in pathspec either.
        self.assert_denied_py101('git commit a.py -m "fix: a"', "a.py")
        self.assert_denied_py101('git commit -m "fix: a" -- a.py', "a.py")

        (self.repo / "a.py").write_text(CLEAN_PY + "# fixed\n", encoding="utf-8")
        self.sandbox.git_at(self.repo, "add", "a.py")
        (self.repo / "a.py").write_text(CLEAN_PY + "# clean again\n", encoding="utf-8")
        (self.repo / "b.py").write_text(BAD_PY_V2, encoding="utf-8")
        self.assert_allowed('git commit a.py -m "fix: a clean"')
        # Restore b.py worktree clean, then place violating content only in an untracked file.
        (self.repo / "b.py").write_text(CLEAN_PY, encoding="utf-8")
        (self.repo / "untracked_bad.py").write_text(BAD_PY, encoding="utf-8")
        self.assert_allowed('git commit -m "fix: glob" -- "*.py"')

    def test_directory_pathspec_and_unstaged_tracked_py_covered(self) -> None:
        pkg = self.repo / "pkg"
        pkg.mkdir()
        (pkg / "mod.py").write_text(CLEAN_PY, encoding="utf-8")
        self.sandbox.git_at(self.repo, "add", "pkg/mod.py")
        self.sandbox.git_at(self.repo, "commit", "-q", "-m", "feat: add pkg")
        (pkg / "mod.py").write_text(BAD_PY, encoding="utf-8")
        self.assert_denied_py101('git commit pkg -m "fix: pkg"', "pkg/mod.py")
        self.assert_denied_py101('git commit -am "fix: pkg"', "pkg/mod.py")
        self.assert_denied_py101('git -C pkg commit mod.py -m "fix: pkg"', "pkg/mod.py")
        self.assert_denied_py101('cd pkg && git commit mod.py -m "fix: pkg"', "pkg/mod.py")


class BranchCreationHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def test_compliant_branch_creation_forms_allowed(self) -> None:
        repo = self.sandbox.make_repo("branch-create-ok", "develop")
        commands = (
            "git switch -c feature/new-login",
            "git switch --create feature/issue-12-cache origin/develop",
            "git switch -C feature/force-create develop",
            "git checkout -b hotfix/1.2.3",
            "git checkout -B release/0.2.0 develop",
            "git checkout --branch support/1.x",
            "git branch feature/from-branch",
            "git branch main",
            "git branch develop",
            "git switch -c main",
            "git checkout -b develop",
            "git switch -c worktree-local-1",
            "git checkout -b worktree/sub-x",
            "git branch worktree-agent-123",
            "git checkout existing-branch",
            "git checkout -- src/a.py",
            "git switch develop",
            "git branch -l",
            "git branch --list",
            "git branch -m old new-name",
            "git branch -c old copy-name",
            "git branch --format=%(refname)",
        )
        for command in commands:
            with self.subTest(command=command):
                proc = self.sandbox.run_hook(command, repo)
                self.assertEqual("", proc.stdout.strip(), f"unexpected deny for {command}: {proc.stdout}")

    def test_non_compliant_branch_creation_forms_denied_with_gf_codes(self) -> None:
        repo = self.sandbox.make_repo("branch-create-bad", "develop")
        long_name = "feature/" + "a" * 80
        commands = (
            "git switch -c random-topic",
            "git switch -C random-topic",
            "git switch --create random-topic",
            "git switch -c random-topic origin/develop",
            "git checkout -b random-topic",
            "git checkout -B random-topic origin/main",
            "git checkout -qb random-topic",
            "git branch random-topic",
            "git branch random-topic develop",
            f"git branch {long_name}",
        )
        for command in commands:
            with self.subTest(command=command):
                proc = self.sandbox.run_hook(command, repo)
                self.assertEqual(0, proc.returncode, proc.stderr)
                self.assertTrue(proc.stdout.strip(), f"expected deny for {command}")
                reason = json.loads(proc.stdout)["permissionDecisionReason"]
                self.assertTrue("GF102" in reason or "GF103" in reason, reason)
                self.assertIn("feature/", reason)


if __name__ == "__main__":
    unittest.main()
