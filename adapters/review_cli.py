"""Outer CLI adapter for `cli.py review` (composition root for the review domain)."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.process import SubprocessRunner
from adapters.review_github import GhReviewGateway
from adapters.review_git import LocalReviewGit
from adapters.review_readiness import CiReviewAssets, LocalReviewReadiness
from adapters.review_store import FileLoopStateStore
from adapters.review_verify import LocalVerificationFiles, LocalVerificationProcess
from adapters.secret_gate import FileSecretGateStore
from review.model import (
    AttachQuery,
    AttachStopPolicy,
    ReviewError,
    ReviewPortError,
    ReviewPortErrorKind,
    PrepareQuery,
    VerifyQuery,
    ReviewUsageError,
    SecretRedactor,
    StatusQuery,
    StopQuery,
)
from review.repository import Clock, Sleeper
from review.use_case import (
    AttachReviewLoop,
    InspectReviewStatus,
    PrepareReviewFix,
    StopReviewLoop,
    VerificationExecutor,
    VerifyReviewFix,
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
    """Configures and executes `review` subcommands (`status` and `attach`/`stop`)."""

    def __init__(
        self,
        asset_catalog: CiAssetCatalog | None = None,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
        rules: AttachStopPolicy | None = None,
    ) -> None:
        self.asset_catalog = asset_catalog
        self.clock = clock or SystemClock()
        self.sleeper = sleeper or TimeSleeper()
        self.rules = rules or AttachStopPolicy()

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
        )
        try:
            report = use_case.execute(
                StatusQuery(start=start, selector=args.selector, session_id=session_id)
            )
        except ReviewUsageError as exc:
            print(f"review status 参数错误: {exc}", file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(f"review status 查询失败: {exc}", file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(f"review status 失败: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"review status 本地 I/O 失败: {exc}", file=sys.stderr)
            return 1

        print("\n".join(report.format_lines()))
        return report.exit_code

    def run_attach(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        use_case = AttachReviewLoop(
            store=FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner, cwd=start),
            git=LocalReviewGit(runner),
            secret_gate=FileSecretGateStore.from_environment(),
            assets=CiReviewAssets(self.asset_catalog),
            clock=self.clock,
            sleeper=self.sleeper,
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
            print(f"review attach 参数错误: {exc}", file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(f"review attach 远端/权限失败: {exc}", file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(f"review attach 失败: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"review attach 本地 I/O 失败: {exc}", file=sys.stderr)
            return 1

        redactor = SecretRedactor()
        print("\n".join(redactor.redact(line) for line in report.format_lines()))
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
            print(f"review stop 参数错误: {exc}", file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(f"review stop 远端/权限失败: {exc}", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(f"review stop 失败: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"review stop 本地 I/O 失败: {exc}", file=sys.stderr)
            return 1

        redactor = SecretRedactor()
        print("\n".join(redactor.redact(line) for line in report.format_lines()))
        return report.exit_code
    def run_prepare(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        clock = self.clock
        executor = VerificationExecutor(
            files=LocalVerificationFiles(),
            process=LocalVerificationProcess(),
            clock=clock,
            policy=None,
        )
        use_case = PrepareReviewFix(
            store=FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner, cwd=start),
            git=LocalReviewGit(runner),
            assets=CiReviewAssets(self.asset_catalog),
            clock=clock,
            executor=executor,
        )
        try:
            report = use_case.execute(
                PrepareQuery(start=start, selector=args.selector, session_id=session_id)
            )
        except ReviewUsageError as exc:
            print(f"review prepare 参数错误: {exc}", file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(f"review prepare 远端/权限失败: {exc}", file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(f"review prepare 失败: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"review prepare 本地 I/O 失败: {exc}", file=sys.stderr)
            return 1

        redactor = SecretRedactor()
        print("\n".join(redactor.redact(line) for line in report.format_lines()))
        return report.exit_code


    def run_verify(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = self._session_id(args)
        runner = SubprocessRunner()
        executor = VerificationExecutor(
            files=LocalVerificationFiles(),
            process=LocalVerificationProcess(),
            clock=self.clock,
            policy=None,
        )
        use_case = VerifyReviewFix(
            store=FileLoopStateStore.from_environment(),
            github=GhReviewGateway(runner, cwd=start),
            git=LocalReviewGit(runner),
            clock=self.clock,
            executor=executor,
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
            print(f"review verify 参数错误: {exc}", file=sys.stderr)
            return 2
        except ReviewPortError as exc:
            print(f"review verify 远端/权限失败: {exc}", file=sys.stderr)
            if exc.kind == ReviewPortErrorKind.AUTH_REQUIRED:
                print("请先运行 `gh auth login` 完成 gh 认证后重试。", file=sys.stderr)
            return 1
        except ReviewError as exc:
            print(f"review verify 失败: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"review verify 本地 I/O 失败: {exc}", file=sys.stderr)
            return 1

        redactor = SecretRedactor()
        print("\n".join(redactor.redact(line) for line in report.format_lines()))
        return report.exit_code
