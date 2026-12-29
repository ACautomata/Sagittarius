from __future__ import annotations

import unittest

from adapters.config import GitFlowConfigLoader
from gitflow.model import CommitRecord, GitFlowConfigParser, GitFlowRules, PushSpec


class BranchAndDeletionRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = GitFlowConfigLoader().load()
        self.rules = GitFlowRules(self.config)

    def codes(self, violations: list) -> set[str]:
        return {item.code for item in violations}

    def test_bundled_config_values_match_ordo_rules(self) -> None:
        self.assertEqual(["main", "develop"], list(self.config.protected))
        self.assertEqual(72, self.config.max_branch_length)
        self.assertEqual(100, self.config.max_header_length)
        feature = self.rules.branch_type("feature/issue-3-gitflow")
        self.assertIsNotNone(feature)
        assert feature is not None
        self.assertEqual("develop", feature.source)
        self.assertEqual("develop", feature.target)
        self.assertTrue(feature.short_lived)
        release = self.rules.branch_type("release/1.2.3")
        self.assertIsNotNone(release)
        assert release is not None
        self.assertEqual("develop", release.source)
        self.assertEqual("main", release.target)
        hotfix = self.rules.branch_type("hotfix/1.2.4")
        self.assertIsNotNone(hotfix)
        assert hotfix is not None
        self.assertEqual("main", hotfix.source)
        self.assertEqual("main", hotfix.target)
        support = self.rules.branch_type("support/1.x")
        self.assertIsNotNone(support)
        assert support is not None
        self.assertEqual("main", support.source)
        self.assertFalse(support.short_lived)
        self.assertIsNone(support.target)

    def test_valid_branch_names_pass(self) -> None:
        for name in (
            "feature/login",
            "feature/issue-12-add-cache",
            "release/0.2.0",
            "hotfix/0.2.1",
            "support/1.x",
        ):
            self.assertEqual([], self.rules.check_branch(name), name)

    def test_invalid_branch_shapes_and_prefixes_fail(self) -> None:
        for name in (
            "topic/login",
            "feature/Add-Cache",
            "feature/foo_bar",
            "feature/-foo",
            "feature/foo-",
            "release/v1.2.3",
            "hotfix/1.2",
            "support/1.2",
        ):
            self.assertIn("GF102", self.codes(self.rules.check_branch(name)), name)

    def test_branch_length_boundary_72(self) -> None:
        exact_72 = "feature/" + "a" * (72 - len("feature/"))
        over_72 = "feature/" + "a" * (73 - len("feature/"))
        self.assertEqual(72, len(exact_72))
        self.assertEqual(73, len(over_72))
        self.assertEqual([], self.rules.check_branch(exact_72))
        self.assertIn("GF103", self.codes(self.rules.check_branch(over_72)))

    def test_protected_branches_rejected_for_work_unless_allowed(self) -> None:
        for name in ("main", "develop"):
            self.assertTrue(self.rules.is_protected(name))
            self.assertIn("GF101", self.codes(self.rules.check_branch(name)))
            self.assertIn("GF101", self.codes(self.rules.check_commit_branch(name)))
            self.assertEqual([], self.rules.check_branch(name, allow_protected=True))
            self.assertEqual([], self.rules.check_branch("refs/heads/" + name, allow_protected=True))

    def test_deletion_blocks_protected_and_short_lived_but_allows_support(self) -> None:
        for name in ("main", "develop", "feature/login", "release/0.1.0", "hotfix/0.1.1"):
            self.assertIn("GF301", self.codes(self.rules.check_deletion(name)), name)
        self.assertEqual([], self.rules.check_deletion("support/1.x"))
        for name in ("feature/login", "main", "hotfix/0.1.1"):
            self.assertTrue(self.rules.is_short_lived(name) or self.rules.is_protected(name))
        self.assertFalse(self.rules.is_short_lived("support/1.x"))
        self.assertFalse(self.rules.is_short_lived("main"))

    def test_invalid_config_states_cannot_be_constructed(self) -> None:
        with self.assertRaises(ValueError):
            GitFlowConfigParser().parse({"branches": {"protected": "main"}})
        with self.assertRaises(ValueError):
            GitFlowConfigParser().parse({})
        mapping = {
            "branches": {
                "protected": ["main"],
                "max_length": 72,
                "types": [{"name": "feature", "pattern": "(", "from": "main"}],
            },
            "commits": {
                "types": ["feat"],
                "scope_pattern": "[a-z]+",
                "max_header_length": 100,
            },
            "pull_request": {"require_issue_link": True, "issue_link_patterns": ["#\\d+"]},
            "lifecycle": {"branch_issue_patterns": ["issue-(\\d+)"]},
        }
        with self.assertRaises(ValueError):
            GitFlowConfigParser().parse(mapping)


class CommitRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = GitFlowRules(GitFlowConfigLoader().load())

    def codes(self, message: str) -> set[str]:
        return {item.code for item in self.rules.check_message(message)}

    def test_all_conventional_types_and_scope_pass(self) -> None:
        for ctype in (
            "feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert"
        ):
            self.assertEqual([], self.rules.check_message(f"{ctype}: summary"), ctype)
        self.assertEqual([], self.rules.check_message("feat(cli/core.py-v1): add subcommand"))
        self.assertEqual([], self.rules.check_message("fix(api)!: change payload format"))
        self.assertEqual([], self.rules.check_message("feat!: breaking change"))
        self.assertEqual([], self.rules.check_message("feat(gitflow): summary\n\nBody line one.\n"))

    def test_unknown_type_and_bad_format_fail_with_gf201(self) -> None:
        for msg in ("foo: bar", "feat:missing space", "just words", "Feat: capital type", "feat(scope):"):
            self.assertIn("GF201", self.codes(msg), msg)

    def test_scope_character_constraints_fail_with_gf202(self) -> None:
        for msg in ("feat(Scope): x", "feat(bad scope): x", "feat(-lead): x", "feat(): x", "feat(sc!): x"):
            self.assertIn("GF202", self.codes(msg), msg)

    def test_header_length_boundary_100(self) -> None:
        ok = "feat: " + "a" * (100 - len("feat: "))
        too_long = "feat: " + "a" * (101 - len("feat: "))
        self.assertEqual(100, len(ok))
        self.assertEqual([], self.rules.check_message(ok))
        self.assertIn("GF203", self.codes(too_long))

    def test_trailing_period_and_second_line_blank(self) -> None:
        self.assertIn("GF204", self.codes("feat: add thing."))
        self.assertEqual([], self.rules.check_message("feat: add thing\n\nBody ends with period."))
        self.assertIn("GF205", self.codes("feat: add thing\nbody immediately on line 2"))

    def test_header_whitespace_and_empty_message(self) -> None:
        self.assertIn("GF205", self.codes("  feat: x  "))
        self.assertIn("GF205", self.codes("   \n"))
        self.assertIn("GF205", self.codes(""))

    def test_merge_and_revert_commits_allowed(self) -> None:
        for msg in (
            "Merge branch 'feature/x' into develop",
            "Merge pull request #12 from o/feature/x\n\nCloses #12",
            "Merge remote-tracking branch 'origin/main' into develop",
            "Merge tag 'v1.2.3'",
            'Revert "feat: change behavior"',
        ):
            self.assertEqual([], self.rules.check_message(msg), msg)

    def test_commit_template_comments_and_scissors_ignored(self) -> None:
        msg = "feat: cached result\n\n# Please enter the commit message for your changes.\n# ------------------------ >8 ------------------------\nnot conventional: ignored."
        self.assertEqual([], self.rules.check_message(msg))


class PullRequestRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = GitFlowConfigLoader().load()
        self.rules = GitFlowRules(self.config)

    def codes(self, violations: list) -> list[str]:
        return [item.code for item in violations]

    def test_head_to_base_flow_directions(self) -> None:
        self.assertEqual([], self.rules.check_target("feature/login", "develop"))
        self.assertIn("GF104", self.codes(self.rules.check_target("feature/login", "main")))
        self.assertEqual([], self.rules.check_target("release/1.2.3", "main"))
        self.assertIn("GF104", self.codes(self.rules.check_target("release/1.2.3", "develop")))
        self.assertEqual([], self.rules.check_target("hotfix/1.2.4", "main"))
        self.assertIn("GF104", self.codes(self.rules.check_target("hotfix/1.2.4", "develop")))
        self.assertEqual([], self.rules.check_target("main", "develop"))
        self.assertIn("GF104", self.codes(self.rules.check_target("develop", "main")))
        self.assertIn("GF104", self.codes(self.rules.check_target("main", "feature/x")))
        self.assertIn("GF501", self.codes(self.rules.check_target("worktree-agent-abc", "develop")))
        self.assertIn("GF102", self.codes(self.rules.check_target("random-branch", "develop")))

    def test_issue_link_variants(self) -> None:
        good_bodies = (
            "Closes #12",
            "Fixes owner/repo#12",
            "Resolves: #34",
            "closed #9",
            "Closes https://github.com/o/r/issues/12",
            "Fixes https://github.com/other/repo/issues/99",
            "See https://github.com/o/r/issues/99 for context",
            "Refs https://github.com/o/r/issues/3",
        )
        for body in good_bodies:
            self.assertEqual([], self.rules.check_issue_link(body), body)
        bad_bodies = (
            "Refs #12",
            "Closes PR #12",
            "no link here",
            "#12",
            "Discloses #12",
            "",
        )
        for body in bad_bodies:
            self.assertEqual(["GF401"], self.codes(self.rules.check_issue_link(body)), body)

    def test_sync_pr_requires_issue_link_but_skips_branch_target_and_commits(self) -> None:
        bad_commit = CommitRecord("a" * 40, "Initial commit")
        ok = self.rules.check_pull_request(
            "main",
            "develop",
            "Sync main back into develop. Refs https://github.com/o/r/issues/3",
            commits=[bad_commit],
        )
        self.assertEqual([], ok)
        missing = self.rules.check_pull_request(
            "main", "develop", "Sync main back into develop", commits=[bad_commit]
        )
        self.assertEqual(["GF401"], self.codes(missing))

    def test_pull_request_aggregates_link_flow_and_commit_violations(self) -> None:
        missing_once = self.rules.check_pull_request(
            "feature/thing", "develop", "no link here", commits=[], check_commits=True
        )
        self.assertEqual(1, self.codes(missing_once).count("GF401"))
        bad_target = self.rules.check_pull_request(
            "release/0.1.0", "develop", "Closes #3", commits=[]
        )
        self.assertIn("GF104", self.codes(bad_target))
        bad_commits = self.rules.check_pull_request(
            "feature/x",
            "develop",
            "Closes #1",
            commits=[CommitRecord("b" * 40, "bad message")],
        )
        self.assertIn("GF201", self.codes(bad_commits))
        skipped_commits = self.rules.check_pull_request(
            "feature/x",
            "develop",
            "Closes #1",
            commits=[CommitRecord("b" * 40, "bad message")],
            check_commits=False,
        )
        self.assertEqual([], skipped_commits)

    def test_sync_pair_matching_uses_config_not_hardcoded_names(self) -> None:
        raw = {
            "branches": {
                "protected": ["trunk", "integration"],
                "max_length": 72,
                "types": [
                    {
                        "name": "feature",
                        "pattern": "^feature/[a-z0-9-]+$",
                        "from": "integration",
                        "target": "integration",
                        "short_lived": True,
                        "hint": "feature/<slug>",
                    }
                ],
            },
            "commits": {"types": ["feat"], "scope_pattern": "[a-z0-9]+", "max_header_length": 100},
            "pull_request": {
                "require_issue_link": True,
                "issue_link_patterns": [r"#\d+"],
                "closing_patterns": [r"(?P<ref>#\d+)"],
                "sync_prs": [{"head": "trunk", "base": "integration"}],
            },
            "lifecycle": {"branch_issue_patterns": [r"(?:^|[-/])issue-(?P<ref>\d+)(?:$|[-/])"]},
        }
        custom = GitFlowRules(GitFlowConfigParser().parse(raw))
        self.assertTrue(custom.is_sync_pr("trunk", "integration"))
        self.assertFalse(custom.is_sync_pr("HEAD", "integration"))
        self.assertFalse(custom.is_sync_pr("main", "develop"))
        self.assertEqual([], custom.check_target("trunk", "integration"))
        ok = custom.check_pull_request("trunk", "integration", "Refs #5", commits=[])
        self.assertEqual([], ok)
        self.assertNotEqual([], custom.check_target("HEAD", "integration"))

    def test_merge_method_rules(self) -> None:
        self.assertEqual("squash", self.rules.merge_method_for("feature/x", "develop"))
        self.assertEqual("squash", self.rules.merge_method_for("release/1.0.0", "main"))
        self.assertEqual("squash", self.rules.merge_method_for("hotfix/1.0.1", "main"))
        self.assertEqual("merge", self.rules.merge_method_for("main", "develop"))

        self.assertEqual([], self.rules.check_merge_method("feature/x", "develop", "squash"))
        self.assertIn("GF402", self.codes(self.rules.check_merge_method("feature/x", "develop", "merge")))
        self.assertIn("GF402", self.codes(self.rules.check_merge_method("feature/x", "develop", "")))
        self.assertIn("GF402", self.codes(self.rules.check_merge_method("release/1.0.0", "main", "rebase")))
        self.assertEqual([], self.rules.check_merge_method("main", "develop", "merge"))
        self.assertIn("GF402", self.codes(self.rules.check_merge_method("main", "develop", "squash")))
        self.assertIn("GF301", self.codes(self.rules.check_merge_method("feature/x", "develop", "squash", delete_branch=True)))
        self.assertEqual([], self.rules.check_merge_method("support/1.x", "main", "merge", delete_branch=True))

    def test_non_github_skips_issue_and_pr_remote_rules_but_keeps_local_rules(self) -> None:
        self.assertEqual([], self.rules.check_issue_link("no link", is_github=False))
        self.assertEqual(
            [],
            self.rules.check_pull_request(
                "weird-branch", "main", "no issue", commits=[], is_github=False
            ),
        )
        self.assertEqual(
            [],
            self.rules.check_merge_method(
                "feature/x", "main", "squash", delete_branch=True, is_github=False
            ),
        )
        self.assertNotEqual([], self.rules.check_commit_branch("main"))
        self.assertNotEqual([], self.rules.check_branch("not-a-type"))
        self.assertNotEqual([], self.rules.check_deletion("feature/x"))
        self.assertNotEqual([], self.rules.check_message("bad message"))

    def test_issue_ref_helpers_and_github_url_detection(self) -> None:
        self.assertEqual([42], self.rules.issue_numbers_for_branch("feature/issue-42-login"))
        self.assertEqual([42], self.rules.issue_numbers_for_branch("feature/issue-42"))
        self.assertEqual([], self.rules.issue_numbers_for_branch("feature/issue-42abc"))
        self.assertEqual([], self.rules.issue_numbers_for_branch("feature/add-login"))
        refs = self.rules.closing_issue_refs(
            "Closes #12 and Fixes owner/repo#13. Closes #12 again. Closes https://github.com/o/r/issues/15"
        )
        self.assertEqual(["#12", "owner/repo#13", "https://github.com/o/r/issues/15"], refs)
        for url in (
            "https://github.com/ACautomata/Sagittarius.git",
            "git@github.com:ACautomata/Sagittarius.git",
            "ssh://git@github.com/owner/repo.git",
        ):
            self.assertTrue(self.rules.is_github_url(url), url)
        for url in ("https://gitlab.com/o/r.git", "file:///tmp/repo.git", "/tmp/local-repo"):
            self.assertFalse(self.rules.is_github_url(url), url)


class WorktreeAndPushRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = GitFlowRules(GitFlowConfigLoader().load())

    def codes(self, violations: list) -> list[str]:
        return [item.code for item in violations]

    def test_worktree_local_commit_exempt_but_protected_still_blocked(self) -> None:
        for name in ("worktree-agent-af64edb74108204ce", "worktree/issue-3-gitflow"):
            self.assertTrue(self.rules.is_worktree_branch(name))
            self.assertEqual([], self.rules.check_commit_branch(name))
            self.assertEqual([], self.rules.check_branch(name))
        self.assertFalse(self.rules.is_worktree_branch("main"))
        self.assertIn("GF101", self.codes(self.rules.check_commit_branch("main")))
        self.assertIn("GF101", self.codes(self.rules.check_commit_branch("develop")))

    def test_worktree_same_name_remote_push_blocked_with_mapping_command(self) -> None:
        for refspec in (
            "worktree-agent-abc123",
            "HEAD:refs/heads/worktree-agent-abc123",
            "+HEAD:refs/heads/worktree-agent-abc123",
            "worktree/foo:worktree/foo",
            "worktree/foo",
        ):
            spec = PushSpec.from_refspec(refspec)
            found = self.rules.check_push([spec], current_branch="worktree-agent-abc123")
            self.assertIn("GF501", self.codes(found), refspec)
            joined = " ".join(v.hint for v in found)
            self.assertIn("git push origin HEAD:refs/heads/feature/issue-<N>-<slug>", joined)

    def test_worktree_head_push_to_feature_issue_branch_allowed(self) -> None:
        spec = PushSpec.from_refspec("HEAD:refs/heads/feature/issue-3-gitflow-model-skill")
        self.assertEqual([], self.rules.check_push([spec], current_branch="worktree-agent-abc123"))
        spec_short = PushSpec.from_refspec("HEAD:feature/issue-3-gitflow-model-skill")
        self.assertEqual([], self.rules.check_push([spec_short], current_branch="worktree-agent-abc123"))
        bad_pr = self.rules.check_pull_request(
            "worktree-agent-abc123", "develop", "Closes #3", commits=[]
        )
        self.assertIn("GF501", self.codes(bad_pr))
        self.assertEqual([], self.rules.check_pull_request(
            "feature/issue-3-gitflow-model-skill", "develop", "Closes #3", commits=[]
        ))

    def test_push_to_protected_branch_blocked_in_all_refspec_forms(self) -> None:
        for refspec in ("main", "develop", "HEAD:main", "HEAD:refs/heads/main", "+main:main", "refs/heads/develop"):
            found = self.rules.check_push([PushSpec.from_refspec(refspec)])
            self.assertIn("GF105", self.codes(found), refspec)
        self.assertEqual([], self.rules.check_push([PushSpec.from_refspec("feature/good")]))

    def test_push_target_head_resolves_via_current_branch(self) -> None:
        found = self.rules.check_push([PushSpec.from_refspec("HEAD")], current_branch="worktree-agent-abc")
        self.assertIn("GF501", self.codes(found))
        ok = self.rules.check_push([PushSpec.from_refspec("HEAD")], current_branch="feature/good")
        self.assertEqual([], ok)

    def test_push_deletion_rules_and_tag_pushes(self) -> None:
        zero = "0" * 40
        one = "1" * 40
        for branch in ("feature/old-name", "release/0.1.0", "main"):
            spec = PushSpec.from_pre_push_line(f"delete {zero} refs/heads/{branch} {one}")
            assert spec is not None
            self.assertIn("GF301", self.codes(self.rules.check_push([spec])), branch)
        support_del = PushSpec.from_pre_push_line(f"delete {zero} refs/heads/support/1.x {one}")
        assert support_del is not None
        self.assertEqual([], self.rules.check_push([support_del]))
        colon_del = PushSpec.from_refspec(":feature/x")
        self.assertIn("GF301", self.codes(self.rules.check_push([colon_del])))
        flag_del = PushSpec.from_refspec("feature/x", is_delete=True)
        self.assertIn("GF301", self.codes(self.rules.check_push([flag_del])))
        tag_push = PushSpec.from_refspec("HEAD:refs/tags/v1.2.3")
        self.assertEqual([], self.rules.check_push([tag_push]))

    def test_pre_push_line_parser_and_tag_pushes_ignored(self) -> None:
        zero = "0" * 40
        one = "1" * 40
        spec = PushSpec.from_pre_push_line(
            f"refs/heads/feature/good {one} refs/heads/feature/good {zero}"
        )
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertFalse(spec.deletes())
        self.assertEqual(one, spec.local_sha)
        self.assertEqual("refs/heads/feature/good", spec.target_ref)
        self.assertIsNone(PushSpec.from_pre_push_line("bad line"))
        self.assertIsNone(PushSpec.from_pre_push_line(""))
        tag_pre_push = PushSpec.from_pre_push_line(
            f"refs/tags/v1 {one} refs/tags/v1 {zero}"
        )
        assert tag_pre_push is not None
        self.assertEqual([], self.rules.check_push([tag_pre_push]))

    def test_worktree_remote_target_suggestion_uses_issue_number(self) -> None:
        self.assertEqual(
            "feature/issue-42-login",
            self.rules.worktree_remote_target("worktree/issue-42-login", slug="login"),
        )
        self.assertEqual(
            "feature/issue-<N>-<slug>",
            self.rules.worktree_remote_target("worktree-agent-abc"),
        )

    def test_base_rule_evaluates_explicit_inputs(self) -> None:
        self.assertEqual("develop", self.rules.default_base_branch("feature/login"))
        self.assertEqual("main", self.rules.default_base_branch("hotfix/1.2.3"))
        self.assertIsNone(self.rules.default_base_branch("main"))
        self.assertEqual([], self.rules.check_base("feature/login", base_exists=True, has_merge_base=True, ahead_count=2))
        self.assertIn("GF106", self.codes(self.rules.check_base("feature/login", base_exists=False, has_merge_base=False, ahead_count=None)))
        self.assertIn("GF106", self.codes(self.rules.check_base("feature/login", base_exists=True, has_merge_base=False, ahead_count=None)))
        self.assertIn("GF106", self.codes(self.rules.check_base("feature/login", base_exists=True, has_merge_base=True, ahead_count=0)))
        self.assertEqual([], self.rules.check_base("main", base_exists=True, has_merge_base=True, ahead_count=0))


if __name__ == "__main__":
    unittest.main()
