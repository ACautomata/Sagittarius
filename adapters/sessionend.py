"""SessionEnd hook adapter: one-time local session-closed cleanup and cost transparency."""

from __future__ import annotations

import json
import sys
from typing import Any, Protocol

from review.model import SessionEndQuery, SessionEndReport
from adapters.redaction import SecretRedactor
from adapters.review_format import ReviewReportFormatter
from review.repository import Clock, LoopStateStore
from review.use_case import EndSessionReviewLoops

from adapters.review_cli import SystemClock
from adapters.review_store import FileLoopStateStore


class SessionEndUseCasePort(Protocol):
    """Use-case boundary invoked by the SessionEnd command hook."""

    def execute(self, query: SessionEndQuery) -> SessionEndReport: ...


class SessionEndHook:
    """Decodes SessionEnd stdin JSON and renders a single systemMessage JSON object."""

    def __init__(
        self,
        use_case: SessionEndUseCasePort,
        redactor: SecretRedactor | None = None,
        formatter: ReviewReportFormatter | None = None,
    ) -> None:
        self.use_case = use_case
        self.redactor = redactor or SecretRedactor()
        self.formatter = formatter or ReviewReportFormatter(self.redactor)

    def run(self, raw_stdin: str) -> str:
        payload = self._decode(raw_stdin)
        if payload is None:
            return ""
        raw_session = payload.get("session_id")
        if not isinstance(raw_session, str) or not raw_session.strip():
            return ""
        raw_reason = payload.get("reason")
        reason = raw_reason if isinstance(raw_reason, str) else ""
        report = self.use_case.execute(
            SessionEndQuery(session_id=raw_session.strip(), reason=reason)
        )
        notice = self.redactor.redact(self.formatter.session_end_notice(report)).strip()
        if report.exit_code != 0 or not notice:
            return ""
        return json.dumps({"systemMessage": notice}, ensure_ascii=False) + "\n"

    @staticmethod
    def _decode(raw_stdin: str) -> dict[str, Any] | None:
        if not raw_stdin or not raw_stdin.strip():
            return None
        try:
            data = json.loads(raw_stdin)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None


def main(
    argv: list[str] | None = None,
    clock: Clock | None = None,
    store: LoopStateStore | None = None,
) -> int:
    del argv
    try:
        active_clock = clock if clock is not None else SystemClock()
        active_store = store if store is not None else FileLoopStateStore.from_environment()
        hook = SessionEndHook(EndSessionReviewLoops(active_store, active_clock))
        output = hook.run(sys.stdin.read())
        if output:
            sys.stdout.write(output)
            sys.stdout.flush()
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
