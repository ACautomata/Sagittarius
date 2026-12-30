"""Pure domain rules for merging, cleaning, removing, and diagnosing user settings."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULTS_MARKER = "$defaults"
EXPECTED_SOFT_COUNT = 7
EXPECTED_HARD_COUNT = 1
EXPECTED_PERMISSIONS_COUNT = 13
EXPECTED_LEGACY_COUNT = 18


class SettingsError(Exception):
    """Raised when user settings or bundled rule configuration violates invariants."""


@dataclass(frozen=True)
class SettingsRuleSet:
    """Validated, immutable bundle of plugin rules and exact legacy cleanup whitelist.

    ``legacy_soft_deny`` keeps its historical key name but serves as the shared exact
    cleanup whitelist for both ``autoMode.soft_deny`` and ``autoMode.hard_deny``.
    """

    soft_deny: tuple[str, ...]
    hard_deny: tuple[str, ...]
    permissions_deny: tuple[str, ...]
    legacy_soft_deny: tuple[str, ...]

    def __post_init__(self) -> None:
        self._check_group("soft_deny", self.soft_deny, EXPECTED_SOFT_COUNT)
        self._check_group("hard_deny", self.hard_deny, EXPECTED_HARD_COUNT)
        self._check_group("permissions_deny", self.permissions_deny, EXPECTED_PERMISSIONS_COUNT)
        self._check_group("legacy_soft_deny", self.legacy_soft_deny, EXPECTED_LEGACY_COUNT)
        overlap = set(self.legacy_soft_deny) & (
            set(self.soft_deny) | set(self.hard_deny) | set(self.permissions_deny)
        )
        if overlap:
            raise SettingsError("legacy cleanup whitelist overlaps current plugin rules")

    @classmethod
    def from_mapping(cls, data: Any) -> SettingsRuleSet:
        if not isinstance(data, Mapping):
            raise SettingsError("settings rules asset must be a JSON object")
        return cls(
            soft_deny=cls._coerce_list(data, "soft_deny"),
            hard_deny=cls._coerce_list(data, "hard_deny"),
            permissions_deny=cls._coerce_list(data, "permissions_deny"),
            legacy_soft_deny=cls._coerce_list(data, "legacy_soft_deny"),
        )

    @staticmethod
    def _coerce_list(data: Mapping[str, Any], key: str) -> tuple[str, ...]:
        value = data.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise SettingsError(f"rules field {key} must be a list of strings")
        return tuple(value)

    @staticmethod
    def _check_group(label: str, items: tuple[str, ...], expected: int) -> None:
        if len(items) != expected:
            raise SettingsError(f"{label} must contain exactly {expected} rules")
        if len(set(items)) != len(items) or any(not item.strip() for item in items):
            raise SettingsError(f"{label} rules must be non-blank and unique")


@dataclass(frozen=True)
class SyncSummary:
    """Counts of non-sensitive rule changes applied to a settings document."""

    changed: bool = False
    soft_added: int = 0
    hard_added: int = 0
    permissions_added: int = 0
    legacy_removed: int = 0
    removed: int = 0


@dataclass(frozen=True)
class SettingsDiagnosis:
    """Read-only synchronization status of the three managed rule collections."""

    exists: bool
    soft_missing: int
    soft_stale: int
    hard_missing: int
    hard_stale: int
    permissions_missing: int

    @classmethod
    def not_found(cls) -> SettingsDiagnosis:
        return cls(
            exists=False,
            soft_missing=0,
            soft_stale=0,
            hard_missing=0,
            hard_stale=0,
            permissions_missing=0,
        )

    @property
    def fully_synced(self) -> bool:
        return (
            self.exists
            and self.soft_missing == 0
            and self.soft_stale == 0
            and self.hard_missing == 0
            and self.hard_stale == 0
            and self.permissions_missing == 0
        )

    def format_lines(self, path: Path) -> list[str]:
        if not self.exists:
            return [
                f"未找到用户 settings：{path}",
                "建议运行 /sagittarius:sync 同步 Sagittarius 权限规则。",
            ]
        lines = [f"用户 settings：{path}"]
        if self.soft_missing == 0 and self.soft_stale == 0:
            lines.append("autoMode.soft_deny: 已全部同步")
        else:
            parts: list[str] = []
            if self.soft_missing:
                parts.append(f"缺少 {self.soft_missing} 条")
            if self.soft_stale:
                parts.append(f"存在 {self.soft_stale} 条待清理旧条目")
            lines.append(f"autoMode.soft_deny: {' / '.join(parts)}")
        if self.hard_missing == 0 and self.hard_stale == 0:
            lines.append("autoMode.hard_deny: 已全部同步")
        else:
            hard_parts: list[str] = []
            if self.hard_missing:
                hard_parts.append(f"缺少 {self.hard_missing} 条")
            if self.hard_stale:
                hard_parts.append(f"存在 {self.hard_stale} 条待清理旧条目")
            lines.append(f"autoMode.hard_deny: {' / '.join(hard_parts)}")
        if self.permissions_missing == 0:
            lines.append("permissions.deny: 已全部同步")
        else:
            lines.append(f"permissions.deny: 缺少 {self.permissions_missing} 条")
        if not self.fully_synced:
            lines.append("建议运行 /sagittarius:sync 完成同步并清理旧条目。")
        return lines


class SettingsDocument:
    """User settings aggregate owning validation, merge, cleanup, and removal rules."""

    def __init__(self, data: Any, rules: SettingsRuleSet) -> None:
        if not isinstance(data, dict):
            raise SettingsError("settings root must be a JSON object")
        self.rules = rules
        self._original: dict[str, Any] = copy.deepcopy(data)
        self._settings: dict[str, Any] = copy.deepcopy(data)
        self._validate_shape()

    def to_mapping(self) -> dict[str, Any]:
        return copy.deepcopy(self._settings)

    def sync(self) -> SyncSummary:
        auto = self._writable_section("autoMode")
        perm = self._writable_section("permissions")

        soft_existing = auto.get("soft_deny")
        hard_existing = auto.get("hard_deny")
        perm_existing = perm.get("deny")

        soft_list, soft_added, soft_legacy_removed = self._merge_list(
            soft_existing, self.rules.soft_deny, True, self.rules.legacy_soft_deny
        )
        hard_list, hard_added, hard_legacy_removed = self._merge_list(
            hard_existing, self.rules.hard_deny, True, self.rules.legacy_soft_deny
        )
        perm_list, perm_added, _ = self._merge_list(
            perm_existing, self.rules.permissions_deny, False, ()
        )

        auto["soft_deny"] = soft_list
        auto["hard_deny"] = hard_list
        perm["deny"] = perm_list
        self._settings["autoMode"] = auto
        self._settings["permissions"] = perm

        return SyncSummary(
            changed=self._settings != self._original,
            soft_added=soft_added,
            hard_added=hard_added,
            permissions_added=perm_added,
            legacy_removed=soft_legacy_removed + hard_legacy_removed,
            removed=0,
        )

    def remove(self) -> SyncSummary:
        removed = 0
        auto = self._settings.get("autoMode")
        if isinstance(auto, dict):
            updated_auto = dict(auto)
            soft_targets = self.rules.soft_deny + self.rules.legacy_soft_deny
            hard_targets = self.rules.hard_deny + self.rules.legacy_soft_deny
            removed += self._strip_existing(updated_auto, "soft_deny", soft_targets)
            removed += self._strip_existing(updated_auto, "hard_deny", hard_targets)
            self._settings["autoMode"] = updated_auto
        perm = self._settings.get("permissions")
        if isinstance(perm, dict):
            updated_perm = dict(perm)
            removed += self._strip_existing(updated_perm, "deny", self.rules.permissions_deny)
            self._settings["permissions"] = updated_perm
        return SyncSummary(
            changed=self._settings != self._original,
            soft_added=0,
            hard_added=0,
            permissions_added=0,
            legacy_removed=0,
            removed=removed,
        )

    @staticmethod
    def _strip_existing(section: dict[str, Any], key: str, targets: tuple[str, ...]) -> int:
        if key not in section:
            return 0
        target_set = frozenset(targets)
        old: list[str] = section[key]
        kept = [item for item in old if item not in target_set]
        section[key] = kept
        return len(old) - len(kept)

    def diagnose(self) -> SettingsDiagnosis:
        auto = self._settings.get("autoMode")
        auto_dict = auto if isinstance(auto, dict) else {}
        perm = self._settings.get("permissions")
        perm_dict = perm if isinstance(perm, dict) else {}
        soft = auto_dict.get("soft_deny")
        hard = auto_dict.get("hard_deny")
        deny = perm_dict.get("deny")
        soft_set = set(soft) if isinstance(soft, list) else set()
        hard_set = set(hard) if isinstance(hard, list) else set()
        deny_set = set(deny) if isinstance(deny, list) else set()
        return SettingsDiagnosis(
            exists=True,
            soft_missing=sum(1 for rule in self.rules.soft_deny if rule not in soft_set),
            soft_stale=sum(1 for rule in self.rules.legacy_soft_deny if rule in soft_set),
            hard_missing=sum(1 for rule in self.rules.hard_deny if rule not in hard_set),
            hard_stale=sum(1 for rule in self.rules.legacy_soft_deny if rule in hard_set),
            permissions_missing=sum(
                1 for tool in self.rules.permissions_deny if tool not in deny_set
            ),
        )

    def _validate_shape(self) -> None:
        for key in ("autoMode", "permissions"):
            if key in self._settings and not isinstance(self._settings[key], dict):
                raise SettingsError(f"{key} must be a JSON object")
        auto = self._settings.get("autoMode")
        if isinstance(auto, dict):
            self._validate_list(auto, "soft_deny", "autoMode.soft_deny")
            self._validate_list(auto, "hard_deny", "autoMode.hard_deny")
        perm = self._settings.get("permissions")
        if isinstance(perm, dict):
            self._validate_list(perm, "deny", "permissions.deny")

    @staticmethod
    def _validate_list(section: dict[str, Any], key: str, label: str) -> None:
        if key not in section:
            return
        value = section[key]
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise SettingsError(f"{label} must be a list of strings")

    def _writable_section(self, key: str) -> dict[str, Any]:
        existing = self._settings.get(key)
        return dict(existing) if isinstance(existing, dict) else {}

    @staticmethod
    def _merge_list(
        existing: Any,
        additions: tuple[str, ...],
        with_defaults: bool,
        legacy: tuple[str, ...],
    ) -> tuple[list[str], int, int]:
        legacy_set = frozenset(legacy)
        if existing is None:
            kept: list[str] = [DEFAULTS_MARKER] if with_defaults else []
            stale_removed = 0
        else:
            kept = [item for item in existing if item not in legacy_set]
            stale_removed = len(existing) - len(kept)
        added = 0
        for rule in additions:
            if rule not in kept:
                kept.append(rule)
                added += 1
        return kept, added, stale_removed
