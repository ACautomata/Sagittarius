"""Pure domain model for the Sagittarius AI review loop.

Owns the review loop state machine, PauseReason vocabulary, strict Review Ledger
source/decoding rules, finding classification (Important / Nit / Pre-existing),
convergence and round-budget rules, and review-standard snapshot rules.

No subprocess, filesystem, network, sibling inner package, or adapter imports.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

SUMMARY_MARKER = "<!-- claude-review-summary:v1 -->"
LEDGER_MARKER_PREFIX = "claude-review-ledger:v1:"
LEDGER_MARKER_RE = re.compile(r"<!--\s*claude-review-ledger:v1:([^\r\n<>]*?)\s*-->")
BASE64URL_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}")
REVIEW_ERROR_SIGNAL_RE = re.compile(
    r"(?:^\s*(?:review_verdict|verdict|review_status|评审结论|评审结果)\s*[:：]\s*error\b|claude-review-error)",
    re.IGNORECASE | re.MULTILINE,
)
ACTION_RUN_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+"
)
SUBSCRIPTION_LABEL = "claude-review:auto"
ALWAYS_COMMAND = "@claude review always"
STOP_COMMAND = "@claude review stop"
REVIEW_COMMAND = "@claude review"
REVIEW_INIT_MARKER = "<!-- sagittarius-init -->"
REQUIRED_CHECK_NAME = "git-flow"
DEFAULT_MAX_ROUNDS = 3
DEFAULT_MAX_NITS = 5
DEFAULT_MODEL_VARIABLE = "SAGITTARIUS_REVIEW_MODEL"
DEFAULT_REVIEW_MODEL = "claude-fable-5-2"
DEFAULT_BOT_LOGIN = "github-actions[bot]"
RULES_FILE_NAME = "REVIEW.md"
ABSENT_RULES_FINGERPRINT = "absent"
WAIT_BUDGET_SECONDS = 30 * 60
SEGMENT_BUDGET_SECONDS = 540
MAX_PROCESSED_TOOL_USES = 256
PENDING_CHECK_MIN_INTERVAL_SECONDS = 60.0
PENDING_RETENTION_SECONDS = 24 * 3600
PENDING_INACTIVITY_NOTICE_SECONDS = 60 * 60
SESSION_CLOSED_COST_NOTICE = (
    "本地自动化已暂停，远端评审订阅仍保留，后续推送仍可能产生 Anthropic API 费用；"
    "如需彻底停止请用 `review stop` 或在 GitHub 评论 `@claude review stop`"
)
PR_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?$"
)
GITHUB_REMOTE_RE = re.compile(
    r"^(?:https?://github\.com[:/]|ssh://(?:[^@/]+@)?github\.com[:/]|git@github\.com:)"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CLOSED_FINDING_STATES = frozenset({"resolved", "closed", "fixed", "dismissed", "wontfix", "outdated"})


class SecretRedactor:
    """Domain rule for masking tokens/secrets from any human-readable output or error text."""

    PATTERNS = (
        (re.compile(r"gh[pousr]_[A-Za-z0-9]{6,}"), "gh_[REDACTED]"),
        (re.compile(r"sk-ant-[A-Za-z0-9_-]{6,}"), "sk-ant-[REDACTED]"),
        (re.compile(r"\bsk-[A-Za-z0-9]{12,}\b"), "sk-[REDACTED]"),
        (re.compile(r"(x-access-token:)[^@\s]+"), r"\1[REDACTED]"),
        (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]+", re.IGNORECASE), r"\1[REDACTED]"),
        (
            re.compile(r"((?:token|password|secret|api[_-]?key)\s*[=:]\s*[\"']?)([^\s\"']+)", re.IGNORECASE),
            r"\1[REDACTED]",
        ),
    )

    def redact(self, text: str) -> str:
        result = text or ""
        for pattern, replacement in self.PATTERNS:
            result = pattern.sub(replacement, result)
        return result


class LoopStatus(StrEnum):
    PENDING = "pending"
    WATCHING = "watching"
    FIXING = "fixing"
    PAUSED = "paused"
    CONVERGED = "converged"
    STOPPED = "stopped"
    CLOSED = "closed"
    MERGED = "merged"

    @property
    def is_terminal(self) -> bool:
        return self in {LoopStatus.CONVERGED, LoopStatus.STOPPED, LoopStatus.CLOSED, LoopStatus.MERGED}

    @property
    def occupies_slot(self) -> bool:
        return not self.is_terminal

    def label_zh(self) -> str:
        labels = {
            LoopStatus.PENDING: "待就绪（draft PR，未建立持续订阅）",
            LoopStatus.WATCHING: "评审等待中（已订阅/等待当前 head 新 Ledger）",
            LoopStatus.FIXING: "本地修复中（当前会话执行一轮 Important 修复）",
            LoopStatus.PAUSED: "暂停（保留全部状态，只有显式 resume 并校验通过才能继续）",
            LoopStatus.CONVERGED: "已收敛终态（最新 head 的 Review Ledger converged）",
            LoopStatus.STOPPED: "已停止终态（本地自动化已终结并释放槽位）",
            LoopStatus.CLOSED: "已关闭终态（PR closed，本地自动化终结）",
            LoopStatus.MERGED: "已合并终态（PR merged，本地自动化终结）",
        }
        return labels[self]


class PauseReason(StrEnum):
    DIRTY_WORKTREE = "dirty-worktree"
    UNKNOWN_HEAD = "unknown-head"
    HUMAN_REVIEW = "human-review"
    MERGE_CONFLICT = "merge-conflict"
    NEEDS_REBASE = "needs-rebase"
    VERIFICATION_MISSING = "verification-missing"
    VERIFICATION_FAILED = "verification-failed"
    REVIEW_STANDARD_CHANGED = "review-standard-changed"
    EXTERNAL_UNSUBSCRIBE = "external-unsubscribe"
    REMOTE_STOP = "remote-stop"
    ESCALATED = "escalated"
    REVIEW_TIMEOUT = "review-timeout"
    REMOTE_REVIEW_ERROR = "remote-review-error"
    NETWORK_ERROR = "network-error"
    BRANCH_MISMATCH = "branch-mismatch"
    WORKSPACE_MISMATCH = "workspace-mismatch"
    SESSION_CLOSED = "session-closed"
    CONVERTED_TO_DRAFT = "converted-to-draft"
    SUPERSEDED_BY_ATTACH = "superseded-by-attach"
    SECRET_MISSING = "secret-missing"
    COMMAND_PERMISSION_DENIED = "command-permission-denied"
    IMPORTANT_AMBIGUOUS = "important-ambiguous"
    INVALID_FIX_FILES = "invalid-fix-files"
    INTERNAL_ERROR = "internal-error"

    def label_zh(self) -> str:
        labels = {
            PauseReason.DIRTY_WORKTREE: "工作区存在未提交改动（不 stash、不覆盖用户现场）",
            PauseReason.UNKNOWN_HEAD: "本地或远端出现预期外的 head SHA（用户/其他会话/bot 新提交）",
            PauseReason.HUMAN_REVIEW: "人工评审修改要求、CHANGES_REQUESTED、反对或歧义评论",
            PauseReason.MERGE_CONFLICT: "PR 与 base 分支存在合并冲突（不自动 merge base）",
            PauseReason.NEEDS_REBASE: "远端分支保护要求先同步/rebase（不自动改写历史）",
            PauseReason.VERIFICATION_MISSING: "找不到可识别的仓库原生验证方式（未提交未推送）",
            PauseReason.VERIFICATION_FAILED: "原生测试/静态检查失败（保留未提交现场，绝不推送）",
            PauseReason.REVIEW_STANDARD_CHANGED: "远端评审标准变化（Action SHA / 评审模型 / REVIEW.md 指纹漂移）",
            PauseReason.EXTERNAL_UNSUBSCRIBE: "外部取消订阅（label 被移除或 Ledger unsubscribed）",
            PauseReason.REMOTE_STOP: "远端收到 stop 停止指令（不自动逆转）",
            PauseReason.ESCALATED: "Ledger 进入 escalated（轮次上限或 A→B→A 震荡，绝不自动重置）",
            PauseReason.REVIEW_TIMEOUT: "当前 head 累计 30 分钟无新 Review Ledger（评审等待超时）",
            PauseReason.REMOTE_REVIEW_ERROR: "远端评审以 error 结束（不自动重发评审命令或重复计费）",
            PauseReason.NETWORK_ERROR: "只读网络请求持续超时、连接中断或 HTTP 5xx，有界退避重试后仍失败（等待显式恢复）",
            PauseReason.BRANCH_MISMATCH: "当前分支与记录的 PR head / 映射分支不一致（或 detached HEAD）",
            PauseReason.WORKSPACE_MISMATCH: "当前 worktree / 仓库路径与记录不一致",
            PauseReason.SESSION_CLOSED: "会话已关闭（本地暂停，保留远端只读订阅，仍可能产生 API 费用）",
            PauseReason.CONVERTED_TO_DRAFT: "PR 由 ready 转为 draft（暂停本地等待与推送）",
            PauseReason.SUPERSEDED_BY_ATTACH: "被显式 attach 的新 PR 接管（旧循环本地暂停，远端订阅保留）",
            PauseReason.SECRET_MISSING: "仓库缺少 ANTHROPIC_API_KEY secret，AI review 被禁用（配好后重跑 init 并显式 resume）",
            PauseReason.COMMAND_PERMISSION_DENIED: "评论命令作者缺少 write/maintain/admin 权限，订阅命令未生效",
            PauseReason.IMPORTANT_AMBIGUOUS: "存在含义歧义或相互冲突的开放 Important（需暂停确认，绝不盲目照改）",
            PauseReason.INVALID_FIX_FILES: "显式修复文件列表为空、越出仓库或为禁止/视觉路径（零提交零推送）",
            PauseReason.INTERNAL_ERROR: "钩子内部异常或无法确认安全性（已保守停止自动写，需人工检查并显式 resume）",
        }
        return labels[self]


class LedgerStatus(StrEnum):
    ACTIVE = "active"
    CONVERGED = "converged"
    ESCALATED = "escalated"
    UNSUBSCRIBED = "unsubscribed"


class LedgerFreshness(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    MISSING = "missing"

    def label_zh(self) -> str:
        labels = {
            LedgerFreshness.CURRENT: "当前评审（对应当前 head）",
            LedgerFreshness.STALE: "过期评审（评审 head 与当前或本地预期 head 不一致，不驱动修复）",
            LedgerFreshness.MISSING: "无有效 Review Ledger",
        }
        return labels[self]


class FindingSeverity(StrEnum):
    IMPORTANT = "Important"
    NIT = "Nit"
    PRE_EXISTING = "Pre-existing"

    @classmethod
    def from_raw(cls, value: object) -> FindingSeverity | None:
        if not isinstance(value, str):
            return None
        norm = value.strip().lower().replace("_", "-").replace(" ", "")
        if norm == "important":
            return cls.IMPORTANT
        if norm == "nit":
            return cls.NIT
        if norm in {"pre-existing", "preexisting"}:
            return cls.PRE_EXISTING
        return None


class ReviewError(Exception):
    """Domain or validation failure (CLI exit code 1)."""

    def __init__(self, message: str) -> None:
        super().__init__(SecretRedactor().redact(message))
        self.message = SecretRedactor().redact(message)


class ReviewUsageError(ReviewError):
    """Invalid CLI arguments or non-git --root path (CLI exit code 2)."""


class ReviewStateCorruptedError(ReviewError):
    """Persisted loop state is unreadable or invalid; never overwrite it blindly."""


class ReviewPortErrorKind(StrEnum):
    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    AUTH_REQUIRED = "auth_required"
    CONFLICT = "conflict"
    RATE_LIMIT = "rate_limit"
    TRANSIENT = "transient"
    OTHER = "other"

    @classmethod
    def from_status(cls, status_code: int | None) -> ReviewPortErrorKind:
        code = status_code or 0
        if code == 408 or 500 <= code < 600:
            return cls.TRANSIENT
        return {
            401: cls.AUTH_REQUIRED,
            403: cls.PERMISSION_DENIED,
            404: cls.NOT_FOUND,
            409: cls.CONFLICT,
            422: cls.CONFLICT,
            429: cls.RATE_LIMIT,
        }.get(code, cls.OTHER)


class ReviewPortError(ReviewError):
    """Outer adapter failure carrying typed kind and redacted detail."""

    def __init__(
        self,
        operation: str,
        detail: str,
        status_code: int | None = None,
        kind: ReviewPortErrorKind | None = None,
    ) -> None:
        clean = SecretRedactor().redact(detail)
        super().__init__(f"{operation}: {clean}")
        self.operation = operation
        self.detail = clean
        self.status_code = status_code
        self.kind = kind if kind is not None else ReviewPortErrorKind.from_status(status_code)


@dataclass(frozen=True)
class IssueComment:
    id: int
    author: str
    body: str
    url: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class ReviewIdentity:
    viewer_login: str
    bot_login: str = DEFAULT_BOT_LOGIN

    def trusted_logins(self) -> frozenset[str]:
        return frozenset({x for x in (self.viewer_login, self.bot_login) if x})

    def accepts(self, login: str) -> bool:
        return bool(login) and login in self.trusted_logins()


@dataclass(frozen=True)
class Finding:
    severity: FindingSeverity | None
    summary: str
    path: str = ""
    line: int | None = None
    fingerprint: str = ""
    is_open: bool = True
    ambiguous: bool = False
    conflicting: bool = False

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> Finding:
        severity = FindingSeverity.from_raw(
            raw.get("severity") or raw.get("category") or raw.get("priority") or raw.get("kind")
        )
        summary = ""
        for key in ("summary", "title", "message", "description", "body", "detail"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                summary = val.strip()
                break
        path = ""
        for key in ("path", "file", "file_path"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                path = val.strip()
                break
        line_raw = raw.get("line", raw.get("start_line"))
        line = line_raw if type(line_raw) is int else None
        fp_raw = raw.get("fingerprint", raw.get("id", ""))
        fingerprint = str(fp_raw) if isinstance(fp_raw, (str, int)) and not isinstance(fp_raw, bool) else ""
        state_raw = raw.get("status", raw.get("state"))
        closed_by_state = isinstance(state_raw, str) and state_raw.strip().lower() in CLOSED_FINDING_STATES
        is_open = not (raw.get("resolved") is True or raw.get("is_resolved") is True or raw.get("open") is False or closed_by_state)
        ambiguous = raw.get("ambiguous") is True or raw.get("unclear") is True
        conflicting = raw.get("conflicting") is True or raw.get("conflict") is True
        return cls(
            severity=severity,
            summary=summary,
            path=path,
            line=line,
            fingerprint=fingerprint,
            is_open=is_open,
            ambiguous=ambiguous,
            conflicting=conflicting,
        )

    @property
    def is_actionable(self) -> bool:
        return (
            self.severity == FindingSeverity.IMPORTANT
            and self.is_open
            and not self.ambiguous
            and not self.conflicting
        )

    @property
    def needs_confirmation(self) -> bool:
        return self.severity == FindingSeverity.IMPORTANT and self.is_open and (self.ambiguous or self.conflicting)

    @property
    def location(self) -> str:
        if self.path and self.line is not None:
            return f"{self.path}:{self.line}"
        return self.path

    def brief(self, max_length: int = 160) -> str:
        text = " ".join(self.summary.split()) or self.fingerprint or "(无摘要)"
        if len(text) > max_length:
            return text[: max_length - 1] + "…"
        return text


@dataclass(frozen=True)
class FindingClassification:
    open_important: tuple[Finding, ...] = ()
    actionable_important: tuple[Finding, ...] = ()
    ambiguous_important: tuple[Finding, ...] = ()
    nits: tuple[Finding, ...] = ()
    nit_total: int = 0
    pre_existing: tuple[Finding, ...] = ()

    @property
    def open_important_count(self) -> int:
        return len(self.open_important)

    @property
    def actionable_count(self) -> int:
        return len(self.actionable_important)

    @property
    def ambiguous_count(self) -> int:
        return len(self.ambiguous_important)

    @property
    def nit_display_count(self) -> int:
        return len(self.nits)

    @property
    def pre_existing_count(self) -> int:
        return len(self.pre_existing)

    @property
    def requires_confirmation(self) -> bool:
        return bool(self.ambiguous_important)


@dataclass(frozen=True)
class ReviewLedger:
    version: int
    round: int
    last_reviewed_head_sha: str
    status: LedgerStatus
    findings: tuple[Finding, ...] = ()
    review_rules_sha: str = ""
    author_login: str = ""
    comment_id: int = 0
    comment_url: str = ""
    content_fingerprint: str = ""
    verdict: str = ""

    def freshness_for(self, remote_head: str, expected_head: str | None = None) -> LedgerFreshness:
        if self.last_reviewed_head_sha != remote_head:
            return LedgerFreshness.STALE
        if expected_head is not None and self.last_reviewed_head_sha != expected_head:
            return LedgerFreshness.STALE
        return LedgerFreshness.CURRENT

    def is_converged_for(self, remote_head: str, expected_head: str | None = None) -> bool:
        return (
            self.status == LedgerStatus.CONVERGED
            and self.freshness_for(remote_head, expected_head) == LedgerFreshness.CURRENT
        )

    def classify(self, max_nits: int = DEFAULT_MAX_NITS) -> FindingClassification:
        open_important = tuple(
            f for f in self.findings if f.severity == FindingSeverity.IMPORTANT and f.is_open
        )
        actionable = tuple(f for f in open_important if f.is_actionable)
        ambiguous = tuple(f for f in open_important if f.needs_confirmation)
        all_nits = tuple(f for f in self.findings if f.severity == FindingSeverity.NIT)
        pre_existing = tuple(f for f in self.findings if f.severity == FindingSeverity.PRE_EXISTING)
        return FindingClassification(
            open_important=open_important,
            actionable_important=actionable,
            ambiguous_important=ambiguous,
            nits=all_nits[:max(0, max_nits)],
            nit_total=len(all_nits),
            pre_existing=pre_existing,
        )


class LedgerCodec:
    """Strict decoder for Action-authored sticky Review Ledger hidden markers."""

    def select_sticky_comment(
        self, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> IssueComment | None:
        candidates = [
            c for c in comments if c.body.startswith(SUMMARY_MARKER) and identity.accepts(c.author)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda c: (c.id, c.updated_at))

    def decode_from_comments(
        self, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> ReviewLedger | None:
        sticky = self.select_sticky_comment(comments, identity)
        if sticky is None:
            return None
        ledger = self.decode_body(sticky.body)
        if ledger is None:
            return None
        return replace(ledger, author_login=sticky.author, comment_id=sticky.id, comment_url=sticky.url)

    def decode_body(self, body: str) -> ReviewLedger | None:
        matches = LEDGER_MARKER_RE.findall(body or "")
        if not matches:
            return None
        token = matches[-1].strip()
        if not BASE64URL_TOKEN_RE.fullmatch(token):
            return None
        padded = token + ("=" * (-len(token) % 4))
        try:
            raw_bytes = base64.b64decode(padded, altchars=b"-_", validate=True)
            text = raw_bytes.decode("utf-8")
            data = json.loads(text)
        except (ValueError, UnicodeDecodeError):
            return None
        return self.ledger_from_mapping(data, token)

    def ledger_from_mapping(self, data: Any, token: str) -> ReviewLedger | None:
        if not isinstance(data, dict):
            return None
        version = data.get("version")
        if type(version) is not int or version != 1:
            return None
        round_no = data.get("round")
        if type(round_no) is not int or round_no < 1:
            return None
        head_sha = data.get("last_reviewed_head_sha")
        if not isinstance(head_sha, str) or not head_sha or len(head_sha) > 128:
            return None
        if any(ch.isspace() or ord(ch) < 32 for ch in head_sha):
            return None
        status_raw = data.get("status")
        if not isinstance(status_raw, str):
            return None
        try:
            status = LedgerStatus(status_raw)
        except ValueError:
            return None
        findings_raw = data.get("findings", [])
        if not isinstance(findings_raw, list) or not all(isinstance(it, dict) for it in findings_raw):
            return None
        findings = tuple(Finding.from_mapping(it) for it in findings_raw)
        review_rules_sha = data.get("review_rules_sha")
        rules_str = review_rules_sha if isinstance(review_rules_sha, str) else ""
        verdict_raw = data.get("verdict", data.get("review_verdict", ""))
        verdict_str = verdict_raw.strip() if isinstance(verdict_raw, str) else ""
        return ReviewLedger(
            version=version,
            round=round_no,
            last_reviewed_head_sha=head_sha,
            status=status,
            findings=findings,
            review_rules_sha=rules_str,
            content_fingerprint=hashlib.sha256(token.encode("ascii")).hexdigest(),
            verdict=verdict_str,
        )


@dataclass(frozen=True)
class ReviewAssetInfo:
    action_repo: str
    action_sha: str
    default_review_model: str
    review_model_variable: str = DEFAULT_MODEL_VARIABLE


@dataclass(frozen=True)
class ReviewStandardSnapshot:
    action_sha: str
    review_model: str
    rules_fingerprint: str

    def diff(self, other: ReviewStandardSnapshot) -> tuple[str, ...]:
        changed: list[str] = []
        if self.action_sha != other.action_sha:
            changed.append("action_sha")
        if self.review_model != other.review_model:
            changed.append("review_model")
        if self.rules_fingerprint != other.rules_fingerprint:
            changed.append("rules_fingerprint")
        return tuple(changed)

    def to_dict(self) -> dict[str, str]:
        return {
            "action_sha": self.action_sha,
            "review_model": self.review_model,
            "rules_fingerprint": self.rules_fingerprint,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReviewStandardSnapshot:
        if not isinstance(raw, Mapping):
            raise ValueError("standard_snapshot must be an object")
        values: list[str] = []
        for key in ("action_sha", "review_model", "rules_fingerprint"):
            val = raw.get(key)
            if not isinstance(val, str):
                raise ValueError(f"standard_snapshot.{key} must be a string")
            values.append(val)
        return cls(action_sha=values[0], review_model=values[1], rules_fingerprint=values[2])


@dataclass(frozen=True)
class LedgerAssessment:
    has_ledger: bool
    freshness: LedgerFreshness
    converged: bool
    escalated: bool
    round_limit_reached: bool
    needs_confirmation: bool
    can_drive_fix: bool
    max_rounds: int
    classification: FindingClassification
    max_nits: int = DEFAULT_MAX_NITS

    def verdict_zh(self) -> str:
        if self.converged:
            return "已收敛（当前 head 对应 Review Ledger status=converged）"
        if not self.has_ledger:
            return "未收敛（无有效 Review Ledger；绝不依据 check 绿色或 exit 0 判通过）"
        if self.freshness == LedgerFreshness.STALE:
            return "未收敛（过期评审：Ledger head 与当前/预期 head 不一致，不驱动修复）"
        if self.escalated:
            return "未收敛（Ledger escalated 升级态，含轮次上限或 A→B→A 震荡可能；绝不自动重置预算）"
        if self.round_limit_reached:
            return f"未收敛（已达 {self.max_rounds} 轮上限且仍有 open Important，需人工显式处理）"
        if self.needs_confirmation:
            return "未收敛（存在含义歧义或与他人冲突的开放 Important，需暂停确认而非强行修改）"
        return "未收敛（当前 head 尚无 status=converged 的 Review Ledger）"


class ReviewPolicy:
    """Domain rules for Ledger assessment, model override, and standard snapshots."""

    def __init__(
        self,
        subscription_label: str = SUBSCRIPTION_LABEL,
        required_check_name: str = REQUIRED_CHECK_NAME,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        max_nits: int = DEFAULT_MAX_NITS,
        model_variable: str = DEFAULT_MODEL_VARIABLE,
        rules_file_name: str = RULES_FILE_NAME,
        bot_login: str = DEFAULT_BOT_LOGIN,
        wait_budget_seconds: int = WAIT_BUDGET_SECONDS,
    ) -> None:
        self.subscription_label_name = subscription_label
        self.required_check_name = required_check_name
        self.max_rounds = max_rounds
        self.max_nits = max_nits
        self.model_variable_name = model_variable
        self.rules_file_name = rules_file_name
        self.bot_login = bot_login
        self.wait_budget_seconds = wait_budget_seconds
        self.status_rules = StatusDomainRules(subscription_label, required_check_name)

    def assess_ledger(
        self, ledger: ReviewLedger | None, remote_head: str, expected_head: str | None
    ) -> LedgerAssessment:
        if ledger is None:
            return LedgerAssessment(
                has_ledger=False,
                freshness=LedgerFreshness.MISSING,
                converged=False,
                escalated=False,
                round_limit_reached=False,
                needs_confirmation=False,
                can_drive_fix=False,
                max_rounds=self.max_rounds,
                classification=FindingClassification(),
                max_nits=self.max_nits,
            )
        classification = ledger.classify(max_nits=self.max_nits)
        fresh = ledger.freshness_for(remote_head, expected_head)
        converged = ledger.is_converged_for(remote_head, expected_head)
        escalated = ledger.status == LedgerStatus.ESCALATED
        cap_reached = ledger.round >= self.max_rounds and classification.open_important_count > 0
        can_fix = (
            fresh == LedgerFreshness.CURRENT
            and ledger.status == LedgerStatus.ACTIVE
            and classification.actionable_count > 0
            and not classification.requires_confirmation
            and not escalated
            and not cap_reached
        )
        return LedgerAssessment(
            has_ledger=True,
            freshness=fresh,
            converged=converged,
            escalated=escalated,
            round_limit_reached=cap_reached,
            needs_confirmation=classification.requires_confirmation,
            can_drive_fix=can_fix,
            max_rounds=self.max_rounds,
            classification=classification,
            max_nits=self.max_nits,
        )

    def effective_model(self, override: str | None, default_model: str) -> str:
        if override and override.strip():
            return override.strip()
        return default_model

    def rules_fingerprint(self, rules_text: str | None) -> str:
        if rules_text is None:
            return ABSENT_RULES_FINGERPRINT
        return hashlib.sha256(rules_text.encode("utf-8")).hexdigest()

    def build_snapshot(
        self,
        action_sha: str,
        model_override: str | None,
        default_model: str,
        rules_text: str | None,
    ) -> ReviewStandardSnapshot:
        return ReviewStandardSnapshot(
            action_sha=action_sha,
            review_model=self.effective_model(model_override, default_model),
            rules_fingerprint=self.rules_fingerprint(rules_text),
        )

    def resolve_repo(self, remote_urls: Sequence[str]) -> str | None:
        for url in remote_urls:
            match = GITHUB_REMOTE_RE.match(url.strip())
            if match:
                return f"{match.group(1)}/{match.group(2)}"
        return None

    def partition_checks(self, checks: Sequence[CheckItem]) -> tuple[tuple[CheckItem, ...], tuple[CheckItem, ...]]:
        return self.status_rules.partition_checks(checks)

    def activity_overview(
        self,
        reviews: Sequence[ReviewSummary],
        threads: Sequence[ReviewThread],
        identity: ReviewIdentity,
    ) -> ReviewActivityOverview:
        return self.status_rules.activity_overview(reviews, threads, identity)

    def check_context(
        self,
        loop: ReviewLoop | None,
        session_id: str,
        worktree_root: Path,
        current_branch: str | None,
        local_head: str | None,
        remote_head: str,
    ) -> ContextConsistency:
        return self.status_rules.check_context(loop, session_id, worktree_root, current_branch, local_head, remote_head)

    def resolve_query_target(
        self,
        snapshot: LoopStoreSnapshot,
        session_id: str,
        selector: str | None,
        origin_repo: str | None,
        worktree_root: Path,
        current_branch: str | None,
    ) -> ResolvedTarget:
        return self.status_rules.resolve_query_target(snapshot, session_id, selector, origin_repo, worktree_root, current_branch)

    def merge_overview_lines(
        self,
        pr: ReviewPr,
        required_checks: Sequence[CheckItem],
        other_checks: Sequence[CheckItem],
        activity: ReviewActivityOverview,
    ) -> list[str]:
        return self.status_rules.merge_overview_lines(pr, required_checks, other_checks, activity)


@dataclass
class ReviewLoop:
    """Local cursor cache and state machine for one (root session, PR) review loop.

    Holds only cursor metadata and loop lifecycle state; never stores findings lists
    or locally recomputed pass/fail conclusions. Transition guards live on methods.
    """

    session_id: str
    repo: str
    repo_root: str
    worktree: str
    pr_number: int
    head_branch: str
    base_branch: str
    head_sha: str
    created_at: float
    updated_at: float
    status: LoopStatus = LoopStatus.PENDING
    pr_url: str = ""
    local_branch: str = ""
    agent_id: str = ""
    pause_reason: PauseReason | None = None
    cursor_round: int = 0
    cursor_head_sha: str = ""
    cursor_generation: int = 0
    cursor_fingerprint: str = ""
    notified_pause_reason: str = ""
    subscription_requested: bool = False
    external_stop_detected: bool = False
    wait_started_at: float | None = None
    wait_deadline_at: float | None = None
    lease_id: str = ""
    lease_generation: int = 0
    standard_snapshot: ReviewStandardSnapshot | None = None
    processed_tool_use_ids: tuple[str, ...] = ()
    acknowledged_ledger_fingerprint: str = ""
    acknowledged_stop_comment_ids: tuple[int, ...] = ()
    last_lightweight_check_at: float | None = None

    @property
    def loop_key(self) -> str:
        return f"{self.session_id}#{self.pr_number}"

    @property
    def is_terminal(self) -> bool:
        return self.status.is_terminal

    @property
    def occupies_slot(self) -> bool:
        return self.status.occupies_slot

    @property
    def can_watch(self) -> bool:
        return self.status == LoopStatus.WATCHING

    @property
    def can_resume(self) -> bool:
        return self.status in (
            LoopStatus.PENDING,
            LoopStatus.PAUSED,
            LoopStatus.CONVERGED,
            LoopStatus.STOPPED,
            LoopStatus.CLOSED,
            LoopStatus.MERGED,
        )

    def is_acknowledged_ledger(self, ledger: ReviewLedger | None) -> bool:
        return (
            ledger is not None
            and bool(self.acknowledged_ledger_fingerprint)
            and ledger.content_fingerprint == self.acknowledged_ledger_fingerprint
        )

    def prepare_label_repair(self, now: float) -> bool:
        """Prepare verified non-subscribed state so shared subscription use case restores label."""

        if not self.can_resume:
            return False
        self.status = LoopStatus.PENDING
        self.pause_reason = None
        self.external_stop_detected = False
        self.subscription_requested = False
        self.updated_at = now
        self.revoke_lease()
        return True

    def complete_resume(
        self,
        head_sha: str,
        snapshot: ReviewStandardSnapshot,
        now: float,
        wait_budget_seconds: float = WAIT_BUDGET_SECONDS,
        ledger: ReviewLedger | None = None,
        trigger_review: bool = False,
        stop_comment_ids: Sequence[int] = (),
    ) -> bool:
        """Enter watching from a verified resumable state after explicit resume."""

        if not self.can_resume and self.status != LoopStatus.WATCHING:
            return False
        if not head_sha:
            return False
        head_changed = self.head_sha != head_sha
        self.head_sha = head_sha
        self.acknowledged_stop_comment_ids = tuple(stop_comment_ids)[-32:]
        if head_changed or trigger_review:
            self.cursor_round = 0
            self.cursor_head_sha = ""
            self.cursor_fingerprint = ""
            self.cursor_generation += 1
            self.acknowledged_ledger_fingerprint = (
                ledger.content_fingerprint
                if trigger_review and ledger is not None and ledger.last_reviewed_head_sha == head_sha
                else ""
            )
        else:
            self.acknowledged_ledger_fingerprint = ""
            if ledger is not None and ledger.last_reviewed_head_sha == head_sha:
                if ledger.classify().open_important_count > 0:
                    self.cursor_round = 0
                    self.cursor_head_sha = ""
                    self.cursor_fingerprint = ""
                    self.cursor_generation += 1
                else:
                    self.advance_cursor(ledger, now, int(wait_budget_seconds))
        self.status = LoopStatus.WATCHING
        self.pause_reason = None
        self.notified_pause_reason = ""
        self.external_stop_detected = False
        self.subscription_requested = True
        self.standard_snapshot = snapshot
        self.updated_at = now
        self.revoke_lease()
        self.wait_started_at = now
        self.wait_deadline_at = now + wait_budget_seconds
        return True

    def start_watching(self, now: float, wait_budget_seconds: int = WAIT_BUDGET_SECONDS) -> bool:
        if self.status not in (LoopStatus.PENDING, LoopStatus.WATCHING):
            return False
        self.status = LoopStatus.WATCHING
        self.pause_reason = None
        self.updated_at = now
        if self.wait_started_at is None or self.wait_deadline_at is None:
            self.wait_started_at = now
            self.wait_deadline_at = now + wait_budget_seconds
        return True

    def begin_fixing(self, now: float) -> bool:
        if self.status != LoopStatus.WATCHING:
            return False
        self.status = LoopStatus.FIXING
        self.updated_at = now
        return True

    def finish_fixing(
        self, new_head: str, now: float, wait_budget_seconds: int = WAIT_BUDGET_SECONDS
    ) -> bool:
        if self.status != LoopStatus.FIXING or not new_head or new_head == self.head_sha:
            return False
        self.head_sha = new_head
        self.status = LoopStatus.WATCHING
        self.pause_reason = None
        self.cursor_head_sha = ""
        self.cursor_fingerprint = ""
        self.cursor_generation += 1
        self.notified_pause_reason = ""
        self.wait_started_at = now
        self.wait_deadline_at = now + wait_budget_seconds
        self.updated_at = now
        self.revoke_lease()
        return True

    def pause(self, reason: PauseReason, now: float) -> bool:
        if self.is_terminal:
            return False
        if self.status == LoopStatus.PAUSED and self.pause_reason == reason:
            return True
        self.status = LoopStatus.PAUSED
        self.pause_reason = reason
        self.updated_at = now
        self.revoke_lease()
        return True

    def resume_to(
        self,
        target: LoopStatus,
        now: float,
        context_verified: bool,
        explicit: bool = True,
        wait_budget_seconds: int = WAIT_BUDGET_SECONDS,
    ) -> bool:
        if not explicit or not context_verified:
            return False
        if target not in (LoopStatus.PENDING, LoopStatus.WATCHING):
            return False
        if self.status not in (
            LoopStatus.PAUSED,
            LoopStatus.CONVERGED,
            LoopStatus.STOPPED,
            LoopStatus.CLOSED,
            LoopStatus.MERGED,
        ):
            return False
        self.status = target
        self.pause_reason = None
        self.notified_pause_reason = ""
        self.updated_at = now
        self.revoke_lease()
        if target == LoopStatus.WATCHING:
            self.wait_started_at = now
            self.wait_deadline_at = now + wait_budget_seconds
        else:
            self.wait_started_at = None
            self.wait_deadline_at = None
        return True

    def mark_converged(self, now: float) -> bool:
        if self.is_terminal:
            return False
        self.status = LoopStatus.CONVERGED
        self.pause_reason = None
        self.updated_at = now
        self.revoke_lease()
        return True

    def stop(self, now: float) -> bool:
        if self.status == LoopStatus.STOPPED:
            return True
        if self.is_terminal:
            return False
        self.status = LoopStatus.STOPPED
        self.pause_reason = None
        self.updated_at = now
        self.revoke_lease()
        return True

    def close(self, merged: bool, now: float) -> bool:
        if self.is_terminal:
            return False
        self.status = LoopStatus.MERGED if merged else LoopStatus.CLOSED
        self.pause_reason = None
        self.updated_at = now
        self.revoke_lease()
        return True

    def align_head(
        self,
        new_head: str,
        now: float,
        expected_old: str | None = None,
        wait_budget_seconds: int = WAIT_BUDGET_SECONDS,
    ) -> bool:
        if self.is_terminal or not new_head or new_head == self.head_sha:
            return False
        if expected_old is not None and self.head_sha != expected_old:
            return False
        self.head_sha = new_head
        self.wait_started_at = now
        self.wait_deadline_at = now + wait_budget_seconds
        self.updated_at = now
        return True

    def advance_cursor(
        self, ledger: ReviewLedger, now: float, wait_budget_seconds: int = WAIT_BUDGET_SECONDS
    ) -> bool:
        if ledger.last_reviewed_head_sha != self.head_sha:
            return False
        if (
            self.cursor_round == ledger.round
            and self.cursor_head_sha == ledger.last_reviewed_head_sha
            and self.cursor_fingerprint == ledger.content_fingerprint
        ):
            return False
        self.cursor_round = ledger.round
        self.cursor_head_sha = ledger.last_reviewed_head_sha
        self.cursor_fingerprint = ledger.content_fingerprint
        self.acknowledged_ledger_fingerprint = ""
        self.cursor_generation += 1
        self.wait_started_at = now
        self.wait_deadline_at = now + wait_budget_seconds
        self.updated_at = now
        return True

    def revoke_lease(self) -> None:
        self.lease_id = ""
        self.lease_generation += 1

    def end_session(self, now: float) -> bool:
        """SessionEnd cleanup: pause local loop, revoke lease generation, never touch remote."""
        if self.is_terminal:
            return False
        if self.status in (LoopStatus.PENDING, LoopStatus.WATCHING, LoopStatus.FIXING):
            self.status = LoopStatus.PAUSED
            self.pause_reason = PauseReason.SESSION_CLOSED
            self.wait_started_at = None
            self.wait_deadline_at = None
        self.revoke_lease()
        self.updated_at = now
        return True

    def should_lightweight_check(
        self,
        now: float,
        min_interval_seconds: float = PENDING_CHECK_MIN_INTERVAL_SECONDS,
        tool_use_id: str = "",
    ) -> bool:
        if self.is_terminal or self.external_stop_detected or self.status != LoopStatus.PENDING:
            return False
        clean_tool = tool_use_id.strip()
        if clean_tool and clean_tool in self.processed_tool_use_ids:
            return False
        if self.last_lightweight_check_at is not None and now - self.last_lightweight_check_at < min_interval_seconds:
            return False
        return True

    def note_lightweight_check(self, now: float, tool_use_id: str = "") -> None:
        self.last_lightweight_check_at = now
        if tool_use_id.strip():
            self.record_tool_use(tool_use_id.strip())
        self.updated_at = now

    def align_pending_head(self, new_head: str, now: float) -> bool:
        if self.status != LoopStatus.PENDING or not new_head:
            return False
        if new_head != self.head_sha:
            self.head_sha = new_head
            self.cursor_round = 0
            self.cursor_head_sha = ""
            self.cursor_fingerprint = ""
            self.cursor_generation += 1
        self.updated_at = now
        return True

    def request_subscription(self, now: float) -> bool:
        """Record durable subscription intent exactly once (dedup marker for `always`)."""

        if self.is_terminal or self.external_stop_detected or self.status == LoopStatus.PAUSED:
            return False
        if self.subscription_requested:
            return False
        self.subscription_requested = True
        self.updated_at = now
        return True

    def note_subscription_comment_rejected(self, now: float) -> None:
        """Clear unfulfilled intent only when the server definitively rejected the comment."""

        if not self.is_terminal:
            self.subscription_requested = False
            self.updated_at = now

    def prepare_for_attach(
        self,
        pr_url: str,
        head_branch: str,
        local_branch: str,
        base_branch: str,
        head_sha: str,
        now: float,
        standard_snapshot: ReviewStandardSnapshot | None = None,
        worktree: str = "",
        repo_root: str = "",
    ) -> bool:
        """Bind verified PR/worktree context to this loop after explicit attach validation."""

        if not head_sha or not head_branch or not local_branch or not base_branch:
            return False
        if self.status not in (LoopStatus.PENDING, LoopStatus.WATCHING):
            if not self.resume_to(LoopStatus.PENDING, now, context_verified=True, explicit=True):
                return False
        head_changed = self.head_sha != head_sha
        self.pr_url = pr_url
        self.head_branch = head_branch
        self.local_branch = local_branch
        self.base_branch = base_branch
        self.head_sha = head_sha
        if worktree:
            self.worktree = worktree
        if repo_root:
            self.repo_root = repo_root
        if standard_snapshot is not None:
            self.standard_snapshot = standard_snapshot
        if head_changed or self.wait_deadline_at is None:
            self.wait_started_at = now if self.status == LoopStatus.WATCHING else None
            self.wait_deadline_at = (now + WAIT_BUDGET_SECONDS) if self.status == LoopStatus.WATCHING else None
        self.updated_at = now
        return True

    @classmethod
    def for_attach(
        cls,
        session_id: str,
        repo: str,
        worktree: str,
        pr: ReviewPr,
        local_branch: str,
        now: float,
        standard_snapshot: ReviewStandardSnapshot | None = None,
        agent_id: str = "",
    ) -> ReviewLoop:
        """Factory for a freshly attached loop; always starts in `pending` before subscription."""

        return cls(
            session_id=session_id,
            repo=repo,
            repo_root=worktree,
            worktree=worktree,
            pr_number=pr.number,
            head_branch=pr.head_branch,
            base_branch=pr.base_branch,
            head_sha=pr.head_sha,
            created_at=now,
            updated_at=now,
            status=LoopStatus.PENDING,
            pr_url=pr.url,
            local_branch=local_branch,
            agent_id=agent_id,
            standard_snapshot=standard_snapshot,
        )

    def acquire_lease(self, lease_id: str, now: float) -> bool:
        if not self.can_watch or not lease_id:
            return False
        if self.lease_id and self.lease_id != lease_id:
            return False
        if self.lease_id != lease_id:
            self.lease_id = lease_id
            self.lease_generation += 1
        self.updated_at = now
        return True

    def lease_valid(self, lease_id: str, generation: int) -> bool:
        return (
            self.can_watch
            and bool(lease_id)
            and self.lease_id == lease_id
            and self.lease_generation == generation
        )

    def should_notify_pause(self) -> bool:
        return (
            self.status == LoopStatus.PAUSED
            and self.pause_reason is not None
            and self.notified_pause_reason != self.pause_reason.value
        )

    def mark_pause_notified(self, reason: PauseReason, now: float) -> bool:
        if self.pause_reason != reason or self.notified_pause_reason == reason.value:
            return False
        self.notified_pause_reason = reason.value
        self.updated_at = now
        return True

    def wait_timed_out(self, now: float) -> bool:
        return self.wait_deadline_at is not None and now >= self.wait_deadline_at

    def record_tool_use(self, tool_use_id: str, limit: int = MAX_PROCESSED_TOOL_USES) -> bool:
        if not tool_use_id or tool_use_id in self.processed_tool_use_ids:
            return False
        items = (*self.processed_tool_use_ids, tool_use_id)[-max(1, limit):]
        self.processed_tool_use_ids = tuple(items)
        return True

    def record_agent_source(self, agent_id: str, now: float) -> None:
        if agent_id:
            self.agent_id = agent_id
        self.updated_at = now

    def ensure_wait_window(self, now: float, wait_budget_seconds: int = WAIT_BUDGET_SECONDS) -> bool:
        if self.wait_started_at is not None and self.wait_deadline_at is not None:
            return False
        self.wait_started_at = now
        self.wait_deadline_at = now + wait_budget_seconds
        self.updated_at = now
        return True

    def can_accept_waiter(self, session_id: str, wait_generation: int | None = None) -> bool:
        if not session_id or self.session_id != session_id:
            return False
        if not self.can_watch or self.external_stop_detected:
            return False
        if wait_generation is not None:
            return self.lease_id == "" and self.lease_generation == wait_generation
        return True

    def claim_wait_lease(
        self,
        lease_id: str,
        now: float,
        expected_wait_generation: int | None = None,
        wait_budget_seconds: int = WAIT_BUDGET_SECONDS,
    ) -> bool:
        if not lease_id or not self.can_watch or self.external_stop_detected:
            return False
        if expected_wait_generation is not None and (
            self.lease_id != "" or self.lease_generation != expected_wait_generation
        ):
            return False
        self.lease_id = lease_id
        self.lease_generation += 1
        self.ensure_wait_window(now, wait_budget_seconds)
        self.updated_at = now
        return True

    def handoff_wait_lease(self, lease_id: str, generation: int, now: float) -> int | None:
        if not self.lease_valid(lease_id, generation):
            return None
        self.revoke_lease()
        self.updated_at = now
        return self.lease_generation

    def release_wait_lease(self, lease_id: str, generation: int, now: float) -> bool:
        if not self.lease_valid(lease_id, generation):
            return False
        self.revoke_lease()
        self.updated_at = now
        return True

    def has_new_current_ledger(self, ledger: ReviewLedger | None) -> bool:
        if ledger is None or ledger.last_reviewed_head_sha != self.head_sha:
            return False
        if self.cursor_head_sha != ledger.last_reviewed_head_sha:
            return True
        return ledger.round > self.cursor_round

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "repo": self.repo,
            "repo_root": self.repo_root,
            "worktree": self.worktree,
            "pr_number": self.pr_number,
            "pr_url": self.pr_url,
            "head_branch": self.head_branch,
            "local_branch": self.local_branch,
            "base_branch": self.base_branch,
            "head_sha": self.head_sha,
            "status": self.status.value,
            "pause_reason": self.pause_reason.value if self.pause_reason is not None else None,
            "cursor_round": self.cursor_round,
            "cursor_head_sha": self.cursor_head_sha,
            "cursor_generation": self.cursor_generation,
            "cursor_fingerprint": self.cursor_fingerprint,
            "notified_pause_reason": self.notified_pause_reason,
            "subscription_requested": self.subscription_requested,
            "external_stop_detected": self.external_stop_detected,
            "wait_started_at": self.wait_started_at,
            "wait_deadline_at": self.wait_deadline_at,
            "lease_id": self.lease_id,
            "lease_generation": self.lease_generation,
            "standard_snapshot": self.standard_snapshot.to_dict() if self.standard_snapshot else None,
            "processed_tool_use_ids": list(self.processed_tool_use_ids),
            "acknowledged_ledger_fingerprint": self.acknowledged_ledger_fingerprint,
            "acknowledged_stop_comment_ids": list(self.acknowledged_stop_comment_ids),
            "last_lightweight_check_at": self.last_lightweight_check_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReviewLoop:
        if not isinstance(raw, Mapping):
            raise ValueError("ReviewLoop record must be a JSON object")
        str_keys = (
            "session_id",
            "agent_id",
            "repo",
            "repo_root",
            "worktree",
            "pr_url",
            "head_branch",
            "local_branch",
            "base_branch",
            "head_sha",
            "cursor_head_sha",
            "cursor_fingerprint",
            "notified_pause_reason",
            "lease_id",
        )
        for key in str_keys:
            if not isinstance(raw.get(key), str):
                raise ValueError(f"ReviewLoop.{key} must be a string")
        for key in ("session_id", "repo", "repo_root", "worktree", "head_branch", "base_branch", "head_sha"):
            if not str(raw[key]).strip():
                raise ValueError(f"ReviewLoop.{key} must not be empty")
        for key in ("pr_number", "cursor_round", "cursor_generation", "lease_generation"):
            if type(raw.get(key)) is not int:
                raise ValueError(f"ReviewLoop.{key} must be an int")
        if int(raw["pr_number"]) < 1 or int(raw["cursor_round"]) < 0:
            raise ValueError("pr_number must be >= 1 and cursor_round >= 0")
        if int(raw["cursor_generation"]) < 0 or int(raw["lease_generation"]) < 0:
            raise ValueError("generations must be >= 0")
        for key in ("subscription_requested", "external_stop_detected"):
            if not isinstance(raw.get(key), bool):
                raise ValueError(f"ReviewLoop.{key} must be a bool")
        for key in ("created_at", "updated_at"):
            val = raw.get(key)
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"ReviewLoop.{key} must be a number")
        for key in ("wait_started_at", "wait_deadline_at", "last_lightweight_check_at"):
            val = raw.get(key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float))):
                raise ValueError(f"ReviewLoop.{key} must be a number or null")
        tool_ids = raw.get("processed_tool_use_ids")
        if not isinstance(tool_ids, list) or not all(isinstance(t, str) for t in tool_ids):
            raise ValueError("processed_tool_use_ids must be a string list")
        ack_fp = raw.get("acknowledged_ledger_fingerprint", "")
        if not isinstance(ack_fp, str):
            raise ValueError("acknowledged_ledger_fingerprint must be a string")
        ack_stop_raw = raw.get("acknowledged_stop_comment_ids", [])
        if not isinstance(ack_stop_raw, list) or not all(type(x) is int for x in ack_stop_raw):
            raise ValueError("acknowledged_stop_comment_ids must be an int list")
        status = LoopStatus(raw["status"])
        pause_raw = raw.get("pause_reason")
        pause_reason = None if pause_raw is None else PauseReason(pause_raw)
        snap_raw = raw.get("standard_snapshot")
        snapshot = None if snap_raw is None else ReviewStandardSnapshot.from_dict(snap_raw)
        created_at = float(raw["created_at"])
        updated_at = float(raw["updated_at"])
        ws = raw["wait_started_at"]
        wd = raw["wait_deadline_at"]
        llc = raw.get("last_lightweight_check_at")
        return cls(
            session_id=str(raw["session_id"]),
            repo=str(raw["repo"]),
            repo_root=str(raw["repo_root"]),
            worktree=str(raw["worktree"]),
            pr_number=int(raw["pr_number"]),
            head_branch=str(raw["head_branch"]),
            base_branch=str(raw["base_branch"]),
            head_sha=str(raw["head_sha"]),
            created_at=created_at,
            updated_at=updated_at,
            status=status,
            pr_url=str(raw["pr_url"]),
            local_branch=str(raw["local_branch"]),
            agent_id=str(raw["agent_id"]),
            pause_reason=pause_reason,
            cursor_round=int(raw["cursor_round"]),
            cursor_head_sha=str(raw["cursor_head_sha"]),
            cursor_generation=int(raw["cursor_generation"]),
            cursor_fingerprint=str(raw["cursor_fingerprint"]),
            notified_pause_reason=str(raw["notified_pause_reason"]),
            subscription_requested=bool(raw["subscription_requested"]),
            external_stop_detected=bool(raw["external_stop_detected"]),
            wait_started_at=float(ws) if ws is not None else None,
            wait_deadline_at=float(wd) if wd is not None else None,
            lease_id=str(raw["lease_id"]),
            lease_generation=int(raw["lease_generation"]),
            standard_snapshot=snapshot,
            processed_tool_use_ids=tuple(tool_ids),
            acknowledged_ledger_fingerprint=ack_fp,
            acknowledged_stop_comment_ids=tuple(ack_stop_raw),
            last_lightweight_check_at=float(llc) if llc is not None else None,
        )


@dataclass(frozen=True)
class LoopStoreSnapshot:
    """Read-only snapshot of persisted cursor loops and session slot mappings."""

    loops: tuple[ReviewLoop, ...] = ()
    session_owners: Mapping[str, str] = field(default_factory=dict)

    def loop_by_key(self, key: str) -> ReviewLoop | None:
        for loop in self.loops:
            if loop.loop_key == key:
                return loop
        return None

    def owner_loop(self, session_id: str) -> ReviewLoop | None:
        key = self.session_owners.get(session_id)
        if key is None:
            return None
        return self.loop_by_key(key)


@dataclass(frozen=True)
class ReviewSummary:
    author: str
    state: str
    body: str = ""
    url: str = ""

    @property
    def state_upper(self) -> str:
        return self.state.upper()


@dataclass(frozen=True)
class ReviewComment:
    """One inline review comment node within a review thread."""

    author: str = ""
    body: str = ""
    url: str = ""


@dataclass(frozen=True)
class ReviewThread:
    id: str
    is_resolved: bool
    author: str = ""
    path: str = ""
    url: str = ""
    body: str = ""
    is_outdated: bool = False
    replies: tuple[ReviewComment, ...] = ()


@dataclass(frozen=True)
class CheckItem:
    """Read-only CI check diagnostic; never used to derive review convergence."""

    name: str
    state: str = ""
    bucket: str = ""
    conclusion: str = ""
    url: str = ""

    @property
    def is_passing(self) -> bool:
        return self.bucket == "pass" or self.state.upper() == "SUCCESS"

    @property
    def is_failing(self) -> bool:
        return self.bucket in ("fail", "cancel") or self.state.upper() in (
            "FAILURE",
            "CANCELLED",
            "TIMED_OUT",
            "ACTION_REQUIRED",
        )

    def display_state(self) -> str:
        parts = [p for p in (self.state, self.bucket or self.conclusion) if p]
        return "/".join(parts) if parts else (self.conclusion or "UNKNOWN")


@dataclass(frozen=True)
class ReviewPr:
    number: int
    url: str
    repo: str
    state: str
    is_draft: bool
    head_branch: str
    base_branch: str
    head_sha: str
    head_repo: str = ""
    is_cross_repository: bool = False
    labels: tuple[str, ...] = ()
    mergeable: str = ""
    merge_state_status: str = ""
    review_decision: str = ""
    body: str = ""
    reviews: tuple[ReviewSummary, ...] = ()

    def __post_init__(self) -> None:
        if type(self.number) is not int or self.number < 1:
            raise ValueError(f"PR number must be positive int, got {self.number!r}")

    @property
    def is_open(self) -> bool:
        return self.state.upper() == "OPEN"

    @property
    def is_merged(self) -> bool:
        return self.state.upper() == "MERGED"

    @property
    def is_fork_or_cross(self) -> bool:
        return self.is_cross_repository or (bool(self.head_repo) and self.head_repo != self.repo)

    def has_label(self, label: str) -> bool:
        return label in self.labels


@dataclass(frozen=True)
class LocalReadiness:
    is_git_repo: bool
    git_flow_ready: bool
    has_develop: bool
    ai_workflow_present: bool
    git_flow_detail: str = ""
    ai_asset_version: str = ""
    workflow_rel_path: str = ""

    def git_flow_line(self) -> str:
        if self.git_flow_ready:
            return f"已就绪（本地 develop 与标准 workflow 均存在：{self.git_flow_detail}）"
        return f"未就绪（{self.git_flow_detail}）"

    def ai_review_line(self, secret_disabled: bool) -> str:
        rel = self.workflow_rel_path or ".github/workflows/claude-review.yml"
        if secret_disabled:
            return (
                f"因缺 ANTHROPIC_API_KEY secret 而禁用（本地禁用标记生效，资产本地存在={self.ai_workflow_present}；"
                "远端跳过 AI 评审，本地不发订阅命令/label、不启动 watcher。请在 GitHub 仓库 Settings -> "
                "Secrets and variables -> Actions 自行配置 ANTHROPIC_API_KEY（切勿在对话粘贴 API key），"
                "配置后重跑 init 清除禁用标记）"
            )
        if self.ai_workflow_present:
            return (
                f"本地资产已存在且未处于缺 secret 禁用状态（{rel}，已启用/可评审；"
                "AI Reviewer 只读评审，本地修复由当前会话模型执行）"
            )
        return (
            f"本地未检测到 AI review workflow 资产（{rel}；尚未部署或不在工作区/本地 develop 树，"
            "可运行 init 部署）"
        )


@dataclass(frozen=True)
class PrTarget:
    repo: str
    number: int | None
    url: str = ""

    def query_arg(self) -> str:
        if self.url:
            return self.url
        return str(self.number) if self.number is not None else ""


@dataclass(frozen=True)
class ResolvedTarget:
    loop: ReviewLoop | None
    target: PrTarget
    note: str = ""
    ambiguous: bool = False


@dataclass(frozen=True)
class ContextConsistency:
    checked: bool
    session_ok: bool
    worktree_ok: bool
    branch_ok: bool
    local_head_ok: bool
    remote_head_ok: bool

    @property
    def all_ok(self) -> bool:
        return (
            self.session_ok
            and self.worktree_ok
            and self.branch_ok
            and self.local_head_ok
            and self.remote_head_ok
        )

    def mark(self, value: bool) -> str:
        if not self.checked:
            return "未检查"
        return "一致" if value else "不一致"


@dataclass(frozen=True)
class ReviewActivityOverview:
    human_reviews_total: int
    changes_requested: int
    approved: int
    commented: int
    threads_total: int
    unresolved_threads_total: int
    human_threads_total: int
    unresolved_human_threads: int

    def summary_zh(self) -> str:
        return (
            f"人工/非本 Action review: 共 {self.human_reviews_total} 条"
            f"（CHANGES_REQUESTED={self.changes_requested}, APPROVED={self.approved}, COMMENTED={self.commented}）；"
            f"review 线程: 全部 {self.threads_total} 条，未解决 {self.unresolved_threads_total} 条，"
            f"其中未解决人工线程 {self.unresolved_human_threads} 条（人工线程 {self.human_threads_total} 条）"
        )


@dataclass(frozen=True)
class StatusQuery:
    start: Path
    selector: str | None = None
    session_id: str = ""


@dataclass(frozen=True)
class StatusReport:
    root: Path
    repo: str
    origin_repo: str | None
    session_id: str
    readiness: LocalReadiness
    secret_disabled: bool
    resolution: ResolvedTarget
    pr: ReviewPr | None
    current_branch: str | None
    local_head: str | None
    dirty_count: int
    context: ContextConsistency
    sticky_comment: IssueComment | None
    ledger: ReviewLedger | None
    assessment: LedgerAssessment
    effective_model: str
    model_variable: str
    default_model: str
    snapshot_now: ReviewStandardSnapshot | None
    snapshot_stored: ReviewStandardSnapshot | None
    snapshot_drift: tuple[str, ...]
    required_checks: tuple[CheckItem, ...]
    other_checks: tuple[CheckItem, ...]
    activity: ReviewActivityOverview | None
    merge_overview_lines: tuple[str, ...]
    subscription_label: str = SUBSCRIPTION_LABEL
    state_error: str = ""
    exit_code: int = 0

    def format_lines(self) -> list[str]:
        lines = ["=== Sagittarius AI 评审循环状态（status 严格只读诊断） ==="]
        lines.extend(self._readiness_lines())
        lines.extend(self._context_lines())
        lines.extend(self._loop_lines())
        lines.extend(self._ledger_lines())
        lines.extend(self._snapshot_lines())
        lines.append("[6. PR 状态、必需检查、其他 CI、人工线程与可合并概况（与评审收敛分开）]")
        if self.pr is None or self.activity is None:
            lines.append("  无目标 PR（未接管或选择有歧义），未执行 PR 远端诊断。")
        else:
            lines.extend(self.merge_overview_lines)
        return lines

    def _readiness_lines(self) -> list[str]:
        return [
            "[1. Git Flow 与 AI review 就绪/启用状态]",
            f"  Git Flow readiness: {self.readiness.git_flow_line()}",
            f"  AI review readiness/启用状态: {self.readiness.ai_review_line(self.secret_disabled)}",
        ]

    def _context_lines(self) -> list[str]:
        loop = self.resolution.loop
        pr = self.pr
        branch_txt = self.current_branch or "detached（或不在分支上）"
        lines = [
            "[2. Session / Worktree / 分支 / Head 一致性]",
            f"  根 session_id: {self.session_id or '未指定'}",
        ]
        if loop is not None:
            lines.extend([
                f"  绑定 PR: #{loop.pr_number} {loop.pr_url}（repo={loop.repo}）",
                f"  worktree: 记录={loop.worktree} 实际={self.root}（{self.context.mark(self.context.worktree_ok)}）",
                f"  当前分支: {branch_txt}；记录远端 head 分支={loop.head_branch}，本地映射分支={loop.local_branch}（{self.context.mark(self.context.branch_ok)}）",
                f"  预期跟踪 head_sha: {loop.head_sha}；本地 HEAD: {self.local_head or '未知'}；远端 PR headRefOid: {(pr.head_sha if pr else '未知')}",
            ])
        else:
            lines.append(f"  绑定 PR: 未接管（repo 查询目标={self.repo or '无'}）")
            lines.append(f"  worktree: 实际={self.root}；当前分支: {branch_txt}；本地 HEAD: {self.local_head or '未知'}")
        lines.extend([
            f"  本地 origin 仓库: {self.origin_repo or '无 GitHub origin'}（查询仓库: {self.repo or '无'}）",
            f"  一致性核对: session={self.context.mark(self.context.session_ok)} worktree={self.context.mark(self.context.worktree_ok)} "
            f"branch={self.context.mark(self.context.branch_ok)} local_head={self.context.mark(self.context.local_head_ok)} "
            f"remote_head={self.context.mark(self.context.remote_head_ok)}",
            f"  工作区未提交改动: {self.dirty_count} 项（status 不清理、不 stash、不改代码）",
            f"  选择说明: {self.resolution.note or '显式指定 PR'}",
        ])
        return lines

    def _loop_lines(self) -> list[str]:
        loop = self.resolution.loop
        lines = ["[3. 本地评审循环状态]"]
        if self.state_error:
            lines.append(f"  本地状态文件损坏: {self.state_error}（status 未写入或覆盖任何状态文件）")
        if loop is None:
            lines.append("  本地循环状态: 未接管")
            lines.append("  pause_reason: 无")
            return lines
        lines.append(f"  本地循环状态: {loop.status.value}（{loop.status.label_zh()}）")
        if loop.pause_reason is not None:
            lines.append(f"  pause_reason: {loop.pause_reason.value}（{loop.pause_reason.label_zh()}）")
        else:
            lines.append("  pause_reason: 无")
        lines.extend([
            f"  Ledger 游标: round={loop.cursor_round} head={loop.cursor_head_sha or '无'} "
            f"generation={loop.cursor_generation} fingerprint={loop.cursor_fingerprint or '无'}",
            f"  watcher 租约: lease_id={loop.lease_id or '无'} generation={loop.lease_generation}；"
            f"等待窗口: start={loop.wait_started_at} deadline={loop.wait_deadline_at}",
            f"  订阅意图标记={loop.subscription_requested}，外部停止标记={loop.external_stop_detected}",
        ])
        if loop.status == LoopStatus.PENDING:
            lines.append(
                f"  pending 本地保留与不活跃提示: draft 待就绪登记时间 created_at={loop.created_at}，"
                f"最近轻量核对 last_lightweight_check_at={loop.last_lightweight_check_at}；"
                f"本地保留期参考 {int(PENDING_RETENTION_SECONDS)} 秒（24h），超过 {int(PENDING_INACTIVITY_NOTICE_SECONDS)} 秒未就绪提醒用户关注不活跃 draft；"
                "status 只报告不清理，无后台常驻自旋或驻留进程。"
            )
            if self.pr is not None and self.pr.is_open and not self.pr.is_draft:
                lines.append(
                    "  提示: draft 已转 ready 待订阅（status 严格只读，不写状态、不发订阅评论、不改 label、不启动等待；"
                    "后续本会话 Bash 轻量核对或显式 resume/attach 发现 ready 后自动经共享订阅用例衔接）"
                )
        if loop.status == LoopStatus.PAUSED:
            lines.append(f"  费用与远端订阅提示: {SESSION_CLOSED_COST_NOTICE}")
        elif loop.subscription_requested:
            lines.append(
                f"  远端订阅与费用提示: 远端 {self.subscription_label} 评审订阅仍保留，后续推送仍可能产生 Anthropic API 费用；"
                f"如需彻底停止远端订阅请用 `review stop` 或在 GitHub 评论 `{STOP_COMMAND}`。"
            )
        return lines

    def _ledger_lines(self) -> list[str]:
        a = self.assessment
        c = a.classification
        max_nits = a.max_nits
        lines = [
            "[4. Review Ledger 与收敛判定（唯一评审事实源，非 workflow check 绿色或进程 exit 0）]",
            f"  AI 评审收敛判定: {a.verdict_zh()}",
        ]
        sticky = self.sticky_comment
        if sticky is not None:
            lines.append(f"  sticky 评论来源: 作者={sticky.author} comment_id={sticky.id} url={sticky.url}")
        else:
            lines.append("  sticky 评论来源: 未找到 Action 本人发布的 sticky summary 顶层 issue 评论")
        if self.ledger is not None:
            l = self.ledger
            lines.append(
                f"  Ledger 字段: round={l.round} status={l.status.value} "
                f"last_reviewed_head_sha={l.last_reviewed_head_sha}"
            )
        else:
            lines.append("  Ledger 字段: 无有效 Review Ledger（标记缺失、非 Action 作者、base64/JSON 损坏或 version!=1/status 非法）")
        lines.append(f"  评审新鲜度: {a.freshness.label_zh()}")
        lines.append(f"  open Important 计数: {c.open_important_count}（可执行候选 {c.actionable_count} 条）")
        for item in c.open_important:
            tag = "可执行候选" if item.is_actionable else "歧义/冲突需暂停确认"
            lines.append(f"    - {self._finding_text(item)} [{tag}]")
        lines.append(
            f"  歧义/冲突 Important: {c.ambiguous_count} 条需暂停确认（status 只读不改循环状态）"
            if c.ambiguous_count
            else "  歧义/冲突 Important: 0 条"
        )
        if a.escalated:
            lines.append("  轮次上限/升级: escalated 升级态（含 A→B→A 震荡可能），绝不自动重置轮次预算或重发触发")
        elif a.round_limit_reached:
            lines.append(f"  轮次上限/升级: 已达 {a.max_rounds} 轮上限且仍有 open Important，不自动进入第 {a.max_rounds + 1} 轮修复")
        else:
            lines.append("  轮次上限/升级: 未触发轮次上限或 escalated")
        lines.append(
            f"  Nit 摘要（仅展示，不自动修复、不单独触发 commit、不阻塞收敛；展示 {c.nit_display_count}/{c.nit_total} 条，上限 {max_nits}）:"
        )
        for nit in c.nits:
            lines.append(f"    - {self._finding_text(nit)}")
        lines.append(
            f"  Pre-existing 摘要（仅展示汇总计数与列表，不自动修复、不阻塞收敛；共 {c.pre_existing_count} 条）:"
        )
        for pe in c.pre_existing:
            lines.append(f"    - {self._finding_text(pe)}")
        return lines

    def _snapshot_lines(self) -> list[str]:
        lines = [
            "[5. 评审订阅 label 与评审标准快照]",
        ]
        if self.pr is None:
            lines.append("  远端 claude-review:auto label: 未查询（未接管或无目标 PR）")
        else:
            has_label = self.pr.has_label(self.subscription_label)
            lines.append(f"  远端 {self.subscription_label} label: {'存在' if has_label else '不存在'}")
        lines.append(
            f"  生效评审模型: {self.effective_model}（仓库变量 {self.model_variable} 覆盖，缺省默认 {self.default_model}）"
        )
        if self.snapshot_now is not None:
            s = self.snapshot_now
            lines.append(
                f"  当前评审标准快照: action_sha={s.action_sha} review_model={s.review_model} rules_fingerprint={s.rules_fingerprint}"
            )
        else:
            lines.append("  当前评审标准快照: 未计算（无目标 PR base 分支上下文）")
        if self.snapshot_stored is not None:
            st = self.snapshot_stored
            lines.append(
                f"  本地评审标准快照基线: action_sha={st.action_sha} review_model={st.review_model} rules_fingerprint={st.rules_fingerprint}"
            )
        else:
            lines.append("  本地评审标准快照基线: 无本地快照基线")
        if self.snapshot_now is None or self.snapshot_stored is None:
            lines.append("  评审标准快照漂移: 未比较（无本地基线或无远端目标）")
        elif self.snapshot_drift:
            lines.append(
                f"  评审标准快照漂移: 有漂移（变化字段: {', '.join(self.snapshot_drift)}；须显式 resume 校验后按新标准继续，不自动改码）"
            )
        else:
            lines.append("  评审标准快照漂移: 无漂移")
        return lines

    @staticmethod
    def _finding_text(item: Finding) -> str:
        prefix = f"[{item.location}] " if item.location else ""
        return f"{prefix}{item.brief()}"


class StatusDomainRules:
    """Domain rules for PR/loop resolution, context consistency, and CI/merge reporting."""

    def __init__(self, subscription_label: str = SUBSCRIPTION_LABEL, required_check_name: str = REQUIRED_CHECK_NAME) -> None:
        self.subscription_label_name = subscription_label
        self.required_check_name = required_check_name

    def subscription_label(self) -> str:
        return self.subscription_label_name

    def required_check(self) -> str:
        return self.required_check_name

    def partition_checks(self, checks: Sequence[CheckItem]) -> tuple[tuple[CheckItem, ...], tuple[CheckItem, ...]]:
        required = tuple(c for c in checks if c.name == self.required_check_name)
        other = tuple(c for c in checks if c.name != self.required_check_name)
        return required, other

    def activity_overview(
        self,
        reviews: Sequence[ReviewSummary],
        threads: Sequence[ReviewThread],
        identity: ReviewIdentity,
    ) -> ReviewActivityOverview:
        human_reviews = [r for r in reviews if not identity.accepts(r.author)]
        cr = sum(1 for r in human_reviews if r.state_upper == "CHANGES_REQUESTED")
        ap = sum(1 for r in human_reviews if r.state_upper == "APPROVED")
        cm = sum(1 for r in human_reviews if r.state_upper == "COMMENTED")
        human_threads = [t for t in threads if not t.author or not identity.accepts(t.author)]
        return ReviewActivityOverview(
            human_reviews_total=len(human_reviews),
            changes_requested=cr,
            approved=ap,
            commented=cm,
            threads_total=len(threads),
            unresolved_threads_total=sum(1 for t in threads if not t.is_resolved),
            human_threads_total=len(human_threads),
            unresolved_human_threads=sum(1 for t in human_threads if not t.is_resolved),
        )

    def check_context(
        self,
        loop: ReviewLoop | None,
        session_id: str,
        worktree_root: Path,
        current_branch: str | None,
        local_head: str | None,
        remote_head: str,
    ) -> ContextConsistency:
        if loop is None:
            return ContextConsistency(False, False, False, False, False, False)
        session_ok = (not session_id) or loop.session_id == session_id
        worktree_ok = Path(loop.worktree).resolve() == Path(worktree_root).resolve()
        branch_set = {b for b in (loop.local_branch, loop.head_branch) if b}
        branch_ok = current_branch is not None and current_branch in branch_set
        local_head_ok = bool(local_head) and local_head == loop.head_sha
        remote_head_ok = bool(remote_head) and remote_head == loop.head_sha
        return ContextConsistency(True, session_ok, worktree_ok, branch_ok, local_head_ok, remote_head_ok)

    def resolve_query_target(
        self,
        snapshot: LoopStoreSnapshot,
        session_id: str,
        selector: str | None,
        origin_repo: str | None,
        worktree_root: Path,
        current_branch: str | None,
    ) -> ResolvedTarget:
        if selector is not None and selector.strip():
            clean = selector.strip()
            match = PR_URL_RE.match(clean)
            if match:
                repo = f"{match.group(1)}/{match.group(2)}"
                number = int(match.group(3))
                loop = self._match_explicit_loop(snapshot.loops, session_id, repo, number)
                return ResolvedTarget(
                    loop=loop,
                    target=PrTarget(repo=repo, number=number, url=clean),
                    note="由显式 PR URL 选择器解析",
                )
            if clean.isdigit() and int(clean) >= 1:
                number = int(clean)
                if not origin_repo:
                    raise ReviewError(
                        "无法从本地 origin remote 解析 GitHub 仓库，不能按编号查询 PR；请改用完整 PR URL 或先配置 origin"
                    )
                loop = self._match_explicit_loop(snapshot.loops, session_id, origin_repo, number)
                return ResolvedTarget(
                    loop=loop,
                    target=PrTarget(repo=origin_repo, number=number, url=f"https://github.com/{origin_repo}/pull/{number}"),
                    note=f"由显式 PR 编号 {number} 解析",
                )
            raise ReviewUsageError(
                f"非法 PR 选择器 {clean!r}：须为 https://github.com/<owner>/<repo>/pull/<N> 形式的 URL 或正整数编号"
            )

        if session_id:
            owned = snapshot.owner_loop(session_id)
            if owned is not None:
                return ResolvedTarget(
                    loop=owned,
                    target=PrTarget(repo=owned.repo, number=owned.pr_number, url=owned.pr_url),
                    note=f"由根 session（{session_id}）槽位映射解析",
                )
            session_nonterm = [
                l for l in snapshot.loops if l.session_id == session_id and l.occupies_slot
            ]
            if len(session_nonterm) == 1:
                only = session_nonterm[0]
                return ResolvedTarget(
                    loop=only,
                    target=PrTarget(repo=only.repo, number=only.pr_number, url=only.pr_url),
                    note=f"由根 session（{session_id}）唯一非终态循环记录解析",
                )

        candidates: list[ReviewLoop] = []
        for loop in snapshot.loops:
            same_wt = Path(loop.worktree).resolve() == Path(worktree_root).resolve()
            same_branch = (
                current_branch is not None
                and loop.local_branch == current_branch
                and (origin_repo is None or loop.repo == origin_repo)
            )
            if same_wt or same_branch:
                candidates.append(loop)
        nonterm = [l for l in candidates if l.occupies_slot]
        pool = nonterm if nonterm else candidates
        if len(pool) == 1:
            only = pool[0]
            return ResolvedTarget(
                loop=only,
                target=PrTarget(repo=only.repo, number=only.pr_number, url=only.pr_url),
                note="由当前 worktree/分支唯一关联的已登记循环解析",
            )
        if len(pool) > 1:
            return ResolvedTarget(
                loop=None,
                target=PrTarget(repo=origin_repo or "", number=None),
                note=f"当前 session 未绑定且 worktree/分支关联 {len(pool)} 个循环记录，未自动选择；请显式传入 PR URL 或编号",
                ambiguous=True,
            )
        return ResolvedTarget(
            loop=None,
            target=PrTarget(repo=origin_repo or "", number=None),
            note="当前 session 未拥有循环，当前 worktree/分支也无关联已登记 PR（未接管）",
        )

    def _match_explicit_loop(
        self, loops: Sequence[ReviewLoop], session_id: str, repo: str, number: int
    ) -> ReviewLoop | None:
        matches = [l for l in loops if l.pr_number == number and l.repo == repo]
        if not matches:
            return None
        session_matches = [l for l in matches if session_id and l.session_id == session_id]
        pool = session_matches if session_matches else matches
        return max(pool, key=lambda l: (l.updated_at, l.pr_number))

    def merge_overview_lines(
        self,
        pr: ReviewPr,
        required_checks: Sequence[CheckItem],
        other_checks: Sequence[CheckItem],
        activity: ReviewActivityOverview,
    ) -> list[str]:
        lines = [
            f"  PR 概况: state={pr.state} isDraft={pr.is_draft} mergeable={pr.mergeable or 'UNKNOWN'} "
            f"mergeStateStatus={pr.merge_state_status or 'UNKNOWN'} reviewDecision={pr.review_decision or 'NONE'} "
            f"head={pr.head_branch}@{pr.head_sha} base={pr.base_branch}",
        ]
        lines.append("  必需检查 git-flow（仅作可合并与诊断参考，绝不判定 AI 评审通过或失败）:")
        if required_checks:
            for c in required_checks:
                url_txt = f" {c.url}" if c.url else ""
                lines.append(f"    - {c.name}: {c.display_state()}{url_txt}")
        else:
            lines.append("    - 未查询到 git-flow 必需检查记录")

        lines.append("  其他 CI 诊断（普通 CI 失败只报告，不属于自动修复范围，不属于本循环职责）:")
        if other_checks:
            for c in other_checks:
                url_txt = f" {c.url}" if c.url else ""
                suffix = "（普通 CI 失败，非本循环自动修复范围）" if c.is_failing else ""
                lines.append(f"    - {c.name}: {c.display_state()}{url_txt}{suffix}")
        else:
            lines.append("    - 无其他 CI 检查记录")

        lines.append(f"  人工 review 与线程概况: {activity.summary_zh()}")
        blockers: list[str] = []
        if not pr.is_open:
            blockers.append(f"PR 状态非 OPEN（{pr.state}）")
        if pr.is_draft:
            blockers.append("PR 仍为 draft")
        if pr.mergeable.upper() == "CONFLICTING":
            blockers.append("mergeable=CONFLICTING（与 base 存在合并冲突）")
        if pr.merge_state_status.upper() in ("BLOCKED", "DIRTY"):
            blockers.append(f"mergeStateStatus={pr.merge_state_status}")
        if not required_checks:
            blockers.append("必需检查 git-flow 未就绪")
        elif not all(c.is_passing for c in required_checks):
            blockers.append("必需检查 git-flow 未通过")
        if activity.changes_requested > 0:
            blockers.append(f"人工 CHANGES_REQUESTED={activity.changes_requested}")
        if activity.unresolved_human_threads > 0:
            blockers.append(f"未解决人工 review 线程={activity.unresolved_human_threads}")

        if blockers:
            lines.append(f"  可合并概况（与 AI 评审收敛分开报告）: 存在合并阻塞因素（{'；'.join(blockers)}）")
        elif pr.mergeable.upper() in ("", "UNKNOWN"):
            lines.append("  可合并概况（与 AI 评审收敛分开报告）: GitHub mergeable 计算中/未知，未发现明确规则阻塞")
        else:
            lines.append("  可合并概况（与 AI 评审收敛分开报告）: 未发现明显合并阻塞因素（仍以分支保护规则与人工审核为准）")
        return lines


@dataclass(frozen=True)
class BranchMappingFacts:
    """Pure local git facts used by AttachStopPolicy to verify branch/worktree mapping."""

    local_branch: str | None
    local_head: str | None
    upstream_remote: str | None
    upstream_merge_ref: str | None
    remote_tracking_sha: str | None


@dataclass(frozen=True)
class AttachQuery:
    start: Path
    selector: str
    session_id: str = ""
    agent_id: str = ""


@dataclass(frozen=True)
class SubscriptionOutcome:
    loop: ReviewLoop
    established: bool
    comment_sent: bool
    label_present: bool
    permission_denied: bool = False
    label_fallback_used: bool = False
    reason: str = ""


@dataclass(frozen=True)
class AttachReport:
    exit_code: int
    repo: str
    pr_number: int | None
    pr_url: str
    head_sha: str
    loop_status: str
    worktree: str
    session_id: str
    is_draft: bool = False
    pause_reason: PauseReason | None = None
    comment_sent: bool = False
    label_present: bool = False
    label_fallback_used: bool = False
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    superseded_lines: tuple[str, ...] = ()

    def format_lines(self) -> list[str]:
        if self.exit_code != 0 and not self.loop_status:
            lines = [f"review attach 拒绝接管（退出码 {self.exit_code}）：未改代码、未发远端写、未写入本地循环状态"]
            lines.append("失败原因:")
            lines.extend(f"  - {item}" for item in self.failures)
            lines.extend(f"  提示: {item}" for item in self.notes)
            return lines

        lines = [f"review attach 结果（退出码 {self.exit_code}）：PR #{self.pr_number or '?'} {self.pr_url}"]
        lines.extend([
            f"  仓库: {self.repo}；worktree: {self.worktree}；根 session_id: {self.session_id}",
            f"  接管确切 head_sha: {self.head_sha or '未知'}",
            f"  初始本地循环状态: {self.loop_status or '未绑定'}",
        ])
        if self.pause_reason is not None:
            lines.append(f"  pause_reason: {self.pause_reason.value}（{self.pause_reason.label_zh()}）")
        if self.is_draft:
            lines.append(
                f"  draft PR 只登记 pending：未发送 {ALWAYS_COMMAND} 订阅评论、未添加 {SUBSCRIPTION_LABEL} label、未启动持续 watcher。"
            )
        elif self.loop_status == LoopStatus.WATCHING.value:
            comment_txt = "本次发送一次精确单行评论" if self.comment_sent else "订阅意图标记已存在，本次未重复发送评论"
            label_txt = f"{SUBSCRIPTION_LABEL} label 已确认在 PR 上"
            if self.label_fallback_used:
                label_txt += "（观察窗口内 label 未出现，已由本地 gh label 接口兜底补齐）"
            lines.append(f"  评审订阅: {comment_txt}；{label_txt}")
        if self.failures:
            lines.append("失败/未满足原因:")
            lines.extend(f"  - {item}" for item in self.failures)
        if self.superseded_lines:
            lines.append("[旧循环接管处置]")
            lines.extend(f"  {line}" for line in self.superseded_lines)
        lines.extend(f"  {line}" for line in self.notes)
        if self.exit_code == 0 and self.loop_status == LoopStatus.WATCHING.value and self.pr_number:
            lines.append(
                "  后续公共有界等待入口衔接（单段 ≤540s 轮询由公共等待子命令执行）: "
                f'python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review wait {self.pr_number} '
                f"--root {self.worktree} --session-id {self.session_id}"
            )
            lines.append(f'  只读诊断入口: python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review status {self.pr_number} --root {self.worktree}')
        return lines


class SubscriptionPlanKind(StrEnum):
    SEND_ALWAYS = "send_always"
    ENSURE_LABEL_ONLY = "ensure_label_only"
    NOOP_SUBSCRIBED = "noop_subscribed"
    REFUSE = "refuse"


class AttachStopPolicy:
    """Domain rules for attach/stop validation, mapping, subscription, and bounded windows."""

    COMMENT_AUTHOR_ROLES = frozenset({"write", "maintain", "admin"})
    ACTIVE_TAKEOVER_STATUSES = (LoopStatus.PENDING, LoopStatus.WATCHING, LoopStatus.FIXING)

    def __init__(
        self,
        subscription_label: str = SUBSCRIPTION_LABEL,
        init_marker: str = REVIEW_INIT_MARKER,
        label_observe_timeout_seconds: float = 15.0,
        label_poll_interval_seconds: float = 2.0,
        stop_observe_timeout_seconds: float = 10.0,
        stop_poll_interval_seconds: float = 2.0,
        review_policy: ReviewPolicy | None = None,
    ) -> None:
        self.subscription_label_name = subscription_label
        self.init_marker = init_marker
        self.label_observe_timeout_seconds = label_observe_timeout_seconds
        self.label_poll_interval_seconds = label_poll_interval_seconds
        self.stop_observe_timeout_seconds = stop_observe_timeout_seconds
        self.stop_poll_interval_seconds = stop_poll_interval_seconds
        self.review_policy = review_policy or ReviewPolicy(subscription_label=subscription_label)

    def resolve_repo(self, remote_urls: Sequence[str]) -> str | None:
        return self.review_policy.resolve_repo(remote_urls)

    def build_snapshot(
        self,
        asset_info: ReviewAssetInfo,
        model_override: str | None,
        rules_text: str | None,
    ) -> ReviewStandardSnapshot:
        return self.review_policy.build_snapshot(
            asset_info.action_sha, model_override, asset_info.default_review_model, rules_text
        )

    def parse_attach_selector(self, selector: str, origin_repo: str | None) -> PrTarget:
        clean = (selector or "").strip()
        match = PR_URL_RE.match(clean)
        if match:
            return PrTarget(
                repo=f"{match.group(1)}/{match.group(2)}",
                number=int(match.group(3)),
                url=clean,
            )
        if clean.isdigit() and int(clean) >= 1:
            if not origin_repo:
                raise ReviewUsageError("无法从本地 origin remote 解析 GitHub 仓库，不能按编号 attach；请用完整 PR URL")
            number = int(clean)
            return PrTarget(repo=origin_repo, number=number, url=f"https://github.com/{origin_repo}/pull/{number}")
        raise ReviewUsageError(
            f"非法 PR 选择器 {selector!r}：须为 https://github.com/<owner>/<repo>/pull/<N> 或正整数编号"
        )

    def is_worktree_local_branch(self, branch: str | None) -> bool:
        if not branch:
            return False
        return branch.startswith("worktree-") or branch.startswith("worktree/")

    def is_init_pr(self, pr: ReviewPr) -> bool:
        head = pr.head_branch
        branch_is_init = (
            head.startswith("feature/issue-")
            and head.endswith("-init")
            and len(head) > len("feature/issue--init")
        )
        return branch_is_init or (self.init_marker in (pr.body or ""))

    def pr_attach_rejections(
        self, pr: ReviewPr, target_repo: str, origin_repo: str | None
    ) -> tuple[str, ...]:
        reasons: list[str] = []
        if origin_repo and target_repo.lower() != origin_repo.lower():
            reasons.append(f"PR 所属仓库 {target_repo} 与本地 origin 仓库 {origin_repo} 不一致（非同仓库）")
        if not pr.is_open:
            reasons.append(f"PR 状态非 OPEN（当前 state={pr.state}），拒绝接管")
        if pr.is_cross_repository or not pr.head_repo or pr.head_repo.lower() != target_repo.lower():
            head_repo_txt = pr.head_repo or "未知"
            reasons.append(
                f"fork / 跨仓库 PR 拒绝接管（isCrossRepository={pr.is_cross_repository}，head 仓库={head_repo_txt}，目标仓库={target_repo}）；首版只允许同仓库非 fork PR"
            )
        if self.is_init_pr(pr):
            reasons.append(
                "init 初始化/资产升级 PR（固定标记或 feature/issue-*-init 分支）已被 AI review 豁免，默认拒绝接管"
            )
        if not pr.head_sha or not pr.base_branch:
            reasons.append("PR 缺少有效 head SHA 或 base 分支，无法建立确切跟踪上下文")
        return tuple(reasons)

    def branch_mapping_rejection(
        self, pr: ReviewPr, facts: BranchMappingFacts
    ) -> str | None:
        local = facts.local_branch
        if not local:
            return "当前 worktree 处于 detached HEAD（无本地分支），分支映射不成立（branch-mismatch）"
        expected_ref = f"refs/heads/{pr.head_branch}"
        if self.is_worktree_local_branch(local):
            if self.is_worktree_local_branch(pr.head_branch) or not pr.head_branch:
                return f"远端 head 分支 {pr.head_branch!r} 也是本地 worktree 命名，不能作为同源推送目标分支"
            upstream_ok = (
                facts.upstream_remote == "origin"
                and facts.upstream_merge_ref == expected_ref
            )
            tracking_sha = facts.remote_tracking_sha
            tracking_ok = bool(
                tracking_sha
                and (tracking_sha == facts.local_head or tracking_sha == pr.head_sha)
            )
            if upstream_ok and tracking_ok:
                return None
            return (
                f"本地 {local} 到远端 {pr.head_branch} 的同源推送映射未能核实："
                "需要 branch.<local>.remote=origin、branch.<local>.merge 指向该远端分支且 origin 远端跟踪 ref 提交吻合，"
                "拒绝仅凭 worktree 名称猜测（branch-mismatch）"
            )
        if local != pr.head_branch:
            return f"当前本地分支 {local} 与 PR 远端 head 分支 {pr.head_branch} 不同名（branch-mismatch）"
        if facts.upstream_merge_ref and facts.upstream_merge_ref != expected_ref:
            return (
                f"本地分支 {local} 的上游 merge ref {facts.upstream_merge_ref} 与 PR head 分支 {pr.head_branch} 不一致"
            )
        return None

    def workspace_context_rejections(
        self, pr: ReviewPr, facts: BranchMappingFacts, dirty_entries: Sequence[str]
    ) -> tuple[str, ...]:
        reasons: list[str] = []
        if not facts.local_head:
            reasons.append("本地 HEAD 无法解析（unknown-head），拒绝登记接管")
            return tuple(reasons)
        if pr.is_draft:
            return ()
        if dirty_entries:
            reasons.append(
                f"工作区存在 {len(dirty_entries)} 项未提交改动（dirty-worktree），拒绝非 draft 直接开始修复；请先提交或清理现场（本工具不 stash、不覆盖用户改动）"
            )
        if facts.local_head != pr.head_sha:
            reasons.append(
                f"本地 HEAD {facts.local_head} 与远端 PR headRefOid {pr.head_sha} 不一致（unknown-head）；请先同步本地分支或核对远端新提交后再 attach"
            )
        return tuple(reasons)

    def can_establish_subscription(self, loop: ReviewLoop) -> bool:
        return (
            not loop.is_terminal
            and loop.status != LoopStatus.PAUSED
            and not loop.external_stop_detected
        )

    def author_has_command_permission(self, role: str) -> bool:
        return role.strip().lower() in self.COMMENT_AUTHOR_ROLES

    def select_takeover_targets(
        self, snapshot: LoopStoreSnapshot, session_id: str, new_pr_number: int
    ) -> tuple[ReviewLoop, ...]:
        return tuple(
            l for l in snapshot.loops
            if l.session_id == session_id
            and l.pr_number != new_pr_number
            and l.status in self.ACTIVE_TAKEOVER_STATUSES
        )

    def plan_subscription(self, loop: ReviewLoop, label_present: bool) -> SubscriptionPlanKind:
        if not self.can_establish_subscription(loop):
            return SubscriptionPlanKind.REFUSE
        if loop.subscription_requested:
            if label_present:
                return SubscriptionPlanKind.NOOP_SUBSCRIBED
            if loop.status == LoopStatus.WATCHING:
                return SubscriptionPlanKind.REFUSE
            return SubscriptionPlanKind.ENSURE_LABEL_ONLY
        return SubscriptionPlanKind.SEND_ALWAYS

    def subscription_refusal_reason(self, loop: ReviewLoop, label_present: bool) -> str:
        if not self.can_establish_subscription(loop):
            return "循环处于暂停/终态/外部停止标记，订阅用例不自动离开暂停或重启终态"
        return (
            f"订阅已建立过，但远端 {self.subscription_label_name} label 当前不存在；"
            "不自动重发 always 或补 label 逆转外部操作"
        )

    def is_permission_denied_error(self, exc: ReviewPortError) -> bool:
        return exc.status_code == 403 or exc.kind == ReviewPortErrorKind.PERMISSION_DENIED

    def is_definitive_comment_rejection(self, exc: ReviewPortError) -> bool:
        return exc.status_code in (400, 403, 404, 422) or exc.kind in (
            ReviewPortErrorKind.PERMISSION_DENIED,
            ReviewPortErrorKind.CONFLICT,
        )

    def observation_expired(self, now: float, deadline: float) -> bool:
        return now >= deadline

    def resolve_stop_target(
        self,
        snapshot: LoopStoreSnapshot,
        session_id: str,
        selector: str | None,
        origin_repo: str | None,
        worktree_root: Path,
        current_branch: str | None,
    ) -> ResolvedTarget:
        return self.review_policy.resolve_query_target(
            snapshot, session_id, selector, origin_repo, worktree_root, current_branch
        )


@dataclass(frozen=True)
class StopQuery:
    start: Path
    selector: str | None = None
    session_id: str = ""


@dataclass(frozen=True)
class StopReport:
    exit_code: int
    repo: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    local_note: str = ""
    target_note: str = ""
    comment_sent: bool = False
    comment_error: str = ""
    label_removed: bool = False
    label_error: str = ""
    ledger_status: LedgerStatus | None = None
    ledger_read_error: str = ""
    failures: tuple[str, ...] = ()

    def format_lines(self) -> list[str]:
        lines = [f"review stop 结果（退出码 {self.exit_code}）"]
        if self.pr_number is not None:
            lines.append(f"  目标 PR: #{self.pr_number} {self.pr_url}（repo={self.repo}）")
        if self.local_note:
            lines.append(f"  本地处理: {self.local_note}")
        if self.target_note:
            lines.append(f"  目标解析: {self.target_note}")
        if self.failures:
            lines.append("  失败原因:")
            lines.extend(f"    - {item}" for item in self.failures)
        if self.exit_code != 0 and not self.comment_sent and not self.label_removed and not self.local_note:
            return lines

        if self.comment_sent:
            lines.append(f"  远端评论: 已发送一次精确单行顶层评论 {STOP_COMMAND}")
        elif self.comment_error:
            lines.append(f"  远端评论发送失败（不重试）: {self.comment_error}")

        label = SUBSCRIPTION_LABEL
        if self.label_removed:
            if self.ledger_status == LedgerStatus.UNSUBSCRIBED:
                lines.append(
                    f"  label 已移除（{label} 已确认不在 PR 上）、远端增量复审已停止；远端 sticky Ledger 已确认为 unsubscribed"
                )
            elif self.ledger_status == LedgerStatus.ACTIVE:
                lines.append(
                    "  label 已移除、远端增量复审已停止；Ledger 状态文本待命令 workflow 在默认分支可用后同步为 unsubscribed"
                    "（当前 Action sticky Ledger status=active，未谎报 Ledger 已更新）"
                )
            elif self.ledger_status is not None:
                lines.append(
                    f"  label 已移除（{label} 已确认不在 PR 上）、远端增量复审已停止；"
                    f"当前 sticky Ledger status={self.ledger_status.value}（非 unsubscribed，如实报告未改写）"
                )
            else:
                lines.append(
                    f"  label 已移除（{label} 已确认不在 PR 上）、远端增量复审已停止；"
                    f"未检测到 Action 本人发布的有效 sticky Review Ledger，如实报告（不谎称 Ledger 已同步）"
                )
        else:
            lines.append(f"  {label} label 移除未能确认：远端 label 仍可能存在，synchronize 复审风险未解除，请人工核查权限")

        if self.label_error:
            lines.append(f"  label 接口错误: {self.label_error}")
        if self.ledger_read_error:
            lines.append(f"  Ledger 只读核对失败（不影响 label 层结论，如实报告）: {self.ledger_read_error}")
        lines.append(
            "  边界声明: stop 绝不关闭/合并 PR、不删除分支、不 revert/reset 提交、不改代码、不 resolve/dismiss 任何 review 线程。"
        )
        return lines



@dataclass(frozen=True)
class VerificationProcessResult:
    """Result of one native verification process invocation (argv array execution)."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


