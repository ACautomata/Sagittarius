"""Read-only local repository git-flow and AI review readiness checks for doctor."""

from __future__ import annotations

from pathlib import Path

from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.init_github import GhInitGateway
from adapters.secret_gate import FileSecretGateStore
from adapters.session_init import InitProbePort, ReadOnlyGitRunner
from bootstrap.model import (
    AI_REVIEW_SECRET_NAME,
    AI_REVIEW_WORKFLOW_REL,
    LIFECYCLE_WORKFLOW_REL,
    LINT_WORKFLOW_REL,
    SECRET_MISSING_REASON,
)
from bootstrap.repository import SecretGateStore
from bootstrap.use_case import LocalInitProbe
from pythonlint.repository import CommandResult, CommandRunner


class LocalRepoReadiness:
    """Renders local Git Flow and AI review readiness sections from shared local facts."""

    LINT_WORKFLOW_REL = LINT_WORKFLOW_REL
    LIFECYCLE_WORKFLOW_REL = LIFECYCLE_WORKFLOW_REL
    AI_REVIEW_WORKFLOW_REL = AI_REVIEW_WORKFLOW_REL

    def __init__(
        self,
        runner: CommandRunner,
        root: Path | None = None,
        probe: InitProbePort | None = None,
        secret_gate: SecretGateStore | None = None,
    ) -> None:
        self.runner = runner
        self.root = (root if root is not None else Path.cwd()).expanduser()
        self.secret_gate: SecretGateStore = (
            secret_gate if secret_gate is not None else FileSecretGateStore.from_environment()
        )
        if probe is not None:
            self.probe = probe
        else:
            safe_runner = ReadOnlyGitRunner(runner)
            local_git = LocalInitGit(safe_runner, reader=LocalGitFlowGateway(safe_runner))
            self.probe = LocalInitProbe(local_git, LocalRepoFiles())

    def git(self, cwd: Path, *args: str) -> CommandResult:
        return self.runner.run(["git", "-C", str(cwd), *args], cwd=cwd)

    def lines(self) -> list[str]:
        start = self.root.resolve()
        snapshot = self.probe.inspect(start)
        is_git = snapshot.is_git_repo
        base = self._repo_root(start) if is_git else start

        if is_git:
            git_label = f"是（{base}）"
            branch_out = self.git(base, "symbolic-ref", "--short", "-q", "HEAD")
            if branch_out.returncode == 0 and branch_out.stdout.strip():
                branch_label = branch_out.stdout.decode("utf-8", errors="replace").strip()
            else:
                branch_label = "detached"
            develop_label = "存在" if snapshot.has_develop else "不存在"
        else:
            git_label = f"否（{start}）"
            branch_label = "无（非 git 仓库）"
            develop_label = "不存在"

        lint_label = "存在" if snapshot.has_lint_workflow else "不存在"
        life_label = "存在" if snapshot.has_lifecycle_workflow else "不存在"

        lines = [
            "本地 Git Flow readiness（纯本地只读探测）:",
            f"Git 仓库: {git_label}",
            f"当前分支: {branch_label}",
            f"本地 develop 分支: {develop_label}",
            f"{self.LINT_WORKFLOW_REL}: {lint_label}（工作树或本地 develop 树）",
            f"{self.LIFECYCLE_WORKFLOW_REL}: {life_label}（工作树或本地 develop 树）",
        ]
        if is_git and snapshot.is_ready:
            lines.append("仓库 git-flow 初始化状态: 已就绪（本地 develop 与两个标准 workflow 均存在）")
        elif not is_git:
            lines.append(
                "合规提示: 目标路径不是 git 仓库；请用 --root 指定目标仓库根目录，"
                "或在仓库内按 Git Flow 初始化本地 develop 分支与标准 workflow。"
            )
        else:
            missing: list[str] = []
            if not snapshot.has_develop:
                missing.append("本地 develop 分支")
            if not snapshot.has_lint_workflow:
                missing.append(self.LINT_WORKFLOW_REL)
            if not snapshot.has_lifecycle_workflow:
                missing.append(self.LIFECYCLE_WORKFLOW_REL)
            lines.append(
                f"合规提示: 仓库未就绪（缺少 {'、'.join(missing)}）；"
                "请通过 feature/issue-<N>-<slug> 分支与 PR（--base develop，禁止直推受保护分支）"
                "按 Git Flow 流程补齐 develop 分支和标准 workflow（可参见 /sagittarius:init）。"
            )

        lines.extend(self._ai_review_lines(is_git, base, snapshot.has_ai_review_workflow, snapshot.ai_review_asset_version))
        return lines

    def _ai_review_lines(
        self, is_git: bool, base: Path, has_ai: bool, ai_version: str | None
    ) -> list[str]:
        present_label = "存在" if has_ai else "不存在"
        lines = [
            "AI review 本地资产与启用状态（纯本地只读，未联网、不查远端 secret）:",
            f"{self.AI_REVIEW_WORKFLOW_REL}: {present_label}（工作树或本地 develop 树）",
        ]
        if ai_version is not None:
            lines.append(f"AI review 资产版本标记线索: {ai_version}")
        elif has_ai:
            lines.append(
                "AI review 资产版本标记线索: 已在本地树确认存在（仅本地 develop 树内存在时，"
                "白名单 cat-file -e 只确认存在性，版本标记在工作区文件中可读）"
            )
        else:
            lines.append("AI review 资产版本标记线索: 无（本地未发现 AI review workflow，可运行 init 补装）")

        repo_slug = self._resolve_repo_slug(base) if is_git else None
        reason = (
            self.secret_gate.disable_reason(repo_slug)
            if repo_slug is not None
            else None
        )
        if repo_slug is not None and self.secret_gate.is_secret_disabled(repo_slug):
            effective_reason = reason or SECRET_MISSING_REASON
            lines.append(
                f"AI review 本地禁用标记: 已设置（禁用原因: {effective_reason}，因缺 {AI_REVIEW_SECRET_NAME} secret 而由 init 写入）"
            )
            lines.append(
                f"AI review 启用指引: 请在 GitHub 仓库 Settings -> Secrets and variables -> Actions 自行配置 "
                f"{AI_REVIEW_SECRET_NAME}（切勿在对话粘贴 key）；配好 secret 后重跑 init 即可清除本地禁用标记并启用"
                f"（资产最新时零 PR 启用；因 {effective_reason} 暂停的既有评审循环仍需显式 resume）。"
            )
        else:
            lines.append(
                "AI review 本地禁用标记: 未设置（本地无 secret-missing 禁用标记；doctor 不联网查询远端 secret）"
            )
        return lines

    def _resolve_repo_slug(self, base: Path) -> str | None:
        result = self.git(base, "config", "--get-regexp", r"^remote\..*\.url$")
        if result.returncode != 0 or not result.stdout:
            return None
        urls: list[str] = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            _, sep, url = line.partition(" ")
            if sep and url.strip():
                urls.append(url.strip())
        return GhInitGateway(self.runner).resolve_repo(urls)

    def _repo_root(self, start: Path) -> Path:
        top = self.git(start, "rev-parse", "--show-toplevel")
        if top.returncode == 0 and top.stdout.strip():
            return Path(top.stdout.decode("utf-8", errors="replace").strip()).resolve()
        return start
