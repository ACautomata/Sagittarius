"""SessionStart hook adapter: architecture rules and Git Flow guard context injection."""

from __future__ import annotations

import sys
from typing import Iterable

from adapters.rule_context import (
    BundledRuleAssets,
    RuleContextCodec,
    SessionStartInjection,
)


class SessionStartHook:
    """Runs SessionStart rule injection against raw hook stdin and returns stdout text."""

    def __init__(self, injection: SessionStartInjection, codec: RuleContextCodec) -> None:
        self.injection = injection
        self.codec = codec

    def run(self, raw_stdin: str, extra_sections: Iterable[str] = ()) -> str:
        payload = self.codec.decode(raw_stdin)
        if payload is None:
            return ""
        result = self.injection.run(extra_sections=extra_sections)
        if not result.context:
            return ""
        return self.codec.context_payload("SessionStart", result.context)


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        hook = SessionStartHook(SessionStartInjection(BundledRuleAssets()), RuleContextCodec())
        output = hook.run(sys.stdin.read())
        if output:
            sys.stdout.write(output)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
