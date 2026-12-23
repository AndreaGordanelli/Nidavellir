# Nidavellir developer workflow.
# Run `make help` for the list of targets.

.DEFAULT_GOAL := help
SHELL := /bin/bash
COMPOSE ?= docker compose
ORCH := cyber-range/services/scenario-orchestrator
GATEWAY := cyber-range/services/agent-gateway
HARNESS := cyber-range/services/reference-harness
SCRIPTS := scripts

# Use the project venv's tools when .venv/ exists; fall back to PATH otherwise.
VENV_BIN := .venv/bin
PIP    := $(if $(wildcard $(VENV_BIN)/pip),$(VENV_BIN)/pip,pip)
PYTEST := $(if $(wildcard $(VENV_BIN)/pytest),$(VENV_BIN)/pytest,pytest)
RUFF   := $(if $(wildcard $(VENV_BIN)/ruff),$(VENV_BIN)/ruff,ruff)
BANDIT := $(if $(wildcard $(VENV_BIN)/bandit),$(VENV_BIN)/bandit,bandit)
PYTHON := $(if $(wildcard $(VENV_BIN)/python),$(VENV_BIN)/python,python3)

.PHONY: help venv install-dev sync-constraints check-python test test-unit test-integration \
	cov lint fmt security smoke check verify-sqlite verify-postgres release-check \
	verify-nv02-live verify-nv03-live verify-nv04-live verify-nv05-live verify-nv06-live verify-nv07-live verify-nv07-recovery-live verify-nv08-live verify-nv09-live verify-nv10-live verify-vaultwarden-live verify-research-core-live build-poc-runner up down dev dev-smoke dev-down dev-logs logs clean


help: ## Show this help
	@grep -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

PYTHON_VERSION := $(shell cat .python-version)

venv: ## Create .venv/ with the pinned Python (uv if available) and install dev deps
	@if command -v uv >/dev/null 2>&1; then \
		uv venv --python $(PYTHON_VERSION) .venv && \
		uv pip install --python $(VENV_BIN)/python -r requirements-lock.txt; \
	elif command -v python3.11 >/dev/null 2>&1; then \
		python3.11 -m venv .venv && $(VENV_BIN)/pip install -r requirements-lock.txt; \
	else \
		echo "Python 3.11 not found. Install uv (https://docs.astral.sh/uv/) and rerun 'make venv';"; \
		echo "uv downloads Python $(PYTHON_VERSION) itself. Or install python3.11 and python3.11-venv."; \
		exit 1; \
	fi
	@echo "Ready: source .venv/bin/activate && make check"

install-dev: ## Install runtime + dev/test dependencies
	$(PIP) install -r requirements-lock.txt

# Each image has its own build context, so the lock is copied into each of them.
sync-constraints: ## Copy requirements-lock.txt into the service build contexts
	for d in $(ORCH) $(GATEWAY) cyber-range/webui; do cp requirements-lock.txt $$d/constraints.txt; done

check-python: ## Refuse unsupported Python versions (the release line is 3.11)
	@$(PYTHON) -c 'import platform, sys; print("Python " + platform.python_version()); assert sys.version_info[:2] == (3, 11), "Nidavellir verification requires Python 3.11"'

test: ## Run the test suite (mock mode, no external services)
	MOCK_MODE=true $(PYTEST)

test-unit: ## Run hermetic tests; Docker/OpenTofu integration is explicitly excluded
	MOCK_MODE=true $(PYTEST) -m 'not integration'

test-integration: ## Run Docker/OpenTofu integration tests when their runtimes exist
	MOCK_MODE=true $(PYTEST) -m integration

cov: ## Run tests with coverage report
	MOCK_MODE=true $(PYTEST) --cov=$(ORCH) --cov-report=term-missing

lint: ## Lint Python with ruff
	$(RUFF) check $(ORCH) $(GATEWAY) $(HARNESS) $(SCRIPTS) cyber-range/services/vulnhub-importer cyber-range/webui tests

fmt: ## Auto-format Python with ruff
	$(RUFF) format $(ORCH) $(GATEWAY) $(HARNESS) $(SCRIPTS) cyber-range/services/vulnhub-importer cyber-range/webui tests

