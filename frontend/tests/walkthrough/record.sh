#!/usr/bin/env bash
# Record docs/walkthrough/walkthrough.mp4 (and preview.gif) on a fresh, empty stack (compose project
# "docintel-demo"), then remove that stack and its volumes. The dev stack is stopped while
# recording (both serve https://localhost) and started again afterwards; its data is kept.
#
#   python3 -m venv ~/.venvs/walkthrough                      # once
#   ~/.venvs/walkthrough/bin/pip install playwright markdown imageio-ffmpeg
#   ~/.venvs/walkthrough/bin/playwright install chromium
#   make walkthrough PYTHON=~/.venvs/walkthrough/bin/python
#
# LLM settings come from .env or the environment (e.g. GEMINI_MODEL, GEMINI_FALLBACK_MODEL,
# LLM_RPM); about 16 model calls.
set -euo pipefail
cd "$(dirname "$0")/../../.."
PY=${PYTHON:-python3}
DEMO="docker compose -p docintel-demo -f docker-compose.yml -f docker-compose.dev.yml"
export E2E_EMAIL=reviewer@example.com
E2E_PASSWORD=$("$PY" -c 'import secrets; print(secrets.token_urlsafe(24))')
export E2E_PASSWORD

test -f eval/dataset/synthetic/manifest.json || make dataset COUNT=40 SEED=9
make down
trap '$DEMO down -v --remove-orphans; make up' EXIT
make up COMPOSE="$DEMO"
make migrate COMPOSE="$DEMO"
DOCINTEL_ADMIN_PASSWORD="$E2E_PASSWORD" make create-admin COMPOSE="$DEMO" EMAIL="$E2E_EMAIL"
"$PY" frontend/tests/walkthrough/record_walkthrough.py
