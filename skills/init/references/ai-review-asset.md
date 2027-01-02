# AI review 资产深入契约（claude-review.yml）

本文件是 `../SKILL.md`「AI review 资产与订阅要点」的补充 reference：给出插件渲染进目标仓库的 `.github/workflows/claude-review.yml` 的精确结构。事实单一来源是插件模板 `assets/workflows/claude-review.yml` 与 `adapters/ci_assets.py` 的 `CiAssetCatalog`；修改插件资产时改这两处，改本文同步核对。

## 渲染坐标与版本标记（`adapters/ci_assets.py`）

- `AI_REVIEW_ACTION_REPO = "ACautomata/claude-code-action"`，`AI_REVIEW_ACTION_SHA = "fb9c25445318639cc4eb251e68a7f5ce141b6766"`（v2.1.0，固定 40 位 commit SHA 的个人 fork，有意替代浮动 tag）。
- `CHECKOUT_ACTION_REPO = "actions/checkout"`，`CHECKOUT_ACTION_SHA = "de0fac2e4500dabe0009e67214ff5f5447ce83dd"`（v6.0.2，`fetch-depth: 0`）。
- 模型与端点默认值常量：`DEFAULT_REVIEW_MODEL = "glm-5.4[1m]"`、`FAST_REVIEW_MODEL = "glm-5.3-flash[1m]"`、`DEFAULT_ANTHROPIC_BASE_URL = "https://open.bigmodel.cn/api/anthropic"`、`DEFAULT_REVIEW_MAX_TURNS = "100"`、`DEFAULT_REVIEW_RATE_LIMIT_MAX_WAIT_SECONDS = "300"`。
- 文件首行嵌入版本注释标记 `# sagittarius-ai-review-asset-version: 5`（`AI_REVIEW_ASSET_VERSION = "5"`），供 `doctor` 等本地只读探测识别资产版本线索。
- `init` 的远端新鲜度与默认分支回流判断用 `branch_file_content`（contents API 读取 base64 正文）与 `render_ai_review_workflow()` 结果做**逐字节比较**，不靠版本标记或文件存在性猜测。

## 触发、并发、权限与 job 名称

- 触发事件（无 `branches`、无 `paths` 过滤，绝不用高权限 PR 触发器）：
  - `pull_request`：`[opened, synchronize, reopened, ready_for_review]`
  - `issue_comment`：`[created]`（GitHub 只在仓库默认分支执行 `issue_comment` workflow）
- `concurrency.group`：`claude-review-${{ github.event.pull_request.number || github.event.issue.number }}`，`cancel-in-progress: false`（同一 PR 串行，不互相取消导致 sticky Ledger 竞争）。
- 顶层 `permissions` 精确为 `contents: read`、`pull-requests: write`、`issues: write`（无 `id-token`、无 OIDC/App token 交换）。
- `jobs.review.name: AI review`：job 显示名同时是 GitHub Actions check 的 context，必须与 `protect-main-develop` ruleset 的 `required_status_checks` 条目 `{ "context": "AI review", "integration_id": 15368 }` 精确一致（与 `git-flow` 并列，两者同为必需检查）。
- `jobs.review.runs-on: ubuntu-latest`；**无 job 级 `if`**——job 级跳过不会报告必需检查，init PR 的豁免放在 `preflight` 步骤内完成（输出 `review_status=skipped: init-exempt` 并以 `exit 0` 绿勾结束）。普通 draft PR 由固定 Action 内部 skip 并 exit 0（draft 不可合并，标记 ready 会重新触发评审）；非 draft PR 的 `pull_request` 事件即使 Action 返回 `skipped` exit 0，也由 `verdict` 步骤按 Review Ledger 判定（见下），未在当前 head 收敛即红叉。
- `review_mode: enforce`：open Important 未通过时 Action 以 verdict `fail`/`escalated` exit 1，`AI review` 必需检查红叉、PR 不能合并。
- `verdict` 步骤的 skipped 门控：非 draft PR 的 `pull_request` 事件里，Action 返回 `skipped` 时只有 `steps.review.outputs.review_ledger` 的 `status == converged` 且 `last_reviewed_head_sha` 等于 `github.event.pull_request.head.sha` 才 exit 0；否则发 `::error title=AI review not passed (not converged for current head)`、写 `### AI Review Not Passed (not converged for current head)` summary 并 `exit 1`，堵住 `unsubscribed` push、未收敛 head 重跑、`escalated`/`converged` 后新提交、stop 后 stale/空 ledger 的 skip→绿漏洞。draft PR 保持跳过绿勾；`issue_comment` 事件不挂 PR head 检查，沿用 Action 退出码；未知非 pass verdict 也失败关闭。

