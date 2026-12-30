---
name: gitflow
description: Git Flow and Conventional Commits workflow rules. Load whenever creating, switching, renaming, or deleting branches, writing or amending git commit messages, committing, pushing, opening or merging pull requests, cutting a release, applying a hotfix, tagging, syncing main back into develop, working inside git worktrees, or checking/taking over/stopping/resuming a PR's Sagittarius review loop (status/attach/stop/resume).
---

# Git Flow 开发流程

Sagittarius 在插件内置配置（`config/gitflow.toml`）中统一执行分支、提交与 PR 规则。目标仓库不需要、也不应创建或修改 `gitflow.toml`；`/sagittarius:lint` 与 PreToolUse hook 始终使用插件自带规则。

## 分支模型与合并流程

分支名最大长度 **72** 个字符。`main` 与 `develop` 是受保护分支：绝不直接 `git commit`、绝不直接 `git push`、绝不手动删除；它们只通过 PR 合并推进。

| 分支 | 用途 | 起点（from） | 合并目标与方式 | Tag 约定 | 生命周期 |
| --- | --- | --- | --- | --- | --- |
| `main` | 生产发布主干（默认分支） | — | 只接收 `release/*`、`hotfix/*` 的合并，并向 `develop` 发起同步 PR | 在 `main` 的合并提交打 tag `v<x.y.z>` | 受保护，永不手动删除 |
| `develop` | 集成与开发主干 | `main`（初始化时创建） | 只接收 `feature/*` 与 `main`（同步 PR）的合并 | — | 受保护，永不手动删除 |
| `feature/*`（推荐 `feature/issue-<N>-<slug>`） | 新功能开发 | `develop` | PR 到 `develop`，**squash** 合并 | 不打 tag | 短期分支，合并后跟随 issue 关闭自动回收 |
| `release/<x.y.z>`（如 `release/0.2.0`） | 发布准备与收尾 | `develop` | PR 到 `main`，**squash** 合并；随后 `main`→`develop` 同步 PR 用 merge commit | 合入 `main` 后打 `v<x.y.z>` | 短期分支，跟随发布 issue 关闭自动回收 |
| `hotfix/<x.y.z>`（如 `hotfix/0.2.1`） | 线上紧急修复 | `main` | PR 到 `main`，**squash** 合并；随后 `main`→`develop` 同步 PR 用 merge commit | 合入 `main` 后打 `v<x.y.z>`（通常为 patch 递增） | 短期分支，跟随修复 issue 关闭自动回收 |
| `support/<major>.x`（如 `support/1.x`） | 旧大版本长期维护分支 | `main` | 不作为普通业务分支合并到 `develop` | 维护线按需打 tag | 长期分支，**非短期分支，不自动删除** |

分支命名正则要求：

- `feature/<kebab-case-name>`：小写字母/数字段用连字符连接（`^feature/[a-z0-9]+(?:-[a-z0-9]+)*$`），可含 `issue-<N>`（如 `feature/issue-42-login` 既合法又能自动绑定 issue `#42`）。
- `release/<major>.<minor>.<patch>`：三段数字版本号（不带 `v` 前缀）。
- `hotfix/<major>.<minor>.<patch>`：三段数字版本号（不带 `v` 前缀）。
- `support/<major>.x`：`support/<数字>.x`。

PreToolUse hook 也会拦截**新建本地分支时的命名违规**（`GF102`/`GF103`）：覆盖 `git switch -c/-C/--create/--force-create`、`git checkout -b/-B/--branch`（含 `-bname`/`--branch=name`/短 flag 簇形式）与非删除/重命名/复制/列表模式下的 `git branch <name>`。允许标准 `main`/`develop` 名字和本地 `worktree-*`/`worktree/*` 豁免名（在 `main`/`develop` 上直提仍被拦截），拒绝 `random-topic` 等不合规名；删除（`-d/-D/--delete`）、移动（`-m/-M`）、复制（子命令后的 `-c/-C`）、列表查询 flags 与 `git checkout <branch>` / `git checkout -- <path>` 不按新建分支处理。

