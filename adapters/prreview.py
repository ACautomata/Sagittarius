"""PostToolUse Bash `gh pr create` auto-registration and asyncRewake hook adapter."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from adapters.process import SubprocessRunner
from adapters.review_cli import SystemClock, TimeSleeper
from adapters.review_github import GhReviewGateway
from adapters.redaction import SecretRedactor
from adapters.review_format import ReviewReportFormatter
from adapters.review_ledger import LedgerMarkerCodec
from adapters.review_git import LocalReviewGit
from adapters.review_readiness import CiReviewAssets
from adapters.review_store import FileLoopStateStore, FileWaitLockStore
from adapters.secret_gate import FileSecretGateStore
from adapters.shell_parse import GhPrCreateParser, ShellCommandParser
from review.model import (
    AutoDetectPolicy,
    AutoRegisterQuery,
    AutoRegisterReport,
    ReconcileQuery,
    ReconcileReport,
    ReviewLifecyclePolicy,
)
from review.repository import Clock, LoopStateStore, Sleeper, WaitLockPort
from review.use_case import (
    AutoRegisterReviewLoop,
    EnsureReviewSubscription,
    ReconcileReviewLoop,
    WaitReviewLoop,
)


class AutoRegisterUseCasePort(Protocol):
    """Interface of the auto-detect registration use case invoked by the hook."""

    def execute(self, query: AutoRegisterQuery) -> AutoRegisterReport: ...

    def pause_for_safety(self, session_id: str) -> None: ...


class ReconcileUseCasePort(Protocol):
    """Interface of the lightweight lifecycle reconcile use case invoked by the hook."""

    def execute(self, query: ReconcileQuery) -> ReconcileReport: ...


@dataclass(frozen=True)
class HookProcessResult:
    """Process-level stdout/stderr payload and strict exit code (0 or 2)."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""


class PrCreateReviewHook:
    """Decodes PostToolUse stdin, applies pure domain filters, and formats 0/2 hook output."""

    def __init__(
        self,
        use_case: AutoRegisterUseCasePort,
        policy: AutoDetectPolicy | None = None,
        shell: ShellCommandParser | None = None,
        redactor: SecretRedactor | None = None,
        reconcile_use_case: ReconcileUseCasePort | None = None,
        formatter: ReviewReportFormatter | None = None,
    ) -> None:
        self.use_case = use_case
        self.policy = policy or AutoDetectPolicy()
        self.shell = shell or ShellCommandParser()
        self.pr_parser = GhPrCreateParser(self.shell)
        self.redactor = redactor or SecretRedactor()
        self.reconcile_use_case = reconcile_use_case
        self.formatter = formatter or ReviewReportFormatter(self.redactor)

    def bash_succeeded(self, tool_response: object) -> bool:
        if not isinstance(tool_response, Mapping):
            return False
        for flag in ("interrupted", "is_error", "isError"):
            if tool_response.get(flag) is True:
                return False
        for key in ("exitCode", "exit_code", "returncode", "code"):
            if key in tool_response and tool_response[key] is not None:
                raw = tool_response[key]
                if isinstance(raw, bool):
                    return False
                if isinstance(raw, int):
                    return raw == 0
                if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
                    return int(raw.strip()) == 0
                return False
        return True

    def run(self, raw_stdin: str) -> HookProcessResult:
        payload = self._decode(raw_stdin)
        if payload is None:
            return HookProcessResult(exit_code=0)
        query = self._extract_query(payload)
        if query is None:
            return self._run_reconcile(payload)
        try:
            report = self.use_case.execute(query)
        except Exception:
            self._best_effort_pause(query.session_id)
            return HookProcessResult(exit_code=0)
        return self._format(report)

    def _run_reconcile(self, payload: dict[str, Any]) -> HookProcessResult:
        if self.reconcile_use_case is None:
            return HookProcessResult(exit_code=0)
        tool_name = payload.get("tool_name")
        if tool_name is not None and tool_name != "Bash":
            return HookProcessResult(exit_code=0)
        if not self.bash_succeeded(payload.get("tool_response")):
            return HookProcessResult(exit_code=0)
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            return HookProcessResult(exit_code=0)
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return HookProcessResult(exit_code=0)
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return HookProcessResult(exit_code=0)
        if "gh pr create" in command:
            return HookProcessResult(exit_code=0)
        raw_cwd = payload.get("cwd")
        base_cwd = (
            Path(raw_cwd).expanduser()
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else Path.cwd()
        )
        tool_use_id = payload.get("tool_use_id")
        reconcile_query = ReconcileQuery(
            start=base_cwd,
            session_id=session_id.strip(),
            tool_use_id=tool_use_id.strip() if isinstance(tool_use_id, str) else "",
            explicit=False,
            enter_wait=True,
        )
        try:
            report = self.reconcile_use_case.execute(reconcile_query)
        except Exception:
            return HookProcessResult(exit_code=0)
        return self._format_reconcile(report)

    def _format_reconcile(self, report: ReconcileReport) -> HookProcessResult:
        if report.exit_code == 2:
            text = self.redactor.redact("\n".join(self.formatter.reconcile_stderr_lines(report))).strip("\n")
            stderr = f"{text}\n" if text else ""
            return HookProcessResult(exit_code=2, stdout="", stderr=stderr)
        notice = self.redactor.redact(self.formatter.reconcile_notice(report, explicit=False)).strip()
        if notice:
            out = {
                "systemMessage": notice,
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": notice,
                },
            }
            return HookProcessResult(
                exit_code=0,
                stdout=json.dumps(out, ensure_ascii=False) + "\n",
                stderr="",
            )
        return HookProcessResult(exit_code=0, stdout="", stderr="")

    def _decode(self, raw_stdin: str) -> dict[str, Any] | None:
        if not raw_stdin or not raw_stdin.strip():
            return None
        try:
            data = json.loads(raw_stdin)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _extract_query(self, payload: dict[str, Any]) -> AutoRegisterQuery | None:
        tool_name = payload.get("tool_name")
        if tool_name is not None and tool_name != "Bash":
            return None
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            return None
        if not self.bash_succeeded(payload.get("tool_response")):
            return None
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return None
        raw_cwd = payload.get("cwd")
        base_cwd = (
            Path(raw_cwd).expanduser().resolve()
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else Path.cwd()
        )
        match = self.pr_parser.parse_invocation_command(command, base_cwd)
        if match is None:
            return None
        response = payload.get("tool_response")
        stdout = ""
        if isinstance(response, dict):
            raw_out = response.get("stdout")
            if isinstance(raw_out, str):
                stdout = raw_out
        pr_url = self.pr_parser.extract_unique_pr_url(stdout)
        if pr_url is None:
            return None
        url_parts = self.pr_parser.parse_pr_url(pr_url)
        if url_parts is None:
            return None
        url_repo, url_number = url_parts
        option_repo_slug = (
            self.pr_parser.normalize_repo_option(match.repo_option)
            if match.repo_option is not None
            else None
        )
        tool_use_id = payload.get("tool_use_id")
        agent_id = payload.get("agent_id")
        return AutoRegisterQuery(
            session_id=session_id.strip(),
            start=Path(match.cwd),
            pr_url=pr_url,
            pr_repo=url_repo,
            pr_number=url_number,
            option_repo_slug=option_repo_slug,
            option_repo_given=match.repo_option is not None,
            agent_id=agent_id.strip() if isinstance(agent_id, str) else "",
            tool_use_id=tool_use_id.strip() if isinstance(tool_use_id, str) else "",
            base_arg=match.base_option,
            fallback_start=base_cwd,
        )

    def _format(self, report: AutoRegisterReport) -> HookProcessResult:
        if report.exit_code == 2:
            lines = self.formatter.wake_lines(report.wake)
            text = self.redactor.redact("\n".join(lines)).strip("\n")
            stderr = f"{text}\n" if text else ""
            return HookProcessResult(exit_code=2, stdout="", stderr=stderr)
        notice = self.redactor.redact(report.notice).strip()
        if notice:
            out = {
                "systemMessage": notice,
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": notice,
                },
            }
            return HookProcessResult(
                exit_code=0,
                stdout=json.dumps(out, ensure_ascii=False) + "\n",
                stderr="",
            )
        return HookProcessResult(exit_code=0, stdout="", stderr="")

    def _best_effort_pause(self, session_id: str) -> None:
        try:
            self.use_case.pause_for_safety(session_id)
        except Exception:
            return