## job `env` 全量映射

job `env` 从 `secrets.ANTHROPIC_API_KEY` 同时映射 `ANTHROPIC_API_KEY` 与 `ANTHROPIC_AUTH_TOKEN`（Action 输入 `anthropic_api_key` 也只传 `${{ secrets.ANTHROPIC_API_KEY }}`）。模型与端点解析表达式（组织变量对仓库可见时 `vars.*` 自动读取，仓库同名变量覆盖组织变量；无自动模型回退）：

| env 键 | 表达式 / 值 |
| --- | --- |
| `ANTHROPIC_BASE_URL` | `${{ vars.SAGITTARIUS_ANTHROPIC_BASE_URL \|\| vars.ANTHROPIC_BASE_URL \|\| 'https://open.bigmodel.cn/api/anthropic' }}` |
| `ANTHROPIC_MODEL`、`ANTHROPIC_DEFAULT_OPUS_MODEL`、`ANTHROPIC_DEFAULT_FABLE_MODEL` | `${{ vars.SAGITTARIUS_REVIEW_MODEL \|\| 'glm-5.4[1m]' }}` |
| `ANTHROPIC_DEFAULT_SONNET_MODEL`、`ANTHROPIC_DEFAULT_HAIKU_MODEL`、`CLAUDE_CODE_AUTO_MODE_MODEL` | `${{ vars.SAGITTARIUS_FAST_REVIEW_MODEL \|\| 'glm-5.3-flash[1m]' }}` |
| `CLAUDE_CODE_AUTO_MODE_SERVER` | `"0"`（固定 Action 的 `action.yml`/`base-action/action.yml` 从 job env 显式转发） |

其余 job `env` 常量：`CLAUDE_CODE_AUTO_COMPACT_WINDOW: "512000"`、`CLAUDE_CODE_MAX_CONTEXT_TOKENS: "1000000"`、`API_TIMEOUT_MS: "3000000"`、`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1"`。

`CLAUDE_CODE_AUTO_MODE_SERVER: "0"` 的出处与边界：固定 Action 自带 GLM `claude-review.yml`/`review-smoke.yml` 及 `action.yml` 注释同样采用该配置；上游将其标注为临时兼容开关（固定 Action 注释与官方 env-vars 文档注明 2027-02-16 起生命周期限制）。它把 `--permission-mode auto` 的安全判定交给客户端分类器（`CLAUDE_CODE_AUTO_MODE_MODEL`），不关闭权限检查，保持只读 `--allowedTools` 白名单与 `--disallowedTools` 拒绝列表，绝不使用 `bypassPermissions`/`acceptEdits` 或吞掉 `auto_mode_unchecked` 错误。`secrets.ANTHROPIC_API_KEY` 在 job `env` 同时映射 `ANTHROPIC_API_KEY` 与 `ANTHROPIC_AUTH_TOKEN`（Action 输入 `anthropic_api_key` 只传 `${{ secrets.ANTHROPIC_API_KEY }}`，另有 `github_token: ${{ secrets.GITHUB_TOKEN }}`），Action 输入只传 review 配置与 `claude_args`，不传其他插件/marketplace。

## Steps 与精确条件

