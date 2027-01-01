from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from adapters.config import SettingsRulesLoader
from settings.model import DEFAULTS_MARKER

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = PLUGIN_ROOT / "cli.py"
HARD_1 = [
    "File Write Roots: file write/edit/create/delete/move (Write, Edit, MultiEdit, NotebookEdit; shell >, >>, tee, cp, mv, rm, mkdir, touch, sed -i, dd) outside git repo and metadata, session project (CLAUDE_PROJECT_DIR), linked worktrees from git worktree list, or system temp (/tmp, /private/tmp, /var/tmp, TMPDIR). Reads/listings allowed anywhere.",
]
RETIRED_WORKTREE_RULE = 'Worktree Isolation: spawn an implementer (Agent tool; implementer/feature/refactoring/bug-fix/perf roles or task names) without native isolation="worktree". Implementers run only in native isolated git worktree; mergers may use integration worktree; read-only Explore/plan/research/code-review need none.'
PERM_13 = [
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
]
PSTACK_EXACT = (
    "Subagent Without Assigned Model: Spawning a subagent (Agent tool or pstack team worker) without an explicit model argument when its role has a concrete model assigned in the pstack model configuration (for example feature, refactoring, bug-fix, perf-issue, hillclimb, judgment and prose, arena runners, arena cross-judge pool, swarm workers, or interrogate reviewers in pstack-models.md). Assign the role's configured model tier, and when the tier is unclear choose the higher tier. Omitting model and spawning general-purpose is allowed only when the role is configured as inherit-parent or auto, or when no pstack role configuration applies; do not silently pick a different model than the role requires."
)