@dataclass(frozen=True)
class VerificationCommand:
    """One discovered native verification command (executed as an argv array)."""

    argv: tuple[str, ...]
    source: str
    reason: str = ""

    def display(self) -> str:
        return shlex.join(list(self.argv))


@dataclass(frozen=True)
class VerificationPlan:
    """Ordered native verification plan for the current target repo and relevant files."""

    commands: tuple[VerificationCommand, ...] = ()
    changed_paths: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.commands


@dataclass(frozen=True)
class VerificationInputs:
    """Existing declaration file contents and presence flags read from target root."""

    makefile: str | None = None
    package_json: str | None = None
    pyproject: str | None = None
    present_files: tuple[str, ...] = ()
    changed_paths: tuple[str, ...] = ()


class VerificationPolicy:
    """Pure native verification discovery, relevance ordering, and summary rules."""

    MAKE_TARGET_ORDER = ("test", "check", "lint", "typecheck")
    PACKAGE_SCRIPT_ORDER = ("test", "lint", "typecheck", "check")
    VISUAL_SUFFIXES = (
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico",
        ".psd", ".sketch", ".fig", ".xd", ".ai", ".pdf", ".mp4", ".mov", ".webm",
    )
    MAKEFILE_TARGET_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*(?:[ \t]+[A-Za-z0-9][A-Za-z0-9_.-]*)*)[ \t]*::?(?![=])")
    PACKAGE_MANAGERS = (
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("bun.lockb", "bun"),
        ("bun.lock", "bun"),
    )
    PROBE_FILES = (
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        "bun.lock",
        "package-lock.json",
        "go.mod",
        "Cargo.toml",
        "CMakeLists.txt",
    )
    DECLARATION_FILES = ("Makefile", "package.json", "pyproject.toml") + PROBE_FILES

    def __init__(
        self,
        per_command_timeout_seconds: float = 180.0,
        total_timeout_seconds: float = 600.0,
        tail_max_chars: int = 2000,
    ) -> None:
        self.per_command_timeout_seconds = per_command_timeout_seconds
        self.total_timeout_seconds = total_timeout_seconds
        self.tail_max_chars = tail_max_chars

    def discover(self, inputs: VerificationInputs) -> VerificationPlan:
        py_group: list[VerificationCommand] = []
        py_argv_map = {
            "pytest": ("pytest",),
            "ruff": ("ruff", "check", "."),
            "mypy": ("mypy", "."),
            "unittest": ("python3", "-m", "unittest"),
        }
        for tool_name in self.declared_python_tools(inputs.pyproject):
            py_group.append(
                VerificationCommand(
                    argv=py_argv_map[tool_name],
                    source="pyproject.toml",
                    reason=f"pyproject.toml 已声明 {tool_name} 原生工具链",
                )
            )
        make_group: list[VerificationCommand] = []
        pkg_group: list[VerificationCommand] = []
        other_group: list[VerificationCommand] = []
        present_set = set(inputs.present_files)
        if "go.mod" in present_set:
            other_group.append(VerificationCommand(("go", "test", "./..."), "go.mod", "go.mod 已声明 Go 模块"))
        if "Cargo.toml" in present_set:
            other_group.append(VerificationCommand(("cargo", "test"), "Cargo.toml", "Cargo.toml 已声明 Rust crate"))
        if "CMakeLists.txt" in present_set:
            other_group.append(
                VerificationCommand(("ctest", "--output-on-failure"), "CMakeLists.txt", "CMake/CTest 已声明构建测试入口")
            )

        for target in self.selected_make_targets(inputs.makefile):
            make_group.append(
                VerificationCommand(
                    argv=("make", target),
                    source="Makefile",
                    reason=f"仓库 Makefile 已声明标准目标 {target}",
                )
            )

        pm = self.package_manager(inputs.present_files)
        for script in self.declared_package_scripts(inputs.package_json):
            pkg_group.append(
                VerificationCommand(
                    argv=(pm, "run", script),
                    source="package.json",
                    reason=f"package.json scripts.{script}（锁文件识别 {pm} run）",
                )
            )

        has_py = self._has_python_paths(inputs.changed_paths)
        has_ts_js = self._has_ts_js_paths(inputs.changed_paths)
        if has_ts_js and not has_py:
            groups = (pkg_group, make_group, py_group, other_group)
        elif has_py and not has_ts_js:
            groups = (py_group, make_group, pkg_group, other_group)
        else:
            groups = (make_group, pkg_group, py_group, other_group)

        ordered: list[VerificationCommand] = []
        for group in groups:
            ordered.extend(group)
        return VerificationPlan(commands=tuple(ordered), changed_paths=tuple(inputs.changed_paths))

    def makefile_targets(self, text: str | None) -> tuple[str, ...]:
        if text is None:
            return ()
        found: list[str] = []
        for raw_line in text.splitlines():
            if raw_line.startswith("\t") or raw_line.lstrip().startswith("#"):
                continue
            match = self.MAKEFILE_TARGET_RE.match(raw_line)
            if not match:
                continue
            for token in match.group(1).split():
                if token.startswith(".") or "%" in token or "$" in token:
                    continue
                if token not in found:
                    found.append(token)
        return tuple(found)

    def selected_make_targets(self, text: str | None) -> tuple[str, ...]:
        declared = set(self.makefile_targets(text))
        return tuple(t for t in self.MAKE_TARGET_ORDER if t in declared)

    def declared_python_tools(self, text: str | None) -> tuple[str, ...]:
        if not text:
            return ()
        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return ()
        tool_table = parsed.get("tool") if isinstance(parsed.get("tool"), dict) else {}
        deps: list[str] = []
        project = parsed.get("project") if isinstance(parsed.get("project"), dict) else {}
        raw_deps = project.get("dependencies") if isinstance(project.get("dependencies"), list) else []
        deps.extend(str(d) for d in raw_deps)
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            for group in opt_deps.values():
                if isinstance(group, list):
                    deps.extend(str(d) for d in group)
        groups = parsed.get("dependency-groups")
        if isinstance(groups, dict):
            for group in groups.values():
                if isinstance(group, list):
                    deps.extend(str(d) for d in group)

        declared: list[str] = []
        for name in ("pytest", "ruff", "mypy", "unittest"):
            in_tool = isinstance(tool_table, dict) and name in tool_table
            pat = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])")
            if in_tool or any(pat.search(d) for d in deps):
                declared.append(name)
        return tuple(declared)

    def package_manager(self, present_files: Sequence[str]) -> str:
        present = set(present_files)
        for filename, manager in self.PACKAGE_MANAGERS:
            if filename in present:
                return manager
        return "npm"

    def declared_package_scripts(self, text: str | None) -> tuple[str, ...]:
        if not text:
            return ()
        try:
            parsed = json.loads(text)
        except ValueError:
            return ()
        if not isinstance(parsed, dict):
            return ()
        scripts = parsed.get("scripts")
        if not isinstance(scripts, dict):
            return ()
        selected: list[str] = []
        for name in self.PACKAGE_SCRIPT_ORDER:
            val = scripts.get(name)
            if isinstance(val, str) and val.strip() and "no test specified" not in val:
                selected.append(name)
        return tuple(selected)

    def tail_summary(self, stdout: str, stderr: str, max_chars: int | None = None) -> str:
        limit = self.tail_max_chars if max_chars is None else max_chars
        parts: list[str] = []
        clean_out = (stdout or "").strip("\n")
        clean_err = (stderr or "").strip("\n")
        if clean_out:
            parts.append(clean_out)
        if clean_err:
            parts.append(clean_err)
        combined = "\n".join(parts)
        combined = SecretRedactor().redact(combined)
        if len(combined) > limit:
            return "…（尾部截断）…\n" + combined[-max(0, limit - 20) :]
        return combined

    def non_interactive_env(self) -> dict[str, str]:
        return {
            "CI": "true",
            "GIT_TERMINAL_PROMPT": "0",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "DEBIAN_FRONTEND": "noninteractive",
        }

    def changed_paths_from_porcelain(self, entries: Sequence[str]) -> tuple[str, ...]:
        paths: list[str] = []
        for entry in entries:
            if len(entry) < 4:
                continue
            raw = entry[3:]
            if " -> " in raw:
                raw = raw.rsplit(" -> ", 1)[1]
            cleaned = raw.strip().strip('"')
            if cleaned and cleaned not in paths:
                paths.append(cleaned)
        return tuple(paths)

    def _has_python_paths(self, paths: Sequence[str]) -> bool:
        return any(p.endswith(".py") for p in paths)

    def _has_ts_js_paths(self, paths: Sequence[str]) -> bool:
        suffixes = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
        return any(p.endswith(suffixes) for p in paths)


