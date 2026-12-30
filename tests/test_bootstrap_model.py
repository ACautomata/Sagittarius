from __future__ import annotations

import json
import unittest
from pathlib import Path

from adapters.process import SubprocessRunner
from bootstrap.model import (
    BootstrapError,
    BootstrapPolicy,
    BootstrapPortError,
    BootstrapUsageError,
    CheckResult,
    CheckState,
    InitOptions,
    InitStage,
    IssueInfo,
    PermissionReport,
    PortErrorKind,
    PullRequestInfo,
    PullRequestState,
    RulesetSummary,
    StepKind,
)
from bootstrap.repository import FlowGuard


class FakeFlowGuard:
    """Domain-named FlowGuard fake returning configured rule problems."""

    def __init__(self, problems: list[str] | None = None) -> None:
        self.problems = problems or []
        self.checked: list[str] = []

    def is_github_url(self, url: str) -> bool:
        return "github.com" in url

    def check_branch(self, branch: str) -> list[str]:
        self.checked.append(f"branch:{branch}")
        return list(self.problems)

    def check_commit(self, branch: str, message: str) -> list[str]:
        self.checked.append(f"commit:{branch}:{message}")
        return list(self.problems)

    def check_push(self, branch: str, remote_branch: str) -> list[str]:
        self.checked.append(f"push:{branch}:{remote_branch}")
        return list(self.problems)

    def check_pull_request(self, head: str, base: str, body: str) -> list[str]:
        self.checked.append(f"pr:{head}:{base}:{body}")
        return list(self.problems)

    def check_merge(self, head: str, base: str, method: str, delete_branch: bool) -> list[str]:
        self.checked.append(f"merge:{head}:{base}:{method}:{delete_branch}")
        return list(self.problems)


