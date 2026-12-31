"""Primary-seam CLI tests for `review attach` and `review stop` (Issue #16).

Uses real local git / bare origin + shared FakeGhCli + temp CLAUDE_PLUGIN_DATA and
injects fake Clock/Sleeper ports so bounded observation windows never sleep in real time.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from adapters.cli import main as cli_main
from adapters.process import SubprocessRunner
from adapters.review_cli import ReviewCli
from adapters.review_github import PR_VIEW_FIELDS, GhReviewGateway
from adapters.review_store import FileLoopStateStore
from adapters.secret_gate import FileSecretGateStore
from bootstrap.model import (
    AI_REVIEW_WORKFLOW_REL,
    LIFECYCLE_WORKFLOW_REL,
    LINT_WORKFLOW_REL,
)
from review.model import (
    ALWAYS_COMMAND,
    AttachStopPolicy,
    LoopStatus,
    PauseReason,
    ReviewLoop,
    ReviewPortError,
    ReviewPr,
)
from review.repository import LoopStateStore
from review.use_case import EnsureReviewSubscription
from tests.test_init_end_to_end import E2ERepoSandbox, PLUGIN_ROOT

BOT = "github-actions[bot]"
VIEWER = "octocat"
LABEL = "claude-review:auto"


class FakeClock:
    """Deterministic Clock port returning epoch-style seconds without real time."""

    def __init__(self, start: float = 10_000.0) -> None:
        self.current = start

    def now(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


class RecordingSleeper:
    """Sleeper port advancing FakeClock immediately and recording requested durations."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.advance(seconds)


class ReviewLoopControlSandbox:
    """Composition wrapper over E2ERepoSandbox for attach/stop vertical-slice tests."""

    def __init__(self, tmp: Path) -> None:
        self.sandbox = E2ERepoSandbox(tmp, "main")
        self.clock = FakeClock()
        self.sleeper = RecordingSleeper(self.clock)
        self.git("branch", "develop")
        self.git("switch", "-q", "develop")
        for rel in (LINT_WORKFLOW_REL, LIFECYCLE_WORKFLOW_REL, AI_REVIEW_WORKFLOW_REL):
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("name: workflow\n", encoding="utf-8")
        (self.root / "REVIEW.md").write_text("rule v1", encoding="utf-8")
        self.git("add", ".github", "REVIEW.md")
        self.git("commit", "-q", "-m", "chore: add git flow and review assets on develop")
        self.git("push", "-q", "origin", "develop")
        doc = self.read_doc()
        doc["viewer_login"] = VIEWER
        doc["secrets"] = [{"name": "ANTHROPIC_API_KEY"}]
        self.write_doc(doc)

    @property
    def root(self) -> Path:
        return self.sandbox.root

    @property
    def data_dir(self) -> Path:
        return self.sandbox.data_dir

    @property
    def env(self) -> dict[str, str]:
        return self.sandbox.env

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return self.sandbox.git_at(cwd or self.root, *args)

    def read_doc(self) -> dict:
        return self.sandbox.read_state()

    def write_doc(self, doc: dict) -> None:
        self.sandbox.write_state(doc)

    def gh_log(self) -> list[dict]:
        return self.sandbox.read_gh_log()

    def clear_log(self) -> None:
        self.sandbox.clear_gh_log()

    def gh_write_calls(self) -> list[list[str]]:
        writes: list[list[str]] = []
        for entry in self.gh_log():
            args = entry["args"]
            if not args:
                continue
            if args[0] == "pr" and len(args) >= 2 and args[1] not in ("view", "checks", "list"):
                writes.append(args)
            elif args[0] == "api":
                method = "GET"
                for flag in ("-X", "--method"):
                    if flag in args:
                        idx = args.index(flag)
                        if idx + 1 < len(args):
                            method = args[idx + 1].upper()
                if method != "GET" or "--input" in args:
                    if "graphql" not in args:
                        writes.append(args)
        return writes

    def create_pr(
        self,
        number: int,
        head_branch: str | None = None,
        local_branch: str | None = None,
        switch_to: bool = True,
        draft: bool = False,
        upstream: bool = False,
        cwd: Path | None = None,
        **extra: object,
    ) -> dict:
        work = cwd or self.root
        remote_branch = head_branch or f"feature/issue-{number}-topic"
        local = local_branch or remote_branch
        self.git("switch", "-q", "-c", local, "develop", cwd=work)
        target = work / f"change-{number}.txt"
        target.write_text(f"change {number}\n", encoding="utf-8")
        self.git("add", target.name, cwd=work)
        self.git("commit", "-q", "-m", f"feat: change {number}", cwd=work)
        refspec = f"{local}:refs/heads/{remote_branch}" if local != remote_branch else f"HEAD:refs/heads/{remote_branch}"
        push_args = ("push", "-u", "origin", refspec) if upstream else ("push", "origin", refspec)
        self.git(*push_args, cwd=work)
        if not switch_to:
            self.git("switch", "-q", "develop", cwd=work)
        sha = self.git("rev-parse", f"refs/heads/{local}", cwd=work)
        repo = "acme/demo"
        pr = {
            "number": number,
            "state": "OPEN",
            "url": f"https://github.com/{repo}/pull/{number}",
            "title": f"feat: change {number}",
            "body": f"Closes #{number + 100}",
            "mergedAt": None,
            "headRefName": remote_branch,
            "headRefOid": sha,
            "baseRefName": "develop",
            "headRepositoryNameWithOwner": repo,
            "isCrossRepository": False,
            "isDraft": draft,
            "labels": [],
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "",
            "reviews": [],
            "comments": [],
            "review_threads": [],
        }
        pr.update(extra)
        doc = self.read_doc()
        doc["pulls"][str(number)] = pr
        doc["next_pull"] = max(int(doc.get("next_pull", 1)), number + 1)
        self.write_doc(doc)
        return pr

    def store(self) -> FileLoopStateStore:
        return FileLoopStateStore(self.data_dir)

    def snapshot(self):
        return self.store().snapshot()

    def loop_for(self, session_id: str, pr_number: int) -> ReviewLoop | None:
        return self.snapshot().loop_by_key(f"{session_id}#{pr_number}")

    def marker(self, payload: dict) -> str:
        token = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
        return f"<!-- claude-review-ledger:v1:{token} -->"

    def seed_sticky_ledger(self, pr_number: int, head: str, status: str = "active") -> None:
        body = (
            "<!-- claude-review-summary:v1 -->\n## AI Review Summary\n"
            + self.marker({"version": 1, "round": 1, "last_reviewed_head_sha": head, "status": status, "findings": []})
            + "\n"
        )
        doc = self.read_doc()
        comments = doc["pulls"][str(pr_number)].setdefault("comments", [])
        comments.append({
            "id": 501,
            "author": BOT,
            "body": body,
            "created_at": "2026-12-30T01:00:00Z",
            "updated_at": "2026-12-30T01:00:00Z",
        })
        self.write_doc(doc)

    def run_cli(
        self,
        verb: str,
        args: list[str],
        env_extra: dict[str, str] | None = None,
        subprocess_mode: bool = False,
    ) -> tuple[int, str, str]:
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        argv = ["review", verb, *args]
        if subprocess_mode:
            proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), *argv],
                cwd=str(self.root),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        out, err = io.StringIO(), io.StringIO()
        review_cli = ReviewCli(clock=self.clock, sleeper=self.sleeper)
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.root)
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
                try:
                    code = cli_main(argv, review_cli=review_cli)
                except SystemExit as exc:
                    code = int(exc.code) if isinstance(exc.code, int) else 2
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()

    def data_tree(self) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        if not self.data_dir.exists():
            return out
        for p in self.data_dir.rglob("*"):
            if p.is_file() and p.suffix != ".lock":
                out[str(p.relative_to(self.data_dir))] = p.read_bytes()
        return out

    def comments_for(self, number: int) -> list[dict]:
        out: list[dict] = []
        for c in self.read_doc()["pulls"][str(number)]["comments"]:
            if not isinstance(c, dict):
                continue
            item = dict(c)
            author = item.get("author")
            if isinstance(author, dict):
                item["author"] = author.get("login", "")
            out.append(item)
        return out

    def labels_for(self, number: int) -> list[str]:
        raw = self.read_doc()["pulls"][str(number)]["labels"]
        return [str(x.get("name")) if isinstance(x, dict) else str(x) for x in raw]


class ReviewAttachCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = ReviewLoopControlSandbox(Path(self.tmp_ctx.name))

    def assert_forbidden_gh_absent(self) -> None:
        for entry in self.sb.gh_log():
            args = entry["args"]
            joined = " ".join(args).lower()
            self.assertNotIn("dismiss", joined)
            self.assertNotIn("resolve", joined)
            self.assertNotIn("--force", joined)
            self.assertNotIn("force-with-lease", joined)
            if args[:2] in (["pr", "merge"], ["pr", "close"], ["pr", "delete"], ["pr", "edit"]):
                self.fail(f"forbidden gh command issued: {args}")

    def test_attach_non_draft_happy_path_watching_and_always_comment_and_label(self) -> None:
        sb = self.sb
        pr = sb.create_pr(16)
        head = pr["headRefOid"]
        before_refs = sb.git("show-ref")
        before_head = sb.git("rev-parse", "HEAD")
        settings_before = sb.sandbox.settings_sha256()
        started = time.monotonic()

        code, out, err = sb.run_cli("attach", [str(pr["number"]), "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, code, out + err)
        self.assertLess(time.monotonic() - started, 5.0)

        loop = sb.loop_for("sess-1", 16)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual(head, loop.head_sha)
        self.assertEqual(pr["headRefName"], loop.head_branch)
        self.assertEqual(pr["headRefName"], loop.local_branch)
        self.assertTrue(loop.subscription_requested)
        self.assertEqual("sess-1#16", sb.snapshot().session_owners.get("sess-1"))

        comments = [c for c in sb.comments_for(16) if c["body"].startswith("@claude")]
        self.assertEqual(1, len(comments))
        self.assertEqual("@claude review always", comments[0]["body"])
        self.assertEqual(VIEWER, comments[0]["author"])

        label_writes = [
            a for a in sb.gh_write_calls()
            if a[0] == "api" and "labels" in " ".join(a) and ("POST" in a or "-X" in a)
        ]
        label_present = LABEL in sb.labels_for(16)
        self.assertTrue(label_present)
        self.assertTrue(label_writes or LABEL in pr.get("labels", []))

        self.assertIn("16", out)
        self.assertIn(head, out)
        self.assertIn("watching", out)
        self.assertIn("review wait", out)
        self.assertEqual(before_refs, sb.git("show-ref"))
        self.assertEqual(before_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(settings_before, sb.sandbox.settings_sha256())
        self.assert_forbidden_gh_absent()

    def test_fake_gh_pr_view_rejects_unknown_json_field_fail_closed(self) -> None:
        sb = self.sb
        pr = sb.create_pr(46)
        before_state = sb.read_doc()

        proc = subprocess.run(
            [
                "gh", "pr", "view", str(pr["number"]), "--repo", "acme/demo",
                "--json", "number,headRepositoryNameWithOwner",
            ],
            cwd=str(sb.root),
            env=sb.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(1, proc.returncode, proc.stdout + proc.stderr)
        self.assertEqual("", proc.stdout)
        self.assertIn('Unknown JSON field: "headRepositoryNameWithOwner"', proc.stderr)
        self.assertEqual(before_state, sb.read_doc(), "unknown field rejection must not mutate fake gh state")
        self.assertEqual([], sb.gh_write_calls())

        self.assertNotIn("headRepositoryNameWithOwner", PR_VIEW_FIELDS.split(","))
        ok_proc = subprocess.run(
            [
                "gh", "pr", "view", str(pr["number"]), "--repo", "acme/demo",
                "--json", PR_VIEW_FIELDS,
            ],
            cwd=str(sb.root),
            env=sb.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, ok_proc.returncode, ok_proc.stdout + ok_proc.stderr)
        payload = json.loads(ok_proc.stdout)
        self.assertNotIn("headRepositoryNameWithOwner", payload)
        self.assertEqual("acme/demo", payload["headRepository"]["nameWithOwner"])
        self.assertEqual("acme", payload["headRepositoryOwner"]["login"])

    def test_attach_resolves_head_repo_from_nested_fields_and_preserves_fork_gate(self) -> None:
        sb = self.sb
        same_pr = sb.create_pr(47)
        fork_pr = sb.create_pr(48, headRepositoryNameWithOwner="forker/demo")
        doc = sb.read_doc()
        same_entry = doc["pulls"][str(same_pr["number"])]
        same_entry["headRepository"] = {"name": "demo", "nameWithOwner": "acme/demo"}
        same_entry["headRepositoryOwner"] = {"login": "acme"}
        same_entry.pop("headRepositoryNameWithOwner", None)
        fork_entry = doc["pulls"][str(fork_pr["number"])]
        fork_entry["headRepository"] = {"name": "demo", "nameWithOwner": "forker/demo"}
        fork_entry["headRepositoryOwner"] = {"login": "forker"}
        fork_entry.pop("headRepositoryNameWithOwner", None)
        sb.write_doc(doc)

        sb.git("switch", "-q", same_pr["headRefName"])
        with mock.patch.dict(os.environ, sb.env, clear=True):
            viewed = GhReviewGateway(SubprocessRunner(), cwd=sb.root).pull_request("acme/demo", str(same_pr["number"]))
        self.assertEqual("acme/demo", viewed.head_repo)
        self.assertFalse(viewed.is_cross_repository)

        code, out, err = sb.run_cli("attach", [str(same_pr["number"]), "--session-id", "s-head-fields"])
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("s-head-fields", same_pr["number"])
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        view_args = [
            entry["args"] for entry in sb.gh_log() if entry["args"][:2] == ["pr", "view"]
        ]
        self.assertTrue(view_args)
        for args in view_args:
            requested = args[args.index("--json") + 1].split(",")
            self.assertNotIn("headRepositoryNameWithOwner", requested)
            self.assertIn("headRepository", requested)
            self.assertIn("headRepositoryOwner", requested)

        sb.git("switch", "-q", fork_pr["headRefName"])
        sb.clear_log()
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")
        code, out, err = sb.run_cli("attach", [str(fork_pr["number"]), "--session-id", "s-fork-fields"])
        self.assertEqual(1, code, out + err)
        self.assertIn("fork", (out + err).lower())
        self.assert_zero_attach_side_effects(sb, before_data, before_refs)

    def assert_zero_attach_side_effects(self, sb: ReviewLoopControlSandbox, before_data: dict[str, bytes], before_refs: str) -> None:
        self.assertEqual([], sb.gh_write_calls(), f"expected zero gh writes, got {sb.gh_write_calls()}")
        self.assertEqual(before_data, sb.data_tree(), "pre-validation failure must not write loop state files")
        self.assertEqual(before_refs, sb.git("show-ref"))
        self.assert_forbidden_gh_absent()

    def test_attach_auth_or_repo_permission_failure_zero_writes(self) -> None:
        sb = self.sb
        pr = sb.create_pr(20)
        before_refs = sb.git("show-ref")
        before_data = sb.data_tree()

        doc = sb.read_doc()
        doc["auth_ok"] = False
        sb.write_doc(doc)
        code, out, err = sb.run_cli("attach", [str(pr["number"]), "--session-id", "s-auth"])
        self.assertEqual(1, code, out + err)
        self.assertIn("gh auth login", out + err)
        self.assert_zero_attach_side_effects(sb, before_data, before_refs)

        doc = sb.read_doc()
        doc["auth_ok"] = True
        doc["permission_query_403"] = True
        sb.write_doc(doc)
        code, out, err = sb.run_cli("attach", [str(pr["number"]), "--session-id", "s-auth"])
        self.assertEqual(1, code, out + err)
        self.assertIn("权限", out + err)
        self.assert_zero_attach_side_effects(sb, before_data, before_refs)

    def test_attach_secret_disabled_rejects_with_init_guidance_and_zero_writes(self) -> None:
        sb = self.sb
        pr = sb.create_pr(21)
        FileSecretGateStore(sb.data_dir).set_secret_disabled("acme/demo", True)
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")

        code, out, err = sb.run_cli("attach", [str(pr["number"]), "--session-id", "s-secret"])
        self.assertEqual(1, code, out + err)
        text = out + err
        self.assertIn("secret", text.lower())
        self.assertIn("ANTHROPIC_API_KEY", text)
        self.assertIn("init", text)
        self.assertIn("禁用", text)
        self.assertEqual([], sb.labels_for(21))
        self.assertEqual([], [c for c in sb.comments_for(21) if c["body"].startswith("@claude")])
        self.assert_zero_attach_side_effects(sb, before_data, before_refs)

    def test_attach_fork_cross_state_missing_and_init_pr_rejected_zero_writes(self) -> None:
        sb = self.sb
        fork_flag = sb.create_pr(30, isCrossRepository=True)
        fork_repo = sb.create_pr(31, headRepositoryNameWithOwner="forker/demo")
        closed_pr = sb.create_pr(32, state="CLOSED")
        merged_pr = sb.create_pr(33, state="MERGED", mergedAt="2026-12-30T01:00:00Z")
        init_branch_pr = sb.create_pr(34, head_branch="feature/issue-34-init")
        init_marker_pr = sb.create_pr(35, body="Closes #99\n\n<!-- sagittarius-init -->")
        cases = [
            (fork_flag, "fork"),
            (fork_repo, "fork"),
            (closed_pr, "OPEN"),
            (merged_pr, "OPEN"),
            (init_branch_pr, "init"),
            (init_marker_pr, "init"),
        ]
        for pr, expected_kw in cases:
            with self.subTest(number=pr["number"]):
                sb.git("switch", "-q", pr["headRefName"])
                sb.clear_log()
                before_data = sb.data_tree()
                before_refs = sb.git("show-ref")
                code, out, err = sb.run_cli("attach", [str(pr["number"]), "--session-id", "s-pr"])
                self.assertEqual(1, code, out + err)
                self.assertIn(expected_kw.lower(), (out + err).lower())
                self.assert_zero_attach_side_effects(sb, before_data, before_refs)

        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")
        code, out, err = sb.run_cli("attach", ["999", "--session-id", "s-pr"])
        self.assertEqual(1, code, out + err)
        self.assertIn("不存在", out + err)
        self.assert_zero_attach_side_effects(sb, before_data, before_refs)

        other_url = f"https://github.com/other/repo/pull/{fork_flag['number']}"
        code, out, err = sb.run_cli("attach", [other_url, "--session-id", "s-pr"])
        self.assertEqual(1, code, out + err)
        self.assert_zero_attach_side_effects(sb, before_data, before_refs)

    def test_attach_dirty_unknown_head_branch_mismatch_and_exit_2_zero_writes(self) -> None:
        sb = self.sb
        pr = sb.create_pr(36)
        branch = pr["headRefName"]
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")

        tracked = sb.root / f"change-{pr['number']}.txt"
        tracked.write_text("uncommitted local edit\n", encoding="utf-8")
        untracked = sb.root / "untracked-note.txt"
        untracked.write_text("keep me\n", encoding="utf-8")
        code, out, err = sb.run_cli("attach", [str(pr["number"]), "--session-id", "s-ctx"])
        self.assertEqual(1, code, out + err)
        self.assertIn("工作区", out + err)
        self.assertEqual("uncommitted local edit\n", tracked.read_text(encoding="utf-8"))
        self.assertTrue(untracked.exists())
        self.assertEqual([], sb.gh_write_calls())
        self.assertEqual(before_refs, sb.git("show-ref"))
        untracked.unlink()
        tracked.write_text("change 36\n", encoding="utf-8")

        # Local HEAD differs from remote PR head (remote advanced) -> unknown head rejected.
        remote_sha = pr["headRefOid"]
        prev_sha = sb.git("rev-parse", "HEAD~1")
        sb.git("push", "-q", "origin", f"{branch}:refs/heads/{branch}")
        sb.git("reset", "-q", "--hard", prev_sha)
        local_before = sb.git("rev-parse", "HEAD")
        sb.clear_log()
        code, out, err = sb.run_cli("attach", [str(pr["number"]), "--session-id", "s-ctx"])
        self.assertEqual(1, code, out + err)
        self.assertIn("head", (out + err).lower())
        self.assertEqual(local_before, sb.git("rev-parse", "HEAD"))
        self.assertEqual([], sb.gh_write_calls())
        self.assertFalse((sb.data_dir / "review-loops.json").exists())
        sb.git("switch", "-q", branch)
        sb.git("reset", "-q", "--hard", remote_sha)

        # On another branch -> branch mapping mismatch.
        sb.git("switch", "-q", "develop")
        sb.clear_log()
        code, out, err = sb.run_cli("attach", [str(pr["number"]), "--session-id", "s-ctx"])
        self.assertEqual(1, code, out + err)
        self.assertIn("分支", out + err)
        self.assertEqual([], sb.gh_write_calls())
        self.assertFalse((sb.data_dir / "review-loops.json").exists())

        # Exit code 2 for invalid selector and non-git --root.
        non_git = sb.root.parent / "not-git"
        non_git.mkdir(exist_ok=True)
        self.assertEqual(2, sb.run_cli("attach", ["abc", "--session-id", "s-ctx"])[0])
        self.assertEqual(2, sb.run_cli("attach", ["0", "--session-id", "s-ctx"])[0])
        self.assertEqual(2, sb.run_cli("attach", [str(pr["number"]), "--root", str(non_git), "--session-id", "s-ctx"])[0])

    def test_attach_worktree_branch_requires_verified_same_push_mapping(self) -> None:
        sb = self.sb
        # Real git worktree with worktree/* branch pushed via explicit refspec with -u upstream.
        wt_path = sb.root.parent / "wt-feature"
        sb.git("worktree", "add", str(wt_path), "-b", "worktree/agent-wt1", "develop")
        sb.git("add", "-A", cwd=wt_path)
        (wt_path / "wt-change.txt").write_text("worktree change\n", encoding="utf-8")
        sb.git("add", "wt-change.txt", cwd=wt_path)
        sb.git("commit", "-q", "-m", "feat: worktree commit", cwd=wt_path)
        sb.git("push", "-q", "-u", "origin", "HEAD:refs/heads/feature/issue-40-real", cwd=wt_path)
        sha = sb.git("rev-parse", "HEAD", cwd=wt_path)
        doc = sb.read_doc()
        doc["pulls"]["40"] = {
            "number": 40,
            "state": "OPEN",
            "url": "https://github.com/acme/demo/pull/40",
            "title": "feat: worktree pr",
            "body": "Closes #140",
            "headRefName": "feature/issue-40-real",
            "headRefOid": sha,
            "baseRefName": "develop",
            "headRepositoryNameWithOwner": "acme/demo",
            "isCrossRepository": False,
            "isDraft": False,
            "labels": [],
            "comments": [],
        }
        sb.write_doc(doc)
        code, out, err = sb.run_cli(
            "attach", ["40", "--root", str(wt_path), "--session-id", "s-wt"], subprocess_mode=False
        )
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("s-wt", 40)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual("worktree/agent-wt1", loop.local_branch)
        self.assertEqual("feature/issue-40-real", loop.head_branch)
        self.assertEqual(str(wt_path.resolve()), loop.worktree)

        # Guessing by name similarity without upstream/tracking proof must be rejected.
        sb.git("switch", "-q", "-c", "worktree-looks-like-41", "develop")
        (sb.root / "guess.txt").write_text("x\n", encoding="utf-8")
        sb.git("add", "guess.txt")
        sb.git("commit", "-q", "-m", "feat: guess")
        sb.git("push", "-q", "origin", "HEAD:refs/heads/feature/issue-41-guess")
        pr41 = {
            "number": 41,
            "state": "OPEN",
            "url": "https://github.com/acme/demo/pull/41",
            "title": "feat: 41",
            "body": "Closes #141",
            "headRefName": "feature/issue-41-guess",
            "headRefOid": sb.git("rev-parse", "HEAD"),
            "baseRefName": "develop",
            "headRepositoryNameWithOwner": "acme/demo",
            "isCrossRepository": False,
            "isDraft": False,
            "labels": [],
            "comments": [],
        }
        doc = sb.read_doc()
        doc["pulls"]["41"] = pr41
        sb.write_doc(doc)
        sb.clear_log()
        before_data = sb.data_tree()
        code, out, err = sb.run_cli("attach", ["41", "--session-id", "s-wt"])
        self.assertEqual(1, code, out + err)
        self.assertIn("映射", out + err)
        self.assert_zero_attach_side_effects(sb, before_data, sb.git("show-ref"))

    def test_attach_multiple_context_failures_unset_plugin_data_and_hyphen_worktree(self) -> None:
        sb = self.sb
        pr = sb.create_pr(43)
        branch = pr["headRefName"]
        sb.git("reset", "-q", "--hard", "HEAD~1")
        tracked = sb.root / f"change-{pr['number']}.txt"
        tracked.write_text("dirty local edit\n", encoding="utf-8")
        sb.clear_log()
        before_data = sb.data_tree()
        code, out, err = sb.run_cli("attach", ["43", "--session-id", "s-multi"])
        self.assertEqual(1, code, out + err)
        self.assertIn("dirty-worktree", out)
        self.assertIn("unknown-head", out)
        self.assertIn("未改代码、未发远端写", out)
        self.assert_zero_attach_side_effects(sb, before_data, sb.git("show-ref"))

        sb.git("reset", "-q", "--hard", pr["headRefOid"])
        sb.clear_log()
        before_data = sb.data_tree()
        code, out, err = sb.run_cli(
            "attach", ["43", "--session-id", "s-multi"], env_extra={"CLAUDE_PLUGIN_DATA": ""}
        )
        self.assertEqual(1, code, out + err)
        self.assertIn("CLAUDE_PLUGIN_DATA", out + err)
        self.assert_zero_attach_side_effects(sb, before_data, sb.git("show-ref"))

        wt_path = sb.root.parent / "wt-hyphen"
        sb.git("worktree", "add", str(wt_path), "-b", "worktree-hyphen-42", "develop")
        (wt_path / "hyphen.txt").write_text("hyphen branch\n", encoding="utf-8")
        sb.git("add", "hyphen.txt", cwd=wt_path)
        sb.git("commit", "-q", "-m", "feat: hyphen worktree branch", cwd=wt_path)
        sb.git("push", "-q", "-u", "origin", "HEAD:refs/heads/feature/issue-42-hyphen", cwd=wt_path)
        sha = sb.git("rev-parse", "HEAD", cwd=wt_path)
        doc = sb.read_doc()
        doc["pulls"]["42"] = {
            "number": 42,
            "state": "OPEN",
            "url": "https://github.com/acme/demo/pull/42",
            "title": "feat: hyphen worktree pr",
            "body": "Closes #142",
            "headRefName": "feature/issue-42-hyphen",
            "headRefOid": sha,
            "baseRefName": "develop",
            "headRepositoryNameWithOwner": "acme/demo",
            "isCrossRepository": False,
            "isDraft": False,
            "labels": [],
            "comments": [],
        }
        sb.write_doc(doc)
        code, out, err = sb.run_cli(
            "attach", ["42", "--root", str(wt_path), "--session-id", "s-wt-hyphen"]
        )
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("s-wt-hyphen", 42)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual("worktree-hyphen-42", loop.local_branch)

    def test_attach_draft_registers_pending_without_subscription_or_label_or_watcher(self) -> None:
        sb = self.sb
        pr = sb.create_pr(50, draft=True)
        # Even with dirty worktree and local HEAD behind remote head, draft may register pending.
        (sb.root / "draft-dirty.txt").write_text("draft wip\n", encoding="utf-8")
        sb.git("reset", "-q", "--hard", "HEAD~1")
        local_head = sb.git("rev-parse", "HEAD")

        code, out, err = sb.run_cli(
            "attach", [str(pr["number"]), "--root", str(sb.root), "--session-id", "s-draft"], subprocess_mode=True
        )
        self.assertEqual(0, code, out + err)
        self.assertIn("pending", out)
        self.assertIn("draft", out.lower())

        loop = sb.loop_for("s-draft", 50)
        assert loop is not None
        self.assertEqual(LoopStatus.PENDING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertFalse(loop.subscription_requested)
        self.assertEqual("", loop.lease_id)
        self.assertEqual(pr["headRefOid"], loop.head_sha)
        self.assertEqual("s-draft#50", sb.snapshot().session_owners.get("s-draft"))

        self.assertEqual([], sb.gh_write_calls(), "draft pending must issue zero remote writes")
        self.assertNotIn(LABEL, sb.labels_for(50))
        self.assertFalse([c for c in sb.comments_for(50) if c["body"].startswith("@claude")])
        self.assertEqual(local_head, sb.git("rev-parse", "HEAD"))
        self.assertTrue((sb.root / "draft-dirty.txt").exists())

    def test_attach_takeover_pauses_old_loop_revokes_lease_and_keeps_old_remote_label(self) -> None:
        sb = self.sb
        pr1 = sb.create_pr(61)
        code1, out1, err1 = sb.run_cli("attach", [str(pr1["number"]), "--session-id", "s-take"])
        self.assertEqual(0, code1, out1 + err1)
        old_loop = sb.loop_for("s-take", 61)
        assert old_loop is not None
        old_loop.lease_id = "lease-old-watcher"
        old_loop.lease_generation = 3
        sb.store().save_loop(old_loop)
        self.assertIn(LABEL, sb.labels_for(61))

        pr2 = sb.create_pr(62)
        sb.clear_log()
        code2, out2, err2 = sb.run_cli(
            "attach", [pr2["url"], "--session-id", "s-take"], subprocess_mode=True
        )
        self.assertEqual(0, code2, out2 + err2)

        snap = sb.snapshot()
        old_after = sb.loop_for("s-take", 61)
        new_after = sb.loop_for("s-take", 62)
        assert old_after is not None and new_after is not None
        self.assertEqual(LoopStatus.PAUSED, old_after.status)
        self.assertEqual(PauseReason.SUPERSEDED_BY_ATTACH, old_after.pause_reason)
        self.assertEqual("", old_after.lease_id)
        self.assertGreater(old_after.lease_generation, 3)
        self.assertEqual(LoopStatus.WATCHING, new_after.status)
        self.assertEqual(pr2["headRefOid"], new_after.head_sha)
        self.assertEqual(new_after.loop_key, snap.session_owners.get("s-take"))
        non_paused = [
            l for l in snap.loops
            if l.session_id == "s-take" and l.status in (LoopStatus.PENDING, LoopStatus.WATCHING, LoopStatus.FIXING)
        ]
        self.assertEqual([new_after.loop_key], [l.loop_key for l in non_paused])

        # Old PR remote subscription untouched: label still present, zero writes targeting PR 61.
        self.assertIn(LABEL, sb.labels_for(61))
        old_num_writes = [a for a in sb.gh_write_calls() if "/61/" in " ".join(a) or (a[:2] == ["pr", "comment"] and "61" in a[2:3])]
        self.assertEqual([], old_num_writes, f"must not write to old PR remotely: {old_num_writes}")
        self.assertIn("61", out2)
        self.assertIn("superseded-by-attach", out2)
        self.assertIn("费用", out2)
        self.assertIn("仍保留", out2)
        self.assert_forbidden_gh_absent()

    def test_attach_takeover_pauses_all_active_sibling_loops_for_same_root_session(self) -> None:
        sb = self.sb
        pr_a = sb.create_pr(63, local_branch="feature/issue-63-a", switch_to=False)
        pr_b = sb.create_pr(64, local_branch="feature/issue-64-b", switch_to=False)
        for pr in (pr_a, pr_b):
            loop = ReviewLoop(
                session_id="s-multi",
                repo="acme/demo",
                repo_root=str(sb.root),
                worktree=str(sb.root),
                pr_number=pr["number"],
                head_branch=pr["headRefName"],
                local_branch=pr["headRefName"],
                base_branch=pr["baseRefName"],
                head_sha=pr["headRefOid"],
                created_at=1.0,
                updated_at=1.0,
                status=LoopStatus.WATCHING,
                subscription_requested=True,
            )
            loop.acquire_lease(f"lease-{pr['number']}", 1.0)
            sb.store().save_loop(loop)

        pr_c = sb.create_pr(65)
        code, out, err = sb.run_cli("attach", [str(pr_c["number"]), "--session-id", "s-multi"])
        self.assertEqual(0, code, out + err)
        snap = sb.snapshot()
        self.assertEqual(1, sum(1 for k in snap.session_owners if k == "s-multi"))
        self.assertEqual("s-multi#65", snap.session_owners["s-multi"])
        for num in (63, 64):
            l = sb.loop_for("s-multi", num)
            assert l is not None
            self.assertEqual(LoopStatus.PAUSED, l.status)
            self.assertEqual(PauseReason.SUPERSEDED_BY_ATTACH, l.pause_reason)
            self.assertEqual("", l.lease_id)

    def test_subscription_when_workflow_runs_and_delayed_label_and_repeat_attach_no_resend(self) -> None:
        sb = self.sb
        doc = sb.read_doc()
        doc["command_workflow"] = {"on_always_add_label": True, "always_label_delay_reads": 2}
        sb.write_doc(doc)
        pr = sb.create_pr(70)

        code, out, err = sb.run_cli("attach", ["70", "--session-id", "s-sub"])
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("s-sub", 70)
        assert loop is not None and loop.status == LoopStatus.WATCHING
        self.assertIn(LABEL, sb.labels_for(70))
        self.assertGreaterEqual(len(sb.sleeper.slept), 1, "delayed label must be awaited via Sleeper port")
        self.assertLessEqual(sum(sb.sleeper.slept), 15.0)
        self.assertLessEqual(max(sb.sleeper.slept), 2.0)

        direct_label_posts = [
            a for a in sb.gh_write_calls()
            if a[0] == "api" and "labels" in " ".join(a) and "POST" in a
        ]
        self.assertEqual([], direct_label_posts, "label added by command workflow within window: no fallback needed")
        always_comments = [c for c in sb.comments_for(70) if c["body"] == ALWAYS_COMMAND]
        self.assertEqual(1, len(always_comments))

        # Repeat attach / restart re-entry never re-sends `always` or posts fallback label.
        sb.clear_log()
        code2, out2, err2 = sb.run_cli("attach", ["70", "--session-id", "s-sub"])
        self.assertEqual(0, code2, out2 + err2)
        self.assertEqual([], sb.gh_write_calls(), "re-attach with subscription already established must not write remotely")
        self.assertEqual(1, len([c for c in sb.comments_for(70) if c["body"] == ALWAYS_COMMAND]))

    def test_subscription_author_role_permission_denied_no_comment_or_label(self) -> None:
        sb = self.sb
        pr = sb.create_pr(71)
        doc = sb.read_doc()
        doc["viewer_permission"] = "read"
        sb.write_doc(doc)
        code, out, err = sb.run_cli("attach", ["71", "--session-id", "s-perm"])
        self.assertEqual(1, code, out + err)
        text = out + err
        self.assertIn("command-permission-denied", text)
        self.assertIn("write/maintain/admin", text)
        loop = sb.loop_for("s-perm", 71)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.COMMAND_PERMISSION_DENIED, loop.pause_reason)
        self.assertEqual("", loop.lease_id)
        self.assertEqual([], sb.gh_write_calls())
        self.assertNotIn(LABEL, sb.labels_for(71))

    def test_subscription_comment_403_pauses_and_recovers_after_permission_fixed(self) -> None:
        sb = self.sb
        pr = sb.create_pr(72)
        doc = sb.read_doc()
        doc["comment_write_403"] = True
        sb.write_doc(doc)
        code, out, err = sb.run_cli("attach", ["72", "--session-id", "s-c403"])
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("s-c403", 72)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.COMMAND_PERMISSION_DENIED, loop.pause_reason)
        comment_attempts = [a for a in sb.gh_log() if a["args"][:2] == ["pr", "comment"]]
        self.assertEqual(1, len(comment_attempts), "comment 403 must not retry-spam")
        self.assertEqual([], [c for c in sb.comments_for(72) if c["body"] == ALWAYS_COMMAND])
        self.assertNotIn(LABEL, sb.labels_for(72))
        self.assertIn("command-permission-denied", out + err)

        # Explicit re-attach after permission is fixed recovers cleanly and posts always once.
        doc = sb.read_doc()
        doc["comment_write_403"] = False
        sb.write_doc(doc)
        code2, out2, err2 = sb.run_cli("attach", ["72", "--session-id", "s-c403"])
        self.assertEqual(0, code2, out2 + err2)
        loop2 = sb.loop_for("s-c403", 72)
        assert loop2 is not None
        self.assertEqual(LoopStatus.WATCHING, loop2.status)
        self.assertIsNone(loop2.pause_reason)
        self.assertEqual(1, len([c for c in sb.comments_for(72) if c["body"] == ALWAYS_COMMAND]))

    def test_subscription_label_fallback_403_pauses_after_bounded_window(self) -> None:
        sb = self.sb
        pr = sb.create_pr(73)
        doc = sb.read_doc()
        doc["label_write_403"] = True
        sb.write_doc(doc)
        code, out, err = sb.run_cli("attach", ["73", "--session-id", "s-l403"])
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("s-l403", 73)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.COMMAND_PERMISSION_DENIED, loop.pause_reason)
        label_posts = [
            a for a in sb.gh_log()
            if a["args"][:1] == ["api"] and "labels" in " ".join(a["args"]) and "POST" in a["args"]
        ]
        self.assertEqual(1, len(label_posts), "label fallback 403 must be attempted once, not spammed")
        self.assertEqual(1, len([c for c in sb.comments_for(73) if c["body"] == ALWAYS_COMMAND]))
        self.assertGreater(sum(sb.sleeper.slept), 0, "bounded observation window must advance injected clock")
        self.assertLessEqual(sum(sb.sleeper.slept), 15.0)
        self.assertIn("write/maintain/admin", out + err)

    def test_shared_subscription_use_case_contract_for_pending_resume_and_paused_guard(self) -> None:
        sb = self.sb
        store = sb.store()
        github = MemoryGithubForSubscription("acme/demo", 80)
        clock = sb.clock
        sleeper = sb.sleeper
        rules = AttachStopPolicy()
        use_case = EnsureReviewSubscription(store, github, clock, sleeper, rules)
        self.assertIsInstance(store, LoopStateStore)

        # Draft pending -> ready activation path reuses this same use case.
        draft_loop = ReviewLoop(
            session_id="s-shared",
            repo="acme/demo",
            repo_root=str(sb.root),
            worktree=str(sb.root),
            pr_number=80,
            head_branch="feature/issue-80-shared",
            local_branch="feature/issue-80-shared",
            base_branch="develop",
            head_sha=github.head_sha,
            created_at=clock.now(),
            updated_at=clock.now(),
            status=LoopStatus.PENDING,
        )
        store.save_loop(draft_loop)
        first = use_case.execute(draft_loop, "maintain")
        self.assertTrue(first.established)
        self.assertEqual(LoopStatus.WATCHING, draft_loop.status)
        self.assertEqual([ALWAYS_COMMAND], github.posted_bodies)
        self.assertTrue(github.label_present)

        # Re-entry while already subscribed never re-posts.
        second = use_case.execute(draft_loop, "maintain")
        self.assertTrue(second.established)
        self.assertFalse(second.comment_sent)
        self.assertEqual([ALWAYS_COMMAND], github.posted_bodies)

        # Paused loop is never left by subscription use case alone (GLOSSARY pause rule).
        draft_loop.pause(PauseReason.EXTERNAL_UNSUBSCRIBE, clock.now())
        store.save_loop(draft_loop)
        third = use_case.execute(draft_loop, "maintain")
        self.assertFalse(third.established)
        self.assertEqual(LoopStatus.PAUSED, draft_loop.status)
        self.assertEqual([ALWAYS_COMMAND], github.posted_bodies)


class MemoryGithubForSubscription:
    """In-memory ReviewGitHubPort fake for direct shared-use-case contract checks."""

    def __init__(self, repo: str, pr_number: int) -> None:
        self.repo = repo
        self.pr_number = pr_number
        self.head_sha = "a" * 40
        self.label_present = False
        self.posted_bodies: list[str] = []
        self.add_label_calls = 0

    def pull_request(self, repo: str, target: str) -> ReviewPr:
        labels = (LABEL,) if self.label_present else ()
        return ReviewPr(
            number=self.pr_number,
            url=f"https://github.com/{repo}/pull/{self.pr_number}",
            repo=repo,
            state="OPEN",
            is_draft=False,
            head_branch="feature/issue-80-shared",
            base_branch="develop",
            head_sha=self.head_sha,
            head_repo=repo,
            labels=labels,
        )

    def post_comment(self, repo: str, pr_number: int, body: str) -> None:
        self.posted_bodies.append(body)

    def add_label(self, repo: str, pr_number: int, label: str) -> None:
        self.add_label_calls += 1
        self.label_present = True


class ReviewStopCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = ReviewLoopControlSandbox(Path(self.tmp_ctx.name))

    def attach_watching(self, number: int, session_id: str = "s-stop") -> dict:
        sb = self.sb
        pr = sb.create_pr(number)
        code, out, err = sb.run_cli("attach", [str(number), "--session-id", session_id])
        self.assertEqual(0, code, out + err)
        self.assertIn(LABEL, sb.labels_for(number))
        return pr

    def test_stop_local_first_slot_released_exact_stop_comment_label_fallback_and_honest_ledger(self) -> None:
        sb = self.sb
        pr = self.attach_watching(90)
        loop = sb.loop_for("s-stop", 90)
        assert loop is not None
        loop.lease_id = "live-watcher-lease"
        loop.lease_generation = 4
        sb.store().save_loop(loop)
        sb.seed_sticky_ledger(90, pr["headRefOid"], status="active")

        before_refs = sb.git("show-ref")
        before_branch_list = sb.git("branch", "--list")
        before_settings = sb.sandbox.settings_sha256()
        sb.clear_log()

        code, out, err = sb.run_cli(
            "stop", ["--session-id", "s-stop"], subprocess_mode=False
        )
        self.assertEqual(0, code, out + err)

        after = sb.loop_for("s-stop", 90)
        assert after is not None
        self.assertEqual(LoopStatus.STOPPED, after.status)
        self.assertEqual("", after.lease_id)
        self.assertGreater(after.lease_generation, 4)
        self.assertIsNone(after.pause_reason)
        self.assertNotIn("s-stop", sb.snapshot().session_owners, "session slot must be released")
        self.assertIsNotNone(sb.snapshot().loop_by_key("s-stop#90"), "audit record retained")

        stop_comments = [c for c in sb.comments_for(90) if c["body"] == "@claude review stop"]
        self.assertEqual(1, len(stop_comments))
        self.assertEqual(1, len([c for c in sb.comments_for(90) if c["body"].startswith("@claude review stop")]))
        stop_comment_cmds = [a["args"] for a in sb.gh_log() if a["args"][:2] == ["pr", "comment"]]
        self.assertTrue(any("--body" in a and a[a.index("--body") + 1] == "@claude review stop" for a in stop_comment_cmds))

        self.assertNotIn(LABEL, sb.labels_for(90))
        label_deletes = [
            a for a in sb.gh_write_calls()
            if a[0] == "api" and "labels" in " ".join(a) and "DELETE" in a
        ]
        self.assertEqual(1, len(label_deletes), "issue_comment not consumed -> bounded check then one label DELETE")

        self.assertIn(
            "label 已移除、远端增量复审已停止；Ledger 状态文本待命令 workflow 在默认分支可用后同步为 unsubscribed",
            out,
        )
        self.assertNotIn("Ledger 已同步", out)
        self.assertIn("stopped", out)

        self.assertEqual(before_refs, sb.git("show-ref"))
        self.assertEqual(before_branch_list, sb.git("branch", "--list"))
        self.assertEqual(before_settings, sb.sandbox.settings_sha256())
        for entry in sb.gh_log():
            args = entry["args"]
            self.assertNotIn(args[:2], (["pr", "merge"], ["pr", "close"], ["pr", "create"], ["pr", "edit"]))
            for bad in ("--force", "--force-with-lease", "--delete-branch", "--delete", "dismiss", "mutation"):
                self.assertNotIn(bad, [t.lower() for t in args])
            for token in args:
                self.assertNotIn("resolveReviewThread", token)
                self.assertNotIn("dismissPullRequestReview", token)
            self.assertNotIn("git/refs", " ".join(args))
        deletes = [
            args for args in [e["args"] for e in sb.gh_log()]
            if "DELETE" in args and "/labels/" not in " ".join(args)
        ]
        self.assertEqual([], deletes)

        # Cross-check with read-only status: local stopped, label absent, Ledger still active (not lied about).
        scode, sout, serr = sb.run_cli("status", ["90", "--session-id", "s-stop"])
        self.assertEqual(0, scode, serr)
        self.assertIn("stopped", sout)
        self.assertIn("status=active", sout)

    def test_stop_explicit_url_selector_with_command_workflow_consumed_no_label_delete_and_synced_ledger(self) -> None:
        sb = self.sb
        pr = sb.create_pr(91)
        doc = sb.read_doc()
        doc["command_workflow"] = {
            "on_always_add_label": True,
            "on_stop_remove_label": True,
            "on_stop_sync_ledger": True,
        }
        sb.write_doc(doc)
        code0, out0, err0 = sb.run_cli("attach", ["91", "--session-id", "s-stop"])
        self.assertEqual(0, code0, out0 + err0)
        self.assertIn(LABEL, sb.labels_for(91))
        sb.seed_sticky_ledger(91, pr["headRefOid"], status="active")
        sb.clear_log()

        code, out, err = sb.run_cli("stop", [pr["url"], "--session-id", "s-stop"])
        self.assertEqual(0, code, out + err)
        self.assertNotIn(LABEL, sb.labels_for(91))
        label_deletes = [
            a for a in sb.gh_write_calls()
            if a[0] == "api" and "labels" in " ".join(a) and "DELETE" in a
        ]
        self.assertEqual([], label_deletes, "label already removed by consumed workflow: no redundant label DELETE")
        self.assertIn("label 已移除", out)
        self.assertIn("unsubscribed", out)
        self.assertNotIn("Ledger 状态文本待命令 workflow", out)
        loop = sb.loop_for("s-stop", 91)
        assert loop is not None and loop.status == LoopStatus.STOPPED

    def test_stop_remote_comment_403_still_keeps_local_stopped_and_removes_label_honestly(self) -> None:
        sb = self.sb
        pr = self.attach_watching(92)
        doc = sb.read_doc()
        doc["comment_write_403"] = True
        sb.write_doc(doc)
        sb.clear_log()

        code, out, err = sb.run_cli("stop", ["92", "--session-id", "s-stop"])
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("s-stop", 92)
        assert loop is not None
        self.assertEqual(LoopStatus.STOPPED, loop.status, "local stop must happen before remote comment write")
        self.assertNotIn("s-stop", sb.snapshot().session_owners)
        self.assertNotIn(LABEL, sb.labels_for(92), "label removal must still be ensured after comment failure")
        stored_stop = [c for c in sb.comments_for(92) if c["body"] == "@claude review stop"]
        self.assertEqual(0, len(stored_stop))
        self.assertIn("评论", out + err)
        self.assertIn("失败", out + err)

    def test_stop_no_target_ambiguous_corrupted_and_exit_codes(self) -> None:
        sb = self.sb
        # 1. No target at all -> exit 1, zero remote writes, no state files written.
        before_data = sb.data_tree()
        code, out, err = sb.run_cli("stop", ["--session-id", "s-empty"])
        self.assertEqual(1, code, out + err)
        self.assertEqual([], sb.gh_write_calls())
        self.assertEqual(before_data, sb.data_tree())

        # 2. Ambiguous worktree loops without session owner -> exit 1, zero remote writes.
        for idx, num in enumerate((93, 94)):
            pr = sb.create_pr(num, switch_to=False)
            loop = ReviewLoop(
                session_id=f"s-other-{idx}",
                repo="acme/demo",
                repo_root=str(sb.root),
                worktree=str(sb.root),
                pr_number=num,
                head_branch=pr["headRefName"],
                local_branch=pr["headRefName"],
                base_branch=pr["baseRefName"],
                head_sha=pr["headRefOid"],
                created_at=1.0 + idx,
                updated_at=1.0 + idx,
                status=LoopStatus.WATCHING,
            )
            sb.store().save_loop(loop)
        sb.clear_log()
        code, out, err = sb.run_cli("stop", ["--root", str(sb.root), "--session-id", ""])
        self.assertEqual(1, code, out + err)
        self.assertEqual([], sb.gh_write_calls())

        # 3. Exit code 2 for invalid selector and non-git --root.
        self.assertEqual(2, sb.run_cli("stop", ["not-a-pr", "--session-id", "s-stop"])[0])
        non_git = sb.root.parent / "stop-non-git"
        non_git.mkdir(exist_ok=True)
        self.assertEqual(2, sb.run_cli("stop", ["93", "--root", str(non_git), "--session-id", "s-stop"])[0])

        # 4. Corrupted local state: exit 1, corrupt file untouched, zero remote writes.
        pr93 = sb.read_doc()["pulls"]["93"]
        state_file = sb.data_dir / "review-loops.json"
        state_file.write_bytes(b"{corrupted stop state")
        sb.clear_log()
        code, out, err = sb.run_cli("stop", [str(pr93["number"]), "--session-id", "s-other-0"])
        self.assertEqual(1, code, out + err)
        self.assertIn("损坏", out + err)
        self.assertEqual(b"{corrupted stop state", state_file.read_bytes())
        self.assertEqual([], sb.gh_write_calls())

    def test_stop_never_leaks_secret_tokens_on_remote_401(self) -> None:
        sb = self.sb
        self.attach_watching(95)
        sb.seed_sticky_ledger(95, "a" * 40, status="active")
        doc = sb.read_doc()
        doc["comment_write_403"] = True
        sb.write_doc(doc)
        # Simulate token-bearing error text from a failing remote comment write during stop.
        def failing_post(self: GhReviewGateway, repo: str, pr_number: int, body: str) -> None:
            raise ReviewPortError(
                "gh pr comment",
                "HTTP 401 token=ghp_supersecretvalue12345 Authorization: Bearer abcdef123456",
                status_code=401,
            )

        code_before = sb.git("rev-parse", "HEAD")
        with mock.patch.object(GhReviewGateway, "post_comment", failing_post):
            code, out, err = sb.run_cli("stop", ["95", "--session-id", "s-stop"])
        self.assertEqual(0, code, out + err)
        self.assertNotIn("ghp_supersecretvalue12345", out + err)
        self.assertNotIn("abcdef123456", out + err)
        self.assertIn("[REDACTED]", out + err)
        self.assertEqual(code_before, sb.git("rev-parse", "HEAD"))


if __name__ == "__main__":
    unittest.main()
