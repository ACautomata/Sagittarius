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

from adapters.agent_definitions import AgentFrontmatterReader, LocalAgentDefinitionResolver
from adapters.agent_pretooluse import AgentGateJsonCodec, AgentPreToolUseHook
from delegation.model import AgentDefinition, IsolationAdmissionPolicy

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
AGENT_HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "agent_pretooluse.py"
_MISSING = object()


class StubDefinitionResolver:
    """In-memory fake resolver keyed by subagent_type; records lookups."""

    def __init__(self, definitions: dict[str, AgentDefinition | None] | None = None) -> None:
        self.definitions = dict(definitions or {})
        self.lookups: list[tuple[Any, Any]] = []

    def resolve(self, subagent_type: Any, cwd: Any) -> AgentDefinition | None:
        self.lookups.append((subagent_type, cwd))
        if not isinstance(subagent_type, str):
            return None
        return self.definitions.get(subagent_type)


class RaisingDefinitionResolver:
    """Fake resolver raising an internal failure to verify fail-safe convergence."""

    def resolve(self, subagent_type: Any, cwd: Any) -> Any:
        raise RuntimeError("disk failure")


class ExplodingDefinitionResolver:
    """Fake resolver that fails if queried for protocol fail-open inputs."""

    def resolve(self, subagent_type: Any, cwd: Any) -> Any:
        raise AssertionError("resolver must not run for protocol fail-open")


