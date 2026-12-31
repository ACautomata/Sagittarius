---
name: init
description: Initialize or align a target repository with Sagittarius Git Flow and the read-only AI review workflow through a feature pull request.
disable-model-invocation: true
---

# /sagittarius:init

这是**仅供用户显式调用**的命令类 skill（`disable-model-invocation: true`）。只有用户显式输入 `/sagittarius:init` 时，你才执行本文件的步骤；模型不得主动代用户调用，也不走隐式 Skill 自动触发路径（自动初始化提示只引导用户显式运行，不在本 skill 里自动触发执行）。

## 执行命令

**不要**把 `$ARGUMENTS` 原文直接拼接进 shell 命令。只把 `$ARGUMENTS` 作为参数参考来阅读（例如用户是否带了仓库路径或已确认的 `--confirm-master` 意图），按下面对应形式执行：

1. 用户未指定仓库路径（默认当前工作目录 cwd）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init
   ```

2. 用户指定了目标仓库路径（将 `<仓库路径>` 作为单个参数传递）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init --root <仓库路径>
   ```

3. 默认分支为 `master` 的确认分支（见下一节）：只有在用户明确确认后才加 `--confirm-master` 运行：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init --confirm-master
   ```

可选参数 `--timeout SECONDS`（默认 600 秒）用于指定等待必需状态检查 `git-flow` 的最长秒数，可按需附加。

## 默认分支为 `master` 时的确认规则（不擅自改名）

- 命令发现远端默认分支为 `master` 且未带 `--confirm-master` 时，会以退出码 1 结束并在 stderr 给出 `--confirm-master` 提示；它**绝不**把 `master` 改名为 `main`，也**绝不**强建远端 `main`。
- 遇到这个提示时，先停下来**向用户说明并征得用户确认**：确认后将以 `master` 扮演 main 角色——`develop` 从 `master` 的最新 commit SHA 创建，`feature` PR 仍然合入 `develop`；目标仓库的 `protect-main-develop` ruleset `include` 变为 `["refs/heads/master", "refs/heads/develop"]`，`restrict-branch-creation` ruleset 的 exclude 中精确 `"refs/heads/main"` 项替换为 `"refs/heads/master"`（不动 `develop`、不放行 `worktree-*`），两个 Git Flow workflow 的 `branches: [main, develop]` 触发列表映射为 `branches: [master, develop]`，而 AI review workflow（`claude-review.yml`）不设 `branches` 过滤因此无需映射、不会触发漂移。
- 映射范围边界：以上只改写入目标仓库的 ruleset/workflow 资产与远端初始化基分支；插件全局 `config/gitflow.toml` 与本地 PreToolUse 保护分支名配置保持 `["main", "develop"]` 不变（统一配置原则，不向目标仓库写自定义 `gitflow.toml`），也绝不重命名或强建远端 `main`。普通 `main` 仓库生成的资产与原模板完全一致（默认 `main` 输出字节不变）。
- 只有用户明确表示确认后，你才重新运行带 `--confirm-master` 的命令；不要替用户擅自确认。

## 它会做什么（严格走 Git Flow，全程幂等可重入）

1. 校验 git 仓库、GitHub remote、`gh auth status` 登录与仓库写权限；权限不足或 API 报错不会静默跳过，会给出具体所需权限说明（issue/分支/PR/合并需 `repo` 写权限，推送 workflow 需 `workflow` scope，rulesets 与 `delete_branch_on_merge` 需 admin/maintain 或 fine-grained `Administration` 写权限）。随后用**只读** `gh secret list --repo <owner/repo> --json name` 只核对 `ANTHROPIC_API_KEY` **名称是否存在**（绝不读取 secret 值、不读本机 Anthropic 环境变量/凭证文件/keychain、绝不向用户索要或代写密钥）：若返回 403/权限不足，在预检阶段以退出码 1 结束并给出 secret 列表权限说明（classic `repo`/admin 或 fine-grained `Secrets: Read`），不把查询失败当作有/无 secret，也不建 develop/issue/分支/PR。
2. 确认默认分支并确保远端 `develop` 存在（缺失时通过 GitHub `git/refs` API 从默认分支 commit SHA 建 ref，不直推 commit）。
3. 远端就绪采用双 readiness 判定：只有远端 `develop`（部署目标分支）同时具备两个标准 Git Flow workflow（只读 `gh api .../contents/<path>?ref=develop` 查存在性）**且**其 `claude-review.yml` 正文（contents API base64 正文）与当前插件期望渲染字节一致时，才走「远端已初始化」短路——不建 issue/分支/PR/提交/评论，只同步本地 `develop` 并幂等收敛 `delete_branch_on_merge=false` 与既有 rulesets。否则走补装/升级或首次初始化：优先复用 **OPEN** 状态的标记 issue（编号 `N`），**绝不复用 CLOSED 历史 issue 或 MERGED/CLOSED 历史 PR 来跳过 PR 步骤**；没有 OPEN 标记 issue 时新建带固定标记 `<!-- sagittarius-init -->` 的 issue（升级分支与 PR 正文同样带 `<!-- sagittarius-init -->` 与 `Closes #N`，满足远端 AI review 豁免）。
4. 从最新 `origin/develop` 在临时 worktree 创建或复用 `feature/issue-<N>-init` 分支，不弄脏或切换用户当前工作区分支；同源已有 OPEN PR 时复用该 open PR，否则新建合规 PR。
5. 只写 `develop` 上缺失或内容不一致的目标文件：首次完整 init 写入全部 8 个 CI 资产文件（`.github/workflows/git-flow-lint.yml`、`.github/workflows/issue-branch-lifecycle.yml`、`.github/workflows/claude-review.yml` 以及 `.github/sagittarius/` 下 4 个 runner 脚本与 `gitflow.toml` 副本，5 个 runner 文件逐字节不变）；Git Flow 已在 `develop` 就绪而 AI review workflow 缺失/过旧时，**只写** `.github/workflows/claude-review.yml`、跳过重复 Git Flow 文件写入（仅暂存并提交本次目标子集）。**绝不写** `Makefile`、`REVIEW.md`、`.githooks/`、根 `gitflow.toml`、`python-rules.toml`、`AGENTS.md`、`scripts/`、`.claude/settings.json` 或根 `CLAUDE.md`，也不改 `core.hooksPath`。
6. Conventional Commit 提交并正常 push，向 `develop` 开 PR（`gh pr create --base develop ...`，正文同时含 `Closes #N` 与固定 HTML 标记 `<!-- sagittarius-init -->`）；已有 open PR 时复用。**新鲜度只看已合入的部署目标分支 `develop`**，绝不拿未合入分支上的半成品当远端已就绪；升级 PR 合入 `develop` 后即使尚未回流 `main` 也立即幂等返回 0（无空 PR/重复升级 PR），并在摘要里单独提示 `issue_comment` 命令工作流待资产回流默认分支（`main` 或确认后的 `master`）后按当前版本生效（回流前可用 label 或本地 `review attach` / `review stop`）。
7. **只**等待名为 `git-flow` 的必需状态检查通过后执行 squash merge（`gh pr merge ... --squash`）——不等待也不依赖 AI review workflow 的 check 状态（AI review 不是 ruleset 必需检查，ruleset 审批数 0 与线程解决结构保持不变）。`claude-review.yml` 的 job 级 `if` 对分支匹配 `feature/issue-*-init` 或正文含 `<!-- sagittarius-init -->` 的 PR 精确跳过，不会留下未解决 AI inline 线程或 pending 必需检查；普通 draft PR 不做 job 级跳过（由 Action 内部 skip 并 exit 0）。**绝不传 `--delete-branch`、`--admin` 或 `--force`**，也不要手动执行 `git push --delete` 删除短期分支。
8. 更新本地 `develop` 引用后，在本地检出上用参数列表子进程运行已落盘的 `python3 <checkout>/.github/sagittarius/lifecycle.py --pr <PR号> --repo <owner/repo> --root <仓库根>`，补关关联 issue 并清理绑定的远端短期分支。远端短期分支只由生命周期机制回收，不要手动删。
9. 通过 `gh api --input -` 用 JSON 幂等设置 `delete_branch_on_merge=false`，按名称幂等创建/更新两个 rulesets（已一致不重复 PUT/POST），最后同步本地 `develop` ref 并清理临时 worktree（保留用户原工作分支不切换）。

