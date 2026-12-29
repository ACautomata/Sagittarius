"""Filesystem implementation of the FileStore port."""

from __future__ import annotations

from pathlib import Path

from pythonlint.repository import FileStore


class LocalFileStore(FileStore):
    def read_worktree(self, root: Path, rel_paths: list[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        for rel in rel_paths:
            full = root / rel
            if not full.is_file():
                continue
            try:
                found[rel] = full.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        return found

    def scan_python(self, root: Path) -> list[str]:
        found: list[str] = []
        try:
            for path in root.rglob("*.py"):
                try:
                    found.append(path.relative_to(root).as_posix())
                except ValueError:
                    continue
        except OSError:
            return found
        return sorted(found)
