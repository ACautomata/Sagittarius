# Review loop 深入契约（Sagittarius）

本文件是 `../SKILL.md`「PR 评审循环四命令」的补充 reference：只在执行 `attach`/`resume`、处理后台唤醒、排查订阅或 Ledger 状态不一致时按需读取。所有命令均通过 `python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review <subcommand>` 调用，不手工编辑 `CLAUDE_PLUGIN_DATA` 下的状态或锁文件。

## 选择器、公共参数与退出码细则

- 选择器 `selector`：完整 PR URL（`https://github.com/<owner>/<repo>/pull/<N>`，允许末尾 `/`）或正整数编号（`[1-9][0-9]*`）。
- `--root`：目标 worktree/仓库路径（默认当前工作目录）；`--session-id`：根 session id（默认读 `CLAUDE_SESSION_ID`/`CLAUDE_CODE_SESSION_ID`）；`attach` 另接受可选 `--agent-id`（仅作审计记录，归属与单槽位均按根 `session_id` 归并）。
- 退出码 `0`：操作或状态查询成功（`status` 在循环 `paused` 或未接管时也返回 0）；`1`：`gh` 认证/权限失败、写前门禁拒绝（`attach`/`resume`）、label 移除未确认（`stop`）、选择器省略时找不到对应循环（`stop`/`resume`）、远端业务/API 失败或本地状态文件损坏（损坏文件只报告、绝不覆盖）；`2`：参数非法、PR 选择器不合法、`attach` 缺选择器、`attach`/`prepare` 缺有效 `--session-id`（含环境变量）、`--root` 不存在或不在 git 仓库内。所有输出经过 secret redaction，不回显 token。

## 自动登记边界与 `attach` 预检/订阅细节

### 自动登记（`PostToolUse` matcher `Bash`）

- `hooks/hooks.json` 中 `hooks/prreview.py` 配 `asyncRewake: true`、`timeout: 600`（无 `async: true`、无 `Stop` hook）。
- 只识别 Bash 工具内退出码为 0 的**直接 `gh pr create` 简单命令**（经 `ShellCommandParser` 解析，支持 `-R`/`--repo`、`cd` 路径与 `env`/变量赋值前缀；不做子串匹配，因此 `echo "gh pr create ..."`、注释、`gh api ... pulls`、shell 函数/别名与包装脚本均不触发）。hook 从 stdout 提取一个严格 PR URL 并用只读 `gh pr view` 交叉核对。
- 子代理 Bash 调用携带根 `session_id`（`agent_id` 只记审计），一个根 session 最多持有一个循环槽位。已有活跃/暂停非终态循环时，第二个自动检测到的 PR 不抢占现有循环（hook `exit 0` 并给非阻塞提示建议 `attach`）。
- PR 带 `feature/issue-*-init` 分支或 `<!-- sagittarius-init -->` 正文（init PR），或本地 `secret-missing` 标记置位时，自动登记直接 `exit 0`、零远端订阅写。

### `review attach` 写前校验与订阅闭环

任何写操作前全部通过的只读门禁（失败退出 1 列出全部原因，零代码改动、零远端写、零本地状态写）：

1. `gh` 认证与仓库 collaborator 权限可读；仓库存在 `ANTHROPIC_API_KEY` 的 `secret-missing` 本地禁用标记时拒绝并提示先配 secret 后跑 `init`。
2. 目标 PR 同仓库非 fork、`state == OPEN`，非 init PR（排除 `feature/issue-*-init` 分支或 `<!-- sagittarius-init -->` 正文）。
3. 分支映射核实：非 detached HEAD，当前分支属于 PR head 映射；本地 `worktree-*`/`worktree/*` 分支须有同源推送证据（`origin` 上游 `refs/heads/<pr-head>` 加匹配的 remote-tracking SHA），绝不靠名字猜测。工作区干净且本地 `HEAD == 远端 headRefOid`。

