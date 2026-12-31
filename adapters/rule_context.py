"""Rule context injection orchestration and bundled rule asset ports (outer adapter layer)."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol

RULES_ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets" / "rules"
INJECTION_STATE_FILENAME = "python-injection.json"
INJECTION_LOCK_FILENAME = "python-injection.lock"
DEFAULT_MAIN_AGENT_ID = "main"

GITFLOW_GUARD_TEXT = """## Git Flow Core Guards (Sagittarius)
- Protected branches `main` and `develop`: never commit directly or push directly to them. Work on topic branches and merge through PRs.
- Allowed branch prefixes `feature/`, `release/`, `hotfix/`, `support/` (max length 72):
  - `feature/<kebab-case>` from `develop` into `develop` (prefer `feature/issue-<N>-<slug>`).
  - `release/<major>.<minor>.<patch>` from `develop` into `main`.
  - `hotfix/<major>.<minor>.<patch>` from `main` into `main`.
  - `support/<major>.x` from `main`.
- Commits follow Conventional Commits: types `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`; optional lowercase scope; header <= 100 chars with no trailing period.
- Pull requests: link an issue in the body (`Closes #N`, `Fixes #N`, or `Resolves #N`); squash-merge `feature`, `release`, and `hotfix` PRs. Never delete short-lived remote branches manually (`git push --delete`, a delete refspec such as `git push origin :<branch>`, or `--delete-branch`); issue lifecycle automation reclaims them after merge or close. After merge, local refs may be cleaned up with `git branch -D <branch>`; never delete local `main`/`develop`.
- Isolated worktrees: local `worktree-*` or `worktree/*` branches may commit locally (never `main`/`develop`). Push to a compliant remote branch via `git push origin HEAD:refs/heads/feature/issue-<N>-<slug>` and open the PR from that remote branch."""


class RuleAssetSource(Protocol):
    """Port providing bundled read-only rule texts."""

    def architecture(self) -> str: ...

    def python_rules(self) -> str: ...


class SessionContextResult(Protocol):
    """Structured result exposing composed context text."""

    @property
    def context(self) -> str: ...


class SessionContextInjector(Protocol):
    """Narrow port for SessionStart rule injection orchestration."""

    def run(self, extra_sections: Iterable[str] = ()) -> SessionContextResult: ...


class PythonContextInjector(Protocol):
    """Narrow port for PostToolUse python.md injection evaluation."""

    def evaluate_payload(self, payload: Mapping[str, Any]) -> str | None: ...


class HookContextCodec(Protocol):
    """Narrow codec port for hook payload decoding and context payload encoding."""

    def decode(self, raw: str) -> dict[str, Any] | None: ...

    def context_payload(self, event_name: str, context: str) -> str: ...


class BundledRuleAssets:
    """Reads rule markdown bundled under the plugin's own assets/rules directory."""

    def __init__(self, assets_dir: Path | None = None) -> None:
        self.assets_dir = assets_dir if assets_dir is not None else RULES_ASSETS_DIR

    def architecture(self) -> str:
        return (self.assets_dir / "architecture.md").read_text(encoding="utf-8")

    def python_rules(self) -> str:
        return (self.assets_dir / "python.md").read_text(encoding="utf-8")


class SessionStartResult:
    """Ordered context sections produced by a SessionStart run; extensible by later guidance."""

    def __init__(self, sections: Iterable[str]) -> None:
        self.sections: tuple[str, ...] = tuple(part.strip() for part in sections if part and part.strip())

    @property
    def context(self) -> str:
        return "\n\n".join(self.sections)

    def with_section(self, section: str) -> SessionStartResult:
        return SessionStartResult((*self.sections, section))


class SessionStartInjection:
    """Composes cross-language architecture rules and Git Flow guards for SessionStart."""

    def __init__(self, assets: RuleAssetSource, guard_text: str = GITFLOW_GUARD_TEXT) -> None:
        self.assets = assets
        self.guard_text = guard_text

    def run(self, extra_sections: Iterable[str] = ()) -> SessionStartResult:
        try:
            architecture = self.assets.architecture()
        except OSError:
            return SessionStartResult(())
        return SessionStartResult((architecture, self.guard_text, *tuple(extra_sections)))


