from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_init_end_to_end import E2ERepoSandbox, PLUGIN_ROOT


class InitCliTest(unittest.TestCase):
    def run_cli(self, sandbox: E2ERepoSandbox, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "cli.py"), "init", *args],
            cwd=str(sandbox.root),
            env=sandbox.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_cli_success_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            proc = self.run_cli(sandbox, ["--root", str(sandbox.root)])
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("init 完成", proc.stdout)
            self.assertIn("develop", proc.stdout)

            proc2 = self.run_cli(sandbox, ["--root", str(sandbox.root)])
            self.assertEqual(0, proc2.returncode, proc2.stderr)
            self.assertEqual(2, len(sandbox.read_state()["rulesets"]))

    def test_cli_default_cwd_and_help_and_existing_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "init"],
                cwd=str(sandbox.root),
                env=sandbox.env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)

            help_proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "init", "--help"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, help_proc.returncode)
            for flag in ("--root", "--timeout", "--confirm-master"):
                self.assertIn(flag, help_proc.stdout)
            self.assertIn("2", help_proc.stdout)
            self.assertIn("0", help_proc.stdout)
            self.assertIn("1", help_proc.stdout)
            self.assertIn("Exit codes", help_proc.stdout)

            py_proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "pythonlint", "--root", str(PLUGIN_ROOT)],
                cwd=str(PLUGIN_ROOT),
                env=sandbox.env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, py_proc.returncode, py_proc.stderr)

    def test_cli_non_git_root_and_invalid_timeout_return_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp) / "git-fixture", "main")
            non_git = Path(tmp) / "plain-dir"
            non_git.mkdir()
            proc = self.run_cli(sandbox, ["--root", str(non_git)])
            self.assertEqual(2, proc.returncode, proc.stderr)
            self.assertIn("git", proc.stderr.lower())

            proc_timeout = self.run_cli(sandbox, ["--root", str(sandbox.root), "--timeout", "0"])
            self.assertEqual(2, proc_timeout.returncode, proc_timeout.stderr)

            proc_neg = self.run_cli(sandbox, ["--root", str(sandbox.root), "--timeout", "-5"])
            self.assertEqual(2, proc_neg.returncode, proc_neg.stderr)

    def test_cli_non_github_remote_and_auth_failure_return_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            sandbox.git_at(sandbox.root, "remote", "set-url", "origin", "https://gitlab.com/acme/demo.git")
            proc = self.run_cli(sandbox, [])
            self.assertEqual(1, proc.returncode)
            self.assertIn("GitHub", proc.stderr)

            sandbox.git_at(sandbox.root, "remote", "set-url", "origin", "https://github.com/acme/demo.git")
            state = sandbox.read_state()
            state["auth_ok"] = False
            sandbox.write_state(state)
            proc_auth = self.run_cli(sandbox, [])
            self.assertEqual(1, proc_auth.returncode)
            self.assertIn("auth", proc_auth.stderr.lower() + proc_auth.stderr)

    def test_cli_rulesets_403_then_fix_reruns_without_duplicate_issue_or_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            state = sandbox.read_state()
            state["rulesets_403"] = True
            sandbox.write_state(state)
            proc = self.run_cli(sandbox, [])
            self.assertEqual(1, proc.returncode)
            self.assertIn("Administration", proc.stderr)
            self.assertIn("rulesets", proc.stderr)

            state = sandbox.read_state()
            self.assertEqual(1, len(state["issues"]))
            self.assertEqual(1, len(state["pulls"]))
            state["rulesets_403"] = False
            sandbox.write_state(state)
            sandbox.clear_gh_log()

            proc2 = self.run_cli(sandbox, [])
            self.assertEqual(0, proc2.returncode, proc2.stderr)
            gh_log = sandbox.read_gh_log()
            self.assertFalse(any(i["args"][:2] == ["issue", "create"] for i in gh_log))
            self.assertFalse(any(i["args"][:2] == ["pr", "create"] for i in gh_log))
            self.assertEqual(2, len(sandbox.read_state()["rulesets"]))

    def test_cli_master_branch_confirm_flow_never_renames_or_creates_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "master")
            master_sha = sandbox.bare_rev("refs/heads/master")

            proc = self.run_cli(sandbox, [])
            self.assertEqual(1, proc.returncode)
            self.assertIn("master", proc.stderr)
            self.assertIn("--confirm-master", proc.stderr)
            self.assertFalse(sandbox.bare_has_branch("main"))
            self.assertFalse(sandbox.bare_has_branch("develop"))

            proc2 = self.run_cli(sandbox, ["--confirm-master"])
            self.assertEqual(0, proc2.returncode, proc2.stderr)
            self.assertFalse(sandbox.bare_has_branch("main"))
            self.assertTrue(sandbox.bare_has_branch("master"))
            self.assertTrue(sandbox.bare_has_branch("develop"))
            self.assertEqual(master_sha, sandbox.bare_rev("refs/heads/master"))
            self.assertEqual("develop", sandbox.read_state()["pulls"]["1"]["baseRefName"])
            rulesets = sandbox.read_state()["rulesets"]
            by_name = {item["name"]: item for item in rulesets.values()}
            protect = by_name["protect-main-develop"]
            self.assertEqual(
                ["refs/heads/master", "refs/heads/develop"],
                protect["conditions"]["ref_name"]["include"],
            )
            restrict = by_name["restrict-branch-creation"]
            excludes = restrict["conditions"]["ref_name"]["exclude"]
            self.assertIn("refs/heads/master", excludes)
            self.assertIn("refs/heads/develop", excludes)
            self.assertNotIn("refs/heads/main", excludes)
            self.assertFalse(any("worktree" in item for item in excludes))
            for workflow_rel in (
                ".github/workflows/git-flow-lint.yml",
                ".github/workflows/issue-branch-lifecycle.yml",
            ):
                proc_wf = subprocess.run(
                    ["git", "--git-dir", str(sandbox.bare), "show", f"develop:{workflow_rel}"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("branches: [master, develop]", proc_wf.stdout)
            # Master without confirmation still never creates main and rulesets stay master-based.
            self.assertFalse(sandbox.bare_has_branch("main"))

            default_sandbox = E2ERepoSandbox(Path(tmp) / "default-main", "main")
            self.assertEqual(0, self.run_cli(default_sandbox, ["--root", str(default_sandbox.root)]).returncode)
            default_rules = default_sandbox.read_state()["rulesets"]
            default_by_name = {item["name"]: item for item in default_rules.values()}
            self.assertEqual(
                ["refs/heads/main", "refs/heads/develop"],
                default_by_name["protect-main-develop"]["conditions"]["ref_name"]["include"],
            )
            self.assertIn(
                "refs/heads/main",
                default_by_name["restrict-branch-creation"]["conditions"]["ref_name"]["exclude"],
            )

    def test_cli_check_failure_returns_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = E2ERepoSandbox(Path(tmp), "main")
            state = sandbox.read_state()
            state["pr_checks_mode"] = "fail"
            sandbox.write_state(state)
            proc = self.run_cli(sandbox, ["--timeout", "5"])
            self.assertEqual(1, proc.returncode)
            self.assertIn("git-flow", proc.stderr)

    def test_init_skill_frontmatter_and_guidance(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "init" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        _, raw_fm, body = text.split("---\n", 2)
        fields = {}
        for line in raw_fm.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                fields[k.strip()] = v.strip()
        self.assertEqual("init", fields.get("name"))
        self.assertEqual("true", fields.get("disable-model-invocation"))
        self.assertTrue(fields.get("description"))
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init', body)
        self.assertIn("--root", body)
        self.assertIn("--confirm-master", body)
        self.assertIn("master", body)
        self.assertIn("--delete-branch", body)
        self.assertIn("$ARGUMENTS", body)
        self.assertNotIn("not wired yet", body)
        self.assertNotIn("Do not modify target repository", body)


if __name__ == "__main__":
    unittest.main()
