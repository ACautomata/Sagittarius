"""Pure domain model and policy rules for Git Flow repository bootstrap.

Holds state invariants, permission/master-branch policies, asset path whitelist,
idempotent step planning, ruleset drift comparison, and actionable error remedies.
No subprocess, filesystem writes, network calls, or outer adapter imports.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bootstrap.repository import FlowGuard

INIT_ISSUE_MARKER = "<!-- sagittarius-init -->"
INIT_ISSUE_TITLE = "Initialize Sagittarius Git Flow"
DEVELOP_BRANCH = "develop"
REQUIRED_CHECK_NAME = "git-flow"
AI_REVIEW_CHECK_NAME = "AI review"
REQUIRED_CHECK_NAMES = (REQUIRED_CHECK_NAME, AI_REVIEW_CHECK_NAME)
MERGE_METHOD_SQUASH = "squash"
LINT_WORKFLOW_REL = ".github/workflows/git-flow-lint.yml"
LIFECYCLE_WORKFLOW_REL = ".github/workflows/issue-branch-lifecycle.yml"
AI_REVIEW_WORKFLOW_REL = ".github/workflows/claude-review.yml"
AI_REVIEW_SECRET_NAME = "ANTHROPIC_API_KEY"
SECRET_MISSING_REASON = "secret-missing"
LIFECYCLE_SCRIPT_REL = ".github/sagittarius/lifecycle.py"
ALLOWED_ASSET_PREFIXES = (".github/workflows/", ".github/sagittarius/")
FORBIDDEN_EXACT_PATHS = frozenset({
    "Makefile",
    "gitflow.toml",
    "python-rules.toml",
    "AGENTS.md",
    "CLAUDE.md",
    "REVIEW.md",
    ".claude/settings.json",
})
FORBIDDEN_PREFIXES = (".githooks/", "scripts/", ".claude/")
READONLY_RULESET_KEYS = frozenset({
    "id",
    "node_id",
    "created_at",
    "updated_at",
    "_links",
    "source",
    "source_type",
})
SAFE_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")

PERMISSION_GUIDANCE = (
    "所需 GitHub 权限说明：\n"
    "1) 建 issue、建分支、开 PR、合并 PR：需要仓库写权限（classic token `repo` scope；"
    "fine-grained token 需 `Contents: Read and write`、`Issues: Read and write`、"
    "`Pull requests: Read and write`）。\n"
    "2) 推送 `.github/workflows/` 文件：需要 `workflow` scope（classic token 勾选 `workflow`）"
    "或 fine-grained token 的 Workflows 写权限；缺 workflow scope 推送会报 HTTP 403，补齐后重跑 init 即可。\n"
    "3) 配置 `rulesets` 与修改 `delete_branch_on_merge`：需要仓库 admin/maintain 角色，"
    "或 fine-grained token 的 `Administration: Read and write` 权限。\n"
    "4) 未登录或 token 过期请先执行 `gh auth login`（或设置 `GH_TOKEN`）。"
    "注意 fine-grained token 通常不返回 `X-OAuth-Scopes` header，属正常现象，"
    "init 结合 `gh api` 的 permissions 字段与实际 API 响应判断权限。"
)
SECRET_PERMISSION_GUIDANCE = (
    "查询仓库 Actions secrets 名称列表（`gh secret list --json name`，只读名称、绝不读取 secret 值）失败。\n"
    "所需 GitHub 权限说明：查询 Actions secrets 列表需要仓库 admin 权限（classic token 需 `repo` scope），"
    "或 fine-grained personal access token 的 `Secrets: Read`（Repository permissions -> Secrets -> Read-only）权限。\n"
    "本次失败不会被当作「有 ANTHROPIC_API_KEY」也不会被当作「缺 ANTHROPIC_API_KEY」，不会伪造禁用标记。\n"
    "补齐权限后重跑 `init`；若仅需启用 AI review，请由仓库管理员在 GitHub Settings -> Secrets and variables -> Actions "
    "自行配置 `ANTHROPIC_API_KEY`（切勿在对话中粘贴 API key），或由仓库管理员补齐 `gh` 凭据的 secret 列表权限后重跑 init。"
)


class InitStage(StrEnum):
    PREFLIGHT = "preflight"
    DEVELOP = "develop"
    ISSUE = "issue"
    BRANCH = "branch"
    ASSETS = "assets"
    COMMIT = "commit"
    PUSH = "push"
    PULL_REQUEST = "pull-request"
    CHECKS = "checks"
    MERGE = "merge"
    LIFECYCLE = "lifecycle"
    SETTINGS = "settings"
    RULESETS = "rulesets"
    SYNC = "sync"
    DONE = "done"


class StepKind(StrEnum):
    PREPARE_BRANCH = "prepare-branch"
    WRITE_ASSETS = "write-assets"
    COMMIT_ASSETS = "commit-assets"
    PUSH_BRANCH = "push-branch"
    ENSURE_PULL_REQUEST = "ensure-pull-request"
    WAIT_REQUIRED_CHECK = "wait-required-check"
    MERGE_PULL_REQUEST = "merge-pull-request"
    SYNC_DEVELOP = "sync-develop"
    RUN_LIFECYCLE = "run-lifecycle"
    CONFIGURE_DELETE_ON_MERGE = "configure-delete-on-merge"
    ENSURE_RULESETS = "ensure-rulesets"
    FINALIZE_LOCAL = "finalize-local"


class PullRequestState(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    MERGED = "MERGED"


class CheckState(StrEnum):
    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    PENDING = "PENDING"


class BootstrapError(Exception):
    """Domain/init failure carrying stage and actionable remediation text."""

    def __init__(self, stage: InitStage, message: str, remedy: str = "") -> None:
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.remedy = remedy

    def format(self) -> str:
        text = f"[init:{self.stage.value}] {self.message}"
        if self.remedy:
            text += f"\n可操作修复建议: {self.remedy}"
        return text


class BootstrapUsageError(BootstrapError):
    """Invalid arguments or non-git target directory (CLI exit code 2)."""


class PortErrorKind(StrEnum):
    """Typed failure category produced by outer port adapters (never parsed from stderr in model)."""

    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    AUTH_REQUIRED = "auth_required"
    CONFLICT = "conflict"
    RATE_LIMIT = "rate_limit"
    OTHER = "other"

    @classmethod
    def from_status(cls, status_code: int | None) -> PortErrorKind:
        return {
            401: cls.AUTH_REQUIRED,
            403: cls.PERMISSION_DENIED,
            404: cls.NOT_FOUND,
            409: cls.CONFLICT,
            422: cls.CONFLICT,
            429: cls.RATE_LIMIT,
        }.get(status_code or 0, cls.OTHER)


class BootstrapPortError(Exception):
    """Raised by outer git/gh/files/runner adapters when a port operation fails."""

    def __init__(
        self,
        operation: str,
        detail: str,
        status_code: int | None = None,
        kind: PortErrorKind | None = None,
    ) -> None:
        super().__init__(f"{operation} failed: {detail}")
        self.operation = operation
        self.detail = detail
        self.status_code = status_code
        self.kind = kind if kind is not None else PortErrorKind.from_status(status_code)


@dataclass(frozen=True)
class LifecycleRequest:
    """Structured request for the local lifecycle run; outer adapter builds CLI argv."""

    checkout: Path
    script_rel: str
    pr_number: int
    repo: str
    root: Path
    python_executable: str = "python3"

    def __post_init__(self) -> None:
        if isinstance(self.pr_number, bool) or self.pr_number < 1:
            raise ValueError(f"PR number must be positive, got {self.pr_number}")
        pure = PurePosixPath(self.script_rel)
        if pure.is_absolute() or ".." in pure.parts:
            raise ValueError(f"invalid lifecycle script relative path: {self.script_rel!r}")
        script = self.checkout / self.script_rel
        if script.resolve() == self.checkout.resolve():
            raise ValueError(f"lifecycle script cannot be the checkout directory: {self.script_rel!r}")


@dataclass(frozen=True)
class InitOptions:
    root: Path
    timeout_seconds: int = 600
    confirm_master: bool = False
    poll_interval_seconds: float = 5.0
    python_executable: str = "python3"

    def __post_init__(self) -> None:
        if isinstance(self.timeout_seconds, bool) or self.timeout_seconds < 1:
            raise BootstrapUsageError(
                InitStage.PREFLIGHT,
                f"--timeout 必须是正整数秒数，收到 {self.timeout_seconds!r}",
            )
        if self.poll_interval_seconds < 0:
            raise BootstrapUsageError(
                InitStage.PREFLIGHT,
                f"poll_interval_seconds 不能为负，收到 {self.poll_interval_seconds!r}",
            )
        if not self.python_executable or not self.python_executable.strip():
            raise BootstrapUsageError(InitStage.PREFLIGHT, "python_executable 不能为空")


@dataclass(frozen=True)
class PermissionReport:
    push: bool
    admin: bool
    maintain: bool = False
    scopes: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class IssueInfo:
    number: int
    state: str
    url: str = ""

    def __post_init__(self) -> None:
        if self.number < 1:
            raise ValueError(f"issue number must be positive, got {self.number}")

    @property
    def is_closed(self) -> bool:
        return self.state.upper() == "CLOSED"


@dataclass(frozen=True)
class PullRequestInfo:
    number: int
    state: PullRequestState
    head: str = ""
    base: str = DEVELOP_BRANCH
    url: str = ""

    def __post_init__(self) -> None:
        if self.number < 1:
            raise ValueError(f"pull request number must be positive, got {self.number}")

    @property
    def is_merged(self) -> bool:
        return self.state == PullRequestState.MERGED

    def mark_merged(self) -> PullRequestInfo:
        """Domain transition to MERGED preserving identity and fields."""
        return replace(self, state=PullRequestState.MERGED)


@dataclass(frozen=True)
class CheckResult:
    outcome: CheckState
    detail: str = ""

    @property
    def passed(self) -> bool:
        return self.outcome == CheckState.SUCCESS


@dataclass(frozen=True)
class RulesetSummary:
    ruleset_id: int
    name: str


@dataclass(frozen=True)
class RulesetDetails:
    ruleset_id: int
    name: str
    body: Mapping[str, Any]


@dataclass(frozen=True)
class InitStep:
    kind: StepKind
    stage: InitStage
    label: str


@dataclass(frozen=True)
class LocalInitSnapshot:
    """Local init facts: workflow flags mean present in worktree OR local develop tree."""

    is_git_repo: bool
    has_develop: bool
    has_lint_workflow: bool
    has_lifecycle_workflow: bool
    has_ai_review_workflow: bool = False
    ai_review_asset_version: str | None = None

    @property
    def is_ready(self) -> bool:
        return (
            self.is_git_repo
            and self.has_develop
            and self.has_lint_workflow
            and self.has_lifecycle_workflow
        )


@dataclass
class RunContext:
    """Mutable per-run orchestration record shared by step handlers."""

    params: InitOptions
    root: Path
    repo: str
    base_branch: str
    default_sha: str
    issue: IssueInfo
    branch: str
    pull_request: PullRequestInfo | None = None
    worktree: Path | None = None
    asset_files: dict[str, str] = field(default_factory=dict)
    ai_review_secret_present: bool = True
    ai_review_on_default_branch: bool = True
    secret_disable_cleared: bool = False
    develop_created: bool = False
    remote_branch_present: bool = False
    merged_now: bool = False
    issue_created: bool = False
    pr_created: bool = False
    files_written: int = 0
    rulesets_created: list[str] = field(default_factory=list)
    rulesets_updated: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    steps_run: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class InitSummary:
    root: Path
    repo: str
    default_branch: str
    develop_created: bool
    issue_number: int
    branch: str
    pull_request_number: int
    pull_request_url: str
    merged_now: bool
    files_written: int
    rulesets_created: tuple[str, ...]
    rulesets_updated: tuple[str, ...]
    steps: tuple[str, ...]
    notes: tuple[str, ...]
    ai_review_workflow_deployed: bool = True
    ai_review_secret_present: bool = True
    ai_review_workflow_latest: bool = True
    ai_review_on_default_branch: bool = True
    secret_disable_cleared: bool = False

    @property
    def converged_without_merge(self) -> bool:
        return not self.merged_now

    @property
    def ai_review_enabled(self) -> bool:
        return (
            self.ai_review_workflow_deployed
            and self.ai_review_workflow_latest
            and self.ai_review_secret_present
        )

    def readiness_lines(self) -> list[str]:
        git_flow_line = "Git Flow readiness: 已就绪（develop 分支、git-flow-lint 与 issue-branch-lifecycle workflow 已收敛）"
        if not self.ai_review_workflow_deployed:
            ai_line = f"AI review readiness: 资产尚未部署（{AI_REVIEW_WORKFLOW_REL}）"
        else:
            state_label = "资产已部署且最新" if self.ai_review_workflow_latest else "资产已部署但内容过旧"
            if self.ai_review_secret_present:
                ai_line = (
                    f"AI review readiness: {state_label}（{AI_REVIEW_WORKFLOW_REL}），已启用"
                    "（ANTHROPIC_API_KEY secret 已存在；AI Reviewer 只读评审，本地修复由当前会话模型执行；"
                    "首轮评审不默认自动订阅后续 push，显式订阅可加 claude-review:auto label 或本地 review attach，"
                    "退订用 review stop）"
                )
            else:
                ai_line = (
                    f"AI review readiness: {state_label}（{AI_REVIEW_WORKFLOW_REL}），但因缺 ANTHROPIC_API_KEY secret 而禁用"
                    "（已在 CLAUDE_PLUGIN_DATA 写入按仓库禁用标记，远端 workflow 输出 disabled: secret-missing "
                    "annotation/summary/output 并以失败结束、不冒充评审通过，本地不启动评审循环。"
                    "请在 GitHub 仓库 Settings -> Secrets and variables -> Actions 自行配置 ANTHROPIC_API_KEY，"
                    "切勿在对话中粘贴 API key；配好 secret 后重跑 init 即可启用）"
                )
        lines = [git_flow_line, ai_line]
        if self.ai_review_workflow_deployed and not self.ai_review_on_default_branch:
            lines.append(
                f"默认分支提示: AI review workflow 已合入部署目标分支 {DEVELOP_BRANCH}，但尚未回流默认分支 {self.default_branch}；"
                "issue_comment 命令工作流（评论 @claude review always 订阅、@claude review stop 退订）只在默认分支执行 "
                ".github/workflows/claude-review.yml，待回流默认分支后按当前版本生效；回流前可用 claude-review:auto label "
                "或本地 review attach / review stop 显式管理订阅。"
            )
        return lines

    def format_lines(self) -> list[str]:
        lines = [
            f"init 完成: 仓库 {self.repo}（本地根 {self.root}）",
            f"默认分支: {self.default_branch}；远端 develop: {'本次从默认分支创建' if self.develop_created else '已存在'}",
            f"初始化 issue: #{self.issue_number}；分支: {self.branch}",
            f"PR: #{self.pull_request_number} {self.pull_request_url}（{'本次已 squash 合并' if self.merged_now else '复用已合并/既有 PR 幂等收敛'}）",
            f"本次写入资产文件数: {self.files_written}；rulesets 新建 {len(self.rulesets_created)} 个、更新 {len(self.rulesets_updated)} 个",
            *self.readiness_lines(),
            f"执行步骤: {', '.join(self.steps)}",
        ]
        if self.secret_disable_cleared:
            lines.append(
                "说明: 本次重跑确认 ANTHROPIC_API_KEY secret 已存在，已清除本地缺 secret 禁用标记（无空 PR 即启用）；"
                "此前因 secret-missing 暂停的既有评审循环不会被 init 自动改为修复中，仍需显式 resume 通过校验后继续。"
            )
        lines.extend(f"说明: {note}" for note in self.notes)
        lines.append("短期远端分支清理由生命周期脚本负责；本地未执行 push --delete 或 --delete-branch。")
        return lines


ProgressCallback = Callable[[InitStage, str], None]


class BootstrapPolicy:
    """Domain rules and idempotent plan computation for repository bootstrap."""

    def __init__(
        self,
        guard: FlowGuard,
        marker: str = INIT_ISSUE_MARKER,
        required_check_names: Sequence[str] = REQUIRED_CHECK_NAMES,
        develop_branch: str = DEVELOP_BRANCH,
    ) -> None:
        self.guard = guard
        self.marker = marker
        self.check_names = tuple(required_check_names)
        self.develop_branch = develop_branch

    def issue_marker(self) -> str:
        return self.marker

    def ai_review_workflow_path(self) -> str:
        return AI_REVIEW_WORKFLOW_REL

    def secret_name(self) -> str:
        return AI_REVIEW_SECRET_NAME

    def required_check_names(self) -> tuple[str, ...]:
        return self.check_names

    def develop_ref(self) -> str:
        return f"refs/heads/{self.develop_branch}"

    def feature_branch(self, issue_number: int) -> str:
        if issue_number < 1:
            raise ValueError(f"issue number must be positive, got {issue_number}")
        return f"feature/issue-{issue_number}-init"

    def issue_title(self) -> str:
        return INIT_ISSUE_TITLE

    def issue_body(self) -> str:
        return (
            f"{self.marker}\n"
            "This issue tracks automatic Sagittarius Git Flow initialization.\n\n"
            "Sagittarius will open a pull request into `develop` adding the git-flow lint "
            "workflow, issue/branch lifecycle workflow, read-only AI review workflow, and "
            "bundled runner scripts, then configure branch protection rulesets.\n"
        )

    def commit_message(self, issue_number: int) -> str:
        return f"feat(ci): initialize git flow workflows (#{issue_number})"

    def pr_title(self, issue_number: int) -> str:
        return self.commit_message(issue_number)

    def pr_body(self, issue_number: int) -> str:
        return (
            f"{self.marker}\n"
            "Initialize Sagittarius Git Flow CI workflows, read-only AI review workflow, "
            "lifecycle runners, and protection rulesets.\n\n"
            f"Closes #{issue_number}\n"
        )

    def permission_guidance(self) -> str:
        return PERMISSION_GUIDANCE

    def verify_permissions(self, report: PermissionReport) -> None:
        if not report.push:
            detail = report.detail or "repository permissions.push is false"
            raise BootstrapError(
                InitStage.PREFLIGHT,
                f"当前 GitHub 凭据对目标仓库没有写权限（{detail}）",
                remedy=self.permission_guidance(),
            )

    def confirm_default_branch(self, default_branch: str, confirm_master: bool) -> str:
        cleaned = default_branch.strip()
        if not cleaned:
            raise BootstrapError(
                InitStage.PREFLIGHT,
                "远端未返回默认分支名称，无法确定 develop 起点",
                remedy="在 GitHub 仓库 Settings -> Branches 确认默认分支存在后重试。",
            )
        if cleaned == "master" and not confirm_master:
            raise BootstrapError(
                InitStage.PREFLIGHT,
                "远端默认分支为 `master`。Sagittarius 不会擅自把 `master` 改名为 `main`，也不会强建远端 `main`。",
                remedy=(
                    "请先向用户说明：确认后将让 `master` 扮演 main 角色（从 master 的最新 commit 创建 develop，"
                    "feature PR 仍合入 develop），征得用户确认后加 `--confirm-master` 重新运行 "
                    "`python3 \"${CLAUDE_PLUGIN_ROOT}/cli.py\" init --confirm-master`。"
                ),
            )
        return cleaned

    def require_git_root(self, start: Path, top_level: Path | None) -> Path:
        if top_level is None:
            raise BootstrapUsageError(
                InitStage.PREFLIGHT,
                f"目标路径不在 git 仓库内: {start}",
                remedy="使用 `--root <git仓库路径>` 指定一个已存在的 git 仓库目录（或在仓库内运行）。",
            )
        return top_level

    def require_github_repo(self, repo: str | None) -> str:
        if not repo or "/" not in repo:
            raise BootstrapError(
                InitStage.PREFLIGHT,
                "目标 git 仓库的 remote 不是 GitHub 仓库；init 需要 GitHub 来建 issue/PR、远端 develop ref 和 rulesets，绝不静默跳过",
                remedy="确认存在指向 github.com 的 remote（例如 `git remote add origin https://github.com/<owner>/<repo>.git`）。",
            )
        return repo

    def needs_develop_ref(self, develop_sha: str | None) -> bool:
        return develop_sha is None or not develop_sha.strip()

    def already_initialized_on_remote(
        self,
        develop_created: bool,
        has_lint_on_target: bool,
        has_lifecycle_on_target: bool,
        ai_review_current: bool = False,
    ) -> bool:
        """Remote short-circuit allowed only when Git Flow and latest AI review are on develop."""
        del develop_created
        return has_lint_on_target and has_lifecycle_on_target and ai_review_current

    def ai_review_asset_is_current(self, remote_content: str | None, expected_content: str) -> bool:
        """Byte-exact freshness of AI review workflow against rendered target asset."""
        return remote_content is not None and remote_content == expected_content

    def select_open_issue(self, candidates: Sequence[IssueInfo]) -> IssueInfo | None:
        """Prefer highest-numbered OPEN marker issue; closed historical issues are never reused for PRs."""
        open_issues = [item for item in candidates if item.state.upper() == "OPEN"]
        if not open_issues:
            return None
        return max(open_issues, key=lambda item: item.number)

    def select_files_to_update(
        self,
        target_files: Mapping[str, str],
        existing_on_develop: Collection[str],
        ai_review_current: bool,
    ) -> dict[str, str]:
        """Select only missing Git Flow files and missing/outdated AI review workflow."""
        existing = set(existing_on_develop)
        selected: dict[str, str] = {}
        for rel, content in target_files.items():
            if rel == AI_REVIEW_WORKFLOW_REL:
                if not ai_review_current:
                    selected[rel] = content
            elif rel not in existing:
                selected[rel] = content
        return selected

    def select_issue(self, candidates: Sequence[IssueInfo]) -> IssueInfo | None:
        """Prefer an OPEN marker issue, then the newest (highest number)."""
        if not candidates:
            return None
        return min(candidates, key=lambda item: (0 if item.state.upper() == "OPEN" else 1, -item.number))

    def select_pull_request(self, candidates: Sequence[PullRequestInfo]) -> PullRequestInfo | None:
        """Prefer OPEN, then MERGED, then CLOSED; break ties by newest number."""
        if not candidates:
            return None
        rank = {
            PullRequestState.OPEN: 0,
            PullRequestState.MERGED: 1,
            PullRequestState.CLOSED: 2,
        }
        return min(candidates, key=lambda pr: (rank.get(pr.state, 3), -pr.number))

    def target_assets(self, files: Mapping[str, str], main_role_branch: str) -> dict[str, str]:
        """Render init target files, mapping main-role branch lines when role is not `main`."""
        result = dict(files)
        if main_role_branch == "main":
            return result
        if not SAFE_BRANCH_NAME_RE.fullmatch(main_role_branch):
            raise ValueError(f"invalid main role branch name: {main_role_branch!r}")
        for rel in (LINT_WORKFLOW_REL, LIFECYCLE_WORKFLOW_REL):
            if rel not in result:
                continue
            lines = []
            for line in result[rel].splitlines(keepends=True):
                stripped = line.strip()
                if stripped == "branches: [main, develop]":
                    indent = line[: len(line) - len(line.lstrip())]
                    ending = "\n" if line.endswith("\n") else ""
                    lines.append(f"{indent}branches: [{main_role_branch}, develop]{ending}")
                else:
                    lines.append(line)
            result[rel] = "".join(lines)
        return result

    def check_asset_paths(self, files: Mapping[str, str], require_lifecycle: bool = True) -> None:
        for rel in files:
            pure = PurePosixPath(rel)
            if pure.is_absolute() or ".." in pure.parts or rel.startswith("/") or "\\" in rel:
                raise BootstrapError(
                    InitStage.ASSETS, f"资产相对路径不合法（越界或绝对路径）: {rel!r}"
                )
            if rel in FORBIDDEN_EXACT_PATHS or any(rel.startswith(p) for p in FORBIDDEN_PREFIXES):
                raise BootstrapError(
                    InitStage.ASSETS,
                    f"禁止向目标仓库写入非 CI 资产路径: {rel}",
                    remedy="init 只能写 .github/workflows/ 与 .github/sagittarius/ 下的 CI 文件。",
                )
            if not any(rel.startswith(prefix) for prefix in ALLOWED_ASSET_PREFIXES):
                raise BootstrapError(
                    InitStage.ASSETS,
                    f"资产路径不在允许目录（.github/workflows/、.github/sagittarius/）内: {rel}",
                )
        if require_lifecycle and LIFECYCLE_SCRIPT_REL not in files:
            raise BootstrapError(
                InitStage.ASSETS,
                f"资产目录缺少生命周期入口 {LIFECYCLE_SCRIPT_REL}，无法保证合并后本地补跑",
            )

    def verify_guard(self, problems: Sequence[str], stage: InitStage, action: str) -> None:
        if problems:
            raise BootstrapError(
                stage,
                f"init 生成的 {action} 未通过插件自身 Git Flow 规则自洽门禁: " + "; ".join(problems),
                remedy="检查生成的分支名、commit message、PR base/head/body 或 merge method 是否符合 git-flow 规则。",
            )

    def verify_branch(self, branch: str, stage: InitStage) -> None:
        self.verify_guard(self.guard.check_branch(branch), stage, f"branch {branch}")

    def verify_commit(self, branch: str, message: str, stage: InitStage) -> None:
        self.verify_guard(
            self.guard.check_commit(branch, message), stage, f"commit on {branch}"
        )

    def verify_push(self, branch: str, stage: InitStage) -> None:
        self.verify_guard(self.guard.check_push(branch, branch), stage, f"push {branch}")

    def verify_pull_request(self, head: str, base: str, body: str, stage: InitStage) -> None:
        self.verify_guard(
            self.guard.check_pull_request(head, base, body), stage, f"PR {head}->{base}"
        )

    def verify_merge(
        self, head: str, base: str, method: str, delete_branch: bool, stage: InitStage
    ) -> None:
        self.verify_guard(
            self.guard.check_merge(head, base, method, delete_branch),
            stage,
            f"merge {head}->{base} ({method})",
        )

    def lifecycle_needed(self, issue: IssueInfo, remote_branch_present: bool) -> bool:
        return (not issue.is_closed) or remote_branch_present

    def plan_steps(
        self,
        issue: IssueInfo,
        pull_request: PullRequestInfo | None,
        remote_branch_present: bool,
        needs_asset_update: bool = False,
    ) -> list[InitStep]:
        steps: list[InitStep] = []
        pr_merged = (not needs_asset_update) and pull_request is not None and pull_request.is_merged
        if not pr_merged:
            steps.extend([
                InitStep(StepKind.PREPARE_BRANCH, InitStage.BRANCH, "准备 feature/issue 分支（基于最新 origin/develop）"),
                InitStep(StepKind.WRITE_ASSETS, InitStage.ASSETS, "写入 CI workflows 与 runner 资产（仅允许目录）"),
                InitStep(StepKind.COMMIT_ASSETS, InitStage.COMMIT, "Conventional Commit 提交资产"),
                InitStep(StepKind.PUSH_BRANCH, InitStage.PUSH, "推送 feature 分支（不带删除标志）"),
                InitStep(StepKind.ENSURE_PULL_REQUEST, InitStage.PULL_REQUEST, "创建或复用到 develop 的 PR（Closes #N）"),
                InitStep(
                    StepKind.WAIT_REQUIRED_CHECK,
                    InitStage.CHECKS,
                    f"等待必需状态检查 {'、'.join(self.check_names)} 通过",
                ),
                InitStep(StepKind.MERGE_PULL_REQUEST, InitStage.MERGE, "squash 合并 PR（不加 --delete-branch）"),
            ])
        need_lifecycle = self.lifecycle_needed(issue, remote_branch_present)
        if not pr_merged or need_lifecycle:
            steps.append(InitStep(StepKind.SYNC_DEVELOP, InitStage.SYNC, "fetch 并同步本地 develop 引用"))
        if need_lifecycle:
            steps.append(InitStep(StepKind.RUN_LIFECYCLE, InitStage.LIFECYCLE, "本地补跑生命周期脚本补关 issue 并清理远端短期分支"))
        steps.extend([
            InitStep(StepKind.CONFIGURE_DELETE_ON_MERGE, InitStage.SETTINGS, "幂等设置 delete_branch_on_merge=false"),
            InitStep(StepKind.ENSURE_RULESETS, InitStage.RULESETS, "创建或更新保护 rulesets（按 name 幂等）"),
            InitStep(StepKind.FINALIZE_LOCAL, InitStage.SYNC, "最终同步本地 develop 并清理临时 worktree"),
        ])
        return steps

    def reuse_pull_request(self, pull_request: PullRequestInfo | None) -> bool:
        return pull_request is not None and pull_request.state == PullRequestState.OPEN

    def assert_check_passed(self, result: CheckResult, check_name: str | None = None) -> None:
        name = check_name if check_name is not None else self.check_names[0]
        if result.passed:
            return
        if result.outcome == CheckState.FAILURE:
            raise BootstrapError(
                InitStage.CHECKS,
                f"必需状态检查 {name} 失败: {result.detail}",
                remedy=(
                    f"在 GitHub PR 的 Checks 页查看 `{name}` 失败日志并修复分支/commit/PR body 规则或 AI review 失败问题；"
                    "修复后重跑 `init` 会复用同一 issue、分支与 PR（或在 PR 上重跑失败 workflow 后重跑 init），"
                    "不会重复创建 issue 或 PR。"
                ),
            )
        raise BootstrapError(
            InitStage.CHECKS,
            f"等待必需状态检查 {name} 超时 (timeout): {result.detail}",
            remedy="确认仓库 GitHub Actions 已启用且 workflow 正常排队运行；可增大 `--timeout` 秒数后重跑 init（幂等）。",
        )

    def lifecycle_request(
        self,
        checkout: Path,
        script_rel: str,
        pr_number: int,
        repo: str,
        root: Path,
        python_executable: str,
    ) -> LifecycleRequest:
        return LifecycleRequest(
            checkout=checkout,
            script_rel=script_rel,
            pr_number=pr_number,
            repo=repo,
            root=root,
            python_executable=python_executable,
        )

    def match_ruleset_id(self, name: str, summaries: Sequence[RulesetSummary]) -> int | None:
        for item in summaries:
            if item.name == name:
                return item.ruleset_id
        return None

    def ruleset_needs_update(
        self, existing_body: Mapping[str, Any], target_body: Mapping[str, Any]
    ) -> bool:
        if not isinstance(target_body, Mapping) or not isinstance(existing_body, Mapping):
            return True
        return self._strip_metadata(dict(existing_body)) != self._strip_metadata(dict(target_body))

    def _strip_metadata(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                key: self._strip_metadata(val)
                for key, val in value.items()
                if key not in READONLY_RULESET_KEYS
            }
        if isinstance(value, list):
            return [self._strip_metadata(item) for item in value]
        return value

    def classify_port_error(self, stage: InitStage, error: BootstrapPortError) -> BootstrapError:
        text = f"{error.operation}: {error.detail}".strip()
        kind = error.kind
        guidance_parts: list[str] = []
        if stage == InitStage.PUSH and kind == PortErrorKind.PERMISSION_DENIED:
            guidance_parts.append(
                "推送 `.github/workflows/` 变更失败：若是 classic token 请补 `workflow` scope，"
                "fine-grained token 请确认 Workflows/Contents 写权限；"
            )
        if stage in (InitStage.RULESETS, InitStage.SETTINGS):
            guidance_parts.append(
                "仓库 rulesets 与 `delete_branch_on_merge` 配置需要 admin/maintain 权限，"
                "或 fine-grained token 的 `Administration: Read and write` 权限（HTTP 403/404 时尤其检查此项）；"
            )
        if error.operation.startswith("gh secret list"):
            guidance_parts.append(SECRET_PERMISSION_GUIDANCE + "\n")
        if kind == PortErrorKind.AUTH_REQUIRED:
            guidance_parts.append("请先运行 `gh auth login` 完成 GitHub CLI 登录并确认账号有目标仓库访问权；")
        full_guidance = self.permission_guidance() if guidance_parts else ""
        remedy = "".join(guidance_parts)
        if full_guidance:
            remedy += "\n" + full_guidance if remedy else full_guidance
        remedy = remedy or "请查看上方原始错误输出，修复对应 git/gh 远端或网络问题后重跑 init（幂等可重入，不重复建 issue/PR）。"
        return BootstrapError(
            stage,
            f"{text}\nstatus_code={error.status_code}" if error.status_code is not None else text,
            remedy=remedy,
        )
