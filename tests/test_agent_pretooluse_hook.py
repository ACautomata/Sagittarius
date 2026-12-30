from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.agent_pretooluse import AgentGateJsonCodec, AgentPreToolUseHook
from delegation.model import (
    AgentRoleClassifier,
    DelegationGate,
    IsolationAdmissionPolicy,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
AGENT_HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "agent_pretooluse.py"
_MISSING = object()


class AgentPreToolUseHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.hook = AgentPreToolUseHook(
            DelegationGate(AgentRoleClassifier(), IsolationAdmissionPolicy()),
            AgentGateJsonCodec(),
        )

    def run_input(
        self, tool_input: Any = _MISSING, tool_name: Any = "Agent"
    ) -> str:
        payload: dict[str, Any] = {
            "session_id": "session-agent-gate",
            "hook_event_name": "PreToolUse",
            "cwd": "/tmp/agent-gate-work",
        }
        if tool_name is not _MISSING:
            payload["tool_name"] = tool_name
        if tool_input is not _MISSING:
            payload["tool_input"] = tool_input
        return self.hook.run(json.dumps(payload))

    def assert_allowed(self, output: str) -> None:
        self.assertEqual("", output)

    def assert_denied(
        self,
        output: str,
        *,
        required: tuple[str, ...] = ("isolation=\"worktree\"",),
        forbidden: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        self.assertNotEqual("", output)
        self.assertTrue(output.endswith("\n"), output)
        data = json.loads(output)
        self.assertIsInstance(data, dict)
        self.assertEqual("deny", data.get("permissionDecision"))
        reason = data.get("permissionDecisionReason")
        self.assertIsInstance(reason, str)
        self.assertTrue(reason)
        specific = data.get("hookSpecificOutput")
        self.assertIsInstance(specific, dict)
        self.assertEqual("PreToolUse", specific.get("hookEventName"))
        self.assertEqual("deny", specific.get("permissionDecision"))
        self.assertEqual(reason, specific.get("permissionDecisionReason"))
        self.assertEqual(json.dumps(data, ensure_ascii=False) + "\n", output)
        for phrase in required:
            self.assertIn(phrase, reason)
        for token in forbidden:
            self.assertNotIn(token, output)
            self.assertNotIn(token, reason)
        return data

    def test_implementer_roles_with_exact_worktree_are_allowed(self) -> None:
        roles = (
            "implementer",
            "feature",
            "refactoring",
            "bug-fix",
            "perf",
            "perf-issue",
            "Bug-Fix",
            "perf_issue",
            "pstack:bug-fix",
        )
        for role in roles:
            with self.subTest(role=role):
                self.assert_allowed(
                    self.run_input({"subagent_type": role, "isolation": "worktree"})
                )
                self.assert_allowed(
                    self.hook.run(
                        json.dumps(
                            {
                                "agent_id": "nested-agent-42",
                                "tool_name": "Agent",
                                "tool_input": {
                                    "subagent_type": role,
                                    "isolation": "worktree",
                                    "model": "opus",
                                },
                            }
                        )
                    )
                )

    def test_implementer_roles_reject_every_non_exact_isolation_value(self) -> None:
        roles = (
            "implementer",
            "feature",
            "refactoring",
            "bug-fix",
            "perf",
            "perf-issue",
            "Bug-Fix",
            "perf_issue",
            "pstack:bug-fix",
        )
        bad_values = (
            None,
            True,
            False,
            0,
            123,
            ["worktree"],
            {"mode": "worktree"},
            "",
            "   ",
            "remote",
            "Worktree",
            "worktree ",
            " worktree",
            "worktree\n",
            "sandbox",
        )
        for role in roles:
            for value in (_MISSING, *bad_values):
                with self.subTest(role=role, isolation=value):
                    tool_input: dict[str, Any] = {"subagent_type": role}
                    if value is not _MISSING:
                        tool_input["isolation"] = value
                    self.assert_denied(
                        self.run_input(tool_input), required=("isolation=\"worktree\"",)
                    )

    def test_default_and_unknown_subagent_types_require_worktree(self) -> None:
        role_values = (_MISSING, None, 123, True, "", "   ", "general-purpose", "hillclimb", "custom-builder")
        for role in role_values:
            for value in (_MISSING, "remote", None):
                with self.subTest(subagent_type=role, isolation=value):
                    tool_input: dict[str, Any] = {}
                    if role is not _MISSING:
                        tool_input["subagent_type"] = role
                    if value is not _MISSING:
                        tool_input["isolation"] = value
                    self.assert_denied(self.run_input(tool_input))
            with self.subTest(subagent_type=role, isolation="worktree"):
                tool_input = {"isolation": "worktree"}
                if role is not _MISSING:
                    tool_input["subagent_type"] = role
                self.assert_allowed(self.run_input(tool_input))

    def test_rule_a_known_read_only_subagent_type_is_exempt(self) -> None:
        roles = (
            "Explore",
            "Plan",
            "research",
            "code-review",
            "code_review",
            "Code Review",
            "claude-code-guide",
            "claude_code_guide",
            "codeReview",
            "ClaudeCodeGuide",
        )
        for role in roles:
            for value in (_MISSING, "worktree", "remote", None, 123, "sandbox"):
                with self.subTest(role=role, isolation=value):
                    tool_input: dict[str, Any] = {"subagent_type": role}
                    if value is not _MISSING:
                        tool_input["isolation"] = value
                    self.assert_allowed(self.run_input(tool_input))

    def test_rule_a_ignores_conflicting_name_and_description_tokens(self) -> None:
        for role in ("Explore", "code-review", "Plan", "claude-code-guide", "research"):
            with self.subTest(role=role):
                self.assert_allowed(
                    self.run_input(
                        {
                            "subagent_type": role,
                            "name": "implementer-feature-bug-fix",
                            "description": "refactor perf issue merge merger",
                        }
                    )
                )

    def test_rule_b_single_read_only_signal_is_exempt(self) -> None:
        cases = (
            {"subagent_type": "general-purpose", "description": "deep research task"},
            {"name": "explore-helper"},
            {"description": "code review changes"},
            {"description": "claude-code-guide lookup"},
            {"subagent_type": "custom-reader", "name": "plan"},
        )
        for tool_input in cases:
            for value in (_MISSING, "worktree", "remote"):
                with self.subTest(tool_input=tool_input, isolation=value):
                    payload = dict(tool_input)
                    if value is not _MISSING:
                        payload["isolation"] = value
                    self.assert_allowed(self.run_input(payload))

    def test_rule_b_signal_conflicts_resolve_to_implementer(self) -> None:
        conflicts = (
            {"name": "explore", "description": "implement feature"},
            {"subagent_type": "merger", "name": "feature-merge-1"},
            {"subagent_type": "merger", "description": "research"},
            {"subagent_type": "general-purpose", "name": "explore", "description": "merge"},
        )
        for tool_input in conflicts:
            with self.subTest(tool_input=tool_input, case="missing"):
                self.assert_denied(self.run_input(tool_input))
            with self.subTest(tool_input=tool_input, case="worktree"):
                payload = dict(tool_input, isolation="worktree")
                self.assert_allowed(self.run_input(payload))

    def test_token_matching_is_exact_token_or_contiguous_phrase(self) -> None:
        non_signals = (
            "performance",
            "planner",
            "exploration",
            "code-reviewer",
            "mergerman",
            "implementing",
            "features",
        )
        for role in non_signals:
            with self.subTest(role=role):
                self.assert_denied(self.run_input({"subagent_type": role}))
        for role in ("bugFix", "perfIssue", "Bug_Fix", "PERF ISSUE"):
            with self.subTest(camel_or_phrase_role=role):
                self.assert_denied(self.run_input({"subagent_type": role}))

    def test_merger_allows_omitted_or_worktree_and_denies_remote_or_other_values(self) -> None:
        for role in ("merger", "merge", "Merger", "MERGE", "pstack:merger"):
            with self.subTest(role=role, isolation="omitted"):
                self.assert_allowed(self.run_input({"subagent_type": role}))
            with self.subTest(role=role, isolation="worktree"):
                self.assert_allowed(
                    self.run_input({"subagent_type": role, "isolation": "worktree"})
                )
            for value in ("remote", None, "", "   ", 0, 123, True, "sandbox", "Worktree"):
                with self.subTest(role=role, isolation=value):
                    required = ["isolation=\"worktree\"", "integration worktree"]
                    if value == "remote":
                        required.extend(("remote",))
                    self.assert_denied(
                        self.run_input({"subagent_type": role, "isolation": value}),
                        required=tuple(required),
                    )

    def test_merger_with_implementer_name_signal_is_implementer_conflict(self) -> None:
        self.assert_denied(self.run_input({"subagent_type": "merger", "name": "feature-merge-1"}))
        self.assert_allowed(
            self.run_input(
                {
                    "subagent_type": "merger",
                    "name": "feature-merge-1",
                    "isolation": "worktree",
                }
            )
        )

    def test_prompt_never_changes_classification_or_exemption(self) -> None:
        self.assert_allowed(
            self.run_input(
                {
                    "subagent_type": "Explore",
                    "prompt": "implement feature bug-fix refactor perf issue merger",
                }
            )
        )
        self.assert_denied(
            self.run_input(
                {
                    "subagent_type": "feature",
                    "prompt": "read-only Explore Plan research code-review",
                }
            )
        )

    def test_free_text_sentinels_are_never_echoed_in_deny_reason_or_payload(self) -> None:
        sentinels = (
            "PROMPT_SECRET_SENTINEL_7a91",
            "NAME_SENTINEL_4b22",
            "DESCRIPTION_SENTINEL_8c33",
            "ISOLATION_SENTINEL_5d44",
        )
        cases = (
            {
                "subagent_type": "feature",
                "prompt": sentinels[0],
                "name": sentinels[1],
                "description": sentinels[2],
            },
            {
                "subagent_type": "merger",
                "isolation": sentinels[3],
                "prompt": sentinels[0],
                "name": sentinels[1],
                "description": sentinels[2],
            },
            {
                "subagent_type": "merger",
                "isolation": "remote",
                "prompt": sentinels[0],
                "name": sentinels[1],
                "description": sentinels[2],
            },
        )
        for tool_input in cases:
            with self.subTest(tool_input=tool_input):
                self.assert_denied(self.run_input(tool_input), forbidden=sentinels)

    def test_non_agent_tools_fail_open(self) -> None:
        for tool_name in ("Bash", "Read", "Write", "Task", "task", "", None, 123, _MISSING):
            with self.subTest(tool_name=tool_name):
                self.assert_allowed(self.run_input({}, tool_name=tool_name))

    def test_malformed_envelopes_and_non_dict_tool_input_fail_open(self) -> None:
        raw_inputs = ("", "   ", "\n\t  ", "{broken", "[1,2]", "null", "42", '"str"', "true")
        for raw in raw_inputs:
            with self.subTest(raw=raw):
                self.assert_allowed(self.hook.run(raw))
        for tool_input in (None, ["worktree"], "worktree", 42, True, _MISSING):
            with self.subTest(tool_input=tool_input):
                self.assert_allowed(self.run_input(tool_input))
        self.assert_denied(self.run_input({}))

    def test_model_and_unrelated_fields_never_change_output(self) -> None:
        bases = (
            {"subagent_type": "feature"},
            {"subagent_type": "merger"},
            {"subagent_type": "merger", "isolation": "remote"},
            {"subagent_type": "Explore"},
        )
        for base in bases:
            with self.subTest(base=base):
                baseline = self.run_input(base)
                variants = [
                    dict(base, model="opus"),
                    dict(base, model="sonnet"),
                    dict(base, model=None),
                    dict(base, model=123),
                    dict(base, agent_id="agent-999"),
                    dict(base, cwd="/somewhere/else"),
                    dict(base, session_id="other-session"),
                    dict(base, unrelated_key="anything"),
                ]
                for variant in variants:
                    with self.subTest(variant=variant):
                        self.assertEqual(baseline, self.run_input(variant))
                outer = self.hook.run(
                    json.dumps(
                        {
                            "tool_name": "Agent",
                            "tool_input": base,
                            "model": "ignored",
                            "agent_id": "nested-1",
                            "cwd": "/other",
                            "session_id": "s2",
                            "permission_mode": "bypassPermissions",
                            "extra": {"k": "v"},
                        }
                    )
                )
                self.assertEqual(baseline, outer)

    def test_repeated_and_cross_instance_calls_are_byte_identical(self) -> None:
        hook_two = AgentPreToolUseHook(
            DelegationGate(AgentRoleClassifier(), IsolationAdmissionPolicy()),
            AgentGateJsonCodec(),
        )
        for tool_input in ({"subagent_type": "bug-fix"}, {"subagent_type": "Explore"}, {"subagent_type": "merge", "isolation": "remote"}):
            raw = json.dumps({"tool_name": "Agent", "tool_input": tool_input})
            outputs = [self.hook.run(raw) for _ in range(3)] + [hook_two.run(raw) for _ in range(2)]
            self.assertTrue(all(item == outputs[0] for item in outputs))


class AgentHookRegistrationTest(unittest.TestCase):
    def test_hooks_json_registers_agent_alongside_unchanged_bash_entry(self) -> None:
        config = json.loads(
            (PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8")
        )
        hooks = config["hooks"]
        entries = hooks["PreToolUse"]
        self.assertIsInstance(entries, list)
        self.assertGreaterEqual(len(entries), 2)
        self.assertEqual(
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "command": "python3",
                        "args": ["${CLAUDE_PLUGIN_ROOT}/hooks/pretooluse.py"],
                    }
                ],
            },
            entries[0],
        )
        agent_entries = [item for item in entries if item.get("matcher") == "Agent"]
        self.assertEqual(1, len(agent_entries))
        agent_hooks = agent_entries[0]["hooks"]
        self.assertEqual(1, len(agent_hooks))
        command_hook = agent_hooks[0]
        self.assertEqual("command", command_hook["type"])
        self.assertEqual("python3", command_hook["command"])
        args = command_hook["args"]
        self.assertIsInstance(args, list)
        self.assertEqual(1, len(args))
        self.assertTrue(args[0].startswith("${CLAUDE_PLUGIN_ROOT}/hooks/"))
        self.assertTrue(args[0].endswith(".py"))
        rel = args[0].removeprefix("${CLAUDE_PLUGIN_ROOT}/")
        self.assertTrue((PLUGIN_ROOT / rel).is_file())
        self.assertFalse(any(item.get("matcher") == "Bash|Agent" for item in entries))
        self.assertEqual("Read|Edit|Write", hooks["PostToolUse"][0]["matcher"])
        self.assertEqual(
            "startup|resume|clear|compact|fork", hooks["SessionStart"][0]["matcher"]
        )


