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
    "--message",
    "--file",
    "--template",
    "--reuse-message",
    "--reedit-message",
    "--fixup",
    "--squash",
    "--trailer",
    "--author",
    "--date",
    "--cleanup",
    "--unified",
    "--inter-hunk-context",
    "--pathspec-from-file",
})
COMMIT_SHORT_VALUE_FLAGS = frozenset({"m", "F", "t", "C", "c"})
BRANCH_QUERY_LONG_FLAGS = frozenset({
    "--delete",
    "--move",
    "--copy",
    "--list",
    "--show-current",
    "--all",
    "--remotes",
    "--verbose",
    "--merged",
    "--no-merged",
    "--contains",
    "--no-contains",
    "--edit-description",
    "--unset-upstream",
})
BRANCH_VALUE_LONG_FLAGS = frozenset({
    "--format",
    "--sort",
    "--points-at",
    "--abbrev",
    "--set-upstream-to",
})
BRANCH_QUERY_SHORT_CHARS = frozenset({"d", "D", "m", "M", "c", "C", "l", "a", "r", "v"})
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
    mirror: bool = False


@dataclass(frozen=True)
class CommitOptions:
    all_tracked: bool
    pathspecs: tuple[str, ...]


@dataclass(frozen=True)
class GhInvocation:
    action: str
    args: tuple[str, ...]
    directory: Path
    repo: str | None = None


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
    repo: str | None = None


