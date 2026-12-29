"""Ports (interfaces) owned by the pythonlint business module."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class CommandRunner(Protocol):
    """Executes an external command in a working directory."""

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult: ...


class FileStore(Protocol):
    """Reads working-tree Python sources."""

    def read_worktree(self, root: Path, rel_paths: list[str]) -> dict[str, str]: ...

    def scan_python(self, root: Path) -> list[str]: ...


class WorkspaceGateway(Protocol):
    """Reads target repository paths and file contents (worktree or git index)."""

    def tracked_paths(self, root: Path, staged: bool) -> list[str] | None: ...

    def scan_worktree(self, root: Path) -> list[str]: ...

    def staged_changed_paths(self, root: Path) -> list[str]: ...

    def unstaged_changed_paths(self, root: Path) -> list[str]: ...

    def pathspec_tracked_paths(
        self, root: Path, directory: Path, pathspecs: list[str]
    ) -> list[str]: ...

    def read_sources(self, root: Path, rel_paths: list[str], staged: bool) -> dict[str, str]: ...
