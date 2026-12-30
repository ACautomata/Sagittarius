"""CLI entry point (composition root) for Sagittarius Python lint and Git Flow rules."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

from adapters.config import PythonRulesLoader
from adapters.files import LocalFileStore
from adapters.gitflow_cli import GitFlowCli
from adapters.init_cli import InitCli
from adapters.process import SubprocessRunner
from adapters.review_cli import ReviewCli
from adapters.settings_cli import SettingsCli
from adapters.setup_cli import SetupCli
from adapters.workspace import GitWorkspace
from pythonlint.use_case import LintWorkspace


def main(argv: list[str] | None = None, review_cli: ReviewCli | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sagittarius plugin command line interface.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    py_parser = subparsers.add_parser("pythonlint", help="Run Python OOP/composition AST rules lint")
    py_parser.add_argument(
        "files",
        nargs="*",
        help="Python files to check (relative to root; default: changed staged files or workspace)",
    )
    py_parser.add_argument(
        "--staged",
        action="store_true",
        help="check staged blobs from the git index instead of working tree contents",
    )
    py_parser.add_argument(
        "--root",
        default=None,
        help="target repository/directory (default: git toplevel of cwd, or cwd when outside git)",
    )
    GitFlowCli().configure_parser(
        subparsers.add_parser("gitflow", help="Run Git Flow branch, commit, push, and PR rules")
    )
    settings_cli = SettingsCli()
    settings_cli.configure_sync_parser(
        subparsers.add_parser("sync", help="Explicitly sync or remove plugin rules in user settings.json")
    )
    settings_cli.configure_doctor_parser(
        subparsers.add_parser("doctor", help="Read-only settings sync and repo git-flow readiness diagnosis")
    )
    init_cli = InitCli()
    init_cli.configure_parser(
        subparsers.add_parser("init", help="Initialize Git Flow develop branch, CI assets, PR, and rulesets")
    )
    setup_cli = SetupCli()
    setup_cli.configure_parser(
        subparsers.add_parser(
            "setup",
            help="One-click explicit sync of user settings.json followed by repository Git Flow init",
        )
    )
    review_cli = review_cli or ReviewCli()
    review_cli.configure_parser(
        subparsers.add_parser("review", help="Inspect or control Sagittarius AI review loops (status is read-only)")
    )
    args = parser.parse_args(argv)

    if args.command == "review":
        return review_cli.execute(args)
    if args.command == "init":
        return init_cli.execute(args)
    if args.command == "setup":
        return setup_cli.execute(args)
    if args.command == "sync":
        return settings_cli.execute_sync(args)
    if args.command == "doctor":
        return settings_cli.execute_doctor(args)

    if args.command == "gitflow":
        return GitFlowCli().execute(args)

    if args.command == "pythonlint":
        runner = SubprocessRunner()
        workspace = GitWorkspace(runner, LocalFileStore())
        root = (
            Path(args.root).expanduser().resolve()
            if args.root
            else workspace.resolve_root(Path.cwd())
        )
        try:
            config = PythonRulesLoader().load()
        except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
            print(f"python-rules lint: cannot load bundled rules config: {exc}", file=sys.stderr)
            return 2

        report = LintWorkspace(config, workspace).execute(root, args.files, args.staged)
        scope = "staged" if report.staged else "Python"
        if report.exit_code == 2:
            for rel in report.missing:
                print(f"lint-python: cannot read {rel}", file=sys.stderr)
            return 2
        if report.exit_code == 0:
            print(f"python-rules lint: OK ({report.checked_count} {scope} files)")
            return 0
        for violation in report.violations:
            print(f"ERROR: {violation.format()}", file=sys.stderr)
        print(f"python-rules lint: {len(report.violations)} violation(s)", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
