PYTHON ?= python3
CLAUDE ?= $(shell command -v claude 2>/dev/null || echo /opt/homebrew/bin/claude)

.PHONY: help lint test check

help: ## Show available make targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-8s %s\n", $$1, $$2}'

lint: ## Run bundled Python OOP AST self-lint on plugin code and tests
	$(PYTHON) cli.py pythonlint --root .

test: ## Run all unit and integration tests with unittest
	$(PYTHON) -m unittest discover -s tests -t . -v

check: lint test ## Run self-lint, unit tests, and strict plugin validation
	$(CLAUDE) plugin validate . --strict
	$(CLAUDE) plugin validate .claude-plugin/plugin.json --strict
