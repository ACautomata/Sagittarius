"""Deterministic in-memory shell lexer and simple-command splitter (no execution)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", re.DOTALL)
SEPARATOR_OPS = frozenset({";", "&&", "||", "&", "|", "\n"})


@dataclass(frozen=True)
class ShellToken:
    text: str
    kind: str = "word"


@dataclass
class WordBuffer:
    parts: list[str] = field(default_factory=list)
    started: bool = False

    def add(self, text: str) -> None:
        self.parts.append(text)
        self.started = True

    def value(self) -> str:
        return "".join(self.parts)

    def reset(self) -> None:
        self.parts = []
        self.started = False


@dataclass(frozen=True)
class SimpleCommand:
    argv: tuple[str, ...]
    cwd: Path


class ShellCommandParser:
    """Splits a Bash command string into simple commands with resolved working directories."""

    SHELL_GH_FUNCTION_RE = re.compile(r"(?:^|[\s;|&()])gh\s*\(\s*\)")
    SHELL_FUNCTION_KEYWORD_RE = re.compile(r"(?:^|[\s;|&()])function\s+gh(?:\s*\(\s*\)|\s)")
    SHELL_ALIAS_RE = re.compile(r"(?:^|[\s;|&()])alias\s+gh\s*=")

    def strip_shell_comments(self, command: str) -> str:
        out: list[str] = []
        i = 0
        n = len(command)
        in_single = False
        in_double = False
        while i < n:
            ch = command[i]
            if in_single:
                out.append(ch)
                if ch == "'":
                    in_single = False
                i += 1
                continue
            if in_double:
                out.append(ch)
                if ch == "\\" and i + 1 < n:
                    out.append(command[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(command[i + 1])
                i += 2
                continue
            if ch == "'":
                in_single = True
                out.append(ch)
                i += 1
                continue
            if ch == '"':
                in_double = True
                out.append(ch)
                i += 1
                continue
            if ch == "#" and (i == 0 or command[i - 1] in " \t\r\n;&|()"):
                while i < n and command[i] != "\n":
                    i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    def has_shell_gh_override(self, command: str) -> bool:
        unquoted: list[str] = []
        i = 0
        n = len(command)
        while i < n:
            ch = command[i]
            if ch == "'":
                end = command.find("'", i + 1)
                i = n if end == -1 else end + 1
                unquoted.append(" ")
                continue
            if ch == '"':
                i += 1
                while i < n and command[i] != '"':
                    if command[i] == "\\":
                        i += 2
                    else:
                        i += 1
                i = min(n, i + 1)
                unquoted.append(" ")
                continue
            unquoted.append(ch)
            i += 1
        plain = "".join(unquoted)
        return bool(
            self.SHELL_GH_FUNCTION_RE.search(plain)
            or self.SHELL_FUNCTION_KEYWORD_RE.search(plain)
            or self.SHELL_ALIAS_RE.search(plain)
        )

    def tokenize(self, command: str) -> list[ShellToken]:
        tokens: list[ShellToken] = []
        buf = WordBuffer()
        pending_heredocs: list[tuple[str, bool]] = []
        expect_heredoc_delim: tuple[str, bool] | None = None
        i = 0
        n = len(command)

        def flush() -> None:
            nonlocal expect_heredoc_delim
            if buf.started:
                text = buf.value()
                tokens.append(ShellToken(text, "word"))
                if expect_heredoc_delim is not None:
                    pending_heredocs.append((text, expect_heredoc_delim[1]))
                    expect_heredoc_delim = None
                buf.reset()

        while i < n:
            ch = command[i]
            if ch in (" ", "\t", "\r"):
                flush()
                i += 1
                continue
            if ch == "\n":
                flush()
                tokens.append(ShellToken("\n", "op"))
                i += 1
                if pending_heredocs:
                    for delim, strip_tabs in pending_heredocs:
                        i = self.skip_heredoc_body(command, i, delim, strip_tabs)
                    pending_heredocs.clear()
                continue
            if ch == "\\":
                if i + 1 < n:
                    if command[i + 1] == "\n":
                        i += 2
                        continue
                    buf.add(command[i + 1])
                    i += 2
                    continue
                i += 1
                continue
            if ch == "'":
                end = command.find("'", i + 1)
                if end == -1:
                    buf.add(command[i + 1 :])
                    i = n
                else:
                    buf.add(command[i + 1 : end])
                    i = end + 1
                continue
            if ch == '"':
                i = self.read_double_quoted(command, i + 1, buf)
                continue
            if ch == "&":
                flush()
                if command.startswith("&&", i):
                    tokens.append(ShellToken("&&", "op"))
                    i += 2
                elif command.startswith("&>>", i):
                    tokens.append(ShellToken("&>>", "redirect"))
                    i += 3
                elif command.startswith("&>", i):
                    tokens.append(ShellToken("&>", "redirect"))
                    i += 2
                else:
                    tokens.append(ShellToken("&", "op"))
                    i += 1
                continue
            if ch == "|":
                flush()
                if command.startswith("||", i):
                    tokens.append(ShellToken("||", "op"))
                    i += 2
                elif command.startswith("|&", i):
                    tokens.append(ShellToken("|", "op"))
                    i += 2
                else:
                    tokens.append(ShellToken("|", "op"))
                    i += 1
                continue
            if ch == ";":
                flush()
                tokens.append(ShellToken(";", "op"))
                i += 1
                continue
            if ch in ("(", ")"):
                flush()
                tokens.append(ShellToken(ch, "op"))
                i += 1
                continue
            if ch in ("<", ">") or (
                ch.isdigit() and self.digits_touch_redirect(command, i)
            ):
                flush()
                j = i
                while j < n and command[j].isdigit():
                    j += 1
                fd_prefix = command[i:j]
                op_start = j
                while j < n and command[j] in ("<", ">"):
                    j += 1
                op_chars = command[op_start:j]
                if op_chars == "<<" and j < n and command[j] == "-":
                    op_chars += "-"
                    j += 1
                label = f"{fd_prefix}{op_chars}"
                if j < n and command[j] == "&" and op_chars in (">", ">>"):
                    j += 1
                    while j < n and (command[j].isdigit() or command[j] == "-"):
                        j += 1
                    tokens.append(ShellToken(label + "&", "self_redirect"))
                    i = j
                    continue
                if op_chars in ("<<", "<<-") and not label.startswith("&"):
                    tokens.append(ShellToken(label, "heredoc"))
                    expect_heredoc_delim = (label, op_chars.endswith("-"))
                elif op_chars == "<<<":
                    tokens.append(ShellToken(label, "redirect"))
                else:
                    tokens.append(ShellToken(label, "redirect"))
                i = j
                continue
            buf.add(ch)
            i += 1

        flush()
        return tokens

    def digits_touch_redirect(self, command: str, index: int) -> bool:
        j = index
        while j < len(command) and command[j].isdigit():
            j += 1
        return j < len(command) and command[j] in ("<", ">")

    def read_double_quoted(self, command: str, start: int, buf: WordBuffer) -> int:
        i = start
        n = len(command)
        buf.add("")
        while i < n:
            ch = command[i]
            if ch == '"':
                return i + 1
            if ch == "\\" and i + 1 < n:
                nxt = command[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                if nxt in ('"', "\\", "$", "`"):
                    buf.add(nxt)
                    i += 2
                    continue
                buf.add("\\")
                i += 1
                continue
            buf.add(ch)
            i += 1
        return n

    def skip_heredoc_body(
        self, command: str, start: int, delimiter: str, strip_tabs: bool
    ) -> int:
        n = len(command)
        pos = start
        while pos < n:
            end = command.find("\n", pos)
            line_end = n if end == -1 else end
            line = command[pos:line_end]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delimiter:
                return n if end == -1 else end
            if end == -1:
                return n
            pos = end + 1
        return n

    def parse(self, command: str, base_cwd: Path) -> list[SimpleCommand]:
        tokens = self.tokenize(command)
        current_cwd = base_cwd
        stack: list[Path] = []
        words: list[str] = []
        commands: list[SimpleCommand] = []

        def flush() -> None:
            nonlocal current_cwd
            current_cwd = self.emit_command(words, current_cwd, commands)
            words.clear()

        idx = 0
        while idx < len(tokens):
            token = tokens[idx]
            if token.kind in ("redirect", "self_redirect", "heredoc"):
                if token.kind in ("redirect", "heredoc"):
                    if idx + 1 < len(tokens) and tokens[idx + 1].kind == "word":
                        idx += 2
                        continue
                idx += 1
                continue
            if token.kind == "op":
                if token.text in SEPARATOR_OPS:
                    flush()
                elif token.text == "(":
                    flush()
                    stack.append(current_cwd)
                elif token.text == ")":
                    flush()
                    if stack:
                        current_cwd = stack.pop()
                idx += 1
                continue
            words.append(token.text)
            idx += 1
        flush()
        return commands

    def emit_command(
        self, words: list[str], cwd: Path, commands: list[SimpleCommand]
    ) -> Path:
        cleaned = self.strip_prefixes(words)
        if not cleaned:
            return cwd
        if cleaned[0] == "cd":
            return self.apply_cd(cleaned[1:], cwd)
        commands.append(SimpleCommand(tuple(cleaned), cwd))
        return cwd

    def strip_prefixes(self, words: list[str]) -> list[str]:
        remaining = list(words)
        while remaining and ASSIGNMENT_RE.match(remaining[0]):
            remaining.pop(0)
        while remaining:
            head = remaining[0]
            base = Path(head).name
            if base == "env":
                remaining.pop(0)
                remaining = self.strip_env_options(remaining)
                while remaining and ASSIGNMENT_RE.match(remaining[0]):
                    remaining.pop(0)
                continue
            if head in ("command", "builtin", "exec"):
                remaining.pop(0)
                continue
            break
        return remaining

    def strip_env_options(self, words: list[str]) -> list[str]:
        remaining = list(words)
        while remaining:
            head = remaining[0]
            if head in ("-i", "--ignore-environment"):
                remaining.pop(0)
                continue
            if head in ("-u", "--unset") and len(remaining) > 1:
                del remaining[:2]
                continue
            if head.startswith("--unset="):
                remaining.pop(0)
                continue
            break
        return remaining

    def apply_cd(self, args: list[str], cwd: Path) -> Path:
        target = str(Path.home())
        after_dashdash = False
        for arg in args:
            if not after_dashdash and arg == "--":
                after_dashdash = True
                continue
            if not after_dashdash and arg.startswith("-") and arg != "-":
                continue
            target = arg
            break
        if target == "-":
            return cwd
        expanded = Path(target).expanduser()
        resolved = expanded if expanded.is_absolute() else cwd / expanded
        return resolved.resolve()
