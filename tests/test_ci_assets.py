"""Contract tests for CI workflow templates, ruleset templates and CiAssetCatalog."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from adapters.ci_assets import (
    AI_REVIEW_ACTION_REPO,
    AI_REVIEW_ACTION_SHA,
    AI_REVIEW_ASSET_VERSION,
    CHECKOUT_ACTION_SHA,
    DEFAULT_REVIEW_MAX_TURNS,
    DEFAULT_REVIEW_MODEL,
    DEFAULT_REVIEW_RATE_LIMIT_MAX_WAIT_SECONDS,
    CiAssetCatalog,
)
from adapters.config import GitFlowConfigLoader, PythonRulesLoader
from adapters.init_guard import GitFlowGuard
from bootstrap.model import AI_REVIEW_WORKFLOW_REL, BootstrapPolicy
from gitflow.model import GitFlowRules
from pythonlint.model import PythonRules

ROOT = Path(__file__).resolve().parents[1]
RUNNER_SUBDIR = ".github/sagittarius"
EXPECTED_WORKFLOWS = {
    ".github/workflows/git-flow-lint.yml",
    ".github/workflows/issue-branch-lifecycle.yml",
    AI_REVIEW_WORKFLOW_REL,
}
PINNED_ACTION_REF = "ACautomata/claude-code-action@fb9c25445318639cc4eb251e68a7f5ce141b6766"
PINNED_CHECKOUT_REF = "actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd"
EXPECTED_RUNNER_NAMES = {
    "flowrules.py",
    "pr_lint.py",
    "lifecycle_core.py",
    "lifecycle.py",
    "gitflow.toml",
}


class CiAssetTemplateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = CiAssetCatalog()
        self.files = self.catalog.target_files()

    def block_lines(self, text: str, indent: str, key: str) -> list[str]:
        target = f"{indent}{key}:"
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if line.strip().startswith("#"):
                continue
            if line == target or line.startswith(f"{target} "):
                collected = []
                for follow in lines[index + 1:]:
                    if not follow.strip() or follow.strip().startswith("#"):
                        continue
                    current_indent = len(follow) - len(follow.lstrip(" "))
                    if current_indent <= len(indent):
                        break
                    collected.append(follow)
                return collected
        self.fail(f"missing YAML block {target!r}")

    def mapping_under(self, text: str, indent: str, key: str) -> dict[str, str]:
        result: dict[str, str] = {}
        width = len(indent) + 2
        for line in self.block_lines(text, indent, key):
            current = len(line) - len(line.lstrip(" "))
            if current != width or line.lstrip().startswith("- ") or ":" not in line:
                continue
            raw_key, _, raw_val = line.strip().partition(":")
            result[raw_key.strip()] = raw_val.strip()
        return result

    def job_block(self, text: str) -> str:
        lines = text.splitlines()
        jobs_index = next(i for i, line in enumerate(lines) if line == "jobs:")
        return "\n".join(lines[jobs_index + 1:])

    def step_blocks(self, job_text: str) -> list[list[str]]:
        blocks: list[list[str]] = []
        current: list[str] = []
        for line in job_text.splitlines():
            if line.startswith("      - "):
                if current:
                    blocks.append(current)
                current = [line]
            elif current and (not line.strip() or line.startswith("        ")):
                current.append(line)
        if current:
            blocks.append(current)
        return blocks

    def mapping_or_list(self, text: str, indent: str, key: str) -> str:
        return "\n".join(self.block_lines(text, indent, key))

    def review_step_lines(self, text: str) -> list[str]:
        for block in self.step_blocks(self.job_block(text)):
            if f"uses: {PINNED_ACTION_REF}" in "\n".join(block):
                return block
        self.fail("missing pinned AI review action step")

    def step_by_id(self, text: str, step_id: str) -> list[str]:
        for block in self.step_blocks(self.job_block(text)):
            if f"        id: {step_id}" in block:
                return block
        self.fail(f"missing workflow step with id {step_id!r}")

    def step_run_script(self, block: list[str]) -> str:
        run_indent = "        "
        for index, line in enumerate(block):
            if line == f"{run_indent}run: |":
                body: list[str] = []
                for follow in block[index + 1:]:
                    if follow.strip() and not follow.startswith(run_indent + "  "):
                        break
                    body.append(follow[len(run_indent) + 2:] if follow.strip() else "")
                return "\n".join(body) + "\n"
            if line.startswith(f"{run_indent}run: "):
                return line[len(run_indent) + 5:] + "\n"
        self.fail(f"step has no run script: {block[:2]}")

    def run_preflight_script(
        self, text: str, api_key: str, overrides: dict[str, str] | None = None
    ) -> tuple[subprocess.CompletedProcess[str], str, str]:
        script = self.step_run_script(self.step_by_id(text, "preflight"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_file = root / "github_output"
            summary_file = root / "step_summary"
            out_file.write_text("", encoding="utf-8")
            summary_file.write_text("", encoding="utf-8")
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(root),
                "GITHUB_OUTPUT": str(out_file),
                "GITHUB_STEP_SUMMARY": str(summary_file),
                "ANTHROPIC_API_KEY": api_key,
                "ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
                "EVENT_NAME": "pull_request",
                "HEAD_REPO_FULL_NAME": "ACautomata/Sagittarius",
                "REPO_FULL_NAME": "ACautomata/Sagittarius",
            }
            if overrides is not None:
                env.update(overrides)
            proc = subprocess.run(
                ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            return proc, out_file.read_text(encoding="utf-8"), summary_file.read_text(encoding="utf-8")

    def run_verdict_script(
        self, text: str, overrides: dict[str, str]
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        block = self.step_by_id(text, "verdict")
        script = self.step_run_script(block)
        step_env = self.mapping_under("\n".join(block), "        ", "env")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "",
            "DEFAULT_BRANCH": "main",
            "ACTION_DOC_URL": "https://github.com/ACautomata/claude-code-action/blob/x/docs/code-review.md",
        }
        self.assertIn("REVIEW_VERDICT", step_env)
        self.assertIn("REVIEW_CONCLUSION", step_env)
        self.assertIn("REVIEW_STEP_OUTCOME", step_env)
        env.update(overrides)
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "step_summary"
            summary_file.write_text("", encoding="utf-8")
            env["GITHUB_STEP_SUMMARY"] = str(summary_file)
            proc = subprocess.run(
                ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            return proc, summary_file.read_text(encoding="utf-8")

    def test_target_files_mapping_is_exact_and_never_writes_forbidden_paths(self) -> None:
        expected = set(EXPECTED_WORKFLOWS) | {
            f"{RUNNER_SUBDIR}/{name}" for name in EXPECTED_RUNNER_NAMES
        }
        self.assertEqual(expected, set(self.files))
        for path, content in self.files.items():
            self.assertIsInstance(content, str)
            self.assertTrue(content.strip(), path)
            parts = Path(path).parts
            self.assertEqual(parts[0], ".github")
            self.assertNotEqual(parts[-1], "Makefile")
            self.assertNotIn("scripts", parts)
            self.assertNotIn(".githooks", parts)
            self.assertNotIn(".claude", parts)
            self.assertNotEqual(path, "gitflow.toml")
            self.assertNotEqual(path, "python-rules.toml")
            self.assertNotEqual(path, "AGENTS.md")
        for forbidden in (".github/rulesets/protect-main-develop.json", "REVIEW.md"):
            self.assertNotIn(forbidden, self.files)

    def test_ai_review_workflow_supply_chain_triggers_concurrency_and_checkout(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        self.assertIn(f"uses: {PINNED_ACTION_REF}", text)
        self.assertIn(f"uses: {PINNED_CHECKOUT_REF}", text)
        self.assertIn("fetch-depth: 0", text)
        for line in text.splitlines():
            if line.strip().startswith("uses:"):
                self.assertRegex(line.strip(), r"^uses: [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")

        on_block = "\n".join(self.block_lines(text, "", "on"))
        self.assertIn("types: [opened, synchronize, reopened, ready_for_review]", on_block)
        self.assertIn("issue_comment:", on_block)
        self.assertIn("types: [created]", self.mapping_or_list(text, "  ", "issue_comment"))
        self.assertNotIn("pull_request_target", text)
        self.assertNotIn("branches:", text)
        self.assertNotIn("paths:", text)
        self.assertNotIn("paths-ignore", text)

        self.assertIn(
            "group: claude-review-${{ github.event.pull_request.number || github.event.issue.number }}",
            text,
        )
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn(
            "ref: ${{ github.event.pull_request.head.sha || github.event.repository.default_branch }}",
            text,
        )
        self.assertIn(f"sagittarius-ai-review-asset-version: {AI_REVIEW_ASSET_VERSION}", text)
        self.assertTrue(
            text.startswith(f"# sagittarius-ai-review-asset-version: {AI_REVIEW_ASSET_VERSION}\n"),
            text.splitlines()[0],
        )

    def test_ai_review_workflow_permissions_auth_inputs_and_readonly(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        perms = self.mapping_under(text, "", "permissions")
        self.assertEqual(
            {
                "contents": "read",
                "pull-requests": "write",
                "issues": "write",
            },
            perms,
        )
        for forbidden in (
            "id-token",
            "write-all",
            "plugin_marketplaces",
            "plugins:",
            "fallback-model",
            "approve",
            "request-changes",
            "git push",
            "gh pr review",
            "gh pr merge",
            "REVIEW.md",
        ):
            self.assertNotIn(forbidden, text)

        step_text = "\n".join(self.review_step_lines(text))
        with_block: dict[str, str] = {}
        with_lines = self.block_lines(step_text, "        ", "with")
        for line in with_lines:
            if len(line) - len(line.lstrip(" ")) == 10 and ":" in line:
                key, _, val = line.strip().partition(":")
                with_block[key] = val.strip()

        self.assertEqual("${{ secrets.ANTHROPIC_API_KEY }}", with_block.get("anthropic_api_key"))
        self.assertEqual("${{ secrets.GITHUB_TOKEN }}", with_block.get("github_token"))
        self.assertEqual("true", with_block.get("review"))
        self.assertEqual("enforce", with_block.get("review_mode"))
        self.assertEqual("true", with_block.get("review_post_inline"))
        self.assertEqual('"3"', with_block.get("review_max_rounds"))
        self.assertEqual('"5"', with_block.get("review_max_nits"))
        self.assertEqual(
            f'"{DEFAULT_REVIEW_RATE_LIMIT_MAX_WAIT_SECONDS}"',
            with_block.get("review_rate_limit_max_wait_seconds"),
        )
        self.assertEqual('"claude-review:auto"', with_block.get("review_subscription_label"))
        self.assertEqual('"false"', with_block.get("allow_fork_prs"))
        self.assertEqual('"true"', with_block.get("restrict_untrusted_prs"))
        self.assertIn(DEFAULT_REVIEW_MODEL, with_block["claude_args"])
        self.assertIn("--permission-mode auto", with_block["claude_args"])
        self.assertIn("--model", with_block["claude_args"])
        self.assertIn("vars.SAGITTARIUS_REVIEW_MODEL", with_block["claude_args"])

    def test_ai_review_workflow_review_max_turns_budget_supports_full_review(self) -> None:
        for label, text in (
            ("rendered asset", self.files[AI_REVIEW_WORKFLOW_REL]),
            ("dogfood workflow", (ROOT / AI_REVIEW_WORKFLOW_REL).read_text(encoding="utf-8")),
        ):
            step_text = "\n".join(self.review_step_lines(text))
            with_block = self.mapping_under(step_text, "        ", "with")
            raw_turns = with_block.get("review_max_turns")
            self.assertIsNotNone(
                raw_turns,
                f"{label} must set review_max_turns explicitly instead of inheriting the 30-turn action default",
            )
            assert raw_turns is not None
            self.assertTrue(raw_turns.startswith('"') and raw_turns.endswith('"'), raw_turns)
            turns = int(raw_turns.strip('"'))
            self.assertGreaterEqual(
                turns,
                100,
                f"{label} review_max_turns must cover multi-pass discovery, verification and structured output",
            )
            self.assertEqual(f'"{DEFAULT_REVIEW_MAX_TURNS}"', raw_turns)
            self.assertNotIn("--max-turns", with_block.get("claude_args", ""))
            self.assertEqual("enforce", with_block.get("review_mode"))

    def test_ai_review_workflow_init_exemption_and_secret_step_gate(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        job_text = self.job_block(text)
        self.assertRegex(text, r"(?m)^  review:\n    name: AI review\n")
        for line in job_text.splitlines():
            self.assertFalse(
                line.startswith("    if:"),
                "AI review job must not skip at job level: the required check must always report a result",
            )
        self.assertNotIn("startsWith(", job_text)

        job_env = self.mapping_under(job_text, "    ", "env")
        self.assertEqual("${{ secrets.ANTHROPIC_API_KEY }}", job_env.get("ANTHROPIC_API_KEY"))

        preflight = self.step_by_id(text, "preflight")
        preflight_env = self.mapping_under("\n".join(preflight), "        ", "env")
        for key, expr in (
            ("HEAD_BRANCH", "${{ github.event.pull_request.head.ref }}"),
            ("PR_BODY", "${{ github.event.pull_request.body }}"),
            ("ISSUE_BODY", "${{ github.event.issue.body }}"),
        ):
            self.assertEqual(expr, preflight_env.get(key), key)
        preflight_script = self.step_run_script(preflight)
        self.assertNotIn("${{", preflight_script)
        self.assertIn("feature/issue-*-init", preflight_script)
        self.assertIn('review_status=skipped: init-exempt', preflight_script)
        self.assertIn("<!-- sagittarius-init -->", preflight_script)

        step_text = "\n".join(self.review_step_lines(text))
        self.assertIn(
            "if: ${{ env.ANTHROPIC_API_KEY != '' && steps.preflight.outputs.review_status == 'ready' }}",
            step_text,
        )

        for line in text.splitlines():
            if line.strip().startswith("if:"):
                self.assertNotIn("secrets.", line)
            if line.strip().startswith("run:"):
                self.assertNotIn("secrets.", line)
                self.assertNotIn("$ANTHROPIC_API_KEY", line)

        skip_condition_lines = [
            line for line in text.splitlines()
            if line.strip() == "if: ${{ env.ANTHROPIC_API_KEY == '' }}"
        ]
        self.assertEqual([], skip_condition_lines)
        self.assertIn('echo "review_status=disabled: secret-missing" >> "$GITHUB_OUTPUT"', text)

    def test_ai_review_workflow_init_pr_exemption_skips_in_preflight_green_without_model(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        same_repo = {
            "EVENT_NAME": "pull_request",
            "HEAD_REPO_FULL_NAME": "ACautomata/Sagittarius",
            "REPO_FULL_NAME": "ACautomata/Sagittarius",
        }
        exempt_cases = (
            ("head-branch", {**same_repo, "HEAD_BRANCH": "feature/issue-7-init"}),
            ("pr-body", {**same_repo, "PR_BODY": "Closes #7\n<!-- sagittarius-init -->\n"}),
            (
                "issue-body",
                {
                    "EVENT_NAME": "issue_comment",
                    "HEAD_REPO_FULL_NAME": "",
                    "ISSUE_BODY": "<!-- sagittarius-init -->",
                },
            ),
        )
        for label, overrides in exempt_cases:
            for api_key in ("", "sk-init-sentinel-not-a-real-key-222222"):
                with self.subTest(case=label, secret=bool(api_key)):
                    proc, gh_output, summary = self.run_preflight_script(text, api_key, overrides)
                    self.assertEqual(0, proc.returncode, f"{label}: {proc.stderr}")
                    self.assertIn("review_status=skipped: init-exempt", gh_output)
                    self.assertNotIn("review_status=ready", gh_output)
                    self.assertNotIn("review_status=disabled: secret-missing", gh_output)
                    combined = proc.stdout + proc.stderr
                    self.assertIn("::notice", combined)
                    self.assertIn("init-exempt", combined)
                    self.assertNotIn("::error", combined)
                    self.assertIn("## AI Review Status: skipped: init-exempt", summary)
                    self.assertIn("init-PR exemption", summary)
                    self.assertIn("not a review pass", summary)
                    self.assertIn("no model was called", summary)
                    if api_key:
                        for stream in (proc.stdout, proc.stderr, gh_output, summary):
                            self.assertNotIn(api_key, stream)

        key = "sk-test-sentinel-not-a-real-key-000000"
        for label, overrides in (
            ("non-init-branch", {**same_repo, "HEAD_BRANCH": "feature/issue-7-add"}),
            ("loose-marker-text", {**same_repo, "PR_BODY": "mentions sagittarius-init loosely"}),
            ("other-branch", {**same_repo, "HEAD_BRANCH": "feature/issue-7-feature/init"}),
        ):
            with self.subTest(non_exempt=label):
                proc, gh_output, summary = self.run_preflight_script(text, key, overrides)
                self.assertEqual(0, proc.returncode, proc.stderr)
                self.assertIn("review_status=ready", gh_output)
                self.assertNotIn("init-exempt", gh_output + summary + proc.stdout + proc.stderr)

        # Fork PRs are still refused before the init exemption can turn them green.
        fork_proc, fork_output, fork_summary = self.run_preflight_script(
            text,
            key,
            {
                "EVENT_NAME": "pull_request",
                "HEAD_REPO_FULL_NAME": "contributor/Sagittarius",
                "REPO_FULL_NAME": "ACautomata/Sagittarius",
                "HEAD_BRANCH": "feature/issue-7-init",
                "PR_BODY": "<!-- sagittarius-init -->",
            },
        )
        self.assertEqual(0, fork_proc.returncode, fork_proc.stderr)
        self.assertIn("review_status=skipped: fork-refused", fork_output)
        self.assertNotIn("init-exempt", fork_output + fork_summary)

    def test_ai_review_workflow_missing_secret_reports_disabled_secret_missing_not_silent_success(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        self.assertNotIn("ANTHROPIC_API_KEY secret is not configured; skipping AI review.", text)

        preflight = self.step_by_id(text, "preflight")
        preflight_text = "\n".join(preflight)
        self.assertNotIn("if: ${{ always()", preflight_text)
        job_outputs = self.mapping_under(self.job_block(text), "    ", "outputs")
        self.assertEqual("${{ steps.preflight.outputs.review_status }}", job_outputs.get("review_status"))
        self.assertEqual("${{ steps.review.outputs.review_verdict }}", job_outputs.get("review_verdict"))
        self.assertEqual("${{ steps.review.outputs.review_rate_limit }}", job_outputs.get("review_rate_limit"))

        proc, gh_output, summary = self.run_preflight_script(text, "")
        self.assertNotEqual(0, proc.returncode, "missing secret must not end in silent success exit 0")
        self.assertIn("disabled: secret-missing", proc.stdout + proc.stderr)
        self.assertIn("::error", proc.stdout + proc.stderr)
        self.assertIn("review_status=disabled: secret-missing", gh_output)
        self.assertIn("disabled: secret-missing", summary)

        sentinel = "sk-test-sentinel-not-a-real-key-000000"
        ok_proc, ok_output, ok_summary = self.run_preflight_script(text, sentinel)
        self.assertEqual(0, ok_proc.returncode, ok_proc.stderr)
        self.assertIn("review_status=ready", ok_output)
        for stream in (ok_proc.stdout, ok_proc.stderr, ok_output, ok_summary):
            self.assertNotIn(sentinel, stream)

        review_step = "\n".join(self.review_step_lines(text))
        self.assertIn(
            "if: ${{ env.ANTHROPIC_API_KEY != '' && steps.preflight.outputs.review_status == 'ready' }}",
            review_step,
        )

    def test_ai_review_workflow_fork_pr_preflight_skips_visibly_exit_zero_without_model_or_secret_error(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        dogfood = (ROOT / AI_REVIEW_WORKFLOW_REL).read_text(encoding="utf-8")
        self.assertEqual(text, dogfood, "dogfood claude-review.yml must match rendered asset")

        fork_pr_env = {
            "EVENT_NAME": "pull_request",
            "HEAD_REPO_FULL_NAME": "contributor/Sagittarius",
            "REPO_FULL_NAME": "ACautomata/Sagittarius",
        }
        proc, gh_output, summary = self.run_preflight_script(text, "", fork_pr_env)
        self.assertEqual(0, proc.returncode, f"fork PR must skip normally, stderr={proc.stderr}, stdout={proc.stdout}")
        self.assertIn("review_status=skipped: fork-refused", gh_output)
        self.assertNotIn("disabled: secret-missing", gh_output)
        self.assertNotIn("review_status=ready", gh_output)
        self.assertIn("::notice", proc.stdout + proc.stderr)
        self.assertIn("fork-refused", proc.stdout + proc.stderr)
        self.assertNotIn("::error", proc.stdout + proc.stderr)
        self.assertIn("skipped: fork-refused", summary)
        self.assertIn("did not run", summary)
        self.assertIn("not a review pass", summary)

        # Even if a secret value were present in env, a fork PR is refused before any review-ready state.
        sentinel = "sk-fork-sentinel-not-a-real-key-111111"
        fork_with_key_proc, fork_with_key_out, fork_with_key_summary = self.run_preflight_script(
            text, sentinel, fork_pr_env
        )
        self.assertEqual(0, fork_with_key_proc.returncode, fork_with_key_proc.stderr)
        self.assertIn("review_status=skipped: fork-refused", fork_with_key_out)
        for stream in (
            fork_with_key_proc.stdout,
            fork_with_key_proc.stderr,
            fork_with_key_out,
            fork_with_key_summary,
        ):
            self.assertNotIn(sentinel, stream)

        # issue_comment has no pull_request.head.repo and must still be treated as non-fork.
        comment_proc, comment_out, _ = self.run_preflight_script(
            text, "", {"EVENT_NAME": "issue_comment", "HEAD_REPO_FULL_NAME": ""}
        )
        self.assertEqual(1, comment_proc.returncode, comment_proc.stdout)
        self.assertIn("review_status=disabled: secret-missing", comment_out)

        same_repo_proc, same_repo_out, _ = self.run_preflight_script(text, "", {
            "EVENT_NAME": "pull_request",
            "HEAD_REPO_FULL_NAME": "ACautomata/Sagittarius",
            "REPO_FULL_NAME": "ACautomata/Sagittarius",
        })
        self.assertEqual(1, same_repo_proc.returncode)
        self.assertIn("review_status=disabled: secret-missing", same_repo_out)

        preflight = self.step_by_id(text, "preflight")
        preflight_env = self.mapping_under("\n".join(preflight), "        ", "env")
        self.assertEqual("${{ github.event_name }}", preflight_env.get("EVENT_NAME"))
        self.assertEqual(
            "${{ github.event.pull_request.head.repo.full_name }}",
            preflight_env.get("HEAD_REPO_FULL_NAME"),
        )
        self.assertEqual("${{ github.repository }}", preflight_env.get("REPO_FULL_NAME"))
        self.assertNotIn("${{", self.step_run_script(preflight))

        # On real fork runs secrets are never injected, so the existing secret gate keeps review and verdict steps off.
        review_step = "\n".join(self.review_step_lines(text))
        self.assertIn(
            "if: ${{ env.ANTHROPIC_API_KEY != '' && steps.preflight.outputs.review_status == 'ready' }}",
            review_step,
        )
        verdict_step = "\n".join(self.step_by_id(text, "verdict"))
        self.assertIn("env.ANTHROPIC_API_KEY != ''", verdict_step)

    def test_ai_review_workflow_uses_consistent_glm_model_endpoint_and_token_config(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        job_text = self.job_block(text)
        job_env = self.mapping_under(job_text, "    ", "env")
        self.assertEqual("${{ secrets.ANTHROPIC_API_KEY }}", job_env.get("ANTHROPIC_API_KEY"))
        self.assertEqual("${{ secrets.ANTHROPIC_API_KEY }}", job_env.get("ANTHROPIC_AUTH_TOKEN"))
        self.assertEqual(
            "${{ vars.SAGITTARIUS_ANTHROPIC_BASE_URL || vars.ANTHROPIC_BASE_URL || 'https://open.bigmodel.cn/api/anthropic' }}",
            job_env.get("ANTHROPIC_BASE_URL"),
        )
        for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL"):
            self.assertEqual("${{ vars.SAGITTARIUS_REVIEW_MODEL || 'glm-5.4[1m]' }}", job_env.get(key), key)
        for key in ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_AUTO_MODE_MODEL"):
            self.assertEqual(
                "${{ vars.SAGITTARIUS_FAST_REVIEW_MODEL || 'glm-5.3-flash[1m]' }}",
                job_env.get(key),
                key,
            )
        self.assertEqual('"3000000"', job_env.get("API_TIMEOUT_MS"))
        self.assertEqual('"1"', job_env.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"))

        self.assertNotIn("claude-fable-5-2", text)
        self.assertNotIn("api.anthropic.com", text)
        self.assertNotIn("__REVIEW_MODEL__", text)
        self.assertNotIn("__ANTHROPIC_BASE_URL__", text)

        step_text = "\n".join(self.review_step_lines(text))
        with_block = self.mapping_under(step_text, "        ", "with")
        self.assertEqual("${{ secrets.ANTHROPIC_API_KEY }}", with_block.get("anthropic_api_key"))
        claude_args = with_block.get("claude_args", "")
        self.assertIn("--permission-mode auto", claude_args)
        self.assertIn("--model", claude_args)
        self.assertIn("vars.SAGITTARIUS_REVIEW_MODEL", claude_args)
        self.assertIn("glm-5.4[1m]", claude_args)

    def test_ai_review_workflow_uses_client_side_auto_mode_classifier_for_glm(self) -> None:
        for label, text in (
            ("rendered asset", self.files[AI_REVIEW_WORKFLOW_REL]),
            ("dogfood workflow", (ROOT / AI_REVIEW_WORKFLOW_REL).read_text(encoding="utf-8")),
        ):
            with self.subTest(workflow=label):
                job_text = self.job_block(text)
                job_env = self.mapping_under(job_text, "    ", "env")
                self.assertEqual(
                    '"0"',
                    job_env.get("CLAUDE_CODE_AUTO_MODE_SERVER"),
                    f"{label} job env must set CLAUDE_CODE_AUTO_MODE_SERVER: \"0\" for GLM client-side checks",
                )
                self.assertEqual(
                    "${{ vars.SAGITTARIUS_FAST_REVIEW_MODEL || 'glm-5.3-flash[1m]' }}",
                    job_env.get("CLAUDE_CODE_AUTO_MODE_MODEL"),
                )

                step_text = "\n".join(self.review_step_lines(text))
                with_block = self.mapping_under(step_text, "        ", "with")
                self.assertEqual(f'"{DEFAULT_REVIEW_MAX_TURNS}"', with_block.get("review_max_turns"))
                self.assertEqual("100", with_block.get("review_max_turns", "").strip('"'))
                claude_args = with_block.get("claude_args", "")
                self.assertIn("--permission-mode auto", claude_args)
                for forbidden_mode in ("bypassPermissions", "acceptEdits", "--dangerously-skip-permissions", "dontAsk"):
                    self.assertNotIn(forbidden_mode, claude_args)
                for block in self.step_blocks(job_text):
                    if "        env:" in block:
                        self.assertNotIn("CLAUDE_CODE_AUTO_MODE_SERVER", "\n".join(block))

    def test_ai_review_workflow_fast_review_model_supports_repository_variable_override(self) -> None:
        expected = "${{ vars.SAGITTARIUS_FAST_REVIEW_MODEL || 'glm-5.3-flash[1m]' }}"
        fast_keys = (
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "CLAUDE_CODE_AUTO_MODE_MODEL",
        )
        rendered = self.files[AI_REVIEW_WORKFLOW_REL]
        dogfood = (ROOT / AI_REVIEW_WORKFLOW_REL).read_text(encoding="utf-8")
        self.assertEqual(rendered, dogfood, "dogfood claude-review.yml must match rendered asset")
        for label, text in (("rendered asset", rendered), ("dogfood workflow", dogfood)):
            with self.subTest(workflow=label):
                job_env = self.mapping_under(self.job_block(text), "    ", "env")
                for key in fast_keys:
                    self.assertEqual(expected, job_env.get(key), f"{label} {key}")
                    self.assertNotIn("secrets.", job_env.get(key, ""))
                self.assertEqual("enforce", self.mapping_under(
                    "\n".join(self.review_step_lines(text)), "        ", "with"
                ).get("review_mode"))
                perms = self.mapping_under(text, "", "permissions")
                self.assertEqual(
                    {"contents": "read", "pull-requests": "write", "issues": "write"},
                    perms,
                )
        self.assertNotIn("__FAST_REVIEW_MODEL__", rendered)

    def test_ai_review_workflow_label_bootstrap_and_subscription_entries(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]

        label_step = self.step_by_id(text, "label")
        label_text = "\n".join(label_step)
        self.assertIn("if:", label_text)
        label_if = next(line.strip() for line in label_step if line.strip().startswith("if:"))
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", label_if)
        self.assertIn("steps.preflight.outputs.review_status != 'skipped: init-exempt'", label_if)
        self.assertNotIn("secrets.", label_if)
        label_env = self.mapping_under(label_text, "        ", "env")
        self.assertEqual("${{ github.token }}", label_env.get("GH_TOKEN"))
        self.assertEqual("claude-review:auto", label_env.get("SUBSCRIPTION_LABEL"))
        label_script = self.step_run_script(label_step)
        self.assertIn("gh label create", label_script)
        self.assertIn('"$SUBSCRIPTION_LABEL"', label_script)
        self.assertIn("--force", label_script)

        verdict_step = self.step_by_id(text, "verdict")
        verdict_if = next(line.strip() for line in verdict_step if line.strip().startswith("if:"))
        self.assertIn("always()", verdict_if)
        self.assertIn("env.ANTHROPIC_API_KEY != ''", verdict_if)
        self.assertIn("steps.preflight.outputs.review_status == 'ready'", verdict_if)
        verdict_env = self.mapping_under("\n".join(verdict_step), "        ", "env")
        self.assertEqual("${{ github.event.repository.default_branch }}", verdict_env.get("DEFAULT_BRANCH"))
        self.assertEqual("${{ steps.review.outputs.review_verdict }}", verdict_env.get("REVIEW_VERDICT"))
        doc_url = verdict_env.get("ACTION_DOC_URL", "").strip("'\"")
        self.assertIn(f"https://github.com/{AI_REVIEW_ACTION_REPO}/blob/{AI_REVIEW_ACTION_SHA}/docs/code-review.md", doc_url)
        verdict_script = self.step_run_script(verdict_step)
        for entry in ("@claude review always", "@claude review stop", "claude-review:auto", "issue_comment", "$DEFAULT_BRANCH", "$ACTION_DOC_URL"):
            self.assertIn(entry, verdict_script, entry)

        for block in self.step_blocks(self.job_block(text)):
            if not any(line.strip().startswith("run:") for line in block):
                continue
            script = self.step_run_script(block)
            self.assertNotIn("${{", script)
            self.assertNotIn("secrets.", script)
            syntax = subprocess.run(
                ["bash", "--noprofile", "--norc", "-n"],
                input=script,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(0, syntax.returncode, syntax.stderr)

        step_text = "\n".join(self.review_step_lines(text))
        with_block = self.mapping_under(step_text, "        ", "with")
        self.assertEqual('"claude-review:auto"', with_block.get("review_subscription_label"))
        self.assertEqual("enforce", with_block.get("review_mode"))

    def test_ai_review_workflow_label_step_runs_after_same_repo_preflight_failure_repo_label_only_never_fork(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        self.assertEqual(text, (ROOT / AI_REVIEW_WORKFLOW_REL).read_text(encoding="utf-8"))

        label_step = self.step_by_id(text, "label")
        label_text = "\n".join(label_step)
        label_if = next(line.strip() for line in label_step if line.strip().startswith("if:"))
        # Official GitHub Actions semantics: a bare custom `if` without a status check function
        # still applies implicit `success()` and would skip after preflight exit 1.
        self.assertEqual(
            "if: \"${{ always() && (github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository) && steps.preflight.outputs.review_status != 'skipped: init-exempt' }}\"",
            label_if,
        )
        self.assertNotIn("env.ANTHROPIC_API_KEY", label_if)
        self.assertNotIn("secrets.", label_if)

        label_env = self.mapping_under(label_text, "        ", "env")
        self.assertEqual("${{ github.token }}", label_env.get("GH_TOKEN"))
        self.assertEqual("claude-review:auto", label_env.get("SUBSCRIPTION_LABEL"))
        label_script = self.step_run_script(label_step)
        self.assertIn("gh label create \"$SUBSCRIPTION_LABEL\"", label_script)
        self.assertIn('--repo "$GITHUB_REPOSITORY"', label_script)
        self.assertIn("--force", label_script)
        # Repository label only: never add the label to a PR/issue (explicit opt-in preserved).
        for forbidden in (
            "--add-label",
            "gh pr edit",
            "gh issue edit",
            "gh api",
            "addLabels",
            "graphql",
            "@claude",
        ):
            self.assertNotIn(forbidden, label_script, forbidden)

        # Repository label must be ensured before the review action can try to use it.
        blocks = self.step_blocks(self.job_block(text))
        label_index = next(i for i, b in enumerate(blocks) if "        id: label" in b)
        review_index = next(
            i for i, b in enumerate(blocks) if f"uses: {PINNED_ACTION_REF}" in "\n".join(b)
        )
        self.assertLess(label_index, review_index)

    def test_ai_review_workflow_runtime_error_fails_but_gate_skipped_exits_zero(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]

        skipped_proc, skipped_summary = self.run_verdict_script(text, {
            "REVIEW_VERDICT": "skipped",
            "REVIEW_CONCLUSION": "",
            "REVIEW_STEP_OUTCOME": "success",
        })
        self.assertEqual(0, skipped_proc.returncode, skipped_proc.stderr)
        self.assertNotIn("::error", skipped_proc.stdout + skipped_proc.stderr)
        self.assertIn("@claude review always", skipped_summary)

        error_proc, error_summary = self.run_verdict_script(text, {
            "REVIEW_VERDICT": "error",
            "REVIEW_CONCLUSION": "failure",
            "REVIEW_STEP_OUTCOME": "success",
        })
        self.assertNotEqual(0, error_proc.returncode, "runtime review error must not be reported as green job")
        self.assertIn("::error", error_proc.stdout + error_proc.stderr)
        self.assertIn("error", error_summary)

        failed_step_proc, _ = self.run_verdict_script(text, {
            "REVIEW_VERDICT": "",
            "REVIEW_CONCLUSION": "",
            "REVIEW_STEP_OUTCOME": "failure",
        })
        self.assertNotEqual(0, failed_step_proc.returncode)

        pass_proc, _ = self.run_verdict_script(text, {
            "REVIEW_VERDICT": "pass",
            "REVIEW_CONCLUSION": "success",
            "REVIEW_STEP_OUTCOME": "success",
        })
        self.assertEqual(0, pass_proc.returncode, pass_proc.stderr)

    def test_ai_review_workflow_rate_limited_verdict_has_dedicated_failure_branch(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        job_outputs = self.mapping_under(self.job_block(text), "    ", "outputs")
        self.assertEqual("${{ steps.review.outputs.review_verdict }}", job_outputs.get("review_verdict"))
        self.assertEqual("${{ steps.review.outputs.review_rate_limit }}", job_outputs.get("review_rate_limit"))

        step_text = "\n".join(self.review_step_lines(text))
        with_block = self.mapping_under(step_text, "        ", "with")
        self.assertEqual(
            f'"{DEFAULT_REVIEW_RATE_LIMIT_MAX_WAIT_SECONDS}"',
            with_block.get("review_rate_limit_max_wait_seconds"),
        )

        verdict_env = self.mapping_under("\n".join(self.step_by_id(text, "verdict")), "        ", "env")
        self.assertEqual("${{ steps.review.outputs.review_rate_limit }}", verdict_env.get("REVIEW_RATE_LIMIT"))

        rate_limit_json = (
            '{"provider":"anthropic","status":429,"reset_at":"2027-01-02T03:00:00.000Z",'
            '"retry_after_seconds":120,"message":"rate limited"}'
        )
        proc, summary = self.run_verdict_script(text, {
            "REVIEW_VERDICT": "rate_limited",
            "REVIEW_CONCLUSION": "failure",
            "REVIEW_STEP_OUTCOME": "failure",
            "REVIEW_RATE_LIMIT": rate_limit_json,
        })
        self.assertNotEqual(0, proc.returncode, "rate_limited must fail the job, never a green check")
        combined = proc.stdout + proc.stderr
        self.assertIn("::error title=AI review rate limited (not a pass)", combined)
        self.assertIn(rate_limit_json, combined)
        self.assertNotIn("::error title=AI review error", combined)
        self.assertIn("rate_limited", summary)
        self.assertIn("AI Review Rate Limited (not a pass)", summary)
        self.assertNotIn("AI Review Error (not a pass)", summary)
        self.assertIn(rate_limit_json, summary)
        self.assertNotIn("review_rate_limit: \n", summary)

        # Even a success conclusion/outcome must not mask a rate_limited verdict.
        proc2, summary2 = self.run_verdict_script(text, {
            "REVIEW_VERDICT": "rate_limited",
            "REVIEW_CONCLUSION": "success",
            "REVIEW_STEP_OUTCOME": "success",
            "REVIEW_RATE_LIMIT": "",
        })
        self.assertNotEqual(0, proc2.returncode)
        self.assertIn("AI Review Rate Limited (not a pass)", summary2)
        self.assertIn("unknown", summary2)

        # The generic error path must stay a separate branch.
        error_proc, error_summary = self.run_verdict_script(text, {
            "REVIEW_VERDICT": "error",
            "REVIEW_CONCLUSION": "failure",
            "REVIEW_STEP_OUTCOME": "failure",
            "REVIEW_RATE_LIMIT": "",
        })
        self.assertNotEqual(0, error_proc.returncode)
        self.assertIn("AI Review Error (not a pass)", error_summary)
        self.assertNotIn("AI Review Rate Limited", error_summary)

    def test_ai_review_workflow_enforce_fail_and_escalated_verdicts_fail_not_labeled_error(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        verdict_script = self.step_run_script(self.step_by_id(text, "verdict"))
        rate_branch = verdict_script.index('"$verdict" = "rate_limited"')
        fail_branch = verdict_script.index('"$verdict" = "fail"')
        error_branch = verdict_script.index('"$verdict" = "error"')
        self.assertLess(rate_branch, fail_branch, "rate_limited branch must stay first")
        self.assertLess(fail_branch, error_branch, "enforce fail/escalated branch must precede generic error")

        for verdict in ("fail", "escalated"):
            with self.subTest(verdict=verdict):
                proc, summary = self.run_verdict_script(text, {
                    "REVIEW_VERDICT": verdict,
                    "REVIEW_CONCLUSION": "failure",
                    "REVIEW_STEP_OUTCOME": "failure",
                    "REVIEW_RATE_LIMIT": "",
                })
                self.assertNotEqual(0, proc.returncode, f"{verdict} must fail the required AI review check")
                combined = proc.stdout + proc.stderr
                self.assertIn("::error title=AI review failed (not a pass)", combined)
                self.assertNotIn("::error title=AI review error", combined)
                self.assertIn(verdict, combined)
                self.assertIn("AI Review Failed (not a pass)", summary)
                self.assertNotIn("AI Review Error (not a pass)", summary)
                self.assertNotIn("AI Review Rate Limited", summary)
                self.assertIn("blocks merge", summary)

    def test_ai_review_workflow_skipped_verdict_requires_converged_ledger_for_current_head(self) -> None:
        text = self.files[AI_REVIEW_WORKFLOW_REL]
        verdict_env = self.mapping_under("\n".join(self.step_by_id(text, "verdict")), "        ", "env")
        self.assertEqual("${{ steps.review.outputs.review_important_count }}", verdict_env.get("REVIEW_IMPORTANT_COUNT"))
        self.assertEqual("${{ steps.review.outputs.review_ledger }}", verdict_env.get("REVIEW_LEDGER"))
        self.assertEqual("${{ github.event_name }}", verdict_env.get("EVENT_NAME"))
        self.assertEqual("${{ github.event.pull_request.head.sha }}", verdict_env.get("PR_HEAD_SHA"))
        self.assertEqual("${{ github.event.pull_request.draft }}", verdict_env.get("PR_DRAFT"))

        head = "a" * 40
        converged = json.dumps({
            "version": 1,
            "round": 2,
            "last_reviewed_head_sha": head,
            "status": "converged",
        })
        active = json.dumps({
            "version": 1,
            "round": 1,
            "last_reviewed_head_sha": head,
            "status": "active",
        })
        escalated = json.dumps({
            "version": 1,
            "round": 3,
            "last_reviewed_head_sha": head,
            "status": "escalated",
        })
        stale_converged = json.dumps({
            "version": 1,
            "round": 1,
            "last_reviewed_head_sha": "b" * 40,
            "status": "converged",
        })
        base = {
            "REVIEW_VERDICT": "skipped",
            "REVIEW_CONCLUSION": "",
            "REVIEW_STEP_OUTCOME": "success",
            "REVIEW_RATE_LIMIT": "",
            "EVENT_NAME": "pull_request",
            "PR_HEAD_SHA": head,
            "PR_DRAFT": "false",
        }

        ok_proc, ok_summary = self.run_verdict_script(text, {
            **base,
            "REVIEW_LEDGER": converged,
            "REVIEW_IMPORTANT_COUNT": "0",
        })
        self.assertEqual(0, ok_proc.returncode, ok_proc.stderr)
        self.assertNotIn("::error", ok_proc.stdout + ok_proc.stderr)
        self.assertIn("review_verdict: skipped", ok_summary)

        for label, ledger in (
            ("active with open Important", active),
            ("escalated", escalated),
            ("converged for an older head", stale_converged),
            ("empty ledger", ""),
            ("invalid ledger json", "{not-json"),
        ):
            with self.subTest(case=label):
                proc, summary = self.run_verdict_script(text, {
                    **base,
                    "REVIEW_LEDGER": ledger,
                    "REVIEW_IMPORTANT_COUNT": "1" if ledger is active else "0",
                })
                self.assertNotEqual(0, proc.returncode, f"skipped pass must be rejected: {label}")
                combined = proc.stdout + proc.stderr
                self.assertIn("::error title=AI review not passed (not converged for current head)", combined)
                self.assertIn("AI Review Not Passed (not converged for current head)", summary)
                self.assertIn(head, summary)
                self.assertNotIn("AI Review Failed (not a pass)", summary)

        draft_proc, _ = self.run_verdict_script(text, {
            **base,
            "PR_DRAFT": "true",
            "REVIEW_LEDGER": active,
            "REVIEW_IMPORTANT_COUNT": "1",
        })
        self.assertEqual(0, draft_proc.returncode, draft_proc.stderr)

        comment_proc, _ = self.run_verdict_script(text, {
            **base,
            "EVENT_NAME": "issue_comment",
            "PR_HEAD_SHA": "",
            "REVIEW_LEDGER": active,
            "REVIEW_IMPORTANT_COUNT": "1",
        })
        self.assertEqual(0, comment_proc.returncode, comment_proc.stderr)

        unknown_proc, unknown_summary = self.run_verdict_script(text, {
            **base,
            "REVIEW_VERDICT": "",
            "REVIEW_CONCLUSION": "",
            "REVIEW_STEP_OUTCOME": "success",
        })
        self.assertNotEqual(0, unknown_proc.returncode, "unknown non-pass verdict must fail closed")
        self.assertIn("AI Review Not Passed (unknown verdict)", unknown_summary)

    def test_centralized_supply_chain_constants_and_mirror_seam(self) -> None:
        self.assertEqual("ACautomata/claude-code-action", AI_REVIEW_ACTION_REPO)
        self.assertEqual("fb9c25445318639cc4eb251e68a7f5ce141b6766", AI_REVIEW_ACTION_SHA)
        self.assertEqual("5", AI_REVIEW_ASSET_VERSION)
        self.assertIn(
            "ACTION_DOC_URL: https://github.com/ACautomata/claude-code-action/blob/fb9c25445318639cc4eb251e68a7f5ce141b6766/docs/code-review.md",
            self.files[AI_REVIEW_WORKFLOW_REL],
        )
        self.assertEqual("de0fac2e4500dabe0009e67214ff5f5447ce83dd", CHECKOUT_ACTION_SHA)
        self.assertEqual("glm-5.4[1m]", DEFAULT_REVIEW_MODEL)

        policy = BootstrapPolicy(GitFlowGuard(GitFlowRules(GitFlowConfigLoader().load())))
        master_files = policy.target_assets(self.catalog.target_files(), "master")
        self.assertEqual(self.files[AI_REVIEW_WORKFLOW_REL], master_files[AI_REVIEW_WORKFLOW_REL])
        self.assertNotIn("branches:", master_files[AI_REVIEW_WORKFLOW_REL])

        mirror_catalog = CiAssetCatalog(action_repo="my-org/claude-code-action")
        mirror_text = mirror_catalog.target_files()[AI_REVIEW_WORKFLOW_REL]
        self.assertIn(f"uses: my-org/claude-code-action@{AI_REVIEW_ACTION_SHA}", mirror_text)
        self.assertNotIn(AI_REVIEW_ACTION_REPO, mirror_text)

    def test_runner_config_copy_matches_single_source_config(self) -> None:
        bundled = (ROOT / "config" / "gitflow.toml").read_text(encoding="utf-8")
        self.assertEqual(bundled, self.files[f"{RUNNER_SUBDIR}/gitflow.toml"])
        config = GitFlowConfigLoader().load()
        self.assertEqual(("main", "develop"), tuple(config.protected))

    def test_runner_python_sources_pass_plugin_pythonlint_ast_rules(self) -> None:
        config = PythonRulesLoader().load()
        sources = {
            path: content
            for path, content in self.files.items()
            if path.endswith(".py")
        }
        violations = PythonRules(config).check_sources(sources, sources, sorted(sources))
        self.assertEqual([], [v.format() for v in violations])

    def test_git_flow_lint_workflow_structure_and_forbidden_steps(self) -> None:
        text = self.files[".github/workflows/git-flow-lint.yml"]
        self.assertRegex(text, r"(?m)^  git-flow:\s*$")
        self.assertRegex(text, r"(?m)^    branches: \[main, develop\]\s*$")
        self.assertIn("ref: ${{ github.event.pull_request.head.sha }}", text)
        self.assertIn("fetch-depth: 0", text)
        self.assertIn('git fetch origin "$BASE_BRANCH:refs/remotes/origin/$BASE_BRANCH"', text)
        self.assertIn(f"python3 {RUNNER_SUBDIR}/pr_lint.py", text)
        self.assertIn("PR_BODY: ${{ github.event.pull_request.body }}", text)
        self.assertIn("HEAD_BRANCH: ${{ github.event.pull_request.head.ref }}", text)
        self.assertIn("BASE_BRANCH: ${{ github.event.pull_request.base.ref }}", text)
        self.assertIn("contents: read", text)
        for forbidden in (
            "make",
            "unittest",
            "discover",
            "lint-python",
            "ANTHROPIC_API_KEY",
            "CLAUDE_PLUGIN_ROOT",
            "pr-agent",
            "pull_request.title",
        ):
            self.assertNotIn(forbidden, text, forbidden)
        run_lines = [line for line in text.splitlines() if line.strip().startswith("run:")]
        for line in run_lines:
            self.assertNotIn("${{", line, "run lines must not interpolate GitHub expressions")
        body_lines = text.split("run: |", 1)[1].splitlines()
        self.assertFalse(any("${{" in line for line in body_lines), body_lines)

    def test_issue_lifecycle_workflow_triggers_permissions_concurrency_and_env(self) -> None:
        text = self.files[".github/workflows/issue-branch-lifecycle.yml"]
        self.assertIn("types: [closed]", text)
        self.assertRegex(text, r"(?m)^    branches: \[main, develop\]\s*$")
        self.assertRegex(text, r"(?m)^  issues:\s*$")
        self.assertRegex(text, r"(?m)^  delete:\s*$")
        self.assertIn('cron: "17 * * * *"', text)
        self.assertRegex(text, r"(?m)^  workflow_dispatch:\s*$")
        for permission in ("contents: write", "issues: write", "pull-requests: read"):
            self.assertIn(permission, text)
        self.assertIn(
            "group: ${{ github.event_name == 'delete' && format('issue-branch-watchdog-{0}', github.event.ref) || 'issue-branch-lifecycle' }}",
            text,
        )
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn(
            "if: github.event_name != 'pull_request' || github.event.pull_request.merged == true",
            text,
        )
        self.assertIn("ref: ${{ github.event.pull_request.base.ref || github.event.repository.default_branch }}", text)
        for env_line in (
            "GH_TOKEN: ${{ github.token }}",
            "EVENT_NAME: ${{ github.event_name }}",
            "PR_NUMBER: ${{ github.event.pull_request.number }}",
            "ISSUE_NUMBER: ${{ github.event.issue.number }}",
            "DELETED_REF: ${{ github.event.ref }}",
            "DELETED_REF_TYPE: ${{ github.event.ref_type }}",
        ):
            self.assertIn(env_line, text)
        self.assertIn(f"run: python3 {RUNNER_SUBDIR}/lifecycle.py", text)
        for forbidden in (
            "make",
            "CLAUDE_PLUGIN_ROOT",
            "ANTHROPIC_API_KEY",
            "GH_ADMIN_TOKEN",
            "unittest",
            "pr-agent",
            "triage",
        ):
            self.assertNotIn(forbidden, text, forbidden)
        self.assertIsNone(re.search(r"\$\{\{[^}]+\}\}", text.split("run: python3", 1)[1]))

    def test_protect_main_develop_ruleset(self) -> None:
        rulesets = self.catalog.rulesets()
        self.assertEqual({"protect-main-develop", "restrict-branch-creation"}, set(rulesets))
        data = json.loads(rulesets["protect-main-develop"])
        self.assertEqual("protect-main-develop", data["name"])
        self.assertEqual("branch", data["target"])
        self.assertEqual("active", data["enforcement"])
        self.assertEqual(
            {"include": ["refs/heads/main", "refs/heads/develop"], "exclude": []},
            data["conditions"]["ref_name"],
        )
        by_type = {rule["type"]: rule for rule in data["rules"]}
        self.assertEqual(
            {"deletion", "non_fast_forward", "pull_request", "required_status_checks"},
            set(by_type),
        )
        pr_params = by_type["pull_request"]["parameters"]
        self.assertEqual(0, pr_params["required_approving_review_count"])
        self.assertIs(True, pr_params["required_review_thread_resolution"])
        self.assertIs(False, pr_params["require_code_owner_review"])
        checks = by_type["required_status_checks"]["parameters"]["required_status_checks"]
        self.assertEqual(
            [
                {"context": "git-flow", "integration_id": 15368},
                {"context": "AI review", "integration_id": 15368},
            ],
            checks,
        )
        workflow = self.files[AI_REVIEW_WORKFLOW_REL]
        self.assertRegex(
            workflow,
            r"(?m)^  review:\n    name: AI review\n",
            "workflow job name must match the required AI review check context",
        )
        self.assertIn("review_mode: enforce", workflow)
        self.assertIn("AI review", [c["context"] for c in checks])
        self.assertNotIn("label", json.dumps(data).lower())

    def test_restrict_branch_creation_ruleset_whitelist_only(self) -> None:
        data = json.loads(self.catalog.rulesets()["restrict-branch-creation"])
        self.assertEqual("restrict-branch-creation", data["name"])
        self.assertEqual("branch", data["target"])
        self.assertEqual("active", data["enforcement"])
        self.assertEqual(["~ALL"], data["conditions"]["ref_name"]["include"])
        self.assertEqual(
            {
                "refs/heads/main",
                "refs/heads/develop",
                "refs/heads/feature/*",
                "refs/heads/release/*",
                "refs/heads/hotfix/*",
                "refs/heads/support/*",
            },
            set(data["conditions"]["ref_name"]["exclude"]),
        )
        self.assertEqual([{"type": "creation"}], data["rules"])
        lowered = json.dumps(data).lower()
        for forbidden in ("worktree", "triage", "review", "label"):
            self.assertNotIn(forbidden, lowered)
