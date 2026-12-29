"""Integration tests running rendered CI runner scripts via real python3 and fake gh."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from adapters.ci_assets import CiAssetCatalog

ROOT = Path(__file__).resolve().parents[1]
RUNNER_DIR_REL = ".github/sagittarius"
PR_LINT_REL = f"{RUNNER_DIR_REL}/pr_lint.py"
LIFECYCLE_REL = f"{RUNNER_DIR_REL}/lifecycle.py"


class GitAssetSandbox:
    """A temporary git repository with rendered CI assets and no Makefile or root config."""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.bin_dir = self.root / "fakebin"
        self.bin_dir.mkdir()

    def cleanup(self) -> None:
        self.tmp.cleanup()

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=self.root,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"git {args} failed: {proc.stderr}")
        return proc

    def commit_all(self, message: str) -> str:
        self.git("add", "-A")
        self.git(
            "-c", "commit.gpgsign=false",
            "-c", "user.name=Sandbox Tester",
            "-c", "user.email=sandbox@example.com",
            "commit", "-q", "--allow-empty", "-m", message,
        )
        return self.git("rev-parse", "HEAD").stdout.strip()

    def init_repo(self, render_assets: bool = True) -> None:
        self.git("init", "-q", "-b", "main")
        (self.root / "README.md").write_text("sandbox\n", encoding="utf-8")
        if render_assets:
            for rel, content in CiAssetCatalog().target_files().items():
                target = self.root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        self.commit_all("chore: initial commit")
        self.git("branch", "develop")
        develop_sha = self.git("rev-parse", "develop").stdout.strip()
        self.git("update-ref", "refs/remotes/origin/develop", develop_sha)
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "main").stdout.strip())
        # Decoy root config must be completely ignored by runner scripts.
        (self.root / "gitflow.toml").write_text("broken [ decoy TOML = {{{\n", encoding="utf-8")
        (self.root / "python-rules.toml").write_text("checks = 'decoy'\n", encoding="utf-8")

    def make_branch(self, name: str, from_ref: str, subject: str, extra_commits: list[str] | None = None) -> None:
        self.git("checkout", "-q", "-B", name, from_ref)
        (self.root / "change.txt").write_text(subject + "\n", encoding="utf-8")
        self.commit_all(subject)
        for msg in extra_commits or []:
            self.commit_all(msg)

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("CLAUDE_PLUGIN_ROOT", None)
        env["PATH"] = str(self.bin_dir) + os.pathsep + env.get("PATH", "")
        for key, value in (extra or {}).items():
            env[key] = value
        return env

    def run_script(
        self,
        rel_script: str,
        args: list[str] | None = None,
        env_extra: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(self.root / rel_script), *(args or [])]
        if cwd is None:
            cwd = self.root
        return subprocess.run(
            command,
            cwd=cwd,
            env=self.env(env_extra),
            text=True,
            capture_output=True,
            timeout=60,
        )


class PrLintRunnerIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = GitAssetSandbox()
        self.box.init_repo()
        self.addCleanup(self.box.cleanup)

    def run_pr(self, head: str, base: str, body: str, extra: dict[str, str] | None = None, cwd: Path | None = None, args_prefix: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        merged_env = {"PR_BODY": body}
        merged_env.update(extra or {})
        args = ["--head", head, "--base", base]
        if args_prefix is not None:
            args = args_prefix
        return self.box.run_script(PR_LINT_REL, args=args, env_extra=merged_env, cwd=cwd)

    def test_valid_feature_pr_passes_from_subdirectory_without_plugin_env(self) -> None:
        self.box.make_branch("feature/issue-42-login", "develop", "feat(login): add login form")
        rc = self.run_pr(
            "feature/issue-42-login",
            "develop",
            'Closes #42\nImplements "login" safely with $(echo literal).',
            cwd=self.box.root / ".github",
        )
        self.assertEqual(0, rc.returncode, rc.stderr)
        self.assertIn("git-flow lint: OK", rc.stdout)
        self.assertFalse((self.box.root / "Makefile").exists())

    def test_env_fallback_head_base_and_explicit_root(self) -> None:
        self.box.make_branch("feature/issue-43-cache", "develop", "fix(cache): handle miss")
        rc = self.box.run_script(
            PR_LINT_REL,
            args=["--root", str(self.box.root)],
            env_extra={
                "HEAD_BRANCH": "feature/issue-43-cache",
                "BASE_BRANCH": "develop",
                "PR_BODY": "Fixes #43",
            },
            cwd=self.box.root / "adapters" if (self.box.root / "adapters").exists() else self.box.root,
        )
        self.assertEqual(0, rc.returncode, rc.stderr)

    def test_branch_name_target_issue_link_and_commit_violations(self) -> None:
        self.box.make_branch("random-branch", "develop", "bad subject.")
        rc = self.run_pr("random-branch", "develop", "no issue reference here")
        self.assertEqual(1, rc.returncode, rc.stdout + rc.stderr)
        self.assertIn("GF102", rc.stderr)
        self.assertIn("GF401", rc.stderr)
        self.assertIn("GF201", rc.stderr)
        self.assertEqual(1, rc.stderr.count("must link an issue"), rc.stderr)

        self.box.make_branch("feature/issue-1-wrong-base", "develop", "feat(x): fine header")
        wrong_base = self.run_pr("feature/issue-1-wrong-base", "main", "Closes #1")
        self.assertEqual(1, wrong_base.returncode)
        self.assertIn("GF104", wrong_base.stderr)

        self.box.make_branch("feature/issue-2-bad", "develop", "feat(scope): trailing period.")
        period_rc = self.run_pr("feature/issue-2-bad", "develop", "Closes #2")
        self.assertEqual(1, period_rc.returncode)
        self.assertIn("GF204", period_rc.stderr)

        self.box.make_branch("feature/issue-3-bad", "develop", "wip: not a type")
        type_rc = self.run_pr("feature/issue-3-bad", "develop", "Closes #3")
        self.assertEqual(1, type_rc.returncode)
        self.assertIn("GF201", type_rc.stderr)

    def test_release_hotfix_and_sync_prs_flow_rules(self) -> None:
        self.box.make_branch("release/1.2.3", "develop", "chore(release): 1.2.3")
        rel = self.run_pr("release/1.2.3", "main", "Closes #12")
        self.assertEqual(0, rel.returncode, rel.stderr)

        self.box.make_branch("hotfix/1.2.4", "main", "fix: crash on startup")
        hot = self.run_pr("hotfix/1.2.4", "main", "Resolves: #12")
        self.assertEqual(0, hot.returncode, hot.stderr)

        # main -> develop sync: non-conventional commits in range are allowed, URL link suffices.
        self.box.make_branch("main", "main", "sync develop content without conventional header")
        self.box.git("update-ref", "refs/remotes/origin/main", self.box.git("rev-parse", "main").stdout.strip())
        sync_ok = self.run_pr(
            "main",
            "develop",
            "Sync main into develop. Refs https://github.com/owner/repo/issues/12",
        )
        self.assertEqual(0, sync_ok.returncode, sync_ok.stderr)

        sync_missing_link = self.run_pr("main", "develop", "Sync main into develop. Refs #12")
        self.assertEqual(1, sync_missing_link.returncode)
        self.assertIn("GF401", sync_missing_link.stderr)

        main_to_main = self.run_pr("main", "main", "Closes #12")
        self.assertEqual(1, main_to_main.returncode)

        protected_head = self.run_pr("develop", "main", "Closes #12")
        self.assertEqual(1, protected_head.returncode)

    def test_exit_code_2_for_usage_git_and_missing_config_errors(self) -> None:
        self.box.make_branch("feature/issue-50-errors", "develop", "feat: valid header")

        bad_range = self.box.run_script(
            PR_LINT_REL,
            args=["--head", "feature/issue-50-errors", "--base", "develop", "--range", "no-such-ref..HEAD"],
            env_extra={"PR_BODY": "Closes #50"},
        )
        self.assertEqual(2, bad_range.returncode, bad_range.stderr)

        dash_range = self.box.run_script(
            PR_LINT_REL,
            args=["--head", "feature/issue-50-errors", "--base", "develop", "--range", "--all"],
            env_extra={"PR_BODY": "Closes #50"},
        )
        self.assertEqual(2, dash_range.returncode)

        missing_base = self.box.run_script(
            PR_LINT_REL,
            args=["--head", "feature/issue-50-errors"],
            env_extra={"PR_BODY": "Closes #50"},
        )
        self.assertEqual(2, missing_base.returncode)

        no_config_flag = self.box.run_script(
            PR_LINT_REL,
            args=["--config", str(self.box.root / "config" / "gitflow.toml"), "--head", "feature/issue-50-errors", "--base", "develop"],
            env_extra={"PR_BODY": "Closes #50"},
        )
        self.assertEqual(2, no_config_flag.returncode)

        with tempfile.TemporaryDirectory() as outside:
            outside_rc = subprocess.run(
                [sys.executable, str(self.box.root / PR_LINT_REL), "--head", "feature/issue-50-errors", "--base", "develop"],
                cwd=outside,
                env=self.box.env({"PR_BODY": "Closes #50"}),
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(2, outside_rc.returncode, outside_rc.stderr)

        bundled = self.box.root / RUNNER_DIR_REL / "gitflow.toml"
        hidden = self.box.root / RUNNER_DIR_REL / "gitflow.toml.bak"
        bundled.rename(hidden)
        try:
            missing_cfg = self.run_pr("feature/issue-50-errors", "develop", "Closes #50")
            self.assertEqual(2, missing_cfg.returncode, missing_cfg.stderr)
        finally:
            hidden.rename(bundled)

    def test_pr_body_metacharacters_never_reach_a_shell(self) -> None:
        self.box.make_branch("feature/issue-60-safe", "develop", "feat: safe handling")
        s1 = self.box.root / "pwned-one"
        s2 = self.box.root / "pwned-two"
        s3 = self.box.root / "pwned-three"
        body = (
            f"Closes #60\n"
            f"$(touch {s1})\n"
            f"`touch {s2}`\n"
            f'"; touch {s3}; echo "'
        )
        rc = self.run_pr("feature/issue-60-safe", "develop", body)
        self.assertEqual(0, rc.returncode, rc.stderr)
        self.assertFalse(s1.exists())
        self.assertFalse(s2.exists())
        self.assertFalse(s3.exists())


FAKE_GH_SCRIPT = '''#!/usr/bin/env python3
import json
import os
import sys
from urllib.parse import unquote

LOG_PATH = __LOG_PATH__
STATE_PATH = __STATE_PATH__


def load_world():
    with open(STATE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def save_world(world):
    with open(STATE_PATH, "w", encoding="utf-8") as handle:
        json.dump(world, handle)


def option_value(args, flag):
    if flag in args:
        index = args.index(flag)
        if index + 1 < len(args):
            return args[index + 1]
    return None


def main():
    argv = sys.argv[1:]
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": argv, "token": os.environ.get("GH_TOKEN")}) + "\\n")
    world = load_world()
    failures = set(world.get("failures", []))

    if argv[:2] == ["repo", "view"]:
        print(world["repo"])
        return 0

    if argv[:2] == ["pr", "view"]:
        if "pr_view" in failures:
            print("simulated pr view outage", file=sys.stderr)
            return 1
        number = int(argv[2])
        found = next((p for p in world["prs"] if p["number"] == number), None)
        if found is None:
            return 1
        print(json.dumps(found))
        return 0

    if argv[:2] == ["pr", "list"]:
        if "pr_list" in failures:
            print("HTTP 502 Bad Gateway", file=sys.stderr)
            return 1
        state_filter = option_value(argv, "--state")
        head_filter = option_value(argv, "--head")
        limit = int(option_value(argv, "--limit") or "1000")
        items = list(world["prs"])
        if state_filter == "open":
            items = [p for p in items if p["state"] == "OPEN"]
        if head_filter is not None:
            items = [p for p in items if p.get("headRefName") == head_filter]
        print(json.dumps(items[:limit]))
        return 0

    if argv[:2] == ["issue", "view"]:
        if "issue_view" in failures:
            print("simulated issue view outage", file=sys.stderr)
            return 1
        number = argv[2]
        if number not in world["issues"]:
            return 1
        print(world["issues"][number])
        return 0

    if argv[:2] == ["issue", "close"]:
        if "issue_close" in failures:
            print("simulated permission denied on issue close", file=sys.stderr)
            return 1
        number = argv[2]
        comment = option_value(argv, "--comment")
        world["issues"][number] = "CLOSED"
        world["closed_args"].append({"number": number, "comment": comment})
        save_world(world)
        return 0

    if argv[:2] == ["issue", "comment"]:
        number = int(argv[2])
        body = option_value(argv, "--body")
        world["comments"].append({"number": number, "body": body})
        save_world(world)
        return 0

    if argv and argv[0] == "api":
        method = "GET"
        if "-X" in argv:
            method = argv[argv.index("-X") + 1]
        endpoint = next((a for a in argv[1:] if a.startswith("repos/")), "")

        if endpoint.endswith("/branches") or "/branches?" in endpoint:
            if "list_branches" in failures:
                print("HTTP 502 on branches", file=sys.stderr)
                return 1
            for name in sorted(world["branches"]):
                print(name)
            return 0

        if method == "POST" and endpoint.endswith("/git/refs"):
            if "restore_branch" in failures:
                print("simulated ref creation failure", file=sys.stderr)
                return 1
            fields = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-f"]
            ref = next(f[len("ref="):] for f in fields if f.startswith("ref="))
            sha = next(f[len("sha="):] for f in fields if f.startswith("sha="))
            branch = ref.removeprefix("refs/heads/")
            world["branches"][branch] = sha
            world["restored"].append([branch, sha])
            save_world(world)
            print("{}")
            return 0

        if method == "DELETE" and "/git/refs/heads/" in endpoint:
            if "delete_branch" in failures:
                print("simulated ref deletion failure", file=sys.stderr)
                return 1
            branch = unquote(endpoint.split("/git/refs/heads/", 1)[1])
            world["branches"].pop(branch, None)
            world["deleted"].append(branch)
            save_world(world)
            return 0

        if "/commits/" in endpoint:
            branch = unquote(endpoint.split("/commits/", 1)[1])
            if branch not in world["branches"]:
                return 1
            print(world["branches"][branch])
            return 0

        if "/branches/" in endpoint:
            branch = unquote(endpoint.split("/branches/", 1)[1])
            if branch not in world["branches"]:
                return 1
            print(branch)
            return 0

        if "/comments" in endpoint:
            number = int(endpoint.split("/issues/", 1)[1].split("/comments", 1)[0])
            for item in world["comments"]:
                if item["number"] == number:
                    print(item["body"])
            return 0

    print("unhandled fake gh argv: " + repr(argv), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''


class LifecycleRunnerIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = GitAssetSandbox()
        self.box.init_repo()
        self.addCleanup(self.box.cleanup)
        self.state_path = self.box.root / "fake-gh-world.json"
        self.log_path = self.box.root / "fake-gh-calls.jsonl"
        script = (
            FAKE_GH_SCRIPT
            .replace("__LOG_PATH__", repr(str(self.log_path)))
            .replace("__STATE_PATH__", repr(str(self.state_path)))
        )
        gh_bin = self.box.bin_dir / "gh"
        gh_bin.write_text(script, encoding="utf-8")
        gh_bin.chmod(0o755)

    def write_world(self, issues: dict[int, str], prs: list[dict], branches: dict[str, str], failures: list[str] | None = None) -> None:
        world = {
            "repo": "owner/repo",
            "issues": {str(k): v for k, v in issues.items()},
            "prs": prs,
            "branches": branches,
            "comments": [],
            "deleted": [],
            "restored": [],
            "closed_args": [],
            "failures": failures or [],
        }
        self.state_path.write_text(json.dumps(world), encoding="utf-8")
        if self.log_path.exists():
            self.log_path.unlink()

    def load_world(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def calls(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def make_pr(self, number: int, head: str, body: str, state: str = "MERGED", merged: bool = True, sha: str | None = None) -> dict:
        return {
            "number": number,
            "headRefName": head,
            "headRefOid": sha or f"sha-{number}",
            "baseRefName": "develop",
            "body": body,
            "state": state,
            "mergedAt": "2026-12-30T00:00:00Z" if merged else None,
            "isCrossRepository": False,
        }

    def run_event(self, env_extra: dict[str, str], args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        base_env = {
            "GH_TOKEN": "test-gh-token-xyz",
            "GITHUB_REPOSITORY": "owner/repo",
            "EVENT_NAME": "",
            "PR_NUMBER": "",
            "ISSUE_NUMBER": "",
            "DELETED_REF": "",
            "DELETED_REF_TYPE": "",
        }
        base_env.update(env_extra)
        return self.box.run_script(LIFECYCLE_REL, args=args, env_extra=base_env)

    def test_merged_pr_event_closes_issue_deletes_short_branch_and_inherits_token(self) -> None:
        pr = self.make_pr(10, "feature/issue-7-ci", "Closes #7")
        self.write_world({7: "OPEN"}, [pr], {"feature/issue-7-ci": "sha-10", "develop": "base-sha", "support/1.x": "sup-sha"})

        rc = self.run_event({"EVENT_NAME": "pull_request", "PR_NUMBER": "10"})
        self.assertEqual(0, rc.returncode, rc.stderr)

        world = self.load_world()
        self.assertEqual("CLOSED", world["issues"]["7"])
        self.assertEqual(["feature/issue-7-ci"], world["deleted"])
        self.assertNotIn("feature/issue-7-ci", world["branches"])
        self.assertIn("develop", world["branches"])
        self.assertIn("support/1.x", world["branches"])
        self.assertTrue(any("branch-lifecycle:deleted:feature/issue-7-ci" in c["body"] for c in world["comments"]))
        self.assertTrue(world["closed_args"][0]["comment"].startswith("Closed automatically"))

        calls = self.calls()
        self.assertTrue(calls)
        for entry in calls:
            self.assertEqual("test-gh-token-xyz", entry["token"])
            self.assertIsInstance(entry["argv"], list)
        close_calls = [c["argv"] for c in calls if c["argv"][:2] == ["issue", "close"]]
        self.assertEqual(1, len(close_calls))
        self.assertEqual(world["closed_args"][0]["comment"], close_calls[0][close_calls[0].index("--comment") + 1])

    def test_issue_closed_event_cleans_only_fully_closed_bound_branches(self) -> None:
        mixed_pr = self.make_pr(20, "feature/issue-8-mixed", "Closes #8\nCloses #9", state="MERGED")
        mixed_pr["mergedAt"] = "2026-01-01T00:00:00Z"
        self.write_world(
            {8: "CLOSED", 9: "OPEN"},
            [mixed_pr],
            {
                "feature/issue-8-done": "tip-a",
                "feature/issue-8-mixed": "sha-20",
                "support/1.x": "tip-s",
                "main": "tip-m",
                "develop": "tip-d",
            },
        )
        rc = self.run_event({"EVENT_NAME": "issues", "ISSUE_NUMBER": "8", "PR_NUMBER": ""})
        self.assertEqual(0, rc.returncode, rc.stderr)

        world = self.load_world()
        self.assertIn("feature/issue-8-done", world["deleted"])
        self.assertIn("feature/issue-8-mixed", world["branches"])
        self.assertIn("support/1.x", world["branches"])
        self.assertIn("main", world["branches"])
        self.assertIn("develop", world["branches"])
        self.assertEqual("OPEN", world["issues"]["9"])

    def test_unmerged_closed_pr_leaves_issue_and_branch_alone(self) -> None:
        pr = self.make_pr(12, "feature/unmerged", "Closes #12", state="CLOSED", merged=False)
        self.write_world({12: "OPEN"}, [pr], {"feature/unmerged": "sha-12"})
        rc = self.run_event({"EVENT_NAME": "pull_request", "PR_NUMBER": "12"})
        self.assertEqual(0, rc.returncode, rc.stderr)
        world = self.load_world()
        self.assertEqual("OPEN", world["issues"]["12"])
        self.assertIn("feature/unmerged", world["branches"])
        self.assertEqual([], world["deleted"])

    def test_delete_watchdog_restores_open_issue_branch_and_ignores_tag_and_support(self) -> None:
        pr = self.make_pr(60, "feature/live", "Closes #60", state="OPEN", merged=False, sha="deadbeefcafebabe")
        self.write_world({60: "OPEN"}, [pr], {"develop": "dev-sha"})

        rc = self.run_event(
            {"EVENT_NAME": "delete", "DELETED_REF": "feature/live", "DELETED_REF_TYPE": "branch"}
        )
        self.assertEqual(0, rc.returncode, rc.stderr)
        world = self.load_world()
        self.assertEqual([["feature/live", "deadbeefcafebabe"]], world["restored"])
        self.assertEqual("deadbeefcafebabe", world["branches"]["feature/live"])
        self.assertTrue(any("branch-lifecycle:restored:feature/live:" in c["body"] for c in world["comments"]))

        # Tag deletion and non-short-lived branch deletion do no GitHub writes and zero gh calls.
        for ref, ref_type in (("feature/live", "tag"), ("support/1.x", "branch"), ("main", "branch")):
            self.write_world({60: "OPEN"}, [pr], {})
            rc2 = self.run_event(
                {"EVENT_NAME": "delete", "DELETED_REF": ref, "DELETED_REF_TYPE": ref_type}
            )
            self.assertEqual(0, rc2.returncode, rc2.stderr)
            self.assertEqual([], self.calls())

    def test_sweep_via_schedule_and_dispatch_closes_recent_leftovers_and_restores_missing(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        for event_name in ("schedule", "workflow_dispatch"):
            leftover = self.make_pr(50, "feature/leftover", "Closes #50", sha="tip-50")
            leftover["mergedAt"] = now_iso
            missing = self.make_pr(51, "feature/missing", "Closes #51", state="OPEN", merged=False, sha="tip-51")
            self.write_world(
                {50: "OPEN", 51: "OPEN"},
                [leftover, missing],
                {"feature/leftover": "tip-50", "support/1.x": "s-sha", "develop": "d-sha"},
            )
            rc = self.run_event({"EVENT_NAME": event_name})
            self.assertEqual(0, rc.returncode, rc.stderr)
            world = self.load_world()
            self.assertEqual("CLOSED", world["issues"]["50"])
            self.assertIn("feature/leftover", world["deleted"])
            self.assertEqual("tip-51", world["branches"].get("feature/missing"))
            self.assertIn(["feature/missing", "tip-51"], world["restored"])
            self.assertIn("support/1.x", world["branches"])
            self.assertIn("develop", world["branches"])

    def test_external_strings_and_branch_names_never_shell_execute(self) -> None:
        s1 = self.box.root / "injected-body"
        s2 = self.box.root / "injected-ref"
        body = f"Closes #77\n\"; touch {s1}; #\n$(touch {s1})"
        branch = f"feature/issue-77-`touch {s2}`"
        pr = self.make_pr(77, branch, body, state="OPEN", merged=False, sha="sha-77")
        self.write_world({77: "OPEN"}, [pr], {"develop": "d"})

        # Non-short-lived hostile ref names are ignored by lifecycle without touching GitHub or shell.
        rc = self.run_event(
            {"EVENT_NAME": "delete", "DELETED_REF": branch, "DELETED_REF_TYPE": "branch"}
        )
        self.assertEqual(0, rc.returncode, rc.stderr)
        self.assertFalse(s1.exists())
        self.assertFalse(s2.exists())
        self.assertEqual([], self.load_world()["restored"])
        self.assertEqual([], self.calls())

        # Merged PR body with metacharacters closes issue without shell execution.
        pr2 = self.make_pr(78, "feature/issue-78-safe", f"Closes #78\n`touch {s1}` $(touch {s1})", sha="sha-78")
        self.write_world({78: "OPEN"}, [pr2], {"feature/issue-78-safe": "sha-78"})
        rc2 = self.run_event({"EVENT_NAME": "pull_request", "PR_NUMBER": "78"})
        self.assertEqual(0, rc2.returncode, rc2.stderr)
        self.assertFalse(s1.exists())
        self.assertEqual("CLOSED", self.load_world()["issues"]["78"])

    def test_fail_closed_on_list_outage_and_partial_failure_exit_codes(self) -> None:
        # List PRs failure aborts before any branch deletion.
        pr = self.make_pr(90, "feature/doomed-if-unsafe", "Closes #90")
        self.write_world({90: "CLOSED"}, [pr], {"feature/doomed-if-unsafe": "sha-90"}, failures=["pr_list"])
        rc = self.run_event({"EVENT_NAME": "schedule"})
        self.assertNotEqual(0, rc.returncode)
        world = self.load_world()
        self.assertIn("feature/doomed-if-unsafe", world["branches"])
        self.assertEqual([], world["deleted"])

        # Branches list failure also aborts before any branch deletion.
        self.write_world({90: "CLOSED"}, [pr], {"feature/doomed-if-unsafe": "sha-90"}, failures=["list_branches"])
        rc_b = self.run_event({"EVENT_NAME": "schedule"})
        self.assertNotEqual(0, rc_b.returncode)
        self.assertEqual([], self.load_world()["deleted"])

        # Close issue API failure surfaces exit code 1 and keeps branch.
        pr_open_issue = self.make_pr(91, "feature/keep-on-fail", "Closes #91")
        self.write_world({91: "OPEN"}, [pr_open_issue], {"feature/keep-on-fail": "sha-91"}, failures=["issue_close"])
        rc_c = self.run_event({"EVENT_NAME": "pull_request", "PR_NUMBER": "91"})
        self.assertEqual(1, rc_c.returncode, rc_c.stderr)
        self.assertEqual([], self.load_world()["deleted"])

        # Restore failure surfaces exit code 1.
        pr_live = self.make_pr(92, "feature/unrestorable", "Closes #92", state="OPEN", merged=False, sha="sha-92")
        self.write_world({92: "OPEN"}, [pr_live], {}, failures=["restore_branch"])
        rc_d = self.run_event({"EVENT_NAME": "delete", "DELETED_REF": "feature/unrestorable", "DELETED_REF_TYPE": "branch"})
        self.assertEqual(1, rc_d.returncode, rc_d.stderr)
        self.assertEqual([], self.load_world()["restored"])

    def test_unknown_issue_state_output_blocks_watchdog_restore(self) -> None:
        pr = self.make_pr(95, "feature/uncertain", "Closes #95", state="OPEN", merged=False, sha="sha-95")
        self.write_world({95: "UNEXPECTED_STATE"}, [pr], {})
        rc = self.run_event({"EVENT_NAME": "delete", "DELETED_REF": "feature/uncertain", "DELETED_REF_TYPE": "branch"})
        self.assertEqual(0, rc.returncode, rc.stderr)
        self.assertEqual([], self.load_world()["restored"])

    def test_cli_flags_and_local_repo_fallback_work_without_github_env(self) -> None:
        pr = self.make_pr(96, "feature/cli-flags", "Closes #96", sha="sha-96")
        self.write_world({96: "OPEN"}, [pr], {"feature/cli-flags": "sha-96"})
        rc = self.run_event(
            {"GITHUB_REPOSITORY": "", "GH_TOKEN": "local-token"},
            args=["--pr", "96", "--repo", "owner/repo"],
        )
        self.assertEqual(0, rc.returncode, rc.stderr)
        self.assertIn("feature/cli-flags", self.load_world()["deleted"])
        self.assertTrue(all(c["token"] == "local-token" for c in self.calls()))

        # Missing EVENT_NAME and no flags is a clean usage error (exit 2).
        bad = self.run_event({})
        self.assertEqual(2, bad.returncode)