## AI review 只读边界、模型/端点/凭证配置与订阅闭环

- **交付即部署、配置后启用**：`claude-review.yml` 默认随 Git Flow CI 资产一起在同一合规 PR 中交付（合并后对普通 PR 生效）。固定供应链：`ACautomata/claude-code-action@1e09be844f3c33eb58c2c7262f10d8d6cc4b4937`（v2.0.2）与 `actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd`（`fetch-depth: 0`），权限仅 `contents: read`、`pull-requests: write`、`issues: write`（无 `id-token`/OIDC/App token 交换），Action `with` 只传 `anthropic_api_key` 与 `github_token`（`secrets.GITHUB_TOKEN`）及 review 配置与 `claude_args`，`review: true`、`review_mode: observe`、`review_post_inline: true`、`review_max_turns: "100"`（单次运行轮次预算显式传 `review_max_turns`；review 模式会剥离/覆盖 `claude_args` 中的 `--max-turns`，不依赖 action 默认 `30` 轮），订阅 label 为 `claude-review:auto`，按 PR concurrency 串行且 `cancel-in-progress: false`。
- **模型、端点、凭证一套一致配置（默认组织已验证 GLM）**：默认 `ANTHROPIC_BASE_URL` 取 `vars.SAGITTARIUS_ANTHROPIC_BASE_URL || vars.ANTHROPIC_BASE_URL || 'https://open.bigmodel.cn/api/anthropic'`，默认模型 `glm-5.4[1m]`（`claude_args` 的 `--model` 与 `ANTHROPIC_MODEL`/`ANTHROPIC_DEFAULT_OPUS_MODEL`/`ANTHROPIC_DEFAULT_FABLE_MODEL` 均取 `vars.SAGITTARIUS_REVIEW_MODEL` 覆盖，否则用默认值；sonnet/haiku/`CLAUDE_CODE_AUTO_MODE_MODEL` 均取 `vars.SAGITTARIUS_FAST_REVIEW_MODEL || 'glm-5.3-flash[1m]'`（可用 Actions variable `SAGITTARIUS_FAST_REVIEW_MODEL` 覆盖，默认 `glm-5.3-flash[1m]`），保证 `--permission-mode auto` 分类器与子调用也走 GLM）。同时统一在 job env 显式设置 `CLAUDE_CODE_AUTO_MODE_SERVER: "0"`：GLM 网关缺少 server-side safeguard verdict（只设 `CLAUDE_CODE_AUTO_MODE_MODEL` 时 `--permission-mode auto` 会因拿不到服务端判定而触发 `auto_mode_unchecked` 拒绝，客户端分类模型形同虚设），因此把 auto mode 安全检查路由到客户端分类器（使用 `CLAUDE_CODE_AUTO_MODE_MODEL`），由固定 Action 的 `action.yml` / `base-action/action.yml` 从 job env 显式转发（与固定 Action 自带 GLM `claude-review.yml`、`review-smoke.yml` 一致）。这不是关闭权限检查：保持 `--permission-mode auto`、只读 `--allowedTools` 白名单与 `--disallowedTools` 拒绝列表不变，绝不改成 `bypassPermissions`/`acceptEdits` 或隐藏 runtime/`auto_mode_unchecked` 错误。上游将 `CLAUDE_CODE_AUTO_MODE_SERVER` 标注为临时兼容开关（固定 Action 注释与官方 env-vars 文档注明 2027-02-16 起的生命周期限制），网关日后支持 server-side verdict 或上游策略变化时需重新评估。认证使用 `secrets.ANTHROPIC_API_KEY`（仓库或组织 secret，同时映射 job `env` 的 `ANTHROPIC_API_KEY` 与 `ANTHROPIC_AUTH_TOKEN`，Action 输入只传 `anthropic_api_key`）。默认组合发往 GLM 兼容端点 `https://open.bigmodel.cn/api/anthropic`，**不会**默认把未验证模型发往官方 Anthropic 端点；`ANTHROPIC_API_KEY` 必须是对应 `ANTHROPIC_BASE_URL` 的有效 key（例如 GLM Coding Plan key）。变量支持仓库级或组织级（组织 variable 对仓库可见时 `vars.*` 自动读取，仓库同名 variable 优先）。Action 完整契约指针：排查 skip reason、`unsubscribed`、命令解析/权限、轮次预算或 verdict 表时，读取固定 SHA 的 [`docs/code-review.md`](https://github.com/ACautomata/claude-code-action/blob/1e09be844f3c33eb58c2c7262f10d8d6cc4b4937/docs/code-review.md)，不在本 skill 复制易漂移全表。
- **AI Reviewer 只读**：只发 COMMENT review、Important inline 线程与 sticky Review Ledger，只自行 resolve 确认修复/驳回的自身线程；不 approve/request changes、不改代码、不 push、不创建或覆盖 `REVIEW.md`。`Nit` 与 `Pre-existing` 只展示不自动修复；本地修复（后续评审循环）始终由当前会话模型完成，评审收敛只看当前 head 的 Review Ledger 状态而不看 workflow 是否绿色。
- **缺 secret 行为（同仓库非 fork：显式 `disabled: secret-missing`，不静默成功）**：通过 job 级 `env` 映射 `secrets.ANTHROPIC_API_KEY` 并以 step 级 `env` 非空条件门控 AI 评审步骤（`if: ${{ env.ANTHROPIC_API_KEY != '' }}`，job 级 `if` 不引用 `secrets`、不回显密钥）。同仓库非 fork（`pull_request` 且 `head.repo.full_name == github.repository`，或 `issue_comment`）preflight 检测 `ANTHROPIC_API_KEY` 为空时，向 `$GITHUB_OUTPUT` 写 `review_status=disabled: secret-missing`（job `outputs.review_status` 透出）、发 `::error` annotation（含 `disabled: secret-missing`）、写 `$GITHUB_STEP_SUMMARY` 说明评审未运行且不是评审通过，然后 `exit 1`（红叉而非绿勾；不调用模型、零 token 费用）；非 fork 的 label 步骤仍通过 `always()` 创建仓库 label（不给 PR 加 label）。本地会在 `CLAUDE_PLUGIN_DATA` 写入按仓库禁用标记（原因 `secret-missing`，供本地评审自动化只读查询，标记生效时本地评审循环保持禁用）。
- **fork PR 行为（`skipped: fork-refused` 正常跳过 exit `0`，不冒充评审通过）**：GitHub 官方语义下 fork `pull_request` 不注入仓库 secrets（仅提供只读 `GITHUB_TOKEN`），模板 `allow_fork_prs: "false"`。preflight 通过 step `env`（`EVENT_NAME`/`HEAD_REPO_FULL_NAME`/`REPO_FULL_NAME`）读取事件与仓库字段（`run` 内不直接插 `${{`），在查 secret 之前判 fork：写 `review_status=skipped: fork-refused`、发 `::notice`、写 summary 明确评审未运行、不是评审通过也不是缺 secret 失败，然后 `exit 0`；不调用模型（review/verdict 因无 secret 跳过）、不写 label（label 非 fork 条件不满足）。
- **订阅闭环（保留显式 opt-in，首轮不默认自动订阅）**：
  - 首轮 `opened`/`ready_for_review`/`reopened` 跑一次全量评审且**不**自动加 label；后续 `synchronize` 只有在 PR 带 `claude-review:auto` label（且 Ledger 非 unsubscribed/converged/escalated）时才增量复审。正常门控跳过（含 `unsubscribed`、draft、same-head、no-change）返回 `review_verdict: skipped` 并 exit `0`（这是 action 门控设计，不是评审通过）。
  - **label 幂等存在（只建仓库 label，绝不自动加 PR 订阅）**：workflow 的 label 步骤用 `if: ${{ always() && (github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository) }}`（GitHub Actions 对自定义 `if` 默认追加 `success()`，`always()` 保证同仓库 preflight `exit 1` 后仍执行；fork 永不执行，也不受 fork 只读 `GITHUB_TOKEN` 影响）用 `GH_TOKEN: ${{ github.token }}` 执行 `gh label create claude-review:auto ... --force` 幂等创建**仓库** label。它只运行 `gh label create`，绝不给 PR/issue 加 label（保留显式 opt-in）。这样缺 secret 期间仓库 label 已建好，用户配好 secret 后 `init` 资产最新零 PR/零 workflow、默认分支尚未回流导致 `@claude review always` 评论未生效时，`review attach` 直接 `addLabels` fallback 不会因仓库 label 未定义而 422（Action 的 `addLabels` 对未定义仓库 label 也会 422）。
  - **可见、可执行的订阅/退订入口**：① 在 PR 上直接加/删 `claude-review:auto` label（加 label 后下一次 push 自动增量复审、删 label 停止后续 push 复审，走 `pull_request` workflow，不依赖默认分支回流；加 label 本身不立即触发新评审）；② 本地 CLI `review attach`（显式订阅）/ `review stop`（退订并移除 label）；③ 有 `write`/`maintain`/`admin` 权限的用户在 PR 顶层评论精确首行 `@claude review always`（加 label 并评审当前 head）、`@claude review`（单次全量评审、不改订阅 label）、`@claude review stop`（移除 label 并标记 `unsubscribed`）。workflow 的 verdict 摘要步骤会在 summary 输出上述入口与默认分支路径提示。
  - **评论命令与默认分支路径一致**：GitHub 只在仓库**默认分支**（`main` 或确认后的 `master`）执行 `issue_comment` 触发的 `.github/workflows/claude-review.yml`（`pull_request` 评审则使用 PR 上的 workflow）。资产先合入 `develop` 时，若默认分支尚未回流当前版本，评论命令不会运行到最新 workflow；`init` 摘要的「默认分支提示」会在默认分支资产与当前渲染字节不一致时（不再只看文件是否存在）提示待回流，回流前优先用 label 或本地 `review attach`/`review stop`。
- **运行错误不冒充绿勾**：保持 `review_mode: observe`（findings 不阻塞 PR）。v2.0.2 固定 SHA 的 action 自身对 runtime `error` / 配置错误 verdict 在 `observe` 与 `enforce` 下均 exit `1`；模板的 verdict 步骤继续作为 defense-in-depth，检测 `review_verdict=error` 或 `conclusion=failure` 或 review 步骤 outcome 为 failure 时输出 `::error` annotation、写 summary 并以 `exit 1` 结束（含 action composite `continue-on-error` 边界兜底）；正常 `skipped` 不触发该失败。不把 `review_mode` 改成 `enforce`。
- **如何启用（缺 secret 后恢复）**：提示用户自行前往 GitHub 仓库 **Settings → Secrets and variables → Actions**（或组织 Secrets 授权本仓库）配置与 GLM 端点匹配的 `ANTHROPIC_API_KEY`（**绝不在对话中粘贴 API key**，也绝不由你代写 secret）。每次重跑 `init` 都会重新只读查询 secret 名称：检测到名称存在即清除本地禁用标记（若资产已最新则零 PR 退出 0；资产过旧则顺带在同一合规升级 PR 中更新）；若资产已最新即无空 PR 幂等启用。此前因 `secret-missing` 暂停的既有评审循环**不会**被 `init` 自动改为修复中，仍需显式 `resume` 通过上下文校验后恢复。
- **本地只读复用端口**：`SecretGateStore`（`bootstrap/repository.py` 的 Protocol）及 `FileSecretGateStore.from_environment()` 提供 `is_secret_disabled(repo)` 与 `disable_reason(repo)`（返回 `secret-missing` 或 `None`），供本地钩子、`doctor` 与后续 `attach`/`resume` 纯本地只读查询按仓库禁用标记，绝不读 secret 值。
- **摘要汇报**：stdout 摘要分别包含 `Git Flow readiness` 与 `AI review readiness` 行（含资产已部署且最新、已启用或因缺 secret 禁用）以及默认分支回流提示（如适用）。汇报时把两者的真实状态分别转达给用户（含是否因缺 secret 禁用、去哪里配置 secret，以及首轮不自动订阅、如何显式订阅、`issue_comment` 评论命令依赖默认分支当前版本 workflow 的提示）。
- **供应链残余信任面透明提示**：固定 SHA 不能消除全部风险——runner 上仍会运行未加 `--frozen-lockfile` 的 `bun install --production`，以及在线 `curl ... install.sh | bash` 下载执行的安装脚本，加上 GitHub runner/`ubuntu-latest` 镜像本身都在信任边界内。首版不 vendor、不自建镜像；未来切自有组织镜像只需改 `adapters/ci_assets.py` 中集中坐标常量并通过正常升级 PR 更新资产。

## 退出码与结果汇报

- **退出码 `0`**：成功（包括本次完成初始化，或重入后幂等收敛完成）。读取 stdout 的各阶段进度行与最终摘要，**分阶段向用户汇报**（develop/issue/分支与 PR/checks 与 squash merge/本地补跑生命周期/rulesets 与本地 develop 同步）。
- **退出码 `1`**：权限、非 GitHub 远端、API、必需检查 `git-flow` 失败或超时、rulesets 403、或 `master` 待确认等失败。stderr 包含明确失败阶段 `[init:<stage>]`、原始原因与可操作修复/权限说明。把非敏感的失败阶段和修复建议告诉用户；中断后重跑 `init` 是安全的，会复用已有 issue、分支与 PR，不会重复建 issue/PR 或重复 POST 已存在的 rulesets。
- **退出码 `2`**：参数非法（如 `--timeout` 小于 1）或 `--root` 指向非 git 仓库目录。提示用户用 `--root` 指定正确的 git 仓库路径或修正参数。
- 汇报时只引用 stdout/stderr 的非敏感文本，绝不打印或读取 token。
