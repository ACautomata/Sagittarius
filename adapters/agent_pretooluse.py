"""PreToolUse Agent delegation gate adapter: JSON protocol and domain orchestration."""

from __future__ import annotations

import json
import sys
from typing import Any, Mapping, Protocol

from delegation.model import (
    AgentRoleClassifier,
    DelegationDecision,
    DelegationGate,
    IsolationAdmissionPolicy,
)


class AgentGateCodec(Protocol):
    """Narrow codec port for Agent PreToolUse stdin decoding and deny encoding."""

    def decode_agent_input(self, raw: str) -> Mapping[str, Any] | None: ...

    def deny_text(self, reason: str) -> str: ...


class AgentGateJsonCodec:
    """JSON codec for the Agent PreToolUse hook transport boundary."""

    def decode_agent_input(self, raw: str) -> Mapping[str, Any] | None:
        try:
            payload = json.loads(raw) if raw.strip() else None
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("tool_name") != "Agent":
            return None
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None
        return tool_input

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
    """Runs deterministic Agent isolation admission against raw hook stdin."""

    def __init__(self, gate: DelegationGate, codec: AgentGateCodec) -> None:
        self.gate = gate
        self.codec = codec

    def run(self, raw_stdin: str) -> str:
        tool_input = self.codec.decode_agent_input(raw_stdin)
        if tool_input is None:
            return ""
        decision: DelegationDecision = self.gate.evaluate(tool_input)
        if decision.allowed:
            return ""
        return self.codec.deny_text(decision.reason)


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        gate = DelegationGate(AgentRoleClassifier(), IsolationAdmissionPolicy())
        hook = AgentPreToolUseHook(gate, AgentGateJsonCodec())
        output = hook.run(sys.stdin.read())
        if output:
            sys.stdout.write(output)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
