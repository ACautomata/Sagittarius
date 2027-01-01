"""Primary-seam CLI tests for `review resume` (Issue #19).

Uses real local git / bare origin + the single shared FakeGhCli JSON state +
temp CLAUDE_PLUGIN_DATA with injected fake Clock/Sleeper ports (zero real sleeps,
zero network writes to GitHub/Anthropic, zero settings.json writes).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from adapters.cli import main as cli_main
from adapters.review_cli import ReviewCli
from adapters.review_ledger import LedgerMarkerCodec
from adapters.review_readiness import CiReviewAssets
from adapters.review_store import FileLoopStateStore
from adapters.secret_gate import FileSecretGateStore
from review.model import (
    IssueComment,
    LoopStatus,
    ReviewIdentity,
    ReviewStandardSnapshot,
    PauseReason,
    ReviewLoop,
)
from tests.test_init_end_to_end import PLUGIN_ROOT
from tests.test_review_attach_stop_cli import (
    BOT,
    LABEL,
    VIEWER,
    ReviewLoopControlSandbox,
)


class ReviewResumeHarness:
    """Composes ReviewLoopControlSandbox with resume seeding and helpers."""

    def __init__(self, tmp: Path) -> None:
        self.control = ReviewLoopControlSandbox(tmp)

    @property
    def root(self) -> Path:
        return self.control.root

    @property
    def clock(self):
        return self.control.clock

    def loop_for(self, session_id: str, pr_number: int) -> ReviewLoop | None:
        return self.control.loop_for(session_id, pr_number)

    def seed_loop(self, pr: dict, session_id: str = "sess-1", **overrides: object) -> ReviewLoop:
        base: dict[str, object] = {
            "session_id": session_id,
            "repo": "acme/demo",
            "repo_root": str(self.root),
            "worktree": str(self.root),
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "head_branch": pr["headRefName"],
            "local_branch": self.control.git("symbolic-ref", "--short", "HEAD"),
            "base_branch": pr["baseRefName"],
            "head_sha": pr["headRefOid"],
            "status": LoopStatus.PAUSED,
            "pause_reason": PauseReason.HUMAN_REVIEW,
            "created_at": self.control.clock.now(),
            "updated_at": self.control.clock.now(),
            "wait_started_at": self.control.clock.now(),
            "wait_deadline_at": self.control.clock.now() + 1800.0,
            "subscription_requested": True,
        }
        base.update(overrides)
        loop = ReviewLoop(**base)  # type: ignore[arg-type]
        self.control.store().save_loop(loop)
        return loop

    def upsert_ledger(
        self,
        pr_number: int,
        head: str,
        status: str = "active",
        round_no: int = 1,
        findings: list[dict] | None = None,
        author: str = BOT,
    ) -> None:
        payload: dict[str, object] = {
            "version": 1,
            "round": round_no,
            "last_reviewed_head_sha": head,
            "status": status,
            "findings": findings if findings is not None else [],
        }
        token = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        body = (
            "<!-- claude-review-summary:v1 -->\n## AI Review Summary\n"
            f"<!-- claude-review-ledger:v1:{token} -->\n"
        )
        doc = self.control.read_doc()
        comments = doc["pulls"][str(pr_number)].setdefault("comments", [])
        replaced = False
        for item in comments:
            if isinstance(item, dict) and str(item.get("body", "")).startswith("<!-- claude-review-summary:v1 -->"):
                item["body"] = body
                item["author"] = author
                replaced = True
                break
        if not replaced:
            comments.append({
                "id": 8800 + len(comments),
                "author": author,
                "body": body,
                "created_at": "2026-12-30T01:00:00Z",
                "updated_at": "2026-12-30T01:00:00Z",
            })
        self.control.write_doc(doc)

    def update_pr(self, pr_number: int, **fields: object) -> None:
        doc = self.control.read_doc()
        doc["pulls"][str(pr_number)].update(fields)
        self.control.write_doc(doc)

    def add_comment(self, pr_number: int, body: str, author: str = "human-reviewer", comment_id: int = 777) -> None:
        doc = self.control.read_doc()
        items = doc["pulls"][str(pr_number)].setdefault("comments", [])
        items.append({
            "id": comment_id,
            "author": author,
            "body": body,
            "created_at": "2026-12-30T03:00:00Z",
            "updated_at": "2026-12-30T03:00:00Z",
        })
        self.control.write_doc(doc)

    def loop_labels(self, pr_number: int) -> list[str]:
        return self.control.labels_for(pr_number)

    def decode_sticky(self, pr_number: int):
        doc = self.control.read_doc()
        raw_comments = doc["pulls"][str(pr_number)].get("comments", [])
        comments = [
            IssueComment(
                id=int(c.get("id", 0)),
                author=str(c.get("author", "")) if isinstance(c.get("author"), str) else str((c.get("author") or {}).get("login", "")),
                body=str(c.get("body", "")),
                url=str(c.get("html_url", "") or ""),
                created_at=str(c.get("created_at", "") or ""),
                updated_at=str(c.get("updated_at", "") or ""),
            )
            for c in raw_comments if isinstance(c, dict)
        ]
        return LedgerMarkerCodec().decode_from_comments(comments, ReviewIdentity(viewer_login=VIEWER, bot_login=BOT))

    def gh_writes(self) -> list[list[str]]:
        writes: list[list[str]] = []
        for entry in self.control.gh_log():
            args = list(entry["args"])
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
                is_graphql = any("graphql" in a for a in args)
                query_values = [
                    args[i + 1].split("=", 1)[1]
                    for i, a in enumerate(args[:-1])
                    if a in ("-f", "-F", "--raw-field", "--field") and args[i + 1].startswith("query=")
                ]
                for q in query_values:
                    if q.lstrip().lower().startswith("mutation"):
                        writes.append(args)
                if (method != "GET" and not is_graphql) or ("--input" in args and not is_graphql):
                    writes.append(args)
        return writes

    def comments_sent(self) -> list[str]:
        out: list[str] = []
        for w in self.gh_writes():
            if w[:2] == ["pr", "comment"] and "--body" in w:
                out.append(w[w.index("--body") + 1])
        return out

    def run_cli(
        self,
        verb: str,
        args: list[str],
        sleeper: object | None = None,
        subprocess_mode: bool = False,
    ) -> tuple[int, str, str]:
        sb = self.control
        if subprocess_mode:
            return sb.run_cli(verb, args, subprocess_mode=True)
        out, err = io.StringIO(), io.StringIO()
        rc_cli = ReviewCli(clock=sb.clock, sleeper=sleeper or sb.sleeper)
        env = dict(sb.env)
        prev_cwd = Path.cwd()
        try:
            os.chdir(sb.root)
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
                try:
                    code = cli_main(["review", verb, *args], review_cli=rc_cli)
                except SystemExit as exc:
                    code = int(exc.code) if isinstance(exc.code, int) else 2
        finally:
            os.chdir(prev_cwd)
        return int(code), out.getvalue(), err.getvalue()

    def run_resume(
        self,
        pr_number: int | None,
        session_id: str = "sess-1",
        extra: list[str] | None = None,
        subprocess_mode: bool = False,
    ) -> tuple[int, str, str]:
        args: list[str] = []
        if pr_number is not None:
            args.append(str(pr_number))
        args.extend(["--root", str(self.root), "--session-id", session_id])
        if extra:
            args.extend(extra)
        return self.run_cli("resume", args, subprocess_mode=subprocess_mode)

    def run_status(self, pr_number: int, session_id: str = "sess-1") -> tuple[int, str, str]:
        return self.run_cli("status", [str(pr_number), "--root", str(self.root), "--session-id", session_id])

    def run_wait(self, pr_number: int, session_id: str = "sess-1", max_sleeps: int = 3) -> tuple[int, str, str]:
        sb = self.control
        return self.run_cli(
            "wait",
            [str(pr_number), "--root", str(self.root), "--session-id", session_id],
            sleeper=LeaseRevokingSleeper(sb.store(), f"{session_id}#{pr_number}", sb.sleeper, max_sleeps),
        )


class LeaseRevokingSleeper:
    """Sleeper port that advances fake clock then revokes the active loop lease after N sleeps."""

    def __init__(self, store: FileLoopStateStore, loop_key: str, delegate, limit: int) -> None:
        self.store = store
        self.loop_key = loop_key
        self.delegate = delegate
        self.limit = limit
        self.count = 0

    def sleep(self, seconds: float) -> None:
        self.delegate.sleep(seconds)
        self.count += 1
        if self.count >= self.limit:
            current = self.store.snapshot().loop_by_key(self.loop_key)
            if current is not None and current.lease_id:
                current.revoke_lease()
                self.store.save_loop(current)


class ReviewResumeValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewResumeHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.ctl = self.h.control

    def assert_paused_untouched(self, pr_number: int, session_id: str, before_data: dict[str, bytes], before_refs: str) -> None:
        self.assertEqual([], self.h.gh_writes(), "validation failure must perform zero remote writes")
        self.assertEqual(before_data, self.ctl.data_tree(), "validation failure must leave loop state byte-identical")
        self.assertEqual(before_refs, self.ctl.git("show-ref"))
        settings_sha = self.ctl.sandbox.settings_sha256()
        self.assertEqual(settings_sha, self.ctl.sandbox.settings_hash_before)

    def test_dirty_worktree_resume_fails_exit_1_zero_writes_and_preserves_paused_fields(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(300)
        head = pr["headRefOid"]
        self.h.upsert_ledger(300, head, status="active", round_no=1)
        loop = self.h.seed_loop(pr, "sess-dirty", pause_reason=PauseReason.DIRTY_WORKTREE)
        (self.h.root / "uncommitted.txt").write_text("wip\n", encoding="utf-8")
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")

        code, out, err = self.h.run_resume(300, "sess-dirty")
        self.assertEqual(1, code, out + err)
        self.assertIn("dirty-worktree", out + err)
        self.assertIn("paused", out + err)
        loop_after = self.h.loop_for("sess-dirty", 300)
        assert loop_after is not None and loop is not None
        self.assertEqual(loop.to_dict(), loop_after.to_dict())
        self.assert_paused_untouched(300, "sess-dirty", before_data, before_refs)
    def test_resume_auth_permission_and_role_failures_zero_writes(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(301)
        head = pr["headRefOid"]
        self.h.upsert_ledger(301, head, status="active")
        loop = self.h.seed_loop(pr, "sess-auth")

        doc = sb.read_doc()
        doc["auth_ok"] = False
        sb.write_doc(doc)
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")
        code, out, err = self.h.run_resume(301, "sess-auth")
        self.assertEqual(1, code, out + err)
        self.assertIn("认证", out + err)
        self.assertIn("gh auth login", out + err)
        self.assert_paused_untouched(301, "sess-auth", before_data, before_refs)

        doc = sb.read_doc()
        doc["auth_ok"] = True
        doc["viewer_permission"] = "read"
        sb.write_doc(doc)
        code, out, err = self.h.run_resume(301, "sess-auth")
        self.assertEqual(1, code, out + err)
        self.assertIn("write/maintain/admin", out + err)
        self.assert_paused_untouched(301, "sess-auth", before_data, before_refs)

        doc = sb.read_doc()
        doc.pop("viewer_permission", None)
        doc["permission_query_403"] = True
        sb.write_doc(doc)
        code, out, err = self.h.run_resume(301, "sess-auth")
        self.assertEqual(1, code, out + err)
        self.assertIn("权限", out + err)
        self.assert_paused_untouched(301, "sess-auth", before_data, before_refs)

        doc = sb.read_doc()
        doc["permission_query_403"] = False
        loop = self.h.loop_for("sess-auth", 301)
        assert loop is not None

    def test_resume_secret_disabled_marker_refuses_with_init_guidance_and_cleared_marker_resumes(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(302)
        head = pr["headRefOid"]
        self.h.upsert_ledger(302, head, status="active")
        self.h.seed_loop(pr, "sess-secret", pause_reason=PauseReason.SECRET_MISSING)
        gate = FileSecretGateStore(sb.data_dir)
        gate.set_secret_disabled("acme/demo", True)
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")

        code, out, err = self.h.run_resume(302, "sess-secret")
        self.assertEqual(1, code, out + err)
        combined = out + err
        self.assertIn("secret", combined.lower())
        self.assertIn("ANTHROPIC_API_KEY", combined)
        self.assertIn("init", combined)
        self.assertIn("secret-missing", combined)
        self.assert_paused_untouched(302, "sess-secret", before_data, before_refs)

        gate.set_secret_disabled("acme/demo", False)
        self.h.update_pr(302, labels=[{"name": LABEL}])
        sb.clear_log()
        code, out, err = self.h.run_resume(302, "sess-secret")
        self.assertEqual(0, code, out + err)
        loop = self.h.loop_for("sess-secret", 302)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)

    def test_resume_workspace_branch_detached_head_and_usage_errors(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(303)
        head = pr["headRefOid"]
        self.h.upsert_ledger(303, head, status="active")
        self.h.seed_loop(pr, "sess-ws", worktree=str(self.h.root / "wrong-worktree"), repo_root=str(self.h.root / "wrong-worktree"))
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")
        code, out, err = self.h.run_resume(303, "sess-ws")
        self.assertEqual(1, code, out + err)
        self.assertIn("workspace-mismatch", out + err)
        self.assert_paused_untouched(303, "sess-ws", before_data, before_refs)

        self.h.seed_loop(pr, "sess-det")
        sb.git("checkout", "-q", "--detach", "HEAD")
        before_data = sb.data_tree()
        code, out, err = self.h.run_resume(303, "sess-det")
        self.assertEqual(1, code, out + err)
        self.assertIn("branch-mismatch", out + err)
        self.assertIn("detached", out + err)
        self.assert_paused_untouched(303, "sess-det", before_data, before_refs)

        sb.git("switch", "-q", pr["headRefName"])
        sb.git("switch", "-q", "-c", "feature/issue-303-other", pr["headRefName"])
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")
        code, out, err = self.h.run_resume(303, "sess-det")
        self.assertEqual(1, code, out + err)
        self.assertIn("branch-mismatch", out + err)
        self.assert_paused_untouched(303, "sess-det", before_data, before_refs)
        sb.git("switch", "-q", pr["headRefName"])

        not_git = self.h.root.parent / "plain-dir"
        not_git.mkdir(exist_ok=True)
        code, out, err = self.h.run_cli("resume", ["303", "--root", str(not_git), "--session-id", "sess-det"])
        self.assertEqual(2, code, out + err)
        code, out, err = self.h.run_resume(303, "sess-det", extra=["not-a-selector"])
        self.assertEqual(2, code, out + err)
        code, out, err = self.h.run_cli("resume", ["bad selector!", "--root", str(self.h.root), "--session-id", "sess-det"])
        self.assertEqual(2, code, out + err)

    def test_resume_closed_pr_rejected_reopened_terminal_recovers_and_draft_requires_ready(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(304)
        head = pr["headRefOid"]
        self.h.upsert_ledger(304, head, status="active")
        self.h.update_pr(304, state="CLOSED")
        self.h.seed_loop(pr, "sess-reopen", status=LoopStatus.CLOSED, pause_reason=None)
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")

        code, out, err = self.h.run_resume(304, "sess-reopen")
        self.assertEqual(1, code, out + err)
        self.assertIn("OPEN", out + err)
        self.assertIn("reopen", (out + err).lower())
        self.assert_paused_untouched(304, "sess-reopen", before_data, before_refs)

        self.h.update_pr(304, state="OPEN", labels=[{"name": LABEL}])
        before_data = sb.data_tree()
        sb.clear_log()
        code, out, err = self.h.run_resume(304, "sess-reopen")
        self.assertEqual(0, code, out + err)
        loop = self.h.loop_for("sess-reopen", 304)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        status_code, status_out, _ = self.h.run_status(304, "sess-reopen")
        self.assertEqual(0, status_code)
        self.assertIn("watching", status_out)

        pr2 = sb.create_pr(305, draft=True)
        self.h.upsert_ledger(305, pr2["headRefOid"], status="active")
        self.h.seed_loop(pr2, "sess-draft", pause_reason=PauseReason.CONVERTED_TO_DRAFT)
        sb.clear_log()
        code, out, err = self.h.run_resume(305, "sess-draft")
        self.assertEqual(1, code, out + err)
        self.assertIn("draft", (out + err).lower())
        self.assertIn("ready", (out + err).lower())
        self.assertEqual([], self.h.gh_writes())
        self.h.update_pr(305, isDraft=False, labels=[{"name": LABEL}])
        code, out, err = self.h.run_resume(305, "sess-draft")
        self.assertEqual(0, code, out + err)
        loop2 = self.h.loop_for("sess-draft", 305)
        assert loop2 is not None
        self.assertEqual(LoopStatus.WATCHING, loop2.status)

    def test_resume_human_review_and_merge_conflict_and_needs_rebase_fail_closed(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(306)
        head = pr["headRefOid"]
        self.h.upsert_ledger(306, head, status="active")
        self.h.seed_loop(pr, "sess-human", pause_reason=PauseReason.HUMAN_REVIEW)

        self.h.update_pr(306, reviewDecision="CHANGES_REQUESTED", reviews=[
            {"author": "reviewer-a", "state": "CHANGES_REQUESTED", "body": "改一下", "url": "https://github.com/acme/demo/pull/306#prr-1"}
        ])
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")
        code, out, err = self.h.run_resume(306, "sess-human")
        self.assertEqual(1, code, out + err)
        self.assertIn("human-review", out + err)
        self.assertIn("reviewer-a", out + err)
        self.assert_paused_untouched(306, "sess-human", before_data, before_refs)

        self.h.update_pr(306, reviewDecision="", reviews=[], review_threads=[
            {"id": "t1", "author": "reviewer-b", "body": "请修改这个判断逻辑", "path": "a.py", "isResolved": False}
        ])
        code, out, err = self.h.run_resume(306, "sess-human")
        self.assertEqual(1, code, out + err)
        self.assertIn("human-review", out + err)

        self.h.update_pr(306, review_threads=[
            {"id": "t1", "author": "reviewer-b", "body": "请修改这个判断逻辑", "path": "a.py", "isResolved": True}
        ], labels=[{"name": LABEL}])
        sb.clear_log()
        code, out, err = self.h.run_resume(306, "sess-human")
        self.assertEqual(0, code, out + err)

        pr2 = sb.create_pr(307)
        self.h.upsert_ledger(307, pr2["headRefOid"], status="active")
        self.h.seed_loop(pr2, "sess-conflict", pause_reason=PauseReason.MERGE_CONFLICT)
        self.h.update_pr(307, mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        before_data = sb.data_tree()
        code, out, err = self.h.run_resume(307, "sess-conflict")
        self.assertEqual(1, code, out + err)
        self.assertIn("merge-conflict", out + err)
        self.assert_paused_untouched(307, "sess-conflict", before_data, sb.git("show-ref"))

        self.h.update_pr(307, mergeable="MERGEABLE", mergeStateStatus="BEHIND")
        code, out, err = self.h.run_resume(307, "sess-conflict")
        self.assertEqual(1, code, out + err)
        self.assertIn("needs-rebase", out + err)

    def test_resume_aggregates_all_failures_in_one_report_without_writes(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(308)
        head = pr["headRefOid"]
        self.h.upsert_ledger(308, head, status="active")
        self.h.seed_loop(pr, "sess-multi")
        (self.h.root / "dirty-multi.txt").write_text("x\n", encoding="utf-8")
        self.h.update_pr(308, reviewDecision="CHANGES_REQUESTED", mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")

        code, out, err = self.h.run_resume(308, "sess-multi")
        self.assertEqual(1, code, out + err)
        for token in ("dirty-worktree", "human-review", "merge-conflict"):
            self.assertIn(token, out + err)
        self.assert_paused_untouched(308, "sess-multi", before_data, before_refs)


class ReviewResumeHeadAndSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewResumeHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.ctl = self.h.control

    def test_resume_new_head_aligned_resets_window_cursor_and_dedup_and_status_reflects(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(310)
        head1 = pr["headRefOid"]
        self.h.upsert_ledger(310, head1, status="active", round_no=1)
        old_now = sb.clock.now()
        loop = self.h.seed_loop(
            pr,
            "sess-head",
            head_sha=head1,
            pause_reason=PauseReason.UNKNOWN_HEAD,
            cursor_round=2,
            cursor_head_sha=head1,
            cursor_fingerprint="old-fp",
            notified_pause_reason="unknown-head",
            wait_started_at=old_now - 1700.0,
            wait_deadline_at=old_now + 100.0,
            lease_id="stale-lease",
            lease_generation=4,
        )
        (self.h.root / "fix-310.txt").write_text("fix\n", encoding="utf-8")
        sb.git("add", "fix-310.txt")
        sb.git("commit", "-q", "-m", "fix: explicit user commit")
        sb.git("push", "-q", "origin", f"HEAD:refs/heads/{pr['headRefName']}")
        head2 = sb.git("rev-parse", "HEAD")
        self.assertNotEqual(head1, head2)
        self.h.update_pr(310, headRefOid=head2, labels=[{"name": LABEL}])
        # Current head H2 already reviewed and active with no open important -> zero extra review command expected.
        self.h.upsert_ledger(310, head2, status="active", round_no=3)
        sb.clear_log()

        sc, so, _ = self.h.run_status(310, "sess-head")
        self.assertEqual(0, sc)
        self.assertIn("paused", so)

        sb.clock.advance(50.0)
        now_after = sb.clock.now()
        code, out, err = self.h.run_resume(310, "sess-head")
        self.assertEqual(0, code, out + err)
        after = self.h.loop_for("sess-head", 310)
        assert after is not None
        self.assertEqual(LoopStatus.WATCHING, after.status)
        self.assertEqual(head2, after.head_sha)
        self.assertIsNone(after.pause_reason)
        self.assertEqual(now_after, after.wait_started_at)
        self.assertEqual(now_after + 1800.0, after.wait_deadline_at)
        self.assertEqual(0, after.cursor_round)
        self.assertEqual("", after.cursor_head_sha)
        self.assertEqual("", after.notified_pause_reason)
        self.assertEqual("", after.lease_id)
        self.assertGreater(after.lease_generation, 4)
        self.assertIn(head2, out)
        self.assertEqual([], self.h.gh_writes(), "active current head + label present -> zero remote review/subscription commands")

        sc2, so2, _ = self.h.run_status(310, "sess-head")
        self.assertEqual(0, sc2)
        self.assertIn("watching", so2)
        self.assertIn("pause_reason: 无", so2)

    def test_resume_local_behind_or_unpushed_diverged_from_remote_head_refuses_with_sync_hint(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(311)
        head1 = pr["headRefOid"]
        self.h.upsert_ledger(311, head1, status="active")
        self.h.seed_loop(pr, "sess-behind", pause_reason=PauseReason.UNKNOWN_HEAD)
        branch = pr["headRefName"]
        (self.h.root / "remote-new.txt").write_text("remote\n", encoding="utf-8")
        sb.git("add", "remote-new.txt")
        sb.git("commit", "-q", "-m", "feat: remote commit ahead")
        sb.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        head2 = sb.git("rev-parse", "HEAD")
        self.h.update_pr(311, headRefOid=head2)
        sb.git("reset", "-q", "--hard", head1)
        before_data = sb.data_tree()
        before_refs = sb.git("show-ref")
        sb.clear_log()

        code, out, err = self.h.run_resume(311, "sess-behind")
        self.assertEqual(1, code, out + err)
        self.assertIn("同步", out + err)
        self.assertIn("head", (out + err).lower())
        self.assertEqual([], self.h.gh_writes())
        self.assertEqual(before_data, sb.data_tree())
        self.assertEqual(before_refs, sb.git("show-ref"))

        # Local has unpushed commit ahead of remote headRefOid (remote still head1) -> also reject.
        self.h.update_pr(311, headRefOid=head1)
        sb.git("commit", "-q", "--allow-empty", "-m", "feat: local unpushed")
        before_data2 = sb.data_tree()
        sb.clear_log()
        code2, out2, err2 = self.h.run_resume(311, "sess-behind")
        self.assertEqual(1, code2, out2 + err2)
        self.assertEqual([], self.h.gh_writes())
        self.assertEqual(before_data2, sb.data_tree())

    def test_resume_review_standard_changed_writes_new_snapshot_and_local_watcher_upgrade_not_mistaken(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(312)
        head = pr["headRefOid"]
        self.h.upsert_ledger(312, head, status="active")
        info = CiReviewAssets().info()
        snap_v1 = ReviewStandardSnapshot(
            action_sha=info.action_sha,
            review_model=info.default_review_model,
            rules_fingerprint=hashlib.sha256(b"rule v1").hexdigest(),
        )
        self.h.seed_loop(pr, "sess-std", pause_reason=PauseReason.REVIEW_STANDARD_CHANGED, standard_snapshot=snap_v1)
        self.h.update_pr(312, labels=[{"name": LABEL}])
        doc = sb.read_doc()
        doc["remote_file_overrides"] = {"develop:REVIEW.md": "rule v2 changed"}
        sb.write_doc(doc)

        _, so_before, _ = self.h.run_status(312, "sess-std")
        self.assertIn("review-standard-changed", so_before)
        self.assertIn("评审标准快照漂移: 有漂移", so_before)
        before_snap = self.h.loop_for("sess-std", 312).standard_snapshot  # type: ignore[union-attr]

        sb.clear_log()
        code, out, err = self.h.run_resume(312, "sess-std")
        self.assertEqual(0, code, out + err)
        after = self.h.loop_for("sess-std", 312)
        assert after is not None and after.standard_snapshot is not None
        self.assertNotEqual(before_snap, after.standard_snapshot)
        self.assertEqual(LoopStatus.WATCHING, after.status)
        _, so_after, _ = self.h.run_status(312, "sess-std")
        self.assertIn("pause_reason: 无", so_after)
        self.assertIn("评审标准快照漂移: 无漂移", so_after)

        # Pure local watcher/storage upgrade (same action_sha/review_model/rules_fingerprint) must not pause.
        after.lease_id = "local-watcher-upgrade-check"
        sb.store().save_loop(after)
        sb.clear_log()
        self.h.run_resume(312, "sess-std")  # non-paused watching refuses cleanly without state harm, or stays watching
        loop2 = self.h.loop_for("sess-std", 312)
        assert loop2 is not None
        self.assertEqual(LoopStatus.WATCHING, loop2.status)
        self.assertIsNone(loop2.pause_reason)
        self.assertEqual(after.standard_snapshot, loop2.standard_snapshot)

    def test_resume_review_timeout_and_session_closed_reenter_shared_wait_without_immediate_timeout(self) -> None:
        for reason in (PauseReason.REVIEW_TIMEOUT, PauseReason.SESSION_CLOSED):
            with self.subTest(reason=reason):
                sb = self.ctl
                num = 313 if reason == PauseReason.REVIEW_TIMEOUT else 314
                pr = sb.create_pr(num)
                head = pr["headRefOid"]
                self.h.upsert_ledger(num, head, status="active")
                self.h.seed_loop(
                    pr,
                    f"sess-{num}",
                    pause_reason=reason,
                    wait_started_at=sb.clock.now() - 1900.0,
                    wait_deadline_at=sb.clock.now() - 100.0,
                )
                self.h.update_pr(num, labels=[{"name": LABEL}])
                code, out, err = self.h.run_resume(num, f"sess-{num}")
                self.assertEqual(0, code, out + err)
                loop = self.h.loop_for(f"sess-{num}", num)
                assert loop is not None
                self.assertEqual(LoopStatus.WATCHING, loop.status)
                self.assertGreater(loop.wait_deadline_at or 0, sb.clock.now() + 1700.0)

                wcode, _, werr = self.h.run_wait(num, f"sess-{num}", max_sleeps=1)
                self.assertEqual(0, wcode, werr)
                loop2 = self.h.loop_for(f"sess-{num}", num)
                assert loop2 is not None
                self.assertEqual(LoopStatus.WATCHING, loop2.status)
                self.assertNotEqual(PauseReason.REVIEW_TIMEOUT, loop2.pause_reason)


class ReviewResumeNonEscalatedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewResumeHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.ctl = self.h.control

    def test_active_ready_clean_ledger_label_present_zero_extra_commands_updates_cursor_and_prints_wait(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(320)
        head = pr["headRefOid"]
        self.h.upsert_ledger(320, head, status="active", round_no=2)
        self.h.seed_loop(pr, "sess-active-clean", pause_reason=PauseReason.SESSION_CLOSED, cursor_round=1, cursor_head_sha=head)
        self.h.update_pr(320, labels=[{"name": LABEL}])
        sb.clear_log()

        code, out, err = self.h.run_resume(320, "sess-active-clean")
        self.assertEqual(0, code, out + err)
        self.assertEqual([], self.h.gh_writes(), "active ready + label present must send zero comments and zero label writes")
        loop = self.h.loop_for("sess-active-clean", 320)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual(2, loop.cursor_round)
        self.assertEqual(head, loop.cursor_head_sha)
        self.assertIn("review wait", out)
        self.assertIn("320", out)

    def test_resume_from_remote_rate_limited_retries_same_round_once_even_with_active_current_ledger(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(322)
        head = pr["headRefOid"]
        self.h.upsert_ledger(322, head, status="active", round_no=2)
        self.h.seed_loop(
            pr, "sess-rate-limited",
            pause_reason=PauseReason.REMOTE_RATE_LIMITED,
            cursor_round=1, cursor_head_sha=head,
        )
        self.h.update_pr(322, labels=[{"name": LABEL}])
        sb.clear_log()

        code, out, err = self.h.run_resume(322, "sess-rate-limited")
        self.assertEqual(0, code, out + err)
        self.assertEqual(
            ["@claude review"],
            self.h.comments_sent(),
            "rate_limited resume must retry the same round once with an exact @claude review",
        )
        loop = self.h.loop_for("sess-rate-limited", 322)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        # trigger_review resets the local observation cursor so the retried run's
        # ledger is consumed fresh; the review round itself was not reset/escalated.
        self.assertEqual(0, loop.cursor_round)
        self.assertEqual("", loop.cursor_head_sha)

    def test_active_current_head_with_pending_open_important_zero_commands_then_shared_wait_wakes(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(321)
        head = pr["headRefOid"]
        findings = [
            {
                "severity": "Important",
                "summary": "空指针解引用需要保护",
                "path": "src/a.py",
                "line": 9,
                "fingerprint": "imp-resume-1",
            }
        ]
        self.h.upsert_ledger(321, head, status="active", round_no=1, findings=findings)
        self.h.seed_loop(
            pr, "sess-active-imp",
            pause_reason=PauseReason.REVIEW_STANDARD_CHANGED,
            cursor_round=1, cursor_head_sha=head,
        )
        self.h.update_pr(321, labels=[{"name": LABEL}])
        sb.clear_log()

        code, out, err = self.h.run_resume(321, "sess-active-imp")
        self.assertEqual(0, code, out + err)
        self.assertEqual([], self.h.gh_writes(), "active reviewed head must not re-send @claude review even with open Important")

        wcode, _, werr = self.h.run_wait(321, "sess-active-imp", max_sleeps=2)
        self.assertEqual(2, wcode, werr)
        self.assertIn("空指针解引用需要保护", werr)
        self.assertIn("review prepare", werr)
        loop = self.h.loop_for("sess-active-imp", 321)
        assert loop is not None
        self.assertEqual(1, loop.cursor_round)
        self.assertEqual(head, loop.cursor_head_sha)


class ReviewResumeSubscriptionAndUnsubscribeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewResumeHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.ctl = self.h.control

    def enable_review_workflow(self, **extra: object) -> None:
        doc = self.ctl.read_doc()
        wf = {
            "on_stop_remove_label": True,
            "on_stop_sync_ledger": True,
            "on_review_run_ledger": True,
        }
        wf.update(extra)
        doc["command_workflow"] = wf
        self.ctl.write_doc(doc)

    def test_stop_then_unsubscribed_resume_label_fallback_then_exact_review_and_round_continues(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(330)
        head = pr["headRefOid"]
        code, out, err = self.h.run_cli("attach", ["330", "--root", str(sb.root), "--session-id", "sess-stop"])
        self.assertEqual(0, code, out + err)
        self.h.upsert_ledger(330, head, status="active", round_no=2)
        self.enable_review_workflow()
        wcode, wout, werr = self.h.run_cli("stop", ["330", "--root", str(sb.root), "--session-id", "sess-stop"])
        self.assertEqual(0, wcode, wout + werr)
        self.assertNotIn(LABEL, self.h.loop_labels(330))
        self.assertIn("unsubscribed", wout)

        # Ensure Ledger explicitly at round=2 unsubscribed (stop continuation baseline).
        self.h.upsert_ledger(330, head, status="unsubscribed", round_no=2)
        before_stop_pause = self.h.loop_for("sess-stop", 330)
        assert before_stop_pause is not None and before_stop_pause.status == LoopStatus.STOPPED

        sb.clear_log()
        rcode, rout, rerr = self.h.run_resume(330, "sess-stop")
        self.assertEqual(0, rcode, rout + rerr)

        writes = self.h.gh_writes()
        comment_bodies = [w[w.index("--body") + 1] for w in writes if w[:2] == ["pr", "comment"]]
        self.assertEqual(["@claude review always", "@claude review"], comment_bodies)
        for body in comment_bodies:
            self.assertNotIn("\n", body)
            self.assertEqual(body.strip(), body)

        # Order: always comment BEFORE label fallback write BEFORE exact @claude review comment.
        def is_label_post(args: list[str]) -> bool:
            return args and args[0] == "api" and "POST" in args and "labels" in " ".join(args)

        always_idx = next(i for i, w in enumerate(writes) if w[:2] == ["pr", "comment"] and "@claude review always" in w)
        label_idx = next(i for i, w in enumerate(writes) if is_label_post(w))
        review_idx = next(i for i, w in enumerate(writes) if w[:2] == ["pr", "comment"] and w[w.index("--body") + 1] == "@claude review")
        self.assertLess(always_idx, label_idx)
        self.assertLess(label_idx, review_idx)

        self.assertIn(LABEL, self.h.loop_labels(330))
        # Remote Ledger active again, round continued (2), NOT reset to 1.
        pr_now = sb.read_doc()["pulls"]["330"]
        ledger_now = self.h.decode_sticky(330)
        assert ledger_now is not None
        self.assertEqual("active", ledger_now.status.value)
        self.assertEqual(2, ledger_now.round)
        self.assertEqual(head, ledger_now.last_reviewed_head_sha)

        loop = self.h.loop_for("sess-stop", 330)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertFalse(loop.external_stop_detected)
        self.assertIn("round", rout)
        self.assertIn("review wait", rout)

    def test_unsubscribed_resume_label_already_present_no_always_and_async_wait_not_repaused(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(331)
        head = pr["headRefOid"]
        self.h.upsert_ledger(331, head, status="unsubscribed", round_no=2)
        # Label still on PR; loop paused by remote-stop with prior stop comment present.
        self.h.add_comment(331, "@claude review stop", author="human-reviewer", comment_id=8805)
        self.h.seed_loop(
            pr, "sess-unsub2",
            pause_reason=PauseReason.REMOTE_STOP,
            subscription_requested=True,
            external_stop_detected=True,
            cursor_round=2, cursor_head_sha=head,
        )
        self.h.update_pr(331, labels=[{"name": LABEL}])
        # No on_review_run_ledger simulation: Action has NOT consumed @claude review yet (Ledger stays unsubscribed).
        doc = sb.read_doc()
        doc["command_workflow"] = {"on_always_add_label": True}
        sb.write_doc(doc)

        sb.clear_log()
        code, out, err = self.h.run_resume(331, "sess-unsub2")
        self.assertEqual(0, code, out + err)
        self.assertEqual(["@claude review"], self.h.comments_sent())
        loop = self.h.loop_for("sess-unsub2", 331)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertFalse(loop.external_stop_detected)
        self.assertIsNone(loop.pause_reason)
        self.assertIn("review wait", out)

        # Shared bounded wait must NOT re-pause on the acknowledged pre-resume unsubscribed Ledger or old stop comment.
        sb.clear_log()
        wcode, _, werr = self.h.run_wait(331, "sess-unsub2", max_sleeps=1)
        self.assertEqual(0, wcode, werr)
        loop_after = self.h.loop_for("sess-unsub2", 331)
        assert loop_after is not None
        self.assertEqual(LoopStatus.WATCHING, loop_after.status)
        self.assertIsNone(loop_after.pause_reason)
        self.assertEqual([], self.h.gh_writes())

        # A NEW external @claude review stop AFTER resume must still pause remote-stop.
        self.h.add_comment(331, "@claude review stop", author="human-reviewer", comment_id=9991)
        wcode2, _, werr2 = self.h.run_wait(331, "sess-unsub2", max_sleeps=1)
        self.assertEqual(2, wcode2, werr2)
        self.assertIn("remote-stop", werr2)


if __name__ == "__main__":
    unittest.main()


class ReviewResumeEscalatedAndConvergedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = ReviewResumeHarness(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.ctl = self.h.control

    def test_escalated_label_missing_restores_label_before_exact_review_resets_round_to_one_then_wait_wakes(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(340)
        head = pr["headRefOid"]
        imp = {
            "severity": "Important",
            "summary": "预算重置后首轮新发现的越界写入",
            "path": "src/b.py",
            "line": 12,
            "fingerprint": "imp-reset-1",
        }
        old_imp = {
            "severity": "Important",
            "summary": "升级前遗留问题",
            "path": "src/a.py",
            "line": 3,
            "fingerprint": "imp-old-esc",
        }
        self.h.upsert_ledger(340, head, status="escalated", round_no=4, findings=[old_imp])
        self.h.seed_loop(
            pr, "sess-esc",
            pause_reason=PauseReason.ESCALATED,
            notified_pause_reason="escalated",
            cursor_round=4, cursor_head_sha=head,
        )
        self.h.update_pr(340, labels=[])
        doc = sb.read_doc()
        doc["command_workflow"] = {
            "on_always_add_label": False,
            "on_review_run_ledger": True,
            "review_command_findings": [imp],
        }
        sb.write_doc(doc)
        sb.clear_log()

        code, out, err = self.h.run_resume(340, "sess-esc")
        self.assertEqual(0, code, out + err)
        self.assertEqual(["@claude review always", "@claude review"], self.h.comments_sent())
        writes = self.h.gh_writes()
        always_idx = next(i for i, w in enumerate(writes) if w[:2] == ["pr", "comment"] and w[w.index("--body") + 1] == "@claude review always")
        label_idx = next(i for i, w in enumerate(writes) if w and w[0] == "api" and "POST" in w and "labels" in " ".join(w))
        review_idx = next(i for i, w in enumerate(writes) if w[:2] == ["pr", "comment"] and w[w.index("--body") + 1] == "@claude review")
        self.assertLess(always_idx, label_idx, "always comment must precede fallback label write")
        self.assertLess(label_idx, review_idx, "escalated reset must restore label before sending exact review")
        self.assertIn(LABEL, self.h.loop_labels(340))

        ledger_now = self.h.decode_sticky(340)
        assert ledger_now is not None
        self.assertEqual("active", ledger_now.status.value)
        self.assertEqual(1, ledger_now.round, "Action internal escalated reset must restart round from 1")

        loop = self.h.loop_for("sess-esc", 340)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual("", loop.notified_pause_reason)
        self.assertIn("review wait", out)

        wcode, _, werr = self.h.run_wait(340, "sess-esc", max_sleeps=2)
        self.assertEqual(2, wcode, werr)
        self.assertIn("预算重置后首轮新发现的越界写入", werr)

    def test_escalated_label_present_sends_no_always_and_local_escalated_pause_also_resets(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(342)
        head = pr["headRefOid"]
        self.h.upsert_ledger(342, head, status="active", round_no=3)
        self.h.seed_loop(pr, "sess-esc2", pause_reason=PauseReason.ESCALATED, cursor_round=3, cursor_head_sha=head)
        self.h.update_pr(342, labels=[{"name": LABEL}])
        doc = sb.read_doc()
        doc["command_workflow"] = {"on_review_run_ledger": True}
        sb.write_doc(doc)
        sb.clear_log()

        code, out, err = self.h.run_resume(342, "sess-esc2")
        self.assertEqual(0, code, out + err)
        self.assertEqual(["@claude review"], self.h.comments_sent(), "label already present -> zero always, exact one review")
        loop = self.h.loop_for("sess-esc2", 342)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIsNone(loop.pause_reason)

    def test_converged_new_head_triggers_one_exact_review_continues_round_and_shared_wait_works(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(341)
        head1 = pr["headRefOid"]
        self.h.upsert_ledger(341, head1, status="converged", round_no=2)
        self.h.seed_loop(pr, "sess-conv", head_sha=head1, pause_reason=PauseReason.UNKNOWN_HEAD, cursor_round=2, cursor_head_sha=head1)
        self.h.update_pr(341, labels=[{"name": LABEL}])
        (self.h.root / "feature-341.txt").write_text("next\n", encoding="utf-8")
        sb.git("add", "feature-341.txt")
        sb.git("commit", "-q", "-m", "feat: new head for converged re-review")
        sb.git("push", "-q", "origin", f"HEAD:refs/heads/{pr['headRefName']}")
        head2 = sb.git("rev-parse", "HEAD")
        self.h.update_pr(341, headRefOid=head2)
        doc = sb.read_doc()
        doc["command_workflow"] = {"on_review_run_ledger": True}
        sb.write_doc(doc)
        sb.clear_log()

        code, out, err = self.h.run_resume(341, "sess-conv")
        self.assertEqual(0, code, out + err)
        self.assertEqual(["@claude review"], self.h.comments_sent(), "converged new unreviewed head must send exact @claude review once, no always")
        ledger_now = self.h.decode_sticky(341)
        assert ledger_now is not None
        self.assertEqual("active", ledger_now.status.value)
        self.assertEqual(2, ledger_now.round, "non-escalated converged resume must continue round (not reset to 1)")
        self.assertEqual(head2, ledger_now.last_reviewed_head_sha)

        loop = self.h.loop_for("sess-conv", 341)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertEqual(head2, loop.head_sha)
        self.assertIsNone(loop.pause_reason)

        wcode, _, werr = self.h.run_wait(341, "sess-conv", max_sleeps=1)
        self.assertEqual(0, wcode, werr)
        loop_after = self.h.loop_for("sess-conv", 341)
        assert loop_after is not None
        self.assertEqual(LoopStatus.WATCHING, loop_after.status)
        self.assertIsNone(loop_after.pause_reason)

    def test_remaining_gate_guards_round_cap_watching_loop_and_secret_token_redaction(self) -> None:
        sb = self.ctl
        imp = {
            "severity": "Important",
            "summary": "已达轮次上限的未解决问题",
            "path": "src/c.py",
            "line": 1,
            "fingerprint": "imp-cap-1",
        }
        pr = sb.create_pr(344)
        head = pr["headRefOid"]
        self.h.upsert_ledger(344, head, status="active", round_no=5, findings=[imp])
        self.h.seed_loop(pr, "sess-cap", pause_reason=PauseReason.REVIEW_STANDARD_CHANGED, cursor_round=5)
        self.h.update_pr(344, labels=[{"name": LABEL}])
        sb.clear_log()
        code, out, err = self.h.run_resume(344, "sess-cap")
        self.assertEqual(1, code, out + err)
        self.assertIn("轮", out)
        self.assertEqual([], self.h.gh_writes())

        # Loop currently WATCHING (not paused/resumable) -> refuse without any write.
        self.h.seed_loop(pr, "sess-watching", status=LoopStatus.WATCHING, pause_reason=None, cursor_round=1)
        sb.clear_log()
        code2, out2, err2 = self.h.run_resume(344, "sess-watching")
        self.assertEqual(1, code2, out2 + err2)
        self.assertIn("watching", out2 + err2)
        self.assertEqual([], self.h.gh_writes())

        # Token in remote error text must be redacted on CLI output.
        self.h.seed_loop(pr, "sess-tok", pause_reason=PauseReason.HUMAN_REVIEW)
        doc = sb.read_doc()
        doc["pr_view_auth_401"] = True
        sb.write_doc(doc)
        sb.clear_log()
        code3, out3, err3 = self.h.run_resume(344, "sess-tok")
        self.assertEqual(1, code3, out3 + err3)
        combined = out3 + err3
        self.assertNotIn("super-secret-gh-token", combined)
        self.assertEqual([], self.h.gh_writes())

    def test_external_unsubscribe_and_converted_to_draft_pause_resume_through_common_rules(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(345)
        head = pr["headRefOid"]
        self.h.upsert_ledger(345, head, status="active", round_no=2)
        self.h.seed_loop(
            pr, "sess-ext",
            pause_reason=PauseReason.EXTERNAL_UNSUBSCRIBE,
            external_stop_detected=True,
            cursor_round=2, cursor_head_sha=head,
        )
        self.h.update_pr(345, labels=[{"name": LABEL}])
        sb.clear_log()
        code, out, err = self.h.run_resume(345, "sess-ext")
        self.assertEqual(0, code, out + err)
        self.assertEqual([], self.h.gh_writes(), "active current head with label present -> no commands for external-unsubscribe resume")
        loop = self.h.loop_for("sess-ext", 345)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertFalse(loop.external_stop_detected)

        pr2 = sb.create_pr(346)
        head2 = pr2["headRefOid"]
        self.h.upsert_ledger(346, head2, status="active", round_no=1)
        self.h.seed_loop(pr2, "sess-draft", pause_reason=PauseReason.CONVERTED_TO_DRAFT)
        self.h.update_pr(346, labels=[{"name": LABEL}], isDraft=True)
        sb.clear_log()
        c_draft, _, _ = self.h.run_resume(346, "sess-draft")
        self.assertEqual(1, c_draft)
        self.assertEqual([], self.h.gh_writes())
        self.h.update_pr(346, isDraft=False)
        c_ready, out_r, err_r = self.h.run_resume(346, "sess-draft")
        self.assertEqual(0, c_ready, out_r + err_r)
        self.assertEqual(LoopStatus.WATCHING, self.h.loop_for("sess-draft", 346).status)

    def test_active_ledger_on_old_head_unreviewed_current_head_triggers_exact_review_once(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(347)
        head1 = pr["headRefOid"]
        self.h.upsert_ledger(347, head1, status="active", round_no=3)
        self.h.seed_loop(pr, "sess-unrev", pause_reason=PauseReason.UNKNOWN_HEAD, cursor_round=3, cursor_head_sha=head1)
        self.h.update_pr(347, labels=[{"name": LABEL}])
        (self.h.root / "unrev.txt").write_text("u\n", encoding="utf-8")
        sb.git("add", "unrev.txt")
        sb.git("commit", "-q", "-m", "fix: unreviewed head")
        sb.git("push", "-q", "origin", f"HEAD:refs/heads/{pr['headRefName']}")
        head2 = sb.git("rev-parse", "HEAD")
        self.h.update_pr(347, headRefOid=head2)
        doc = sb.read_doc()
        doc["command_workflow"] = {"on_review_run_ledger": True}
        sb.write_doc(doc)
        sb.clear_log()

        code, out, err = self.h.run_resume(347, "sess-unrev")
        self.assertEqual(0, code, out + err)
        self.assertEqual(["@claude review"], self.h.comments_sent(), "unreviewed current head with label present -> exact review once, no always")
        ledger_now = self.h.decode_sticky(347)
        assert ledger_now is not None
        self.assertEqual("active", ledger_now.status.value)
        self.assertEqual(3, ledger_now.round)
        self.assertEqual(head2, ledger_now.last_reviewed_head_sha)

    def test_subprocess_resume_end_to_end_zero_settings_change_and_no_forbidden_operations(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(348)
        head = pr["headRefOid"]
        self.h.upsert_ledger(348, head, status="converged", round_no=2)
        self.h.seed_loop(pr, "sess-sub", pause_reason=PauseReason.REVIEW_TIMEOUT, cursor_round=2, cursor_head_sha=head)
        self.h.update_pr(348, labels=[{"name": LABEL}])
        doc = sb.read_doc()
        doc["command_workflow"] = {"on_review_run_ledger": True}
        sb.write_doc(doc)
        settings_before = sb.sandbox.settings_sha256()
        sb.clear_log()

        code, out, err = self.h.run_resume(348, "sess-sub", subprocess_mode=True)
        self.assertEqual(0, code, out + err)
        self.assertIn("review wait", out)
        self.assertEqual(["@claude review"], self.h.comments_sent())
        for entry in sb.gh_log():
            joined = " ".join(str(x) for x in entry["args"])
            self.assertNotIn("pr merge", joined)
            self.assertNotIn("pr close", joined)
            self.assertNotIn("dismiss", joined)
            self.assertNotIn("resolve", joined)
            self.assertNotIn("--force", joined)
            self.assertNotIn("git push", joined)
        self.assertEqual(settings_before, sb.sandbox.settings_sha256())

    def test_verification_failed_resume_returns_to_fixing_preserves_dirty_scene_zero_writes_then_verify_passes(self) -> None:
        sb = self.ctl
        pr = sb.create_pr(350)
        head = pr["headRefOid"]
        self.h.upsert_ledger(350, head, status="active", round_no=1)
        self.h.seed_loop(pr, "sess-vf", pause_reason=PauseReason.VERIFICATION_FAILED)
        makefile = self.h.root / "Makefile"
        makefile.write_text(".PHONY: test\ntest:\n\t@echo verify-passed-after-resume\n", encoding="utf-8")
        dirty = self.h.root / "dirty-fix.txt"
        dirty.write_text("keep untouched\n", encoding="utf-8")
        make_bytes = makefile.read_bytes()
        dirty_bytes = dirty.read_bytes()
        settings_before = sb.sandbox.settings_sha256()
        sb.clear_log()

        code, out, err = self.h.run_resume(350, "sess-vf")
        self.assertEqual(0, code, out + err)
        self.assertIn("review verify", out)
        self.assertIn("保留未提交现场", out)
        self.assertIn("paused(verification-failed) 显式 resume 回到 fixing", out)
        self.assertNotIn("review wait", out)
        loop_after = self.h.loop_for("sess-vf", 350)
        assert loop_after is not None
        self.assertEqual(LoopStatus.FIXING, loop_after.status)
        self.assertIsNone(loop_after.pause_reason)
        self.assertEqual("", loop_after.notified_pause_reason)
        self.assertEqual([], self.h.gh_writes(), "verification-failed retry resume must perform zero remote writes")
        self.assertEqual([], self.h.comments_sent())
        self.assertEqual(make_bytes, makefile.read_bytes())
        self.assertEqual(dirty_bytes, dirty.read_bytes())
        self.assertEqual(settings_before, sb.sandbox.settings_sha256())
        self.assertEqual("", sb.git("stash", "list"))

        vcode, vout, verr = self.h.run_cli(
            "verify", ["350", "--root", str(self.h.root), "--session-id", "sess-vf"]
        )
        self.assertEqual(0, vcode, vout + verr)
        self.assertIn("verify-passed-after-resume", vout)
        loop_final = self.h.loop_for("sess-vf", 350)
        assert loop_final is not None
        self.assertEqual(LoopStatus.FIXING, loop_final.status)
        self.assertEqual("keep untouched\n", dirty.read_text(encoding="utf-8"))
        self.assertEqual(make_bytes, makefile.read_bytes())

    def test_other_paused_reasons_still_reject_dirty_workspace_on_resume(self) -> None:
        for index, (number, pause_reason, session_id) in enumerate((
            (351, PauseReason.NETWORK_ERROR, "sess-net-dirty"),
            (352, PauseReason.HUMAN_REVIEW, "sess-human-dirty"),
        )):
            with self.subTest(pause_reason=pause_reason):
                sb = self.ctl
                pr = sb.create_pr(number)
                head = pr["headRefOid"]
                self.h.upsert_ledger(number, head, status="active", round_no=1)
                loop = self.h.seed_loop(pr, session_id, pause_reason=pause_reason)
                (self.h.root / f"dirty-{index}.txt").write_text("uncommitted\n", encoding="utf-8")
                before_data = sb.data_tree()
                before_refs = sb.git("show-ref")
                sb.clear_log()

                code, out, err = self.h.run_resume(number, session_id)
                self.assertEqual(1, code, out + err)
                self.assertIn("dirty-worktree", out + err)
                self.assertIn("工作区不完全干净", out + err)
                loop_after = self.h.loop_for(session_id, number)
                assert loop_after is not None and loop is not None
                self.assertEqual(loop.to_dict(), loop_after.to_dict())
                self.assertEqual(PauseReason(pause_reason), loop_after.pause_reason)
                self.assertEqual([], self.h.gh_writes())
                self.assertEqual(before_data, sb.data_tree())
                self.assertEqual(before_refs, sb.git("show-ref"))
