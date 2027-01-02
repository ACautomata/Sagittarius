---
name: gitflow
description: Git Flow, Conventional Commits, and Sagittarius PR review loop rules. Use for branch create/switch/rename/delete, commit or amend messages, git push, PR create/merge, release, hotfix, tag, main-to-develop sync, git worktrees, or review status/attach/stop/resume.
---

# Git Flow 开发流程

规则统一来自插件内置 `config/gitflow.toml`（`/sagittarius:lint` 与 PreToolUse hook 共用），目标仓库不写 `gitflow.toml`。PreToolUse hook 拦截违规 Bash `git`/`gh` 命令并给出 `GF`/`PY` 规则码与修复建议：按提示修正后重试，保持门禁开启。

## 分支模型与命名

分支名最长 **72** 字符。`main` 与 `develop` 受保护，只经 PR 合并推进（直提、直推、手动删除均被拒）。

| 分支 | 起点 | 合并目标与方式 | Tag | 生命周期 |
| --- | --- | --- | --- | --- |
| `main` | — | 只收 `release/*`、`hotfix/*`；向 `develop` 发同步 PR | 合并提交打 `v<x.y.z>` | 受保护，永不删除 |
| `develop` | `main`（`--confirm-master` 时 `master`） | 只收 `feature/*` 与 `main` 同步 PR | — | 受保护，永不删除 |
| `feature/*`（推荐 `feature/issue-<N>-<slug>`） | `develop` | `develop`（`--squash`） | 无 | 短期，issue 关闭后回收 |
| `release/<x.y.z>`（如 `release/0.2.0`） | `develop` | `main`（`--squash`） | `v<x.y.z>` | 短期，跟随发布 issue 回收 |
| `hotfix/<x.y.z>`（如 `hotfix/0.2.1`） | `main` | `main`（`--squash`） | `v<x.y.z>` | 短期，跟随修复 issue 回收 |
| `support/<major>.x`（如 `support/1.x`） | `main` | 维护线不合入 `develop` | 按需 | 长期，非短期分支、不自动删 |

命名正则：`feature` = `^feature/[a-z0-9]+(?:-[a-z0-9]+)*$`（kebab-case；`issue-<N>` 如 `feature/issue-42-login` 自动绑定 issue `#42`）；`release` = `^release/\d+\.\d+\.\d+$` 与 `hotfix` = `^hotfix/\d+\.\d+\.\d+$`（三段数字无 `v`）；`support` = `^support/\d+\.x$`。`release`/`hotfix` 合入 `main` 后还须完成 `main`→`develop` 同步 PR（merge commit）。

## 推送、提交与合并门禁要点

- **推送用显式分支 refspec**（如 `git push origin feature/issue-42-login`）：`--mirror` 一律拒绝；`--all`/`--branches` 在本地有 `main`/`develop` 等保护分支时会被拒，只推当前合规分支；推送同时预检未推送 commit message。
- **`git commit` 同时跑 Python OOP AST 检查**：对本次提交记录的 `.py` 输出 `path:line: PYxxx`（默认查暂存 blob；`-a` 查 tracked 工作树；pathspec commit 只查匹配 tracked 文件），修好并 `git add` 后重试。
- **`gh pr merge` 预检**：显式非当前 PR 目标在 GitHub remote 触发只读 `gh pr view` 按真实 head/base 判定；查询失败/超时 **fail-closed 拒绝**（不拿当前分支冒充）。非 GitHub remote 跳过 `gh` 预检。

新建分支形态豁免、flag/pathspec 解析与 fail-closed 细节见 [references/pretooluse-prechecks.md](references/pretooluse-prechecks.md)（命令被 PreToolUse 意外拦截或构造非标准 git/gh 调用前读取）。

## 短期分支回收与本地清理

- 远端 `feature/*`、`release/*`、`hotfix/*` 只由 `issue-branch-lifecycle` workflow 在关联 issue 全关闭且无 open PR 后删除；误删而 issue 仍 `OPEN` 时看门狗恢复。Issue 只关闭、不物理删除。
- 合并只带 `--squash`（同步 PR 带 `--merge`）而不带 `--delete-branch`；推送用显式 refspec 而非 `git push --delete <branch>` 或 `git push origin :<branch>`；`delete_branch_on_merge` 保持 `false`（`GF301` 拦截删保护/短期分支）。
- 本地清理在合并后用 `git branch -D <branch>`（本地 `main`/`develop` 同样禁删）。`support/*` 不受短期禁删规则也不自动删，但按长期维护分支保留。

