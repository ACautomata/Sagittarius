"""Ports (interfaces) owned by the gitflow business module."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from gitflow.model import CommitRecord


class GitFlowGateway(Protocol):
    """Read-only git queries used by Git Flow use cases (raises GitFlowError on failure)."""

    def current_branch(self, root: Path) -> str: ...

    def resolve_ref(self, root: Path, ref: str) -> str | None: ...

    def has_commit(self, root: Path, sha: str) -> bool: ...

    def merge_base(self, root: Path, ref_a: str, ref_b: str) -> str | None: ...

    def ahead_count(self, root: Path, rev_range: str) -> int: ...

    def commit_messages(self, root: Path, rev_range: str) -> list[CommitRecord]: ...

    def remote_urls(self, root: Path) -> list[str]: ...

    def local_branches(self, root: Path) -> list[str]: ...

    def top_level(self, start: Path) -> Path | None: ...