class AgentPreToolUseHookTest(unittest.TestCase):
    def make_hook(
        self, definitions: dict[str, AgentDefinition | None] | None = None
    ) -> AgentPreToolUseHook:
        return AgentPreToolUseHook(
            IsolationAdmissionPolicy(),
            StubDefinitionResolver(definitions),
            AgentGateJsonCodec(),
        )

    def setUp(self) -> None:
        self.hook = self.make_hook()

    def run_input(
        self, tool_input: Any = _MISSING, tool_name: Any = "Agent", cwd: Any = "/tmp/agent-gate-work"
    ) -> str:
        payload: dict[str, Any] = {
            "session_id": "session-agent-gate",
            "hook_event_name": "PreToolUse",
            "cwd": cwd,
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
        required: tuple[str, ...] = ('isolation="worktree"',),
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

    def test_unknown_and_unproven_read_only_agents_require_exact_worktree(self) -> None:
        definitions = {
            "general-purpose": None,
            "Explore": None,
            "Plan": None,
            "inherit-all": AgentDefinition(),
            "reader-with-bash": AgentDefinition(tools=("Read", "Bash")),
            "wildcard-tools": AgentDefinition(tools=("*",)),
            "unknown-mcp": AgentDefinition(tools=("Read", "mcp__github__create_issue")),
            "skill-and-agent": AgentDefinition(tools=("Read", "Skill", "Agent")),
            "write-and-edit": AgentDefinition(tools=("Write", "Edit", "MultiEdit", "NotebookEdit")),
        }
        hook = self.make_hook(definitions)
        bad_values = (
            None, True, False, 0, 123, ["worktree"], {"mode": "worktree"},
            "", "   ", "remote", "Worktree", "worktree ", " worktree", "worktree\n", "sandbox",
        )
        subagent_types = [
            _MISSING, None, 123, True, "", "   ", "general-purpose", "Explore", "Plan",
            "custom-unregistered-agent", "implementer", "merger", *definitions.keys(),
        ]
        for subagent_type in subagent_types:
            for value in (_MISSING, *bad_values):
                with self.subTest(subagent_type=subagent_type, isolation=value):
                    tool_input: dict[str, Any] = {}
                    if subagent_type is not _MISSING:
                        tool_input["subagent_type"] = subagent_type
                    if value is not _MISSING:
                        tool_input["isolation"] = value
                    self.assert_denied(hook.run(json.dumps({"tool_name": "Agent", "tool_input": tool_input})))
            with self.subTest(subagent_type=subagent_type, isolation="worktree"):
                tool_input = {"isolation": "worktree"}
                if subagent_type is not _MISSING:
                    tool_input["subagent_type"] = subagent_type
                self.assert_allowed(
                    hook.run(json.dumps({"tool_name": "Agent", "tool_input": tool_input}))
                )

    def test_proven_read_only_tools_exempt_isolation_regardless_of_name(self) -> None:
        read_only_tools = (
            "Read", "Glob", "Grep", "LS", "WebSearch", "WebFetch", "TodoWrite",
            "AskUserQuestion", "ToolSearch", "ListAgents", "ListMcpResourcesTool",
            "ReadMcpResourceDirTool", "ReadMcpResourceTool",
        )
        for tool in read_only_tools:
            with self.subTest(tool=tool):
                hook = self.make_hook({"any-name-at-all": AgentDefinition(tools=(tool,))})
                for value in (_MISSING, "worktree", "remote", None, 123, "sandbox"):
                    tool_input: dict[str, Any] = {
                        "subagent_type": "any-name-at-all",
                        "name": "implementer-feature-merger",
                    }
                    if value is not _MISSING:
                        tool_input["isolation"] = value
                    self.assert_allowed(
                        hook.run(json.dumps({"tool_name": "Agent", "tool_input": tool_input}))
                    )

    def test_explicit_empty_tools_and_disallowed_write_removal_are_read_only(self) -> None:
        cases = {
            "empty-list": AgentDefinition(tools=()),
            "empty-string": AgentDefinition(tools=()),
            "filtered-writes": AgentDefinition(
                tools=("Read", "Grep", "Write", "Edit"), disallowed_tools=("Write", "Edit")
            ),
            "filtered-bash-specifier": AgentDefinition(
                tools=("Read", "Bash"), disallowed_tools=("Bash(git push:*)",)
            ),
        }
        hook = self.make_hook(cases)
        for key in cases:
            with self.subTest(key=key):
                self.assert_allowed(hook.run(json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": key}})))
                self.assert_allowed(
                    hook.run(
                        json.dumps(
                            {"tool_name": "Agent", "tool_input": {"subagent_type": key, "isolation": "remote"}}
                        )
                    )
                )

    def test_inherit_all_stays_write_capable_even_when_writes_disallowed(self) -> None:
        hook = self.make_hook(
            {
                "inherit-no-write": AgentDefinition(tools=None, disallowed_tools=("Write", "Edit", "Bash")),
                "wildcard-no-write": AgentDefinition(tools=("*",), disallowed_tools=("Write", "Edit", "Bash")),
                "leftover-mcp": AgentDefinition(
                    tools=("Read", "mcp__github__*"), disallowed_tools=("Write",)
                ),
            }
        )
        for key in ("inherit-no-write", "wildcard-no-write", "leftover-mcp"):
            with self.subTest(key=key):
                self.assert_denied(
                    hook.run(json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": key}}))
                )
                self.assert_allowed(
                    hook.run(
                        json.dumps(
                            {
                                "tool_name": "Agent",
                                "tool_input": {"subagent_type": key, "isolation": "worktree"},
                            }
                        )
                    )
                )


    def test_protocol_fail_open_never_queries_definition_resolver(self) -> None:
        hook = AgentPreToolUseHook(
            IsolationAdmissionPolicy(),
            ExplodingDefinitionResolver(),
            AgentGateJsonCodec(),
        )
        for tool_name in ("Bash", "Read", "Write", "Task", "task", "", None, 123, _MISSING):
            with self.subTest(tool_name=tool_name):
                self.assert_allowed(self.run_with(hook, {}, tool_name=tool_name))
        for raw in ("", "   ", "\n\t  ", "{broken", "[1,2]", "null", "42", '"str"', "true"):
            with self.subTest(raw=raw):
                self.assert_allowed(hook.run(raw))
        for tool_input in (None, ["worktree"], "worktree", 42, True, _MISSING):
            with self.subTest(tool_input=tool_input):
                self.assert_allowed(self.run_with(hook, tool_input))

    def run_with(
        self, hook: AgentPreToolUseHook, tool_input: Any = _MISSING, tool_name: Any = "Agent"
    ) -> str:
        payload: dict[str, Any] = {"hook_event_name": "PreToolUse"}
        if tool_name is not _MISSING:
            payload["tool_name"] = tool_name
        if tool_input is not _MISSING:
            payload["tool_input"] = tool_input
        return hook.run(json.dumps(payload))

    def test_sentinels_and_identity_text_never_leak_or_change_decision(self) -> None:
        definitions = {
            "reader": AgentDefinition(tools=("Read", "Grep")),
            "writer": AgentDefinition(tools=("Read", "Bash")),
        }
        self.hook = self.make_hook(definitions)
        sentinels = (
            "PROMPT_SECRET_SENTINEL_7a91",
            "NAME_SENTINEL_4b22",
            "DESCRIPTION_SENTINEL_8c33",
            "ISOLATION_SENTINEL_5d44",
            "SUBAGENT_SENTINEL_9z77",
        )
        writer_output = self.assert_denied(
            self.run_input(
                {
                    "subagent_type": sentinels[4],
                    "isolation": sentinels[3],
                    "prompt": sentinels[0],
                    "name": sentinels[1],
                    "description": sentinels[2],
                }
            ),
            forbidden=sentinels,
        )
        self.assertIn('isolation="worktree"', writer_output["permissionDecisionReason"])
        plain = self.run_input({"subagent_type": "writer"})
        noisy = self.run_input(
            {
                "subagent_type": "writer",
                "isolation": "worktree" + sentinels[3],
                "prompt": "read only research explore plan",
                "name": "explore",
                "description": "code review",
                "model": "opus",
            }
        )
        self.assertEqual(plain, noisy)
        for value in ("worktree", None, "remote"):
            payload: dict[str, Any] = {
                "subagent_type": "reader",
                "prompt": "implement Write Bash Edit",
                "name": "merger",
                "description": "write code",
                "model": "sonnet",
            }
            if value is not None:
                payload["isolation"] = value
            self.assert_allowed(self.run_input(payload))

    def test_model_and_outer_fields_never_change_output(self) -> None:
        self.hook = self.make_hook({"w": AgentDefinition(tools=("Bash",))})
        base = {"subagent_type": "w"}
        baseline = self.run_input(base)
        for variant in (
            dict(base, model="opus"),
            dict(base, model=None),
            dict(base, name="Explore"),
            dict(base, description="read-only"),
        ):
            self.assertEqual(baseline, self.run_input(variant))

    def test_repeated_and_cross_instance_calls_are_byte_identical(self) -> None:
        hook_two = self.make_hook({"writer": AgentDefinition(tools=("Bash",))})
        for tool_input in (
            {"subagent_type": "writer"},
            {"subagent_type": "unknown"},
            {"subagent_type": "reader"},
        ):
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


class AgentFrontmatterReaderParseListTest(unittest.TestCase):
    def test_parse_list_returns_named_entries_cursor_and_explicit(self) -> None:
        reader = AgentFrontmatterReader()
        lines = ["tools:", "  - Read", "  # comment", "  - Grep", "next: value"]
        result = reader.parse_list("", lines, 1, 5)
        self.assertEqual(("Read", "Grep"), result.entries)
        self.assertEqual(4, result.cursor)
        self.assertTrue(result.explicit)

        bare_block = reader.parse_list("", ["tools:", "next: value"], 1, 2)
        self.assertEqual((), bare_block.entries)
        self.assertEqual(1, bare_block.cursor)
        self.assertFalse(bare_block.explicit)

        inline_empty = reader.parse_list("[]", ["tools: []"], 0, 1)
        self.assertEqual((), inline_empty.entries)
        self.assertEqual(0, inline_empty.cursor)
        self.assertTrue(inline_empty.explicit)

        quoted_empty = reader.parse_list('""', ['tools: ""'], 0, 1)
        self.assertEqual((), quoted_empty.entries)
        self.assertEqual(0, quoted_empty.cursor)
        self.assertTrue(quoted_empty.explicit)


class LocalDefinitionResolverRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.project = self.base / "project"
        self.cfg = self.base / "claude-config"
        (self.project / ".claude").mkdir(parents=True)
        self.cfg.mkdir(parents=True)
        self.hook = AgentPreToolUseHook(
            IsolationAdmissionPolicy(),
            LocalAgentDefinitionResolver(config_dir=self.cfg),
            AgentGateJsonCodec(),
        )

    def write_agent(self, root: Path, rel: str, frontmatter: str) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{frontmatter}\n---\n\n# Agent body\nDo things.\n", encoding="utf-8")
        return path

    def run_agent(self, tool_input: dict[str, Any], cwd: Any = _MISSING) -> str:
        payload: dict[str, Any] = {"tool_name": "Agent", "tool_input": tool_input}
        if cwd is _MISSING:
            payload["cwd"] = str(self.project)
        elif cwd is not None:
            payload["cwd"] = cwd
        return self.hook.run(json.dumps(payload))

    def assert_denied(self, output: str, forbidden: tuple[str, ...] = ()) -> None:
        self.assertNotEqual("", output)
        data = json.loads(output)
        self.assertEqual("deny", data["permissionDecision"])
        reason = data["permissionDecisionReason"]
        self.assertEqual(reason, data["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn('isolation="worktree"', reason)
        for token in forbidden:
            self.assertNotIn(token, output)

    def test_project_comma_and_block_list_tools_grant_read_only(self) -> None:
        self.write_agent(
            self.project / ".claude" / "agents",
            "reader.md",
            "name: custom-reader\ntools: Read, Grep, Glob",
        )
        self.write_agent(
            self.project / ".claude" / "agents",
            "block.md",
            'name: block-reader\ntools:\n  - "Read"\n  - \'WebFetch\'\n  - Grep',
        )
        for key in ("custom-reader", "block-reader"):
            with self.subTest(key=key):
                self.assertEqual("", self.run_agent({"subagent_type": key}))
                self.assertEqual("", self.run_agent({"subagent_type": key, "isolation": "remote"}))

    def test_file_lookup_priority_project_overrides_user_for_same_name(self) -> None:
        self.write_agent(
            self.cfg / "agents", "reader.md", "name: shared\ntools: Read, Grep"
        )
        self.assertEqual("", self.run_agent({"subagent_type": "shared"}))

        self.write_agent(
            self.project / ".claude" / "agents", "writer.md", "name: shared\ntools: [Read, Bash]"
        )
        self.assert_denied(self.run_agent({"subagent_type": "shared"}))

        self.write_agent(
            self.project / ".claude" / "agents", "reader-override.md",
            "name: user-writer\ntools: []",
        )
        self.write_agent(
            self.cfg / "agents", "uw.md", "name: user-writer\ntools: Read, Write"
        )
        self.assertEqual("", self.run_agent({"subagent_type": "user-writer"}))

    def test_filename_stem_fallback_and_subdirectory_discovery(self) -> None:
        self.write_agent(
            self.project / ".claude" / "agents",
            "team/stem-reader.md",
            "description: no name field here\ntools: [Read, Grep]",
        )
        self.assertEqual("", self.run_agent({"subagent_type": "stem-reader"}))

    def test_tools_omitted_wildcard_and_bash_make_file_agents_write_capable(self) -> None:
        self.write_agent(self.cfg / "agents", "inherit.md", "name: inherit-agent")
        self.write_agent(self.cfg / "agents", "star.md", 'name: star-agent\ntools: "*"')
        self.write_agent(
            self.cfg / "agents", "bash.md", "name: bash-agent\ntools: [Read, Bash]"
        )
        for key in ("inherit-agent", "star-agent", "bash-agent"):
            with self.subTest(key=key):
                self.assert_denied(self.run_agent({"subagent_type": key}))
                self.assertEqual("", self.run_agent({"subagent_type": key, "isolation": "worktree"}))

    def test_disallowed_tools_from_frontmatter_filter_explicit_tools(self) -> None:
        self.write_agent(
            self.cfg / "agents",
            "no-bash.md",
            "name: no-bash\ntools: [Read, Bash]\ndisallowedTools:\n  - Bash(git *)\n  - Write",
        )
        self.assertEqual("", self.run_agent({"subagent_type": "no-bash"}))

        self.write_agent(
            self.cfg / "agents",
            "no-write.md",
            "name: no-write\ntools: Read, Write\ndisallowedTools: [Write]",
        )
        self.assertEqual("", self.run_agent({"subagent_type": "no-write"}))

        self.write_agent(
            self.cfg / "agents",
            "inherit-disallowed.md",
            "name: inherit-disallowed\ndisallowedTools: [Write, Edit, Bash]",
        )
        self.assert_denied(self.run_agent({"subagent_type": "inherit-disallowed"}))

    def test_bash_specifier_kept_in_tools_is_write_but_disallowed_removes_whole_bash(self) -> None:
        self.write_agent(
            self.cfg / "agents",
            "scoped-bash.md",
            'name: scoped-bash\ntools: [Read, "Bash(git status:*)"]',
        )
        self.assert_denied(self.run_agent({"subagent_type": "scoped-bash"}))
        self.assertEqual(
            "", self.run_agent({"subagent_type": "scoped-bash", "isolation": "worktree"})
        )

        self.write_agent(
            self.cfg / "agents",
            "scoped-disallowed-bash.md",
            'name: scoped-disallowed-bash\ntools: [Read, "Bash(ls:*)"]\n'
            'disallowedTools: ["Bash(git push *)"]',
        )
        self.assertEqual("", self.run_agent({"subagent_type": "scoped-disallowed-bash"}))

    def test_explore_name_with_no_override_is_write_capable_but_override_follows_tools(self) -> None:
        self.assert_denied(self.run_agent({"subagent_type": "Explore"}))
        self.assert_denied(self.run_agent({"subagent_type": "Plan"}))

        self.write_agent(
            self.cfg / "agents", "my-explore.md", "name: Explore\ntools: [Read, Grep]"
        )
        self.assertEqual("", self.run_agent({"subagent_type": "Explore"}))
        self.assert_denied(self.run_agent({"subagent_type": "Plan"}))

    def write_installed_plugins(self, records: list[tuple[str, str]]) -> None:
        plugins: dict[str, list[dict[str, Any]]] = {}
        for key, install_path in records:
            plugins.setdefault(key, []).append({"scope": "user", "installPath": install_path})
        manifest = self.cfg / "plugins" / "installed_plugins.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"version": 2, "plugins": plugins}), encoding="utf-8")

    def test_plugin_namespace_requires_installed_version_and_exact_namespace(self) -> None:
        cache_root = self.cfg / "plugins" / "cache" / "mkt"
        old_dir = cache_root / "alpha-plugin" / "0.9.0" / "agents"
        cur_dir = cache_root / "alpha-plugin" / "1.0.0" / "agents"
        self.write_agent(old_dir, "reviewer.md", "name: reviewer\ntools: [Read, Grep]")
        self.write_agent(cur_dir, "reviewer.md", "name: reviewer\ntools: [Read, Bash]")

        self.assert_denied(self.run_agent({"subagent_type": "alpha-plugin:reviewer"}))

        self.write_installed_plugins(
            [("alpha-plugin@mkt", str(cache_root / "alpha-plugin" / "1.0.0"))]
        )
        self.assert_denied(self.run_agent({"subagent_type": "alpha-plugin:reviewer"}))

        self.write_agent(cur_dir, "reviewer.md", "name: reviewer\ntools: [Read, Grep]")
        self.assertEqual("", self.run_agent({"subagent_type": "alpha-plugin:reviewer"}))

        self.assert_denied(self.run_agent({"subagent_type": "alpha-plugin-extra:reviewer"}))
        self.assert_denied(self.run_agent({"subagent_type": "reviewer"}))

    def test_plugin_conflicting_installed_records_converge_to_write_capable(self) -> None:
        cache_root = self.cfg / "plugins" / "cache" / "mkt"
        v1 = cache_root / "alpha-plugin" / "1.0.0"
        v2 = cache_root / "alpha-plugin" / "1.1.0"
        self.write_agent(v1 / "agents", "reviewer.md", "name: reviewer\ntools: [Read]")
        self.write_agent(v2 / "agents", "reviewer.md", "name: reviewer\ntools: [Read, Write]")
        self.write_installed_plugins(
            [("alpha-plugin@mkt", str(v1)), ("alpha-plugin@mkt", str(v2))]
        )
        self.assert_denied(self.run_agent({"subagent_type": "alpha-plugin:reviewer"}))
        self.assertEqual(
            "", self.run_agent({"subagent_type": "alpha-plugin:reviewer", "isolation": "worktree"})
        )

    def test_missing_or_non_string_cwd_still_checks_user_agents_without_error(self) -> None:
        self.write_agent(self.cfg / "agents", "u.md", "name: user-reader\ntools: [Read]")
        self.assertEqual("", self.run_agent({"subagent_type": "user-reader"}, cwd=None))
        self.assertEqual("", self.run_agent({"subagent_type": "user-reader"}, cwd=123))
        self.assert_denied(self.run_agent({"subagent_type": "unknown-missing"}, cwd=None))

    def test_corrupt_or_unrelated_markdown_never_crashes_and_unknown_stays_denied(self) -> None:
        agents = self.cfg / "agents"
        agents.mkdir(parents=True)
        (agents / "broken.md").write_bytes(b"\xff\xfe\x00not utf8 or frontmatter")
        self.write_agent(agents, "noname.md", "tools: [Read]\ntools_bad: 12")
        self.assert_denied(self.run_agent({"subagent_type": "broken"}))
        self.assertEqual("", self.run_agent({"subagent_type": "noname"}))


    def test_frontmatter_explicit_empty_string_tools_vs_bare_null_tools(self) -> None:
        self.write_agent(self.cfg / "agents", "es.md", 'name: empty-str\ntools: ""')
        self.write_agent(self.cfg / "agents", "bn.md", "name: bare-null\ntools:")
        self.assertEqual("", self.run_agent({"subagent_type": "empty-str"}))
        self.assert_denied(self.run_agent({"subagent_type": "bare-null"}))


    def test_memory_frontmatter_grants_write_edit_unless_both_disallowed(self) -> None:
        for mem in ("user", "project", "local"):
            self.write_agent(
                self.cfg / "agents", f"m-{mem}.md",
                f"name: mem-{mem}\nmemory: {mem}\ntools: [Read, Grep]",
            )
            self.assert_denied(self.run_agent({"subagent_type": f"mem-{mem}"}))

        self.write_agent(
            self.cfg / "agents", "full.md",
            "name: mem-full\nmemory: project\ntools: [Read]\ndisallowedTools: [Write, Edit]",
        )
        self.assertEqual("", self.run_agent({"subagent_type": "mem-full"}))

        self.write_agent(
            self.cfg / "agents", "partial.md",
            "name: mem-partial\nmemory: project\ntools: [Read]\ndisallowedTools: [Write]",
        )
        self.assert_denied(self.run_agent({"subagent_type": "mem-partial"}))

    def test_project_agents_walk_up_to_repo_root_nearest_wins_and_boundary(self) -> None:
        repo = self.base / "repo"
        (repo / ".git").mkdir(parents=True)
        deep_cwd = repo / "src" / "deep"
        deep_cwd.mkdir(parents=True)
        self.write_agent(self.base / ".claude" / "agents", "outside.md", "name: outside-reader\ntools: [Read]")
        self.assert_denied(self.run_agent({"subagent_type": "outside-reader"}, cwd=str(deep_cwd)))

        self.write_agent(repo / ".claude" / "agents", "reader.md", "name: reader\ntools: [Read]")
        self.assertEqual("", self.run_agent({"subagent_type": "reader"}, cwd=str(deep_cwd)))

        self.write_agent(repo / "src" / ".claude" / "agents", "nearer.md", "name: reader\ntools: [Read, Bash]")
        self.assert_denied(self.run_agent({"subagent_type": "reader"}, cwd=str(deep_cwd)))

    def test_same_directory_conflicting_name_definitions_are_write_capable(self) -> None:
        self.write_agent(self.cfg / "agents", "a.md", "name: dup\ntools: [Read]")
        self.write_agent(self.cfg / "agents", "b.md", "name: dup\ntools: [Read, Bash]")
        self.assert_denied(self.run_agent({"subagent_type": "dup"}))
        self.assertEqual("", self.run_agent({"subagent_type": "dup", "isolation": "worktree"}))

    def test_resolver_exception_converges_to_write_capable_deny_not_allow(self) -> None:
        hook = AgentPreToolUseHook(
            IsolationAdmissionPolicy(), RaisingDefinitionResolver(), AgentGateJsonCodec()
        )
        self.assert_denied(hook.run(json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": "whatever"}})))
        self.assertEqual(
            "",
            hook.run(json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": "whatever", "isolation": "worktree"}})),
        )

    def test_managed_agents_directory_overrides_project_and_user(self) -> None:
        managed = self.base / "managed-agents"
        self.write_agent(managed, "m.md", "name: managed-reader\ntools: [Read]")
        self.write_agent(self.cfg / "agents", "m.md", "name: managed-reader\ntools: [Write]")
        hook = AgentPreToolUseHook(
            IsolationAdmissionPolicy(),
            LocalAgentDefinitionResolver(config_dir=self.cfg, managed_agents_dir=managed),
            AgentGateJsonCodec(),
        )
        self.assertEqual(
            "",
            hook.run(json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": "managed-reader"}})),
        )


class AgentHookSubprocessSmokeTest(unittest.TestCase):
    def run_sandboxed(
        self,
        raw_stdin: str,
        cfg_files: dict[str, str] | None = None,
        project_files: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = base / "claude-config"
            home = base / "home"
            data = base / "claude-plugin-data"
            work = base / "work"
            project = base / "project"
            for directory in (cfg, home, data, work, project):
                directory.mkdir(parents=True, exist_ok=True)
            settings_path = cfg / "settings.json"
            settings_bytes = json.dumps(
                {
                    "env": {"SENTINEL": "agent-hook-smoke"},
                    "autoMode": {
                        "hard_deny": ["File Write Roots: sentinel rule"],
                        "soft_deny": ["$defaults"],
                    },
                },
                indent=2,
            ).encode("utf-8")
            settings_path.write_bytes(settings_bytes)
            settings_sha = hashlib.sha256(settings_bytes).hexdigest()

            expected_cfg_files = {"settings.json"}
            for rel, content in (cfg_files or {}).items():
                target = cfg / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                expected_cfg_files.add(rel)
            expected_project_files = set()
            for rel, content in (project_files or {}).items():
                target = project / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                expected_project_files.add(rel)

            raw_stdin = raw_stdin.replace("__PROJECT__", str(project))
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
            actual_cfg_files = {
                p.relative_to(cfg).as_posix() for p in cfg.rglob("*") if p.is_file()
            }
            self.assertEqual(expected_cfg_files, actual_cfg_files)
            actual_project_files = {
                p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file()
            }
            self.assertEqual(expected_project_files, actual_project_files)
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
        self.assertIn('isolation="worktree"', reason)
        if forbidden:
            self.assertNotIn(forbidden, stdout)
        return data

    def test_smoke_unknown_custom_agent_without_isolation_denied(self) -> None:
        sentinel = "SMOKE_PROMPT_SECRET_SENTINEL_12345"
        payload = {
            "tool_name": "Agent",
            "tool_input": {
                "subagent_type": "nonexistent-custom-agent",
                "prompt": f"implement safely {sentinel}",
            },
        }
        proc = self.run_sandboxed(json.dumps(payload))
        self.assert_smoke_denied(proc.stdout, forbidden=sentinel)

    def test_smoke_file_read_only_definition_allows_omitted_isolation(self) -> None:
        payload = {
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "custom-reader", "prompt": "implement code"},
        }
        proc = self.run_sandboxed(
            json.dumps(payload),
            cfg_files={"agents/custom-reader.md": "---\nname: custom-reader\ntools: [Read, Grep]\n---\nbody"},
        )
        self.assertEqual("", proc.stdout)

    def test_smoke_project_write_agent_with_worktree_allowed_and_remote_denied(self) -> None:
        payload = {
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "writer", "isolation": "remote"},
            "cwd": "__PROJECT__",
        }
        denied = self.run_sandboxed(
            json.dumps(payload),
            project_files={
                ".claude/agents/writer.md": "---\nname: writer\ntools: [Read, Bash]\n---\nbody"
            },
        )
        self.assert_smoke_denied(denied.stdout)
        payload["tool_input"]["isolation"] = "worktree"
        allowed = self.run_sandboxed(
            json.dumps(payload),
            project_files={
                ".claude/agents/writer.md": "---\nname: writer\ntools: [Read, Bash]\n---\nbody"
            },
        )
        self.assertEqual("", allowed.stdout)

    def test_smoke_protocol_fail_open_cases_exit_zero(self) -> None:
        for payload in (
            {"tool_name": "Bash", "tool_input": {}},
            {"tool_name": "Agent", "tool_input": None},
        ):
            proc = self.run_sandboxed(json.dumps(payload))
            self.assertEqual("", proc.stdout)
        proc = self.run_sandboxed("{broken")
        self.assertEqual("", proc.stdout)


if __name__ == "__main__":
    unittest.main()
