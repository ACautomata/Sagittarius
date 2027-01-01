from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from settings.model import (
    DEFAULTS_MARKER,
    SettingsDiagnosis,
    SettingsDocument,
    SettingsError,
    SettingsRuleSet,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
RETIRED_WORKTREE_RULE = 'Worktree Isolation: spawn an implementer (Agent tool; implementer/feature/refactoring/bug-fix/perf roles or task names) without native isolation="worktree". Implementers run only in native isolated git worktree; mergers may use integration worktree; read-only Explore/plan/research/code-review need none.'
FILE_WRITE_ROOTS_RULE = "File Write Roots: file write/edit/create/delete/move (Write, Edit, MultiEdit, NotebookEdit; shell >, >>, tee, cp, mv, rm, mkdir, touch, sed -i, dd) outside git repo and metadata, session project (CLAUDE_PROJECT_DIR), linked worktrees from git worktree list, or system temp (/tmp, /private/tmp, /var/tmp, TMPDIR). Reads/listings allowed anywhere."


class SettingsRuleSetTest(unittest.TestCase):
    def load_rules(self) -> SettingsRuleSet:
        raw = json.loads(
            (PLUGIN_ROOT / "config" / "settings-rules.json").read_text(encoding="utf-8")
        )
        return SettingsRuleSet.from_mapping(raw)

    def test_bundled_rules_have_expected_counts_and_disjoint_whitelist(self) -> None:
        rules = self.load_rules()
        self.assertEqual((7, 1, 13, 20), (
            len(rules.soft_deny),
            len(rules.hard_deny),
            len(rules.permissions_deny),
            len(rules.legacy_soft_deny),
        ))
        current_union = (
            set(rules.soft_deny) | set(rules.hard_deny) | set(rules.permissions_deny)
        )
        self.assertFalse(set(rules.legacy_soft_deny) & current_union)
        self.assertEqual(
            (
                "EnterPlanMode",
                "ExitPlanMode",
                "DesignSync",
                "NotebookEdit",
                "RemoteTrigger",
                "ReportFindings",
                "ScheduleWakeup",
                "AskUserQuestion",
                "CronCreate",
                "ExitWorktree",
                "EnterWorktree",
                "CronDelete",
                "CronList",
            ),
            rules.permissions_deny,
        )

    def test_soft_deny_wording_matches_language_neutral_and_python_contracts(self) -> None:
        rules = self.load_rules()
        by_title = {item.split(":", 1)[0]: item for item in rules.soft_deny}
        expected_titles = {
            "Depend on Ports",
            "Layout",
            "Class Shape",
            "Model Owns Rules",
            "Task Logic",
            "No Scripts Directory",
            "Explicit Imports",
        }
        self.assertEqual(expected_titles, set(by_title))
        for title in ("Depend on Ports", "Layout", "Class Shape", "Model Owns Rules", "Task Logic"):
            self.assertNotIn("Python", by_title[title])
            self.assertNotIn("python-rules.toml", by_title[title])
            self.assertNotIn(".toml", by_title[title])
        self.assertIn("external host interface", by_title["Class Shape"])
        self.assertIn("Makefile", by_title["Task Logic"])
        self.assertIn("make", by_title["Task Logic"])
        self.assertIn("CMake", by_title["Task Logic"])
        self.assertIn("cmake", by_title["Task Logic"])
        scripts = by_title["No Scripts Directory"]
        self.assertIn("scripts/", scripts)
        for token in ("build", "test", "lint", "migration", "release"):
            self.assertIn(token, scripts)
        self.assertIn("Makefile", scripts)
        self.assertIn("make", scripts)
        self.assertIn("CMake", scripts)
        self.assertIn("cmake", scripts)
        self.assertIn("CTest", scripts)
        explicit = by_title["Explicit Imports"]
        self.assertIn("Python", explicit)
        self.assertIn("importlib.util.find_spec", explicit)
        self.assertIn("sys.modules", explicit)

    def test_hard_deny_only_file_write_roots_and_retired_rule_appended_to_legacy(self) -> None:
        rules = self.load_rules()
        self.assertEqual((FILE_WRITE_ROOTS_RULE,), rules.hard_deny)
        self.assertEqual(RETIRED_WORKTREE_RULE, rules.legacy_soft_deny[-1])
        self.assertEqual(19, len(rules.legacy_soft_deny[:-1]))
        for current in (rules.soft_deny, rules.hard_deny, rules.permissions_deny):
            self.assertNotIn(RETIRED_WORKTREE_RULE, current)

    def test_hard_and_legacy_count_and_overlap_validation(self) -> None:
        rules = self.load_rules()
        with self.assertRaises(SettingsError):
            SettingsRuleSet(
                soft_deny=rules.soft_deny,
                hard_deny=(*rules.hard_deny, "extra-hard-rule"),
                permissions_deny=rules.permissions_deny,
                legacy_soft_deny=rules.legacy_soft_deny,
            )
        for bad_legacy in (
            rules.legacy_soft_deny[:19],
            (*rules.legacy_soft_deny, "extra-legacy-rule"),
            (rules.legacy_soft_deny[1], *rules.legacy_soft_deny[1:]),
        ):
            with self.subTest(size=len(bad_legacy)), self.assertRaises(SettingsError):
                SettingsRuleSet(
                    soft_deny=rules.soft_deny,
                    hard_deny=rules.hard_deny,
                    permissions_deny=rules.permissions_deny,
                    legacy_soft_deny=bad_legacy,
                )
        with self.assertRaises(SettingsError):
            SettingsRuleSet(
                soft_deny=rules.soft_deny,
                hard_deny=rules.hard_deny,
                permissions_deny=rules.permissions_deny,
                legacy_soft_deny=(*rules.legacy_soft_deny[:-1], FILE_WRITE_ROOTS_RULE),
            )
        with self.assertRaises(SettingsError):
            SettingsRuleSet(
                soft_deny=rules.soft_deny,
                hard_deny=(rules.hard_deny[0], rules.hard_deny[0]),
                permissions_deny=rules.permissions_deny,
                legacy_soft_deny=rules.legacy_soft_deny,
            )

    def test_overlapping_whitelist_and_new_rule_is_rejected(self) -> None:
        rules = self.load_rules()
        with self.assertRaises(SettingsError):
            SettingsRuleSet(
                soft_deny=rules.soft_deny,
                hard_deny=rules.hard_deny,
                permissions_deny=rules.permissions_deny,
                legacy_soft_deny=(rules.soft_deny[0], *rules.legacy_soft_deny[1:]),
            )

    def test_wrong_counts_or_duplicate_entries_rejected(self) -> None:
        rules = self.load_rules()
        with self.assertRaises(SettingsError):
            SettingsRuleSet(
                soft_deny=rules.soft_deny[:6],
                hard_deny=rules.hard_deny,
                permissions_deny=rules.permissions_deny,
                legacy_soft_deny=rules.legacy_soft_deny,
            )
        with self.assertRaises(SettingsError):
            SettingsRuleSet(
                soft_deny=(rules.soft_deny[0], *rules.soft_deny[:6]),
                hard_deny=rules.hard_deny,
                permissions_deny=rules.permissions_deny,
                legacy_soft_deny=rules.legacy_soft_deny,
            )


class SettingsSyncModelTest(unittest.TestCase):
    def load_rules(self) -> SettingsRuleSet:
        raw = json.loads(
            (PLUGIN_ROOT / "config" / "settings-rules.json").read_text(encoding="utf-8")
        )
        return SettingsRuleSet.from_mapping(raw)

    def test_fresh_document_creates_defaults_and_all_plugin_rules(self) -> None:
        rules = self.load_rules()
        doc = SettingsDocument({}, rules)
        summary = doc.sync()
        self.assertTrue(summary.changed)
        data = doc.to_mapping()
        self.assertEqual([DEFAULTS_MARKER, *rules.soft_deny], data["autoMode"]["soft_deny"])
        self.assertEqual([DEFAULTS_MARKER, *rules.hard_deny], data["autoMode"]["hard_deny"])
        self.assertEqual(list(rules.permissions_deny), data["permissions"]["deny"])
        self.assertNotIn(DEFAULTS_MARKER, data["permissions"]["deny"])

    def test_defaults_marker_position_preserved_and_replacement_respected(self) -> None:
        rules = self.load_rules()
        middle_defaults = {
            "autoMode": {"soft_deny": ["user-a", DEFAULTS_MARKER, "user-b"]},
            "permissions": {"deny": ["Bash(rm:*)"]},
        }
        doc = SettingsDocument(middle_defaults, rules)
        doc.sync()
        soft = doc.to_mapping()["autoMode"]["soft_deny"]
        self.assertEqual(DEFAULTS_MARKER, soft[1])
        self.assertEqual("user-a", soft[0])
        self.assertEqual("user-b", soft[2])
        self.assertEqual(list(rules.soft_deny), soft[3:])
        hard = doc.to_mapping()["autoMode"]["hard_deny"]
        self.assertEqual(DEFAULTS_MARKER, hard[0])
        deny = doc.to_mapping()["permissions"]["deny"]
        self.assertEqual("Bash(rm:*)", deny[0])
        self.assertNotIn(DEFAULTS_MARKER, deny)

        no_defaults = {
            "autoMode": {"soft_deny": ["custom-only"]},
            "permissions": {"deny": []},
        }
        doc2 = SettingsDocument(no_defaults, rules)
        doc2.sync()
        soft2 = doc2.to_mapping()["autoMode"]["soft_deny"]
        self.assertEqual("custom-only", soft2[0])
        self.assertNotIn(DEFAULTS_MARKER, soft2)
        self.assertEqual(list(rules.soft_deny), soft2[1:])
        self.assertNotIn(DEFAULTS_MARKER, doc2.to_mapping()["permissions"]["deny"])

    def test_legacy_cleaned_from_soft_and_hard_arrays_with_exact_occurrence_sum(self) -> None:
        rules = self.load_rules()
        placements = (
            ("hard-only", 1, 0),
            ("soft-only", 0, 1),
            ("both-with-soft-duplicates", 1, 2),
        )
        for label, hard_copies, soft_copies in placements:
            for legacy in rules.legacy_soft_deny:
                with self.subTest(case=label, legacy=legacy[:24]):
                    source = {
                        "autoMode": {
                            "soft_deny": ["user-soft", *([legacy] * soft_copies)],
                            "hard_deny": [DEFAULTS_MARKER, "user-hard", *([legacy] * hard_copies)],
                        }
                    }
                    snapshot = copy.deepcopy(source)
                    doc = SettingsDocument(source, rules)
                    summary = doc.sync()
                    out = doc.to_mapping()
                    soft = out["autoMode"]["soft_deny"]
                    hard = out["autoMode"]["hard_deny"]
                    self.assertNotIn(legacy, soft)
                    self.assertNotIn(legacy, hard)
                    self.assertEqual(hard_copies + soft_copies, summary.legacy_removed)
                    self.assertEqual(0, summary.removed)
                    self.assertTrue(summary.changed)
                    for rule in rules.soft_deny:
                        self.assertEqual(1, soft.count(rule))
                    for rule in rules.hard_deny:
                        self.assertEqual(1, hard.count(rule))
                    self.assertEqual(list(rules.permissions_deny), out["permissions"]["deny"])
                    self.assertEqual("user-soft", soft[0])
                    self.assertEqual(DEFAULTS_MARKER, hard[0])
                    self.assertEqual("user-hard", hard[1])
                    self.assertEqual(snapshot, source)
                    self.assertFalse(
                        SettingsDocument(out, rules).sync().changed
                    )

    def test_hard_deny_exact_match_near_strings_and_defaults_semantics(self) -> None:
        rules = self.load_rules()
        legacy = rules.legacy_soft_deny[0]
        near_variants = [
            f"{legacy} extra-word",
            f"{legacy}.",
            legacy.lower(),
            f"prefix {legacy}",
        ]
        explicit_hard = ["custom-hard-a", *near_variants, "custom-hard-b"]
        doc = SettingsDocument(
            {"autoMode": {"soft_deny": ["custom-soft"], "hard_deny": list(explicit_hard)}},
            rules,
        )
        doc.sync()
        out = doc.to_mapping()
        hard = out["autoMode"]["hard_deny"]
        self.assertEqual(explicit_hard, hard[: len(explicit_hard)])
        self.assertEqual(list(rules.hard_deny), hard[len(explicit_hard):])
        self.assertNotIn(DEFAULTS_MARKER, hard)
        soft = out["autoMode"]["soft_deny"]
        self.assertEqual(["custom-soft", *rules.soft_deny], soft)

        middle = SettingsDocument(
            {
                "autoMode": {
                    "soft_deny": ["a", DEFAULTS_MARKER],
                    "hard_deny": ["x", DEFAULTS_MARKER, legacy, "y"],
                }
            },
            rules,
        )
        middle.sync()
        middle_hard = middle.to_mapping()["autoMode"]["hard_deny"]
        self.assertEqual(["x", DEFAULTS_MARKER, "y", *rules.hard_deny], middle_hard)


class SettingsRemoveAndCleanupModelTest(unittest.TestCase):
    def load_rules(self) -> SettingsRuleSet:
        raw = json.loads(
            (PLUGIN_ROOT / "config" / "settings-rules.json").read_text(encoding="utf-8")
        )
        return SettingsRuleSet.from_mapping(raw)

    def test_retired_worktree_rule_migration_matrix_and_exact_counts(self) -> None:
        rules = self.load_rules()
        cases = (
            ("hard-only", [RETIRED_WORKTREE_RULE], [], 1),
            ("soft-only", [], [RETIRED_WORKTREE_RULE], 1),
            ("both-soft-duplicated", [RETIRED_WORKTREE_RULE], [RETIRED_WORKTREE_RULE] * 2, 3),
            ("both-hard-duplicated", [RETIRED_WORKTREE_RULE] * 3, [RETIRED_WORKTREE_RULE], 4),
        )
        for label, hard_seed, soft_seed, expected_removed in cases:
            with self.subTest(case=label):
                source = {
                    "autoMode": {
                        "soft_deny": ["custom-soft", *soft_seed],
                        "hard_deny": ["custom-hard", *hard_seed],
                    }
                }
                doc = SettingsDocument(source, rules)
                summary = doc.sync()
                out = doc.to_mapping()
                soft = out["autoMode"]["soft_deny"]
                hard = out["autoMode"]["hard_deny"]
                self.assertNotIn(RETIRED_WORKTREE_RULE, soft)
                self.assertNotIn(RETIRED_WORKTREE_RULE, hard)
                self.assertEqual(expected_removed, summary.legacy_removed)
                self.assertEqual(1, hard.count(FILE_WRITE_ROOTS_RULE))
                self.assertEqual(list(rules.hard_deny), hard[-len(rules.hard_deny):])
                self.assertEqual(list(rules.soft_deny), soft[-len(rules.soft_deny):])
                self.assertEqual(list(rules.permissions_deny), out["permissions"]["deny"])
                self.assertTrue(summary.changed)
                self.assertEqual(0, summary.removed)

    def test_retired_worktree_rule_near_variants_and_hard_defaults_preserved(self) -> None:
        rules = self.load_rules()
        near_variants = [
            f"{RETIRED_WORKTREE_RULE} extra-word",
            f"{RETIRED_WORKTREE_RULE}.",
            RETIRED_WORKTREE_RULE.lower(),
            RETIRED_WORKTREE_RULE.upper(),
        ]
        hard_seed = ["custom-a", RETIRED_WORKTREE_RULE, *near_variants, "custom-b"]
        doc = SettingsDocument(
            {
                "autoMode": {
                    "hard_deny": list(hard_seed),
                    "soft_deny": [f"{RETIRED_WORKTREE_RULE} extra-word", RETIRED_WORKTREE_RULE],
                }
            },
            rules,
        )
        doc.sync()
        out = doc.to_mapping()
        hard = out["autoMode"]["hard_deny"]
        self.assertEqual(["custom-a", *near_variants, "custom-b"], hard[: len(hard) - 1])
        self.assertEqual([FILE_WRITE_ROOTS_RULE], hard[len(hard) - 1:])
        self.assertNotIn(DEFAULTS_MARKER, hard)
        soft = out["autoMode"]["soft_deny"]
        self.assertEqual(f"{RETIRED_WORKTREE_RULE} extra-word", soft[0])
        self.assertNotIn(RETIRED_WORKTREE_RULE, soft)
        self.assertNotIn(DEFAULTS_MARKER, soft)

        fresh = SettingsDocument({"autoMode": {"hard_deny": [DEFAULTS_MARKER, RETIRED_WORKTREE_RULE]}}, rules)
        fresh.sync()
        self.assertEqual([DEFAULTS_MARKER, FILE_WRITE_ROOTS_RULE], fresh.to_mapping()["autoMode"]["hard_deny"])
        missing_lists = SettingsDocument({}, rules)
        missing_lists.sync()
        self.assertEqual([DEFAULTS_MARKER, FILE_WRITE_ROOTS_RULE], missing_lists.to_mapping()["autoMode"]["hard_deny"])

    def test_diagnose_retired_rule_moved_between_arrays_still_not_synced(self) -> None:
        rules = self.load_rules()
        base = SettingsDocument({}, rules)
        base.sync()
        moved = copy.deepcopy(base.to_mapping())
        moved["autoMode"]["soft_deny"].append(RETIRED_WORKTREE_RULE)
        diag = SettingsDocument(moved, rules).diagnose()
        self.assertEqual(1, diag.soft_stale)
        self.assertEqual(0, diag.hard_stale)
        self.assertFalse(diag.fully_synced)
        text = "\n".join(diag.format_lines(Path("/tmp/moved/settings.json")))
        self.assertIn("autoMode.soft_deny: 存在 1 条待清理旧条目", text)
        self.assertIn("/sagittarius:sync", text)
        self.assertNotIn("autoMode.soft_deny: 已全部同步", text)

    def test_superseded_depend_on_ports_and_class_shape_wording_is_cleaned(self) -> None:
        rules = self.load_rules()
        superseded = {
            prefix: next(
                rule
                for rule in rules.legacy_soft_deny
                if rule.startswith(prefix) and rule not in rules.soft_deny
            )
            for prefix in ("Depend on Ports:", "Class Shape:")
        }
        previous_soft = [
            superseded.get(rule.split(":", 1)[0] + ":", rule) for rule in rules.soft_deny
        ]
        self.assertNotEqual(previous_soft, list(rules.soft_deny))
        custom = "My custom rule: never remove me."
        data = {
            "autoMode": {
                "soft_deny": [DEFAULTS_MARKER, *previous_soft, custom],
                "hard_deny": [DEFAULTS_MARKER, *rules.hard_deny],
            },
            "permissions": {"deny": list(rules.permissions_deny)},
        }

        before = SettingsDocument(data, rules).diagnose()
        self.assertEqual(2, before.soft_stale)
        self.assertFalse(before.fully_synced)

        doc = SettingsDocument(data, rules)
        summary = doc.sync()
        out = doc.to_mapping()
        soft = out["autoMode"]["soft_deny"]
        self.assertEqual(2, summary.legacy_removed)
        self.assertEqual(
            sorted(rules.soft_deny), sorted(rule for rule in soft if rule in rules.soft_deny)
        )
        self.assertEqual(7, sum(1 for rule in soft if rule in rules.soft_deny))
        for stale in superseded.values():
            self.assertNotIn(stale, soft)
        self.assertIn(custom, soft)
        self.assertTrue(SettingsDocument(out, rules).diagnose().fully_synced)

        cleaned_doc = SettingsDocument(out, rules)
        cleaned_doc.remove()
        cleaned = cleaned_doc.to_mapping()
        self.assertEqual([DEFAULTS_MARKER, custom], cleaned["autoMode"]["soft_deny"])
        self.assertEqual([DEFAULTS_MARKER], cleaned["autoMode"]["hard_deny"])
        self.assertEqual([], cleaned["permissions"]["deny"])

    def test_legacy_whitelist_removed_exactly_keeping_pstack_custom_and_prefix_near_match(self) -> None:
        pstack = (
            "Subagent Without Assigned Model: Spawning a subagent (Agent tool or pstack team worker) "
            "without an explicit model argument when its role has a concrete model assigned."
        )
        rules = self.load_rules()
        prefix_near = f"{rules.soft_deny[0]} extra-user-suffix"
        existing_soft = [
            DEFAULTS_MARKER,
            *rules.legacy_soft_deny,
            pstack,
            "My custom rule: never remove me.",
            prefix_near,
            rules.soft_deny[2],
        ]
        data = {
            "env": {"SECRET_TOKEN": "should-not-leak"},
            "autoMode": {
                "soft_deny": existing_soft,
                "hard_deny": ["user-hard", rules.hard_deny[0]],
                "environment": {"org": "example"},
                "allow": ["custom allow"],
            },
            "permissions": {"deny": ["CustomTool"], "allow": ["Read"]},
            "statusLine": {"type": "command", "command": "starship"},
        }
        doc = SettingsDocument(data, rules)
        summary = doc.sync()
        out = doc.to_mapping()
        soft = out["autoMode"]["soft_deny"]
        for legacy in rules.legacy_soft_deny:
            self.assertNotIn(legacy, soft)
        self.assertEqual(20, summary.legacy_removed)
        self.assertIn(pstack, soft)
        self.assertIn("My custom rule: never remove me.", soft)
        self.assertIn(prefix_near, soft)
        self.assertEqual(DEFAULTS_MARKER, soft[0])
        for rule in rules.soft_deny:
            self.assertEqual(1, soft.count(rule))
        for tool in rules.permissions_deny:
            self.assertEqual(1, out["permissions"]["deny"].count(tool))
        self.assertEqual("CustomTool", out["permissions"]["deny"][0])
        self.assertEqual({"type": "command", "command": "starship"}, out["statusLine"])
        self.assertEqual({"SECRET_TOKEN": "should-not-leak"}, out["env"])
        self.assertEqual({"org": "example"}, out["autoMode"]["environment"])
        self.assertEqual(["custom allow"], out["autoMode"]["allow"])
        self.assertEqual(["Read"], out["permissions"]["allow"])
        self.assertNotIn("SECRET_TOKEN", repr(summary))

        # Original input dict untouched (deep copy semantics)
        self.assertEqual(len(rules.legacy_soft_deny) + 5, len(data["autoMode"]["soft_deny"]))

        # Second sync is a no-op and diagnose reports fully synced
        second = SettingsDocument(out, rules)
        second_summary = second.sync()
        self.assertFalse(second_summary.changed)
        self.assertEqual(out, second.to_mapping())
        self.assertTrue(second.diagnose().fully_synced)

    def test_remove_strips_only_plugin_rules_and_is_idempotent(self) -> None:
        rules = self.load_rules()
        doc = SettingsDocument(
            {
                "autoMode": {"soft_deny": ["user-soft", DEFAULTS_MARKER]},
                "permissions": {"allow": ["Bash(ls:*)"]},
            },
            rules,
        )
        doc.sync()
        synced = doc.to_mapping()
        sync_only = SettingsDocument(synced, rules)
        summary = sync_only.remove()
        self.assertTrue(summary.changed)
        removed = sync_only.to_mapping()
        self.assertEqual(["user-soft", DEFAULTS_MARKER], removed["autoMode"]["soft_deny"])
        self.assertEqual([DEFAULTS_MARKER], removed["autoMode"]["hard_deny"])
        self.assertEqual([], removed["permissions"]["deny"])
        self.assertEqual(["Bash(ls:*)"], removed["permissions"]["allow"])

        again = SettingsDocument(removed, rules)
        self.assertFalse(again.remove().changed)
        self.assertEqual(removed, again.to_mapping())

    def test_remove_does_not_create_absent_sections_or_arrays(self) -> None:
        rules = self.load_rules()
        doc = SettingsDocument({"env": {"A": "B"}, "permissions": {"allow": ["Read"]}}, rules)
        summary = doc.remove()
        self.assertFalse(summary.changed)
        self.assertEqual({"env": {"A": "B"}, "permissions": {"allow": ["Read"]}}, doc.to_mapping())

        partial = SettingsDocument(
            {
                "autoMode": {"allow": ["custom-auto-allow"]},
                "permissions": {"allow": ["Read"]},
            },
            rules,
        )
        partial_summary = partial.remove()
        self.assertFalse(partial_summary.changed)
        self.assertEqual(0, partial_summary.removed)
        self.assertEqual(
            {
                "autoMode": {"allow": ["custom-auto-allow"]},
                "permissions": {"allow": ["Read"]},
            },
            partial.to_mapping(),
        )

    def test_remove_directly_on_legacy_old_settings_cleans_both_arrays_and_counts_occurrences(self) -> None:
        rules = self.load_rules()
        legacy_a, legacy_b, legacy_c = rules.legacy_soft_deny[:3]
        near_hard = f"{legacy_c} user-modified-suffix"
        soft_seed = [
            DEFAULTS_MARKER,
            *rules.soft_deny,
            legacy_a,
            legacy_a,
            legacy_b,
            "custom-soft",
        ]
        hard_seed = [
            legacy_c,
            legacy_a,
            *rules.hard_deny,
            "custom-hard",
            near_hard,
            DEFAULTS_MARKER,
        ]
        perm_seed = [rules.permissions_deny[0], "CustomTool", rules.permissions_deny[1]]
        source = {
            "env": {"API_TOKEN": "REMOVE_SECRET_VALUE"},
            "autoMode": {"soft_deny": list(soft_seed), "hard_deny": list(hard_seed), "allow": ["ok"]},
            "permissions": {"deny": list(perm_seed), "allow": ["Read"]},
        }
        expected_soft = [DEFAULTS_MARKER, "custom-soft"]
        expected_hard = ["custom-hard", near_hard, DEFAULTS_MARKER]
        expected_perm = ["CustomTool"]
        expected_removed = (
            (len(soft_seed) - len(expected_soft))
            + (len(hard_seed) - len(expected_hard))
            + (len(perm_seed) - len(expected_perm))
        )

        doc = SettingsDocument(source, rules)
        summary = doc.remove()
        out = doc.to_mapping()
        self.assertTrue(summary.changed)
        self.assertEqual(expected_removed, summary.removed)
        self.assertEqual(0, summary.legacy_removed)
        self.assertEqual(0, summary.soft_added)
        self.assertEqual(0, summary.hard_added)
        self.assertEqual(0, summary.permissions_added)
        self.assertEqual(expected_soft, out["autoMode"]["soft_deny"])
        self.assertEqual(expected_hard, out["autoMode"]["hard_deny"])
        self.assertEqual(expected_perm, out["permissions"]["deny"])
        self.assertEqual({"API_TOKEN": "REMOVE_SECRET_VALUE"}, out["env"])
        self.assertEqual(["ok"], out["autoMode"]["allow"])
        self.assertEqual(["Read"], out["permissions"]["allow"])
        self.assertNotIn("REMOVE_SECRET_VALUE", repr(summary))
        # Input dict untouched
        self.assertEqual(soft_seed, source["autoMode"]["soft_deny"])
        self.assertEqual(hard_seed, source["autoMode"]["hard_deny"])

        again_doc = SettingsDocument(out, rules)
        again = again_doc.remove()
        self.assertFalse(again.changed)
        self.assertEqual(0, again.removed)
        self.assertEqual(0, again.legacy_removed)
        self.assertEqual(out, again_doc.to_mapping())

    def test_diagnose_counts_missing_and_stale_and_formats_guidance(self) -> None:
        rules = self.load_rules()
        partial_soft = [rules.soft_deny[0], *rules.legacy_soft_deny[:3]]
        doc = SettingsDocument(
            {"autoMode": {"soft_deny": partial_soft, "hard_deny": list(rules.hard_deny)}},
            rules,
        )
        diag = doc.diagnose()
        self.assertTrue(diag.exists)
        self.assertFalse(diag.fully_synced)
        self.assertEqual(6, diag.soft_missing)
        self.assertEqual(3, diag.soft_stale)
        self.assertEqual(0, diag.hard_missing)
        self.assertEqual(0, diag.hard_stale)
        self.assertEqual(13, diag.permissions_missing)
        lines = diag.format_lines(Path("/tmp/example/settings.json"))
        text = "\n".join(lines)
        self.assertIn("缺少 6 条 / 存在 3 条待清理旧条目", text)
        self.assertIn("autoMode.hard_deny: 已全部同步", text)
        self.assertIn("permissions.deny: 缺少 13 条", text)
        self.assertIn("/sagittarius:sync", text)
        self.assertNotIn("$defaults", text)

        missing_lines = SettingsDiagnosis.not_found().format_lines(Path("/tmp/none/settings.json"))
        self.assertIn("未找到用户 settings", "\n".join(missing_lines))
        self.assertIn("/sagittarius:sync", "\n".join(missing_lines))

    def test_hard_stale_diagnosis_format_lines_and_fully_synced_contract(self) -> None:
        rules = self.load_rules()
        base = SettingsDocument({}, rules)
        base.sync()
        synced = base.to_mapping()
        synced["env"] = {"SECRET_TOKEN": "DIAG_SECRET_SENTINEL"}

        not_found = SettingsDiagnosis.not_found()
        self.assertEqual(0, not_found.hard_stale)
        self.assertFalse(not_found.fully_synced)

        cases = (
            # label, soft_legacy_count, hard_legacy_entries, drop_hard_current
            ("hard-only-stale", 0, [rules.legacy_soft_deny[0], rules.legacy_soft_deny[1]], False),
            ("soft-only-stale", 2, [], False),
            ("both-stale", 1, [rules.legacy_soft_deny[0], rules.legacy_soft_deny[0]], False),
            ("hard-missing-plus-hard-stale", 0, [rules.legacy_soft_deny[2]], True),
        )
        for label, soft_legacy_count, hard_legacy_entries, drop_hard_current in cases:
            with self.subTest(case=label):
                data = copy.deepcopy(synced)
                data["autoMode"]["soft_deny"].extend(rules.legacy_soft_deny[:soft_legacy_count])
                data["autoMode"]["hard_deny"].extend(hard_legacy_entries)
                if drop_hard_current:
                    data["autoMode"]["hard_deny"].remove(rules.hard_deny[0])

                doc = SettingsDocument(data, rules)
                diag = doc.diagnose()
                self.assertFalse(diag.fully_synced)
                self.assertEqual(soft_legacy_count, diag.soft_stale)
                expected_hard_stale = len(set(hard_legacy_entries))
                self.assertEqual(expected_hard_stale, diag.hard_stale)
                hard_missing = 1 if drop_hard_current else 0
                self.assertEqual(hard_missing, diag.hard_missing)
                self.assertEqual(0, diag.soft_missing)
                self.assertEqual(0, diag.permissions_missing)

                lines = diag.format_lines(Path("/tmp/diag/settings.json"))
                text = "\n".join(lines)
                hard_line = next(line for line in lines if line.startswith("autoMode.hard_deny:"))
                if hard_missing == 0 and expected_hard_stale == 0:
                    self.assertEqual("autoMode.hard_deny: 已全部同步", hard_line)
                else:
                    expected_parts = []
                    if hard_missing:
                        expected_parts.append(f"缺少 {hard_missing} 条")
                    if expected_hard_stale:
                        expected_parts.append(f"存在 {expected_hard_stale} 条待清理旧条目")
                    self.assertEqual(
                        f"autoMode.hard_deny: {' / '.join(expected_parts)}", hard_line
                    )
                self.assertIn("/sagittarius:sync", text)
                if soft_legacy_count:
                    self.assertNotIn("autoMode.soft_deny: 已全部同步", text)
                else:
                    self.assertIn("autoMode.soft_deny: 已全部同步", text)
                for legacy in rules.legacy_soft_deny:
                    self.assertNotIn(legacy, text)
                self.assertNotIn("DIAG_SECRET_SENTINEL", text)

                doc.sync()
                after = doc.diagnose()
                self.assertTrue(after.fully_synced)
                self.assertEqual(0, after.hard_stale)
                after_text = "\n".join(after.format_lines(Path("/tmp/diag/settings.json")))
                for key in ("autoMode.soft_deny", "autoMode.hard_deny", "permissions.deny"):
                    self.assertIn(f"{key}: 已全部同步", after_text)


class SettingsValidationModelTest(unittest.TestCase):
    def load_rules(self) -> SettingsRuleSet:
        raw = json.loads(
            (PLUGIN_ROOT / "config" / "settings-rules.json").read_text(encoding="utf-8")
        )
        return SettingsRuleSet.from_mapping(raw)

    def test_remove_directly_on_unsynced_old_settings_removes_retired_worktree_rule(self) -> None:
        rules = self.load_rules()
        for retired_side in ("hard", "soft"):
            with self.subTest(side=retired_side):
                soft = [DEFAULTS_MARKER, "keep-soft"]
                hard = [DEFAULTS_MARKER, "keep-hard"]
                soft.extend(rules.soft_deny[:2])
                hard.extend(rules.hard_deny)
                if retired_side == "hard":
                    hard.extend([RETIRED_WORKTREE_RULE, RETIRED_WORKTREE_RULE])
                else:
                    soft.extend([RETIRED_WORKTREE_RULE, RETIRED_WORKTREE_RULE])
                source = {
                    "env": {"SECRET_TOKEN": "REMOVE_RETIRED_SECRET"},
                    "autoMode": {"soft_deny": soft, "hard_deny": hard},
                    "permissions": {"deny": list(rules.permissions_deny)},
                }
                doc = SettingsDocument(source, rules)
                summary = doc.remove()
                out = doc.to_mapping()
                self.assertTrue(summary.changed)
                self.assertEqual(0, summary.legacy_removed)
                self.assertEqual(2 + 1 + len(rules.permissions_deny) + 2, summary.removed)
                self.assertEqual([DEFAULTS_MARKER, "keep-soft"], out["autoMode"]["soft_deny"])
                self.assertEqual([DEFAULTS_MARKER, "keep-hard"], out["autoMode"]["hard_deny"])
                self.assertEqual([], out["permissions"]["deny"])
                self.assertEqual({"SECRET_TOKEN": "REMOVE_RETIRED_SECRET"}, out["env"])
                self.assertNotIn("REMOVE_RETIRED_SECRET", repr(summary))
                self.assertFalse(SettingsDocument(out, rules).remove().changed)

    def test_invalid_shapes_raise_settings_error(self) -> None:
        rules = self.load_rules()
        bad_inputs = [
            [],
            "not-object",
            None,
            {"autoMode": []},
            {"autoMode": "broken"},
            {"permissions": [1, 2]},
            {"autoMode": {"soft_deny": "oops"}},
            {"autoMode": {"soft_deny": [123]}},
            {"autoMode": {"hard_deny": ["ok", None]}},
            {"permissions": {"deny": {"a": 1}}},
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad), self.assertRaises(SettingsError):
                SettingsDocument(bad, rules)



if __name__ == "__main__":
    unittest.main()
