# Sagittarius

Sagittarius is a **self-contained** Claude Code plugin that brings consistent Git Flow discipline, Conventional Commits, Python OOP/composition AST linting, cross-language architecture rules, and user-controlled native permission rules to your repositories.

- **Zero external skill/plugin dependencies**: it does not declare, install, or invoke any third-party skill plugins or external marketplaces. `init` (and `setup` stage 2) deploys a **read-only AI** review GitHub Actions workflow by default, but that workflow only calls a model after **you** configure the `ANTHROPIC_API_KEY` repository Actions secret on GitHub yourself; until then AI review stays disabled while Git Flow works fully.
- **Clean target workspaces**: Sagittarius never writes `.claude/rules/`, `CLAUDE.md`, `AGENTS.md`, `.claude/settings.json`, `.claude/settings.local.json`, `scripts/`, or `.githooks/` into target repositories.
- **Rule-config ownership**: hooks and local checks read only the plugin's own bundled configuration; target repositories are never asked to maintain custom rule files.

---

## Installation

Plugin name: `sagittarius`. Bundled marketplace name: `sagittarius` (declared in `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`). No `commands/` directory or legacy command files are needed — every entry point is a skill under `skills/`.

### Option A: Local development with `--plugin-dir`

Point `claude` at a local checkout of this repository:

```bash
claude --plugin-dir /absolute/path/to/Sagittarius
```

(Use your `claude` binary path if it is not on `PATH`, for example `/opt/homebrew/bin/claude --plugin-dir ...`.)

### Option B: Install from the bundled marketplace

From inside Claude Code, register the local checkout (or a git URL / `owner/repo` shorthand of your fork) as a marketplace and install the plugin:

```text
/plugin marketplace add /absolute/path/to/Sagittarius
/plugin install sagittarius@sagittarius
```

For a GitHub-hosted copy you can instead use `/plugin marketplace add <owner>/<repo>` before `/plugin install sagittarius@sagittarius`.

### Installation scope vs. settings sync (always decoupled)

Whether you install Sagittarius at **user**, **project**, or **local** scope, or via **`--plugin-dir`**, permission rules are **never** written automatically on install, on session start, or by any hook.

- Native `autoMode` (`soft_deny` / `hard_deny`) and `permissions.deny` are only effective in the **user-level settings file**: `$CLAUDE_CONFIG_DIR/settings.json` (defaulting to `~/.claude/settings.json` when `CLAUDE_CONFIG_DIR` is unset).
- They are always synced or removed exclusively when **you explicitly run `/sagittarius:sync`** (or the explicit one-click `/sagittarius:setup`). Hooks, `doctor`, `lint`, and automatic repository `init` never write any `settings.json`.

---

## The six entry points

Four user commands plus the explicit one-click setup are marked `disable-model-invocation: true` in their `SKILL.md` frontmatter, so the model never invokes them behind your back. Only `gitflow` is model-invocable.

| Entry point | `disable-model-invocation` | Who triggers it | What it does |
| --- | --- | --- | --- |
| `/sagittarius:gitflow` | No | User manually, or model auto-loads on branch/commit/PR/release/hotfix/worktree tasks | Loads Git Flow & Conventional Commits workflow guidance |
| `/sagittarius:init` | Yes | User explicitly only | Initializes / converges a GitHub repo to Git Flow plus the read-only AI review workflow asset via a compliant PR |
| `/sagittarius:lint` | Yes | User explicitly only | Runs bundled Python AST checks and/or Git Flow checks |
| `/sagittarius:doctor` | Yes | User explicitly only | Read-only diagnosis of settings sync and local repo readiness |
| `/sagittarius:sync` | Yes | User explicitly only | Syncs or removes plugin rules in user `settings.json` |
| `/sagittarius:setup` | Yes | User explicitly only | One-click: explicit settings sync **then** repository `init` |

All slash commands run through the plugin CLI (`python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" <subcommand>`). Do not paste unquoted `$ARGUMENTS` into a shell.

### 1. `/sagittarius:gitflow`

- **Usage**: type `/sagittarius:gitflow` to read the workflow rules on demand, or just ask Claude to create branches, commit, push, open/merge PRs, cut a release, apply a hotfix, or work in a worktree — the skill loads automatically when those tasks arise.
- **Covers**: branch naming (`feature/<kebab-case>`, `release/<x.y.z>`, `hotfix/<x.y.z>`, `support/<major>.x`), max branch length 72, protected `main`/`develop`, squash vs. merge-commit merges, tags, `main` → `develop` sync PRs, issue linking (`Closes`/`Fixes`/`Resolves #N` or issue URL), issue-bound short-lived branch lifecycle (`support/*` excluded), and local `worktree-*` commit exemption with remote mapping.

### 2. `/sagittarius:init`

Explicit user command (and the command an authorized auto-init flow runs via `cli.py init`). Parameters: `--root <repo-path>` (default: current git repository root of `cwd`), `--timeout <seconds>` (default `600`, must be `>= 1`) for waiting on the required `git-flow` status check, and `--confirm-master` (only after you confirm `master` mapping). It is **idempotent and reentrant**: re-running after an interruption reuses the existing marker issue, branch, and open PR rather than creating duplicates.

**What it requires up front**:
- A git repository with a **GitHub** remote and an authenticated `gh` CLI (`gh auth status` passing).
- Token permissions: push/branch/PR/issue write (`repo` scope on classic tokens, or fine-grained `Contents` + `Issues` + `Pull requests` read/write), **`workflow`** scope/permission to push `.github/workflows/` files, **admin/maintain** (fine-grained `Administration` write) permission to create/update repository rulesets and set `delete_branch_on_merge=false`, and permission to list Actions secret **names** read-only (classic `repo` scope / repo admin, or fine-grained `Secrets: Read`). If listing secrets returns HTTP 403, `init` exits `1` with secret-permission guidance **before** any remote mutation — it never treats a failed query as secret-present or secret-missing.

