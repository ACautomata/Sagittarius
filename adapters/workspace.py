"""Git-backed implementation of the WorkspaceGateway port."""

from __future__ import annotations

from pathlib import Path

from pythonlint.repository import CommandRunner, FileStore, WorkspaceGateway


class GitWorkspace(WorkspaceGateway):
    def __init__(self, runner: CommandRunner, files: FileStore) -> None:
        self.runner = runner
        self.files = files

    def git_stdout(self, root: Path, *args: str) -> str | None:
        result = self.runner.run(["git", *args], cwd=root)
        if result.returncode != 0:
            return None
        return result.stdout.decode("utf-8", errors="surrogateescape")

    def resolve_root(self, start: Path) -> Path:
        result = self.runner.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            cwd=start,
        )
        if result.returncode == 0 and result.stdout.strip():
            return Path(result.stdout.decode("utf-8", errors="surrogateescape").strip()).resolve()
        return start.resolve()

    def tracked_paths(self, root: Path, staged: bool) -> list[str] | None:
        args = ("ls-files", "--cached", "-z", "--", "*.py") if staged else (
            "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*.py"
        )
        raw = self.git_stdout(root, *args)
        if raw is None:
            return None
        return sorted({entry for entry in raw.split("\0") if entry})

    def scan_worktree(self, root: Path) -> list[str]:
        return self.files.scan_python(root)

    def staged_changed_paths(self, root: Path) -> list[str]:
        raw = self.git_stdout(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", "--", "*.py")
        if raw is None:
            return []
        return sorted({entry for entry in raw.split("\0") if entry})

    def unstaged_changed_paths(self, root: Path) -> list[str]:
        raw = self.git_stdout(root, "diff", "--name-only", "--diff-filter=ACMR", "-z", "--", "*.py")
        if raw is None:
            return []
        return sorted({entry for entry in raw.split("\0") if entry})

    def pathspec_tracked_paths(
        self, root: Path, directory: Path, pathspecs: list[str]
    ) -> list[str]:
        del root
        if not pathspecs:
            return []
        raw = self.git_stdout(
            directory,
            "ls-files",
            "-z",
            "--cached",
            "--full-name",
            "--",
            *pathspecs,
        )
        if raw is None:
            return []
        return sorted(
            {entry for entry in raw.split("\0") if entry and entry.endswith(".py")}
        )

    def read_sources(self, root: Path, rel_paths: list[str], staged: bool) -> dict[str, str]:
        if not rel_paths:
            return {}
        if staged:
            return self.read_index_blobs(root, rel_paths)
        return self.files.read_worktree(root, rel_paths)

    def read_index_blobs(self, root: Path, rel_paths: list[str]) -> dict[str, str]:
        ls_result = self.runner.run(["git", "ls-files", "--stage", "-z"], cwd=root)
        if ls_result.returncode != 0:
            return {}
        wanted = set(rel_paths)
        oid_by_path: dict[str, str] = {}
        for raw_entry in ls_result.stdout.split(b"\0"):
            if not raw_entry or b"\t" not in raw_entry:
                continue
            raw_meta, raw_path = raw_entry.split(b"\t", 1)
            path = raw_path.decode("utf-8", errors="surrogateescape")
            if path not in wanted:
                continue
            fields = raw_meta.decode("ascii", errors="replace").split()
            if len(fields) != 3 or fields[2] != "0":
                continue
            oid_by_path[path] = fields[1]
        ordered = [p for p in rel_paths if p in oid_by_path]
        if not ordered:
            return {}
        oids = [oid_by_path[p] for p in ordered]
        payload = "".join(f"{oid}\n" for oid in oids).encode("ascii")
        batch = self.runner.run(["git", "cat-file", "--batch"], cwd=root, input_bytes=payload)
        if batch.returncode != 0:
            return {}
        out: dict[str, str] = {}
        data = batch.stdout
        pos = 0
        for rel, oid in zip(ordered, oids):
            nl = data.find(b"\n", pos)
            if nl == -1:
                return {}
            parts = data[pos:nl].split()
            pos = nl + 1
            if len(parts) != 3 or parts[0].decode("ascii", errors="replace") != oid or parts[1] != b"blob":
                return {}
            try:
                size = int(parts[2])
            except ValueError:
                return {}
            content = data[pos:pos + size]
            if len(content) != size:
                return {}
            pos += size + 1
            try:
                out[rel] = content.decode("utf-8")
            except UnicodeDecodeError:
                continue
        return out