@dataclass(frozen=True)
class PrepareQuery:
    start: Path
    selector: str
    session_id: str = ""


@dataclass(frozen=True)
class PrepareGateFacts:
    loop: ReviewLoop
    pr: ReviewPr
    root: Path
    session_id: str
    current_branch: str | None
    local_head: str | None
    branch_facts: BranchMappingFacts
    dirty_entries: tuple[str, ...]
    ledger: ReviewLedger | None
    snapshot_now: ReviewStandardSnapshot | None
    other_checks: tuple[CheckItem, ...] = ()
    verification_plan: VerificationPlan = field(default_factory=VerificationPlan)
    human_signals: HumanSignalAssessment = field(default_factory=lambda: HumanSignalAssessment())


@dataclass(frozen=True)
class PrepareDecision:
    enter_fixing: bool = False
    pause_reason: PauseReason | None = None
    mark_converged: bool = False
    close_terminal: bool = False
    code_important: tuple[Finding, ...] = ()
    non_code_important: tuple[Finding, ...] = ()
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrepareReport:
    exit_code: int
    repo: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    head_sha: str = ""
    loop_status: str = ""
    pause_reason: PauseReason | None = None
    worktree: str = ""
    session_id: str = ""
    entered_fixing: bool = False
    code_important: tuple[Finding, ...] = ()
    non_code_important: tuple[Finding, ...] = ()
    nit_preview: tuple[Finding, ...] = ()
    nit_total: int = 0
    pre_existing: tuple[Finding, ...] = ()
    other_failing_checks: tuple[CheckItem, ...] = ()
    human_signals: HumanSignalAssessment = field(default_factory=lambda: HumanSignalAssessment())
    verification_plan: VerificationPlan = field(default_factory=VerificationPlan)
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def format_lines(self) -> list[str]:
        lines = [f"review prepare 结果（退出码 {self.exit_code}）"]
        if self.pr_number is not None:
            lines.append(f"  目标 PR: #{self.pr_number} {self.pr_url}（repo={self.repo}）")
        lines.extend([
            f"  worktree: {self.worktree or '未知'}；根 session_id: {self.session_id or '未指定'}；head_sha: {self.head_sha or '未知'}",
            f"  本地循环状态: {self.loop_status or '未绑定'}",
        ])
        if self.pause_reason is not None:
            lines.append(f"  pause_reason: {self.pause_reason.value}（{self.pause_reason.label_zh()}）")
        lines.append(
            f"  是否进入 fixing: {'是（仅门禁与计划，未改代码、未提交、未推送）' if self.entered_fixing else '否'}"
        )

        lines.append("[1. 开放 Important 可执行修复摘要（仅 AI Reviewer 含义明确的 Important）]")
        if self.code_important:
            for item in self.code_important:
                loc = f"[{item.location}] " if item.location else ""
                fp = f" (fingerprint={item.fingerprint})" if item.fingerprint else ""
                lines.append(f"  - {loc}{item.brief(240)}{fp}")
        else:
            lines.append("  - 无可执行的开放 Important 代码问题")
        lines.append("[2. 修复范围边界（不自动修改的非代码/非本票范围内容）]")
        if self.non_code_important:
            lines.append("  排除的图像/截图/设计稿/视觉稿等非代码产物 Important（绝不自动修改）:")
            for item in self.non_code_important:
                loc = f"[{item.location}] " if item.location else ""
                lines.append(f"  - {loc}{item.brief()}")
        lines.append(
            f"  Nit 与 Pre-existing 不触发修复、不进入改码、不单独提交（Nit 展示 {len(self.nit_preview)}/{self.nit_total} 条；Pre-existing {len(self.pre_existing)} 条）:"
        )
        for nit in self.nit_preview:
            lines.append(f"    - Nit: {nit.brief()}")
        for pe in self.pre_existing[:5]:
            lines.append(f"    - Pre-existing: {pe.brief()}")
        lines.append("  人工意见不属于自动修复意见：人工修改要求/反对/歧义会触发 paused(human-review)，绝不照人工意见自动改码。")
        lines.append("  普通 CI 检查失败只列出诊断、绝不自动修复（修复范围严格限定 AI Reviewer 的 Important 代码问题）:")
        if self.other_failing_checks:
            for chk in self.other_failing_checks:
                url_txt = f" {chk.url}" if chk.url else ""
                lines.append(f"    - {chk.name}: {chk.display_state()}{url_txt}（普通 CI 失败，非自动修复范围）")
        else:
            lines.append("    - 当前未查询到其他失败的普通 CI 检查（git-flow 必需检查亦不属自动改码依据）")

        lines.append("[3. 原生验证计划（严格使用目标仓库既有声明，绝不新建 scripts/ 或改写 Makefile/package.json）]")
        if self.verification_plan.is_empty:
            lines.append("  缺少可识别验证方式（未找到仓库已声明的原生验证入口）")
        else:
            for idx, cmd in enumerate(self.verification_plan.commands, start=1):
                lines.append(f"  {idx}. {cmd.display()}  [来源: {cmd.source}；{cmd.reason}]")

        lines.append("[4. 人工评审信号与普通讨论（保护人的权威；人工意见绝不进入自动改码清单）]")
        if self.human_signals.has_blocking:
            lines.append("  阻塞性人工评审信号（触发 paused(human-review)，需人工处理并显式 resume，本地绝不 resolve/dismiss）:")
            for item in self.human_signals.blocking:
                loc = f" [{item.location}]" if item.location else ""
                url_txt = f" {item.url}" if item.url else ""
                lines.append(f"    - {item.kind.value}{loc} ({item.source}) {item.author}: {item.summary}{url_txt}")
        else:
            lines.append("  无阻塞性人工评审信号（CHANGES_REQUESTED/修改要求/反对/歧义均为 0）。")
        if self.human_signals.discussion:
            lines.append("  普通讨论/背景/问答（只展示，不阻塞，不自动照改）:")
            for item in self.human_signals.discussion[:10]:
                lines.append(f"    - [{item.source}] {item.author}: {item.summary}")

        if self.failures:
            lines.append("  未进入修复/门禁失败原因:")
            lines.extend(f"    - {item}" for item in self.failures)
        lines.extend(f"  说明: {note}" for note in self.notes)
        lines.append(
            "  下一步（由当前会话模型执行改码，本插件绝不启动后台 LLM 进程改码）: "
            f"当前会话模型在绑定 worktree 用常规 Edit/Write 修复上述 Important；改码后运行原生验证协作入口: "
            f"{ReviewFixPolicy().verify_command(self.pr_number or 0, self.worktree, self.session_id)}"
        )
        lines.append(
            "  边界声明: review prepare 绝不 git commit / git push，绝不运行 git stash / git reset --hard / checkout -- . 或 fetch 覆盖，"
            "绝不写 settings.json / REVIEW.md，绝不调用 resolve thread 或 dismiss review。"
        )
        return lines


