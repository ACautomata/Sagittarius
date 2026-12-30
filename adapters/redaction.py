"""Outer text redaction adapter for human-readable CLI, hook, and diagnostic output."""

from __future__ import annotations

import re
from collections.abc import Iterable


class SecretRedactor:
    """Masks token/secret shapes from human-readable output or error text at outer boundaries."""

    PATTERNS = (
        (re.compile(r"gh[pousr]_[A-Za-z0-9]{6,}"), "gh_[REDACTED]"),
        (re.compile(r"sk-ant-[A-Za-z0-9_-]{6,}"), "sk-ant-[REDACTED]"),
        (re.compile(r"\bsk-[A-Za-z0-9]{12,}\b"), "sk-[REDACTED]"),
        (re.compile(r"(x-access-token:)[^@\s]+"), r"\1[REDACTED]"),
        (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]+", re.IGNORECASE), r"\1[REDACTED]"),
        (
            re.compile(r"((?:token|password|secret|api[_-]?key)\s*[=:]\s*[\"']?)([^\s\"']+)", re.IGNORECASE),
            r"\1[REDACTED]",
        ),
    )

    def redact(self, text: str) -> str:
        result = text or ""
        for pattern, replacement in self.PATTERNS:
            result = pattern.sub(replacement, result)
        return result

    def redact_lines(self, lines: Iterable[str]) -> list[str]:
        return [self.redact(line) for line in lines]