## 典型工作流

所有 PR 合并的共同前提：`git-flow` 与 `AI review` 两个必需 CI 通过、评审线程全部 resolved（保护规则审批数为 0）。

### Feature

1. 建 issue（如 `#42`）→ 从最新 `develop` 拉分支：`git fetch origin develop && git switch -c feature/issue-42-login origin/develop`（推荐带 `issue-<N>`）。
2. 提交 `git commit -m "feat(auth): add login form"`，推分支并开 PR 到 `develop`：

   ```bash
   git push -u origin feature/issue-42-login
   gh pr create --base develop --head feature/issue-42-login --title "feat(auth): add login form" --body "Closes #42"
   ```

3. 满足共同前提后 `gh pr merge <PR号> --squash`。完成标准：合入 `develop`，workflow 按 `Closes #42` 补关 issue 并删远端分支；本地可再 `git branch -D feature/issue-42-login`。

### Release 与 Hotfix

- **Release**：建发布 issue（如 `#3`）→ 从 `develop` 拉 `release/<x.y.z>`（如 `release/0.2.0`）→ PR 到 `main`（正文 `Closes #3`）→ 满足共同前提后 `gh pr merge <PR号> --squash`（合入 `main` 自动关 issue 回收远端）→ 打 tag → `main`→`develop` 同步 PR。
- **Hotfix**：建修复 issue（如 `#7`）→ 从 `main` 拉 `hotfix/<x.y.z>`（如 `hotfix/0.2.1`）→ PR 到 `main`（正文 `Closes #7`）→ `gh pr merge <PR号> --squash` → 打 tag（通常 patch 递增）→ `main`→`develop` 同步 PR。
- 两者打 tag 均执行：`git fetch origin main && git tag v<x.y.z> origin/main && git push origin v<x.y.z>`（合入 `main` 后打 `tag`）。

### `main` → `develop` 同步 PR（merge commit）

让 `main` 成为 `develop` 祖先。白名单 `head = main`、`base = develop` 豁免命名、流向与 commit range，但**仍须 issue 链接**；用 `Refs <完整 URL>` 避免非默认分支重复关闭语义：

```bash
gh pr create --base develop --head main \
  --title "chore: sync main back into develop" \
  --body "Refs https://github.com/<owner>/<repo>/issues/<N>"
```

合并必须 merge commit：`gh pr merge <PR号> --merge`（`--squash`/`--rebase` 会让 `main` 与 `develop` 分叉、破坏祖先拓扑），不加 `--delete-branch`。

## Pull Request 正文与 Conventional Commits

普通与同步 PR 正文均须匹配一条 issue 规则：关闭关键词+编号（`Closes #42`、`Fixes #42`、`Resolves #42`，含 `Close/Closed`/`Fix/Fixed`/`Resolve/Resolved` 及冒号如 `Resolves: #42`）、跨仓库 `Fixes owner/repo#42`、完整 issue URL（带关键词或裸 URL `https://github.com/<owner>/<repo>/issues/42`）。`Refs #42` 或单独 `#42` 不满足；`Refs` 配完整 URL 可走 URL 规则（普通 PR 直接 `Closes #N`）。流向：`feature/*`→`develop`、`release/*`/`hotfix/*`→`main`、`main`→`develop`（违规 `GF104`）。

Conventional Commits `<type>(<scope>)!: <description>`：

- `type`（11 个）：`feat`、`fix`、`docs`、`style`、`refactor`、`perf`、`test`、`build`、`ci`、`chore`、`revert`；`scope` 可选且匹配 `[a-z0-9][a-z0-9._/-]*`（`feat(Scope):`、`feat(bad scope):`、`feat():` 违规）；`!` 放 scope 后或类型后（`feat(api)!:`、`feat!:`）。
- header ≤ **100** 字符、冒号后一空格、首尾无多余空格；description 非空且不以 `.` 结尾（正文可有句号）；有正文第二行须空行；`#` 注释行与剪刀行后忽略。
- Merge（`Merge branch ...`/`Merge pull request ...`/`Merge remote-tracking branch ...`/`Merge tag ...`）与 `Revert "..."` 豁免类型/长度/尾句号。
- 合规 `feat(gitflow): add branch rules`、`fix(auth)!: reject expired tokens`；违规 `bad message`、`feat: add cache.`、`feat(Scope): x`。

