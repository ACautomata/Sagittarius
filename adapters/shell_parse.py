"""Deterministic in-memory shell lexer and simple-command splitter (no execution)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from review.model import PrCreateMatch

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


class GhPrCreateParser:
    """Outer parser for Bash `gh pr create` invocations, `-R` options, and stdout PR URLs.

    Converts external command text/argv tokens and stdout text into structured
    domain facts (`PrCreateMatch` and repo option slugs) consumed by inner policies.
    """

    PR_STDOUT_URL_RE = re.compile(
        r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*/?(?=$|[\s\"'<>)])"
    )
    PR_URL_RE = re.compile(
        r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?$"
    )
    REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    PR_CREATE_VALUE_FLAGS = frozenset({
        "-b", "--body", "-t", "--title", "-F", "--body-file",
        "-B", "--base", "-H", "--head", "-R", "--repo",
        "-r", "--reviewer", "-l", "--label", "-a", "--assignee",
        "-m", "--milestone", "-p", "--project", "-T", "--template",
    })

    def __init__(self, shell: ShellCommandParser | None = None) -> None:
        self.shell = shell or ShellCommandParser()

    def parse_invocation_command(self, raw_command: str, base_cwd: Path) -> PrCreateMatch | None:
        stripped = self.shell.strip_shell_comments(raw_command)
        if self.shell.has_shell_gh_override(stripped):
            return None
        commands = self.shell.parse(stripped, base_cwd)
        return self.parse_pr_create_invocation(commands)

    def extract_unique_pr_url(self, stdout: str) -> str | None:
        if not stdout:
            return None
        found: set[str] = set()
        for match in self.PR_STDOUT_URL_RE.finditer(stdout):
            found.add(match.group(0).rstrip("/"))
        if len(found) != 1:
            return None
        return next(iter(found))

    def parse_pr_url(self, url: str) -> tuple[str, int] | None:
        match = self.PR_URL_RE.match((url or "").rstrip("/"))
        if not match:
            return None
        return f"{match.group(1)}/{match.group(2)}", int(match.group(3))

    def normalize_repo_option(self, option_repo: str | None) -> str | None:
        clean = (option_repo or "").strip()
        if not clean:
            return None
        for prefix in ("https://github.com/", "http://github.com/", "github.com/", "git@github.com:"):
            if clean.lower().startswith(prefix):
                clean = clean[len(prefix):]
                break
        clean = clean.removesuffix(".git").strip("/")
        if not self.REPO_SLUG_RE.match(clean):
            return None
        return clean

    def parse_pr_create_invocation(self, commands: Sequence[SimpleCommand]) -> PrCreateMatch | None:
        for command in commands:
            argv = command.argv
            if not argv or Path(argv[0]).name != "gh":
                continue
            if "--help" in argv or "-h" in argv:
                continue
            after_pr = self._consume_to_subcommand(argv, 1, "pr", None)
            if after_pr is None:
                continue
            after_create = self._consume_to_subcommand(argv, after_pr[0], "create", after_pr[1])
            if after_create is None:
                continue
            repo, base, head = self._pr_create_base_head(argv[after_create[0]:], after_create[1])
            return PrCreateMatch(
                cwd=str(command.cwd),
                repo_option=repo,
                base_option=base,
                head_option=head,
            )
        return None

    def _consume_to_subcommand(
        self, argv: tuple[str, ...], start: int, sub: str, repo: str | None
    ) -> tuple[int, str | None] | None:
        i = start
        n = len(argv)
        while i < n:
            tok = argv[i]
            if tok in ("-R", "--repo"):
                if i + 1 >= n:
                    return None
                repo = argv[i + 1]
                i += 2
                continue
            if tok.startswith("--repo="):
                repo = tok.split("=", 1)[1]
                i += 1
                continue
            if tok.startswith("-R") and len(tok) > 2:
                repo = tok[2:]
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            if tok == sub:
                return i + 1, repo
            return None
        return None

    def _pr_create_base_head(
        self, args: tuple[str, ...], repo: str | None
    ) -> tuple[str | None, str | None, str | None]:
        base: str | None = None
        head: str | None = None
        i = 0
        n = len(args)
        while i < n:
            arg = args[i]
            if arg in ("-R", "--repo") and i + 1 < n:
                repo = args[i + 1]
                i += 2
                continue
            if arg.startswith("--repo="):
                repo = arg.split("=", 1)[1]
            elif arg.startswith("-R") and len(arg) > 2 and not arg.startswith("--"):
                repo = arg[2:]
            if arg in ("--base", "-B") and i + 1 < n:
                base = args[i + 1]
                i += 2
                continue
            if arg in ("--head", "-H") and i + 1 < n:
                head = args[i + 1]
                i += 2
                continue
            if arg.startswith("--base="):
                base = arg.split("=", 1)[1]
            elif arg.startswith("--head="):
                head = arg.split("=", 1)[1]
            elif arg.startswith("-B") and len(arg) > 2 and not arg.startswith("--"):
                base = arg[2:]
            elif arg.startswith("-H") and len(arg) > 2 and not arg.startswith("--"):
                head = arg[2:]
            if arg in self.PR_CREATE_VALUE_FLAGS:
                i += 2
            else:
                i += 1
        return repo, base, head
