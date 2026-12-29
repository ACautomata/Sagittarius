"""Loads Sagittarius bundled TOML rule assets."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pythonlint.model import PythonRulesConfig

BUNDLED_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "python-rules.toml"


class PythonRulesLoader:
    def load(self, path: Path | None = None) -> PythonRulesConfig:
        target = BUNDLED_CONFIG_PATH if path is None else path
        if not target.is_file():
            raise FileNotFoundError(f"python rules configuration is missing: {target}")
        with target.open("rb") as handle:
            parsed = tomllib.load(handle)
        checks = parsed.get("checks", {})
        if not isinstance(checks, dict):
            raise ValueError(f"[checks] section must be a table in {target}")
        return PythonRulesConfig.from_mapping(checks)
