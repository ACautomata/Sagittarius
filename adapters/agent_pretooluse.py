"""PreToolUse Agent delegation gate adapter: JSON protocol and domain orchestration."""

from __future__ import annotations

import json
import sys
from typing import Any, Mapping, Protocol

from adapters.agent_definitions import (
    DEFAULT_MANAGED_AGENTS_DIR,
    LocalAgentDefinitionResolver,
)
from delegation.model import (
    AgentDefinitionResolver,
    AgentHookRequest,
    DelegationDecision,
    IsolationAdmission,
    IsolationAdmissionPolicy,
    WORKTREE_ISOLATION_DENY_REASON,
)


class AgentGateCodec(Protocol):
    """Narrow codec port for Agent PreToolUse stdin decoding and deny encoding."""

    def decode_request(self, raw: str) -> AgentHookRequest | None: ...

    def deny_text(self, reason: str) -> str: ...


class AgentGateJsonCodec:
    """JSON codec for the Agent PreToolUse hook transport boundary."""

    def decode_request(self, raw: str) -> AgentHookRequest | None:
        try:
            payload = json.loads(raw) if raw.strip() else None
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("tool_name") != "Agent":
            return None
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None
        return AgentHookRequest(tool_input=tool_input, cwd=payload.get("cwd"))

    def deny_text(self, reason: str) -> str:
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


class AgentPreToolUseHook:
    """Runs deterministic capability-based Agent isolation admission on raw stdin."""

    def __init__(
        self,
        admission: IsolationAdmission,
        resolver: AgentDefinitionResolver,
        codec: AgentGateCodec,
    ) -> None:
        self.admission = admission
        self.resolver = resolver
        self.codec = codec

    def run(self, raw_stdin: str) -> str:
        request = self.codec.decode_request(raw_stdin)
        if request is None:
            return ""
        try:
            definition = self.resolver.resolve(
                request.tool_input.get("subagent_type"), request.cwd
            )
        except Exception:
            definition = None
        decision: DelegationDecision = self.admission.evaluate(
            request.tool_input, definition
        )
        if decision.allowed:
            return ""
        return self.codec.deny_text(decision.reason)


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        resolver = LocalAgentDefinitionResolver(
            managed_agents_dir=DEFAULT_MANAGED_AGENTS_DIR
        )
        hook = AgentPreToolUseHook(
            IsolationAdmissionPolicy(), resolver, AgentGateJsonCodec()
        )
        output = hook.run(sys.stdin.read())
        if output:
            sys.stdout.write(output)
    except Exception:
        try:
            sys.stdout.write(
                AgentGateJsonCodec().deny_text(WORKTREE_ISOLATION_DENY_REASON)
            )
        except Exception:
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
