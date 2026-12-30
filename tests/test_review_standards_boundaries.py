"""Standards regression tests: inner domain purity, outer redaction/format/parsing seams."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from adapters.redaction import SecretRedactor
from adapters.review_format import ReviewReportFormatter
from adapters.review_verify import VerificationTailSummarizer
from adapters.shell_parse import GhPrCreateParser
from review.model import (
    AttachReport,
    ContextConsistency,
    LocalReadiness,
    ResolvedTarget,
    ReviewError,
    ReviewFixPolicy,
    ReviewPolicy,
    SupersededLoopFact,
    ReviewPortError,
    StatusReport,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class InnerPresentationBoundaryTest(unittest.TestCase):
    def test_review_inner_has_no_redactor_format_lines_or_gh_argv_stdout_parsing(self) -> None:
        model_tree = ast.parse(
            (PLUGIN_ROOT / "review" / "model.py").read_text(encoding="utf-8")
        )
        classes = {n.name: n for n in model_tree.body if isinstance(n, ast.ClassDef)}
        self.assertNotIn("SecretRedactor", classes)
        self.assertNotIn("ShellSimpleCommand", classes)

        for name, cls in classes.items():
            for node in cls.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertNotIn(
                        node.name,
                        {"format_lines", "format_stderr", "format_stdout"},
                        f"{name}.{node.name} must live in outer adapters",
                    )

        imported_roots = {
            alias.name
            for node in model_tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertNotIn("shlex", imported_roots)

        for policy_name in ("AutoDetectPolicy", "VerificationPolicy"):
            methods = {
                n.name for n in classes[policy_name].body if isinstance(n, ast.FunctionDef)
            }
            forbidden = {
                "extract_unique_pr_url",
                "pr_url_parts",
                "normalize_repo_option",
                "parse_pr_create_invocation",
                "tail_summary",
            }
            self.assertEqual(set(), methods & forbidden, policy_name)

        self.assertFalse(hasattr(ReviewFixPolicy, "prepare_command"))
        self.assertFalse(hasattr(ReviewFixPolicy, "verify_command"))
        self.assertFalse(hasattr(ReviewFixPolicy, "publish_command"))
        self.assertFalse(hasattr(ReviewFixPolicy, "open_important_wakeup_guidance"))

        use_case_tree = ast.parse(
            (PLUGIN_ROOT / "review" / "use_case.py").read_text(encoding="utf-8")
        )
        for node in ast.walk(use_case_tree):
            if isinstance(node, ast.FunctionDef):
                self.assertNotIn(node.name, {"format_lines", "format_stderr", "format_stdout"})

    def test_status_report_dataclass_carries_only_domain_facts(self) -> None:
        self.assertFalse(hasattr(StatusReport, "format_lines"))
        self.assertNotIn("merge_overview_lines", StatusReport.__dataclass_fields__)
        self.assertNotIn("superseded_lines", AttachReport.__dataclass_fields__)

    def test_outer_parser_and_redactor_and_formatter_seams_exist(self) -> None:
        self.assertTrue(callable(GhPrCreateParser().extract_unique_pr_url))
        self.assertTrue(callable(SecretRedactor().redact))
        self.assertTrue(callable(ReviewReportFormatter().status_lines))


class SecretRedactorOuterTest(unittest.TestCase):
    def test_redactor_masks_common_token_shapes(self) -> None:
        redactor = SecretRedactor()
        self.assertEqual(
            "token gh_[REDACTED] key sk-ant-[REDACTED]",
            redactor.redact("token ghp_abcdefghijklm key sk-ant-12345678abcdef"),
        )
        self.assertEqual(
            "Authorization: Bearer [REDACTED]",
            redactor.redact("Authorization: Bearer abcdefghijklmnop"),
        )
        self.assertIn("[REDACTED]", redactor.redact("password: supersecretvalue"))

    def test_inner_errors_preserve_domain_message_and_formatter_redacts_at_boundary(self) -> None:
        raw = "remote rejected token ghp_abcdefghijklm"
        err = ReviewError(raw)
        self.assertEqual(raw, err.message)
        self.assertEqual(raw, str(err))
        port_err = ReviewPortError("gh api", raw, status_code=403)
        self.assertIn(raw, port_err.detail)

        formatter = ReviewReportFormatter()
        redacted_lines = formatter.error_lines("review attach 失败:", (err,))
        self.assertTrue(redacted_lines)
        joined = "\n".join(redacted_lines)
        self.assertNotIn("ghp_abcdefghijklm", joined)
        self.assertIn("[REDACTED]", joined)


class OuterCommandAndTailFormatTest(unittest.TestCase):
    def test_command_and_guidance_literals_match_public_protocol(self) -> None:
        formatter = ReviewReportFormatter()
        prepare = (
            'python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review prepare 18 '
            '--root /tmp/wt --session-id sess-1'
        )
        self.assertEqual(prepare, formatter.prepare_command(18, "/tmp/wt", "sess-1"))
        self.assertEqual(
            'python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review prepare 18 '
            "--root '/tmp/wt with space' --session-id sess-1",
            formatter.prepare_command(18, "/tmp/wt with space", "sess-1"),
        )
        self.assertEqual(
            'python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review verify 18 '
            '--root /tmp/wt --session-id sess-1',
            formatter.verify_command(18, "/tmp/wt", "sess-1"),
        )
        publish = (
            'python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review publish 18 '
            '--root /tmp/wt --session-id sess-1'
        )
        self.assertEqual(publish, formatter.publish_command(18, "/tmp/wt", "sess-1"))
        guidance = formatter.open_important_wakeup_guidance(18, "/tmp/wt", "sess-1")
        self.assertIn(prepare, guidance)
        self.assertIn(publish, guidance)
        self.assertIn("当前会话模型", guidance)

    def test_tail_summarizer_redacts_and_truncates_verbatim(self) -> None:
        summarizer = VerificationTailSummarizer()
        self.assertEqual("ok\ngh_[REDACTED]", summarizer.summarize("ok\nghp_abcdefghijklm", ""))
        long_out = "x" * 2100
        summary = summarizer.summarize(long_out, "")
        self.assertTrue(summary.startswith("…（尾部截断）…\n"))
        self.assertLessEqual(len(summary), 2000)


class PublicFormatLiteralTest(unittest.TestCase):
    def test_attach_lines_and_verdict_text_literals(self) -> None:
        formatter = ReviewReportFormatter()
        lines = formatter.attach_lines(
            AttachReport(
                0, "o/r", 7, "https://github.com/o/r/pull/7", "abc", "watching", "/wt", "s1",
                is_draft=False, comment_sent=True, label_present=True,
            )
        )
        self.assertEqual(
            [
                "review attach 结果（退出码 0）：PR #7 https://github.com/o/r/pull/7",
                "  仓库: o/r；worktree: /wt；根 session_id: s1",
                "  接管确切 head_sha: abc",
                "  初始本地循环状态: watching",
                "  评审订阅: 本次发送一次精确单行评论；claude-review:auto label 已确认在 PR 上",
                '  后续公共有界等待入口衔接（单段 ≤540s 轮询由公共等待子命令执行）: python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review wait 7 --root /wt --session-id s1',
                '  只读诊断入口: python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review status 7 --root /wt',
            ],
            lines,
        )
        assessment = ReviewPolicy().assess_ledger(None, None, None)
        self.assertEqual(
            "未收敛（无有效 Review Ledger；绝不依据 check 绿色或 exit 0 判通过）",
            formatter.verdict_text(assessment),
        )

    def test_status_lines_keep_public_banner_and_sections(self) -> None:
        formatter = ReviewReportFormatter()
        lines = formatter.status_lines(
            StatusReport(
                root=Path("/wt"), repo="o/r", origin_repo="o/r", session_id="s1",
                readiness=LocalReadiness(True, True, True, True, "d", "v", ""),
                secret_disabled=False,
                resolution=ResolvedTarget(loop=None, target=None, note="", ambiguous=False),
                pr=None, current_branch="main", local_head="abc", dirty_count=0,
                context=ContextConsistency(True, True, True, True, True, True),
                sticky_comment=None, ledger=None,
                assessment=ReviewPolicy().assess_ledger(None, None, None),
                effective_model="m1", model_variable="VAR", default_model="def",
                snapshot_now=None, snapshot_stored=None, snapshot_drift=(),
                required_checks=(), other_checks=(), activity=None,
            )
        )
        self.assertEqual("=== Sagittarius AI 评审循环状态（status 严格只读诊断） ===", lines[0])
        self.assertIn(
            "  AI 评审收敛判定: 未收敛（无有效 Review Ledger；绝不依据 check 绿色或 exit 0 判通过）",
            lines,
        )
        self.assertEqual("  无目标 PR（未接管或选择有歧义），未执行 PR 远端诊断。", lines[-1])
    def test_attach_superseded_lines_rendered_from_facts_with_literal_text(self) -> None:
        formatter = ReviewReportFormatter()
        report = AttachReport(
            0, "o/r", 7, "https://github.com/o/r/pull/7", "abc", "watching", "/wt", "s1",
            superseded=(
                SupersededLoopFact(pr_number=5, label="claude-review:auto", has_remote_label=True),
                SupersededLoopFact(pr_number=6, label="claude-review:auto", has_remote_label=False),
                SupersededLoopFact(pr_number=9, label="claude-review:auto", has_remote_label=None),
            ),
        )
        text = "\n".join(formatter.attach_lines(report))
        self.assertIn(
            "旧 PR #5 已本地转为 paused(superseded-by-attach) 并吊销 watcher 租约/代次（不再后台改码）；远端只读订阅仍保留：claude-review:auto label 未改动、未发远端 stop；后续推送仍可能产生 Anthropic API 评审费用。如需停止远端订阅请对该 PR 执行 review stop（PR #5）。",
            text,
        )
        self.assertIn(
            "旧 PR #6 已本地转为 paused(superseded-by-attach) 并吊销 watcher 租约/代次（不再后台改码）；只读核对确认旧 PR 当前无 claude-review:auto label（未保留远端 label 订阅），本地未改动其远端 label。",
            text,
        )
        self.assertIn(
            "旧 PR #9 已本地转为 paused(superseded-by-attach) 并吊销 watcher 租约/代次（不再后台改码）；旧 PR 远端 label 只读核对失败；本地未改动其远端 label（若此前已订阅，远端仍可能产生评审费用）。",
            text,
        )


if __name__ == "__main__":
    unittest.main()