class InjectionLedger(Protocol):
    """Port atomically recording whether (session_id, agent_id) already received rules."""

    def mark_once(self, session_id: str, agent_id: str) -> bool: ...


class FileInjectionLedger:
    """Process-safe ledger stored under CLAUDE_PLUGIN_DATA with flock and atomic replace."""

    def __init__(self, data_dir: Path | None) -> None:
        self.data_dir = data_dir

    def mark_once(self, session_id: str, agent_id: str) -> bool:
        if self.data_dir is None:
            return True
        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.data_dir / INJECTION_LOCK_FILENAME
        with open(lock_path, "a", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                return self.mark_once_locked(session_id, agent_id)
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def mark_once_locked(self, session_id: str, agent_id: str) -> bool:
        sessions = self.read_sessions()
        agents = list(sessions.get(session_id, []))
        if agent_id in agents:
            return False
        agents.append(agent_id)
        sessions[session_id] = sorted(set(agents))
        self.write_sessions(sessions)
        return True

    def read_sessions(self) -> dict[str, list[str]]:
        try:
            raw = (self.data_dir / INJECTION_STATE_FILENAME).read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            return {}
        return {
            key: [item for item in value if isinstance(item, str)]
            for key, value in sessions.items()
            if isinstance(key, str) and isinstance(value, list)
        }

    def write_sessions(self, sessions: dict[str, list[str]]) -> None:
        assert self.data_dir is not None
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.data_dir), prefix="python-injection-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "sessions": sessions}, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.data_dir / INJECTION_STATE_FILENAME)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise


class PythonRuleInjection:
    """Decides when to inject python.md once per (session_id, agent_id) on .py touches."""

    def __init__(self, assets: RuleAssetSource, ledger: InjectionLedger) -> None:
        self.assets = assets
        self.ledger = ledger

    def evaluate(
        self, session_id: str, agent_id: str | None, target_path: str, cwd: Path
    ) -> str | None:
        if not target_path or not target_path.strip():
            return None
        raw_path = Path(target_path.strip()).expanduser()
        resolved = raw_path if raw_path.is_absolute() else cwd / raw_path
        if resolved.suffix != ".py":
            return None
        normalized_agent = (
            agent_id.strip()
            if isinstance(agent_id, str) and agent_id.strip()
            else DEFAULT_MAIN_AGENT_ID
        )
        normalized_session = session_id if isinstance(session_id, str) else ""
        try:
            first = self.ledger.mark_once(normalized_session, normalized_agent)
        except OSError:
            first = True
        if not first:
            return None
        try:
            text = self.assets.python_rules()
        except OSError:
            return None
        return text if text and text.strip() else None

    def evaluate_payload(self, payload: Mapping[str, Any]) -> str | None:
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None
        target = tool_input.get("file_path")
        if not isinstance(target, str) or not target.strip():
            target = tool_input.get("path")
        if not isinstance(target, str):
            return None
        raw_cwd = payload.get("cwd")
        cwd = (
            Path(raw_cwd).expanduser()
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else Path.cwd()
        )
        raw_session = payload.get("session_id")
        session_id = raw_session if isinstance(raw_session, str) else ""
        raw_agent = payload.get("agent_id")
        agent_id = raw_agent if isinstance(raw_agent, str) else None
        return self.evaluate(session_id, agent_id, target, cwd)


class RuleContextCodec:
    """Decodes hook stdin JSON and encodes additionalContext payloads."""

    def decode(self, raw: str) -> dict[str, Any] | None:
        if not raw.strip():
            return None
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def context_payload(self, event_name: str, context: str) -> str:
        payload = {
            "additionalContext": context,
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": context,
            },
        }
        return json.dumps(payload, ensure_ascii=False) + "\n"
