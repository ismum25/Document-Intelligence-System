# Phase 1 handoff: Foundation

Writer → Reviewer. Scope: script.md §2 (infra), §3 (backend core), §4 `deps.py`, `routes/auth.py`, `routes/health.py`, `schemas/common.py`, `schemas/auth.py`, the §9 harness, and the Phase 1 security tests.

## Files added

Everything is new (the repo held only `docs/reviews/WORKFLOW.md`).

**Infra (repo root)**
- `docker-compose.yml`: production layout. caddy, api, worker-cpu, worker-io and worker-default; postgres and redis; `migrate` (profile `tools`), `flower` (profile `debug`, 127.0.0.1 only) and `clamav` (profile `scan`). It also defines the network zones and the hardening.
- `docker-compose.dev.yml`: the lean stack used by `make up`. It has one `worker`, console logs, a `./logs` bind mount and lower memory limits. The prod worker pools sit behind profile `prod`.
- `docker-compose.test.yml`: postgres and redis on tmpfs, plus a `tests` service (backend image, target `test`).
- `infra/caddy/Caddyfile`, `infra/postgres/init/01-roles.sql`
- `.env.example`, `.gitignore`, `Makefile`, `.pre-commit-config.yaml`, `.github/workflows/ci.yml`, `.github/dependabot.yml`
- `scripts/init_env.py` (`make env`): creates or completes `.env` with random secrets. It never changes existing values and never prints them.

**Backend**
- `backend/Dockerfile`: stages are builder, builder-dev, models, runtime, test and release. The runtime runs as non-root uid 10001 and has tesseract, libmagic, libgomp and fonts. It takes the build arg `WITH_PADDLE=0`.
- `backend/.dockerignore`, `backend/pyproject.toml`, `backend/uv.lock` (148 packages; PaddleOCR sits in the optional extra `ocr-paddle`), `backend/alembic.ini`
- `app/main.py`: `create_app()`, the lifespan, and `RequestContextMiddleware` (request ID, start/end log lines, a safe 500).
- `app/core/config.py`, `logging.py`, `security.py`, `errors.py`, `ratelimit.py`
- `app/db/session.py`, `models.py`, `migrations/env.py`, `migrations/script.py.mako`, `migrations/versions/0001_initial.py`
- `app/storage.py`, `app/cli.py`
- `app/api/__init__.py` (`API_PREFIX`), `app/api/deps.py`, `app/api/routes/auth.py`, `app/api/routes/health.py`
- `app/schemas/common.py`, `app/schemas/auth.py`

**Tests** (`backend/tests/`)
- `conftest.py`, `factories.py`
- `unit/`: test_app, test_cli, test_config, test_deps, test_logging, test_ratelimit, test_security, test_storage
- `integration/`: test_schema (migration, constraints, indexes, ownership, grants), test_auth_flow, test_health, test_cli
- `security/`: test_sessions, test_csrf, test_route_protection, test_log_redaction

## How to run and verify

```bash
cd docintel
make env                # completes .env with random secrets; existing values (your LLM keys) untouched
make up                 # base + dev compose, builds, waits until healthy
make ps
make migrate            # alembic upgrade head as docintel_migrator (one-off `migrate` service)
make create-admin EMAIL=you@example.com            # interactive: password twice + strength check
# non-interactive (scripted), password never in argv:
printf '%s\n' "$PW" | docker compose -f docker-compose.yml -f docker-compose.dev.yml \
  exec -T api python -m app.cli create-admin --email you@example.com --password-stdin
# (or DOCINTEL_ADMIN_PASSWORD env var; --role reviewer creates a reviewer)

# Through Caddy. Non-browser clients must send Origin on unsafe methods.
curl -sk -c jar -H 'Origin: https://localhost' -H 'Content-Type: application/json' \
  --data-binary @login.json https://localhost/api/v1/auth/login        # -> 200 + csrf_token
curl -sk -b jar https://localhost/api/v1/auth/me                       # -> 200
curl -sk -b jar -c jar -X POST -H 'Origin: https://localhost' -H "X-CSRF-Token: $CSRF" \
  https://localhost/api/v1/auth/logout                                 # -> 204
curl -sk -b jar https://localhost/api/v1/auth/me                       # -> 401
curl -skI https://localhost/api/v1/health                              # headers

make test               # full suite in docker-compose.test.yml (ARGS="-k csrf" to filter)
cd backend && uv run pytest tests/unit   # fast local unit tests, no services needed
make lint && make typecheck && make audit
make logs SERVICE=api   # or: tail -f logs/docintel.log
make down
```

