"""Filesystem adapter for RepoFiles port (writes inside target checkout only)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from bootstrap.model import BootstrapPortError


class LocalRepoFiles:
    """Writes asset text files and checks file presence inside a given root."""

    def __init__(self, encoding: str = "utf-8") -> None:
        self.encoding = encoding

    def write_files(self, checkout: Path, files: Mapping[str, str]) -> None:
        base = checkout.resolve()
        for rel, content in files.items():
            rel_path = Path(rel)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                raise BootstrapPortError("write files", f"unsafe relative path: {rel!r}")
            target = (base / rel_path).resolve()
            if base not in target.parents:
                raise BootstrapPortError("write files", f"path escapes checkout: {rel!r}")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding=self.encoding)
            except OSError as exc:
                raise BootstrapPortError("write files", f"{rel}: {exc}") from exc

    def exists(self, root: Path, rel_path: str) -> bool:
        try:
            return (root / rel_path).is_file()
        except OSError:
            return False

    def read_text(self, root: Path, rel_path: str) -> str | None:
        rel = Path(rel_path)
        if rel.is_absolute() or ".." in rel.parts:
            return None
        base = root.resolve()
        target = (base / rel).resolve()
        if target == base or base not in target.parents:
            return None
        try:
            if not target.is_file():
                return None
            return target.read_text(encoding=self.encoding)
        except (OSError, UnicodeDecodeError):
            return None
