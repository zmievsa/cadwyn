SHELL := /bin/bash
.DEFAULT_GOAL := help
TOX_PARALLEL ?= 2

.PHONY: help install hooks lint focus docs check links

help: ## Show the available developer commands
	@awk 'BEGIN {FS = ":.*##"; printf "Usage:\n  make <target>\n\nTargets:\n"} /^[a-zA-Z0-9_-]+:.*?##/ {printf "  %-12s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install the project and developer tools
	uv sync --all-extras --dev

hooks: ## Install the prek git hooks
	uv run --all-extras prek install -f

lint: ## Run all prek hooks
	uv run --all-extras prek run --all-files

focus: ## Run selected tests and check their files (TESTS=... and optional FILES=...)
	@set -e; \
	read -ra tests <<< "$$TESTS"; \
	read -ra extra <<< "$$FILES"; \
	if (( $${#tests[@]} == 0 )); then echo 'Specify TESTS, e.g. make focus TESTS=tests/test_packages.py' >&2; exit 2; fi; \
	files=("$${tests[@]%%::*}" "$${extra[@]}"); \
	uv run --locked --all-extras prek run --files "$${files[@]}"; \
	uv run --locked --all-extras ty check -- "$${files[@]}"; \
	uv run --locked --all-extras pytest -- "$${tests[@]}"

docs: ## Build the docs in strict mode and check local links
	uv run --locked --all-extras tox run -e docs,links

check: ## Run the full local CI-equivalent suite (TOX_PARALLEL=2 by default)
	uv run --locked --all-extras tox run-parallel --parallel $(TOX_PARALLEL) --parallel-no-spinner

links: ## Check every link in the docs, including the links to external sites
	uv run --locked --all-extras tox run -e links_external
