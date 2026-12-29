"""Read-only local repository git-flow readiness checks for the doctor command."""

from __future__ import annotations

from pathlib import Path

from pythonlint.repository import CommandResult, CommandRunner


class LocalRepoReadiness:
    """Inspects local git branch and standard workflow files without network or writes."""

    LINT_WORKFLOW_REL = ".github/workflows/git-flow-lint.yml"
    LIFECYCLE_WORKFLOW_REL = ".github/workflows/issue-branch-lifecycle.yml"

    def __init__(self, runner: CommandRunner, root: Path | None = None) -> None:
        self.runner = runner
        self.root = (root if root is not None else Path.cwd()).expanduser()

    def git(self, cwd: Path, *args: str) -> CommandResult:
        return self.runner.run(["git", "-C", str(cwd), *args], cwd=cwd)

    def lines(self) -> list[str]:
        start = self.root.resolve()
        top = self.git(start, "rev-parse", "--show-toplevel")
        is_git = top.returncode == 0 and bool(top.stdout.strip())
        if is_git:
            base = Path(top.stdout.decode("utf-8", errors="replace").strip()).resolve()
        else:
            base = start

        if is_git:
            git_label = f"是（{base}）"
            branch_out = self.git(base, "symbolic-ref", "--short", "-q", "HEAD")
            if branch_out.returncode == 0 and branch_out.stdout.strip():
                branch_label = branch_out.stdout.decode("utf-8", errors="replace").strip()
            else:
                branch_label = "detached"
            develop_label = (
                "存在"
                if self.git(base, "show-ref", "--verify", "--quiet", "refs/heads/develop").returncode == 0
                else "不存在"
            )
            has_develop = develop_label == "存在"
        else:
            git_label = f"否（{start}）"
            branch_label = "无（非 git 仓库）"
            develop_label = "不存在"
            has_develop = False

        lint_path = base / self.LINT_WORKFLOW_REL
        lifecycle_path = base / self.LIFECYCLE_WORKFLOW_REL
        has_lint = lint_path.is_file()
        has_life = lifecycle_path.is_file()
        lint_label = "存在" if has_lint else "不存在"
        life_label = "存在" if has_life else "不存在"

        lines = [
            f"Git 仓库: {git_label}",
            f"当前分支: {branch_label}",
            f"本地 develop 分支: {develop_label}",
            f"{self.LINT_WORKFLOW_REL}: {lint_label}",
            f"{self.LIFECYCLE_WORKFLOW_REL}: {life_label}",
        ]
        if is_git and has_develop and has_lint and has_life:
            lines.append("仓库 git-flow 初始化状态: 已就绪（本地 develop 与两个标准 workflow 均存在）")
        elif not is_git:
            lines.append(
                "合规提示: 目标路径不是 git 仓库；请用 --root 指定目标仓库根目录，"
                "或在仓库内按 Git Flow 初始化本地 develop 分支与标准 workflow。"
            )
        else:
            missing = []
            if not has_develop:
                missing.append("本地 develop 分支")
            if not has_lint:
                missing.append(self.LINT_WORKFLOW_REL)
            if not has_life:
                missing.append(self.LIFECYCLE_WORKFLOW_REL)
            lines.append(
                f"合规提示: 仓库未就绪（缺少 {'、'.join(missing)}）；"
                "请通过 feature/issue-<N>-<slug> 分支与 PR（--base develop，禁止直推受保护分支）"
                "按 Git Flow 流程补齐 develop 分支和标准 workflow（可参见 /sagittarius:init）。"
            )
        return lines
