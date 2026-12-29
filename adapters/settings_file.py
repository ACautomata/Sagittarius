"""Atomic filesystem adapter for user-level settings.json (symlink and mode safe)."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from settings.model import SettingsError
from settings.repository import SettingsStore


class UserSettingsFileStore(SettingsStore):
    """Reads and atomically writes only $CLAUDE_CONFIG_DIR/settings.json (or ~/.claude)."""

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        base_dir: Path | None = None,
    ) -> None:
        if base_dir is not None:
            self.base_dir = base_dir
            return
        env = os.environ if environ is None else environ
        raw_config = env.get("CLAUDE_CONFIG_DIR")
        if raw_config and raw_config.strip():
            self.base_dir = Path(raw_config).expanduser()
            return
        raw_home = env.get("HOME")
        home = Path(raw_home).expanduser() if raw_home and raw_home.strip() else Path.home()
        self.base_dir = home / ".claude"

    def settings_path(self) -> Path:
        return self.base_dir / "settings.json"

    def read(self) -> dict[str, Any] | None:
        path = self.settings_path()
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SettingsError(f"cannot read user settings {path}: {exc.strerror or 'I/O error'}") from exc
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SettingsError(f"user settings {path} is not valid UTF-8") from exc
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SettingsError(
                f"user settings {path} has invalid JSON at line {exc.lineno} column {exc.colno}"
            ) from exc
        if not isinstance(parsed, dict):
            raise SettingsError(f"user settings {path} root must be a JSON object")
        return parsed

    def write(self, settings: Mapping[str, Any]) -> None:
        path = self.settings_path()
        try:
            payload = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise SettingsError(
                f"refusing to write unencodable settings to {path} ({type(exc).__name__})"
            ) from exc

        target = Path(os.path.realpath(path))
        temp_path: Path | None = None
        try:
            mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
            )
            temp_path = Path(temp_name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, mode)
            os.replace(temp_path, target)
        except OSError as exc:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            raise SettingsError(
                f"could not atomically write {target}: {exc.strerror or 'I/O error'}"
            ) from exc
