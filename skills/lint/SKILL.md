---
name: lint
description: Run Sagittarius Python OOP and composition checks on a repository, staged changes, or specific files and show rule violations.
disable-model-invocation: true
---

# /sagittarius:lint

Run the Sagittarius bundled Python OOP linter against the target repository (or pass explicit arguments such as `--staged`, `--root <path>`, or file paths):

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/cli.py" pythonlint $ARGUMENTS
```

Guidelines for interpreting and reporting results:

- Exit code `0`: all checked Python files passed. Report the summary line to the user.
- Exit code `1`: rule violations were found. Report each violation's `path:line`, rule code (`PY101` through `PY603` or `PY000` syntax errors), and concrete fix guidance (for example, move free functions into object methods, use `typing.Protocol` interfaces, reduce instance attributes below 11, rename underscored package directories, or move imports to module top level outside `try`).
- Exit code `2`: files or bundled configuration could not be read. Show the stderr message so the user can resolve the underlying problem.

Do not create or modify `python-rules.toml` in the target repository: Sagittarius always uses its own bundled rule configuration. Do not run `make` in the target repository.