PR_MERGE_VALUE_FLAGS = frozenset({
    "-b",
    "--body",
    "-t",
    "--title",
    "-F",
    "--body-file",
    "--match-head-commit",
    "--repo",
    "-R",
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
        mirror = False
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
            if arg in ("--all", "--branches"):
                all_refs = True
                i += 1
                continue
            if arg == "--no-all":
                all_refs = False
                i += 1
                continue
            if arg == "--mirror":
                mirror = True
                i += 1
                continue
            if arg == "--no-mirror":
                mirror = False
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
        return PushOptions(refspecs, is_delete, all_refs, tags_only, mirror)

    def commit_options(self, args: tuple[str, ...]) -> CommitOptions:
        all_tracked = False
        pathspecs: list[str] = []
        after_dashdash = False
        i = 0
        n = len(args)
        while i < n:
            arg = args[i]
            if not after_dashdash and arg == "--":
                after_dashdash = True
                i += 1
                continue
            if after_dashdash or not arg.startswith("-") or arg == "-":
                pathspecs.append(arg)
                i += 1
                continue
            if arg in ("-a", "--all"):
                all_tracked = True
                i += 1
                continue
            if arg.startswith("--"):
                name = arg.split("=", 1)[0]
                if "=" not in arg and name in COMMIT_VALUE_LONG_FLAGS and i + 1 < n:
                    i += 2
                else:
                    i += 1
                continue
            step = 1
            j = 1
            while j < len(arg):
                flag = arg[j]
                if flag == "a":
                    all_tracked = True
                if flag in COMMIT_SHORT_VALUE_FLAGS:
                    if j + 1 >= len(arg) and i + 1 < n:
                        step = 2
                    break
                j += 1
            i += step
        return CommitOptions(all_tracked, tuple(pathspecs))

    def skip_push_short_cluster(self, arg: str, index: int, n: int) -> int:
        cluster = arg[1:]
        pos = cluster.find("o")
        if pos != -1:
            attached = cluster[pos + 1 :]
            if attached:
                return index + 1
            return min(index + 2, n)
        return index + 1

    def new_branch_name(self, subcommand: str, args: tuple[str, ...]) -> str | None:
        if subcommand == "switch":
            return self.switch_branch_name(args)
        if subcommand == "checkout":
            return self.checkout_branch_name(args)
        if subcommand == "branch":
            return self.plain_branch_create_name(args)
        return None

    def switch_branch_name(self, args: tuple[str, ...]) -> str | None:
        n = len(args)
        i = 0
        while i < n:
            arg = args[i]
            if arg == "--":
                return None
            if arg in ("-c", "--create", "-C", "--force-create"):
                if i + 1 < n and args[i + 1] and not args[i + 1].startswith("-"):
                    return args[i + 1]
                return None
            if arg.startswith("--create=") or arg.startswith("--force-create="):
                return arg.split("=", 1)[1] or None
            if arg == "--orphan":
                i += 2
                continue
            if arg.startswith("--"):
                i += 1
                continue
            if arg.startswith("-") and arg != "-":
                value, step, is_create = self.cluster_create_flag_value(
                    arg, ("c", "C"), args, i, n
                )
                if is_create:
                    return value
                i += step
                continue
            i += 1
        return None

    def checkout_branch_name(self, args: tuple[str, ...]) -> str | None:
        n = len(args)
        i = 0
        while i < n:
            arg = args[i]
            if arg == "--":
                return None
            if arg in ("-b", "-B", "--branch"):
                if i + 1 < n and args[i + 1] and not args[i + 1].startswith("-"):
                    return args[i + 1]
                return None
            if arg.startswith("--branch="):
                return arg.split("=", 1)[1] or None
            if arg in ("--pathspec-from-file", "--conflict"):
                i += 2
                continue
            if arg.startswith("--"):
                i += 1
                continue
            if arg.startswith("-") and arg != "-":
                value, step, is_create = self.cluster_create_flag_value(
                    arg, ("b", "B"), args, i, n
                )
                if is_create:
                    return value
                i += step
                continue
            i += 1
        return None

    def cluster_create_flag_value(
        self,
        arg: str,
        flags: tuple[str, ...],
        args: tuple[str, ...],
        index: int,
        n: int,
    ) -> tuple[str | None, int, bool]:
        for pos in range(1, len(arg)):
            if arg[pos] in flags:
                rest = arg[pos + 1 :]
                if rest.startswith("="):
                    rest = rest[1:]
                if rest:
                    return rest, 1, True
                if (
                    index + 1 < n
                    and args[index + 1]
                    and not args[index + 1].startswith("-")
                ):
                    return args[index + 1], 2, True
                return None, 1, True
        return None, 1, False

    def plain_branch_create_name(self, args: tuple[str, ...]) -> str | None:
        positionals: list[str] = []
        after_dashdash = False
        i = 0
        n = len(args)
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
            if arg.startswith("--"):
                name = arg.split("=", 1)[0]
                if name in BRANCH_QUERY_LONG_FLAGS or self.is_branch_delete_long_flag(arg):
                    return None
                if "=" not in arg and name in BRANCH_VALUE_LONG_FLAGS and i + 1 < n:
                    i += 2
                else:
                    i += 1
                continue
            if arg == "-u":
                i += 2
                continue
            if arg.startswith("-u") and len(arg) > 2:
                i += 1
                continue
            cluster = arg[1:]
            if any(ch in BRANCH_QUERY_SHORT_CHARS for ch in cluster):
                return None
            i += 1
        return positionals[0] if positionals else None

    def is_branch_delete_long_flag(self, arg: str) -> bool:
        return arg.startswith("--") and len(arg) > 2 and "--delete".startswith(arg)

    def branch_delete_targets(self, args: tuple[str, ...]) -> list[str]:
        deleting = False
        targets: list[str] = []
        after_dashdash = False
        for arg in args:
            if not after_dashdash and arg == "--":
                after_dashdash = True
                continue
            if not after_dashdash and arg.startswith("-") and arg != "-":
                if self.is_branch_delete_long_flag(arg) or (
                    not arg.startswith("--") and ("d" in arg[1:] or "D" in arg[1:])
                ):
                    deleting = True
                continue
            targets.append(arg)
        return targets if deleting else []

    def gh_invocation(self, argv: list[str], cwd: Path) -> GhInvocation | None:
        if "--help" in argv or "-h" in argv:
            return None
        repo: str | None = None
        i = 1
        n = len(argv)
        while i < n:
            token = argv[i]
            if token in ("-R", "--repo") and i + 1 < n:
                repo = argv[i + 1]
                i += 2
                continue
            if token.startswith("--repo="):
                repo = token.split("=", 1)[1]
                i += 1
                continue
            if token.startswith("-R") and len(token) > 2:
                repo = token[2:]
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
                repo = argv[i + 1]
                i += 2
                continue
            if token.startswith("--repo="):
                repo = token.split("=", 1)[1]
                i += 1
                continue
            if token.startswith("-R") and len(token) > 2:
                repo = token[2:]
                i += 1
                continue
            if token.startswith("-"):
                i += 1
                continue
            if token in ("create", "merge"):
                return GhInvocation(token, tuple(argv[i + 1 :]), cwd.resolve(), repo)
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
        repo: str | None = None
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
            if arg in ("--repo", "-R") and i + 1 < n:
                repo = args[i + 1]
                i += 2
                continue
            if arg.startswith("--repo="):
                repo = arg.split("=", 1)[1]
                i += 1
                continue
            if arg.startswith("-R") and len(arg) > 2 and not arg.startswith("--"):
                repo = arg[2:]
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
        return PrMergeOptions(method, delete_branch, target, repo)