### PreToolUse 推送与提交预检口径

- **推送**：`git push --mirror` 在 git 仓库中一律拒绝（会同步所有 refs 含删除，无法安全预检），请改用显式合规分支 refspec（如 `git push origin <branch>` 或 `HEAD:refs/heads/feature/issue-<N>-<slug>`）。`git push --all` / `--branches` 会用只读本地 `git for-each-ref refs/heads`（零联网）枚举所有本地分支逐一执行 `check_push` 预检：只要本地存在 `main`/`develop` 等受保护分支会被一起推送就拒绝，并提示只推当前合规分支 `git push origin <branch>`；若全是合规普通分支则按正常分支与未推送 commit message 规则判定。普通显式 refspec、`--tags` / `refs/tags/...` 推送保持既有行为。
- **Python AST 提交检查**：`git commit` 检查本次提交实际写入的 `.py` 内容并输出 `path:line: PYxxx`——普通 commit 查 index 暂存 blob；`-a`/`--all`（含 `-am` 簇）查将被提交的 tracked `.py` 工作树内容；pathspec commit（`git commit <path> -m ...`、`git commit -- <path>`、目录/glob）只查 `git ls-files --cached --full-name` 匹配到的 tracked/staged `.py` 工作树内容（相对提交所在目录解析）。因此无关的未暂存脏文件、未列进 pathspec 的脏文件和未被 git pathspec commit 提交的 untracked 文件不会误拦干净的 pathspec commit；`-m`/`-F`/`--author` 等参数值不会被当成 pathspec。

## 短期分支只能跟随 issue 删除（禁止手动删除）

`feature/*`、`release/*`、`hotfix/*` 是短期分支，只能由 `issue-branch-lifecycle` GitHub Actions workflow 在所有关联 issue 关闭且没有 open PR 后自动删除：

- 禁止 `git push --delete <branch>`、`git push origin :<branch>` 等远端删分支命令（受保护分支同样禁止删除；删除远端 ref 也会被本地规则拦截）。
- 禁止 `gh pr merge --delete-branch` 或在网页/API 手动删除短期分支；仓库的 `delete_branch_on_merge` 由初始化保持为 `false`。
- 若远端短期分支被误删而关联 issue 仍为 `OPEN`，生命周期看门狗会自动恢复分支。Issue 只关闭、不做物理删除。
- 本地分支引用清理允许执行 `git branch -D <branch>`（本地清理不删远端分支）。
- `support/*` **不属于短期分支**：不自动删除、不受短期分支禁删规则拦截；但它是长期维护分支，也不要随意删除。`main` 与 `develop` 任何情况下都不可删除。

## 典型工作流

所有 PR 合并前，确认 `git-flow` CI 检查通过且所有评审线程 resolved（仓库保护规则要求审批数为 0）。

### Feature

1. 建 issue（例如得到 `#42`）。
2. 从最新 `develop` 拉分支：`git fetch origin develop && git switch -c feature/issue-42-login origin/develop`（或 `feature/login`，但推荐带 `issue-<N>` 以便自动关联与回收）。
3. 提交符合 Conventional Commits 的信息：`git commit -m "feat(auth): add login form"`。
4. 推送本地同名合规分支并开 PR 到 `develop`：

   ```bash
   git push -u origin feature/issue-42-login
   gh pr create --base develop --head feature/issue-42-login --title "feat(auth): add login form" --body "Closes #42"
   ```

5. 检查通过后 **squash merge**（显式 `--squash`，不加 `--delete-branch`）：`gh pr merge <PR号> --squash`。
6. 合并到非默认分支 `develop` 时 GitHub 不会总是自动关闭 issue，生命周期 workflow 会按 `Closes #N` 补关 issue 并清理远端分支；本地可随后执行 `git branch -D feature/issue-42-login` 清理本地引用。