通过后在 flock 独占下原子 `save_batch`：本会话其他活跃循环（`pending`/`watching`/`fixing`）转为 `paused(superseded-by-attach)`（撤销租约并递增 generation，**旧远端 label 不动**，输出提醒旧远端订阅可能仍在计费）。

- Draft PR 只登记 `pending`（零评论、零 label、零 watcher）。
- 非 draft PR 走共享 `EnsureReviewSubscription`：以用户自己的 `gh` 身份发一次精确单行 `@claude review always`（由持久化 `subscription_requested` 标记保证意图存续期间不重发），在有界 `Clock`/`Sleeper` 窗口内只读观察 `claude-review:auto` label，未观察到则直接用 PR label API 兜底添加（避免未定义 label 的 `addLabels` 422）。随后返回 `watching` 并打印后续有界 `review wait` 入口。
- 评论作者缺 `write`/`maintain`/`admin` 角色或评论/label 写入返回 HTTP 403 时转 `paused(command-permission-denied)`，不做重试风暴。`attach` 与 `stop` 均不关闭/合并 PR、不删分支、不 reset/revert/stash、不改代码、不 resolve/dismiss 线程。

## `review stop` 与生命周期/费用细节

### `stop` 执行顺序与 Ledger 同步

1. 先在 store 锁内停本地（撤销租约、递增 generation、置 `stopped` 保留审计记录、释放 session 槽位）。
2. 发一次精确单行 `@claude review stop` 顶层评论。
3. 通过有界只读观察 + label 移除 API 兜底确认 `claude-review:auto` 已不存在。

label 确认移除即退出 `0`（即使 Action sticky Ledger 仍显示 `active`），并明确输出区分状态的一行：

`label 已移除、远端增量复审已停止；Ledger 状态文本待命令 workflow 在默认分支可用后同步为 unsubscribed`

原因：`pull_request` 评审用 PR/`develop` 上的 workflow，而 `issue_comment` 命令只在仓库默认分支执行；label 是 PR 元数据立即生效，Action 的 `synchronize` 复审同时要求 Ledger 状态可跑且 label 存在。`issue_comment` 消费命令后 Ledger 才变为 `unsubscribed`。label 移除无法确认或 auth/远端/本地状态损坏时退出 `1`。

### 会话与 PR 生命周期

- `SessionEnd`（`hooks/sessionend.py`，普通 command、`timeout: 30`）把本会话非终态循环置 `paused(session-closed)` 并撤销 watcher 租约（后台等待进程下次醒来即 `exit 0`），内部错误 fail-open 退出 `0`；**绝不发 `@claude review stop`、绝不删 label**。
- `SESSION_CLOSED_COST_NOTICE` 原文（`SessionEnd` systemMessage 与 `review status` 共用）：
  > 本地自动化已暂停，远端评审订阅仍保留，后续推送仍可能产生 Anthropic API 费用；如需彻底停止请用 `review stop` 或在 GitHub 评论 `@claude review stop`
- ready → draft 转 `paused(converted-to-draft)`（停止本地等待/修复/推送，**不发远端 stop、不删 label**；即使重新 ready 也需显式 `resume` 才离开暂停）。PR `closed`/`merged` 进入终态 `closed`/`merged`（释放槽位；插件绝不代关/代合 PR）；`reopened` 不自动复活终态循环。`converged` 也是终态，之后用户再 push 不会自动恢复修复，需显式 `resume`/`attach`。

## `review resume` 完整门禁与评论规则

### `ResumePolicy.evaluate_gate` 校验项（任一失败零远端写、保持原 `paused` 字节不变、退出 1 列出全部失败）

