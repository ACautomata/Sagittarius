from __future__ import annotations

import unittest
from pathlib import Path

from pythonlint.model import PythonRulesConfig
from pythonlint.use_case import LintWorkspace


class InMemoryWorkspace:
    def __init__(
        self,
        index_files: list[str] | None = None,
        worktree_scan: list[str] | None = None,
        staged_changes: list[str] | None = None,
        staged_blobs: dict[str, str] | None = None,
        worktree_files: dict[str, str] | None = None,
    ) -> None:
        self.index_files = index_files
        self.worktree_scan = worktree_scan or []
        self.staged_changes = staged_changes or []
        self.staged_blobs = staged_blobs or {}
        self.worktree_files = worktree_files or {}
        self.read_modes: list[bool] = []

    def tracked_paths(self, root: Path, staged: bool) -> list[str] | None:
        return self.index_files

    def scan_worktree(self, root: Path) -> list[str]:
        return list(self.worktree_scan)

    def staged_changed_paths(self, root: Path) -> list[str]:
        return list(self.staged_changes)

    def read_sources(self, root: Path, rel_paths: list[str], staged: bool) -> dict[str, str]:
        self.read_modes.append(staged)
        source_map = self.staged_blobs if staged else self.worktree_files
        return {p: source_map[p] for p in rel_paths if p in source_map}


class LintWorkspaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path("/virtual/repo")

    def test_full_workspace_checks_non_excluded_python_files(self) -> None:
        files = {
            "pkg/good.py": "class Good:\n    pass\n",
            "pkg/bad.py": "def bad():\n    pass\n",
            "vendor/skip.py": "def skip():\n    pass\n",
        }
        ws = InMemoryWorkspace(index_files=list(files), worktree_files=files)
        cfg = PythonRulesConfig.from_mapping({"exclude": ["vendor/*.py"]})
        report = LintWorkspace(cfg, ws).execute(self.root, [], False)
        self.assertEqual(1, report.exit_code)
        self.assertEqual(["pkg/bad.py"], sorted({v.path for v in report.violations}))
        self.assertEqual(2, report.checked_count)
        self.assertEqual([False], ws.read_modes)

    def test_explicit_files_normalize_absolute_and_dot_relative_paths(self) -> None:
        files = {
            "pkg/good.py": "class Good:\n    pass\n",
            "pkg/bad.py": "def bad():\n    pass\n",
            "other_dir/bad_dir.py": "class Ok:\n    pass\n",
        }
        ws = InMemoryWorkspace(index_files=list(files), worktree_files=files)
        use_case = LintWorkspace(PythonRulesConfig(), ws)
        target = str(self.root / "pkg" / "bad.py")
        report = use_case.execute(self.root, [target], False)
        self.assertEqual(1, report.exit_code)
        self.assertEqual({"pkg/bad.py"}, {v.path for v in report.violations})

        clean_report = use_case.execute(self.root, ["./pkg/good.py"], False)
        self.assertEqual(0, clean_report.exit_code)
        self.assertEqual(1, clean_report.checked_count)

    def test_staged_reads_index_blobs_for_sources_and_context(self) -> None:
        index_blobs = {
            "ports.py": "from typing import Protocol\nclass Repo(Protocol):\n    def get(self) -> int: ...\n",
            "adapters.py": "from ports import Repo\nclass SqlRepo(Repo):\n    def get(self) -> int:\n        return 1\n",
        }
        ws = InMemoryWorkspace(
            index_files=["ports.py", "adapters.py"],
            staged_changes=["adapters.py"],
            staged_blobs=index_blobs,
            worktree_files={"ports.py": "from typing import Protocol\n"},
        )
        report = LintWorkspace(PythonRulesConfig(), ws).execute(self.root, [], True)
        self.assertEqual(0, report.exit_code)
        self.assertEqual(1, report.checked_count)
        self.assertTrue(ws.read_modes)
        self.assertTrue(all(ws.read_modes))

    def test_staged_missing_blobs_fail_closed_with_exit_code_2(self) -> None:
        ws = InMemoryWorkspace(index_files=["a.py"], staged_changes=["a.py"], staged_blobs={})
        report = LintWorkspace(PythonRulesConfig(), ws).execute(self.root, [], True)
        self.assertEqual(2, report.exit_code)
        self.assertEqual(["a.py"], report.missing)
        self.assertEqual([], report.violations)

    def test_empty_selection_succeeds_without_reading_files(self) -> None:
        ws = InMemoryWorkspace(index_files=["a.py"], staged_changes=[], staged_blobs={})
        report = LintWorkspace(PythonRulesConfig(), ws).execute(self.root, [], True)
        self.assertEqual(0, report.exit_code)
        self.assertEqual(0, report.checked_count)
        self.assertEqual([], ws.read_modes)

    def test_worktree_scan_fallback_excludes_tool_directories(self) -> None:
        scan = [
            "pkg/ok.py",
            ".venv/lib/skip.py",
            ".github/workflows/ignored.py",
            "my_pkg/bad.py",
        ]
        ws = InMemoryWorkspace(index_files=None, worktree_scan=scan, worktree_files={"pkg/ok.py": "class Ok:\n    pass\n", "my_pkg/bad.py": "def bad():\n    pass\n"})
        report = LintWorkspace(PythonRulesConfig(), ws).execute(self.root, [], False)
        self.assertEqual(1, report.exit_code)
        codes_by_path: dict[str, set[str]] = {}
        for v in report.violations:
            codes_by_path.setdefault(v.path, set()).add(v.code)
        self.assertIn("PY101", codes_by_path["my_pkg/bad.py"])
        self.assertIn("PY501", codes_by_path["my_pkg/"])
        self.assertEqual(2, report.checked_count)


if __name__ == "__main__":
    unittest.main()
