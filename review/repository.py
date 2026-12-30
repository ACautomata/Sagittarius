"""Protocol ports owned by the inner review-loop business package.

Implemented by outer adapters in `adapters/` and injected at the composition root.
Inner `review` code never imports concrete adapters, sibling inner packages, or
third-party dependencies.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from review.model import (
    CheckItem,
    IssueComment,
    LocalReadiness,
    LoopStoreSnapshot,
    ReviewAssetInfo,
    ReviewIdentity,
    ReviewLoop,
    ReviewPr,
    ReviewThread,
)


@runtime_checkable
class LoopStateStore(Protocol):
    """Atomic cursor state storage isolated in the plugin data directory."""

    def snapshot(self) -> LoopStoreSnapshot: ...

    def save_loop(self, loop: ReviewLoop) -> None: ...

    def release_session_slot(self, session_id: str) -> None: ...


class Clock(Protocol):
    """Wall/monotonic time source injected so tests advance time without sleeping."""

    def now(self) -> float: ...


class Sleeper(Protocol):
    """Sleep port injected for bounded wait loops (never called by read-only status)."""

    def sleep(self, seconds: float) -> None: ...


class ReviewGitHubPort(Protocol):
    """Read-only GitHub review/PR gateway owned by the inner review domain."""

    def review_identity(self, repo: str) -> ReviewIdentity: ...

    def pull_request(self, repo: str, target: str) -> ReviewPr: ...

    def issue_comments(self, repo: str, pr_number: int) -> list[IssueComment]: ...

    def pr_checks(self, repo: str, pr_number: int) -> list[CheckItem]: ...

    def review_threads(self, repo: str, pr_number: int) -> list[ReviewThread]: ...

    def file_text(self, repo: str, ref: str, rel_path: str) -> str | None: ...

    def repo_variable(self, repo: str, name: str) -> str | None: ...

    def default_branch(self, repo: str) -> str: ...


class ReviewGitPort(Protocol):
    """Read-only local git workspace gateway."""

    def top_level(self, start: Path) -> Path | None: ...

    def current_branch(self, root: Path) -> str | None: ...

    def head_sha(self, root: Path) -> str | None: ...

    def dirty_entries(self, root: Path) -> list[str]: ...

    def remote_urls(self, root: Path) -> list[str]: ...


class LocalReadinessPort(Protocol):
    """Local Git Flow readiness and AI review workflow asset probe."""

    def inspect_local(self, root: Path) -> LocalReadiness: ...


class SecretGatePort(Protocol):
    """Per-repo local secret-missing disable marker query."""

    def is_secret_disabled(self, repo: str) -> bool: ...


class ReviewAssetPort(Protocol):
    """Supplies injected Action ref and default model snapshot (mirror-switch seam)."""

    def info(self) -> ReviewAssetInfo: ...