class HumanSignalKind(StrEnum):
    CHANGES_REQUESTED = "changes_requested"
    CHANGE_REQUEST = "change_request"
    OBJECTION = "objection"
    AMBIGUOUS = "ambiguous"
    DISCUSSION = "discussion"


@dataclass(frozen=True)
class HumanSignalItem:
    kind: HumanSignalKind
    author: str
    source: str
    summary: str
    url: str = ""
    location: str = ""

    @property
    def blocks(self) -> bool:
        return self.kind != HumanSignalKind.DISCUSSION


@dataclass(frozen=True)
class HumanSignalAssessment:
    blocking: tuple[HumanSignalItem, ...] = ()
    discussion: tuple[HumanSignalItem, ...] = ()

    @property
    def has_blocking(self) -> bool:
        return bool(self.blocking)


class HumanReviewPolicy:
    """Conservative human-review signal classification protecting human authority.

    Excludes Action sticky summaries, Action inline finding markers, bot authors,
    and pure single-line `@claude review ...` command comments. Human `CHANGES_REQUESTED`
    (even with empty/short body), explicit change requests, objections, and ambiguous
    intent block; plain background/discussion/Q&A without change intent only display.
    """

    COMMAND_COMMENT_RE = re.compile(r"^@claude[ \t]+review(?:[ \t]+[A-Za-z0-9_-]+)*$")
    FINDING_MARKER = "claude-review-finding:v1:"
    REQUEST_PATTERNS = tuple(
        re.compile(p, re.IGNORECASE)
        for p in (
            r"请.{0,8}(?:改|修|删|移除|替换|调整|重命名|重写|回退|撤回|换成)",
            r"(?:需要|必须|应当|应该|建议).{0,12}(?:修改|改动|更改|改成|改为|调整|删除|移除|替换|重构|回退|撤回|换成)",
            r"(?:改成|改为|换成|替换为|删除这段|删掉|去掉|别这么|不要这样|不应该这样|不能这样)",
            r"修一下",
            r"请回退",
            r"\bplease\s+(?:change|fix|update|rename|remove|delete|revert|refactor|replace|use|avoid)\b",
            r"\b(?:must|need to|needs to)\s+(?:be\s+)?(?:changed|fixed|updated|renamed|removed|deleted|reverted|refactored|replaced)\b",
            r"\b(?:rename|replace|delete|revert)\s+(?:this|the|that)\b",
            r"\b(?:change|fix)\s+(?:this|the)\b",
            r"\bshould\s+be\s+(?:changed|fixed|renamed|replaced|updated|removed)\b",
            r"\bshould\s+(?:change|fix|update|rename|remove|replace)\b",
        )
    )
    OBJECTION_PATTERNS = tuple(
        re.compile(p, re.IGNORECASE)
        for p in (
            r"反对", r"不同意", r"不认可", r"不接受", r"不要合并", r"不能合并", r"回退这个方案", r"撤回",
            r"\bdisagree\b", r"\bobject to\b", r"\bwrong approach\b", r"\bwrong direction\b", r"\brevert this\b",
        )
    )
    AMBIGUOUS_PATTERNS = tuple(
        re.compile(p, re.IGNORECASE)
        for p in (
            r"是不是", r"是否", r"要不要", r"该不该", r"能不能", r"会不会", r"合适吗", r"合理吗", r"对吗",
            r"稳妥吗", r"安全吗", r"有点问题", r"有问题", r"有点担心", r"担心", r"不太对", r"感觉", r"有点怪",
            r"不太放心", r"不确定", r"再想想", r"再看看",
            r"\bnot sure\b", r"\bmaybe\b", r"\bmight be\b", r"\bshould we\b", r"\bshould this\b",
            r"\bis this\b", r"\bconcern\w*\b", r"\bworried\b", r"\bfeels? off\b", r"\bseems off\b",
            r"\bsomething seems\b", r"\bhmm\b",
        )
    )
    BACKGROUND_PATTERNS = tuple(
        re.compile(p, re.IGNORECASE)
        for p in (r"背景说明", r"背景", r"仅供参考", r"说明一下", r"补充背景", r"\bfyi\b", r"\bfor context\b", r"\bbackground:")
    )
    QUESTION_PATTERNS = tuple(
        re.compile(p, re.IGNORECASE)
        for p in (
            r"为什么", r"为何", r"请问", r"是什么", r"做什么用", r"如何理解",
            r"\bwhy (?:does|is|do|did)\b", r"\bhow (?:does|is|do|did)\b", r"\bwhat (?:does|is|are)\b",
        )
    )
    ACK_PATTERNS = tuple(
        re.compile(p, re.IGNORECASE)
        for p in (r"^lgtm\b", r"^looks good\b", r"收到", r"谢谢", r"感谢", r"辛苦了", r"^赞", r"^没问题", r"\bnice work\b")
    )

    def is_pure_command_comment(self, body: str) -> bool:
        clean = (body or "").strip()
        if not clean or "\n" in clean or "\r" in clean:
            return False
        return bool(self.COMMAND_COMMENT_RE.fullmatch(clean))

    def is_bot_author(self, author: str, identity: ReviewIdentity) -> bool:
        if not author:
            return False
        return author.endswith("[bot]") or author == identity.bot_login

    def is_excluded_comment(self, author: str, body: str, identity: ReviewIdentity) -> bool:
        text = body or ""
        stripped = text.strip()
        if self.is_bot_author(author, identity):
            return True
        if stripped.startswith(SUMMARY_MARKER) or text.startswith(SUMMARY_MARKER):
            return True
        if "<!-- " + self.FINDING_MARKER in text:
            return True
        if self.is_pure_command_comment(text):
            return True
        return False

    def classify_text(self, text: str) -> HumanSignalKind:
        clean = " ".join((text or "").split())
        if not clean:
            return HumanSignalKind.DISCUSSION
        if self._matches_any(clean, self.REQUEST_PATTERNS):
            return HumanSignalKind.CHANGE_REQUEST
        if self._matches_any(clean, self.OBJECTION_PATTERNS):
            return HumanSignalKind.OBJECTION
        if self._matches_any(clean, self.AMBIGUOUS_PATTERNS):
            return HumanSignalKind.AMBIGUOUS
        if self._matches_any(clean, self.ACK_PATTERNS):
            return HumanSignalKind.DISCUSSION
        if self._matches_any(clean, self.BACKGROUND_PATTERNS):
            return HumanSignalKind.DISCUSSION
        if self._matches_any(clean, self.QUESTION_PATTERNS):
            return HumanSignalKind.DISCUSSION
        return HumanSignalKind.AMBIGUOUS

    def assess(
        self,
        reviews: Sequence[ReviewSummary],
        threads: Sequence[ReviewThread],
        issue_comments: Sequence[IssueComment],
        review_decision: str,
        identity: ReviewIdentity,
    ) -> HumanSignalAssessment:
        blocking: list[HumanSignalItem] = []
        discussion: list[HumanSignalItem] = []

        latest_human: dict[str, ReviewSummary] = {}
        for r in reviews:
            if not self.is_bot_author(r.author, identity):
                latest_human[r.author or "unknown"] = r
        for author, r in latest_human.items():
            if r.state_upper == "CHANGES_REQUESTED":
                brief_body = self._brief(r.body)
                summary = f"CHANGES_REQUESTED review by {author}"
                summary += f": {brief_body}" if brief_body else "（正文为空或极短，CHANGES_REQUESTED 状态本身即阻塞）"
                item = HumanSignalItem(HumanSignalKind.CHANGES_REQUESTED, r.author, "review", summary, r.url)
                (blocking if item.blocks else discussion).append(item)
            elif (r.body or "").strip() and not self.is_excluded_comment(r.author, r.body, identity):
                kind = self.classify_text(r.body)
                item = HumanSignalItem(kind, r.author, "review", self._brief(r.body), r.url)
                (blocking if item.blocks else discussion).append(item)
        if review_decision.upper() == "CHANGES_REQUESTED" and not any(
            i.kind == HumanSignalKind.CHANGES_REQUESTED for i in blocking
        ):
            blocking.append(
                HumanSignalItem(
                    HumanSignalKind.CHANGES_REQUESTED,
                    "human-reviewer",
                    "reviewDecision",
                    "GitHub reviewDecision=CHANGES_REQUESTED（存在人工请求修改评审，绝不自动改码）",
                    reviews[-1].url if reviews else "",
                )
            )

        for t in threads:
            if t.is_resolved:
                continue
            candidates: list[tuple[str, str, str]] = [(t.author, t.body, t.url)]
            for rep in t.replies:
                candidates.append((rep.author, rep.body, rep.url))
            for author, body, url in candidates:
                if self.is_excluded_comment(author, body, identity):
                    continue
                if not (body or "").strip():
                    continue
                kind = self.classify_text(body)
                item = HumanSignalItem(
                    kind, author, "review-thread", self._brief(body), url or t.url, t.path
                )
                (blocking if item.blocks else discussion).append(item)

        for c in issue_comments:
            if self.is_excluded_comment(c.author, c.body, identity):
                continue
            if not (c.body or "").strip():
                continue
            kind = self.classify_text(c.body)
            item = HumanSignalItem(kind, c.author, "issue-comment", self._brief(c.body), c.url)
            (blocking if item.blocks else discussion).append(item)

        return HumanSignalAssessment(blocking=tuple(blocking), discussion=tuple(discussion))

    def _matches_any(self, text: str, patterns: Sequence[re.Pattern[str]]) -> bool:
        return any(p.search(text) for p in patterns)

    def _brief(self, text: str, limit: int = 200) -> str:
        clean = " ".join((text or "").split())
        return clean if len(clean) <= limit else clean[: limit - 1] + "…"


