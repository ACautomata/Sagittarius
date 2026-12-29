"""Outer narrow port and gh CLI adapter for read-only PR head/base lookup (P2/P5)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Protocol


class PrLookupError(Exception):
    """Raised when gh cannot provide a target PR's head/base refs within the deadline."""


class PrLookup(Protocol):
    """Narrow read-only port resolving a PR target's headRefName and baseRefName."""

    def pull_request_refs(self, target: str, repo: str | None) -> tuple[str, str]: ...


class GhPrLookup:
    """Queries `gh pr view` in list form with a short timeout and never leaks stderr tokens."""

    def __init__(
        self,
        env: dict[str, str] | None = None,
        timeout: float = 10.0,
        cwd: Path | None = None,
    ) -> None:
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.cwd = cwd

    def pull_request_refs(self, target: str, repo: str | None) -> tuple[str, str]:
        if not target or target.startswith("-"):
            raise PrLookupError("invalid PR target for gh pr view")
        argv = ["gh", "pr", "view", target, "--json", "headRefName,baseRefName"]
        if repo and not repo.startswith("-"):
            argv.extend(["--repo", repo])
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                timeout=self.timeout,
                check=False,
                env=self.env,
                cwd=str(self.cwd) if self.cwd is not None else None,
            )
        except subprocess.TimeoutExpired as exc:
            raise PrLookupError(f"gh pr view timed out after {self.timeout} seconds") from exc
        except OSError as exc:
            raise PrLookupError("gh executable is not available on PATH") from exc
        if completed.returncode != 0:
            raise PrLookupError(f"gh pr view exited with code {completed.returncode}")
        try:
            payload = json.loads(completed.stdout.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise PrLookupError("gh pr view returned non-JSON output") from exc
        if not isinstance(payload, dict):
            raise PrLookupError("gh pr view returned a non-object JSON payload")
        head = payload.get("headRefName")
        base = payload.get("baseRefName")
        if not isinstance(head, str) or not head.strip():
            raise PrLookupError("gh pr view response missing non-empty headRefName")
        if not isinstance(base, str) or not base.strip():
            raise PrLookupError("gh pr view response missing non-empty baseRefName")
        return head.strip(), base.strip()
