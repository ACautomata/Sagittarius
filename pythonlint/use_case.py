"""Use-case orchestration for Python OOP lint over a target workspace."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from pythonlint.model import LintReport, PythonRules, PythonRulesConfig
from pythonlint.repository import WorkspaceGateway


class LintWorkspace:
    def __init__(self, config: PythonRulesConfig, workspace: WorkspaceGateway) -> None:
        self.config = config
        self.workspace = workspace

    def relative_path(self, root: Path, raw: str) -> str:
        candidate = Path(raw)
        if candidate.is_absolute():
            try:
                return candidate.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                return candidate.as_posix()
        return candidate.as_posix().removeprefix("./")

    def tracked_candidates(self, root: Path, staged: bool) -> list[str]:
        listed = self.workspace.tracked_paths(root, staged)
        if listed is None:
            listed = [
                p
                for p in self.workspace.scan_worktree(root)
                if not self.config.is_excluded_dir(Path(p).parent.as_posix())
            ]
        return sorted({p for p in listed if not self.config.is_excluded(p)})

    def selected_paths(self, root: Path, paths: list[str], staged: bool) -> list[str]:
        if paths:
            candidates = [self.relative_path(root, p) for p in paths]
        elif staged:
            candidates = self.workspace.staged_changed_paths(root)
        else:
            candidates = self.tracked_candidates(root, False)
        return sorted({p for p in candidates if not self.config.is_excluded(p)})

    def execute(self, root: Path, paths: list[str], staged: bool) -> LintReport:
        rel_paths = self.selected_paths(root, paths, staged)
        if not rel_paths:
            return LintReport(exit_code=0, checked_count=0, staged=staged)

        sources = self.workspace.read_sources(root, rel_paths, staged)
        missing = [rel for rel in rel_paths if rel not in sources]
        if missing:
            return LintReport(exit_code=2, missing=missing, staged=staged)

        others = [rel for rel in self.tracked_candidates(root, staged) if rel not in sources]
        context_sources = self.workspace.read_sources(root, others, staged) if others else {}
        context = {**context_sources, **sources}
        violations = PythonRules(self.config).check_sources(sources, context, list(sources))
        exit_code = 1 if violations else 0
        return LintReport(
            exit_code=exit_code,
            violations=violations,
            checked_count=len(sources),
            staged=staged,
        )

    def execute_sources(
        self, root: Path, sources: Mapping[str, str], *, staged: bool = False
    ) -> LintReport:
        rel_sources = {self.relative_path(root, key): value for key, value in sources.items()}
        clean_sources = {
            rel: value for rel, value in rel_sources.items() if not self.config.is_excluded(rel)
        }
        if not clean_sources:
            return LintReport(exit_code=0, checked_count=0, staged=staged)
        others = [rel for rel in self.tracked_candidates(root, staged) if rel not in clean_sources]
        context_sources = self.workspace.read_sources(root, others, staged) if others else {}
        context = {**context_sources, **clean_sources}
        violations = PythonRules(self.config).check_sources(
            clean_sources, context, list(clean_sources)
        )
        exit_code = 1 if violations else 0
        return LintReport(
            exit_code=exit_code,
            violations=violations,
            checked_count=len(clean_sources),
            staged=staged,
        )
