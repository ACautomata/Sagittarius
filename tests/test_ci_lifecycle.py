"""Lifecycle decision tests with an in-memory LifecycleGateway fake (migrated from Ordo)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch
from urllib.parse import quote

RUNNER_SOURCE_DIR = Path(__file__).resolve().parents[1] / "assets" / "runner"
if str(RUNNER_SOURCE_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNER_SOURCE_DIR))

from flowrules import FlowConfigParser, FlowRules  # noqa: E402
from lifecycle import GhGateway  # noqa: E402
from lifecycle_core import BranchLifecycle  # noqa: E402

BUNDLED_GITFLOW = Path(__file__).resolve().parents[1] / "config" / "gitflow.toml"


class InMemoryLifecycleGateway:
    """Scriptable in-memory implementation of LifecycleGateway recording side effects."""

    def __init__(self, issues: dict[int, str | None], prs: list[dict], branches: list[str]) -> None:
        self.issues = dict(issues)
        self.prs = [dict(p) for p in prs]
        self.branches = set(branches)
        self.tips: dict[str, str | None] = {}
        self.deleted: list[str] = []
        self.restored: list[tuple[str, str]] = []
        self.comments: list[tuple[int, str]] = []
        self.failures: set[str] = set()

    def repo_name(self) -> str:
        return "owner/repo"

    def pr(self, number: int) -> dict | None:
        return next((dict(p) for p in self.prs if p["number"] == number), None)

    def closed_prs(self, limit: int = 1000) -> list[dict]:
        if "closed_prs" in self.failures:
            raise SystemExit("cannot list non-open PRs: simulated outage")
        return [dict(p) for p in self.prs if p["state"] != "OPEN"][:limit]

    def open_prs(self) -> list[dict]:
        if "open_prs" in self.failures:
            raise SystemExit("cannot list open PRs: simulated outage")
        return [dict(p) for p in self.prs if p["state"] == "OPEN"]

    def prs_for_head(self, branch: str, limit: int = 100) -> list[dict]:
        if "prs_for_head" in self.failures:
            raise SystemExit("cannot list PRs for branch: simulated outage")
        return [dict(p) for p in self.prs if p.get("headRefName") == branch][:limit]

    def issue_state(self, number: int) -> str | None:
        state = self.issues.get(number)
        return state if state in ("OPEN", "CLOSED") else None

    def close_issue(self, number: int, comment: str) -> bool:
        if "close_issue" in self.failures:
            return False
        self.issues[number] = "CLOSED"
        return True

    def issue_has_marker(self, number: int, marker: str) -> bool:
        return any(n == number and marker in body for n, body in self.comments)

    def comment_issue(self, number: int, body: str) -> None:
        self.comments.append((number, body))

    def branch_exists(self, branch: str) -> bool:
        return branch in self.branches

    def branch_tip(self, branch: str) -> str | None:
        if branch in self.tips:
            return self.tips[branch]
        pr = next(
            (p for p in self.prs if p.get("headRefName") == branch and not p.get("isCrossRepository", False)),
            None,
        )
        return pr.get("headRefOid") if pr else None

    def list_remote_branches(self) -> list[str]:
        if "list_remote_branches" in self.failures:
            raise SystemExit("cannot list remote branches: simulated outage")
        return sorted(self.branches)

    def restore_branch(self, branch: str, sha: str) -> bool:
        if "restore_branch" in self.failures:
            return False
        self.branches.add(branch)
        self.restored.append((branch, sha))
        return True

    def delete_branch(self, branch: str) -> CompletedProcess[str]:
        self.branches.discard(branch)
        self.deleted.append(branch)
        return CompletedProcess(["gh"], 0, "", "")


class BranchLifecycleDecisionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = FlowRules(FlowConfigParser().from_file(BUNDLED_GITFLOW))

    def make_pr(self, number: int, head: str, body: str, state: str | None = None, merged: bool = True) -> dict:
        effective_state = state if state is not None else ("MERGED" if merged else "CLOSED")
        return {
            "number": number,
            "headRefName": head,
            "headRefOid": f"sha-{number}",
            "baseRefName": "develop",
            "body": body,
            "state": effective_state,
            "mergedAt": "2026-01-01T00:00:00Z" if merged else None,
            "isCrossRepository": False,
        }

    def engine(self, gateway: InMemoryLifecycleGateway) -> BranchLifecycle:
        return BranchLifecycle(gateway, self.rules, dry_run=False)

    def test_release_branch_deleted_only_after_its_issue_closes(self) -> None:
        prs = [
            self.make_pr(10, "feature/one", "Closes #1"),
            self.make_pr(4, "release/0.1.0", "Closes #3", state="CLOSED", merged=True),
        ]
        gateway = InMemoryLifecycleGateway({1: "CLOSED", 3: "OPEN"}, prs, ["feature/one", "release/0.1.0"])
        engine = self.engine(gateway)
        engine.run_for_pr(10)
        self.assertEqual(["feature/one"], gateway.deleted)
        self.assertIn("release/0.1.0", gateway.branches)

        gateway.issues[3] = "CLOSED"
        engine.run_for_issue(3)
        self.assertEqual(["feature/one", "release/0.1.0"], gateway.deleted)
        self.assertEqual(set(), gateway.branches)

    def test_unmerged_release_pr_close_does_not_close_issue_so_branch_stays(self) -> None:
        prs = [self.make_pr(4, "release/0.1.0", "Closes #3", state="CLOSED", merged=False)]
        gateway = InMemoryLifecycleGateway({3: "OPEN"}, prs, ["release/0.1.0"])
        self.engine(gateway).run_for_pr(4)
        self.assertEqual("OPEN", gateway.issues[3])
        self.assertIn("release/0.1.0", gateway.branches)

    def test_multi_issue_branch_waits_for_all_linked_issues(self) -> None:
        prs = [self.make_pr(20, "feature/issue-8-multi", "Closes #7")]
        gateway = InMemoryLifecycleGateway({7: "CLOSED", 8: "OPEN"}, prs, ["feature/issue-8-multi"])
        engine = self.engine(gateway)
        engine.run_for_issue(7)
        self.assertIn("feature/issue-8-multi", gateway.branches)
        gateway.issues[8] = "CLOSED"
        engine.run_for_issue(8)
        self.assertIn("feature/issue-8-multi", gateway.deleted)

    def test_branch_kept_while_open_pr_or_unlinked_or_support(self) -> None:
        prs = [
            self.make_pr(30, "feature/open-pr", "Closes #30"),
            self.make_pr(31, "feature/no-issue", "some description", state="CLOSED", merged=False),
            self.make_pr(33, "support/1.x", "Closes #31", state="CLOSED", merged=False),
        ]
        gateway = InMemoryLifecycleGateway(
            {30: "CLOSED", 31: "CLOSED"},
            prs + [self.make_pr(32, "feature/open-pr", "Closes #30", state="OPEN", merged=False)],
            ["feature/open-pr", "feature/no-issue", "support/1.x", "main", "develop"],
        )
        engine = self.engine(gateway)
        engine.run_for_issue(30)
        engine.run_for_issue(31)
        self.engine(gateway).run_sweep()
        self.assertEqual([], gateway.deleted)
        for kept in ("feature/open-pr", "feature/no-issue", "support/1.x", "main", "develop"):
            self.assertIn(kept, gateway.branches)

    def test_branch_issue_number_pattern_and_dedup_comment(self) -> None:
        prs = [self.make_pr(40, "feature/issue-55-login", "Ref #55", state="CLOSED", merged=False)]
        gateway = InMemoryLifecycleGateway({55: "CLOSED"}, prs, ["feature/issue-55-login"])
        engine = self.engine(gateway)
        engine.run_for_issue(55)
        engine.run_for_issue(55)
        self.assertEqual(1, gateway.deleted.count("feature/issue-55-login"))
        self.assertEqual(1, len(gateway.comments))
        self.assertIn("<!-- branch-lifecycle:deleted:feature/issue-55-login -->", gateway.comments[0][1])

    def test_release_branch_bound_via_pr_body_deleted_once_issue_closed_and_pr_merged(self) -> None:
        open_pr = self.make_pr(4, "release/0.1.0", "Closes #3", state="OPEN", merged=False)
        gateway = InMemoryLifecycleGateway({3: "OPEN"}, [open_pr], ["release/0.1.0"])

        self.engine(gateway).run_for_issue(3)
        self.assertIn("release/0.1.0", gateway.branches)
        self.assertEqual("OPEN", gateway.issues[3])

        gateway.issues[3] = "CLOSED"
        self.engine(gateway).run_for_issue(3)
        self.assertIn("release/0.1.0", gateway.branches)

        gateway.prs[0]["state"] = "MERGED"
        gateway.prs[0]["mergedAt"] = datetime.now(timezone.utc).isoformat()
        gateway.prs[0]["baseRefName"] = "main"
        self.engine(gateway).run_for_pr(4)
        self.assertEqual(["release/0.1.0"], gateway.deleted)

    def test_sweep_cleans_leftover_branches_with_closed_issues_only(self) -> None:
        prs = [
            self.make_pr(50, "release/0.1.0", "Closes #3"),
            self.make_pr(51, "feature/done", "Closes #50"),
        ]
        gateway = InMemoryLifecycleGateway(
            {3: "CLOSED", 50: "CLOSED", 51: "OPEN"},
            prs + [self.make_pr(52, "feature/done", "Closes #51", state="OPEN", merged=False)],
            ["release/0.1.0", "feature/done", "main", "develop"],
        )
        self.engine(gateway).run_sweep()
        self.assertEqual(["release/0.1.0"], gateway.deleted)
        self.assertIn("feature/done", gateway.branches)
        self.assertIn("main", gateway.branches)
        self.assertIn("develop", gateway.branches)

    def test_manual_deletion_on_github_restored_when_issue_open(self) -> None:
        prs = [
            self.make_pr(60, "feature/live", "Closes #60", state="OPEN", merged=False),
            self.make_pr(61, "feature/finished", "Closes #61"),
        ]
        gateway = InMemoryLifecycleGateway({60: "OPEN", 61: "CLOSED"}, prs, [])
        engine = self.engine(gateway)
        engine.run_for_deleted_ref("feature/live")
        self.assertIn("feature/live", gateway.branches)
        self.assertEqual([("feature/live", "sha-60")], gateway.restored)
        self.assertEqual(1, len(gateway.comments))
        self.assertIn("<!-- branch-lifecycle:restored:feature/live:", gateway.comments[0][1])

        engine.run_for_deleted_ref("feature/finished")
        self.assertNotIn("feature/finished", gateway.branches)

    def test_merged_pr_state_is_merged_not_closed(self) -> None:
        pr = self.make_pr(70, "feature/real-gh-state", "Closes #70")
        gateway = InMemoryLifecycleGateway({70: "OPEN"}, [pr], ["feature/real-gh-state"])
        engine = self.engine(gateway)
        engine.run_for_pr(70)
        self.assertEqual("CLOSED", gateway.issues[70])
        self.assertIn("feature/real-gh-state", gateway.deleted)

    def test_deleted_ref_restores_from_closed_pr_when_only_unrelated_open_prs_exist(self) -> None:
        prs = [
            self.make_pr(80, "feature/old", "Closes #80"),
            self.make_pr(81, "feature/unrelated", "Closes #81", state="OPEN", merged=False),
        ]
        gateway = InMemoryLifecycleGateway({80: "OPEN", 81: "OPEN"}, prs, [])
        self.engine(gateway).run_for_deleted_ref("feature/old")
        self.assertEqual([("feature/old", "sha-80")], gateway.restored)

    def test_deleted_ref_watchdog_ignores_support_and_protected(self) -> None:
        prs = [
            self.make_pr(81, "support/1.x", "Closes #81", state="OPEN", merged=False),
            self.make_pr(82, "main", "Closes #82", state="OPEN", merged=False),
        ]
        gateway = InMemoryLifecycleGateway({81: "OPEN", 82: "OPEN"}, prs, [])
        engine = self.engine(gateway)
        engine.run_for_deleted_ref("support/1.x")
        engine.run_for_deleted_ref("main")
        self.assertEqual([], gateway.restored)
        self.assertEqual(set(), gateway.branches)

    def test_failed_open_pr_lookup_aborts_without_deleting_branch(self) -> None:
        prs = [self.make_pr(90, "feature/done", "Closes #90")]
        gateway = InMemoryLifecycleGateway({90: "CLOSED"}, prs, ["feature/done"])
        gateway.failures.add("prs_for_head")
        engine = self.engine(gateway)
        with self.assertRaises(SystemExit):
            engine.run_for_issue(90)
        with self.assertRaises(SystemExit):
            self.engine(gateway).run_sweep()
        self.assertIn("feature/done", gateway.branches)
        self.assertEqual([], gateway.deleted)

    def test_unknown_issue_state_keeps_branch_in_sweep(self) -> None:
        prs = [self.make_pr(111, "feature/weird", "Closes #111")]
        weird_gw = InMemoryLifecycleGateway({111: "UNKNOWN_OUTPUT"}, prs, ["feature/weird"])
        self.engine(weird_gw).run_sweep()
        self.assertIn("feature/weird", weird_gw.branches)
        self.assertEqual([], weird_gw.deleted)

    def test_fork_open_pr_does_not_occupy_same_named_local_branch(self) -> None:
        merged = self.make_pr(112, "feature/local", "Closes #112")
        fork_open = self.make_pr(113, "feature/local", "Closes #113", state="OPEN", merged=False)
        fork_open["isCrossRepository"] = True
        gateway = InMemoryLifecycleGateway({112: "CLOSED", 113: "OPEN"}, [merged, fork_open], ["feature/local"])
        self.engine(gateway).run_sweep()
        self.assertEqual(["feature/local"], gateway.deleted)

    def test_close_issue_failure_sets_failed_closes_for_nonzero_exit(self) -> None:
        pr = self.make_pr(114, "feature/failclose", "Closes #114")
        gateway = InMemoryLifecycleGateway({114: "OPEN"}, [pr], ["feature/failclose"])
        gateway.failures.add("close_issue")
        lifecycle = self.engine(gateway)
        lifecycle.run_for_pr(114)
        self.assertEqual([114], lifecycle.failed_closes)
        self.assertIn("feature/failclose", gateway.branches)

    def test_unmerged_pr_close_event_keeps_other_branch_with_open_pr_alive(self) -> None:
        pr_shared = self.make_pr(115, "feature/shared", "Closes #115")
        pr_other = self.make_pr(116, "feature/other", "Closes #115", state="OPEN", merged=False)
        gateway = InMemoryLifecycleGateway({115: "CLOSED"}, [pr_shared, pr_other], ["feature/shared", "feature/other"])
        engine = self.engine(gateway)
        engine.run_for_issue(115)
        self.assertNotIn("feature/shared", gateway.branches)
        self.assertIn("feature/other", gateway.branches)

        closed_other = dict(pr_other, number=117, state="CLOSED", mergedAt=None)
        gateway.prs = [p for p in gateway.prs if p["number"] != 116]
        gateway.prs.append(closed_other)
        gateway.issues[115] = "CLOSED"
        engine.run_for_pr(117)
        self.assertNotIn("feature/other", gateway.branches)

    def test_reused_branch_name_with_new_tip_is_not_linked_to_old_closed_pr(self) -> None:
        prs = [self.make_pr(100, "feature/login", "Closes #100")]
        gateway = InMemoryLifecycleGateway({100: "CLOSED"}, prs, ["feature/login"])
        gateway.tips["feature/login"] = "brand-new-unmerged-commit"
        self.engine(gateway).run_sweep()
        self.assertIn("feature/login", gateway.branches)
        self.assertEqual([], gateway.deleted)

    def test_fork_pr_body_does_not_bind_or_delete_local_branch(self) -> None:
        local_pr = self.make_pr(101, "release/1.2.3", "Refs #101", state="OPEN", merged=False)
        fork_pr = self.make_pr(102, "release/1.2.3", "Closes #101", state="CLOSED", merged=False)
        fork_pr["isCrossRepository"] = True
        gateway = InMemoryLifecycleGateway({101: "CLOSED"}, [local_pr, fork_pr], ["release/1.2.3"])
        self.engine(gateway).run_sweep()
        self.assertIn("release/1.2.3", gateway.branches)

    def test_unknown_issue_state_skips_restore_without_comment(self) -> None:
        prs = [self.make_pr(103, "feature/mystery", "Closes #103")]
        gateway = InMemoryLifecycleGateway({}, prs, [])
        self.engine(gateway).run_for_deleted_ref("feature/mystery")
        self.assertNotIn("feature/mystery", gateway.branches)
        self.assertEqual([], gateway.restored)
        self.assertEqual([], gateway.comments)

    def test_sweep_closes_leftover_issues_of_merged_prs(self) -> None:
        pr = self.make_pr(104, "feature/backfill", "Closes #104")
        pr["mergedAt"] = datetime.now(timezone.utc).isoformat()
        gateway = InMemoryLifecycleGateway({104: "OPEN"}, [pr], ["feature/backfill"])
        report = self.engine(gateway).run_sweep()
        self.assertEqual("CLOSED", gateway.issues[104])
        self.assertIn(104, report.closed_issues)
        self.assertIn("feature/backfill", gateway.deleted)

    def test_sweep_does_not_close_issue_when_branch_tip_moved_or_merge_old(self) -> None:
        moved = self.make_pr(107, "feature/moved", "Closes #107")
        moved["mergedAt"] = datetime.now(timezone.utc).isoformat()
        old = self.make_pr(108, "feature/oldtip", "Closes #108")
        old["mergedAt"] = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        gateway = InMemoryLifecycleGateway(
            {107: "OPEN", 108: "OPEN"}, [moved, old], ["feature/moved", "feature/oldtip"]
        )
        gateway.tips["feature/moved"] = "recreated-commit"
        self.engine(gateway).run_sweep()
        self.assertEqual("OPEN", gateway.issues[107])
        self.assertEqual("OPEN", gateway.issues[108])
        self.assertEqual([], gateway.deleted)

    def test_list_remote_branches_failure_raises_system_exit(self) -> None:
        gateway = InMemoryLifecycleGateway({}, [], ["feature/x"])
        gateway.failures.add("list_remote_branches")
        with self.assertRaises(SystemExit):
            self.engine(gateway).run_sweep()

    def test_unreadable_branch_tip_aborts_without_deleting_branch(self) -> None:
        prs = [self.make_pr(117, "feature/notip", "Closes #117")]
        gateway = InMemoryLifecycleGateway({117: "CLOSED"}, prs, ["feature/notip"])
        gateway.tips["feature/notip"] = None
        with self.assertRaises(SystemExit):
            self.engine(gateway).run_sweep()
        self.assertIn("feature/notip", gateway.branches)
        self.assertEqual([], gateway.deleted)

    def test_failed_restore_is_reported_and_sweep_restores_missing_open_pr_branch(self) -> None:
        pr = self.make_pr(118, "feature/lost", "Closes #118", state="OPEN", merged=False)
        gateway = InMemoryLifecycleGateway({118: "OPEN"}, [pr], [])
        gateway.failures.add("restore_branch")
        engine = self.engine(gateway)
        engine.run_for_deleted_ref("feature/lost")
        self.assertEqual(["feature/lost"], engine.failed_restores)

        gateway2 = InMemoryLifecycleGateway({118: "OPEN"}, [pr], [])
        engine2 = self.engine(gateway2)
        engine2.run_sweep()
        self.assertIn("feature/lost", gateway2.branches)
        self.assertEqual([], engine2.failed_restores)

    def test_restore_fallback_ignores_fork_prs(self) -> None:
        fork_pr = self.make_pr(105, "feature/forked", "Closes #105", state="CLOSED", merged=False)
        fork_pr["isCrossRepository"] = True
        local_pr = self.make_pr(106, "feature/forked", "Closes #105", state="CLOSED", merged=True)
        gateway = InMemoryLifecycleGateway({105: "OPEN"}, [fork_pr, local_pr], [])
        self.engine(gateway).run_for_deleted_ref("feature/forked")
        self.assertEqual([("feature/forked", "sha-106")], gateway.restored)

    def test_no_delete_restore_flapping_when_stale_pr_has_open_issue(self) -> None:
        stale_pr = self.make_pr(109, "feature/login", "Closes #107", state="CLOSED", merged=False)
        merged_pr = self.make_pr(110, "feature/login", "Closes #108")
        gateway = InMemoryLifecycleGateway({107: "OPEN", 108: "CLOSED"}, [stale_pr, merged_pr], ["feature/login"])
        gateway.tips["feature/login"] = "sha-110"
        engine = self.engine(gateway)
        engine.run_for_pr(110)
        self.assertNotIn("feature/login", gateway.branches)

        engine.run_for_deleted_ref("feature/login")
        self.assertNotIn("feature/login", gateway.branches)
        self.assertEqual([], gateway.restored)

    def test_dry_run_does_not_mutate_gateway(self) -> None:
        pr = self.make_pr(120, "feature/dry", "Closes #120")
        gateway = InMemoryLifecycleGateway({120: "OPEN"}, [pr], ["feature/dry"])
        lifecycle = BranchLifecycle(gateway, self.rules, dry_run=True)
        lifecycle.run_for_pr(120)
        self.assertEqual("OPEN", gateway.issues[120])
        self.assertIn("feature/dry", gateway.branches)


class GhGatewayAdapterTest(unittest.TestCase):
    def test_hostile_branch_strings_are_single_argv_items_and_never_shell_executed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            log_file = base / "argv.jsonl"
            bin_dir = base / "bin"
            bin_dir.mkdir()
            script = base / "fakegh.py"
            script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"log = {str(log_file)!r}\n"
                "with open(log, 'a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "args = sys.argv[1:]\n"
                "if args[:2] == ['pr', 'list']:\n"
                "    print('[]')\n"
                "elif args[:2] == ['issue', 'view']:\n"
                "    print('GARBAGE_STATE')\n"
                "elif args[:2] == ['repo', 'view']:\n"
                "    print('owner/repo')\n"
                "else:\n"
                "    print('ok')\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            gh_bin = bin_dir / "gh"
            gh_bin.symlink_to(script)

            s1 = base / "pwned-a"
            s2 = base / "pwned-b"
            hostile = f'feature/x"; touch {s1}; $(touch {s2}) `touch {s1}`'
            with patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""), "GH_TOKEN": "t"}):
                gateway = GhGateway(base, "owner/repo")
                gateway.delete_branch(hostile)
                self.assertTrue(gateway.restore_branch(hostile, "abc123"))
                self.assertEqual([], gateway.prs_for_head(hostile))
                self.assertIsNone(gateway.issue_state(5))
                self.assertEqual("owner/repo", GhGateway(base, None).repo_name())

            self.assertFalse(s1.exists())
            self.assertFalse(s2.exists())
            calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            delete_calls = [c for c in calls if c[:2] == ["api", "-X"] and "DELETE" in c]
            self.assertEqual(1, len(delete_calls))
            self.assertEqual(
                f"repos/owner/repo/git/refs/heads/{quote(hostile, safe='')}",
                delete_calls[0][-1],
            )
            restore_f_values = [c[i + 1] for c in calls for i, a in enumerate(c[:-1]) if a == "-f"]
            self.assertIn(f"ref=refs/heads/{hostile}", restore_f_values)
            head_values = [c[c.index("--head") + 1] for c in calls if "--head" in c]
            self.assertIn(hostile, head_values)
