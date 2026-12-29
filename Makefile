PYTHON ?= python3
CLAUDE ?= $(shell command -v claude 2>/dev/null || echo /opt/homebrew/bin/claude)

.PHONY: help lint gitflow-selfcheck test check

help: ## Show available make targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-20s %s\n", $$1, $$2}'

lint: ## Run bundled Python OOP AST self-lint on plugin code and tests
	$(PYTHON) cli.py pythonlint --root .

gitflow-selfcheck: ## Run deterministic Git Flow lint self-checks using bundled config/gitflow.toml
	$(PYTHON) cli.py gitflow branch feature/issue-1-selfcheck
	$(PYTHON) cli.py gitflow target feature/issue-1-selfcheck develop
	$(PYTHON) cli.py gitflow message --text "feat: self check"

test: ## Run all unit and integration tests with unittest
	$(PYTHON) -m unittest discover -s tests -t . -v

check: lint gitflow-selfcheck test ## Run AST self-lint, git-flow self-check, unit tests, and strict plugin validation
	$(CLAUDE) plugin validate . --strict
	$(CLAUDE) plugin validate .claude-plugin/plugin.json --strict
