---
name: init
description: Initialize or align a target repository with Sagittarius Git Flow and the read-only AI review workflow through a feature pull request.
disable-model-invocation: true
---

# /sagittarius:init

仅供用户显式调用的命令类 skill（`disable-model-invocation: true`）：用户输入 `/sagittarius:init` 时执行，模型不主动代调用。SessionStart 自动初始化路径直接运行 `cli.py init`（按注入文本），不经本 skill；本 skill 绝不写用户 `settings.json`（区别于 `/sagittarius:setup`）。

## 执行命令（安全处理 `$ARGUMENTS`）

把 `$ARGUMENTS` 只作文本阅读，识别目标仓库路径、已确认的 `--confirm-master` 意图与可选 `--timeout` 秒数；不把 `$ARGUMENTS` 原文拼接或插值进 shell，只传解析后的独立参数：

1. 默认（当前工作目录 cwd 的 git 根）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init
   ```

2. 指定目标仓库路径（`<仓库路径>` 作单个参数，必要时整体加引号、与 flag 分开）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init --root <仓库路径>
   ```

3. `master` 确认分支（用户明确确认后才加，可与 `--root <仓库路径>` 组合）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init --confirm-master
   ```

`--timeout SECONDS`（默认 600，`>= 1` 整数）限制等待每个必需检查（`git-flow`、`AI review`）的秒数；用户明确给正整数时分两个参数附加。

## 默认分支为 `master` 时（不擅自改名）

- 未带 `--confirm-master` 且远端默认分支为 `master` 时，预检退出 1 并在 stderr 给 `--confirm-master` 提示；绝不把 `master` 改名 `main` 或强建远端 `main`。
- 先停下向用户说明并征得明确确认：
  - `master` 扮演 main 角色：从其最新 commit SHA 建 `develop`，feature PR 仍合入 `develop`。
  - 只映射写入目标仓库的资产：`protect-main-develop` 的 `include` 与 `restrict-branch-creation` 的 `exclude` 中精确 `"refs/heads/main"` 改为 `"refs/heads/master"`（不动 `develop` 等项、不放行 `worktree-*`）；两个 Git Flow workflow `branches: [main, develop]` 改为 `branches: [master, develop]`；`claude-review.yml` 无 `branches` 过滤无需映射。`main` 仓库输出与模板逐字节一致。
  - 插件 `config/gitflow.toml` 与本地 PreToolUse 保护分支仍为 `["main", "develop"]`，不向目标仓库写自定义 `gitflow.toml`。
- 只有用户明确确认后才加 `--confirm-master` 重跑。

## 它会做什么（严格走 `feature/issue-<N>-init` → `develop` PR，9 步幂等可重入）

全程硬边界：绝不直推 `main`/`develop`，绝不传 `--delete-branch`/`--admin`/`--force` 或手动 `git push --delete`，不写用户 settings，不读 secret 值、不读本机 Anthropic 凭证/环境变量/keychain、不向用户索要或代写 API key。

1. **预检**：校验 git 根、GitHub remote、`gh auth status` 与权限（issue/分支/PR/合并需 classic `repo` 或 fine-grained Contents/Issues/Pull requests 写；推 workflow 需 `workflow` scope；rulesets/`delete_branch_on_merge` 需 admin/maintain 或 fine-grained `Administration` 写），失败退出 1 并给权限说明。用只读 `gh secret list --repo <owner/repo> --json name` 只核对 `ANTHROPIC_API_KEY` **名称**是否存在：403 权限失败在预检退出 1（classic `repo`/admin 或 fine-grained `Secrets: Read`），不当成有/无 secret，远端零 mutation。随后按结果在本地 `CLAUDE_PLUGIN_DATA` 幂等更新按仓库 `secret-missing` 禁用标记（本地写）。
2. **develop**：确认默认分支；远端缺 `develop` 时用 GitHub `git/refs` API 从默认分支最新 commit SHA 建 ref（不直推 commit），再 `fetch`。
3. **远端就绪短路 / 子集选择**：只读 contents API 查 `develop` 上两个标准 workflow 存在性与 `claude-review.yml` 正文。两个 workflow 均在且 `claude-review.yml` 与期望渲染逐字节一致时走短路：不建 issue/分支/PR/提交/评论，只同步本地 `develop`、设 `delete_branch_on_merge=false`、幂等收敛 rulesets 后退出 0。否则目标子集 = `develop` 缺失的 Git Flow 文件 + 缺失或字节过旧的 `claude-review.yml`。
4. **issue 与临时 worktree 分支**：优先复用最高编号 OPEN 标记 issue（`<!-- sagittarius-init -->`，编号 `N`），不复用 CLOSED issue 或用 MERGED/CLOSED PR 跳过 PR；无 OPEN 则新建带标记 issue。从最新 `origin/develop` 在临时 worktree 准备 `feature/issue-<N>-init`（不弄脏或切换用户分支）；同源已有 OPEN PR 复用。
5. **写目标文件**：只写并只暂存第 3 步子集。完整首次 init 写 8 个 CI 资产（3 个 workflow：`.github/workflows/git-flow-lint.yml`、`issue-branch-lifecycle.yml`、`.github/workflows/claude-review.yml`，加 `.github/sagittarius/` 下 4 个 `.py` runner 与 `gitflow.toml` 副本，5 个 runner 文件逐字节不变）；仅补/升级 AI review 时只写 `claude-review.yml`。绝不写 `Makefile`、`REVIEW.md`、`.githooks/`、根 `gitflow.toml`/`python-rules.toml`、`AGENTS.md`、`scripts/`、`.claude/settings.json` 或根 `CLAUDE.md`，不改 `core.hooksPath`。
6. **提交 / 推送 / PR**：Conventional Commit 提交并正常 push，开 PR 到 `develop`（正文同时含 `Closes #N` 与 `<!-- sagittarius-init -->`，已有 OPEN PR 复用）。新鲜度只看已合入的 `develop`；升级合入 `develop` 后即使未回流默认分支也立即幂等返回 0（无空 PR），并在摘要提示 `issue_comment` 待回流默认分支后生效（见下节订阅入口）。
7. **等必需 check 并 squash merge**：依次等必需检查 `git-flow` 与 `AI review` 通过（各受 `--timeout` 限）后 `gh pr merge ... --squash`（审批数 0 与线程解决不变）。`claude-review.yml` 的 `review` job 命名为 `AI review`（与 ruleset 必需检查 context 一致）且**无 job 级 `if`**：preflight 在 fork 判定之后、缺 secret 判定之前对 init PR（head 分支 `feature/issue-*-init` 或 PR/issue body 含 `<!-- sagittarius-init -->`）输出 `review_status=skipped: init-exempt`、发 `::notice`、写 summary（明确是 init-PR 豁免而非评审通过）并 `exit 0`；模型步骤仅在 `env.ANTHROPIC_API_KEY != '' && steps.preflight.outputs.review_status == 'ready'` 时运行，label 步骤对 init-exempt 跳过，verdict 仅在 ready 时运行——init PR 零模型调用、零 AI 线程、`AI review` 检查绿勾，不阻塞 init 自己的合并（普通 draft 由 Action 内部 skip exit 0）。
8. **本地生命周期补跑**：准备临时 `origin/develop` 检出，用参数列表子进程运行已落盘的 `python3 <checkout>/.github/sagittarius/lifecycle.py --pr <PR号> --repo <owner/repo> --root <仓库根>`（脚本幂等，非零即失败），结束后清理该临时 worktree。远端短期分支只由生命周期回收。
9. **settings / rulesets / 收尾**：`gh api --input -` 幂等设 `delete_branch_on_merge=false`，按名称幂等建/更 `protect-main-develop`、`restrict-branch-creation`（一致不重写），同步本地 `develop` ref、清理临时 worktree；用户原分支不切换，本地 feature 分支引用有意保留以避免触碰删除保护。