class BootstrapModelTest(unittest.TestCase):
    def policy(self, guard: FlowGuard | None = None) -> BootstrapPolicy:
        return BootstrapPolicy(guard if guard is not None else FakeFlowGuard())

    def test_init_options_rejects_invalid_timeout_and_executable(self) -> None:
        with self.assertRaises(BootstrapUsageError):
            InitOptions(root=Path("/tmp"), timeout_seconds=0)
        with self.assertRaises(BootstrapUsageError):
            InitOptions(root=Path("/tmp"), poll_interval_seconds=-1)
        with self.assertRaises(BootstrapUsageError):
            InitOptions(root=Path("/tmp"), python_executable="  ")

    def test_branch_and_commit_and_pr_strings_follow_git_flow(self) -> None:
        policy = self.policy()
        self.assertEqual("feature/issue-8-init", policy.feature_branch(8))
        self.assertEqual(
            "feat(ci): initialize git flow workflows (#8)", policy.commit_message(8)
        )
        self.assertLessEqual(len(policy.commit_message(123456)), 100)
        self.assertFalse(policy.commit_message(8).endswith("."))
        self.assertIn("Closes #8", policy.pr_body(8))
        self.assertIn(policy.issue_marker(), policy.pr_body(8))
        self.assertIn("<!-- sagittarius-init -->", policy.pr_body(8))
        self.assertIn(policy.issue_marker(), policy.issue_body())
        with self.assertRaises(ValueError):
            policy.feature_branch(0)

    def test_ai_review_asset_paths_and_secret_permission_error_classification(self) -> None:
        policy = self.policy()
        workflow_rel = policy.ai_review_workflow_path()
        self.assertEqual(".github/workflows/claude-review.yml", workflow_rel)
        self.assertEqual("ANTHROPIC_API_KEY", policy.secret_name())

        policy.check_asset_paths({
            workflow_rel: "name: review\n",
            ".github/sagittarius/lifecycle.py": "# ok\n",
        })
        with self.assertRaises(BootstrapError):
            policy.check_asset_paths({"REVIEW.md": "# forbidden\n"})

        port_error = BootstrapPortError(
            "gh secret list",
            "Resource not accessible by integration (HTTP 403)",
            status_code=403,
        )
        classified = policy.classify_port_error(InitStage.PREFLIGHT, port_error)
        self.assertIn("secret", classified.format().lower())
        self.assertIn("403", classified.format())
        self.assertIn("ANTHROPIC_API_KEY", classified.remedy)
        self.assertTrue("Secrets" in classified.remedy or "admin" in classified.remedy.lower())

    def test_guard_violations_block_generated_commands(self) -> None:
        guard = FakeFlowGuard(problems=["GF999 simulated violation"])
        policy = self.policy(guard)
        with self.assertRaises(BootstrapError) as ctx:
            policy.verify_branch("feature/issue-8-init", InitStage.BRANCH)
        self.assertIn("GF999", str(ctx.exception))
        with self.assertRaises(BootstrapError):
            policy.verify_commit("feature/issue-8-init", policy.commit_message(8), InitStage.COMMIT)
        with self.assertRaises(BootstrapError):
            policy.verify_push("feature/issue-8-init", InitStage.PUSH)
        with self.assertRaises(BootstrapError):
            policy.verify_pull_request("feature/issue-8-init", "develop", policy.pr_body(8), InitStage.PULL_REQUEST)
        with self.assertRaises(BootstrapError):
            policy.verify_merge("feature/issue-8-init", "develop", "squash", False, InitStage.MERGE)

    def test_guard_clean_inputs_pass_verification(self) -> None:
        guard = FakeFlowGuard()
        policy = self.policy(guard)
        policy.verify_branch("feature/issue-8-init", InitStage.BRANCH)
        policy.verify_commit("feature/issue-8-init", policy.commit_message(8), InitStage.COMMIT)
        policy.verify_push("feature/issue-8-init", InitStage.PUSH)
        policy.verify_pull_request("feature/issue-8-init", "develop", policy.pr_body(8), InitStage.PULL_REQUEST)
        policy.verify_merge("feature/issue-8-init", "develop", "squash", False, InitStage.MERGE)
        self.assertEqual(5, len(guard.checked))

    def test_master_default_branch_requires_explicit_confirmation_and_never_renames(self) -> None:
        policy = self.policy()
        self.assertEqual("main", policy.confirm_default_branch("main", False))
        self.assertEqual("master", policy.confirm_default_branch("master", True))
        with self.assertRaises(BootstrapError) as ctx:
            policy.confirm_default_branch("master", False)
        self.assertIn("--confirm-master", str(ctx.exception) + ctx.exception.remedy)
        self.assertIn("master", str(ctx.exception))

    def test_permissions_check_allows_fine_grained_token_without_scopes_header(self) -> None:
        policy = self.policy()
        policy.verify_permissions(PermissionReport(push=True, admin=False, scopes=()))
        with self.assertRaises(BootstrapError) as ctx:
            policy.verify_permissions(PermissionReport(push=False, admin=False, scopes=()))
        remedy = ctx.exception.remedy
        self.assertIn("workflow", remedy)
        self.assertIn("repo", remedy)
        self.assertIn("Administration", remedy)
        self.assertIn("X-OAuth-Scopes", remedy)

    def test_non_git_and_non_github_preflight_errors(self) -> None:
        policy = self.policy()
        with self.assertRaises(BootstrapUsageError) as ctx:
            policy.require_git_root(Path("/tmp/not-repo"), None)
        self.assertIn("git", str(ctx.exception).lower())
        with self.assertRaises(BootstrapError) as ctx2:
            policy.require_github_repo(None)
        self.assertIn("GitHub", str(ctx2.exception))

    def test_asset_paths_accept_only_ci_bundle_and_reject_forbidden_files(self) -> None:
        policy = self.policy()
        good = {
            ".github/workflows/git-flow-lint.yml": "a",
            ".github/workflows/issue-branch-lifecycle.yml": "b",
            ".github/sagittarius/lifecycle.py": "c",
        }
        policy.check_asset_paths(good)
        for bad_rel in (
            "Makefile",
            "gitflow.toml",
            "python-rules.toml",
            "AGENTS.md",
            "CLAUDE.md",
            ".githooks/pre-commit",
            "scripts/run.sh",
            ".claude/settings.json",
            ".github/../../gitflow.toml",
            "/etc/passwd",
        ):
            with self.assertRaises(BootstrapError, msg=bad_rel):
                policy.check_asset_paths({**good, bad_rel: "x"})
        with self.assertRaises(BootstrapError):
            policy.check_asset_paths({".github/workflows/git-flow-lint.yml": "a"})

    def test_plan_steps_matrix_for_reentry_states(self) -> None:
        policy = self.policy()
        issue_open = IssueInfo(number=8, state="OPEN", url="https://github.com/o/r/issues/8")
        issue_closed = IssueInfo(number=8, state="CLOSED", url="https://github.com/o/r/issues/8")
        pr_open = PullRequestInfo(number=3, state=PullRequestState.OPEN, head="feature/issue-8-init", base="develop")
        pr_merged = PullRequestInfo(number=3, state=PullRequestState.MERGED, head="feature/issue-8-init", base="develop")
        pr_closed = PullRequestInfo(number=3, state=PullRequestState.CLOSED, head="feature/issue-8-init", base="develop")

        fresh = policy.plan_steps(issue_open, None, False)
        fresh_kinds = [s.kind for s in fresh]
        self.assertEqual(StepKind.PREPARE_BRANCH, fresh_kinds[0])
        self.assertLess(fresh_kinds.index(StepKind.PREPARE_BRANCH), fresh_kinds.index(StepKind.WRITE_ASSETS))
        self.assertLess(fresh_kinds.index(StepKind.WRITE_ASSETS), fresh_kinds.index(StepKind.COMMIT_ASSETS))
        self.assertLess(fresh_kinds.index(StepKind.COMMIT_ASSETS), fresh_kinds.index(StepKind.PUSH_BRANCH))
        self.assertLess(fresh_kinds.index(StepKind.PUSH_BRANCH), fresh_kinds.index(StepKind.ENSURE_PULL_REQUEST))
        self.assertLess(fresh_kinds.index(StepKind.ENSURE_PULL_REQUEST), fresh_kinds.index(StepKind.WAIT_REQUIRED_CHECK))
        self.assertLess(fresh_kinds.index(StepKind.WAIT_REQUIRED_CHECK), fresh_kinds.index(StepKind.MERGE_PULL_REQUEST))
        merge_i = fresh_kinds.index(StepKind.MERGE_PULL_REQUEST)
        life_i = fresh_kinds.index(StepKind.RUN_LIFECYCLE)
        del_i = fresh_kinds.index(StepKind.CONFIGURE_DELETE_ON_MERGE)
        rules_i = fresh_kinds.index(StepKind.ENSURE_RULESETS)
        self.assertLess(merge_i, life_i)
        self.assertLess(life_i, del_i)
        self.assertLess(del_i, rules_i)
        self.assertEqual(StepKind.FINALIZE_LOCAL, fresh_kinds[-1])

        open_pr_plan = [s.kind for s in policy.plan_steps(issue_open, pr_open, True)]
        self.assertIn(StepKind.WAIT_REQUIRED_CHECK, open_pr_plan)
        self.assertIn(StepKind.MERGE_PULL_REQUEST, open_pr_plan)
        self.assertFalse(policy.reuse_pull_request(None))
        self.assertTrue(policy.reuse_pull_request(pr_open))
        self.assertFalse(policy.reuse_pull_request(pr_closed))

        merged_plan = [s.kind for s in policy.plan_steps(issue_open, pr_merged, True)]
        self.assertNotIn(StepKind.PREPARE_BRANCH, merged_plan)
        self.assertNotIn(StepKind.ENSURE_PULL_REQUEST, merged_plan)
        self.assertNotIn(StepKind.MERGE_PULL_REQUEST, merged_plan)
        self.assertIn(StepKind.RUN_LIFECYCLE, merged_plan)
        self.assertIn(StepKind.ENSURE_RULESETS, merged_plan)

        converged = [s.kind for s in policy.plan_steps(issue_closed, pr_merged, False)]
        self.assertNotIn(StepKind.PREPARE_BRANCH, converged)
        self.assertNotIn(StepKind.ENSURE_PULL_REQUEST, converged)
        self.assertNotIn(StepKind.MERGE_PULL_REQUEST, converged)
        self.assertNotIn(StepKind.RUN_LIFECYCLE, converged)
        self.assertEqual(
            [StepKind.CONFIGURE_DELETE_ON_MERGE, StepKind.ENSURE_RULESETS, StepKind.FINALIZE_LOCAL],
            converged,
        )

    def test_check_result_failures_raise_actionable_bootstrap_error(self) -> None:
        policy = self.policy()
        policy.assert_check_passed(CheckResult(CheckState.SUCCESS, "ok"))
        with self.assertRaises(BootstrapError) as fail_ctx:
            policy.assert_check_passed(CheckResult(CheckState.FAILURE, "lint failed"))
        self.assertIn("git-flow", str(fail_ctx.exception))
        with self.assertRaises(BootstrapError) as timeout_ctx:
            policy.assert_check_passed(CheckResult(CheckState.PENDING, "timeout after 600s"))
        self.assertIn("timeout", str(timeout_ctx.exception).lower() + timeout_ctx.exception.remedy.lower())

    def test_ruleset_matching_and_diff_ignore_readonly_metadata(self) -> None:
        policy = self.policy()
        target = {
            "name": "protect-main-develop",
            "target": "branch",
            "enforcement": "active",
            "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        }
        target_json = target
        same_from_api = dict(target)
        same_from_api.update({
            "id": 42,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-02T00:00:00Z",
            "_links": {"self": {"href": "https://api.github.com/..."}},
        })
        self.assertFalse(policy.ruleset_needs_update(same_from_api, target_json))
        drifted = dict(same_from_api)
        drifted["enforcement"] = "evaluate"
        self.assertTrue(policy.ruleset_needs_update(drifted, target_json))

        summaries = [RulesetSummary(ruleset_id=42, name="protect-main-develop")]
        self.assertEqual(42, policy.match_ruleset_id("protect-main-develop", summaries))
        self.assertIsNone(policy.match_ruleset_id("restrict-branch-creation", summaries))

    def test_lifecycle_request_argv_is_list_form_without_shell_or_delete_branch(self) -> None:
        policy = self.policy()
        checkout = Path("/tmp/checkout dir")
        root = Path("/tmp/repo root")
        request = policy.lifecycle_request(
            checkout, ".github/sagittarius/lifecycle.py", 17, "o/r", root, "python3"
        )
        argv = SubprocessRunner().lifecycle_argv(request)
        self.assertEqual("python3", argv[0])
        self.assertEqual(str(checkout / ".github/sagittarius/lifecycle.py"), argv[1])
        self.assertEqual(["--pr", "17", "--repo", "o/r", "--root", str(root)], argv[2:])
        self.assertNotIn("--delete-branch", argv)
        self.assertFalse(any(";" in a or "&&" in a for a in argv))

    def test_classify_port_error_gives_workflow_and_ruleset_permission_remedies(self) -> None:
        policy = self.policy()
        push_err = BootstrapPortError(
            "git push",
            "remote: HTTP 403: refusing to allow an OAuth App to create or update workflow without scope",
            status_code=403,
            kind=PortErrorKind.PERMISSION_DENIED,
        )
        push_bootstrap_err = policy.classify_port_error(InitStage.PUSH, push_err)
        self.assertIn("workflow", push_bootstrap_err.remedy)
        self.assertIn("403", str(push_bootstrap_err) + push_bootstrap_err.remedy)

        rules_err = BootstrapPortError("gh api rulesets", "HTTP 403 Resource not accessible by integration", status_code=403)
        rules_bootstrap_err = policy.classify_port_error(InitStage.RULESETS, rules_err)
        self.assertIn("Administration", rules_bootstrap_err.remedy)


if __name__ == "__main__":
    unittest.main()
