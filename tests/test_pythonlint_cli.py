from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from adapters.cli import main
from adapters.config import BUNDLED_CONFIG_PATH, PythonRulesLoader

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
ENTRY_SCRIPT = PLUGIN_ROOT / "cli.py"


class PythonLintCliTest(unittest.TestCase):
    def run_git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test User",
                *args,
            ],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )

    def commit_all(self, root: Path, message: str = "init") -> None:
        self.run_git(root, "add", ".")
        self.run_git(root, "commit", "-qm", message)

    def init_repo(self, root: Path) -> None:
        self.run_git(root, "init", "-q", "-b", "main")

    def invoke(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_worktree_full_scan_and_output_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root)
            (root / "clean.py").write_text("class Clean:\n    pass\n", encoding="utf-8")
            (root / "pkg").mkdir()
            (root / "pkg" / "bad.py").write_text("def bad():\n    pass\n", encoding="utf-8")
            (root / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
            (root / "ignored.py").write_text("def ignored():\n    pass\n", encoding="utf-8")

            rc, out, err = self.invoke(["pythonlint", "--root", str(root)])
            self.assertEqual(1, rc)
            self.assertEqual("", out)
            self.assertIn("ERROR: pkg/bad.py:1: PY101", err)
            self.assertNotIn("ignored.py", err)

            rc_clean, out_clean, err_clean = self.invoke(["pythonlint", "--root", str(root), "clean.py"])
            self.assertEqual(0, rc_clean)
            self.assertIn("python-rules lint: OK (1 Python files)", out_clean)
            self.assertEqual("", err_clean)

    def test_cwd_git_toplevel_resolution_and_explicit_root_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            self.init_repo(repo)
            (repo / "bad.py").write_text("def bad():\n    pass\n", encoding="utf-8")
            subdir = repo / "nested" / "deep"
            subdir.mkdir(parents=True)

            with mock.patch("os.getcwd", return_value=str(subdir)):
                rc, _, err = self.invoke(["pythonlint"])
            self.assertEqual(1, rc)
            self.assertIn("bad.py:1: PY101", err)
            self.assertNotIn("nested/deep/bad.py", err)

            plain_dir = base / "plain"
            plain_dir.mkdir()
            (plain_dir / "clean.py").write_text("class Clean:\n    pass\n", encoding="utf-8")
            (plain_dir / "sub").mkdir()
            rc_plain, out_plain, _ = self.invoke(["pythonlint", "--root", str(plain_dir)])
            self.assertEqual(0, rc_plain)
            self.assertIn("OK (1 Python files)", out_plain)

    def test_staged_reads_index_blobs_not_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root)
            (root / "clean.py").write_text("class Clean:\n    pass\n", encoding="utf-8")
            self.run_git(root, "add", "clean.py")
            (root / "clean.py").write_text("def dirty():\n    pass\n", encoding="utf-8")
            rc, out, _ = self.invoke(["pythonlint", "--root", str(root), "--staged"])
            self.assertEqual(0, rc)
            self.assertIn("OK (1 staged files)", out)

            (root / "a.py").write_text("def bad():\n    pass\n", encoding="utf-8")
            self.run_git(root, "add", "a.py")
            (root / "a.py").write_text("class CleanTwo:\n    pass\n", encoding="utf-8")
            rc_mixed, _, err = self.invoke(["pythonlint", "--root", str(root), "--staged"])
            self.assertEqual(1, rc_mixed)
            self.assertIn("a.py:1: PY101", err)
            self.assertNotIn("clean.py", err)
            rc_worktree, _, _ = self.invoke(["pythonlint", "--root", str(root)])
            self.assertEqual(1, rc_worktree)

    def test_staged_py501_only_checks_staged_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root)
            legacy = root / "legacy_pkg"
            legacy.mkdir()
            (legacy / "old.py").write_text("class Old:\n    pass\n", encoding="utf-8")
            (root / "clean.py").write_text("class Clean:\n    pass\n", encoding="utf-8")
            self.commit_all(root)

            (root / "clean.py").write_text("class CleanTwo:\n    pass\n", encoding="utf-8")
            self.run_git(root, "add", "clean.py")
            rc_clean, _, _ = self.invoke(["pythonlint", "--root", str(root), "--staged"])
            self.assertEqual(0, rc_clean)

            (legacy / "staged.py").write_text("class Staged:\n    pass\n", encoding="utf-8")
            self.run_git(root, "add", "legacy_pkg/staged.py")
            rc_bad, _, err = self.invoke(["pythonlint", "--root", str(root), "--staged"])
            self.assertEqual(1, rc_bad)
            self.assertIn("PY501", err)

    def test_staged_context_uses_index_blobs_for_cross_file_interfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root)
            (root / "ports.py").write_text(
                "from typing import Protocol\nclass Repo(Protocol):\n    def get(self) -> int: ...\n",
                encoding="utf-8",
            )
            self.run_git(root, "add", "ports.py")
            self.run_git(root, "commit", "-qm", "ports")
            (root / "ports.py").write_text("from typing import Protocol\n", encoding="utf-8")
            (root / "adapters.py").write_text(
                "from ports import Repo\nclass SqlRepo(Repo):\n    def get(self) -> int:\n        return 1\n",
                encoding="utf-8",
            )
            self.run_git(root, "add", "adapters.py")
            rc, _, err = self.invoke(["pythonlint", "--root", str(root), "--staged"])
            self.assertEqual(0, rc, err)

    def test_staged_handles_newline_filename_without_worktree_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root)
            tricky = root / "we\nird.py"
            tricky.write_text("def bad():\n    pass\n", encoding="utf-8")
            self.run_git(root, "add", "--", "we\nird.py")
            tricky.write_text("class Clean:\n    pass\n", encoding="utf-8")
            rc, _, _ = self.invoke(["pythonlint", "--root", str(root), "--staged", "we\nird.py"])
            self.assertEqual(1, rc)

    def test_target_repository_custom_rules_config_is_never_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root)
            (root / "python-rules.toml").write_text(
                '[checks]\nmax_instance_attributes = 999\nallowed_bases = ["*"]\nexclude = ["*.py"]\n',
                encoding="utf-8",
            )
            (root / "bad.py").write_text("def bad():\n    pass\n", encoding="utf-8")
            rc, _, err = self.invoke(["pythonlint", "--root", str(root)])
            self.assertEqual(1, rc)
            self.assertIn("bad.py:1: PY101", err)

    def test_subprocess_entry_script_with_explicit_files_and_staged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.init_repo(root)
            (root / "one.py").write_text("def bad_one():\n    pass\n", encoding="utf-8")
            (root / "two.py").write_text("def bad_two():\n    pass\n", encoding="utf-8")
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)

            proc = subprocess.run(
                [sys.executable, str(ENTRY_SCRIPT), "pythonlint", "--root", str(root), "two.py"],
                cwd=tmp,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(1, proc.returncode)
            self.assertIn("two.py:1: PY101", proc.stderr)
            self.assertNotIn("one.py", proc.stderr)

            clean = subprocess.run(
                [sys.executable, str(ENTRY_SCRIPT), "pythonlint", "--root", str(root), "--staged"],
                cwd=tmp,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(0, clean.returncode)

    def test_bundled_config_loader_validation(self) -> None:
        loader = PythonRulesLoader()
        cfg = loader.load()
        self.assertEqual(10, cfg.max_instance_attributes)
        self.assertFalse(hasattr(cfg, "allowed_bases"))
        bundled_text = BUNDLED_CONFIG_PATH.read_text(encoding="utf-8")
        bundled_checks = tomllib.loads(bundled_text)["checks"]
        self.assertNotIn("allowed_bases", bundled_checks)
        self.assertNotIn("exempt_attribute_bases", bundled_checks)
        self.assertNotIn("pydantic", bundled_text)
        self.assertTrue(BUNDLED_CONFIG_PATH.is_file())
        self.assertEqual(PLUGIN_ROOT / "config" / "python-rules.toml", BUNDLED_CONFIG_PATH)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                loader.load(base / "missing.toml")
            invalid = base / "invalid.toml"
            invalid.write_text("[checks\nbroken", encoding="utf-8")
            with self.assertRaises(tomllib.TOMLDecodeError):
                loader.load(invalid)
            wrong_type = base / "wrong.toml"
            wrong_type.write_text('[checks]\nmax_instance_attributes = "many"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                loader.load(wrong_type)
            legacy = base / "legacy.toml"
            legacy.write_text(
                '[checks]\nallowed_bases = ["legacy.Base"]\n'
                'exempt_attribute_bases = ["pydantic.BaseModel"]\n',
                encoding="utf-8",
            )
            legacy_cfg = loader.load(legacy)
            self.assertEqual(10, legacy_cfg.max_instance_attributes)
            self.assertFalse(hasattr(legacy_cfg, "allowed_bases"))
            self.assertFalse(hasattr(legacy_cfg, "exempt_attribute_bases"))


if __name__ == "__main__":
    unittest.main()
