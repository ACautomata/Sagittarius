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
6. Conventional Commit 提交并正常 push，向 `develop` 开 PR（`gh pr create --base develop ...`，正文同时含 `Closes #N` 与固定 HTML 标记 `<!-- sagittarius-init -->`）；已有 open PR 时复用。**新鲜度只看已合入的部署目标分支 `develop`**，绝不拿未合入分支上的半成品当远端已就绪；升级 PR 合入 `develop` 后即使尚未回流 `main` 也立即幂等返回 0（无空 PR/重复升级 PR），并在摘要里单独提示 `issue_comment` 命令工作流待资产回流默认分支（`main` 或确认后的 `master`）后更完整生效。
7. **只**等待名为 `git-flow` 的必需状态检查通过后执行 squash merge（`gh pr merge ... --squash`）——不等待也不依赖 AI review workflow 的 check 状态（AI review 不是 ruleset 必需检查，ruleset 审批数 0 与线程解决结构保持不变）。`claude-review.yml` 的 job 级 `if` 对分支匹配 `feature/issue-*-init` 或正文含 `<!-- sagittarius-init -->` 的 PR 精确跳过，不会留下未解决 AI inline 线程或 pending 必需检查；普通 draft PR 不做 job 级跳过（由 Action 内部 skip 并 exit 0）。**绝不传 `--delete-branch`、`--admin` 或 `--force`**，也不要手动执行 `git push --delete` 删除短期分支。
8. 更新本地 `develop` 引用后，在本地检出上用参数列表子进程运行已落盘的 `python3 <checkout>/.github/sagittarius/lifecycle.py --pr <PR号> --repo <owner/repo> --root <仓库根>`，补关关联 issue 并清理绑定的远端短期分支。远端短期分支只由生命周期机制回收，不要手动删。
9. 通过 `gh api --input -` 用 JSON 幂等设置 `delete_branch_on_merge=false`，按名称幂等创建/更新两个 rulesets（已一致不重复 PUT/POST），最后同步本地 `develop` ref 并清理临时 worktree（保留用户原工作分支不切换）。

## AI review 只读边界、`ANTHROPIC_API_KEY` 门控与结果摘要

- **交付即部署、配置后启用**：`claude-review.yml` 默认随 Git Flow CI 资产一起在同一合规 PR 中交付（合并后对普通 PR 生效）。固定供应链：`ACautomata/claude-code-action@5aa19aabb3e03f3ab659ee933eb053ebf9514e33` 与 `actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd`（`fetch-depth: 0`），权限仅 `contents: read`、`pull-requests: write`、`issues: write`（无 `id-token`/OIDC/App token 交换），只传 `anthropic_api_key` 与 `github_token`（`secrets.GITHUB_TOKEN`），`review: true`、`review_mode: observe`、`review_post_inline: true`，订阅 label 为 `claude-review:auto`，模型默认 `claude-fable-5-2`（可由仓库 Actions variable `SAGITTARIUS_REVIEW_MODEL` 覆盖，无自动模型回退），按 PR concurrency 串行且 `cancel-in-progress: false`。
- **AI Reviewer 只读**：只发 COMMENT review、Important inline 线程与 sticky Review Ledger，只自行 resolve 确认修复/驳回的自身线程；不 approve/request changes、不改代码、不 push、不创建或覆盖 `REVIEW.md`。`Nit` 与 `Pre-existing` 只展示不自动修复；本地修复（后续评审循环）始终由当前会话模型完成，评审收敛只看当前 head 的 Review Ledger 状态而不看 workflow 是否绿色。
- **缺 secret 行为**：通过 job 级 `env` 映射 `secrets.ANTHROPIC_API_KEY` 并以 step 级 `env` 非空条件跳过 AI 评审/发布步骤并成功结束（job 级 `if` 不引用 `secrets` 上下文、不回显密钥）。本地会在 `CLAUDE_PLUGIN_DATA` 写入按仓库禁用标记（原因 `secret-missing`，供本地评审自动化只读查询，标记生效时本地评审循环保持禁用）。
- **如何启用**：提示用户自行前往 GitHub 仓库 **Settings → Secrets and variables → Actions** 配置 `ANTHROPIC_API_KEY`（**绝不在对话中粘贴 API key**，也绝不由你代写 secret）。每次重跑 `init` 都会重新只读查询 secret 名称：检测到名称存在即清除本地禁用标记（若资产已最新则零 PR 退出 0；资产过旧则顺带在同一合规升级 PR 中更新）；若资产已最新即无空 PR 幂等启用。此前因 `secret-missing` 暂停的既有评审循环**不会**被 `init` 自动改为修复中，仍需显式 `resume` 通过上下文校验后恢复。
- **本地只读复用端口**：`SecretGateStore`（`bootstrap/repository.py` 的 Protocol）及 `FileSecretGateStore.from_environment()` 提供 `is_secret_disabled(repo)` 与 `disable_reason(repo)`（返回 `secret-missing` 或 `None`），供本地钩子、`doctor` 与后续 `attach`/`resume` 纯本地只读查询按仓库禁用标记，绝不读 secret 值。
- **摘要汇报**：stdout 摘要分别包含 `Git Flow readiness` 与 `AI review readiness` 行（含资产已部署且最新、已启用或因缺 secret 禁用）以及默认分支回流提示（如适用）。汇报时把两者的真实状态分别转达给用户（含是否因缺 secret 禁用、去哪里配置 secret，以及 `issue_comment` 命令工作流待回流默认分支后更完整生效的提示）。
- **供应链残余信任面透明提示**：固定 SHA 不能消除全部风险——runner 上仍会运行未加 `--frozen-lockfile` 的 `bun install --production`，以及在线 `curl ... install.sh | bash` 下载执行的安装脚本，加上 GitHub runner/`ubuntu-latest` 镜像本身都在信任边界内。首版不 vendor、不自建镜像；未来切自有组织镜像只需改 `adapters/ci_assets.py` 中集中坐标常量并通过正常升级 PR 更新资产。

## 退出码与结果汇报

- **退出码 `0`**：成功（包括本次完成初始化，或重入后幂等收敛完成）。读取 stdout 的各阶段进度行与最终摘要，**分阶段向用户汇报**（develop/issue/分支与 PR/checks 与 squash merge/本地补跑生命周期/rulesets 与本地 develop 同步）。
- **退出码 `1`**：权限、非 GitHub 远端、API、必需检查 `git-flow` 失败或超时、rulesets 403、或 `master` 待确认等失败。stderr 包含明确失败阶段 `[init:<stage>]`、原始原因与可操作修复/权限说明。把非敏感的失败阶段和修复建议告诉用户；中断后重跑 `init` 是安全的，会复用已有 issue、分支与 PR，不会重复建 issue/PR 或重复 POST 已存在的 rulesets。
- **退出码 `2`**：参数非法（如 `--timeout` 小于 1）或 `--root` 指向非 git 仓库目录。提示用户用 `--root` 指定正确的 git 仓库路径或修正参数。
- 汇报时只引用 stdout/stderr 的非敏感文本，绝不打印或读取 token。
