"""PreToolUse Bash gate adapter: stdin/stdout JSON protocol and rule orchestration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from adapters.config import GitFlowConfigLoader, PythonRulesLoader
from adapters.files import LocalFileStore
from adapters.git_argv import GitArgvParser, GitInvocation, PrCreateOptions
from adapters.gitflow_git import LocalGitFlowGateway
from adapters.pr_lookup import GhPrLookup, PrLookup, PrLookupError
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
        pr_lookup: PrLookup | None = None,
    ) -> None:
        self.git = git
        self.workspace = workspace
        self.lint = GitFlowLint(gitflow_config, git)
        self.python_lint = LintWorkspace(python_config, workspace)
        self.pr_lookup = pr_lookup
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
            reasons.extend(self.commit_python_reasons(root, inv))
            return reasons
        if inv.subcommand == "push":
            return self.inspect_push(root, inv.args)
        if inv.subcommand == "branch":
            reasons = [
                item.format()
                for target in self.argv.branch_delete_targets(inv.args)
                for item in self.lint.check_local_deletion(target).violations
            ]
            reasons.extend(self.new_branch_reasons(root, "branch", inv.args))
            return reasons
        if inv.subcommand in ("switch", "checkout"):
            return self.new_branch_reasons(root, inv.subcommand, inv.args)
        return []

    def new_branch_reasons(
        self, root: Path, subcommand: str, args: tuple[str, ...]
    ) -> list[str]:
        name = self.argv.new_branch_name(subcommand, args)
        if name is None:
            return []
        report = self.lint.check_branch(root, branch=name, allow_protected=True)
        lines = [item.format() for item in report.violations]
        lines.extend(f"ERROR: {message}" for message in report.errors)
        return lines

    def inspect_push(self, root: Path, args: tuple[str, ...]) -> list[str]:
        opts = self.argv.push_options(args)
        if opts.mirror:
            return [
                "git push --mirror is forbidden: it pushes and deletes every remote ref and cannot "
                "be safely prechecked; push an explicit compliant branch refspec instead, e.g. "
                "git push origin HEAD:refs/heads/feature/issue-<N>-<slug> or git push origin <branch>"
            ]
        if opts.all_refs:
            return self.inspect_push_all(root, opts.is_delete, opts.refspecs)
        specs: list[PushSpec] = []
        if opts.refspecs:
            specs = [
                PushSpec.from_refspec(r, is_delete=opts.is_delete) for r in opts.refspecs
            ]
        elif opts.tags_only and not opts.is_delete:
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

    def inspect_push_all(
        self, root: Path, is_delete: bool, refspecs: tuple[str, ...]
    ) -> list[str]:
        try:
            local = sorted(set(self.git.local_branches(root)))
        except GitFlowError as exc:
            return [
                f"git push --all refused: could not enumerate local branches to precheck: {exc}. "
                "Push a single compliant branch explicitly instead: git push origin <branch>"
            ]
        specs = [
            PushSpec.from_refspec(f"{branch}:refs/heads/{branch}", is_delete=is_delete)
            for branch in local
        ]
        specs.extend(PushSpec.from_refspec(r, is_delete=is_delete) for r in refspecs)
        report = self.lint.check_push(root, specs, check_commits=True)
        reasons = [item.format() for item in report.violations]
        protected_local = [
            branch for branch in local if self.lint.rules.is_protected(branch)
        ]
        if protected_local:
            try:
                current = self.git.current_branch(root)
            except GitFlowError:
                current = ""
            if (
                current
                and not self.lint.rules.is_protected(current)
                and not self.lint.rules.check_remote_branch_name(current)
            ):
                example = current
            else:
                example = "feature/issue-<N>-<slug>"
            reasons.append(
                f"git push --all would push protected local branch(es) {', '.join(protected_local)} "
                "directly to the remote; push only a compliant branch explicitly instead: "
                f"git push origin {example} (or git push origin <branch> for another compliant branch)"
            )
        return self.unique(reasons)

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
            repo = opts.repo or inv.repo
            target = opts.target
            current = ""
            try:
                current = self.git.current_branch(root)
            except GitFlowError:
                current = ""
            if target is None or (current and target == current):
                report = self.lint.check_merge_method(
                    root,
                    head=target or None,
                    base=None,
                    method=opts.method,
                    delete_branch=opts.delete_branch,
                    is_github=True,
                )
                return [item.format() for item in report.violations]
            return self.inspect_explicit_pr_merge(
                root, target, repo, opts.method, opts.delete_branch, current
            )
        return []

    def inspect_explicit_pr_merge(
        self,
        root: Path,
        target: str,
        repo: str | None,
        method: str,
        delete_branch: bool,
        current: str,
    ) -> list[str]:
        refs: tuple[str, str] | None = None
        if self.pr_lookup is not None:
            try:
                refs = self.pr_lookup.pull_request_refs(target, repo)
            except PrLookupError:
                refs = None
        if refs is None or not refs[0] or not refs[1]:
            scope = f" in --repo {repo}" if repo else ""
            current_text = f' (local current branch is "{current}")' if current else ""
            return [
                f"cannot safely precheck gh pr merge for explicit PR target '{target}'{scope}: "
                "read-only `gh pr view` failed to return headRefName/baseRefName (gh missing, timed "
                "out, unauthenticated, or PR inaccessible); refusing to substitute the local branch"
                f"{current_text}. Ensure gh is installed, authenticated (`gh auth status`) and can "
                f"access PR {target}{scope}, then retry with the PR's required merge method"
            ]
        head_ref, base_ref = refs
        report = self.lint.check_merge_method(
            root,
            head=head_ref,
            base=base_ref,
            method=method,
            delete_branch=delete_branch,
            is_github=True,
        )
        return [item.format() for item in report.violations]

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

    def commit_python_reasons(self, root: Path, inv: GitInvocation) -> list[str]:
        opts = self.argv.commit_options(inv.args)
        if opts.all_tracked and opts.pathspecs:
            # Real git rejects `commit -a -- <paths>` ("does not make sense") and creates no commit.
            return []
        if opts.all_tracked:
            candidates = sorted(
                set(self.workspace.staged_changed_paths(root))
                | set(self.workspace.unstaged_changed_paths(root))
            )
            sources = (
                self.workspace.read_sources(root, candidates, False) if candidates else {}
            )
            return self.python_source_reasons(root, sources, staged=False)
        if opts.pathspecs:
            candidates = self.workspace.pathspec_tracked_paths(
                root, inv.directory, list(opts.pathspecs)
            )
            sources = (
                self.workspace.read_sources(root, candidates, False) if candidates else {}
            )
            return self.python_source_reasons(root, sources, staged=False)
        return self.staged_python_reasons(root)

    def python_source_reasons(
        self, root: Path, sources: dict[str, str], *, staged: bool
    ) -> list[str]:
        if not sources:
            return []
        report = self.python_lint.execute_sources(root, sources, staged=staged)
        if report.exit_code == 0:
            return []
        lines = [item.format() for item in report.violations]
        lines.append(
            "fix the Python OOP violations above in the content this git commit would record, "
            "stage clean files with git add, then retry the same git commit command"
        )
        return ["\n    ".join(lines)]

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
            pr_lookup=GhPrLookup(cwd=cwd),
        )
        reasons = gate.evaluate(command, cwd)
        if reasons:
            sys.stdout.write(codec.deny_text(reasons))
        return 0
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