## Worktree 分支共存约定

本地 `worktree-*`（如 `worktree-agent-af64edb74108204ce`）或 `worktree/*` 分支豁免本地提交命名/长度（`main`/`develop` 禁直提不变），但**不能推同名远端**（远端 ruleset 只放行 Git Flow 前缀；在 `worktree-*` 上裸 `git push` 或 `git push origin HEAD` 被 `GF501` 拦截）。正确做法：

```bash
# 1. 显式 refspec 映射到绑 issue 的合规远端分支（<N> issue 号、<slug> kebab-case，总长 ≤72）
git push origin HEAD:refs/heads/feature/issue-<N>-<slug>
# 示例：git push origin HEAD:refs/heads/feature/issue-42-login

# 2. 用该远端分支作 --head 开 PR（--squash 合并、不加 --delete-branch，远端仍由生命周期回收）
gh pr create --base develop --head feature/issue-42-login \
  --title "feat(login): add login form" --body "Closes #42"
gh pr merge <PR号> --squash
```

## 特殊仓库与主动检查（/sagittarius:lint）

- 非 GitHub remote（如内网 GitLab）：本地规则照常，issue 链接与 PR/`gh` 远端规则跳过。无 remote 纯本地仓库只受本地规则约束、无 `gh` 预检。存量 `master` 不擅自改名，映射先问用户。
- 主动验证让用户跑 `/sagittarius:lint` 或直接调 CLI（`--root <路径>` 指定仓库）：

  ```bash
  python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow check
  python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow pull-request feature/issue-42-login develop --body "Closes #42"
  python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow message --text "feat(auth): add login"
  ```

  其余 `branch`/`target`/`base`/`commits`/`deletion`/`merge`/`push` 子命令与完整 `GF`/`PY` 规则码表由 `/sagittarius:lint` 统一说明（`pull-request --skip-commits` 只查元数据）。退出码：`0` 通过；`1` 违规（stderr `GF...` 码与建议）；`2` 环境错误（非 git 仓库、detached HEAD 未传分支、配置缺失）。规则码分组：`GF101`–`GF106` 保护分支/命名长度/流向/直推/起点，`GF201`–`GF205` 提交格式，`GF301` 删分支，`GF401`/`GF402` issue 链接与合并方式，`GF501` worktree 远端分支名。

## PR 评审循环四命令（status / attach / stop / resume）

