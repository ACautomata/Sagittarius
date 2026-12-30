"""Use cases orchestrating Sagittarius AI review loop ports.

`InspectReviewStatus` is strictly read-only: it loads local cursor snapshots via
shared-lock reads, queries GitHub read-only endpoints and local read-only git
state, then delegates all convergence, classification, consistency, target
selection, and snapshot drift rules to `ReviewPolicy` and domain models. It never
persists loop state, writes leases, posts comments, or mutates labels.

`EnsureReviewSubscription` is the shared exact-once subscription use case reused by
`AttachReviewLoop` (#16), later auto-detect, draft `pending` -> ready activation,
and explicit `resume` (#19/#20/#21).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from review.model import (
    ALWAYS_COMMAND,
    REVIEW_COMMAND,
    STOP_COMMAND,
    AutoDetectPolicy,
    AutoRegisterQuery,
    AutoRegisterReport,
    PrepareGateFacts,
    PrepareQuery,
    PrepareReport,
    ReviewFixPolicy,
    VerificationInputs,
    VerificationPlan,
    VerificationPolicy,
    AttachQuery,
    AttachReport,
    CommandExecutionRecord,
    VerifyGateFacts,
    VerifyQuery,
    VerifyReport,
    VerificationOutcomeKind,
    BranchMappingFacts,
    LedgerCodec,
    LedgerStatus,
    LoopStatus,
    LoopStoreSnapshot,
    PauseReason,
    ReviewAssetInfo,
    ReviewError,
    ReviewIdentity,
    ReviewError,
    ReviewLedger,
    ReviewLoop,
    ReviewPolicy,
    ReviewPortError,
    ReviewPortErrorKind,
    ReviewPr,
    ReviewPublishPolicy,
    PublishGateFacts,
    PublishQuery,
    PublishReport,
    ReviewStateCorruptedError,
    ReviewStandardSnapshot,
    ReviewUsageError,
    StatusQuery,
    StatusReport,
    StopQuery,
    StopReport,
    SubscriptionOutcome,
    SubscriptionPlanKind,
    IssueComment,
    AttachStopPolicy,
    PR_URL_RE,
    ReviewWaitPolicy,
    WaitActionKind,
    WaitDecision,
    WaitQuery,
    WaitReport,
    DEFAULT_BOT_LOGIN,
    HumanSignalAssessment,
    ResumeGateFacts,
    ResumeQuery,
    ResumeReport,
    ResumePolicy,
    ReconcileQuery,
    ReconcileReport,
    ReviewLifecyclePolicy,
    SessionEndQuery,
    SessionEndReport,
    SESSION_CLOSED_COST_NOTICE,
)
from review.repository import (
    BoundedWaitPort,
    Clock,
    LocalReadinessPort,
    LoopStateStore,
    PublishGatePort,
    ReviewAssetPort,
    ReviewGitHubPort,
    ReviewGitPort,
    ReviewPublishGitPort,
    SecretGatePort,
    Sleeper,
    VerificationFilePort,
    VerificationProcessPort,
    WaitLockPort,
)


class InspectReviewStatus:
    """Read-only `review status` use case."""

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        readiness: LocalReadinessPort,
        secret_gate: SecretGatePort,
        assets: ReviewAssetPort,
        policy: ReviewPolicy | None = None,
        codec: LedgerCodec | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.readiness = readiness
        self.secret_gate = secret_gate
        self.assets = assets
        self.policy = policy or ReviewPolicy()
        self.codec = codec or LedgerCodec()

    def execute(self, query: StatusQuery) -> StatusReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")

        readiness = self.readiness.inspect_local(root)
        current_branch = self.git.current_branch(root)
        local_head = self.git.head_sha(root)
        dirty_count = len(self.git.dirty_entries(root))
        origin_repo = self.policy.resolve_repo(self.git.remote_urls(root))

        state_error = ""
        exit_code = 0
        try:
            store_snap = self.store.snapshot()
        except ReviewStateCorruptedError as exc:
            store_snap = LoopStoreSnapshot()
            state_error = str(exc)
            exit_code = 1

        resolution = self.policy.resolve_query_target(
            store_snap,
            query.session_id,
            query.selector,
            origin_repo,
            root,
            current_branch,
        )
        loop = resolution.loop
        target_repo = resolution.target.repo or origin_repo or (loop.repo if loop else "")
        secret_disabled = self.secret_gate.is_secret_disabled(target_repo) if target_repo else False

        if resolution.target.number is None or not target_repo:
            return StatusReport(
                root=root,
                repo=target_repo,
                origin_repo=origin_repo,
                session_id=query.session_id,
                readiness=readiness,
                secret_disabled=secret_disabled,
                resolution=resolution,
                pr=None,
                current_branch=current_branch,
                local_head=local_head,
                dirty_count=dirty_count,
                context=self.policy.check_context(None, query.session_id, root, current_branch, local_head, ""),
                sticky_comment=None,
                ledger=None,
                assessment=self.policy.assess_ledger(None, "", loop.head_sha if loop else None),
                effective_model=self.policy.effective_model(None, self.assets.info().default_review_model),
                model_variable=self.assets.info().review_model_variable,
                default_model=self.assets.info().default_review_model,
                snapshot_now=None,
                snapshot_stored=loop.standard_snapshot if loop else None,
                snapshot_drift=(),
                required_checks=(),
                other_checks=(),
                activity=None,
                merge_overview_lines=(),
                subscription_label=self.policy.subscription_label_name,
                state_error=state_error,
                exit_code=exit_code,
            )

        pr = self.github.pull_request(target_repo, resolution.target.query_arg())
        identity = self.github.review_identity(target_repo)
        comments = self.github.issue_comments(target_repo, pr.number)
        sticky, ledger = self._select_and_decode(comments, identity)
        context_loop = self._loop_for_pr(loop, pr, target_repo)
        expected_head = context_loop.head_sha if context_loop else None
        assessment = self.policy.assess_ledger(ledger, pr.head_sha, expected_head)
        checks = self.github.pr_checks(target_repo, pr.number)
        required_checks, other_checks = self.policy.partition_checks(checks)
        threads = self.github.review_threads(target_repo, pr.number)
        activity = self.policy.activity_overview(pr.reviews, threads, identity)
        merge_lines = tuple(
            self.policy.merge_overview_lines(pr, required_checks, other_checks, activity)
        )

        snapshot_now, effective_model, model_var, default_model = self._current_snapshot(pr, target_repo)
        snapshot_stored = context_loop.standard_snapshot if context_loop else None
        drift = snapshot_now.diff(snapshot_stored) if snapshot_stored is not None else ()
        context = self.policy.check_context(
            context_loop, query.session_id, root, current_branch, local_head, pr.head_sha
        )
        return StatusReport(
            root=root,
            repo=target_repo,
            origin_repo=origin_repo,
            session_id=query.session_id,
            readiness=readiness,
            secret_disabled=secret_disabled,
            resolution=resolution,
            pr=pr,
            current_branch=current_branch,
            local_head=local_head,
            dirty_count=dirty_count,
            context=context,
            sticky_comment=sticky,
            ledger=ledger,
            assessment=assessment,
            effective_model=effective_model,
            model_variable=model_var,
            default_model=default_model,
            snapshot_now=snapshot_now,
            snapshot_stored=snapshot_stored,
            snapshot_drift=drift,
            required_checks=required_checks,
            other_checks=other_checks,
            activity=activity,
            merge_overview_lines=merge_lines,
            subscription_label=self.policy.subscription_label_name,
            state_error=state_error,
            exit_code=exit_code,
        )

    @staticmethod
    def _loop_for_pr(loop: ReviewLoop | None, pr: ReviewPr, target_repo: str) -> ReviewLoop | None:
        if loop is None:
            return None
        if loop.pr_number != pr.number or loop.repo != target_repo:
            return None
        return loop

    def _select_and_decode(
        self, comments: list[IssueComment], identity: ReviewIdentity
    ) -> tuple[IssueComment | None, ReviewLedger | None]:
        sticky = self.codec.select_sticky_comment(comments, identity)
        ledger = self.codec.decode_body(sticky.body) if sticky is not None else None
        return sticky, ledger

    def _current_snapshot(
        self, pr: ReviewPr, target_repo: str
    ) -> tuple[ReviewStandardSnapshot, str, str, str]:
        asset_info = self.assets.info()
        model_var = asset_info.review_model_variable or self.policy.model_variable_name
        default_model = asset_info.default_review_model
        override = self.github.repo_variable(target_repo, model_var)
        rules_text = self.github.file_text(target_repo, pr.base_branch, self.policy.rules_file_name)
        if rules_text is None:
            default_branch = self.github.default_branch(target_repo)
            if default_branch and default_branch != pr.base_branch:
                rules_text = self.github.file_text(
                    target_repo, default_branch, self.policy.rules_file_name
                )
        snapshot = self.policy.build_snapshot(
            asset_info.action_sha, override, default_model, rules_text
        )
        return snapshot, snapshot.review_model, model_var, default_model


class EnsureReviewSubscription:
    """Shared exact-once `@claude review always` + `claude-review:auto` label use case.

    Contract for reuse by `attach`, auto-detection, draft `pending` -> ready, and `resume`:
    - Never runs on terminal, `paused` (explicit `resume` must transition first), or
      externally stopped loops.
    - Uses `loop.subscription_requested` as durable intent marker persisted before
      posting, so `@claude review always` is sent at most once per loop.
    - Posts one exact single-line top-level comment via the user's `gh` identity,
      observes label read-only over a bounded Clock/Sleeper window, then directly
      ensures the label via the PR label API only when the comment command was
      accepted but `issue_comment` did not add the label.
    - On missing `write`/`maintain`/`admin` author permission or HTTP 403 on comment
      or label writes, transitions the loop to `paused(command-permission-denied)`
      and stops without retry storms.
    """

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        clock: Clock,
        sleeper: Sleeper,
        rules: AttachStopPolicy | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.clock = clock
        self.sleeper = sleeper
        self.rules = rules or AttachStopPolicy()

    def execute(self, loop: ReviewLoop, viewer_role: str) -> SubscriptionOutcome:
        label = self.rules.subscription_label_name
        label_present = False
        if loop.subscription_requested:
            pr_now = self.github.pull_request(loop.repo, str(loop.pr_number))
            label_present = pr_now.has_label(label)
        plan = self.rules.plan_subscription(loop, label_present)

        if plan == SubscriptionPlanKind.REFUSE:
            return SubscriptionOutcome(
                loop=loop,
                established=False,
                comment_sent=False,
                label_present=False,
                reason=self.rules.subscription_refusal_reason(loop, label_present),
            )
        if plan == SubscriptionPlanKind.NOOP_SUBSCRIBED:
            if loop.status == LoopStatus.PENDING:
                loop.start_watching(self.clock.now(), self.rules.review_policy.wait_budget_seconds)
                self.store.save_loop(loop)
            return SubscriptionOutcome(
                loop=loop,
                established=True,
                comment_sent=False,
                label_present=True,
                reason="订阅意图标记已存在且远端 label 已在，未重复发送 always 评论",
            )
        if plan == SubscriptionPlanKind.ENSURE_LABEL_ONLY:
            return self._compensate_label_and_watch(loop)

        if not self.rules.author_has_command_permission(viewer_role):
            loop.pause(PauseReason.COMMAND_PERMISSION_DENIED, self.clock.now())
            self.store.save_loop(loop)
            return SubscriptionOutcome(
                loop=loop,
                established=False,
                comment_sent=False,
                label_present=False,
                permission_denied=True,
                reason=(
                    f"评论作者权限为 {viewer_role or '未知'}，Action 仅接受 write/maintain/admin 权限的非 bot 作者评论命令；"
                    "请将当前 gh 账号加入仓库 write/maintain/admin 权限后再重试，本工具绝不重试轰炸"
                ),
            )

        loop.request_subscription(self.clock.now())
        self.store.save_loop(loop)

        try:
            self.github.post_comment(loop.repo, loop.pr_number, ALWAYS_COMMAND)
        except ReviewPortError as exc:
            if self.rules.is_definitive_comment_rejection(exc):
                loop.note_subscription_comment_rejected(self.clock.now())
            if self.rules.is_permission_denied_error(exc):
                loop.pause(PauseReason.COMMAND_PERMISSION_DENIED, self.clock.now())
                self.store.save_loop(loop)
                return SubscriptionOutcome(
                    loop=loop,
                    established=False,
                    comment_sent=False,
                    label_present=False,
                    permission_denied=True,
                    reason=self._permission_message(viewer_role, f"发送订阅评论返回权限错误: {exc}"),
                )
            return SubscriptionOutcome(
                loop=loop,
                established=False,
                comment_sent=False,
                label_present=False,
                reason=f"发送订阅评论失败（未重试，订阅意图已记录防重）: {exc}",
            )

        if self._observe_label_added(loop.repo, loop.pr_number):
            loop.start_watching(self.clock.now(), self.rules.review_policy.wait_budget_seconds)
            self.store.save_loop(loop)
            return SubscriptionOutcome(
                loop=loop,
                established=True,
                comment_sent=True,
                label_present=True,
            )

        return self._ensure_label_after_comment(loop, viewer_role, comment_sent=True)

    def _compensate_label_and_watch(self, loop: ReviewLoop) -> SubscriptionOutcome:
        label = self.rules.subscription_label_name
        try:
            self.github.add_label(loop.repo, loop.pr_number, label)
            pr_now = self.github.pull_request(loop.repo, str(loop.pr_number))
            present = pr_now.has_label(label)
        except ReviewPortError as exc:
            if self.rules.is_permission_denied_error(exc):
                loop.pause(PauseReason.COMMAND_PERMISSION_DENIED, self.clock.now())
                self.store.save_loop(loop)
                return SubscriptionOutcome(
                    loop=loop,
                    established=False,
                    comment_sent=False,
                    label_present=False,
                    permission_denied=True,
                    reason=self._permission_message("", f"补偿性补齐 label 失败: {exc}"),
                )
            return SubscriptionOutcome(
                loop=loop, established=False, comment_sent=False, label_present=False, reason=str(exc)
            )
        if present:
            loop.start_watching(self.clock.now(), self.rules.review_policy.wait_budget_seconds)
            self.store.save_loop(loop)
            return SubscriptionOutcome(
                loop=loop, established=True, comment_sent=False, label_present=True, label_fallback_used=True
            )
        loop.pause(PauseReason.COMMAND_PERMISSION_DENIED, self.clock.now())
        self.store.save_loop(loop)
        return SubscriptionOutcome(
            loop=loop,
            established=False,
            comment_sent=False,
            label_present=False,
            permission_denied=True,
            reason=f"{label} label 无法确保存在（补偿性 label 写入后仍未在 PR 上）",
        )

    def _ensure_label_after_comment(
        self, loop: ReviewLoop, viewer_role: str, comment_sent: bool
    ) -> SubscriptionOutcome:
        label = self.rules.subscription_label_name
        try:
            self.github.add_label(loop.repo, loop.pr_number, label)
        except ReviewPortError as exc:
            if self.rules.is_permission_denied_error(exc):
                loop.pause(PauseReason.COMMAND_PERMISSION_DENIED, self.clock.now())
                self.store.save_loop(loop)
                return SubscriptionOutcome(
                    loop=loop,
                    established=False,
                    comment_sent=comment_sent,
                    label_present=False,
                    permission_denied=True,
                    label_fallback_used=True,
                    reason=self._permission_message(viewer_role, f"直接补 label 返回权限错误: {exc}"),
                )
            return SubscriptionOutcome(
                loop=loop,
                established=False,
                comment_sent=comment_sent,
                label_present=False,
                label_fallback_used=True,
                reason=f"直接补 label 失败: {exc}",
            )
        pr_after = self.github.pull_request(loop.repo, str(loop.pr_number))
        if pr_after.has_label(label):
            loop.start_watching(self.clock.now(), self.rules.review_policy.wait_budget_seconds)
            self.store.save_loop(loop)
            return SubscriptionOutcome(
                loop=loop,
                established=True,
                comment_sent=comment_sent,
                label_present=True,
                label_fallback_used=True,
            )
        loop.pause(PauseReason.COMMAND_PERMISSION_DENIED, self.clock.now())
        self.store.save_loop(loop)
        return SubscriptionOutcome(
            loop=loop,
            established=False,
            comment_sent=comment_sent,
            label_present=False,
            permission_denied=True,
            label_fallback_used=True,
            reason=f"{label} label 在兜底补齐后仍未能确认存在（疑似 label 写权限不足）",
        )

    def _observe_label_added(self, repo: str, pr_number: int) -> bool:
        label = self.rules.subscription_label_name
        deadline = self.clock.now() + self.rules.label_observe_timeout_seconds
        while True:
            try:
                pr_now = self.github.pull_request(repo, str(pr_number))
                if pr_now.has_label(label):
                    return True
            except ReviewPortError:
                pass
            now = self.clock.now()
            if self.rules.observation_expired(now, deadline):
                return False
            delay = min(self.rules.label_poll_interval_seconds, max(0.0, deadline - now))
            if delay <= 0:
                return False
            self.sleeper.sleep(delay)

    @staticmethod
    def _permission_message(role: str, detail: str) -> str:
        role_txt = f"（当前角色={role}）" if role else ""
        return (
            f"{detail}；需要评论/label 作者具备仓库 write/maintain/admin 权限{role_txt}（或 fine-grained Issues/Pull requests: Write），"
            "已暂停为 command-permission-denied，不重试轰炸"
        )


class AttachReviewLoop:
    """Explicit `review attach` use case: pre-write validation -> atomic slot takeover -> subscription."""

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        secret_gate: SecretGatePort,
        assets: ReviewAssetPort,
        clock: Clock,
        sleeper: Sleeper,
        rules: AttachStopPolicy | None = None,
        subscription: EnsureReviewSubscription | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.secret_gate = secret_gate
        self.assets = assets
        self.clock = clock
        self.sleeper = sleeper
        self.rules = rules or AttachStopPolicy()
        self.subscription = subscription or EnsureReviewSubscription(
            store, github, clock, sleeper, self.rules
        )

    def execute(self, query: AttachQuery) -> AttachReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")
        session_id = query.session_id.strip()
        if not session_id:
            raise ReviewUsageError("缺少根 session_id：请传 --session-id 或在 Claude 会话环境变量下执行")

        origin_repo = self.rules.resolve_repo(self.git.remote_urls(root))
        target = self.rules.parse_attach_selector(query.selector, origin_repo)
        target_repo = target.repo

        def reject(
            failures: tuple[str, ...],
            notes: tuple[str, ...] = (),
            pr: ReviewPr | None = None,
            code: int = 1,
        ) -> AttachReport:
            return self._failure_report(
                code, target_repo, pr, query.session_id, str(root), failures, notes
            )

        identity: ReviewIdentity
        try:
            identity = self.github.check_auth()
            viewer_role = self.github.viewer_permission(target_repo, identity.viewer_login)
        except ReviewPortError as exc:
            hint = "请先运行 `gh auth login` 完成 gh 认证后重试。" if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED else ""
            return reject((f"gh 认证或仓库权限不可用: {exc}",), (hint,) if hint else ())

        if self.secret_gate.is_secret_disabled(target_repo):
            return reject(
                ("仓库存在「缺 ANTHROPIC_API_KEY secret 禁用」标记，AI review 当前禁用，attach 拒绝订阅",),
                (
                    "请由仓库管理员在 GitHub Settings -> Secrets and variables -> Actions 自行配置 ANTHROPIC_API_KEY（切勿在对话粘贴 API key），"
                    "随后重跑 `init` 清除禁用标记再 attach。",
                    "本次未发送订阅评论、未改 label、未启动 watcher。",
                ),
            )

        try:
            pr = self.github.pull_request(target_repo, target.query_arg())
        except ReviewPortError as exc:
            return reject((f"目标 PR 不存在或无法读取（state==OPEN 校验未通过）: {exc}",))

        pr_rejections = self.rules.pr_attach_rejections(pr, target_repo, origin_repo or "")
        if origin_repo is None:
            pr_rejections = (*pr_rejections, "本地 origin remote 不是可识别的 GitHub 仓库，无法确认同仓库边界")
        if pr_rejections:
            return reject(pr_rejections, pr=pr)

        current_branch = self.git.current_branch(root)
        local_head = self.git.head_sha(root)
        dirty = self.git.dirty_entries(root)
        local_for_facts = current_branch
        facts = BranchMappingFacts(
            local_branch=local_for_facts,
            local_head=local_head,
            upstream_remote=self.git.branch_remote(root, current_branch) if current_branch else None,
            upstream_merge_ref=self.git.branch_merge_ref(root, current_branch) if current_branch else None,
            remote_tracking_sha=self.git.remote_tracking_sha(root, pr.head_branch) if pr.head_branch else None,
        )
        mapping_rej = self.rules.branch_mapping_rejection(pr, facts)
        ctx_failures: list[str] = []
        if mapping_rej:
            ctx_failures.append(mapping_rej)
        ctx_failures.extend(self.rules.workspace_context_rejections(pr, facts, dirty))
        if ctx_failures:
            return reject(tuple(ctx_failures), pr=pr)

        try:
            snap_now = self._current_snapshot(pr, target_repo)
        except ReviewPortError as exc:
            return reject((f"评审标准快照只读读取失败，未接管: {exc}",), pr=pr)

        snap = self.store.snapshot()
        now = self.clock.now()
        superseded_loops: list[ReviewLoop] = []
        for old in self.rules.select_takeover_targets(snap, session_id, pr.number):
            old.pause(PauseReason.SUPERSEDED_BY_ATTACH, now)
            superseded_loops.append(old)

        local_branch = current_branch or pr.head_branch
        existing = snap.loop_by_key(f"{session_id}#{pr.number}")
        if existing is None:
            loop = ReviewLoop.for_attach(
                session_id, target_repo, str(root), pr, local_branch, now, snap_now, query.agent_id
            )
        else:
            loop = existing
            if query.agent_id:
                loop.record_agent_source(query.agent_id, now)
            if not loop.prepare_for_attach(
                pr.url, pr.head_branch, local_branch, pr.base_branch, pr.head_sha, now, snap_now,
                worktree=str(root), repo_root=str(root),
            ):
                return reject(("模型拒绝绑定接管上下文（prepare_for_attach 守卫未通过），未写入任何状态",), pr=pr)

        self.store.save_batch((*superseded_loops, loop))
        superseded_lines = self._superseded_notes(superseded_loops)

        if pr.is_draft:
            notes = (
                "draft PR 已登记为 pending，占用当前 session 槽位但不建立远端订阅；转 ready 后由显式 resume/订阅激活入口衔接评审。",
            )
            return AttachReport(
                exit_code=0,
                repo=target_repo,
                pr_number=pr.number,
                pr_url=pr.url,
                head_sha=pr.head_sha,
                loop_status=loop.status.value,
                worktree=str(root),
                session_id=session_id,
                is_draft=True,
                label_present=pr.has_label(self.rules.subscription_label_name),
                superseded_lines=superseded_lines,
                notes=notes,
            )

        outcome = self.subscription.execute(loop, viewer_role)
        if outcome.established and loop.status == LoopStatus.WATCHING:
            return AttachReport(
                exit_code=0,
                repo=target_repo,
                pr_number=pr.number,
                pr_url=pr.url,
                head_sha=pr.head_sha,
                loop_status=loop.status.value,
                worktree=str(root),
                session_id=session_id,
                comment_sent=outcome.comment_sent,
                label_present=outcome.label_present,
                label_fallback_used=outcome.label_fallback_used,
                superseded_lines=superseded_lines,
            )

        failures = [outcome.reason or "远端评审订阅未能建立"]
        return AttachReport(
            exit_code=1,
            repo=target_repo,
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=pr.head_sha,
            loop_status=loop.status.value,
            pause_reason=loop.pause_reason,
            worktree=str(root),
            session_id=session_id,
            comment_sent=outcome.comment_sent,
            label_present=outcome.label_present,
            label_fallback_used=outcome.label_fallback_used,
            failures=tuple(failures),
            superseded_lines=superseded_lines,
        )

    def _current_snapshot(self, pr: ReviewPr, target_repo: str) -> ReviewStandardSnapshot:
        info: ReviewAssetInfo = self.assets.info()
        model_var = info.review_model_variable or self.rules.review_policy.model_variable_name
        override = self.github.repo_variable(target_repo, model_var)
        rules_text = self.github.file_text(target_repo, pr.base_branch, self.rules.review_policy.rules_file_name)
        if rules_text is None:
            default_branch = self.github.default_branch(target_repo)
            if default_branch and default_branch != pr.base_branch:
                rules_text = self.github.file_text(
                    target_repo, default_branch, self.rules.review_policy.rules_file_name
                )
        return self.rules.build_snapshot(info, override, rules_text)

    def _superseded_notes(self, old_loops: tuple[ReviewLoop, ...] | list[ReviewLoop]) -> tuple[str, ...]:
        label = self.rules.subscription_label_name
        lines: list[str] = []
        for old in old_loops:
            prefix = (
                f"旧 PR #{old.pr_number} 已本地转为 paused(superseded-by-attach) 并吊销 watcher 租约/代次（不再后台改码）；"
            )
            try:
                old_pr = self.github.pull_request(old.repo, str(old.pr_number))
                has_label = old_pr.has_label(label)
            except ReviewPortError:
                has_label = None
            if has_label is True:
                lines.append(
                    prefix
                    + f"远端只读订阅仍保留：{label} label 未改动、未发远端 stop；后续推送仍可能产生 Anthropic API 评审费用。"
                    + f"如需停止远端订阅请对该 PR 执行 review stop（PR #{old.pr_number}）。"
                )
            elif has_label is False:
                lines.append(
                    prefix + f"只读核对确认旧 PR 当前无 {label} label（未保留远端 label 订阅），本地未改动其远端 label。"
                )
            else:
                lines.append(
                    prefix + "旧 PR 远端 label 只读核对失败；本地未改动其远端 label（若此前已订阅，远端仍可能产生评审费用）。"
                )
        return tuple(lines)

    @staticmethod
    def _failure_report(
        code: int,
        repo: str,
        pr: ReviewPr | None,
        session_id: str,
        worktree: str,
        failures: tuple[str, ...],
        notes: tuple[str, ...],
    ) -> AttachReport:
        return AttachReport(
            exit_code=code,
            repo=repo,
            pr_number=pr.number if pr else None,
            pr_url=pr.url if pr else "",
            head_sha=pr.head_sha if pr else "",
            loop_status="",
            worktree=worktree,
            session_id=session_id,
            failures=failures,
            notes=notes,
        )


class StopReviewLoop:
    """Explicit `review stop`: local stop + slot release in lock first, then exact remote stop."""

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        clock: Clock,
        sleeper: Sleeper,
        rules: AttachStopPolicy | None = None,
        codec: LedgerCodec | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.clock = clock
        self.sleeper = sleeper
        self.rules = rules or AttachStopPolicy()
        self.codec = codec or LedgerCodec()

    def execute(self, query: StopQuery) -> StopReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")

        origin_repo = self.rules.resolve_repo(self.git.remote_urls(root))
        snap = self.store.snapshot()
        current_branch = self.git.current_branch(root)
        resolution = self.rules.resolve_stop_target(
            snap, query.session_id, query.selector, origin_repo, root, current_branch
        )
        if resolution.ambiguous:
            return StopReport(
                exit_code=1,
                target_note=resolution.note,
                failures=("停止目标存在多个候选循环，未做任何远端写；请显式传入 PR URL 或编号",),
            )

        loop = resolution.loop
        target_repo = resolution.target.repo or origin_repo or (loop.repo if loop else "")
        target_num = resolution.target.number or (loop.pr_number if loop else None)
        if target_num is None or not target_repo:
            return StopReport(
                exit_code=1,
                target_note=resolution.note,
                failures=("未找到当前 session 拥有的循环或可解析的目标 PR；未做任何远端写，请显式指定 PR URL 或编号",),
            )

        # 1. Local first: revoke lease/generation, mark stopped (or keep terminal audit status), release slot.
        local_note: str
        if loop is not None:
            prior_status = loop.status
            loop.stop(self.clock.now())
            self.store.save_loop(loop)
            if loop.status == LoopStatus.STOPPED:
                local_note = (
                    f"本地循环已在锁内停止并持久化为 stopped（原状态 {prior_status.value}），"
                    "watcher 租约已吊销、代次已递增，session 槽位已释放，只读审计记录保留"
                )
            else:
                local_note = f"本地循环原已处终态 {prior_status.value}，已确认释放 session 槽位映射，审计记录保留"
        else:
            local_note = "本地无对应循环记录（session 槽位无该绑定）；按显式/解析目标继续执行远端取消订阅"

        # 2. Remote: one exact single-line `@claude review stop` comment, then ensure label removed.
        comment_sent = False
        comment_error = ""
        try:
            self.github.post_comment(target_repo, target_num, STOP_COMMAND)
            comment_sent = True
        except ReviewPortError as exc:
            comment_error = str(exc)

        label_removed = self._observe_label_removed(target_repo, target_num)
        label_error = ""
        if not label_removed:
            try:
                self.github.remove_label(target_repo, target_num, self.rules.subscription_label_name)
            except ReviewPortError as exc:
                label_error = str(exc)
            label_removed = self._observe_label_removed(target_repo, target_num)

        # 3. Read-only Ledger status check so Ledger text sync is never misreported.
        ledger = None
        ledger_read_error = ""
        try:
            identity = self.github.review_identity(target_repo)
            comments = self.github.issue_comments(target_repo, target_num)
            ledger = self.codec.decode_from_comments(comments, identity)
        except ReviewPortError as exc:
            ledger_read_error = str(exc)

        pr_url = f"https://github.com/{target_repo}/pull/{target_num}"
        if loop is not None and loop.repo == target_repo and loop.pr_number == target_num:
            pr_url = loop.pr_url or pr_url
        exit_code = 0 if label_removed else 1
        failures: tuple[str, ...] = ()
        if not label_removed:
            failures = ("远端 claude-review:auto label 移除后仍未确认消失，远端增量复审风险未解除",)
        return StopReport(
            exit_code=exit_code,
            repo=target_repo,
            pr_number=target_num,
            pr_url=pr_url,
            local_note=local_note,
            comment_sent=comment_sent,
            comment_error=comment_error,
            label_removed=label_removed,
            label_error=label_error,
            ledger_status=ledger.status if ledger is not None else None,
            ledger_read_error=ledger_read_error,
            failures=failures,
        )

    def _observe_label_removed(self, repo: str, pr_number: int) -> bool:
        label = self.rules.subscription_label_name
        deadline = self.clock.now() + self.rules.stop_observe_timeout_seconds
        while True:
            try:
                pr_now = self.github.pull_request(repo, str(pr_number))
                if not pr_now.has_label(label):
                    return True
            except ReviewPortError:
                pass
            now = self.clock.now()
            if now >= deadline:
                return False
            delay = min(self.rules.stop_poll_interval_seconds, max(0.0, deadline - now))
            if delay <= 0:
                return False
            self.sleeper.sleep(delay)


class VerificationExecutor:
    """Reads target native declarations via port and runs planned argv via process port."""

    def __init__(
        self,
        files: VerificationFilePort,
        process: VerificationProcessPort,
        clock: Clock,
        policy: VerificationPolicy | None = None,
    ) -> None:
        self.files = files
        self.process = process
        self.clock = clock
        self.policy = policy or VerificationPolicy()

    def plan(self, root: Path, changed_paths: Sequence[str]) -> VerificationPlan:
        makefile = self.files.read_text(root, "Makefile")
        package_json = self.files.read_text(root, "package.json")
        pyproject = self.files.read_text(root, "pyproject.toml")
        present = tuple(
            name
            for name in self.policy.PROBE_FILES
            if self.files.read_text(root, name) is not None
        )
        inputs = VerificationInputs(
            makefile=makefile,
            package_json=package_json,
            pyproject=pyproject,
            present_files=present,
            changed_paths=tuple(changed_paths),
        )
        return self.policy.discover(inputs)

    def execute(
        self, root: Path, plan: VerificationPlan
    ) -> tuple[tuple[CommandExecutionRecord, ...], VerificationOutcomeKind]:
        if plan.is_empty:
            return (), VerificationOutcomeKind.MISSING
        started = self.clock.now()
        records: list[CommandExecutionRecord] = []
        for cmd in plan.commands:
            elapsed = max(0.0, self.clock.now() - started)
            remaining = self.policy.total_timeout_seconds - elapsed
            if remaining <= 0:
                records.append(
                    CommandExecutionRecord(
                        command=cmd,
                        returncode=124,
                        tail_summary="总验证超时预算已耗尽，该命令未启动（不提交不推送）",
                        timed_out=True,
                    )
                )
                return tuple(records), VerificationOutcomeKind.FAILED
            timeout_seconds = min(self.policy.per_command_timeout_seconds, remaining)
            result = self.process.run(
                list(cmd.argv),
                cwd=root,
                extra_env=self.policy.non_interactive_env(),
                timeout_seconds=timeout_seconds,
            )
            records.append(
                CommandExecutionRecord(
                    command=cmd,
                    returncode=result.returncode,
                    tail_summary=self.policy.tail_summary(result.stdout, result.stderr),
                    timed_out=result.timed_out,
                )
            )
            if result.returncode != 0 or result.timed_out:
                return tuple(records), VerificationOutcomeKind.FAILED
        return tuple(records), VerificationOutcomeKind.PASSED


class PrepareReviewFix:
    """Pre-fix gate and verification-plan use case (`review prepare`)."""

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        assets: ReviewAssetPort,
        clock: Clock,
        executor: VerificationExecutor,
        rules: ReviewFixPolicy | None = None,
        codec: LedgerCodec | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.assets = assets
        self.clock = clock
        self.executor = executor
        self.rules = rules or ReviewFixPolicy()
        self.codec = codec or LedgerCodec()

    def execute(self, query: PrepareQuery) -> PrepareReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")
        session_id = query.session_id.strip()
        if not session_id:
            raise ReviewUsageError("缺少根 session_id：请传 --session-id 或在 Claude 会话环境变量下执行")
        if not (query.selector or "").strip():
            raise ReviewUsageError("review prepare 需要显式 PR URL 或正整数编号")

        review_policy = self.rules.review_policy
        origin_repo = review_policy.resolve_repo(self.git.remote_urls(root))
        snap = self.store.snapshot()
        current_branch = self.git.current_branch(root)
        resolution = review_policy.resolve_query_target(
            snap, session_id, query.selector, origin_repo, root, current_branch
        )
        loop = resolution.loop
        if loop is None:
            return PrepareReport(
                exit_code=1,
                repo=resolution.target.repo or origin_repo or "",
                session_id=session_id,
                worktree=str(root),
                failures=("未找到目标 PR 对应的本地已登记评审循环记录（请先 review attach 接管）",),
            )
        target_repo = resolution.target.repo or loop.repo
        target_arg = resolution.target.query_arg() or str(loop.pr_number)
        pr = self.github.pull_request(target_repo, target_arg)
        identity = self.github.review_identity(target_repo)
        comments = self.github.issue_comments(target_repo, pr.number)
        threads = self.github.review_threads(target_repo, pr.number)
        human_signals = self.rules.human_rules.assess(
            pr.reviews, threads, comments, pr.review_decision, identity
        )
        ledger = self.codec.decode_from_comments(comments, identity)
        code_items, non_code_items = self.rules.code_actionable(ledger)
        relevant_paths = tuple(f.path for f in code_items if f.path)
        plan = self.executor.plan(root, relevant_paths)
        checks = self.github.pr_checks(target_repo, pr.number)
        _, other_checks = review_policy.partition_checks(checks)
        classification = ledger.classify(max_nits=review_policy.max_nits) if ledger is not None else None
        snapshot_now = self._current_snapshot(pr, target_repo)

        branch_facts = BranchMappingFacts(
            local_branch=current_branch,
            local_head=self.git.head_sha(root),
            upstream_remote=self.git.branch_remote(root, current_branch) if current_branch else None,
            upstream_merge_ref=self.git.branch_merge_ref(root, current_branch) if current_branch else None,
            remote_tracking_sha=self.git.remote_tracking_sha(root, pr.head_branch) if pr.head_branch else None,
        )
        facts = PrepareGateFacts(
            loop=loop,
            pr=pr,
            root=root,
            session_id=session_id,
            current_branch=current_branch,
            local_head=branch_facts.local_head,
            branch_facts=branch_facts,
            dirty_entries=tuple(self.git.dirty_entries(root)),
            ledger=ledger,
            snapshot_now=snapshot_now,
            other_checks=tuple(other_checks),
            verification_plan=plan,
            human_signals=human_signals,
        )
        decision = self.rules.evaluate_prepare(facts)
        now = self.clock.now()
        if decision.pause_reason is not None:
            loop.pause(decision.pause_reason, now)
            self.store.save_loop(loop)
        elif decision.close_terminal:
            loop.close(pr.is_merged, now)
            self.store.save_loop(loop)
        elif decision.mark_converged:
            loop.mark_converged(now)
            self.store.save_loop(loop)
        elif decision.enter_fixing and decision.code_important:
            if ledger is not None:
                loop.advance_cursor(ledger, now)
            loop.revoke_lease()
            if loop.begin_fixing(now):
                self.store.save_loop(loop)
            else:
                return PrepareReport(
                    exit_code=1,
                    repo=target_repo,
                    pr_number=pr.number,
                    pr_url=pr.url,
                    head_sha=pr.head_sha,
                    loop_status=loop.status.value,
                    worktree=str(root),
                    session_id=session_id,
                    code_important=code_items,
                    verification_plan=plan,
                    failures=("模型 begin_fixing 守卫拒绝转换，未进入 fixing",),
                )

        failing_other = tuple(c for c in other_checks if c.is_failing)
        return PrepareReport(
            exit_code=0 if decision.enter_fixing else 1,
            repo=target_repo,
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=pr.head_sha,
            loop_status=loop.status.value,
            pause_reason=loop.pause_reason,
            worktree=str(root),
            session_id=session_id,
            entered_fixing=decision.enter_fixing,
            code_important=decision.code_important or code_items,
            non_code_important=decision.non_code_important or non_code_items,
            nit_preview=classification.nits if classification else (),
            nit_total=classification.nit_total if classification else 0,
            pre_existing=classification.pre_existing if classification else (),
            other_failing_checks=failing_other,
            human_signals=human_signals,
            verification_plan=plan,
            failures=decision.failures,
            notes=decision.notes,
        )

    def _current_snapshot(self, pr: ReviewPr, target_repo: str) -> ReviewStandardSnapshot:
        info = self.assets.info()
        policy = self.rules.review_policy
        model_var = info.review_model_variable or policy.model_variable_name
        override = self.github.repo_variable(target_repo, model_var)
        rules_text = self.github.file_text(target_repo, pr.base_branch, policy.rules_file_name)
        if rules_text is None:
            default_branch = self.github.default_branch(target_repo)
            if default_branch and default_branch != pr.base_branch:
                rules_text = self.github.file_text(target_repo, default_branch, policy.rules_file_name)
        return policy.build_snapshot(info.action_sha, override, info.default_review_model, rules_text)


class VerifyReviewFix:
    """Native verification collaboration entry (`review verify`) after model edits.

    Never commits or pushes, never stashes or cleans the dirty worktree. On missing
    or failing verification transitions the loop to paused(verification-missing) or
    paused(verification-failed) and leaves the uncommitted scene byte-for-byte intact.
    """

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        clock: Clock,
        executor: VerificationExecutor,
        rules: ReviewFixPolicy | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.clock = clock
        self.executor = executor
        self.rules = rules or ReviewFixPolicy()

    def execute(self, query: VerifyQuery) -> VerifyReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")
        session_id = query.session_id.strip()
        if not session_id:
            raise ReviewUsageError("缺少根 session_id：请传 --session-id 或在 Claude 会话环境变量下执行")

        review_policy = self.rules.review_policy
        origin_repo = review_policy.resolve_repo(self.git.remote_urls(root))
        snap = self.store.snapshot()
        current_branch = self.git.current_branch(root)
        resolution = review_policy.resolve_query_target(
            snap, session_id, query.selector, origin_repo, root, current_branch
        )
        loop = resolution.loop
        now = self.clock.now()
        if loop is None:
            return VerifyReport(
                exit_code=1,
                repo=resolution.target.repo or origin_repo or "",
                worktree=str(root),
                session_id=session_id,
                failures=("未找到可验证的本地评审循环记录（请先 review attach 并 review prepare）",),
            )

        target_repo = loop.repo
        pr = self.github.pull_request(target_repo, str(loop.pr_number))
        local_head = self.git.head_sha(root)
        branch_facts = BranchMappingFacts(
            local_branch=current_branch,
            local_head=local_head,
            upstream_remote=self.git.branch_remote(root, current_branch) if current_branch else None,
            upstream_merge_ref=self.git.branch_merge_ref(root, current_branch) if current_branch else None,
            remote_tracking_sha=self.git.remote_tracking_sha(root, pr.head_branch) if pr.head_branch else None,
        )
        pre = self.rules.evaluate_verify_preconditions(
            VerifyGateFacts(
                loop=loop,
                pr=pr,
                root=root,
                session_id=session_id,
                current_branch=current_branch,
                local_head=local_head,
                branch_facts=branch_facts,
            )
        )
        if not pre.proceed:
            if pre.pause_reason is not None:
                loop.pause(pre.pause_reason, now)
                self.store.save_loop(loop)
            elif pre.close_terminal:
                loop.close(pr.is_merged, now)
                self.store.save_loop(loop)
            return VerifyReport(
                exit_code=1,
                repo=target_repo,
                pr_number=pr.number,
                pr_url=pr.url,
                head_sha=pr.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                worktree=str(root),
                session_id=session_id,
                failures=pre.failures,
            )

        dirty = tuple(self.git.dirty_entries(root))
        changed_paths = self.rules.verification_rules.changed_paths_from_porcelain(dirty)
        plan = self.executor.plan(root, changed_paths)
        records, kind = self.executor.execute(root, plan)

        pause_reason, failures, notes = self.rules.evaluate_verification_outcome(kind, records)
        if pause_reason is not None:
            loop.pause(pause_reason, now)
            self.store.save_loop(loop)
        return VerifyReport(
            exit_code=0 if pause_reason is None else 1,
            repo=target_repo,
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=pr.head_sha,
            loop_status=loop.status.value,
            pause_reason=loop.pause_reason if pause_reason is not None else None,
            worktree=str(root),
            session_id=session_id,
            verification_passed=pause_reason is None,
            plan=plan,
            records=records,
            failures=failures,
            notes=notes + ((f"当前修复循环仍处于 fixing；只读核对请运行 review status {pr.number}。",) if pause_reason is None else ()),
        )


class WaitReviewLoop:
    """Bounded `review wait` use case orchestrating locks, lease, clock, and Ledger reads."""

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        clock: Clock,
        sleeper: Sleeper,
        locks: WaitLockPort,
        policy: ReviewWaitPolicy | None = None,
        codec: LedgerCodec | None = None,
        assets: ReviewAssetPort | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.clock = clock
        self.sleeper = sleeper
        self.locks = locks
        self.policy = policy or ReviewWaitPolicy()
        self.codec = codec or LedgerCodec()
        self.assets = assets

    def execute(self, query: WaitQuery) -> WaitReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")
        if not query.session_id.strip():
            return WaitReport(exit_code=0)

        origin_repo = self.policy.review_policy.resolve_repo(self.git.remote_urls(root))
        snap = self.store.snapshot()
        loop = self._resolve_loop(snap, query, origin_repo)
        if loop is None or not loop.can_accept_waiter(query.session_id, query.wait_generation):
            return WaitReport(exit_code=0)

        lock_key = f"{loop.session_id}#{loop.pr_number}"
        if not self.locks.acquire(lock_key):
            return WaitReport(exit_code=0)
        try:
            return self._run_locked(loop.loop_key, query)
        finally:
            self.locks.release(lock_key)

    def _run_locked(self, loop_key: str, query: WaitQuery) -> WaitReport:
        now = self.clock.now()
        loop = self.store.snapshot().loop_by_key(loop_key)
        if loop is None or not loop.can_accept_waiter(query.session_id, query.wait_generation):
            return WaitReport(exit_code=0)
        lease_id = uuid.uuid4().hex
        if not loop.claim_wait_lease(
            lease_id,
            now,
            query.wait_generation,
            int(self.policy.review_policy.wait_budget_seconds),
        ):
            return WaitReport(exit_code=0)
        self.store.save_batch((loop,))
        generation = loop.lease_generation
        segment_deadline = now + self.policy.segment_budget_seconds
        interval = self.policy.initial_interval_seconds

        identity = self.github.review_identity(loop.repo)
        while True:
            now = self.clock.now()
            fresh = self.store.snapshot().loop_by_key(loop_key)
            if fresh is None or not fresh.lease_valid(lease_id, generation) or not fresh.can_watch:
                return WaitReport(exit_code=0)
            loop = fresh

            if self.policy.cumulative_expired(loop, now):
                decision = self.policy.pause_decision(
                    loop,
                    PauseReason.REVIEW_TIMEOUT,
                    f"当前跟踪 head {loop.head_sha} 自进入有效等待累计已满 30 分钟仍无对应新有效 Review Ledger",
                )
                self.policy.apply_decision(loop, decision, now)
                self.store.save_batch((loop,))
                overview = self._timeout_overview(loop)
                return WaitReport(
                    exit_code=2,
                    stderr_lines=tuple(self.policy.pause_wake_lines(loop, decision, overview)),
                )

            if self.policy.segment_expired(now, segment_deadline):
                next_gen = loop.handoff_wait_lease(lease_id, generation, now)
                if next_gen is None:
                    return WaitReport(exit_code=0)
                self.store.save_batch((loop,))
                return WaitReport(
                    exit_code=2,
                    stderr_lines=tuple(self.policy.rewait_wake_lines(loop, next_gen)),
                )

            pr, failed = self._read_with_retry(
                loop,
                segment_deadline,
                "gh pr view",
                lambda: self.github.pull_request(loop.repo, str(loop.pr_number)),
            )
            if failed is not None:
                return failed
            comments, failed = self._read_with_retry(
                loop,
                segment_deadline,
                "gh api issue comments",
                lambda: self.github.issue_comments(loop.repo, loop.pr_number),
            )
            if failed is not None:
                return failed
            sticky = self.codec.select_sticky_comment(comments, identity)
            ledger = self.codec.decode_from_comments(comments, identity)

            decision = self.policy.evaluate(
                loop,
                pr,
                ledger,
                sticky,
                comments,
                (),
                identity,
                now,
                snapshot_now=self._current_snapshot(loop, pr),
            )
            if decision.action == WaitActionKind.SILENT_EXIT:
                if decision.persist:
                    self.policy.apply_decision(loop, decision, now)
                    self.store.save_batch((loop,))
                return WaitReport(exit_code=0)

            self.policy.apply_decision(loop, decision, now)
            if decision.persist:
                self.store.save_batch((loop,))

            if decision.action == WaitActionKind.WAKE_IMPORTANT and ledger is not None:
                overview = self._overview_lines(loop, pr, ledger)
                return WaitReport(
                    exit_code=2,
                    stderr_lines=tuple(self.policy.important_wake_lines(loop, ledger, overview)),
                )
            if decision.action == WaitActionKind.WAKE_CONVERGED and ledger is not None:
                overview = self._overview_lines(loop, pr, ledger)
                return WaitReport(
                    exit_code=2,
                    stderr_lines=tuple(self.policy.converged_wake_lines(loop, ledger, overview)),
                )
            if decision.action == WaitActionKind.WAKE_PAUSE:
                if not decision.notify_pause:
                    return WaitReport(exit_code=0)
                overview = self._overview_lines(loop, pr, ledger)
                return WaitReport(
                    exit_code=2,
                    stderr_lines=tuple(self.policy.pause_wake_lines(loop, decision, overview)),
                )

            delay = self.policy.sleep_delay(interval, self.clock.now(), segment_deadline, loop)
            if delay <= 0:
                continue
            self.sleeper.sleep(delay)
            interval = self.policy.next_interval(interval)

    def _current_snapshot(
        self, loop: ReviewLoop, pr: ReviewPr
    ) -> ReviewStandardSnapshot | None:
        if self.assets is None or loop.standard_snapshot is None:
            return None
        rules = self.policy.review_policy
        try:
            info = self.assets.info()
            model_var = info.review_model_variable or rules.model_variable_name
            override = self.github.repo_variable(loop.repo, model_var)
            rules_text = self.github.file_text(loop.repo, pr.base_branch, rules.rules_file_name)
            if rules_text is None:
                default_branch = self.github.default_branch(loop.repo)
                if default_branch and default_branch != pr.base_branch:
                    rules_text = self.github.file_text(
                        loop.repo, default_branch, rules.rules_file_name
                    )
            return rules.build_snapshot(
                info.action_sha, override, info.default_review_model, rules_text
            )
        except (ReviewPortError, OSError):
            return None

    def _read_with_retry(
        self,
        loop: ReviewLoop,
        segment_deadline: float,
        label: str,
        read: Callable[[], Any],
    ) -> tuple[Any, WaitReport | None]:
        retries = 0
        while True:
            try:
                return read(), None
            except ReviewPortError as exc:
                if not self.policy.is_retryable_error(exc):
                    raise
                delay = self.policy.retry_delay(retries)
                now = self.clock.now()
                retries += 1
                remaining = segment_deadline - now
                if loop.wait_deadline_at is not None:
                    remaining = min(remaining, loop.wait_deadline_at - now)
                if delay is None or remaining <= 0 or delay > remaining:
                    reason_txt = "已达有界重试次数上限" if delay is None else "剩余单段/累计预算不足以容纳下一次退避"
                    return None, self._network_pause_report(loop, label, exc, retries, reason_txt, now)
                self.sleeper.sleep(delay)

    def _network_pause_report(
        self,
        loop: ReviewLoop,
        label: str,
        exc: ReviewPortError,
        retries: int,
        reason_txt: str,
        now: float,
    ) -> WaitReport:
        fresh = self.store.snapshot().loop_by_key(loop.loop_key)
        target = fresh if fresh is not None and fresh.can_watch else loop
        if not target.can_watch or target.is_terminal:
            return WaitReport(exit_code=0)
        notify = target.notified_pause_reason != PauseReason.NETWORK_ERROR.value
        target.pause(PauseReason.NETWORK_ERROR, now)
        if notify:
            target.mark_pause_notified(PauseReason.NETWORK_ERROR, now)
        self.store.save_batch((target,))
        if not notify:
            return WaitReport(exit_code=0)
        decision = WaitDecision(
            WaitActionKind.WAKE_PAUSE,
            persist=True,
            pause_reason=PauseReason.NETWORK_ERROR,
            detail=(
                f"只读请求 {label} 连续 {retries + 1} 次尝试失败（{reason_txt}）；"
                f"最后错误 kind={exc.kind.value}: {exc}；重试退避与等待均计入当前单段 540 秒预算"
            ),
        )
        overview = [
            f"AI 评审收敛概况: 未收敛（因只读网络持续失败进入 network-error 暂停，本地游标 round={target.cursor_round} head={target.cursor_head_sha or '无'}；绝不以 check 绿或 exit 0 判通过）",
            "PR 可合并概况: 暂停时远端只读接口不可用，未重新拉取 CI/线程状态（普通 CI 失败与人工意见仅列出、绝不自动修复）",
        ]
        return WaitReport(
            exit_code=2,
            stderr_lines=tuple(self.policy.pause_wake_lines(target, decision, overview)),
        )

    def _timeout_overview(self, loop: ReviewLoop) -> list[str]:
        try:
            pr = self.github.pull_request(loop.repo, str(loop.pr_number))
            checks = self.github.pr_checks(loop.repo, loop.pr_number)
            identity = self.github.review_identity(loop.repo)
            threads = self.github.review_threads(loop.repo, loop.pr_number)
            activity = self.policy.review_policy.activity_overview(pr.reviews, threads, identity)
        except ReviewPortError:
            return ["可合并概况暂不可读（只读诊断接口失败），AI 评审未收敛（review-timeout 暂停）"]
        ledger = self.codec.decode_from_comments(
            self.github.issue_comments(loop.repo, loop.pr_number), identity
        )
        return self.policy.merge_overview_summary(pr, ledger, checks, activity)

    def _overview_lines(
        self, loop: ReviewLoop, pr: ReviewPr, ledger: ReviewLedger | None
    ) -> list[str]:
        try:
            checks = self.github.pr_checks(loop.repo, loop.pr_number)
        except ReviewPortError:
            checks = []
        activity = None
        try:
            identity = self.github.review_identity(loop.repo)
            threads = self.github.review_threads(loop.repo, loop.pr_number)
            activity = self.policy.review_policy.activity_overview(pr.reviews, threads, identity)
        except ReviewPortError:
            activity = None
        return self.policy.merge_overview_summary(pr, ledger, checks, activity)

    def _resolve_loop(
        self,
        snap: LoopStoreSnapshot,
        query: WaitQuery,
        origin_repo: str | None,
    ) -> ReviewLoop | None:
        clean = (query.selector or "").strip()
        if clean:
            match = PR_URL_RE.match(clean)
            if match:
                repo = f"{match.group(1)}/{match.group(2)}"
                number = int(match.group(3))
            elif clean.isdigit() and int(clean) >= 1:
                repo = origin_repo or ""
                number = int(clean)
            else:
                raise ReviewUsageError(f"非法 PR 选择器 {clean!r}：须为 PR URL 或正整数编号")
            candidates = [
                l for l in snap.loops
                if l.pr_number == number and l.session_id == query.session_id and (not repo or l.repo == repo)
            ]
            if not candidates:
                return None
            exact = [l for l in candidates if l.repo == repo]
            pool = exact or candidates
            return max(pool, key=lambda l: (l.updated_at, l.pr_number))

        owned = snap.owner_loop(query.session_id)
        if owned is not None:
            return owned
        owned_loops = [
            l for l in snap.loops if l.session_id == query.session_id and l.occupies_slot
        ]
        return owned_loops[0] if len(owned_loops) == 1 else None


class PublishReviewFix:
    """Controlled `review publish` sub-step (#22): gates -> verify -> stage -> one commit -> push -> watch -> shared wait.

    Code edits themselves are ALWAYS made by the current session model with Edit/Write;
    this use case never spawns LLM/agent processes and never stashes, cleans, rebases,
    merges base, force-pushes, or touches REVIEW.md/settings.json.
    """

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewPublishGitPort,
        assets: ReviewAssetPort,
        clock: Clock,
        executor: VerificationExecutor,
        gate: PublishGatePort,
        waiter: BoundedWaitPort | None = None,
        rules: ReviewPublishPolicy | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.assets = assets
        self.clock = clock
        self.executor = executor
        self.gate = gate
        self.waiter = waiter
        self.rules = rules or ReviewPublishPolicy()

    def execute(self, query: PublishQuery) -> PublishReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")
        session_id = query.session_id.strip()
        if not session_id:
            raise ReviewUsageError("缺少根 session_id：请传 --session-id 或在 Claude 会话环境变量下执行")

        policy = self.rules.fix_rules.review_policy
        origin_repo = policy.resolve_repo(self.git.remote_urls(root))
        snap = self.store.snapshot()
        current_branch = self.git.current_branch(root)
        resolution = policy.resolve_query_target(
            snap, session_id, query.selector, origin_repo, root, current_branch
        )
        loop = resolution.loop
        if loop is None:
            return PublishReport(
                exit_code=1,
                repo=resolution.target.repo or origin_repo or "",
                session_id=session_id,
                worktree=str(root),
                failures=("未找到目标 PR 对应的本地已登记评审循环记录（请先 review attach 接管）",),
            )

        target_repo = loop.repo
        pr = self.github.pull_request(target_repo, str(loop.pr_number))
        now = self.clock.now()
        norm_files, norm_errors = self.rules.normalize_files(tuple(query.files))
        files_in_repo = bool(norm_files) and not norm_errors and all(
            self.git.path_allowed(root, rel) for rel in norm_files
        )
        local_head = self.git.head_sha(root)
        branch_facts = BranchMappingFacts(
            local_branch=current_branch,
            local_head=local_head,
            upstream_remote=self.git.branch_remote(root, current_branch) if current_branch else None,
            upstream_merge_ref=self.git.branch_merge_ref(root, current_branch) if current_branch else None,
            remote_tracking_sha=self.git.remote_tracking_sha(root, pr.head_branch) if pr.head_branch else None,
        )
        common = dict(
            repo=target_repo,
            pr_number=loop.pr_number,
            pr_url=loop.pr_url or pr.url,
            previous_head=loop.head_sha,
            worktree=str(root),
            session_id=session_id,
        )

        recorded_branches = {b for b in (loop.local_branch, loop.head_branch) if b}
        same_workspace = Path(loop.worktree).resolve() == root and (
            not loop.repo_root or Path(loop.repo_root).resolve() == root
        )
        if (
            loop.status == LoopStatus.WATCHING
            and loop.session_id == session_id
            and same_workspace
            and bool(current_branch)
            and current_branch in recorded_branches
            and self.rules.fix_rules.attach_rules.branch_mapping_rejection(pr, branch_facts) is None
            and bool(norm_files)
            and not norm_errors
            and files_in_repo
            and bool(local_head)
            and local_head == loop.head_sha == pr.head_sha
            and self.git.paths_clean(root, norm_files)
        ):
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=0,
                head_sha=loop.head_sha,
                commit_sha=local_head,
                loop_status=loop.status.value,
                already_completed=True,
                files=norm_files,
                notes=(
                    "幂等已完成结果：显式修复文件无未提交改动且本地 HEAD、远端 headRefOid、跟踪 head_sha 三者一致；"
                    "未重复 git add/commit/push，也未制造空提交",
                ),
            )

        identity = self.github.review_identity(target_repo)
        comments = self.github.issue_comments(target_repo, pr.number)
        threads = self.github.review_threads(target_repo, pr.number)
        human_signals = self.rules.fix_rules.human_rules.assess(
            pr.reviews, threads, comments, pr.review_decision, identity
        )
        ledger = LedgerCodec().decode_from_comments(comments, identity)
        plan = self.executor.plan(root, norm_files if norm_files else ())
        snapshot_now = self._current_snapshot(pr, target_repo)
        decision = self.rules.evaluate_publish(
            PublishGateFacts(
                loop=loop,
                pr=pr,
                root=root,
                session_id=session_id,
                current_branch=current_branch,
                local_head=local_head,
                branch_facts=branch_facts,
                staged_files=self.git.staged_files(root),
                raw_files=tuple(query.files),
                files_in_repo=files_in_repo,
                ledger=ledger,
                snapshot_now=snapshot_now,
                human_signals=human_signals,
            )
        )

        if decision.pause_reason is not None:
            loop.pause(decision.pause_reason, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                files=decision.files or norm_files,
                failures=decision.failures,
            )
        if decision.close_terminal:
            loop.close(pr.is_merged, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                failures=decision.failures,
            )
        if decision.mark_converged:
            loop.mark_converged(now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                failures=decision.failures,
            )
        if not decision.proceed:
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason if loop.status == LoopStatus.PAUSED else None,
                failures=decision.failures,
            )

        files = decision.files
        message_reasons = self.gate.message_violations(root, query.message)
        if message_reasons:
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                files=files,
                failures=message_reasons
                + ("Conventional Commits 提交消息校验未通过：未执行 git add/git commit/git push，暂存区与循环状态未改动",),
            )

        if loop.status == LoopStatus.WATCHING:
            if ledger is not None:
                loop.advance_cursor(ledger, now)
            loop.begin_fixing(now)
            self.store.save_loop(loop)

        run_plan = self.executor.plan(root, files)
        records, kind = self.executor.execute(root, run_plan)
        if kind != VerificationOutcomeKind.PASSED:
            pause_reason, v_failures, _notes = self.rules.fix_rules.evaluate_verification_outcome(kind, records)
            reason = pause_reason or PauseReason.VERIFICATION_FAILED
            loop.pause(reason, now)
            self.store.save_loop(loop)
            extra_note = (
                "验证先于提交门禁失败：本轮未执行 git add、git commit、git push；模型未提交现场逐字节保留，"
                "绝不 stash/checkout 还原/reset 丢弃"
            )
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=reason,
                files=files,
                verification_passed=False,
                plan=run_plan,
                records=records,
                failures=v_failures,
                notes=(extra_note,),
            )

        try:
            extra_staged = set(self.git.staged_files(root)) - set(files)
            if extra_staged:
                raise ReviewPortError(
                    "publish staged check",
                    f"列表外非预期已暂存内容混入风险（{', '.join(sorted(extra_staged))}）；不清理不提交",
                )
            self.git.stage_files(root, files)
            staged_after = set(self.git.staged_files(root))
        except ReviewPortError as exc:
            loop.pause(PauseReason.DIRTY_WORKTREE, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                files=files,
                verification_passed=True,
                plan=run_plan,
                records=records,
                failures=(f"显式暂存检查失败（paused(dirty-worktree)，零提交零推送、不清理现场）: {exc}",),
            )

        if staged_after - set(files):
            loop.pause(PauseReason.DIRTY_WORKTREE, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                files=files,
                verification_passed=True,
                plan=run_plan,
                records=records,
                failures=("暂存后检测到列表外已暂存文件，已暂停且不清理、不提交不推送",),
            )

        if not self.git.has_staged_changes(root):
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=0,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                files=files,
                verification_passed=True,
                empty_change=True,
                plan=run_plan,
                records=records,
                notes=(
                    "显式修复文件相对当前 HEAD 无改动：未制造空提交、未执行 git push；"
                    "循环保留在当前状态，留后续 Ledger 或显式 resume 推进",
                ),
            )

        commit_reasons = self.gate.commit_gate_violations(root, query.message)
        if commit_reasons:
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                files=files,
                verification_passed=True,
                plan=run_plan,
                records=records,
                failures=tuple(commit_reasons)
                + ("PreToolUse 提交门禁（分支/GF201–GF205/Python OOP AST）未通过：未执行 git commit/git push，已暂存现场保留供修正后重试",),
            )

        expected_old = loop.head_sha
        try:
            new_head = self.git.commit(root, query.message)
        except ReviewPortError as exc:
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                files=files,
                verification_passed=True,
                plan=run_plan,
                records=records,
                failures=(f"git commit 未成功（零推送、不自动重试）: {exc}",),
            )

        pr_after = self.github.pull_request(target_repo, str(loop.pr_number))
        current_local = self.git.head_sha(root)
        if not pr_after.is_open:
            loop.close(pr_after.is_merged, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                files=files,
                verification_passed=True,
                failures=(f"提交后复核发现 PR 已非 OPEN（state={pr_after.state}），本地提交保留未推送",),
            )
        if pr_after.head_branch != loop.head_branch:
            loop.pause(PauseReason.BRANCH_MISMATCH, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                files=files,
                verification_passed=True,
                failures=(f"推送前复核发现远端 head 分支变为 {pr_after.head_branch}，拒绝推送（branch-mismatch）",),
            )
        if pr_after.is_draft:
            loop.pause(PauseReason.CONVERTED_TO_DRAFT, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                files=files,
                verification_passed=True,
                failures=("推送前复核发现 PR 已转 draft（converted-to-draft），本地提交未推送",),
            )
        if pr_after.head_sha != expected_old or current_local != new_head:
            loop.pause(PauseReason.UNKNOWN_HEAD, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                files=files,
                verification_passed=True,
                plan=run_plan,
                records=records,
                failures=(
                    f"推送前 remote head 复核失败（paused(unknown-head)）：本轮预期远端 head={expected_old}，"
                    f"提交后只读远端 headRefOid={pr_after.head_sha}，本地 HEAD={current_local}；"
                    "用户/其他 session/bot 已在验证或提交期间推进远端，本地提交保留但绝不推送、绝不强推覆盖",
                ),
                notes=("本地未推送提交保留在现场供人工核对；恢复前需显式处理并通过 resume 校验",),
            )

        try:
            refspec = self.rules.refspec(loop.head_branch)
        except ReviewError as exc:
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                files=files,
                verification_passed=True,
                failures=(str(exc),),
            )

        push_reasons = self.gate.push_gate_violations(root, refspec)
        if push_reasons:
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                refspec=refspec,
                files=files,
                verification_passed=True,
                failures=tuple(push_reasons)
                + ("显式 refspec 推送门禁未通过（GF105/GF301/GF501 或提交消息规则）：未执行 git push",),
            )

        try:
            self.git.push(root, "origin", refspec)
        except ReviewPortError as exc:
            loop.pause(PauseReason.UNKNOWN_HEAD, now)
            self.store.save_loop(loop)
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                refspec=refspec,
                pause_reason=loop.pause_reason,
                files=files,
                verification_passed=True,
                plan=run_plan,
                records=records,
                failures=(
                    f"git push 被拒绝或失败（已转 paused(unknown-head)，绝不 --force 重试）: {exc}",
                    f"本地提交 {new_head} 保留在本地分支未覆盖远端；需人工核对远端新提交后显式处理并 resume",
                ),
            )

        now_after = self.clock.now()
        finished = loop.finish_fixing(
            new_head,
            now_after,
            wait_budget_seconds=int(self.rules.fix_rules.review_policy.wait_budget_seconds),
        )
        if not finished:
            return PublishReport(
                **common,  # type: ignore[arg-type]
                exit_code=1,
                commit_sha=new_head,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                refspec=refspec,
                published=True,
                failures=("远端推送已完成，但模型 finish_fixing 守卫未通过（未重试推送）",),
            )
        self.store.save_loop(loop)

        notes = [
            "原生验证通过后仅显式 git add 指定修复文件并创建至多一个 Conventional Commit，远端 head 复核一致后显式 refspec 推送成功",
            "已原子更新跟踪 head_sha 为新提交 SHA、fixing → watching、重置 30 分钟计时与 Ledger 游标并吊销旧租约代次",
        ]
        wait_report: WaitReport | None = None
        if query.enter_wait and self.waiter is not None:
            try:
                wait_report = self.waiter.execute(
                    WaitQuery(
                        start=root,
                        selector=str(loop.pr_number),
                        session_id=session_id,
                        wait_generation=None,
                    )
                )
            except (ReviewError, OSError) as exc:
                notes.append(f"共享有界等待入口只读异常（推送已成功，可重跑 review wait）：{exc}")
            else:
                notes.append("已通过共享有界等待用例（与 review wait 同一用例）立即进入新 head 下一段等待，受单飞锁与代次围栏保护")
        else:
            notes.append("按 --no-wait 跳过进程内衔接等待；循环已是 watching，可显式运行 review wait 进入有界等待")

        return PublishReport(
            **common,  # type: ignore[arg-type]
            exit_code=0,
            commit_sha=new_head,
            head_sha=new_head,
            loop_status=loop.status.value,
            refspec=refspec,
            published=True,
            files=files,
            verification_passed=True,
            plan=run_plan,
            records=records,
            wait_report=wait_report,
            notes=tuple(notes),
        )

    def _current_snapshot(self, pr: ReviewPr, target_repo: str) -> ReviewStandardSnapshot:
        info = self.assets.info()
        policy = self.rules.fix_rules.review_policy
        model_var = info.review_model_variable or policy.model_variable_name
        override = self.github.repo_variable(target_repo, model_var)
        rules_text = self.github.file_text(target_repo, pr.base_branch, policy.rules_file_name)
        if rules_text is None:
            default_branch = self.github.default_branch(target_repo)
            if default_branch and default_branch != pr.base_branch:
                rules_text = self.github.file_text(target_repo, default_branch, policy.rules_file_name)
        return policy.build_snapshot(info.action_sha, override, info.default_review_model, rules_text)


class AutoRegisterReviewLoop:
    """Auto-detect `gh pr create` registration orchestrating cross-check, slot, subscription, and wait."""

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        secret_gate: SecretGatePort,
        assets: ReviewAssetPort,
        clock: Clock,
        sleeper: Sleeper,
        locks: WaitLockPort,
        policy: AutoDetectPolicy | None = None,
        subscription: EnsureReviewSubscription | None = None,
        waiter: WaitReviewLoop | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.secret_gate = secret_gate
        self.assets = assets
        self.clock = clock
        self.locks = locks
        self.policy = policy or AutoDetectPolicy()
        self.subscription = subscription or EnsureReviewSubscription(
            store, github, clock, sleeper, self.policy.attach_rules
        )
        self.waiter = waiter or WaitReviewLoop(
            store, github, git, clock, sleeper, locks, self.policy.wait_policy, assets=assets
        )

    def execute(self, query: AutoRegisterQuery) -> AutoRegisterReport:
        session_id = query.session_id.strip()
        if not session_id:
            return AutoRegisterReport(exit_code=0)
        url_parts = self.policy.pr_url_parts(query.pr_url)
        if url_parts is None:
            return AutoRegisterReport(exit_code=0)
        url_repo, url_number = url_parts

        if query.option_repo is not None:
            norm_option = self.policy.normalize_repo_option(query.option_repo)
            if norm_option is None or norm_option.lower() != url_repo.lower():
                return AutoRegisterReport(exit_code=0)

        start_candidates: list[Path] = []
        for candidate_start in (query.start, query.fallback_start):
            if candidate_start is None:
                continue
            resolved_start = candidate_start.expanduser().resolve()
            if resolved_start not in start_candidates:
                start_candidates.append(resolved_start)
        origin_entries: list[tuple[Path, str]] = []
        try:
            for candidate_start in start_candidates:
                if not candidate_start.is_dir():
                    continue
                root = self.git.top_level(candidate_start)
                if root is None or any(r == root for r, _ in origin_entries):
                    continue
                origin_repo = self.policy.attach_rules.resolve_repo(self.git.remote_urls(root))
                if origin_repo:
                    origin_entries.append((root, origin_repo))
        except ReviewPortError:
            return AutoRegisterReport(exit_code=0)
        matched_roots = [(r, o) for (r, o) in origin_entries if o.lower() == url_repo.lower()]
        if not matched_roots:
            if origin_entries:
                return AutoRegisterReport(
                    exit_code=0,
                    notice=(
                        f"Sagittarius 自动评审不接管跨仓库 PR：PR URL 所属仓库 {url_repo} 与本地 origin 仓库 {origin_entries[0][1]} 不一致"
                        "（非同仓库非 fork 边界），本次未登记、未发订阅评论或 label。"
                    ),
                )
            return AutoRegisterReport(exit_code=0)

        try:
            if self.secret_gate.is_secret_disabled(url_repo):
                return AutoRegisterReport(exit_code=0, notice=self.policy.secret_disabled_notice(url_repo))
        except Exception:
            return AutoRegisterReport(exit_code=0)

        reg_key = f"{session_id}#pr-auto-register"
        try:
            acquired = self.locks.acquire(reg_key)
        except ReviewPortError:
            return AutoRegisterReport(exit_code=0)
        if not acquired:
            return AutoRegisterReport(exit_code=0)
        try:
            report = self._register_locked(query, session_id, matched_roots, url_repo, url_number)
        finally:
            self.locks.release(reg_key)

        if report.start_wait and report.exit_code == 0:
            try:
                wait_report = self.waiter.execute(
                    WaitQuery(
                        start=Path(report.worktree) if report.worktree else matched_roots[0][0],
                        selector=report.pr_url,
                        session_id=session_id,
                    )
                )
            except (ReviewError, OSError):
                self.pause_for_safety(session_id)
                return AutoRegisterReport(exit_code=0, session_id=session_id)
            code = 2 if wait_report.exit_code == 2 else 0
            return AutoRegisterReport(
                exit_code=code,
                stderr_lines=wait_report.stderr_lines if code == 2 else (),
                loop_status=report.loop_status,
                pr_number=report.pr_number,
                pr_url=report.pr_url,
                head_sha=report.head_sha,
                worktree=report.worktree,
                session_id=session_id,
                registered=report.registered,
                start_wait=False,
            )
        return report

    def pause_for_safety(self, session_id: str) -> None:
        clean = (session_id or "").strip()
        if not clean:
            return
        try:
            snap = self.store.snapshot()
        except Exception:
            return
        now = self.clock.now()
        for loop in snap.loops:
            if loop.session_id != clean or loop.is_terminal or loop.status == LoopStatus.PAUSED:
                continue
            try:
                if loop.pause(PauseReason.INTERNAL_ERROR, now):
                    self.store.save_loop(loop)
            except Exception:
                continue

    def _register_locked(
        self,
        query: AutoRegisterQuery,
        session_id: str,
        matched_roots: list[tuple[Path, str]],
        url_repo: str,
        url_number: int,
    ) -> AutoRegisterReport:
        try:
            snap = self.store.snapshot()
        except (ReviewError, ReviewPortError):
            return AutoRegisterReport(exit_code=0, session_id=session_id)

        tool_use_id = query.tool_use_id.strip()
        if tool_use_id and any(
            l.session_id == session_id and tool_use_id in l.processed_tool_use_ids for l in snap.loops
        ):
            return AutoRegisterReport(exit_code=0, session_id=session_id)

        candidates = [
            l for l in snap.loops
            if l.session_id == session_id and l.pr_number == url_number and l.repo.lower() == url_repo.lower()
        ]
        existing = max(candidates, key=lambda l: l.updated_at) if candidates else None

        others_map: dict[str, ReviewLoop] = {
            l.loop_key: l
            for l in snap.loops
            if l.session_id == session_id and l.occupies_slot and (existing is None or l.loop_key != existing.loop_key)
        }
        owner = snap.owner_loop(session_id)
        if (
            owner is not None
            and owner.occupies_slot
            and (existing is None or owner.loop_key != existing.loop_key)
        ):
            others_map[owner.loop_key] = owner
        if others_map:
            holder = sorted(others_map.values(), key=lambda l: l.updated_at, reverse=True)[0]
            return AutoRegisterReport(
                exit_code=0,
                notice=self.policy.slot_occupied_notice(holder, query.pr_url),
                loop_status=holder.status.value,
                pr_number=holder.pr_number,
                pr_url=holder.pr_url,
                session_id=session_id,
            )

        if existing is not None:
            return AutoRegisterReport(
                exit_code=0,
                loop_status=existing.status.value,
                pr_number=existing.pr_number,
                pr_url=existing.pr_url,
                head_sha=existing.head_sha,
                worktree=existing.worktree,
                session_id=session_id,
            )

        try:
            pr = self.github.pull_request(url_repo, query.pr_url)
        except ReviewPortError:
            return AutoRegisterReport(exit_code=0, session_id=session_id)

        chosen: tuple[Path, str | None] | None = None
        first_rejection_notice = ""
        for root, origin_repo in matched_roots:
            current_branch = self.git.current_branch(root)
            local_head = self.git.head_sha(root)
            facts = BranchMappingFacts(
                local_branch=current_branch,
                local_head=local_head,
                upstream_remote=self.git.branch_remote(root, current_branch) if current_branch else None,
                upstream_merge_ref=self.git.branch_merge_ref(root, current_branch) if current_branch else None,
                remote_tracking_sha=self.git.remote_tracking_sha(root, pr.head_branch) if pr.head_branch else None,
            )
            verdict = self.policy.cross_check(
                pr, url_repo, origin_repo, query.pr_url, facts, query.base_arg
            )
            if verdict.allowed:
                chosen = (root, current_branch)
                break
            if not first_rejection_notice and verdict.notice:
                first_rejection_notice = verdict.notice
        if chosen is None:
            return AutoRegisterReport(
                exit_code=0, notice=first_rejection_notice, session_id=session_id
            )
        root, current_branch = chosen

        now = self.clock.now()
        local_branch = current_branch or pr.head_branch
        snapshot = self._snapshot_or_none(pr, url_repo)
        loop = ReviewLoop.for_attach(
            session_id, url_repo, str(root), pr, local_branch, now, snapshot, query.agent_id.strip()
        )
        if tool_use_id:
            loop.record_tool_use(tool_use_id)
        try:
            self.store.save_loop(loop)
        except (ReviewError, OSError):
            return AutoRegisterReport(exit_code=0, session_id=session_id)

        if pr.is_draft:
            return AutoRegisterReport(
                exit_code=0,
                loop_status=loop.status.value,
                pr_number=pr.number,
                pr_url=pr.url,
                head_sha=pr.head_sha,
                worktree=str(root),
                session_id=session_id,
                registered=True,
                start_wait=False,
            )

        try:
            identity = self.github.check_auth()
            viewer_role = self.github.viewer_permission(url_repo, identity.viewer_login)
        except ReviewPortError as exc:
            if exc.status_code in (401, 403):
                loop.pause(PauseReason.COMMAND_PERMISSION_DENIED, self.clock.now())
                try:
                    self.store.save_loop(loop)
                except ReviewError:
                    return AutoRegisterReport(exit_code=0, session_id=session_id)
                return self._pause_wake_report(loop, f"gh 认证/权限只读核对失败: {exc}")
            return AutoRegisterReport(
                exit_code=0, loop_status=loop.status.value, pr_number=pr.number, session_id=session_id
            )

        try:
            outcome = self.subscription.execute(loop, viewer_role)
            fresh = self.store.snapshot().loop_by_key(loop.loop_key) or loop
        except (ReviewError, OSError):
            return AutoRegisterReport(
                exit_code=0, loop_status=loop.status.value, pr_number=pr.number, session_id=session_id
            )
        loop = fresh
        if loop.status == LoopStatus.PAUSED:
            report = self._pause_wake_report(loop, outcome.reason)
            report_registered = outcome.established or loop.pause_reason == PauseReason.COMMAND_PERMISSION_DENIED
            return AutoRegisterReport(
                exit_code=report.exit_code,
                stderr_lines=report.stderr_lines,
                loop_status=loop.status.value,
                pr_number=loop.pr_number,
                pr_url=loop.pr_url,
                head_sha=loop.head_sha,
                worktree=loop.worktree,
                session_id=session_id,
                registered=report_registered,
                start_wait=False,
            )
        return AutoRegisterReport(
            exit_code=0,
            loop_status=loop.status.value,
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=pr.head_sha,
            worktree=str(root),
            session_id=session_id,
            registered=True,
            start_wait=outcome.established and loop.can_watch,
        )

    def _pause_wake_report(self, loop: ReviewLoop, detail: str) -> AutoRegisterReport:
        if not loop.should_notify_pause() or loop.pause_reason is None:
            return AutoRegisterReport(exit_code=0, loop_status=loop.status.value, session_id=loop.session_id)
        now = self.clock.now()
        loop.mark_pause_notified(loop.pause_reason, now)
        try:
            self.store.save_loop(loop)
        except (ReviewError, OSError):
            return AutoRegisterReport(exit_code=0, loop_status=loop.status.value, session_id=loop.session_id)
        decision = WaitDecision(
            WaitActionKind.WAKE_PAUSE,
            persist=True,
            pause_reason=loop.pause_reason,
            notify_pause=True,
            detail=detail or loop.pause_reason.label_zh(),
        )
        overview = self._overview_lines(loop)
        lines = self.policy.wait_policy.pause_wake_lines(loop, decision, overview)
        return AutoRegisterReport(
            exit_code=2,
            stderr_lines=tuple(lines),
            loop_status=loop.status.value,
            pr_number=loop.pr_number,
            pr_url=loop.pr_url,
            head_sha=loop.head_sha,
            worktree=loop.worktree,
            session_id=loop.session_id,
        )

    def _overview_lines(self, loop: ReviewLoop) -> list[str]:
        try:
            pr = self.github.pull_request(loop.repo, str(loop.pr_number))
            checks = self.github.pr_checks(loop.repo, loop.pr_number)
            identity = self.github.review_identity(loop.repo)
            comments = self.github.issue_comments(loop.repo, loop.pr_number)
            ledger = LedgerCodec().decode_from_comments(comments, identity)
            threads = self.github.review_threads(loop.repo, loop.pr_number)
            activity = self.policy.wait_policy.review_policy.activity_overview(pr.reviews, threads, identity)
            return self.policy.wait_policy.merge_overview_summary(pr, ledger, checks, activity)
        except (ReviewError, OSError):
            return [
                f"AI 评审收敛概况: 暂停时未读取最新 Ledger（本地游标 round={loop.cursor_round}）",
                "PR 可合并概况: 暂停详情见上（普通 CI 失败与人工意见仅列出、不自动修复）",
            ]

    def _snapshot_or_none(self, pr: ReviewPr, target_repo: str) -> ReviewStandardSnapshot | None:
        try:
            info: ReviewAssetInfo = self.assets.info()
            rules = self.policy.attach_rules.review_policy
            model_var = info.review_model_variable or rules.model_variable_name
            override = self.github.repo_variable(target_repo, model_var)
            rules_text = self.github.file_text(target_repo, pr.base_branch, rules.rules_file_name)
            if rules_text is None:
                default_branch = self.github.default_branch(target_repo)
                if default_branch and default_branch != pr.base_branch:
                    rules_text = self.github.file_text(target_repo, default_branch, rules.rules_file_name)
            return self.policy.attach_rules.build_snapshot(info, override, rules_text)
        except (ReviewError, OSError):
            return None


class ResumeReviewLoop:
    """Explicit `review resume` use case: full read-only pre-write gate, then ordered resume."""

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        secret_gate: SecretGatePort,
        assets: ReviewAssetPort,
        clock: Clock,
        sleeper: Sleeper,
        subscription: EnsureReviewSubscription | None = None,
        policy: ResumePolicy | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.secret_gate = secret_gate
        self.assets = assets
        self.clock = clock
        self.sleeper = sleeper
        self.subscription = subscription or EnsureReviewSubscription(store, github, clock, sleeper)
        self.policy = policy or ResumePolicy()

    def execute(self, query: ResumeQuery) -> ResumeReport:
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
        root = self.git.top_level(start)
        if root is None:
            raise ReviewUsageError(f"目标路径不是 Git 仓库（无法解析 git toplevel）: {start}")

        origin_repo = self.policy.review_policy.resolve_repo(self.git.remote_urls(root))
        snap = self.store.snapshot()
        current_branch = self.git.current_branch(root)
        resolution = self.policy.review_policy.resolve_query_target(
            snap, query.session_id, query.selector, origin_repo, root, current_branch
        )
        loop = resolution.loop
        if loop is None or resolution.ambiguous:
            return ResumeReport(
                exit_code=1,
                repo=resolution.target.repo or origin_repo or "",
                worktree=str(root),
                session_id=query.session_id,
                failures=(resolution.note or "未找到当前 session 可恢复的评审循环记录",),
            )

        target_repo = loop.repo
        secret_disabled = self.secret_gate.is_secret_disabled(target_repo)
        auth_error = ""
        permission_error = ""
        viewer_role = ""
        identity = ReviewIdentity(viewer_login="", bot_login=DEFAULT_BOT_LOGIN)
        try:
            auth_identity = self.github.check_auth()
            identity = ReviewIdentity(viewer_login=auth_identity.viewer_login, bot_login=identity.bot_login)
            try:
                viewer_role = self.github.viewer_permission(target_repo, identity.viewer_login)
            except ReviewPortError as exc:
                permission_error = str(exc)
        except ReviewPortError as exc:
            auth_error = str(exc)

        pr: ReviewPr | None = None
        pr_error = ""
        try:
            pr = self.github.pull_request(target_repo, str(loop.pr_number))
        except ReviewPortError as exc:
            pr_error = str(exc)

        ledger: ReviewLedger | None = None
        comments: list[IssueComment] = []
        comments_error = ""
        try:
            bot_identity = self.github.review_identity(target_repo)
            identity = ReviewIdentity(viewer_login=identity.viewer_login, bot_login=bot_identity.bot_login)
            comments = self.github.issue_comments(target_repo, loop.pr_number)
            ledger = self.policy.codec.decode_from_comments(comments, identity)
        except ReviewPortError as exc:
            comments_error = str(exc)

        threads = []
        threads_error = ""
        try:
            threads = self.github.review_threads(target_repo, loop.pr_number)
        except ReviewPortError as exc:
            threads_error = str(exc)

        human_signals = self.policy.human_rules.assess(
            pr.reviews if pr is not None else (),
            threads,
            comments,
            pr.review_decision if pr is not None else "",
            identity,
        )
        snapshot_now = None
        snapshot_error = ""
        if pr is not None:
            try:
                snapshot_now = self._current_snapshot(pr, target_repo)
            except ReviewPortError as exc:
                snapshot_error = str(exc)

        dirty = tuple(self.git.dirty_entries(root))
        local_head = self.git.head_sha(root)
        branch_facts = BranchMappingFacts(
            local_branch=current_branch,
            local_head=local_head,
            upstream_remote=self.git.branch_remote(root, current_branch) if current_branch else None,
            upstream_merge_ref=self.git.branch_merge_ref(root, current_branch) if current_branch else None,
            remote_tracking_sha=self.git.remote_tracking_sha(root, pr.head_branch) if pr is not None and pr.head_branch else None,
        )
        facts = ResumeGateFacts(
            loop=loop,
            pr=pr,
            root=root,
            session_id=query.session_id,
            origin_repo=origin_repo,
            current_branch=current_branch,
            local_head=local_head,
            branch_facts=branch_facts,
            dirty_entries=dirty,
            ledger=ledger,
            human_signals=human_signals,
            snapshot_now=snapshot_now,
            auth_error=auth_error,
            viewer_role=viewer_role,
            permission_error=permission_error,
            secret_disabled=secret_disabled,
            pr_error=pr_error,
            comments_error=comments_error,
            threads_error=threads_error,
            snapshot_error=snapshot_error,
            slot_owner_key=snap.session_owners.get(loop.session_id, ""),
        )
        decision = self.policy.evaluate_gate(facts)
        if not decision.allowed or pr is None or snapshot_now is None:
            return ResumeReport(
                exit_code=1,
                repo=loop.repo,
                pr_number=loop.pr_number,
                pr_url=(pr.url if pr is not None else loop.pr_url),
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                worktree=str(root),
                session_id=loop.session_id,
                pre_write_rejected=True,
                failures=decision.failures,
                notes=decision.notes,
            )

        previous_head_sha = loop.head_sha
        previous_pause_reason = loop.pause_reason
        now = self.clock.now()
        label_present = pr.has_label(self.policy.subscription_label)
        always_sent = False
        label_fallback_used = False
        if not label_present:
            loop.prepare_label_repair(now)
            outcome = self.subscription.execute(loop, facts.viewer_role)
            always_sent = outcome.comment_sent
            label_fallback_used = outcome.label_fallback_used
            label_present = outcome.label_present or outcome.established
            if not outcome.established or not outcome.label_present:
                if loop.status != LoopStatus.PAUSED:
                    loop.pause(
                        PauseReason.COMMAND_PERMISSION_DENIED if outcome.permission_denied else PauseReason.NETWORK_ERROR,
                        self.clock.now(),
                    )
                    self.store.save_batch((loop,))
                return ResumeReport(
                    exit_code=1,
                    repo=loop.repo,
                    pr_number=loop.pr_number,
                    pr_url=pr.url,
                    head_sha=loop.head_sha,
                    loop_status=loop.status.value,
                    pause_reason=loop.pause_reason,
                    worktree=str(root),
                    session_id=loop.session_id,
                    always_sent=always_sent,
                    label_present=label_present,
                    label_fallback_used=label_fallback_used,
                    failures=(outcome.reason or "恢复评审订阅 label 失败",),
                )

        fresh_ledger = ledger
        fresh_comments = comments
        try:
            fresh_comments, fresh_ledger = self._read_remote_ledger(loop, identity)
        except ReviewPortError as exc:
            loop.pause(PauseReason.NETWORK_ERROR, self.clock.now())
            self.store.save_batch((loop,))
            return ResumeReport(
                exit_code=1,
                repo=loop.repo,
                pr_number=loop.pr_number,
                pr_url=pr.url,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                worktree=str(root),
                session_id=loop.session_id,
                always_sent=always_sent,
                label_present=label_present,
                label_fallback_used=label_fallback_used,
                failures=(f"恢复 label 后读取远端 Ledger 失败，已安全暂停: {exc}",),
            )

        escalated_reset, trigger_review = self.policy.plan_review_trigger(
            previous_pause_reason, fresh_ledger, pr.head_sha
        )
        review_comment_sent = False
        if trigger_review:
            try:
                self.github.post_comment(loop.repo, loop.pr_number, REVIEW_COMMAND)
                review_comment_sent = True
            except ReviewPortError as exc:
                denied = self.subscription.rules.is_permission_denied_error(exc)
                loop.pause(PauseReason.COMMAND_PERMISSION_DENIED if denied else PauseReason.NETWORK_ERROR, self.clock.now())
                self.store.save_batch((loop,))
                return ResumeReport(
                    exit_code=1,
                    repo=loop.repo,
                    pr_number=loop.pr_number,
                    pr_url=pr.url,
                    head_sha=loop.head_sha,
                    loop_status=loop.status.value,
                    pause_reason=loop.pause_reason,
                    worktree=str(root),
                    session_id=loop.session_id,
                    always_sent=always_sent,
                    label_present=label_present,
                    label_fallback_used=label_fallback_used,
                    failures=(f"发送精确 @claude review 命令失败: {exc}",),
                )

        after_comments, after_ledger = fresh_comments, fresh_ledger
        try:
            after_comments, after_ledger = self._read_remote_ledger(loop, identity)
        except ReviewPortError:
            pass
        stop_ids = self.policy.stop_comment_ids(after_comments, identity)
        stop_ids = tuple(dict.fromkeys((*self.policy.stop_comment_ids(comments, identity), *stop_ids)))
        if not loop.complete_resume(
            pr.head_sha,
            snapshot_now,
            now,
            self.policy.review_policy.wait_budget_seconds,
            ledger=fresh_ledger,
            trigger_review=trigger_review,
            stop_comment_ids=stop_ids,
        ):
            return ResumeReport(
                exit_code=1,
                repo=loop.repo,
                pr_number=loop.pr_number,
                pr_url=pr.url,
                head_sha=loop.head_sha,
                loop_status=loop.status.value,
                pause_reason=loop.pause_reason,
                worktree=str(root),
                session_id=loop.session_id,
                pre_write_rejected=True,
                failures=("模型 complete_resume 守卫拒绝转换，未写入状态",),
            )
        self.store.save_batch((loop,))
        return ResumeReport(
            exit_code=0,
            repo=loop.repo,
            pr_number=loop.pr_number,
            pr_url=pr.url,
            head_sha=loop.head_sha,
            loop_status=loop.status.value,
            worktree=str(root),
            session_id=loop.session_id,
            resumed=True,
            previous_head_sha=previous_head_sha,
            previous_pause_reason=previous_pause_reason,
            escalated_reset=escalated_reset,
            always_sent=always_sent,
            review_comment_sent=review_comment_sent,
            label_present=label_present,
            label_fallback_used=label_fallback_used,
            ledger_round=after_ledger.round if after_ledger is not None else None,
            ledger_status=after_ledger.status.value if after_ledger is not None else "",
            wait_command=self.policy.wait_command(loop),
            status_command=self.policy.status_command(loop),
            notes=decision.notes,
        )

    def _read_remote_ledger(
        self, loop: ReviewLoop, identity: ReviewIdentity
    ) -> tuple[list[IssueComment], ReviewLedger | None]:
        comments = self.github.issue_comments(loop.repo, loop.pr_number)
        return comments, self.policy.codec.decode_from_comments(comments, identity)

    def _current_snapshot(self, pr: ReviewPr, target_repo: str) -> ReviewStandardSnapshot:
        info: ReviewAssetInfo = self.assets.info()
        policy = self.policy.review_policy
        model_var = info.review_model_variable or policy.model_variable_name
        override = self.github.repo_variable(target_repo, model_var)
        rules_text = self.github.file_text(target_repo, pr.base_branch, policy.rules_file_name)
        if rules_text is None:
            default_branch = self.github.default_branch(target_repo)
            if default_branch and default_branch != pr.base_branch:
                rules_text = self.github.file_text(target_repo, default_branch, policy.rules_file_name)
        return policy.build_snapshot(info.action_sha, override, info.default_review_model, rules_text)


class EndSessionReviewLoops:
    """One-time local SessionEnd cleanup: pauses local loops and revokes leases without any remote port."""

    def __init__(self, store: LoopStateStore, clock: Clock) -> None:
        self.store = store
        self.clock = clock

    def execute(self, query: SessionEndQuery) -> SessionEndReport:
        session_id = (query.session_id or "").strip()
        if not session_id:
            return SessionEndReport(exit_code=0)
        snap = self.store.snapshot()
        now = self.clock.now()
        touched: list[ReviewLoop] = []
        paused_numbers: list[int] = []
        for loop in snap.loops:
            if loop.session_id != session_id or loop.is_terminal:
                continue
            was_active_local = loop.status in (
                LoopStatus.PENDING,
                LoopStatus.WATCHING,
                LoopStatus.FIXING,
            )
            if loop.end_session(now):
                touched.append(loop)
                if was_active_local:
                    paused_numbers.append(loop.pr_number)
        if touched:
            self.store.save_batch(touched)
        notice = ""
        if paused_numbers or touched:
            notice = (
                f"Sagittarius 评审会话结束本地清理：已将本会话 {len(paused_numbers)} 个非终态循环"
                f"（PR {', '.join(f'#{n}' for n in paused_numbers) if paused_numbers else '见 status'}）转为 paused(session-closed)"
                f"并吊销 watcher 租约（睡眠中的后台等待将在下次唤醒时自行退出 0，不占槽位外资源）；"
                f"未发送 `{STOP_COMMAND}`、未移除远端 label、未调用任何网络接口。{SESSION_CLOSED_COST_NOTICE}。"
                f"恢复该会话后可用 `review reconcile` 或显式 `review resume`（须上下文严格对齐）继续本地等待。"
            )
        return SessionEndReport(
            exit_code=0,
            session_id=session_id,
            paused_count=len(paused_numbers),
            pr_numbers=tuple(sorted(paused_numbers)),
            notice=notice,
        )


class ReconcileReviewLoop:
    """Local lifecycle reconcile: throttled draft pending->ready activation and aligned session-closed resume.

    Never auto-resumes paused loops other than `session-closed`, never resurrects terminal
    loops, never auto-fixes `converged`, and performs local context checks before any
    remote read so pure local mismatches cause zero network calls and zero state writes.
    """

    def __init__(
        self,
        store: LoopStateStore,
        github: ReviewGitHubPort,
        git: ReviewGitPort,
        secret_gate: SecretGatePort,
        assets: ReviewAssetPort,
        clock: Clock,
        subscription: EnsureReviewSubscription,
        waiter: WaitReviewLoop,
        policy: ReviewLifecyclePolicy | None = None,
    ) -> None:
        self.store = store
        self.github = github
        self.git = git
        self.secret_gate = secret_gate
        self.assets = assets
        self.clock = clock
        self.subscription = subscription
        self.waiter = waiter
        self.policy = policy or ReviewLifecyclePolicy()

    def execute(self, query: ReconcileQuery) -> ReconcileReport:
        session_id = (query.session_id or "").strip()
        if not session_id:
            return ReconcileReport(exit_code=0)
        start = query.start.expanduser().resolve()
        if not start.is_dir():
            if query.explicit:
                raise ReviewUsageError(f"--root 路径不存在或不是目录: {start}")
            return ReconcileReport(exit_code=0)

        try:
            snap = self.store.snapshot()
        except (ReviewPortError, OSError):
            return ReconcileReport(exit_code=0)
        candidates = [
            loop for loop in snap.loops
            if loop.session_id == session_id and self.policy.is_reconcile_candidate(loop)
        ]
        if query.selector is not None and str(query.selector).strip():
            target_num = self._selector_number(str(query.selector).strip())
            candidates = [loop for loop in candidates if loop.pr_number == target_num]
        if not candidates:
            return ReconcileReport(exit_code=0)

        lock_key = f"{session_id}#lifecycle-reconcile"
        try:
            acquired = self.waiter.locks.acquire(lock_key)
        except ReviewPortError:
            return ReconcileReport(exit_code=0)
        if not acquired:
            return ReconcileReport(exit_code=0)
        try:
            return self._reconcile_locked(candidates, query, session_id, start)
        except (ReviewPortError, OSError):
            return ReconcileReport(exit_code=0)
        finally:
            try:
                self.waiter.locks.release(lock_key)
            except Exception:
                pass

    def _selector_number(self, clean: str) -> int:
        if clean.isdigit() and int(clean) >= 1:
            return int(clean)
        match = PR_URL_RE.match(clean)
        if match:
            return int(match.group(3))
        raise ReviewUsageError(f"非法 PR 选择器 {clean!r}：须为 PR URL 或正整数编号")

    def _pick_loop(
        self, candidates: list[ReviewLoop], snap: LoopStoreSnapshot, session_id: str
    ) -> ReviewLoop:
        if len(candidates) == 1:
            return candidates[0]
        owned = snap.owner_loop(session_id)
        if owned is not None and any(c.loop_key == owned.loop_key for c in candidates):
            return next(c for c in candidates if c.loop_key == owned.loop_key)
        return max(candidates, key=lambda item: (item.updated_at, item.pr_number))

    def _reconcile_locked(
        self,
        candidates: list[ReviewLoop],
        query: ReconcileQuery,
        session_id: str,
        start: Path,
    ) -> ReconcileReport:
        snap = self.store.snapshot()
        fresh_candidates = []
        for candidate in candidates:
            fresh = snap.loop_by_key(candidate.loop_key)
            if fresh is not None and fresh.session_id == session_id and self.policy.is_reconcile_candidate(fresh):
                fresh_candidates.append(fresh)
        if not fresh_candidates:
            return ReconcileReport(exit_code=0)
        target = self._pick_loop(fresh_candidates, snap, session_id)
        loop_key = target.loop_key

        root = self.git.top_level(start)
        if root is None:
            return self._kept_report(target, query, "无法解析本地 git 仓库根（零网络调用）")
        now = self.clock.now()
        current_branch = self.git.current_branch(root)
        if not self.policy.local_reconcile_allowed(
            target, root, current_branch, now, query.tool_use_id, query.explicit
        ):
            detail = (
                f"本地上下文/最小间隔未满足（本地路径或当前分支 {current_branch or 'detached'} 不匹配，"
                f"或距上次轻量核对不足 {int(self.policy.min_check_interval_seconds)} 秒或 tool_use_id 重复；零网络调用）"
            )
            return self._kept_report(target, query, detail)

        origin_repo = self.policy.review_policy.resolve_repo(self.git.remote_urls(root))
        if origin_repo and target.repo.lower() != origin_repo.lower():
            return self._kept_report(target, query, "本地 origin 仓库与循环绑定仓库不一致（零网络调用）")
        if self.secret_gate.is_secret_disabled(target.repo):
            return self._kept_report(target, query, "仓库处于 secret-missing 禁用状态（未发网络查询）")

        try:
            pr = self.github.pull_request(target.repo, str(target.pr_number))
        except ReviewPortError:
            return ReconcileReport(exit_code=0, action="read-failed")

        if target.status == LoopStatus.PENDING:
            return self._reconcile_pending(loop_key, pr, query, session_id, now)
        return self._reconcile_session_closed(loop_key, pr, query, session_id, root, current_branch, now)

    def _reconcile_pending(
        self,
        loop_key: str,
        pr: ReviewPr,
        query: ReconcileQuery,
        session_id: str,
        now: float,
    ) -> ReconcileReport:
        fresh = self.store.snapshot().loop_by_key(loop_key)
        if fresh is None or fresh.status != LoopStatus.PENDING or fresh.session_id != session_id:
            return ReconcileReport(exit_code=0)
        loop = fresh
        loop.note_lightweight_check(now, query.tool_use_id)
        if not pr.is_open:
            loop.close(pr.is_merged, now)
            self.store.save_batch((loop,))
            return ReconcileReport(
                exit_code=0,
                action="closed",
                loop_status=loop.status.value,
                pr_number=loop.pr_number,
                stdout_lines=(f"PR #{pr.number} 已关闭（merged={pr.is_merged}），pending 循环转终态 {loop.status.value}，未做任何远端写。",) if query.explicit else (),
            )
        if pr.head_branch != loop.head_branch:
            self.store.save_loop(loop)
            return self._kept_report(loop, query, f"远端 PR head 分支 {pr.head_branch} 与记录 {loop.head_branch} 不一致")
        if pr.is_draft:
            loop.align_pending_head(pr.head_sha, now)
            self.store.save_loop(loop)
            return self._kept_report(
                loop,
                query,
                f"PR 仍为 draft，保持 pending 本地登记（不做订阅、不加 label、不进入后台自旋；仅更新最近轻量核对时间与 head）",
            )

        loop.align_pending_head(pr.head_sha, now)
        self.store.save_loop(loop)
        try:
            auth_identity = self.github.check_auth()
            viewer_role = self.github.viewer_permission(loop.repo, auth_identity.viewer_login)
        except ReviewPortError:
            return ReconcileReport(
                exit_code=0,
                action="auth-unavailable",
                loop_status=loop.status.value,
                pr_number=loop.pr_number,
                notice=self.policy.reconcile_notice(loop, "已确认 draft 转 ready，但 gh 认证/权限查询暂不可用，保持 pending 待下次轻量核对或显式 resume") if not query.explicit else "",
            )
        outcome = self.subscription.execute(loop, viewer_role)
        after = self.store.snapshot().loop_by_key(loop_key) or loop
        if after.status == LoopStatus.PAUSED:
            if after.pause_reason is not None and after.notified_pause_reason != after.pause_reason.value:
                after.mark_pause_notified(after.pause_reason, self.clock.now())
                self.store.save_batch((after,))
            return ReconcileReport(
                exit_code=0,
                action="subscribe-paused",
                loop_status=after.status.value,
                pause_reason=after.pause_reason,
                pr_number=after.pr_number,
                notice=self.policy.reconcile_notice(loop, f"ready 自动订阅未建立：{outcome.reason}；已进入 {after.pause_reason.value if after.pause_reason else 'paused'} 暂停"),
            )
        if outcome.established and after.can_watch:
            if not query.enter_wait:
                lines = (
                    f"draft 已转 ready：pending 自动订阅完成（established=True，发送 always={outcome.comment_sent}，兜底补 label={outcome.label_fallback_used}），"
                    f"循环进入 watching（PR #{after.pr_number}）。衔接有界等待请运行 `review wait {after.pr_number} --root {loop.worktree} --session-id {session_id}`。",
                )
                return ReconcileReport(
                    exit_code=0,
                    action="subscribed",
                    loop_status=after.status.value,
                    pr_number=after.pr_number,
                    stdout_lines=lines,
                )
            return self._enter_wait(after, session_id)
        return ReconcileReport(
            exit_code=0,
            action="pending-kept",
            loop_status=after.status.value,
            pr_number=after.pr_number,
            notice=self.policy.reconcile_notice(after, f"draft 转 ready 核对后暂未建立订阅（{outcome.reason}），保持当前状态"),
        )

    def _reconcile_session_closed(
        self,
        loop_key: str,
        pr: ReviewPr,
        query: ReconcileQuery,
        session_id: str,
        root: Path,
        current_branch: str | None,
        now: float,
    ) -> ReconcileReport:
        fresh = self.store.snapshot().loop_by_key(loop_key)
        if fresh is None or fresh.session_id != session_id or not self.policy.is_auto_resumable_candidate(fresh):
            return ReconcileReport(exit_code=0)
        loop = fresh
        label_present = pr.has_label(self.policy.review_policy.subscription_label_name)
        ledger: ReviewLedger | None = None
        remote_stop_present = True
        comments: list[IssueComment] = []
        try:
            identity = self.github.review_identity(loop.repo)
            comments = self.github.issue_comments(loop.repo, loop.pr_number)
            ledger = self.policy.codec.decode_from_comments(comments, identity)
            remote_stop_present = self.policy.wait_rules.find_remote_stop_comment(loop, comments, identity) is not None
        except ReviewPortError:
            return ReconcileReport(exit_code=0, action="read-failed")

        snapshot_now = self._snapshot_now(loop.repo, pr)
        local_head = self.git.head_sha(root)
        branch_facts = BranchMappingFacts(
            local_branch=current_branch,
            local_head=local_head,
            upstream_remote=self.git.branch_remote(root, current_branch) if current_branch else None,
            upstream_merge_ref=self.git.branch_merge_ref(root, current_branch) if current_branch else None,
            remote_tracking_sha=self.git.remote_tracking_sha(root, pr.head_branch) if pr.head_branch else None,
        )
        mapping_error = self.policy.attach_rules.branch_mapping_rejection(pr, branch_facts)
        reasons = self.policy.session_resume_rejections(
            loop=loop,
            root=root,
            branch_facts=branch_facts,
            pr=pr,
            ledger=ledger,
            label_present=label_present,
            remote_stop_present=remote_stop_present,
            snapshot_now=snapshot_now,
            mapping_error=mapping_error,
            secret_disabled=False,
        )
        if reasons or snapshot_now is None:
            reason_items = tuple(reasons) or ("评审标准快照计算失败",)
            lines = tuple(
                [
                    f"review reconcile 保持暂停（PR #{loop.pr_number}，pause_reason={loop.pause_reason.value if loop.pause_reason else '无'}，未改本地状态、未发远端写）："
                ]
                + [f"  - {item}" for item in reason_items]
                + [f"  可显式恢复（通过全量只读校验后才恢复）: {self.policy.resume_command(loop)}", f"  只读状态: {self.policy.reconcile_notice(loop, SESSION_CLOSED_COST_NOTICE)}"]
            )
            return ReconcileReport(
                exit_code=0,
                action="kept-paused",
                loop_status=loop.status.value,
                pr_number=loop.pr_number,
                pause_reason=loop.pause_reason,
                failures=reason_items,
                stdout_lines=lines if query.explicit else (),
            )

        if not loop.complete_resume(
            pr.head_sha,
            snapshot_now,
            now,
            self.policy.review_policy.wait_budget_seconds,
            ledger=ledger,
            trigger_review=False,
            stop_comment_ids=loop.acknowledged_stop_comment_ids,
        ):
            return ReconcileReport(exit_code=0, action="kept-paused")
        self.store.save_batch((loop,))

        if not query.enter_wait:
            lines = (
                f"review reconcile 已在严格上下文对齐后恢复 session-closed 循环：PR #{loop.pr_number} 进入 watching（head={loop.head_sha}，cursor_round={loop.cursor_round}，未发远端评论/label 写）。",
                f'进入有界等待: python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review wait {loop.pr_number} --root {loop.worktree} --session-id {session_id}',
            )
            return ReconcileReport(
                exit_code=0,
                action="resumed",
                loop_status=loop.status.value,
                pr_number=loop.pr_number,
                stdout_lines=lines,
            )
        return self._enter_wait(loop, session_id)

    def _enter_wait(self, loop: ReviewLoop, session_id: str) -> ReconcileReport:
        try:
            wait_report = self.waiter.execute(
                WaitQuery(
                    start=Path(loop.worktree),
                    selector=str(loop.pr_number),
                    session_id=session_id,
                )
            )
        except (ReviewError, OSError):
            return ReconcileReport(exit_code=0, action="wait-error", pr_number=loop.pr_number)
        code = 2 if wait_report.exit_code == 2 else 0
        after = self.store.snapshot().loop_by_key(loop.loop_key) or loop
        return ReconcileReport(
            exit_code=code,
            stderr_lines=wait_report.stderr_lines if code == 2 else (),
            action="wait-wake" if code == 2 else "wait-exit",
            loop_status=after.status.value,
            pr_number=after.pr_number,
            pause_reason=after.pause_reason,
        )

    def _snapshot_now(self, repo: str, pr: ReviewPr) -> ReviewStandardSnapshot | None:
        rules = self.policy.review_policy
        try:
            info = self.assets.info()
            model_var = info.review_model_variable or rules.model_variable_name
            override = self.github.repo_variable(repo, model_var)
            rules_text = self.github.file_text(repo, pr.base_branch, rules.rules_file_name)
            if rules_text is None:
                default_branch = self.github.default_branch(repo)
                if default_branch and default_branch != pr.base_branch:
                    rules_text = self.github.file_text(repo, default_branch, rules.rules_file_name)
            return rules.build_snapshot(info.action_sha, override, info.default_review_model, rules_text)
        except (ReviewPortError, OSError):
            return None

    def _kept_report(self, loop: ReviewLoop, query: ReconcileQuery, detail: str) -> ReconcileReport:
        lines = (
            f"review reconcile 未恢复/未订阅（PR #{loop.pr_number}，status={loop.status.value}）：{detail}",
            f"只读查看: python3 \"${{CLAUDE_PLUGIN_ROOT}}/cli.py\" review status {loop.pr_number} --root {loop.worktree} --session-id {loop.session_id}",
        ) if query.explicit else ()
        return ReconcileReport(
            exit_code=0,
            action="kept",
            loop_status=loop.status.value,
            pr_number=loop.pr_number,
            pause_reason=loop.pause_reason,
            stdout_lines=lines,
        )
