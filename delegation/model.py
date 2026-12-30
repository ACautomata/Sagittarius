"""Domain rules for capability-based Agent delegation isolation admission."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Mapping, Protocol

READ_ONLY_TOOLS = frozenset(
    {
        "Read",
        "Glob",
        "Grep",
        "LS",
        "WebSearch",
        "WebFetch",
        "TodoWrite",
        "AskUserQuestion",
        "ToolSearch",
        "ListAgents",
        "ListMcpResourcesTool",
        "ReadMcpResourceDirTool",
        "ReadMcpResourceTool",
    }
)

WORKTREE_ISOLATION_DENY_REASON = (
    "Sagittarius delegation gate: write-capable subagents must run in a native "
    'isolated git worktree. Retry with isolation="worktree" set to the exact '
    'string "worktree". Only subagents proven to use solely known read-only tools '
    "may omit isolation; remote isolation is not supported for write-capable "
    "subagents."
)


@dataclass(frozen=True)
class AgentDefinition:
    """Pure tool capability description for a resolved Agent definition."""

    tools: tuple[str, ...] | None = None
    disallowed_tools: tuple[str, ...] = ()
    extra_tools: tuple[str, ...] = ()

    def is_read_only(self) -> bool:
        if self.tools is None:
            return False
        candidates = [*self.tools, *self.extra_tools]
        remaining = [
            tool
            for tool in candidates
            if isinstance(tool, str) and not self.is_disallowed(tool)
        ]
        return all(self.base_tool_name(tool) in READ_ONLY_TOOLS for tool in remaining)

    def base_tool_name(self, entry: str) -> str:
        return entry.split("(", 1)[0].strip()

    def is_disallowed(self, tool: str) -> bool:
        base = self.base_tool_name(tool)
        for entry in self.disallowed_tools:
            if not isinstance(entry, str):
                continue
            pattern = self.base_tool_name(entry)
            if not pattern:
                continue
            if pattern.endswith("*") and fnmatchcase(base, pattern):
                return True
            if base == pattern:
                return True
        return False


@dataclass(frozen=True)
class DelegationDecision:
    """Pure admission decision for an Agent tool call."""

    allowed: bool
    reason: str


@dataclass(frozen=True)
class AgentHookRequest:
    """Decoded Agent PreToolUse request context."""

    tool_input: Mapping[str, Any]
    cwd: object = None


class AgentDefinitionResolver(Protocol):
    """Port for resolving an Agent definition from read-only local sources."""

    def resolve(self, subagent_type: object, cwd: object) -> AgentDefinition | None: ...


class IsolationAdmission(Protocol):
    """Port for capability-based isolation admission decisions."""

    def evaluate(
        self, tool_input: Mapping[str, Any], definition: AgentDefinition | None
    ) -> DelegationDecision: ...


class IsolationAdmissionPolicy:
    """Owns capability-based worktree admission and the fixed deny reason."""

    def evaluate(
        self, tool_input: Mapping[str, Any], definition: AgentDefinition | None
    ) -> DelegationDecision:
        if definition is not None and definition.is_read_only():
            return DelegationDecision(True, "")
        value = tool_input.get("isolation")
        if isinstance(value, str) and value == "worktree":
            return DelegationDecision(True, "")
        return DelegationDecision(False, WORKTREE_ISOLATION_DENY_REASON)
