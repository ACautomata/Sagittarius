---
name: setup
description: Explicit one-click setup that syncs Sagittarius rules into user-level settings.json and initializes a target GitHub repository for Git Flow.
disable-model-invocation: true
---

# /sagittarius:setup

用户显式一键入口（`disable-model-invocation: true`）：仅用户输入 `/sagittarius:setup` 时执行，模型不主动代调用。SessionStart 自动初始化只跑 `init` CLI，绝不走本命令写 settings。内部直接调 Python 用例（不 fork `sync && init` 子进程），顺序执行阶段 1 → 阶段 2。

## 两阶段边界

- **阶段 1：同步用户 settings**（与无参数 `/sagittarius:sync` 同一用例）：原子写入 `$CLAUDE_CONFIG_DIR/settings.json`（未设或空白时为 `~/.claude/settings.json`），合并 7 条 `soft_deny`、1 条 `autoMode.hard_deny`（`File Write Roots`）与 13 条 `permissions.deny`，按 20 条精确白名单从两数组同时清旧规则（含退役 `Worktree Isolation` 与 0.4.0 改写前的两条旧文案，键名沿用 `legacy_soft_deny`，`legacy_removed` 为两数组合计出现次数），保留 `"$defaults"` 位置语义、自定义项与 `env` 等无关键。绝不写项目级 `.claude/settings.json`/`.local.json`。
  - 用户只为清理退役 `Worktree Isolation` 时：建议改跑独立 `/sagittarius:sync` 再 `/sagittarius:doctor`（`setup` 会继续阶段 2）。`sync` 完成前旧规则无论在 `hard_deny` 还是手动移到的 `soft_deny` 都继续引发分类器误判；更新插件本身不删它。
- **阶段 2：仓库 bootstrap**（与 `/sagittarius:init` 同一用例，幂等可重入）：产出 `issue`、远端 `分支`（`develop` 与 `feature/issue-<N>-init`）、`PR`（`Closes #N` 与 `<!-- sagittarius-init -->`）与 `ruleset`（`delete_branch_on_merge=false` 与两个保护 rulesets）：
  - 预检校验 GitHub remote、`gh` 权限并用只读 `gh secret list --repo <owner/repo> --json name` 核对 `ANTHROPIC_API_KEY` 名称（403 退出 1 且远端零 mutation，本地按结果写 secret 禁用标记）。只写 8 个 `.github/` CI 资产（含 `.github/workflows/claude-review.yml`；不写 `REVIEW.md`/`Makefile`/`scripts/`/根 `gitflow.toml`），依次等 `git-flow` 与 `AI review` 两个必需检查通过后 squash merge（init PR 在 preflight 被 `skipped: init-exempt` 豁免：零模型调用、零 AI 线程、绿勾非评审通过；无 `--delete-branch`/`--admin`/`--force`），生命周期回收远端分支，绝不直推保护分支。ruleset 必需检查为 `git-flow` 与 `AI review`。
  - AI review 门控同 `init`：`review` job 命名为 `AI review`（ruleset 必需检查 context）且无 job 级 `if`；init PR 在 preflight 报 `skipped: init-exempt`（notice+summary）exit 0（不调模型、不留 AI 线程、绿勾是豁免而非评审通过）；非 fork 缺 key 报 `disabled: secret-missing`（annotation/summary/output + exit 1 红叉），非 fork label 步骤仍以 `always()` 只建仓库 label（init-exempt 跳过）；fork PR 报 `skipped: fork-refused`（notice+summary）exit 0（不调模型、不写 label、不冒充评审通过）。`review_mode: enforce` 下 open Important 未通过即 `AI review` 检查失败、不能合并；非 draft PR 的 `pull_request` 事件上 Action 返回 `skipped` 时，也只有当前 head 的 Review Ledger 已 `converged` 才报告绿勾，否则 `verdict` 步骤报错并 exit 1（堵住未订阅 push/重跑/stop 等 skip→绿漏洞）。AI Reviewer 只读，本地修复由当前会话模型做。

## 安全解析参数（禁止 `$ARGUMENTS` 拼进 shell）

把 `$ARGUMENTS` 只当文本阅读以提取路径、正整数 `--timeout` 秒数或已确认的 `--confirm-master` 意图；严禁把 `$ARGUMENTS` 原文拼接或插值进 bash。`<仓库路径>` 作单个参数传递（必要时整体加引号、与 flag 分开）：

1. 默认（cwd 为目标仓库）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup
   ```

2. 指定目标仓库路径：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup --root <仓库路径>
   ```

3. `master` 确认分支：命令因默认分支为 `master` 退出 1 提示 `--confirm-master` 时，先向用户说明（`master` 扮 main 角色从最新 commit 建 `develop`，feature PR 仍入 `develop`，绝不改名 `main` 或强建远端 `main`），仅用户明确确认后附加重跑（可与 `--root` 组合）：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup --confirm-master
   ```

`--timeout <秒数>`（默认 600，`>= 1` 整数）分两个独立参数附加；命令行参数非法（`--timeout` 非正整数或未知 flag）以 `2` 在阶段 1 前退出、零写入。`--root` 只改阶段 2 仓库路径，settings 目标永远不变。

## 退出码与汇报（完成标准）

- **`0`**：汇报阶段 1（settings 路径、增删条数、`changed=False` 幂等）与阶段 2（`develop`、issue、PR squash merge、生命周期、rulesets，以及分开的 `Git Flow readiness`/`AI review readiness`）。
- **阶段 1 失败（`1`，stderr 含「阶段 1 用户 settings 同步失败，未执行仓库初始化」）**：JSON 损坏/字段非法/权限原因在原子写前或原子写时失败，原 settings 未损、阶段 2 未跑。请用户先手动修格式/权限，不建议绕过。
- **阶段 2 失败但阶段 1 成功（`1` 或 `2`）**：stdout/stderr 都有「阶段 1：用户 settings 同步已完成（保留不回滚）」与「阶段 2：仓库初始化失败」。如实同报「阶段 1 已写入且保留不回滚」与阶段 2 失败原因（路径/参数 `2` 或权限/API/check/`master` `1`）：
  - 权限参考：issue/分支/PR/合并需 classic `repo` 或 fine-grained Contents/Issues/Pull requests 写；workflow 文件需 `workflow` scope；rulesets 需 admin/maintain 或 `Administration: Read and write`；未登录先 `gh auth login`。
  - 修复后可安全重跑 `setup` 或 `init`（幂等复用 issue/PR），不建议改 settings 绕过检查。
- **敏感信息**：不索要/代写 API key、不让人在对话贴 key；指引用户自行到 GitHub **Settings → Secrets and variables → Actions** 配 `ANTHROPIC_API_KEY` 后重跑（此前缺 secret 暂停的循环仍需显式 `resume`）。绝不用 `cat`/Read 打印整份 `settings.json`（`env` 可能含密钥）或 token。
