"""Outer CLI adapter for the gitflow business package (composition root helpers)."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

from adapters.config import GitFlowConfigLoader
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.process import SubprocessRunner
from gitflow.model import GitFlowError, PushSpec
from gitflow.use_case import GitFlowLint, GitFlowReport


class GitFlowCli:
    """Builds argparse subcommands for `cli.py gitflow` and maps results to exit codes."""

    def add_root_option(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--root",
            default=argparse.SUPPRESS,
            help="target repository/directory (default: git toplevel of cwd, else cwd)",
        )
        parser.add_argument(
            "-C",
            dest="root",
            default=argparse.SUPPRESS,
            help="alias for --root (like git -C)",
        )

    def subcommand(
        self, subparsers: argparse._SubParsersAction, name: str, help_text: str
    ) -> argparse.ArgumentParser:
        parser = subparsers.add_parser(name, help=help_text)
        self.add_root_option(parser)
        return parser

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        self.add_root_option(parser)
        sub = parser.add_subparsers(dest="gitflow_command", required=True)

        p = self.subcommand(sub, "branch", "check a branch name (default: current branch)")
        p.add_argument("name", nargs="?")
        p.add_argument("--allow-protected", action="store_true")
        p.add_argument("--protected-only", action="store_true")

        p = self.subcommand(sub, "target", "check a PR head branch may target a base branch")
        p.add_argument("head")
        p.add_argument("base")

        p = self.subcommand(sub, "base", "check branch starts from its Git Flow base branch")
        p.add_argument("--branch")

        p = self.subcommand(sub, "deletion", "check whether a remote branch may be deleted manually")
        p.add_argument("name")

        p = self.subcommand(sub, "commits", "check commit messages in a revision range")
        p.add_argument("range", nargs="?")
        p.add_argument("--branch")

        p = self.subcommand(sub, "message", "check a commit message file or --text")
        p.add_argument("path", nargs="?")
        p.add_argument("--text")

        p = self.subcommand(sub, "check", "check branch name + base + commit messages")
        p.add_argument("--branch")
        p.add_argument("--range")

        p = self.subcommand(sub, "pull-request", "check a pull request head/base/body and commits")
        p.add_argument("head_pos", nargs="?", metavar="head")
        p.add_argument("base_pos", nargs="?", metavar="base")
        p.add_argument("--head")
        p.add_argument("--base")
        body = p.add_mutually_exclusive_group()
        body.add_argument("--body", help="pull request description text")
        body.add_argument("--body-file", help="file containing the pull request description")
        p.add_argument("--range")
        p.add_argument("--skip-commits", action="store_true")

        p = self.subcommand(sub, "pre-push", "check pushed refs read from git pre-push stdin lines")
        p.add_argument("--skip-commits", action="store_true")

        p = self.subcommand(sub, "push", "check explicit push refspecs (e.g. HEAD:refs/heads/feature/x)")
        p.add_argument("refspecs", nargs="*")
        p.add_argument("--delete", action="store_true")
        p.add_argument("--skip-commits", action="store_true")

        p = self.subcommand(sub, "merge", "check pull request merge method and branch deletion")
        p.add_argument("head_pos", nargs="?", metavar="head")
        p.add_argument("base_pos", nargs="?", metavar="base")
        p.add_argument("--head")
        p.add_argument("--base")
        method_group = p.add_mutually_exclusive_group()
        method_group.add_argument("--method", choices=["squash", "merge", "rebase"], default=None)
        method_group.add_argument("--squash", action="store_const", const="squash", dest="method")
        method_group.add_argument("--merge", action="store_const", const="merge", dest="method")
        method_group.add_argument("--rebase", action="store_const", const="rebase", dest="method")
        p.add_argument("--delete-branch", action="store_true")

    def emit(self, report: GitFlowReport) -> int:
        code = report.exit_code
        if code == 0:
            print("git-flow lint: OK")
            return 0
        for line in report.format_lines():
            print(line, file=sys.stderr)
        if report.violations:
            print(f"git-flow lint: {len(report.violations)} violation(s)", file=sys.stderr)
        return code

    def read_text_file(self, path: str) -> str:
        return Path(path).read_text(encoding="utf-8")

    def execute(self, args: argparse.Namespace) -> int:
        gateway = LocalGitFlowGateway(SubprocessRunner())
        raw_root = getattr(args, "root", None)
        start = Path(raw_root).expanduser().resolve() if raw_root else Path.cwd().resolve()
        root = gateway.top_level(start) or start
        try:
            config = GitFlowConfigLoader().load()
        except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
            print(f"git-flow lint: cannot load bundled gitflow config: {exc}", file=sys.stderr)
            return 2

        lint = GitFlowLint(config, gateway)
        cmd = args.gitflow_command
        try:
            if cmd == "branch":
                return self.emit(
                    lint.check_branch(
                        root,
                        args.name,
                        allow_protected=args.allow_protected,
                        protected_only=args.protected_only,
                    )
                )
            if cmd == "target":
                return self.emit(lint.check_target(args.head, args.base))
            if cmd == "base":
                return self.emit(lint.check_base(root, args.branch))
            if cmd == "deletion":
                return self.emit(lint.check_deletion(args.name))
            if cmd == "commits":
                return self.emit(lint.check_commits(root, args.range, args.branch))
            if cmd == "message":
                if args.text is not None:
                    return self.emit(lint.check_message(args.text))
                if args.path:
                    text = self.read_text_file(args.path)
                    return self.emit(lint.check_message(text))
                print("git-flow lint: pass a message file path or --text", file=sys.stderr)
                return 2
            if cmd == "check":
                return self.emit(lint.check_check(root, args.branch, args.range))
            if cmd == "pull-request":
                if args.body_file is not None:
                    body = self.read_text_file(args.body_file)
                else:
                    body = args.body or ""
                head = args.head or args.head_pos
                base = args.base or args.base_pos
                return self.emit(
                    lint.check_pull_request(
                        root,
                        head,
                        base,
                        body,
                        args.range,
                        check_commits=not args.skip_commits,
                    )
                )
            if cmd == "pre-push":
                specs = [
                    spec
                    for line in sys.stdin.read().splitlines()
                    if (spec := PushSpec.from_pre_push_line(line)) is not None
                ]
                return self.emit(
                    lint.check_push(root, specs, check_commits=not args.skip_commits)
                )
            if cmd == "push":
                refspecs = args.refspecs
                if not refspecs:
                    current = gateway.current_branch(root)
                    refspecs = [f"HEAD:refs/heads/{current}"]
                specs = [PushSpec.from_refspec(r, is_delete=args.delete) for r in refspecs]
                return self.emit(
                    lint.check_push(root, specs, check_commits=not args.skip_commits)
                )
            if cmd == "merge":
                head = args.head or args.head_pos
                base = args.base or args.base_pos
                method = args.method or ""
                return self.emit(
                    lint.check_merge_method(
                        root,
                        head,
                        base,
                        method,
                        delete_branch=args.delete_branch,
                    )
                )
        except (GitFlowError, OSError, UnicodeDecodeError) as exc:
            print(f"git-flow lint: {exc}", file=sys.stderr)
            return 2

        print(f"git-flow lint: unsupported subcommand {cmd!r}", file=sys.stderr)
        return 2