`gh pr merge` 预检口径：不带目标或目标等于当前分支时直接按当前本地分支规则判定，不调用 `gh`；带显式目标（PR 号、URL 或非当前分支名）且在 GitHub remote 仓库时，PreToolUse 会执行一次只读 `gh pr view <target> --json headRefName,baseRefName`（自动带上 `--repo`/`-R` 指定的仓库，10 秒超时），按真实 `headRefName`/`baseRefName` 判定合并方式（feature/release/hotfix 须 `--squash`，`main`→`develop` 同步 PR 须 `--merge`）与 `--delete-branch` 禁删规则。查询失败、`gh` 不可用或超时时会**fail-closed 拒绝**并给出认证/重试指引（绝不回退用当前分支冒充目标 PR）；非 GitHub remote 跳过远端 PR 检查且零 `gh` 调用，`gh pr create` 和普通 git 命令也不调用 `gh`。

### Release（`develop` → `main`）

1. 建发布 issue（例如 `#3`），从 `develop` 拉 `release/<x.y.z>` 分支（如 `release/0.2.0`），推送并开 PR 到 `main`，正文写 `Closes #3`（如 `--body "Closes #3"`）。
2. `git-flow` CI 通过、评审线程全部 resolved 后 **squash merge**（`gh pr merge <PR号> --squash`）。合入 `main` 会自动关闭关联 issue 并回收 `release/*` 远端分支。
3. 在 `main` 的合并提交上打 tag 并推送：

   ```bash
   git fetch origin main && git tag v<x.y.z> origin/main && git push origin v<x.y.z>
   ```

4. **回同步 `main` → `develop` 同步 PR**（见下节，必须用 merge commit）。

### Hotfix（`main` → `main`）

1. 建修复 issue（如 `#7`），从 `main` 拉 `hotfix/<x.y.z>`（如 `hotfix/0.2.1`）。
2. 开 PR 到 `main`（正文 `Closes #7`）→ **squash merge**。
3. 在 `main` 打 tag（例如 `git fetch origin main && git tag v<x.y.z> origin/main && git push origin v<x.y.z>`）。
4. 开 `main` → `develop` 同步 PR（merge commit 合并）。

### `main` → `develop` 同步 PR（必须 merge commit）

发布或热修合入 `main` 后，`main` 出现了新的合并提交。必须开 `main` → `develop` 同步 PR 让 `main` 成为 `develop` 的祖先：

- 配置中的同步白名单精确匹配 `head = main`、`base = develop`：同步 PR 豁免分支命名、`target` 流向与 commit range 检查，但**仍然要求 PR 正文包含 issue 链接**。
- 正文使用 `Refs <完整 GitHub issue URL>` 格式引用关联 issue（避免对非默认分支重复触发关闭语义，同时满足 issue URL 链接规则）：

  ```bash
  gh pr create --base develop --head main \
    --title "chore: sync main back into develop" \
    --body "Refs https://github.com/<owner>/<repo>/issues/<N>"
  ```

- **必须用 merge commit 合并**：`gh pr merge <PR号> --merge`（绝不用 `--squash` 或 `--rebase`，否则 `main` 的 squash 提交与 `develop` 分叉，无法保持主干祖先拓扑），且不加 `--delete-branch`。

## Pull Request 正文与 issue 引用

每个普通 PR 正文必须包含至少一个有效 issue 引用（任一匹配即可）：

- 关闭关键词 + issue 编号：`Closes #42`、`Fixes #42`、`Resolves #42`（也接受 `Close/Closed`、`Fix/Fixed`、`Resolve/Resolved` 及冒号，如 `Resolves: #42`）。
- 跨仓库引用 + 关闭关键词：`Fixes owner/repo#42`。
- 完整 GitHub issue URL：`Closes https://github.com/<owner>/<repo>/issues/42`，或直接粘贴完整 issue URL `https://github.com/<owner>/<repo>/issues/42`。
- 仅写 `Refs #42` 或单独的 `#42` 不满足普通 PR 的 issue 链接规则（`Refs` 搭配完整 issue URL 可通过 URL 规则，推荐普通 PR 直接用 `Closes #N`）。

