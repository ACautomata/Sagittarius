from __future__ import annotations

import base64
import json
import unittest
from dataclasses import dataclass
from pathlib import Path

from adapters.init_github import GhInitGateway
from bootstrap.model import (
    BootstrapPortError,
    CheckState,
    PullRequestState,
)
from pythonlint.repository import CommandResult


@dataclass
class RecordedGhCall:
    args: list[str]
    cwd: Path
    input_bytes: bytes | None


class ScriptedCommandRunner:
    """Returns scripted CommandResult items in FIFO order while recording calls."""

    def __init__(self, results: list[CommandResult]) -> None:
        self.results = list(results)
        self.calls: list[RecordedGhCall] = []

    def run(self, args: list[str], cwd: Path, input_bytes: bytes | None = None) -> CommandResult:
        self.calls.append(RecordedGhCall(list(args), cwd, input_bytes))
        if not self.results:
            raise AssertionError(f"unexpected command without scripted result: {args}")
        return self.results.pop(0)


class GhInitGatewayTest(unittest.TestCase):
    def ok(self, payload: object) -> CommandResult:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return CommandResult(returncode=0, stdout=raw.encode("utf-8"), stderr=b"")


    def gateway(self, results: list[CommandResult]) -> tuple[GhInitGateway, ScriptedCommandRunner]:
        runner = ScriptedCommandRunner(results)
        return GhInitGateway(runner, cwd=Path("/tmp")), runner

    def test_resolve_repo_supports_https_ssh_scp_and_rejects_non_github(self) -> None:
        gw, _ = self.gateway([])
        self.assertEqual("acme/demo", gw.resolve_repo(["https://github.com/acme/demo.git"]))
        self.assertEqual("acme/demo", gw.resolve_repo(["git@github.com:acme/demo.git"]))
        self.assertEqual("acme/demo", gw.resolve_repo(["ssh://git@github.com/acme/demo"]))
        self.assertIsNone(gw.resolve_repo(["https://gitlab.com/acme/demo.git"]))
        self.assertIsNone(gw.resolve_repo([]))

    def test_check_auth_and_missing_auth_raises(self) -> None:
        gw, runner = self.gateway([self.ok("")])
        gw.check_auth()
        self.assertEqual(["gh", "auth", "status"], runner.calls[0].args)

        gw2, _ = self.gateway([CommandResult(1, b"", b"not logged in")])
        with self.assertRaises(BootstrapPortError):
            gw2.check_auth()

    def test_permissions_fine_grained_without_scopes_header_and_classic_headers(self) -> None:
        fine_grained_json = {"permissions": {"push": True, "admin": False, "maintain": False}}
        gw, runner = self.gateway([self.ok(fine_grained_json)])
        report = gw.permissions("acme/demo")
        self.assertTrue(report.push)
        self.assertFalse(report.admin)
        self.assertEqual((), report.scopes)
        self.assertIn("-i", runner.calls[0].args)

        classic_raw = (
            "HTTP/2.0 200 OK\r\nX-OAuth-Scopes: repo, workflow\r\nContent-Type: application/json\r\n\r\n"
            + json.dumps({"permissions": {"push": True, "admin": True}})
        )
        gw2, _ = self.gateway([CommandResult(0, classic_raw.encode(), b"")])
        report2 = gw2.permissions("acme/demo")
        self.assertEqual(("repo", "workflow"), report2.scopes)
        self.assertTrue(report2.admin)

        gw3, _ = self.gateway([self.ok({"permissions": {"push": False, "admin": False}})])
        self.assertFalse(gw3.permissions("acme/demo").push)

    def test_default_branch_and_remote_ref_404_vs_403(self) -> None:
        gw, runner = self.gateway([
            self.ok({"default_branch": "main"}),
            self.ok({"ref": "refs/heads/main", "object": {"sha": "abc123"}}),
        ])
        self.assertEqual(("main", "abc123"), gw.default_branch("acme/demo"))
        self.assertEqual(["gh", "api", "repos/acme/demo"], runner.calls[0].args)

        gw404, _ = self.gateway([CommandResult(1, b"", b'{"message":"Not Found"} (HTTP 404)')])
        self.assertIsNone(gw404.remote_branch_sha("acme/demo", "develop"))

        gw403, _ = self.gateway([CommandResult(1, b"", b"Resource not accessible (HTTP 403)")])
        with self.assertRaises(BootstrapPortError) as ctx:
            gw403.remote_branch_sha("acme/demo", "develop")
        self.assertEqual(403, ctx.exception.status_code)

    def test_has_actions_secret_queries_names_only_via_read_only_list(self) -> None:
        gw, runner = self.gateway([self.ok([{"name": "OTHER"}, {"name": "ANTHROPIC_API_KEY"}])])
        self.assertTrue(gw.has_actions_secret("acme/demo", "ANTHROPIC_API_KEY"))
        self.assertEqual(
            ["gh", "secret", "list", "--repo", "acme/demo", "--json", "name", "--limit", "1000"],
            runner.calls[0].args,
        )
        self.assertIsNone(runner.calls[0].input_bytes)

        gw_missing, _ = self.gateway([self.ok([{"name": "OTHER"}])])
        self.assertFalse(gw_missing.has_actions_secret("acme/demo", "ANTHROPIC_API_KEY"))

        gw403, _ = self.gateway([
            CommandResult(1, b"", b"Resource not accessible by integration (HTTP 403)")
        ])
        with self.assertRaises(BootstrapPortError) as ctx:
            gw403.has_actions_secret("acme/demo", "ANTHROPIC_API_KEY")
        self.assertEqual(403, ctx.exception.status_code)

    def test_create_remote_ref_and_delete_branch_on_merge_use_json_input(self) -> None:
        gw, runner = self.gateway([
            self.ok({"ref": "refs/heads/develop"}),
            self.ok({"delete_branch_on_merge": False}),
        ])
        gw.create_remote_ref("acme/demo", "refs/heads/develop", "deadbeef")
        call0 = runner.calls[0]
        self.assertIn("--input", call0.args)
        self.assertIn("-", call0.args[call0.args.index("--input") + 1 :])
        self.assertIn("POST", call0.args)
        assert call0.input_bytes is not None
        self.assertEqual(
            {"ref": "refs/heads/develop", "sha": "deadbeef"},
            json.loads(call0.input_bytes.decode("utf-8")),
        )

        gw.set_delete_branch_on_merge("acme/demo", False)
        call1 = runner.calls[1]
        self.assertIn("PATCH", call1.args)
        self.assertIn("--input", call1.args)
        assert call1.input_bytes is not None
        self.assertEqual(
            {"delete_branch_on_merge": False}, json.loads(call1.input_bytes.decode("utf-8"))
        )
        self.assertEqual('{"delete_branch_on_merge": false}', call1.input_bytes.decode("utf-8"))

    def test_rulesets_crud_argv(self) -> None:
        gw, runner = self.gateway([
            self.ok([{"id": 11, "name": "protect-main-develop"}]),
            self.ok({"id": 11, "name": "protect-main-develop", "enforcement": "active"}),
            self.ok({"id": 12, "name": "restrict-branch-creation"}),
            self.ok({"id": 11, "name": "protect-main-develop"}),
        ])
        summaries = gw.list_rulesets("acme/demo")
        self.assertEqual([(11, "protect-main-develop")], [(s.ruleset_id, s.name) for s in summaries])
        details = gw.get_ruleset("acme/demo", 11)
        self.assertEqual("active", details.body["enforcement"])
        gw.create_ruleset("acme/demo", {"name": "restrict-branch-creation"})
        gw.update_ruleset("acme/demo", 11, {"name": "protect-main-develop"})
        self.assertIn("POST", runner.calls[2].args)
        self.assertIn("PUT", runner.calls[3].args)
        self.assertTrue(runner.calls[3].args[-2:][0] == "repos/acme/demo/rulesets/11" or "repos/acme/demo/rulesets/11" in runner.calls[3].args)

    def test_issue_and_pr_flow_and_merge_flags(self) -> None:
        gw, runner = self.gateway([
            self.ok([
                {"number": 5, "title": "x", "body": "<!-- sagittarius-init -->", "state": "CLOSED", "url": "u5"},
                {"number": 8, "title": "x", "body": "intro <!-- sagittarius-init -->", "state": "OPEN", "url": "u8"},
            ]),
            self.ok("https://github.com/acme/demo/issues/9\n"),
            self.ok("https://github.com/acme/demo/pull/77\n"),
            CommandResult(0, b"", b""),
        ])
        candidates = gw.issue_candidates("acme/demo", "<!-- sagittarius-init -->")
        self.assertEqual([5, 8], [c.number for c in candidates])

        created_issue = gw.create_issue("acme/demo", "Title", "Body marker")
        self.assertEqual(9, created_issue.number)

        pr = gw.create_pull_request("acme/demo", "feature/issue-9-init", "develop", "T", "Closes #9")
        self.assertEqual(77, pr.number)
        self.assertEqual(PullRequestState.OPEN, pr.state)
        pr_create_argv = runner.calls[2].args
        self.assertEqual("gh", pr_create_argv[0])
        self.assertIn("--base", pr_create_argv)
        self.assertEqual("develop", pr_create_argv[pr_create_argv.index("--base") + 1])
        self.assertEqual("feature/issue-9-init", pr_create_argv[pr_create_argv.index("--head") + 1])
        self.assertIn("Closes #9", pr_create_argv[pr_create_argv.index("--body") + 1])

        gw.merge_pull_request("acme/demo", 77, "squash", cwd=Path("/tmp"))
        merge_argv = runner.calls[3].args
        self.assertIn("merge", merge_argv)
        self.assertIn("--squash", merge_argv)
        self.assertNotIn("--delete-branch", merge_argv)
        self.assertNotIn("--admin", merge_argv)
        self.assertNotIn("--delete", merge_argv)

    def test_branch_file_content_decodes_base64_and_maps_404_to_none(self) -> None:
        encoded = base64.b64encode(b"name: claude-review\n# version: 1\n").decode("ascii")
        gw, runner = self.gateway([
            self.ok({"type": "file", "encoding": "base64", "content": encoded}),
            CommandResult(1, b"", b"gh: Not Found (HTTP 404)"),
        ])
        content = gw.branch_file_content("acme/demo", "develop", ".github/workflows/claude-review.yml")
        self.assertEqual("name: claude-review\n# version: 1\n", content)
        self.assertEqual(
            ["gh", "api", "repos/acme/demo/contents/.github/workflows/claude-review.yml?ref=develop"],
            runner.calls[0].args,
        )
        self.assertIsNone(gw.branch_file_content("acme/demo", "main", ".github/workflows/claude-review.yml"))

        gw403, _ = self.gateway([CommandResult(1, b"", b"Resource not accessible (HTTP 403)")])
        with self.assertRaises(BootstrapPortError) as ctx:
            gw403.branch_file_content("acme/demo", "develop", ".github/workflows/claude-review.yml")
        self.assertEqual(403, ctx.exception.status_code)

    def test_wait_for_check_polls_pending_then_pass_and_detects_fail(self) -> None:
        gw, _ = self.gateway([
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "IN_PROGRESS"}]).encode(), b""),
            self.ok([{"name": "git-flow", "bucket": "pass", "state": "SUCCESS"}]),
        ])
        res = gw.wait_for_check("acme/demo", 77, "git-flow", timeout_seconds=10, poll_interval_seconds=0.01)
        self.assertEqual(CheckState.SUCCESS, res.outcome)

        gw_fail, _ = self.gateway([
            self.ok([{"name": "git-flow", "bucket": "fail", "state": "FAILURE"}]),
        ])
        res_fail = gw_fail.wait_for_check("acme/demo", 77, "git-flow", timeout_seconds=5, poll_interval_seconds=0.01)
        self.assertEqual(CheckState.FAILURE, res_fail.outcome)

        gw_timeout, _ = self.gateway([
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
            CommandResult(8, json.dumps([{"name": "git-flow", "bucket": "pending", "state": "QUEUED"}]).encode(), b""),
        ] * 10)
        res_timeout = gw_timeout.wait_for_check("acme/demo", 77, "git-flow", timeout_seconds=1, poll_interval_seconds=0.1)
        self.assertEqual(CheckState.PENDING, res_timeout.outcome)
        self.assertIn("timed out", res_timeout.detail)


if __name__ == "__main__":
    unittest.main()
