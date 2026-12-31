"""Pure Git Flow domain rules (no subprocess, file I/O, printing, or network calls).

Rule codes:
    GF101  direct work (commit/push by branch policy) on a protected branch, or protected-only mismatch
    GF102  branch name does not match any configured Git Flow branch pattern
    GF103  branch name exceeds max_length
    GF104  pull request head -> base flow violation
    GF105  direct push to a protected branch
    GF106  branch base / starting-point violation (missing base ref, unrelated history, no commits ahead)
    GF201  commit header format or type violation (Conventional Commits)
    GF202  commit scope character violation
    GF203  commit header exceeds max_header_length
    GF204  commit description ends with a trailing period
    GF205  commit message whitespace / blank body separator / empty message violation
    GF301  manual deletion of a protected or short-lived branch (push --delete, delete refspec, --delete-branch)
    GF401  pull request description lacks a required issue reference
    GF402  pull request merge method violation (squash vs merge commit)
    GF501  worktree branch pushed as a remote branch or used as PR head (use feature/issue-<N>-<slug>)
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SCISSORS_PREFIX = "# ------------------------ >8 ------------------------"
MERGE_SUBJECT_PATTERN = r"^Merge (branch|pull request|remote-tracking branch|tag) "
REVERT_SUBJECT_PATTERN = r'^Revert ".*"$'
GITHUB_URL_PATTERN = re.compile(
    r"^(?:https?://(?:[^@/]+@)?github\.com[:/]|ssh://(?:[^@/]+@)?github\.com[:/]|git@github\.com:)",
    re.IGNORECASE,
)


class GitFlowError(Exception):
    """Raised when a git query required by an outer gateway fails."""


@dataclass(frozen=True)
class GitFlowViolation:
    code: str
    message: str
    hint: str

    def format(self) -> str:
        return f"{self.code} {self.message} (fix: {self.hint})"


@dataclass(frozen=True)
class BranchTypeRule:
    name: str
    pattern: str
    source: str | None
    target: str | None
    short_lived: bool
    hint: str


@dataclass(frozen=True)
class SyncPair:
    head: str
    base: str


@dataclass(frozen=True)
class GitFlowConfig:
    protected: tuple[str, ...]
    max_branch_length: int
    branch_types: tuple[BranchTypeRule, ...]
    commit_types: tuple[str, ...]
    scope_pattern: str
    max_header_length: int
    forbid_trailing_period: bool
    allow_merge_commits: bool
    allow_revert_commits: bool
    require_issue_link: bool
    issue_link_patterns: tuple[str, ...]
    closing_patterns: tuple[str, ...]
    sync_prs: tuple[SyncPair, ...]
    squash_types: tuple[str, ...]
    branch_issue_patterns: tuple[str, ...]
    worktree_local_patterns: tuple[str, ...]
    worktree_remote_hint: str

class GitFlowConfigParser:
    """Validates raw TOML mappings into an immutable GitFlowConfig (rejects invalid states)."""

    def table(self, data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
        value = data.get(key)
        if not isinstance(value, Mapping):
            raise ValueError(f"[{key}] section must be a table")
        return value

    def string_list(self, data: Mapping[str, Any], key: str, label: str, *, required: bool = True) -> list[str]:
        if key not in data and not required:
            return []
        value = data.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ValueError(f"{label}.{key} must be a list of non-empty strings")
        return list(value)

    def regex_list(
        self, data: Mapping[str, Any], key: str, label: str, *, ref_group: bool = False
    ) -> list[str]:
        patterns = self.string_list(data, key, label)
        for raw in patterns:
            try:
                compiled = re.compile(raw)
            except re.error as exc:
                raise ValueError(f"{label}.{key} invalid regex {raw!r}: {exc}") from exc
            if ref_group and "ref" not in compiled.groupindex:
                raise ValueError(f"{label}.{key} regex {raw!r} must define named group 'ref'")
        return patterns

    def positive_int(self, data: Mapping[str, Any], key: str, label: str) -> int:
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{label}.{key} must be a positive integer")
        return value

    def bool_value(self, data: Mapping[str, Any], key: str, default: bool) -> bool:
        value = data.get(key, default)
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean")
        return value

    def branch_type_rules(self, raw_types: Any) -> tuple[BranchTypeRule, ...]:
        if not isinstance(raw_types, list) or not raw_types:
            raise ValueError("branches.types must be a non-empty array of tables")
        rules: list[BranchTypeRule] = []
        for item in raw_types:
            if not isinstance(item, Mapping):
                raise ValueError("each branches.types entry must be a table")
            pattern = item.get("pattern")
            name = item.get("name")
            hint = item.get("hint", name)
            if not isinstance(pattern, str) or not isinstance(name, str) or not isinstance(hint, str):
                raise ValueError("branch type entries require string name, pattern and hint")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid branch pattern {pattern!r}: {exc}") from exc
            source = item.get("from")
            target = item.get("target")
            if (source is not None and not isinstance(source, str)) or (
                target is not None and not isinstance(target, str)
            ):
                raise ValueError("branch type 'from' and 'target' must be strings when present")
            short_lived = item.get("short_lived", False)
            if not isinstance(short_lived, bool):
                raise ValueError("branch type 'short_lived' must be a boolean")
            rules.append(BranchTypeRule(name, pattern, source, target, short_lived, hint))
        return tuple(rules)

    def sync_pairs(self, raw_sync: Any) -> tuple[SyncPair, ...]:
        if not isinstance(raw_sync, list):
            raise ValueError("pull_request.sync_prs must be an array of tables")
        pairs: list[SyncPair] = []
        for item in raw_sync:
            if not isinstance(item, Mapping) or not isinstance(item.get("head"), str) or not isinstance(item.get("base"), str):
                raise ValueError("each pull_request.sync_prs entry needs string head and base")
            pairs.append(SyncPair(item["head"], item["base"]))
        return tuple(pairs)

    def parse(self, data: Mapping[str, Any]) -> GitFlowConfig:
        if not isinstance(data, Mapping):
            raise ValueError("gitflow configuration must be a mapping")
        branches = self.table(data, "branches")
        commits = self.table(data, "commits")
        pr = self.table(data, "pull_request")
        lifecycle = self.table(data, "lifecycle")
        worktree = data.get("worktree", {})
        if not isinstance(worktree, Mapping):
            raise ValueError("[worktree] section must be a table when present")

        scope_pattern = commits.get("scope_pattern", "[a-z0-9][a-z0-9._/-]*")
        if not isinstance(scope_pattern, str):
            raise ValueError("commits.scope_pattern must be a string")
        try:
            re.compile(scope_pattern)
        except re.error as exc:
            raise ValueError(f"commits.scope_pattern invalid regex: {exc}") from exc

        remote_hint = worktree.get("remote_target_hint", "feature/issue-<N>-<slug>")
        if not isinstance(remote_hint, str) or not remote_hint:
            raise ValueError("worktree.remote_target_hint must be a non-empty string")
        worktree_patterns = self.string_list(worktree, "local_patterns", "worktree", required=False)
        if "local_patterns" not in worktree:
            worktree_patterns = ["^worktree-", "^worktree/"]
        for raw in worktree_patterns:
            re.compile(raw)

        squash_types = self.string_list(pr, "squash_types", "pull_request", required=False)
        if "squash_types" not in pr:
            squash_types = ["feature", "release", "hotfix"]

        return GitFlowConfig(
            protected=tuple(self.string_list(branches, "protected", "branches")),
            max_branch_length=self.positive_int(branches, "max_length", "branches"),
            branch_types=self.branch_type_rules(branches.get("types")),
            commit_types=tuple(self.string_list(commits, "types", "commits")),
            scope_pattern=scope_pattern,
            max_header_length=self.positive_int(commits, "max_header_length", "commits"),
            forbid_trailing_period=self.bool_value(commits, "forbid_trailing_period", True),
            allow_merge_commits=self.bool_value(commits, "allow_merge_commits", True),
            allow_revert_commits=self.bool_value(commits, "allow_revert_commits", True),
            require_issue_link=self.bool_value(pr, "require_issue_link", True),
            issue_link_patterns=tuple(self.regex_list(pr, "issue_link_patterns", "pull_request")),
            closing_patterns=tuple(self.regex_list(pr, "closing_patterns", "pull_request", ref_group=True)),
            sync_prs=self.sync_pairs(pr.get("sync_prs", [])),
            squash_types=tuple(squash_types),
            branch_issue_patterns=tuple(
                self.regex_list(lifecycle, "branch_issue_patterns", "lifecycle", ref_group=True)
            ),
            worktree_local_patterns=tuple(worktree_patterns),
            worktree_remote_hint=remote_hint,
        )


@dataclass(frozen=True)
class CompiledPatterns:
    branch_types: tuple[tuple[BranchTypeRule, re.Pattern[str]], ...]
    worktrees: tuple[re.Pattern[str], ...]
    header: re.Pattern[str]
    loose_header: re.Pattern[str]
    scope: re.Pattern[str]
    merge: re.Pattern[str]
    revert: re.Pattern[str]
    issue_links: tuple[re.Pattern[str], ...]
    closing: tuple[re.Pattern[str], ...]
    branch_issues: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class PushSpec:
    source: str
    target_ref: str
    deleting: bool = False
    local_sha: str = ""
    remote_sha: str = ""

    @staticmethod
    def deletes_from_shas(local_sha: str, source: str, deleting_flag: bool) -> bool:
        if deleting_flag or not source:
            return True
        return len(local_sha) >= 7 and set(local_sha) == {"0"}

    @classmethod
    def from_refspec(cls, refspec: str, *, is_delete: bool = False) -> PushSpec:
        cleaned = refspec.strip().lstrip("+")
        if ":" in cleaned:
            src, dst = cleaned.split(":", 1)
        else:
            src, dst = cleaned, cleaned
        src = src.strip()
        dst = dst.strip()
        deleting = cls.deletes_from_shas("", src, is_delete)
        return cls(
            source=src,
            target_ref=dst,
            deleting=deleting,
            local_sha="" if deleting else "",
        )

    @classmethod
    def from_pre_push_line(cls, line: str) -> PushSpec | None:
        parts = line.split()
        if len(parts) != 4:
            return None
        local_ref, local_sha, remote_ref, remote_sha = parts
        deleting = set(local_sha) == {"0"}
        return cls(
            source=local_ref,
            target_ref=remote_ref,
            deleting=deleting,
            local_sha=local_sha,
            remote_sha=remote_sha,
        )

    def deletes(self) -> bool:
        return self.deletes_from_shas(self.local_sha, self.source, self.deleting)

    def remote_branch(self) -> str | None:
        ref = self.target_ref.strip()
        if ref.startswith("refs/heads/"):
            return ref.removeprefix("refs/heads/")
        if ref.startswith("refs/"):
            return None
        return ref or None

    def with_target_branch(self, branch: str) -> PushSpec:
        return PushSpec(
            source=self.source,
            target_ref=f"refs/heads/{branch}",
            deleting=self.deleting,
            local_sha=self.local_sha,
            remote_sha=self.remote_sha,
        )


@dataclass(frozen=True)
class CommitRecord:
    sha: str
    message: str


class GitFlowRules:
    """Owns Git Flow policy decisions and returns structured violations with fixes."""

    def __init__(self, config: GitFlowConfig) -> None:
        self.config = config
        types = "|".join(re.escape(t) for t in config.commit_types)
        self.patterns = CompiledPatterns(
            branch_types=tuple(
                (rule, re.compile(rule.pattern)) for rule in config.branch_types
            ),
            worktrees=tuple(re.compile(p) for p in config.worktree_local_patterns),
            header=re.compile(
                rf"^(?P<type>{types})(?:\((?P<scope>{config.scope_pattern})\))?"
                rf"(?P<breaking>!)?: (?P<description>\S.*)$"
            ),
            loose_header=re.compile(
                r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<breaking>!)?: (?P<description>\S.*)$"
            ),
            scope=re.compile(config.scope_pattern),
            merge=re.compile(MERGE_SUBJECT_PATTERN),
            revert=re.compile(REVERT_SUBJECT_PATTERN),
            issue_links=tuple(re.compile(p) for p in config.issue_link_patterns),
            closing=tuple(re.compile(p) for p in config.closing_patterns),
            branch_issues=tuple(re.compile(p) for p in config.branch_issue_patterns),
        )
    def short_name(self, name: str) -> str:
        return name.removeprefix("refs/heads/")

    def is_protected(self, name: str) -> bool:
        return self.short_name(name) in self.config.protected

    def is_worktree_branch(self, name: str) -> bool:
        short = self.short_name(name)
        if self.is_protected(short):
            return False
        return any(p.search(short) for p in self.patterns.worktrees)

    def branch_type(self, name: str) -> BranchTypeRule | None:
        short = self.short_name(name)
        for rule, compiled in self.patterns.branch_types:
            if compiled.fullmatch(short):
                return rule
        return None

    def is_short_lived(self, name: str) -> bool:
        if self.is_protected(name):
            return False
        rule = self.branch_type(name)
        return bool(rule and rule.short_lived)

    def branch_hints(self) -> str:
        return "; ".join(rule.hint for rule in self.config.branch_types)

    def check_branch(self, name: str, *, allow_protected: bool = False) -> list[GitFlowViolation]:
        short = self.short_name(name)
        if self.is_protected(short):
            if allow_protected:
                return []
            return [
                GitFlowViolation(
                    "GF101",
                    f'"{short}" is a protected branch: never commit to it directly or open PRs from it',
                    "create a topic branch instead: "
                    + self.example_branch_suggestion(),
                )
            ]
        if self.is_worktree_branch(short):
            return []
        return self.check_remote_branch_name(short)

    def check_commit_branch(self, branch: str) -> list[GitFlowViolation]:
        return self.check_branch(branch, allow_protected=False)

    def check_remote_branch_name(self, name: str) -> list[GitFlowViolation]:
        short = self.short_name(name)
        if self.is_protected(short):
            return [
                GitFlowViolation(
                    "GF105",
                    f'"{short}" is a protected branch and cannot be pushed or targeted directly',
                    "push a feature branch and open a pull request into develop instead",
                )
            ]
        if self.is_worktree_branch(short):
            target = self.config.worktree_remote_hint
            return [
                GitFlowViolation(
                    "GF501",
                    f'worktree branch "{short}" cannot be used as a remote branch name',
                    f"push HEAD to a Git Flow branch instead: git push origin HEAD:refs/heads/{target} "
                    f"(replace <N> with the issue number and <slug> with kebab-case text; PR --head {target})",
                )
            ]
        rule = self.branch_type(short)
        if rule is None:
            return [
                GitFlowViolation(
                    "GF102",
                    f'branch "{short}" is not a Git Flow branch name; expected one of: '
                    f"{', '.join(self.config.protected)}, {self.branch_hints()}",
                    f"rename or create a compliant branch, e.g. {self.example_branch_suggestion()}",
                )
            ]
        length = len(short)
        if length > self.config.max_branch_length:
            return [
                GitFlowViolation(
                    "GF103",
                    f'branch "{short}" is {length} characters, limit is {self.config.max_branch_length}',
                    "shorten the branch slug while keeping the type prefix, e.g. "
                    + self.example_branch_suggestion(),
                )
            ]
        return []

    def example_branch_suggestion(self) -> str:
        return "feature/issue-<N>-<slug> (e.g. feature/issue-42-add-login or feature/add-login)"

    def check_deletion(self, branch: str) -> list[GitFlowViolation]:
        name = self.short_name(branch)
        if self.is_protected(name):
            return [
                GitFlowViolation(
                    "GF301",
                    f'protected branch "{name}" can never be deleted',
                    "do not delete main/develop; keep branch protection rules enabled",
                )
            ]
        if self.is_short_lived(name):
            return [
                GitFlowViolation(
                    "GF301",
                    f'short-lived branch "{name}" cannot be deleted manually '
                    "(no push --delete, delete refspec, or --delete-branch): it is recycled by the "
                    "issue-branch-lifecycle workflow once all linked issues are closed and no PR is open",
                    "close or reference the linked issue with Closes #N and let GitHub Actions delete "
                    "the remote branch; local cleanup with `git branch -D " + name + "` is fine after merge",
                )
            ]
        return []

    def check_local_deletion(self, branch: str) -> list[GitFlowViolation]:
        if not self.is_protected(branch):
            return []
        return self.check_deletion(branch)

    def commit_pattern_hint(self) -> str:
        return (
            f"<type>(<scope>): <description> (types: {', '.join(self.config.commit_types)}; "
            f"scope pattern: {self.config.scope_pattern}; max header length {self.config.max_header_length}; "
            "no trailing period, e.g. feat(gitflow): add branch rule model)"
        )

    def clean_message_lines(self, message: str) -> list[str]:
        kept: list[str] = []
        for line in message.splitlines():
            if line.startswith(SCISSORS_PREFIX):
                break
            if line.startswith("#"):
                continue
            kept.append(line)
        while kept and not kept[-1].strip():
            kept.pop()
        return kept

    def check_message(self, message: str) -> list[GitFlowViolation]:
        kept = self.clean_message_lines(message)
        if not kept:
            return [
                GitFlowViolation(
                    "GF205",
                    "commit message is empty",
                    "write a Conventional Commits message: " + self.commit_pattern_hint(),
                )
            ]
        header = kept[0]
        violations: list[GitFlowViolation] = []
        if header != header.strip():
            violations.append(
                GitFlowViolation(
                    "GF205",
                    "commit header must not have leading or trailing whitespace",
                    "remove leading/trailing spaces from the first line of the commit message",
                )
            )
        if (self.config.allow_merge_commits and self.patterns.merge.match(header)) or (
            self.config.allow_revert_commits and self.patterns.revert.match(header)
        ):
            return violations

        if len(header) > self.config.max_header_length:
            violations.append(
                GitFlowViolation(
                    "GF203",
                    f"commit header is {len(header)} characters, limit is {self.config.max_header_length}: {header!r}",
                    "shorten the subject line to at most "
                    f"{self.config.max_header_length} characters and move detail into the body",
                )
            )
        loose = self.patterns.loose_header.fullmatch(header)
        full = self.patterns.header.fullmatch(header)
        if full is None:
            if loose is not None and loose.group("scope") is not None and self.patterns.scope.fullmatch(loose.group("scope")) is None:
                violations.append(
                    GitFlowViolation(
                        "GF202",
                        f"commit scope {loose.group('scope')!r} does not match {self.config.scope_pattern}: {header!r}",
                        "use a lowercase scope matching "
                        f"{self.config.scope_pattern} (letters/digits start, then [a-z0-9._/-]), e.g. feat(gitflow): ...",
                    )
                )
            else:
                violations.append(
                    GitFlowViolation(
                        "GF201",
                        "commit header does not follow Conventional Commits "
                        f"`<type>(<scope>): <description>` (types: {', '.join(self.config.commit_types)}): {header!r}",
                        self.commit_pattern_hint(),
                    )
                )
        elif (
            self.config.forbid_trailing_period
            and full.group("description").endswith(".")
        ):
            violations.append(
                GitFlowViolation(
                    "GF204",
                    f"commit description must not end with a period: {header!r}",
                    "remove the trailing '.' from the commit subject",
                )
            )
        if len(kept) > 1 and kept[1].strip() != "":
            violations.append(
                GitFlowViolation(
                    "GF205",
                    "the second line of a commit message must be blank "
                    "(separate the header from the body with an empty line)",
                    "insert a blank line after the subject before the commit body",
                )
            )
        return violations

    def check_messages(self, records: list[CommitRecord]) -> list[GitFlowViolation]:
        violations: list[GitFlowViolation] = []
        for record in records:
            short = record.sha[:8] if record.sha else "unknown"
            for item in self.check_message(record.message):
                violations.append(
                    GitFlowViolation(
                        item.code,
                        f"commit {short}: {item.message}",
                        item.hint,
                    )
                )
        return violations

    def dedupe_by_code(self, violations: list[GitFlowViolation]) -> list[GitFlowViolation]:
        seen: set[str] = set()
        result: list[GitFlowViolation] = []
        for item in violations:
            if item.code not in seen:
                seen.add(item.code)
                result.append(item)
        return result

    def is_sync_pr(self, head: str, base: str) -> bool:
        h = self.short_name(head)
        b = self.short_name(base)
        return any(pair.head == h and pair.base == b for pair in self.config.sync_prs)

    def merge_method_for(self, head: str, base: str) -> str | None:
        if self.is_sync_pr(head, base):
            return "merge"
        rule = self.branch_type(head)
        if rule is None:
            return None
        if rule.name in self.config.squash_types or (not self.config.squash_types and rule.short_lived):
            return "squash"
        return None

    def check_target(self, head: str, base: str) -> list[GitFlowViolation]:
        h = self.short_name(head)
        b = self.short_name(base)
        if self.is_sync_pr(h, b):
            return []
        if self.is_worktree_branch(h):
            target = self.config.worktree_remote_hint
            return [
                GitFlowViolation(
                    "GF501",
                    f'worktree branch "{h}" cannot be a pull request --head branch',
                    f"push it to a Git Flow remote branch first (git push origin HEAD:refs/heads/{target}) "
                    f"and open the PR with --head {target} --base {b or 'develop'}",
                )
            ]
        if self.is_protected(h):
            return [
                GitFlowViolation(
                    "GF104",
                    f'protected branch "{h}" may only be PR head for a configured sync PR '
                    f"(e.g. main -> develop), not base \"{b}\"",
                    "open a feature/release/hotfix PR with an allowed base instead",
                )
            ]
        rule = self.branch_type(h)
        if rule is None:
            return [
                GitFlowViolation(
                    "GF102",
                    f'pull request head "{h}" is not a Git Flow branch name',
                    f"use one of: {self.branch_hints()}",
                )
            ]
        if rule.target and b != rule.target:
            return [
                GitFlowViolation(
                    "GF104",
                    f'"{rule.name}" branches must target "{rule.target}", not "{b}"',
                    f"open the PR against {rule.target}: gh pr create --base {rule.target} --head {h} "
                    "--title ... --body 'Closes #<N>'",
                )
            ]
        return []

    def check_issue_link(self, body: str, *, is_github: bool = True) -> list[GitFlowViolation]:
        if not is_github or not self.config.require_issue_link:
            return []
        if any(p.search(body) for p in self.patterns.issue_links):
            return []
        return [
            GitFlowViolation(
                "GF401",
                "pull request description must link an issue "
                "(e.g. `Closes #12`, `Fixes owner/repo#12`, or a full GitHub issue URL)",
                "add a closing reference such as `Closes #<issue-number>` (or "
                "`Refs https://github.com/<owner>/<repo>/issues/<N>` for a main->develop sync PR) "
                "to the PR body",
            )
        ]

    def check_pull_request(
        self,
        head: str,
        base: str,
        body: str,
        *,
        commits: list[CommitRecord] | None = None,
        check_commits: bool = True,
        is_github: bool = True,
    ) -> list[GitFlowViolation]:
        if not is_github:
            return []
        violations = self.check_issue_link(body)
        if self.is_sync_pr(head, base):
            return violations
        branch_flow = self.dedupe_by_code(
            self.check_remote_branch_name(head) + self.check_target(head, base)
        )
        violations.extend(branch_flow)
        if check_commits and commits is not None:
            violations.extend(self.check_messages(commits))
        return violations

    def check_merge_method(
        self,
        head: str,
        base: str,
        method: str,
        *,
        delete_branch: bool = False,
        is_github: bool = True,
    ) -> list[GitFlowViolation]:
        if not is_github:
            return []
        violations: list[GitFlowViolation] = []
        if delete_branch:
            violations.extend(self.check_deletion(head))
        required = self.merge_method_for(head, base)
        if required is not None and method != required:
            flag = "--merge" if required == "merge" else "--squash"
            kind = "merge commit" if required == "merge" else "squash merge"
            violations.append(
                GitFlowViolation(
                    "GF402",
                    f'pull request "{self.short_name(head)}" -> "{self.short_name(base)}" must use {kind}, '
                    f"not {method or 'unspecified/default'} method",
                    f"merge with {flag} and without --delete-branch "
                    f"(example: gh pr merge <PR-number> {flag})",
                )
            )
        return violations

    def issue_numbers_for_branch(self, branch: str) -> list[int]:
        short = self.short_name(branch)
        numbers: list[int] = []
        for pattern in self.patterns.branch_issues:
            for match in pattern.finditer(short):
                value = int(match.group("ref"))
                if value not in numbers:
                    numbers.append(value)
        return numbers

    def closing_issue_refs(self, body: str) -> list[str]:
        refs: list[str] = []
        for pattern in self.patterns.closing:
            for match in pattern.finditer(body):
                ref = match.group("ref")
                if ref not in refs:
                    refs.append(ref)
        return refs

    def is_github_url(self, url: str) -> bool:
        return GITHUB_URL_PATTERN.search(url.strip()) is not None

    def worktree_remote_target(self, branch: str, slug: str = "worktree") -> str:
        numbers = self.issue_numbers_for_branch(branch)
        if numbers:
            return f"feature/issue-{numbers[0]}-{slug}"
        return self.config.worktree_remote_hint

    def default_base_branch(self, branch: str) -> str | None:
        rule = self.branch_type(branch)
        return rule.source if rule is not None else None

    def check_base(
        self,
        branch: str,
        *,
        base_exists: bool,
        has_merge_base: bool,
        ahead_count: int | None,
    ) -> list[GitFlowViolation]:
        rule = self.branch_type(branch)
        if rule is None or rule.source is None:
            return []
        name = self.short_name(branch)
        expected = rule.source
        message = ""
        if not base_exists:
            message = f'branch "{expected}" does not exist; create it before using "{name}"'
        elif not has_merge_base:
            message = f'branch "{name}" shares no history with "{expected}"'
        elif ahead_count == 0:
            message = f'branch "{name}" has no commits ahead of "{expected}"'
        if not message:
            return []
        return [
            GitFlowViolation(
                "GF106",
                message,
                f"start a fresh branch from {expected}: git fetch origin {expected} && "
                f"git switch -c feature/issue-<N>-<slug> origin/{expected}",
            )
        ]

    def check_push(
        self,
        specs: list[PushSpec],
        *,
        current_branch: str | None = None,
    ) -> list[GitFlowViolation]:
        violations: list[GitFlowViolation] = []
        for spec in specs:
            if spec.target_ref.strip() == "HEAD" and current_branch:
                resolved = spec.with_target_branch(self.short_name(current_branch))
            else:
                resolved = spec
            branch = resolved.remote_branch()
            if branch is None:
                continue
            if resolved.deletes():
                violations.extend(self.check_deletion(branch))
                continue
            if self.is_protected(branch):
                violations.append(
                    GitFlowViolation(
                        "GF105",
                        f'direct push to protected branch "{branch}" is forbidden '
                        "(protected branches advance only via pull requests)",
                        "push a compliant topic branch and open a PR instead: "
                        f"git push origin HEAD:refs/heads/feature/issue-<N>-<slug> "
                        "then gh pr create --base develop --body 'Closes #<N>'",
                    )
                )
                continue
            for item in self.check_remote_branch_name(branch):
                if item.code == "GF105":
                    continue
                hint = item.hint
                if item.code == "GF501":
                    source_branch = self.short_name(current_branch) if current_branch else resolved.source
                    target = self.worktree_remote_target(source_branch)
                    hint = (
                        f"worktree branches are local-only; push to a Git Flow branch instead: "
                        f"git push origin HEAD:refs/heads/{target} "
                        f"(replace <N> with the issue number and <slug> with kebab-case text, "
                        f"then PR --head {target} --base develop)"
                    )
                violations.append(GitFlowViolation(item.code, item.message, hint))
        return violations

    def check_protected_only(self, name: str) -> list[GitFlowViolation]:
        if self.is_protected(name):
            return []
        return [
            GitFlowViolation(
                "GF101",
                f'"{self.short_name(name)}" is not a protected branch',
                f"expected one of the protected branches: {', '.join(self.config.protected)}",
            )
        ]

    def default_pr_base(self, head: str) -> str:
        h = self.short_name(head)
        for pair in self.config.sync_prs:
            if pair.head == h:
                return pair.base
        rule = self.branch_type(h)
        if rule is not None and rule.target:
            return rule.target
        return "develop"
