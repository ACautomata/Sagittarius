"""Local git adapter for ReviewGitPort and controlled ReviewPublishGitPort."""

from __future__ import annotations

from collections.abc import Sequence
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

    def dirty_paths(self, root: Path) -> tuple[str, ...]:
        paths: list[str] = []
        for entry in self.dirty_entries(root):
            if len(entry) < 4:
                continue
            raw = entry[3:]
            if " -> " in raw:
                raw = raw.rsplit(" -> ", 1)[1]
            cleaned = raw.strip().strip('"')
            if cleaned and cleaned not in paths:
                paths.append(cleaned)
        return tuple(paths)

    def is_dir(self, path: Path) -> bool:
        return path.is_dir()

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

    def staged_files(self, root: Path) -> tuple[str, ...]:
        result = self.runner.run(
            ["git", "--no-optional-locks", "diff", "--cached", "--name-only", "-z"], cwd=root
        )
        if result.returncode != 0:
            raise ReviewPortError("git diff --cached", "无法读取已暂存文件列表")
        return tuple(
            item for item in result.stdout.decode("utf-8", errors="surrogateescape").split("\0") if item
        )

    def has_staged_changes(self, root: Path) -> bool:
        result = self.runner.run(
            ["git", "--no-optional-locks", "diff", "--cached", "--quiet", "--exit-code"], cwd=root
        )
        if result.returncode == 0:
            return False
        if result.returncode == 1:
            return True
        raise ReviewPortError("git diff --cached", "无法核对暂存区相对 HEAD 是否有改动")

    def paths_clean(self, root: Path, files: Sequence[str]) -> bool:
        if not files:
            return True
        result = self.runner.run(
            ["git", "--no-optional-locks", "status", "--porcelain", "--", *[str(f) for f in files]],
            cwd=root,
        )
        if result.returncode != 0:
            raise ReviewPortError("git status --porcelain", "无法核对显式修复文件状态")
        return not result.stdout.strip()

    def path_allowed(self, root: Path, rel_path: str) -> bool:
        root_resolved = root.resolve()
        candidate = (root_resolved / rel_path).resolve()
        try:
            rel_inside = candidate.relative_to(root_resolved)
        except ValueError:
            return False
        if str(rel_inside) in ("", "."):
            return False
        if candidate.is_file():
            return True
        result = self.runner.run(
            ["git", "ls-files", "--error-unmatch", "-z", "--", rel_path], cwd=root
        )
        return result.returncode == 0 and bool(result.stdout.strip(b"\0"))

    def stage_files(self, root: Path, files: Sequence[str]) -> None:
        if not files:
            raise ReviewPortError("git add", "显式修复文件列表为空，拒绝执行 git add")
        result = self.runner.run(["git", "add", "--", *[str(f) for f in files]], cwd=root)
        if result.returncode != 0:
            raise ReviewPortError("git add", result.stderr.decode("utf-8", errors="replace")[:400])

    def commit(self, root: Path, message: str) -> str:
        result = self.runner.run(["git", "commit", "-m", message], cwd=root)
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace").strip()[:400]
            out = result.stdout.decode("utf-8", errors="replace").strip()[:400]
            raise ReviewPortError("git commit", err or out or "git commit 非零退出")
        sha = self.head_sha(root)
        if not sha:
            raise ReviewPortError("git rev-parse HEAD", "提交后无法解析本地 HEAD")
        return sha

    def push(self, root: Path, remote: str, refspec: str) -> None:
        if not refspec.startswith("HEAD:refs/heads/") or refspec.count(":") != 1:
            raise ReviewPortError("git push", f"拒绝非受控 refspec: {refspec!r}")
        result = self.runner.run(["git", "push", remote, refspec], cwd=root)
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace").strip()[:500]
            raise ReviewPortError("git push", err or f"git push 非零退出 {result.returncode}")
