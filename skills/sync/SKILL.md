---
name: sync
description: Explicitly sync or remove the Sagittarius autoMode soft/hard deny and permissions deny rules in user-level settings.json.
disable-model-invocation: true
---

# /sagittarius:sync

这是 Sagittarius 插件**唯一**会写入用户 settings 的入口，仅供用户显式调用（`disable-model-invocation: true`，模型不得主动代用户执行）。只有在用户显式输入 `/sagittarius:sync` 时才执行下面的步骤。

## 目标文件与边界

- 写入目标固定为**用户级** `$CLAUDE_CONFIG_DIR/settings.json`（未设置 `CLAUDE_CONFIG_DIR` 时为 `~/.claude/settings.json`）。无论插件以 user、project、local 还是 `--plugin-dir` 哪种 scope 安装，目标都是这个用户级文件。
- **绝不**写项目级 `.claude/settings.json` 或 `.claude/settings.local.json`。

## 根据参数执行（禁止直接透传 `$ARGUMENTS` 到 shell）

先读取 `$ARGUMENTS`（用户参数原文）并仅做字符串比较；**不要**把 `$ARGUMENTS` 拼接进任何 shell 命令：

1. **`$ARGUMENTS` 为空或仅空白字符（无参数，默认同步）**：运行

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" sync
   ```

2. **`$ARGUMENTS` 去除首尾空白后恰好等于 `remove`**（卸载前精确移除插件规则）：运行

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" sync remove
   ```

3. **其他任何 `$ARGUMENTS`**：不运行任何写命令，直接告知用户 `/sagittarius:sync` 仅支持两种形式：无参数（同步规则）或参数 `remove`（移除插件当前写入的 7+2+13 条规则，并清除 `soft_deny`/`hard_deny` 两数组中的 17 条 legacy 白名单旧规则，保留 `"$defaults"` 与用户自定义条目）。

## 默认同步内容说明（供向用户解释）

- `autoMode.soft_deny`：合并 7 条插件规则（5 条语言中立架构规则 + 独立的 `No Scripts Directory` + 明确限定 Python 的 `Explicit Imports`），按精确全串白名单清理 17 条已知旧规则，保留 `"$defaults"` 位置语义（原本没有列表时新建含 `"$defaults"`；已有则原位保留；原本不含则不强补）与用户自定义条目。
- `autoMode.hard_deny`：同样按 `"$defaults"` 语义幂等合并 `Worktree Isolation` 与 `File Write Roots` 两条原文，并按同一 17 条精确全串白名单清理其中残留的已知旧规则（同步汇总打印的 `legacy_removed` 清理数为 `soft_deny` 与 `hard_deny` 两数组清除条目的合计出现次数；前缀/后缀略有改动的近似串、大小写不同的近似串与用户自定义规则一律保留）。
- `permissions.deny`：只幂等追加 13 个禁用工具名（不加 `"$defaults"`，不做 legacy 字符串规则清理），保留用户已有条目。
- `sync remove` 无需先跑同步：会直接从 `soft_deny`（当前 7 条 ∪ 17 条 legacy）与 `hard_deny`（当前 2 条 ∪ 17 条 legacy）及 `permissions.deny`（13 个工具名）精确剔除全部重复匹配项并汇总打印 `removed` 总数（含 legacy 出现次数），不存在的段或数组不会被创建。
- 写入是原子的，保留 symlink 与文件权限，并保留 `env`、`autoMode.environment`、`permissions.allow` 等所有无关键。

## 结果汇报与敏感信息保护

- 根据命令退出码与 stdout/stderr 向用户做**简短摘要汇报**：写入的用户 settings 路径、新增/清理/移除的规则条数、是否实际改动文件。
- **绝不**用 `cat`、Read 或其他方式把整份 `settings.json` 打印到对话里（其中 `env` 等键可能含密钥或私人配置）。
- 若命令退出码非零：说明命令在写盘前已失败、原 settings 文件未被修改，并将非敏感的错误原因转告用户（如目标 JSON 格式损坏、字段类型不符、参数不受支持等）。
