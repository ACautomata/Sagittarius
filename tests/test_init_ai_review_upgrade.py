from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adapters.ci_assets import AI_REVIEW_ASSET_VERSION, CiAssetCatalog
from adapters.init_github import GhInitGateway
from adapters.process import SubprocessRunner
from adapters.secret_gate import FileSecretGateStore
from bootstrap.model import (
    AI_REVIEW_WORKFLOW_REL,
    InitOptions,
)
from bootstrap.use_case import InitializeRepository
from tests.test_init_end_to_end import E2ERepoSandbox, PreToolUseCheckingRunner

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
GIT_FLOW_ASSETS = tuple(
    rel for rel in CiAssetCatalog().target_files() if rel != AI_REVIEW_WORKFLOW_REL
)


class InitUpgradeEndToEndTest(unittest.TestCase):
    def run_cli(self, sandbox: E2ERepoSandbox, args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, str(PLUGIN_ROOT / "cli.py"), "init", "--root", str(sandbox.root)]
        if args:
            argv.extend(args)
        return subprocess.run(
            argv,
            cwd=str(sandbox.root),
            env=sandbox.env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def run_gated_use_case(
        self, sandbox: E2ERepoSandbox
    ) -> tuple[object, PreToolUseCheckingRunner]:
        runner = PreToolUseCheckingRunner(SubprocessRunner(), sandbox.env)
        with mock.patch.dict(os.environ, sandbox.env, clear=True):
            use_case: InitializeRepository = sandbox.build_use_case(runner)
            summary = use_case.execute(
                InitOptions(root=sandbox.root, timeout_seconds=30, poll_interval_seconds=0.05)
            )
        return summary, runner

    def seed_stock_git_flow(
        self,
        sandbox: E2ERepoSandbox,
        ai_content: str | None = None,
        default_too: bool = True,
        branch: str = "main",
    ) -> None:
        for rel in GIT_FLOW_ASSETS:
            target = sandbox.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(CiAssetCatalog().target_files()[rel], encoding="utf-8")
        if ai_content is not None:
            ai_path = sandbox.root / AI_REVIEW_WORKFLOW_REL
            ai_path.parent.mkdir(parents=True, exist_ok=True)
            ai_path.write_text(ai_content, encoding="utf-8")
        sandbox.git_at(sandbox.root, "add", "--", ".github")
        sandbox.git_at(sandbox.root, "commit", "-m", "ci: stock git flow assets")
        sandbox.git_at(sandbox.root, "push", "origin", branch)
        sandbox.git_at(sandbox.root, "branch", "-f", "develop", branch)
        sandbox.git_at(sandbox.root, "push", "origin", "develop")
        if not default_too:
            sandbox.git_at(sandbox.root, "checkout", "-q", "develop")
            if ai_content is not None:
                (sandbox.root / AI_REVIEW_WORKFLOW_REL).unlink()
                sandbox.git_at(sandbox.root, "add", "--", AI_REVIEW_WORKFLOW_REL)
                sandbox.git_at(sandbox.root, "commit", "-m", "ci: remove ai review on develop")
            sandbox.git_at(sandbox.root, "push", "origin", "develop")
            sandbox.git_at(sandbox.root, "checkout", "-q", branch)
        sandbox.git_at(sandbox.root, "fetch", "origin")

    def bare_show(self, sandbox: E2ERepoSandbox, ref: str, rel: str) -> bytes | None:
        proc = subprocess.run(
            ["git", "--git-dir", str(sandbox.bare), "cat-file", "blob", f"{ref}:{rel}"],
            capture_output=True,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else None

    def assert_no_github_writes(self, sandbox: E2ERepoSandbox) -> None:
        for item in sandbox.read_gh_log():
            args = item["args"]
            self.assertFalse(args[:2] in (["issue", "create"], ["pr", "create"], ["pr", "merge"]), args)
            self.assertFalse(args[:2] in (["issue", "close"], ["issue", "comment"]), args)
            self.assertFalse(args[:2] == ["git", "push"], args)
            if args and args[0] == "api" and "-X" in args:
                method = args[args.index("-X") + 1]
                is_repo_settings_patch = (
                    method == "PATCH"
                    and "repos/acme/demo" in args
                    and "delete_branch_on_merge" in item["stdin"]
                )
                self.assertTrue(
                    is_repo_settings_patch,
                    f"unexpected mutating gh api call: {args}",
                )
            self.assertFalse(any("rulesets" in a and a in ("POST", "PUT") for a in args), args)

    def test_missing_ai_review_on_stock_git_flow_backfills_only_ai_asset_and_is_idempotent_before_main_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            self.seed_stock_git_flow(sandbox, ai_content=None)
            state = sandbox.read_state()
            state["secrets"] = ["ANTHROPIC_API_KEY"]
            sandbox.write_state(state)
            main_before = sandbox.bare_rev("refs/heads/main")
            develop_before = sandbox.bare_rev("refs/heads/develop")

            proc = self.run_cli(sandbox)
            self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
            self.assertIn("本次写入资产文件数: 1", proc.stdout)
            self.assertIn("Git Flow readiness", proc.stdout)
            self.assertIn("AI review readiness", proc.stdout)
            self.assertIn("资产已部署且最新", proc.stdout)
            self.assertIn("已启用", proc.stdout)
            self.assertIn("issue_comment", proc.stdout)
            self.assertIn("默认分支", proc.stdout)
            self.assertIn("main", proc.stdout)
            self.assertEqual(sandbox.settings_hash_before, sandbox.settings_sha256())

            expected_ai = CiAssetCatalog().render_ai_review_workflow().encode("utf-8")
            self.assertEqual(expected_ai, self.bare_show(sandbox, "develop", AI_REVIEW_WORKFLOW_REL))
            self.assertIsNone(self.bare_show(sandbox, "main", AI_REVIEW_WORKFLOW_REL))
            self.assertEqual(main_before, sandbox.bare_rev("refs/heads/main"))

            develop_after = sandbox.bare_rev("refs/heads/develop")
            changed = sandbox.git_at(sandbox.root, "diff", "--name-only", develop_before, develop_after).splitlines()
            self.assertEqual([AI_REVIEW_WORKFLOW_REL], changed)

            state_after = sandbox.read_state()
            self.assertEqual(1, len(state_after["issues"]))
            self.assertEqual(1, len(state_after["pulls"]))
            pull = next(iter(state_after["pulls"].values()))
            issue = next(iter(state_after["issues"].values()))
            self.assertEqual("MERGED", pull["state"])
            self.assertEqual(issue["number"], int(pull["body"].rsplit("Closes #", 1)[1].strip()))
            self.assertIn("<!-- sagittarius-init -->", pull["body"])
            self.assertTrue(pull["headRefName"].startswith("feature/issue-"))
            self.assertTrue(pull["headRefName"].endswith("-init"))
            self.assertEqual(issue["number"], 1)
            self.assertEqual("CLOSED", issue["state"])
            self.assertFalse(sandbox.bare_has_branch(pull["headRefName"]))

            sandbox.clear_gh_log()
            proc2 = self.run_cli(sandbox)
            self.assertEqual(0, proc2.returncode, proc2.stderr + proc2.stdout)
            self.assertIn("资产已部署且最新", proc2.stdout)
            self.assertIn("已启用", proc2.stdout)
            self.assertIn("issue_comment", proc2.stdout)
            self.assert_no_github_writes(sandbox)
            self.assertEqual(develop_after, sandbox.bare_rev("refs/heads/develop"))
            self.assertEqual(1, len(sandbox.read_state()["issues"]))
            self.assertEqual(1, len(sandbox.read_state()["pulls"]))

            # Once develop flows back to default branch, short-circuit still holds with no hint.
            sandbox.git_at(sandbox.root, "push", "origin", "origin/develop:refs/heads/main")
            sandbox.clear_gh_log()
            proc3 = self.run_cli(sandbox)
            self.assertEqual(0, proc3.returncode, proc3.stderr + proc3.stdout)
            self.assertIn("已启用", proc3.stdout)
            self.assertNotIn("待回流默认分支", proc3.stdout)
            self.assert_no_github_writes(sandbox)

    def test_drifted_ai_review_with_merged_init_pr_and_closed_issue_opens_new_compliant_upgrade_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            expected_ai = CiAssetCatalog().render_ai_review_workflow()
            stale_ai = expected_ai.replace("review_mode: enforce", "review_mode: audit").replace(
                "sagittarius-ai-review-asset-version: 5", "sagittarius-ai-review-asset-version: 4"
            )
            self.seed_stock_git_flow(sandbox, ai_content=stale_ai)

            # Historical init issue #1 is CLOSED and init PR #1 is MERGED; stale local branch also exists.
            sandbox.git_at(sandbox.root, "branch", "feature/issue-1-init", "develop")
            state = sandbox.read_state()
            state["secrets"] = ["ANTHROPIC_API_KEY"]
            state["next_issue"] = 2
            state["next_pull"] = 2
            state["issues"]["1"] = {
                "number": 1,
                "title": "Initialize Sagittarius Git Flow",
                "body": "<!-- sagittarius-init -->",
                "state": "CLOSED",
                "url": "https://github.com/acme/demo/issues/1",
                "comments": [],
            }
            state["pulls"]["1"] = {
                "number": 1,
                "state": "MERGED",
                "url": "https://github.com/acme/demo/pull/1",
                "title": "feat(ci): initialize git flow workflows (#1)",
                "body": "<!-- sagittarius-init -->\nCloses #1\n",
                "mergedAt": "2026-12-29T00:00:00Z",
                "headRefName": "feature/issue-1-init",
                "baseRefName": "develop",
                "isCrossRepository": False,
            }
            sandbox.write_state(state)
            develop_before = sandbox.bare_rev("refs/heads/develop")

            summary, runner = self.run_gated_use_case(sandbox)
            self.assertEqual([], runner.denials)
            self.assertTrue(summary.merged_now)
            self.assertEqual(1, summary.files_written)
            for kind in (
                "prepare-branch",
                "write-assets",
                "commit-assets",
                "push-branch",
                "ensure-pull-request",
                "wait-required-check",
                "merge-pull-request",
            ):
                self.assertIn(kind, summary.steps)
            self.assertEqual(2, summary.issue_number)
            self.assertEqual("feature/issue-2-init", summary.branch)
            self.assertEqual(2, summary.pull_request_number)

            expected_bytes = expected_ai.encode("utf-8")
            self.assertEqual(expected_bytes, self.bare_show(sandbox, "develop", AI_REVIEW_WORKFLOW_REL))
            develop_after = sandbox.bare_rev("refs/heads/develop")
            changed = sandbox.git_at(sandbox.root, "diff", "--name-only", develop_before, develop_after).splitlines()
            self.assertEqual([AI_REVIEW_WORKFLOW_REL], changed)

            state_after = sandbox.read_state()
            self.assertEqual(2, len(state_after["pulls"]))
            pr2 = state_after["pulls"]["2"]
            self.assertEqual("MERGED", pr2["state"])
            self.assertEqual("feature/issue-2-init", pr2["headRefName"])
            self.assertIn("Closes #2", pr2["body"])
            self.assertIn("<!-- sagittarius-init -->", pr2["body"])
            self.assertEqual("CLOSED", state_after["issues"]["2"]["state"])
            self.assertEqual("CLOSED", state_after["issues"]["1"]["state"])

            # An unmerged branch carrying half-baked AI workflow content never counts as remote readiness,
            # and here develop is already latest so rerunning still does not touch it or create PRs.
            sandbox.git_at(sandbox.root, "checkout", "-q", "-b", "feature/unmerged-draft", "origin/develop")
            (sandbox.root / AI_REVIEW_WORKFLOW_REL).write_text("name: half-baked\n", encoding="utf-8")
            sandbox.git_at(sandbox.root, "add", "--", AI_REVIEW_WORKFLOW_REL)
            sandbox.git_at(sandbox.root, "commit", "-m", "ci: wip ai workflow on unmerged branch")
            sandbox.git_at(sandbox.root, "push", "origin", "feature/unmerged-draft")
            sandbox.git_at(sandbox.root, "checkout", "-q", "main")
            develop_stable = sandbox.bare_rev("refs/heads/develop")
            sandbox.clear_gh_log()

            proc_next = self.run_cli(sandbox)
            self.assertEqual(0, proc_next.returncode, proc_next.stderr + proc_next.stdout)
            self.assert_no_github_writes(sandbox)
            self.assertEqual(develop_stable, sandbox.bare_rev("refs/heads/develop"))
            self.assertEqual(2, len(sandbox.read_state()["pulls"]))

    def test_unmerged_branch_with_expected_asset_does_not_mask_missing_develop_asset_and_reuses_open_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            expected_ai = CiAssetCatalog().render_ai_review_workflow()
            self.seed_stock_git_flow(sandbox, ai_content=None)

            # Unmerged side branch has exact expected AI workflow, but develop lacks it.
            sandbox.git_at(sandbox.root, "checkout", "-q", "-b", "feature/side-wip", "develop")
            (sandbox.root / AI_REVIEW_WORKFLOW_REL).write_text(expected_ai, encoding="utf-8")
            sandbox.git_at(sandbox.root, "add", "--", AI_REVIEW_WORKFLOW_REL)
            sandbox.git_at(sandbox.root, "commit", "-m", "ci: side branch ai workflow")
            sandbox.git_at(sandbox.root, "push", "origin", "feature/side-wip")
            sandbox.git_at(sandbox.root, "checkout", "-q", "main")

            # Existing open init issue #3 and its open PR #4 on feature/issue-3-init.
            sandbox.git_at(sandbox.root, "checkout", "-q", "-b", "feature/issue-3-init", "origin/develop")
            (sandbox.root / AI_REVIEW_WORKFLOW_REL).write_text("# partial draft\n", encoding="utf-8")
            sandbox.git_at(sandbox.root, "add", "--", AI_REVIEW_WORKFLOW_REL)
            sandbox.git_at(sandbox.root, "commit", "-m", "ci: partial ai review draft")
            sandbox.git_at(sandbox.root, "push", "origin", "feature/issue-3-init")
            sandbox.git_at(sandbox.root, "checkout", "-q", "main")

            state = sandbox.read_state()
            state["next_issue"] = 5
            state["next_pull"] = 5
            state["issues"]["3"] = {
                "number": 3,
                "title": "Initialize Sagittarius Git Flow",
                "body": "<!-- sagittarius-init -->",
                "state": "OPEN",
                "url": "https://github.com/acme/demo/issues/3",
                "comments": [],
            }
            state["pulls"]["4"] = {
                "number": 4,
                "state": "OPEN",
                "url": "https://github.com/acme/demo/pull/4",
                "title": "feat(ci): initialize git flow workflows (#3)",
                "body": "<!-- sagittarius-init -->\nCloses #3\n",
                "mergedAt": None,
                "headRefName": "feature/issue-3-init",
                "baseRefName": "develop",
                "isCrossRepository": False,
            }
            sandbox.write_state(state)

            proc = self.run_cli(sandbox)
            self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
            gh_log = sandbox.read_gh_log()
            self.assertFalse(any(item["args"][:2] == ["pr", "create"] for item in gh_log))
            self.assertFalse(any(item["args"][:2] == ["issue", "create"] for item in gh_log))
            self.assertTrue(
                any(item["args"][:2] == ["pr", "merge"] and item["args"][2] == "4" for item in gh_log)
            )
            side_content = self.bare_show(sandbox, "feature/side-wip", AI_REVIEW_WORKFLOW_REL)
            self.assertIsNotNone(side_content)
            assert side_content is not None
            self.assertEqual(expected_ai, side_content.decode("utf-8"))
            self.assertEqual("MERGED", sandbox.read_state()["pulls"]["4"]["state"])
            self.assertEqual("main", sandbox.git_at(sandbox.root, "branch", "--show-current"))
    def test_secret_configured_rerun_enables_without_empty_pr_and_preserves_paused_loops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            loop_state = sandbox.data_dir / "review-loops.json"
            loop_state.write_text(
                '{"version":1,"loops":{"s1:9":{"status":"paused","pause_reason":"secret-missing"}}}',
                encoding="utf-8",
            )
            loop_bytes_before = loop_state.read_bytes()
            store = FileSecretGateStore(sandbox.data_dir)

            first = self.run_cli(sandbox)
            self.assertEqual(0, first.returncode, first.stderr + first.stdout)
            self.assertTrue(store.is_secret_disabled("acme/demo"))
            self.assertEqual("secret-missing", store.disable_reason("acme/demo"))
            develop_deployed = sandbox.bare_rev("refs/heads/develop")

            # User configured secret on GitHub themselves; rerun init must enable with zero empty PR.
            state = sandbox.read_state()
            state["secrets"] = ["ANTHROPIC_API_KEY"]
            sandbox.write_state(state)
            sandbox.clear_gh_log()

            enabled = self.run_cli(sandbox)
            self.assertEqual(0, enabled.returncode, enabled.stderr + enabled.stdout)
            self.assertIn("已启用", enabled.stdout)
            self.assertIn("资产已部署且最新", enabled.stdout)
            self.assertIn("resume", enabled.stdout)
            self.assertFalse(store.is_secret_disabled("acme/demo"))
            self.assertIsNone(store.disable_reason("acme/demo"))
            self.assert_no_github_writes(sandbox)
            self.assertEqual(develop_deployed, sandbox.bare_rev("refs/heads/develop"))
            self.assertEqual(1, len(sandbox.read_state()["issues"]))
            self.assertEqual(1, len(sandbox.read_state()["pulls"]))
            self.assertEqual(loop_bytes_before, loop_state.read_bytes())

            # Secret removed again -> rerun keeps marker; read-only query on unknown repo never creates files.
            state["secrets"] = []
            sandbox.write_state(state)
            third = self.run_cli(sandbox)
            self.assertEqual(0, third.returncode, third.stderr + third.stdout)
            self.assertTrue(store.is_secret_disabled("acme/demo"))
            self.assertEqual("secret-missing", store.disable_reason("acme/demo"))
            self.assertIsNone(store.disable_reason("other/repo"))

            # Secret list 403 on rerun exits 1 and leaves prior disable marker and paused loop state intact.
            state["secrets_403"] = True
            sandbox.write_state(state)
            forbidden = self.run_cli(sandbox)
            self.assertEqual(1, forbidden.returncode)
            self.assertIn("403", forbidden.stderr)
            self.assertIn("Secrets", forbidden.stderr)
            self.assertTrue(store.is_secret_disabled("acme/demo"))
            self.assertEqual("secret-missing", store.disable_reason("acme/demo"))
            self.assertEqual(loop_bytes_before, loop_state.read_bytes())

    def test_master_role_upgrade_backfills_develop_without_touching_master(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "master")
            self.seed_stock_git_flow(sandbox, ai_content=None, branch="master")
            master_before = sandbox.bare_rev("refs/heads/master")

            proc = self.run_cli(sandbox, ["--confirm-master"])
            self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
            self.assertIn("本次写入资产文件数: 1", proc.stdout)
            self.assertIn("master", proc.stdout)
            self.assertIn("issue_comment", proc.stdout)
            self.assertFalse(sandbox.bare_has_branch("main"))
            self.assertEqual(master_before, sandbox.bare_rev("refs/heads/master"))
            self.assertIsNone(self.bare_show(sandbox, "master", AI_REVIEW_WORKFLOW_REL))
            self.assertEqual(
                CiAssetCatalog().render_ai_review_workflow().encode("utf-8"),
                self.bare_show(sandbox, "develop", AI_REVIEW_WORKFLOW_REL),
            )

            sandbox.clear_gh_log()
            again = self.run_cli(sandbox, ["--confirm-master"])
            self.assertEqual(0, again.returncode, again.stderr + again.stdout)
            self.assert_no_github_writes(sandbox)

    def test_deployed_v1_ai_review_workflow_upgrades_to_latest_and_reports_stale_default_branch_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            expected_ai = CiAssetCatalog().render_ai_review_workflow()
            version_marker_line = expected_ai.splitlines()[0]
            v1_ai = (
                expected_ai
                .replace(version_marker_line, "# sagittarius-ai-review-asset-version: 1")
                .replace("glm-5.4[1m]", "claude-fable-5-2")
                .replace(
                    "fb9c25445318639cc4eb251e68a7f5ce141b6766",
                    "5aa19aabb3e03f3ab659ee933eb053ebf9514e33",
                )
            )
            self.assertNotEqual(expected_ai, v1_ai)
            self.assertIn("# sagittarius-ai-review-asset-version: 1", v1_ai)
            self.assertNotIn("fb9c25445318639cc4eb251e68a7f5ce141b6766", v1_ai)

            self.seed_stock_git_flow(sandbox, ai_content=v1_ai, default_too=True)
            state = sandbox.read_state()
            state["secrets"] = ["ANTHROPIC_API_KEY"]
            sandbox.write_state(state)
            develop_before = sandbox.bare_rev("refs/heads/develop")
            main_before = sandbox.bare_rev("refs/heads/main")

            proc = self.run_cli(sandbox)
            self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
            develop_blob = self.bare_show(sandbox, "develop", AI_REVIEW_WORKFLOW_REL)
            self.assertIsNotNone(develop_blob)
            assert develop_blob is not None
            develop_text = develop_blob.decode("utf-8")
            self.assertIn("# sagittarius-ai-review-asset-version: 5\n", develop_text)
            self.assertEqual("5", AI_REVIEW_ASSET_VERSION)
            self.assertIn(
                "uses: ACautomata/claude-code-action@fb9c25445318639cc4eb251e68a7f5ce141b6766",
                develop_text,
            )
            self.assertIn("review_rate_limit_max_wait_seconds: \"300\"", develop_text)
            self.assertIn("rate_limited", develop_text)
            self.assertEqual(expected_ai.encode("utf-8"), develop_blob)
            self.assertEqual(v1_ai.encode("utf-8"), self.bare_show(sandbox, "main", AI_REVIEW_WORKFLOW_REL))
            self.assertEqual(main_before, sandbox.bare_rev("refs/heads/main"))

            develop_after = sandbox.bare_rev("refs/heads/develop")
            changed = sandbox.git_at(sandbox.root, "diff", "--name-only", develop_before, develop_after).splitlines()
            self.assertEqual([AI_REVIEW_WORKFLOW_REL], changed)
            self.assertIn("资产已部署且最新", proc.stdout)
            self.assertIn("已启用", proc.stdout)
            self.assertIn("待回流默认分支", proc.stdout)
            self.assertIn("@claude review always", proc.stdout)
            self.assertIn("claude-review:auto", proc.stdout)

            sandbox.clear_gh_log()
            proc2 = self.run_cli(sandbox)
            self.assertEqual(0, proc2.returncode, proc2.stderr + proc2.stdout)
            self.assertIn("资产已部署且最新", proc2.stdout)
            self.assertIn("待回流默认分支", proc2.stdout)
            self.assert_no_github_writes(sandbox)
            self.assertEqual(develop_after, sandbox.bare_rev("refs/heads/develop"))

            sandbox.git_at(sandbox.root, "push", "origin", "origin/develop:refs/heads/main")
            sandbox.clear_gh_log()
            proc3 = self.run_cli(sandbox)
            self.assertEqual(0, proc3.returncode, proc3.stderr + proc3.stdout)
            self.assertIn("已启用", proc3.stdout)
            self.assertNotIn("待回流默认分支", proc3.stdout)
            self.assert_no_github_writes(sandbox)

    def test_deployed_v2_ai_review_workflow_with_old_pin_upgrades_to_latest_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            expected_ai = CiAssetCatalog().render_ai_review_workflow()
            v2_ai = (
                expected_ai
                .replace(
                    "# sagittarius-ai-review-asset-version: 5",
                    "# sagittarius-ai-review-asset-version: 2",
                )
                .replace(
                    "fb9c25445318639cc4eb251e68a7f5ce141b6766",
                    "5aa19aabb3e03f3ab659ee933eb053ebf9514e33",
                )
            )
            self.assertNotEqual(expected_ai, v2_ai)
            self.assertIn("5aa19aabb3e03f3ab659ee933eb053ebf9514e33", v2_ai)
            self.assertNotIn("fb9c25445318639cc4eb251e68a7f5ce141b6766", v2_ai)

            self.seed_stock_git_flow(sandbox, ai_content=v2_ai, default_too=True)
            state = sandbox.read_state()
            state["secrets"] = ["ANTHROPIC_API_KEY"]
            sandbox.write_state(state)

            proc = self.run_cli(sandbox)
            self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
            develop_blob = self.bare_show(sandbox, "develop", AI_REVIEW_WORKFLOW_REL)
            self.assertEqual(expected_ai.encode("utf-8"), develop_blob)
            assert develop_blob is not None
            develop_text = develop_blob.decode("utf-8")
            self.assertIn("# sagittarius-ai-review-asset-version: 5\n", develop_text)
            self.assertIn(
                "uses: ACautomata/claude-code-action@fb9c25445318639cc4eb251e68a7f5ce141b6766",
                develop_text,
            )
            self.assertIn(
                "ACTION_DOC_URL: https://github.com/ACautomata/claude-code-action/blob/fb9c25445318639cc4eb251e68a7f5ce141b6766/docs/code-review.md",
                develop_text,
            )
            self.assertNotIn("5aa19aabb3e03f3ab659ee933eb053ebf9514e33", develop_text)
            self.assertEqual(v2_ai.encode("utf-8"), self.bare_show(sandbox, "main", AI_REVIEW_WORKFLOW_REL))
            self.assertIn("待回流默认分支", proc.stdout)

            sandbox.clear_gh_log()
            proc2 = self.run_cli(sandbox)
            self.assertEqual(0, proc2.returncode, proc2.stderr + proc2.stdout)
            self.assertIn("资产已部署且最新", proc2.stdout)
            self.assert_no_github_writes(sandbox)

    def test_deployed_v3_ai_review_workflow_with_v202_pin_upgrades_to_latest_v210_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            expected_ai = CiAssetCatalog().render_ai_review_workflow()
            v3_ai = (
                expected_ai
                .replace(
                    "# sagittarius-ai-review-asset-version: 5",
                    "# sagittarius-ai-review-asset-version: 3",
                )
                .replace("fb9c25445318639cc4eb251e68a7f5ce141b6766", "1e09be844f3c33eb58c2c7262f10d8d6cc4b4937")
                .replace('          review_rate_limit_max_wait_seconds: "300"\n', "")
                .replace("      review_verdict: ${{ steps.review.outputs.review_verdict }}\n", "")
                .replace("      review_rate_limit: ${{ steps.review.outputs.review_rate_limit }}\n", "")
                .replace("          REVIEW_RATE_LIMIT: ${{ steps.review.outputs.review_rate_limit }}\n", "")
            )
            self.assertNotEqual(expected_ai, v3_ai)
            self.assertIn("# sagittarius-ai-review-asset-version: 3", v3_ai)
            self.assertIn("uses: ACautomata/claude-code-action@1e09be844f3c33eb58c2c7262f10d8d6cc4b4937", v3_ai)
            self.assertNotIn("fb9c25445318639cc4eb251e68a7f5ce141b6766", v3_ai)
            self.assertNotIn("review_rate_limit_max_wait_seconds", v3_ai)

            self.seed_stock_git_flow(sandbox, ai_content=v3_ai, default_too=True)
            state = sandbox.read_state()
            state["secrets"] = ["ANTHROPIC_API_KEY"]
            sandbox.write_state(state)
            main_before = sandbox.bare_rev("refs/heads/main")

            proc = self.run_cli(sandbox)
            self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
            develop_blob = self.bare_show(sandbox, "develop", AI_REVIEW_WORKFLOW_REL)
            self.assertEqual(expected_ai.encode("utf-8"), develop_blob)
            assert develop_blob is not None
            develop_text = develop_blob.decode("utf-8")
            self.assertIn("# sagittarius-ai-review-asset-version: 5\n", develop_text)
            self.assertIn("uses: ACautomata/claude-code-action@fb9c25445318639cc4eb251e68a7f5ce141b6766", develop_text)
            self.assertIn("review_rate_limit_max_wait_seconds: \"300\"", develop_text)
            self.assertIn("rate_limited", develop_text)
            self.assertNotIn("1e09be844f3c33eb58c2c7262f10d8d6cc4b4937", develop_text)
            self.assertEqual(v3_ai.encode("utf-8"), self.bare_show(sandbox, "main", AI_REVIEW_WORKFLOW_REL))
            self.assertEqual(main_before, sandbox.bare_rev("refs/heads/main"))
            self.assertIn("待回流默认分支", proc.stdout)

            sandbox.clear_gh_log()
            proc2 = self.run_cli(sandbox)
            self.assertEqual(0, proc2.returncode, proc2.stderr + proc2.stdout)
            self.assertIn("资产已部署且最新", proc2.stdout)
            self.assert_no_github_writes(sandbox)

    def test_fake_gh_contents_supports_base64_body_and_per_ref_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            self.seed_stock_git_flow(sandbox, ai_content="name: from-bare\n")
            state = sandbox.read_state()
            state["remote_file_overrides"] = {
                f"develop:{AI_REVIEW_WORKFLOW_REL}": "# simulated drift on develop\n",
                f"main:{AI_REVIEW_WORKFLOW_REL}": False,
            }
            sandbox.write_state(state)

            with mock.patch.dict(os.environ, sandbox.env, clear=True):
                gw = GhInitGateway(SubprocessRunner(), cwd=sandbox.root)
                self.assertEqual(
                    "# simulated drift on develop\n",
                    gw.branch_file_content("acme/demo", "develop", AI_REVIEW_WORKFLOW_REL),
                )
                self.assertIsNone(gw.branch_file_content("acme/demo", "main", AI_REVIEW_WORKFLOW_REL))
                self.assertFalse(gw.default_branch_file_exists("acme/demo", "main", AI_REVIEW_WORKFLOW_REL))

                state["remote_file_overrides"] = {}
                sandbox.write_state(state)
                self.assertEqual(
                    "name: from-bare\n",
                    gw.branch_file_content("acme/demo", "main", AI_REVIEW_WORKFLOW_REL),
                )
                self.assertTrue(gw.default_branch_file_exists("acme/demo", "main", AI_REVIEW_WORKFLOW_REL))


if __name__ == "__main__":
    unittest.main()