class CliHarness:
    def make_env(self, tmp: str) -> tuple[dict[str, str], Path, Path]:
        base = Path(tmp)
        cfg = base / "cfg"
        home = base / "home"
        work = base / "work"
        data = base / "plugin-data"
        for d in (home, work, data):
            d.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["CLAUDE_CONFIG_DIR"] = str(cfg)
        env["HOME"] = str(home)
        env["CLAUDE_PLUGIN_DATA"] = str(data)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        return env, cfg / "settings.json", work

    def run_cli(
        self, args: list[str], env: dict[str, str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI_PATH), *args],
            cwd=str(cwd),
            env=env,
            input="",
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_git(self, root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test User",
                *args,
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {args} failed: {proc.stderr}")
        return proc

    def make_repo(self, tmp_dir: Path, name: str = "repo") -> Path:
        repo = tmp_dir / name
        repo.mkdir(parents=True)
        HARNESS.run_git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        HARNESS.run_git(repo, "add", "README.md")
        HARNESS.run_git(repo, "commit", "-q", "-m", "feat: initial commit")
        HARNESS.run_git(repo, "branch", "develop")
        return repo


HARNESS = CliHarness()


class SettingsSyncCliTest(unittest.TestCase):
    def test_default_sync_content_wording_and_byte_idempotency_and_no_project_touch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, settings_path, work = HARNESS.make_env(tmp)
            project_claude = work / ".claude"
            project_claude.mkdir()
            local_settings = project_claude / "settings.local.json"
            proj_settings = project_claude / "settings.json"
            proj_settings.write_text('{"sentinel": "project"}', encoding="utf-8")
            local_settings.write_text('{"sentinel": "local"}', encoding="utf-8")

            rc1 = HARNESS.run_cli(["sync"], env, work)
            self.assertEqual(0, rc1.returncode, rc1.stderr)
            first = settings_path.read_bytes()
            rc2 = HARNESS.run_cli(["sync"], env, work)
            self.assertEqual(0, rc2.returncode, rc2.stderr)
            second = settings_path.read_bytes()
            self.assertEqual(first, second)
            self.assertFalse(settings_path.is_symlink())

            data = json.loads(first.decode("utf-8"))
            rules = SettingsRulesLoader().load()
            self.assertEqual([DEFAULTS_MARKER, *rules.soft_deny], data["autoMode"]["soft_deny"])
            self.assertEqual(1, len(rules.hard_deny))
            self.assertEqual(HARD_1, list(rules.hard_deny))
            self.assertEqual([DEFAULTS_MARKER, *HARD_1], data["autoMode"]["hard_deny"])
            self.assertEqual(PERM_13, data["permissions"]["deny"])
            self.assertNotIn(DEFAULTS_MARKER, data["permissions"]["deny"])
            self.assertEqual('{"sentinel": "project"}', proj_settings.read_text(encoding="utf-8"))
            self.assertEqual('{"sentinel": "local"}', local_settings.read_text(encoding="utf-8"))

    def test_defaults_three_branches_via_cli(self) -> None:
        rules = SettingsRulesLoader().load()
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            path.parent.mkdir(parents=True)

            path.write_text(json.dumps({"autoMode": {"soft_deny": ["a", DEFAULTS_MARKER, "b"]}}), encoding="utf-8")
            self.assertEqual(0, HARNESS.run_cli(["sync"], env, work).returncode)
            d1 = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(["a", DEFAULTS_MARKER, "b", *rules.soft_deny], d1["autoMode"]["soft_deny"])
            self.assertEqual([DEFAULTS_MARKER, *rules.hard_deny], d1["autoMode"]["hard_deny"])
            self.assertNotIn(DEFAULTS_MARKER, d1["permissions"]["deny"])

            path.write_text(json.dumps({"autoMode": {"soft_deny": ["only-user"]}}), encoding="utf-8")
            self.assertEqual(0, HARNESS.run_cli(["sync"], env, work).returncode)
            d2 = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(["only-user", *rules.soft_deny], d2["autoMode"]["soft_deny"])
            self.assertNotIn(DEFAULTS_MARKER, d2["autoMode"]["soft_deny"])

            path.write_text("{}", encoding="utf-8")
            self.assertEqual(0, HARNESS.run_cli(["sync"], env, work).returncode)
            d3 = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([DEFAULTS_MARKER, *rules.soft_deny], d3["autoMode"]["soft_deny"])

    def test_cleanup_legacy_whitelist_preserves_pstack_custom_and_second_run(self) -> None:
        rules = SettingsRulesLoader().load()
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            path.parent.mkdir(parents=True)
            custom = "Custom team rule: keep this exact string untouched."
            soft = [
                DEFAULTS_MARKER,
                *rules.legacy_soft_deny,
                PSTACK_EXACT,
                custom,
                rules.soft_deny[1],
                rules.soft_deny[4],
            ]
            original = {
                "env": {"FAKE_SECRET": "super-private-value-xyz"},
                "autoMode": {
                    "soft_deny": soft,
                    "hard_deny": [rules.hard_deny[0], RETIRED_WORKTREE_RULE],
                },
                "permissions": {"deny": [PERM_13[0], "CustomDenyTool"]},
            }
            path.write_text(json.dumps(original, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(path, 0o600)
            proc1 = HARNESS.run_cli(["sync"], env, work)
            self.assertEqual(0, proc1.returncode, proc1.stderr)
            self.assertIn("精确清理旧规则 21 条", proc1.stdout)
            self.assertNotIn("super-private-value-xyz", proc1.stdout + proc1.stderr)
            b1 = path.read_bytes()
            proc2 = HARNESS.run_cli(["sync"], env, work)
            self.assertEqual(0, proc2.returncode, proc2.stderr)
            self.assertEqual(b1, path.read_bytes())

            out = json.loads(b1.decode("utf-8"))
            self.assertEqual({"FAKE_SECRET": "super-private-value-xyz"}, out["env"])
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            got_soft = out["autoMode"]["soft_deny"]
            for legacy in rules.legacy_soft_deny:
                self.assertNotIn(legacy, got_soft)
            self.assertEqual(1, got_soft.count(PSTACK_EXACT))
            self.assertEqual(1, got_soft.count(custom))
            self.assertEqual(DEFAULTS_MARKER, got_soft[0])
            self.assertNotIn(RETIRED_WORKTREE_RULE, out["autoMode"]["hard_deny"])
            self.assertEqual([rules.hard_deny[0]], out["autoMode"]["hard_deny"])
            for rule in rules.soft_deny:
                self.assertEqual(1, got_soft.count(rule))
            for tool in PERM_13:
                self.assertEqual(1, out["permissions"]["deny"].count(tool))
            self.assertIn("CustomDenyTool", out["permissions"]["deny"])
            self.assertEqual(PERM_13[0], out["permissions"]["deny"][0])

    def test_sync_then_remove_and_repeat_remove_and_no_extra_keys(self) -> None:
        rules = SettingsRulesLoader().load()
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            path.parent.mkdir(parents=True)
            seed = {
                "autoMode": {
                    "soft_deny": ["keep-soft", DEFAULTS_MARKER],
                    "hard_deny": ["keep-hard"],
                },
                "permissions": {"allow": ["Read"], "deny": ["keep-tool"]},
            }
            path.write_text(json.dumps(seed), encoding="utf-8")

            self.assertEqual(0, HARNESS.run_cli(["sync"], env, work).returncode)
            r1 = HARNESS.run_cli(["sync", "remove"], env, work)
            self.assertEqual(0, r1.returncode, r1.stderr)
            b1 = path.read_bytes()
            r2 = HARNESS.run_cli(["sync", "remove"], env, work)
            self.assertEqual(0, r2.returncode, r2.stderr)
            self.assertEqual(b1, path.read_bytes())

            out = json.loads(b1.decode("utf-8"))
            self.assertEqual(["keep-soft", DEFAULTS_MARKER], out["autoMode"]["soft_deny"])
            self.assertEqual(["keep-hard"], out["autoMode"]["hard_deny"])
            self.assertEqual(["keep-tool"], out["permissions"]["deny"])
            self.assertEqual(["Read"], out["permissions"]["allow"])

            path.write_text(json.dumps({"permissions": {"allow": ["Read"]}}), encoding="utf-8")
            self.assertEqual(0, HARNESS.run_cli(["sync", "remove"], env, work).returncode)
            minimal = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual({"permissions": {"allow": ["Read"]}}, minimal)

            missing_path = path
            missing_path.unlink()
            self.assertEqual(0, HARNESS.run_cli(["sync", "remove"], env, work).returncode)
            self.assertFalse(missing_path.exists())

    def test_sync_cleans_dual_array_legacy_and_doctor_tracks_hard_stale(self) -> None:
        rules = SettingsRulesLoader().load()
        legacy_soft = rules.legacy_soft_deny[0]
        near_hard = f"{RETIRED_WORKTREE_RULE} extra-word"
        case_hard = RETIRED_WORKTREE_RULE.upper()
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            path.parent.mkdir(parents=True)
            seed = {
                "env": {"API_TOKEN": "E2E_SECRET_TOKEN_42"},
                "autoMode": {
                    "soft_deny": [DEFAULTS_MARKER, RETIRED_WORKTREE_RULE, legacy_soft, "custom-soft"],
                    "hard_deny": [RETIRED_WORKTREE_RULE, near_hard, case_hard],
                    # Current File Write Roots omitted so hard_missing > 0 alongside hard_stale > 0
                },
            }
            raw_bytes = (json.dumps(seed, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            path.write_bytes(raw_bytes)

            before_doc = HARNESS.run_cli(["doctor"], env, work)
            self.assertEqual(0, before_doc.returncode, before_doc.stderr)
            hard_line = next(
                line for line in before_doc.stdout.splitlines()
                if line.startswith("autoMode.hard_deny:")
            )
            self.assertIn("缺少 1 条 / 存在 1 条待清理旧条目", hard_line)
            self.assertIn("/sagittarius:sync", before_doc.stdout)
            self.assertNotIn("E2E_SECRET_TOKEN_42", before_doc.stdout + before_doc.stderr)
            self.assertEqual(raw_bytes, path.read_bytes())

            first = HARNESS.run_cli(["sync"], env, work)
            self.assertEqual(0, first.returncode, first.stderr)
            self.assertIn("精确清理旧规则 3 条", first.stdout)
            self.assertNotIn("E2E_SECRET_TOKEN_42", first.stdout + first.stderr)
            after_first_bytes = path.read_bytes()
            mtime_first = path.stat().st_mtime_ns

            out = json.loads(after_first_bytes.decode("utf-8"))
            self.assertEqual(
                [DEFAULTS_MARKER, "custom-soft", *rules.soft_deny],
                out["autoMode"]["soft_deny"],
            )
            self.assertEqual(
                [near_hard, case_hard, *rules.hard_deny],
                out["autoMode"]["hard_deny"],
            )
            self.assertEqual({"API_TOKEN": "E2E_SECRET_TOKEN_42"}, out["env"])
            self.assertEqual(list(rules.permissions_deny), out["permissions"]["deny"])
            self.assertFalse((work / ".claude").exists())

            second = HARNESS.run_cli(["sync"], env, work)
            self.assertEqual(0, second.returncode, second.stderr)
            self.assertIn("精确清理旧规则 0 条", second.stdout)
            self.assertIn("changed=False", second.stdout)
            self.assertEqual(after_first_bytes, path.read_bytes())
            self.assertEqual(mtime_first, path.stat().st_mtime_ns)

            after_doc = HARNESS.run_cli(["doctor"], env, work)
            self.assertEqual(0, after_doc.returncode, after_doc.stderr)
            for key in ("autoMode.soft_deny", "autoMode.hard_deny", "permissions.deny"):
                self.assertIn(f"{key}: 已全部同步", after_doc.stdout)
            self.assertNotIn("待清理旧条目", after_doc.stdout)
            self.assertNotIn("E2E_SECRET_TOKEN_42", after_doc.stdout + after_doc.stderr)

    def test_remove_directly_without_prior_sync_cleans_legacy_from_both_arrays(self) -> None:
        rules = SettingsRulesLoader().load()
        legacy = RETIRED_WORKTREE_RULE
        legacy_other = rules.legacy_soft_deny[4]
        near_retired = f"{RETIRED_WORKTREE_RULE} custom-suffix"
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            path.parent.mkdir(parents=True)
            seed = {
                "env": {"SECRET": "REMOVE_SECRET_99"},
                "autoMode": {
                    "soft_deny": [DEFAULTS_MARKER, legacy, "keep-soft", *rules.soft_deny],
                    "hard_deny": [legacy, legacy_other, legacy_other, near_retired, *rules.hard_deny],
                },
                "permissions": {"deny": list(rules.permissions_deny), "allow": ["Read"]},
            }
            path.write_text(json.dumps(seed, ensure_ascii=False, indent=2), encoding="utf-8")

            r1 = HARNESS.run_cli(["sync", "remove"], env, work)
            self.assertEqual(0, r1.returncode, r1.stderr)
            # soft: 1 legacy + 7 current = 8; hard: 3 legacy occurrences + 1 current = 4; perm: 13
            self.assertIn("移除插件规则 25 条", r1.stdout)
            self.assertNotIn("REMOVE_SECRET_99", r1.stdout + r1.stderr)
            b1 = path.read_bytes()
            out = json.loads(b1.decode("utf-8"))
            self.assertEqual([DEFAULTS_MARKER, "keep-soft"], out["autoMode"]["soft_deny"])
            self.assertEqual([near_retired], out["autoMode"]["hard_deny"])
            self.assertEqual([], out["permissions"]["deny"])
            self.assertEqual(["Read"], out["permissions"]["allow"])
            self.assertEqual({"SECRET": "REMOVE_SECRET_99"}, out["env"])

            r2 = HARNESS.run_cli(["sync", "remove"], env, work)
            self.assertEqual(0, r2.returncode, r2.stderr)
            self.assertIn("移除插件规则 0 条", r2.stdout)
            self.assertIn("changed=False", r2.stdout)
            self.assertEqual(b1, path.read_bytes())

    def test_unknown_sync_args_fail_nonzero_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            path.parent.mkdir(parents=True)
            path.write_text('{"custom": 1}', encoding="utf-8")
            before = path.read_bytes()
            for bad in (["sync", "bogus"], ["sync", "remove", "extra"], ["sync", "all"]):
                proc = HARNESS.run_cli(bad, env, work)
                self.assertNotEqual(0, proc.returncode, bad)
                self.assertIn("remove", proc.stderr)
                self.assertEqual(before, path.read_bytes())

    def test_corrupt_settings_cli_fails_before_write_no_temp_and_symlink_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            real_target = real_dir / "real_settings.json"
            bad_payload = b'{"env": {"TOKEN": "SECRET_MARKER_987"}, "autoMode": {"soft_deny": [123]}}'
            real_target.write_bytes(bad_payload)
            path.parent.mkdir(parents=True)
            path.symlink_to(real_target)

            proc = HARNESS.run_cli(["sync"], env, work)
            self.assertNotEqual(0, proc.returncode)
            self.assertIn("settings", (proc.stderr + proc.stdout).lower())
            self.assertNotIn("SECRET_MARKER_987", proc.stdout + proc.stderr)
            self.assertEqual(bad_payload, real_target.read_bytes())
            self.assertTrue(path.is_symlink())
            self.assertEqual([], list(real_dir.glob("*.tmp")))
            self.assertEqual([], [p for p in real_dir.iterdir() if p != real_target])

    def test_home_fallback_when_claude_config_dir_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            env.pop("CLAUDE_CONFIG_DIR", None)
            self.assertEqual(0, HARNESS.run_cli(["sync"], env, work).returncode)
            self.assertFalse(path.exists())
            home_settings = Path(env["HOME"]) / ".claude" / "settings.json"
            self.assertTrue(home_settings.is_file())


class SettingsDoctorCliTest(unittest.TestCase):
    def test_doctor_missing_settings_creates_nothing_and_suggests_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            proc = HARNESS.run_cli(["doctor"], env, work)
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("未找到用户 settings", proc.stdout)
            self.assertIn("/sagittarius:sync", proc.stdout)
            self.assertFalse(path.exists())
            self.assertFalse(path.parent.exists())
            self.assertFalse((work / ".claude").exists())

    def test_doctor_synced_missing_and_legacy_states(self) -> None:
        rules = SettingsRulesLoader().load()
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            self.assertEqual(0, HARNESS.run_cli(["sync"], env, work).returncode)
            synced = HARNESS.run_cli(["doctor"], env, work)
            self.assertEqual(0, synced.returncode)
            self.assertIn("已全部同步", synced.stdout)
            self.assertNotIn("缺少", synced.stdout)
            self.assertNotIn("待清理旧条目", synced.stdout)

            data = json.loads(path.read_text(encoding="utf-8"))
            # Drop 5 permission tools, drop $defaults (must not be reported missing),
            # add 3 legacy entries while keeping all 7 soft rules
            data["permissions"]["deny"] = PERM_13[:8]
            data["autoMode"]["soft_deny"] = [
                r for r in data["autoMode"]["soft_deny"] if r != DEFAULTS_MARKER
            ] + list(rules.legacy_soft_deny[:3])
            text = json.dumps(data, ensure_ascii=False, indent=2)
            path.write_text(text, encoding="utf-8")

            partial = HARNESS.run_cli(["doctor"], env, work)
            self.assertEqual(0, partial.returncode)
            self.assertIn("permissions.deny: 缺少 5 条", partial.stdout)
            self.assertIn("存在 3 条待清理旧条目", partial.stdout)
            self.assertIn("/sagittarius:sync", partial.stdout)
            self.assertNotIn("autoMode.soft_deny: 已全部同步", partial.stdout)
            self.assertIn("autoMode.hard_deny: 已全部同步", partial.stdout)
            self.assertEqual(text, path.read_text(encoding="utf-8"))

    def test_doctor_repo_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, _, work = HARNESS.make_env(tmp)
            non_git = Path(tmp) / "plain"
            non_git.mkdir()
            p_ng = HARNESS.run_cli(["doctor", "--root", str(non_git)], env, work)
            self.assertEqual(0, p_ng.returncode)
            self.assertIn("Git 仓库", p_ng.stdout)
            self.assertIn("git-flow-lint.yml", p_ng.stdout)
            self.assertIn("issue-branch-lifecycle.yml", p_ng.stdout)
            self.assertIn("合规提示", p_ng.stdout)

            repo = HARNESS.make_repo(Path(tmp))
            HARNESS.run_git(repo, "switch", "-q", "-c", "feature/issue-6-demo")
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / ".github" / "workflows" / "git-flow-lint.yml").write_text("name: lint\n", encoding="utf-8")
            # Missing lifecycle workflow -> not ready
            p_partial = HARNESS.run_cli(["doctor", "--root", str(repo)], env, work)
            self.assertEqual(0, p_partial.returncode)
            self.assertIn("feature/issue-6-demo", p_partial.stdout)
            self.assertIn("合规提示", p_partial.stdout)

            (repo / ".github" / "workflows" / "issue-branch-lifecycle.yml").write_text("name: life\n", encoding="utf-8")
            p_ready = HARNESS.run_cli(["doctor", "--root", str(repo)], env, work)
            self.assertEqual(0, p_ready.returncode)
            self.assertIn("develop", p_ready.stdout)
            self.assertIn("已就绪", p_ready.stdout)

            # Detached HEAD
            HARNESS.run_git(repo, "checkout", "-q", "--detach", "HEAD")
            p_det = HARNESS.run_cli(["doctor", "--root", str(repo)], env, work)
            self.assertEqual(0, p_det.returncode)
            self.assertIn("detached", p_det.stdout)

            # Missing develop branch
            repo2 = HARNESS.make_repo(Path(tmp), "repo2")
            HARNESS.run_git(repo2, "branch", "-D", "develop")
            (repo2 / ".github" / "workflows").mkdir(parents=True)
            (repo2 / ".github" / "workflows" / "git-flow-lint.yml").write_text("name: lint\n", encoding="utf-8")
            (repo2 / ".github" / "workflows" / "issue-branch-lifecycle.yml").write_text("name: life\n", encoding="utf-8")
            p_nodev = HARNESS.run_cli(["doctor", "--root", str(repo2)], env, work)
            self.assertEqual(0, p_nodev.returncode)
            self.assertIn("合规提示", p_nodev.stdout)

    def test_doctor_usage_error_exit_2_and_corrupt_settings_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, path, work = HARNESS.make_env(tmp)
            bad_flag = HARNESS.run_cli(["doctor", "--no-such-flag"], env, work)
            self.assertEqual(2, bad_flag.returncode)
            self.assertFalse(path.exists())

            path.parent.mkdir(parents=True)
            path.write_bytes(b"{corrupt")
            corrupt = HARNESS.run_cli(["doctor"], env, work)
            self.assertEqual(0, corrupt.returncode)
            self.assertEqual(b"{corrupt", path.read_bytes())


if __name__ == "__main__":
    unittest.main()
