"""Protocol ports owned by the inner review-loop business package.

Implemented by outer adapters in `adapters/` and injected at the composition root.
Inner `review` code never imports concrete adapters, sibling inner packages, or
third-party dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from review.model import (
    CheckItem,
    CommandExecutionRecord,
    IssueComment,
    LocalReadiness,
    LoopStoreSnapshot,
    ReviewAssetInfo,
    ReviewIdentity,
    ReviewLedger,
    ReviewLoop,
    ReviewPr,
    ReviewThread,
    SubscriptionOutcome,
    VerificationInputs,
    VerificationOutcomeKind,
    VerificationPlan,
    VerificationProcessResult,
    WaitQuery,
    WaitReport,
)


@runtime_checkable
class LoopStateStore(Protocol):
    """Atomic cursor state storage isolated in the plugin data directory."""

    def snapshot(self) -> LoopStoreSnapshot: ...

    def save_loop(self, loop: ReviewLoop) -> None: ...

    def save_batch(self, loops: Sequence[ReviewLoop]) -> None: ...

    def release_session_slot(self, session_id: str) -> None: ...


class Clock(Protocol):
    """Wall/monotonic time source injected so tests advance time without sleeping."""

    def now(self) -> float: ...


class Sleeper(Protocol):
    """Sleep port injected for bounded wait loops (never called by read-only status)."""

    def sleep(self, seconds: float) -> None: ...


class WaitLockPort(Protocol):
    """Non-blocking per-(session_id, PR) single-flight lock port for bounded waiters."""

    def acquire(self, key: str) -> bool: ...

    def release(self, key: str) -> None: ...


class ReviewGitHubPort(Protocol):
    """GitHub review/PR gateway; status only calls read methods, attach/stop use explicit writes."""

    def review_identity(self, repo: str) -> ReviewIdentity: ...

    def pull_request(self, repo: str, target: str) -> ReviewPr: ...

    def issue_comments(self, repo: str, pr_number: int) -> list[IssueComment]: ...

    def pr_checks(self, repo: str, pr_number: int) -> list[CheckItem]: ...

    def review_threads(self, repo: str, pr_number: int) -> list[ReviewThread]: ...

    def file_text(self, repo: str, ref: str, rel_path: str) -> str | None: ...

    def repo_variable(self, repo: str, name: str) -> str | None: ...

    def default_branch(self, repo: str) -> str: ...

    def check_auth(self) -> ReviewIdentity: ...

    def viewer_permission(self, repo: str, login: str) -> str: ...

    def post_comment(self, repo: str, pr_number: int, body: str) -> None: ...

    def add_label(self, repo: str, pr_number: int, label: str) -> None: ...

    def remove_label(self, repo: str, pr_number: int, label: str) -> None: ...


class ReviewGitPort(Protocol):
    """Read-only local git workspace gateway (never mutates refs, index, or working tree)."""

    def top_level(self, start: Path) -> Path | None: ...

    def current_branch(self, root: Path) -> str | None: ...

    def head_sha(self, root: Path) -> str | None: ...

    def dirty_entries(self, root: Path) -> list[str]: ...

    def dirty_paths(self, root: Path) -> tuple[str, ...]: ...

    def is_dir(self, path: Path) -> bool: ...

    def remote_urls(self, root: Path) -> list[str]: ...

    def branch_remote(self, root: Path, branch: str) -> str | None: ...

    def branch_merge_ref(self, root: Path, branch: str) -> str | None: ...

    def remote_tracking_sha(self, root: Path, remote_branch: str) -> str | None: ...


class LocalReadinessPort(Protocol):
    """Local Git Flow readiness and AI review workflow asset probe."""

    def inspect_local(self, root: Path) -> LocalReadiness: ...


class SecretGatePort(Protocol):
    """Per-repo local secret-missing disable marker query."""

    def is_secret_disabled(self, repo: str) -> bool: ...


class ReviewAssetPort(Protocol):
    """Supplies injected Action ref and default model snapshot (mirror-switch seam)."""

    def info(self) -> ReviewAssetInfo: ...

    def action_pin_from_workflow(self, workflow_text: str | None, action_repo: str) -> str | None: ...


class VerificationFilePort(Protocol):
    """Read-only reader of existing native verification declaration files in target repo."""

    def read_text(self, root: Path, rel_path: str) -> str | None: ...


class VerificationProcessPort(Protocol):
    """Executes native verification argv arrays (never shell strings) with non-interactive env."""

    def run(
        self,
        argv: Sequence[str],
        cwd: Path,
        extra_env: Mapping[str, str],
        timeout_seconds: float,
    ) -> VerificationProcessResult: ...


class LedgerDecoderPort(Protocol):
    """Decodes Action-authored sticky Ledger markers from GitHub comments."""

    def select_sticky_comment(
        self, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> IssueComment | None: ...

    def decode_from_comments(
        self, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> ReviewLedger | None: ...


class VerificationDeclarationParserPort(Protocol):
    """Parses native declaration text formats into domain verification facts."""

    def build_inputs(
        self,
        makefile: str | None = None,
        package_json: str | None = None,
        pyproject: str | None = None,
        present_files: Sequence[str] = (),
        changed_paths: Sequence[str] = (),
    ) -> VerificationInputs: ...


class VerificationRunnerPort(Protocol):
    """Runs native verification planning and bounded execution orchestration."""

    def plan(self, root: Path, changed_paths: Sequence[str]) -> VerificationPlan: ...

    def execute(
        self, root: Path, plan: VerificationPlan
    ) -> tuple[tuple[CommandExecutionRecord, ...], VerificationOutcomeKind]: ...


class SubscriptionServicePort(Protocol):
    """Shared review subscription entry point injected across review use cases."""

    def execute(self, loop: ReviewLoop, viewer_role: str) -> SubscriptionOutcome: ...


class ReviewPublishGitPort(Protocol):
    """Git workspace gateway for controlled publish (read checks + explicit stage/commit/push only)."""

    def top_level(self, start: Path) -> Path | None: ...

    def is_dir(self, path: Path) -> bool: ...

    def current_branch(self, root: Path) -> str | None: ...

    def head_sha(self, root: Path) -> str | None: ...

    def branch_remote(self, root: Path, branch: str) -> str | None: ...

    def branch_merge_ref(self, root: Path, branch: str) -> str | None: ...

    def remote_tracking_sha(self, root: Path, remote_branch: str) -> str | None: ...

    def remote_urls(self, root: Path) -> list[str]: ...

    def staged_files(self, root: Path) -> tuple[str, ...]: ...

    def has_staged_changes(self, root: Path) -> bool: ...

    def paths_clean(self, root: Path, files: Sequence[str]) -> bool: ...

    def path_allowed(self, root: Path, rel_path: str) -> bool: ...

    def stage_files(self, root: Path, files: Sequence[str]) -> None: ...

    def commit(self, root: Path, message: str) -> str: ...

    def push(self, root: Path, remote: str, refspec: str) -> None: ...


class PublishGatePort(Protocol):
    """Commit message, PreToolUse/AST commit gate, and push refspec gate port."""

    def message_violations(self, root: Path, message: str) -> tuple[str, ...]: ...

    def commit_gate_violations(self, root: Path, message: str) -> tuple[str, ...]: ...

    def push_gate_violations(self, root: Path, refspec: str) -> tuple[str, ...]: ...


class BoundedWaitPort(Protocol):
    """Shared bounded review wait use-case entry point reused after a successful push."""

    def execute(self, query: WaitQuery) -> WaitReport: ...

    def acquire_wait_lock(self, key: str) -> bool: ...

    def release_wait_lock(self, key: str) -> None: ...
