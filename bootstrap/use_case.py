"""Use-case orchestration for repository Git Flow initialization.

Loads facts through ports -> asks BootstrapPolicy for plan/rules -> dispatches
step handlers through a StepKind-to-callable map -> updates RunContext and builds
an InitSummary. Never imports subprocess, file I/O, or concrete adapters.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from bootstrap.model import (
    AI_REVIEW_WORKFLOW_REL,
    DEVELOP_BRANCH,
    LIFECYCLE_SCRIPT_REL,
    LIFECYCLE_WORKFLOW_REL,
    LINT_WORKFLOW_REL,
    MERGE_METHOD_SQUASH,
    BootstrapError,
    BootstrapPolicy,
    BootstrapPortError,
    InitOptions,
    InitStage,
    InitStep,
    InitSummary,
    LocalInitSnapshot,
    ProgressCallback,
    PullRequestInfo,
    RunContext,
    StepKind,
)
from bootstrap.repository import (
    AssetCatalogPort,
    FlowGuard,
    GitHubPort,
    GitPort,
    ProcessRunner,
    RepoFiles,
    SecretGateStore,
)

T = TypeVar("T")
StepHandler = Callable[[RunContext], None]
AI_REVIEW_VERSION_MARKER_RE = re.compile(
    r"^#\s*sagittarius-ai-review-asset-version:\s*([^\s]+)\s*$", re.MULTILINE
)


class InitializeRepository:
    """Orchestrates the 9-step Git Flow initialization with idempotent reentry."""

    def __init__(
        self,
        git: GitPort,
        github: GitHubPort,
        catalog: AssetCatalogPort,
        files: RepoFiles,
        runner: ProcessRunner,
        guard: FlowGuard,
        progress: ProgressCallback | None = None,
        policy: BootstrapPolicy | None = None,
        secret_gate: SecretGateStore | None = None,
    ) -> None:
        self.git = git
        self.github = github
        self.catalog = catalog
        self.files = files
        self.runner = runner
        self.policy = policy if policy is not None else BootstrapPolicy(guard)
        self.progress = progress
        self.secret_gate = secret_gate
        self.handlers: dict[StepKind, StepHandler] = {
            StepKind.PREPARE_BRANCH: self._prepare_branch,
            StepKind.WRITE_ASSETS: self._write_assets,
            StepKind.COMMIT_ASSETS: self._commit_assets,
            StepKind.PUSH_BRANCH: self._push_branch,
            StepKind.ENSURE_PULL_REQUEST: self._ensure_pull_request,
            StepKind.WAIT_REQUIRED_CHECK: self._wait_required_check,
            StepKind.MERGE_PULL_REQUEST: self._merge_pull_request,
            StepKind.SYNC_DEVELOP: self._sync_develop,
            StepKind.RUN_LIFECYCLE: self._run_lifecycle,
            StepKind.CONFIGURE_DELETE_ON_MERGE: self._configure_delete_on_merge,
            StepKind.ENSURE_RULESETS: self._ensure_rulesets,
            StepKind.FINALIZE_LOCAL: self._finalize_local,
        }

    def execute(self, params: InitOptions) -> InitSummary:
        policy = self.policy
        root = policy.require_git_root(
            params.root,
            self._call(InitStage.PREFLIGHT, lambda: self.git.top_level(params.root)),
        )
        urls = self._call(InitStage.PREFLIGHT, lambda: self.git.remote_urls(root))
        repo = policy.require_github_repo(
            self._call(InitStage.PREFLIGHT, lambda: self.github.resolve_repo(urls))
        )
        self._call(InitStage.PREFLIGHT, self.github.check_auth)
        perm = self._call(InitStage.PREFLIGHT, lambda: self.github.permissions(repo))
        policy.verify_permissions(perm)
        self._emit(InitStage.PREFLIGHT, f"git 仓库（{root}）、GitHub remote（{repo}）与 gh 权限校验通过")
        secret_present = self._call(
            InitStage.PREFLIGHT,
            lambda: self.github.has_actions_secret(repo, policy.secret_name()),
        )
        was_secret_disabled = self.secret_gate.is_secret_disabled(repo) if self.secret_gate is not None else False
        if self.secret_gate is not None:
            self._call(
                InitStage.PREFLIGHT,
                lambda: self.secret_gate.set_secret_disabled(repo, not secret_present),
            )
        self._emit(
            InitStage.PREFLIGHT,
            f"ANTHROPIC_API_KEY secret {'已配置' if secret_present else '缺失（AI review 将保持禁用，资产照常部署）'}",
        )

        default_name, default_sha = self._call(
            InitStage.DEVELOP, lambda: self.github.default_branch(repo)
        )
        base_branch = policy.confirm_default_branch(default_name, params.confirm_master)
        develop_sha = self._call(
            InitStage.DEVELOP, lambda: self.github.remote_branch_sha(repo, policy.develop_branch)
        )
        develop_created = policy.needs_develop_ref(develop_sha)
        if develop_created:
            self._call(
                InitStage.DEVELOP,
                lambda: self.github.create_remote_ref(repo, policy.develop_ref(), default_sha),
            )
            self._emit(InitStage.DEVELOP, f"已从 {base_branch} ({default_sha[:12]}) 创建远端 develop ref")
        self._call(InitStage.DEVELOP, lambda: self.git.fetch_origin(root))
        self._emit(InitStage.DEVELOP, f"develop 已就绪（基分支 {base_branch}）")

        develop_branch = policy.develop_branch
        ai_rel = policy.ai_review_workflow_path()
        expected_files = policy.target_assets(self.catalog.target_files(), base_branch)
        has_lint_develop = self._call(
            InitStage.DEVELOP,
            lambda: self.github.default_branch_file_exists(repo, develop_branch, LINT_WORKFLOW_REL),
        )
        has_life_develop = self._call(
            InitStage.DEVELOP,
            lambda: self.github.default_branch_file_exists(repo, develop_branch, LIFECYCLE_WORKFLOW_REL),
        )
        actual_ai_develop = self._call(
            InitStage.DEVELOP,
            lambda: self.github.branch_file_content(repo, develop_branch, ai_rel),
        )
        ai_current = policy.ai_review_asset_is_current(actual_ai_develop, expected_files[ai_rel])
        default_ai_content = self._call(
            InitStage.DEVELOP,
            lambda: self.github.branch_file_content(repo, base_branch, ai_rel),
        )
        on_default = policy.ai_review_asset_is_current(
            default_ai_content, expected_files[ai_rel]
        )
        secret_cleared_now = was_secret_disabled and secret_present
        if policy.already_initialized_on_remote(
            develop_created, has_lint_develop, has_life_develop, ai_current
        ):
            return self._converge_remote_initialized(
                root,
                repo,
                base_branch,
                secret_present,
                on_default,
                secret_cleared_now,
            )

        existing_rels: set[str] = set()
        for rel in expected_files:
            if rel == ai_rel:
                continue
            present = (
                has_lint_develop
                if rel == LINT_WORKFLOW_REL
                else has_life_develop
                if rel == LIFECYCLE_WORKFLOW_REL
                else self._call(
                    InitStage.ASSETS,
                    lambda rel=rel: self.github.default_branch_file_exists(repo, develop_branch, rel),
                )
            )
            if present:
                existing_rels.add(rel)
        files_to_write = policy.select_files_to_update(expected_files, existing_rels, ai_current)
        policy.check_asset_paths(expected_files)

        issue_candidates = self._call(
            InitStage.ISSUE, lambda: self.github.issue_candidates(repo, policy.issue_marker())
        )
        issue = policy.select_open_issue(issue_candidates)
        issue_created = issue is None
        if issue is None:
            issue = self._call(
                InitStage.ISSUE,
                lambda: self.github.create_issue(repo, policy.issue_title(), policy.issue_body()),
            )
        branch = policy.feature_branch(issue.number)
        policy.verify_branch(branch, InitStage.BRANCH)
        self._emit(
            InitStage.ISSUE,
            f"初始化 issue #{issue.number}（{'本次新建' if issue_created else '复用既有'}），分支 {branch}",
        )

        pull_request = policy.select_pull_request(self._call(
            InitStage.PULL_REQUEST,
            lambda: self.github.pull_request_candidates(repo, branch, policy.develop_branch),
        ))
        remote_branch_present = (
            self._call(InitStage.BRANCH, lambda: self.github.remote_branch_sha(repo, branch))
            is not None
        )

        run = RunContext(
            params=params,
            root=root,
            repo=repo,
            base_branch=base_branch,
            default_sha=default_sha,
            issue=issue,
            branch=branch,
            pull_request=pull_request,
            ai_review_secret_present=secret_present,
            ai_review_on_default_branch=on_default,
            secret_disable_cleared=secret_cleared_now,
            asset_files=dict(files_to_write),
            develop_created=develop_created,
            remote_branch_present=remote_branch_present,
            issue_created=issue_created,
        )
        plan = policy.plan_steps(
            run.issue, run.pull_request, run.remote_branch_present, needs_asset_update=True
        )
        try:
            for step in plan:
                self._run_step(step, run)
        finally:
            if run.worktree is not None:
                self._cleanup_worktree(run.root, run.worktree)
                run.worktree = None

        self._emit(InitStage.DONE, "Git Flow 初始化完成（或已幂等收敛）")
        return self._build_summary(run)

    def _run_step(self, step: InitStep, run: RunContext) -> None:
        self._emit(step.stage, step.label)
        self.handlers[step.kind](run)
        run.steps_run.append(step.kind.value)

    def _feature_dir(self, run: RunContext) -> Path:
        return run.worktree if run.worktree is not None else run.root

    def _prepare_branch(self, run: RunContext) -> None:
        base_ref = f"origin/{self.policy.develop_branch}"
        run.worktree = self._call(
            InitStage.BRANCH,
            lambda: self.git.prepare_feature_checkout(run.root, run.branch, base_ref),
        )

    def _write_assets(self, run: RunContext) -> None:
        checkout = self._feature_dir(run)
        files_map = dict(run.asset_files)
        self.policy.check_asset_paths(files_map, require_lifecycle=False)
        self._call(InitStage.ASSETS, lambda: self.files.write_files(checkout, files_map))
        run.files_written = len(files_map)

    def _commit_assets(self, run: RunContext) -> None:
        checkout = self._feature_dir(run)
        message = self.policy.commit_message(run.issue.number)
        self.policy.verify_commit(run.branch, message, InitStage.COMMIT)
        self._call(
            InitStage.COMMIT,
            lambda: self.git.stage_and_commit(checkout, sorted(run.asset_files), message),
        )

    def _push_branch(self, run: RunContext) -> None:
        checkout = self._feature_dir(run)
        self.policy.verify_push(run.branch, InitStage.PUSH)
        self._call(InitStage.PUSH, lambda: self.git.push_branch(checkout, run.branch))

    def _ensure_pull_request(self, run: RunContext) -> None:
        base = self.policy.develop_branch
        body = self.policy.pr_body(run.issue.number)
        title = self.policy.pr_title(run.issue.number)
        self.policy.verify_pull_request(run.branch, base, body, InitStage.PULL_REQUEST)
        candidates = self._call(
            InitStage.PULL_REQUEST,
            lambda: self.github.pull_request_candidates(run.repo, run.branch, base),
        )
        existing = self.policy.select_pull_request(candidates)
        if self.policy.reuse_pull_request(existing) and existing is not None:
            run.pull_request = existing
            return
        run.pull_request = self._call(
            InitStage.PULL_REQUEST,
            lambda: self.github.create_pull_request(run.repo, run.branch, base, title, body),
        )
        run.pr_created = True

    def _require_pr(self, run: RunContext, stage: InitStage) -> PullRequestInfo:
        if run.pull_request is None:
            raise BootstrapError(stage, "内部状态缺少已解析的 PR 编号", remedy="重跑 init 以重新解析 PR。")
        return run.pull_request

    def _wait_required_check(self, run: RunContext) -> None:
        pr = self._require_pr(run, InitStage.CHECKS)
        for check_name in self.policy.required_check_names():
            result = self._call(
                InitStage.CHECKS,
                lambda check_name=check_name: self.github.wait_for_check(
                    run.repo,
                    pr.number,
                    check_name,
                    run.params.timeout_seconds,
                    run.params.poll_interval_seconds,
                ),
            )
            self.policy.assert_check_passed(result, check_name)

    def _merge_pull_request(self, run: RunContext) -> None:
        pr = self._require_pr(run, InitStage.MERGE)
        self.policy.verify_merge(
            run.branch, self.policy.develop_branch, MERGE_METHOD_SQUASH, False, InitStage.MERGE
        )
        cwd = self._feature_dir(run)
        self._call(
            InitStage.MERGE,
            lambda: self.github.merge_pull_request(
                run.repo, pr.number, MERGE_METHOD_SQUASH, cwd
            ),
        )
        run.merged_now = True
        run.pull_request = pr.mark_merged()

    def _sync_develop(self, run: RunContext) -> None:
        self._call(InitStage.SYNC, lambda: self.git.fetch_origin(run.root))
        self._call(
            InitStage.SYNC,
            lambda: self.git.sync_local_develop(run.root, self.policy.develop_branch),
        )

    def _run_lifecycle(self, run: RunContext) -> None:
        pr = self._require_pr(run, InitStage.LIFECYCLE)
        develop_ref = f"origin/{self.policy.develop_branch}"
        checkout = self._call(
            InitStage.LIFECYCLE,
            lambda: self.git.prepare_develop_checkout(run.root, develop_ref),
        )
        try:
            present = self._call(
                InitStage.LIFECYCLE,
                lambda: self.files.exists(checkout, LIFECYCLE_SCRIPT_REL),
            )
            if not present:
                raise BootstrapError(
                    InitStage.LIFECYCLE,
                    f"本地 develop 检出缺少已落盘的 {LIFECYCLE_SCRIPT_REL}，无法补跑生命周期",
                    remedy="确认 init PR 已 squash 合入 develop 且远端 develop 包含 runner 资产后重跑 init。",
                )
            request = self.policy.lifecycle_request(
                checkout,
                LIFECYCLE_SCRIPT_REL,
                pr.number,
                run.repo,
                run.root,
                run.params.python_executable,
            )
            result = self._call(
                InitStage.LIFECYCLE, lambda: self.runner.run_lifecycle(request)
            )
            if result.returncode != 0:
                stderr_text = result.stderr.decode("utf-8", errors="replace").strip()[-2000:]
                raise BootstrapError(
                    InitStage.LIFECYCLE,
                    f"生命周期本地补跑返回非零退出码 {result.returncode}: {stderr_text}",
                    remedy="检查 gh 登录与 issue/PR 写权限后重跑 init；生命周期脚本幂等，可安全重跑补关 issue 与清理远端短期分支。",
                )
        finally:
            self._cleanup_worktree(run.root, checkout)

    def _configure_delete_on_merge(self, run: RunContext) -> None:
        self._call(
            InitStage.SETTINGS,
            lambda: self.github.set_delete_branch_on_merge(run.repo, False),
        )

    def _ensure_rulesets(self, run: RunContext) -> None:
        created, updated = self._sync_rulesets(run.repo, run.base_branch)
        run.rulesets_created.extend(created)
        run.rulesets_updated.extend(updated)

    def _sync_rulesets(self, repo: str, main_role_branch: str) -> tuple[list[str], list[str]]:
        desired = self.catalog.ruleset_mappings(main_role_branch)
        summaries = self._call(
            InitStage.RULESETS, lambda: self.github.list_rulesets(repo)
        )
        created: list[str] = []
        updated: list[str] = []
        for name, body in desired.items():
            ruleset_id = self.policy.match_ruleset_id(name, summaries)
            if ruleset_id is None:
                self._call(
                    InitStage.RULESETS,
                    lambda body=body: self.github.create_ruleset(repo, body),
                )
                created.append(name)
                continue
            details = self._call(
                InitStage.RULESETS,
                lambda ruleset_id=ruleset_id: self.github.get_ruleset(repo, ruleset_id),
            )
            if self.policy.ruleset_needs_update(details.body, body):
                self._call(
                    InitStage.RULESETS,
                    lambda ruleset_id=ruleset_id, body=body: self.github.update_ruleset(
                        repo, ruleset_id, body
                    ),
                )
                updated.append(name)
        return created, updated

    def _converge_remote_initialized(
        self,
        root: Path,
        repo: str,
        base_branch: str,
        secret_present: bool = True,
        ai_review_on_default_branch: bool = True,
        secret_disable_cleared: bool = False,
    ) -> InitSummary:
        note = self._call(
            InitStage.SYNC, lambda: self.git.sync_local_develop(root, self.policy.develop_branch)
        )
        self._call(
            InitStage.SETTINGS,
            lambda: self.github.set_delete_branch_on_merge(repo, False),
        )
        created, updated = self._sync_rulesets(repo, base_branch)
        self._emit(InitStage.DONE, "远端 develop 已含 Git Flow workflow 与最新 AI review 资产，幂等同步本地 develop 与保护规则完成")
        return InitSummary(
            root=root,
            repo=repo,
            default_branch=base_branch,
            develop_created=False,
            issue_number=0,
            branch="",
            pull_request_number=0,
            pull_request_url="",
            merged_now=False,
            files_written=0,
            rulesets_created=tuple(created),
            rulesets_updated=tuple(updated),
            steps=("develop", "settings", "rulesets", "sync"),
            ai_review_secret_present=secret_present,
            ai_review_workflow_latest=True,
            ai_review_on_default_branch=ai_review_on_default_branch,
            secret_disable_cleared=secret_disable_cleared,
            notes=(
                "远端 develop 已包含两个标准 workflow 与最新 AI review 资产：跳过重复 init issue/分支/PR，已同步本地 develop 与仓库保护设置。",
                note,
            ),
        )

    def _finalize_local(self, run: RunContext) -> None:
        note = self._call(
            InitStage.SYNC,
            lambda: self.git.sync_local_develop(run.root, self.policy.develop_branch),
        )
        run.notes.append(f"本地 develop 已同步到合并后的 origin/develop；用户原工作分支未切换（{note}）")
        if run.worktree is not None:
            self._cleanup_worktree(run.root, run.worktree)
            run.worktree = None
        run.notes.append(
            "本地 feature 分支引用保留以避免触碰 worktree/分支删除保护；远端短期分支由生命周期脚本清理。"
        )

    def _cleanup_worktree(self, root: Path, checkout: Path) -> None:
        try:
            self.git.remove_worktree(root, checkout)
        except (BootstrapPortError, BootstrapError):
            pass

    def _build_summary(self, run: RunContext) -> InitSummary:
        pr = run.pull_request
        return InitSummary(
            root=run.root,
            repo=run.repo,
            default_branch=run.base_branch,
            develop_created=run.develop_created,
            issue_number=run.issue.number,
            branch=run.branch,
            pull_request_number=pr.number if pr is not None else 0,
            pull_request_url=pr.url if pr is not None else "",
            merged_now=run.merged_now,
            files_written=run.files_written,
            rulesets_created=tuple(run.rulesets_created),
            rulesets_updated=tuple(run.rulesets_updated),
            steps=tuple(run.steps_run),
            notes=tuple(run.notes),
            ai_review_secret_present=run.ai_review_secret_present,
            ai_review_workflow_latest=True,
            ai_review_on_default_branch=run.ai_review_on_default_branch,
            secret_disable_cleared=run.secret_disable_cleared,
        )

    def _emit(self, stage: InitStage, message: str) -> None:
        if self.progress is not None:
            self.progress(stage, message)

    def _call(self, stage: InitStage, fn: Callable[[], T]) -> T:
        try:
            return fn()
        except BootstrapPortError as exc:
            raise self.policy.classify_port_error(stage, exc) from exc


class LocalInitProbe:
    """Pure local read-only probe for SessionStart / automatic-init checks (for #9)."""

    def __init__(self, git: GitPort, files: RepoFiles) -> None:
        self.git = git
        self.files = files

    def inspect(self, root: Path) -> LocalInitSnapshot:
        try:
            top = self.git.top_level(root)
            if top is None:
                return LocalInitSnapshot(False, False, False, False)
            has_develop = self.git.local_branch_exists(top, DEVELOP_BRANCH)
            develop_ref = f"refs/heads/{DEVELOP_BRANCH}"
            has_lint = self.files.exists(top, LINT_WORKFLOW_REL) or (
                has_develop and self.git.ref_file_exists(top, develop_ref, LINT_WORKFLOW_REL)
            )
            has_lifecycle = self.files.exists(top, LIFECYCLE_WORKFLOW_REL) or (
                has_develop and self.git.ref_file_exists(top, develop_ref, LIFECYCLE_WORKFLOW_REL)
            )
            has_ai_worktree = self.files.exists(top, AI_REVIEW_WORKFLOW_REL)
            has_ai = has_ai_worktree or (
                has_develop and self.git.ref_file_exists(top, develop_ref, AI_REVIEW_WORKFLOW_REL)
            )
            ai_version: str | None = None
            if has_ai_worktree:
                text = self.files.read_text(top, AI_REVIEW_WORKFLOW_REL)
                if text is not None:
                    match = AI_REVIEW_VERSION_MARKER_RE.search(text)
                    if match:
                        ai_version = match.group(1)
            return LocalInitSnapshot(
                is_git_repo=True,
                has_develop=has_develop,
                has_lint_workflow=has_lint,
                has_lifecycle_workflow=has_lifecycle,
                has_ai_review_workflow=has_ai,
                ai_review_asset_version=ai_version,
            )
        except BootstrapPortError:
            return LocalInitSnapshot(False, False, False, False)
