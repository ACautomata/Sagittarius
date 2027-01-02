"""Outer human-readable report, wake, and status formatters for the review loop.

Inner `review` reports and policies carry structured domain facts and gate outcomes;
this adapter owns CLI/hook presentation layout, Chinese display labels, shell command
display formatting (`shlex.join`), and output redaction via `SecretRedactor`.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence

from adapters.redaction import SecretRedactor
from review.model import (
    ALWAYS_COMMAND,
    CLI_PLUGIN_COMMAND,
    PENDING_INACTIVITY_NOTICE_SECONDS,
    PENDING_RETENTION_SECONDS,
    REVIEW_COMMAND,
    SEGMENT_BUDGET_SECONDS,
    SESSION_CLOSED_COST_NOTICE,
    STATUS_SUBCOMMAND,
    STOP_COMMAND,
    SUBSCRIPTION_LABEL,
    WAIT_SUBCOMMAND,
    AttachReport,
    CheckItem,
    ContextConsistency,
    Finding,
    LedgerAssessment,
    LedgerFreshness,
    LedgerStatus,
    LocalReadiness,
    LoopStatus,
    MergeOverviewFacts,
    MergeOverviewMode,
    PauseReason,
    PrepareReport,
    PublishReport,
    ReconcileReport,
    ResumeReport,
    ReviewActivityOverview,
    ReviewLedger,
    ReviewLoop,
    ReviewPr,
    SessionEndReport,
    StatusReport,
    StopReport,
    VerificationPolicy,
    VerifyReport,
    WaitActionKind,
    WaitDecision,
    WaitReport,
    WaitWakeFacts,
    WaitWakeKind,
)


class ReviewReportFormatter:
    """Renders inner review domain reports and wake facts into redacted human-readable text."""

    def __init__(self, redactor: SecretRedactor | None = None) -> None:
        self.redactor = redactor or SecretRedactor()

    def redact_text(self, text: str) -> str:
        return self.redactor.redact(text)

    def clean_lines(self, lines: Sequence[str]) -> list[str]:
        return self.redactor.redact_lines(lines)

    def error_lines(self, prefix: str, errors: Sequence[BaseException]) -> list[str]:
        return self.clean_lines([f"{prefix} {err}" for err in errors])

    def command_text(self, argv: Sequence[str]) -> str:
        return shlex.join(list(argv))

    def verdict_text(self, a: LedgerAssessment) -> str:
        if a.converged:
            return "已收敛（当前 head 对应 Review Ledger status=converged）"
        if not a.has_ledger:
            return "未收敛（无有效 Review Ledger；绝不依据 check 绿色或 exit 0 判通过）"
        if a.freshness == LedgerFreshness.STALE:
            return "未收敛（过期评审：Ledger head 与当前/预期 head 不一致，不驱动修复）"
        if a.escalated:
            return "未收敛（Ledger escalated 升级态，含轮次上限或 A→B→A 震荡可能；绝不自动重置预算）"
        if a.round_limit_reached:
            return f"未收敛（已达 {a.max_rounds} 轮上限且仍有 open Important，需人工显式处理）"
        if a.needs_confirmation:
            return "未收敛（存在含义歧义或与他人冲突的开放 Important，需暂停确认而非强行修改）"
        return "未收敛（当前 head 尚无 status=converged 的 Review Ledger）"

    def status_lines(self, report: StatusReport) -> list[str]:
        lines = ["=== Sagittarius AI 评审循环状态（status 严格只读诊断） ==="]
        lines.extend(self._readiness_lines(report))
        lines.extend(self._context_lines(report))
        lines.extend(self._loop_lines(report))
        lines.extend(self._ledger_lines(report))
        lines.extend(self._snapshot_lines(report))
        lines.append("[6. PR 状态、必需检查、其他 CI、人工线程与可合并概况（与评审收敛分开）]")
        if report.pr is None or report.activity is None:
            lines.append("  无目标 PR（未接管或选择有歧义），未执行 PR 远端诊断。")
        else:
            lines.extend(
                self.merge_overview_lines(
                    report.pr, report.required_checks, report.other_checks, report.activity
                )
            )
        return self.clean_lines(lines)

    def _readiness_lines(self, report: StatusReport) -> list[str]:
        return [
            "[1. Git Flow 与 AI review 就绪/启用状态]",
            f"  Git Flow readiness: {self._git_flow_line(report.readiness)}",
            f"  AI review readiness/启用状态: {self._ai_review_line(report.readiness, report.secret_disabled)}",
        ]

    def _git_flow_line(self, readiness: LocalReadiness) -> str:
        if readiness.git_flow_ready:
            return f"已就绪（本地 develop 与标准 workflow 均存在：{readiness.git_flow_detail}）"
        return f"未就绪（{readiness.git_flow_detail}）"

    def _ai_review_line(self, readiness: LocalReadiness, secret_disabled: bool) -> str:
        rel = readiness.workflow_rel_path or ".github/workflows/claude-review.yml"
        if secret_disabled:
            return (
                f"因缺 ANTHROPIC_API_KEY secret 而禁用（本地禁用标记生效，资产本地存在={readiness.ai_workflow_present}；"
                "远端 workflow 报告 disabled: secret-missing 且不调用模型，本地不发订阅命令/label、不启动 watcher。请在 GitHub 仓库 Settings -> "
                "Secrets and variables -> Actions 自行配置 ANTHROPIC_API_KEY（切勿在对话粘贴 API key），"
                "配置后重跑 init 清除禁用标记）"
            )
        if readiness.ai_workflow_present:
            return (
                f"本地资产已存在且未处于缺 secret 禁用状态（{rel}，已启用/可评审；"
                "AI Reviewer 只读评审，本地修复由当前会话模型执行）"
            )
        return (
            f"本地未检测到 AI review workflow 资产（{rel}；尚未部署或不在工作区/本地 develop 树，"
            "可运行 init 部署）"
        )

    def _mark(self, context: ContextConsistency, value: bool) -> str:
        if not context.checked:
            return "未检查"
        return "一致" if value else "不一致"

    def _context_lines(self, report: StatusReport) -> list[str]:
        loop = report.resolution.loop
        pr = report.pr
        branch_txt = report.current_branch or "detached（或不在分支上）"
        lines = [
            "[2. Session / Worktree / 分支 / Head 一致性]",
            f"  根 session_id: {report.session_id or '未指定'}",
        ]
        if loop is not None:
            lines.extend([
                f"  绑定 PR: #{loop.pr_number} {loop.pr_url}（repo={loop.repo}）",
                f"  worktree: 记录={loop.worktree} 实际={report.root}（{self._mark(report.context, report.context.worktree_ok)}）",
                f"  当前分支: {branch_txt}；记录远端 head 分支={loop.head_branch}，本地映射分支={loop.local_branch}（{self._mark(report.context, report.context.branch_ok)}）",
                f"  预期跟踪 head_sha: {loop.head_sha}；本地 HEAD: {report.local_head or '未知'}；远端 PR headRefOid: {(pr.head_sha if pr else '未知')}",
            ])
        else:
            lines.append(f"  绑定 PR: 未接管（repo 查询目标={report.repo or '无'}）")
            lines.append(f"  worktree: 实际={report.root}；当前分支: {branch_txt}；本地 HEAD: {report.local_head or '未知'}")
        lines.extend([
            f"  本地 origin 仓库: {report.origin_repo or '无 GitHub origin'}（查询仓库: {report.repo or '无'}）",
            f"  一致性核对: session={self._mark(report.context, report.context.session_ok)} worktree={self._mark(report.context, report.context.worktree_ok)} "
            f"branch={self._mark(report.context, report.context.branch_ok)} local_head={self._mark(report.context, report.context.local_head_ok)} "
            f"remote_head={self._mark(report.context, report.context.remote_head_ok)}",
            f"  工作区未提交改动: {report.dirty_count} 项（status 不清理、不 stash、不改代码）",
            f"  选择说明: {report.resolution.note or '显式指定 PR'}",
        ])
        return lines

    def _loop_lines(self, report: StatusReport) -> list[str]:
        loop = report.resolution.loop
        lines = ["[3. 本地评审循环状态]"]
        if report.state_error:
            lines.append(f"  本地状态文件损坏: {report.state_error}（status 未写入或覆盖任何状态文件）")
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
            if report.pr is not None and report.pr.is_open and not report.pr.is_draft:
                lines.append(
                    "  提示: draft 已转 ready 待订阅（status 严格只读，不写状态、不发订阅评论、不改 label、不启动等待；"
                    "后续本会话 Bash 轻量核对或显式 resume/attach 发现 ready 后自动经共享订阅用例衔接）"
                )
        if loop.status == LoopStatus.PAUSED:
            lines.append(f"  费用与远端订阅提示: {SESSION_CLOSED_COST_NOTICE}")
        elif loop.subscription_requested:
            lines.append(
                f"  远端订阅与费用提示: 远端 {report.subscription_label} 评审订阅仍保留，后续推送仍可能产生 Anthropic API 费用；"
                f"如需彻底停止远端订阅请用 `review stop` 或在 GitHub 评论 `{STOP_COMMAND}`。"
            )
        return lines

    def _ledger_lines(self, report: StatusReport) -> list[str]:
        a = report.assessment
        c = a.classification
        max_nits = a.max_nits
        lines = [
            "[4. Review Ledger 与收敛判定（唯一评审事实源，非 workflow check 绿色或进程 exit 0）]",
            f"  AI 评审收敛判定: {self.verdict_text(a)}",
        ]
        sticky = report.sticky_comment
        if sticky is not None:
            lines.append(f"  sticky 评论来源: 作者={sticky.author} comment_id={sticky.id} url={sticky.url}")
        else:
            lines.append("  sticky 评论来源: 未找到 Action 本人发布的 sticky summary 顶层 issue 评论")
        if report.ledger is not None:
            l = report.ledger
            lines.append(
                f"  Ledger 字段: round={l.round} status={l.status.value} "
                f"last_reviewed_head_sha={l.last_reviewed_head_sha}"
            )
            if l.verdict:
                verdict_note = (
                    "（模型服务商限流 rate_limited：可重试，不消耗评审轮次、不改 Ledger；等待重置窗口后显式 resume 重试一次）"
                    if l.verdict.strip().lower() == "rate_limited"
                    else ""
                )
                lines.append(f"  Ledger 评审结论 verdict: {l.verdict}{verdict_note}")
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

    def _snapshot_lines(self, report: StatusReport) -> list[str]:
        lines = [
            "[5. 评审订阅 label 与评审标准快照]",
        ]
        if report.pr is None:
            lines.append("  远端 claude-review:auto label: 未查询（未接管或无目标 PR）")
        else:
            has_label = report.pr.has_label(self._subscription_label_of(report))
            lines.append(f"  远端 {report.subscription_label} label: {'存在' if has_label else '不存在'}")
        lines.append(
            f"  生效评审模型: {report.effective_model}（仓库变量 {report.model_variable} 覆盖，缺省默认 {report.default_model}）"
        )
        if report.snapshot_now is not None:
            s = report.snapshot_now
            lines.append(
                f"  当前评审标准快照: action_sha={s.action_sha} review_model={s.review_model} rules_fingerprint={s.rules_fingerprint}"
            )
        else:
            lines.append("  当前评审标准快照: 未计算（无目标 PR base 分支上下文）")
        if report.snapshot_stored is not None:
            st = report.snapshot_stored
            lines.append(
                f"  本地评审标准快照基线: action_sha={st.action_sha} review_model={st.review_model} rules_fingerprint={st.rules_fingerprint}"
            )
        else:
            lines.append("  本地评审标准快照基线: 无本地快照基线")
        if report.snapshot_now is None or report.snapshot_stored is None:
            lines.append("  评审标准快照漂移: 未比较（无本地基线或无远端目标）")
        elif report.snapshot_drift:
            lines.append(
                f"  评审标准快照漂移: 有漂移（变化字段: {', '.join(report.snapshot_drift)}；须显式 resume 校验后按新标准继续，不自动改码）"
            )
        else:
            lines.append("  评审标准快照漂移: 无漂移")
        return lines

    def _subscription_label_of(self, report: StatusReport) -> str:
        return report.subscription_label

    def _finding_text(self, item: Finding) -> str:
        prefix = f"[{item.location}] " if item.location else ""
        return f"{prefix}{item.brief()}"

    def _display_state(self, c: CheckItem) -> str:
        parts = [p for p in (c.state, c.bucket or c.conclusion) if p]
        return "/".join(parts) if parts else (c.conclusion or "UNKNOWN")

    def _summary_zh(self, activity: ReviewActivityOverview) -> str:
        return (
            f"人工/非本 Action review: 共 {activity.human_reviews_total} 条"
            f"（CHANGES_REQUESTED={activity.changes_requested}, APPROVED={activity.approved}, COMMENTED={activity.commented}）；"
            f"review 线程: 全部 {activity.threads_total} 条，未解决 {activity.unresolved_threads_total} 条，"
            f"其中未解决人工线程 {activity.unresolved_human_threads} 条（人工线程 {activity.human_threads_total} 条）"
        )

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
        lines.append("  必需检查 git-flow、AI review（仅作可合并与诊断参考，绝不判定 AI 评审通过或失败）:")
        if required_checks:
            for c in required_checks:
                url_txt = f" {c.url}" if c.url else ""
                lines.append(f"    - {c.name}: {self._display_state(c)}{url_txt}")
        else:
            lines.append("    - 未查询到 git-flow / AI review 必需检查记录")

        lines.append("  其他 CI 诊断（普通 CI 失败只报告，不属于自动修复范围，不属于本循环职责）:")
        if other_checks:
            for c in other_checks:
                url_txt = f" {c.url}" if c.url else ""
                suffix = "（普通 CI 失败，非本循环自动修复范围）" if c.is_failing else ""
                lines.append(f"    - {c.name}: {self._display_state(c)}{url_txt}{suffix}")
        else:
            lines.append("    - 无其他 CI 检查记录")

        lines.append(f"  人工 review 与线程概况: {self._summary_zh(activity)}")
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
            blockers.append("必需检查 git-flow / AI review 未就绪")
        elif not all(c.is_passing for c in required_checks):
            blockers.append("必需检查 git-flow / AI review 未通过")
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

    def overview_lines(self, facts: MergeOverviewFacts) -> list[str]:
        if facts.mode == MergeOverviewMode.TIMEOUT_UNREADABLE:
            return ["可合并概况暂不可读（只读诊断接口失败），AI 评审未收敛（review-timeout 暂停）"]
        if facts.mode == MergeOverviewMode.NETWORK_PAUSE:
            return [
                f"AI 评审收敛概况: 未收敛（因只读网络持续失败进入 network-error 暂停，本地游标 round={facts.cursor_round} head={facts.cursor_head_sha or '无'}；绝不以 check 绿或 exit 0 判通过）",
                "PR 可合并概况: 暂停时远端只读接口不可用，未重新拉取 CI/线程状态（普通 CI 失败与人工意见仅列出、绝不自动修复）",
            ]
        if facts.mode == MergeOverviewMode.PAUSE_UNREADABLE:
            return [
                f"AI 评审收敛概况: 暂停时未读取最新 Ledger（本地游标 round={facts.cursor_round}）",
                "PR 可合并概况: 暂停详情见上（普通 CI 失败与人工意见仅列出、不自动修复）",
            ]
        if facts.pr is None or facts.assessment is None:
            return []
        act = facts.activity or ReviewActivityOverview(0, 0, 0, 0, 0, 0, 0, 0)
        return [
            f"AI 评审收敛概况: {self.verdict_text(facts.assessment)}",
            *self.merge_overview_lines(facts.pr, facts.required_checks, facts.other_checks, act),
        ]

    def attach_lines(self, report: AttachReport) -> list[str]:
        if report.exit_code != 0 and not report.loop_status:
            lines = [f"review attach 拒绝接管（退出码 {report.exit_code}）：未改代码、未发远端写、未写入本地循环状态"]
            lines.append("失败原因:")
            lines.extend(f"  - {item}" for item in report.failures)
            lines.extend(f"  提示: {item}" for item in report.notes)
            return self.clean_lines(lines)

        lines = [f"review attach 结果（退出码 {report.exit_code}）：PR #{report.pr_number or '?'} {report.pr_url}"]
        lines.extend([
            f"  仓库: {report.repo}；worktree: {report.worktree}；根 session_id: {report.session_id}",
            f"  接管确切 head_sha: {report.head_sha or '未知'}",
            f"  初始本地循环状态: {report.loop_status or '未绑定'}",
        ])
        if report.pause_reason is not None:
            lines.append(f"  pause_reason: {report.pause_reason.value}（{report.pause_reason.label_zh()}）")
        if report.is_draft:
            lines.append(
                f"  draft PR 只登记 pending：未发送 {ALWAYS_COMMAND} 订阅评论、未添加 {SUBSCRIPTION_LABEL} label、未启动持续 watcher。"
            )
        elif report.loop_status == LoopStatus.WATCHING.value:
            comment_txt = "本次发送一次精确单行评论" if report.comment_sent else "订阅意图标记已存在，本次未重复发送评论"
            label_txt = f"{SUBSCRIPTION_LABEL} label 已确认在 PR 上"
            if report.label_fallback_used:
                label_txt += "（观察窗口内 label 未出现，已由本地 gh label 接口兜底补齐）"
            lines.append(f"  评审订阅: {comment_txt}；{label_txt}")
        if report.failures:
            lines.append("失败/未满足原因:")
            lines.extend(f"  - {item}" for item in report.failures)
        if report.superseded:
            lines.append("[旧循环接管处置]")
            for item in report.superseded:
                prefix = (
                    f"旧 PR #{item.pr_number} 已本地转为 paused(superseded-by-attach) 并吊销 watcher 租约/代次（不再后台改码）；"
                )
                if item.has_remote_label is True:
                    lines.append(f"  {prefix}远端只读订阅仍保留：{item.label} label 未改动、未发远端 stop；后续推送仍可能产生 Anthropic API 评审费用。如需停止远端订阅请对该 PR 执行 review stop（PR #{item.pr_number}）。")
                elif item.has_remote_label is False:
                    lines.append(f"  {prefix}只读核对确认旧 PR 当前无 {item.label} label（未保留远端 label 订阅），本地未改动其远端 label。")
                else:
                    lines.append(f"  {prefix}旧 PR 远端 label 只读核对失败；本地未改动其远端 label（若此前已订阅，远端仍可能产生评审费用）。")
        lines.extend(f"  {line}" for line in report.notes)
        if report.exit_code == 0 and report.loop_status == LoopStatus.WATCHING.value and report.pr_number:
            lines.append(
                "  后续公共有界等待入口衔接（单段 ≤540s 轮询由公共等待子命令执行）: "
                f'python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review wait {report.pr_number} '
                f"--root {report.worktree} --session-id {report.session_id}"
            )
            lines.append(f'  只读诊断入口: python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review status {report.pr_number} --root {report.worktree}')
        return self.clean_lines(lines)

    def stop_lines(self, report: StopReport) -> list[str]:
        lines = [f"review stop 结果（退出码 {report.exit_code}）"]
        if report.pr_number is not None:
            lines.append(f"  目标 PR: #{report.pr_number} {report.pr_url}（repo={report.repo}）")
        if report.local_note:
            lines.append(f"  本地处理: {report.local_note}")
        if report.target_note:
            lines.append(f"  目标解析: {report.target_note}")
        if report.failures:
            lines.append("  失败原因:")
            lines.extend(f"    - {item}" for item in report.failures)
        if report.exit_code != 0 and not report.comment_sent and not report.label_removed and not report.local_note:
            return self.clean_lines(lines)

        if report.comment_sent:
            lines.append(f"  远端评论: 已发送一次精确单行顶层评论 {STOP_COMMAND}")
        elif report.comment_error:
            lines.append(f"  远端评论发送失败（不重试）: {report.comment_error}")

        label = SUBSCRIPTION_LABEL
        if report.label_removed:
            if report.ledger_status == LedgerStatus.UNSUBSCRIBED:
                lines.append(
                    f"  label 已移除（{label} 已确认不在 PR 上）、远端增量复审已停止；远端 sticky Ledger 已确认为 unsubscribed"
                )
            elif report.ledger_status == LedgerStatus.ACTIVE:
                lines.append(
                    "  label 已移除、远端增量复审已停止；Ledger 状态文本待命令 workflow 在默认分支可用后同步为 unsubscribed"
                    "（当前 Action sticky Ledger status=active，未谎报 Ledger 已更新）"
                )
            elif report.ledger_status is not None:
                lines.append(
                    f"  label 已移除（{label} 已确认不在 PR 上）、远端增量复审已停止；"
                    f"当前 sticky Ledger status={report.ledger_status.value}（非 unsubscribed，如实报告未改写）"
                )
            else:
                lines.append(
                    f"  label 已移除（{label} 已确认不在 PR 上）、远端增量复审已停止；"
                    f"未检测到 Action 本人发布的有效 sticky Review Ledger，如实报告（不谎称 Ledger 已同步）"
                )
        else:
            lines.append(f"  {label} label 移除未能确认：远端 label 仍可能存在，synchronize 复审风险未解除，请人工核查权限")

        if report.label_error:
            lines.append(f"  label 接口错误: {report.label_error}")
        if report.ledger_read_error:
            lines.append(f"  Ledger 只读核对失败（不影响 label 层结论，如实报告）: {report.ledger_read_error}")
        lines.append(
            "  边界声明: stop 绝不关闭/合并 PR、不删除分支、不 revert/reset 提交、不改代码、不 resolve/dismiss 任何 review 线程。"
        )
        return self.clean_lines(lines)

    def prepare_lines(self, report: PrepareReport) -> list[str]:
        lines = [f"review prepare 结果（退出码 {report.exit_code}）"]
        if report.pr_number is not None:
            lines.append(f"  目标 PR: #{report.pr_number} {report.pr_url}（repo={report.repo}）")
        lines.extend([
            f"  worktree: {report.worktree or '未知'}；根 session_id: {report.session_id or '未指定'}；head_sha: {report.head_sha or '未知'}",
            f"  本地循环状态: {report.loop_status or '未绑定'}",
        ])
        if report.pause_reason is not None:
            lines.append(f"  pause_reason: {report.pause_reason.value}（{report.pause_reason.label_zh()}）")
        lines.append(
            f"  是否进入 fixing: {'是（仅门禁与计划，未改代码、未提交、未推送）' if report.entered_fixing else '否'}"
        )

        lines.append("[1. 开放 Important 可执行修复摘要（仅 AI Reviewer 含义明确的 Important）]")
        if report.code_important:
            for item in report.code_important:
                loc = f"[{item.location}] " if item.location else ""
                fp = f" (fingerprint={item.fingerprint})" if item.fingerprint else ""
                lines.append(f"  - {loc}{item.brief(240)}{fp}")
        else:
            lines.append("  - 无可执行的开放 Important 代码问题")
        lines.append("[2. 修复范围边界（不自动修改的非代码/非本票范围内容）]")
        if report.non_code_important:
            lines.append("  排除的图像/截图/设计稿/视觉稿等非代码产物 Important（绝不自动修改）:")
            for item in report.non_code_important:
                loc = f"[{item.location}] " if item.location else ""
                lines.append(f"  - {loc}{item.brief()}")
        lines.append(
            f"  Nit 与 Pre-existing 不触发修复、不进入改码、不单独提交（Nit 展示 {len(report.nit_preview)}/{report.nit_total} 条；Pre-existing {len(report.pre_existing)} 条）:"
        )
        for nit in report.nit_preview:
            lines.append(f"    - Nit: {nit.brief()}")
        for pe in report.pre_existing[:5]:
            lines.append(f"    - Pre-existing: {pe.brief()}")
        lines.append("  人工意见不属于自动修复意见：人工修改要求/反对/歧义会触发 paused(human-review)，绝不照人工意见自动改码。")
        lines.append("  普通 CI 检查失败只列出诊断、绝不自动修复（修复范围严格限定 AI Reviewer 的 Important 代码问题）:")
        if report.other_failing_checks:
            for chk in report.other_failing_checks:
                url_txt = f" {chk.url}" if chk.url else ""
                lines.append(f"    - {chk.name}: {self._display_state(chk)}{url_txt}（普通 CI 失败，非自动修复范围）")
        else:
            lines.append("    - 当前未查询到其他失败的普通 CI 检查（git-flow、AI review 必需检查亦不属自动改码依据）")

        lines.append("[3. 原生验证计划（严格使用目标仓库既有声明，绝不新建 scripts/ 或改写 Makefile/package.json）]")
        if report.verification_plan.is_empty:
            lines.append("  缺少可识别验证方式（未找到仓库已声明的原生验证入口）")
        else:
            for idx, cmd in enumerate(report.verification_plan.commands, start=1):
                lines.append(f"  {idx}. {self.command_text(cmd.argv)}  [来源: {cmd.source}；{cmd.reason}]")

        lines.append("[4. 人工评审信号与普通讨论（保护人的权威；人工意见绝不进入自动改码清单）]")
        if report.human_signals.has_blocking:
            lines.append("  阻塞性人工评审信号（触发 paused(human-review)，需人工处理并显式 resume，本地绝不 resolve/dismiss）:")
            for item in report.human_signals.blocking:
                loc = f" [{item.location}]" if item.location else ""
                url_txt = f" {item.url}" if item.url else ""
                lines.append(f"    - {item.kind.value}{loc} ({item.source}) {item.author}: {item.summary}{url_txt}")
        else:
            lines.append("  无阻塞性人工评审信号（CHANGES_REQUESTED/修改要求/反对/歧义均为 0）。")
        if report.human_signals.discussion:
            lines.append("  普通讨论/背景/问答（只展示，不阻塞，不自动照改）:")
            for item in report.human_signals.discussion[:10]:
                lines.append(f"    - [{item.source}] {item.author}: {item.summary}")

        if report.failures:
            lines.append("  未进入修复/门禁失败原因:")
            lines.extend(f"    - {item}" for item in report.failures)
        lines.extend(f"  说明: {note}" for note in report.notes)
        lines.append(
            "  下一步（由当前会话模型执行改码，本插件绝不启动后台 LLM 进程改码）: "
            f"当前会话模型在绑定 worktree 用常规 Edit/Write 修复上述 Important；改码后运行原生验证协作入口: "
            f"{self.verify_command(report.pr_number or 0, report.worktree, report.session_id)}"
        )
        lines.append(
            "  边界声明: review prepare 绝不 git commit / git push，绝不运行 git stash / git reset --hard / checkout -- . 或 fetch 覆盖，"
            "绝不写 settings.json / REVIEW.md，绝不调用 resolve thread 或 dismiss review。"
        )
        return self.clean_lines(lines)

    def verify_lines(self, report: VerifyReport) -> list[str]:
        lines = [f"review verify 结果（退出码 {report.exit_code}）"]
        if report.pr_number is not None:
            lines.append(f"  目标 PR: #{report.pr_number} {report.pr_url}（repo={report.repo}）")
        lines.extend([
            f"  worktree: {report.worktree or '未知'}；根 session_id: {report.session_id or '未指定'}；head_sha: {report.head_sha or '未知'}",
            f"  本地循环状态: {report.loop_status or '未绑定'}",
        ])
        if report.pause_reason is not None:
            lines.append(f"  pause_reason: {report.pause_reason.value}（{report.pause_reason.label_zh()}）")
        lines.append(f"  原生验证结论: {'全部通过' if report.verification_passed else '未通过/未执行'}")

        lines.append("[原生验证计划与执行记录（参数数组执行、非交互环境、带单命令与总预算限制）]")
        if report.plan.is_empty:
            lines.append("  计划: 缺少可识别验证方式")
        else:
            lines.append("  计划命令: " + ", ".join(self.command_text(c.argv) for c in report.plan.commands))
        for rec in report.records:
            timeout_tag = "（超时终止）" if rec.timed_out else ""
            lines.append(f"  - 命令: {self.command_text(rec.command.argv)} -> 退出码={rec.returncode}{timeout_tag} [来源 {rec.command.source}]")
            lines.append("    截断尾部摘要:")
            if rec.tail_summary:
                for line in rec.tail_summary.splitlines() or [rec.tail_summary]:
                    lines.append(f"      {line}")
            else:
                lines.append("      （无输出）")

        if report.failures:
            lines.append("  失败/暂停原因:")
            lines.extend(f"    - {item}" for item in report.failures)
        lines.extend(f"  说明: {note}" for note in report.notes)
        lines.append(
            "  边界声明: review verify 绝不执行 git add/git commit/git push（成功亦未执行 git commit、未执行 git push），"
            "绝不 stash/丢弃/覆盖未提交现场，绝不新建 scripts/ 或临时任务脚本，绝不改写 Makefile/package.json，"
            "绝不写 settings.json/REVIEW.md，绝不 resolve/dismiss。"
        )
        return self.clean_lines(lines)

    def publish_lines(self, report: PublishReport) -> list[str]:
        lines = [f"review publish 结果（退出码 {report.exit_code}）"]
        if report.pr_number is not None:
            lines.append(f"  目标 PR: #{report.pr_number} {report.pr_url}（repo={report.repo}）")
        lines.extend([
            f"  worktree: {report.worktree or '未知'}；根 session_id: {report.session_id or '未指定'}",
            f"  本轮预期旧 head: {report.previous_head or '未知'}；循环当前跟踪 head: {report.head_sha or '未知'}",
            f"  本地循环状态: {report.loop_status or '未绑定'}",
        ])
        if report.pause_reason is not None:
            lines.append(f"  pause_reason: {report.pause_reason.value}（{report.pause_reason.label_zh()}）")
        outcome = "已提交并推送"
        if report.already_completed:
            outcome = "幂等已完成结果（未重复提交或推送）"
        elif report.empty_change:
            outcome = "显式文件无相对 HEAD 改动（未制造空提交/空推送）"
        elif not report.published:
            outcome = "未提交/未推送"
        lines.append(f"  提交推送结论: {outcome}")
        if report.commit_sha:
            lines.append(f"  commit SHA: {report.commit_sha}")
        if report.refspec:
            lines.append(f"  显式 refspec: git push origin {report.refspec}")
        if report.files:
            lines.append("  显式修复文件: " + ", ".join(report.files))
        lines.append(f"  原生验证结论: {'全部通过' if report.verification_passed else '未通过/未执行'}")
        for rec in report.records:
            timeout_tag = "（超时终止）" if rec.timed_out else ""
            lines.append(f"  - 验证命令: {self.command_text(rec.command.argv)} -> 退出码={rec.returncode}{timeout_tag} [来源 {rec.command.source}]")
            if rec.tail_summary:
                for line in rec.tail_summary.splitlines()[:8]:
                    lines.append(f"      {line}")
        if report.wait_report is not None:
            lines.append(
                f"[共享有界等待用例衔接（review wait 同一用例）] 返回码={report.wait_report.exit_code}（已回 watching 并立即进入共享有界等待）"
            )
            err_lines = self._wake_lines(report.wait_report.wake) if report.wait_report.wake is not None else []
            err = "\n".join(err_lines)
            if err:
                lines.append("  等待段唤醒/续等指令:")
                lines.extend(f"    {line}" for line in err.splitlines())
        if report.failures:
            lines.append("  失败/暂停原因:")
            lines.extend(f"    - {item}" for item in report.failures)
        lines.extend(f"  说明: {note}" for note in report.notes)
        lines.append(
            "  边界声明: 代码修改始终由当前会话模型用 Edit/Write 完成（插件绝不启动 LLM/agent/后台模型进程）；"
            "publish 绝不 stash/clean/rebase/merge base/force/delete，不 resolve/dismiss，"
            "不写 settings.json/REVIEW.md，不建 scripts/ 或临时任务脚本。"
        )
        return self.clean_lines(lines)

    def resume_lines(self, report: ResumeReport) -> list[str]:
        lines = [f"review resume 结果（退出码 {report.exit_code}）"]
        if report.pr_number is not None:
            lines.append(f"  目标 PR: #{report.pr_number} {report.pr_url}（repo={report.repo}）")
        lines.append(f"  worktree: {report.worktree or '未知'}；根 session_id: {report.session_id or '未指定'}")
        lines.append(
            f"  本地循环状态: {report.loop_status or '未绑定'}；"
            f"pause_reason: {report.pause_reason.value if report.pause_reason else '无'}"
        )
        if report.head_sha:
            lines.append(f"  跟踪 head_sha: {report.head_sha}")
        if report.previous_head_sha and report.previous_head_sha != report.head_sha:
            lines.append(f"  head 对齐: {report.previous_head_sha} -> {report.head_sha}（已重置该 head 累计 30 分钟等待计时与 Ledger 游标）")
        if report.resumed and report.resumed_fixing:
            lines.append(
                "  恢复模式: paused(verification-failed) 显式 resume 回到 fixing（零远端评论/label/评审触发，保留未提交现场）"
            )
        elif report.resumed:
            if report.escalated_reset:
                lines.append(
                    "  恢复模式: escalated 显式知情预算重置（先恢复 label，再发一次精确单行 @claude review；远端 round 由 Action 重置从 1 重计）"
                )
            else:
                lines.append("  恢复模式: 普通恢复（绝不重置远端轮次 round 计数，延续既有预算）")
            label_txt = "已在 PR 上（无需补 label）" if report.label_present else "未确认存在"
            lines.append(
                f"  评审订阅 label: {label_txt}；本次发送 always 评论={report.always_sent}、兜底补 label={report.label_fallback_used}、"
                f"发送精确 @claude review={report.review_comment_sent}（@claude review 精确单行={REVIEW_COMMAND!r}）"
            )
            if report.ledger_status or report.ledger_round is not None:
                lines.append(
                    f"  当前只读观察远端 Ledger: status={report.ledger_status or '无'} round={report.ledger_round if report.ledger_round is not None else '无'}"
                )
        if report.resumed and report.resumed_fixing:
            lines.append(
                f"  重跑原生验证入口: {self.verify_command(report.pr_number or 0, report.worktree, report.session_id)}"
            )
            lines.append(
                "  重试说明: 保留未提交现场；可先调大环境变量 "
                f"{VerificationPolicy.PER_COMMAND_TIMEOUT_ENV} / {VerificationPolicy.TOTAL_TIMEOUT_ENV} 的预算或继续改码，"
                "再重跑 review verify"
            )
            lines.append(
                f"  只读状态查看: {self.status_command(report.pr_number or 0, report.worktree, report.session_id)}"
            )
        elif report.resumed:
            lines.append(
                f"  公共有界等待入口（衔接共享 review wait 子命令）: "
                f"{self.wait_command(report.pr_number or 0, report.worktree, report.session_id)}"
            )
            lines.append(
                f"  只读状态查看: {self.status_command(report.pr_number or 0, report.worktree, report.session_id)}"
            )
        if report.pre_write_rejected:
            lines.append("  恢复前校验未通过：保持原 paused 字段逐字不变，零远端评论/label 写，零本地循环状态写入。")
        if report.failures:
            lines.append(f"  未通过项（共 {len(report.failures)} 项）:")
            lines.extend(f"    - {item}" for item in report.failures)
        lines.extend(f"  提示: {note}" for note in report.notes)
        lines.append("  边界声明: resume 不 rebase/merge/force push，不 resolve/dismiss 线程，不改 settings.json，不读取 secret 值。")
        return self.clean_lines(lines)

    def wait_command(self, pr_number: int, worktree: str, session_id: str) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} {WAIT_SUBCOMMAND} {pr_number} "
            f"--root {worktree} --session-id {session_id}"
        )

    def status_command(self, pr_number: int, worktree: str, session_id: str) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} {STATUS_SUBCOMMAND} {pr_number} "
            f"--root {worktree} --session-id {session_id}"
        )

    def resume_command(self, pr_number: int, worktree: str, session_id: str) -> str:
        return (
            f"{CLI_PLUGIN_COMMAND} resume {pr_number} "
            f"--root {worktree} --session-id {session_id}"
        )

    def prepare_command(self, pr_number: int, worktree: str, session_id: str) -> str:
        return (
            f'python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review prepare {pr_number} '
            f"--root {shlex.quote(worktree)} --session-id {shlex.quote(session_id)}"
        )

    def open_important_wakeup_guidance(self, pr_number: int, worktree: str, session_id: str) -> str:
        """Self-contained wakeup instruction naming prepare/verify and controlled publish entries."""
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
            f"  {self.prepare_command(loop.pr_number, loop.worktree, loop.session_id)}",
            "[AI 评审收敛 vs PR 可合并概况（普通 CI 失败与人工未解决线程仅列出、不自动修复）]",
        ])
        lines.extend(f"  {line}" for line in overview)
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
            f"  完整只读 status 命令: {self.status_command(loop.pr_number, loop.worktree, loop.session_id)}",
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
        subscription_label = SUBSCRIPTION_LABEL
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
            lines.append(f"边界与建议: 绝不补加 `{subscription_label}` label、绝不重发 `@claude review always` 或 `@claude review` 逆转人工停止；如需继续必须由用户显式决定并 resume。")
        if reason == PauseReason.REMOTE_REVIEW_ERROR:
            lines.append("边界与建议: 保留上方诊断 URL 供人工排查；绝不自动重发 `@claude review` 或切换 label 重试远端评审（避免重复计费）。")
        if reason == PauseReason.REMOTE_RATE_LIMITED:
            lines.append(
                "边界与建议: 这是模型服务商限流（HTTP 429 / 额度耗尽）的可自愈窗口而非评审失败或通过；"
                "等待服务商重置窗口后显式 `review resume` 会重试一次（发一次精确 `@claude review`，不消耗评审轮次）；"
                "绝不把本次运行当作 converged/通过，也不自动重发评审命令。"
            )
        if reason == PauseReason.CONVERTED_TO_DRAFT:
            lines.append("边界与建议: ready→draft 仅停止本地等待与后续修复推送，未向远端发送 stop；恢复需显式 `resume` 或就绪确认。")
        if reason == PauseReason.NETWORK_ERROR:
            lines.append("边界与建议: 只读请求重试已计入当前 540 秒单段预算；暂停期间不再自旋重试、不做任何远端写操作，需显式恢复后重新核对。")
        if reason == PauseReason.HUMAN_REVIEW:
            lines.append("边界与建议: 人工评审意见由人工优先处理；绝不照人工意见自动改码、绝不 resolve/dismiss 线程或 dismiss review；人工处理后须显式 `resume` 恢复。")
        lines.extend([
            "暂停期间停止一切后台等待/修复/推送；按 GLOSSARY「暂停」定义，只有显式 `resume` 并通过上下文校验后才能恢复。",
            f"只读状态查看: {self.status_command(loop.pr_number, loop.worktree, loop.session_id)}",
            "[AI 评审收敛 vs PR 可合并概况（普通 CI 失败与人工未解决线程仅列出、不自动修复）]",
            *(f"  {line}" for line in overview),
            "  说明: 普通 CI 失败与人工未解决线程仅列出、不进入自动修复；不补 label、不重发 always、不逆转人工停止。",
        ])
        return lines

    def rewait_wake_lines(self, loop: ReviewLoop, wait_generation: int) -> list[str]:
        rewait_cmd = (
            f"{CLI_PLUGIN_COMMAND} {WAIT_SUBCOMMAND} {loop.pr_number} "
            f"--root {loop.worktree} --session-id {loop.session_id} --wait-generation {wait_generation}"
        )
        return [
            "=== Sagittarius 评审循环单段等待自然到期续等通知（exit 2，不消耗评审轮次）===",
            f"PR: #{loop.pr_number} {loop.pr_url}（repo={loop.repo}）；当前 head SHA: {loop.head_sha}",
            f"单段 {int(SEGMENT_BUDGET_SECONDS)} 秒窗口自然到期，当前 head 累计 30 分钟预算尚未耗尽且仍需继续等待。",
            f"当前 wait_generation={wait_generation}（租约已交接释放，代次围栏保护，单飞只有一个有效等待者）。",
            "请原样执行以下精确插件 CLI 续等命令进入下一段 ≤9 分钟（540 秒）等待（不要自行发明轮询或修改代次参数）:",
            f"  {rewait_cmd}",
            "若届时会话已关闭、循环已暂停/被接管或该 wait_generation 已过期，续等命令将立即 exit 0 no-op 静默退出。",
        ]

    def wake_lines(self, wake: WaitWakeFacts | None) -> list[str]:
        return self.clean_lines(self._wake_lines(wake))

    def _wake_lines(self, wake: WaitWakeFacts | None) -> list[str]:
        if wake is None:
            return []
        overview = self.overview_lines(wake.overview) if wake.overview is not None else []
        if wake.kind == WaitWakeKind.IMPORTANT and wake.ledger is not None:
            return self.important_wake_lines(wake.loop, wake.ledger, overview)
        if wake.kind == WaitWakeKind.CONVERGED and wake.ledger is not None:
            return self.converged_wake_lines(wake.loop, wake.ledger, overview)
        if wake.kind == WaitWakeKind.PAUSE:
            decision = wake.decision or WaitDecision(WaitActionKind.WAKE_PAUSE)
            return self.pause_wake_lines(wake.loop, decision, overview)
        if wake.kind == WaitWakeKind.REWAIT:
            return self.rewait_wake_lines(wake.loop, wake.wait_generation)
        return []

    def wait_stderr_lines(self, report: WaitReport) -> list[str]:
        if report.exit_code != 2 or report.wake is None:
            return []
        return self._wake_lines(report.wake)

    def session_end_notice(self, report: SessionEndReport) -> str:
        if report.exit_code != 0 or not (report.paused_count or report.touched_count):
            return ""
        pr_txt = ", ".join(f"#{n}" for n in report.pr_numbers) if report.pr_numbers else "见 status"
        return (
            f"Sagittarius 评审会话结束本地清理：已将本会话 {report.paused_count} 个非终态循环"
            f"（PR {pr_txt}）转为 paused(session-closed)"
            f"并吊销 watcher 租约（睡眠中的后台等待将在下次唤醒时自行退出 0，不占槽位外资源）；"
            f"未发送 `{STOP_COMMAND}`、未移除远端 label、未调用任何网络接口。{SESSION_CLOSED_COST_NOTICE}。"
            f"恢复该会话后可用 `review reconcile` 或显式 `review resume`（须上下文严格对齐）继续本地等待。"
        )

    def reconcile_stderr_lines(self, report: ReconcileReport) -> list[str]:
        if report.exit_code != 2 or report.wake is None:
            return []
        return self._wake_lines(report.wake)

    def reconcile_notice(self, report: ReconcileReport, explicit: bool = False) -> str:
        if report.pr_number is None:
            return ""
        prefix = f"Sagittarius 评审轻量核对（PR #{report.pr_number}）："
        if report.action == "auth-unavailable":
            if explicit:
                return ""
            return prefix + "已确认 draft 转 ready，但 gh 认证/权限查询暂不可用，保持 pending 待下次轻量核对或显式 resume"
        if report.action == "subscribe-paused":
            reason_txt = report.pause_reason.value if report.pause_reason else "paused"
            return prefix + f"ready 自动订阅未建立：{report.outcome_reason}；已进入 {reason_txt} 暂停"
        if report.action == "pending-kept":
            return prefix + f"draft 转 ready 核对后暂未建立订阅（{report.outcome_reason}），保持当前状态"
        return ""

    def reconcile_stdout_lines(self, report: ReconcileReport) -> list[str]:
        if report.action == "closed":
            return [
                f"PR #{report.pr_number} 已关闭（merged={report.pr_merged}），pending 循环转终态 {report.loop_status}，未做任何远端写。"
            ]
        if report.action == "subscribed":
            return [
                f"draft 已转 ready：pending 自动订阅完成（established=True，发送 always={report.comment_sent}，兜底补 label={report.label_fallback_used}），"
                f"循环进入 watching（PR #{report.pr_number}）。衔接有界等待请运行 `review wait {report.pr_number} --root {report.worktree} --session-id {report.session_id}`。"
            ]
        if report.action == "kept-paused" and report.failures:
            pause_txt = report.pause_reason.value if report.pause_reason else "无"
            lines = [
                f"review reconcile 保持暂停（PR #{report.pr_number}，pause_reason={pause_txt}，未改本地状态、未发远端写）："
            ]
            lines.extend(f"  - {item}" for item in report.failures)
            lines.append(
                f"  可显式恢复（通过全量只读校验后才恢复）: {self.resume_command(report.pr_number or 0, report.worktree, report.session_id)}"
            )
            lines.append(f"  只读状态: Sagittarius 评审轻量核对（PR #{report.pr_number}）：{SESSION_CLOSED_COST_NOTICE}")
            return lines
        if report.action == "resumed":
            return [
                f"review reconcile 已在严格上下文对齐后恢复 session-closed 循环：PR #{report.pr_number} 进入 watching（head={report.head_sha}，cursor_round={report.cursor_round}，未发远端评论/label 写）。",
                f'进入有界等待: python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review wait {report.pr_number} --root {report.worktree} --session-id {report.session_id}',
            ]
        if report.action == "kept" and report.reason:
            return [
                f"review reconcile 未恢复/未订阅（PR #{report.pr_number}，status={report.loop_status}）：{report.reason}",
                f'只读查看: python3 "${{CLAUDE_PLUGIN_ROOT}}/cli.py" review status {report.pr_number} --root {report.worktree} --session-id {report.session_id}',
            ]
        return []