1. **Checkout repository**：`actions/checkout@<固定SHA>`，`with.ref: ${{ github.event.pull_request.head.sha || github.event.repository.default_branch }}`，`fetch-depth: 0`。
2. **Preflight AI review configuration**（`id: preflight`，无单独 `if`，job 无 `if`）：
   - step `env`（`run` 脚本内只用 shell 变量、不直接插 `${{`）：
     - `EVENT_NAME: ${{ github.event_name }}`
     - `HEAD_REPO_FULL_NAME: ${{ github.event.pull_request.head.repo.full_name }}`
     - `REPO_FULL_NAME: ${{ github.repository }}`
     - `HEAD_BRANCH: ${{ github.event.pull_request.head.ref }}`
     - `PR_BODY: ${{ github.event.pull_request.body }}`
     - `ISSUE_BODY: ${{ github.event.issue.body }}`
   - 分支 1（fork 优先于 init 豁免与 secret 检查）：当 `EVENT_NAME == "pull_request"` 且 `HEAD_REPO_FULL_NAME` 非空且 `!= REPO_FULL_NAME` 时：写 `review_status=skipped: fork-refused` 到 `$GITHUB_OUTPUT`；发 `::notice title=AI review skipped (fork-refused)::...`；写 `$GITHUB_STEP_SUMMARY`（标题 `## AI Review Status: skipped: fork-refused`，声明评审未运行、是正常跳过而非评审通过也非缺 secret 错误、不加订阅 label、不调用模型）；`exit 0`。fork 判定先于 init 豁免，带 init 标记的 fork PR 仍被拒绝。
   - 分支 2（init PR 豁免，在 fork 之后、缺 secret 之前）：当 `HEAD_BRANCH` 匹配 `feature/issue-*-init`，或 `PR_BODY` / `ISSUE_BODY` 含精确标记 `<!-- sagittarius-init -->` 时：写 `review_status=skipped: init-exempt` 到 `$GITHUB_OUTPUT`；发 `::notice title=AI review skipped (init-exempt)::...`；写 `$GITHUB_STEP_SUMMARY`（标题 `## AI Review Status: skipped: init-exempt`，声明这是 init PR 豁免、未调用模型、不创建 inline 线程、**不是评审通过**）；`exit 0`。即使缺 secret 也走此分支，因而 init PR 的必需 `AI review` 检查始终绿勾且不阻塞 init 自己的合并。
   - 分支 3（非 fork 或 `issue_comment` 缺 secret）：当 `${ANTHROPIC_API_KEY:-}` 为空时：写 `review_status=disabled: secret-missing` 到 `$GITHUB_OUTPUT`；发 `::error title=AI review disabled (secret-missing)::...`；写 `$GITHUB_STEP_SUMMARY`（声明未运行、有意不绿、指引到 Settings → Secrets and variables → Actions 配 secret 后重跑 `init` 清本地标记并重跑 workflow）；`exit 1`。
   - 否则写 `review_status=ready` 到 `$GITHUB_OUTPUT`。
   - job `outputs.review_status` 透出为 `${{ steps.preflight.outputs.review_status }}`；job 同时透出 `review_verdict: ${{ steps.review.outputs.review_verdict }}` 与 `review_rate_limit: ${{ steps.review.outputs.review_rate_limit }}`。
3. **Ensure subscription label exists**（`id: label`）：
   - `if: ${{ always() && (github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository) && steps.preflight.outputs.review_status != 'skipped: init-exempt' }}`（自定义 `if` 在 GitHub Actions 中默认带 `success()`，显式 `always()` 保证 preflight `exit 1` 后仍执行；fork `pull_request` 与 fork 上下文不匹配项不执行，避免 fork 只读 `GITHUB_TOKEN` 写权限问题；init-exempt 跳过以保留旧行为——init PR 不写仓库 label）。
   - `env`: `GH_TOKEN: ${{ github.token }}`、`SUBSCRIPTION_LABEL: claude-review:auto`；`run` 只有 `gh label create "$SUBSCRIPTION_LABEL" --repo "$GITHUB_REPOSITORY" --color "1f6feb" --description "Opt in to Sagittarius automatic incremental AI review on push" --force`——只建仓库 label，绝不给 PR/issue 加 label。
