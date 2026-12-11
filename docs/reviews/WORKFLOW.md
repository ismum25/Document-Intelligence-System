# Build workflow: writer, reviewer, tester

This file is the shared contract for the agents building DocIntel. Read it before every phase.

- **Spec:** `../script.md`, the file-by-file spec (in the parent folder `care guide/`). It is the source of truth.
- **Background:** `../plan.md` gives the reasons behind the design.
- **Brief:** `../Ai Engineer Task 1.3.pdf`.

## Roles

| Role | Job | Writes |
|---|---|---|
| **Writer** | Implements one phase at a time, exactly as script.md describes, with tests and logging | Code, tests, `docs/reviews/phase-N-handoff.md` |
| **Reviewer** | Reviews the phase for correctness, security, spec conformance, tests and logging. Runs the checks itself | `docs/reviews/phase-N-review.md` |
| **Tester** | After all phases are approved, runs the whole system end to end and verifies it behaves as expected | `docs/test-results/TEST_REPORT.md` |

The coordinator (the main session) passes messages between agents and stages each approved phase.

## Round protocol (each phase)

1. **Writer** builds the phase, runs the phase's checks, then writes `docs/reviews/phase-N-handoff.md` containing:
   - the files added or changed
   - how to run and verify them (exact commands)
   - check results (lint, typecheck, test summary lines)
   - deviations from script.md, with reasons
   - known gaps
2. **Reviewer** reads the handoff and the changes (`git status --porcelain` plus `git diff`; previous phases are staged, so anything unstaged or untracked is this phase). The reviewer also runs the checks, then writes `docs/reviews/phase-N-review.md`:
   - Verdict line: `VERDICT: APPROVED` or `VERDICT: CHANGES_REQUESTED`
   - Findings as a table: `ID | severity (blocker/major/minor/nit) | file:line | problem | suggested fix`
   - Blockers and majors must be fixed. Minors should be fixed. Nits are optional.
3. **Writer** fixes the findings and appends a `## Responses` section to the review file: one line per finding ID (`fixed: …` or `declined: reason`).
4. **Reviewer** re-checks and appends `## Round 2`, ending with a new verdict line. Up to 3 rounds.
5. On `APPROVED`, the coordinator runs `git add -A`, which stages the phase. **Nobody commits**; the user will commit.

## Phases

| Phase | Scope (script.md sections) | Done when |
|---|---|---|
| 1. Foundation | §2 infra (compose, Caddy, roles SQL, `.env.example`, Makefile, CI, Dependabot, pre-commit, `.gitignore`), §3 backend core (Dockerfile, pyproject, `main.py`, `core/*`, `db/*` + migration 0001 with the **full** schema including `users`, `auth_events`, `invoices.version` and grants, `storage.py`, `cli.py`), §4 `api/deps.py`, `routes/auth.py`, `routes/health.py`, `schemas/common.py`, `schemas/auth.py`; test harness; tests for all of the above, including the security tests for sessions, CSRF, route protection and log redaction | `make up` → caddy, api, postgres and redis healthy; `make migrate`; `make create-admin`; login → me → logout works through Caddy with curl; `make test` green |
| 2. Ingestion & document processing | §4 documents/events routes, `schemas/documents.py`, `services/uploads.py`, `progress.py`, `stage.py`; §5 entire `pipeline/`; §8 `workers/` (ingest, page ranges, finalize); `tests/fixtures/make_fixtures.py` + fixtures; upload-attack security tests | Uploading digital PDF, scanned PDF, JPG/PNG/TIFF, XLSX, XLS and CSV through Caddy fills `pages` with text; corrupted, encrypted and disguised files fail with the right `error_code`; SSE shows progress; tests green |
| 3. AI, validation, search | §6 entire `ai/` (both providers, router, circuit, budget, extract, grounding, normalize, column mapping, prompts), `pipeline/segment.py`, §7 `validation/*` and `search/*`, remaining worker tasks | Full pipeline on a sample invoice with fake providers produces invoices, issues and search chunks; router fallback table, circuit, budget, normalize (hypothesis) and rule tests green |
| 4. Remaining API & frontend | `routes/invoices.py`, `search.py`, `jobs.py`, `stats.py`, `services/corrections.py`; §11 entire frontend; Playwright e2e baseline | In the browser through Caddy: login → upload → live progress → review (page image + evidence boxes + tape) → correct → approve → search finds it |
| 5. Eval, docs, hardening | §10 `eval/*`, §12 `docs/*` + `README.md`, the remaining §9 security tests (injection, mass assignment, responses); `make audit`, lint and typecheck clean | `make seed` and `make eval` produce `eval/report.md` (fake provider unless keys are present); README setup works from a clean clone |