- 存在本会话可恢复循环记录且 `session_id` 匹配、状态允许 `can_resume`、当前 session 槽位未被其他活跃循环占用（被占时先 `attach` 切换或停止另一循环）。
- `gh` 认证可用且当前用户具 `write`/`maintain`/`admin` 评论/label 权限。
- 无 `secret-missing` 本地禁用标记：`secret-missing` 暂停必须先在 GitHub 配好 secret 并重跑 `init` 清除标记，`resume` 不绕过。
- `--root` 解析路径与循环记录的 `worktree`（及 `repo_root`）一致；工作区完全干净（含 staged/unstaged/untracked；绝不自动 `git stash`/`checkout -- .`/`reset --hard`，提示用户先处理干净）。**例外**：循环为 `paused(verification-failed)` 时允许保留未提交现场（dirty 不再构成失败项，只记为说明），因为该暂停的显式 `resume` 是验证重试路径。
- PR 远端详情读取成功，本地 origin 与 PR 仓库均等于循环绑定仓库；PR head 分支未变且当前本地分支非 detached、属于循环记录分支并通过映射检查（`worktree-*` 同样需同源上游证据）。
- **本地 `HEAD == 远端 headRefOid`**（不一致即拒绝）。
- 无未解决人工 `CHANGES_REQUESTED`/代码修改要求/异议/歧义评论；无合并冲突（`merge-conflict`）或落后 base 需 rebase（`needs-rebase`，绝不自动 merge base 或 rebase）；Ledger `round`/`status` 允许继续（关闭后重开的 PR 过检后可允许）。
- 通过后若当前 head 与暂停前不同则重置该 head 的累计 30 分钟计时、Ledger 游标与已通知暂停去重标记；`review-standard-changed` 通过时写入新评审标准快照。成功进入 `watching` 并打印/进入共享 `review wait`。

### `paused(verification-failed)` 显式 resume 重试（零远端写）

- 仅当循环 `status == paused` 且 `pause_reason == verification-failed` 时，门禁通过后不修补 label、不发任何远端评论/label、不触发评审（零远端写），直接 `resume_to_fixing` 回到 `fixing` 并清除 `pause_reason`/`notified_pause_reason`、撤销租约、更新 `updated_at`，`save_batch` 保存。
- 恢复报告 `resumed_fixing=true`，输出改为 `review verify` 重跑入口与重试说明（不打印误导性的 `review wait` 入口）；提示保留未提交现场，可先调大 `SAGITTARIUS_VERIFY_PER_COMMAND_TIMEOUT_SECONDS` / `SAGITTARIUS_VERIFY_TOTAL_TIMEOUT_SECONDS` 预算或继续改码后重跑 `review verify`。
- 其他所有门禁（认证/权限、secret 禁用、slot、worktree、分支映射、`HEAD == 远端 headRefOid`、PR open/非 draft、merge/rebase、人工阻塞、Ledger 轮次、快照）保持原样；其他 pause reason 的 dirty 仍按 `dirty-worktree` 拒绝。

### 恢复时的 label 与远端评论规则

- 非 `escalated`：先恢复 `claude-review:auto` label（优先一次 `@claude review always` + 有界 label 观察，再 label API 兜底）。随后仅当 Ledger `status == unsubscribed`、当前 head 尚未被 Ledger 评审过、或 Ledger 处于 `converged` 等会让 `synchronize`/`same-head` 跳过的状态时，发**一次**精确单行 `@claude review` 触发全量评审并延续原 `round`（`same-head` 下只发 label-only `always` 不会把 `unsubscribed` 翻回 `active`）。若 Ledger 已 `active`、label 已在且当前 head 已有待审新 Ledger 或正在等待，则零评论直接恢复本地 `watching`。
- 显式 `resume` 命中 `escalated`（远端 Ledger `escalated` 或本地 `pause_reason == escalated`）：先恢复 label（需要时一次 `@claude review always` 加核实/兜底），再发一次精确单行 `@claude review`；固定版本 Action 的命令处理会把 `escalated` Ledger 重置为 `active` 且 `round` 从 1 开始并跑全量评审。本地同步清 pause reason、写新评审标准快照、回 `watching`。
- 永不自动逆转：外部移除 `claude-review:auto`、远端 `@claude review stop`、或非本地 `stop` 导致的 `unsubscribed` 会转 `external-unsubscribe`/`remote-stop`，绝不补回 label 或重发 `@claude review always`。远端评审 `error` 转 `paused(remote-review-error)` 并保留诊断 URL，不重发 `@claude review`（避免重复计费）。远端评审 `review_verdict: rate_limited`（模型服务商 HTTP 429/额度耗尽，v2.1.0 新 verdict）单独归类为 `paused(remote-rate-limited)` 而非 `remote-review-error`：从 Ledger `verdict`、sticky 文本（`review_verdict: rate_limited`、`**Verdict:** \`rate_limited\`` 等）或 `review_rate_limit` JSON/摘要字段提取 provider/status/reset 详情，不消耗评审轮次、不视为通过或收敛、绝不自动重发；等待重置窗口后显式 `resume` 会发一次精确 `@claude review` 重试同一轮（即使当前 head 的 Ledger 仍为 `active`）。