4. **Run read-only AI review**（`id: review`）：
   - `if: ${{ env.ANTHROPIC_API_KEY != '' && steps.preflight.outputs.review_status == 'ready' }}`（模型步骤级门控，不引用 `secrets`；fork-refused、init-exempt、secret-missing 均不调用模型）。
   - `uses: ACautomata/claude-code-action@fb9c25445318639cc4eb251e68a7f5ce141b6766`，`with` 完整参数：
     - `anthropic_api_key: ${{ secrets.ANTHROPIC_API_KEY }}`、`github_token: ${{ secrets.GITHUB_TOKEN }}`（无其他第三方 marketplace/plugin 输入）
     - `review: true`、`review_mode: enforce`、`review_post_inline: true`
     - `review_max_rounds: "3"`、`review_max_nits: "5"`、`review_max_turns: "100"`（单次运行 turn 预算；review 模式剥离/覆盖 `claude_args` 中 `--max-turns`，替代会截断多轮审查的默认 30）
     - `review_rate_limit_max_wait_seconds: "300"`（v2.1.0 provider HTTP 429 短重置窗口的 job 内重试预算，按 `Retry-After`/重置时间重试；`0` 关闭 job 内重试，长窗口直接失败不睡眠；非法值属于 fatal configuration error）
     - `review_subscription_label: "claude-review:auto"`
     - `allow_fork_prs: "false"`、`restrict_untrusted_prs: "true"`
     - `claude_args: --permission-mode auto --model "${{ vars.SAGITTARIUS_REVIEW_MODEL || 'glm-5.4[1m]' }}"`（模板内带 YAML 双引号包裹，shell 展开后传 `--permission-mode auto --model "<模型>"`）
5. **Summarize review verdict and subscription entry**（`id: verdict`）：
   - `if: ${{ always() && env.ANTHROPIC_API_KEY != '' && steps.preflight.outputs.review_status == 'ready' }}`（仅在 preflight `ready` 时运行；fork-refused、init-exempt、缺 secret 均不跑 verdict，避免把未评审写成 verdict；secret 存在且 ready 时无论 review 成功/失败/跳过都写摘要）。
   - step `env`：`REVIEW_VERDICT: ${{ steps.review.outputs.review_verdict }}`、`REVIEW_RATE_LIMIT: ${{ steps.review.outputs.review_rate_limit }}`、`REVIEW_CONCLUSION: ${{ steps.review.outputs.conclusion }}`、`REVIEW_STEP_OUTCOME: ${{ steps.review.outcome }}`、`REVIEW_IMPORTANT_COUNT: ${{ steps.review.outputs.review_important_count }}`、`REVIEW_LEDGER: ${{ steps.review.outputs.review_ledger }}`、`EVENT_NAME: ${{ github.event_name }}`、`PR_HEAD_SHA: ${{ github.event.pull_request.head.sha }}`、`PR_DRAFT: ${{ github.event.pull_request.draft }}`、`DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}`、`ACTION_DOC_URL: https://github.com/ACAutomata/claude-code-action/blob/fb9c25445318639cc4eb251e68a7f5ce141b6766/docs/code-review.md`。
   - 摘要内容：`review_verdict`、权威收敛来源声明（`claude-review-summary:v1` sticky Review Ledger，而非 workflow 绿勾）、三种订阅入口（label 变更本身不立即触发评审、`review attach`/`review stop`、评论命令要求 `write/maintain/admin` 权限）；`REVIEW_RATE_LIMIT` 非空时把 `review_rate_limit: <紧凑 JSON>` 写进 summary。`review_verdict == skipped` 时额外发 `::notice` 并在 summary 写默认分支路径提示（`@claude review always`/`@claude review stop` 待 `develop` 回流 `$DEFAULT_BRANCH` 后才执行新版命令 workflow，期间用 label 或本地 `review attach`/`review stop`）。
   - `fail` / `escalated` 分支（在限流分支之后、通用 error 之前）：`review_mode: enforce` 下 open Important 未通过（Action 以 `fail` 或 `escalated` exit 1）时，输出 `::error title=AI review failed (not a pass)::...`、写 `### AI Review Failed (not a pass)` summary 说明 open Important 仍未通过、`AI review` 必需检查红叉阻塞合并，并 `exit 1`；不落入通用 error 分支，避免误报为评审错误。
   - 限流分支（先于 `fail`/通用 error 判定）：`verdict == "rate_limited"` 是 v2.1.0 的模型服务商 HTTP 429/额度耗尽判定，零 GitHub 写入、不改 Review Ledger/轮次/finding 计数、不消耗轮次上限；模板输出 `::error title=AI review rate limited (not a pass)::...`（带 `review_rate_limit`）、写 `### AI Review Rate Limited (not a pass)` summary（含 `review_rate_limit` 紧凑 JSON 与「不是评审结果、不要当作 converged/通过」说明）并 `exit 1`，不落入通用 error 分支掩盖限流信息。
   - 失败兜底：当 `verdict == "error"` 或 `REVIEW_CONCLUSION == "failure"` 或 `REVIEW_STEP_OUTCOME == "failure"`（且非 `rate_limited`、非 `fail`/`escalated`）时，输出 `::error title=AI review error (not a pass)::...`、写 `### AI Review Error (not a pass)` summary 并 `exit 1`。正常 `skipped` 不进入该分支。
   - skipped ledger 门控（在失败兜底之后）：`verdict == "skipped"` 且 `EVENT_NAME == "pull_request"` 且 `PR_DRAFT != "true"` 时，用内嵌 python3 解析 `REVIEW_LEDGER` JSON，仅当 `status == "converged"` 且 `last_reviewed_head_sha == PR_HEAD_SHA` 才 exit 0；否则输出 `::error title=AI review not passed (not converged for current head)::...`、写 `### AI Review Not Passed (not converged for current head)` summary 并 `exit 1`（空/损坏/非对象 ledger 一律失败关闭）；draft 和 `issue_comment` 事件直接 exit 0。其后未知非 pass verdict 也输出 `::error title=AI review not passed (unknown verdict)` 并 `exit 1`，正常 `pass` 结束。

