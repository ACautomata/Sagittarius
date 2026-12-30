from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from adapters.config import SettingsRulesLoader
from adapters.settings_file import UserSettingsFileStore
from settings.model import DEFAULTS_MARKER, SettingsError, SettingsRuleSet
from settings.use_case import DiagnoseSettings, SyncSettings


class SettingsStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules: SettingsRuleSet = SettingsRulesLoader().load()

    def make_store(
        self, tmp: str, config_subdir: str = "cfg", with_config_dir: bool = True
    ) -> tuple[UserSettingsFileStore, Path]:
        base = Path(tmp)
        home = base / "home"
        home.mkdir(parents=True, exist_ok=True)
        cfg = base / config_subdir
        env = {"HOME": str(home)}
        if with_config_dir:
            env["CLAUDE_CONFIG_DIR"] = str(cfg)
        store = UserSettingsFileStore(environ=env)
        return store, cfg / "settings.json" if with_config_dir else home / ".claude" / "settings.json"

    def assert_no_leftover_files(self, directory: Path, allowed: set[Path]) -> None:
        actual = set(directory.iterdir()) if directory.exists() else set()
        self.assertTrue(actual <= allowed, f"unexpected files: {actual - allowed}")

    def test_default_path_resolution_config_dir_and_home_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_cfg, expected_cfg = self.make_store(tmp)
            self.assertEqual(expected_cfg, store_cfg.settings_path())
            store_home, expected_home = self.make_store(tmp, with_config_dir=False)
            self.assertEqual(expected_home, store_home.settings_path())
            self.assertEqual(
                Path(tmp) / "home" / ".claude" / "settings.json", expected_home
            )

    def test_atomic_sync_mode_preservation_and_byte_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, path = self.make_store(tmp)
            path.parent.mkdir(parents=True)
            legacy = list(self.rules.legacy_soft_deny[:3])
            initial = {
                "env": {"API_KEY": "fake-secret-value"},
                "statusLine": {"command": "my-status"},
                "pluginConfigs": {"other": {"k": 1}},
                "autoMode": {
                    "environment": {"X": "Y"},
                    "allow": ["a"],
                    "soft_deny": ["mine", DEFAULTS_MARKER, legacy[2]],
                    "hard_deny": [legacy[0], legacy[0], "my-hard", DEFAULTS_MARKER, legacy[1]],
                },
                "permissions": {"allow": ["Read"], "deny": ["CustomDeny"]},
            }
            path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
            os.chmod(path, 0o600)

            use_case = SyncSettings(store, self.rules)
            first = use_case.sync()
            self.assertTrue(first.changed)
            self.assertEqual(4, first.legacy_removed)
            first_bytes = path.read_bytes()
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))

            data = json.loads(first_bytes.decode("utf-8"))
            self.assertEqual(initial["env"], data["env"])
            self.assertEqual(initial["statusLine"], data["statusLine"])
            self.assertEqual(initial["pluginConfigs"], data["pluginConfigs"])
            self.assertEqual({"X": "Y"}, data["autoMode"]["environment"])
            self.assertEqual(["a"], data["autoMode"]["allow"])
            self.assertEqual(["Read"], data["permissions"]["allow"])
            self.assertEqual("mine", data["autoMode"]["soft_deny"][0])
            self.assertEqual(DEFAULTS_MARKER, data["autoMode"]["soft_deny"][1])
            self.assertEqual(["my-hard", DEFAULTS_MARKER, *self.rules.hard_deny], data["autoMode"]["hard_deny"])
            self.assertEqual(
                ["mine", DEFAULTS_MARKER, *self.rules.soft_deny], data["autoMode"]["soft_deny"]
            )

            mtime_before = path.stat().st_mtime_ns
            second = use_case.sync()
            self.assertFalse(second.changed)
            self.assertEqual(0, second.legacy_removed)
            self.assertEqual(first_bytes, path.read_bytes())
            self.assertEqual(mtime_before, path.stat().st_mtime_ns)
            self.assert_no_leftover_files(path.parent, {path})

    def test_new_file_default_mode_is_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, path = self.make_store(tmp)
            SyncSettings(store, self.rules).sync()
            self.assertTrue(path.is_file())
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            self.assertFalse(path.is_symlink())

    def test_symlink_target_updated_link_and_target_mode_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_dir = base / "dotfiles"
            real_dir.mkdir()
            real_file = real_dir / "real_settings.json"
            legacy = self.rules.legacy_soft_deny[:2]
            retired = self.rules.legacy_soft_deny[-1]
            real_file.write_text(
                json.dumps({
                    "theme": "dark",
                    "autoMode": {
                        "soft_deny": ["custom", legacy[0]],
                        "hard_deny": [retired, legacy[1], DEFAULTS_MARKER],
                    },
                }),
                encoding="utf-8",
            )
            os.chmod(real_file, 0o640)

            cfg_dir = base / "cfg"
            cfg_dir.mkdir()
            link = cfg_dir / "settings.json"
            link.symlink_to("../dotfiles/real_settings.json")
            self.assertTrue(link.is_symlink())

            store = UserSettingsFileStore(environ={"CLAUDE_CONFIG_DIR": str(cfg_dir), "HOME": str(base)})
            summary = SyncSettings(store, self.rules).sync()
            self.assertEqual(3, summary.legacy_removed)

            self.assertTrue(link.is_symlink(), "symlink itself must remain a symlink")
            self.assertEqual(os.readlink(link), "../dotfiles/real_settings.json")
            self.assertEqual(0o640, stat.S_IMODE(real_file.stat().st_mode))
            data = json.loads(real_file.read_text(encoding="utf-8"))
            self.assertEqual("dark", data["theme"])
            self.assertEqual("custom", data["autoMode"]["soft_deny"][0])
            self.assertEqual(DEFAULTS_MARKER, data["autoMode"]["hard_deny"][0])
            self.assertNotIn(legacy[0], data["autoMode"]["soft_deny"])
            self.assertNotIn(legacy[1], data["autoMode"]["hard_deny"])
            self.assertNotIn(retired, data["autoMode"]["hard_deny"])
            self.assertEqual(7 + 1, sum(len(data["autoMode"][k]) - 1 for k in ("soft_deny", "hard_deny")))
            self.assert_no_leftover_files(real_dir, {real_file})
            self.assert_no_leftover_files(cfg_dir, {link})

    def test_invalid_inputs_fail_before_write_without_mutating_file_or_leaving_temp(self) -> None:
        surrogate_with_plugin = json.dumps(
            {"env": {"TOKEN": "fake-secret-marker", "BAD": "\ud800"}, "permissions": {"deny": list(self.rules.permissions_deny)}},
            ensure_ascii=True,
        ).encode("utf-8")
        bad_payloads = [
            b"{not json",
            b"[1, 2]",
            b'"string-root"',
            b"null",
            b"\xff\xfe\xfa",
            json.dumps({"autoMode": "not-dict"}).encode(),
            json.dumps({"permissions": [1]}).encode(),
            json.dumps({"autoMode": {"soft_deny": "nope"}}).encode(),
            json.dumps({"autoMode": {"hard_deny": ["ok", 42]}}).encode(),
            json.dumps({"permissions": {"deny": [None]}}).encode(),
            surrogate_with_plugin,
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                store, path = self.make_store(tmp)
                path.parent.mkdir(parents=True)
                path.write_bytes(payload)
                os.chmod(path, 0o600)
                use_case = SyncSettings(store, self.rules)
                for action in (use_case.sync, use_case.remove):
                    with self.assertRaises(SettingsError) as ctx:
                        action()
                    self.assertNotIn("fake-secret-marker", str(ctx.exception))
                self.assertEqual(payload, path.read_bytes())
                self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
                self.assert_no_leftover_files(path.parent, {path})

    def test_remove_on_missing_file_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, path = self.make_store(tmp)
            summary = SyncSettings(store, self.rules).remove()
            self.assertFalse(summary.changed)
            self.assertFalse(path.exists())
            self.assertFalse(path.parent.exists())

    def test_remove_directly_cleans_dual_array_legacy_and_preserves_mode_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, path = self.make_store(tmp)
            path.parent.mkdir(parents=True)
            legacy = list(self.rules.legacy_soft_deny[:4])
            seed = {
                "env": {"TOKEN": "STORE_REMOVE_SECRET"},
                "autoMode": {
                    "soft_deny": [DEFAULTS_MARKER, legacy[0], legacy[1], "keep-soft"],
                    "hard_deny": [legacy[0], legacy[2], legacy[2], *self.rules.hard_deny],
                },
            }
            path.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
            os.chmod(path, 0o640)

            use_case = SyncSettings(store, self.rules)
            first = use_case.remove()
            # soft: 2 legacy; hard: 3 legacy occurrences + 1 current hard = 4 -> 6 total
            self.assertEqual(6, first.removed)
            self.assertEqual(0, first.legacy_removed)
            self.assertTrue(first.changed)
            self.assertEqual(0o640, stat.S_IMODE(path.stat().st_mode))
            out = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([DEFAULTS_MARKER, "keep-soft"], out["autoMode"]["soft_deny"])
            self.assertEqual([], out["autoMode"]["hard_deny"])
            self.assertEqual({"TOKEN": "STORE_REMOVE_SECRET"}, out["env"])

            mtime_before = path.stat().st_mtime_ns
            bytes_before = path.read_bytes()
            second = use_case.remove()
            self.assertFalse(second.changed)
            self.assertEqual(0, second.removed)
            self.assertEqual(bytes_before, path.read_bytes())
            self.assertEqual(mtime_before, path.stat().st_mtime_ns)
            self.assert_no_leftover_files(path.parent, {path})

    def test_diagnose_use_case_missing_and_synced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, _ = self.make_store(tmp)
            diag = DiagnoseSettings(store, self.rules).execute()
            self.assertFalse(diag.exists)
            SyncSettings(store, self.rules).sync()
            diag2 = DiagnoseSettings(store, self.rules).execute()
            self.assertTrue(diag2.exists)
            self.assertTrue(diag2.fully_synced)


if __name__ == "__main__":
    unittest.main()
