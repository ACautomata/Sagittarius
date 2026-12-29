"""Git adapter for GitPort using git subprocess argv lists and temporary worktrees."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from bootstrap.model import BootstrapPortError, PortErrorKind
from gitflow.model import GitFlowError
from gitflow.repository import GitFlowGateway
from pythonlint.repository import CommandResult, CommandRunner


class LocalInitGit:
    """Runs git write/fetch/worktree operations safely without touching user branch state."""

    def __init__(self, runner: CommandRunner, reader: GitFlowGateway) -> None:
        self.runner = runner
        self.reader = reader
        self.owned_worktrees: set[Path] = set()

    def top_level(self, start: Path) -> Path | None:
        return self.reader.top_level(start)

    def remote_urls(self, root: Path) -> list[str]:
        return self.reader.remote_urls(root)

    def current_branch(self, root: Path) -> str | None:
        try:
            return self.reader.current_branch(root)
        except GitFlowError:
            return None

    def local_branch_exists(self, root: Path, branch: str) -> bool:
        result = self.git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
        return result.returncode == 0

    def ref_file_exists(self, root: Path, ref: str, rel_path: str) -> bool:
        """Checks object existence inside a local ref tree via `git cat-file -e` (no network)."""
        if ref.startswith("-") or rel_path.startswith("-") or ":" in ref:
            return False
        if "\x00" in rel_path or ".." in Path(rel_path).parts:
            return False
        result = self.git(root, "cat-file", "-e", f"{ref}:{rel_path}")
        return result.returncode == 0

    def fetch_origin(self, root: Path) -> None:
        self._require_ok(self.git(root, "fetch", "origin"), "git fetch origin")

    def prepare_feature_checkout(self, root: Path, branch: str, base_remote_ref: str) -> Path:
        self.fetch_origin(root)
        existing_wt = self._worktree_for_branch(root, branch)
        if existing_wt is not None:
            dirty = self.git(existing_wt, "status", "--porcelain")
            if dirty.returncode == 0 and dirty.stdout.strip():
                raise BootstrapPortError(
                    "git worktree",
                    f"分支 {branch} 已在工作区 {existing_wt} 检出且有未提交改动；为保护用户改动 init 不会覆盖",
                )
            return existing_wt

        remote_ref = f"refs/remotes/origin/{branch}"
        local_exists = self.local_branch_exists(root, branch)
        remote_exists = self.git(root, "rev-parse", "--verify", "--quiet", remote_ref).returncode == 0

        tmp_dir = Path(tempfile.mkdtemp(prefix="sagittarius-init-feature-")).resolve()
        try:
            if local_exists:
                self._require_ok(
                    self.git(root, "worktree", "add", str(tmp_dir), branch), "git worktree add"
                )
                if remote_exists:
                    self.git(tmp_dir, "merge", "--ff-only", f"origin/{branch}")
            else:
                start_ref = f"origin/{branch}" if remote_exists else base_remote_ref
                self._require_ok(
                    self.git(root, "worktree", "add", "-b", branch, str(tmp_dir), start_ref),
                    "git worktree add",
                )
        except BootstrapPortError:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

        self.owned_worktrees.add(tmp_dir)
        return tmp_dir

    def prepare_develop_checkout(self, root: Path, develop_ref: str) -> Path:
        tmp_dir = Path(tempfile.mkdtemp(prefix="sagittarius-init-develop-")).resolve()
        result = self.git(root, "worktree", "add", "--detach", str(tmp_dir), develop_ref)
        if result.returncode != 0:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise self._port_error("git worktree add develop", result)
        self.owned_worktrees.add(tmp_dir)
        return tmp_dir

    def remove_worktree(self, root: Path, checkout: Path) -> None:
        resolved = checkout.resolve()
        if resolved not in self.owned_worktrees:
            return
        self.git(root, "worktree", "remove", "--force", str(resolved))
        if resolved.exists():
            shutil.rmtree(resolved, ignore_errors=True)
            self.git(root, "worktree", "prune")
        self.owned_worktrees.discard(resolved)

    def stage_and_commit(self, checkout: Path, rel_paths: Sequence[str], message: str) -> bool:
        if not rel_paths:
            return False
        self._require_ok(
            self.git(checkout, "add", "--", *rel_paths), "git add assets"
        )
        diff = self.git(checkout, "diff", "--cached", "--quiet", "--")
        if diff.returncode == 0:
            return False
        if diff.returncode != 1:
            raise self._port_error("git diff --cached --quiet", diff)
        self._require_ok(
            self.git(checkout, "-c", "commit.gpgsign=false", "commit", "-m", message),
            "git commit",
        )
        return True

    def push_branch(self, checkout: Path, branch: str, remote: str = "origin") -> None:
        self._require_ok(
            self.git(checkout, "push", "-u", remote, branch), f"git push {remote} {branch}"
        )

    def sync_local_develop(self, root: Path, develop_branch: str) -> str:
        local_ref = f"refs/heads/{develop_branch}"
        origin_ref = f"refs/remotes/origin/{develop_branch}"
        rev = self.git(root, "rev-parse", "--verify", "--quiet", f"{origin_ref}^{{commit}}")
        if rev.returncode != 0 or not rev.stdout.strip():
            raise BootstrapPortError("sync local develop", f"{origin_ref} 不存在或不可解析")
        sha = rev.stdout.decode("utf-8", errors="replace").strip()
        if not self.local_branch_exists(root, develop_branch):
            self._require_ok(self.git(root, "update-ref", local_ref, sha), "git update-ref develop")
            return "已创建本地 develop 分支引用指向 origin/develop"

        wt = self._worktree_for_branch(root, develop_branch)
        if wt is None:
            ancestor = self.git(root, "merge-base", "--is-ancestor", local_ref, sha)
            if ancestor.returncode == 0:
                self._require_ok(
                    self.git(root, "branch", "-f", develop_branch, sha), "git branch -f develop"
                )
                return "本地 develop 引用已快进到 origin/develop"
            return "本地 develop 与 origin/develop 分叉，已保留本地引用未强改"

        status = self.git(wt, "status", "--porcelain")
        if status.returncode == 0 and not status.stdout.strip():
            merge = self.git(wt, "merge", "--ff-only", f"origin/{develop_branch}")
            if merge.returncode == 0:
                return "已检出 develop 的工作区已 fast-forward 到 origin/develop"
        return "本地 develop 正被工作区检出且存在改动，未触碰该工作区文件"

    def git(self, cwd: Path, *args: str) -> CommandResult:
        return self.runner.run(["git", *args], cwd=cwd)

    def _worktree_for_branch(self, root: Path, branch: str) -> Path | None:
        result = self.git(root, "worktree", "list", "--porcelain")
        if result.returncode != 0:
            return None
        target = f"refs/heads/{branch}"
        current_path: Path | None = None
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            if line.startswith("worktree "):
                current_path = Path(line.removeprefix("worktree ")).resolve()
            elif line.startswith("branch ") and line.removeprefix("branch ") == target:
                return current_path
        return None

    def _require_ok(self, result: CommandResult, operation: str) -> str:
        if result.returncode != 0:
            raise self._port_error(operation, result)
        return result.stdout.decode("utf-8", errors="replace").strip()

    def _port_error(self, operation: str, result: CommandResult) -> BootstrapPortError:
        detail = (
            result.stderr.decode("utf-8", errors="replace").strip()
            or result.stdout.decode("utf-8", errors="replace").strip()
        )
        status_match = re.search(r"\bHTTP\s+(\d{3})\b", detail, re.IGNORECASE)
        status_code = int(status_match.group(1)) if status_match else None
        kind = PortErrorKind.from_status(status_code)
        if kind == PortErrorKind.OTHER and "permission denied" in detail.lower():
            kind = PortErrorKind.PERMISSION_DENIED
        return BootstrapPortError(
            operation, detail or f"exit code {result.returncode}", status_code, kind=kind
        )