**The 9-step PR closed loop** (strictly inside Git Flow — init never pushes commits straight to `main`/`develop`):
1. Validate git repository, GitHub remote, `gh` login, and repository push permissions; fail loudly with specific permission instructions instead of skipping silently.
2. Resolve the default branch (`main`, or `master` only after confirmation without renaming it) and ensure remote `develop` exists — creating the ref from the default branch's commit SHA via the GitHub `git/refs` API if missing (never pushing commits directly to create it).
3. Re-check secret presence read-only and report **Git Flow readiness** and **AI review readiness** separately. `init` only takes the remote-initialized short-circuit when remote `develop` contains both standard Git Flow workflows **and** its deployed `.github/workflows/claude-review.yml` matches the expected rendered asset byte-for-byte (content read via read-only `gh api repos/<owner>/<repo>/contents/<path>?ref=develop`, 404 = missing). In that case it skips creating any issue, branch, PR, commit, or comment: it only syncs local `develop`, sets `delete_branch_on_merge=false`, and converges existing rulesets idempotently.
4. Otherwise (fresh repo, or Git Flow ready on `develop` while AI review workflow is missing/stale): create a new init issue with `<!-- sagittarius-init -->` or reuse an **open** marker issue (`N`) — closed historical init issues and MERGED/CLOSED historical init PRs are never reused to skip PR work. From the latest `origin/develop`, create or reuse branch `feature/issue-<N>-init` in a temporary worktree so your current branch and uncommitted changes stay untouched (reusing an existing open PR on that branch when present).
5. Write **only the target files that are missing or stale on `develop`** (a first init writes all **The exact 8 files** CI asset set listed below; an AI review backfill/upgrade on a Git Flow-ready `develop` writes **only** `.github/workflows/claude-review.yml` and skips duplicate Git Flow file writes) — never `Makefile`, `REVIEW.md`, root `gitflow.toml`/`python-rules.toml`, `AGENTS.md`, `scripts/`, or `.claude` settings.
6. Commit with a Conventional Commit, push `feature/issue-<N>-init`, and open `gh pr create --base develop` with body containing both `Closes #N` and the fixed HTML marker `<!-- sagittarius-init -->` (reusing an existing open PR when present).
7. Wait only for the required `git-flow` status check to pass, then merge with `gh pr merge --squash`. Never passes `--delete-branch`, `--admin`, or `--force`, and never runs `git push --delete`. The AI review workflow is **not** a required status check in `protect-main-develop` (only `git-flow` is required), so `init` never waits on AI review and is unaffected by its `observe`-mode exit behavior.
8. Sync the local `develop` ref and run the bundled lifecycle script once locally (`python3 .github/sagittarius/lifecycle.py --pr <N> --repo <owner/repo> --root <repo>`) to close the linked issue and clean up the merged short-lived remote branch (covering cases where the workflow is not yet on the default branch). The local feature branch ref is kept to avoid tripping branch/worktree protections; remote short-lived branches are reclaimed by lifecycle automation.
9. Idempotently set `delete_branch_on_merge=false` via `gh api` and create/update the two branch rulesets (`protect-main-develop` and `restrict-branch-creation`) by name, then sync local `develop` and clean up temporary worktrees without switching your checked-out branch.

**Freshness target and `main` backflow hint**: AI review asset freshness is compared against the merged deployment target branch (`develop`), never against unmerged feature branches. Because GitHub executes `issue_comment` workflows only from the **default branch** (`main`, or `master`), a backfill/upgrade PR merged into `develop` already makes subsequent `init` runs immediately idempotent (exit `0`, zero new issue/branch/PR/commit/comment) even before `develop` flows back to `main`; meanwhile the summary explicitly notes whether the default branch still lacks the asset and reminds you that `issue_comment` command handling becomes fully effective once backflowed to the default branch.

