"""Pure argv parsers for git global options and git/gh subcommand arguments."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

GIT_GLOBAL_FLAGS = frozenset({
    "--no-pager",
    "--paginate",
    "-p",
    "-P",
    "--bare",
    "--no-replace-objects",
    "--literal-pathspecs",
    "--glob-pathspecs",
    "--noglob-pathspecs",
    "--icase-pathspecs",
    "--no-optional-locks",
})
COMMIT_VALUE_LONG_FLAGS = frozenset({
    "--template",
    "--reuse-message",
    "--reedit-message",
    "--fixup",
    "--squash",
    "--trailer",
    "--author",
    "--date",
    "--pathspec-from-file",
})
PUSH_VALUE_LONG_FLAGS = frozenset({
    "--push-option",
    "--receive-pack",
    "--exec",
    "--repo",
})


@dataclass(frozen=True)
class PushOptions:
    refspecs: tuple[str, ...]
    is_delete: bool
    all_refs: bool = False
    tags_only: bool = False


@dataclass(frozen=True)
class GhInvocation:
    action: str
    args: tuple[str, ...]
    directory: Path


@dataclass(frozen=True)
class PrCreateOptions:
    base: str | None
    head: str | None
    bodies: tuple[str, ...]
    body_files: tuple[str, ...]


@dataclass(frozen=True)
class PrMergeOptions:
    method: str
    delete_branch: bool
    target: str | None


PR_MERGE_VALUE_FLAGS = frozenset({
    "-b",
    "--body",
    "-t",
    "--title",
    "-F",
    "--body-file",
    "--match-head-commit",
})


@dataclass(frozen=True)
class GitInvocation:
    subcommand: str
    args: tuple[str, ...]
    directory: Path
    git_dir: str | None = None
    work_tree: str | None = None


class GitArgvParser:
    """Strips git global options (-C, -c, --git-dir, --work-tree, ...) before subcommand."""

    def git_invocation(self, argv: list[str], cwd: Path) -> GitInvocation | None:
        if not argv:
            return None
        directory = cwd.resolve()
        git_dir: str | None = None
        work_tree: str | None = None
        i = 1
        n = len(argv)
        while i < n:
            token = argv[i]
            if token == "-C" and i + 1 < n:
                directory = self.join_dir(directory, argv[i + 1])
                i += 2
                continue
            if token.startswith("-C") and len(token) > 2 and not token.startswith("--"):
                directory = self.join_dir(directory, token[2:])
                i += 1
                continue
            if token == "-c" and i + 1 < n:
                i += 2
                continue
            if token.startswith("-c") and len(token) > 2 and not token.startswith("--"):
                i += 1
                continue
            if token == "--git-dir" and i + 1 < n:
                git_dir = str(self.join_dir(directory, argv[i + 1]))
                i += 2
                continue
            if token.startswith("--git-dir="):
                git_dir = str(self.join_dir(directory, token.split("=", 1)[1]))
                i += 1
                continue
            if token == "--work-tree" and i + 1 < n:
                work_tree = str(self.join_dir(directory, argv[i + 1]))
                i += 2
                continue
            if token.startswith("--work-tree="):
                work_tree = str(self.join_dir(directory, token.split("=", 1)[1]))
                i += 1
                continue
            if token == "--namespace" and i + 1 < n:
                i += 2
                continue
            if token.startswith("--namespace=") or token in GIT_GLOBAL_FLAGS:
                i += 1
                continue
            if token == "--":
                i += 1
                if i < n:
                    return GitInvocation(argv[i], tuple(argv[i + 1 :]), directory, git_dir, work_tree)
                return None
            if token.startswith("-") and token != "-":
                i += 1
                continue
            return GitInvocation(token, tuple(argv[i + 1 :]), directory, git_dir, work_tree)
        return None

    def join_dir(self, base: Path, raw: str) -> Path:
        cleaned = raw.removeprefix("=") if raw.startswith("=") else raw
        expanded = Path(cleaned).expanduser()
        candidate = expanded if expanded.is_absolute() else base / expanded
        return candidate.resolve()

    def commit_message_sources(
        self, args: tuple[str, ...]
    ) -> tuple[list[str], list[str], bool]:
        inline: list[str] = []
        files: list[str] = []
        found = False
        i = 0
        n = len(args)
        after_dashdash = False
        while i < n:
            arg = args[i]
            if not after_dashdash and arg == "--":
                after_dashdash = True
                i += 1
                continue
            if after_dashdash or not arg.startswith("-") or arg == "-":
                i += 1
                continue
            if arg in ("-m", "--message") and i + 1 < n:
                inline.append(args[i + 1])
                found = True
                i += 2
                continue
            if arg.startswith("--message="):
                inline.append(arg.split("=", 1)[1])
                found = True
                i += 1
                continue
            if arg in ("-F", "--file") and i + 1 < n:
                files.append(args[i + 1])
                found = True
                i += 2
                continue
            if arg.startswith("--file="):
                files.append(arg.split("=", 1)[1])
                found = True
                i += 1
                continue
            if arg.startswith("--"):
                if arg in COMMIT_VALUE_LONG_FLAGS and i + 1 < n:
                    i += 2
                else:
                    i += 1
                continue
            consumed = self.scan_commit_short_cluster(arg, i, args, inline, files)
            if consumed[0]:
                found = True
            i = consumed[1]
        return inline, files, found

    def scan_commit_short_cluster(
        self,
        arg: str,
        index: int,
        args: tuple[str, ...],
        inline: list[str],
        files: list[str],
    ) -> tuple[bool, int]:
        j = 1
        while j < len(arg):
            flag = arg[j]
            if flag in ("m", "F"):
                rest = arg[j + 1 :]
                if rest.startswith("="):
                    rest = rest[1:]
                if rest:
                    if flag == "m":
                        inline.append(rest)
                    else:
                        files.append(rest)
                    return True, index + 1
                if index + 1 < len(args):
                    value = args[index + 1]
                    if flag == "m":
                        inline.append(value)
                    else:
                        files.append(value)
                    return True, index + 2
                return False, index + 1
            if flag in ("C", "c", "t"):
                rest = arg[j + 1 :]
                if rest:
                    return False, index + 1
                return False, min(index + 2, len(args))
            j += 1
        return False, index + 1

    def push_options(self, args: tuple[str, ...]) -> PushOptions:
        positionals: list[str] = []
        is_delete = False
        all_refs = False
        tags_only = False
        i = 0
        n = len(args)
        after_dashdash = False
        while i < n:
            arg = args[i]
            if not after_dashdash and arg == "--":
                after_dashdash = True
                i += 1
                continue
            if after_dashdash or not arg.startswith("-") or arg == "-":
                positionals.append(arg)
                i += 1
                continue
            if arg == "--delete":
                is_delete = True
                i += 1
                continue
            if arg == "--all":
                all_refs = True
                i += 1
                continue
            if arg == "--tags":
                tags_only = True
                i += 1
                continue
            if arg.startswith("--"):
                name = arg.split("=", 1)[0]
                if "=" not in arg and name in PUSH_VALUE_LONG_FLAGS and i + 1 < n:
                    i += 2
                else:
                    i += 1
                continue
            cluster = arg[1:]
            if "d" in cluster:
                is_delete = True
            i = self.skip_push_short_cluster(arg, i, n)
        refspecs = tuple(positionals[1:]) if len(positionals) > 1 else ()
        return PushOptions(refspecs, is_delete, all_refs, tags_only)

    def skip_push_short_cluster(self, arg: str, index: int, n: int) -> int:
        cluster = arg[1:]
        pos = cluster.find("o")
        if pos != -1:
            attached = cluster[pos + 1 :]
            if attached:
                return index + 1
            return min(index + 2, n)
        return index + 1

    def branch_delete_targets(self, args: tuple[str, ...]) -> list[str]:
        deleting = False
        targets: list[str] = []
        after_dashdash = False
        for arg in args:
            if not after_dashdash and arg == "--":
                after_dashdash = True
                continue
            if not after_dashdash and arg.startswith("-") and arg != "-":
                if arg == "--delete" or (
                    not arg.startswith("--") and ("d" in arg[1:] or "D" in arg[1:])
                ):
                    deleting = True
                continue
            if deleting:
                targets.append(arg)
        return targets

    def gh_invocation(self, argv: list[str], cwd: Path) -> GhInvocation | None:
        if "--help" in argv or "-h" in argv:
            return None
        i = 1
        n = len(argv)
        while i < n:
            token = argv[i]
            if token in ("-R", "--repo") and i + 1 < n:
                i += 2
                continue
            if token.startswith("--repo=") or (token.startswith("-R") and len(token) > 2):
                i += 1
                continue
            if token.startswith("-"):
                i += 1
                continue
            if token != "pr":
                return None
            i += 1
            break
        else:
            return None

        while i < n:
            token = argv[i]
            if token in ("-R", "--repo") and i + 1 < n:
                i += 2
                continue
            if token.startswith("-"):
                i += 1
                continue
            if token in ("create", "merge"):
                return GhInvocation(token, tuple(argv[i + 1 :]), cwd.resolve())
            return None
        return None

    def pr_create_options(self, args: tuple[str, ...]) -> PrCreateOptions:
        base: str | None = None
        head: str | None = None
        bodies: list[str] = []
        body_files: list[str] = []
        i = 0
        n = len(args)
        while i < n:
            arg = args[i]
            if arg in ("--base", "-B") and i + 1 < n:
                base = args[i + 1]
                i += 2
                continue
            if arg.startswith("--base="):
                base = arg.split("=", 1)[1]
            elif arg.startswith("-B") and len(arg) > 2 and not arg.startswith("--"):
                base = arg[2:]
            elif arg in ("--head", "-H") and i + 1 < n:
                head = args[i + 1]
                i += 2
                continue
            elif arg.startswith("--head="):
                head = arg.split("=", 1)[1]
            elif arg.startswith("-H") and len(arg) > 2 and not arg.startswith("--"):
                head = arg[2:]
            elif arg in ("--body", "-b") and i + 1 < n:
                bodies.append(args[i + 1])
                i += 2
                continue
            elif arg.startswith("--body="):
                bodies.append(arg.split("=", 1)[1])
            elif arg.startswith("-b") and len(arg) > 2 and not arg.startswith("--"):
                bodies.append(arg[2:])
            elif arg in ("--body-file", "-F") and i + 1 < n:
                body_files.append(args[i + 1])
                i += 2
                continue
            elif arg.startswith("--body-file="):
                body_files.append(arg.split("=", 1)[1])
            elif arg.startswith("-F") and len(arg) > 2 and not arg.startswith("--"):
                body_files.append(arg[2:])
            i += 1
        return PrCreateOptions(base, head, tuple(bodies), tuple(body_files))

    def pr_merge_options(self, args: tuple[str, ...]) -> PrMergeOptions:
        method = ""
        delete_branch = False
        target: str | None = None
        i = 0
        n = len(args)
        while i < n:
            arg = args[i]
            if arg == "--squash":
                method = "squash"
                i += 1
                continue
            if arg == "--merge":
                method = "merge"
                i += 1
                continue
            if arg == "--rebase":
                method = "rebase"
                i += 1
                continue
            if arg == "--delete-branch":
                delete_branch = True
                i += 1
                continue
            if arg in PR_MERGE_VALUE_FLAGS and i + 1 < n:
                i += 2
                continue
            if arg.startswith("-"):
                i += 1
                continue
            if target is None:
                target = arg
            i += 1
        return PrMergeOptions(method, delete_branch, target)