## `reconcile` 与评审标准快照

- `review reconcile [PR] [--root <worktree>] [--session-id <id>] [--no-wait]` 只做两类轻量收敛：节流推进 draft `pending` → ready 的自动订阅；严格上下文对齐的 `session-closed` 自动恢复（核对仓库/worktree 路径、分支映射、`本地 HEAD == 远端 headRefOid == 记录 head`、label 存在、Ledger 非 `unsubscribed`/`escalated`、评审标准快照一致）。SessionStart 对 `session-closed` 只读本地状态（零网络）并注入有界恢复提示，不盲目重启 watcher。其他 pause reason 一律不自动恢复。
- 评审标准快照为 `{action_sha, review_model, rules_fingerprint}`：固定 Action SHA、`SAGITTARIUS_REVIEW_MODEL` 变量或默认模型（`glm-5.4[1m]`）、base 分支（或回退默认分支）`REVIEW.md` 内容 hash（缺失记 `absent`；**绝不用 Ledger `review_rules_sha`**——那是分支提交 SHA，普通 base 提交会造成误报）。快照漂移转 `paused(review-standard-changed)`；纯本地 watcher/轮询/store 代码更新不改这三个字段。

## `review wait` 单飞、租约 fencing 与唤醒协议

- **预算与退避**：单段内部预算至多 **540s**（低于 hook 600s `timeout`，留出游标持久化与租约交接余量）；轮询 `10 → 20 → 30` 秒退避（×2，上限 30s）。对当前追踪的 `head_sha` **累计 30 分钟**（1800s）无该 head 的新有效 Ledger 转 `paused(review-timeout)`（撤销租约、只通知一次；仅显式 `resume` 重启计时）。轮询同时识别模型服务商限流信号（Ledger `verdict` 或 sticky 文本中的 `review_verdict: rate_limited` 及 `review_rate_limit` 详情）并转 `paused(remote-rate-limited)`（可重试的服务商限流，不落入通用 `remote-review-error`）。
- **单飞与 fencing**：按 `(session_id, PR)` 锁 + 租约 ID/generation 栅栏保证并发等待只有一个活跃 waiter（其余立即静默 `exit 0`）；`stop`、`attach` 接管、`SessionEnd` 或更新租约会撤销旧 generation，旧 sleeper 下次醒来即 `exit 0`。续等传 `--wait-generation <N>`；session 关闭、循环已暂停/被取代或 generation 过期时 `review wait` 立即 `exit 0` 空跑。
- **严格 `exit 2` 唤醒四类**（stderr 自包含下一步指令）：
  1. 当前 head 新有效 Ledger 含 open Important（附 PR、head SHA、round、Important 摘要与精确 `review prepare` 命令）；
  2. 当前 head Ledger `converged`（置终态 `converged`、撤销租约、通知一次并停等）或 `escalated`（转 `paused(escalated)`、通知一次、不自动重置）；
  3. 某 `paused` reason 的**首次**通知（游标/暂停标记去重，同一原因不重复唤醒）；
  4. 540s 段自然到期且 30 分钟预算未耗尽（stderr 给出精确 `review wait ... --wait-generation <next_gen>` 续等命令，原样执行；续等消耗 **0** 评审轮次）。
