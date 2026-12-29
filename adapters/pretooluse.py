"""PreToolUse Bash gate adapter: stdin/stdout JSON protocol and rule orchestration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from adapters.config import GitFlowConfigLoader, PythonRulesLoader
from adapters.files import LocalFileStore
from adapters.git_argv import GitArgvParser, PrCreateOptions
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.process import SubprocessRunner
from adapters.shell_parse import ShellCommandParser
from adapters.workspace import GitWorkspace
from gitflow.model import GitFlowConfig, GitFlowError, PushSpec
from gitflow.repository import GitFlowGateway
from gitflow.use_case import GitFlowLint
from pythonlint.model import PythonRulesConfig
from pythonlint.repository import WorkspaceGateway
from pythonlint.use_case import LintWorkspace


class PreToolUseGate:
    """Evaluates parsed Bash subcommands against GitFlowLint and staged Python lint."""

    def __init__(
        self,
        git: GitFlowGateway,
        workspace: WorkspaceGateway,
        gitflow_config: GitFlowConfig,
        python_config: PythonRulesConfig,
    ) -> None:
        self.git = git
        self.workspace = workspace
        self.lint = GitFlowLint(gitflow_config, git)
        self.python_lint = LintWorkspace(python_config, workspace)
        self.shell = ShellCommandParser()
        self.argv = GitArgvParser()

    def evaluate(self, command: str, cwd: Path) -> list[str]:
        reasons: list[str] = []
        for simple in self.shell.parse(command, cwd):
            base = Path(simple.argv[0]).name
            if base == "git":
                reasons.extend(self.inspect_git(list(simple.argv), simple.cwd))
            elif base == "gh":
                reasons.extend(self.inspect_gh(list(simple.argv), simple.cwd))
        return self.unique(reasons)

    def unique(self, items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def inspect_git(self, argv: list[str], cwd: Path) -> list[str]:
        inv = self.argv.git_invocation(argv, cwd)
        if inv is None:
            return []
        start = Path(inv.work_tree).expanduser() if inv.work_tree else inv.directory
        root = self.git.top_level(start)
        if root is None:
            return []
        if inv.subcommand == "commit":
            message = self.commit_message(inv.args, inv.directory)
            report = self.lint.check_commit(root, message=message)
            reasons = [item.format() for item in report.violations]
            reasons.extend(self.staged_python_reasons(root))
            return reasons
        if inv.subcommand == "push":
            return self.inspect_push(root, inv.args)
        if inv.subcommand == "branch":
            return [
                item.format()
                for target in self.argv.branch_delete_targets(inv.args)
                for item in self.lint.check_deletion(target).violations
            ]
        return []

    def inspect_push(self, root: Path, args: tuple[str, ...]) -> list[str]:
        opts = self.argv.push_options(args)
        specs: list[PushSpec] = []
        if opts.refspecs:
            specs = [
                PushSpec.from_refspec(r, is_delete=opts.is_delete) for r in opts.refspecs
            ]
        elif opts.tags_only and not opts.is_delete and not opts.all_refs:
            specs = []
        else:
            try:
                current = self.git.current_branch(root)
            except GitFlowError:
                current = ""
            if current:
                specs = [
                    PushSpec.from_refspec(
                        f"HEAD:refs/heads/{current}", is_delete=opts.is_delete
                    )
                ]
        report = self.lint.check_push(root, specs, check_commits=True)
        return [item.format() for item in report.violations]

    def inspect_gh(self, argv: list[str], cwd: Path) -> list[str]:
        inv = self.argv.gh_invocation(argv, cwd)
        if inv is None:
            return []
        root = self.git.top_level(cwd)
        if root is None or not self.is_github_remote(root):
            return []
        if inv.action == "create":
            opts = self.argv.pr_create_options(inv.args)
            body = self.pr_body(opts, inv.directory)
            report = self.lint.check_pull_request(
                root,
                head=opts.head,
                base=opts.base,
                body=body,
                check_commits=False,
                is_github=True,
            )
            return [item.format() for item in report.violations]
        if inv.action == "merge":
            opts = self.argv.pr_merge_options(inv.args)
            head = self.merge_head_for(opts.target)
            report = self.lint.check_merge_method(
                root,
                head=head,
                base=None,
                method=opts.method,
                delete_branch=opts.delete_branch,
                is_github=True,
            )
            return [item.format() for item in report.violations]
        return []

    def is_github_remote(self, root: Path) -> bool:
        urls = self.git.remote_urls(root)
        return any(self.lint.rules.is_github_url(url) for url in urls)

    def pr_body(self, opts: PrCreateOptions, base_dir: Path) -> str:
        parts = list(opts.bodies)
        for raw in opts.body_files:
            if raw == "-":
                continue
            content = self.read_bounded_text(base_dir / raw)
            if content is not None:
                parts.append(content)
        return "\n\n".join(parts)

    def merge_head_for(self, target: str | None) -> str | None:
        if not target:
            return None
        if target.isdigit() or target.startswith(("http://", "https://")):
            return None
        return target

    def commit_message(self, args: tuple[str, ...], base_dir: Path) -> str | None:
        inline, files, found = self.argv.commit_message_sources(args)
        if not found:
            return None
        parts = list(inline)
        for raw in files:
            if raw == "-":
                continue
            content = self.read_bounded_text(base_dir / raw)
            if content is not None:
                parts.append(content)
        return "\n\n".join(parts) if parts else None

    def staged_python_reasons(self, root: Path) -> list[str]:
        changed = self.workspace.staged_changed_paths(root)
        if not changed:
            return []
        report = self.python_lint.execute(root, changed, staged=True)
        if report.exit_code == 0:
            return []
        lines = [item.format() for item in report.violations]
        lines.extend(f"cannot read staged blob for {rel}" for rel in report.missing)
        lines.append(
            "fix the staged Python OOP violations above, stage the fixes with git add "
            "(or unstage the offending file), then retry the same git commit command"
        )
        return ["\n    ".join(lines)]

    def read_bounded_text(self, path: Path, limit: int = 1_048_576) -> str | None:
        try:
            if not path.is_file() or path.stat().st_size > limit:
                return None
            return path.read_bytes()[:limit].decode("utf-8", errors="replace")
        except OSError:
            return None


class HookJsonCodec:
    """Encodes/decodes Claude Code PreToolUse hook stdin/stdout JSON payloads."""

    def decode_bash(self, raw: str) -> tuple[str, Path] | None:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return None
        if payload.get("tool_name") != "Bash":
            return None
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return None
        raw_cwd = payload.get("cwd")
        cwd = (
            Path(raw_cwd).expanduser().resolve()
            if isinstance(raw_cwd, str) and raw_cwd
            else Path.cwd()
        )
        return command, cwd

    def deny_text(self, reasons: list[str]) -> str:
        reason = (
            "Sagittarius PreToolUse gate blocked this command:\n"
            + "\n".join(f"- {item}" for item in reasons)
        )
        payload = {
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            },
        }
        return json.dumps(payload, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        codec = HookJsonCodec()
        decoded = codec.decode_bash(sys.stdin.read())
        if decoded is None:
            return 0
        command, cwd = decoded

        runner = SubprocessRunner()
        gateway = LocalGitFlowGateway(runner)
        workspace = GitWorkspace(runner, LocalFileStore())
        gate = PreToolUseGate(
            gateway,
            workspace,
            GitFlowConfigLoader().load(),
            PythonRulesLoader().load(),
        )
        reasons = gate.evaluate(command, cwd)
        if reasons:
            sys.stdout.write(codec.deny_text(reasons))
        return 0
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
