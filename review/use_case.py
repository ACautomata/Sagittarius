"""Use cases orchestrating Sagittarius AI review loop ports.

`InspectReviewStatus` is strictly read-only: it loads local cursor snapshots via
shared-lock reads, queries GitHub read-only endpoints and local read-only git
state, then delegates all convergence, classification, consistency, target
selection, and snapshot drift rules to `ReviewPolicy` and domain models. It never
persists loop state, writes leases, posts comments, or mutates labels.
"""

from __future__ import annotations

from review.model import (
    ReviewIdentity,
    ReviewLedger,
    ReviewLoop,
    ReviewPolicy,
    ReviewPr,
    ReviewStateCorruptedError,
    ReviewUsageError,
    ReviewStandardSnapshot,
    StatusQuery,
    StatusReport,
    LedgerCodec,
    LoopStoreSnapshot,
    IssueComment,
)
from review.repository import (
    LocalReadinessPort,
    LoopStateStore,
    ReviewAssetPort,
    ReviewGitHubPort,
    ReviewGitPort,
    SecretGatePort,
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