## Check results (real output)

| Check | Result |
|---|---|
| `docker compose -f docker-compose.yml -f docker-compose.dev.yml config --quiet` | ok (also ok for `docker-compose.yml` alone and `docker-compose.test.yml`). Dev services: `redis postgres worker api caddy` |
| `make up` | `Container docintel-{api,caddy,postgres,redis,worker}-1 Healthy`. `ps`: only caddy publishes ports (`0.0.0.0:80->80`, `0.0.0.0:443->443`) |
| `make migrate` | `Running upgrade  -> 0001, Initial schema: every table, constraint and index, plus least-privilege grants.` |
| create-admin (stdin) | `Created admin admin@docintel.local`, exit 0 |
| Through Caddy | login 200, me 200, logout without `X-CSRF-Token` 403 (`CSRF token missing or invalid`), logout 204. **Replaying the pre-logout cookie: 401.** Login with `Origin: https://evil.example`: 403. 2 MB body to `/api/*`: 413 (Caddy, 1 MB cap). `http://localhost/...`: 308 to https. `/ready`: `{"status":"ok"}` |
| Cookie | `set-cookie: __Host-session=<redacted>; HttpOnly; Max-Age=43200; Path=/; SameSite=lax; Secure` |
| `curl -kI .../health` | `HTTP/2 200`, `x-content-type-options: nosniff`, `referrer-policy: strict-origin-when-cross-origin`, `permissions-policy: camera=(), microphone=(), geolocation=()`, `x-request-id: …`. No `Server` and no `Via`. HSTS is added only when `ENV=production` |
| Client IP | `X-Forwarded-For: 6.6.6.6` sent by the client is ignored; the log shows `ip=172.20.0.1` (Caddy's view) |
| Isolation and hardening | api cannot reach the internet (`blocked OSError`). api and worker run as `uid=10001`, read-only rootfs, `capdrop=[ALL]`, `no-new-privileges`, memory and pids limits. postgres runs as uid 999 and redis as `redis`, both with caps ALL dropped and read-only rootfs. caddy drops ALL and adds only NET_BIND_SERVICE |
| Memory (dev, idle) | api 71 MiB, postgres 44 MiB, caddy 31 MiB, redis 7 MiB, worker <1 MiB |
| Live DB | tables owned by `docintel_owner`. App grants: `auth_events`, `corrections`, `processing_events` = `INSERT,SELECT`; `line_items` = `DELETE,INSERT,SELECT,UPDATE`; `users` = `INSERT,SELECT,UPDATE`. `docintel_app` connlimit 60 |
| `make lint` | `All checks passed!` / `45 files already formatted` |
| `make typecheck` | `Success: no issues found in 23 source files` (mypy --strict) |
| `make test` | `============================= 138 passed in 8.05s ==============================` |
| `uv run pytest tests/unit` (local) | `75 passed` |
| `make audit` (pip-audit) | `No known vulnerabilities found` (after bumping Pillow to 13; 12.3 had 42 advisories). Trivy isn't installed locally and runs in CI |
| Logs | `make logs SERVICE=api` / `docker compose logs api` show console lines, e.g. `[info] request.end  [app.main] duration_ms=7.8 method=POST request_id=68db… route=/api/v1/auth/logout status=204 user_id=01a2…`. `./logs/docintel.log` is written (97 lines after the run; mode 0644, readable). The admin password appears 0 times in it |

Tests per file: integration — schema 25, cli 3, auth_flow 2, health 2. security — csrf 12, sessions 10, log_redaction 5, route_protection 4. unit — config 20, security 16, storage 12, app 9, cli 7, logging 6, ratelimit 3, deps 2.

## Deviations from script.md (with reasons)

1. **Rate limiting doesn't use slowapi.** A ~20-line Redis fixed-window limiter (`core/ratelimit.py`) is applied in two places. `current_user` enforces 600/min per user. The login route enforces 5/min per IP and 5/min per email. slowapi key functions can't see the JSON body (needed for the per-email limit), and a middleware runs before authentication, so it can't key "per user". slowapi is therefore not a dependency. The limits table is kept as constants (uploads, search and the SSE cap get used in later phases).
2. **CSRF is enforced in two places:** `OriginGuardMiddleware` checks Origin on every unsafe method (this covers login CSRF too), and `current_user` checks `X-CSRF-Token` with `verify_csrf` on unsafe methods. There is no separate `csrf_protect` dependency. Every protected route gets CSRF automatically, so none can forget it.
3. **No testcontainers** (WORKFLOW decision). `docker-compose.test.yml` provides the services. CI runs the same `make test` instead of GitHub service containers, because the roles init SQL must run before the database exists.
4. **Schema additions beyond plan §6.1** (they avoid a migration churn later):
   - `documents.segment_count` and `invoices.segment_no` with `unique(document_id, segment_no)`. plan §4.1 says tasks upsert by `(document_id, segment)`, and "all segments done" needs a count.
   - `documents.file_purged_at` (script §3 cli `purge-originals`).
   - `invoices.prompt_hash` (§6: "the hash is stored with every result").
   - `processing_events.user_id` (plan §10: approvals and reprocesses are audited "with the user").
   - `detected_type` also allows `'unsupported'`, so rejected uploads are recorded, not dropped (§4 uploads).
   - `batches.created_by`, `corrections.corrected_by` and `validation_issues.resolved_by` are `uuid references users(id)` rather than `text`, because a users table now exists.
   - `line_items` has `unique(invoice_id, position)`.
   - `related_invoice_id` uses `on delete set null`.
   - Extra indexes: a keyset index `documents(created_at desc, id desc)`, plus partial indexes on nullable foreign keys.
   - Extra check constraints: stage values, `sha256` length 32, non-negative counts, `page_end >= page_start`.
5. **`ErrorCode` gains `UNAUTHENTICATED` and `INTERNAL_ERROR`.** 401 and generic 500 problems need a code.
6. **Networks:** an extra `public` network carries only Caddy's published ports. `edge` is `internal: true`, so api and web have no internet. Caddy has a fixed address, `172.29.211.10` on `172.29.211.0/24`, which is the only `FORWARDED_ALLOW_IPS`.
7. **Secrets are passed per service** with explicit `environment:` interpolation, not `env_file: .env`, so each service sees only its own. The API never gets LLM keys or the migrator password. Only the `migrate` one-off service gets `MIGRATOR_DATABASE_URL`, and `make migrate` uses it.
8. **Uvicorn's access log is off** (`--no-access-log`). The middleware's `request.start`/`request.end` lines replace it: method, route template, status, duration_ms, request_id and user_id. If someone turns it on, it goes through the same pipeline with query strings dropped (filter + test). Health and ready probes log at DEBUG to keep INFO readable.
9. **Routers carry the absolute `/api/v1` prefix.** FastAPI 0.165 includes routers lazily, so `scope["route"].path` would lack include-time prefixes and the logged route template would be wrong. `test_route_templates_are_absolute` guards this. Route enumeration in tests uses `fastapi.routing.iter_route_contexts`, which also sees include-time dependencies.
10. **Dependencies read `request.app.state.settings`** (what `create_app(settings)` was built with) rather than `get_settings()`.
11. **Dev docs** are at `/api/v1/docs` and `/api/v1/openapi.json`, so Caddy routes them. In production both are `None`.
12. **`/health` also accepts HEAD** (probes, `curl -I`).
13. **CLI:**
    - `create-admin` also takes `--role reviewer`, because nothing else can create reviewers.
    - Non-interactive input comes from `--password-stdin` or `DOCINTEL_ADMIN_PASSWORD`, never argv.
    - `reprocess` and `purge-originals` arrive in Phase 2 with the worker pipeline.
    - `export-openapi` is implemented.
14. **`Storage.save_stream(stream: BinaryIO, max_bytes)` is sync.** Phase 2 calls it in a threadpool with `UploadFile.file`, and workers can call it directly.
15. **Container users:** Caddy runs as root with every capability dropped except `NET_BIND_SERVICE` (it binds 80/443). Postgres runs as uid 999 and Redis as `redis`, rather than uid 10001. Hardening applies to all of them.
16. **Redis:** ACL user `docintel` (`+@all -@admin`, default user off). The password goes into a 0600 tmpfs config file, not argv.
17. **Dependencies:**
    - Added `pgvector` (the SQLAlchemy `Vector` type), an explicit `numpy`, and `fakeredis` (dev).
    - `paddleocr` and `paddlepaddle` live in the optional extra `ocr-paddle`.
    - `pillow>=13` for the security fixes.
18. **Loggers:** `log = structlog.get_logger(__name__)` appears in every module that logs. Modules that never log (config, models, session, deps, schemas) don't define an unused logger.
19. **`.env`:** the user had already created `.env` with their two LLM keys. `scripts/init_env.py` appended the missing settings with random secrets and left those keys untouched (file mode 0600).
20. **Makefile:** added `env`, `ps` and `help`. `seed`, `eval`, `gen-api-types` and `purge` arrive with their code (Phases 2, 4 and 5).
21. **CI:** the `frontend` and `e2e` steps are gated on `frontend/package-lock.json` (npm, per WORKFLOW). The golden-set eval step arrives with `eval/` in Phase 5.

## Known gaps

- **The dev `worker` is a placeholder** (`sleep infinity`) until Phase 2 adds `app/workers/celery_app.py`. The base-compose worker commands and healthchecks already point at it.
- **No `web` service yet** (Phase 4). Caddy's `/` → `web:3000` returns 502 until then. `/api/*` works.
- **`/opt/models` is empty.** PaddleOCR and fastembed downloads with pinned versions and checksum checks arrive with Phases 2 and 3.
- **`WITH_PADDLE=1` cv2 conflict:** paddlex pins `opencv-contrib-python==4.10` alongside our `opencv-python-headless`, and both provide `cv2`. Phase 2 must resolve this, e.g. with a uv override, before enabling Paddle.
- **No deactivation or role-change path.** A session keeps the role it was issued with until it expires (≤12 h). Today only the CLI creates users. Login already refuses inactive users.
- **Fixed-window limiter** allows up to 2× burst across a window boundary (commented as a shortcut).
- **Login work is close but not identical across failure paths.** Unknown email: argon2 + 1 insert. Wrong password: argon2 + update + insert.
- **Origin is required on unsafe methods,** so non-browser clients (curl, scripts) must send `Origin: https://localhost`.
- **Not run locally:** Trivy and gitleaks (not installed). The CI workflow was YAML-validated only, since there is no remote.
- **Image size** is 1.44 GB (venv 801 MB: opencv, onnxruntime, pandas, pymupdf, numpy, …). All of these are spec'd dependencies, installed now so later phases don't change the lockfile.
- `alembic downgrade` drops every table (dev only).
- **The local dev DB holds an `admin@docintel.local` account** created during verification (random password, not stored in the repo). Volumes persist across `make down`.
