# One-word commands. `make help` lists them.
SHELL := /bin/bash
COMPOSE ?= docker compose -f docker-compose.yml -f docker-compose.dev.yml
TEST_COMPOSE := docker compose -f docker-compose.test.yml
UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)

.DEFAULT_GOAL := help
.PHONY: help env up down logs ps migrate create-admin reprocess purge fixtures test test-live lint typecheck audit

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

env: ## Create/complete .env with random secrets (existing values are never changed)
	@python3 scripts/init_env.py

up: env ## Build and start the dev stack, wait until healthy
	@# api/worker run as uid 10001 and write ./logs/*.log through a bind mount (dev only);
	@# sticky bit: other local users can't delete or replace the log files
	@install -d -m 1777 logs
	$(COMPOSE) up -d --build --wait

down: ## Stop the stack (data volumes are kept)
	$(COMPOSE) down

logs: ## Follow logs of all services (or SERVICE=api)
	$(COMPOSE) logs -f --tail=100 $(SERVICE)

ps: ## Show service status
	$(COMPOSE) ps

migrate: ## Apply database migrations as the migrator role
	$(COMPOSE) run --rm migrate

create-admin: ## Create an admin interactively (EMAIL=you@example.com optional); no default accounts
	$(COMPOSE) exec api python -m app.cli create-admin $(if $(EMAIL),--email $(EMAIL))

reprocess: ## Re-queue documents (STATUS=failed by default, SINCE=YYYY-MM-DD optional)
	$(COMPOSE) exec api python -m app.cli reprocess --status $(or $(STATUS),failed) $(if $(SINCE),--since $(SINCE))

purge: ## Retention: delete originals/page images older than RETENTION_DAYS (or DAYS=90)
	$(COMPOSE) exec api python -m app.cli purge-originals $(if $(DAYS),--older-than $(DAYS)d)

fixtures: ## Regenerate backend/tests/fixtures (deterministic)
	cd backend && $(UV) run --frozen python -m tests.fixtures.make_fixtures

test: ## All tests except live ones, against throwaway Postgres + Redis (ARGS=... for pytest)
	@$(TEST_COMPOSE) run --rm --build tests pytest -p no:cacheprovider $(ARGS); \
	rc=$$?; $(TEST_COMPOSE) down -v --remove-orphans >/dev/null 2>&1; exit $$rc

test-live: env ## Tests that call real Gemini and OpenRouter (needs keys in .env)
	@set -a; source ./.env; set +a; \
	$(TEST_COMPOSE) run --rm --build -e GEMINI_API_KEY -e OPENROUTER_API_KEY tests \
	  pytest -p no:cacheprovider -m live $(ARGS); \
	rc=$$?; $(TEST_COMPOSE) down -v --remove-orphans >/dev/null 2>&1; exit $$rc

lint: ## ruff (incl. security rules) + format check
	cd backend && $(UV) run --frozen ruff check . && $(UV) run --frozen ruff format --check .

typecheck: ## mypy --strict on backend/app
	cd backend && $(UV) run --frozen mypy

audit: ## pip-audit on the locked runtime deps; Trivy on the image when trivy is installed
	cd backend && $(UV) export --frozen --no-dev --no-emit-project --format requirements-txt \
	  > /tmp/docintel-requirements.txt && \
	  $(UV) tool run pip-audit --strict --disable-pip --require-hashes -r /tmp/docintel-requirements.txt
	@if command -v trivy >/dev/null; then \
	  trivy image --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 docintel-backend:local; \
	else echo "trivy not installed; image scan runs in CI"; fi
