# Sagittarius

Sagittarius is a self-contained Claude Code plugin that enforces a unified set of development standards across repositories: Git Flow branch and commit discipline, Conventional Commits, Python object-oriented composition rules checked deterministically through Python's AST, and explicit user-controlled synchronization of auto-mode permission rules.

Install the plugin from its bundled marketplace (or with `--plugin-dir` during local development):

```text
/plugin install sagittarius --marketplace ACautomata/Sagittarius
```

## Commands and Skills

- `/sagittarius:lint` (explicit user invocation only): runs bundled Python OOP checks and/or Git Flow branch, commit, push, and pull request checks against a repository. It supports full working-tree Python checks, `--staged` index blob checks, explicit file lists, and `gitflow` subcommands (`branch`, `target`, `commits`, `message`, `base`, `deletion`, `check`, `pull-request`, `pre-push`, `push`, `merge`). Pass `--root <path>` to target a specific repository or directory.
- `/sagittarius:gitflow`: Git Flow and Conventional Commits workflow guidance (also loaded automatically by the model for branch, commit, PR, release, hotfix, and worktree tasks), covering branch naming and length, squash vs merge-commit merges, tags, `main` → `develop` sync PRs, issue-driven short-lived branch recycling (`support/*` excluded), issue linking, and local `worktree-*` commit exemption with `feature/issue-<N>-<slug>` remote mapping.
- `/sagittarius:init`, `/sagittarius:doctor`, and `/sagittarius:sync` have their skill entry points reserved under `skills/` and will be wired in subsequent milestones.

## Rules and Architecture

- Inner business packages use single-word package names (`pythonlint`, `gitflow`, later `settings` and `bootstrap`) containing `model.py`, `use_case.py`, and `repository.py` (Protocol ports). Outer technology adapters live in `adapters/`, with `cli.py` at the plugin root as the module entry script.
- Rule configuration lives exclusively in the plugin's bundled `config/python-rules.toml` and `config/gitflow.toml`. Sagittarius never reads or writes `python-rules.toml` or `gitflow.toml` inside a target repository.

## Development

This repository's own Makefile only delegates to code, tests, and the Claude plugin validator:

```bash
make help    # list targets
make lint    # self-lint the plugin's Python code with its own AST rules
make test    # run all unittest suites
make check   # run lint, tests, and strict plugin/marketplace validation
```