**Exit codes** (for both the skill wrapper's `cli.py init` call and direct CLI invocation):
- `0` — success, including idempotent convergence when already initialized. Stdout prints stage progress (`[init:<stage>]`) and a summary of `develop`/issue/branch+PR/checks+squash merge/lifecycle/rulesets+local `develop`.
- `1` — permission, non-GitHub remote, `gh` API, required check `git-flow` failure/timeout, ruleset 403, or pending `master` confirmation. Stderr reports the failing stage and remediation; re-running is safe.
- `2` — invalid arguments (e.g. `--timeout 0` or negative) or `--root` pointing to a non-existent or non-git directory.

### 3. `/sagittarius:lint`

Explicit user command. Default mode (no arguments) runs **both** Python OOP/composition checks and Git Flow checks. Mode selection via `$ARGUMENTS`:
- `python` / `pythonlint` (or pure Python lint flags like `--staged` or file paths): runs only `cli.py pythonlint` (working tree by default, `--staged` for index blobs, explicit file lists, `--root <path>`).
- `gitflow` or git-flow subcommands (`branch`, `target`, `base`, `commits`, `message`, `check`, `pull-request`, `deletion`, `merge`, `push`, `pre-push`): runs only the corresponding `cli.py gitflow ...` checks with `--root <path>` (or `-C <path>`).

**Exit codes**: `0` = all requested checks pass; `1` = rule violations found (printed with rule codes, positions, and concrete fixes); `2` = environment/usage error (non-git repo, detached HEAD without explicit branch, missing commit range refs, unreadable bundled config or file).

Python rule codes include `PY000` (syntax error), `PY101` (module-level free functions/lambdas), `PY201` (inheritance restrictions), `PY301` (>10 instance attributes), `PY302` (untyped dict attribute bags), `PY401` (helper/utility class names), `PY402` (nested/function-local classes), `PY403` (static-only classes), `PY501` (underscore package names), `PY601`–`PY603` (relative / try-block / function-local imports). Git Flow codes include `GF101`–`GF106` (branch naming, length, flow, base commits, protected branch push), `GF201`–`GF205` (Conventional Commits), `GF301` (manual short-lived branch deletion), `GF401` (missing issue link), `GF402` (merge method), and `GF501` (`worktree-*` pushed to same-name remote or used as PR head).

### 4. `/sagittarius:doctor`

Explicit, strictly **read-only** diagnostic. Never writes `settings.json`, never edits repo files or branches, makes zero `gh` calls and zero network requests. Optional parameter: `--root <path>` (defaults to cwd) for the local repository check.

It reports in separate local sections:
1. Whether user settings exist and whether `autoMode.soft_deny`, `autoMode.hard_deny`, and `permissions.deny` are fully synced, how many entries are missing, and how many legacy whitelist entries would be cleaned up. If changes are needed it **recommends** `/sagittarius:sync` to you without running it.
2. **Local Git Flow readiness**, computed by the **same local probe** as SessionStart: whether it is a git repo, current branch (or `detached`), local `develop` branch presence, and presence of the two standard workflow files in the working tree **or** in the local `develop` branch tree (pure local checks, no network).
3. **Local AI review asset and enablement state**: presence of the shared AI review workflow path (referenced from the `AI_REVIEW_WORKFLOW_REL` constant via the probe snapshot) in worktree or local `develop` tree, its embedded version marker clue when readable from the worktree file (`sagittarius-ai-review-asset-version`), and the local per-repo secret-disable marker reason (`secret-missing`) from `CLAUDE_PLUGIN_DATA`. When disabled it explains the reason and prints the **"配好 secret 后重跑 init"** guidance (configure `ANTHROPIC_API_KEY` yourself under GitHub Secrets and variables → Actions, then re-run `init`); it never queries remote secrets and never clears the marker itself.

**Exit codes**: `0` always for completed diagnostics (including not synced, missing settings, or not-ready repo — and `0` with an explanatory message if settings JSON is malformed); `2` for invalid CLI arguments such as unknown options.

### 5. `/sagittarius:sync`

Explicit user command and the **only** standalone entry point that writes user settings. Target is always `$CLAUDE_CONFIG_DIR/settings.json` (default `~/.claude/settings.json`), never project-level `.claude/settings.json` or `.claude/settings.local.json`. It accepts exactly two forms (arguments are compared as strings by the skill, never blindly interpolated into shell):
- `/sagittarius:sync` (no arguments): merges the 7 `soft_deny` + 2 `hard_deny` + 13 `permissions.deny` rules and performs the exact 17-entry legacy cleanup.
- `/sagittarius:sync remove`: exact-removes the plugin's current 7+2+13 rules without touching `"$defaults"` or custom entries (see *Native permission rules sync* for details).

**Exit codes**: `0` = success (idempotent; stdout reports counts and `changed=True/False` without dumping sensitive settings contents); `1` = validation/write error (malformed JSON, wrong field types — file left untouched on pre-write failure); `2` = unsupported arguments (anything other than empty or the single word `remove`).

### 6. `/sagittarius:setup` (lazy one-click)

`/sagittarius:setup` is the convenience one-shot configuration entry point for users who want both global permission rules and the current repository initialized in a single command.

- **Explicit-only (`disable-model-invocation: true`)**: only **you** can invoke `/sagittarius:setup`. The model is forbidden from calling it automatically — in particular, automatic initialization on SessionStart **only ever runs `init`**, never `setup` or `sync`, and therefore never writes your `settings.json`.
- **What it runs (in order, reusing existing use cases)**:
  - Stage 1: the exact same explicit user-level settings sync as `/sagittarius:sync` with no arguments (7 `soft_deny` + 2 `hard_deny` + 13 `permissions.deny`, `"$defaults"` semantics, 17-entry exact legacy cleanup, atomic write with symlink/permission preservation) into `$CLAUDE_CONFIG_DIR/settings.json`.
  - Stage 2: the exact same repository `bootstrap` initialization use case as `/sagittarius:init` on the current repository (supports `--root <path>` to select the target repository directory).
  - CLI form behind the skill: `python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" setup [--root <repo-path>]` (see `cli.py setup --help` for exact flags).
- **Two-phase result and failure semantics**:
  - **Stage 1 fails** (e.g. user settings JSON is corrupt or invalid, or sync argument handling fails): it **stops immediately** and does **not** run repository initialization. Stage 1 writes fail before clobbering a malformed settings file.
  - **Stage 1 succeeds, Stage 2 fails** (e.g. non-GitHub remote, `gh` not logged in, insufficient `repo`/`workflow`/`admin` permissions, check failure or timeout): Stage 1's verified settings write is **kept (never rolled back)**, Stage 2's failure stage, reason, and required permissions are reported honestly, and the command **exits with a non-zero exit code** — never pretending everything succeeded. After fixing `gh` auth/permissions you can re-run `/sagittarius:setup` or `/sagittarius:init` idempotently.
  - **Both stages succeed**: exits `0` and reports both the settings sync summary and the repository init summary.

---

## Automatic initialization: behavior and trigger boundary

### How Sagittarius decides a repo is uninitialized

`SessionStart` runs a **pure local, read-only probe** (reused identically by `doctor`):
1. Resolve git toplevel with local `git rev-parse --show-toplevel` (no network).
2. Check whether the **local** branch `develop` exists (`git show-ref --verify --quiet refs/heads/develop`).
3. Check whether each standard workflow file exists **either** in the repository root working tree **or** in the local `develop` branch tree (`git cat-file -e refs/heads/develop:<path>`, reading only the local object database):
   - `.github/workflows/git-flow-lint.yml`
   - `.github/workflows/issue-branch-lifecycle.yml`

A repository is considered ready (`LocalInitSnapshot.is_ready`) only when local `develop` **and both** Git Flow workflow files (in worktree or `develop` tree) are present — this Git Flow readiness semantics is preserved unchanged. The same local snapshot also reports `has_ai_review_workflow` (AI review workflow present in worktree or local `develop` tree) and `ai_review_asset_version` (the `sagittarius-ai-review-asset-version` marker read from the worktree file via `RepoFiles.read_text` when present there) as version/fingerprint clues for `doctor`; `SessionStart` guidance triggering still depends only on Git Flow `is_ready`. This means a repository initialized via `init` is recognized as ready even when you remain on `main` and never switch to `develop`. A non-git directory skips initialization guidance entirely (still receiving `architecture.md` and Git Flow guards). The narrow `ReadOnlyGitRunner` whitelist is unchanged — it only forwards `git rev-parse` / `git show-ref` (local flags only) and `git cat-file -e <ref>:<path>` (existence only, never `cat-file blob`), rejecting `-c` config injection and refusing `git fetch`, `git ls-remote`, `git push`, `git switch`, or `gh`. The probe makes zero network requests, never reads or writes `settings.json`, and exits non-blockingly (`0`) on internal errors.

### When guidance is injected and when the model may act

- On `SessionStart` (`startup`, `resume`, `clear`, `compact`, and `fork` — so guidance also returns after context compaction), if the local probe finds an uninitialized git repository, Sagittarius appends a compact initialization guidance section to the architecture rules and Git Flow guards. The combined `additionalContext` stays well under Claude Code's 10,000-character limit.
- **Trigger boundary**: the model must run `init` **Only before** it is about to perform code or branch **write** operations on that repository. **pure Q&A** — read-only questions, explaining code, inspecting files or `git status` — **never** triggers `init`, issue creation, branch creation, or PR creation.
- **How the model runs it**: via Bash with the plugin's own CLI and the target repository's absolute root path, e.g. `python3 "<CLAUDE_PLUGIN_ROOT>/cli.py" init --root /abs/path/to/repo` (guidance embeds the resolved absolute `cli.py` path directly).
  - If the default branch is `master` and `init` exits `1` requesting confirmation, the model explains that `master` will serve as the `main`-role branch without renaming anything, asks **you** for confirmation, and only then re-runs with `--confirm-master`.
  - If `init` fails for missing `gh` login, `workflow` scope, or `admin`/ruleset permissions, the model reports the exact permissions needed to you and stops — **never** switching to pushing directly to `main`/`develop` or bypassing the plugin's git gates.

### AI review workflow: read-only reviewer, `ANTHROPIC_API_KEY` gate, and local disable marker

`.github/workflows/claude-review.yml` is deployed by `init` and by `setup` stage 2 (the exact same bootstrap use case) inside the same compliant 9-step `feature/issue-<N>-init` → PR into `develop` → squash-merge loop. New workflow configuration takes effect on ordinary PRs only after the deployment PR merges and the workflow becomes available to the target branch.

- **Triggers and ordering**: listens only to `pull_request` (`opened`, `synchronize`, `reopened`, `ready_for_review`) and `issue_comment` (`created`) — never a privileged PR trigger, and never any `branches` or `paths` filter. Job `concurrency.group` is keyed by PR number (`github.event.pull_request.number || github.event.issue.number`) with `cancel-in-progress: false`, so concurrent runs never race on the sticky Review Ledger. Ordinary draft PRs are not skipped at the job level (the pinned Action skips drafts internally and exits 0).
- **Least-privilege permissions and authentication**: top-level `permissions` are exactly `contents: read`, `pull-requests: write`, and `issues: write` — no `id-token` (no OIDC/WIF), no GitHub App token mint/revoke, and no third-party plugin marketplaces or plugins. Action authentication passes only `anthropic_api_key: ${{ secrets.ANTHROPIC_API_KEY }}` and explicit `github_token: ${{ secrets.GITHUB_TOKEN }}`.
- **Pinned Action inputs and model**: `review: true`, `review_mode: observe`, `review_post_inline: true`, `review_max_rounds: "3"`, `review_max_nits: "5"`, `review_subscription_label: "claude-review:auto"`, `allow_fork_prs: "false"`, `restrict_untrusted_prs: "true"`. `claude_args` fixes `--permission-mode auto` and `--model` to default `claude-fable-5-2`, overridable only by the repository Actions variable `SAGITTARIUS_REVIEW_MODEL` (`${{ vars.SAGITTARIUS_REVIEW_MODEL || 'claude-fable-5-2' }}`), with **no automatic model fallback**. `review_mode: observe` means a non-pass verdict, review error, or internal skip may still exit `0` — the sticky **Review Ledger** (`claude-review-summary:v1` marker with `claude-review-ledger:v1`), never a green workflow check or exit code, is the source of truth for convergence.
- **Read-only AI Reviewer boundary**: the Action posts only a `COMMENT` review, `Important` inline threads, and its sticky Review Ledger summary, and resolves only its own inline threads after confirming fix/dismissal. It never approves, never requests changes, never edits code, never pushes commits, and Sagittarius never creates or modifies `REVIEW.md`. `Nit` (displayed up to 5) and `Pre-existing` findings are reported only — never auto-fixed or used to block convergence. Local code fixes (performed by the review loop around current-session conversations) are done by the **current session model** in your bound worktree, never by a separate background LLM process.
- **Double exemption of `init` PRs**: `protect-main-develop` keeps `required_review_thread_resolution: true` and `git-flow` as its **only** required status check (approval count stays `0`). To prevent AI threads from blocking `init`'s own squash merge, the AI review job-level `if` skips pull requests whose head branch matches `feature/issue-*-init` or whose PR/issue body contains `<!-- sagittarius-init -->`. Skipped non-required jobs never create a pending required check, and the Action creates zero inline threads on them.
- **Honest `ANTHROPIC_API_KEY` secret gate (names only)**:
  - `init` checks secret existence **only** with read-only `gh secret list --repo <owner/repo> --json name` (name presence of `ANTHROPIC_API_KEY`). It never reads secret values, never reads local Anthropic credentials/environment/keychains, never asks you to paste an API key into chat, and never writes or sets repository secrets.
  - **Missing secret**: assets are still deployed, but the workflow maps `secrets.ANTHROPIC_API_KEY` into job-level `env` and gates the AI review/publishing step with a step-level non-empty `env` condition (`env.ANTHROPIC_API_KEY != ''`) — **not** referencing `secrets` in the job-level `if` and never echoing secret values. With no secret, those steps skip cleanly and the job succeeds without calling the model. `init` also writes a **per-repo disable marker** under `CLAUDE_PLUGIN_DATA` (`ai-review-secret-gate.json`, atomic write + file lock) recording reason `secret-missing` for read-only lookup by local review automation; while that marker is set, local review automation stays disabled.
  - **Separate summary and enablement**: the `init`/`setup` summary always reports **Git Flow readiness** and **AI review readiness** separately (asset deployed/latest, enabled, or disabled due to missing secret). After you configure `ANTHROPIC_API_KEY` yourself on GitHub (repository **Settings → Secrets and variables → Actions**), re-run `init`: a secret-present result clears the local disable marker (no secret value is touched) — with latest assets it exits `0` with **no empty PR**; with stale assets it upgrades them in the same pass. Existing review loops previously `paused` with reason `secret-missing` are **not** auto-resumed by `init` — they still require an explicit `resume` that passes context checks. If the secret name-list query fails with 403/permission denied, `init` exits `1` with secret permission guidance (`repo` scope / admin or fine-grained `Secrets: Read`) and leaves the marker untouched.
  - **Read-only reuse port for hooks and `attach`/`resume`**: `SecretGateStore` (Protocol in `bootstrap/repository.py`) and its file adapter `FileSecretGateStore.from_environment()` expose `is_secret_disabled(repo) -> bool` and `disable_reason(repo) -> str | None` (returning `secret-missing` when disabled, `None` otherwise). Both are pure local reads under `CLAUDE_PLUGIN_DATA` (never creating files on lookup, never reading secret values or local Anthropic credentials), so hooks, `doctor`, and review-loop `attach`/`resume` can share the exact same per-repo disable query.

### Supply-chain security decision, residual trust surfaces, and mirror seam

- **Explicit pinning decision**: Sagittarius pins a personal fork of `claude-code-action` — `ACautomata/claude-code-action@5aa19aabb3e03f3ab659ee933eb053ebf9514e33` (v2.0.0, full 40-character commit SHA) — as a deliberate, user-approved security decision rather than following a movable tag, and pins `actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd` (v6.0.2, full commit SHA) with `fetch-depth: 0` so the runner can compute incremental diffs locally. These coordinates and SHAs live as single-source constants in `adapters/ci_assets.py` and are rendered into the workflow asset together with an embedded asset version marker (`sagittarius-ai-review-asset-version`).
- **Residual trust surfaces that pinning alone does not eliminate**:
  1. At runner runtime, this pinned Action executes `bun install --production` **without `--frozen-lockfile`**, so transitive package resolution still depends on upstream registry state at run time.
  2. It also performs an online download and execution of the Claude Code install script (`curl ... install.sh | bash` pattern); that script's contents are fetched over the network at run time and are **not** inside the pinned git commit.
  3. GitHub's hosted Actions runner and the `ubuntu-latest` VM image itself are inside the trust boundary.
- **No vendoring, mirror seam**: v1 does **not** vendor the external action's source code and does **not** self-host, fork, or sync a mirror Action repository. When you later want to switch to an organization-owned mirror, only the centralized action repository coordinate / SHA constants in `adapters/ci_assets.py` (`CiAssetCatalog` rendering) need to change (bumping the asset version marker as well): the rendered workflow bytes then differ from previously deployed assets, triggering a normal compliant asset upgrade PR on `init`, without changing inner review-loop domain rules or ports.

### The exact 8 files `init` writes into a target repository

- `.github/workflows/git-flow-lint.yml` — CI job `git-flow` linting branch names, PR head→base flow, issue links, and commit messages (it does **not** impose Python OOP lint or `unittest` on non-Python repos).
- `.github/workflows/issue-branch-lifecycle.yml` — GitHub Actions issue-close / PR-merge branch cleanup and watchdog automation.
- `.github/workflows/claude-review.yml` — read-only AI Reviewer workflow (gated by `ANTHROPIC_API_KEY`, exempting init PRs; details in the next section).
- `.github/sagittarius/flowrules.py` — shared Git Flow rule logic for the cloud runner.
- `.github/sagittarius/lifecycle.py` — lifecycle runner entry script.
- `.github/sagittarius/lifecycle_core.py` — lifecycle core logic.
- `.github/sagittarius/pr_lint.py` — PR lint runner entry script.
- `.github/sagittarius/gitflow.toml` — self-contained default Git Flow config copy for the cloud runner.

It does **not** write a `Makefile`, `REVIEW.md`, root `gitflow.toml`, root `python-rules.toml`, `AGENTS.md`, `scripts/`, `.githooks/`, `CLAUDE.md`, or `.claude/` settings, and does not change `core.hooksPath`. The existing 5 cloud runner files under `.github/sagittarius/` are byte-identical to the bundled assets. With `--confirm-master`, `master` stays the main-role branch (never renamed, no remote `main` created) and `claude-review.yml` has **no `branches` filter** so trigger matching never drifts. Initialization is **idempotent and reentrant**.

Because `init` itself works on `feature/issue-<N>-init` from `develop`, commits with Conventional Commits, pushes a feature branch, opens a PR into `develop` with `Closes #N` and `<!-- sagittarius-init -->`, and squash-merges without `--delete-branch`, it passes Sagittarius's own PreToolUse git gates without being blocked — while bypass attempts (direct commits/pushes on `main` or `develop`, random branch names, worktree pushes to same-name remotes, PRs without `Closes`) remain blocked in an uninitialized repository too.

---

### AI review loop CLI: `review status` (read-only diagnosis), `review attach`, `review stop`, `review prepare`, and `review verify`

`python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review status [PR_URL_OR_NUMBER] [--root <path>] [--session-id <id>]` inspects one review loop without mutating anything. With no selector, it resolves the loop owned by the current root `session_id` or the unique loop associated with the current worktree/branch (ambiguous associations are reported, never guessed). It prints separate sections for Git Flow and AI review readiness (including the `ANTHROPIC_API_KEY` local disable marker), session/worktree/branch/head consistency, local loop status and Chinese `pause_reason`, the authoritative Review Ledger from the Action-authored `<!-- claude-review-summary:v1 -->` sticky top-level issue comment (strict base64url/JSON/version/status decode, convergence only when `status == converged` and `last_reviewed_head_sha` matches both remote PR head and locally expected head), open Important / Nit (≤5) / Pre-existing summaries, `claude-review:auto` label state, review-standard snapshot drift (`{action_sha, review_model, rules_fingerprint}` from Action ref constant, `SAGITTARIUS_REVIEW_MODEL` override or default model, and `REVIEW.md` content hash on base or fallback default branch — never `review_rules_sha`), and separate required `git-flow` / other CI / human review thread / mergeability diagnostics (CI check green or workflow exit 0 never implies review convergence).

`status` never writes `CLAUDE_PLUGIN_DATA/review-loops.json` or lock files (shared-lock read-only snapshot only), never modifies git refs or code, never posts comments, changes labels, or triggers review runs. Local cursor state in `review-loops.json` is atomically written under exclusive flock with preserved permissions and never stores findings lists or locally computed pass/fail conclusions. Exit codes: `0` diagnosis completed (including paused or un-attached loops), `1` permission/auth/remote failure or corrupted local state (corrupted files are reported and never overwritten), `2` invalid selector or non-git `--root`. Output never echoes token or secret values.

`python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review attach <PR_URL_OR_NUMBER> [--root <path>] [--session-id <id>] [--agent-id <id>]` validates all pre-write conditions before any write: `gh` auth and repository collaborator permission readable, absence of the `ANTHROPIC_API_KEY` secret-missing disable marker (otherwise reports `init` guidance), target PR `OPEN` in the same non-fork repository (init PRs with `feature/issue-*-init` branches or `<!-- sagittarius-init -->` bodies rejected), verified branch mapping and clean worktree at the exact remote `headRefOid` (`worktree-*` / `worktree/*` local branches require same-source push evidence via `origin` upstream `refs/heads/<pr-head>` plus matching remote-tracking SHA, never name guessing). Failures exit `1` listing all reasons with zero code changes, zero remote writes, and zero local state writes; exit `2` is for invalid selectors or non-git `--root`. On success it atomically binds the loop under exclusive flock (`save_batch`): any other active loop (`pending`/`watching`/`fixing`) of the same root `session_id` transitions to `paused(superseded-by-attach)` with its lease revoked and generation incremented before the new loop takes the session slot (old PR remote labels are never touched and the output warns whether the old remote subscription remains). Draft PRs register `pending` only — no comment, no label, no watcher. Non-draft PRs run the shared `EnsureReviewSubscription` use case: post one exact single-line `@claude review always` comment as the user's `gh` identity guarded by the persisted `subscription_requested` marker (never re-sent while intent persists), observe `claude-review:auto` read-only over a bounded `Clock`/`Sleeper` window, then directly ensure the label via the PR label API if the comment workflow did not add it. Missing `write`/`maintain`/`admin` author role or HTTP 403 on comment/label writes pauses as `paused(command-permission-denied)` without retry storms. A `watching` result prints the future bounded-wait entry `review wait <PR> --root <worktree> --session-id <session_id>`.

`python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review stop [PR_URL_OR_NUMBER] [--root <path>] [--session-id <id>]` stops local state first inside the store lock (revoke lease and increment generation, mark `stopped` retaining the audit record, release the session slot), then posts one exact single-line `@claude review stop` top-level comment, and ensures `claude-review:auto` is absent via read-only bounded verification plus the label-removal API fallback if still present. It exits `0` once the label is confirmed removed, even while the Action sticky Ledger `status` text is still `active` — in that case it explicitly reports `label 已移除、远端增量复审已停止；Ledger 状态文本待命令 workflow 在默认分支可用后同步为 unsubscribed` and never claims Ledger was updated; it exits `1` if label removal cannot be confirmed or on auth/remote/state corruption errors, and `2` for usage errors. Neither `attach` nor `stop` closes/merges a PR, deletes branches, runs `git reset`/`git revert`/`git stash`, rewrites code or history, or resolves review threads / dismisses reviews.


`python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review prepare <PR_URL_OR_NUMBER> --root <worktree> --session-id <session_id>` is the pre-fix gate and plan entry used when the current head's open Important wakes the loop for local fixing (it is also the pre-fix command named in open Important wakeup guidance via `ReviewFixPolicy.open_important_wakeup_guidance`). It enforces all gates read-only against remote state and the working tree before entering `fixing`: `--root` resolves to the recorded worktree/repo path; current branch is non-detached and matches the PR head or a verified `worktree-*`/`worktree/*` upstream mapping (`workspace-mismatch`/`branch-mismatch`); worktree is completely clean including staged, unstaged, and untracked files (`dirty-worktree`); local `HEAD`, read-only remote `headRefOid`, and loop expected `head_sha` all match (`unknown-head`, never `fetch` or force overwrite); PR is `OPEN` and non-draft (`converted-to-draft`); remote mergeability has no conflict and does not require rebase (`merge-conflict`/`needs-rebase`, never auto merge base or rebase); Ledger exists, `last_reviewed_head_sha == head_sha`, is not `converged` (`mark_converged` terminal on converged), and is neither `round >= 3` with open Important nor `escalated` (`escalated`); no open Important is ambiguous or conflicting (`important-ambiguous`); human signals from PR reviews, review threads (including replies), and top-level issue comments — excluding Action sticky comments, `<!-- claude-review-finding:v1:... -->` inline comments, and pure single-line `@claude review ...` commands — show no `CHANGES_REQUESTED`, code change request, objection, or ambiguous intent (`human-review`, reporting summary and URL; plain discussion/background/Q&A is only displayed); and the review-standard snapshot `{action_sha, review_model, rules_fingerprint}` (`rules_fingerprint` from base or fallback default branch `REVIEW.md` hash or fixed `absent` value, never Ledger `review_rules_sha`) matches the loop baseline (`review-standard-changed`). Actionable scope is strictly AI Reviewer code Important: `Nit`/`Pre-existing` and image/screenshot/design/visual artifacts never trigger fixing, human opinions never enter the fix list, and failing ordinary CI checks are listed for diagnosis only (not auto-fixed). On success it advances the cursor, revokes the lease, transitions to `fixing`, and prints the open Important summary, scope boundaries, non-blocking discussion, and discovered native verification plan — it never edits code, commits, or pushes. Any other active or paused loop status is refused without overwriting its status or pause reason. Exit codes: `0` entered `fixing` with a non-empty verification plan, `1` validation/gate/pause/remote failure, `2` usage error or non-git `--root`.

`python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" review verify [PR_URL_OR_NUMBER] [--root <worktree>] [--session-id <session_id>]` is the native verification collaboration entry run after the current session model makes edits. It requires the loop to be `fixing` under the matching root `session_id`, with matching worktree, non-detached mapped branch, and local `HEAD` == remote `headRefOid` == loop `head_sha` (so verification always runs before any commit). Discovery uses only existing target-repository declarations plus changed-file relevance (`.py` paths prefer Python tools before package scripts; TS/JS paths prefer package scripts): declared `Makefile` standard targets `test`/`check`/`lint`/`typecheck` via `make <target>`; declared `package.json` `test`/`lint`/`typecheck`/`check` scripts (excluding `"no test specified"` placeholders) via lockfile-recognized `pnpm`/`yarn`/`bun`/`npm` `run`; `pyproject.toml` declared `pytest`/`ruff`/`mypy`/`unittest` native CLIs; and native runners from `go.mod` (`go test ./...`), `Cargo.toml` (`cargo test`), or `CMakeLists.txt` (`ctest --output-on-failure`). Every command runs as an argv array without a shell, with non-interactive env (`CI=true`, `GIT_TERMINAL_PROMPT=0`, etc.), per-command and total time budgets, and secret-redacted truncated tail summaries recording command and exit code. Missing verification pauses `paused(verification-missing)` and explicitly reports `缺少可识别验证方式`; non-zero or timed-out verification pauses `paused(verification-failed)` with failed command, exit code, tail summary, and the explicit notice that uncommitted changes remain in the scene and must be handled cleanly before passing explicit `resume` checks. Both outcomes commit nothing, push nothing, never stash/discard/overwrite the dirty worktree, never create `scripts/` or task scripts, and keep `Makefile`/`package.json` byte-identical. On pass it exits `0` leaving the dirty uncommitted scene and `fixing` status intact for subsequent controlled commit/push — `review verify` itself never runs `git add`/`commit`/`push`. Exit codes: `0` verification passed, `1` verification/precondition/remote failure, `2` usage error or non-git `--root`. Neither `prepare` nor `verify` writes `settings.json` or `REVIEW.md` or calls resolve-thread/dismiss-review mutations.

## Unified rule configuration (plugin-only)

- Local hooks, `lint`, and `doctor` always load configuration **only from the plugin's bundled assets**:
  - `config/gitflow.toml` — Git Flow branch, commit, PR, and lifecycle rules.
  - `config/python-rules.toml` — Python AST lint rules (`PY101`–`PY603`, allowed framework bases).
  - `config/settings-rules.json` — the 7 `soft_deny`, 2 `hard_deny`, 13 `permissions.deny`, and 17 legacy whitelist strings.
- **No custom per-repo overrides**: a `gitflow.toml` or `python-rules.toml` placed at a target repository's root is **not read** and is **not** a supported compatibility mechanism, and Sagittarius never writes those files into target repositories.
- **Cloud runners are self-contained**: inside target GitHub Actions, the workflows run `python3` directly against `.github/sagittarius/` scripts and load `.github/sagittarius/gitflow.toml` by path relative to the runner script itself. They never depend on your local `CLAUDE_PLUGIN_ROOT` cache path or on a `Makefile` in the target repository.

---

## Runtime directories and rule injection

### `CLAUDE_PLUGIN_ROOT` vs. `CLAUDE_PLUGIN_DATA`

- **`CLAUDE_PLUGIN_ROOT`** (plugin install/cache directory): treated strictly as **read-only** assets — plugin Python code, `cli.py`, `hooks/`, `skills/`, `config/` files, `assets/rules/` markdown, CI workflow templates, and ruleset templates. Sagittarius never writes mutable state into this version-replaced directory.
- **`CLAUDE_PLUGIN_DATA`** (plugin persistent data directory, typically `~/.claude/plugins/data/<id>/`): holds mutable state — specifically `python-injection.json` (recording which `(session_id, agent_id)` pairs have already received `python.md`), its advisory lock file `python-injection.lock`, and `ai-review-secret-gate.json` (per-repository `ANTHROPIC_API_KEY`-missing disable markers with flock/atomic replace). Mutable state is never written into the target git repository's working tree.

### What gets injected and when

- **`architecture.md` + Git Flow core guards (SessionStart)**: full cross-language inner/outer separation, rich domain model, and native task-runner rules (language-agnostic — applicable to Python, TypeScript, Go, etc.) plus concise Git Flow guards are injected on `startup`, `resume`, `clear`, `compact`, and `fork`, so `architecture.md` is automatically re-injected after context compaction. Judgment-level guidance comes from this context injection plus optional `autoMode.soft_deny` classifier fallback — the two layers are independent.
- **`python.md` (PostToolUse)**: injected in full on the **first** `.py` file touch and deduplicated per **`(session_id, agent_id)`** pair in `CLAUDE_PLUGIN_DATA/python-injection.json`. The main agent gets it once per session and **each subagent gets its own first injection** (`agent_id` distinguishes agents). The trigger matcher is currently **`Read|Edit|Write`** only — reading a `.py` file purely via a Bash `cat` command is not part of the documented matcher contract.
- **Git / `gh` Bash gate (PreToolUse, matcher `Bash`)**: parses shell chains (`&&`, `||`, `;`, pipes, env prefixes, `git -C` / `git -c` global options) and blocks non-compliant git/`gh` calls with actionable `permissionDecision: "deny"` reasons. Internal hook errors fail open non-blockingly, and PreToolUse never writes settings. Specifically:
  - **Branch creation naming**: `git switch -c/-C/--create/--force-create`, `git checkout -b/-B/--branch` (including attached/`=`/short-cluster forms), and create-form `git branch <name>` are validated with the branch naming/length rules (`GF102`/`GF103`). Standard `main`/`develop` names and local `worktree-*`/`worktree/*` names are allowed (protected-branch direct-commit guards still apply once on them). Delete (`-d/-D/--delete`), move (`-m/-M`), copy (`-c/-C` after `branch`), list/query flags, plain `git checkout <branch>` / `git checkout -- <path>` are not treated as branch creation.
  - **Push**: explicit refspec and default-current-branch pushes are checked as before (`GF105` protected push, `GF501` worktree mapping, `GF301` deletion, `GF201` unpushed commit messages). `git push --mirror` is **always denied** in git repositories with explicit refspec guidance. `git push --all` (or `--branches`) enumerates local branches read-only (`git for-each-ref refs/heads`, zero network) and runs the same `check_push` prechecks across all of them: if protected local branches (`main`/`develop`) would be pushed it denies and tells you to push only a compliant branch explicitly (`git push origin <branch>`); clean topic branches follow the normal branch/commit-message precheck. Tag pushes (`--tags` / `refs/tags/...`) and explicit refspec pushes keep their existing behavior.
  - **Commit Python OOP lint**: `git commit` checks the exact `.py` content the commit would record, reporting `path:line: PYxxx`: index blobs for a normal commit; worktree content for `-a`/`--all` (union of staged changes and unstaged tracked modifications); and worktree content of tracked/staged `.py` files matched by pathspec (`git ls-files --cached --full-name` relative to the commit's directory, including `-C`/`cd` subdirectories) for pathspec commits. Matching real git behavior, unrelated out-of-pathspec staged/dirty files and untracked files do not false-block a clean pathspec commit; `-m`/`-F`/`--author`/etc. flag values are never mistaken for pathspecs. Rule checks reuse `PythonRules` without changing the model.
  - **`gh pr merge` and `gh pr create`**: `gh pr create` and ordinary `git` commands never invoke `gh` (zero network from the hook for those). For `gh pr merge` on a GitHub remote with no target or target equal to the current branch, local branch rules run with zero `gh` calls. With an explicit PR target (number, URL, or another branch name), PreToolUse runs one read-only `gh pr view <target> --json headRefName,baseRefName` (passing `--repo <repo>` from `--repo`/`-R` if given, 10-second timeout) to obtain the real `headRefName`/`baseRefName`, then checks merge method (`GF402`: feature/release/hotfix require `--squash`, `main`→`develop` sync PR requires `--merge`) and `--delete-branch` on short-lived branches (`GF301`). If that lookup fails, `gh` is missing, or it times out, PreToolUse **fails closed (`deny`)** with actionable retry/auth guidance rather than falling back to the current branch; stderr/token contents are never echoed. Non-GitHub remotes skip PR checks and make zero `gh` calls.

---

## Git Flow rules and worktree branch mapping

- Protected branches `main` and `develop`: no direct `git commit` or `git push` — all changes go through topic branches and PRs.
- Branch conventions: `feature/<kebab-case>` (`develop` → `develop`, max length 72, short-lived), `release/<x.y.z>` (`develop` → `main`, short-lived), `hotfix/<x.y.z>` (`main` → `main`, short-lived), `support/<major>.x` (`main`, long-lived, excluded from automatic short-lived cleanup). PRs require an issue reference (`Closes`/`Fixes`/`Resolves #N`, cross-repo `#N`, or issue URL) and squash merges for `feature`/`release`/`hotfix` (`main` → `develop` sync PRs use merge commits).
- Short-lived branches are recycled by lifecycle automation after merge/close; manual `git push --delete` of them and `gh pr merge --delete-branch` are denied.

### Worktree branch mapping

1. **Local commits**: local branches named `worktree-*` or `worktree/*` (as created by Claude Code's native worktree isolation) are exempt from the `feature/*` regex and **may commit locally**. Committing directly on `main`/`develop` is still forbidden.
2. **Push mapping**: pushing `HEAD` or a `worktree-*` branch to a same-name remote branch is **denied** (`GF501`). Push to a compliant remote branch with explicit refspec mapping instead:
   ```bash
   git push origin HEAD:refs/heads/feature/issue-<N>-<slug>
   ```
3. **Pull requests**: open the PR with `--head feature/issue-<N>-<slug>` (the mapped remote branch) and `--base develop`, with `Closes #N` in the body — using `worktree-*` as PR head is rejected.
4. **Server-side ruleset stays strict**: `restrict-branch-creation` allows creation of **only** `refs/heads/main`, `refs/heads/develop`, `feature/*`, `release/*`, `hotfix/*`, and `support/*` — `worktree-*` is **not** allowed on the remote. `protect-main-develop` protects `main` and `develop` from deletion and non-fast-forward pushes, requires PRs with review-thread resolution (`required_approving_review_count: 0`) and the `git-flow` status check, and repository `delete_branch_on_merge` is set to `false` so lifecycle automation controls branch reclamation.

---

## Native permission rules synced by `/sagittarius:sync`

`/sagittarius:sync` writes three keys into user `$CLAUDE_CONFIG_DIR/settings.json`:

### `autoMode.soft_deny` — exactly 7 rules

1. `Depend on Ports` — inner business code depends on `typing.Protocol`/`abc.ABC` interfaces injected at composition roots, not concrete adapters (language-neutral).
2. `Layout` — inner code grouped by business module (with `model`, `use_case`, `repository` inside each package), technology I/O in outer adapters, dependencies pointing inward only (language-neutral).
3. `Class Shape` — no inheritance for utility reuse or deep hierarchies, one cohesive responsibility per class, no conceptless or state-hiding wrapper classes, small instance attribute counts (language-neutral).
4. `Model Owns Rules` — domain models own invariants, transitions, and validation; use cases only load, call model methods, persist, and coordinate I/O/transactions (language-neutral).
5. `Task Logic` — build/test/lint/migrate/release logic lives in typed, linted repository code invoked by native task runner targets (e.g. root `Makefile` targets / `make` or `CMakeLists.txt` / `cmake` CTest), not inline shell recipes or temp scripts (language-neutral).
6. **`No Scripts Directory`** — forbids creating a standalone `scripts/` directory of loose build/test/lint/release scripts; requires native task runner targets such as **Makefile targets (`make`)** and **CMakeLists targets (`cmake` / CTest)** invoking typed, linted codebase logic.
7. **`Explicit Imports`** (explicitly Python-scoped) — forbids Python dependency-availability fallbacks: `try/except ImportError` fallback stubs, `importlib.util.find_spec` checks, or `sys.modules` probing. Required packages must be declared in project dependencies and imported explicitly at module top.

### `autoMode.hard_deny` — 2 rules

1. **`Worktree Isolation`** — implementer agents (`implementer`/feature/refactoring/bug-fix/perf roles or task names) must be spawned only with native `isolation="worktree"`; read-only Explore/plan/research/code-review agents need none.
2. **`File Write Roots`** — file write/edit/create/delete/move operations (tools and shell redirections like `>`, `>>`, `tee`, `sed -i`, `cp`, `mv`, `rm`, `mkdir`) are confined to git repos/metadata, session project roots (`CLAUDE_PROJECT_DIR`), linked git worktrees, and system temp directories.

Unlike `soft_deny`, `hard_deny` rules cannot be overridden by user prompts or allow exceptions. Both `soft_deny` and `hard_deny` preserve `"$defaults"` semantics (below).

### `permissions.deny` — 13 tool names

These bare tool names are appended idempotently so the native permission engine blocks them and hides them from the model's tool list (no `"$defaults"` literal is added to `permissions.deny`):
1. `EnterPlanMode`
2. `ExitPlanMode`
3. `DesignSync`
4. `NotebookEdit`
5. `RemoteTrigger`
6. `ReportFindings`
7. `ScheduleWakeup`
8. `AskUserQuestion`
9. `CronCreate`
10. `ExitWorktree`
11. `EnterWorktree`
12. `CronDelete`
13. `CronList`

### Merge, cleanup, and write guarantees

- **`"$defaults"` preservation**: for `autoMode.soft_deny` and `autoMode.hard_deny` — when a list does not exist yet it is created with `["$defaults", ...]`; an existing `"$defaults"` literal keeps its position; an existing list without `"$defaults"` is respected as an intentional replacement list (we **do not** force `"$defaults"` back in) and only missing plugin strings are appended.
- **Exact 17-entry legacy whitelist cleanup**: on default sync, 17 exact legacy strings (6 superseded general `soft_deny` entries and 11 old Python `soft_deny` entries from earlier Ordo setups) are removed using **full-string equality only** — never substring or fuzzy matching. Anything outside the whitelist (your custom rules, other plugins' rules) is untouched, and re-running sync is idempotent (it never deletes the newly written rules).
- **`remove` mode is exact-string based**: `/sagittarius:sync remove` removes precisely the current 7 `soft_deny` + 2 `hard_deny` + 13 `permissions.deny` strings from those three arrays. It never touches `"$defaults"` or any entry outside the plugin's 7+2+13 (note: if you had independently added a string byte-for-byte identical to a plugin rule, exact-string removal removes that occurrence too). Arrays that become empty remain valid JSON arrays, and other keys in the file are untouched.
- **Atomic write, symlink, and permission preservation**: writes go to a temporary file in the same directory followed by `os.replace`; if the target is a symlink, the symlink itself is preserved and its resolved target file is updated in place, preserving original file permissions (`chmod` mode bits). All unrelated top-level and nested keys (`env`, `autoMode.environment`, `permissions.allow`, etc.) are preserved. Rules are plain English natural-language strings with no secrets.

---

## Special environment fallbacks

- **Non-GitHub remotes** (e.g. GitLab, Gitea, or a purely local bare remote): local git rules still apply — protected `main`/`develop`, branch creation naming/length, Conventional Commits, short-lived branch deletion guards, and commit Python AST checks (staged or `-a`/pathspec worktree content per command form). `gh` / issue-link / PR-remote checks (including `gh pr view` merge prechecks) are automatically skipped so development works without GitHub or `gh`, with zero `gh` calls. Repository `init` (and `setup` Stage 2) specifically target GitHub and will fail cleanly with exit code `1` and an explanation on non-GitHub remotes, without partially inventing GitHub config.
- **`master` default branch**: Sagittarius never renames `master` to `main` and never force-creates a remote `main`. When remote default is `master` and `--confirm-master` was not passed, `init` exits `1` with a confirmation prompt on stderr. Explain the mapping to the user — `master` plays the `main` role — and re-run with `--confirm-master` only after explicit user confirmation. Under `--confirm-master` the following target-repository assets consistently use `master` as the main-role branch: remote `develop` is branched from `master`'s commit SHA; `protect-main-develop` `ref_name.include` is `["refs/heads/master", "refs/heads/develop"]`; `restrict-branch-creation` `ref_name.exclude` replaces the exact `"refs/heads/main"` entry with `"refs/heads/master"` (keeping `develop` and never allowing `worktree-*`); and both workflow branch trigger lists use `branches: [master, develop]` instead of `branches: [main, develop]`. For a normal `main` repository the asset output stays byte-identical to the original templates. Plugin-global `config/gitflow.toml` and local PreToolUse protected branch names remain `["main", "develop"]` per the unified-configuration contract (no custom per-repo `gitflow.toml` is written), and `feature/*` PRs still target `develop`.

---

## Uninstalling Sagittarius (follow this order)

Run these steps **in order** so the plugin's own CLI is still available for cleanup before you remove the plugin:

1. **Remove plugin permission rules from user settings first**: explicitly run `/sagittarius:sync remove`. Verify it exits `0` — this exact-removes the plugin's 7 `soft_deny` + 2 `hard_deny` + 13 `permissions.deny` entries from `$CLAUDE_CONFIG_DIR/settings.json` while keeping `"$defaults"` and your custom settings. (You can also run `python3 /path/to/Sagittarius/cli.py sync remove` with the same `CLAUDE_CONFIG_DIR`.)
2. **Uninstall the plugin**: use `/plugin` in Claude Code (or run `/plugin uninstall sagittarius@sagittarius`) to uninstall the plugin and, if desired, remove the marketplace registration via `/plugin marketplace remove sagittarius`.
3. **Manually delete any legacy personal rule copies if present**: if `~/.claude/rules/python.md` or `~/.claude/rules/architecture.md` exist from earlier manual installation on this machine, delete them yourself (`rm ~/.claude/rules/python.md ~/.claude/rules/architecture.md`) to prevent duplicate rule content. Sagittarius itself **never** deletes files under `~/.claude/rules/` automatically. You can verify with `/sagittarius:doctor` (while still installed) or by inspecting `~/.claude/settings.json` after step 1.
4. **Clean target repositories on demand (optional, owner action)**: each target repository already received its 2 workflows and `.github/sagittarius/` runner files via a normal merged pull request, and GitHub has the `protect-main-develop` and `restrict-branch-creation` rulesets plus `delete_branch_on_merge=false`. Repository owners may remove those files through a normal PR and adjust/delete the rulesets and repository merge settings in GitHub repository settings whenever they wish — uninstalling the local plugin does not mutate remote repositories.

---

## Architecture, development, and self-checks

Sagittarius dogfoods its own rules: its Python source is organized into inner single-word business packages (`gitflow`, `pythonlint`, `settings`, `bootstrap`, `review`) containing `model.py`, `use_case.py`, and `repository.py` (Protocol ports), with outer adapters in `adapters/` and a thin `cli.py` composition entry script. Its own code passes its own AST linter and its own `architecture.md` layout constraints.

The root `Makefile` recipes contain no inline task logic — every recipe line only invokes Python code, CLI subcommands, or the Claude plugin validator:

```bash
make help               # list all targets
make lint               # run plugin AST pythonlint over plugin code and tests
make gitflow-selfcheck  # deterministic Git Flow CLI checks loading bundled config/gitflow.toml
make test               # run all unit and integration tests via python -m unittest discover
make check              # lint + gitflow-selfcheck + test + strict plugin validation
```

`make check` covers all four verification blocks:
1. **AST self-check**: `python3 cli.py pythonlint --root .`.
2. **Git-flow lint self-check** (`gitflow-selfcheck`): loads bundled `config/gitflow.toml` and runs deterministic Git Flow CLI checks (`gitflow branch feature/issue-1-selfcheck`, `gitflow target feature/issue-1-selfcheck develop`, `gitflow message --text "feat: self check"`) that do not depend on your current branch, detached HEAD state, or remote branches.
3. **Full test suite**: `python3 -m unittest discover -s tests -t . -v`, including isolated end-to-end smoke tests using temporary git repositories, bare remotes, temporary `CLAUDE_CONFIG_DIR`/`HOME`/`CLAUDE_PLUGIN_DATA`, and a local fake `gh` CLI (no real GitHub network calls and never touching your real `~/.claude/settings.json`).
4. **Strict plugin validation**: `claude plugin validate . --strict` and `claude plugin validate .claude-plugin/plugin.json --strict` (override binary location with `make CLAUDE=/opt/homebrew/bin/claude check` if needed).
