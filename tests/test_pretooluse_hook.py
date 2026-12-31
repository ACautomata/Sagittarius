from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "pretooluse.py"

HOOK_FAKE_GH_SOURCE = '''import json
import os
import sys
from pathlib import Path

argv = sys.argv[1:]
log_path = os.environ.get("FAKE_HOOK_GH_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\\n")

map_path = os.environ.get("FAKE_HOOK_GH_MAP", "")
mapping = json.loads(Path(map_path).read_text(encoding="utf-8")) if map_path and Path(map_path).is_file() else {}

if not argv or argv[0] != "pr" or "view" not in argv:
    sys.exit(0)

view_idx = argv.index("view")
rest = argv[view_idx + 1:]
target = ""
i = 0
while i < len(rest):
    tok = rest[i]
    if tok in ("--json", "--repo", "-R"):
        i += 2
        continue
    if tok.startswith("-"):
        i += 1
        continue
    target = tok
    break

entry = mapping.get(target)
if entry is None and "/pull/" in target:
    entry = mapping.get(target.rstrip("/").rsplit("/pull/", 1)[1])
if entry is None:
    for key, val in mapping.items():
        if isinstance(val, dict) and val.get("headRefName") == target:
            entry = val
            break

if entry is None:
    print("gh: PR not found (HTTP 404)", file=sys.stderr)
    sys.exit(1)
if entry.get("error"):
    print(entry["error"], file=sys.stderr)
    sys.exit(1)
if entry.get("sleep"):
    import time
    time.sleep(float(entry["sleep"]))
payload = {"headRefName": entry.get("headRefName", ""), "baseRefName": entry.get("baseRefName", "")}
if "--json" in argv:
    fields = argv[argv.index("--json") + 1].split(",")
    payload = {k: payload.get(k) for k in fields}
print(json.dumps(payload))
'''


