# PreToolUse Bash 门禁预检细节（git / gh）

本文件是 `../SKILL.md` 的补充 reference，解释 `hooks/pretooluse.py`（`PreToolUseGate`）如何解析与预检命令，供命令被意外拦截或需要理解预检范围时查阅。事实来源：`adapters/pretooluse.py`、`adapters/git_argv.py`、`gitflow/model.py`、`gitflow/use_case.py`。

hook 只评估 shell 解析后的 `git` 与 `gh` 简单子命令（支持多命令串联逐段检查），拦截时返回 `permissionDecision: "deny"`，reason 形如：

`Sagittarius PreToolUse gate blocked this command:` 后接逐条 `- GFxxx ... (fix: ...)` / `PYxxx ...` 原因。修正后重发原命令即可。

## `git commit`：分支、消息与 Python AST 来源选择

1. 分支规则 `check_commit_branch`：当前分支（或解析出的提交分支）不得为 `main`/`develop`（`GF101`），`worktree-*`/`worktree/*` 放行。
2. 提交消息：hook 从 `-m`/`--message`（含多次 `-m` 拼接）与 `-F`/`--file`（非 `-` 文件读取文本，单个文件上限 1 MiB）汇总 message 并跑 `check_message`（`GF201`–`GF205`）。若命令不带 `-m`/`-F`（走交互编辑器或 merge 自动消息），hook 预检时 `message=None` 只查分支保护——合并消息与提交区间仍由 `cli.py gitflow check` 和云端 `git-flow` CI 检查。
3. Python AST 预检（对本次提交会记录的 `.py` 内容跑 `pythonlint`）：
   - 默认（无 `-a`、无 pathspec）：查 `git diff --cached` 的暂存变更 `.py`，读取 **index 暂存 blob**。
   - `-a`/`--all`（含 `-am` flag 簇）：查 staged 变更 ∪ unstaged 变更 `.py` 的**工作树内容**（真实提交写入的内容）。`-a` 与 pathspec 同给时不做 AST 预检（真实 git 本身报 "does not make sense" 拒绝执行）。
   - pathspec commit（`git commit <path> -m ...`、`git commit -- <path>`、目录或 glob）：通过 `git ls-files --cached --full-name` 匹配 tracked `.py`，相对 `inv.directory`（含 `-C` 指定目录）解析，读**工作树内容**。因此无关未暂存脏文件、不在 pathspec 内的脏文件、未被 pathspec commit 提交的 untracked 文件不会误拦干净提交。
   - `-m`/`-F`/`--author` 等带值 flag 的参数值由 `GitArgvParser` 识别，不会被当成 pathspec。
   - 违规输出 `path:line: PYxxx ...` 及修复提示：修好这些文件、`git add` 暂存干净内容后重试（或取消暂存违规文件）。

## 新建本地分支命名预检（`GF102`/`GF103`）

`new_branch_name` 判定为新建分支时，调用 `check_branch(..., allow_protected=True)` 预检命名正则与 72 字符上限：

- 覆盖的创建形态：
  - `git switch -c` / `-C` / `--create` / `--force-create`（含粘连参数与短 flag 簇）；
  - `git checkout -b` / `-B` / `--branch`（含 `-bname`、`--branch=name` 与短 flag 簇）；
  - `git branch <name>`（非删除、移动、复制、列表模式）。
- 不按新建分支处理的形态：删除（`-d`/`-D`/`--delete`）、移动（`-m`/`-M`）、复制（子命令位置的 `-c`/`-C`）、列表/查询 flags、`git checkout <branch>`、`git checkout -- <path>`。
- 命名口径：`allow_protected=True` 允许本地创建/检出名为 `main` 或 `develop` 的分支（但它们上面的直接 `git commit`/`git push` 仍分别被 `GF101`/`GF105` 拦截）；本地 `worktree-*`/`worktree/*` 豁免分支命名与长度检查；其余名字须匹配 `feature`/`release`/`hotfix`/`support` 正则且总长 ≤72。
- 本地删除预检（`git branch -d/-D/--delete`）：调用 `check_local_deletion`，本地 `main`/`develop` 引用同样拒绝删除（`GF301`）；本地非保护分支引用允许删除（远端删除限制另见下节）。

