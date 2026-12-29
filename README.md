# Sagittarius

Sagittarius is a self-contained Claude Code plugin that enforces a unified set of development standards across repositories: Git Flow branch and commit discipline, Conventional Commits, Python object-oriented composition rules checked deterministically through Python's AST, and explicit user-controlled synchronization of auto-mode permission rules.

Install the plugin from its bundled marketplace (or with `--plugin-dir` during local development):

```text
/plugin install sagittarius --marketplace ACautomata/Sagittarius
```

## Commands and Skills

- `/sagittarius:lint` (explicit user invocation only): runs the bundled Python OOP linter against the current repository. It supports full working-tree checks, `--staged` checks that read blobs from the git index, and explicit file lists. Pass `--root <path>` to lint a specific repository or directory.
- `/sagittarius:gitflow`, `/sagittarius:init`, `/sagittarius:doctor`, and `/sagittarius:sync` have their skill entry points reserved under `skills/` and will be wired in subsequent milestones.

## Rules and Architecture

- Inner business packages use single-word package names (such as `pythonlint`) containing `model.py`, `use_case.py`, and `repository.py` (Protocol ports). Outer technology adapters live in `adapters/`, with `cli.py` at the plugin root as the module entry script.
- Python rule configuration lives exclusively in the plugin's bundled `config/python-rules.toml`. Sagittarius never reads or writes `python-rules.toml` inside a target repository.

## Development

This repository's own Makefile only delegates to code, tests, and the Claude plugin validator:

```bash
make help    # list targets
make lint    # self-lint the plugin's Python code with its own AST rules
make test    # run all unittest suites
make check   # run lint, tests, and strict plugin/marketplace validation
```
