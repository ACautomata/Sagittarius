"""Outer CLI adapter for `cli.py review` (composition root for the review domain)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.process import SubprocessRunner
from adapters.review_github import GhReviewGateway
from adapters.review_git import LocalReviewGit
from adapters.review_readiness import CiReviewAssets, LocalReviewReadiness
from adapters.review_store import FileLoopStateStore
from adapters.secret_gate import FileSecretGateStore
from review.model import (
    ReviewError,
    ReviewPortError,
    ReviewPortErrorKind,
    ReviewUsageError,
    StatusQuery,
)
from review.use_case import InspectReviewStatus


class ReviewCli:
    """Configures and executes `review` subcommands (`status` in #15)."""

    def __init__(self, asset_catalog: CiAssetCatalog | None = None) -> None:
        self.asset_catalog = asset_catalog

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.description = (
            "Sagittarius AI review loop commands. `status` is strictly read-only: it never writes state files, "
            "leases, comments, labels, or code, and never triggers review runs.\n"
            "Exit codes: 0 = status query completed (including unambiguous un-attached or paused loops); "
            "1 = GitHub API/auth/permission error or local state corruption; 2 = invalid arguments or non-git --root."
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

    def execute(self, args: argparse.Namespace) -> int:
        if getattr(args, "review_command", None) == "status":
            return self.run_status(args)
        return 2

    def run_status(self, args: argparse.Namespace) -> int:
        start = Path(args.root).expanduser() if args.root else Path.cwd()
        session_id = (
            args.session_id
            or os.environ.get("CLAUDE_SESSION_ID")
            or os.environ.get("CLAUDE_CODE_SESSION_ID")
            or ""
        )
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