PR 分支流向严格为：`feature/*` → `develop`、`release/*` → `main`、`hotfix/*` → `main`、白名单同步 `main` → `develop`。

## Conventional Commits 提交规范

格式：`<type>(<scope>)!: <description>`，空一行后写可选正文（第二行必须为空行），提交信息模板中以 `#` 开头的注释行和剪刀行之后的文本会被忽略。

- `type` 白名单（11 个）：`feat`、`fix`、`docs`、`style`、`refactor`、`perf`、`test`、`build`、`ci`、`chore`、`revert`。
- `scope`（可选）：必须匹配 `[a-z0-9][a-z0-9._/-]*`——以小写字母或数字开头，后续只含小写字母、数字、`.`、`_`、`/`、`-`（如 `gitflow`、`api.v2`、`core/cli`）。`feat(Scope): ...`、`feat(bad scope): ...`、`feat(): ...` 均不合规。`!`（breaking change 标记）放在 scope 后或类型后，如 `feat(api)!: ...` 或 `feat!: ...`。
- header（首行）总长度 **≤ 100** 字符；冒号后必须有一个空格；首行首尾不能有多余空格。
- description 不能以句号 `.` 结尾（正文段落结尾可以有句号）。
- merge 提交（`Merge branch ...`、`Merge pull request ...`、`Merge remote-tracking branch ...`、`Merge tag ...`）与 revert 提交（`Revert "..."`）放行，不受类型/长度/尾句号限制。
- 合规示例：`feat(gitflow): add branch rules`、`fix(auth)!: reject expired tokens`、`chore: bump version to 0.2.0`。不合规示例（勿用）：`bad message`、`feat: add cache.`、`feat(Scope): x`。

## Worktree 分支共存约定

原生隔离 worktree 常把本地分支命名为 `worktree-*` 或 `worktree/*`，按以下约定同时满足隔离约束与 Git Flow：

1. **本地提交豁免命名正则**：本地 `worktree-*`（如 `worktree-agent-af64edb74108204ce`）与 `worktree/*` 分支豁免分支命名正则与长度检查，可以正常 `git commit`；但 `main`/`develop` 禁直提规则仍然生效。
2. **禁止推送同名远端 `worktree-*` 分支**：远端建分支 ruleset 白名单只放行 `main`、`develop`、`feature/*`、`release/*`、`hotfix/*`、`support/*`，远端创建 `worktree-*` 也会被拒绝。绝不要执行 `git push origin worktree-...`，或在 `worktree-*` 分支上直接 `git push` / `git push origin HEAD`（隐式同名推送同样会被拦截）。
3. **显式 refspec 映射到合规远端 feature 分支**：使用 `HEAD:refs/heads/feature/issue-<N>-<slug>` 形式把本地 worktree HEAD 推到绑定 issue 的合规远端分支（`<N>` 为 issue 号，`<slug>` 为小写 kebab-case 描述，总长 ≤72）：

   ```bash
   # 通用形式（将 <N>、<slug> 替换为实际值）：
   git push origin HEAD:refs/heads/feature/issue-<N>-<slug>
   # 具体示例：
   git push origin HEAD:refs/heads/feature/issue-42-login
   ```

4. **PR 的 `--head` 指向合规远端分支**：对映射后的远端分支开 PR，`--base` 按分支流向选择（feature → `develop`）：

   ```bash
   gh pr create --base develop --head feature/issue-42-login \
     --title "feat(login): add login form" \
     --body "Closes #42"
   gh pr merge <PR号> --squash
   ```

5. 其他合并规则不变：PR 合并仍用 `--squash`（同步 PR 用 `--merge`），不加 `--delete-branch`，远端短期分支仍由 issue 生命周期 workflow 自动回收。

## 非 GitHub 远端与特殊仓库

- 当仓库 remote 指向非 GitHub 主机（如纯内网 GitLab）时，本地规则照常生效：保护分支禁直提/直推、分支命名与长度、Conventional Commits、禁手动删短期分支。issue 链接与 PR/`gh` 远端规则自动跳过，不强制要求 issue 链接。
- 纯本地仓库（没有任何 remote）的本地开发同样只受本地规则约束。不要把存量仓库的 `master` 分支擅自改名成 `main`：如需映射，先向用户确认。

