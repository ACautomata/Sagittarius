"""Read-only local git adapter for ReviewGitPort."""

from __future__ import annotations

from pathlib import Path

from pythonlint.repository import CommandRunner
from review.model import ReviewPortError


class LocalReviewGit:
    """Runs strictly read-only local git commands with optional locks disabled."""

    def __init__(self, runner: CommandRunner) -> None:
        self.runner = runner

    def top_level(self, start: Path) -> Path | None:
        result = self.runner.run(
            ["git", "--no-optional-locks", "rev-parse", "--show-toplevel"], cwd=start
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        raw = result.stdout.decode("utf-8", errors="surrogateescape").strip()
        return Path(raw).resolve()

    def current_branch(self, root: Path) -> str | None:
        result = self.runner.run(
            ["git", "--no-optional-locks", "symbolic-ref", "--short", "-q", "HEAD"], cwd=root
        )
        if result.returncode != 0:
            return None
        text = result.stdout.decode("utf-8", errors="replace").strip()
        return text or None

    def head_sha(self, root: Path) -> str | None:
        result = self.runner.run(
            ["git", "--no-optional-locks", "rev-parse", "--verify", "HEAD"], cwd=root
        )
        if result.returncode != 0:
            return None
        text = result.stdout.decode("utf-8", errors="replace").strip()
        return text or None

    def dirty_entries(self, root: Path) -> list[str]:
        result = self.runner.run(
            ["git", "--no-optional-locks", "status", "--porcelain"], cwd=root
        )
        if result.returncode != 0:
            raise ReviewPortError("git status --porcelain", "failed to read worktree status")
        text = result.stdout.decode("utf-8", errors="replace")
        return [line for line in text.splitlines() if line.strip()]

    def remote_urls(self, root: Path) -> list[str]:
        result = self.runner.run(
            ["git", "--no-optional-locks", "config", "--get-regexp", r"^remote\..*\.url$"], cwd=root
        )
        if result.returncode != 0:
            return []
        urls: list[str] = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            _, sep, url = line.partition(" ")
            cleaned = url.strip() if sep else ""
            if cleaned and cleaned not in urls:
                urls.append(cleaned)
        return urls

    def branch_remote(self, root: Path, branch: str) -> str | None:
        return self._git_config_value(root, f"branch.{branch}.remote")

    def branch_merge_ref(self, root: Path, branch: str) -> str | None:
        return self._git_config_value(root, f"branch.{branch}.merge")

    def remote_tracking_sha(self, root: Path, remote_branch: str) -> str | None:
        result = self.runner.run(
            [
                "git",
                "--no-optional-locks",
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/remotes/origin/{remote_branch}",
            ],
            cwd=root,
        )
        if result.returncode != 0:
            return None
        text = result.stdout.decode("utf-8", errors="replace").strip()
        return text or None

    def _git_config_value(self, root: Path, key: str) -> str | None:
        result = self.runner.run(["git", "--no-optional-locks", "config", "--get", key], cwd=root)
        if result.returncode != 0:
            return None
        text = result.stdout.decode("utf-8", errors="replace").strip()
        return text or None
