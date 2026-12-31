from __future__ import annotations

import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path

from adapters.cli import main

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class PluginSkeletonTest(unittest.TestCase):
    def load_json(self, rel: str) -> dict:
        return json.loads((PLUGIN_ROOT / rel).read_text(encoding="utf-8"))

    def skill_frontmatter(self, name: str) -> tuple[dict[str, str], str]:
        text = (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        _, raw_frontmatter, body = text.split("---\n", 2)
        fields: dict[str, str] = {}
        for line in raw_frontmatter.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                fields[key.strip()] = value.strip()
        return fields, body

    def test_plugin_manifest_fields_and_no_external_dependencies(self) -> None:
        manifest = self.load_json(".claude-plugin/plugin.json")
        self.assertEqual("sagittarius", manifest["name"])
        self.assertIn("author", manifest)
        self.assertIn("description", manifest)
        self.assertNotIn("userConfig", manifest)
        for forbidden in ("dependencies", "enabledPlugins", "extraKnownMarketplaces"):
            self.assertNotIn(forbidden, manifest)
        self.assertFalse((PLUGIN_ROOT / "commands").exists())

    def test_marketplace_manifest_is_self_contained(self) -> None:
        marketplace = self.load_json(".claude-plugin/marketplace.json")
        self.assertEqual("sagittarius", marketplace["name"])
        self.assertIn("description", marketplace)
        self.assertIn("owner", marketplace)
        self.assertNotIn("extraKnownMarketplaces", marketplace)
        plugins = marketplace["plugins"]
        self.assertEqual(1, len(plugins))
        entry = plugins[0]
        self.assertEqual("sagittarius", entry["name"])
        self.assertEqual("./", entry["source"])
        for forbidden in ("dependencies", "enabledPlugins", "extraKnownMarketplaces"):
            self.assertNotIn(forbidden, entry)

    def test_hooks_skeleton_is_valid(self) -> None:
        hooks = self.load_json("hooks/hooks.json")
        self.assertIsInstance(hooks.get("hooks"), dict)

    def test_manifest_does_not_redeclare_standard_hooks_file(self) -> None:
        manifest = self.load_json(".claude-plugin/plugin.json")
        entries = manifest.get("hooks", [])
        if isinstance(entries, str):
            entries = [entries]
        standard = (PLUGIN_ROOT / "hooks" / "hooks.json").resolve()
        for entry in entries:
            self.assertNotEqual(standard, (PLUGIN_ROOT / entry).resolve())

    def test_five_single_word_skills_have_descriptions_and_invocation_flags(self) -> None:
        command_skills = ("init", "lint", "doctor", "sync")
        for name in (*command_skills, "gitflow"):
            fields, _ = self.skill_frontmatter(name)
            self.assertEqual(name, fields.get("name"))
            for bad_char in ("-", "_", " "):
                self.assertNotIn(bad_char, fields.get("name", ""))
            self.assertTrue(fields.get("description"))
            if name in command_skills:
                self.assertEqual("true", fields.get("disable-model-invocation"))
            else:
                self.assertNotEqual("true", fields.get("disable-model-invocation"))

    def test_lint_skill_invokes_plugin_cli_not_target_makefile(self) -> None:
        _, body = self.skill_frontmatter("lint")
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint', body)
        self.assertNotIn("make lint", body)

    def test_plugin_bundled_config_is_single_source_and_no_root_config_file(self) -> None:
        self.assertTrue((PLUGIN_ROOT / "config" / "python-rules.toml").is_file())
        self.assertFalse((PLUGIN_ROOT / "python-rules.toml").exists())

    def test_plugin_self_lint_passes_own_python_rules(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["pythonlint", "--root", str(PLUGIN_ROOT)])
        self.assertEqual(0, rc, f"self-lint violations:\n{err.getvalue()}")

    def test_makefile_targets_help_and_lint_run_cleanly(self) -> None:
        help_proc = subprocess.run(
            ["make", "help"],
            cwd=PLUGIN_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, help_proc.returncode, help_proc.stderr)
        for target in ("lint", "test", "check"):
            self.assertIn(target, help_proc.stdout)

        lint_proc = subprocess.run(
            ["make", "lint"],
            cwd=PLUGIN_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, lint_proc.returncode, lint_proc.stdout + lint_proc.stderr)


if __name__ == "__main__":
    unittest.main()