class AgentHookSubprocessSmokeTest(unittest.TestCase):
    def run_sandboxed(self, raw_stdin: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = base / "claude-config"
            home = base / "home"
            data = base / "claude-plugin-data"
            work = base / "work"
            for directory in (cfg, home, data, work):
                directory.mkdir(parents=True, exist_ok=True)
            settings_path = cfg / "settings.json"
            settings_bytes = json.dumps(
                {
                    "env": {"SENTINEL": "agent-hook-smoke"},
                    "autoMode": {
                        "hard_deny": ["Worktree Isolation: sentinel rule"],
                        "soft_deny": ["$defaults"],
                    },
                },
                indent=2,
            ).encode("utf-8")
            settings_path.write_bytes(settings_bytes)
            settings_sha = hashlib.sha256(settings_bytes).hexdigest()

            env = dict(os.environ)
            env["CLAUDE_CONFIG_DIR"] = str(cfg)
            env["HOME"] = str(home)
            env["CLAUDE_PLUGIN_DATA"] = str(data)
            env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_ROOT)

            proc = subprocess.run(
                [sys.executable, str(AGENT_HOOK_ENTRY)],
                input=raw_stdin,
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual("", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertEqual(settings_bytes, settings_path.read_bytes())
            self.assertEqual(settings_sha, hashlib.sha256(settings_path.read_bytes()).hexdigest())
            self.assertEqual([], list(data.iterdir()))
            self.assertEqual([], list(work.rglob("*")))
            self.assertFalse((work / ".claude").exists())
            self.assertEqual([settings_path.name], sorted(p.name for p in cfg.iterdir()))
            return proc

    def assert_smoke_denied(self, stdout: str, forbidden: str = "") -> dict[str, Any]:
        data = json.loads(stdout)
        reason = data["permissionDecisionReason"]
        self.assertEqual("deny", data["permissionDecision"])
        self.assertIsInstance(reason, str)
        self.assertTrue(reason)
        self.assertEqual("deny", data["hookSpecificOutput"]["permissionDecision"])
        self.assertEqual(
            "PreToolUse", data["hookSpecificOutput"]["hookEventName"]
        )
        self.assertEqual(
            reason, data["hookSpecificOutput"]["permissionDecisionReason"]
        )
        if forbidden:
            self.assertNotIn(forbidden, stdout)
        return data

    def test_smoke_implementer_with_worktree_model_and_prompt_allowed(self) -> None:
        payload = {
            "tool_name": "Agent",
            "model": "opus",
            "prompt": "implement feature with bug-fix and refactor",
            "tool_input": {
                "subagent_type": "feature",
                "isolation": "worktree",
                "model": "opus",
                "prompt": "implement feature bug-fix refactor",
            },
        }
        proc = self.run_sandboxed(json.dumps(payload))
        self.assertEqual("", proc.stdout)

    def test_smoke_implementer_missing_isolation_denies_without_prompt_leak(self) -> None:
        sentinel = "SMOKE_PROMPT_SECRET_SENTINEL_12345"
        payload = {
            "tool_name": "Agent",
            "tool_input": {
                "subagent_type": "bug-fix",
                "prompt": f"implement safely {sentinel}",
            },
        }
        proc = self.run_sandboxed(json.dumps(payload))
        data = self.assert_smoke_denied(proc.stdout, forbidden=sentinel)
        self.assertIn('isolation="worktree"', data["permissionDecisionReason"])

    def test_smoke_read_only_explore_without_isolation_allowed(self) -> None:
        payload = {
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "Explore", "prompt": "implement code"},
        }
        proc = self.run_sandboxed(json.dumps(payload))
        self.assertEqual("", proc.stdout)

    def test_smoke_merger_with_remote_isolation_denied(self) -> None:
        payload = {
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "merger", "isolation": "remote"},
        }
        proc = self.run_sandboxed(json.dumps(payload))
        data = self.assert_smoke_denied(proc.stdout)
        self.assertIn("integration worktree", data["permissionDecisionReason"])
        self.assertIn("remote", data["permissionDecisionReason"])

    def test_smoke_none_tool_input_fails_open(self) -> None:
        payload = {"tool_name": "Agent", "tool_input": None}
        proc = self.run_sandboxed(json.dumps(payload))
        self.assertEqual("", proc.stdout)

    def test_smoke_broken_json_fails_open(self) -> None:
        proc = self.run_sandboxed("{broken")
        self.assertEqual("", proc.stdout)


if __name__ == "__main__":
    unittest.main()