@dataclass
class HookSandbox:
    base: Path

    @property
    def config_dir(self) -> Path:
        return self.base / "claude-config"

    @property
    def plugin_data_dir(self) -> Path:
        return self.base / "claude-plugin-data"

    @property
    def settings_file(self) -> Path:
        return self.config_dir / "settings.json"

    @property
    def gh_log(self) -> Path:
        return self.base / "hook-gh-calls.jsonl"

    def write_gh_map(self, mapping: dict[str, Any]) -> None:
        map_path = self.base / "hook-gh-map.json"
        map_path.write_text(json.dumps(mapping), encoding="utf-8")

    def read_gh_calls(self) -> list[list[str]]:
        if not self.gh_log.exists():
            return []
        return [json.loads(line) for line in self.gh_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def clear_gh_log(self) -> None:
        self.gh_log.write_text("", encoding="utf-8")

    def setup(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.plugin_data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(
            json.dumps({"permissions": {"deny": ["EnterPlanMode"]}}),
            encoding="utf-8",
        )
        script_path = self.base / "fake_hook_gh.py"
        script_path.write_text(HOOK_FAKE_GH_SOURCE, encoding="utf-8")
        bin_dir = self.base / "hook-gh-bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        gh_bin = bin_dir / "gh"
        gh_bin.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script_path}" "$@"\n',
            encoding="utf-8",
        )
        gh_bin.chmod(0o755)
        self.write_gh_map(
            {"123": {"headRefName": "feature/issue-123-merge", "baseRefName": "develop"}}
        )

    def settings_sha256(self) -> str:
        return hashlib.sha256(self.settings_file.read_bytes()).hexdigest()

    def make_repo(self, name: str, branch: str = "main") -> Path:
        repo = self.base / name
        repo.mkdir(parents=True, exist_ok=True)
        self.git_at(repo, "init", "-q", "-b", branch)
        self.git_at(repo, "remote", "add", "origin", "https://github.com/acme/example.git")
        self.git_at(repo, "commit", "--allow-empty", "-m", "feat: initial commit")
        return repo

    def git_at(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Test User",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def switch_new_branch(self, repo: Path, branch: str) -> None:
        self.git_at(repo, "switch", "-q", "-c", branch)

    def run_hook(
        self,
        command: str,
        cwd: Path,
        tool_name: str = "Bash",
        extra_payload: dict[str, Any] | None = None,
        strip_gh: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        payload: dict[str, Any] = {
            "session_id": "session-test-1",
            "cwd": str(cwd),
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_input": {"command": command},
        }
        if extra_payload:
            payload.update(extra_payload)
        env = dict(os.environ)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        env["CLAUDE_PLUGIN_DATA"] = str(self.plugin_data_dir)
        env["FAKE_HOOK_GH_LOG"] = str(self.gh_log)
        env["FAKE_HOOK_GH_MAP"] = str(self.base / "hook-gh-map.json")
        if strip_gh:
            git_bin = shutil.which("git") or "/usr/bin/git"
            py_dir = str(Path(sys.executable).resolve().parent)
            git_dir = str(Path(git_bin).resolve().parent)
            env["PATH"] = os.pathsep.join(dict.fromkeys([py_dir, git_dir, "/usr/bin", "/bin"]))
            isolated_bin = self.base / "isolated-bin"
            isolated_bin.mkdir(exist_ok=True)
            git_link = isolated_bin / "git"
            if not git_link.exists():
                git_link.symlink_to(git_bin)
            env["PATH"] = os.pathsep.join([str(isolated_bin), py_dir, "/usr/bin", "/bin"])
        else:
            env["PATH"] = os.pathsep.join([str(self.base / "hook-gh-bin"), env.get("PATH", "")])
        return subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=self.base,
            env=env,
            timeout=30,
        )


class PreToolUseHookBasicsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected allow stdout: {proc.stdout}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        self.assertIsInstance(data.get("permissionDecisionReason"), str)
        specific = data.get("hookSpecificOutput", {})
        self.assertEqual("PreToolUse", specific.get("hookEventName"))
        self.assertEqual("deny", specific.get("permissionDecision"))
        self.assertEqual(
            data["permissionDecisionReason"], specific.get("permissionDecisionReason")
        )
        return data

    def test_read_only_git_commands_are_allowed(self) -> None:
        repo = self.sandbox.make_repo("repo-main", "main")
        for command in ("git status", "git log --oneline -5", "git diff", "git branch", "git branch -a"):
            with self.subTest(command=command):
                self.assert_allowed(self.sandbox.run_hook(command, repo))

    def test_direct_commit_to_main_and_develop_denied(self) -> None:
        repo = self.sandbox.make_repo("repo-protected", "main")
        denied = self.assert_denied(self.sandbox.run_hook('git commit -m "feat: bad"', repo))
        reason = denied["permissionDecisionReason"]
        self.assertIn("main", reason)
        self.assertIn("feature/", reason)

        self.sandbox.git_at(repo, "branch", "develop")
        self.sandbox.git_at(repo, "switch", "-q", "develop")
        self.assert_denied(self.sandbox.run_hook('git commit -m "feat: bad"', repo))

    def test_hooks_json_registers_pretooluse_exec_form(self) -> None:
        hooks = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        entries = hooks["hooks"]["PreToolUse"]
        self.assertIsInstance(entries, list)
        self.assertTrue(entries)
        first = entries[0]
        self.assertEqual("Bash", first["matcher"])
        command_hook = first["hooks"][0]
        self.assertEqual("command", command_hook["type"])
        self.assertEqual("python3", command_hook["command"])
        args = command_hook["args"]
        self.assertEqual(1, len(args))
        self.assertTrue(args[0].startswith("${CLAUDE_PLUGIN_ROOT}/hooks/"))
        self.assertTrue(args[0].endswith(".py"))
        self.assertTrue(HOOK_ENTRY.is_file())

    def test_hook_never_modifies_settings_file(self) -> None:
        repo = self.sandbox.make_repo("repo-settings", "main")
        before = self.sandbox.settings_sha256()
        self.sandbox.run_hook('git commit -m "feat: bad"', repo)
        self.sandbox.run_hook("git status", repo)
        self.assertEqual(before, self.sandbox.settings_sha256())


class PreToolUseCommitMessageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected allow stdout: {proc.stdout}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        return data

    def test_conventional_commit_on_feature_branch_allowed(self) -> None:
        repo = self.sandbox.make_repo("feature-repo", "feature/add-login")
        self.assert_allowed(self.sandbox.run_hook('git commit -m "feat: add login form"', repo))
        self.assert_allowed(
            self.sandbox.run_hook('git commit --message="fix(auth): handle token refresh" --no-verify', repo)
        )
        self.assert_allowed(
            self.sandbox.run_hook(
                'git commit -m "feat: add login" -m "Detailed body explaining why."', repo
            )
        )

    def test_non_conventional_commit_message_denied(self) -> None:
        repo = self.sandbox.make_repo("feature-msg-bad", "feature/add-login")
        for msg in ("update stuff", "feat: ends with period.", "unknown: type", 'feat(BadScope): no'):
            with self.subTest(msg=msg):
                denied = self.assert_denied(
                    self.sandbox.run_hook(f'git commit -m "{msg}"', repo)
                )
                self.assertIn("GF2", denied["permissionDecisionReason"])

    def test_multiple_m_paragraphs_join_with_blank_line(self) -> None:
        repo = self.sandbox.make_repo("feature-multi-m", "feature/add-login")
        self.assert_allowed(
            self.sandbox.run_hook('git commit -m "feat: header" -m "body paragraph"', repo)
        )
        self.assert_denied(
            self.sandbox.run_hook('git commit -m "feat: header\nbody on second line"', repo)
        )

    def test_commit_message_from_file(self) -> None:
        repo = self.sandbox.make_repo("feature-f-file", "feature/add-login")
        (repo / "msg.txt").write_text("feat: from file\n\nbody text\n", encoding="utf-8")
        self.assert_allowed(self.sandbox.run_hook("git commit -F msg.txt", repo))
        (repo / "msg.txt").write_text("not conventional", encoding="utf-8")
        self.assert_denied(self.sandbox.run_hook("git commit --file=msg.txt", repo))

    def test_commit_without_message_flag_checks_only_branch(self) -> None:
        repo = self.sandbox.make_repo("feature-no-msg", "feature/add-login")
        self.assert_allowed(self.sandbox.run_hook("git commit --amend --no-edit", repo))
        main_repo = self.sandbox.make_repo("main-no-msg", "main")
        self.assert_denied(self.sandbox.run_hook("git commit --no-edit", main_repo))

    def test_local_worktree_branches_can_commit(self) -> None:
        for branch in ("worktree-agent-abc123", "worktree/feature-local"):
            with self.subTest(branch=branch):
                repo = self.sandbox.make_repo("wt-" + branch.replace("/", "-"), branch)
                self.assert_allowed(
                    self.sandbox.run_hook('git commit -m "feat: local work in worktree"', repo)
                )


class PreToolUseShellBypassTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected allow stdout: {proc.stdout}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        self.assertIsInstance(data.get("permissionDecisionReason"), str)
        return data

    def test_chained_commit_on_main_denied(self) -> None:
        repo = self.sandbox.make_repo("chain-main", "main")
        commands = (
            'git status && git commit -m "feat: x"',
            'git status; git commit -m "feat: x"',
            'git status || git commit -m "feat: x"',
            'echo hello | git commit -m "feat: x"',
            'git status > /dev/null && git commit -m "feat: x"',
            'true; echo "a;b" ; git commit -m "feat: x" 2>&1',
            '(git status && git commit -m "feat: x")',
            'FOO=1 git commit -m "feat: x"',
            'env FOO=1 BAR="x y" git commit -m "feat: x"',
            '/usr/bin/env FOO=1 git commit -m "feat: x"',
        )
        for command in commands:
            with self.subTest(command=command):
                self.assert_denied(self.sandbox.run_hook(command, repo))

    def test_quoted_separators_and_echo_strings_not_split(self) -> None:
        repo = self.sandbox.make_repo("quoted-feature", "feature/quoted-ok")
        commands = (
            'git commit -m "feat: support a; b and c && d | e"',
            'git commit -m \'feat: single; quote && ok\'',
            'git commit -m "feat: escaped \\"quote\\"; still fine"',
            'echo "git push origin main; git commit -m bad" > notes.txt',
            'git commit -m "feat: ok redirect" > commit-output.log 2>&1',
            'echo hi && git status; git log -1',
        )
        for command in commands:
            with self.subTest(command=command):
                self.assert_allowed(self.sandbox.run_hook(command, repo))

    def test_chained_quoted_message_and_bad_tail_denied(self) -> None:
        repo = self.sandbox.make_repo("chain-mixed", "feature/clean-branch")
        self.assert_allowed(self.sandbox.run_hook('git status && git commit -m "feat: clean"', repo))
        denied = self.assert_denied(
            self.sandbox.run_hook('git status && git commit -m "not conventional"', repo)
        )
        self.assertIn("GF2", denied["permissionDecisionReason"])

    def test_git_dash_c_checks_target_repository_branch_not_hook_cwd(self) -> None:
        repo_feature = self.sandbox.make_repo("target-feature", "feature/safe-branch")
        repo_main = self.sandbox.make_repo("target-main", "main")
        sub = repo_main / "nested" / "deeper"
        sub.mkdir(parents=True)

        self.assert_denied(
            self.sandbox.run_hook(f'git -C "{repo_main}" commit -m "feat: cross dir"', repo_feature)
        )
        self.assert_denied(
            self.sandbox.run_hook(
                f'git -C "{repo_main}" -c user.name=Attacker -c commit.gpgsign=false commit -m "feat: bypass"',
                repo_feature,
            )
        )
        self.assert_denied(
            self.sandbox.run_hook(
                f'git -C "{repo_main}" -C nested -C deeper commit -m "feat: multi C"', repo_feature
            )
        )
        self.assert_allowed(
            self.sandbox.run_hook(f'git -C "{repo_feature}" commit -m "feat: ok"', repo_main)
        )
        self.assert_allowed(
            self.sandbox.run_hook(f'git -C "{repo_feature}/nested" status', repo_main)
        )

    def test_cd_and_subshell_cd_change_target_directory(self) -> None:
        repo_feature = self.sandbox.make_repo("cd-feature", "feature/from-feat")
        repo_main = self.sandbox.make_repo("cd-main", "main")

        self.assert_denied(
            self.sandbox.run_hook(f'cd "{repo_main}" && git commit -m "feat: via cd"', repo_feature)
        )
        self.assert_denied(
            self.sandbox.run_hook(f'(cd "{repo_main}" && git commit -m "feat: subshell")', repo_feature)
        )
        self.assert_allowed(
            self.sandbox.run_hook(f'cd "{repo_feature}" && git commit -m "feat: via cd ok"', repo_main)
        )

    def test_git_dash_c_push_bypass_denied(self) -> None:
        repo = self.sandbox.make_repo("push-target", "feature/local-only")
        other = self.sandbox.make_repo("push-other", "main")
        for command in (
            f'git -C "{repo}" push origin HEAD:main',
            f'git -C "{repo}" -c foo=bar push origin main',
            f'git --git-dir "{repo}/.git" --work-tree "{repo}" push origin HEAD:develop',
        ):
            with self.subTest(command=command):
                self.assert_denied(self.sandbox.run_hook(command, other))

    def test_linked_worktrees_use_their_own_branch(self) -> None:
        main_repo = self.sandbox.make_repo("wt-main-checkout", "main")
        wt_feature = self.sandbox.base / "wt-linked-feature"
        self.sandbox.git_at(main_repo, "worktree", "add", "-q", "-b", "feature/linked-ok", str(wt_feature))
        self.sandbox.git_at(main_repo, "branch", "develop")

        self.assert_allowed(self.sandbox.run_hook('git commit -m "feat: in linked worktree"', wt_feature))
        self.assert_allowed(
            self.sandbox.run_hook(f'git -C "{wt_feature}" commit -m "feat: via dash C"', main_repo)
        )
        self.assert_denied(self.sandbox.run_hook('git commit -m "feat: in main checkout"', main_repo))

        wt_develop = self.sandbox.base / "wt-linked-develop"
        self.sandbox.git_at(main_repo, "worktree", "add", "-q", str(wt_develop), "develop")
        self.assert_denied(self.sandbox.run_hook('git commit -m "feat: in develop wt"', wt_develop))


class PreToolUsePushGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected allow stdout: {proc.stdout}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        return data

    def test_direct_push_to_protected_refspecs_denied(self) -> None:
        repo = self.sandbox.make_repo("push-protected", "feature/safe-topic")
        commands = (
            "git push origin main",
            "git push origin develop",
            "git push origin HEAD:main",
            "git push origin HEAD:refs/heads/develop",
            "git push origin +main",
            "git push origin +main:main",
            "git push -u origin main:main",
            "git push --set-upstream origin develop",
            "git push origin HEAD:refs/heads/main",
            "git status && git push origin HEAD:main",
        )
        for command in commands:
            with self.subTest(command=command):
                denied = self.assert_denied(self.sandbox.run_hook(command, repo))
                self.assertIn("GF105", denied["permissionDecisionReason"])

    def test_env_and_chained_push_bypass_denied(self) -> None:
        repo = self.sandbox.make_repo("push-chain-bypass", "feature/clean-start")
        for command in (
            "FOO=1 git push origin HEAD:main",
            "env FOO=1 BAR=2 git push origin main",
            "git status; git push origin main",
            "git log | git push origin HEAD:develop",
            "git push --no-pager -C . origin HEAD:main",
        ):
            with self.subTest(command=command):
                self.assert_denied(self.sandbox.run_hook(command, repo))

    def test_read_only_gh_commands_allowed_and_missing_f_file_skips_message(self) -> None:
        repo = self.sandbox.make_repo("gh-readonly", "feature/read-only-gh")
        for command in (
            "gh pr list",
            "gh pr view 123",
            "gh issue list",
            "gh pr create --help",
            "git commit -F missing-message-file.txt",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.sandbox.run_hook(command, repo))

    def test_push_without_refspec_pushes_current_branch_checked(self) -> None:
        main_repo = self.sandbox.make_repo("push-current-main", "main")
        develop_repo = self.sandbox.make_repo("push-current-develop", "develop")
        self.assert_denied(self.sandbox.run_hook("git push", main_repo))
        self.assert_denied(self.sandbox.run_hook("git push origin", develop_repo))
        self.assert_denied(self.sandbox.run_hook("git push origin HEAD", main_repo))

        feat_repo = self.sandbox.make_repo("push-current-feature", "feature/push-current")
        self.assert_allowed(self.sandbox.run_hook("git push", feat_repo))

    def test_push_delete_short_lived_and_protected_denied(self) -> None:
        repo = self.sandbox.make_repo("push-delete", "feature/cleanup")
        for command in (
            "git push --delete origin feature/login",
            "git push origin :feature/login",
            "git push origin :develop",
            "git push --delete origin main",
            "git push origin --delete feature/a feature/b",
            "git push origin :refs/heads/feature/foo",
            "git push -d origin release/1.0.0",
        ):
            with self.subTest(command=command):
                denied = self.assert_denied(self.sandbox.run_hook(command, repo))
                self.assertIn("GF301", denied["permissionDecisionReason"])

        self.assert_allowed(self.sandbox.run_hook("git push --delete origin support/1.x", repo))

    def test_branch_deletion_rules(self) -> None:
        repo = self.sandbox.make_repo("branch-delete", "feature/branch-del")
        self.assert_denied(self.sandbox.run_hook("git branch -D main", repo))
        self.assert_allowed(self.sandbox.run_hook("git branch -d feature/old-topic", repo))
        self.assert_allowed(self.sandbox.run_hook("git branch -D feature/old-topic", repo))
        self.assert_allowed(self.sandbox.run_hook("git branch --list", repo))
        self.assert_denied(self.sandbox.run_hook("git branch new-branch-name", repo))
        self.assert_allowed(self.sandbox.run_hook("git branch feature/new-branch-name", repo))
        self.assert_allowed(self.sandbox.run_hook("git branch main", repo))
        self.assert_allowed(self.sandbox.run_hook("git branch worktree-x", repo))

    def test_worktree_branch_push_same_name_denied_with_mapping_hint(self) -> None:
        repo = self.sandbox.make_repo("push-wt", "worktree-agent-x9")
        for command in (
            "git push origin worktree-agent-x9",
            "git push origin HEAD:worktree-agent-x9",
            "git push origin HEAD:refs/heads/worktree-agent-x9",
            "git push",
        ):
            with self.subTest(command=command):
                denied = self.assert_denied(self.sandbox.run_hook(command, repo))
                reason = denied["permissionDecisionReason"]
                self.assertIn("GF501", reason)
                self.assertIn(
                    "git push origin HEAD:refs/heads/feature/issue-<N>-<slug>", reason
                )

    def test_worktree_branch_mapped_push_allowed(self) -> None:
        repo = self.sandbox.make_repo("push-wt-map", "worktree-agent-y7")
        self.assert_allowed(
            self.sandbox.run_hook(
                "git push origin HEAD:refs/heads/feature/issue-42-login", repo
            )
        )
        self.assert_allowed(
            self.sandbox.run_hook(
                "git push origin HEAD:feature/issue-4-pretooluse-gate", repo
            )
        )

    def test_push_prechecks_unpushed_commit_messages(self) -> None:
        repo = self.sandbox.make_repo("push-precheck", "develop")
        self.sandbox.switch_new_branch(repo, "feature/bad-history")
        self.sandbox.git_at(repo, "commit", "--allow-empty", "-m", "bad commit message")
        denied = self.assert_denied(
            self.sandbox.run_hook(
                "git push origin HEAD:refs/heads/feature/bad-history", repo
            )
        )
        self.assertIn("GF201", denied["permissionDecisionReason"])

        self.sandbox.git_at(repo, "switch", "-q", "-c", "feature/good-history", "develop")
        self.sandbox.git_at(repo, "commit", "--allow-empty", "-m", "feat: good unpushed work")
        self.assert_allowed(
            self.sandbox.run_hook(
                "git push origin HEAD:refs/heads/feature/good-history", repo
            )
        )


class PreToolUseGhGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected allow stdout: {proc.stdout}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        return data

    def test_gh_pr_create_wrong_base_denied_with_fix_example(self) -> None:
        repo = self.sandbox.make_repo("gh-create-base", "feature/flow-test")
        denied = self.assert_denied(
            self.sandbox.run_hook(
                'gh pr create --base main --body "Closes #12"', repo
            )
        )
        self.assertIn("GF104", denied["permissionDecisionReason"])
        self.assertIn("--base develop", denied["permissionDecisionReason"])

    def test_gh_pr_create_missing_issue_link_denied_and_valid_allowed(self) -> None:
        repo = self.sandbox.make_repo("gh-create-issue", "feature/issue-12-login")
        denied = self.assert_denied(
            self.sandbox.run_hook(
                'gh pr create --base develop --body "implement login"', repo
            )
        )
        self.assertIn("GF401", denied["permissionDecisionReason"])

        self.assert_allowed(
            self.sandbox.run_hook(
                'gh pr create --base develop --head feature/issue-12-login --body "Closes #12"', repo
            )
        )
        self.assert_allowed(
            self.sandbox.run_hook(
                'gh pr create -B develop -b "Fixes acme/example#12"', repo
            )
        )

    def test_gh_pr_create_body_file_and_options_equals_form(self) -> None:
        repo = self.sandbox.make_repo("gh-create-bodyfile", "feature/body-file")
        (repo / "body.md").write_text("Summary\n\nCloses #34\n", encoding="utf-8")
        self.assert_allowed(
            self.sandbox.run_hook("gh pr create --base=develop --body-file=body.md", repo)
        )
        self.assert_allowed(self.sandbox.run_hook("gh pr create -B develop -F body.md", repo))
        (repo / "body.md").write_text("no link", encoding="utf-8")
        self.assert_denied(self.sandbox.run_hook("gh pr create -B develop -F body.md", repo))

    def test_gh_pr_create_head_defaults_to_current_branch_and_worktree_head_rule(self) -> None:
        main_repo = self.sandbox.make_repo("gh-head-main", "main")
        denied = self.assert_denied(
            self.sandbox.run_hook('gh pr create --base main --body "Closes #1"', main_repo)
        )
        self.assertIn("GF104", denied["permissionDecisionReason"])

        wt_repo = self.sandbox.make_repo("gh-head-wt", "worktree-agent-123")
        self.assert_denied(
            self.sandbox.run_hook('gh pr create --base develop --body "Closes #1"', wt_repo)
        )
        self.assert_allowed(
            self.sandbox.run_hook(
                'gh pr create --base develop --head feature/issue-1-wt --body "Closes #1"', wt_repo
            )
        )

    def test_gh_pr_merge_method_rules(self) -> None:
        feature_repo = self.sandbox.make_repo("gh-merge-feature", "feature/merge-me")
        denied = self.assert_denied(
            self.sandbox.run_hook("gh pr merge --merge", feature_repo)
        )
        self.assertIn("GF402", denied["permissionDecisionReason"])
        self.assertIn("--squash", denied["permissionDecisionReason"])
        self.assert_denied(
            self.sandbox.run_hook("gh pr merge 123 --rebase", feature_repo)
        )
        self.assert_allowed(self.sandbox.run_hook("gh pr merge --squash", feature_repo))
        self.assert_allowed(self.sandbox.run_hook("gh pr merge 123 --squash", feature_repo))

        main_repo = self.sandbox.make_repo("gh-merge-main", "main")
        self.assert_allowed(self.sandbox.run_hook("gh pr merge --merge", main_repo))
        self.assert_denied(self.sandbox.run_hook("gh pr merge --squash", main_repo))

    def test_gh_pr_merge_delete_branch_short_lived_denied(self) -> None:
        feature_repo = self.sandbox.make_repo("gh-merge-del", "feature/delete-me")
        denied = self.assert_denied(
            self.sandbox.run_hook("gh pr merge --squash --delete-branch", feature_repo)
        )
        self.assertIn("GF301", denied["permissionDecisionReason"])

    def test_non_github_and_no_remote_skip_pr_rules_but_keep_local_git_rules(self) -> None:
        repo = self.sandbox.make_repo("nongh-remote", "feature/local-only")
        self.sandbox.git_at(repo, "remote", "set-url", "origin", "https://gitlab.com/acme/repo.git")
        self.assert_allowed(
            self.sandbox.run_hook('gh pr create --base main --body "no issue"', repo)
        )
        self.assert_allowed(
            self.sandbox.run_hook("gh pr merge --merge --delete-branch", repo)
        )
        self.assert_denied(self.sandbox.run_hook('git commit -m "bad message"', repo))
        self.assert_denied(self.sandbox.run_hook("git push origin HEAD:main", repo))
        self.assert_denied(self.sandbox.run_hook("git push --delete origin feature/x", repo))

        local_repo = self.sandbox.make_repo("no-remote-repo", "feature/no-remote")
        self.sandbox.git_at(local_repo, "remote", "remove", "origin")
        self.assert_allowed(
            self.sandbox.run_hook('gh pr create --base main --body "no issue"', local_repo)
        )
        self.assert_denied(self.sandbox.run_hook('git commit -m "bad"', local_repo))

    def test_missing_gh_binary_does_not_break_git_or_gh_checks(self) -> None:
        feature_repo = self.sandbox.make_repo("no-gh-bin", "feature/no-gh-bin")
        self.assert_allowed(
            self.sandbox.run_hook(
                'gh pr create --base develop --body "Closes #5"', feature_repo, strip_gh=True
            )
        )
        self.assert_denied(
            self.sandbox.run_hook(
                'gh pr create --base develop --body "missing"', feature_repo, strip_gh=True
            )
        )
        self.assert_denied(
            self.sandbox.run_hook("git push origin HEAD:main", feature_repo, strip_gh=True)
        )
        self.assert_denied(
            self.sandbox.run_hook('git commit -m "bad"', feature_repo, strip_gh=True)
        )


class PreToolUseStagedPythonLintTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected allow stdout: {proc.stdout}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        return data

    def test_staged_bad_python_blocks_commit_and_fixed_restaged_allows(self) -> None:
        repo = self.sandbox.make_repo("py-staged-bad", "feature/ast-check")
        bad_source = "def free_function(x):\n    return x + 1\n"
        (repo / "bad.py").write_text(bad_source, encoding="utf-8")
        self.sandbox.git_at(repo, "add", "bad.py")

        command = 'git commit -m "feat: add module"'
        denied = self.assert_denied(self.sandbox.run_hook(command, repo))
        reason = denied["permissionDecisionReason"]
        self.assertIn("PY101", reason)
        self.assertIn("bad.py:", reason)

        fixed_source = "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Value:\n    number: int\n"
        (repo / "bad.py").write_text(fixed_source, encoding="utf-8")
        self.assert_denied(self.sandbox.run_hook(command, repo))

        self.sandbox.git_at(repo, "add", "bad.py")
        self.assert_allowed(self.sandbox.run_hook(command, repo))

    def test_staged_py201_inheritance_violation_reports_code(self) -> None:
        repo = self.sandbox.make_repo("py201-staged", "feature/py201-check")
        (repo / "base_mod.py").write_text(
            "class Parent:\n    def run(self):\n        return 1\n", encoding="utf-8"
        )
        (repo / "child_mod.py").write_text(
            "from base_mod import Parent\n\n\nclass Child(Parent):\n    pass\n", encoding="utf-8"
        )
        self.sandbox.git_at(repo, "add", "base_mod.py", "child_mod.py")
        denied = self.assert_denied(
            self.sandbox.run_hook('git commit -m "feat: add classes"', repo)
        )
        reason = denied["permissionDecisionReason"]
        self.assertIn("PY201", reason)
        self.assertIn("child_mod.py:", reason)

    def test_unstaged_dirty_py_and_non_py_staged_do_not_block_commit(self) -> None:
        repo = self.sandbox.make_repo("py-unstaged-dirty", "feature/clean-index")
        (repo / "tracked.py").write_text(
            "from dataclasses import dataclass\n\n\n@dataclass(frozen=True)\nclass Item:\n    value: int\n",
            encoding="utf-8",
        )
        self.sandbox.git_at(repo, "add", "tracked.py")
        self.sandbox.git_at(repo, "commit", "-m", "feat: tracked clean file")

        (repo / "tracked.py").write_text("def dirty_free(x):\n    return x\n", encoding="utf-8")
        (repo / "untracked_bad.py").write_text("def also_bad():\n    pass\n", encoding="utf-8")
        (repo / "notes.txt").write_text("plain notes\n", encoding="utf-8")
        self.sandbox.git_at(repo, "add", "notes.txt")

        self.assert_allowed(self.sandbox.run_hook('git commit -m "feat: docs notes"', repo))

    def test_git_dash_c_commit_lints_target_repo_index_only_on_commit(self) -> None:
        repo_clean = self.sandbox.make_repo("lint-clean-repo", "feature/clean-repo")
        repo_bad = self.sandbox.make_repo("lint-bad-repo", "feature/bad-index")
        (repo_bad / "bad_target.py").write_text("def bad_target():\n    pass\n", encoding="utf-8")
        self.sandbox.git_at(repo_bad, "add", "bad_target.py")

        self.assert_allowed(self.sandbox.run_hook("git status", repo_bad))
        self.assert_denied(
            self.sandbox.run_hook(f'git -C "{repo_bad}" commit -m "feat: cross commit"', repo_clean)
        )
        self.assert_allowed(
            self.sandbox.run_hook(f'git -C "{repo_clean}" commit -m "feat: clean commit"', repo_bad)
        )


class PreToolUseFallbackAndSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sandbox = HookSandbox(Path(self.tmp.name))
        self.sandbox.setup()

    def assert_allowed(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        self.assertEqual("", proc.stdout.strip(), f"unexpected allow stdout: {proc.stdout}")
        self.assertEqual("", proc.stderr, f"unexpected stderr: {proc.stderr}")

    def assert_denied(self, proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        self.assertEqual(0, proc.returncode, f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual("deny", data.get("permissionDecision"))
        return data

    def test_master_branch_repo_never_renamed_or_main_created(self) -> None:
        repo = self.sandbox.make_repo("master-repo", "master")
        branches_before = self.sandbox.git_at(repo, "branch", "--format=%(refname:short)")
        head_before = self.sandbox.git_at(repo, "symbolic-ref", "HEAD")
        config_before = self.sandbox.git_at(repo, "config", "--local", "--list")

        commands = (
            "git status",
            'git commit -m "feat: work on master"',
            "git push origin HEAD:refs/heads/master",
            "git push origin HEAD:main",
        )
        for command in commands:
            with self.subTest(command=command):
                self.sandbox.run_hook(command, repo)
        self.assert_allowed(self.sandbox.run_hook("git log", repo))

        self.assertEqual(
            branches_before,
            self.sandbox.git_at(repo, "branch", "--format=%(refname:short)"),
        )
        self.assertEqual("master", self.sandbox.git_at(repo, "branch", "--format=%(refname:short)").splitlines()[0])
        self.assertEqual(head_before, self.sandbox.git_at(repo, "symbolic-ref", "HEAD"))
        self.assertEqual(config_before, self.sandbox.git_at(repo, "config", "--local", "--list"))
        branches = branches_before.splitlines()
        self.assertNotIn("main", branches)
        self.assertNotIn("develop", branches)

    def test_fail_open_on_non_bash_malformed_and_non_git_commands(self) -> None:
        repo = self.sandbox.make_repo("fail-open", "main")
        self.assert_allowed(
            self.sandbox.run_hook('git commit -m "feat: x"', repo, tool_name="Read")
        )
        self.assert_allowed(
            self.sandbox.run_hook('git commit -m "feat: x"', repo, extra_payload={"tool_input": None})
        )
        self.assert_allowed(self.sandbox.run_hook("", repo))

        non_git = self.sandbox.base / "plain-dir"
        non_git.mkdir()
        self.assert_allowed(self.sandbox.run_hook('git commit -m "feat: outside"', non_git))
        self.assert_allowed(
            self.sandbox.run_hook('git -C /nonexistent-dir-xyz commit -m "feat: x"', repo)
        )

        env = dict(os.environ)
        env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
        env["CLAUDE_CONFIG_DIR"] = str(self.sandbox.config_dir)
        proc = subprocess.run(
            [sys.executable, str(HOOK_ENTRY)],
            input="not valid json {{{",
            text=True,
            capture_output=True,
            cwd=self.sandbox.base,
            env=env,
            timeout=10,
        )
        self.assert_allowed(proc)

    def test_subdirectory_cwd_and_attached_dash_c_and_am_flags(self) -> None:
        repo = self.sandbox.make_repo("subdir-cwd", "feature/sub-cwd")
        subdir = repo / "deep" / "inner"
        subdir.mkdir(parents=True)
        self.assert_allowed(self.sandbox.run_hook('git commit -am "feat: subdir commit"', subdir))

        repo_main = self.sandbox.make_repo("dir with space main", "main")
        self.assert_denied(
            self.sandbox.run_hook(f'git -C"{repo_main}" commit -m "feat: attached C"', repo)
        )
        self.assert_denied(self.sandbox.run_hook('git commit -am "bad message"', repo_main))

    def test_settings_hash_unchanged_across_all_deny_paths_and_no_repo_writes(self) -> None:
        repo = self.sandbox.make_repo("no-writes", "main")
        (repo / "bad.py").write_text("def bad_free():\n    pass\n", encoding="utf-8")
        self.sandbox.git_at(repo, "add", "bad.py")
        settings_before = self.sandbox.settings_sha256()
        status_before = self.sandbox.git_at(repo, "status", "--porcelain")

        commands = (
            'git commit -m "feat: staged bad py"',
            "git push origin HEAD:main",
            "git push --delete origin feature/x",
            'gh pr create --base develop --body "no link"',
            "gh pr merge --merge",
        )
        feature_repo = self.sandbox.make_repo("no-writes-feat", "feature/no-writes")
        feature_status_before = self.sandbox.git_at(feature_repo, "status", "--porcelain")

        for command in commands:
            target = repo if command in commands[:3] else feature_repo
            self.sandbox.run_hook(command, target)
        self.sandbox.run_hook('git commit -m "feat: ok" -m "body"', feature_repo)

        self.assertEqual(settings_before, self.sandbox.settings_sha256())
        self.assertEqual(
            status_before, self.sandbox.git_at(repo, "status", "--porcelain")
        )
        self.assertEqual(
            feature_status_before, self.sandbox.git_at(feature_repo, "status", "--porcelain")
        )
        self.assertFalse((repo / "gitflow.toml").exists())
        self.assertFalse((repo / "python-rules.toml").exists())
        self.assertFalse((repo / "CLAUDE.md").exists())
        self.assertFalse((repo / ".claude").exists())


if __name__ == "__main__":
    unittest.main()
