from __future__ import annotations

import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class GitFlowSkillTest(unittest.TestCase):
    def load_skill(self, name: str) -> tuple[dict[str, str], str]:
        text = (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        _, raw_frontmatter, body = text.split("---\n", 2)
        fields: dict[str, str] = {}
        for line in raw_frontmatter.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                fields[key.strip()] = value.strip()
        return fields, body

    def test_gitflow_skill_frontmatter_and_clean_content(self) -> None:
        fields, body = self.load_skill("gitflow")
        self.assertEqual("gitflow", fields.get("name"))
        self.assertNotEqual("true", fields.get("disable-model-invocation"))
        self.assertTrue(fields.get("description"))
        self.assertNotIn("mattpocock", body.lower())
        self.assertNotIn("pstack", body.lower())
        self.assertNotIn("pr-agent", body.lower())
        self.assertNotIn("review autofix", body.lower())
        self.assertNotIn("review-autofix", body.lower())
        self.assertNotIn("/review restart", body.lower())
        self.assertNotIn("/review dismiss", body.lower())
        self.assertNotIn("review:rethink", body.lower())
        self.assertNotIn("ai review", body.lower())
        self.assertNotIn("ai 审查", body.lower())

    def test_gitflow_skill_covers_flow_and_worktree_rules(self) -> None:
        _, body = self.load_skill("gitflow")
        for needle in (
            "main",
            "develop",
            "feature/",
            "release/",
            "hotfix/",
            "support/",
            "squash",
            "merge commit",
            "tag",
            "v<x.y.z>",
            "Closes #",
            "Refs https://github.com/",
            "issue-<N>",
            "72",
            "100",
            "--delete-branch",
            "git push --delete",
            "worktree-",
            "worktree/",
            "feature/issue-<N>-<slug>",
            "git push origin HEAD:refs/heads/",
            "/sagittarius:lint",
            "${CLAUDE_PLUGIN_ROOT}/cli.py",
            "feat(",
        ):
            self.assertIn(needle, body, needle)
        self.assertIn("gitflow", body)
        self.assertIn("pull-request", body)

    def test_lint_skill_supports_both_python_and_gitflow(self) -> None:
        fields, body = self.load_skill("lint")
        self.assertEqual("lint", fields.get("name"))
        self.assertEqual("true", fields.get("disable-model-invocation"))
        self.assertTrue(fields.get("description"))
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint', body)
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow', body)
        self.assertIn("pull-request", body)
        self.assertIn("GF", body)
        self.assertNotIn("make lint", body)

    def test_bundled_gitflow_config_only(self) -> None:
        self.assertTrue((PLUGIN_ROOT / "config" / "gitflow.toml").is_file())
        self.assertFalse((PLUGIN_ROOT / "gitflow.toml").exists())


if __name__ == "__main__":
    unittest.main()
