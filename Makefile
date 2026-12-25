SHELL := /bin/bash
.DEFAULT_GOAL := help
TOX_PARALLEL ?= 2

.PHONY: help install hooks lint check links

help: ## Show the available developer commands
	@awk 'BEGIN {FS = ":.*##"; printf "Usage:\n  make <target>\n\nTargets:\n"} /^[a-zA-Z0-9_-]+:.*?##/ {printf "  %-12s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install the project and developer tools
	uv sync --all-extras --dev

hooks: ## Install the prek git hooks
	uv run --all-extras prek install -f

lint: ## Run all prek hooks
	uv run --all-extras prek run --all-files

check: ## Run the full local CI-equivalent suite (TOX_PARALLEL=2 by default)
	uv run --locked --all-extras tox run-parallel --parallel $(TOX_PARALLEL) --parallel-no-spinner

links: ## Check every link in the docs, including the links to external sites
	uv run --locked --all-extras tox run -e links_external
