from __future__ import annotations

import re
import unittest
from pathlib import Path

from adapters.ci_assets import (
    AI_REVIEW_ACTION_REPO,
    AI_REVIEW_ACTION_SHA,
    CHECKOUT_ACTION_REPO,
    CHECKOUT_ACTION_SHA,
)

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

    def test_gitflow_skill_review_loop_four_commands_and_boundaries(self) -> None:
        fields, body = self.load_skill("gitflow")
        self.assertNotEqual("true", fields.get("disable-model-invocation"))
        for needle in (
            "review status",
            "review attach",
            "review stop",
            "review resume",
            "review wait",
            "review prepare",
            "review publish",
            '${CLAUDE_PLUGIN_ROOT}/cli.py',
            "--root",
            "--session-id",
            "退出码",
            "只读",
            "收敛",
            "可合并",
            "gh pr create",
            "MCP",
            "网页",
            "包装",
            "彻底",
            "费用",
            "Anthropic",
            "@claude review stop",
            "claude-review:auto",
            "SessionEnd",
            "escalated",
            "重置",
            "轮次",
        ):
            self.assertIn(needle, body, needle)
        skills = PLUGIN_ROOT / "skills"
        self.assertEqual(
            {"doctor", "gitflow", "init", "lint", "setup", "sync"},
            {p.name for p in skills.iterdir() if p.is_dir()},
        )
        self.assertFalse((PLUGIN_ROOT / "commands").exists())
        for user_only in ("init", "lint", "doctor", "sync", "setup"):
            cmd_fields, _ = self.load_skill(user_only)
            self.assertEqual("true", cmd_fields.get("disable-model-invocation"), user_only)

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

    def test_ai_review_skill_gate_readonly_and_supply_chain_match_constants(self) -> None:
        for sha in (AI_REVIEW_ACTION_SHA, CHECKOUT_ACTION_SHA):
            self.assertEqual(40, len(sha))
            int(sha, 16)
        _, init_body = self.load_skill("init")
        for needle in (
            ".github/workflows/claude-review.yml",
            "develop",
            "ANTHROPIC_API_KEY",
            "只读",
            "review_mode: enforce",
            "skipped: init-exempt",
            "AI review",
            f"{AI_REVIEW_ACTION_REPO}@{AI_REVIEW_ACTION_SHA}",
            f"{CHECKOUT_ACTION_REPO}@{CHECKOUT_ACTION_SHA}",
            AI_REVIEW_ACTION_REPO,
            "bun install",
            "--frozen-lockfile",
            "curl",
            "install.sh",
            "adapters/ci_assets.py",
        ):
            self.assertIn(needle, init_body, needle)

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

    def test_disclosed_reference_files_exist_and_stay_clean(self) -> None:
        banned = (
            "mattpocock",
            "pstack",
            "pr-agent",
            "review autofix",
            "review-autofix",
            "/review restart",
            "/review dismiss",
            "review:rethink",
        )
        for name in ("gitflow", "init"):
            skill_dir = PLUGIN_ROOT / "skills" / name
            text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
            _, raw_frontmatter, body = text.split("---\n", 2)
            for line in raw_frontmatter.splitlines():
                self.assertEqual(line, line.lstrip(), f"{name} frontmatter must be single-line")
                self.assertIn(":", line)
            links = re.findall(r"\]\((references/[A-Za-z0-9_-]+\.md)\)", body)
            self.assertTrue(links, f"{name} should point to disclosed reference files")
            for rel in links:
                ref_path = skill_dir / rel
                self.assertTrue(ref_path.is_file(), str(ref_path))
                content = ref_path.read_text(encoding="utf-8")
                self.assertGreater(len(content), 500, rel)
                for word in banned:
                    self.assertNotIn(word, content.lower(), f"{rel}: {word}")


if __name__ == "__main__":
    unittest.main()