`init` 默认部署只读 AI Reviewer `.github/workflows/claude-review.yml`（由仓库 `ANTHROPIC_API_KEY` secret 门控；插件自包含）。用 Bash 调 CLI 管理循环，不手工改 `CLAUDE_PLUGIN_DATA` 文件：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review status [PR_URL_OR_NUMBER] [--root <worktree>] [--session-id <id>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review attach <PR_URL_OR_NUMBER> [--root <worktree>] [--session-id <id>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review stop [PR_URL_OR_NUMBER] [--root <worktree>] [--session-id <id>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review resume [PR_URL_OR_NUMBER] [--root <worktree>] [--session-id <id>]
```

选择器为 PR 完整 URL 或正整数。`status`/`stop`/`resume` 可省略（解析 `--session-id` 或 `CLAUDE_SESSION_ID`/`CLAUDE_CODE_SESSION_ID` 根 session 的循环，或当前分支唯一关联循环；歧义只报告不猜）；`attach` 必给。`--root` 默认 cwd（须为 git 仓库/worktree）。退出码：`0` 成功（`status` 暂停/未接管也 0）；`1` 权限/校验/远端/本地状态失败；`2` 参数或选择器非法、非 git `--root`。

- **`review status`（只读）**：不写状态/租约、不发评论/label、不触发评审。报告 **收敛 ≠ 可合并**：收敛看当前 head Review Ledger `status == converged` 且对齐远端 head；可合并另看必需 CI、未解决人工线程与 mergeable（普通 CI 与人工意见只列出不自动修）。
- **`review attach`（显式接管）**：自动登记仅限当前根 session（含子代理按根 `session_id`）在 Bash 直接 `gh pr create`；MCP、网页/手工或包装脚本创建的 PR 用 `attach`。写前全量校验非 fork、`OPEN`、映射、干净工作区、head 与 secret 门控，成功后旧循环原子转 `superseded-by-attach`（不动旧远端 label）。
- **`review stop`（彻底停远端费用）**：本地置 `stopped` 释放槽位，发一次精确单行 `@claude review stop` 并移除 `claude-review:auto`（移除立即停 `synchronize`；Ledger `unsubscribed` 文本待 `issue_comment` workflow 在默认分支可用后同步，输出如实区分）。`SessionEnd` 只本地 `paused(session-closed)` 并保留订阅，后续 push 仍可能按调用计 Anthropic API 费用；彻底停费用用 `stop` 或评论 `@claude review stop`。
- **`review resume`（校验后恢复）**：重读 Ledger 过全量只读门禁（权限、映射、干净工作区、`本地 HEAD == 远端 headRefOid`、无人工阻塞/冲突、无 secret 禁用、Ledger 轮次允许），不过则原 `paused` 不变、零远端写、退出 1。非 `escalated` 不重置远端轮次（按需 label + 至多一次 `@claude review` 续 round）；只有对 `escalated` 的显式 `resume` 才知情重置预算（先 label 后 `@claude review`，round 从 1 重计）。`escalated` 与人工 stop/外部删 label 不自动逆转。**`paused(verification-failed)` 特例**：显式 `resume` 允许保留未提交现场，不补 label、不发任何远端评论或评审触发（零远端写），直接回到 `fixing` 并提示调大 `SAGITTARIUS_VERIFY_PER_COMMAND_TIMEOUT_SECONDS`/`SAGITTARIUS_VERIFY_TOTAL_TIMEOUT_SECONDS` 预算或继续改码后重跑 `review verify`；其他 pause reason 仍要求干净工作区。

钩子协作：`PostToolUse` `Bash` `asyncRewake`（`timeout: 600`）分段跑 `review wait`，只在四类 `exit 2` 唤醒（当前 head open Important、converged/escalated、首次暂停通知、540s 续等——原样执行 stderr 的 `review wait ... --wait-generation <N>`），其余静默 `exit 0`。open Important 唤醒后依次（各命令带 `--root`/`--session-id`）：`review prepare`（门禁与计划）→ 当前会话模型修可执行 Important 代码（排除 `Nit`/`Pre-existing`/普通 CI/人工意见/设计稿；不自动合并、不改 `REVIEW.md`、不 resolve/dismiss 线程、不 rebase/force push）→ `review verify` 原生验证（默认预算单命令 180s / 总计 600s，可用 `SAGITTARIUS_VERIFY_PER_COMMAND_TIMEOUT_SECONDS`、`SAGITTARIUS_VERIFY_TOTAL_TIMEOUT_SECONDS` 调大；Makefile 目标按规则行依赖去重，覆盖目标不重复运行；超时与真实非零失败分别诊断；`paused(verification-failed)` 可显式 `resume` 回 `fixing` 保留现场重试）→ `review publish <PR> --files <明确相对路径> --message "fix(scope): ..."`（重检门禁验证、只暂存列明文件、至多一个 Conventional Commit、按 `HEAD:refs/heads/<PR 远端 head>` 推送回 `watching`）。

attach/resume 完整预检与订阅回退、费用警告原文、wait 预算/单飞租约、唤醒协议、`reconcile` 与快照规则见 [references/review-loop.md](references/review-loop.md)（执行 `attach`/`resume`、复杂唤醒或排查订阅/Ledger 不一致时读取）。

## 未初始化仓库

SessionStart 在本地缺 `develop` 或标准 workflow 时已注入自动初始化指引：仅在即将做代码/分支写操作前按注入文本运行 `python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" init --root <仓库根绝对路径>`（纯问答不执行）。自动路径直接调 CLI，不经 user-only `/sagittarius:init` skill、绝不跑 `setup`/`sync` 或写用户 settings，绝不直推 `main`/`develop`。
