"""Use-case orchestration for explicit settings sync/remove and read-only diagnosis."""

from __future__ import annotations

from settings.model import (
    SettingsDiagnosis,
    SettingsDocument,
    SettingsRuleSet,
    SyncSummary,
)
from settings.repository import SettingsStore


class SyncSettings:
    """Orchestrates load -> domain merge/remove -> atomic persist via SettingsStore."""

    def __init__(self, store: SettingsStore, rules: SettingsRuleSet) -> None:
        self.store = store
        self.rules = rules

    def sync(self) -> SyncSummary:
        raw = self.store.read()
        document = SettingsDocument({} if raw is None else raw, self.rules)
        summary = document.sync()
        if summary.changed:
            self.store.write(document.to_mapping())
        return summary

    def remove(self) -> SyncSummary:
        raw = self.store.read()
        if raw is None:
            return SyncSummary()
        document = SettingsDocument(raw, self.rules)
        summary = document.remove()
        if summary.changed:
            self.store.write(document.to_mapping())
        return summary


class DiagnoseSettings:
    """Read-only diagnosis use case: never calls SettingsStore.write."""

    def __init__(self, store: SettingsStore, rules: SettingsRuleSet) -> None:
        self.store = store
        self.rules = rules

    def execute(self) -> SettingsDiagnosis:
        raw = self.store.read()
        if raw is None:
            return SettingsDiagnosis.not_found()
        return SettingsDocument(raw, self.rules).diagnose()
