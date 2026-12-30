---
name: doctor
description: Report whether user settings contain the Sagittarius autoMode and permissions rules and whether the repository is initialized.
disable-model-invocation: true
---

# /sagittarius:doctor

对 Sagittarius 的用户 settings 规则同步状态与目标仓库本地 git-flow 初始化状态做**全程只读**诊断（`disable-model-invocation: true`，由用户显式调用）。doctor 自身绝不写任何 `settings.json`、绝不修改仓库文件或分支、绝不联网调用写接口。

## 运行诊断命令

默认检查当前工作目录对应的仓库与用户 settings：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" doctor
```

若用户通过 `$ARGUMENTS` 明确提供了目标仓库目录路径，确认它是一个本地目录路径后作为 `--root` 的单独参数传入（不要把 `$ARGUMENTS` 不加引号直接拼进 shell）：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" doctor --root <目标仓库路径>
```

## 解读输出

1. **用户 settings 规则同步状态**：
   - 「未找到用户 settings」：用户尚未同步规则，且 doctor 没有创建任何文件或目录。
   - 三类规则中，`autoMode.soft_deny` 与 `autoMode.hard_deny` 两行都会按当前数组里的残留情况显示：仅当缺失数与待清理旧条目数都为 0 时显示「已全部同步」，否则把非零的「缺少 N 条」与「存在 M 条待清理旧条目」用 ` / ` 组合输出（18 条 legacy 白名单——原 17 条 soft 旧规则 + 退役的 `Worktree Isolation`，资产键名 `legacy_soft_deny` 沿用但服务双数组——同时检查 `soft_deny` 与 `hard_deny` 两数组，按不同白名单字符串计数，重复出现只计一次；当前 `hard_deny` 只检查 1 条 `File Write Roots` 是否缺失，7 条 soft 与 13 个 `permissions.deny` 工具同理统计缺失）；`permissions.deny` 只统计缺失工具名，不涉及 `"$defaults"` 或 legacy 白名单。用户若只手动把退役 `Worktree Isolation` 在 `hard_deny` 与 `soft_deny` 之间搬动而不运行 `sync`，同样会报告 `存在 M 条待清理旧条目` 与未全部同步。
   - 当存在缺失或待清理旧条目时，输出会建议用户显式运行 **`/sagittarius:sync`**。**不要**自行替用户执行 `/sagittarius:sync`，只向用户说明并给出建议。
   - 若提示用户 settings JSON 解析失败或结构不符：告诉用户 doctor 未改动文件，需先手动修复 settings 文件格式后再考虑同步。

2. **本地 Git Flow readiness 分节**（纯本地只读，不联网）：
   - 是否为 git 仓库、当前分支名（或 `detached`）、本地是否存在 `develop` 分支。
   - `.github/workflows/git-flow-lint.yml` 与 `.github/workflows/issue-branch-lifecycle.yml` 两个标准 workflow 是否存在（**工作树或本地 `develop` 分支树内**存在其一即可，与 SessionStart 共用同一本地只读 probe；因此 init 后留在 `main` 不切分支也会判为已就绪）。
   - 「已就绪」表示本地 `develop` 分支存在且两个标准 workflow 均存在（工作树或本地 `develop` 树）；否则把输出中的**合规提示**解释给用户：应通过 `feature/issue-<N>-<slug>` 分支与目标为 `develop` 的 PR（不直推受保护分支）按 Git Flow 流程补齐缺失项。

3. **本地 AI review 资产与启用状态分节**（同样纯本地只读，零 `gh` 调用、零网络请求）：
   - 本地 AI review workflow（路径来自共享常量与探测快照）在工作树或本地 `develop` 树的存在情况，以及从工作区文件读到的资产版本标记线索（`sagittarius-ai-review-asset-version`；仅在本地 `develop` 树内存在时说明只读白名单只确认存在性）。
   - 按仓库本地「缺 secret 禁用标记」状态：若存在则展示禁用原因 `secret-missing`，并给出「配好 secret 后重跑 init」指引（请用户自行在 GitHub Settings → Secrets and variables → Actions 配置 `ANTHROPIC_API_KEY`，切勿在对话粘贴 key；配好后重跑 `init` 清除禁用标记启用，此前因 `secret-missing` 暂停的循环仍需显式 `resume`）。若未设置则如实说明本地无禁用标记（`doctor` 不联网查询远端 secret，也不清除标记）。

## 退出码约定

- 正常完成诊断恒为退出码 `0`（包括规则未同步、未找到 settings 或未就绪的情况）。
- 退出码 `2` 表示命令行参数用法错误（例如传入了未知选项）。