class ReviewFixPolicy:
    """Domain rules for pre-fix gates, fix scope, human authority, and verification."""

    def __init__(
        self,
        review_policy: ReviewPolicy | None = None,
        attach_rules: AttachStopPolicy | None = None,
        verification_rules: VerificationPolicy | None = None,
        human_rules: HumanReviewPolicy | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
    ) -> None:
        self.review_policy = review_policy or ReviewPolicy()
        self.attach_rules = attach_rules or AttachStopPolicy()
        self.verification_rules = verification_rules or VerificationPolicy()
        self.human_rules = human_rules or HumanReviewPolicy()
        self.max_rounds = max_rounds

    def prepare_command(self, pr_number: int, worktree: str, session_id: str) -> str:
        return (
            f'python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review prepare {pr_number} '
            f"--root {shlex.quote(worktree)} --session-id {shlex.quote(session_id)}"
        )

    def open_important_wakeup_guidance(self, pr_number: int, worktree: str, session_id: str) -> str:
        """Self-contained wakeup instruction naming #18 prepare/verify and #22 controlled publish entries."""
        return (
            f"PR #{pr_number} 当前 head 的 Review Ledger 含开放 Important，需要进入本地修复流程（由当前会话模型亲自改码，插件绝不代改）："
            f"第一步先执行修复前门禁与验证计划入口 `{self.prepare_command(pr_number, worktree, session_id)}`"
            "（确认 worktree/分支/干净现场/三方 head/非 draft/无冲突/Ledger 未过期未超轮/无阻塞人工意见/评审标准快照未变后进入 fixing）；"
            f"门禁通过后由当前会话模型按上述 Important 代码问题在绑定 worktree `{worktree}` 修复（排除 Nit/Pre-existing/普通 CI 失败/图像与人工意见）；"
            f"改码后运行原生验证协作入口 `{self.verify_command(pr_number, worktree, session_id)}`"
            f"（验证缺失或失败不提交不推送并保留现场）；随后调用受控提交推送入口 `{self.publish_command(pr_number, worktree, session_id)}`"
            "（另传 `--files <本轮明确修复文件相对路径>` 与 `--message \"fix: ...\"`；内部重跑全部门禁与原生验证，"
            "验证通过后只暂存显式文件、至多一个 Conventional Commit，复核远端 head 后用 HEAD:refs/heads/<PR远端head分支> 推送并自动回 watching 续等）。"
        )

    def verify_command(self, pr_number: int, worktree: str, session_id: str) -> str:
        return (
            f'python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review verify {pr_number} '
            f"--root {shlex.quote(worktree)} --session-id {shlex.quote(session_id)}"
        )

    def publish_command(self, pr_number: int, worktree: str, session_id: str) -> str:
        return (
            f'python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review publish {pr_number} '
            f"--root {shlex.quote(worktree)} --session-id {shlex.quote(session_id)}"
        )

    def merge_gate(self, pr: ReviewPr) -> tuple[PauseReason | None, tuple[str, ...]]:
        mergeable = (pr.mergeable or "").upper()
        merge_state = (pr.merge_state_status or "").upper()
        if mergeable == "CONFLICTING" or merge_state == "DIRTY":
            return (
                PauseReason.MERGE_CONFLICT,
                (
                    f"远端报告 PR 与 base 分支存在合并冲突（merge-conflict：mergeable={pr.mergeable} mergeStateStatus={pr.merge_state_status}）；"
                    "绝不自动 merge base 或 rebase",
                ),
            )
        if merge_state == "BEHIND":
            return (
                PauseReason.NEEDS_REBASE,
                (
                    "远端报告分支落后 base 需先同步/rebase（needs-rebase：mergeStateStatus=BEHIND）；"
                    "绝不自动 merge base、rebase 或改写历史",
                ),
            )
        return None, ()

    def is_visual_artifact(self, finding: Finding) -> bool:
        suffixes = VerificationPolicy.VISUAL_SUFFIXES
        return bool(finding.path) and finding.path.lower().endswith(suffixes)

    def code_actionable(self, ledger: ReviewLedger | None) -> tuple[tuple[Finding, ...], tuple[Finding, ...]]:
        if ledger is None:
            return (), ()
        classification = ledger.classify(max_nits=self.review_policy.max_nits)
        actionable = tuple(
            f for f in classification.actionable_important if not self.is_visual_artifact(f)
        )
        visual = tuple(
            f for f in classification.open_important
            if self.is_visual_artifact(f) and not f.needs_confirmation
        )
        return actionable, visual

    def evaluate_prepare(self, facts: PrepareGateFacts) -> PrepareDecision:
        loop = facts.loop
        ledger = facts.ledger
        pr = facts.pr
        if facts.session_id and loop.session_id != facts.session_id:
            return PrepareDecision(
                failures=(
                    f"循环归属根 session_id={loop.session_id}，与本次请求的 session_id={facts.session_id} 不一致；不改动他人会话循环",
                )
            )
        if loop.status != LoopStatus.WATCHING:
            if loop.status == LoopStatus.PAUSED:
                reason = loop.pause_reason.value if loop.pause_reason else "未记录"
                return PrepareDecision(
                    failures=(
                        f"循环处于暂停状态 paused（pause_reason={reason}）；暂停只有显式 resume 并校验通过才能离开，prepare 绝不隐式恢复",
                    )
                )
            return PrepareDecision(
                failures=(f"循环当前状态为 {loop.status.value}（须为 watching），不进入本地修复",)
            )

        root_resolved = facts.root.resolve()
        wt_ok = Path(loop.worktree).resolve() == root_resolved
        repo_root_ok = (not loop.repo_root) or Path(loop.repo_root).resolve() == root_resolved
        if not (wt_ok and repo_root_ok):
            return PrepareDecision(
                pause_reason=PauseReason.WORKSPACE_MISMATCH,
                failures=(
                    f"仓库根/worktree 路径与循环记录不一致（workspace-mismatch）：记录 worktree={loop.worktree} repo_root={loop.repo_root}，"
                    f"实际 git top_level={root_resolved}；请回到绑定 worktree 执行",
                ),
            )

        branch = facts.current_branch
        mapping_err = self.attach_rules.branch_mapping_rejection(pr, facts.branch_facts)
        recorded_branches = {b for b in (loop.local_branch, loop.head_branch) if b}
        if (
            not branch
            or branch not in recorded_branches
            or (mapping_err is not None)
        ):
            detail = "当前处于 detached HEAD（无本地分支）" if not branch else (
                mapping_err or f"当前分支 {branch} 不属于循环记录分支 {sorted(recorded_branches)}"
            )
            return PrepareDecision(
                pause_reason=PauseReason.BRANCH_MISMATCH,
                failures=(f"当前分支与 PR head 或合法 worktree 映射不符（branch-mismatch）：{detail}",),
            )

        if facts.dirty_entries:
            preview = "; ".join(facts.dirty_entries[:5])
            return PrepareDecision(
                pause_reason=PauseReason.DIRTY_WORKTREE,
                failures=(
                    f"工作区不完全干净（dirty-worktree，共 {len(facts.dirty_entries)} 项，含 staged/unstaged/未跟踪文件）：{preview}；"
                    "绝不运行 git stash / checkout -- . / reset --hard 清理现场，请先人工处理干净",
                ),
            )

        local_head = facts.local_head or ""
        if not local_head or local_head != loop.head_sha or pr.head_sha != loop.head_sha:
            return PrepareDecision(
                pause_reason=PauseReason.UNKNOWN_HEAD,
                failures=(
                    f"三方 head 不一致（unknown-head）：本地 HEAD={local_head or '未知'}、远端 headRefOid={pr.head_sha or '未知'}、"
                    f"循环预期 head_sha={loop.head_sha}；绝不 fetch 后强推或覆盖用户提交",
                ),
            )

        if not pr.is_open:
            return PrepareDecision(
                close_terminal=True,
                failures=(f"PR 状态非 OPEN（state={pr.state}），本地循环转入对应终态，绝不进入修复",),
            )
        if pr.is_draft:
            return PrepareDecision(
                pause_reason=PauseReason.CONVERTED_TO_DRAFT,
                failures=("PR 已重新变为 draft（converted-to-draft）：暂停本地修复，不自动发远端 stop，需显式 resume 恢复",),
            )

        merge_reason, merge_failures = self.merge_gate(pr)
        if merge_reason is not None:
            return PrepareDecision(pause_reason=merge_reason, failures=merge_failures)

        if facts.human_signals.has_blocking:
            items_preview = "; ".join(
                f"{item.author}: {item.summary}" + (f" ({item.url})" if item.url else "")
                for item in facts.human_signals.blocking[:3]
            )
            return PrepareDecision(
                pause_reason=PauseReason.HUMAN_REVIEW,
                failures=(
                    f"检测到 {len(facts.human_signals.blocking)} 条人工评审阻塞信号（human-review：CHANGES_REQUESTED/修改要求/反对/歧义保守判定），"
                    f"立即暂停且绝不自动照改、绝不 resolve/dismiss：{items_preview}",
                ),
            )

        if ledger is None:
            return PrepareDecision(failures=("无有效 Review Ledger，修复前门禁拒绝进入改码",))
        assessment = self.review_policy.assess_ledger(ledger, pr.head_sha, loop.head_sha)
        if assessment.freshness != LedgerFreshness.CURRENT:
            return PrepareDecision(
                failures=(
                    "Ledger 为过期评审（last_reviewed_head_sha 不等于预期 head_sha），过期评审不驱动修复",
                )
            )
        if assessment.converged:
            return PrepareDecision(
                mark_converged=True,
                failures=("当前 head 对应 Review Ledger status=converged（已收敛终态），不进入修复",),
            )
        if assessment.escalated or assessment.round_limit_reached:
            return PrepareDecision(
                pause_reason=PauseReason.ESCALATED,
                failures=(
                    f"Ledger 已达轮次/升级上限（escalated：round={ledger.round}，max_rounds={self.max_rounds}，status={ledger.status.value}）；"
                    "绝不开始新一轮修复、绝不自动重置轮次或重发评审触发",
                ),
            )
        classification = ledger.classify(max_nits=self.review_policy.max_nits)
        if classification.ambiguous_important:
            details = "; ".join(
                f"{('[' + f.location + '] ') if f.location else ''}{f.brief(80)}"
                for f in classification.ambiguous_important[:5]
            )
            return PrepareDecision(
                pause_reason=PauseReason.IMPORTANT_AMBIGUOUS,
                failures=(
                    f"存在 {classification.ambiguous_count} 条含义歧义或冲突的开放 Important，无法安全转为代码更改：{details}；"
                    "已 paused(important-ambiguous) 等待显式确认/resume",
                ),
            )

        snapshot_now = facts.snapshot_now
        stored_snapshot = loop.standard_snapshot
        if snapshot_now is None or stored_snapshot is None:
            drift = ("<snapshot-baseline-missing>",)
        else:
            drift = snapshot_now.diff(stored_snapshot)
        if drift:
            drift_txt = "、".join(drift)
            return PrepareDecision(
                pause_reason=PauseReason.REVIEW_STANDARD_CHANGED,
                failures=(
                    f"评审标准快照 {drift_txt} 发生变化（review-standard-changed，含 action_sha/review_model/rules_fingerprint 核对；"
                    "rules_fingerprint 取 REVIEW.md 内容哈希或固定空值，绝不用 Ledger review_rules_sha）；须显式 resume 校验后按新标准继续",
                ),
            )

        code_items, non_code_items = self.code_actionable(ledger)
        if not code_items:
            return PrepareDecision(
                failures=(
                    f"当前 head 无可执行的 AI Reviewer 开放 Important 代码问题（开放 Important {classification.open_important_count} 条）；"
                    "Nit 与 Pre-existing 不触发修复、不提交，图像/截图/设计稿/视觉稿等非代码产物亦不自动修改",
                ),
                non_code_important=non_code_items,
            )
        if facts.verification_plan.is_empty:
            return PrepareDecision(
                pause_reason=PauseReason.VERIFICATION_MISSING,
                code_important=code_items,
                non_code_important=non_code_items,
                failures=("缺少可识别验证方式：仓库未声明任何可识别的原生验证工具链/目标，不进入 fixing、不提交不推送",),
            )
        return PrepareDecision(
            enter_fixing=True,
            code_important=code_items,
            non_code_important=non_code_items,
            notes=(
                "全部修复前门禁通过，循环转入 fixing；本入口不执行任何代码修改或提交推送。",
            ),
        )

    def evaluate_verification_outcome(
        self, kind: VerificationOutcomeKind, records: tuple[CommandExecutionRecord, ...]
    ) -> tuple[PauseReason | None, tuple[str, ...], tuple[str, ...]]:
        """Map native verification outcome to pause reason, failure lines, and notes (no I/O)."""
        if kind == VerificationOutcomeKind.MISSING:
            return (
                PauseReason.VERIFICATION_MISSING,
                (
                    "缺少可识别验证方式：目标仓库未声明 Makefile 标准目标、package.json 脚本、pyproject 原生工具或其他原生运行器；"
                    "不提交不推送（paused(verification-missing)），未提交现场保持原样；"
                    "恢复前需显式处理干净并通过 resume 校验（绝不自动丢弃、checkout 还原或 git stash）",
                ),
                (),
            )
        if kind == VerificationOutcomeKind.FAILED:
            failed_records = [r for r in records if r.returncode != 0 or r.timed_out]
            first = failed_records[0] if failed_records else None
            detail = ""
            if first is not None:
                detail = f"失败命令 {first.command.display()}，退出码={first.returncode}" + (
                    "（超时）" if first.timed_out else ""
                ) + f"；尾部摘要: {first.tail_summary[:400]}"
            return (
                PauseReason.VERIFICATION_FAILED,
                (
                    f"原生验证非零/超时失败（paused(verification-failed)）：{detail}",
                    "现场有未提交改动，恢复前需显式处理干净并通过 resume 校验（绝不自动丢弃、checkout 还原或 git stash；本步骤零提交零推送）",
                    "再次明确：恢复前需显式处理干净并通过 `resume` 校验（paused 只能由显式 resume 离开）。",
                ),
                (),
            )
        return (
            None,
            (),
            (
                "原生验证全部通过，未提交现场保持原样；提交与推送由后续受控提交推送步骤负责（本票不实现受控提交推送）。",
            ),
        )

    def evaluate_verify_preconditions(self, facts: VerifyGateFacts) -> VerifyGateDecision:
        loop = facts.loop
        pr = facts.pr
        if loop is None:
            return VerifyGateDecision(failures=("未找到目标 PR 对应的本地评审循环记录（请先 review attach）",))
        if facts.session_id and loop.session_id != facts.session_id:
            return VerifyGateDecision(
                failures=(
                    f"循环归属根 session_id={loop.session_id} 与本次 session_id={facts.session_id} 不一致；不改动他人会话循环",
                )
            )
        if loop.status != LoopStatus.FIXING:
            if loop.status == LoopStatus.PAUSED:
                pr_txt = loop.pause_reason.value if loop.pause_reason else "未知"
                return VerifyGateDecision(
                    failures=(
                        f"循环当前处于 paused（pause_reason={pr_txt}）：暂停只有显式 resume 校验通过才能离开，verify 绝不隐式恢复",
                    )
                )
            return VerifyGateDecision(
                failures=(
                    f"循环当前状态为 {loop.status.value}（须为 fixing）：请先运行 review prepare {loop.pr_number} 完成修复前门禁后再执行原生验证",
                )
            )
        if pr is None:
            return VerifyGateDecision(failures=("目标 PR 远端信息不可用，拒绝执行验证",))

        root_resolved = facts.root.resolve()
        wt_ok = Path(loop.worktree).resolve() == root_resolved
        repo_root_ok = (not loop.repo_root) or Path(loop.repo_root).resolve() == root_resolved
        if not (wt_ok and repo_root_ok):
            return VerifyGateDecision(
                pause_reason=PauseReason.WORKSPACE_MISMATCH,
                failures=(f"验证 worktree 路径与循环记录不一致（workspace-mismatch）：记录={loop.worktree} 实际={root_resolved}",),
            )

        branch = facts.current_branch
        mapping_err = self.attach_rules.branch_mapping_rejection(pr, facts.branch_facts)
        recorded_branches = {b for b in (loop.local_branch, loop.head_branch) if b}
        if not branch or branch not in recorded_branches or mapping_err is not None:
            detail = "当前处于 detached HEAD" if not branch else (mapping_err or f"当前分支 {branch} 非记录分支")
            return VerifyGateDecision(
                pause_reason=PauseReason.BRANCH_MISMATCH,
                failures=(f"验证分支与记录不一致（branch-mismatch）：{detail}",),
            )

        local_head = facts.local_head or ""
        if not local_head or local_head != loop.head_sha or pr.head_sha != loop.head_sha:
            return VerifyGateDecision(
                pause_reason=PauseReason.UNKNOWN_HEAD,
                failures=(
                    f"head 三方关系偏离本轮预期（unknown-head）：本地 HEAD={local_head or '未知'}、远端 head={pr.head_sha or '未知'}、"
                    f"本轮预期 head={loop.head_sha}（原生验证必须先于提交执行；若已本地提交请人工核对，绝不 reset 覆盖）",
                ),
            )

        if not pr.is_open:
            return VerifyGateDecision(
                close_terminal=True,
                failures=(f"PR 状态非 OPEN（state={pr.state}），循环转入对应终态，不执行验证",),
            )
        if pr.is_draft:
            return VerifyGateDecision(
                pause_reason=PauseReason.CONVERTED_TO_DRAFT,
                failures=("PR 已转为 draft（converted-to-draft），暂停本地修复循环",),
            )
        return VerifyGateDecision(proceed=True)


