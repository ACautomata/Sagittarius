"""Pure local SessionStart review session recovery guide (zero network, zero writes)."""

from __future__ import annotations

from pathlib import Path

from review.model import (
    CLI_PLUGIN_COMMAND,
    SESSION_CLOSED_COST_NOTICE,
    LoopStatus,
)
from review.repository import LoopStateStore, ReviewGitPort


class ReviewSessionResumeGuide:
    """Reads local loop snapshots only and renders a short non-blocking recovery hint."""

    def __init__(self, store: LoopStateStore, git: ReviewGitPort) -> None:
        self.store = store
        self.git = git

    def section_for(self, session_id: str, cwd: Path) -> str | None:
        clean_session = (session_id or "").strip()
        if not clean_session:
            return None
        try:
            snap = self.store.snapshot()
        except Exception:
            return None
        paused = [
            loop for loop in snap.loops
            if loop.session_id == clean_session and loop.status == LoopStatus.PAUSED
        ]
        if not paused:
            return None
        has_closed = any(loop.pause_reason is not None and loop.pause_reason.value == "session-closed" for loop in paused)
        lines = [
            "## 评审循环会话恢复提示（本地只读，未访问网络，未重启 watcher）",
            f"- 当前根 session 本地有 {len(paused)} 个暂停中的评审循环（session_id={clean_session}）。"
            "SessionStart 仅做本地只读读取：未调用 gh/网络、未写 settings.json 或评审状态文件、未发送订阅或停止评论、未启动后台 watcher 或等待进程。",
        ]
        if has_closed:
            lines.append(
                "- 其中包含 pause_reason=session-closed（上次会话结束清理）：会话恢复后，后续同会话轻量 Bash 核对或公共核对入口 "
                "`review reconcile` 会在仓库根/worktree、当前分支、PR head 分支映射与 headRefOid（本地 HEAD == 远端 headRefOid == 记录 head）"
                "全部对齐、远端订阅 label 仍在、Ledger 非 unsubscribed/escalated、评审标准快照无漂移且无其他暂停原因时自动恢复本地等待并衔接有界等待。"
            )
        lines.extend([
            f"- 费用与远端订阅提示：{SESSION_CLOSED_COST_NOTICE}。",
            "- 其他暂停原因（human-review、review-standard-changed、converted-to-draft、external-unsubscribe、remote-stop、escalated 等）绝不自动恢复；"
            "终态 closed/merged 在 reopened 后不自动复活旧终态，converged 后新 head 推送也不自动重开修复，均须显式 `review resume` 通过全量只读校验。",
            "- 可用命令（需你明确决定后执行，SessionStart 不会代跑）：",
            f"  1. 严格只读查看：`{CLI_PLUGIN_COMMAND} status --root {cwd} --session-id {clean_session}`",
            f"  2. 轻量对齐核对（支持 `--no-wait` 只恢复不进入等待）：`{CLI_PLUGIN_COMMAND} reconcile --root {cwd} --session-id {clean_session} --no-wait`",
        ])
        for loop in paused[:5]:
            reason_txt = loop.pause_reason.value if loop.pause_reason is not None else "paused"
            lines.append(
                f"  - PR #{loop.pr_number}（{reason_txt}）显式恢复：`{CLI_PLUGIN_COMMAND} resume {loop.pr_number} --root {loop.worktree} --session-id {clean_session}`"
            )
        text = "\n".join(lines)
        return text[:2400]