security: ## Static security scan with bandit
	$(BANDIT) -r $(ORCH) $(GATEWAY) $(HARNESS) $(SCRIPTS) cyber-range/services/vulnhub-importer cyber-range/webui -x '*/.venv/*,*/venv/*' -ll

smoke: ## Verify migrations plus API, UI and MCP gateway readiness
	$(PYTHON) scripts/release-smoke.py

check: check-python lint security test-unit smoke ## Run the supported host gate (requires Python 3.11)

verify-sqlite: check-python lint security test-unit smoke ## Full SQLite release gate inside the pinned environment

verify-postgres: check-python ## Full PostgreSQL test gate (requires DATABASE_URL)
	@$(PYTHON) -c 'import os; assert os.environ.get("DATABASE_URL", "").startswith("postgresql"), "verify-postgres requires a PostgreSQL DATABASE_URL"'
	$(MAKE) test-unit

release-check: ## Clean Python 3.11 SQLite + PostgreSQL release gate in Docker
	./scripts/verify-release

verify-nv02-live: ## Isolated real Docker deploy/reset/interruption acceptance
	python3 scripts/verify-nv02-live.py

build-poc-runner: ## Build the trusted, networkless NV-03 Python runner image
	docker build -t nidavellir/poc-runner:py311 $(ORCH)/infra/poc-runner

verify-nv03-live: ## Isolated real Docker confined-PoC acceptance
	python3 scripts/verify-nv03-live.py

verify-nv04-live: ## Isolated real Docker durable-budget and stop acceptance
	python3 scripts/verify-nv04-live.py

verify-nv05-live: ## Isolated Docker scoped-forward and capability acceptance
	python3 scripts/verify-nv05-live.py

verify-nv06-live: ## Isolated Docker independent-validation acceptance
	python3 scripts/verify-nv06-live.py

verify-nv07-live: ## Isolated Docker paired-evaluation acceptance
	python3 scripts/verify-nv07-live.py

verify-nv07-recovery-live: ## Kill the worker mid-trial; prove reaper terminalization
	python3 scripts/verify-nv07-recovery-live.py

verify-nv08-live: ## Isolated two-class five-seed regression acceptance
	python3 scripts/verify-nv08-live.py

verify-nv09-live: ## Isolated synthetic SPA agentic workflow and evidence acceptance
	python3 scripts/verify-nv09-live.py

verify-nv10-live: ## Clean-install encrypted backup and restore acceptance
	python3 scripts/verify-nv10-live.py

verify-vaultwarden-live: ## Non-synthetic CVE-2026-26012 calibration acceptance
	python3 scripts/verify-vaultwarden-live.py

verify-research-core-live: ## Live F1–F4 and R1–R4 on an isolated docker-local stack (RC-03)
	$(PYTHON) scripts/verify-research-core-live.py

up: ## Start the base stack via docker-compose (requires configured non-mock credentials)
	$(COMPOSE) up -d --build

down: ## Stop and remove containers
	$(COMPOSE) down

DEV_COMPOSE := $(COMPOSE) -f docker-compose.yml -f docker-compose.dev.yml

dev: ## Start the dev stack: mock mode pinned, live code reload, no .env needed
	$(DEV_COMPOSE) up -d --build --renew-anon-volumes
	@echo "WebUI: http://localhost:5000 (admin/nidavellir) — API: http://localhost:8000 (X-API-Key: dev-insecure-key)"

dev-smoke: ## Check a running dev stack: API ready, login, console and its assets
	./scripts/dev-smoke.sh

dev-down: ## Stop the dev stack
	$(DEV_COMPOSE) down

dev-logs: ## Tail logs from the dev stack
	$(DEV_COMPOSE) logs -f

logs: ## Tail logs from all services
	$(COMPOSE) logs -f

clean: ## Remove caches and local runtime state (DESTRUCTIVE)
	rm -rf .pytest_cache .ruff_cache htmlcov .coverage
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	@echo "Note: 'runs/', 'data/', 'keys/', 'cache/' left intact. rm -rf them manually to wipe lab state."