class VerificationOutcomeKind(StrEnum):
    PASSED = "passed"
    MISSING = "missing"
    FAILED = "failed"


@dataclass(frozen=True)
class CommandExecutionRecord:
    command: VerificationCommand
    returncode: int
    tail_summary: str
    timed_out: bool = False


@dataclass(frozen=True)
class VerifyQuery:
    start: Path
    selector: str | None = None
    session_id: str = ""


@dataclass(frozen=True)
class VerifyGateFacts:
    loop: ReviewLoop | None
    pr: ReviewPr | None
    root: Path
    session_id: str
    current_branch: str | None
    local_head: str | None
    branch_facts: BranchMappingFacts


@dataclass(frozen=True)
class VerifyGateDecision:
    proceed: bool = False
    pause_reason: PauseReason | None = None
    close_terminal: bool = False
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifyReport:
    exit_code: int
    repo: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    head_sha: str = ""
    loop_status: str = ""
    pause_reason: PauseReason | None = None
    worktree: str = ""
    session_id: str = ""
    verification_passed: bool = False
    plan: VerificationPlan = field(default_factory=VerificationPlan)
    records: tuple[CommandExecutionRecord, ...] = ()
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def format_lines(self) -> list[str]:
        lines = [f"review verify 结果（退出码 {self.exit_code}）"]
        if self.pr_number is not None:
            lines.append(f"  目标 PR: #{self.pr_number} {self.pr_url}（repo={self.repo}）")
        lines.extend([
            f"  worktree: {self.worktree or '未知'}；根 session_id: {self.session_id or '未指定'}；head_sha: {self.head_sha or '未知'}",
            f"  本地循环状态: {self.loop_status or '未绑定'}",
        ])
        if self.pause_reason is not None:
            lines.append(f"  pause_reason: {self.pause_reason.value}（{self.pause_reason.label_zh()}）")
        lines.append(f"  原生验证结论: {'全部通过' if self.verification_passed else '未通过/未执行'}")

        lines.append("[原生验证计划与执行记录（参数数组执行、非交互环境、带单项与总超时）]")
        if self.plan.is_empty:
            lines.append("  计划: 缺少可识别验证方式")
        else:
            lines.append("  计划命令: " + ", ".join(c.display() for c in self.plan.commands))
        for rec in self.records:
            timeout_tag = "（超时终止）" if rec.timed_out else ""
            lines.append(f"  - 命令: {rec.command.display()} -> 退出码={rec.returncode}{timeout_tag} [来源 {rec.command.source}]")
            lines.append("    截断尾部摘要:")
            if rec.tail_summary:
                for line in rec.tail_summary.splitlines() or [rec.tail_summary]:
                    lines.append(f"      {line}")
            else:
                lines.append("      （无输出）")

        if self.failures:
            lines.append("  失败/暂停原因:")
            lines.extend(f"    - {item}" for item in self.failures)
        lines.extend(f"  说明: {note}" for note in self.notes)
        lines.append(
            "  边界声明: review verify 绝不执行 git add/git commit/git push（成功亦未执行 git commit、未执行 git push），"
            "绝不 stash/丢弃/覆盖未提交现场，绝不新建 scripts/ 或临时任务脚本，绝不改写 Makefile/package.json，"
            "绝不写 settings.json/REVIEW.md，绝不 resolve/dismiss。"
        )
        return lines


PREPARE_SUBCOMMAND = "prepare"
WAIT_SUBCOMMAND = "wait"
STATUS_SUBCOMMAND = "status"
CLI_PLUGIN_COMMAND = 'python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review'


class WaitActionKind(StrEnum):
    CONTINUE = "continue"
    SILENT_EXIT = "silent_exit"
    WAKE_IMPORTANT = "wake_important"
    WAKE_CONVERGED = "wake_converged"
    WAKE_PAUSE = "wake_pause"


@dataclass(frozen=True)
class WaitQuery:
    start: Path
    selector: str | None = None
    session_id: str = ""
    wait_generation: int | None = None


@dataclass(frozen=True)
class WaitDecision:
    action: WaitActionKind
    persist: bool = False
    ledger: ReviewLedger | None = None
    pause_reason: PauseReason | None = None
    align_head_to: str = ""
    mark_external_stop: bool = False
    notify_pause: bool = True
    diagnostic_url: str = ""
    detail: str = ""
    close_merged: bool | None = None


@dataclass(frozen=True)
class WaitReport:
    exit_code: int
    stderr_lines: tuple[str, ...] = ()
    stdout_lines: tuple[str, ...] = ()

    def format_stderr(self) -> str:
        return "\n".join(self.stderr_lines)

    def format_stdout(self) -> str:
        return "\n".join(self.stdout_lines)


class ReviewWaitPolicy:
    """Pure domain rules for bounded review waiting, wake gating, and commands."""

    def __init__(
        self,
        subscription_label: str = SUBSCRIPTION_LABEL,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        segment_budget_seconds: float = SEGMENT_BUDGET_SECONDS,
        initial_interval_seconds: float = 10.0,
        max_interval_seconds: float = 30.0,
        backoff_factor: float = 2.0,
        review_policy: ReviewPolicy | None = None,
        retry_delays_seconds: tuple[float, ...] = (2.0, 4.0, 8.0),
    ) -> None:
        self.subscription_label = subscription_label
        self.max_rounds = max_rounds
        self.segment_budget_seconds = segment_budget_seconds
        self.initial_interval_seconds = initial_interval_seconds
        self.max_interval_seconds = max_interval_seconds
        self.backoff_factor = backoff_factor
        self.review_policy = review_policy or ReviewPolicy(
            subscription_label=subscription_label, max_rounds=max_rounds
        )
        self.retry_delays_seconds = retry_delays_seconds

    def is_retryable_error(self, exc: ReviewPortError) -> bool:
        return exc.kind in (ReviewPortErrorKind.TRANSIENT, ReviewPortErrorKind.RATE_LIMIT)

    def retry_delay(self, retry_index: int) -> float | None:
        if retry_index < 0 or retry_index >= len(self.retry_delays_seconds):
            return None
        return self.retry_delays_seconds[retry_index]

    def next_interval(self, current: float) -> float:
        return min(self.max_interval_seconds, current * self.backoff_factor)

    def sleep_delay(
        self, interval: float, now: float, segment_deadline: float, loop: ReviewLoop
    ) -> float:
        cap = segment_deadline - now
        if loop.wait_deadline_at is not None:
            cap = min(cap, loop.wait_deadline_at - now)
        return max(0.0, min(interval, cap))

    def cumulative_expired(self, loop: ReviewLoop, now: float) -> bool:
        return loop.wait_timed_out(now)

    def segment_expired(self, now: float, segment_deadline: float) -> bool:
        return now >= segment_deadline

    def pause_decision(
        self,
        loop: ReviewLoop,
        reason: PauseReason,
        detail: str,
        mark_external_stop: bool = False,
        diagnostic_url: str = "",
    ) -> WaitDecision:
        return WaitDecision(
            WaitActionKind.WAKE_PAUSE,
            persist=True,
            pause_reason=reason,
            mark_external_stop=mark_external_stop,
            diagnostic_url=diagnostic_url,
            notify_pause=loop.notified_pause_reason != reason.value,
            detail=detail,
        )

    def iso_timestamp(self, raw: str) -> float | None:
        if not raw or not raw.strip():
            return None
        try:
            return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError):
            return None

    def find_remote_stop_comment(
        self, loop: ReviewLoop, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> IssueComment | None:
        found: IssueComment | None = None
        for comment in comments:
            if identity.accepts(comment.author):
                continue
            if comment.id in loop.acknowledged_stop_comment_ids:
                continue
            lines = comment.body.splitlines()
            if not lines or lines[0].strip() != STOP_COMMAND:
                continue
            ts = self.iso_timestamp(comment.created_at)
            if ts is not None and loop.created_at and ts < loop.created_at - 1.0:
                continue
            if found is None or comment.id > found.id:
                found = comment
        return found

    def action_run_url(self, text: str, fallback: str) -> str:
        match = ACTION_RUN_URL_RE.search(text or "")
        return match.group(0) if match else fallback

    def remote_review_error_signal(
        self,
        pr: ReviewPr,
        loop: ReviewLoop,
        ledger: ReviewLedger | None,
        sticky: IssueComment | None,
        fresh_current: bool,
    ) -> tuple[str, str] | None:
        if ledger is not None and ledger.verdict.strip().lower() == "error" and fresh_current:
            body_text = sticky.body if sticky is not None else ""
            fallback_url = ledger.comment_url or (sticky.url if sticky is not None else "") or pr.url
            return (
                f"当前 head Ledger 携带评审错误结论 verdict={ledger.verdict}（round={ledger.round}，绝不重发评审命令）",
                self.action_run_url(body_text, fallback_url),
            )
        if sticky is not None and (ledger is None or ledger.last_reviewed_head_sha == loop.head_sha):
            if REVIEW_ERROR_SIGNAL_RE.search(sticky.body):
                return (
                    f"远端 sticky 汇总报告当前跟踪 head {loop.head_sha} 评审 error 信号（保留诊断链接，绝不自动重试）",
                    self.action_run_url(sticky.body, sticky.url or pr.url),
                )
        return None

    def evaluate(
        self,
        loop: ReviewLoop,
        pr: ReviewPr,
        ledger: ReviewLedger | None,
        sticky: IssueComment | None,
        comments: Sequence[IssueComment],
        checks: Sequence[CheckItem],
        identity: ReviewIdentity,
        now: float,
        snapshot_now: ReviewStandardSnapshot | None = None,
    ) -> WaitDecision:
        if not loop.can_watch or loop.is_terminal:
            return WaitDecision(WaitActionKind.SILENT_EXIT)
        if not pr.is_open:
            return WaitDecision(WaitActionKind.SILENT_EXIT, persist=True, close_merged=pr.is_merged)

        superseded = loop.is_acknowledged_ledger(ledger)
        assessment = self.review_policy.assess_ledger(ledger, pr.head_sha, loop.head_sha)
        fresh_current = assessment.freshness == LedgerFreshness.CURRENT and ledger is not None
        if fresh_current and ledger is not None and not superseded:
            round_cap = ledger.round >= self.max_rounds and assessment.classification.open_important_count > 0
            if ledger.status == LedgerStatus.ESCALATED or round_cap:
                detail = (
                    f"当前 head Ledger status=escalated（第 {ledger.round} 轮，open Important={assessment.classification.open_important_count}；含 A→B→A 震荡可能）"
                    if ledger.status == LedgerStatus.ESCALATED
                    else f"当前 head Ledger 已达 round={ledger.round} 轮上限仍有 {assessment.classification.open_important_count} 个 open Important"
                )
                return self.pause_decision(loop, PauseReason.ESCALATED, detail)

        if pr.is_draft:
            return self.pause_decision(
                loop,
                PauseReason.CONVERTED_TO_DRAFT,
                "PR 由 ready 转为 draft：按契约停止本地等待/修复/推送（未向远端发送 stop，远端订阅保持不变）",
            )

        if snapshot_now is not None and loop.standard_snapshot is not None:
            drift_fields = snapshot_now.diff(loop.standard_snapshot)
            if drift_fields:
                return self.pause_decision(
                    loop,
                    PauseReason.REVIEW_STANDARD_CHANGED,
                    f"评审标准三项指纹漂移（变更项={', '.join(drift_fields)}）：Action SHA、生效评审模型或 base/默认分支根 "
                    f"{self.review_policy.rules_file_name} 内容哈希发生变化（绝不使用 Ledger review_rules_sha 判漂移，普通 base 提交不误伤，"
                    "纯本地 watcher/存储/租约升级不触发）；已停止自动修复与等待，须显式 review resume 通过全量校验写入新快照后恢复",
                )

        stop_comment = self.find_remote_stop_comment(loop, comments, identity)
        if stop_comment is not None:
            return self.pause_decision(
                loop,
                PauseReason.REMOTE_STOP,
                f"检测到非本地发起（{stop_comment.author}）的远端精确首行 `{STOP_COMMAND}` 评论，尊重人工停止绝不逆转",
                mark_external_stop=True,
            )

        if (
            not superseded
            and ledger is not None
            and loop.subscription_requested
            and ledger.status == LedgerStatus.UNSUBSCRIBED
            and identity.accepts(ledger.author_login)
        ):
            return self.pause_decision(
                loop,
                PauseReason.EXTERNAL_UNSUBSCRIBE,
                f"本地已建立订阅后，可信 Review Ledger status 变为 unsubscribed（round={ledger.round}）",
                mark_external_stop=True,
            )
        if loop.subscription_requested and not pr.has_label(self.subscription_label):
            return self.pause_decision(
                loop,
                PauseReason.EXTERNAL_UNSUBSCRIBE,
                f"本地已建立订阅后，外部移除了 {self.subscription_label} label（绝不自动补 label 或重发 always）",
                mark_external_stop=True,
            )

        if superseded:
            return WaitDecision(WaitActionKind.CONTINUE)

        error_signal = self.remote_review_error_signal(pr, loop, ledger, sticky, fresh_current)
        if error_signal is not None:
            detail, diagnostic_url = error_signal
            return self.pause_decision(
                loop, PauseReason.REMOTE_REVIEW_ERROR, detail, diagnostic_url=diagnostic_url
            )

        if pr.head_sha and pr.head_sha != loop.head_sha:
            return WaitDecision(
                WaitActionKind.CONTINUE,
                persist=True,
                align_head_to=pr.head_sha,
                detail=f"远端 PR head 由 {loop.head_sha} 前进到 {pr.head_sha}，按新 head 重置 30 分钟累计等待窗口",
            )

        if fresh_current and ledger is not None and ledger.is_converged_for(pr.head_sha, loop.head_sha):
            return WaitDecision(
                WaitActionKind.WAKE_CONVERGED,
                persist=True,
                ledger=ledger,
                detail=f"当前 head 第 {ledger.round} 轮 Review Ledger 为 converged",
            )
        if (
            fresh_current
            and ledger is not None
            and ledger.status == LedgerStatus.ACTIVE
            and assessment.classification.open_important_count > 0
            and not assessment.round_limit_reached
            and loop.has_new_current_ledger(ledger)
        ):
            return WaitDecision(
                WaitActionKind.WAKE_IMPORTANT,
                persist=True,
                ledger=ledger,
                detail=f"当前 head 出现第 {ledger.round} 轮新 Review Ledger，含 {assessment.classification.open_important_count} 个 open Important",
            )
        if (
            fresh_current
            and ledger is not None
            and ledger.status == LedgerStatus.ACTIVE
            and loop.has_new_current_ledger(ledger)
        ):
            return WaitDecision(
                WaitActionKind.CONTINUE,
                persist=True,
                ledger=ledger,
                detail="收到当前 head 新 Review Ledger（无开放 Important），推进游标并重置 30 分钟窗口后继续等待",
            )
        return WaitDecision(WaitActionKind.CONTINUE)

    def apply_decision(
        self, loop: ReviewLoop, decision: WaitDecision, now: float
    ) -> None:
        budget = int(self.review_policy.wait_budget_seconds)
        if decision.close_merged is not None:
            loop.close(decision.close_merged, now)
            return
        if decision.align_head_to:
            loop.align_head(decision.align_head_to, now, expected_old=loop.head_sha, wait_budget_seconds=budget)
        if decision.ledger is not None and decision.action in (
            WaitActionKind.WAKE_IMPORTANT,
            WaitActionKind.WAKE_CONVERGED,
            WaitActionKind.CONTINUE,
        ):
            loop.advance_cursor(decision.ledger, now, wait_budget_seconds=budget)
        if decision.action == WaitActionKind.WAKE_CONVERGED:
            loop.mark_converged(now)
        elif decision.action == WaitActionKind.WAKE_PAUSE and decision.pause_reason is not None:
            if decision.mark_external_stop:
                loop.external_stop_detected = True
            loop.pause(decision.pause_reason, now)
            if decision.notify_pause:
                loop.mark_pause_notified(decision.pause_reason, now)
        elif decision.action == WaitActionKind.WAKE_IMPORTANT:
            loop.revoke_lease()

    def prepare_command(self, loop: ReviewLoop) -> str:
        return ReviewFixPolicy(
            review_policy=self.review_policy, max_rounds=self.max_rounds
        ).prepare_command(loop.pr_number, loop.worktree, loop.session_id)

    def status_command(self, loop: ReviewLoop) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} {STATUS_SUBCOMMAND} {loop.pr_number} "
            f"--root {loop.worktree} --session-id {loop.session_id}"
        )

    def important_wake_lines(
        self, loop: ReviewLoop, ledger: ReviewLedger, overview: Sequence[str]
    ) -> list[str]:
        cls = ledger.classify()
        lines = [
            "=== Sagittarius AI 评审唤醒：当前 head 新 Review Ledger 含开放 Important（exit 2）===",
            f"PR: #{loop.pr_number} {loop.pr_url}（repo={loop.repo}）",
            f"当前 head SHA: {loop.head_sha}；Ledger round={ledger.round} status={ledger.status.value} last_reviewed_head_sha={ledger.last_reviewed_head_sha}",
            f"open Important 数量: {cls.open_important_count}（可执行 {cls.actionable_count}，歧义/冲突 {cls.ambiguous_count}）",
            "open Important 摘要（仅本次内存读取，不写本地 findings 账本）:",
        ]
        for item in cls.open_important:
            loc = f"[{item.location}] " if item.location else ""
            tag = "可执行候选" if item.is_actionable else "歧义/冲突需门禁确认"
            lines.append(f"  - {loc}{item.brief()}（{tag}）")
        lines.extend([
            "修复流程指引（当前会话模型执行，不自动合并、不碰普通 CI 或人工意见）:",
            "  1. 先执行修复前门禁命令核对工作区/分支/三方 head/Ledger 轮次与快照；",
            "  2. 门禁通过后由当前会话模型只修改 AI Reviewer 的可执行 Important 代码问题；",
            "  3. 最后调用受控提交推送入口 `review publish <PR> --files <明确修复文件> --message \"fix: ...\"` 完成原生验证、验证通过后 Conventional Commit 提交与显式 refspec 推送（验证失败绝不提交推送）。",
            "第一步请原样执行以下修复前门禁命令:",
            f"  {self.prepare_command(loop)}",
            "[AI 评审收敛 vs PR 可合并概况（普通 CI 失败与人工未解决线程仅列出、不自动修复）]",
        ])
        lines.extend(f"  {line}" for line in overview)
        return lines

    def merge_overview_summary(
        self, pr: ReviewPr, ledger: ReviewLedger | None, checks: Sequence[CheckItem], activity: ReviewActivityOverview | None
    ) -> list[str]:
        assessment = self.review_policy.assess_ledger(ledger, pr.head_sha, None)
        required, other = self.review_policy.partition_checks(checks)
        act = activity or ReviewActivityOverview(0, 0, 0, 0, 0, 0, 0, 0)
        merge_lines = self.review_policy.merge_overview_lines(pr, required, other, act)
        lines = [f"AI 评审收敛概况: {assessment.verdict_zh()}"]
        lines.extend(merge_lines)
        return lines

    def converged_wake_lines(
        self, loop: ReviewLoop, ledger: ReviewLedger, overview: Sequence[str]
    ) -> list[str]:
        return [
            "=== Sagittarius AI 评审唤醒：当前 head Review Ledger 已收敛（converged，exit 2）===",
            f"PR: #{loop.pr_number} {loop.pr_url}（repo={loop.repo}）",
            f"当前 head SHA: {loop.head_sha}；Ledger round={ledger.round} status={ledger.status.value}",
            "AI 评审收敛: 已收敛（仅认当前 head 且 last_reviewed_head_sha 同时匹配远端与本地跟踪 head 的 converged Ledger）",
            "本地循环已转入终态 converged、吊销 watcher 租约并释放 session 活跃槽位；本次通知一次后不再继续后台等待。",
            "[status 汇总（只读诊断）]",
            f"  本地循环状态: {loop.status.value}（{loop.status.label_zh()}）",
            f"  完整只读 status 命令: {self.status_command(loop)}",
            "[AI 评审收敛 vs PR 可合并概况（普通 CI 失败与人工未解决线程仅列出、不自动修复）]",
            *(f"  {line}" for line in overview),
            "  说明: 普通 CI 失败与人工未解决线程仅作概况列出，本循环不自动修复、不 resolve/dismiss 线程、不合并 PR。",
        ]

    def pause_wake_lines(
        self, loop: ReviewLoop, decision: WaitDecision, overview: Sequence[str]
    ) -> list[str]:
        reason = decision.pause_reason
        reason_txt = reason.value if reason is not None else "unknown"
        label_zh = reason.label_zh() if reason is not None else "暂停"
        lines = [
            f"=== Sagittarius AI 评审唤醒：循环进入暂停 {reason_txt}（exit 2，仅通知一次）===",
            f"PR: #{loop.pr_number} {loop.pr_url}（repo={loop.repo}）",
            f"当前跟踪 head SHA: {loop.head_sha}；Ledger 游标 round={loop.cursor_round} head={loop.cursor_head_sha or '无'}",
            f"pause_reason: {reason_txt}（{label_zh}）",
            f"暂停详情: {decision.detail}",
        ]
        if decision.diagnostic_url:
            lines.append(f"诊断 URL（保留供人工排查）: {decision.diagnostic_url}")
        if reason == PauseReason.ESCALATED:
            lines.append("建议与边界: 需人工查看评审结论并决定是否调整方案；绝不自动重置评审轮次预算，也绝不重发 `@claude review` 触发。")
        if reason in (PauseReason.EXTERNAL_UNSUBSCRIBE, PauseReason.REMOTE_STOP):
            lines.append(f"边界与建议: 绝不补加 `{self.subscription_label}` label、绝不重发 `@claude review always` 或 `@claude review` 逆转人工停止；如需继续必须由用户显式决定并 resume。")
        if reason == PauseReason.REMOTE_REVIEW_ERROR:
            lines.append("边界与建议: 保留上方诊断 URL 供人工排查；绝不自动重发 `@claude review` 或切换 label 重试远端评审（避免重复计费）。")
        if reason == PauseReason.CONVERTED_TO_DRAFT:
            lines.append("边界与建议: ready→draft 仅停止本地等待与后续修复推送，未向远端发送 stop；恢复需显式 `resume` 或就绪确认。")
        if reason == PauseReason.NETWORK_ERROR:
            lines.append("边界与建议: 只读请求重试已计入当前 540 秒单段预算；暂停期间不再自旋重试、不做任何远端写操作，需显式恢复后重新核对。")
        lines.extend([
            "暂停期间停止一切后台等待/修复/推送；按 GLOSSARY「暂停」定义，只有显式 `resume` 并通过上下文校验后才能恢复。",
            f"只读状态查看: {self.status_command(loop)}",
            "[AI 评审收敛 vs PR 可合并概况（普通 CI 失败与人工未解决线程仅列出、不自动修复）]",
            *(f"  {line}" for line in overview),
            "  说明: 普通 CI 失败与人工未解决线程仅列出、不进入自动修复；不补 label、不重发 always、不逆转人工停止。",
        ])
        return lines

    def rewait_command(self, loop: ReviewLoop, wait_generation: int) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} {WAIT_SUBCOMMAND} {loop.pr_number} "
            f"--root {loop.worktree} --session-id {loop.session_id} --wait-generation {wait_generation}"
        )

    def rewait_wake_lines(self, loop: ReviewLoop, wait_generation: int) -> list[str]:
        return [
            "=== Sagittarius 评审循环单段等待自然到期续等通知（exit 2，不消耗评审轮次）===",
            f"PR: #{loop.pr_number} {loop.pr_url}（repo={loop.repo}）；当前 head SHA: {loop.head_sha}",
            f"单段 {int(self.segment_budget_seconds)} 秒窗口自然到期，当前 head 累计 30 分钟预算尚未耗尽且仍需继续等待。",
            f"当前 wait_generation={wait_generation}（租约已交接释放，代次围栏保护，单飞只有一个有效等待者）。",
            "请原样执行以下精确插件 CLI 续等命令进入下一段 ≤9 分钟（540 秒）等待（不要自行发明轮询或修改代次参数）:",
            f"  {self.rewait_command(loop, wait_generation)}",
            "若届时会话已关闭、循环已暂停/被接管或该 wait_generation 已过期，续等命令将立即 exit 0 no-op 静默退出。",
        ]


