"""Primary-seam CLI tests for `review prepare` and `review verify` (Issue #18).

Uses real local git/worktrees + bare origin + the shared FakeGhCli JSON state +
PATH-isolated fake toolchains and lightweight real Makefile commands, with zero
network access to GitHub or Anthropic.
"""

from __future__ import annotations

import json
import shlex
import argparse
from dataclasses import replace as dc_replace
import tempfile
import unittest
from pathlib import Path

from adapters.review_cli import ReviewCli
from adapters.review_format import ReviewReportFormatter
from adapters.review_verify import (
    EnvironmentVerificationPolicyLoader,
    LocalVerificationDeclarationParser,
    VerificationTailSummarizer,
)
from adapters.review_store import FileLoopStateStore
from review.model import (
    CommandExecutionRecord,
    LoopStatus,
    PauseReason,
    ReviewFixPolicy,
    ReviewLoop,
    ReviewUsageError,
    VerificationCommand,
    VerificationPlan,
    VerificationProcessResult,
    VerificationOutcomeKind,
    VerificationPolicy,
)
from review.use_case import VerificationExecutor
from tests.test_review_attach_stop_cli import FakeClock, RecordingSleeper, ReviewLoopControlSandbox

BOT = "github-actions[bot]"
VIEWER = "octocat"


class ReviewFixSandbox:
    """Composition wrapper over ReviewLoopControlSandbox for #18 vertical tests."""

    def __init__(self, tmp: Path) -> None:
        self.ctl = ReviewLoopControlSandbox(tmp)
        self.tool_calls_path = tmp / "tool-calls.jsonl"
        self.ctl.sandbox.env["TOOL_CALLS_LOG"] = str(self.tool_calls_path)
        self.ctl.sandbox.env["REAL_PYTHON"] = ""

    @property
    def root(self) -> Path:
        return self.ctl.root

    @property
    def env(self) -> dict[str, str]:
        return self.ctl.env

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return self.ctl.git(*args, cwd=cwd)

    def loop_for(self, session_id: str, pr_number: int):
        return self.ctl.loop_for(session_id, pr_number)

    def run_cli(
        self,
        verb: str,
        args: list[str],
        env_extra: dict[str, str] | None = None,
        subprocess_mode: bool = False,
    ) -> tuple[int, str, str]:
        return self.ctl.run_cli(verb, args, env_extra=env_extra, subprocess_mode=subprocess_mode)

    def seed_findings_ledger(
        self,
        pr_number: int,
        head: str,
        findings: list[dict],
        round_no: int = 1,
        status: str = "active",
        review_rules_sha: str = "",
    ) -> None:
        payload = {
            "version": 1,
            "round": round_no,
            "last_reviewed_head_sha": head,
            "status": status,
            "findings": findings,
            "review_rules_sha": review_rules_sha,
        }
        marker = self.ctl.marker(payload)
        body = f"<!-- claude-review-summary:v1 -->\n## AI Review Summary\nImportant 列表见 Ledger。\n{marker}\n"
        doc = self.ctl.read_doc()
        comments = [
            c for c in doc["pulls"][str(pr_number)].get("comments", [])
            if not (isinstance(c, dict) and str(c.get("body", "")).startswith("<!-- claude-review-summary:v1 -->"))
        ]
        comments.append({
            "id": 8801,
            "author": BOT,
            "body": body,
            "html_url": f"https://github.com/acme/demo/pull/{pr_number}#issuecomment-8801",
            "created_at": "2026-12-30T02:00:00Z",
            "updated_at": "2026-12-30T02:00:00Z",
        })
        doc["pulls"][str(pr_number)]["comments"] = comments
        self.ctl.write_doc(doc)

    def default_findings(self, path: str = "src/handler.py") -> list[dict]:
        return [
            {
                "severity": "Important",
                "summary": "空指针未保护，需增加 None 判断",
                "path": path,
                "line": 12,
                "fingerprint": "imp-1",
            },
            {
                "severity": "Nit",
                "summary": "建议变量名再短一点",
                "path": "src/other.py",
                "line": 5,
                "fingerprint": "nit-1",
            },
            {
                "severity": "Pre-existing",
                "summary": "历史遗留错误处理问题",
                "path": "src/legacy.py",
                "line": 40,
                "fingerprint": "pre-1",
            },
        ]

    def setup_watching_pr(
        self,
        number: int = 18,
        fixture_files: dict[str, str] | None = None,
        findings: list[dict] | None = None,
        round_no: int = 1,
        session_id: str = "sess-1",
        **pr_extra: object,
    ) -> dict:
        pr = self.ctl.create_pr(number, **pr_extra)
        files = fixture_files
        if files is None:
            files = {
                "Makefile": (
                    ".PHONY: test lint\n"
                    "test:\n\t@printf 'fixture-tests-ok\\n'\n"
                    "lint:\n\t@printf 'fixture-lint-ok\\n'\n"
                )
            }
        if files:
            for rel, content in files.items():
                target = self.root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            self.git("add", *files.keys())
            self.git("commit", "-q", "-m", "test: add native verification fixtures")
            head_branch = str(pr["headRefName"])
            self.git("push", "-q", "origin", f"HEAD:refs/heads/{head_branch}")
        sha = self.git("rev-parse", "HEAD")
        doc = self.ctl.read_doc()
        doc["pulls"][str(number)]["headRefOid"] = sha
        self.ctl.write_doc(doc)
        code, out, err = self.run_cli(
            "attach", [str(number), "--root", str(self.root), "--session-id", session_id]
        )
        if code != 0:
            raise AssertionError(f"attach setup failed: {code} {out} {err}")
        self.seed_findings_ledger(
            number,
            sha,
            self.default_findings() if findings is None else findings,
            round_no=round_no,
        )
        self.clear_log()
        fresh = dict(self.ctl.read_doc()["pulls"][str(number)])
        fresh["headRefOid"] = sha
        return fresh

    def clear_log(self) -> None:
        self.ctl.clear_log()

    def gh_log(self) -> list[dict]:
        return self.ctl.gh_log()

    def remote_mutations(self) -> list[list[str]]:
        mutations: list[list[str]] = []
        for entry in self.gh_log():
            args = list(entry["args"])
            if not args:
                continue
            if args[0] == "pr" and len(args) >= 2 and args[1] not in ("view", "checks", "list"):
                mutations.append(args)
            elif args[0] == "issue" and len(args) >= 2 and args[1] != "list":
                mutations.append(args)
            elif args[0] == "secret" and (len(args) < 2 or args[1] != "list"):
                mutations.append(args)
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
                query_values.extend(a.split("=", 1)[1] for a in args if a.startswith("query="))
                for q in query_values:
                    if q.lstrip().lower().startswith("mutation"):
                        mutations.append(args)
                if (method != "GET" and not is_graphql) or "--input" in args:
                    if not is_graphql:
                        mutations.append(args)
            if self._has_thread_mutation(args):
                mutations.append(args)
        return mutations

    def _has_thread_mutation(self, args: list[str]) -> bool:
        joined = " ".join(args).lower()
        needles = (
            "resolvereviewthread",
            "unresolvereviewthread",
            "dismisspullrequestreview",
            "dismissreview",
            "minimizecomment",
        )
        return any(n in joined for n in needles)

    def tool_invocations(self) -> list[dict]:
        if not self.tool_calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.tool_calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def install_fake_tool(
        self,
        name: str,
        exit_code: int = 0,
        stdout_text: str = "",
        stderr_text: str = "",
        require_noninteractive: bool = False,
    ) -> None:
        guard = (
            'if [ -z "$CI" ] || [ "$GIT_TERMINAL_PROMPT" != "0" ]; then echo "interactive-env-rejected" >&2; exit 97; fi\n'
            if require_noninteractive
            else ""
        )
        script = (
            "#!/bin/sh\n"
            + guard
            + 'python3 -c \'import json,os,sys; p=os.environ["TOOL_CALLS_LOG"]; '
            + 'open(p,"a",encoding="utf-8").write(json.dumps({"tool":sys.argv[1],"argv":sys.argv[2:]})+"\\n")\' '
            + shlex.quote(name)
            + ' "$@"\n'
        )
        if stdout_text:
            script += f"printf '%s\\n' {shlex.quote(stdout_text)}\n"
        if stderr_text:
            script += f"printf '%s\\n' {shlex.quote(stderr_text)} >&2\n"
        script += f"exit {exit_code}\n"
        target = self.ctl.sandbox.bin_dir / name
        target.write_text(script, encoding="utf-8")
        target.chmod(0o755)

    def assert_clean_remote_and_scene(self, number: int, expected_head: str) -> None:
        if self.remote_mutations():
            raise AssertionError(f"unexpected remote mutations: {self.remote_mutations()}")
        bare_sha = self.bare_branch_sha(number)
        if bare_sha != expected_head:
            raise AssertionError(f"bare origin branch moved: {bare_sha} != {expected_head}")

    def bare_branch_sha(self, number: int) -> str:
        pr = self.ctl.read_doc()["pulls"][str(number)]
        branch = pr["headRefName"]
        return self.ctl.sandbox.git_at(
            self.ctl.sandbox.tmp,
            "--git-dir",
            str(self.ctl.sandbox.bare),
            "rev-parse",
            f"refs/heads/{branch}",
        )


class ReviewPrepareHappyPathTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = ReviewFixSandbox(Path(self.tmp_ctx.name))

    def test_prepare_enters_fixing_with_actionable_summary_and_plan_without_commit_or_push(self) -> None:
        sb = self.sb
        pr = sb.setup_watching_pr(18)
        head = pr["headRefOid"]
        settings_before = sb.ctl.sandbox.settings_sha256()

        code, out, err = sb.run_cli(
            "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
        )

        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertIsNone(loop.pause_reason)
        self.assertEqual(head, loop.head_sha)
        self.assertEqual(1, loop.cursor_round)

        self.assertIn("开放 Important", out)
        self.assertIn("src/handler.py:12", out)
        self.assertIn("空指针未保护", out)
        self.assertIn("make test", out)
        self.assertIn("验证计划", out)
        self.assertIn("当前会话模型", out)
        # Nit and Pre-existing are displayed only in non-fixing scope notes, never in fix list.
        self.assertIn("Nit", out)
        self.assertIn("Pre-existing", out)
        self.assertIn("不触发修复", out)

        self.assertEqual(head, sb.git("rev-parse", "HEAD"))
        self.assertEqual("", sb.git("status", "--porcelain"))
        self.assertEqual(head, sb.bare_branch_sha(18))
        self.assertEqual([], sb.remote_mutations())
        self.assertEqual(settings_before, sb.ctl.sandbox.settings_sha256())

    def test_prepare_accepts_pr_url_selector_in_subprocess_mode(self) -> None:
        sb = self.sb
        pr = sb.setup_watching_pr(118)
        code, out, err = sb.run_cli(
            "prepare",
            [pr["url"], "--root", str(sb.root), "--session-id", "sess-1"],
            subprocess_mode=True,
        )
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("sess-1", 118)
        assert loop is not None
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertIn("review prepare", out)

    def test_prepare_nit_only_and_pre_existing_only_never_enter_fixing(self) -> None:
        for idx, findings in enumerate(
            (
                [{"severity": "Nit", "summary": "可选命名改进", "path": "src/a.py", "line": 1}],
                [{"severity": "Pre-existing", "summary": "老问题仅汇总", "path": "src/b.py", "line": 2}],
            ),
            start=1,
        ):
            with self.subTest(findings=findings):
                sb = self.sb
                num = 200 + idx
                sb.setup_watching_pr(num, findings=findings)
                code, out, err = sb.run_cli(
                    "prepare", [str(num), "--root", str(sb.root), "--session-id", "sess-1"]
                )
                self.assertNotEqual(0, code, out + err)
                loop = sb.loop_for("sess-1", num)
                assert loop is not None
                self.assertNotEqual(LoopStatus.FIXING, loop.status)
                self.assertEqual(LoopStatus.WATCHING, loop.status)
                self.assertIn("不触发修复", out + err)
                self.assertEqual([], sb.remote_mutations())


class ReviewPrepareWorkspaceGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.base = Path(self.tmp_ctx.name)
        self.counter = 0

    def new_sandbox(self) -> ReviewFixSandbox:
        self.counter += 1
        return ReviewFixSandbox(self.base / f"case-{self.counter}")

    def assert_paused_with(self, sb: ReviewFixSandbox, num: int, reason: PauseReason, out: str, code: int) -> None:
        self.assertEqual(1, code, out)
        loop = sb.loop_for("sess-1", num)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(reason, loop.pause_reason)
        self.assertIn(reason.value, out)

    def test_workspace_mismatch_other_worktree_pauses_without_touching_scene(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        wt2 = sb.root.parent / "wt-other"
        sb.git("worktree", "add", "-q", "-b", "worktree-other", str(wt2), "develop")
        code, out, err = sb.run_cli(
            "prepare", ["18", "--root", str(wt2), "--session-id", "sess-1"]
        )
        self.assertEqual(1, code, out + err)
        self.assert_paused_with(sb, 18, PauseReason.WORKSPACE_MISMATCH, out, code)

    def test_branch_mismatch_detached_wrong_branch_and_unmapped_worktree(self) -> None:
        for mode in ("detached", "develop", "worktree-unmapped"):
            with self.subTest(mode=mode):
                sb = self.new_sandbox()
                sb.setup_watching_pr(18)
                if mode == "detached":
                    sb.git("switch", "-q", "--detach")
                elif mode == "develop":
                    sb.git("switch", "-q", "develop")
                else:
                    sb.git("switch", "-q", "-c", "worktree-unmapped")
                code, out, err = sb.run_cli(
                    "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
                )
                self.assert_paused_with(sb, 18, PauseReason.BRANCH_MISMATCH, out, code)

    def test_verified_worktree_branch_mapping_enters_fixing(self) -> None:
        sb = self.new_sandbox()
        local_wt = "worktree-fix18"
        remote_branch = "feature/issue-318-topic"
        sb.git("switch", "-q", "-c", local_wt, "develop")
        (sb.root / "src").mkdir(exist_ok=True)
        (sb.root / "src" / "handler.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        (sb.root / "Makefile").write_text(
            ".PHONY: test\ntest:\n\t@printf 'ok\n'\n", encoding="utf-8"
        )
        sb.git("add", "src/handler.py", "Makefile")
        sb.git("commit", "-q", "-m", "feat: worktree branch change")
        sb.git("push", "-q", "-u", "origin", f"{local_wt}:refs/heads/{remote_branch}")
        sha = sb.git("rev-parse", "HEAD")
        doc = sb.ctl.read_doc()
        pr = {
            "number": 318,
            "state": "OPEN",
            "url": "https://github.com/acme/demo/pull/318",
            "title": "feat: worktree branch",
            "body": "",
            "mergedAt": None,
            "headRefName": remote_branch,
            "headRefOid": sha,
            "baseRefName": "develop",
            "headRepositoryNameWithOwner": "acme/demo",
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
        doc["pulls"]["318"] = pr
        sb.ctl.write_doc(doc)
        code, out, err = sb.run_cli(
            "attach", ["318", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assertEqual(0, code, out + err)
        sb.seed_findings_ledger(318, sha, sb.default_findings("src/handler.py"))
        sb.clear_log()
        code, out, err = sb.run_cli(
            "prepare", ["318", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("sess-1", 318)
        assert loop is not None
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertEqual(local_wt, loop.local_branch)
        self.assertEqual(remote_branch, loop.head_branch)

    def test_dirty_worktree_pauses_and_never_stashes_or_discards_user_scene(self) -> None:
        sb = self.new_sandbox()
        pr = sb.setup_watching_pr(18)
        target = sb.root / "change-18.txt"
        target.write_text("user uncommitted edit keep me\n", encoding="utf-8")
        staged = sb.root / "staged-new.txt"
        staged.write_text("staged content\n", encoding="utf-8")
        sb.git("add", "staged-new.txt")
        untracked = sb.root / "unexpected-scratch.log"
        untracked.write_text("untracked artifact\n", encoding="utf-8")

        code, out, err = sb.run_cli(
            "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assert_paused_with(sb, 18, PauseReason.DIRTY_WORKTREE, out, code)
        self.assertEqual("user uncommitted edit keep me\n", target.read_text(encoding="utf-8"))
        self.assertEqual("staged content\n", staged.read_text(encoding="utf-8"))
        self.assertEqual("untracked artifact\n", untracked.read_text(encoding="utf-8"))
        self.assertEqual("", sb.git("stash", "list"))
        self.assertIn("staged-new.txt", sb.git("diff", "--cached", "--name-only"))
        self.assertEqual(pr["headRefOid"], sb.git("rev-parse", "HEAD"))
        self.assertEqual([], sb.remote_mutations())
        self.assertIn("dirty-worktree", out)

    def test_unknown_head_remote_advanced_or_local_commit_never_force_overwritten(self) -> None:
        # Remote advanced (user/other session pushed)
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        other_sha = "c" * 40
        doc = sb.ctl.read_doc()
        doc["pr_head_overrides"] = {"18": other_sha}
        sb.ctl.write_doc(doc)
        code, out, err = sb.run_cli(
            "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assert_paused_with(sb, 18, PauseReason.UNKNOWN_HEAD, out, code)
        self.assertEqual([], sb.remote_mutations())

        # Local commit ahead of loop.head_sha (user committed locally, worktree clean)
        sb2 = self.new_sandbox()
        pr2 = sb2.setup_watching_pr(18)
        (sb2.root / "local-note.txt").write_text("local commit\n", encoding="utf-8")
        sb2.git("add", "local-note.txt")
        sb2.git("commit", "-q", "-m", "feat: local user commit")
        local_head = sb2.git("rev-parse", "HEAD")
        code2, out2, err2 = sb2.run_cli(
            "prepare", ["18", "--root", str(sb2.root), "--session-id", "sess-1"]
        )
        self.assert_paused_with(sb2, 18, PauseReason.UNKNOWN_HEAD, out2, code2)
        self.assertEqual(local_head, sb2.git("rev-parse", "HEAD"))
        self.assertEqual(pr2["headRefOid"], sb2.bare_branch_sha(18))

    def test_draft_and_closed_and_merged_pr_never_enter_fixing(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        doc = sb.ctl.read_doc()
        doc["pulls"]["18"]["isDraft"] = True
        sb.ctl.write_doc(doc)
        code, out, err = sb.run_cli(
            "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assert_paused_with(sb, 18, PauseReason.CONVERTED_TO_DRAFT, out, code)
        self.assertIn("converted-to-draft", out)

        sb2 = self.new_sandbox()
        sb2.setup_watching_pr(18)
        doc2 = sb2.ctl.read_doc()
        doc2["pulls"]["18"]["state"] = "CLOSED"
        sb2.ctl.write_doc(doc2)
        code2, out2, err2 = sb2.run_cli(
            "prepare", ["18", "--root", str(sb2.root), "--session-id", "sess-1"]
        )
        self.assertEqual(1, code2, out2 + err2)
        loop2 = sb2.loop_for("sess-1", 18)
        assert loop2 is not None
        self.assertIn(loop2.status, (LoopStatus.CLOSED, LoopStatus.PAUSED))
        self.assertNotEqual(LoopStatus.FIXING, loop2.status)

        sb3 = self.new_sandbox()
        sb3.setup_watching_pr(18)
        doc3 = sb3.ctl.read_doc()
        doc3["pulls"]["18"]["state"] = "MERGED"
        sb3.ctl.write_doc(doc3)
        code3, out3, err3 = sb3.run_cli(
            "prepare", ["18", "--root", str(sb3.root), "--session-id", "sess-1"]
        )
        self.assertEqual(1, code3, out3 + err3)
        loop3 = sb3.loop_for("sess-1", 18)
        assert loop3 is not None
        self.assertIn(loop3.status, (LoopStatus.MERGED, LoopStatus.PAUSED))

    def test_merge_conflict_and_needs_rebase_pause_never_auto_merge_or_rebase(self) -> None:
        for field, value, expected in (
            ("mergeable", "CONFLICTING", PauseReason.MERGE_CONFLICT),
            ("mergeStateStatus", "DIRTY", PauseReason.MERGE_CONFLICT),
            ("mergeStateStatus", "BEHIND", PauseReason.NEEDS_REBASE),
        ):
            with self.subTest(field=field, value=value):
                sb = self.new_sandbox()
                pr = sb.setup_watching_pr(18)
                doc = sb.ctl.read_doc()
                doc["pulls"]["18"][field] = value
                sb.ctl.write_doc(doc)
                refs_before = sb.git("show-ref")
                code, out, err = sb.run_cli(
                    "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
                )
                self.assert_paused_with(sb, 18, expected, out, code)
                self.assertEqual(refs_before, sb.git("show-ref"))
                self.assertEqual(pr["headRefOid"], sb.git("rev-parse", "HEAD"))
                self.assertEqual([], sb.remote_mutations())

    def test_merge_state_blocked_alone_is_not_treated_as_merge_conflict(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        doc = sb.ctl.read_doc()
        doc["pulls"]["18"]["mergeStateStatus"] = "BLOCKED"
        sb.ctl.write_doc(doc)
        code, out, err = sb.run_cli(
            "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assertEqual(0, code, out + err)

    def test_paused_and_already_fixing_and_non_git_and_bad_selector_exit_codes(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        loop.pause(PauseReason.REVIEW_TIMEOUT, 1234.0)
        FileLoopStateStore(sb.ctl.data_dir).save_loop(loop)
        code, out, err = sb.run_cli(
            "prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"]
        )
        self.assertEqual(1, code, out + err)
        after = sb.loop_for("sess-1", 18)
        assert after is not None
        self.assertEqual(LoopStatus.PAUSED, after.status)
        self.assertEqual(PauseReason.REVIEW_TIMEOUT, after.pause_reason)

        sb2 = self.new_sandbox()
        sb2.setup_watching_pr(18)
        c1, o1, e1 = sb2.run_cli("prepare", ["18", "--root", str(sb2.root), "--session-id", "sess-1"])
        self.assertEqual(0, c1, o1 + e1)
        # Model edits code while in fixing; repeated prepare must not pause dirty-worktree or discard edits.
        (sb2.root / "edit.py").write_text("x = 1\n", encoding="utf-8")
        c2, o2, e2 = sb2.run_cli("prepare", ["18", "--root", str(sb2.root), "--session-id", "sess-1"])
        self.assertEqual(1, c2, o2 + e2)
        again = sb2.loop_for("sess-1", 18)
        assert again is not None
        self.assertEqual(LoopStatus.FIXING, again.status)
        self.assertEqual("x = 1\n", (sb2.root / "edit.py").read_text(encoding="utf-8"))

        # Exit code 2 for non-git --root, bad selector, missing session id
        non_git = self.base / "plain-dir"
        non_git.mkdir()
        for args, env_extra in (
            (["18", "--root", str(non_git), "--session-id", "sess-1"], None),
            (["not-a-pr", "--root", str(sb.root), "--session-id", "sess-1"], None),
            (
                ["18", "--root", str(sb.root), "--session-id", ""],
                {"CLAUDE_SESSION_ID": "", "CLAUDE_CODE_SESSION_ID": ""},
            ),
        ):
            with self.subTest(args=args):
                c, o, e = sb.run_cli("prepare", list(args), env_extra=env_extra)
                self.assertEqual(2, c, o + e)


class ReviewPrepareLedgerStandardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.base = Path(self.tmp_ctx.name)
        self.counter = 0

    def new_sandbox(self) -> ReviewFixSandbox:
        self.counter += 1
        return ReviewFixSandbox(self.base / f"case-{self.counter}")

    def run_prepare(self, sb: ReviewFixSandbox, num: int = 18) -> tuple[int, str, str]:
        return sb.run_cli("prepare", [str(num), "--root", str(sb.root), "--session-id", "sess-1"])

    def test_missing_stale_and_converged_ledger_never_drive_fix(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        doc = sb.ctl.read_doc()
        doc["pulls"]["18"]["comments"] = []
        sb.ctl.write_doc(doc)
        code, out, err = self.run_prepare(sb)
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIn("无有效 Review Ledger", out + err)

        sb2 = self.new_sandbox()
        pr2 = sb2.setup_watching_pr(18)
        sb2.seed_findings_ledger(18, "d" * 40, sb2.default_findings(), round_no=2)
        code2, out2, err2 = self.run_prepare(sb2)
        self.assertEqual(1, code2, out2 + err2)
        loop2 = sb2.loop_for("sess-1", 18)
        assert loop2 is not None
        self.assertEqual(LoopStatus.WATCHING, loop2.status)
        self.assertIn("过期评审", out2 + err2)

        sb3 = self.new_sandbox()
        pr3 = sb3.setup_watching_pr(18)
        sb3.seed_findings_ledger(18, pr3["headRefOid"], [], round_no=1, status="converged")
        code3, out3, err3 = self.run_prepare(sb3)
        self.assertEqual(1, code3, out3 + err3)
        loop3 = sb3.loop_for("sess-1", 18)
        assert loop3 is not None
        self.assertEqual(LoopStatus.CONVERGED, loop3.status)
        self.assertIn("converged", out3)

    def test_round_cap_at_3_or_escalated_status_pauses_escalated_but_round_2_allowed(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18, round_no=3)
        code, out, err = self.run_prepare(sb)
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.ESCALATED, loop.pause_reason)

        sb2 = self.new_sandbox()
        pr2 = sb2.setup_watching_pr(18, round_no=2)
        sb2.seed_findings_ledger(18, pr2["headRefOid"], sb2.default_findings(), round_no=2, status="escalated")
        code2, out2, err2 = self.run_prepare(sb2)
        self.assertEqual(1, code2, out2 + err2)
        loop2 = sb2.loop_for("sess-1", 18)
        assert loop2 is not None
        self.assertEqual(LoopStatus.PAUSED, loop2.status)
        self.assertEqual(PauseReason.ESCALATED, loop2.pause_reason)

        sb3 = self.new_sandbox()
        sb3.setup_watching_pr(18, round_no=2)
        code3, out3, err3 = self.run_prepare(sb3)
        self.assertEqual(0, code3, out3 + err3)
        loop3 = sb3.loop_for("sess-1", 18)
        assert loop3 is not None
        self.assertEqual(LoopStatus.FIXING, loop3.status)

    def test_ambiguous_or_conflicting_important_pauses_and_status_shows_it(self) -> None:
        for flag in ("ambiguous", "conflicting"):
            with self.subTest(flag=flag):
                sb = self.new_sandbox()
                findings = sb.default_findings()
                ambiguous_item = {
                    "severity": "Important",
                    "summary": "这里逻辑可能和预期冲突，含义不明确",
                    "path": "src/ambig.py",
                    "line": 8,
                    "fingerprint": "amb-1",
                }
                ambiguous_item[flag] = True
                findings.append(ambiguous_item)
                sb.setup_watching_pr(18, findings=findings)
                code, out, err = self.run_prepare(sb)
                self.assertEqual(1, code, out + err)
                loop = sb.loop_for("sess-1", 18)
                assert loop is not None
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertEqual("important-ambiguous", loop.pause_reason.value)
                self.assertIn("src/ambig.py", out)
                self.assertEqual([], sb.remote_mutations())

                scode, sout, serr = sb.run_cli("status", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
                self.assertEqual(0, scode, sout + serr)
                self.assertIn("important-ambiguous", sout)

    def test_visual_only_important_never_fixes_and_visual_mixed_excluded_from_fix_list(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        findings = [
            {"severity": "Important", "summary": "设计稿配色需调整", "path": "assets/mockup.png", "line": 1},
            {"severity": "Important", "summary": "代码逻辑空指针需判空", "path": "src/handler.py", "line": 3},
        ]
        sb.seed_findings_ledger(18, sb.git("rev-parse", "HEAD"), findings)
        code, out, err = self.run_prepare(sb)
        self.assertEqual(0, code, out + err)
        section1 = out.split("[1. 开放 Important 可执行修复摘要")[1].split("[2.")[0]
        self.assertIn("src/handler.py", section1)
        self.assertNotIn("assets/mockup.png", section1)
        self.assertIn("assets/mockup.png", out.split("[1. 开放 Important 可执行修复摘要")[1])

        sb2 = self.new_sandbox()
        pr2 = sb2.setup_watching_pr(18)
        only_visual = [
            {"severity": "Important", "summary": "视觉稿截图需重新设计", "path": "assets/screenshot.jpg", "line": 1}
        ]
        sb2.seed_findings_ledger(18, pr2["headRefOid"], only_visual)
        code2, out2, err2 = self.run_prepare(sb2)
        self.assertEqual(1, code2, out2 + err2)
        loop2 = sb2.loop_for("sess-1", 18)
        assert loop2 is not None
        self.assertNotEqual(LoopStatus.FIXING, loop2.status)
        self.assertIn("非代码", out2 + err2)

    def test_snapshot_drift_rules_model_action_and_absent_rules_fingerprint(self) -> None:
        # rules_fingerprint drift on base branch REVIEW.md
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        doc = sb.ctl.read_doc()
        doc["remote_file_overrides"] = {"develop:REVIEW.md": "rule v2 changed"}
        sb.ctl.write_doc(doc)
        code, out, err = self.run_prepare(sb)
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, loop.pause_reason)
        self.assertIn("rules_fingerprint", out)

        # review_model override drift via repo Actions variable
        sb2 = self.new_sandbox()
        sb2.setup_watching_pr(18)
        doc2 = sb2.ctl.read_doc()
        doc2["variables"] = {"SAGITTARIUS_REVIEW_MODEL": "another-review-model"}
        sb2.ctl.write_doc(doc2)
        code2, out2, err2 = self.run_prepare(sb2)
        self.assertEqual(1, code2, out2 + err2)
        loop2 = sb2.loop_for("sess-1", 18)
        assert loop2 is not None
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, loop2.pause_reason)
        self.assertIn("review_model", out2)

        # action_sha drift vs stored snapshot baseline
        sb3 = self.new_sandbox()
        sb3.setup_watching_pr(18)
        loop3 = sb3.loop_for("sess-1", 18)
        assert loop3 is not None and loop3.standard_snapshot is not None
        loop3.standard_snapshot = dc_replace(loop3.standard_snapshot, action_sha="f" * 40)
        FileLoopStateStore(sb3.ctl.data_dir).save_loop(loop3)
        code3, out3, err3 = self.run_prepare(sb3)
        self.assertEqual(1, code3, out3 + err3)
        loop3_after = sb3.loop_for("sess-1", 18)
        assert loop3_after is not None
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, loop3_after.pause_reason)
        self.assertIn("action_sha", out3)

        # REVIEW.md absent on base and fallback default -> fixed ABSENT_RULES_FINGERPRINT, never review_rules_sha
        sb4 = self.new_sandbox()
        sb4.git("switch", "-q", "develop")
        sb4.git("rm", "-q", "REVIEW.md")
        sb4.git("commit", "-q", "-m", "chore: drop review rules for absent test")
        sb4.git("push", "-q", "origin", "develop")
        sb4.git("switch", "-q", "develop")
        sb4.setup_watching_pr(18)
        pr4_loop = sb4.loop_for("sess-1", 18)
        assert pr4_loop is not None and pr4_loop.standard_snapshot is not None
        self.assertEqual("absent", pr4_loop.standard_snapshot.rules_fingerprint)
        sha4 = sb4.git("rev-parse", "HEAD")
        sb4.seed_findings_ledger(18, sha4, sb4.default_findings(), review_rules_sha=sha4)
        code4, out4, err4 = self.run_prepare(sb4)
        self.assertEqual(0, code4, out4 + err4)
        sb4.setup_watching_pr(19, session_id="sess-2")
        doc4 = sb4.ctl.read_doc()
        doc4["remote_file_overrides"] = {"develop:REVIEW.md": "newly added rules"}
        sb4.ctl.write_doc(doc4)
        code5, out5, err5 = sb4.run_cli(
            "prepare", ["19", "--root", str(sb4.root), "--session-id", "sess-2"]
        )
        self.assertEqual(1, code5, out5 + err5)
        loop19 = sb4.loop_for("sess-2", 19)
        assert loop19 is not None
        self.assertEqual(PauseReason.REVIEW_STANDARD_CHANGED, loop19.pause_reason)


class ReviewPrepareHumanAuthorityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.base = Path(self.tmp_ctx.name)
        self.counter = 0

    def new_sandbox(self) -> ReviewFixSandbox:
        self.counter += 1
        return ReviewFixSandbox(self.base / f"case-{self.counter}")

    def run_prepare(self, sb: ReviewFixSandbox, num: int = 18) -> tuple[int, str, str]:
        return sb.run_cli("prepare", [str(num), "--root", str(sb.root), "--session-id", "sess-1"])

    def test_excluded_action_and_command_comments_and_plain_discussion_do_not_block(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        doc = sb.ctl.read_doc()
        pr = doc["pulls"]["18"]
        pr["comments"].extend([
            {"id": 9001, "author": VIEWER, "body": "@claude review always", "url": "https://github.com/acme/demo/pull/18#issuecomment-9001"},
            {"id": 9002, "author": VIEWER, "body": "@claude review", "url": "https://github.com/acme/demo/pull/18#issuecomment-9002"},
            {"id": 9003, "author": VIEWER, "body": "@claude review stop", "url": "https://github.com/acme/demo/pull/18#issuecomment-9003"},
            {"id": 9004, "author": BOT, "body": "<!-- claude-review-finding:v1:fp-x -->\n请修改这里的命名", "url": "https://github.com/acme/demo/pull/18#issuecomment-9004"},
            {"id": 9005, "author": "reviewer-a", "body": "背景说明：这里沿用了原有的缓存策略，方便后续对比压测数据，仅供参考。", "url": "https://github.com/acme/demo/pull/18#issuecomment-9005"},
            {"id": 9006, "author": "reviewer-a", "body": "请问这个函数在什么条件下返回空列表？只是想了解行为。", "url": "https://github.com/acme/demo/pull/18#issuecomment-9006"},
            {"id": 9007, "author": "reviewer-b", "body": "LGTM，辛苦了！", "url": "https://github.com/acme/demo/pull/18#issuecomment-9007"},
            {"id": 9008, "author": "reviewer-b", "body": "为什么这里用字典而不是列表？", "url": "https://github.com/acme/demo/pull/18#issuecomment-9008"},
        ])
        pr["reviews"] = [
            {"author": BOT, "state": "COMMENTED", "body": "AI Review summary comment", "url": "https://github.com/acme/demo/pull/18#pullrequestreview-1"},
            {"author": "reviewer-b", "state": "APPROVED", "body": "LGTM", "url": "https://github.com/acme/demo/pull/18#pullrequestreview-2"},
        ]
        pr["review_threads"] = [
            {
                "id": "T-action-1",
                "isResolved": False,
                "isOutdated": False,
                "path": "src/handler.py",
                "url": "https://github.com/acme/demo/pull/18#discussion_r1",
                "comments": {
                    "nodes": [
                        {
                            "author": {"login": BOT},
                            "body": "<!-- claude-review-finding:v1:fp-1 -->\n这里存在空指针风险，请增加判空逻辑",
                            "url": "https://github.com/acme/demo/pull/18#discussion_r1",
                        }
                    ]
                },
            },
            {
                "id": "T-human-resolved",
                "isResolved": True,
                "isOutdated": False,
                "path": "src/old.py",
                "url": "https://github.com/acme/demo/pull/18#discussion_r2",
                "comments": {
                    "nodes": [
                        {
                            "author": {"login": "reviewer-a"},
                            "body": "请把这里改成旧方案名字（此线程已在 GitHub 标记 resolved）",
                            "url": "https://github.com/acme/demo/pull/18#discussion_r2",
                        }
                    ]
                },
            },
        ]
        sb.ctl.write_doc(doc)

        code, out, err = self.run_prepare(sb)
        self.assertEqual(0, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertIn("不阻塞", out)
        self.assertIn("背景说明", out)
        # Human comments never appear as actionable code Important items.
        section1 = out.split("[1. 开放 Important 可执行修复摘要")[1].split("[2.")[0]
        self.assertNotIn("背景说明", section1)
        self.assertNotIn("旧方案名字", section1)
        self.assertEqual([], sb.remote_mutations())

    def test_blocking_human_reviews_comments_objections_ambiguous_and_replies(self) -> None:
        cases = [
            (
                "changes_requested_empty_body",
                "body",
                {
                    "reviews": [
                        {"author": "reviewer-a", "state": "CHANGES_REQUESTED", "body": "", "url": "https://github.com/acme/demo/pull/18#prr-cr1"}
                    ],
                    "reviewDecision": "CHANGES_REQUESTED",
                },
                "CHANGES_REQUESTED",
                "https://github.com/acme/demo/pull/18#prr-cr1",
            ),
            (
                "changes_requested_short_body_no_review_decision_field",
                "body",
                {
                    "reviews": [
                        {"author": "reviewer-a", "state": "CHANGES_REQUESTED", "body": "no", "url": "https://github.com/acme/demo/pull/18#prr-cr2"}
                    ],
                    "reviewDecision": "",
                },
                "no",
                "https://github.com/acme/demo/pull/18#prr-cr2",
            ),
            (
                "explicit_modification_request_in_comment_review",
                "body",
                {
                    "reviews": [
                        {"author": "reviewer-a", "state": "COMMENTED", "body": "请把 src/handler.py 里的全局变量改成参数传入", "url": "https://github.com/acme/demo/pull/18#prr-cm1"}
                    ],
                },
                "全局变量改成参数传入",
                "https://github.com/acme/demo/pull/18#prr-cm1",
            ),
            (
                "explicit_issue_comment_change_request",
                "comment",
                "这里需要修改：请删除未使用的导入并改成类型注解",
                "请删除未使用的导入",
                "https://github.com/acme/demo/pull/18#issuecomment-9100",
            ),
            (
                "explicit_objection_to_fix_direction",
                "comment",
                "我反对当前修复方向，不能这样改，请回退这个方案",
                "反对当前修复方向",
                "https://github.com/acme/demo/pull/18#issuecomment-9100",
            ),
            (
                "ambiguous_chinese_comment",
                "comment",
                "这里是不是有点问题？要不要再看看",
                "这里是不是有点问题",
                "https://github.com/acme/demo/pull/18#issuecomment-9100",
            ),
            (
                "ambiguous_english_comment",
                "comment",
                "hmm, not sure if this approach is right",
                "not sure",
                "https://github.com/acme/demo/pull/18#issuecomment-9100",
            ),
            (
                "human_reply_inside_action_thread",
                "reply",
                "Please rename this method to build_order_payload instead",
                "build_order_payload",
                "https://github.com/acme/demo/pull/18#discussion_r9",
            ),
            (
                "multiline_claude_command_plus_human_instruction",
                "comment",
                "@claude review always\n另外这里请改成惰性求值实现",
                "请改成惰性求值",
                "https://github.com/acme/demo/pull/18#issuecomment-9100",
            ),
        ]
        for name, kind, payload, expected_text, expected_url in cases:
            with self.subTest(name=name):
                sb = self.new_sandbox()
                sb.setup_watching_pr(18)
                doc = sb.ctl.read_doc()
                pr = doc["pulls"]["18"]
                if kind == "body":
                    pr.update(payload)
                elif kind == "comment":
                    pr["comments"].append({
                        "id": 9100,
                        "author": "reviewer-human",
                        "body": payload,
                        "html_url": expected_url,
                        "url": expected_url,
                    })
                elif kind == "reply":
                    pr["review_threads"] = [
                        {
                            "id": "T-mixed",
                            "isResolved": False,
                            "isOutdated": False,
                            "path": "src/handler.py",
                            "url": "https://github.com/acme/demo/pull/18#discussion_t9",
                            "comments": {
                                "nodes": [
                                    {
                                        "author": {"login": BOT},
                                        "body": "<!-- claude-review-finding:v1:fp-9 -->\nAction 原评论：未处理 None 分支",
                                        "url": "https://github.com/acme/demo/pull/18#discussion_r8",
                                    },
                                    {
                                        "author": {"login": "reviewer-human"},
                                        "body": payload,
                                        "url": expected_url,
                                    },
                                ]
                            },
                        }
                    ]
                sb.ctl.write_doc(doc)
                code, out, err = self.run_prepare(sb)
                self.assertEqual(1, code, out + err)
                loop = sb.loop_for("sess-1", 18)
                assert loop is not None
                self.assertEqual(LoopStatus.PAUSED, loop.status)
                self.assertEqual(PauseReason.HUMAN_REVIEW, loop.pause_reason)
                combined = out + err
                self.assertIn(expected_text, combined)
                self.assertIn(expected_url, combined)
                self.assertEqual([], sb.remote_mutations())

    def test_superseded_changes_requested_review_does_not_block_after_later_approval(self) -> None:
        sb = self.new_sandbox()
        sb.setup_watching_pr(18)
        doc = sb.ctl.read_doc()
        pr = doc["pulls"]["18"]
        pr["reviews"] = [
            {"author": "reviewer-a", "state": "CHANGES_REQUESTED", "body": "old objection", "url": "https://github.com/acme/demo/pull/18#prr-1"},
            {"author": "reviewer-a", "state": "APPROVED", "body": "looks good after discussion", "url": "https://github.com/acme/demo/pull/18#prr-2"},
        ]
        pr["reviewDecision"] = "APPROVED"
        sb.ctl.write_doc(doc)
        code, out, err = self.run_prepare(sb)
        self.assertEqual(0, code, out + err)
        self.assertEqual([], sb.remote_mutations())


class NativeVerificationDiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = VerificationPolicy()
        self.parser = LocalVerificationDeclarationParser()

    def test_makefile_declared_targets_only_and_check_fallback(self) -> None:
        makefile = (
            ".PHONY: test lint check build\n"
            "test:\n\t@echo t\n"
            "build:\n\t@echo b\n"
            "check:\n\t@echo c\n"
            "deploy-prod:\n\t@echo never\n"
        )
        plan = self.policy.discover(self.parser.build_inputs(makefile=makefile))
        argvs = [c.argv for c in plan.commands]
        self.assertEqual([("make", "test"), ("make", "check")], argvs)

        only_check = self.policy.discover(self.parser.build_inputs(makefile=".PHONY: check\ncheck:\n\t@echo c\n"))
        self.assertEqual([("make", "check")], [c.argv for c in only_check.commands])

        only_test = self.policy.discover(self.parser.build_inputs(makefile=".PHONY: test\ntest:\n\t@echo t\n"))
        self.assertEqual([("make", "test")], [c.argv for c in only_test.commands])
        self.assertNotIn(("make", "lint"), [c.argv for c in only_test.commands])

    def test_makefile_prerequisites_aggregate_target_dedupes_covered_targets(self) -> None:
        makefile = (
            ".PHONY: test lint gitflow-selfcheck check typecheck\n"
            "test:\n\t@echo t\n"
            "lint:\n\t@echo l\n"
            "gitflow-selfcheck:\n\t@echo g\n"
            "check: lint gitflow-selfcheck test\n\t@echo c\n"
            "typecheck:\n\t@echo tc\n"
        )
        inputs = self.parser.build_inputs(makefile=makefile)
        self.assertIn(("check", ("lint", "gitflow-selfcheck", "test")), inputs.make_prerequisites)
        plan = self.policy.discover(inputs)
        self.assertEqual(
            [("make", "check"), ("make", "typecheck")],
            [c.argv for c in plan.commands],
        )
        no_typecheck = makefile.replace("typecheck:\n\t@echo tc\n", "")
        plan_only = self.policy.discover(self.parser.build_inputs(makefile=no_typecheck))
        self.assertEqual([("make", "check")], [c.argv for c in plan_only.commands])

    def test_makefile_transitive_dependency_through_intermediate_target(self) -> None:
        makefile = (
            ".PHONY: test build check\n"
            "test:\n\t@echo t\n"
            "build: test\n\t@echo b\n"
            "check: build\n\t@echo c\n"
        )
        plan = self.policy.discover(self.parser.build_inputs(makefile=makefile))
        self.assertEqual([("make", "check")], [c.argv for c in plan.commands])

    def test_makefile_dependency_cycle_keeps_all_selected_targets(self) -> None:
        makefile = (
            "test: check\n\t@echo t\n"
            "check: test\n\t@echo c\n"
        )
        plan = self.policy.discover(self.parser.build_inputs(makefile=makefile))
        self.assertEqual(
            [("make", "test"), ("make", "check")],
            [c.argv for c in plan.commands],
        )
        self.assertEqual(
            ("test", "check"),
            self.policy.selected_make_targets(("test", "check"), (("test", ("check",)), ("check", ("test",)))),
        )

    def test_makefile_prerequisites_parser_merges_rules_and_skips_noise_tokens(self) -> None:
        makefile = (
            "# comment: check\n"
            "check: lint test # inline comment\n"
            "check: lint build\n"
            "\tcheck: never\n"
            "var := value\n"
            "pattern%: test\n"
            "some: test $$(FOO) %.o .PHONY |\n"
        )
        prereqs = dict(self.parser.makefile_prerequisites(makefile))
        self.assertEqual(("lint", "test", "build"), prereqs["check"])
        self.assertNotIn("never", prereqs["check"])
        self.assertEqual(("test",), prereqs["some"])
        self.assertEqual(
            ("check", "some"),
            self.parser.makefile_targets(makefile),
        )
        self.assertEqual(
            ("test", "check", "lint"),
            self.policy.selected_make_targets(("test", "check", "lint")),
        )
        self.assertEqual(
            ("check",),
            self.policy.selected_make_targets(("test", "check", "lint"), (("check", ("lint", "test")),)),
        )

    def test_pyproject_declared_tools_and_unittest_and_no_undeclared_tools(self) -> None:
        pyproject = (
            "[project]\nname = 'demo'\n"
            "[tool.pytest.ini_options]\naddopts = '-q'\n"
            "[tool.ruff]\nline-length = 100\n"
        )
        plan = self.policy.discover(self.parser.build_inputs(pyproject=pyproject, changed_paths=("src/a.py",)))
        argvs = [c.argv for c in plan.commands]
        self.assertIn(("pytest",), argvs)
        self.assertIn(("ruff", "check", "."), argvs)
        self.assertNotIn(("mypy", "."), argvs)
        self.assertNotIn(("python3", "-m", "unittest"), argvs)

        with_ut = self.policy.discover(
            self.parser.build_inputs(pyproject=pyproject + "\n[tool.unittest]\n", changed_paths=("src/a.py",))
        )
        self.assertIn(("python3", "-m", "unittest"), [c.argv for c in with_ut.commands])

        mypy_only = self.policy.discover(
            self.parser.build_inputs(pyproject="[project]\nname='x'\n[tool.mypy]\nstrict=true\n", changed_paths=("a.py",))
        )
        self.assertEqual([("mypy", ".")], [c.argv for c in mypy_only.commands])

    def test_package_scripts_lockfile_managers_placeholder_filter_and_relevance_order(self) -> None:
        pkg = json.dumps({
            "scripts": {
                "test": "vitest run",
                "lint": "eslint .",
                "typecheck": "tsc --noEmit",
                "check": "tsc -b",
                "custom": "echo custom",
            }
        })
        for lock, expected_pm in (
            ("pnpm-lock.yaml", "pnpm"),
            ("yarn.lock", "yarn"),
            ("bun.lockb", "bun"),
            ("bun.lock", "bun"),
            ("package-lock.json", "npm"),
        ):
            with self.subTest(lock=lock):
                plan = self.policy.discover(
                    self.parser.build_inputs(package_json=pkg, present_files=(lock,), changed_paths=("src/app.ts",))
                )
                argvs = [c.argv for c in plan.commands]
                self.assertEqual((expected_pm, "run", "test"), argvs[0])
                self.assertIn((expected_pm, "run", "lint"), argvs)
                self.assertNotIn((expected_pm, "run", "custom"), argvs)

        no_lock = self.policy.discover(self.parser.build_inputs(package_json=pkg, changed_paths=("src/app.ts",)))
        self.assertEqual(("npm", "run", "test"), no_lock.commands[0].argv)

        placeholder = json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}})
        missing_plan = self.policy.discover(self.parser.build_inputs(package_json=placeholder))
        self.assertTrue(missing_plan.is_empty)

        both_pyproject = "[tool.pytest.ini_options]\n[tool.ruff]\n"
        py_first = self.policy.discover(self.parser.build_inputs(
            package_json=pkg, pyproject=both_pyproject, present_files=("pnpm-lock.yaml",),
            changed_paths=("src/handler.py",),
        ))
        py_argvs = [list(c.argv) for c in py_first.commands]
        self.assertLess(py_argvs.index(["pytest"]), py_argvs.index(["pnpm", "run", "test"]))

        ts_first = self.policy.discover(self.parser.build_inputs(
            package_json=pkg, pyproject=both_pyproject, present_files=("pnpm-lock.yaml",),
            changed_paths=("src/ui.tsx",),
        ))
        ts_argvs = [list(c.argv) for c in ts_first.commands]
        self.assertLess(ts_argvs.index(["pnpm", "run", "test"]), ts_argvs.index(["pytest"]))

    def test_other_native_runners_go_cargo_ctest(self) -> None:
        go_plan = self.policy.discover(self.parser.build_inputs(present_files=("go.mod",), changed_paths=("main.go",)))
        self.assertIn(("go", "test", "./..."), [c.argv for c in go_plan.commands])
        rs_plan = self.policy.discover(self.parser.build_inputs(present_files=("Cargo.toml",), changed_paths=("src/lib.rs",)))
        self.assertIn(("cargo", "test"), [c.argv for c in rs_plan.commands])
        cmake_plan = self.policy.discover(self.parser.build_inputs(present_files=("CMakeLists.txt",), changed_paths=("src/a.cc",)))
        self.assertTrue(any(c.argv[0] == "ctest" for c in cmake_plan.commands))


class FakeBudgetProcess:
    """Test double for VerificationProcessPort advancing Clock to exercise total budget."""

    def __init__(self, clock, step_seconds: float, fail_on_call: int | None = None) -> None:
        self.clock = clock
        self.step_seconds = step_seconds
        self.fail_on_call = fail_on_call
        self.calls: list[list[str]] = []
        self.summarizer = VerificationTailSummarizer()

    def run(self, argv, cwd, extra_env, timeout_seconds):
        self.calls.append(list(argv))
        self.clock.advance(self.step_seconds)
        code = 5 if self.fail_on_call is not None and len(self.calls) == self.fail_on_call else 0
        out, err = "ok", "boom" if code else ""
        return VerificationProcessResult(
            returncode=code,
            stdout=out,
            stderr=err,
            output_tail=self.summarizer.summarize(out, err),
        )


class VerificationExecutorBudgetTest(unittest.TestCase):
    def test_total_timeout_budget_stops_remaining_commands_without_real_sleep(self) -> None:
        clock = FakeClock(100.0)
        policy = VerificationPolicy(per_command_timeout_seconds=120.0, total_timeout_seconds=150.0)
        process = FakeBudgetProcess(clock, step_seconds=100.0)
        executor = VerificationExecutor(files=None, process=process, clock=clock, policy=policy)
        plan = self._three_cmd_plan()
        records, kind = executor.execute(Path("/tmp"), plan)
        self.assertEqual(VerificationOutcomeKind.FAILED, kind)
        self.assertLess(len(process.calls), 3)
        self.assertTrue(any(r.timed_out for r in records))
        exhausted = [r for r in records if r.budget_exhausted]
        self.assertEqual(1, len(exhausted))
        self.assertTrue(exhausted[0].timed_out)
        self.assertEqual(124, exhausted[0].returncode)
        self.assertEqual(("mypy", "."), exhausted[0].command.argv)

    def test_fail_fast_on_nonzero_exit_returns_failed_and_tail_summary(self) -> None:
        clock = FakeClock(100.0)
        policy = VerificationPolicy(per_command_timeout_seconds=120.0, total_timeout_seconds=600.0)
        process = FakeBudgetProcess(clock, step_seconds=1.0, fail_on_call=1)
        executor = VerificationExecutor(files=None, process=process, clock=clock, policy=policy)
        records, kind = executor.execute(Path("/tmp"), self._three_cmd_plan())
        self.assertEqual(VerificationOutcomeKind.FAILED, kind)
        self.assertEqual(1, len(process.calls))
        self.assertEqual(5, records[0].returncode)
        self.assertIn("boom", records[0].tail_summary)

    def _three_cmd_plan(self):
        return VerificationPlan(commands=(
            VerificationCommand(("make", "test"), "Makefile"),
            VerificationCommand(("ruff", "check", "."), "pyproject.toml"),
            VerificationCommand(("mypy", "."), "pyproject.toml"),
        ))


class EnvironmentVerificationPolicyLoaderTest(unittest.TestCase):
    def test_missing_or_blank_env_uses_default_budgets(self) -> None:
        for environ in (
            {},
            {
                VerificationPolicy.PER_COMMAND_TIMEOUT_ENV: "   ",
                VerificationPolicy.TOTAL_TIMEOUT_ENV: "",
            },
        ):
            with self.subTest(environ=environ):
                policy = EnvironmentVerificationPolicyLoader(environ).load()
                self.assertEqual(180.0, policy.per_command_timeout_seconds)
                self.assertEqual(600.0, policy.total_timeout_seconds)

    def test_valid_env_overrides_budgets(self) -> None:
        policy = EnvironmentVerificationPolicyLoader(
            {
                VerificationPolicy.PER_COMMAND_TIMEOUT_ENV: "900",
                VerificationPolicy.TOTAL_TIMEOUT_ENV: " 2400.5 ",
            }
        ).load()
        self.assertEqual(900.0, policy.per_command_timeout_seconds)
        self.assertEqual(2400.5, policy.total_timeout_seconds)

    def test_invalid_env_values_raise_usage_error_with_var_name_and_value(self) -> None:
        for name in (
            VerificationPolicy.PER_COMMAND_TIMEOUT_ENV,
            VerificationPolicy.TOTAL_TIMEOUT_ENV,
        ):
            for raw in ("abc", "-5", "0", "nan", "inf"):
                with self.subTest(name=name, raw=raw):
                    with self.assertRaises(ReviewUsageError) as ctx:
                        EnvironmentVerificationPolicyLoader({name: raw}).load()
                    message = str(ctx.exception)
                    self.assertIn(name, message)
                    self.assertIn(raw, message)
                    self.assertIn("正数秒", message)


class VerificationTimeoutDiagnosticsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ReviewFixPolicy(
            verification_rules=VerificationPolicy(
                per_command_timeout_seconds=240.0,
                total_timeout_seconds=900.0,
            )
        )

    def test_single_command_timeout_reports_budget_env_vars_and_resume_hint(self) -> None:
        record = CommandExecutionRecord(
            command=VerificationCommand(("make", "test"), "Makefile"),
            returncode=124,
            tail_summary="[timeout after 240.0s]",
            timed_out=True,
        )
        reason, failures, _notes = self.policy.evaluate_verification_outcome(
            VerificationOutcomeKind.FAILED, (record,)
        )
        self.assertEqual(PauseReason.VERIFICATION_FAILED, reason)
        text = "\n".join(failures)
        self.assertIn("单命令超时", text)
        self.assertIn("make test", text)
        self.assertIn("124", text)
        self.assertIn("240", text)
        self.assertIn("SAGITTARIUS_VERIFY_PER_COMMAND_TIMEOUT_SECONDS", text)
        self.assertIn("SAGITTARIUS_VERIFY_TOTAL_TIMEOUT_SECONDS", text)
        self.assertIn("900", text)
        self.assertIn("review resume <PR> --root <worktree> --session-id <id>", text)
        self.assertIn("回到 fixing", text)
        self.assertIn("review verify", text)
        self.assertIn("未提交现场原样保留", text)
        self.assertNotIn("非零/超时失败", text)
        self.assertNotIn("恢复前需显式处理干净", text)

    def test_total_budget_exhausted_reports_total_budget_and_command_not_started(self) -> None:
        record = CommandExecutionRecord(
            command=VerificationCommand(("make", "lint"), "Makefile"),
            returncode=124,
            tail_summary="总验证超时预算已耗尽，该命令未启动（不提交不推送）",
            timed_out=True,
            budget_exhausted=True,
        )
        reason, failures, _notes = self.policy.evaluate_verification_outcome(
            VerificationOutcomeKind.FAILED, (record,)
        )
        self.assertEqual(PauseReason.VERIFICATION_FAILED, reason)
        text = "\n".join(failures)
        self.assertIn("总验证超时预算", text)
        self.assertIn("900", text)
        self.assertIn("make lint", text)
        self.assertIn("未启动", text)
        self.assertIn("SAGITTARIUS_VERIFY_PER_COMMAND_TIMEOUT_SECONDS", text)
        self.assertIn("SAGITTARIUS_VERIFY_TOTAL_TIMEOUT_SECONDS", text)
        self.assertIn("review resume <PR> --root <worktree> --session-id <id>", text)
        self.assertIn("review verify", text)
        self.assertNotIn("单命令超时", text)

    def test_nonzero_command_failure_keeps_command_exit_tail_and_no_timeout_wording(self) -> None:
        record = CommandExecutionRecord(
            command=VerificationCommand(("make", "test"), "Makefile"),
            returncode=7,
            tail_summary="boom-tail-output",
        )
        reason, failures, _notes = self.policy.evaluate_verification_outcome(
            VerificationOutcomeKind.FAILED, (record,)
        )
        self.assertEqual(PauseReason.VERIFICATION_FAILED, reason)
        text = "\n".join(failures)
        self.assertIn("make test", text)
        self.assertIn("退出码=7", text)
        self.assertIn("boom-tail-output", text)
        self.assertIn("review resume <PR> --root <worktree> --session-id <id>", text)
        self.assertIn("review verify", text)
        self.assertIn("未提交现场原样保留", text)
        self.assertNotIn("超时", text)


class ReviewVerifyExecutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = ReviewFixSandbox(Path(self.tmp_ctx.name))

    def enter_fixing(self, sb: ReviewFixSandbox, num: int = 18, fixture_files: dict[str, str] | None = None) -> str:
        pr = sb.setup_watching_pr(num, fixture_files=fixture_files)
        code, out, err = sb.run_cli("prepare", [str(num), "--root", str(sb.root), "--session-id", "sess-1"])
        if code != 0:
            raise AssertionError(f"prepare setup failed: {code} {out} {err}")
        sb.clear_log()
        return str(pr["headRefOid"])

    def assert_no_commit_or_push(self, sb: ReviewFixSandbox, num: int, expected_head: str) -> None:
        self.assertEqual(expected_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(expected_head, sb.bare_branch_sha(num))
        self.assertEqual([], sb.remote_mutations())

    def test_verify_pass_runs_real_make_targets_preserves_dirty_scene_and_never_commits(self) -> None:
        sb = self.sb
        makefile = (
            ".PHONY: test lint build\n"
            "test:\n\t@echo unit-ok-output\n"
            "lint:\n\t@echo lint-ok-output\n"
            "build:\n\t@echo should-not-run-build\n"
        )
        pkg_json = '{"scripts": {"custom": "node custom.js"}}\n'
        head = self.enter_fixing(sb, 18, {"Makefile": makefile, "package.json": pkg_json})
        make_before = (sb.root / "Makefile").read_bytes()
        pkg_before = (sb.root / "package.json").read_bytes()
        edited = sb.root / "change-18.txt"
        edited.write_text("model uncommitted fix line\n", encoding="utf-8")
        untracked = sb.root / "src" / "new_helper.py"
        untracked.parent.mkdir(parents=True, exist_ok=True)
        untracked.write_text("def helper():\n    return 1\n", encoding="utf-8")
        settings_before = sb.ctl.sandbox.settings_sha256()

        code, out, err = sb.run_cli("verify", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, code, out + err)
        self.assertIn("make test", out)
        self.assertIn("make lint", out)
        self.assertNotIn("should-not-run-build", out)
        self.assertIn("unit-ok-output", out)
        self.assertIn("lint-ok-output", out)
        self.assertIn("未执行 git commit", out)

        self.assert_no_commit_or_push(sb, 18, head)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.FIXING, loop.status)
        self.assertEqual("model uncommitted fix line\n", edited.read_text(encoding="utf-8"))
        self.assertTrue(untracked.exists())
        self.assertEqual(make_before, (sb.root / "Makefile").read_bytes())
        self.assertEqual(pkg_before, (sb.root / "package.json").read_bytes())
        self.assertFalse((sb.root / "scripts").exists())
        self.assertEqual(settings_before, sb.ctl.sandbox.settings_sha256())

    def test_invalid_budget_env_exits_2_without_traceback_for_prepare_verify_publish(self) -> None:
        sb = self.sb
        sb.setup_watching_pr(18)
        loop_before = sb.loop_for("sess-1", 18)
        assert loop_before is not None
        for verb, extra, bad_env in (
            ("prepare", ["18"], {VerificationPolicy.PER_COMMAND_TIMEOUT_ENV: "-1"}),
            ("verify", ["18"], {VerificationPolicy.TOTAL_TIMEOUT_ENV: "nan"}),
            (
                "publish",
                ["18", "--files", "src/handler.py", "--message", "fix: retry guard"],
                {VerificationPolicy.PER_COMMAND_TIMEOUT_ENV: "abc"},
            ),
        ):
            with self.subTest(verb=verb):
                args = [*extra, "--root", str(sb.root), "--session-id", "sess-1"]
                code, out, err = sb.run_cli(verb, args, env_extra=bad_env)
                self.assertEqual(2, code, out + err)
                self.assertIn(f"review {verb} 参数错误", err)
                self.assertIn("SAGITTARIUS_VERIFY_", err)
                self.assertNotIn("Traceback", out + err)
                loop_after = sb.loop_for("sess-1", 18)
                assert loop_after is not None
                self.assertEqual(loop_before.to_dict(), loop_after.to_dict())
        self.assertEqual([], sb.remote_mutations())

    def test_verify_failed_preserves_dirty_scene_reports_tail_and_resume_prompt(self) -> None:
        sb = self.sb
        makefile = (
            ".PHONY: test\n"
            "test:\n"
            "\t@python3 -c \"import sys; [print('filler-%03d-' % i + 'y'*60) for i in range(150)]; sys.exit(4)\"\n"
        )
        head = self.enter_fixing(sb, 18, {"Makefile": makefile})
        make_before = (sb.root / "Makefile").read_bytes()
        edited = sb.root / "change-18.txt"
        settings_before = sb.ctl.sandbox.settings_sha256()
        edited.write_text("keep this broken work\n", encoding="utf-8")
        extra = sb.root / "scratch-fix.py"
        extra.write_text("broken = (\n", encoding="utf-8")

        code, out, err = sb.run_cli("verify", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.VERIFICATION_FAILED, loop.pause_reason)

        self.assertIn("make test", out)
        self.assertIn("退出码", out)
        self.assertIn("filler-149-", out)
        self.assertNotIn("filler-000-", out)
        self.assertIn("未提交现场原样保留", out)
        self.assertIn("paused(verification-failed) 可由显式 `review resume` 校验通过后回到 fixing", out)
        self.assertIn("verification-failed", out)

        self.assert_no_commit_or_push(sb, 18, head)
        self.assertEqual("keep this broken work\n", edited.read_text(encoding="utf-8"))
        self.assertEqual("broken = (\n", extra.read_text(encoding="utf-8"))
        self.assertEqual(make_before, (sb.root / "Makefile").read_bytes())
        self.assertEqual("", sb.git("stash", "list"))
        self.assertEqual(settings_before, sb.ctl.sandbox.settings_sha256())

        scode, sout, serr = sb.run_cli("status", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, scode, sout + serr)
        self.assertIn("verification-failed", sout)

    def test_verification_missing_in_prepare_and_in_verify_after_makefile_removed(self) -> None:
        sb = self.sb
        sb.setup_watching_pr(18, fixture_files={})
        code, out, err = sb.run_cli("prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.VERIFICATION_MISSING, loop.pause_reason)
        self.assertIn("缺少可识别验证方式", out)
        self.assertEqual([], sb.remote_mutations())

        # Enter fixing via Makefile, then remove Makefile in uncommitted model edit -> verify pauses missing
        sb2 = ReviewFixSandbox(self.sb.ctl.sandbox.tmp / "second-case")
        head2 = self.enter_fixing(sb2, 18)
        (sb2.root / "Makefile").unlink()
        (sb2.root / "change-18.txt").write_text("uncommitted model edit\n", encoding="utf-8")
        status_before = sb2.git("status", "--porcelain")
        vcode, vout, verr = sb2.run_cli("verify", ["18", "--root", str(sb2.root), "--session-id", "sess-1"])
        self.assertEqual(1, vcode, vout + verr)
        loop2 = sb2.loop_for("sess-1", 18)
        assert loop2 is not None
        self.assertEqual(LoopStatus.PAUSED, loop2.status)
        self.assertEqual(PauseReason.VERIFICATION_MISSING, loop2.pause_reason)
        self.assertIn("缺少可识别验证方式", vout)
        self.assertFalse((sb2.root / "Makefile").exists())
        self.assertEqual(status_before, sb2.git("status", "--porcelain"))
        self.assert_no_commit_or_push(sb2, 18, head2)

    def test_pyproject_and_package_scripts_via_path_isolated_fake_tools_noninteractive_argv(self) -> None:
        sb = self.sb
        pyproject = (
            "[project]\nname = 'demo'\n"
            "[tool.pytest.ini_options]\naddopts = '-q'\n"
            "[tool.ruff]\nline-length = 100\n"
            "[tool.mypy]\nstrict = true\n"
        )
        pkg = json.dumps({"scripts": {"test": "vitest run"}})
        (sb.root / "src").mkdir(exist_ok=True)
        for tool in ("pytest", "ruff", "mypy", "pnpm"):
            sb.install_fake_tool(tool, exit_code=0, stdout_text=f"{tool}-passed", require_noninteractive=True)
        head = self.enter_fixing(sb, 18, {
            "pyproject.toml": pyproject,
            "package.json": pkg,
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "src/handler.py": "value = 1\n",
        })
        (sb.root / "src" / "handler.py").write_text("value = 2\n", encoding="utf-8")

        code, out, err = sb.run_cli(
            "verify", ["18", "--root", str(sb.root), "--session-id", "sess-1"], subprocess_mode=True
        )
        self.assertEqual(0, code, out + err)
        invocations = sb.tool_invocations()
        by_tool = {item["tool"]: item["argv"] for item in invocations}
        self.assertEqual([], by_tool["pytest"])
        self.assertEqual(["check", "."], by_tool["ruff"])
        self.assertEqual(["."], by_tool["mypy"])
        self.assertEqual(["run", "test"], by_tool["pnpm"])
        tools_order = [item["tool"] for item in invocations]
        self.assertLess(tools_order.index("pytest"), tools_order.index("pnpm"))
        self.assertIn("pytest-passed", out)
        self.assert_no_commit_or_push(sb, 18, head)

        # Now make fake ruff fail -> paused(verification-failed), dirty scene preserved, zero push
        (sb.root / "src" / "handler.py").write_text("value = 3  # dirty after failure\n", encoding="utf-8")
        sb.install_fake_tool("ruff", exit_code=3, stderr_text="ruff-found-violation", require_noninteractive=True)
        code2, out2, err2 = sb.run_cli("verify", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(1, code2, out2 + err2)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.PAUSED, loop.status)
        self.assertEqual(PauseReason.VERIFICATION_FAILED, loop.pause_reason)
        self.assertIn("ruff", out2)
        self.assertIn("ruff-found-violation", out2)
        self.assertEqual("value = 3  # dirty after failure\n", (sb.root / "src" / "handler.py").read_text(encoding="utf-8"))
        self.assert_no_commit_or_push(sb, 18, head)

    def test_verify_preconditions_require_fixing_and_expected_head_and_branch(self) -> None:
        # watching loop must run prepare first -> refuse exit 1, still watching
        sb = self.sb
        sb.setup_watching_pr(18)
        code, out, err = sb.run_cli("verify", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(1, code, out + err)
        loop = sb.loop_for("sess-1", 18)
        assert loop is not None
        self.assertEqual(LoopStatus.WATCHING, loop.status)
        self.assertIn("review prepare", out + err)

        # fixing loop but local HEAD advanced by model commit -> unknown-head pause, commit preserved, zero verify commands
        sb = ReviewFixSandbox(self.sb.ctl.sandbox.tmp / "premature-case")
        head = self.enter_fixing(sb, 18)
        (sb.root / "change-18.txt").write_text("committed before verify\n", encoding="utf-8")
        sb.git("add", "change-18.txt")
        sb.git("commit", "-q", "-m", "fix: premature local commit")
        premature_head = sb.git("rev-parse", "HEAD")
        self.assertNotEqual(head, premature_head)
        sb.clear_log()
        code2, out2, err2 = sb.run_cli("verify", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(1, code2, out2 + err2)
        loop2 = sb.loop_for("sess-1", 18)
        assert loop2 is not None
        self.assertEqual(LoopStatus.PAUSED, loop2.status)
        self.assertEqual(PauseReason.UNKNOWN_HEAD, loop2.pause_reason)
        self.assertEqual(premature_head, sb.git("rev-parse", "HEAD"))
        self.assertEqual(head, sb.bare_branch_sha(18))
        self.assertEqual([], sb.remote_mutations())
        self.assertEqual([], sb.tool_invocations())


if __name__ == "__main__":
    unittest.main()


class ReviewPrepareScopeAndWakeupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_ctx.cleanup)
        self.sb = ReviewFixSandbox(Path(self.tmp_ctx.name))

    def test_other_failing_ci_listed_not_auto_fixed_and_files_untouched(self) -> None:
        sb = self.sb
        makefile = ".PHONY: test lint\ntest:\n\t@echo t\nlint:\n\t@echo l\n"
        pkg_json = '{"scripts": {"test": "vitest run"}}\n'
        pr = sb.setup_watching_pr(18, fixture_files={"Makefile": makefile, "package.json": pkg_json})
        doc = sb.ctl.read_doc()
        doc["pr_checks"] = {
            "18": [
                {"name": "git-flow", "bucket": "pass", "state": "SUCCESS", "link": "https://ci.example/gf"},
                {"name": "flaky-e2e", "bucket": "fail", "state": "FAILURE", "link": "https://ci.example/e2e"},
            ]
        }
        sb.ctl.write_doc(doc)
        make_before = (sb.root / "Makefile").read_bytes()
        pkg_before = (sb.root / "package.json").read_bytes()
        settings_before = sb.ctl.sandbox.settings_sha256()
        review_md_before = (sb.root / "REVIEW.md").read_bytes() if (sb.root / "REVIEW.md").exists() else None
        sb.clear_log()

        code, out, err = sb.run_cli("prepare", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(0, code, out + err)
        self.assertIn("flaky-e2e", out)
        self.assertIn("非自动修复范围", out)
        section1 = out.split("[1.", 1)[1].split("[2.", 1)[0]
        self.assertNotIn("flaky-e2e", section1)
        self.assertEqual(LoopStatus.FIXING, sb.loop_for("sess-1", 18).status)
        self.assertEqual(make_before, (sb.root / "Makefile").read_bytes())
        self.assertEqual(pkg_before, (sb.root / "package.json").read_bytes())
        if review_md_before is not None:
            self.assertEqual(review_md_before, (sb.root / "REVIEW.md").read_bytes())
        self.assertFalse((sb.root / "scripts").exists())
        self.assertEqual("", sb.git("status", "--porcelain"))
        self.assertEqual(settings_before, sb.ctl.sandbox.settings_sha256())
        self.assertEqual([], sb.remote_mutations())
        self.assertEqual(str(pr["headRefOid"]), sb.git("rev-parse", "HEAD"))

    def test_open_important_wakeup_guidance_uses_review_prepare_consistently(self) -> None:
        formatter = ReviewReportFormatter()
        worktree = str(self.sb.root)
        cmd = formatter.prepare_command(18, worktree, "sess-1")
        self.assertIn("review prepare 18", cmd)
        self.assertIn("--root", cmd)
        self.assertIn("--session-id", cmd)
        self.assertIn(worktree, cmd)
        self.assertIn("sess-1", cmd)

        guidance = formatter.open_important_wakeup_guidance(18, worktree, "sess-1")
        self.assertIn(cmd, guidance)
        self.assertIn("当前会话模型", guidance)
        self.assertIn("review verify", guidance)

        tokens = shlex.split(cmd)
        self.assertEqual("review", tokens[2])
        parser = argparse.ArgumentParser()
        clock = FakeClock(100.0)
        ReviewCli(clock=clock, sleeper=RecordingSleeper(clock)).configure_parser(parser)
        ns = parser.parse_args(tokens[3:])
        self.assertEqual("prepare", ns.review_command)
        self.assertEqual("18", ns.selector)
        self.assertEqual(worktree, ns.root)
        self.assertEqual("sess-1", ns.session_id)

    def test_verify_exit_codes_and_branch_precondition(self) -> None:
        sb = self.sb
        non_git = sb.root.parent / (sb.root.name + "-plain-dir")
        non_git.mkdir(exist_ok=True)
        code, out, err = sb.run_cli("verify", ["18", "--root", str(non_git), "--session-id", "sess-1"])
        self.assertEqual(2, code, out + err)

        code2, out2, err2 = sb.run_cli("verify", ["bad-selector", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(2, code2, out2 + err2)

        self.enter_fixing_for(18)
        sb.git("switch", "-q", "--detach")
        code3, out3, err3 = sb.run_cli("verify", ["18", "--root", str(sb.root), "--session-id", "sess-1"])
        self.assertEqual(1, code3, out3 + err3)
        self.assertEqual(PauseReason.BRANCH_MISMATCH, sb.loop_for("sess-1", 18).pause_reason)
        self.assertIn("branch-mismatch", out3)




    def enter_fixing_for(self, number: int) -> None:
        sb = self.sb
        sb.setup_watching_pr(number, fixture_files={"Makefile": ".PHONY: test\ntest:\n\t@echo ok\n"})
        code, out, err = sb.run_cli("prepare", [str(number), "--root", str(sb.root), "--session-id", "sess-1"])
        if code != 0:
            raise AssertionError(f"prepare failed: {out} {err}")