## `git push` 预检（`GF105`/`GF301`/`GF501` 与提交区间）

- **`--mirror`**：一律直接拒绝（会把所有本地 refs 含删除同步到远端，无法安全预检）。按 reason 提示改用显式合规分支 refspec，如 `git push origin <branch>` 或 `git push origin HEAD:refs/heads/feature/issue-<N>-<slug>`。
- **`--all`/`--branches`**：先用只读本地 `git for-each-ref refs/heads`（零网络）枚举所有本地分支，构造 `<branch>:refs/heads/<branch>` 逐一跑 `check_push`（含未推送 commit message 检查）；只要本地存在 `main`/`develop` 等受保护分支即追加拒绝原因并给出示例（优先取当前合规分支名，否则 `feature/issue-<N>-<slug>`）。即使本地无受保护分支，全量推多分支也建议改成单推当前合规分支 `git push origin <branch>`。
- **显式 refspec / 裸 `git push` / tag**：
  - 给了显式 refspec 按 refspec 解析目标远端分支（`HEAD:refs/heads/<branch>`、本地分支同名映射等）逐个检查 `check_remote_branch_name`（保护分支 `GF105`、`worktree-*` 远端名 `GF501`、非 Git Flow 名 `GF102`、超长 `GF103`）；删除 refspec（`src:dst` 中空 source、`:<branch>`）或 `--delete` 走 `check_deletion`（`GF301`）。
  - 未给 refspec 且非 `--tags`：按当前分支构造 `HEAD:refs/heads/<当前分支>` 预检（在 `worktree-*` 分支上裸 `git push` 因此会被 `GF501` 拦截）。
  - 纯 `--tags`（未附显式 refspec 且非 `--delete`）时 `specs` 为空、不预检分支；目标为 `refs/tags/...`（或任何非 `refs/heads/` 的 `refs/`）的 refspec 因 `remote_branch()` 返回 `None` 同样跳过分支目标与提交区间检查，保持 tag 推送行为。
  - **未推送 commit message 检查**（`push_commit_violations`）：对合法分支目标，本地有对应提交对象时检查区间 `remote_sha..candidate`（`remote_sha` 本地未知时回退 `<默认base>..candidate`）内的提交消息。查询 git 失败/提交区间解析失败时 hook 跳过该段 message 检查（CI 仍兜底），保护分支与命名规则始终先拦。

## `gh` 预检（仅 GitHub remote 且 git 仓库内）

`inspect_gh` 先确认 cwd 所在 git 仓库 remote 中存在 GitHub URL（`is_github_url`）；非 GitHub remote、非 git 目录或其他 `gh` 子命令一律放行且零额外 `gh` 调用。

- **`gh pr create`**：解析 `--head`、`--base` 与 `--body`/`--body-file`（非 `-` 正文文件有界读取拼接，上限 1 MiB），以 `check_commits=False` 跑 `check_pull_request`：issue 链接（`GF401`）、head 远端分支名（`GF102`/`GF501` 等）与 head→base 流向（`GF104`）；不本地查提交区间，不调用 `gh`。
- **`gh pr merge`**：
  - 目标省略，或目标字符串等于当前本地分支名：直接按本地分支信息调 `check_merge_method`（合并方式 `GF402` 与 `--delete-branch` `GF301`），不调用 `gh`。
  - 显式目标（PR 号、URL 或不同的分支名）：走 `GhPrLookup.pull_request_refs(target, repo)`，执行只读 `gh pr view <target> --json headRefName,baseRefName`（若命令含 `--repo`/`-R` 或全局 `-R` 则带上该仓库参数，10 秒超时）。拿到真实 `headRefName`/`baseRefName` 后判定合并方式与 `--delete-branch`。
  - **fail-closed**：`gh pr view` 抛错、返回空 refs、`gh` 缺失、未认证、超时或 PR 不可访问时，返回 `GF` 之外的拒绝原因说明无法用本地分支冒充远端 PR，指引先确保 `gh auth status` 可用并能访问该 PR 后按所需合并方式重试（feature/release/hotfix `--squash`，`main`→`develop` `--merge`，均不带 `--delete-branch`）。
