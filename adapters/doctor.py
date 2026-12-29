"""Read-only local repository git-flow readiness checks for the doctor command."""

from __future__ import annotations

from pathlib import Path

from adapters.gitflow_git import LocalGitFlowGateway
from adapters.init_files import LocalRepoFiles
from adapters.init_git import LocalInitGit
from adapters.session_init import InitProbePort, ReadOnlyGitRunner
from bootstrap.model import LIFECYCLE_WORKFLOW_REL, LINT_WORKFLOW_REL
from bootstrap.use_case import LocalInitProbe
from pythonlint.repository import CommandResult, CommandRunner


class LocalRepoReadiness:
    """Renders local git-flow readiness lines from the shared LocalInitProbe snapshot."""

    LINT_WORKFLOW_REL = LINT_WORKFLOW_REL
    LIFECYCLE_WORKFLOW_REL = LIFECYCLE_WORKFLOW_REL

    def __init__(
        self,
        runner: CommandRunner,
        root: Path | None = None,
        probe: InitProbePort | None = None,
    ) -> None:
        self.runner = runner
        self.root = (root if root is not None else Path.cwd()).expanduser()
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
        return lines

    def _repo_root(self, start: Path) -> Path:
        top = self.git(start, "rev-parse", "--show-toplevel")
        if top.returncode == 0 and top.stdout.strip():
            return Path(top.stdout.decode("utf-8", errors="replace").strip()).resolve()
        return start
