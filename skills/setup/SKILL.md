---
name: setup
description: Explicit one-click setup that syncs Sagittarius rules into user-level settings.json and initializes a target GitHub repository for Git Flow.
disable-model-invocation: true
---

# /sagittarius:setup

这是懒人一键配置入口，**仅由用户显式运行**（`disable-model-invocation: true`，模型不得主动代用户调用，也不走自动初始化路径）。只有用户显式输入 `/sagittarius:setup` 时才执行本文件的步骤。

与 `/sagittarius:init` 不同，它会做两类**真实变更**：

1. **阶段 1（写用户级 settings）**：执行与 `/sagittarius:sync` 默认模式完全相同的同步，原子写入用户级 `$CLAUDE_CONFIG_DIR/settings.json`（未设置 `CLAUDE_CONFIG_DIR` 时为 `~/.claude/settings.json`）：合并 7 条 `autoMode.soft_deny`、1 条 `autoMode.hard_deny`（仅 `File Write Roots`）与 13 条 `permissions.deny`，按精确白名单从 `autoMode.soft_deny` 与 `autoMode.hard_deny` 两个数组同时清理 18 条已知旧规则（原 17 条 soft 旧规则 + 退役的 `Worktree Isolation`；资产键名 `legacy_soft_deny` 沿用但服务双数组清理，汇总打印两数组的 `legacy_removed` 合计条数），保留 `"$defaults"` 位置语义、用户自定义条目与 `env` 等无关键。**绝不写项目级 `.claude/settings.json` 或 `.claude/settings.local.json`**。注意：为纯升级清理退役的 `Worktree Isolation` 时，首选用户显式运行独立的 `/sagittarius:sync` 再用 `/sagittarius:doctor` 验证（在第 2 步 `sync` 完成前，无论规则留在 `hard_deny` 还是手动挪到 `soft_deny`，分类器误判都会继续；更新插件本身不替用户删它），本 `setup` 入口会在阶段 1 后继续进入阶段 2 仓库初始化。
2. **阶段 2（改远端仓库）**：在目标 git 仓库执行与 `/sagittarius:init` 完全相同的 bootstrap 初始化：校验 GitHub remote、`gh` 登录/权限并用只读 `gh secret list --json name` 核对 `ANTHROPIC_API_KEY` 名称是否存在（403 权限失败退出 1 并给权限说明，预检阶段零远端 mutation），创建或确认远端 `develop` ref、创建初始化 issue、拉 `feature/issue-<N>-init` 分支、推送 8 个 `.github/` CI 资产（原有 7 个 Git Flow 文件 + `.github/workflows/claude-review.yml`，绝不写 `REVIEW.md`/`Makefile`/`scripts/`）、开正文含 `Closes #N` 与 `<!-- sagittarius-init -->` 的 PR 到 `develop`、只等 `git-flow` 必需 check 通过后 squash merge、补关 issue 与清理远端短期分支、设置 `delete_branch_on_merge=false` 并创建/更新 rulesets（ruleset 必需检查仍只有 `git-flow`，AI review workflow 对 init 分支/`sagittarius-init` 标记 PR 精确豁免）。同仓库非 fork 缺 `ANTHROPIC_API_KEY` 时资产照部署、远端 preflight 报告 `disabled: secret-missing`（annotation/summary/output）并以失败结束（不静默绿勾），非 fork label 步骤仍以 `always()` 只创建仓库 label（不自动给 PR 加 label，fork PR 不执行），在 `CLAUDE_PLUGIN_DATA` 写按仓库禁用标记；fork PR 无仓库 secrets，preflight 以 `skipped: fork-refused`（notice+summary）正常跳过并 exit `0`（不调用模型、不写 label、不冒充评审通过）。摘要分别汇报 `Git Flow readiness` 与 `AI review readiness`；绝不在对话中索要 API key 或代写 secret，提示用户去 GitHub **Settings → Secrets and variables → Actions** 自行配置后重跑 `init`/`setup`。AI Reviewer 只读评审，本地修复由当前会话模型完成。目标始终包含 `issue`、远端 `分支`（branch/ref）、`PR`（含 squash 合并）与 `ruleset` 等远端写操作；全程幂等可重入。

## 安全解析参数（禁止把 `$ARGUMENTS` 原样拼进 shell）