@dataclass(frozen=True)
class PublishQuery:
    """Input for the controlled verify -> stage -> commit -> push -> watch sub-step."""

    start: Path
    selector: str | None = None
    session_id: str = ""
    files: tuple[str, ...] = ()
    message: str = ""
    enter_wait: bool = True


@dataclass(frozen=True)
class PublishGateFacts:
    loop: ReviewLoop
    pr: ReviewPr
    root: Path
    session_id: str
    current_branch: str | None
    local_head: str | None
    branch_facts: BranchMappingFacts
    staged_files: tuple[str, ...]
    raw_files: tuple[str, ...]
    files_in_repo: bool
    ledger: ReviewLedger | None
    snapshot_now: ReviewStandardSnapshot | None
    human_signals: HumanSignalAssessment


@dataclass(frozen=True)
class PublishDecision:
    proceed: bool = False
    pause_reason: PauseReason | None = None
    close_terminal: bool = False
    mark_converged: bool = False
    files: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


PR_STDOUT_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*/?(?=$|[\s\"'<>)])"
)
SHELL_GH_FUNCTION_RE = re.compile(r"(?:^|[\s;|&()])gh\s*\(\s*\)")
SHELL_FUNCTION_KEYWORD_RE = re.compile(r"(?:^|[\s;|&()])function\s+gh(?:\s*\(\s*\)|\s)")
SHELL_ALIAS_RE = re.compile(r"(?:^|[\s;|&()])alias\s+gh\s*=")
PR_CREATE_VALUE_FLAGS = frozenset({
    "-b", "--body", "-t", "--title", "-F", "--body-file",
    "-B", "--base", "-H", "--head", "-R", "--repo",
    "-r", "--reviewer", "-l", "--label", "-a", "--assignee",
    "-m", "--milestone", "-p", "--project", "-T", "--template",
})


@dataclass(frozen=True)
class ShellSimpleCommand:
    """Pure simple-command fact extracted by the outer shell parser."""

    argv: tuple[str, ...]
    cwd: str


@dataclass(frozen=True)
class PrCreateMatch:
    """Verified structural match of a direct `gh pr create` simple command."""

    cwd: str
    repo_option: str | None = None
    base_option: str | None = None
    head_option: str | None = None


@dataclass(frozen=True)
class CrossCheckVerdict:
    """Domain verdict for cross-checking a candidate PR against origin/worktree."""

    allowed: bool
    notice: str = ""


class AutoDetectPolicy:
    """Domain rules for Bash `gh pr create` auto-detection, cross-checks, and slot notices."""

    def __init__(
        self,
        attach_rules: AttachStopPolicy | None = None,
        wait_policy: ReviewWaitPolicy | None = None,
    ) -> None:
        self.attach_rules = attach_rules or AttachStopPolicy()
        self.wait_policy = wait_policy or ReviewWaitPolicy()

    def bash_succeeded(self, tool_response: object) -> bool:
        if not isinstance(tool_response, Mapping):
            return False
        for flag in ("interrupted", "is_error", "isError"):
            if tool_response.get(flag) is True:
                return False
        for key in ("exitCode", "exit_code", "returncode", "code"):
            if key in tool_response and tool_response[key] is not None:
                raw = tool_response[key]
                if isinstance(raw, bool):
                    return False
                if isinstance(raw, int):
                    return raw == 0
                if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
                    return int(raw.strip()) == 0
                return False
        return True

    def extract_unique_pr_url(self, stdout: str) -> str | None:
        if not stdout:
            return None
        found: set[str] = set()
        for match in PR_STDOUT_URL_RE.finditer(stdout):
            found.add(match.group(0).rstrip("/"))
        if len(found) != 1:
            return None
        return next(iter(found))

    def pr_url_parts(self, url: str) -> tuple[str, int] | None:
        match = PR_URL_RE.match((url or "").rstrip("/"))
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
        if not REPO_SLUG_RE.match(clean):
            return None
        return clean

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
            SHELL_GH_FUNCTION_RE.search(plain)
            or SHELL_FUNCTION_KEYWORD_RE.search(plain)
            or SHELL_ALIAS_RE.search(plain)
        )

    def parse_pr_create_invocation(self, commands: Sequence[ShellSimpleCommand]) -> PrCreateMatch | None:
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
                cwd=command.cwd,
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

    def _pr_create_base_head(self, args: tuple[str, ...], repo: str | None) -> tuple[str | None, str | None, str | None]:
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
            if arg in PR_CREATE_VALUE_FLAGS:
                i += 2
            else:
                i += 1
        return repo, base, head

    def cross_check(
        self,
        pr: ReviewPr,
        target_repo: str,
        origin_repo: str,
        pr_url: str,
        facts: BranchMappingFacts,
        base_arg: str | None = None,
    ) -> CrossCheckVerdict:
        if self.attach_rules.is_init_pr(pr):
            return CrossCheckVerdict(allowed=False, notice="")
        head_repo = (pr.head_repo or "").strip()
        if (
            pr.is_cross_repository
            or not head_repo
            or head_repo.lower() != target_repo.lower()
            or head_repo.lower() != origin_repo.lower()
        ):
            return CrossCheckVerdict(
                allowed=False,
                notice=(
                    f"Sagittarius 自动评审不接管 fork 或跨仓库 PR：PR #{pr.number} head 仓库为 {head_repo or '未知'}"
                    f"（isCrossRepository={pr.is_cross_repository}），当前 origin 仓库为 {origin_repo}。"
                    "首版仅支持同仓库非 fork PR，本次未登记订阅、未发评论或 label。"
                ),
            )
        url_match = PR_URL_RE.match(pr_url.rstrip("/"))
        view_url_match = PR_URL_RE.match((pr.url or "").rstrip("/"))
        if (
            not url_match
            or not view_url_match
            or pr.number != int(url_match.group(3))
            or pr.number != int(view_url_match.group(3))
            or url_match.group(1).lower() != view_url_match.group(1).lower()
            or url_match.group(2).lower() != view_url_match.group(2).lower()
            or f"{url_match.group(1)}/{url_match.group(2)}".lower() != target_repo.lower()
        ):
            return CrossCheckVerdict(allowed=False)
        if not pr.is_open:
            return CrossCheckVerdict(allowed=False)
        if not pr.head_sha or not pr.base_branch:
            return CrossCheckVerdict(allowed=False)
        if base_arg is not None and pr.base_branch != base_arg:
            return CrossCheckVerdict(allowed=False)
        mapping_error = self.attach_rules.branch_mapping_rejection(pr, facts)
        if mapping_error:
            return CrossCheckVerdict(
                allowed=False,
                notice=(
                    f"Sagittarius 未自动登记 PR #{pr.number}：分支/worktree 映射未通过交叉核对（{mapping_error}）。"
                    f"如需人工确认后纳入当前会话评审，请显式执行 review attach {pr_url}。"
                ),
            )
        if facts.local_head and facts.local_head != pr.head_sha and not pr.is_draft:
            return CrossCheckVerdict(
                allowed=False,
                notice=(
                    f"Sagittarius 未自动登记 PR #{pr.number}：本地 HEAD {facts.local_head} 与远端 headRefOid {pr.head_sha} 不一致"
                    f"（unknown-head）。确认上下文后可显式执行 review attach {pr_url}。"
                ),
            )
        return CrossCheckVerdict(allowed=True)

    def slot_occupied_notice(self, owner: ReviewLoop, candidate_url: str) -> str:
        return (
            f"Sagittarius 当前会话已拥有评审循环：PR #{owner.pr_number}（{owner.pr_url}，本地状态 {owner.status.value}）。"
            f"检测到新的 PR {candidate_url}，未抢占当前循环、未修改工作区归属、未改动远端订阅。"
            f"如需切换到新 PR，请显式执行 review attach {candidate_url}（或 review attach 后由原会话接管）。"
        )

    def secret_disabled_notice(self, repo: str) -> str:
        return (
            f"Sagittarius AI review 在仓库 {repo} 存在「缺 ANTHROPIC_API_KEY secret 禁用」标记，"
            "本次未登记循环、未发送 @claude review 评论、未改 label、未启动后台等待。"
            "请由仓库管理员在 GitHub 配置 ANTHROPIC_API_KEY 后重跑 init（/sagittarius:init）清除禁用标记。"
        )


@dataclass(frozen=True)
class AutoRegisterQuery:
    """Input facts for auto-detect registration from one Bash `gh pr create` hook."""

    session_id: str
    start: Path
    pr_url: str
    agent_id: str = ""
    tool_use_id: str = ""
    option_repo: str | None = None
    base_arg: str | None = None
    fallback_start: Path | None = None


@dataclass(frozen=True)
class AutoRegisterReport:
    """External-observable outcome mapped to the strict 0/2 hook exit protocol."""

    exit_code: int = 0
    notice: str = ""
    stderr_lines: tuple[str, ...] = ()
    loop_status: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    head_sha: str = ""
    worktree: str = ""
    session_id: str = ""
    registered: bool = False
    start_wait: bool = False


@dataclass(frozen=True)
class ResumeQuery:
    start: Path
    selector: str | None = None
    session_id: str = ""


@dataclass(frozen=True)
class ResumeGateFacts:
    loop: ReviewLoop | None
    pr: ReviewPr | None
    root: Path
    session_id: str
    origin_repo: str | None
    current_branch: str | None
    local_head: str | None
    branch_facts: BranchMappingFacts
    dirty_entries: tuple[str, ...]
    ledger: ReviewLedger | None
    human_signals: HumanSignalAssessment
    snapshot_now: ReviewStandardSnapshot | None
    auth_error: str = ""
    viewer_role: str = ""
    permission_error: str = ""
    secret_disabled: bool = False
    pr_error: str = ""
    comments_error: str = ""
    threads_error: str = ""
    snapshot_error: str = ""
    slot_owner_key: str = ""


@dataclass(frozen=True)
class ResumeGateDecision:
    allowed: bool
    escalated_reset: bool = False
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PublishReport:
    exit_code: int
    repo: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    head_sha: str = ""
    previous_head: str = ""
    commit_sha: str = ""
    refspec: str = ""
    loop_status: str = ""
    pause_reason: PauseReason | None = None
    worktree: str = ""
    session_id: str = ""
    published: bool = False
    already_completed: bool = False
    empty_change: bool = False
    files: tuple[str, ...] = ()
    verification_passed: bool = False
    plan: VerificationPlan = field(default_factory=VerificationPlan)
    records: tuple[CommandExecutionRecord, ...] = ()
    wait_report: WaitReport | None = None
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def format_lines(self) -> list[str]:
        lines = [f"review publish 结果（退出码 {self.exit_code}）"]
        if self.pr_number is not None:
            lines.append(f"  目标 PR: #{self.pr_number} {self.pr_url}（repo={self.repo}）")
        lines.extend([
            f"  worktree: {self.worktree or '未知'}；根 session_id: {self.session_id or '未指定'}",
            f"  本轮预期旧 head: {self.previous_head or '未知'}；循环当前跟踪 head: {self.head_sha or '未知'}",
            f"  本地循环状态: {self.loop_status or '未绑定'}",
        ])
        if self.pause_reason is not None:
            lines.append(f"  pause_reason: {self.pause_reason.value}（{self.pause_reason.label_zh()}）")
        outcome = "已提交并推送"
        if self.already_completed:
            outcome = "幂等已完成结果（未重复提交或推送）"
        elif self.empty_change:
            outcome = "显式文件无相对 HEAD 改动（未制造空提交/空推送）"
        elif not self.published:
            outcome = "未提交/未推送"
        lines.append(f"  提交推送结论: {outcome}")
        if self.commit_sha:
            lines.append(f"  commit SHA: {self.commit_sha}")
        if self.refspec:
            lines.append(f"  显式 refspec: git push origin {self.refspec}")
        if self.files:
            lines.append("  显式修复文件: " + ", ".join(self.files))
        lines.append(f"  原生验证结论: {'全部通过' if self.verification_passed else '未通过/未执行'}")
        for rec in self.records:
            timeout_tag = "（超时终止）" if rec.timed_out else ""
            lines.append(f"  - 验证命令: {rec.command.display()} -> 退出码={rec.returncode}{timeout_tag} [来源 {rec.command.source}]")
            if rec.tail_summary:
                for line in rec.tail_summary.splitlines()[:8]:
                    lines.append(f"      {line}")
        if self.wait_report is not None:
            lines.append(
                f"[共享有界等待用例衔接（review wait 同一用例）] 返回码={self.wait_report.exit_code}（已回 watching 并立即进入共享有界等待）"
            )
            err = self.wait_report.format_stderr()
            if err:
                lines.append("  等待段唤醒/续等指令:")
                lines.extend(f"    {line}" for line in err.splitlines())
            elif self.wait_report.format_stdout():
                lines.extend(f"  {line}" for line in self.wait_report.format_stdout().splitlines())
        if self.failures:
            lines.append("  失败/暂停原因:")
            lines.extend(f"    - {item}" for item in self.failures)
        lines.extend(f"  说明: {note}" for note in self.notes)
        lines.append(
            "  边界声明: 代码修改始终由当前会话模型用 Edit/Write 完成（插件绝不启动 LLM/agent/后台模型进程）；"
            "publish 绝不 stash/clean/rebase/merge base/force/delete，不 resolve/dismiss，"
            "不写 settings.json/REVIEW.md，不建 scripts/ 或临时任务脚本。"
        )
        return lines


