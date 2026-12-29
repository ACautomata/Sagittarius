---
name: lint
description: Run Sagittarius bundled Python OOP/composition checks and/or Git Flow branch, commit, push, and pull request checks on a repository and report rule codes with fixes.
disable-model-invocation: true
---

# /sagittarius:lint

Use Sagittarius's plugin entry point to check the current repository (or a target directory passed via `--root <path>`). Never rely on the target repository's Makefile, scripts, hooks, or local rule config files.

## 选择检查模式

根据 `$ARGUMENTS` 决定执行哪些检查（未指定模式时默认执行 **Python + Git Flow 两者**）：

- 参数包含 `python` / `pythonlint` 或只传 `--staged`、文件路径等 Python lint 参数：只运行 **Python OOP 检查**（剥掉模式词后透传剩余参数）。
- 参数包含 `gitflow` 或 `branch`/`target`/`commits`/`message`/`base`/`deletion`/`check`/`pull-request`/`pre-push`/`push`/`merge` 等 git-flow 子能力：只运行对应的 **Git Flow 检查**。
- 无参数或默认全量模式：依次运行下面两组命令。

## 1. Python OOP / 组合 AST 检查

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint $ARGUMENTS
```

也可以显式指定 `--root <路径>` 或 `--staged`（不带 `$ARGUMENTS` 里的模式词）：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint --root <目标仓库路径>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint --root <目标仓库路径> --staged
```

## 2. Git Flow 分支 / 提交 / PR 检查

默认检查当前仓库当前分支（自动解析 git toplevel；`--root <路径>` 或 `-C <路径>` 指定其他仓库目录）：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow check --root <目标仓库路径>
```

按用户意图选择更精确的检查（不必每条都跑，按场景组合）：

```bash
# 只查分支名（--protected-only 用于判断是否为保护分支）
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow branch [分支名] --root <目标仓库路径>
# 检查分支起点分支与领先提交数 / 检查指定区间提交信息（不指定区间则用 <起点分支>..<当前分支>）
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow base --branch <分支名> --root <目标仓库路径>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow commits [<range>] --root <目标仓库路径>
# 检查单条提交信息（文本或文件二选一）
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow message --text "<commit message>" --root <目标仓库路径>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow message <消息文件路径> --root <目标仓库路径>
# 检查 PR head/base 流向、issue 引用与提交区间（支持对当前分支或指定 PR head/base/body）
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow pull-request [<head>] [<base>] [--head <分支>] [--base <目标分支>] [--body "<PR正文>" | --body-file <文件>] [--range <区间>] [--skip-commits] --root <目标仓库路径>
# 检查远端分支手动删除限制 / PR 合并方式（squash vs merge commit、--delete-branch）/ 推送 refspec
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow deletion <分支名> --root <目标仓库路径>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow merge [<head>] [<base>] --squash|--merge [--delete-branch] --root <目标仓库路径>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow push <refspec> [<refspec>...] --root <目标仓库路径>
```

提示：对某个未 checkout 的远端 PR 做元数据检查（只关心 head/base/body 而不本地比对提交区间）时，给 `pull-request` 加 `--skip-commits`，避免因未 fetch 对应分支而报环境错误。非 GitHub 远端仓库会自动跳过 issue/PR 远端规则，只保留本地 git 规则。

## 汇总与解释结果

两条命令互相独立运行并汇总报告（一组失败不影响另一组执行）：

- 退出码 `0`：该项检查通过（stdout 有 `OK` 摘要）。
- 退出码 `1`：发现规则违规。逐条列出 stderr 中的位置/上下文、规则码、原因和括号内给出的修复建议，并给出具体修正命令示例。
- 退出码 `2`：环境错误（非 git 仓库、detached HEAD 未传分支、提交区间引用本地不存在、bundled 配置缺失或文件不可读等）。把 stderr 原因告诉用户，并建议如何解决（例如先 fetch 对应 base 分支，或显式传 `--range` / `--head` / `--root`）。

Python 规则码：`PY000`（语法错误）与 `PY101`（模块级自由函数/lambda）、`PY201`（非允许继承）、`PY301`（实例属性超 10 个）、`PY302`（无结构 dict 属性袋）、`PY401`（helper/util 类名）、`PY402`（嵌套类）、`PY403`（纯静态方法工具袋类）、`PY501`（目录名含下划线）、`PY601`–`PY603`（相对 / try 内 / 函数内 import）。给出对应重构建议（移入类方法、用 `typing.Protocol` 接口与组合、拆分职责、包名去下划线、import 移到模块顶部等）。

Git Flow 规则码：

- `GF101` 保护分支直提或保护分支校验失败；`GF102` 分支命名不符正则；`GF103` 分支名超 72 字符；`GF104` PR head→base 流向不符（feature→develop、release/hotfix→main、白名单 main→develop 同步）；`GF105` 直推保护分支；`GF106` 分支起点缺失或无领先提交。
- `GF201` 提交类型/header 格式不符 Conventional Commits；`GF202` scope 字符不符 `[a-z0-9][a-z0-9._/-]*`；`GF203` header 超 100 字符；`GF204` 描述以句号结尾；`GF205` 空消息、首尾空格或第二行非空行（merge 与 `Revert "..."` 提交放行）。
- `GF301` 手动删除受保护或短期分支（`support/*` 非短期分支不受此限）；`GF401` PR 正文缺 `Closes #N` / 跨仓库引用 / issue URL（`main`→`develop` 同步 PR 也要带 URL issue 引用）；`GF402` 合并方式不符（`feature`/`release`/`hotfix` 须 `--squash`，`main`→`develop` 同步须 `--merge`）；`GF501` `worktree-*` 分支推同名远端或作 PR head（改用 `git push origin HEAD:refs/heads/feature/issue-<N>-<slug>` 映射并作为 PR `--head`）。

禁止在目标仓库创建或修改 `gitflow.toml` 或 `python-rules.toml`：Sagittarius 始终只使用插件内置规则配置。也不要在目标仓库运行 `make` 目标来替代上述命令。