## Environment decisions (already made: follow them)

- **Machine:** Linux x86_64, 12 cores, **about 2 GB free RAM** (14 GB total, mostly used by other apps). Keep the dev stack lean:
  - Provide `docker-compose.dev.yml`, used by `make up`, with **one** `worker` service consuming all queues at concurrency 1.
  - Default `OCR_ENGINE=tesseract` in dev; PaddleOCR is selectable and baked into the image behind a build arg (`WITH_PADDLE=1`, default 0 in dev).
  - Set `mem_limit` on every service.
  - The full three-pool layout from script.md stays in `docker-compose.yml` for production.
- **Tools:**
  - Docker Compose v5 and Buildx are user-installed plugins (`docker compose …` works).
  - `uv` is at `~/.local/bin/uv`, with Python 3.12 available via `uv python`.
  - Node 22 + npm 9 are installed. **pnpm is not**, so use **npm** (`package-lock.json`, `npm ci`). Note this in `docs/decisions.md`.
  - tesseract, libmagic, postgres and redis exist **only inside containers**.
- **Tests:** don't use testcontainers (no Docker-in-Docker). `docker-compose.test.yml` provides `postgres` and `redis` on tmpfs plus a `tests` service built from the backend image that runs pytest. `make test` runs that. Fast pure-unit tests may also run locally with `uv run pytest tests/unit` where they don't need native libraries.
- **LLM keys:** the user will put `GEMINI_API_KEY` and `OPENROUTER_API_KEY` in `docintel/.env` themselves. **Never print, log, echo or commit `.env` or key values.** A `FakeProvider` lives in `app/ai/providers/fake.py`. It may be selected with `LLM_PROVIDERS=fake` **only when `ENV` is `development` or `test`**; config validation must refuse it in production. Live tests are marked `@pytest.mark.live` and skipped without keys.
- **Git:** never run `git commit`, `git push`, `git reset`, `git checkout -- …` or `git stash`. Don't touch staging; only the coordinator stages.
- **Secrets in the repo:** only `.env.example` with placeholders. `.env` is git-ignored from Phase 1.

## Logging requirements (user request: "add logger so I can see the logs")

- Every backend module: `log = structlog.get_logger(__name__)`. No `print`.
- **What to log:**
  - **INFO:** request start and end (method, route template, status, duration_ms, request_id, user_id), upload accepted or rejected (reason), every task start and end (task, document_id, job_id, duration_ms), stage transitions, OCR page done (page_no, engine, mean_confidence), provider calls (provider, model, purpose, outcome, latency_ms, tokens), fallback used, circuit opened or closed, budget events, validation summary (issue counts by severity), indexing done, login success and failure (email hashed or masked, IP)
  - **WARNING:** recoverable problems and retries
  - **ERROR:** failures, with `error_code`
  - **DEBUG:** details
- **Never log:** document text, prompts, LLM responses, passwords, cookies, tokens or API keys. The redaction processor (`core/logging.py`) enforces this, and a test proves it.
- **Formats:**
  - `LOG_FORMAT=console` (colored, human-readable; default in dev) or `json` (default in production)
  - `LOG_LEVEL` (default INFO)
  - optional `LOG_FILE`; in dev this writes a rotating file to `./logs/docintel.log` via a bind mount, so the user can open it in their editor
- Celery and Uvicorn logs go through the same structlog pipeline. `make logs` tails all services.
- **Frontend:** `lib/logger.ts`, with leveled console logging in dev that includes `request_id` from problem+json errors. Server-side Next.js logs go to stdout. Never log form values.

## Skills to use (via the Skill tool)

| Who | When | Skill |
|---|---|---|
| Writer | Postgres schema, migrations, SQL, indexes, locking | `supabase-postgres-best-practices` |
| Writer | Next.js / React code | `vercel-react-best-practices` |
| Writer | UI design and polish | `frontend-design`, then `impeccable` |
| Writer | Playwright e2e and screenshots | `webapp-testing` |
| Writer | Keeping code minimal and readable | `ponytail` |
| Reviewer | Every phase: bugs in the diff | `code-review` (level `high`) |
| Reviewer | Every phase: security of the changes | `security-review` |
| Reviewer | DB and frontend specifics | the domain skills above |
| Tester | Running the app and browser checks | `run`, `webapp-testing` |

## Code standards

- Python 3.12; `ruff` (rules in script.md §3) and `mypy --strict` on `app/` must pass.
- Money is `Decimal` and DB `numeric`; never float.
- All SQL is bound-parameter SQL; never string-built.
- Small functions, explicit names, docstrings on public functions. Comments only where the *why* isn't obvious.
- Each phase ships with its tests. Don't leave TODOs for core behaviour; record real gaps in the handoff.
