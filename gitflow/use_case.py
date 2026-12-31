"""GitFlow use-case orchestration: load git facts through ports, call model rules, report."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from gitflow.model import (
    CommitRecord,
    GitFlowConfig,
    GitFlowError,
    GitFlowRules,
    GitFlowViolation,
    PushSpec,
)
from gitflow.repository import GitFlowGateway


@dataclass(frozen=True)
class GitFlowReport:
    violations: list[GitFlowViolation] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        if self.errors:
            return 2
        return 1 if self.violations else 0

    def format_lines(self) -> list[str]:
        return [f"ERROR: {item.format()}" for item in self.violations] + [
            f"ERROR: {message}" for message in self.errors
        ]


class GitFlowLint:
    """Orchestrates Git Flow checks against a target repository via a GitFlowGateway."""

    def __init__(self, config: GitFlowConfig, git: GitFlowGateway) -> None:
        self.config = config
        self.git = git
        self.rules = GitFlowRules(config)

    def is_github_repo(self, root: Path) -> bool:
        urls = self.git.remote_urls(root)
        if not urls:
            return True
        return any(self.rules.is_github_url(url) for url in urls)

    def default_range(self, root: Path, branch: str) -> str | None:
        source = self.rules.default_base_branch(branch) or "develop"
        base_ref = self.git.resolve_ref(root, source)
        if base_ref is None:
            return None
        branch_ref = self.git.resolve_ref(root, branch) or branch
        return f"{base_ref}..{branch_ref}"

    def pr_default_range(self, root: Path, head: str, base: str) -> str:
        base_ref = self.git.resolve_ref(root, base) or f"origin/{base}"
        head_ref = self.git.resolve_ref(root, head) or "HEAD"
        return f"{base_ref}..{head_ref}"

    def check_branch(
        self,
        root: Path,
        branch: str | None = None,
        *,
        allow_protected: bool = False,
        protected_only: bool = False,
    ) -> GitFlowReport:
        try:
            name = branch or self.git.current_branch(root)
        except GitFlowError as exc:
            return GitFlowReport(errors=[str(exc)])
        if protected_only:
            return GitFlowReport(violations=self.rules.check_protected_only(name))
        return GitFlowReport(violations=self.rules.check_branch(name, allow_protected=allow_protected))

    def check_target(self, head: str, base: str) -> GitFlowReport:
        return GitFlowReport(violations=self.rules.check_target(head, base))

    def check_base(self, root: Path, branch: str | None = None) -> GitFlowReport:
        try:
            name = branch or self.git.current_branch(root)
        except GitFlowError as exc:
            return GitFlowReport(errors=[str(exc)])
        source = self.rules.default_base_branch(name)
        if source is None:
            return GitFlowReport()
        base_ref = self.git.resolve_ref(root, source)
        if base_ref is None:
            return GitFlowReport(
                violations=self.rules.check_base(
                    name, base_exists=False, has_merge_base=False, ahead_count=None
                )
            )
        branch_ref = self.git.resolve_ref(root, name) or name
        merge_base = self.git.merge_base(root, base_ref, branch_ref)
        if merge_base is None:
            return GitFlowReport(
                violations=self.rules.check_base(
                    name, base_exists=True, has_merge_base=False, ahead_count=None
                )
            )
        ahead = self.git.ahead_count(root, f"{merge_base}..{branch_ref}")
        return GitFlowReport(
            violations=self.rules.check_base(
                name, base_exists=True, has_merge_base=True, ahead_count=ahead
            )
        )

    def check_deletion(self, branch: str) -> GitFlowReport:
        return GitFlowReport(violations=self.rules.check_deletion(branch))

    def check_local_deletion(self, branch: str) -> GitFlowReport:
        return GitFlowReport(violations=self.rules.check_local_deletion(branch))

    def check_message(self, message: str) -> GitFlowReport:
        return GitFlowReport(violations=self.rules.check_message(message))

    def check_commits(
        self,
        root: Path,
        rev_range: str | None = None,
        branch: str | None = None,
    ) -> GitFlowReport:
        target_range = rev_range
        if target_range is None:
            try:
                name = branch or self.git.current_branch(root)
                target_range = self.default_range(root, name)
            except GitFlowError as exc:
                return GitFlowReport(errors=[str(exc)])
        if not target_range:
            return GitFlowReport(
                errors=["cannot infer a commit range for this branch; pass an explicit range"]
            )
        try:
            records = self.git.commit_messages(root, target_range)
        except GitFlowError as exc:
            return GitFlowReport(errors=[str(exc)])
        return GitFlowReport(violations=self.rules.check_messages(records))

    def check_check(
        self,
        root: Path,
        branch: str | None = None,
        rev_range: str | None = None,
    ) -> GitFlowReport:
        try:
            name = branch or self.git.current_branch(root)
        except GitFlowError as exc:
            return GitFlowReport(errors=[str(exc)])
        violations = list(self.rules.check_branch(name))
        errors: list[str] = []
        if self.rules.branch_type(name) is not None:
            base_report = self.check_base(root, name)
            violations.extend(base_report.violations)
            errors.extend(base_report.errors)
        commit_report = self.check_commits(root, rev_range, name)
        violations.extend(commit_report.violations)
        errors.extend(commit_report.errors)
        return GitFlowReport(violations=violations, errors=errors)

    def check_commit(
        self,
        root: Path,
        branch: str | None = None,
        message: str | None = None,
    ) -> GitFlowReport:
        try:
            name = branch or self.git.current_branch(root)
        except GitFlowError as exc:
            return GitFlowReport(errors=[str(exc)])
        violations = self.rules.check_commit_branch(name)
        if message is not None:
            violations = list(violations) + self.rules.check_message(message)
        return GitFlowReport(violations=violations)

    def check_pull_request(
        self,
        root: Path,
        head: str | None = None,
        base: str | None = None,
        body: str = "",
        rev_range: str | None = None,
        *,
        check_commits: bool = True,
        is_github: bool | None = None,
    ) -> GitFlowReport:
        github = self.is_github_repo(root) if is_github is None else is_github
        if not github:
            return GitFlowReport()
        try:
            head_name = head or self.git.current_branch(root)
        except GitFlowError as exc:
            return GitFlowReport(errors=[str(exc)])
        base_name = base or self.rules.default_pr_base(head_name)

        commits: list[CommitRecord] | None = None
        errors: list[str] = []
        should_check_commits = check_commits and not self.rules.is_sync_pr(head_name, base_name)
        if should_check_commits:
            target_range = rev_range or self.pr_default_range(root, head_name, base_name)
            try:
                commits = self.git.commit_messages(root, target_range)
            except GitFlowError as exc:
                errors.append(str(exc))
        violations = self.rules.check_pull_request(
            head_name,
            base_name,
            body,
            commits=commits,
            check_commits=should_check_commits,
            is_github=github,
        )
        return GitFlowReport(violations=violations, errors=errors)

    def check_push(
        self,
        root: Path,
        specs: list[PushSpec],
        *,
        check_commits: bool = True,
    ) -> GitFlowReport:
        try:
            current = self.git.current_branch(root)
        except GitFlowError:
            current = None
        violations = self.rules.check_push(specs, current_branch=current)
        if check_commits:
            violations.extend(self.push_commit_violations(root, specs, current))
        return GitFlowReport(violations=violations)

    def push_commit_violations(
        self,
        root: Path,
        specs: list[PushSpec],
        current: str | None,
    ) -> list[GitFlowViolation]:
        violations: list[GitFlowViolation] = []
        for spec in specs:
            resolved = (
                spec.with_target_branch(self.rules.short_name(current))
                if spec.target_ref.strip() == "HEAD" and current
                else spec
            )
            if resolved.deletes():
                continue
            branch = resolved.remote_branch()
            if branch is None or self.rules.check_remote_branch_name(branch):
                continue
            candidate = (
                resolved.local_sha
                if resolved.local_sha and not self.is_zero_sha(resolved.local_sha)
                else (resolved.source or "HEAD")
            )
            if not self.git.has_commit(root, candidate):
                continue
            rev_range = self.push_commit_range(root, resolved, candidate, branch)
            if rev_range is None:
                continue
            try:
                records = self.git.commit_messages(root, rev_range)
            except GitFlowError:
                continue
            violations.extend(self.rules.check_messages(records))
        return violations

    def is_zero_sha(self, sha: str) -> bool:
        return bool(sha) and set(sha) == {"0"}

    def push_commit_range(
        self,
        root: Path,
        spec: PushSpec,
        candidate: str,
        branch: str,
    ) -> str | None:
        if not self.is_zero_sha(spec.remote_sha) and self.git.has_commit(root, spec.remote_sha):
            return f"{spec.remote_sha}..{candidate}"
        source = self.rules.default_base_branch(branch) or "develop"
        base_ref = self.git.resolve_ref(root, source)
        return f"{base_ref}..{candidate}" if base_ref else None

    def check_merge_method(
        self,
        root: Path,
        head: str | None = None,
        base: str | None = None,
        method: str = "",
        *,
        delete_branch: bool = False,
        is_github: bool | None = None,
    ) -> GitFlowReport:
        github = self.is_github_repo(root) if is_github is None else is_github
        try:
            head_name = head or self.git.current_branch(root)
        except GitFlowError as exc:
            return GitFlowReport(errors=[str(exc)])
        base_name = base or self.rules.default_pr_base(head_name)
        return GitFlowReport(
            violations=self.rules.check_merge_method(
                head_name, base_name, method, delete_branch=delete_branch, is_github=github
            )
        )
