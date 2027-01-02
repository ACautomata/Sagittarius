"""Outer CLI adapter for `cli.py init` wiring bootstrap use case with real adapters."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog
from adapters.config import GitFlowConfigLoader
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.init_github import GhInitGateway
from adapters.init_guard import GitFlowGuard
from adapters.process import SubprocessRunner
from adapters.secret_gate import FileSecretGateStore
from bootstrap.model import (
    BootstrapError,
    BootstrapPortError,
    BootstrapUsageError,
    InitOptions,
    InitStage,
    ProgressCallback,
)
from bootstrap.use_case import InitializeRepository
from gitflow.model import GitFlowRules


class InitCli:
    """Configures and executes the explicit `init` CLI subcommand."""

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.formatter_class = argparse.RawDescriptionHelpFormatter
        parser.description = (
            "Initialize or converge a GitHub repository to Sagittarius Git Flow and the read-only AI review workflow via a compliant "
            "feature/issue-<N>-init PR into develop (idempotent and reentrant).\n"
            "Exit codes: 0 = success (including idempotent already-initialized convergence); "
            "1 = permission, remote, GitHub API, required check failure/timeout, or master confirmation needed; "
            "2 = invalid arguments or non-git target path."
        )
        parser.epilog = (
            "Examples: cli.py init [--root PATH] [--timeout 600] ; "
            "after confirming master default branch mapping with the user: cli.py init --confirm-master. "
            "First init delivers the 8 CI asset files including claude-review.yml (gated by ANTHROPIC_API_KEY secret name check); "
            "re-runs converge idempotently on develop or open a compliant PR writing only missing/stale target files. "
            "Never passes --delete-branch or deletes remote short-lived branches via git push --delete."
        )
        parser.add_argument(
            "--root",
            default=None,
            help="target repository path (default: git toplevel of cwd; non-git target exits with code 2)",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            default=600,
            help="seconds to wait for each required check (git-flow, AI review) before failing (default: 600, must be >= 1; invalid exits 2)",
        )
        parser.add_argument(
            "--confirm-master",
            action="store_true",
            default=False,
            help="confirm using master as the main-role base branch without renaming it or creating remote main",
        )

    def build_use_case(
        self, cwd: Path, progress: ProgressCallback | None = None
    ) -> InitializeRepository:
        runner = SubprocessRunner()
        git = LocalInitGit(runner, reader=LocalGitFlowGateway(runner))
        github = GhInitGateway(runner, cwd=cwd)
        files = LocalRepoFiles()
        catalog = CiAssetCatalog()
        guard = GitFlowGuard(GitFlowRules(GitFlowConfigLoader().load()))
        return InitializeRepository(
            git,
            github,
            catalog,
            files,
            runner,
            guard,
            progress=progress,
            secret_gate=FileSecretGateStore.from_environment(),
        )

    def progress_line(self, stage: InitStage, message: str) -> None:
        print(f"[sagittarius:init:{stage.value}] {message}", flush=True)

    def execute(self, args: argparse.Namespace) -> int:
        raw_root = getattr(args, "root", None)
        start = Path(raw_root).expanduser().resolve() if raw_root else Path.cwd()
        if not start.exists() or not start.is_dir():
            print(f"[init:preflight] 目标路径不存在或不是目录: {start}", file=sys.stderr)
            return 2

        timeout = getattr(args, "timeout", 600)
        confirm_master = bool(getattr(args, "confirm_master", False))
        try:
            params = InitOptions(
                root=start,
                timeout_seconds=timeout,
                confirm_master=confirm_master,
            )
        except BootstrapUsageError as exc:
            print(exc.format(), file=sys.stderr)
            return 2

        use_case = self.build_use_case(start, progress=self.progress_line)
        try:
            summary = use_case.execute(params)
        except BootstrapUsageError as exc:
            print(exc.format(), file=sys.stderr)
            return 2
        except BootstrapError as exc:
            print(exc.format(), file=sys.stderr)
            return 1
        except BootstrapPortError as exc:
            print(f"[init:port] {exc.operation}: {exc.detail}", file=sys.stderr)
            return 1

        for line in summary.format_lines():
            print(line)
        return 0
