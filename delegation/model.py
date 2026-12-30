"""Domain rules for deterministic Agent delegation isolation admission."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping

_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")

READ_ONLY_IDENTIFIERS = frozenset(
    {"explore", "plan", "research", "code review", "claude code guide"}
)


class RoleCategory(StrEnum):
    """Role categories used for Agent isolation admission."""

    READ_ONLY = "read_only"
    MERGER = "merger"
    IMPLEMENTER = "implementer"


SIGNAL_TOKENS: dict[RoleCategory, tuple[frozenset[str], tuple[tuple[str, ...], ...]]] = {
    RoleCategory.READ_ONLY: (
        frozenset({"explore", "plan", "research"}),
        (("code", "review"), ("claude", "code", "guide")),
    ),
    RoleCategory.MERGER: (
        frozenset({"merge", "merger"}),
        (),
    ),
    RoleCategory.IMPLEMENTER: (
        frozenset(
            {
                "implement",
                "implementer",
                "feature",
                "refactor",
                "refactoring",
                "bugfix",
                "perf",
            }
        ),
        (("bug", "fix"), ("perf", "issue")),
    ),
}


@dataclass(frozen=True)
class DelegationDecision:
    """Pure admission decision for an Agent tool call."""

    allowed: bool
    category: RoleCategory
    reason: str


class AgentRoleClassifier:
    """Normalizes structured role fields and classifies delegation roles."""

    def classify(self, tool_input: Mapping[str, Any]) -> RoleCategory:
        raw_role = tool_input.get("subagent_type")
        if isinstance(raw_role, str):
            normalized_role = " ".join(self.normalize_tokens(raw_role))
            if normalized_role in READ_ONLY_IDENTIFIERS:
                return RoleCategory.READ_ONLY
        hits: set[RoleCategory] = set()
        for field in ("subagent_type", "name", "description"):
            hits.update(self.signals_in(self.normalize_tokens(tool_input.get(field))))
        if hits == {RoleCategory.READ_ONLY}:
            return RoleCategory.READ_ONLY
        if hits == {RoleCategory.MERGER}:
            return RoleCategory.MERGER
        return RoleCategory.IMPLEMENTER

    def normalize_tokens(self, value: object) -> tuple[str, ...]:
        if not isinstance(value, str):
            return ()
        spaced = _CAMEL_BOUNDARY.sub(r"\1 \2", value).lower()
        cleaned = _NON_ALNUM.sub(" ", spaced).strip()
        return tuple(cleaned.split()) if cleaned else ()

    def signals_in(self, tokens: tuple[str, ...]) -> set[RoleCategory]:
        found: set[RoleCategory] = set()
        for category, (singles, phrases) in SIGNAL_TOKENS.items():
            if any(token in singles for token in tokens):
                found.add(category)
                continue
            if any(self.has_phrase(tokens, phrase) for phrase in phrases):
                found.add(category)
        return found

    def has_phrase(
        self, tokens: tuple[str, ...], phrase: tuple[str, ...]
    ) -> bool:
        span = len(phrase)
        if span == 0 or span > len(tokens):
            return False
        return any(
            tokens[index : index + span] == phrase
            for index in range(len(tokens) - span + 1)
        )


class IsolationAdmissionPolicy:
    """Owns per-category isolation admission rules and fixed deny reasons."""

    def evaluate(
        self, category: RoleCategory, tool_input: Mapping[str, Any]
    ) -> DelegationDecision:
        if category == RoleCategory.READ_ONLY:
            return DelegationDecision(True, category, "")
        has_key = "isolation" in tool_input
        value = tool_input["isolation"] if has_key else None
        is_worktree = isinstance(value, str) and value == "worktree"
        if category == RoleCategory.MERGER:
            if not has_key or is_worktree:
                return DelegationDecision(True, category, "")
            return DelegationDecision(
                False, category, self.merger_reason(value == "remote")
            )
        if is_worktree:
            return DelegationDecision(True, category, "")
        return DelegationDecision(False, category, self.implementer_reason(category))

    def implementer_reason(self, category: RoleCategory) -> str:
        return (
            f'Sagittarius delegation gate (role: {category.value}): implementer '
            'subagents must run in a native isolated git worktree. Retry with '
            'isolation="worktree" set to the exact string "worktree".'
        )

    def merger_reason(self, is_remote: bool) -> str:
        detail = (
            'remote isolation ("remote") is not supported for merger roles. Omit '
            'isolation to use the current integration worktree, or pass isolation="worktree".'
            if is_remote
            else (
                "Omit isolation to use the current integration worktree, or pass "
                'isolation="worktree".'
            )
        )
        return f"Sagittarius delegation gate (role: merger): {detail}"


class DelegationGate:
    """Composes role classification and isolation admission for Agent calls."""

    def __init__(
        self, classifier: AgentRoleClassifier, admission: IsolationAdmissionPolicy
    ) -> None:
        self.classifier = classifier
        self.admission = admission

    def evaluate(self, tool_input: Mapping[str, Any]) -> DelegationDecision:
        category = self.classifier.classify(tool_input)
        return self.admission.evaluate(category, tool_input)
