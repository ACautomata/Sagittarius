---
name: doctor
description: Report whether user settings contain the Sagittarius autoMode and permissions rules and whether the repository is initialized.
disable-model-invocation: true
---

# /sagittarius:doctor

对 Sagittarius 用户 settings 同步状态与仓库本地 Git Flow / AI review 状态做全程只读诊断（`disable-model-invocation: true`，用户显式调用）。doctor 只读文件、`CLAUDE_PLUGIN_DATA` 标记与本地 `git` 只读查询：不写 `settings.json` 或状态、不改仓库、零 `gh` 调用与零网络请求；模型也不代跑 `/sagittarius:sync`。

## 运行命令

默认检查当前目录对应仓库与用户 settings；`$ARGUMENTS` 明确给出本地目录路径时确认其为路径后作为 `--root` 的独立参数传入（不把 `$ARGUMENTS` 不加引号拼进 shell）：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" doctor
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" doctor --root <目标仓库路径>
```

## 解读输出

1. **用户 settings 规则同步状态**
   - `未找到用户 settings`：尚未同步，输出建议运行 `/sagittarius:sync`。
   - `autoMode.soft_deny` 与 `autoMode.hard_deny`：各查缺失数（当前 7 条 soft、1 条 hard `File Write Roots`）与旧条目数，均为 0 才显示 `已全部同步`，否则用 ` / ` 拼接非零的 `缺少 N 条` / `存在 M 条待清理旧条目`。旧条目来自 **20 条 legacy 白名单**（含退役 `Worktree Isolation` 与 0.4.0 改写前的 `Depend on Ports` / `Class Shape` 两条旧文案），在两个数组分别按白名单字符串是否出现计数（同串重复只计一次）——手动在两数组间搬动退役规则不跑 `sync` 仍会报待清理。
   - `permissions.deny`：只报 13 个禁用工具缺失条数（`已全部同步` 或 `缺少 N 条`），不查 `"$defaults"` 或 legacy。
   - 有缺失或旧条目时：把 doctor 的建议转告用户（请用户显式运行 `/sagittarius:sync`），自己只给建议不代执行。
   - 输出 `用户 settings 读取/校验未通过（doctor 未修改文件）：`（JSON 语法或字段结构非法）后仍继续仓库分节：告知用户文件未被改动，需先手动修复 settings 格式再考虑同步。

2. **本地 Git Flow readiness（与 SessionStart 同一本地 probe）**
   - 报告是否 git 仓库、当前分支（或 `detached`）、本地 `develop` 是否存在，以及 `git-flow-lint.yml`、`issue-branch-lifecycle.yml` 是否在工作树或本地 `develop` 树内存在（仅用本地 `rev-parse`/`show-ref`/`cat-file -e`，留在 `main` 也能判就绪）。
   - `已就绪` = 本地 `develop` 与两个 workflow 均在；未就绪时把「合规提示」解释给用户：通过 `feature/issue-<N>-<slug>` 分支和目标 `develop` 的 PR（不直推保护分支）补齐，或运行 `/sagittarius:init`（非 git 目录提示用 `--root` 指定仓库）。

3. **本地 AI review 资产与启用状态（纯本地只读）**
   - 报告 AI review workflow 在工作树/`develop` 树存在性及 `sagittarius-ai-review-asset-version` 版本标记线索（仅工作区文件可读时给出值；仅在 `develop` 树内时白名单 `cat-file -e` 只确认存在性，输出会说明）。
   - 本地 `secret-missing` 禁用标记（由本地 remote URL 解析仓库 slug 查本地标记文件）：
     - 已设置：展示原因 `secret-missing` 并给出「配好 secret 后重跑 init」指引——用户在 GitHub **Settings → Secrets and variables → Actions** 自配 `ANTHROPIC_API_KEY`（勿在对话贴 key），重跑 `init` 清标记启用，此前暂停的循环再显式 `resume`。
     - 未设置：说明本地无 `secret-missing` 标记（doctor 不联网查远端 secret，也不改标记）。

## 退出码约定

- `0`：完成诊断（含未同步、未找到 settings、JSON 校验失败、未就绪等所有业务状态）。
- `2`：命令行参数用法错误（如未知选项），按 stderr 修正后重跑。汇报按三节如实分述状态与建议。