## 供应链残余信任面与镜像切换缝（补充细节）

- 固定 Action SHA 固定的是仓库内 git 树，不固定 runner 上运行时下载/解析的外部内容：
  1. `bun install --production` 不带 `--frozen-lockfile`，传递依赖解析仍受运行时 registry 状态影响。
  2. Action 通过在线 `curl` 下载 `install.sh` 并执行（`| bash` 模式），安装脚本内容不在固定 git commit 内。
  3. GitHub 托管 runner 与 `ubuntu-latest` 镜像本身在信任边界内。
- 不做 vendor、不自建 fork/镜像仓同步；未来切组织自有镜像只改 `adapters/ci_assets.py` 中 `CiAssetCatalog` 的集中坐标/SHA 常量（必要时连同默认模型与 `AI_REVIEW_ASSET_VERSION` 一起升版本标记），渲染字节变化即可由 `init` 通过正常合规升级 PR 收敛到 `develop` 并提示回流默认分支，无需改 inner review-loop 领域规则或 ports。

## 本地缺 secret 禁用标记只读复用端口

`init` 预检在本地通过 `secret_gate.set_secret_disabled(repo, not secret_present)`（flock + 原子写 `CLAUDE_PLUGIN_DATA/ai-review-secret-gate.json`）维护按仓库禁用标记，远端 workflow preflight 不直接写用户本地文件。

- 端口定义：`SecretGateStore`（`bootstrap/repository.py` 的 Protocol）；实现通过 `FileSecretGateStore.from_environment()`（`adapters/secret_gate.py`）获取。
- 只读接口：`is_secret_disabled(repo) -> bool` 与 `disable_reason(repo) -> str | None`（禁用时返回 `"secret-missing"`，否则 `None`）。查询不创建文件、不联网、不读 secret 值或本机 Anthropic 凭证，供本地 hook、`doctor` 与评审循环 `attach`/`resume` 共用。
