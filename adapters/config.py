"""Loads Sagittarius bundled TOML rule assets."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from gitflow.model import GitFlowConfig, GitFlowConfigParser
from pythonlint.model import PythonRulesConfig
from settings.model import SettingsError, SettingsRuleSet

BUNDLED_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "python-rules.toml"
BUNDLED_GITFLOW_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "gitflow.toml"
BUNDLED_SETTINGS_RULES_PATH = Path(__file__).resolve().parents[1] / "config" / "settings-rules.json"


class SettingsRulesLoader:
    """Loads only the plugin-bundled settings rule asset (never target repo configs)."""

    def load(self, path: Path | None = None) -> SettingsRuleSet:
        target = BUNDLED_SETTINGS_RULES_PATH if path is None else path
        if not target.is_file():
            raise SettingsError(f"bundled settings rules asset is missing: {target}")
        try:
            parsed = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SettingsError(f"cannot parse bundled settings rules asset: {type(exc).__name__}") from exc
        return SettingsRuleSet.from_mapping(parsed)


class GitFlowConfigLoader:
    """Loads only the plugin-bundled Git Flow rule configuration."""

    def load(self) -> GitFlowConfig:
        target = BUNDLED_GITFLOW_CONFIG_PATH
        if not target.is_file():
            raise FileNotFoundError(f"bundled gitflow configuration is missing: {target}")
        with target.open("rb") as handle:
            parsed = tomllib.load(handle)
        return GitFlowConfigParser().parse(parsed)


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
