---
name: lint
description: Run Sagittarius Python OOP and/or Git Flow checks on a repository and report rule codes with fixes.
disable-model-invocation: true
---

# /sagittarius:lint

用插件入口与内置 `config/python-rules.toml`、`config/gitflow.toml` 检查仓库。不依赖目标仓库 Makefile、脚本、本地 hooks 或规则配置替代下列命令，不在目标仓库创建/修改 `python-rules.toml` 或 `gitflow.toml`。

## 选择模式（安全解析 `$ARGUMENTS`）

把 `$ARGUMENTS` 当文本解析模式与参数，剥掉模式词后把合法 flag/路径作为独立参数传给 CLI；不把 `$ARGUMENTS` 整串原样（尤其不加引号）拼进 shell：

- 含 `python`/`pythonlint`，或只给 Python 参数（`--staged`、`.py` 路径等）：只跑 **1. Python**。
- 含 `gitflow` 或 `branch`/`target`/`base`/`commits`/`message`/`check`/`pull-request`/`deletion`/`merge`/`push`/`pre-push`：只跑所选 **2. Git Flow** 子命令（可组合）。
- 无参数或只给 `--root <路径>`（默认全量）：两组**独立运行**后合并汇报（一组失败不挡另一组）。

下列命令默认查当前 git toplevel；目标目录或全部子命令的 `--root <目标仓库路径>`（gitflow 亦可用 `-C`）按需作为独立参数附加。

## 1. Python OOP / 组合 AST 检查

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint --staged
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint <文件路径...>
```

范围：显式文件只查列出文件；`--staged` 查暂存变更 `.py` 的 index blob；默认查全部 tracked `.py` 工作树（非 git 目录回退扫描工作区）。

## 2. Git Flow 检查

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow check
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow branch [分支名] [--protected-only]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow target <head> <base>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow base [--branch <分支名>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow commits [<range>]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow message --text "<commit message>"
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow message <消息文件路径>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow pull-request [<head>] [<base>] [--body "<正文>"] [--skip-commits]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow deletion <分支名>
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow merge [<head>] [<base>] --squash|--merge|--rebase [--delete-branch]
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" gitflow push [<refspec>...] [--delete] [--skip-commits]
```

补充选项：`pull-request` 另支持 `--head`/`--base`/`--body-file`/`--range`（未 checkout 远端 PR 只查元数据时加 `--skip-commits` 避免区间报错）；`merge` 也可写 `--method <squash|merge|rebase>`；`push` 省略 refspec 默认查当前分支；`pre-push` 从 stdin 读 pre-push 行（有 stdin 才用）；`commits` 默认 `<起点>..<当前分支>`。非 GitHub 远端自动跳过 issue/PR 远端规则；纯本地仓库无远端 `gh` 预检。

## 汇总与解释结果（完成标准）

每条已运行检查按退出码汇报，违规逐条列全不互相掩盖：

- `0`：通过（stdout 有 `python-rules lint: OK (...)` 或 `git-flow lint: OK`）。
- `1`：规则违规：
  - Python stderr 为 `ERROR: <path>:<line>: PYxxx <message>`：给出位置、规则码、原因与重构方案（收进类方法、`Protocol`/`ABC` 接口组合注入、拆职责控属性、领域概念类名、包名去下划线、顶部绝对 import）。
  - Git Flow stderr 为 `ERROR: GFxxx <message> (fix: <hint>)`：保留规则码、原因、括号内建议并给修正命令示例。
- `2`：环境/参数错误（非 git 仓库、detached HEAD 未给分支、区间引用缺失、文件不可读、配置缺失）：转告 stderr 原因与解决法（先 fetch base、显式 `--range`/`--head`/`--root` 等）。

规则码速查（含义与修改方向）：

- **Python**：`PY000` 语法错误；`PY101` 模块级自由函数（除 `main` 与外部宿主入口）/lambda；`PY201` 实现继承（仅允许 Protocol/ABC 接口、异常、数据声明基类与外部宿主接口）；`PY301` 实例属性超 10（非豁免类）；`PY302` `self.context` 等无结构 dict 属性袋；`PY401` helper/下划线类名；`PY402` 嵌套或函数内类（纯声明式元数据嵌套类除外）；`PY403` 纯静态工具袋类；`PY501` 包目录含下划线；`PY601`–`PY603` 相对/`try` 内/函数或类体内 import。
- **Git Flow**：`GF101` 保护分支直提/`--protected-only` 不符，`GF102` 命名正则，`GF103` 超 72，`GF104` 流向（`feature`→`develop`、`release`/`hotfix`→`main`、白名单 `main`→`develop`），`GF105` 直推保护分支，`GF106` 起点/无共同祖先/无领先提交；`GF201` 格式/类型，`GF202` scope（`[a-z0-9][a-z0-9._/-]*`），`GF203` header 超 100，`GF204` 尾句号，`GF205` 空消息/首尾空格/第二行非空（merge 与 `Revert "..."` 豁免格式类检查）；`GF301` 手动删保护/短期分支（`support/*` 不受此限，本地 `git branch -D` 限非保护分支）；`GF401` 缺 issue 引用/URL（同步 PR 也须 URL 引用）；`GF402` 合并方式（须 `--squash` 或同步 `--merge`）；`GF501` `worktree-*` 推同名远端或作 PR head（改用 `HEAD:refs/heads/feature/issue-<N>-<slug>` 映射）。