只把 `$ARGUMENTS` 作为文本阅读，识别用户是否给出了仓库路径、超时秒数或已确认的 `--confirm-master` 意图；**严禁**将 `$ARGUMENTS` 原文直接拼接或插值进任何 bash 命令字符串。按下面对应形式执行：

1. **默认（当前工作目录 cwd 作为目标仓库）**：运行

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup
   ```

2. **用户给出了目标仓库路径**：把该路径作为独立的一个参数值传递（`<仓库路径>` 处替换为单个路径参数，必要时用单引号或双引号把这一个路径整体括住，路径前后保留空格分隔；不要把路径与 flag 混成一个字符串，也不要把 `$ARGUMENTS` 整串塞进来）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup --root <仓库路径>
   ```

3. **默认分支为 `master` 的确认规则（不擅自改名）**：若命令以退出码 1 提示远端默认分支为 `master`、需要 `--confirm-master`，先停下来向用户说明（将以 `master` 扮演 main 角色从最新 commit 建 `develop`，feature PR 仍合入 `develop`，绝不把 `master` 改名成 `main`）。**仅当用户明确确认 master 映射后**，才附加该 flag 重新运行（可与独立的 `--root` 与路径参数组合）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup --confirm-master
   ```

可选参数 `--timeout <秒数>`（默认 600，必须是 `>= 1` 的整数）用于限制等待必需检查 `git-flow` 的秒数；若用户明确给出正整数秒数，将 `--timeout` 与该整数作为两个分离参数附加。参数非法时命令以退出码 2 退出且**不会执行任何写入**。

注意：`--root` 只改变阶段 2 的目标仓库路径；阶段 1 写入的 settings 目标**永远**是 `$CLAUDE_CONFIG_DIR/settings.json`，不受 `--root` 影响。命令内部直接调用 Python 用例对象，不 fork 子进程跑 `sync && init`。

## 退出码与两阶段结果汇报

- **退出码 `0`（两阶段都成功）**：读取 stdout 的非敏感摘要，向用户汇报阶段 1 的 settings 路径与新增/清理条数（以及 `changed=False` 的幂等情况），并汇报阶段 2 的 `develop`、初始化 issue、PR squash merge、生命周期清理、rulesets 结果，以及分开的 `Git Flow readiness` 与 `AI review readiness`（若因缺 `ANTHROPIC_API_KEY` 禁用，说明如何在 GitHub Settings → Secrets and variables → Actions 自行配置 secret 后重跑启用，切勿让用户在对话里贴 key）。
- **阶段 1 失败（退出码非零，stderr 含「阶段 1 用户 settings 同步失败，未执行仓库初始化」）**：说明阶段 1 因 settings JSON 损坏、字段形状非法或写盘权限等原因在写入前/原子写时失败，原 settings 未被破坏，且**阶段 2 仓库初始化根本没有执行**。请用户先手动修复该 settings 文件的格式或文件权限，不要建议绕过校验。
- **阶段 2 失败但阶段 1 已成功（退出码 `1` 或 `2`）**：stdout 与 stderr 都会明确报告「阶段 1：用户 settings 同步已完成（保留不回滚）」以及「阶段 2：仓库初始化失败」。向用户**如实同时汇报这两点**：第一阶段用户 settings 已经写入并保留（不回滚），第二阶段失败的具体阶段/原因（非 git 目录、非 GitHub remote、`gh` 未登录、权限不足、`master` 待确认、必需 check 失败或超时等）。所需权限参考：issue/分支/PR/合并需仓库写权限（classic `repo` scope 或 fine-grained Contents/Issues/Pull requests 写权限）；推送 `.github/workflows/` 需 `workflow` scope；rulesets 与 `delete_branch_on_merge` 需 admin/maintain 角色或 fine-grained `Administration: Read and write`；未登录先执行 `gh auth login`。非 git 目录或路径问题（退出码 `2`）提示用 `--root` 指向正确的 git 仓库。
- **绝不隐瞒或绕过失败**：第二阶段失败时，不要建议用户手动改 settings 去绕过权限或检查，也不要假装整条命令成功。修复原因后可安全重跑 `/sagittarius:setup` 或 `/sagittarius:init`（幂等，复用既有 issue/PR，不重复创建）。
- **敏感信息保护**：只引用 stdout/stderr 的非敏感摘要与错误文本；**绝不**用 `cat`、Read 或其他方式把整份 `settings.json` 打印到对话里（其中 `env` 可能含密钥），也不打印或读取 token。
