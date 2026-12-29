"""FlowGuard adapter backed by the plugin's GitFlowRules domain model."""

from __future__ import annotations

from gitflow.model import GitFlowRules, PushSpec


class GitFlowGuard:
    """Adapts GitFlowRules to the narrow FlowGuard port for bootstrap self-checks."""

    def __init__(self, rules: GitFlowRules) -> None:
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
