"""File adapter persisting per-repo AI review secret-disable markers under CLAUDE_PLUGIN_DATA."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from bootstrap.model import SECRET_MISSING_REASON, BootstrapPortError

SECRET_GATE_STATE_FILENAME = "ai-review-secret-gate.json"
SECRET_GATE_LOCK_FILENAME = "ai-review-secret-gate.lock"


class FileSecretGateStore:
    """Atomic, flock-protected per-repo secret disable marker store (inner code depends on Protocol)."""

    def __init__(self, data_dir: Path | None) -> None:
        self.data_dir = data_dir

    @classmethod
    def from_environment(cls) -> FileSecretGateStore:
        raw = os.environ.get("CLAUDE_PLUGIN_DATA")
        data_dir = Path(raw).expanduser() if raw and raw.strip() else None
        return cls(data_dir)

    def set_secret_disabled(self, repo: str, disabled: bool) -> None:
        if self.data_dir is None:
            return
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            lock_path = self.data_dir / SECRET_GATE_LOCK_FILENAME
            with open(lock_path, "a", encoding="utf-8") as lock_handle:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                try:
                    entries = self._read_entries()
                    if disabled:
                        entries[repo] = {"reason": SECRET_MISSING_REASON}
                    else:
                        entries.pop(repo, None)
                    self._write_entries(entries)
                finally:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            raise BootstrapPortError("persist ai review secret gate marker", str(exc)) from exc

    def is_secret_disabled(self, repo: str) -> bool:
        if self.data_dir is None:
            return False
        try:
            return repo in self._read_entries()
        except OSError:
            return False

    def disable_reason(self, repo: str) -> str | None:
        """Read-only lookup of disable reason (e.g. secret-missing); never writes files."""
        if self.data_dir is None:
            return None
        try:
            entry = self._read_entries().get(repo)
        except OSError:
            return None
        if not isinstance(entry, dict):
            return None
        reason = entry.get("reason")
        return str(reason) if reason else SECRET_MISSING_REASON

    def _read_entries(self) -> dict[str, Any]:
        if self.data_dir is None:
            return {}
        try:
            raw = (self.data_dir / SECRET_GATE_STATE_FILENAME).read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        entries = parsed.get("disabled")
        if not isinstance(entries, dict):
            return {}
        return {str(key): value for key, value in entries.items() if isinstance(value, dict)}

    def _write_entries(self, entries: dict[str, Any]) -> None:
        if self.data_dir is None:
            return
        state_path = self.data_dir / SECRET_GATE_STATE_FILENAME
        fd, tmp_name = tempfile.mkstemp(dir=str(self.data_dir), prefix="ai-review-gate-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "disabled": entries}, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, state_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
