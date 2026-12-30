from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.process import SubprocessRunner
from bootstrap.model import BootstrapPortError


class RealGitFixture:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.bare = base / "origin.git"
        self.root = base / "work"
        self.git_at(base, "init", "--bare", "-b", "main", str(self.bare))
        self.git_at(base, "init", "-b", "main", str(self.root))
        self.git_at(self.root, "config", "user.name", "Test User")
        self.git_at(self.root, "config", "user.email", "test@example.com")
        self.git_at(self.root, "config", "commit.gpgsign", "false")
        self.git_at(self.root, "remote", "add", "origin", "https://github.com/acme/demo.git")
        self.git_at(
            self.root,
            "config",
            f"url.{self.bare}.insteadOf",
            "https://github.com/acme/demo.git",
        )
        (self.root / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git_at(self.root, "add", "README.md")
        self.git_at(self.root, "commit", "-m", "feat: initial commit")
        self.git_at(self.root, "push", "-u", "origin", "main")
        main_sha = self.rev_parse(self.root, "main")
        self.git_at(self.bare, "update-ref", "refs/heads/develop", main_sha)
        self.git_at(self.root, "fetch", "origin")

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
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def rev_parse(self, cwd: Path, ref: str) -> str:
        return self.git_at(cwd, "rev-parse", ref)

    def bare_rev(self, ref: str) -> str | None:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.bare), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else None

    def advance_bare_develop(self, message: str) -> str:
        side = self.base / "side-develop-wt"
        self.git_at(self.root, "worktree", "add", "-q", "-b", "tmp-side-develop", str(side), "origin/develop")
        self.git_at(side, "commit", "--allow-empty", "-m", message)
        sha = self.rev_parse(side, "HEAD")
        self.git_at(self.bare, "fetch", "-q", str(side), f"{sha}:refs/heads/develop")
        self.git_at(self.root, "worktree", "remove", "--force", str(side))
        self.git_at(self.root, "branch", "-D", "tmp-side-develop")
        return sha


