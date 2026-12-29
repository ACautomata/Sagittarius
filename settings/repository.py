"""Narrow ports owned by the settings business module."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol


class SettingsStore(Protocol):
    """Persistence port for the user-level settings.json file.

    Implementations raise SettingsError (from settings.model) on read, decode,
    validation, or atomic write failures without mutating the target file.
    """

    def settings_path(self) -> Path: ...

    def read(self) -> dict[str, Any] | None: ...

    def write(self, settings: Mapping[str, Any]) -> None: ...
