"""Outer CLI adapter for `cli.py review` (composition root for the review domain)."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.process import SubprocessRunner
from adapters.review_format import ReviewReportFormatter
from adapters.review_github import GhReviewGateway
from adapters.review_git import LocalReviewGit
from adapters.review_ledger import LedgerMarkerCodec
from adapters.review_publish import ReviewCommitPushGate
from adapters.review_readiness import CiReviewAssets, LocalReviewReadiness
from adapters.review_store import FileLoopStateStore, FileWaitLockStore
from adapters.review_verify import (
    EnvironmentVerificationPolicyLoader,
    LocalVerificationDeclarationParser,
    LocalVerificationFiles,
    LocalVerificationProcess,
)
from adapters.secret_gate import FileSecretGateStore
from pythonlint.repository import CommandRunner
from review.model import (
    AttachQuery,
    AttachStopPolicy,
    ReconcileQuery,
    ReviewError,
    ReviewFixPolicy,
    ReviewPublishPolicy,
    ReviewLifecyclePolicy,
    ReviewPortError,
    ReviewPortErrorKind,
    PrepareQuery,
    PublishQuery,
    VerifyQuery,
    ResumeQuery,
    ReviewUsageError,
    ReviewWaitPolicy,
    StatusQuery,
    StopQuery,
    WaitQuery,
)
from review.repository import Clock, LoopStateStore, Sleeper, WaitLockPort
from review.use_case import (
    AttachReviewLoop,
    EnsureReviewSubscription,
    InspectReviewStatus,
    PrepareReviewFix,
    PublishReviewFix,
    ReconcileReviewLoop,
    ResumeReviewLoop,
    StopReviewLoop,
    VerificationExecutor,
    VerifyReviewFix,
    WaitReviewLoop,
)


class SystemClock:
    """Production Clock port backed by wall-clock epoch seconds."""

    def now(self) -> float:
        return time.time()


class TimeSleeper:
    """Production Sleeper port backed by time.sleep (never called by `status`)."""

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class ReviewCli:
    """Configures and executes `review` subcommands (`status`, `attach`/`stop`, `prepare`/`verify`/`publish`, `wait`, `resume`)."""

    def __init__(
        self,
        asset_catalog: CiAssetCatalog | None = None,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
        rules: AttachStopPolicy | None = None,
        store: LoopStateStore | None = None,
        wait_lock: WaitLockPort | None = None,
        wait_policy: ReviewWaitPolicy | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.asset_catalog = asset_catalog
        self.clock = clock or SystemClock()
        self.sleeper = sleeper or TimeSleeper()
        self.rules = rules or AttachStopPolicy()
        self.store = store
        self.wait_lock = wait_lock
        self.wait_policy = wait_policy
        self.runner = runner
        self.formatter = ReviewReportFormatter()

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.description = (
            "Sagittarius AI review loop commands. `status` is strictly read-only: it never writes state files, "
            "leases, comments, labels, or code, and never triggers review runs.\n"
            "Exit codes: 0 = operation/status query succeeded; 1 = permission, validation, remote failure, "
            "or local state corruption; 2 = invalid arguments or non-git --root."
        )
        parser.formatter_class = argparse.RawDescriptionHelpFormatter
        sub = parser.add_subparsers(dest="review_command", required=True)
        status_parser = sub.add_parser(
            "status",
            help="Read-only diagnosis of local loop, Review Ledger, label, snapshot, and PR/CI status",
        )
        status_parser.add_argument(
            "selector",
            nargs="?",
            default=None,
            help="optional PR URL (https://github.com/<owner>/<repo>/pull/<N>) or positive PR number",
        )
        status_parser.add_argument(
            "--root",
            default=None,
            help="target local git repository path (default: current working directory)",
        )
        status_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id used to look up the session's bound review loop (default: session env var)",
        )

        attach_parser = sub.add_parser(
            "attach",
            help="Validate and safely attach an open same-repo PR to this session's review loop (draft -> pending)",
        )
        attach_parser.add_argument(
            "selector",
            help="required PR URL (https://github.com/<owner>/<repo>/pull/<N>) or positive PR number",
        )
        attach_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        attach_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the single loop slot (default: session env var)",
        )
        attach_parser.add_argument(
            "--agent-id",
            default="",
            help="optional originating subagent id recorded for audit only",
        )

        stop_parser = sub.add_parser(
            "stop",
            help="Stop local loop first and release session slot, then post exact @claude review stop and ensure label removal",
        )
        stop_parser.add_argument(
            "selector",
            nargs="?",
            default=None,
            help="optional PR URL or positive PR number (default: loop owned by current root session)",
        )
        stop_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        stop_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the loop (default: session env var)",
        )

        prepare_parser = sub.add_parser(
            "prepare",
            help="Run full pre-fix gates, enter fixing, and print open Important summary + native verification plan (never commits/pushes)",
        )
        prepare_parser.add_argument(
            "selector",
            help="required PR URL (https://github.com/<owner>/<repo>/pull/<N>) or positive PR number",
        )
        prepare_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        prepare_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the loop (default: session env var)",
        )

        verify_parser = sub.add_parser(
            "verify",
            help="Run discovered native verification in fixing loop without committing/pushing (preserves scene on failure)",
        )
        verify_parser.add_argument(
            "selector",
            nargs="?",
            default=None,
            help="optional PR URL or positive PR number (default: loop owned by current root session)",
        )
        verify_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        verify_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the loop (default: session env var)",
        )

        wait_parser = sub.add_parser(
            "wait",
            help=(
                "Bounded single-flight review wait (<=540s per segment, 10->20->30s backoff). "
                "Exit 2 ONLY for wake events (open Important / converged / escalated / first notifiable pause / segment rewait); "
                "all non-wake exits are silent exit 0."
            ),
        )
        wait_parser.add_argument(
            "selector",
            nargs="?",
            default=None,
            help="PR URL or positive PR number (default: loop owned by --session-id)",
        )
        wait_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        wait_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the loop (default: session env var)",
        )
        wait_parser.add_argument(
            "--wait-generation",
            type=int,
            default=None,
            help="expected wait_generation handoff fence for exact segment continuation",
        )

        publish_parser = sub.add_parser(
            "publish",
            help=(
                "Controlled post-edit sub-step: re-run all gates + native verification, stage ONLY explicit --files, "
                "at most one Conventional Commit, recheck remote head, push HEAD:refs/heads/<PR head branch>, "
                "record new head -> watching -> shared bounded wait. Never launches an LLM/agent."
            ),
        )
        publish_parser.add_argument(
            "selector",
            nargs="?",
            default=None,
            help="optional PR URL or positive PR number (default: loop owned by --session-id)",
        )
        publish_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        publish_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the loop (default: session env var)",
        )
        publish_parser.add_argument(
            "--files",
            "--file",
            dest="files",
            action="extend",
            nargs="+",
            required=True,
            help="explicit fix file relative paths (space-separated after --files, repeated --files, or comma-separated)",
        )
        publish_parser.add_argument(
            "--message",
            "-m",
            dest="message",
            required=True,
            help="Conventional Commit message (e.g. 'fix(scope): describe fix', GF201-GF205 compliant)",
        )
        publish_parser.add_argument(
            "--no-wait",
            dest="no_wait",
            action="store_true",
            help="after successful push and transition to watching, skip in-process shared wait segment",
        )

        resume_parser = sub.add_parser(
            "resume",
            help=(
                "Explicitly resume a paused (or re-alignable) review loop after full read-only validation; "
                "only explicit resume on escalated resets remote round budget"
            ),
        )
        resume_parser.add_argument(
            "selector",
            nargs="?",
            default=None,
            help="optional PR URL or positive PR number (default: loop owned by --session-id)",
        )
        resume_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        resume_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the loop (default: session env var)",
        )

        reconcile_parser = sub.add_parser(
            "reconcile",
            help=(
                "Lightweight local lifecycle reconcile: throttled draft pending->ready subscription or "
                "strictly context-aligned session-closed auto-resume (never auto-resumes other pause reasons)"
            ),
        )
        reconcile_parser.add_argument(
            "selector",
            nargs="?",
            default=None,
            help="optional PR URL or positive PR number (default: session's bound reconcile candidate)",
        )
        reconcile_parser.add_argument(
            "--root",
            default=None,
            help="target worktree/repository path (default: current working directory)",
        )
        reconcile_parser.add_argument(
            "--session-id",
            default=None,
            help="root session id owning the loop (default: session env var)",
        )
        reconcile_parser.add_argument(
            "--no-wait",
            action="store_true",
            help="only align/verify and restore watching without entering bounded review wait",
        )

    def execute(self, args: argparse.Namespace) -> int:
        verb = getattr(args, "review_command", None)
        if verb == "status":
            return self.run_status(args)
        if verb == "attach":
            return self.run_attach(args)
        if verb == "stop":
            return self.run_stop(args)
        if verb == "prepare":
            return self.run_prepare(args)
        if verb == "verify":
            return self.run_verify(args)
        if verb == "publish":
            return self.run_publish(args)
        if verb == "wait":
            return self.run_wait(args)
        if verb == "resume":
            return self.run_resume(args)
        if verb == "reconcile":
            return self.run_reconcile(args)
        return 2

    @staticmethod
    def _session_id(args: argparse.Namespace) -> str:
        return (
            getattr(args, "session_id", None)
            or os.environ.get("CLAUDE_SESSION_ID")
            or os.environ.get("CLAUDE_CODE_SESSION_ID")
            or ""
        )

    def run_status(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        use_case = InspectReviewStatus(
            store=FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner),
            git=LocalReviewGit(runner),
            readiness=LocalReviewReadiness(runner),
            secret_gate=FileSecretGateStore.from_environment(),
            assets=CiReviewAssets(self.asset_catalog),
            codec=LedgerMarkerCodec(),
        )
        try:
            report = use_case.execute(
                StatusQuery(start=start, selector=args.selector, session_id=session_id)
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review status 参数错误: {exc}"), file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(self.formatter.redact_text(f"review status 查询失败: {exc}"), file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(self.formatter.redact_text(f"review status 失败: {exc}"), file=sys.stderr)
            return 1
        except OSError as exc:
            print(self.formatter.redact_text(f"review status 本地 I/O 失败: {exc}"), file=sys.stderr)
            return 1

        print("\n".join(self.formatter.status_lines(report)))
        return report.exit_code

    def run_attach(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        store = FileLoopStateStore.from_environment()
        github = GhReviewGateway(runner, cwd=start)
        use_case = AttachReviewLoop(
            store=store,
            github=github,
            git=LocalReviewGit(runner),
            secret_gate=FileSecretGateStore.from_environment(),
            assets=CiReviewAssets(self.asset_catalog),
            clock=self.clock,
            sleeper=self.sleeper,
            subscription=EnsureReviewSubscription(store, github, self.clock, self.sleeper, self.rules),
            rules=self.rules,
        )
        try:
            report = use_case.execute(
                AttachQuery(
                    start=start,
                    selector=args.selector,
                    session_id=session_id,
                    agent_id=getattr(args, "agent_id", "") or "",
                )
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review attach 参数错误: {exc}"), file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(self.formatter.redact_text(f"review attach 远端/权限失败: {exc}"), file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(self.formatter.redact_text(f"review attach 失败: {exc}"), file=sys.stderr)
            return 1
        except OSError as exc:
            print(self.formatter.redact_text(f"review attach 本地 I/O 失败: {exc}"), file=sys.stderr)
            return 1

        print("\n".join(self.formatter.attach_lines(report)))
        return report.exit_code

    def run_stop(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        use_case = StopReviewLoop(
            store=FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner, cwd=start),
            git=LocalReviewGit(runner),
            clock=self.clock,
            sleeper=self.sleeper,
            codec=LedgerMarkerCodec(),
            rules=self.rules,
        )
        try:
            report = use_case.execute(
                StopQuery(
                    start=start,
                    selector=getattr(args, "selector", None),
                    session_id=session_id,
                )
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review stop 参数错误: {exc}"), file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(self.formatter.redact_text(f"review stop 远端/权限失败: {exc}"), file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(self.formatter.redact_text(f"review stop 失败: {exc}"), file=sys.stderr)
            return 1
        except OSError as exc:
            print(self.formatter.redact_text(f"review stop 本地 I/O 失败: {exc}"), file=sys.stderr)
            return 1

        print("\n".join(self.formatter.stop_lines(report)))
        return report.exit_code

    def run_prepare(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        try:
            verification_policy = EnvironmentVerificationPolicyLoader().load()
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review prepare 参数错误: {exc}"), file=sys.stderr)
            return 2
        runner = SubprocessRunner()
        clock = self.clock
        executor = VerificationExecutor(
            files=LocalVerificationFiles(),
            process=LocalVerificationProcess(),
            clock=clock,
            parser=LocalVerificationDeclarationParser(),
            policy=verification_policy,
        )
        use_case = PrepareReviewFix(
            store=FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner, cwd=start),
            git=LocalReviewGit(runner),
            assets=CiReviewAssets(self.asset_catalog),
            clock=clock,
            executor=executor,
            codec=LedgerMarkerCodec(),
            rules=ReviewFixPolicy(verification_rules=verification_policy),
        )
        try:
            report = use_case.execute(
                PrepareQuery(start=start, selector=args.selector, session_id=session_id)
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review prepare 参数错误: {exc}"), file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(self.formatter.redact_text(f"review prepare 远端/权限失败: {exc}"), file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(self.formatter.redact_text(f"review prepare 失败: {exc}"), file=sys.stderr)
            return 1
        except OSError as exc:
            print(self.formatter.redact_text(f"review prepare 本地 I/O 失败: {exc}"), file=sys.stderr)
            return 1

        print("\n".join(self.formatter.prepare_lines(report)))
        return report.exit_code


    def run_verify(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        try:
            verification_policy = EnvironmentVerificationPolicyLoader().load()
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review verify 参数错误: {exc}"), file=sys.stderr)
            return 2
        runner = SubprocessRunner()
        executor = VerificationExecutor(
            files=LocalVerificationFiles(),
            process=LocalVerificationProcess(),
            clock=self.clock,
            parser=LocalVerificationDeclarationParser(),
            policy=verification_policy,
        )
        use_case = VerifyReviewFix(
            store=FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner, cwd=start),
            git=LocalReviewGit(runner),
            clock=self.clock,
            executor=executor,
            rules=ReviewFixPolicy(verification_rules=verification_policy),
        )
        try:
            report = use_case.execute(
                VerifyQuery(
                    start=start,
                    selector=getattr(args, "selector", None),
                    session_id=session_id,
                )
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review verify 参数错误: {exc}"), file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(self.formatter.redact_text(f"review verify 远端/权限失败: {exc}"), file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(self.formatter.redact_text(f"review verify 失败: {exc}"), file=sys.stderr)
            return 1
        except OSError as exc:
            print(self.formatter.redact_text(f"review verify 本地 I/O 失败: {exc}"), file=sys.stderr)
            return 1

        print("\n".join(self.formatter.verify_lines(report)))
        return report.exit_code

    def run_wait(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        use_case = WaitReviewLoop(
            store=self.store if self.store is not None else FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner, cwd=start),
            git=LocalReviewGit(runner),
            clock=self.clock,
            sleeper=self.sleeper,
            locks=self.wait_lock if self.wait_lock is not None else FileWaitLockStore.from_environment(),
            policy=self.wait_policy,
            codec=LedgerMarkerCodec(),
            assets=CiReviewAssets(self.asset_catalog),
        )
        try:
            report = use_case.execute(
                WaitQuery(
                    start=start,
                    selector=getattr(args, "selector", None),
                    session_id=session_id,
                    wait_generation=getattr(args, "wait_generation", None),
                )
            )
        except (ReviewUsageError, ReviewPortError, ReviewError, OSError) as exc:
            print(self.formatter.redact_text(f"review wait 未进入唤醒（本地/参数/远端只读错误，非 exit 2 唤醒信号）: {exc}"), file=sys.stderr)
            return 1

        err_lines = self.formatter.wait_stderr_lines(report)
        if err_lines:
            print("\n".join(self.formatter.clean_lines(err_lines)), file=sys.stderr)
        return report.exit_code

    def run_publish(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = self.runner if self.runner is not None else SubprocessRunner()
        store = self.store if self.store is not None else FileLoopStateStore.from_environment()
        github = GhReviewGateway(runner, cwd=start)
        git = LocalReviewGit(runner)
        try:
            verification_policy = EnvironmentVerificationPolicyLoader().load()
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review publish 参数错误: {exc}"), file=sys.stderr)
            return 2
        executor = VerificationExecutor(
            files=LocalVerificationFiles(),
            process=LocalVerificationProcess(),
            clock=self.clock,
            parser=LocalVerificationDeclarationParser(),
            policy=verification_policy,
        )
        waiter = WaitReviewLoop(
            store=store,
            github=github,
            git=git,
            clock=self.clock,
            sleeper=self.sleeper,
            locks=self.wait_lock if self.wait_lock is not None else FileWaitLockStore.from_environment(),
            policy=self.wait_policy,
            codec=LedgerMarkerCodec(),
            assets=CiReviewAssets(self.asset_catalog),
        )
        use_case = PublishReviewFix(
            store=store,
            github=github,
            git=git,
            assets=CiReviewAssets(self.asset_catalog),
            clock=self.clock,
            executor=executor,
            gate=ReviewCommitPushGate(runner),
            codec=LedgerMarkerCodec(),
            waiter=waiter,
            rules=ReviewPublishPolicy(fix_rules=ReviewFixPolicy(verification_rules=verification_policy)),
        )
        try:
            report = use_case.execute(
                PublishQuery(
                    start=start,
                    selector=getattr(args, "selector", None),
                    session_id=session_id,
                    files=tuple(getattr(args, "files", None) or ()),
                    message=getattr(args, "message", "") or "",
                    enter_wait=not bool(getattr(args, "no_wait", False)),
                )
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review publish 参数错误: {exc}"), file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(self.formatter.redact_text(f"review publish 远端/权限失败: {exc}"), file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(self.formatter.redact_text(f"review publish 失败: {exc}"), file=sys.stderr)
            return 1
        except OSError as exc:
            print(self.formatter.redact_text(f"review publish 本地 I/O 失败: {exc}"), file=sys.stderr)
            return 1

        print("\n".join(self.formatter.publish_lines(report)))
        return report.exit_code

    def run_resume(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        store = FileLoopStateStore.from_environment()
        github = GhReviewGateway(runner, cwd=start)
        use_case = ResumeReviewLoop(
            store=store,
            github=github,
            git=LocalReviewGit(runner),
            secret_gate=FileSecretGateStore.from_environment(),
            assets=CiReviewAssets(self.asset_catalog),
            clock=self.clock,
            sleeper=self.sleeper,
            subscription=EnsureReviewSubscription(store, github, self.clock, self.sleeper),
            codec=LedgerMarkerCodec(),
        )
        try:
            report = use_case.execute(
                ResumeQuery(
                    start=start,
                    selector=getattr(args, "selector", None),
                    session_id=session_id,
                )
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review resume 参数错误: {exc}"), file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(self.formatter.redact_text(f"review resume 远端/权限失败: {exc}"), file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(self.formatter.redact_text(f"review resume 失败: {exc}"), file=sys.stderr)
            return 1
        except OSError as exc:
            print(self.formatter.redact_text(f"review resume 本地 I/O 失败: {exc}"), file=sys.stderr)
            return 1

        print("\n".join(self.formatter.resume_lines(report)))
        return report.exit_code

    def run_reconcile(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        active_store = self.store if self.store is not None else FileLoopStateStore.from_environment()
        github = GhReviewGateway(runner, cwd=start)
        git = LocalReviewGit(runner)
        clock = self.clock
        sleeper = self.sleeper
        locks = self.wait_lock if self.wait_lock is not None else FileWaitLockStore.from_environment()
        lifecycle = ReviewLifecyclePolicy()
        waiter = WaitReviewLoop(
            store=active_store,
            github=github,
            git=git,
            clock=clock,
            sleeper=sleeper,
            locks=locks,
            policy=self.wait_policy,
            codec=LedgerMarkerCodec(),
            assets=CiReviewAssets(self.asset_catalog),
        )
        use_case = ReconcileReviewLoop(
            store=active_store,
            github=github,
            git=git,
            secret_gate=FileSecretGateStore.from_environment(),
            assets=CiReviewAssets(self.asset_catalog),
            clock=clock,
            subscription=EnsureReviewSubscription(active_store, github, clock, sleeper, self.rules),
            waiter=waiter,
            codec=LedgerMarkerCodec(),
            policy=lifecycle,
        )
        try:
            report = use_case.execute(
                ReconcileQuery(
                    start=start,
                    session_id=session_id,
                    selector=getattr(args, "selector", None),
                    explicit=True,
                    enter_wait=not getattr(args, "no_wait", False),
                )
            )
        except ReviewUsageError as exc:
            print(self.formatter.redact_text(f"review reconcile 参数错误: {exc}"), file=sys.stderr)
            return 2
        except (ReviewPortError, ReviewError, OSError) as exc:
            print(self.formatter.redact_text(f"review reconcile 只读/本地失败（非 exit 2 唤醒）: {exc}"), file=sys.stderr)
            return 1

        lines = self.formatter.reconcile_stdout_lines(report)
        notice = self.formatter.reconcile_notice(report, explicit=True)
        if notice:
            lines.append(notice)
        if lines:
            print("\n".join(self.formatter.clean_lines(lines)))
        err_lines = self.formatter.reconcile_stderr_lines(report)
        if report.exit_code == 2 and err_lines:
            print("\n".join(self.formatter.clean_lines(err_lines)), file=sys.stderr)
        return 2 if report.exit_code == 2 else 0