def main(
    argv: list[str] | None = None,
    clock: Clock | None = None,
    sleeper: Sleeper | None = None,
    store: LoopStateStore | None = None,
    locks: WaitLockPort | None = None,
) -> int:
    del argv
    try:
        active_clock: Clock = clock or SystemClock()
        active_sleeper: Sleeper = sleeper or TimeSleeper()
        active_store: LoopStateStore = store if store is not None else FileLoopStateStore.from_environment()
        active_locks: WaitLockPort = locks if locks is not None else FileWaitLockStore.from_environment()
        runner = SubprocessRunner()
        github = GhReviewGateway(runner, cwd=Path.cwd())
        git = LocalReviewGit(runner)
        secret_gate = FileSecretGateStore.from_environment()
        assets = CiReviewAssets()
        auto_rules = AutoDetectPolicy()
        codec = LedgerMarkerCodec()
        subscription = EnsureReviewSubscription(active_store, github, active_clock, active_sleeper)
        auto_waiter = WaitReviewLoop(
            store=active_store,
            github=github,
            git=git,
            clock=active_clock,
            sleeper=active_sleeper,
            locks=active_locks,
            policy=auto_rules.wait_policy,
            codec=codec,
            assets=assets,
        )
        use_case = AutoRegisterReviewLoop(
            store=active_store,
            github=github,
            git=git,
            secret_gate=secret_gate,
            assets=assets,
            clock=active_clock,
            sleeper=active_sleeper,
            subscription=subscription,
            waiter=auto_waiter,
            codec=codec,
            policy=auto_rules,
        )
        lifecycle_rules = ReviewLifecyclePolicy()
        waiter = WaitReviewLoop(
            store=active_store,
            github=github,
            git=git,
            clock=active_clock,
            sleeper=active_sleeper,
            locks=active_locks,
            policy=lifecycle_rules.wait_rules,
            codec=codec,
            assets=assets,
        )
        reconcile_use_case = ReconcileReviewLoop(
            store=active_store,
            github=github,
            git=git,
            secret_gate=secret_gate,
            assets=assets,
            clock=active_clock,
            subscription=EnsureReviewSubscription(active_store, github, active_clock, active_sleeper),
            waiter=waiter,
            codec=codec,
            policy=lifecycle_rules,
        )
        hook = PrCreateReviewHook(use_case, reconcile_use_case=reconcile_use_case)
        result = hook.run(sys.stdin.read())
        if result.stdout:
            sys.stdout.write(result.stdout)
            sys.stdout.flush()
        if result.stderr and result.exit_code == 2:
            sys.stderr.write(result.stderr)
            sys.stderr.flush()
        return 2 if result.exit_code == 2 else 0
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
