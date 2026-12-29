from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MAKEFILE_PATH = PLUGIN_ROOT / "Makefile"
GITFLOW_SELFCHECK_TARGET = "gitflow-selfcheck"


class MakefileSelfCheckTest(unittest.TestCase):
    def isolated_env(self, tmp: Path) -> dict[str, str]:
        env = dict(os.environ)
        env["HOME"] = str(tmp / "home")
        env["CLAUDE_CONFIG_DIR"] = str(tmp / "cfg")
        env["CLAUDE_PLUGIN_DATA"] = str(tmp / "data")
        for var in ("HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_PLUGIN_DATA"):
            Path(env[var]).mkdir(parents=True, exist_ok=True)
        env["GIT_CONFIG_GLOBAL"] = str(tmp / "gitconfig")
        return env

    def test_check_target_covers_four_blocks_via_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                ["make", "-n", "check"],
                cwd=str(PLUGIN_ROOT),
                env=self.isolated_env(Path(tmp)),
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(0, proc.returncode, proc.stderr)
        dry_run = proc.stdout
        self.assertIn("cli.py pythonlint", dry_run)
        self.assertIn("cli.py gitflow", dry_run)
        self.assertIn("unittest discover", dry_run)
        self.assertIn("plugin validate . --strict", dry_run)
        self.assertIn("plugin validate .claude-plugin/plugin.json --strict", dry_run)

        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        check_deps = next(
            line.split(":", 1)[1].split("##", 1)[0].split()
            for line in makefile.splitlines()
            if line.startswith("check:")
        )
        self.assertIn("lint", check_deps)
        self.assertIn("test", check_deps)
        self.assertIn(GITFLOW_SELFCHECK_TARGET, check_deps)

    def test_task_recipes_delegate_to_code_without_inline_shell_logic(self) -> None:
        makefile = MAKEFILE_PATH.read_text(encoding="utf-8")
        current_target = ""
        checked_recipes = 0
        for line in makefile.splitlines():
            if line and not line.startswith(("\t", " ", "#")) and ":" in line:
                current_target = line.split(":", 1)[0].strip()
                continue
            if line.startswith("\t") and current_target != "help" and line.strip():
                recipe = line.lstrip("\t").lstrip("@")
                self.assertTrue(
                    recipe.startswith(("$(PYTHON)", "$(CLAUDE)")),
                    f"recipe must delegate to python/claude code: {recipe}",
                )
                for forbidden in ("if ", "for ", "while ", "<<", "&&", ";", "|"):
                    self.assertNotIn(forbidden, recipe, f"inline logic in recipe: {recipe}")
                checked_recipes += 1
        self.assertGreaterEqual(checked_recipes, 6)

    def test_gitflow_selfcheck_target_and_commands_run_cleanly_outside_git_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plain = tmp_path / "not-a-git-repo"
            plain.mkdir()
            env = self.isolated_env(tmp_path)
            env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"])

            make_proc = subprocess.run(
                ["make", GITFLOW_SELFCHECK_TARGET],
                cwd=str(PLUGIN_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(0, make_proc.returncode, make_proc.stdout + make_proc.stderr)

            cli = str(PLUGIN_ROOT / "cli.py")
            commands = [
                [sys.executable, cli, "gitflow", "branch", "feature/issue-1-selfcheck"],
                [sys.executable, cli, "gitflow", "target", "feature/issue-1-selfcheck", "develop"],
                [sys.executable, cli, "gitflow", "message", "--text", "feat: self check"],
            ]
            for cmd in commands:
                with self.subTest(cmd=cmd):
                    proc = subprocess.run(
                        cmd, cwd=str(plain), env=env, capture_output=True, text=True, timeout=30
                    )
                    self.assertEqual(0, proc.returncode, proc.stderr)


if __name__ == "__main__":
    unittest.main()