class LocalInitGitIntegrationTest(unittest.TestCase):
    def make_git_ops(self) -> LocalInitGit:
        runner = SubprocessRunner()
        return LocalInitGit(runner, reader=LocalGitFlowGateway(runner))

    def test_feature_worktree_assets_commit_push_and_dirty_root_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = RealGitFixture(Path(tmp))
            git = self.make_git_ops()
            files = LocalRepoFiles()
            catalog = CiAssetCatalog()

            top = git.top_level(fx.root)
            self.assertEqual(fx.root.resolve(), top)
            self.assertIn("https://github.com/acme/demo.git", git.remote_urls(fx.root))

            (fx.root / "README.md").write_text("# dirty local edit\n", encoding="utf-8")
            dirty_before = (fx.root / "README.md").read_text(encoding="utf-8")
            origin_develop_sha = fx.rev_parse(fx.root, "origin/develop")

            checkout = git.prepare_feature_checkout(fx.root, "feature/issue-8-init", "origin/develop")
            self.assertNotEqual(fx.root.resolve(), checkout.resolve())
            self.assertEqual("feature/issue-8-init", git.current_branch(checkout))
            self.assertEqual(origin_develop_sha, fx.rev_parse(checkout, "HEAD"))
            self.assertEqual("main", git.current_branch(fx.root))

            assets = catalog.target_files()
            self.assertEqual(8, len(assets))
            self.assertIn(".github/workflows/claude-review.yml", assets)
            files.write_files(checkout, assets)
            for rel, content in assets.items():
                self.assertEqual(content, (checkout / rel).read_text(encoding="utf-8"))
            self.assertFalse((checkout / "Makefile").exists())
            self.assertFalse((checkout / "gitflow.toml").exists())
            self.assertFalse((checkout / ".githooks").exists())
            self.assertFalse((checkout / "scripts").exists())

            committed = git.stage_and_commit(
                checkout, sorted(assets), "feat(ci): initialize git flow workflows (#8)"
            )
            self.assertTrue(committed)
            self.assertEqual(
                "feat(ci): initialize git flow workflows (#8)",
                fx.git_at(checkout, "log", "-1", "--format=%s"),
            )
            committed_again = git.stage_and_commit(
                checkout, sorted(assets), "feat(ci): initialize git flow workflows (#8)"
            )
            self.assertFalse(committed_again)

            git.push_branch(checkout, "feature/issue-8-init")
            self.assertEqual(fx.rev_parse(checkout, "HEAD"), fx.bare_rev("refs/heads/feature/issue-8-init"))

            self.assertEqual("main", git.current_branch(fx.root))
            self.assertEqual(dirty_before, (fx.root / "README.md").read_text(encoding="utf-8"))

            git.remove_worktree(fx.root, fx.root)
            self.assertTrue(fx.root.exists())
            git.remove_worktree(fx.root, checkout)
            self.assertFalse(checkout.exists())

    def test_reuse_remote_branch_preserves_existing_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = RealGitFixture(Path(tmp))
            git = self.make_git_ops()
            files = LocalRepoFiles()
            catalog = CiAssetCatalog()

            first_wt = git.prepare_feature_checkout(fx.root, "feature/issue-9-init", "origin/develop")
            files.write_files(first_wt, catalog.target_files())
            git.stage_and_commit(
                first_wt, sorted(catalog.target_files()), "feat(ci): initialize git flow workflows (#9)"
            )
            git.push_branch(first_wt, "feature/issue-9-init")
            first_sha = fx.bare_rev("refs/heads/feature/issue-9-init")
            git.remove_worktree(fx.root, first_wt)
            fx.git_at(fx.root, "branch", "-D", "feature/issue-9-init")

            second_wt = git.prepare_feature_checkout(fx.root, "feature/issue-9-init", "origin/develop")
            self.assertEqual(first_sha, fx.rev_parse(second_wt, "HEAD"))
            extra = second_wt / ".github" / "workflows" / "extra-note.yml"
            extra.write_text("# extra\n", encoding="utf-8")
            fx.git_at(second_wt, "add", ".github/workflows/extra-note.yml")
            fx.git_at(second_wt, "commit", "-m", "chore(ci): add note (#9)")
            git.push_branch(second_wt, "feature/issue-9-init")
            self.assertEqual(fx.rev_parse(second_wt, "HEAD"), fx.bare_rev("refs/heads/feature/issue-9-init"))
            git.remove_worktree(fx.root, second_wt)

    def test_sync_local_develop_fast_forwards_ref_and_protects_dirty_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = RealGitFixture(Path(tmp))
            git = self.make_git_ops()
            fx.git_at(fx.root, "branch", "develop", "origin/develop")

            fx.advance_bare_develop("feat(ci): advance develop")
            git.fetch_origin(fx.root)
            note = git.sync_local_develop(fx.root, "develop")
            self.assertTrue(note)
            self.assertEqual(fx.rev_parse(fx.root, "origin/develop"), fx.rev_parse(fx.root, "refs/heads/develop"))
            self.assertEqual("main", git.current_branch(fx.root))

            fx.git_at(fx.root, "switch", "develop")
            fx.advance_bare_develop("feat(ci): another")
            (fx.root / "README.md").write_text("# dirty develop\n", encoding="utf-8")
            git.fetch_origin(fx.root)
            git.sync_local_develop(fx.root, "develop")
            self.assertEqual("# dirty develop\n", (fx.root / "README.md").read_text(encoding="utf-8"))

    def test_push_error_raises_port_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = RealGitFixture(Path(tmp))
            git = self.make_git_ops()
            bad_bare = Path(tmp) / "missing-dir" / "nope.git"
            fx.git_at(fx.root, "remote", "set-url", "--push", "origin", str(bad_bare))
            checkout = git.prepare_feature_checkout(fx.root, "feature/issue-11-init", "origin/develop")
            with self.assertRaises(BootstrapPortError):
                git.push_branch(checkout, "feature/issue-11-init")
            git.remove_worktree(fx.root, checkout)


if __name__ == "__main__":
    unittest.main()