- **静默 `exit 0` 的典型情形**：无关 Bash 命令、重放的 `tool_use_id`（有界去重持久化）、重复 PR/head/游标观察、过期 head 的评审（`过期评审` 绝不驱动修复）、未变化的 Ledger 轮次、已通知过的暂停、已暂停/终态循环、过期 generation。直接 CLI 调 `review wait` 时本地/用法/port 读取错误返回退出码 `1` 及脱敏诊断（PostToolUse hook 包装层把内部错误映射为非阻塞 `0`）。

## `review verify` 预算、Makefile 去重与失败诊断

- 验证预算默认单命令 **180s**、总计 **600s**；`SAGITTARIUS_VERIFY_PER_COMMAND_TIMEOUT_SECONDS` 与 `SAGITTARIUS_VERIFY_TOTAL_TIMEOUT_SECONDS` 可调（常量定义在 `VerificationPolicy`，缺失/空白用默认值；非数字、NaN/inf、`<= 0` 报 `review <cmd> 参数错误` 并以退出码 `2` 结束，无 traceback）。`prepare`/`verify`/`publish` 共用同一加载后的策略。
- Makefile 规则行解析目标前置依赖（跳过 recipe、`#` 注释与含 `$`/`=`/`%`/`|` 或以 `.` 开头的 token；同目标多规则合并去重保序）；若已选目标 `t` 落在另一已选目标 `s` 的传递依赖闭包内且 `s` 不在 `t` 的闭包内（防环），则 `t` 冗余不再运行（如 `check: lint gitflow-selfcheck test` 只跑 `make check`），独立目标保留。
- 验证失败诊断区分三类：真实非零失败（命令、退出码、尾部摘要，可继续改码或 `review resume` 回 fixing 重试）；单命令超时（命令 argv、生效单命令预算值、退出码 124）；总预算耗尽（`budget_exhausted`：生效总预算值与该命令未启动）。超时类提示两个环境变量名与当前生效值，并提示调大预算后显式 `review resume <PR> --root <worktree> --session-id <id>` 回到 fixing 再重跑 `review verify`。未提交现场原样保留，绝不自动丢弃/checkout/git stash，零提交零推送。

## 评审循环不可协商边界（model/use case 与 hook 强制执行）

- 不自动合并、不开启 auto-merge、不自动关闭 PR；`protect-main-develop` 要求 `git-flow` 与 `AI review` 两个必需检查，本循环绝不弱化或改写 rulesets 绕过 AI review。
- 不自动修复普通 CI（`普通 CI`）失败、人工意见、图像/截图/设计稿；`Nit`（展示至多 5 条）与 `Pre-existing` 只展示、不阻塞收敛、不触发提交。
- 不处理 fork 或跨仓库 PR（`allow_fork_prs: "false"`、`restrict_untrusted_prs: "true"`；自动检测与 `attach` 均拒绝 fork；命令作者须为 `write`/`maintain`/`admin` 非 bot 身份）。
- 不 `resolve`/`dismiss` 评审线程或评审，不发订阅/停止/恢复精确命令之外的讨论评论（Action 只自行 resolve 确认修复/驳回的自身线程，人工线程不动）。
- 不创建/修改/覆盖 `REVIEW.md`（只读 hash），不写用户/项目/本地 `settings.json`、`CLAUDE.md`、`AGENTS.md` 或 `CLAUDE_PLUGIN_ROOT`。
- 不改写 git 历史：无自动 rebase、无 merge base、无 force push（含 `--force-with-lease`）、无 `git stash` 或丢弃用户改动、无手动删短期分支。
- 可变本地状态只在 `CLAUDE_PLUGIN_DATA`（`review-loops.json` + flock 锁 + 原子 `os.replace`），只存 session/PR/head/Ledger 游标/watcher 租约/pause/snapshot/去重元数据——不存本地 findings 账本、不存本地判定的通过结论。权威 Review Ledger 只认 Action 可信身份（`github-actions[bot]` 或已核实身份）发表的 `<!-- claude-review-summary:v1 -->` 开头 sticky 顶层评论中合法 `claude-review-ledger:v1` base64url JSON 标记（`version=1`）。
