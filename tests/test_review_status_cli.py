"""Primary-seam CLI tests for `review status` using real git/bare remote + shared FakeGhCli."""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from adapters.ci_assets import DEFAULT_REVIEW_MODEL, CiAssetCatalog
from adapters.cli import main as cli_main
from adapters.process import SubprocessRunner
from adapters.review_cli import ReviewCli
from adapters.review_github import THREADS_QUERY, GhReviewGateway
from adapters.review_store import FileLoopStateStore
from adapters.secret_gate import FileSecretGateStore
from bootstrap.model import (
    AI_REVIEW_WORKFLOW_REL,
    LIFECYCLE_WORKFLOW_REL,
    LINT_WORKFLOW_REL,
)
from review.model import LoopStatus, PauseReason, ReviewLoop, ReviewStandardSnapshot
from tests.test_init_end_to_end import E2ERepoSandbox, PLUGIN_ROOT

BOT = "github-actions[bot]"
ACTION_SHA = "fb9c25445318639cc4eb251e68a7f5ce141b6766"


class ReviewStatusSandbox:
    """Wraps E2ERepoSandbox with develop Git Flow assets and PR/loop seeding helpers."""

    def __init__(self, tmp: Path) -> None:
        self.sandbox = E2ERepoSandbox(tmp, "main")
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

    @property
    def root(self) -> Path:
        return self.sandbox.root

    @property
    def data_dir(self) -> Path:
        return self.sandbox.data_dir

    @property
    def state_path(self) -> Path:
        return self.sandbox.state_path

    @property
    def log_path(self) -> Path:
        return self.sandbox.log_path

    @property
    def env(self) -> dict[str, str]:
        return self.sandbox.env

    def git(self, *args: str) -> str:
        return self.sandbox.git_at(self.root, *args)

    def read_doc(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_doc(self, doc: dict) -> None:
        self.state_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")

    def create_pr(
        self,
        number: int,
        head_branch: str | None = None,
        local_branch: str | None = None,
        switch_to: bool = True,
        **extra: object,
    ) -> dict:
        remote_branch = head_branch or f"feature/issue-{number}-demo"
        local = local_branch or remote_branch
        self.git("switch", "-q", "-c", local, "develop")
        self.git("push", "-q", "origin", f"{local}:refs/heads/{remote_branch}")
        if not switch_to:
            self.git("switch", "-q", "develop")
        sha = self.git("rev-parse", local)
        repo = "acme/demo"
        pr = {
            "number": number,
            "state": "OPEN",
            "url": f"https://github.com/{repo}/pull/{number}",
            "title": f"feat: change {number}",
            "body": "Closes #1",
            "mergedAt": None,
            "headRefName": remote_branch,
            "headRefOid": sha,
            "baseRefName": "develop",
            "headRepositoryNameWithOwner": repo,
            "isCrossRepository": False,
            "isDraft": False,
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

    def make_loop(self, pr: dict, **overrides: object) -> ReviewLoop:
        current_branch = self.git("symbolic-ref", "--short", "HEAD")
        base: dict[str, object] = {
            "session_id": "sess-1",
            "agent_id": "agent-src-1",
            "repo": "acme/demo",
            "repo_root": str(self.root),
            "worktree": str(self.root),
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "head_branch": pr["headRefName"],
            "local_branch": current_branch,
            "base_branch": pr["baseRefName"],
            "head_sha": pr["headRefOid"],
            "status": LoopStatus.WATCHING,
            "created_at": 1000.0,
            "updated_at": 1000.0,
            "standard_snapshot": ReviewStandardSnapshot(
                ACTION_SHA,
                DEFAULT_REVIEW_MODEL,
                hashlib.sha256(b"rule v1").hexdigest(),
            ),
        }
        base.update(overrides)
        return ReviewLoop(**base)

    def seed_loop(self, loop: ReviewLoop) -> None:
        FileLoopStateStore(self.data_dir).save_loop(loop)

    def marker(self, payload: object) -> str:
        raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
        token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return f"<!-- claude-review-ledger:v1:{token} -->"

    def ledger_payload(self, head: str, **overrides: object) -> dict:
        data: dict[str, object] = {
            "version": 1,
            "round": 1,
            "last_reviewed_head_sha": head,
            "status": "active",
            "findings": [],
        }
        data.update(overrides)
        return data

    def sticky_comment(self, inner: str, cid: int = 501, author: str = BOT) -> dict:
        return {
            "id": cid,
            "author": author,
            "body": f"<!-- claude-review-summary:v1 -->\n## AI Review Summary\n{inner}\n",
            "created_at": "2026-12-30T01:00:00Z",
            "updated_at": "2026-12-30T01:00:00Z",
        }

    def run_cli(self, args: list[str], env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "cli.py"), "review", "status", *args],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def data_tree(self) -> dict[str, tuple[int, int, str]]:
        out: dict[str, tuple[int, int, str]] = {}
        for p in sorted(self.data_dir.rglob("*")):
            st = p.lstat()
            h = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
            out[str(p.relative_to(self.data_dir))] = (st.st_ino, st.st_mtime_ns, h)
        return out

    def git_refs_snapshot(self) -> str:
        refs = self.git("show-ref")
        head = self.git("rev-parse", "HEAD")
        porcelain = self.git("status", "--porcelain")
        return f"{head}\n{refs}\n{porcelain}"


class ReviewStatusCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = ReviewStatusSandbox(Path(self.tmp_ctx.name))

    def assert_readonly_gh(self, log: list[dict]) -> None:
        for entry in log:
            a = entry["args"]
            self.assertTrue(a, entry)
            self.assertIn(a[0], ("pr", "api"), f"status issued unexpected gh command: {a}")
            if a[0] == "pr":
                self.assertIn(a[1], ("view", "checks"), f"status issued non-read PR command: {a}")
            else:
                self.assertNotIn("-X", a, f"status must not pass -X method overrides: {a}")
                self.assertNotIn("--method", a, f"status must not pass --method: {a}")
                for token in a:
                    self.assertNotIn("mutation", token, f"status must not issue GraphQL mutations: {a}")
                if "graphql" not in a:
                    for flag in ("-f", "--raw-field", "-F", "--field", "--input"):
                        self.assertNotIn(flag, a, f"non-GET field flags forbidden in read-only status: {a}")

    def test_unattached_status_returns_0_with_readiness_and_creates_no_files(self) -> None:
        sb = self.sb
        settings_hash = sb.sandbox.settings_sha256()
        before_data = sb.data_tree()
        proc = sb.run_cli(["--root", str(sb.root), "--session-id", "sess-unbound"])
        self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
        self.assertIn("Git Flow readiness", proc.stdout)
        self.assertIn("已就绪", proc.stdout)
        self.assertIn("AI review", proc.stdout)
        self.assertIn("未接管", proc.stdout)
        self.assertIn("严格只读", proc.stdout)
        self.assertEqual(before_data, sb.data_tree(), "unattached status must create zero files/dirs")
        self.assertFalse((sb.data_dir / "review-loops.json").exists())
        self.assertEqual(settings_hash, sb.sandbox.settings_sha256())
        self.assert_readonly_gh(sb.sandbox.read_gh_log())

    def test_full_status_sections_paused_loop_and_strict_readonly(self) -> None:
        sb = self.sb
        head_c = "c" * 40
        findings = [
            {"severity": "Important", "summary": "fix null pointer in login", "path": "src/login.py", "line": 12},
            {"severity": "Important", "summary": "handle token expiry", "path": "src/auth.py", "line": 30},
            {"severity": "Important", "summary": "unclear requirement", "path": "src/x.py", "ambiguous": True},
        ]
        findings += [{"severity": "Nit", "summary": f"nit-{i}", "path": "src/n.py", "line": i} for i in range(7)]
        findings += [
            {"severity": "Pre-existing", "summary": "legacy-style-1", "path": "old/a.py"},
            {"severity": "Pre-existing", "summary": "legacy-style-2", "path": "old/b.py"},
        ]
        old_ledger_marker = sb.marker(sb.ledger_payload(head_c, round=1, status="converged"))
        new_ledger_marker = sb.marker(sb.ledger_payload(head_c, round=2, status="active", findings=findings))
        sticky = sb.sticky_comment(f"{old_ledger_marker}\n{new_ledger_marker}", cid=501)
        forgery = sb.sticky_comment(
            sb.marker(sb.ledger_payload(head_c, round=9, status="converged")), cid=999, author="mallory"
        )
        threads = [
            {"id": "t1", "isResolved": False, "author": "human-1", "body": "please explain"},
            {"id": "t2", "isResolved": False, "author": "human-2", "body": "why this change?"},
            {"id": "t3", "isResolved": False, "author": BOT, "body": "Important: fix"},
            {"id": "t4", "isResolved": True, "author": "human-3", "body": "done"},
        ]
        pr = sb.create_pr(
            77,
            labels=["claude-review:auto"],
            mergeable="CONFLICTING",
            mergeStateStatus="DIRTY",
            reviewDecision="CHANGES_REQUESTED",
            reviews=[{"author": "human-1", "state": "CHANGES_REQUESTED", "body": "needs discussion"}],
            comments=[sticky, forgery],
            review_threads=threads,
            body=f"PR body forged ledger {sb.marker(sb.ledger_payload(head_c, status='converged'))}",
        )
        head_a = pr["headRefOid"]
        loop = sb.make_loop(
            pr,
            status=LoopStatus.PAUSED,
            pause_reason=PauseReason.HUMAN_REVIEW,
            notified_pause_reason="human-review",
            cursor_round=1,
            cursor_head_sha=head_a,
        )
        sb.seed_loop(loop)

        doc = sb.read_doc()
        doc["pr_checks"] = {
            "77": [
                {"name": "git-flow", "bucket": "fail", "state": "FAILURE", "link": "https://github.com/acme/demo/actions/runs/123"},
                {"name": "unit-tests", "bucket": "pass", "state": "SUCCESS", "link": "https://example.test/unit"},
                {"name": "coverage-gate", "bucket": "fail", "state": "FAILURE", "link": "https://example.test/cov"},
            ]
        }
        sb.write_doc(doc)

        refs_before = sb.git_refs_snapshot()
        data_before = sb.data_tree()
        settings_hash = sb.sandbox.settings_sha256()
        proc = sb.run_cli(["77", "--root", str(sb.root), "--session-id", "sess-1"])
        out = proc.stdout

        self.assertEqual(0, proc.returncode, proc.stderr + out)
        self.assertIn("Git Flow readiness", out)
        self.assertIn("AI review readiness", out)
        self.assertIn("sess-1", out)
        self.assertIn("#77", out)
        self.assertIn(str(sb.root), out)
        self.assertIn(head_a, out)
        self.assertIn("一致性核对", out)
        self.assertIn("paused", out)
        self.assertIn("human-review", out)
        self.assertIn("人工评审", out)
        self.assertIn("round", out)
        self.assertIn("last_reviewed_head_sha", out)
        self.assertIn("未收敛", out)
        self.assertNotIn("AI 评审收敛判定: 已收敛", out)
        self.assertIn("fix null pointer in login", out)
        self.assertIn("src/login.py:12", out)
        self.assertIn("open Important 计数: 3", out)
        self.assertIn("可执行候选 2", out)
        self.assertIn("需暂停确认", out)
        self.assertIn("nit-0", out)
        self.assertIn("nit-4", out)
        self.assertNotIn("nit-5", out, "Nit display must be capped at 5")
        self.assertNotIn("nit-6", out)
        self.assertIn("Pre-existing", out)
        self.assertIn("legacy-style-1", out)
        self.assertIn("5/7", out)
        self.assertIn("claude-review:auto", out)
        self.assertIn("label", out)
        self.assertIn("存在", out)
        self.assertIn(ACTION_SHA, out)
        self.assertIn(DEFAULT_REVIEW_MODEL, out)
        self.assertIn(hashlib.sha256(b"rule v1").hexdigest(), out)
        self.assertIn("无漂移", out)
        self.assertIn("git-flow", out)
        self.assertIn("FAILURE", out)
        self.assertIn("unit-tests", out)
        self.assertIn("coverage-gate", out)
        self.assertIn("不属于自动修复范围", out)
        self.assertIn("CONFLICTING", out)
        self.assertIn("DIRTY", out)
        self.assertIn("CHANGES_REQUESTED", out)
        self.assertIn("与 AI 评审收敛", out)

        self.assertEqual(data_before, sb.data_tree(), "status must not touch state file, lock file, or gate file")
        self.assertEqual(refs_before, sb.git_refs_snapshot(), "status must not alter git refs/HEAD/worktree")
        self.assertEqual(settings_hash, sb.sandbox.settings_sha256())
        log = sb.sandbox.read_gh_log()
        self.assertTrue(log)
        self.assertTrue(any(c["args"][:2] == ["api", "user"] for c in log), "identity must be verified via read-only gh api user")
        self.assert_readonly_gh(log)

    def test_review_threads_query_has_no_thread_url_and_status_reads_human_threads(self) -> None:
        sb = self.sb
        comment_url_1 = "https://github.com/acme/demo/pull/78#discussion_r1001"
        comment_url_2 = "https://github.com/acme/demo/pull/78#discussion_r1002"
        threads = [
            {
                "id": "PRRT_1",
                "isResolved": False,
                "isOutdated": False,
                "path": "src/login.py",
                "comments": {
                    "nodes": [
                        {"author": {"login": "human-1"}, "body": "please explain login", "url": comment_url_1},
                        {"author": {"login": BOT}, "body": "reply url", "url": "https://github.com/acme/demo/pull/78#discussion_r1003"},
                    ]
                },
            },
            {
                "id": "PRRT_2",
                "isResolved": False,
                "isOutdated": False,
                "path": "src/auth.py",
                "comments": {
                    "nodes": [
                        {"author": {"login": "human-2"}, "body": "why this token?", "url": comment_url_2},
                    ]
                },
            },
        ]
        pr = sb.create_pr(78, review_threads=threads)

        current_proc = subprocess.run(
            [
                "gh", "api", "graphql",
                "-f", f"query={THREADS_QUERY}",
                "-f", "owner=acme", "-f", "name=demo", "-F", f"number={pr['number']}",
            ],
            cwd=str(sb.root), env=sb.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, current_proc.returncode, current_proc.stderr)

        legacy_query = (
            "query($owner: String!, $name: String!, $number: Int!) { "
            "repository(owner: $owner, name: $name) { pullRequest(number: $number) { "
            "reviewThreads(first: 100) { nodes { id isResolved path url comments(first: 50) { nodes { url } } } } } } }"
        )
        reject_proc = subprocess.run(
            [
                "gh", "api", "graphql",
                "-f", f"query={legacy_query}",
                "-f", "owner=acme", "-f", "name=demo", "-F", f"number={pr['number']}",
            ],
            cwd=str(sb.root), env=sb.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(1, reject_proc.returncode)
        self.assertIn("Field 'url' doesn't exist on type 'PullRequestReviewThread'", reject_proc.stderr)

        comment_only_query = (
            "query($owner: String!, $name: String!, $number: Int!) { "
            "repository(owner: $owner, name: $name) { pullRequest(number: $number) { "
            "reviewThreads(first: 100) { nodes { id path comments(first: 50) { nodes { url } } } } } } }"
        )
        allow_proc = subprocess.run(
            [
                "gh", "api", "graphql",
                "-f", f"query={comment_only_query}",
                "-f", "owner=acme", "-f", "name=demo", "-F", f"number={pr['number']}",
            ],
            cwd=str(sb.root), env=sb.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, allow_proc.returncode, allow_proc.stderr)
        raw_nodes = json.loads(allow_proc.stdout)["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
        self.assertNotIn("url", raw_nodes[0])
        self.assertEqual(comment_url_1, raw_nodes[0]["comments"]["nodes"][0]["url"])

        before_data = sb.data_tree()
        before_refs = sb.git_refs_snapshot()
        proc = sb.run_cli([str(pr["number"]), "--root", str(sb.root), "--session-id", "sess-threads"])
        self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
        self.assertIn("人工", proc.stdout)
        self.assertEqual(before_data, sb.data_tree(), "status with review threads must stay strictly read-only")
        self.assertEqual(before_refs, sb.git_refs_snapshot())
        self.assert_readonly_gh(sb.sandbox.read_gh_log())

        with mock.patch.dict(os.environ, sb.env, clear=True):
            parsed = GhReviewGateway(SubprocessRunner(), cwd=sb.root).review_threads("acme/demo", pr["number"])
        self.assertEqual(2, len(parsed))
        self.assertEqual("https://github.com/acme/demo/pull/78#discussion_r1001", parsed[0].url)
        self.assertEqual("please explain login", parsed[0].body)
        self.assertEqual("human-1", parsed[0].author)
        self.assertEqual("https://github.com/acme/demo/pull/78#discussion_r1003", parsed[0].replies[0].url)
        self.assertEqual("https://github.com/acme/demo/pull/78#discussion_r1002", parsed[1].url)
        self.assertFalse(any(t.is_resolved for t in parsed))

    def test_rate_limited_ledger_verdict_is_annotated_as_retryable_provider_limit(self) -> None:
        sb = self.sb
        pr = sb.create_pr(76)
        head = pr["headRefOid"]
        payload = sb.ledger_payload(head, round=1, status="active", verdict="rate_limited")
        summary_text = (
            f"**Verdict:** `rate_limited`\n"
            '- Provider: `anthropic`\n'
            '- Status: `429`\n'
            '- Reset time: `2027-01-02T03:00:00.000Z`\n'
            '- Retry after: `120` seconds\n'
            'review_rate_limit: {"provider":"anthropic","status":429,"reset_at":"2027-01-02T03:00:00.000Z","retry_after_seconds":120}'
        )
        doc = sb.read_doc()
        doc["pulls"]["76"]["comments"] = [
            sb.sticky_comment(f"{summary_text}\n{sb.marker(payload)}", cid=701)
        ]
        sb.write_doc(doc)
        sb.seed_loop(sb.make_loop(pr, status=LoopStatus.PAUSED, pause_reason=PauseReason.REMOTE_RATE_LIMITED))

        proc = sb.run_cli(["76", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
        self.assertIn("Ledger 评审结论 verdict: rate_limited", proc.stdout)
        self.assertIn("可重试", proc.stdout)
        self.assertIn("不消耗评审轮次", proc.stdout)
        self.assertIn("remote-rate-limited", proc.stdout)
        self.assertNotIn("AI 评审收敛判定: 已收敛", proc.stdout)
        self.assert_readonly_gh(sb.sandbox.read_gh_log())

    def test_converged_only_on_matching_current_head_and_separate_from_checks(self) -> None:
        sb = self.sb
        pr = sb.create_pr(88, labels=["claude-review:auto"])
        head = pr["headRefOid"]
        nit_only = [
            {"severity": "Nit", "summary": "nit-only-style"},
            {"severity": "Pre-existing", "summary": "old-debt"},
        ]
        doc = sb.read_doc()
        doc["pulls"]["88"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(head, round=1, status="converged", findings=nit_only)))
        ]
        doc["pr_checks"] = {
            "88": [{"name": "git-flow", "bucket": "fail", "state": "FAILURE", "link": "https://ci.example/fail"}]
        }
        sb.write_doc(doc)
        loop = sb.make_loop(pr, status=LoopStatus.WATCHING)
        sb.seed_loop(loop)
        data_before = sb.data_tree()

        proc = sb.run_cli(["88", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("AI 评审收敛判定: 已收敛", proc.stdout)
        self.assertIn("open Important 计数: 0", proc.stdout)
        self.assertIn("git-flow", proc.stdout)
        self.assertIn("FAILURE", proc.stdout)
        self.assertIn("存在合并阻塞因素", proc.stdout)
        self.assertEqual(data_before, sb.data_tree())
        persisted = FileLoopStateStore(sb.data_dir).snapshot().loops[0]
        self.assertEqual(LoopStatus.WATCHING, persisted.status)

    def test_stale_review_mismatch_local_expected_and_green_checks_without_ledger(self) -> None:
        sb = self.sb
        pr = sb.create_pr(89)
        remote_head = pr["headRefOid"]
        old_head = "0" * 40
        doc = sb.read_doc()
        doc["pulls"]["89"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(old_head, status="converged")))
        ]
        sb.write_doc(doc)
        loop = sb.make_loop(pr, head_sha=remote_head, status=LoopStatus.WATCHING)
        sb.seed_loop(loop)

        proc = sb.run_cli(["89", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("未收敛", proc.stdout)
        self.assertIn("过期评审", proc.stdout)
        self.assertNotIn("AI 评审收敛判定: 已收敛", proc.stdout)

        loop_diff = sb.make_loop(pr, head_sha="1" * 40, status=LoopStatus.WATCHING)
        FileLoopStateStore(sb.data_dir).save_loop(loop_diff)
        doc = sb.read_doc()
        doc["pulls"]["89"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(remote_head, status="converged")))
        ]
        sb.write_doc(doc)
        proc2 = sb.run_cli(["89", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertIn("未收敛", proc2.stdout)
        self.assertIn("过期评审", proc2.stdout)
        self.assertNotIn("AI 评审收敛判定: 已收敛", proc2.stdout)

        doc = sb.read_doc()
        doc["pulls"]["89"]["comments"] = [
            sb.sticky_comment("no ledger marker present")
        ]
        sb.write_doc(doc)
        proc3 = sb.run_cli(["89", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, proc3.returncode)
        self.assertIn("未收敛", proc3.stdout)
        self.assertIn("无有效 Review Ledger", proc3.stdout)
        self.assertIn("git-flow", proc3.stdout)

    def test_escalated_with_zero_open_important_and_round_cap_not_converged(self) -> None:
        sb = self.sb
        pr = sb.create_pr(90)
        head = pr["headRefOid"]
        doc = sb.read_doc()
        doc["pulls"]["90"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(head, round=1, status="escalated", findings=[])))
        ]
        sb.write_doc(doc)
        sb.seed_loop(sb.make_loop(pr))
        proc = sb.run_cli(["90", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertIn("escalated", proc.stdout)
        self.assertNotIn("AI 评审收敛判定: 已收敛", proc.stdout)

        doc["pulls"]["90"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(
                head, round=3, status="active", findings=[{"severity": "Important", "summary": "still open"}]
            )))
        ]
        sb.write_doc(doc)
        proc2 = sb.run_cli(["90", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertIn("轮次上限", proc2.stdout)
        self.assertNotIn("AI 评审收敛判定: 已收敛", proc2.stdout)

    def test_identity_verified_via_viewer_login_and_forged_author_or_bad_version_ignored(self) -> None:
        sb = self.sb
        pr = sb.create_pr(91)
        head = pr["headRefOid"]
        doc = sb.read_doc()
        doc["viewer_login"] = "custom-action[bot]"
        doc["pulls"]["91"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(head, status="converged")), cid=1, author="mallory"),
            sb.sticky_comment(sb.marker(sb.ledger_payload(head, status="converged", round=2)), cid=2, author="custom-action[bot]"),
        ]
        sb.write_doc(doc)
        sb.seed_loop(sb.make_loop(pr))
        proc = sb.run_cli(["91", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("AI 评审收敛判定: 已收敛", proc.stdout)
        self.assertIn("custom-action[bot]", proc.stdout)
        self.assertIn("comment", proc.stdout.lower())

        doc["pulls"]["91"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(head, version=2, status="converged")), cid=3, author="custom-action[bot]")
        ]
        sb.write_doc(doc)
        proc2 = sb.run_cli(["91", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertIn("无有效 Review Ledger", proc2.stdout)
        self.assertNotIn("AI 评审收敛判定: 已收敛", proc2.stdout)

    def test_secret_gate_disabled_and_review_standard_snapshot_drift(self) -> None:
        sb = self.sb
        pr = sb.create_pr(92, labels=[])
        head = pr["headRefOid"]
        doc = sb.read_doc()
        doc["pulls"]["92"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(
                head, status="converged", review_rules_sha="f" * 40
            )))
        ]
        doc["variables"] = {"SAGITTARIUS_REVIEW_MODEL": "claude-custom-review-model"}
        sb.write_doc(doc)
        sb.seed_loop(sb.make_loop(pr))
        FileSecretGateStore(sb.data_dir).set_secret_disabled("acme/demo", True)
        data_before = sb.data_tree()

        proc = sb.run_cli(["92", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("禁用", proc.stdout)
        self.assertIn("ANTHROPIC_API_KEY", proc.stdout)
        self.assertIn("claude-custom-review-model", proc.stdout)
        self.assertIn("review_model", proc.stdout)
        self.assertIn("漂移", proc.stdout)
        self.assertIn("有漂移", proc.stdout)
        self.assertIn("claude-review:auto label: 不存在", proc.stdout)
        self.assertNotIn("rules_fingerprint", proc.stdout.split("评审标准快照漂移:")[1].splitlines()[0])
        self.assertEqual(data_before, sb.data_tree(), "status never clears secret gate or writes loop state")

        doc = sb.read_doc()
        doc["remote_file_overrides"] = {"develop:REVIEW.md": "rule v2 changed"}
        sb.write_doc(doc)
        proc2 = sb.run_cli(["92", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertIn("rules_fingerprint", proc2.stdout)

    def test_review_md_fallback_to_default_branch_and_absent_fixed_value(self) -> None:
        sb = self.sb
        pr = sb.create_pr(93)
        doc = sb.read_doc()
        doc["remote_file_overrides"] = {"develop:REVIEW.md": False}
        doc["review_rules"] = None
        doc["remote_file_overrides"]["main:REVIEW.md"] = "main-default-rules"
        sb.write_doc(doc)
        sb.seed_loop(sb.make_loop(
            pr,
            standard_snapshot=ReviewStandardSnapshot(
                ACTION_SHA,
                DEFAULT_REVIEW_MODEL,
                hashlib.sha256(b"main-default-rules").hexdigest(),
            ),
        ))
        proc = sb.run_cli(["93", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn(hashlib.sha256(b"main-default-rules").hexdigest(), proc.stdout)
        self.assertIn("无漂移", proc.stdout)

        doc = sb.read_doc()
        doc["remote_file_overrides"]["main:REVIEW.md"] = False
        sb.write_doc(doc)
        proc2 = sb.run_cli(["93", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertIn("rules_fingerprint=absent", proc2.stdout)
        self.assertIn("有漂移", proc2.stdout)

    def test_selector_resolution_by_session_owner_branch_unique_and_ambiguity(self) -> None:
        sb = self.sb
        pr1 = sb.create_pr(31, head_branch="feature/issue-31-one")
        pr2 = sb.create_pr(32, head_branch="feature/issue-32-two")
        loop_old = sb.make_loop(pr1, session_id="s-owner", status=LoopStatus.STOPPED, pr_url=pr1["url"])
        loop_new = sb.make_loop(pr2, session_id="s-owner", status=LoopStatus.PAUSED, pause_reason=PauseReason.DIRTY_WORKTREE, pr_url=pr2["url"])
        store = FileLoopStateStore(sb.data_dir)
        store.save_loop(loop_old)
        store.save_loop(loop_new)

        proc = sb.run_cli(["--root", str(sb.root), "--session-id", "s-owner"])
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("#32", proc.stdout)
        self.assertIn("paused", proc.stdout)
        self.assertIn("dirty-worktree", proc.stdout)

        proc_url = sb.run_cli([pr1["url"], "--root", str(sb.root), "--session-id", "other-session"])
        self.assertEqual(0, proc_url.returncode, proc_url.stderr)
        self.assertIn("#31", proc_url.stdout)

        sb2 = ReviewStatusSandbox(Path(self.tmp_ctx.name) / "second")
        pr_only = sb2.create_pr(55, head_branch="feature/issue-55-branch")
        sb2.seed_loop(sb2.make_loop(pr_only, session_id="creator-session", local_branch=pr_only["headRefName"], worktree=str(sb2.root)))
        proc_b = sb2.run_cli(["--root", str(sb2.root), "--session-id", "unknown-session"])
        self.assertEqual(0, proc_b.returncode, proc_b.stderr)
        self.assertIn("#55", proc_b.stdout)

        other_pr = sb2.create_pr(56, head_branch="feature/issue-56-other")
        sb2.seed_loop(sb2.make_loop(other_pr, session_id="second-session", local_branch=pr_only["headRefName"], worktree=str(sb2.root), head_branch=pr_only["headRefName"]))
        sb2.git("switch", "-q", pr_only["headRefName"])
        proc_amb = sb2.run_cli(["--root", str(sb2.root), "--session-id", "third-unknown"])
        self.assertEqual(0, proc_amb.returncode, proc_amb.stderr)
        self.assertIn("未自动选择", proc_amb.stdout)
        self.assertIn("未接管", proc_amb.stdout)

    def test_shared_lock_held_externally_does_not_block_status_and_nothing_written(self) -> None:
        sb = self.sb
        pr = sb.create_pr(93)
        sb.seed_loop(sb.make_loop(pr, status=LoopStatus.PAUSED, pause_reason=PauseReason.SESSION_CLOSED))
        lock_path = sb.data_dir / "review-loops.lock"
        state_path = sb.data_dir / "review-loops.json"
        st_before = state_path.stat()
        lock_st_before = lock_path.stat()
        fd = os.open(str(lock_path), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            proc = sb.run_cli(["93", "--root", str(sb.root), "--session-id", "sess-1"])
            self.assertEqual(0, proc.returncode, proc.stderr)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(st_before.st_mtime_ns, state_path.stat().st_mtime_ns)
        self.assertEqual(lock_st_before.st_mtime_ns, lock_path.stat().st_mtime_ns)

    def test_exit_codes_0_1_2_and_no_secret_leak_and_corruption_handling(self) -> None:
        sb = self.sb
        sb.create_pr(94)
        non_git = Path(self.tmp_ctx.name) / "plain-dir"
        non_git.mkdir()
        self.assertEqual(2, sb.run_cli(["94", "--root", str(non_git)]).returncode)
        self.assertEqual(2, sb.run_cli(["94", "--root", str(non_git / "missing")]).returncode)

        for bad in ("abc", "0", "-7", "https://gitlab.com/acme/demo/pull/94", "https://github.com/acme/demo/issues/94"):
            with self.subTest(selector=bad):
                res = sb.run_cli(["--root", str(sb.root), "--", bad]) if bad.startswith("-") else sb.run_cli([bad, "--root", str(sb.root)])
                self.assertEqual(2, res.returncode, res.stdout + res.stderr)

        missing = sb.run_cli(["999", "--root", str(sb.root)])
        self.assertEqual(1, missing.returncode, missing.stdout)
        self.assertIn("不存在", missing.stderr + missing.stdout)

        doc = sb.read_doc()
        doc["pr_view_perm_403"] = True
        sb.write_doc(doc)
        denied = sb.run_cli(["94", "--root", str(sb.root)])
        self.assertEqual(1, denied.returncode)
        self.assertNotIn("super-secret-gh-token", denied.stdout + denied.stderr)
        self.assertNotIn("super-secret-gh-token", str(denied))

        doc = sb.read_doc()
        doc.pop("pr_view_perm_403")
        doc["pr_view_auth_401"] = True
        sb.write_doc(doc)
        unauth = sb.run_cli(["94", "--root", str(sb.root)])
        self.assertEqual(1, unauth.returncode)
        self.assertNotIn("super-secret-gh-token", unauth.stdout + unauth.stderr)
        self.assertIn("gh auth login", unauth.stderr + unauth.stdout)

        doc = sb.read_doc()
        doc["pr_view_auth_401"] = False
        sb.write_doc(doc)
        state_file = sb.data_dir / "review-loops.json"
        state_file.write_bytes(b"{corrupted-json-bytes")
        corrupt_run = sb.run_cli(["94", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(1, corrupt_run.returncode)
        self.assertIn("损坏", corrupt_run.stdout + corrupt_run.stderr)
        self.assertEqual(b"{corrupted-json-bytes", state_file.read_bytes())

        for extra in (["frobnicate"], ["status", "--bogus-flag"]):
            p = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "cli.py"), "review", *extra],
                cwd=str(sb.root), env=sb.env, capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(2, p.returncode, p.stderr)

        state_file.unlink()
        with mock.patch.dict(os.environ, sb.env, clear=True):
            in_proc = cli_main(["review", "status", "94", "--root", str(sb.root), "--session-id", "s"])
            self.assertEqual(0, in_proc)
            with self.assertRaises(SystemExit) as ctx:
                cli_main(["review", "status", "--bogus-option"])
            self.assertEqual(2, ctx.exception.code)

    def test_github_api_rate_limit_error_prints_retryable_hint_without_secret_leak(self) -> None:
        sb = self.sb
        sb.create_pr(96)
        doc = sb.read_doc()
        doc["pr_view_rate_limit_429"] = True
        sb.write_doc(doc)
        proc = sb.run_cli(["96", "--root", str(sb.root)])
        self.assertEqual(1, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn("GitHub API 限流", proc.stderr)
        self.assertIn("可重试", proc.stderr)
        self.assertNotIn("super-secret-gh-token", proc.stdout + proc.stderr)
        log = sb.sandbox.read_gh_log()
        self.assertTrue(log, "status must have attempted a read-only gh call")
        for entry in log:
            args = entry["args"]
            if args[:2] == ["api"]:
                self.assertNotIn("-X", args)
        doc.pop("pr_view_rate_limit_429")
        sb.write_doc(doc)

    def test_paused_resume_never_triggered_by_status_and_loop_states_rendered(self) -> None:
        sb = self.sb
        for idx, st in enumerate((LoopStatus.PENDING, LoopStatus.FIXING, LoopStatus.CONVERGED, LoopStatus.STOPPED, LoopStatus.CLOSED, LoopStatus.MERGED)):
            n = 200 + idx
            branch = f"feature/issue-{n}-state"
            pr = sb.create_pr(n, head_branch=branch, local_branch=f"worktree-local-{n}")
            sb.git("switch", "-q", f"worktree-local-{n}")
            loop = sb.make_loop(pr, session_id=f"session-{st.value}", status=st, local_branch=f"worktree-local-{n}")
            sb.seed_loop(loop)
            proc = sb.run_cli([str(n), "--root", str(sb.root), "--session-id", f"session-{st.value}"])
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn(st.value, proc.stdout)
            persisted = FileLoopStateStore(sb.data_dir).snapshot()
            found = [l for l in persisted.loops if l.pr_number == n][0]
            self.assertEqual(st, found.status)

    def test_mirror_switch_injected_action_sha_drifts_snapshot_and_assets_port(self) -> None:
        sb = self.sb
        pr = sb.create_pr(95, labels=["claude-review:auto"])
        head = pr["headRefOid"]
        doc = sb.read_doc()
        doc["pulls"]["95"]["comments"] = [
            sb.sticky_comment(sb.marker(sb.ledger_payload(head, status="converged")))
        ]
        sb.write_doc(doc)
        loop = sb.make_loop(pr)
        sb.seed_loop(loop)
        mirror_sha = "9" * 40
        mirror_catalog = CiAssetCatalog(action_repo="mirror-org/claude-code-action", action_sha=mirror_sha)
        data_before = sb.data_tree()
        out_buf = io.StringIO()
        args = argparse.Namespace(
            review_command="status", selector="95", root=str(sb.root), session_id="sess-1"
        )
        with mock.patch.dict(os.environ, sb.env, clear=True), redirect_stdout(out_buf):
            code = ReviewCli(asset_catalog=mirror_catalog).execute(args)
        text = out_buf.getvalue()
        self.assertEqual(0, code, text)
        self.assertIn(mirror_sha, text)
        self.assertIn("action_sha", text)
        self.assertIn("有漂移", text)
        self.assertEqual(data_before, sb.data_tree(), "mirror-drift status remains strictly read-only")

    def test_missing_claude_plugin_data_degrades_read_only_without_state_files(self) -> None:
        sb = self.sb
        pr = sb.create_pr(96)
        env = dict(sb.env)
        env.pop("CLAUDE_PLUGIN_DATA", None)
        proc = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "cli.py"), "review", "status", str(pr["number"]), "--root", str(sb.root)],
            cwd=str(sb.root), env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(0, proc.returncode, proc.stderr + proc.stdout)
        self.assertIn("未接管", proc.stdout)
        self.assertFalse(list(sb.root.rglob("review-loops.json")))
        self.assertFalse(list(sb.root.rglob("review-loops.lock")))


if __name__ == "__main__":
    unittest.main()
