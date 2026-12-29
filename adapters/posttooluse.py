"""PostToolUse hook adapter: per-session/agent python.md rule context injection."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from adapters.rule_context import (
    BundledRuleAssets,
    FileInjectionLedger,
    HookContextCodec,
    PythonContextInjector,
    PythonRuleInjection,
    RuleContextCodec,
)


class PostToolUseHook:
    """Runs PostToolUse python.md injection against raw hook stdin and returns stdout."""

    def __init__(self, injection: PythonContextInjector, codec: HookContextCodec) -> None:
        self.injection = injection
        self.codec = codec

    def run(self, raw_stdin: str) -> str:
        payload = self.codec.decode(raw_stdin)
        if payload is None:
            return ""
        context = self.injection.evaluate_payload(payload)
        if not context:
            return ""
        return self.codec.context_payload("PostToolUse", context)


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        raw_data_dir = os.environ.get("CLAUDE_PLUGIN_DATA")
        data_dir = (
            Path(raw_data_dir).expanduser()
            if raw_data_dir and raw_data_dir.strip()
            else None
        )
        ledger = FileInjectionLedger(data_dir)
        injection = PythonRuleInjection(BundledRuleAssets(), ledger)
        hook = PostToolUseHook(injection, RuleContextCodec())
        output = hook.run(sys.stdin.read())
        if output:
            sys.stdout.write(output)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
