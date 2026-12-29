"""Outer CLI composition adapter for explicit two-stage `setup` (settings sync + repo init)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Protocol

from adapters.config import SettingsRulesLoader
from adapters.init_cli import InitCli
from adapters.settings_file import UserSettingsFileStore
from bootstrap.model import (
    BootstrapError,
    BootstrapPortError,
    BootstrapUsageError,
    InitOptions,
    InitSummary,
)
from settings.model import SettingsError, SyncSummary
from settings.repository import SettingsStore
from settings.use_case import SyncSettings


class RepositoryInitializer(Protocol):
    """Port for the repository initialization phase (satisfied by InitializeRepository)."""

    def execute(self, params: InitOptions) -> InitSummary: ...


class SetupCli:
    """Runs explicit user settings sync first, then repository Git Flow initialization."""

    def __init__(
        self,
        store: SettingsStore | None = None,
        initializer: RepositoryInitializer | None = None,
    ) -> None:
        self.store = store
        self.initializer = initializer

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.formatter_class = argparse.RawDescriptionHelpFormatter
        parser.description = (
            "One-click explicit setup: first sync Sagittarius rules into user-level "
            "$CLAUDE_CONFIG_DIR/settings.json, then initialize the target git repository "
            "via the Git Flow bootstrap use case (issue, develop, PR, squash merge, rulesets).\n"
            "Exit codes: 0 = both phases succeeded; 1 = settings sync failure or repository "
            "init permission/remote/API/check/master-confirmation failure; 2 = invalid arguments "
            "or non-git target path."
        )
        parser.add_argument(
            "--root",
            default=None,
            help=(
                "target git repository path for init (default: cwd); user settings path always "
                "stays $CLAUDE_CONFIG_DIR/settings.json and is never affected by --root"
            ),
        )
        parser.add_argument(
            "--timeout",
            type=self.positive_timeout,
            default=600,
            help="seconds to wait for required check git-flow (default: 600, must be >= 1)",
        )
        parser.add_argument(
            "--confirm-master",
            action="store_true",
            default=False,
            help="confirm using master as the main-role base branch after user confirmation",
        )

    def positive_timeout(self, raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"--timeout 必须是整数秒数，收到 {raw!r}") from exc
        if value < 1:
            raise argparse.ArgumentTypeError(f"--timeout 必须 >= 1，收到 {value}")
        return value

    def run_settings_sync(self) -> tuple[Path, SyncSummary]:
        store = self.store if self.store is not None else UserSettingsFileStore()
        summary = SyncSettings(store, SettingsRulesLoader().load()).sync()
        path = store.settings_path()
        print(
            f"阶段 1：用户 settings 同步已完成 {path}"
            f"（新增 soft_deny {summary.soft_added} 条、hard_deny {summary.hard_added} 条、"
            f"permissions.deny {summary.permissions_added} 条，精确清理旧规则 "
            f"{summary.legacy_removed} 条；changed={summary.changed}）",
            flush=True,
        )
        return path, summary

    def execute(self, args: argparse.Namespace) -> int:
        timeout = getattr(args, "timeout", 600)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            print(f"--timeout 必须 >= 1，收到 {timeout!r}", file=sys.stderr)
            return 2

        try:
            settings_path, _ = self.run_settings_sync()
        except SettingsError as exc:
            print(
                f"阶段 1 用户 settings 同步失败，未执行仓库初始化：{exc}\n"
                "请先手动修复上述 settings.json 格式或写入权限问题后重试；本次未触碰目标仓库。",
                file=sys.stderr,
            )
            return 1

        return self.run_repository_phase(args, settings_path, timeout)

    def run_repository_phase(
        self, args: argparse.Namespace, settings_path: Path, timeout: int
    ) -> int:
        raw_root = getattr(args, "root", None)
        start = Path(raw_root).expanduser().resolve() if raw_root else Path.cwd()
        print(f"阶段 2：开始仓库初始化（目标目录 {start}）", flush=True)
        if not start.exists() or not start.is_dir():
            return self.report_stage2_failure(
                2,
                f"[init:preflight] 目标路径不存在或不是目录: {start}\n"
                "可操作修复建议: 使用 `--root <git仓库路径>` 指定一个已存在的 git 仓库目录。",
                settings_path,
            )

        try:
            params = InitOptions(
                root=start,
                timeout_seconds=timeout,
                confirm_master=bool(getattr(args, "confirm_master", False)),
            )
        except BootstrapUsageError as exc:
            return self.report_stage2_failure(2, exc.format(), settings_path)

        if self.initializer is not None:
            use_case: RepositoryInitializer = self.initializer
        else:
            init_cli = InitCli()
            use_case = init_cli.build_use_case(start, progress=init_cli.progress_line)

        try:
            summary = use_case.execute(params)
        except BootstrapUsageError as exc:
            return self.report_stage2_failure(2, exc.format(), settings_path)
        except BootstrapError as exc:
            return self.report_stage2_failure(1, exc.format(), settings_path)
        except BootstrapPortError as exc:
            return self.report_stage2_failure(
                1, f"[init:port] {exc.operation}: {exc.detail}", settings_path
            )

        for line in summary.format_lines():
            print(line, flush=True)
        print(f"阶段 2：仓库初始化已完成（{summary.repo}）", flush=True)
        print("setup 两阶段全部成功：用户 settings 已同步，仓库 Git Flow 初始化已收敛。", flush=True)
        return 0

    def report_stage2_failure(
        self, code: int, detail: str, settings_path: Path
    ) -> int:
        report = (
            f"阶段 1：用户 settings 同步已完成（保留不回滚）：{settings_path}\n"
            f"阶段 2：仓库初始化失败（退出码 {code}）：\n"
            f"{detail}\n"
            "权限与修复参考：建 issue/分支/PR/squash 合并需仓库写权限（classic token `repo` scope，"
            "fine-grained token 需 Contents/Issues/Pull requests 写权限）；推送 `.github/workflows/` "
            "需 `workflow` scope（或 Workflows 写权限）；配置 rulesets 与 `delete_branch_on_merge` "
            "需 admin/maintain 角色或 fine-grained `Administration: Read and write` 权限；"
            "未登录或登录过期请先运行 `gh auth login`。修复后可安全重跑 setup 或 init（幂等）。"
        )
        print(report, file=sys.stderr)
        print(report, flush=True)
        return code
