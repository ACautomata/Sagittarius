"""Read-only local Agent definition resolution and minimal YAML frontmatter parsing."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from delegation.model import AgentDefinition

DEFAULT_MANAGED_AGENTS_DIR = (
    Path("/Library/Application Support/ClaudeCode/.claude/agents")
    if sys.platform == "darwin"
    else Path("/etc/claude-code/.claude/agents")
)


@dataclass(frozen=True)
class ParsedFrontmatterList:
    """Parsed frontmatter list entries, next-line cursor, and explicit grant flag."""

    entries: tuple[str, ...]
    cursor: int
    explicit: bool


class AgentFrontmatterReader:
    """Extracts name, tools, disallowedTools, and memory grants from frontmatter."""

    def parse(self, text: str) -> tuple[str | None, AgentDefinition] | None:
        lines = text.lstrip("\ufeff").replace("\r\n", "\n").split("\n")
        if not lines or lines[0].strip() != "---":
            return None
        end = None
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                end = index
                break
        if end is None:
            return None

        name: str | None = None
        tools: tuple[str, ...] | None = None
        disallowed: tuple[str, ...] = ()
        extra: tuple[str, ...] = ()
        index = 1
        while index < end:
            line = lines[index]
            stripped = line.strip()
            index += 1
            if (
                not stripped
                or stripped.startswith("#")
                or line.startswith((" ", "\t"))
                or ":" not in line
            ):
                continue
            key, raw_value = line.split(":", 1)
            key = key.strip()
            value = raw_value.strip()
            if key == "name":
                parsed_name = self.parse_scalar(value)
                name = parsed_name if parsed_name else None
            elif key == "memory":
                memory = self.parse_scalar(value)
                if memory in ("user", "project", "local"):
                    extra = ("Write", "Edit")
            elif key in ("tools", "disallowedTools"):
                parsed = self.parse_list(value, lines, index, end)
                index = parsed.cursor
                if key == "tools":
                    tools = parsed.entries if parsed.explicit else None
                else:
                    disallowed = parsed.entries if parsed.explicit else ()
        return name, AgentDefinition(
            tools=tools, disallowed_tools=disallowed, extra_tools=extra
        )

    def parse_scalar(self, value: str) -> str:
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            return value[1:-1]
        if " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        return value

    def parse_list(
        self, value: str, lines: list[str], index: int, end: int
    ) -> ParsedFrontmatterList:
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            items = (
                [self.parse_scalar(part) for part in self.split_commas(inner)]
                if inner
                else []
            )
            return ParsedFrontmatterList(
                entries=tuple(item for item in items if item), cursor=index, explicit=True
            )
        if value == "":
            items: list[str] = []
            cursor = index
            while cursor < end:
                sub = lines[cursor].strip()
                if sub.startswith("- ") or sub == "-":
                    item = self.parse_scalar(sub[1:].strip())
                    if item:
                        items.append(item)
                    cursor += 1
                elif not sub or sub.startswith("#"):
                    cursor += 1
                else:
                    break
            return ParsedFrontmatterList(
                entries=tuple(items), cursor=cursor, explicit=bool(items)
            )
        if self.is_quoted_empty(value):
            return ParsedFrontmatterList(entries=(), cursor=index, explicit=True)
        parts = self.split_commas(value)
        items = [self.parse_scalar(part) for part in parts]
        return ParsedFrontmatterList(
            entries=tuple(item for item in items if item), cursor=index, explicit=True
        )

    def is_quoted_empty(self, value: str) -> bool:
        return value in ('""', "''")

    def split_commas(self, raw: str) -> list[str]:
        items: list[str] = []
        buf: list[str] = []
        quote: str | None = None
        for ch in raw:
            if quote is not None:
                buf.append(ch)
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch == ",":
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        items.append("".join(buf).strip())
        return items


class LocalAgentDefinitionResolver:
    """Resolves Agent definitions from managed, project, user, and installed plugin files."""

    def __init__(
        self,
        config_dir: Path | None = None,
        managed_agents_dir: Path | None = None,
    ) -> None:
        if config_dir is None:
            raw_config = os.environ.get("CLAUDE_CONFIG_DIR")
            config_dir = (
                Path(raw_config) if raw_config else Path.home() / ".claude"
            )
        self.config_dir = config_dir
        self.managed_agents_dir = managed_agents_dir
        self.reader = AgentFrontmatterReader()

    def resolve(self, subagent_type: object, cwd: object) -> AgentDefinition | None:
        try:
            return self.resolve_inner(subagent_type, cwd)
        except Exception:
            return None

    def resolve_inner(self, subagent_type: object, cwd: object) -> AgentDefinition | None:
        if not isinstance(subagent_type, str) or not subagent_type.strip():
            return None
        if ":" in subagent_type:
            return self.resolve_plugin(subagent_type)
        if self.managed_agents_dir is not None:
            found = self.find_in_dir(self.managed_agents_dir, subagent_type)
            if found is not None:
                return found
        if isinstance(cwd, str) and cwd and "\x00" not in cwd:
            start = Path(cwd)
            for directory in (start, *start.parents):
                found = self.find_in_dir(
                    directory / ".claude" / "agents", subagent_type
                )
                if found is not None:
                    return found
                if (directory / ".git").exists():
                    break
        return self.find_in_dir(self.config_dir / "agents", subagent_type)

    def resolve_plugin(self, subagent_type: str) -> AgentDefinition | None:
        namespace, _, agent_name = subagent_type.partition(":")
        if not namespace or not agent_name:
            return None
        manifest = self.config_dir / "plugins" / "installed_plugins.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("plugins"), dict):
            return None
        plugin_records = data["plugins"]
        install_dirs: list[Path] = []
        for key, records in plugin_records.items():
            if not isinstance(key, str) or "@" not in key:
                continue
            if key.split("@", 1)[0] != namespace or not isinstance(records, list):
                continue
            for record in records:
                if isinstance(record, dict):
                    raw_path = record.get("installPath")
                    if isinstance(raw_path, str) and raw_path and "\x00" not in raw_path:
                        install_dirs.append(Path(raw_path) / "agents")
        if not install_dirs:
            return None
        unique_dirs = sorted(set(install_dirs), key=lambda p: str(p))
        definitions: list[AgentDefinition] = []
        for agents_dir in unique_dirs:
            matches = self.match_in_dir(agents_dir, agent_name, full_name=subagent_type)
            if len(matches) != 1:
                return AgentDefinition()
            definitions.append(matches[0])
        first = definitions[0]
        if all(item == first for item in definitions):
            return first
        return AgentDefinition()

    def find_in_dir(self, directory: Path, target_name: str) -> AgentDefinition | None:
        matches = self.match_in_dir(directory, target_name)
        if not matches:
            return None
        first = matches[0]
        if all(item == first for item in matches):
            return first
        return AgentDefinition()

    def match_in_dir(
        self, directory: Path, target_name: str, full_name: str | None = None
    ) -> list[AgentDefinition]:
        try:
            if not directory.is_dir():
                return []
            paths = sorted(directory.rglob("*.md"))
        except (OSError, ValueError):
            return []
        found: list[AgentDefinition] = []
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            parsed = self.reader.parse(text)
            if parsed is None:
                continue
            name, definition = parsed
            if name is not None:
                if name == target_name or (full_name is not None and name == full_name):
                    found.append(definition)
            elif path.stem == target_name:
                found.append(definition)
        return found