class ReviewPublishPolicy:
    """Pure domain rules for the controlled #22 commit-and-push sub-step."""

    FORBIDDEN_PATHS = ("REVIEW.md", "settings.json", ".claude/settings.json")
    PROTECTED_TARGETS = ("main", "develop", "master")
    REFSPEC_FORBIDDEN_CHARS = ("~", "^", ":", "?", "*", "[", "\\", " ", "\t", "\n", "..", "@{")

    def __init__(self, fix_rules: ReviewFixPolicy | None = None) -> None:
        self.fix_rules = fix_rules or ReviewFixPolicy()

    def refspec(self, head_branch: str) -> str:
        """Build explicit `HEAD:refs/heads/<PR remote head branch>` mapping string (never worktree-* remote)."""
        branch = (head_branch or "").strip()
        if (
            not branch
            or branch != head_branch
            or branch.startswith(("-", ":", "+", "worktree-", "worktree/"))
            or branch in self.PROTECTED_TARGETS
            or branch.endswith(("/", ".lock"))
            or "/." in branch
            or any(ch in branch for ch in self.REFSPEC_FORBIDDEN_CHARS)
        ):
            raise ReviewError(f"PR 远端 head 分支 {head_branch!r} 不可作为显式 refspec 推送目标（拒绝 worktree-*/保护分支/非法 ref）")
        return f"HEAD:refs/heads/{branch}"

    def normalize_files(self, raw: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        tokens: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                tokens.append("")
                continue
            for part in item.split(","):
                cleaned = part.strip()
                if cleaned:
                    tokens.append(cleaned)
        errors: list[str] = []
        normalized: list[str] = []
        if not tokens:
            return (), ("显式修复文件列表非空校验失败：--files 至少给出一个仓库内相对路径",)
        for token in tokens:
            posix = PurePosixPath(token)
            problem = self._file_token_problem(token, posix)
            if problem:
                errors.append(problem)
                continue
            norm = posix.as_posix()
            if norm not in normalized:
                normalized.append(norm)
        if errors:
            return tuple(normalized), tuple(errors)
        return tuple(normalized), ()

    def _file_token_problem(self, token: str, posix: PurePosixPath) -> str:
        parts = posix.parts
        if (
            not token
            or token.startswith(("-", "/", "~"))
            or "\\" in token
            or ".." in parts
            or ".git" in parts
            or len(token) >= 2 and token[1] == ":"
        ):
            return f"非法修复文件路径（须为仓库内相对路径、非选项且不越出仓库/不触 .git）: {token!r}"
        norm = posix.as_posix()
        if norm in ("", ".") or norm in self.FORBIDDEN_PATHS or norm.endswith("/.claude/settings.json"):
            return f"禁止路径（绝不改 REVIEW.md/settings.json 等）: {token!r}"
        if norm.lower().endswith(VerificationPolicy.VISUAL_SUFFIXES):
            return f"视觉/设计产物路径不属于「修复」范围，拒绝提交: {token!r}"
        return ""

    def evaluate_publish(self, facts: PublishGateFacts) -> PublishDecision:
        loop = facts.loop
        pr = facts.pr
        if facts.session_id and loop.session_id != facts.session_id:
            return PublishDecision(
                failures=(
                    f"循环归属根 session_id={loop.session_id} 与本次请求的 session_id={facts.session_id} 不一致；不改动他人会话循环",
                )
            )
        if loop.is_terminal:
            return PublishDecision(failures=(f"循环已处于终态 {loop.status.value}，不执行提交推送",))
        if loop.status == LoopStatus.PAUSED:
            reason = loop.pause_reason.value if loop.pause_reason else "未记录"
            return PublishDecision(
                failures=(
                    f"循环处于暂停 paused（pause_reason={reason}）：暂停只有显式 resume 并校验通过才能离开，"
                    "publish 绝不隐式恢复，零提交零推送",
                )
            )
        if loop.status not in (LoopStatus.WATCHING, LoopStatus.FIXING):
            return PublishDecision(
                failures=(f"循环当前状态为 {loop.status.value}（须为 watching 或 fixing），不执行提交推送",)
            )

        root_resolved = facts.root.resolve()
        if Path(loop.worktree).resolve() != root_resolved or (
            loop.repo_root and Path(loop.repo_root).resolve() != root_resolved
        ):
            return PublishDecision(
                pause_reason=PauseReason.WORKSPACE_MISMATCH,
                failures=(
                    f"仓库根/worktree 路径与循环记录不一致（workspace-mismatch）：记录={loop.worktree} 实际={root_resolved}",
                ),
            )

        branch = facts.current_branch
        recorded = {b for b in (loop.local_branch, loop.head_branch) if b}
        mapping_err = self.fix_rules.attach_rules.branch_mapping_rejection(pr, facts.branch_facts)
        if not branch or branch not in recorded or mapping_err is not None:
            detail = "当前处于 detached HEAD" if not branch else (mapping_err or f"当前分支 {branch} 非记录分支 {sorted(recorded)}")
            return PublishDecision(
                pause_reason=PauseReason.BRANCH_MISMATCH,
                failures=(f"当前分支与 PR head/worktree 映射不符（branch-mismatch）：{detail}",),
            )
        if not pr.head_branch or pr.head_branch != loop.head_branch:
            return PublishDecision(
                pause_reason=PauseReason.BRANCH_MISMATCH,
                failures=(
                    f"PR 远端 head 分支 {pr.head_branch!r} 与循环记录的原始 head 分支 {loop.head_branch!r} 不一致（branch-mismatch），拒绝推送",
                ),
            )

        local_head = facts.local_head or ""
        if not local_head or local_head != loop.head_sha or pr.head_sha != loop.head_sha:
            return PublishDecision(
                pause_reason=PauseReason.UNKNOWN_HEAD,
                failures=(
                    f"head 偏离本轮预期（unknown-head）：本地 HEAD={local_head or '未知'}、远端 headRefOid={pr.head_sha or '未知'}、"
                    f"循环预期 head_sha={loop.head_sha}；绝不强推或覆盖他人提交",
                ),
            )

        if not pr.is_open:
            return PublishDecision(
                close_terminal=True,
                failures=(f"PR 状态非 OPEN（state={pr.state}），转入终态，不提交不推送",),
            )
        if pr.is_draft:
            return PublishDecision(
                pause_reason=PauseReason.CONVERTED_TO_DRAFT,
                failures=("PR 已转为 draft（converted-to-draft），停止本地提交推送",),
            )

        mergeable = (pr.mergeable or "").upper()
        merge_state = (pr.merge_state_status or "").upper()
        if mergeable == "CONFLICTING" or merge_state == "DIRTY":
            return PublishDecision(
                pause_reason=PauseReason.MERGE_CONFLICT,
                failures=(f"远端报告 PR 与 base 合并冲突（merge-conflict：{pr.mergeable}/{pr.merge_state_status}），绝不自动 merge base 或 rebase",),
            )
        if merge_state == "BEHIND":
            return PublishDecision(
                pause_reason=PauseReason.NEEDS_REBASE,
                failures=("远端要求先同步/rebase（needs-rebase：BEHIND），绝不自动 rebase 或改写历史",),
            )

        if facts.human_signals.has_blocking:
            preview = "; ".join(f"{i.author}: {i.summary}" for i in facts.human_signals.blocking[:3])
            return PublishDecision(
                pause_reason=PauseReason.HUMAN_REVIEW,
                failures=(f"检测到阻塞性人工评审意见（human-review），绝不自动照改或 resolve/dismiss：{preview}",),
            )

        ledger = facts.ledger
        if ledger is None:
            return PublishDecision(failures=("无有效 Review Ledger，Ledger 对应预期 head 门禁不过，零提交零推送",))
        assessment = self.fix_rules.review_policy.assess_ledger(ledger, pr.head_sha, loop.head_sha)
        if assessment.freshness != LedgerFreshness.CURRENT:
            return PublishDecision(
                failures=(f"Ledger 为过期评审（last_reviewed_head_sha={ledger.last_reviewed_head_sha} != 预期 {loop.head_sha}），过期评审不驱动提交推送",)
            )
        if assessment.converged:
            return PublishDecision(
                mark_converged=True,
                failures=("当前 head Ledger 已 converged，转收敛终态，不提交不推送",),
            )
        if ledger.status == LedgerStatus.ESCALATED or assessment.escalated or ledger.round >= self.fix_rules.max_rounds:
            return PublishDecision(
                pause_reason=PauseReason.ESCALATED,
                failures=(
                    f"Ledger 已 escalated 或 round={ledger.round} 达上限 {self.fix_rules.max_rounds}：绝不发起第 4 轮自动修复推送",
                ),
            )
        if ledger.status == LedgerStatus.UNSUBSCRIBED:
            return PublishDecision(
                pause_reason=PauseReason.EXTERNAL_UNSUBSCRIBE,
                failures=("Review Ledger status=unsubscribed（外部取消订阅），不自动逆转，零提交零推送",),
            )
        classification = ledger.classify(max_nits=self.fix_rules.review_policy.max_nits)
        if classification.ambiguous_important:
            return PublishDecision(
                pause_reason=PauseReason.IMPORTANT_AMBIGUOUS,
                failures=("存在含义歧义或冲突的开放 Important，需人工显式确认/resume，不盲目提交推送",),
            )

        stored = loop.standard_snapshot
        drift = ("<snapshot-baseline-missing>",) if (facts.snapshot_now is None or stored is None) else facts.snapshot_now.diff(stored)
        if drift:
            return PublishDecision(
                pause_reason=PauseReason.REVIEW_STANDARD_CHANGED,
                failures=(f"评审标准快照变化（review-standard-changed）：{'、'.join(drift)}，须显式 resume 后按新标准继续",),
            )

        files, file_errors = self.normalize_files(facts.raw_files)
        if file_errors or not files:
            return PublishDecision(
                pause_reason=PauseReason.INVALID_FIX_FILES,
                failures=tuple(file_errors) or ("显式修复文件列表为空",),
            )
        if not facts.files_in_repo:
            return PublishDecision(
                pause_reason=PauseReason.INVALID_FIX_FILES,
                failures=("一个或多个显式修复文件不存在于绑定 worktree 内（或越出路径/非受控跟踪文件），paused(invalid-fix-files)",),
            )

        extra_staged = tuple(sorted(set(facts.staged_files) - set(files)))
        if extra_staged:
            return PublishDecision(
                pause_reason=PauseReason.DIRTY_WORKTREE,
                failures=(
                    f"列表外非预期已暂存内容混入风险（dirty-worktree）：已暂存但不在 --files 中的路径 {', '.join(extra_staged)}；"
                    "暂停报告且不执行 git reset/unstage/clean 清理现场，零提交零推送",
                ),
            )

        return PublishDecision(
            proceed=True,
            files=files,
            notes=("提交前门禁全部通过；接下来先运行原生验证，验证通过后才显式 git add 指定文件",),
        )


@dataclass(frozen=True)
class ResumeReport:
    exit_code: int
    repo: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    head_sha: str = ""
    loop_status: str = ""
    pause_reason: PauseReason | None = None
    worktree: str = ""
    session_id: str = ""
    pre_write_rejected: bool = False
    resumed: bool = False
    previous_head_sha: str = ""
    previous_pause_reason: PauseReason | None = None
    escalated_reset: bool = False
    always_sent: bool = False
    review_comment_sent: bool = False
    label_present: bool = False
    label_fallback_used: bool = False
    ledger_round: int | None = None
    ledger_status: str = ""
    wait_command: str = ""
    status_command: str = ""
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def format_lines(self) -> list[str]:
        lines = [f"review resume 结果（退出码 {self.exit_code}）"]
        if self.pr_number is not None:
            lines.append(f"  目标 PR: #{self.pr_number} {self.pr_url}（repo={self.repo}）")
        lines.append(f"  worktree: {self.worktree or '未知'}；根 session_id: {self.session_id or '未指定'}")
        lines.append(
            f"  本地循环状态: {self.loop_status or '未绑定'}；"
            f"pause_reason: {self.pause_reason.value if self.pause_reason else '无'}"
        )
        if self.head_sha:
            lines.append(f"  跟踪 head_sha: {self.head_sha}")
        if self.previous_head_sha and self.previous_head_sha != self.head_sha:
            lines.append(f"  head 对齐: {self.previous_head_sha} -> {self.head_sha}（已重置该 head 累计 30 分钟等待计时与 Ledger 游标）")
        if self.resumed:
            if self.escalated_reset:
                lines.append(
                    "  恢复模式: escalated 显式知情预算重置（先恢复 label，再发一次精确单行 @claude review；远端 round 由 Action 重置从 1 重计）"
                )
            else:
                lines.append("  恢复模式: 普通恢复（绝不重置远端轮次 round 计数，延续既有预算）")
            label_txt = "已在 PR 上（无需补 label）" if self.label_present else "未确认存在"
            lines.append(
                f"  评审订阅 label: {label_txt}；本次发送 always 评论={self.always_sent}、兜底补 label={self.label_fallback_used}、"
                f"发送精确 @claude review={self.review_comment_sent}（@claude review 精确单行={REVIEW_COMMAND!r}）"
            )
            if self.ledger_status or self.ledger_round is not None:
                lines.append(
                    f"  当前只读观察远端 Ledger: status={self.ledger_status or '无'} round={self.ledger_round if self.ledger_round is not None else '无'}"
                )
        if self.resumed and self.wait_command:
            lines.append(f"  公共有界等待入口（衔接共享 review wait 子命令）: {self.wait_command}")
            lines.append(f"  只读状态查看: {self.status_command}")
        if self.pre_write_rejected:
            lines.append("  恢复前校验未通过：保持原 paused 字段逐字不变，零远端评论/label 写，零本地循环状态写入。")
        if self.failures:
            lines.append(f"  未通过项（共 {len(self.failures)} 项）:")
            lines.extend(f"    - {item}" for item in self.failures)
        lines.extend(f"  提示: {note}" for note in self.notes)
        lines.append("  边界声明: resume 不 rebase/merge/force push，不 resolve/dismiss 线程，不改 settings.json，不读取 secret 值。")
        return lines


class ResumePolicy:
    """Domain rules for explicit `review resume` pre-write validation and Ledger alignment."""

    def __init__(
        self,
        subscription_label: str = SUBSCRIPTION_LABEL,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        review_policy: ReviewPolicy | None = None,
        attach_rules: AttachStopPolicy | None = None,
        fix_rules: ReviewFixPolicy | None = None,
        human_rules: HumanReviewPolicy | None = None,
        codec: LedgerCodec | None = None,
    ) -> None:
        self.subscription_label = subscription_label
        self.max_rounds = max_rounds
        self.review_policy = review_policy or ReviewPolicy(
            subscription_label=subscription_label, max_rounds=max_rounds
        )
        self.attach_rules = attach_rules or AttachStopPolicy(
            subscription_label=subscription_label, review_policy=self.review_policy
        )
        self.human_rules = human_rules or HumanReviewPolicy()
        self.fix_rules = fix_rules or ReviewFixPolicy(
            review_policy=self.review_policy,
            attach_rules=self.attach_rules,
            human_rules=self.human_rules,
            max_rounds=max_rounds,
        )
        self.codec = codec or LedgerCodec()

    def plan_review_trigger(
        self, initial_pause_reason: PauseReason | None, ledger: ReviewLedger | None, head_sha: str
    ) -> tuple[bool, bool]:
        """Return (escalated_budget_reset, send_exact_review) decision from domain rules."""

        escalated = (
            initial_pause_reason == PauseReason.ESCALATED
            or (ledger is not None and ledger.status == LedgerStatus.ESCALATED)
        )
        if escalated:
            return True, True
        return False, self.non_escalated_needs_review(ledger, head_sha)

    def non_escalated_needs_review(self, ledger: ReviewLedger | None, head_sha: str) -> bool:
        if ledger is None:
            return True
        if ledger.status in (LedgerStatus.UNSUBSCRIBED, LedgerStatus.CONVERGED):
            return True
        return ledger.last_reviewed_head_sha != head_sha

    def stop_comment_ids(
        self, comments: Sequence[IssueComment], identity: ReviewIdentity
    ) -> tuple[int, ...]:
        ids: list[int] = []
        for c in comments:
            if identity.accepts(c.author):
                continue
            lines = c.body.splitlines()
            if lines and lines[0].strip() == STOP_COMMAND:
                ids.append(c.id)
        return tuple(ids)

    def wait_command(self, loop: ReviewLoop) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} {WAIT_SUBCOMMAND} {loop.pr_number} "
            f"--root {loop.worktree} --session-id {loop.session_id}"
        )

    def status_command(self, loop: ReviewLoop) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} {STATUS_SUBCOMMAND} {loop.pr_number} "
            f"--root {loop.worktree} --session-id {loop.session_id}"
        )

    def is_escalated_reset(self, loop: ReviewLoop, ledger: ReviewLedger | None) -> bool:
        return loop.pause_reason == PauseReason.ESCALATED or (
            ledger is not None and ledger.status == LedgerStatus.ESCALATED
        )

    def evaluate_gate(self, facts: ResumeGateFacts) -> ResumeGateDecision:
        loop = facts.loop
        if loop is None:
            return ResumeGateDecision(
                allowed=False,
                failures=("未找到当前 session 可恢复的本地评审循环记录（请先 review attach）",),
            )
        pr = facts.pr
        failures: list[str] = []
        notes: list[str] = []
        escalated = self.is_escalated_reset(loop, facts.ledger)

        if facts.auth_error:
            failures.append(f"gh 认证不可用（评论/label 写权限前置未通过）: {facts.auth_error}")
            notes.append("请先运行 `gh auth login` 完成 gh 认证后重试 resume。")
        else:
            if facts.permission_error:
                failures.append(f"评论/label 仓库权限查询失败: {facts.permission_error}")
            elif not self.attach_rules.author_has_command_permission(facts.viewer_role):
                failures.append(
                    f"评论/label 写权限不足（当前角色={facts.viewer_role or '未知'}）："
                    "评论命令与 label 操作需要仓库 write/maintain/admin 权限"
                )

        if facts.secret_disabled:
            failures.append(
                "仓库存在「缺 ANTHROPIC_API_KEY secret 禁用」标记（secret-missing），AI review 禁用中，resume 不绕过禁用"
            )
            notes.append(
                "请先由仓库管理员在 GitHub Settings -> Secrets and variables -> Actions 自行配置 ANTHROPIC_API_KEY"
                "（切勿在对话粘贴 key），随后重跑 `init` 清除禁用标记，再显式执行 `review resume`。"
            )

        if facts.session_id and loop.session_id != facts.session_id:
            failures.append(
                f"循环归属根 session_id={loop.session_id} 与请求 session_id={facts.session_id} 不一致；不恢复他人会话循环"
            )
        if not loop.can_resume:
            failures.append(f"循环当前状态为 {loop.status.value}（非暂停/可重对齐状态），resume 拒绝进入")
        if facts.slot_owner_key and facts.slot_owner_key != loop.loop_key:
            failures.append(
                f"当前 session 槽位已绑定其他活跃循环（{facts.slot_owner_key}）；请先 attach 切换或停止另一循环后再 resume"
            )

        root_resolved = facts.root.resolve()
        wt_ok = Path(loop.worktree).resolve() == root_resolved
        repo_root_ok = (not loop.repo_root) or Path(loop.repo_root).resolve() == root_resolved
        if not (wt_ok and repo_root_ok):
            failures.append(
                f"仓库根/worktree 路径与循环记录不一致（workspace-mismatch）：记录 worktree={loop.worktree} "
                f"repo_root={loop.repo_root}，实际 git top_level={root_resolved}"
            )

        if facts.dirty_entries:
            preview = "; ".join(facts.dirty_entries[:5])
            failures.append(
                f"工作区不完全干净（dirty-worktree，共 {len(facts.dirty_entries)} 项，含 staged/unstaged/未跟踪文件）：{preview}；"
                "绝不运行 git stash / checkout -- . / reset --hard，请先人工处理干净"
            )

        if pr is None:
            failures.append(f"目标 PR 远端详情读取失败，无法完成恢复前校验: {facts.pr_error or '未知错误'}")
            return ResumeGateDecision(
                allowed=False, escalated_reset=escalated, failures=tuple(failures), notes=tuple(notes)
            )

        if facts.origin_repo and loop.repo.lower() != facts.origin_repo.lower():
            failures.append(f"本地 origin 仓库 {facts.origin_repo} 与循环绑定仓库 {loop.repo} 不一致")
        if pr.repo != loop.repo:
            failures.append(f"读取到的 PR 仓库 {pr.repo} 与循环绑定仓库 {loop.repo} 不一致")

        branch = facts.current_branch
        mapping_err = self.attach_rules.branch_mapping_rejection(pr, facts.branch_facts)
        recorded_branches = {b for b in (loop.local_branch, loop.head_branch) if b}
        if not branch or branch not in recorded_branches or mapping_err is not None:
            detail = "当前处于 detached HEAD（无本地分支）" if not branch else (
                mapping_err or f"当前分支 {branch} 不属于循环记录分支 {sorted(recorded_branches)}"
            )
            failures.append(f"当前分支与 PR head 映射不符（branch-mismatch）：{detail}")
        if pr.head_branch != loop.head_branch:
            failures.append(
                f"远端 PR head 分支 {pr.head_branch} 与循环记录 head 分支 {loop.head_branch} 不一致（branch-mismatch）"
            )

        local_head = facts.local_head or ""
        if not local_head or local_head != pr.head_sha:
            failures.append(
                f"本地 HEAD 与远端 PR headRefOid 不一致（local={local_head or '未知'} remote={pr.head_sha or '未知'}）："
                "仅当本地 HEAD == 远端 headRefOid（本地已包含远端提交）才允许对齐；若本地落后远端请先 fetch/同步后再 resume，"
                "若有未推送本地提交请先推送（本工具绝不 fetch 覆盖、rebase 或强推）"
            )

        if not pr.is_open:
            failures.append(
                f"PR 当前非 OPEN（state={pr.state}），处于未恢复关闭态；PR 必须重新 OPEN（reopened）后才允许 resume"
            )
        if pr.is_draft:
            failures.append(
                "PR 仍为 draft（isDraft=true，对应 converted-to-draft 未重新 ready）：请先在 GitHub 转为 Ready for review 后再 resume"
            )

        _, merge_failures = self.fix_rules.merge_gate(pr)
        failures.extend(merge_failures)

        if facts.threads_error:
            failures.append(f"review threads 只读查询失败，无法确认人工意见状态: {facts.threads_error}")
        if facts.comments_error:
            failures.append(f"issue comments 只读查询失败，无法确认 Review Ledger 与人工评论: {facts.comments_error}")
        if facts.human_signals.has_blocking:
            preview_items = "; ".join(
                f"{item.author}: {item.summary}" + (f" ({item.url})" if item.url else "")
                for item in facts.human_signals.blocking[:3]
            )
            failures.append(
                f"存在 {len(facts.human_signals.blocking)} 条未解决人工评审阻塞信号（human-review：CHANGES_REQUESTED/修改要求/反对/歧义）："
                f"{preview_items}；需人工处理且绝不自动照改、绝不 resolve/dismiss"
            )

        if not escalated and facts.ledger is not None:
            cls = facts.ledger.classify(max_nits=self.review_policy.max_nits)
            if (
                facts.ledger.status == LedgerStatus.ACTIVE
                and facts.ledger.round >= self.max_rounds
                and cls.open_important_count > 0
            ):
                failures.append(
                    f"Ledger round={facts.ledger.round} 已达上限 {self.max_rounds} 且仍有 {cls.open_important_count} 个开放 Important，"
                    "但 status=active（非预期超轮次状态），普通恢复拒绝继续；请人工核对远端 Ledger"
                )

        if facts.snapshot_error or facts.snapshot_now is None:
            failures.append(f"评审标准快照只读计算失败，拒绝在未知标准下恢复: {facts.snapshot_error or '未知错误'}")

        return ResumeGateDecision(
            allowed=not failures,
            escalated_reset=escalated,
            failures=tuple(failures),
            notes=tuple(notes),
        )


@dataclass(frozen=True)
class SessionEndQuery:
    session_id: str
    reason: str = ""


@dataclass(frozen=True)
class SessionEndReport:
    exit_code: int = 0
    session_id: str = ""
    paused_count: int = 0
    pr_numbers: tuple[int, ...] = ()
    notice: str = ""


@dataclass(frozen=True)
class ReconcileQuery:
    start: Path
    session_id: str = ""
    selector: str | None = None
    tool_use_id: str = ""
    explicit: bool = False
    enter_wait: bool = True


@dataclass(frozen=True)
class ReconcileReport:
    exit_code: int = 0
    stderr_lines: tuple[str, ...] = ()
    stdout_lines: tuple[str, ...] = ()
    notice: str = ""
    loop_status: str = ""
    pr_number: int | None = None
    pause_reason: PauseReason | None = None
    action: str = "none"
    failures: tuple[str, ...] = ()


class ReviewLifecyclePolicy:
    """Domain guards for local-only lifecycle reconcile (draft pending checks and session-closed auto-resume)."""

    def __init__(
        self,
        review_policy: ReviewPolicy | None = None,
        attach_rules: AttachStopPolicy | None = None,
        wait_rules: ReviewWaitPolicy | None = None,
        codec: LedgerCodec | None = None,
        min_check_interval_seconds: float = PENDING_CHECK_MIN_INTERVAL_SECONDS,
    ) -> None:
        self.review_policy = review_policy or ReviewPolicy()
        self.attach_rules = attach_rules or AttachStopPolicy(review_policy=self.review_policy)
        self.wait_rules = wait_rules or ReviewWaitPolicy(review_policy=self.review_policy)
        self.codec = codec or LedgerCodec()
        self.min_check_interval_seconds = min_check_interval_seconds

    def is_auto_resumable_candidate(self, loop: ReviewLoop) -> bool:
        return (
            loop.status == LoopStatus.PAUSED
            and loop.pause_reason == PauseReason.SESSION_CLOSED
            and not loop.external_stop_detected
            and not loop.is_terminal
        )

    def is_reconcile_candidate(self, loop: ReviewLoop) -> bool:
        return loop.status == LoopStatus.PENDING or self.is_auto_resumable_candidate(loop)

    def local_path_branch_match(
        self, loop: ReviewLoop, root: Path, current_branch: str | None
    ) -> bool:
        root_resolved = root.expanduser().resolve()
        wt_ok = Path(loop.worktree).expanduser().resolve() == root_resolved
        repo_root_ok = (not loop.repo_root) or Path(loop.repo_root).expanduser().resolve() == root_resolved
        recorded_branches = {b for b in (loop.local_branch, loop.head_branch) if b}
        branch_ok = bool(current_branch) and current_branch in recorded_branches
        return bool(wt_ok and repo_root_ok and branch_ok)

    def local_reconcile_allowed(
        self,
        loop: ReviewLoop,
        root: Path,
        current_branch: str | None,
        now: float,
        tool_use_id: str = "",
        explicit: bool = False,
    ) -> bool:
        if not self.is_reconcile_candidate(loop):
            return False
        if not self.local_path_branch_match(loop, root, current_branch):
            return False
        if loop.status == LoopStatus.PENDING:
            min_interval = 0.0 if explicit else self.min_check_interval_seconds
            return loop.should_lightweight_check(now, min_interval, tool_use_id)
        return self.is_auto_resumable_candidate(loop)

    def session_resume_rejections(
        self,
        loop: ReviewLoop,
        root: Path,
        branch_facts: BranchMappingFacts,
        pr: ReviewPr,
        ledger: ReviewLedger | None,
        label_present: bool,
        remote_stop_present: bool,
        snapshot_now: ReviewStandardSnapshot | None,
        mapping_error: str | None,
        secret_disabled: bool = False,
    ) -> tuple[str, ...]:
        reasons: list[str] = []
        if not self.is_auto_resumable_candidate(loop):
            reasons.append(
                f"循环当前状态 {loop.status.value} / pause_reason={loop.pause_reason.value if loop.pause_reason else '无'} "
                "不属于 session-closed 可自动恢复范围；其他暂停原因或终态绝不自动恢复，须显式 review resume 或 review attach"
            )
        if secret_disabled:
            reasons.append("仓库存在缺 ANTHROPIC_API_KEY secret 禁用标记（secret-missing），拒绝自动恢复")
        if loop.external_stop_detected:
            reasons.append("本地记录外部停止标记（external_stop_detected=True），拒绝自动恢复")
        if not loop.subscription_requested or not label_present:
            reasons.append(
                f"远端订阅未保留（subscription_requested={loop.subscription_requested}，"
                f"{self.review_policy.subscription_label_name} label 存在={label_present}），不自动补订阅，须显式 review resume"
            )
        if ledger is not None and ledger.status in (LedgerStatus.UNSUBSCRIBED, LedgerStatus.ESCALATED):
            reasons.append(f"远端 Review Ledger status={ledger.status.value}，不允许自动恢复旧循环（须显式知情 review resume）")
        if remote_stop_present:
            reasons.append(f"检测到远端未确认的 `{STOP_COMMAND}` 评论，尊重人工停止绝不自动恢复")

        if not self.local_path_branch_match(loop, root, branch_facts.local_branch):
            reasons.append(
                f"本地仓库根/worktree 或当前分支与循环记录不一致（workspace-mismatch / branch-mismatch）："
                f"worktree={loop.worktree} repo_root={loop.repo_root}，当前分支={branch_facts.local_branch or 'detached'}"
            )
        if mapping_error is not None or pr.head_branch != loop.head_branch:
            reasons.append(
                f"PR head 分支映射不符（branch-mismatch）：远端 {pr.head_branch} vs 记录 {loop.head_branch}；"
                f"{mapping_error or ''}".rstrip()
            )
        if not pr.is_open or pr.is_draft:
            reasons.append(
                f"PR 非 ready OPEN 状态（state={pr.state}, isDraft={pr.is_draft}），不自动恢复等待；"
                "closed/merged 终态须 reopened 后显式 resume，draft 须转 ready"
            )
        local_head = branch_facts.local_head or ""
        if not local_head or pr.head_sha != loop.head_sha or local_head != loop.head_sha:
            reasons.append(
                f"headRefOid 未对齐（recorded={loop.head_sha} remote={pr.head_sha or '未知'} local={local_head or '未知'}）："
                "恢复会话后的首次核对要求远端 PR headRefOid、本地 HEAD 与本地记录三者一致，绝不自动对齐新提交后恢复旧游标"
            )
        if loop.standard_snapshot is None or snapshot_now is None:
            reasons.append("评审标准快照缺失或当前标准只读计算失败，拒绝在未知标准下自动恢复")
        elif snapshot_now.diff(loop.standard_snapshot):
            changed = ", ".join(snapshot_now.diff(loop.standard_snapshot))
            reasons.append(
                f"评审标准快照漂移（{changed}）：保持暂停并须显式 review resume 写入新标准快照（不属自动恢复）"
            )
        return tuple(reasons)

    def reconcile_notice(self, loop: ReviewLoop, outcome_text: str) -> str:
        return (
            f"Sagittarius 评审轻量核对（PR #{loop.pr_number}）：{outcome_text}"
        )

    def resume_command(self, loop: ReviewLoop) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} resume {loop.pr_number} "
            f"--root {loop.worktree} --session-id {loop.session_id}"
        )

    def reconcile_command(self, loop: ReviewLoop) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} reconcile {loop.pr_number} "
            f"--root {loop.worktree} --session-id {loop.session_id}"
        )
