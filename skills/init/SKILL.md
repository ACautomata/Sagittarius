---
name: init
description: Initialize or align a target repository with Sagittarius Git Flow branches, workflows, and rulesets through a feature pull request.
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
- 遇到这个提示时，先停下来**向用户说明并征得用户确认**：确认后将以 `master` 扮演 main 角色——`develop` 从 `master` 的最新 commit SHA 创建，`feature` PR 仍然合入 `develop`；目标仓库的 `protect-main-develop` ruleset `include` 变为 `["refs/heads/master", "refs/heads/develop"]`，`restrict-branch-creation` ruleset 的 exclude 中精确 `"refs/heads/main"` 项替换为 `"refs/heads/master"`（不动 `develop`、不放行 `worktree-*`），两个 workflow 的 `branches: [main, develop]` 触发列表映射为 `branches: [master, develop]`。
- 映射范围边界：以上只改写入目标仓库的 ruleset/workflow 资产与远端初始化基分支；插件全局 `config/gitflow.toml` 与本地 PreToolUse 保护分支名配置保持 `["main", "develop"]` 不变（统一配置原则，不向目标仓库写自定义 `gitflow.toml`），也绝不重命名或强建远端 `main`。普通 `main` 仓库生成的资产与原模板完全一致（默认 `main` 输出字节不变）。
- 只有用户明确表示确认后，你才重新运行带 `--confirm-master` 的命令；不要替用户擅自确认。

## 它会做什么（严格走 Git Flow，全程幂等可重入）

1. 校验 git 仓库、GitHub remote、`gh auth status` 登录与仓库写权限；权限不足或 API 报错不会静默跳过，会给出具体所需权限说明（issue/分支/PR/合并需 `repo` 写权限，推送 workflow 需 `workflow` scope，rulesets 与 `delete_branch_on_merge` 需 admin/maintain 或 fine-grained `Administration` 写权限）。
2. 确认默认分支并确保远端 `develop` 存在（缺失时通过 GitHub `git/refs` API 从默认分支 commit SHA 建 ref，不直推 commit）。
3. 若远端默认分支上已经存在两个标准 workflow 文件（仅 init 用例通过只读 `gh api .../contents/<path>?ref=<default>` 判断 200/404），视为远端已完成初始化：跳过重复建 issue/分支/PR，只幂等收敛本地 `develop`、`delete_branch_on_merge=false` 与 rulesets。否则创建或复用带固定标记 `<!-- sagittarius-init -->` 的初始化 issue（编号 `N`）。
4. 从最新 `origin/develop` 在临时 worktree 创建或复用 `feature/issue-<N>-init` 分支，不弄脏或切换用户当前工作区分支。
5. 只写入 7 个 CI 资产文件：`.github/workflows/git-flow-lint.yml`、`.github/workflows/issue-branch-lifecycle.yml` 以及 `.github/sagittarius/` 下 4 个 runner 脚本与 `gitflow.toml` 副本。**绝不写** `Makefile`、`.githooks/`、根 `gitflow.toml`、`python-rules.toml`、`AGENTS.md`、`scripts/`、`.claude/settings.json` 或根 `CLAUDE.md`。
6. Conventional Commit 提交并正常 push，向 `develop` 开 PR（`gh pr create --base develop ...`，正文含 `Closes #N`）；已有 open PR 时复用。
7. 等待名为 `git-flow` 的必需状态检查通过后执行 squash merge（`gh pr merge ... --squash`）。**绝不传 `--delete-branch`、`--admin` 或 `--force`**，也不要手动执行 `git push --delete` 删除短期分支。
8. 更新本地 `develop` 引用后，在本地检出上用参数列表子进程运行已落盘的 `python3 <checkout>/.github/sagittarius/lifecycle.py --pr <PR号> --repo <owner/repo> --root <仓库根>`，补关关联 issue 并清理绑定的远端短期分支。远端短期分支只由生命周期机制回收，不要手动删。
9. 通过 `gh api --input -` 用 JSON 幂等设置 `delete_branch_on_merge=false`，按名称幂等创建/更新两个 rulesets（已一致不重复 PUT/POST），最后同步本地 `develop` ref 并清理临时 worktree（保留用户原工作分支不切换）。

## 退出码与结果汇报

- **退出码 `0`**：成功（包括本次完成初始化，或重入后幂等收敛完成）。读取 stdout 的各阶段进度行与最终摘要，**分阶段向用户汇报**（develop/issue/分支与 PR/checks 与 squash merge/本地补跑生命周期/rulesets 与本地 develop 同步）。
- **退出码 `1`**：权限、非 GitHub 远端、API、必需检查 `git-flow` 失败或超时、rulesets 403、或 `master` 待确认等失败。stderr 包含明确失败阶段 `[init:<stage>]`、原始原因与可操作修复/权限说明。把非敏感的失败阶段和修复建议告诉用户；中断后重跑 `init` 是安全的，会复用已有 issue、分支与 PR，不会重复建 issue/PR 或重复 POST 已存在的 rulesets。
- **退出码 `2`**：参数非法（如 `--timeout` 小于 1）或 `--root` 指向非 git 仓库目录。提示用户用 `--root` 指定正确的 git 仓库路径或修正参数。
- 汇报时只引用 stdout/stderr 的非敏感文本，绝不打印或读取 token。