## AI review 资产与订阅要点（汇报与答疑用）

- **交付与只读边界**：`.github/workflows/claude-review.yml` 随 Git Flow 同一合规 PR 交付。固定供应链 `ACautomata/claude-code-action@fb9c25445318639cc4eb251e68a7f5ce141b6766`（v2.1.0）与 `actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd`（`fetch-depth: 0`），权限仅 `contents: read`、`pull-requests: write`、`issues: write`（无 `id-token`/OIDC），`review_mode: enforce`（`protect-main-develop` 把 `AI review` 列为与 `git-flow` 并列的必需检查，open Important 未通过时不能合并）、`review_max_turns: "100"`（显式轮次预算，review 模式剥离 `claude_args` 的 `--max-turns`）与 `review_rate_limit_max_wait_seconds: "300"`（provider HTTP 429 短重置窗口在 job 内重试预算，`0` 关闭、长窗口直接失败不睡眠）。AI Reviewer **只读**：只发 COMMENT review、Important inline 与 sticky Review Ledger 并只自行 resolve 已确认修复/驳回的自身线程；不 approve/request changes、不改码/push、不写 `REVIEW.md`；`Nit`/`Pre-existing` 只展示不自动修，本地修复由当前会话模型完成；收敛只看当前 head Ledger，不看 workflow 绿勾。Action 契约指针（skip reason、`unsubscribed`、命令权限、verdict 表）：[`docs/code-review.md`](https://github.com/ACautomata/claude-code-action/blob/fb9c25445318639cc4eb251e68a7f5ce141b6766/docs/code-review.md)（固定 SHA 版本），不复制易漂移全表。
- **GLM 模型/端点一致配置**：默认模型 `glm-5.4[1m]`（`vars.SAGITTARIUS_REVIEW_MODEL` 覆盖 `--model` 与主模型 env），默认端点 `https://open.bigmodel.cn/api/anthropic`（`vars.SAGITTARIUS_ANTHROPIC_BASE_URL` → `vars.ANTHROPIC_BASE_URL` 回退），分类器与快速模型取 `vars.SAGITTARIUS_FAST_REVIEW_MODEL || 'glm-5.3-flash[1m]'`（含 `CLAUDE_CODE_AUTO_MODE_MODEL`），让 `--permission-mode auto` 分类器与子调用同走 GLM，不默认向官方 Anthropic 端点发未验证模型。job env 设 `CLAUDE_CODE_AUTO_MODE_SERVER: "0"`：GLM 缺 server-side safeguard verdict（否则 auto 模式 `auto_mode_unchecked` 拒绝），改路由到客户端分类器并由固定 Action 转发——这不是关闭权限检查：保持 `--permission-mode auto` 与工具白/黑名单，不改 `bypassPermissions`/`acceptEdits`（临时兼容开关，2027-02-16 边界见 reference）。认证用 `secrets.ANTHROPIC_API_KEY`，须为对应端点有效 key；仓库级变量覆盖同名组织变量。
- **缺 secret、fork 与 init 豁免门控（如实失败或显式跳过）**：job 无 job 级 `if`（必需检查必须始终报告结果），模型步骤按 `env.ANTHROPIC_API_KEY != '' && steps.preflight.outputs.review_status == 'ready'` 门控（任何 `if` 都不引用 `secrets`）；verdict 仅在 preflight `ready` 且 `always()` 下运行。preflight 顺序：① fork `pull_request`（`allow_fork_prs: "false"` 无仓库 secrets）输出 `skipped: fork-refused`、发 `::notice`、写 summary 并 `exit 0`（未评审，不冒充通过或缺 secret 失败）；② init PR（`HEAD_BRANCH` 匹配 `feature/issue-*-init`，或 `PR_BODY`/`ISSUE_BODY` 含 `<!-- sagittarius-init -->`）输出 `skipped: init-exempt`、发 `::notice`、写 summary 并 `exit 0`（不调模型、不留 AI 线程、绿勾是豁免而非评审通过）；③ 同仓库非 fork 缺 secret 输出 `review_status=disabled: secret-missing`、发 `::error`、写 summary 并 `exit 1`（红叉、零模型调用）；④ 否则 `review_status=ready`。label 步骤用 `always()` 加非 fork 且 `steps.preflight.outputs.review_status != 'skipped: init-exempt'` 条件（缺 secret preflight 失败后仍执行），只 `gh label create` 幂等建仓库 label `claude-review:auto`（绝不自动给 PR 加 label，也为配好 secret 后 `review attach` label fallback 避免 422）。
- **订阅闭环（保留 opt-in，首轮不自动订阅）**：首轮 `opened`/`ready_for_review`/`reopened` 全量评审不加 label；后续 `synchronize` 只在带 `claude-review:auto`（Ledger 非 unsubscribed/converged/escalated）时增量复审；Action 正常门控跳过（`unsubscribed`/draft/same-head/no-change）返回 `skipped` verdict 并 exit 0，但工作流 `verdict` 步骤在非 draft PR 的 `pull_request` 事件上会按 `review_ledger` 判定：只有 sticky Review Ledger `status == converged` 且 `last_reviewed_head_sha == github.event.pull_request.head.sha` 才让 `AI review` 检查绿勾；未收敛（未订阅 push、未收敛 head 重跑、escalated/converged 后新提交、stop、空/过期 ledger）一律报 `::error title=AI review not passed (not converged for current head)` 并 exit 1，因此未订阅 push 不会复审也不会伪造通过。三种显式订阅入口：① PR 加/删 `claude-review:auto` label（下一次 push 生效、不立即评审，走 `pull_request` 不依赖默认分支）；② 本地 `review attach`（订阅）/`review stop`（退订）；③ `write`/`maintain`/`admin` 用户 PR 顶层评论精确首行 `@claude review always`（订阅并评审）、`@claude review`（单次全量）、`@claude review stop`（退订标 `unsubscribed`）。`issue_comment` 只在仓库默认分支执行（`pull_request` 用 PR 上 workflow）：`init` 摘要按默认分支资产字节差异提示回流，回流前优先用 label 或本地 `review attach`/`review stop`。
- **enforce 失败、运行错误与限流不绿勾**：`review_mode: enforce` 下 open Important 未通过时 Action 以 verdict `fail`/`escalated` exit 1（必需 `AI review` 检查红叉，PR 不能合并）；Action 的 `skipped` 仍 exit 0，但非 draft PR 必须由 `verdict` 步骤确认当前 head 的 Review Ledger `converged` 才绿勾（draft 保持跳过绿勾；`issue_comment` 事件沿用 Action 退出码），未知非 pass verdict 失败关闭。固定 v2.1.0 Action 对 runtime/config `error` 与 provider 限流 `rate_limited` 也 exit 1；`rate_limited` 是模型服务商 HTTP 429/额度耗尽的可自愈窗口而非评审结论：零 GitHub 写入、不改 Review Ledger/轮次/finding 计数、不消耗轮次上限，`review_rate_limit` 输出紧凑 JSON（provider/status/reset_at/retry_after_seconds 等）。模板 verdict 步骤分支顺序：`rate_limited` 最先（发 `::error`、把 `review_rate_limit` 写进 summary 并 `exit 1`），随后 `fail`/`escalated` 独立分支（发 `::error title=AI review failed (not a pass)`、写 `### AI Review Failed (not a pass)` summary 并 `exit 1`，**不**落入通用 error 路径误报为错误），随后兜底 error/failure outcome，最后对 `skipped` 做 Review Ledger 当前 head 收敛门控（见上）；job outputs 透出 `review_verdict` 与 `review_rate_limit`。
- **启用路径**：提示用户自行到 GitHub **Settings → Secrets and variables → Actions**（或组织 secret 授权）配置与端点匹配的 `ANTHROPIC_API_KEY`（不贴对话、不代写）。重跑 `init` 查到名称即清本地标记（资产最新零 PR 退出 0；过旧走同一升级 PR）；因 `secret-missing` 暂停的既有循环仍需显式 `resume` 过检，不由 `init` 自动改状态。
- **供应链残余信任面**：固定 SHA 不消除运行时风险——runner 仍跑未加 `--frozen-lockfile` 的 `bun install --production`、在线 `curl ... install.sh | bash` 安装脚本与 `ubuntu-latest` 镜像本身。首版不 vendor、不自建镜像；切组织镜像只改 `adapters/ci_assets.py` 集中坐标常量并走正常升级 PR。

完整 job `env` 映射、Action `with` 参数、preflight/label/verdict 精确条件、临时兼容开关出处与 `SecretGateStore` 只读端口签名见 [references/ai-review-asset.md](references/ai-review-asset.md)（展开资产实现细节或排查 `disabled`/`skipped`/`fork` 门控时读取）。

## 退出码与结果汇报（完成标准）

- **`0`（成功或幂等收敛）**：按 stdout 进度行（`[sagittarius:init:<stage>]`）与摘要分阶段汇报：develop → issue（新建/复用）→ 分支与 PR（合并或复用）→ checks 与 squash merge → 生命周期补跑 → settings/rulesets 与本地 `develop`。并把 `Git Flow readiness` 与 `AI review readiness` 两行真实状态分开转达（含是否缺 secret 禁用、去哪配、首轮 opt-in 订阅方式与默认分支回流提示）。
- **`1`（权限/非 GitHub/API/`git-flow` 或 `AI review` 失败或超时/rulesets 403/`master` 待确认）**：stderr 含 `[init:<stage>]`（port 错误 `[init:port]`）与「可操作修复建议」；转告非敏感阶段与建议，说明重跑安全（复用 issue/分支/PR，不重复 POST rulesets）。
- **`2`（参数非法如 `--timeout < 1`，或 `--root` 不存在/非 git 目录）**：引导修正 `--root` 或参数。全程只引用非敏感输出，不打印 token/secret。