## 主动检查命令（`/sagittarius:lint`）

需要主动验证当前仓库或指定参数时运行（或让用户运行 `/sagittarius:lint`）：

```bash
# 当前分支命名 + 起点 + 提交区间检查（可加 --root <路径> 指定仓库）
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow check
# 单独检查分支名 / PR 流向 / 分支删除限制 / 提交信息
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow branch feature/issue-42-login
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow target release/0.2.0 main
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow deletion feature/login
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow message --text "feat(auth): add login"
# PR 检查（head/base/body 可显式给；只查 PR 元数据时加 --skip-commits）
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow pull-request feature/issue-42-login develop --body "Closes #42"
# 推送预检（指定 refspec，检查直推保护分支、worktree 远端分支名、删除限制与提交信息）
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow push HEAD:refs/heads/feature/issue-42-login
```

退出码：`0` 通过；`1` 规则违规（stderr 输出 `GF...` 规则码、原因与修复建议）；`2` 环境错误（如非 git 仓库、detached HEAD 且未显式传分支名、配置缺失）。

常见 `GF` 规则码速查：

| 规则码 | 含义 |
| --- | --- |
| `GF101` | 保护分支直提/直开 PR，或 `--protected-only` 分支不匹配 |
| `GF102` / `GF103` | 分支名不匹配 Git Flow 正则 / 超过 72 字符 |
| `GF104` / `GF105` / `GF106` | PR 流向错误 / 直推保护分支 / 分支起点或领先提交数不合规 |
| `GF201`–`GF205` | 提交类型或格式错误 / scope 字符错误 / header 超 100 / 尾句号 / 空消息或空行格式错误 |
| `GF301` | 手动删除受保护或短期分支（含 `--delete-branch`、删除 refspec） |
| `GF401` / `GF402` | PR 缺 issue 引用 / PR 合并方式错误（应 squash 或 merge commit） |
| `GF501` | `worktree-*` / `worktree/*` 被用作远端分支名或 PR `--head`（改用 `feature/issue-<N>-<slug>` 映射） |

## PR 评审循环四命令（status / attach / stop / resume）

