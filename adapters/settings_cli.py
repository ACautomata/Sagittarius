"""Outer CLI adapter for settings sync/remove and read-only doctor commands."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from adapters.config import SettingsRulesLoader
from adapters.doctor import LocalRepoReadiness
from adapters.process import SubprocessRunner
from adapters.settings_file import UserSettingsFileStore
from settings.model import SettingsError
from settings.use_case import DiagnoseSettings, SyncSettings


class SettingsCli:
    """Builds `cli.py sync` and `cli.py doctor` parsers and maps outcomes to exit codes."""

    def configure_sync_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "arguments",
            nargs="*",
            metavar="remove",
            help="pass the single word 'remove' to remove plugin rules; omit to sync",
        )

    def configure_doctor_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--root",
            default=None,
            help="target repository/directory for local git-flow readiness (default: cwd)",
        )

    def execute_sync(self, args: argparse.Namespace) -> int:
        raw_args = list(getattr(args, "arguments", None) or [])
        if not raw_args:
            remove_mode = False
        elif raw_args == ["remove"]:
            remove_mode = True
        else:
            print(
                f"settings sync: unsupported arguments {raw_args!r}; only no argument or 'remove' is supported",
                file=sys.stderr,
            )
            return 2

        store = UserSettingsFileStore()
        try:
            rules = SettingsRulesLoader().load()
            use_case = SyncSettings(store, rules)
            summary = use_case.remove() if remove_mode else use_case.sync()
        except SettingsError as exc:
            print(f"settings sync: {exc}", file=sys.stderr)
            return 1

        target = store.settings_path()
        if remove_mode:
            print(
                f"settings sync remove: 已从用户 settings {target} 移除插件规则 "
                f"{summary.removed} 条（changed={summary.changed}）"
            )
        else:
            print(
                f"settings sync: 已同步用户 settings {target}"
                f"（新增 soft_deny {summary.soft_added} 条、hard_deny {summary.hard_added} 条、"
                f"permissions.deny {summary.permissions_added} 条，精确清理旧规则 {summary.legacy_removed} 条；"
                f"changed={summary.changed}）"
            )
        return 0

    def execute_doctor(self, args: argparse.Namespace) -> int:
        store = UserSettingsFileStore()
        try:
            rules = SettingsRulesLoader().load()
            diagnosis = DiagnoseSettings(store, rules).execute()
            for line in diagnosis.format_lines(store.settings_path()):
                print(line)
        except SettingsError as exc:
            print(f"用户 settings 读取/校验未通过（doctor 未修改文件）：{exc}")
            print("请先手动修复该 settings 文件格式，再考虑运行 /sagittarius:sync。")

        raw_root = getattr(args, "root", None)
        root = Path(raw_root) if raw_root else None
        for line in LocalRepoReadiness(SubprocessRunner(), root).lines():
            print(line)
        return 0
