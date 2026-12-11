# One-word commands. `make help` lists them.
SHELL := /bin/bash
COMPOSE ?= docker compose -f docker-compose.yml -f docker-compose.dev.yml
TEST_COMPOSE := docker compose -f docker-compose.test.yml
UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)
EVAL_RUN = cd backend && PYTHONPATH=.. $(UV) run --frozen --group eval python -m
# Real providers when keys are configured, the offline FakeProvider otherwise.
PROVIDER ?= $(if $(shell grep -sE '^GEMINI_API_KEY=.+' .env),auto,fake)
SPLIT ?= all

.DEFAULT_GOAL := help
.PHONY: help env up down logs ps migrate create-admin reprocess purge fixtures test test-web e2e gen-api-types test-live test-report dataset real-pack seed eval report lint typecheck audit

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

create-admin: ## Create an admin (EMAIL=... optional; DOCINTEL_ADMIN_PASSWORD in the environment for scripts)
	$(COMPOSE) exec $(if $(DOCINTEL_ADMIN_PASSWORD),-T -e DOCINTEL_ADMIN_PASSWORD) api python -m app.cli create-admin $(if $(EMAIL),--email $(EMAIL))

reprocess: ## Re-queue documents (STATUS=failed by default, SINCE=YYYY-MM-DD optional)
	$(COMPOSE) exec api python -m app.cli reprocess --status $(or $(STATUS),failed) $(if $(SINCE),--since $(SINCE))

purge: ## Retention: delete originals/page images older than RETENTION_DAYS (or DAYS=90)
	$(COMPOSE) exec api python -m app.cli purge-originals $(if $(DAYS),--older-than $(DAYS)d)

fixtures: ## Regenerate backend/tests/fixtures (deterministic)
	cd backend && $(UV) run --frozen python -m tests.fixtures.make_fixtures

test: ## All tests except live ones, against throwaway Postgres + Redis (ARGS=... for pytest)
	@$(TEST_COMPOSE) run --rm --build tests pytest -p no:cacheprovider $(ARGS); \
	rc=$$?; $(TEST_COMPOSE) down -v --remove-orphans >/dev/null 2>&1; exit $$rc

test-web: ## Frontend checks: Biome, tsc, Vitest
	cd frontend && npm ci --no-audit --no-fund && npx biome ci . && npx tsc --noEmit && npx vitest run

e2e: ## Playwright through Caddy against the running stack (make up first); JUnit in docs/test-results
	@mkdir -p docs/test-results
	cd frontend && PLAYWRIGHT_JUNIT_OUTPUT_NAME=../docs/test-results/e2e-junit.xml npx playwright test --reporter=list,junit

walkthrough: ## Record docs/walkthrough/walkthrough.mp4 on a fresh demo stack (PYTHON= with Playwright; ~16 LLM calls)
	frontend/tests/walkthrough/record.sh

test-report: ## Backend + frontend suites -> docs/test-results/ (JUnit XML, coverage, summaries)
	@mkdir -p docs/test-results
	@# Runs as you, so the result files are yours; the container only writes to /tmp and /results.
	@$(TEST_COMPOSE) run --rm --build --user "$$(id -u):$$(id -g)" -e COVERAGE_FILE=/tmp/.coverage \
	  -v "$(CURDIR)/docs/test-results:/results" tests pytest -p no:cacheprovider -q \
	  --junitxml=/results/backend-junit.xml --cov=app --cov-report=term \
	  --cov-report=xml:/results/backend-coverage.xml 2>&1 | tee docs/test-results/backend-summary.txt; \
	rc=$${PIPESTATUS[0]}; $(TEST_COMPOSE) down -v --remove-orphans >/dev/null 2>&1; exit $$rc
	cd frontend && npx vitest run --reporter=default --reporter=junit \
	  --outputFile.junit=../docs/test-results/frontend-junit.xml 2>&1 | sed "s|$(CURDIR)/||g" | tee ../docs/test-results/frontend-summary.txt

gen-api-types: ## OpenAPI -> frontend/lib/api/schema.d.ts
	cd backend && ENV=development DATABASE_URL=postgresql://x:x@localhost/x REDIS_URL=redis://x:x@localhost/0 \
	  SESSION_SECRET=unused $(UV) run --frozen python -m app.cli export-openapi --out ../frontend/openapi.json
	cd frontend && npx openapi-typescript openapi.json -o lib/api/schema.d.ts

test-live: env ## Tests that call real Gemini and OpenRouter (needs keys in .env)
	@set -a; source ./.env; set +a; \
	$(TEST_COMPOSE) run --rm --build -e GEMINI_API_KEY -e OPENROUTER_API_KEY -e GEMINI_MODEL \
	  -e GEMINI_SMALL_MODEL -e GEMINI_THINKING_LEVEL -e OPENROUTER_MODEL tests \
	  pytest -p no:cacheprovider -m live $(ARGS); \
	rc=$$?; $(TEST_COMPOSE) down -v --remove-orphans >/dev/null 2>&1; exit $$rc

dataset: ## Generate the labelled synthetic set (COUNT=150 SEED=7; STRESS=1 adds a 1,000-page file)
	$(EVAL_RUN) eval.generate_dataset --count $(or $(COUNT),150) --seed $(or $(SEED),7) $(if $(STRESS),--stress)

real-pack: ## Rebuild the 10-page combined PDF of the public real receipts (eval/dataset/real-public)
	$(EVAL_RUN) eval.real_pack

seed: ## Generate the set if needed and upload a 12-file sample (EVAL_EMAIL/EVAL_PASSWORD)
	@test -f eval/dataset/synthetic/manifest.json || $(MAKE) dataset
	$(EVAL_RUN) eval.run_eval --limit 12 --out ../eval/results/seed.json

eval: ## Labelled set through the API -> eval/report.md (PROVIDER=fake|auto|gemini|openrouter SPLIT=all|heldout|real FORCE_OUTAGE=1)
	@if [ "$(SPLIT)" = real ]; then $(MAKE) --no-print-directory real-pack; \
	  else test -f eval/dataset/synthetic/manifest.json || $(MAKE) dataset; fi
	@# A provider other than auto restarts the worker with it (`make up` restores .env's setting).
	@if [ "$(PROVIDER)" != auto ]; then LLM_PROVIDERS='["$(PROVIDER)"]' $(COMPOSE) up -d --wait worker; fi
	@if [ -n "$(FORCE_OUTAGE)" ]; then $(COMPOSE) exec -T redis sh -c \
	  'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli --user docintel --no-auth-warning SET circuit:gemini:open 1 EX 3600 >/dev/null'; fi
	$(EVAL_RUN) eval.run_eval --split $(SPLIT) --provider $(PROVIDER) $(if $(FORCE_OUTAGE),--force-outage) \
	  --out ../eval/results/$(SPLIT).json
	@$(MAKE) --no-print-directory report

report: ## eval/report.md from the latest synthetic (all, else heldout) and real runs in eval/results/
	@export LLM_PRICE_TABLE="$$(grep -sE '^LLM_PRICE_TABLE=' .env | cut -d= -f2-)"; $(EVAL_RUN) eval.report \
	  $(foreach f,$(or $(wildcard eval/results/all.json),$(wildcard eval/results/heldout.json)) \
	    $(wildcard eval/results/real.json),--results ../$(f)) $(if $(NOTE),--note "$(NOTE)")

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