`init` 默认在目标仓库部署只读 AI Reviewer workflow `.github/workflows/claude-review.yml`（由仓库自行配置的 `ANTHROPIC_API_KEY` Actions secret 门控，缺 secret 不调用模型；插件本身自包含、不依赖外部 skill 插件或 key）。在已部署该 workflow 的仓库中，用 Bash 调用插件 CLI 管理评审循环，不手工改 `CLAUDE_PLUGIN_DATA` 状态文件，也不需要 slash 命令：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review status [PR_URL_OR_NUMBER] [--root <worktree>] [--session-id <id>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review attach <PR_URL_OR_NUMBER> [--root <worktree>] [--session-id <id>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review stop [PR_URL_OR_NUMBER] [--root <worktree>] [--session-id <id>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review resume [PR_URL_OR_NUMBER] [--root <worktree>] [--session-id <id>]
```

PR 选择器为完整 PR URL 或正整数编号：`status`/`stop`/`resume` 可省略（默认解析当前根 `--session-id` 或 `CLAUDE_SESSION_ID`/`CLAUDE_CODE_SESSION_ID` 拥有的循环，或当前分支唯一关联循环，歧义只报告不猜）；`attach` 必须显式给 PR。`--root` 默认当前目录（须为 git 仓库/worktree）。退出码：`0` 成功（`status` 在循环暂停或未接管时也返回 0）；`1` 权限、校验或远端业务失败；`2` 非法参数/非法选择器或非 git `--root`。

| 命令 | 何时用与边界 |
| --- | --- |
| `review status` | 严格只读：不写本地状态/租约、不发评论、不改 label、不触发评审。报告 **收敛 ≠ 可合并**：只有当前 head 的 Review Ledger `status == converged` 算评审收敛；PR 可合并另看必需 CI、人工未解决线程与 mergeable，普通 CI 失败与人工意见只列出、不自动修。 |
| `review attach` | 非自动路径的显式接管：只有当前根 session（含子代理，按根 `session_id` 归并）在 Bash 直接执行 `gh pr create` 才会被钩子自动登记；MCP 工具创建、网页/手工创建、包装脚本间接创建一律用 `attach`。接管前全量校验同仓库非 fork、`OPEN`、分支映射、干净工作区、head 对齐与 secret 门控；成功后原子暂停本会话旧循环（`superseded-by-attach`，不动旧远端 label）。 |
| `review stop` | **彻底停止远端费用**的唯一本地命令入口：本地置 `stopped` 释放槽位，发一次精确单行 `@claude review stop` 并确保移除 `claude-review:auto` label。label 移除立即阻断后续 `synchronize` 复审；sticky Ledger 的 `unsubscribed` 文本待 `issue_comment` 命令 workflow 在仓库**默认分支**可用后同步（输出如实区分二者）。`SessionEnd`/会话结束只暂停本地（`paused(session-closed)`）并**保留远端订阅**，后续 push 仍可能产生 Anthropic API 按调用计费；彻底停费用用 `stop`（或在 GitHub 评论 `@claude review stop`）。 |
| `review resume` | 恢复前先重读 Ledger 并做全量只读校验（权限、worktree/分支映射、干净工作区、`本地 HEAD == 远端 headRefOid`、无阻塞人工意见/冲突、Ledger 轮次状态允许）：任一不过保持原 `paused` 不变、零远端写、退出 1 列出未通过项。非 `escalated` 恢复绝不重置远端轮次（必要时恢复 label 并发一次精确 `@claude review` 延续原 round）；**只有对 `escalated` 的显式 `resume`** 才是知情预算重置（先恢复 label 再发一次精确 `@claude review`，远端 round 从 1 重计）。`escalated`（含 A→B→A `oscillation`）与人工远端 stop/外部移除 label 绝不自动逆转。 |

**与钩子/唤醒协作入口的关系**：`PostToolUse` `Bash` `asyncRewake`（hook `timeout: 600`）后台分段调用 `review wait` 等待，单段内部预算 540 秒、退避 10→20→30 秒、当前 head 累计 30 分钟无新 Ledger 转 `paused(review-timeout)`；只在当前 head open Important、收敛/escalated、首次需告知暂停、540 秒续等（原样执行 stderr 给出的 `review wait ... --wait-generation <N>` 命令）四类情形以 `exit 2` 唤醒，其余静默 `exit 0`。被 open Important 唤醒时：先跑 `review prepare <PR> --root ... --session-id ...` 门禁与验证计划 → 由当前会话模型亲自改码（只修可执行 Important 代码问题，排除 Nit/Pre-existing/普通 CI/人工意见/图像设计稿，绝不自动合 PR、不改 `REVIEW.md`、不 resolve/dismiss 线程、不 force push/rebase）→ 跑 `review verify <PR>` 原生验证 → 跑 `review publish <PR> --root ... --session-id ... --files <明确相对路径> --message "fix(scope): ..."`（内部重跑门禁与验证、只暂存显式文件、至多一个 Conventional Commit、按显式 refspec `HEAD:refs/heads/<PR 远端 head 分支>` 推送并回 `watching` 续等）。完整参数与生命周期契约见 README「AI review loop CLI」一节。

## 新仓库初始化

未初始化仓库按 `/sagittarius:init` 的标准流程初始化：创建 `develop`、建 issue、从 `develop` 拉 `feature/issue-<N>-init`、提交 GitHub Actions workflow 与云端 runner（不写入目标仓库根 `gitflow.toml`、不写 Makefile、不建 `scripts/`）、开 PR 到 `develop`（`Closes #N`）、squash 合并后补关 issue 与清理短期分支，并设置保护 rulesets 和 `delete_branch_on_merge=false`。绝不直推 `main`/`develop`。
