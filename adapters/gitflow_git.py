"""Git implementation of the GitFlowGateway port via the CommandRunner port."""

from __future__ import annotations

from pathlib import Path

from gitflow.model import CommitRecord, GitFlowError
from pythonlint.repository import CommandResult, CommandRunner


class LocalGitFlowGateway:
    """Runs read-only git commands in target repository roots/worktrees."""

    def __init__(self, runner: CommandRunner) -> None:
        self.runner = runner

    def git(self, root: Path, *args: str) -> CommandResult:
        return self.runner.run(["git", *args], cwd=root)

    def current_branch(self, root: Path) -> str:
        result = self.git(root, "symbolic-ref", "--short", "HEAD")
        name = result.stdout.decode("utf-8", errors="replace").strip()
        if result.returncode != 0 or not name:
            raise GitFlowError("HEAD is detached or not a git repository; pass an explicit branch name")
        return name

    def resolve_ref(self, root: Path, ref: str) -> str | None:
        if not ref or ref.startswith("-"):
            return None
        for candidate in (ref, f"origin/{ref}"):
            result = self.git(root, "rev-parse", "--verify", "--quiet", candidate)
            if result.returncode == 0 and result.stdout.strip():
                return candidate
        return None

    def has_commit(self, root: Path, sha: str) -> bool:
        if not sha or sha.startswith("-"):
            return False
        result = self.git(root, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
        return result.returncode == 0 and bool(result.stdout.strip())

    def merge_base(self, root: Path, ref_a: str, ref_b: str) -> str | None:
        if ref_a.startswith("-") or ref_b.startswith("-"):
            return None
        result = self.git(root, "merge-base", ref_a, ref_b)
        if result.returncode != 0:
            return None
        value = result.stdout.decode("utf-8", errors="replace").strip()
        return value or None

    def ahead_count(self, root: Path, rev_range: str) -> int:
        if rev_range.startswith("-"):
            raise GitFlowError(f"invalid revision range {rev_range!r}")
        result = self.git(root, "rev-list", "--count", rev_range)
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise GitFlowError(f'git rev-list --count {rev_range} failed: {detail}')
        text = result.stdout.decode("utf-8", errors="replace").strip()
        try:
            return int(text)
        except ValueError as exc:
            raise GitFlowError(f"unexpected rev-list count output: {text!r}") from exc

    def commit_messages(self, root: Path, rev_range: str) -> list[CommitRecord]:
        if rev_range.startswith("-"):
            raise GitFlowError(f"invalid revision range {rev_range!r}")
        result = self.git(root, "log", "--format=%x1e%H%x00%B", rev_range)
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise GitFlowError(f'cannot read commit range "{rev_range}": {detail}')
        output = result.stdout.decode("utf-8", errors="replace")
        records: list[CommitRecord] = []
        for chunk in output.split("\x1e"):
            chunk = chunk.strip("\n")
            if not chunk.strip():
                continue
            sha, sep, message = chunk.partition("\x00")
            if not sep:
                continue
            records.append(CommitRecord(sha=sha.strip(), message=message))
        return records

    def remote_urls(self, root: Path) -> list[str]:
        result = self.git(root, "config", "--get-regexp", r"^remote\..*\.url$")
        if result.returncode != 0:
            return []
        urls: list[str] = []
        text = result.stdout.decode("utf-8", errors="replace")
        for line in text.splitlines():
            _, sep, url = line.partition(" ")
            cleaned = url.strip() if sep else ""
            if cleaned and cleaned not in urls:
                urls.append(cleaned)
        return urls

    def local_branches(self, root: Path) -> list[str]:
        result = self.git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise GitFlowError(f"cannot list local branches for push --all precheck: {detail}")
        text = result.stdout.decode("utf-8", errors="replace")
        return sorted({line.strip() for line in text.splitlines() if line.strip()})

    def top_level(self, start: Path) -> Path | None:
        result = self.runner.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            cwd=start,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        raw = result.stdout.decode("utf-8", errors="surrogateescape").strip()
        return Path(raw).resolve()
