---
name: sync
description: Sync or remove the Sagittarius autoMode soft/hard deny and permissions deny rules in user-level settings.json.
disable-model-invocation: true
---

# /sagittarius:sync

显式同步/移除用户 settings 中 Sagittarius 规则的独立入口（另一写入入口为显式 `setup` 阶段 1，同一用例）。`disable-model-invocation: true`，只在用户输入 `/sagittarius:sync` 时执行。

## 目标文件与边界

写入目标固定为用户级 `$CLAUDE_CONFIG_DIR/settings.json`（`CLAUDE_CONFIG_DIR` 未设或空白时为 `~/.claude/settings.json`），与插件 user、project、local 或 `--plugin-dir` scope 无关；项目级 `.claude/settings.json` 与 `.claude/settings.local.json` 保持不动。

## 根据参数执行（禁止透传 `$ARGUMENTS`）

把 `$ARGUMENTS` 读作字符串精确比较，不拼进 shell：

1. 为空或仅空白字符：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" sync
   ```

2. 去首尾空白后恰为 `remove`：

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" sync remove
   ```

3. 其他任意参数：不运行命令，告知用户仅支持无参数（同步）或 `remove`（移除当前 7+1+13 条规则并清两数组 legacy 旧规则，保留 `"$defaults"` 与自定义条目）。

## 规则合并与清理语义（供解释结果）

内置 `config/settings-rules.json` 四键不变（`soft_deny`、`hard_deny`、`permissions_deny`、`legacy_soft_deny`）；当前规则 7+1+13 条，legacy 白名单 20 条（原 17 条 soft 旧规则 + 0.4.0 改写前的 `Depend on Ports` 与 `Class Shape` 两条旧文案 + 退役 `Worktree Isolation` 完整原文，键名沿用 `legacy_soft_deny`）。

- `autoMode.soft_deny`：合并 7 条当前规则（5 条架构规则、`No Scripts Directory`、Python 专属 `Explicit Imports`），清理 20 条精确全串白名单旧规则。`"$defaults"` 语义：原无数组新建以 `"$defaults"` 开头；已有数组原位保留、原本没有不强补；自定义条目保持原顺序，缺失规则追加末尾。
- `autoMode.hard_deny`：按同一 `"$defaults"` 语义只合并 1 条 `File Write Roots` 并清理同一 20 条白名单；`legacy_removed` 为两数组实际清除出现次数合计（重复逐次计；多词、多句点或大小写不同的近似串与自定义规则保留）。
- `permissions.deny`：只追加缺失的 13 个工具名（含 `EnterWorktree`、`ExitWorktree`），不加 `"$defaults"`、不清 legacy，保留已有项。
- `sync remove`（无需先 sync）：从 `soft_deny`（7 ∪ 20）、`hard_deny`（1 ∪ 20）与 `permissions.deny`（13 工具）剔除全部重复匹配项并打印 `removed` 总数（`legacy_removed=0`），不创建缺失段/数组。
- 写入原子（临时文件 + 原子替换真实目标，保留 symlink 与权限），保留 `env`、`autoMode.environment`、`permissions.allow` 等所有无关键。

## 升级顺序（退役 `Worktree Isolation` 迁移）

1. 先更新插件到含确定性 Agent PreToolUse 隔离 hook 与新 `sync` 的版本。
2. 紧接着由用户显式运行 `/sagittarius:sync`（模型不代跑），一次清双数组并保留配置。纯升级清理首选独立 `sync`（`setup` 阶段 1 虽同清理但会继续仓库初始化）。
3. 运行 `/sagittarius:doctor` 确认三类规则均「已全部同步」，此后由确定性 hook 负责 worktree 隔离门禁。

> 警告：第 2 步完成前，退役 `Worktree Isolation` 字符串无论留在 `hard_deny` 还是手动移进 `soft_deny`，分类器误判都会继续；插件更新与新 hook 都不会替用户删它，手动搬动同样无效。

卸载顺序不变：先 `/sagittarius:sync remove`，再卸载插件。

## 汇报、退出码与敏感信息保护

- 简短汇报 settings 路径、新增/清理/移除条数与 `changed=True/False`：退出码 `0` 成功（含幂等）；`1` 读取/类型校验/写入失败（原子替换前失败，原文件未修改）；`2` 参数不支持（CLI 零写入）。非零时说明原文件未改、转告非敏感原因（如 JSON 损坏、类型不符）并建议先修文件/权限。
- 绝不用 `cat`、Read 等打印整份 `settings.json`（`env` 可能含密钥或私人配置），只引用非敏感输出。
