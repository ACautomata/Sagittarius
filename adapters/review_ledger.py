"""Outer codec for sticky Review Ledger marker text/base64/JSON framing.

Inner `LedgerCodec` owns domain schema validation and last-marker selection over
decoded `DecodedLedgerMarker` facts; this adapter owns regex/base64/JSON parsing.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from review.model import (
    DecodedLedgerMarker,
    IssueComment,
    LedgerCodec,
    ReviewIdentity,
    ReviewLedger,
)


class LedgerMarkerCodec:
    """Implements LedgerDecoderPort by combining marker framing with inner Ledger rules."""

    LEDGER_MARKER_RE = re.compile(r"<!--\s*claude-review-ledger:v1:([^\r\n<>]*?)\s*-->")
    BASE64URL_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}")

    def __init__(self, rules: LedgerCodec | None = None) -> None:
        self.rules = rules or LedgerCodec()

    def select_sticky_comment(
        self, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> IssueComment | None:
        return self.rules.select_sticky_comment(comments, identity)

    def decode_from_comments(
        self, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> ReviewLedger | None:
        sticky = self.select_sticky_comment(comments, identity)
        if sticky is None:
            return None
        ledger = self.decode_body(sticky.body)
        if ledger is None:
            return None
        return replace(ledger, author_login=sticky.author, comment_id=sticky.id, comment_url=sticky.url)

    def decode_body(self, body: str) -> ReviewLedger | None:
        return self.rules.ledger_from_candidates(self.extract_markers(body))

    def extract_markers(self, body: str) -> tuple[DecodedLedgerMarker, ...]:
        markers: list[DecodedLedgerMarker] = []
        for raw in self.LEDGER_MARKER_RE.findall(body or ""):
            token = raw.strip()
            if not self.BASE64URL_TOKEN_RE.fullmatch(token):
                markers.append(DecodedLedgerMarker(token=token, data=None))
                continue
            padded = token + ("=" * (-len(token) % 4))
            try:
                raw_bytes = base64.b64decode(padded, altchars=b"-_", validate=True)
                data: Any = json.loads(raw_bytes.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                data = None
            markers.append(DecodedLedgerMarker(token=token, data=data))
        return tuple(markers)

    def ledger_from_mapping(self, data: Any, token: str) -> ReviewLedger | None:
        return self.rules.ledger_from_mapping(data, token)
