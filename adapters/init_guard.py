"""FlowGuard adapter backed by the plugin's GitFlowRules domain model."""

from __future__ import annotations

from typing import Protocol

from gitflow.model import GitFlowViolation, PushSpec


class GitFlowRuleSource(Protocol):
    """Narrow structural interface for the branch/commit/PR rules used by FlowGuard."""

    def is_github_url(self, url: str) -> bool: ...

    def check_branch(self, name: str) -> list[GitFlowViolation]: ...

    def check_commit_branch(self, branch: str) -> list[GitFlowViolation]: ...

    def check_message(self, message: str) -> list[GitFlowViolation]: ...

    def check_push(
        self, specs: list[PushSpec], *, current_branch: str | None = None
    ) -> list[GitFlowViolation]: ...

    def check_pull_request(
        self, head: str, base: str, body: str, *, check_commits: bool = True
    ) -> list[GitFlowViolation]: ...

    def check_merge_method(
        self, head: str, base: str, method: str, *, delete_branch: bool = False
    ) -> list[GitFlowViolation]: ...


class GitFlowGuard:
    """Adapts GitFlowRules to the narrow FlowGuard port for bootstrap self-checks."""

    def __init__(self, rules: GitFlowRuleSource) -> None:
        self.rules = rules

    def is_github_url(self, url: str) -> bool:
        return self.rules.is_github_url(url)

    def check_branch(self, branch: str) -> list[str]:
        return [item.format() for item in self.rules.check_branch(branch)]

    def check_commit(self, branch: str, message: str) -> list[str]:
        violations = list(self.rules.check_commit_branch(branch)) + self.rules.check_message(message)
        return [item.format() for item in violations]

    def check_push(self, branch: str, remote_branch: str) -> list[str]:
        spec = PushSpec(source=branch, target_ref=f"refs/heads/{remote_branch}")
        return [item.format() for item in self.rules.check_push([spec], current_branch=branch)]

    def check_pull_request(self, head: str, base: str, body: str) -> list[str]:
        return [
            item.format()
            for item in self.rules.check_pull_request(head, base, body, check_commits=False)
        ]

    def check_merge(self, head: str, base: str, method: str, delete_branch: bool) -> list[str]:
        return [
            item.format()
            for item in self.rules.check_merge_method(
                head, base, method, delete_branch=delete_branch
            )
        ]
