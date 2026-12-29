"""Local read-only init probe adapter and SessionStart auto-init guidance text."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from bootstrap.model import LocalInitSnapshot
from pythonlint.repository import CommandResult, CommandRunner

PLUGIN_CLI_PATH = Path(__file__).resolve().parents[1] / "cli.py"

ALLOWED_LOCAL_GIT_SUBCOMMANDS = frozenset({"rev-parse", "show-ref", "cat-file"})
REV_PARSE_ALLOWED_FLAGS = frozenset({"--show-toplevel", "--verify", "--quiet"})
SHOW_REF_ALLOWED_FLAGS = frozenset({"--verify", "--quiet"})

INIT_GUIDANCE_TEMPLATE = """## Git Flow 初始化指引（Sagittarius 自动初始化）

当前 git 仓库缺少 Git Flow 初始化标记：本地 `develop` 分支或标准 workflow 文件 `.github/workflows/git-flow-lint.yml`、`.github/workflows/issue-branch-lifecycle.yml` 未全部就绪（已做纯本地只读探测，未联网）。

### 触发边界（严格遵守）
- **仅在做代码/分支写操作前执行** `init`；**纯问答不执行**。纯只读问答、解释代码、查看文件或 git 状态照常直接回答，绝不因此建 issue、开分支、开 PR 或写仓库文件。
- 自动初始化只运行插件 CLI 的 `init`，不改用户 settings（绝不运行 settings 同步或一键配置命令，绝不写 `settings.json`）。

### 即将做代码/分支写操作前的执行命令
通过 Bash 运行插件自带 CLI（把 `<目标仓库根绝对路径>` 替换为本仓库 git 根目录的绝对路径）：

```bash
python3 "{cli_path}" init --root <目标仓库根绝对路径>
```

- 若默认分支为 `master` 返回待确认错误（退出码 1）：先向用户说明将以 `master` 扮演 `main` 角色（不擅自改名），征得用户明确确认后再加 `--confirm-master` 重跑。
- 若提示缺 `gh` 登录或权限不足（`repo`/`workflow` scope、Administration/rulesets 权限）：如实把所需权限告知用户并停下，**绝不改向直推 `main`/`develop` 或绕过 init/git 门禁**。
- 退出码 0 表示初始化完成（幂等可重入，中断可安全重跑），之后继续原代码任务。

### init 内部合规序列（插件自动编排，符合 PreToolUse 门禁）
从最新 `origin/develop` 建 `feature/issue-<N>-init` 分支 → 写入 7 个 CI 资产文件并以 Conventional Commit 提交、合规推送 `feature/issue-<N>-init` → `gh pr create --base develop`（正文含 `Closes #N`）→ 等 `git-flow` 检查通过后 `gh pr merge <N> --squash`（不带 `--delete-branch`），再补关 issue、由生命周期机制回收短期分支并配置保护 rulesets。模型不要手工代跑或改向直推。"""


class InitProbePort(Protocol):
    """Narrow port matching LocalInitProbe.inspect."""

    def inspect(self, root: Path) -> LocalInitSnapshot: ...


class InitGuidePort(Protocol):
    """Produces optional init guidance section for a working directory."""

    def section_for(self, cwd: Path) -> str | None: ...


class ReadOnlyGitRunner:
    """CommandRunner guard allowing only local read-only rev-parse, show-ref, cat-file -e."""

    def __init__(self, inner: CommandRunner) -> None:
        self.inner = inner

    def is_allowed(self, args: list[str]) -> bool:
        if not args or args[0] != "git":
            return False
        index = 1
        while index < len(args):
            token = args[index]
            if token == "-C" and index + 1 < len(args):
                value = args[index + 1]
                if value.startswith("-") or "://" in value or "\x00" in value:
                    return False
                index += 2
                continue
            if token.startswith("-"):
                return False
            if token not in ALLOWED_LOCAL_GIT_SUBCOMMANDS:
                return False
            return self._allowed_subcommand_args(token, args[index + 1 :])
        return False

    def _allowed_subcommand_args(self, subcommand: str, rest: list[str]) -> bool:
        if subcommand == "rev-parse":
            for token in rest:
                if token.startswith("-"):
                    if token not in REV_PARSE_ALLOWED_FLAGS:
                        return False
                elif "://" in token or "\x00" in token:
                    return False
            return True
        if subcommand == "show-ref":
            positional = 0
            for token in rest:
                if token.startswith("-"):
                    if token not in SHOW_REF_ALLOWED_FLAGS:
                        return False
                else:
                    positional += 1
                    if not token.startswith("refs/heads/") or "://" in token or ".." in token:
                        return False
            return True
        if subcommand == "cat-file":
            options: list[str] = []
            objects: list[str] = []
            after_dashdash = False
            for token in rest:
                if not after_dashdash and token == "--":
                    after_dashdash = True
                elif not after_dashdash and token.startswith("-"):
                    options.append(token)
                else:
                    objects.append(token)
            if options != ["-e"] or len(objects) != 1:
                return False
            spec = objects[0]
            if "://" in spec or "\x00" in spec or ":" not in spec:
                return False
            ref, _, rel_path = spec.partition(":")
            if not ref or ref.startswith("-") or rel_path.startswith("-") or ".." in Path(rel_path).parts:
                return False
            return True
        return False

    def run(
        self, args: list[str], cwd: Path, input_bytes: bytes | None = None
    ) -> CommandResult:
        if not self.is_allowed(args):
            return CommandResult(
                returncode=126,
                stderr=b"SessionStart probe refused non-read-only or non-local git command\n",
            )
        return self.inner.run(args, cwd=cwd, input_bytes=input_bytes)


class SessionInitGuide:
    """Formats the auto-init guidance section when the local repository is uninitialized."""

    def __init__(self, probe: InitProbePort, cli_path: Path | None = None) -> None:
        self.probe = probe
        self.cli_path = cli_path if cli_path is not None else PLUGIN_CLI_PATH

    def section_for(self, cwd: Path) -> str | None:
        snapshot = self.probe.inspect(cwd)
        if not snapshot.is_git_repo or snapshot.is_ready:
            return None
        return INIT_GUIDANCE_TEMPLATE.format(cli_path=self.cli_path)
