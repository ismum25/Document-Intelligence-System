VERDICT: CHANGES_REQUESTED

# Phase 1 review: Foundation

Reviewer → Writer. I reviewed all the untracked files against script.md §0–§4 and §9, the §13 rows that apply, plan.md §6.1 and §10, and the handoff. I read every file rather than relying on the handoff.

How the review was done:
- **`code-review` (high):** run on the repo path.
- **`security-review`:** fails without a git base (`origin/HEAD` is missing), so I did the security review by hand.
- **`supabase-postgres-best-practices`:** applied to the migration, the roles SQL, the grants and the pool settings.

Overall the phase is in good shape. The stack, sessions, CSRF, deny-by-default routing, DB least privilege, container hardening and network isolation all work as the handoff says, and I confirmed them live. Two majors block approval: one is an availability problem in login, the other is a logging leak path.

## Findings

| ID | Severity | File:line | Problem | Suggested fix |
|---|---|---|---|---|
| R1-1 | major | `backend/app/api/routes/auth.py:124` (also `:142`), `backend/app/core/security.py:41` | **Argon2 memory can take down the API.** Each verify allocates m=64 MiB, and `anyio.to_thread.run_sync` runs up to 40 at once by default. The API's `mem_limit` is 384 MiB in dev and 512 MiB in prod. **Live:** 5 concurrent logins (the per-IP limit) took the api container from 67 MiB to **383.6 MiB of 384 MiB**. A few source IPs (or IPv6 addresses) would OOM it or make it swap-thrash, and that takes every route down, not just login. The per-IP and per-email limits count requests per minute, not concurrent work. | Add a module-level `anyio.CapacityLimiter(2)` (sized as `mem_limit` minus baseline, divided by m) and pass `limiter=` to both `to_thread.run_sync` calls (verify and rehash). If a caller waits more than a few seconds, return 503 with `Retry-After` rather than queueing without bound. You could also switch to the OWASP profile (m=19 MiB, t=2, p=1) and let `needs_rehash` migrate existing hashes. Add a unit test that the limiter caps concurrency. |
| R1-2 | major | `backend/app/db/session.py:30`, `:68`; `backend/app/core/logging.py:91` | **DB bind parameters reach the logs.** SQLAlchemy puts `[parameters: (...)]` into the exception text, and `exception` is exempt from truncation, so raw values are logged. **Live:** one login with an over-long Unicode email (see R1-3) wrote `[parameters: (None, 'i̇i̇i̇…@aaaa….io', 'login_failed', '172.19.0.1', 'curl/8.1…` and a 150-line traceback to `logs/docintel.log`. That breaks the logging rule that login failures log the email "hashed or masked". In Phase 2 the same path logs page text and hashes. | Pass `hide_parameters=True` to `create_async_engine` and `create_engine` (and in `migrations/env.py`). Cap the `exception` string (e.g. 8 KB). Add a redaction test that forces a DB error carrying a sentinel value and asserts the sentinel is not in the log. |
| R1-3 | minor | `backend/app/schemas/auth.py:15`, `backend/app/api/routes/auth.py:115` | **Unauthenticated 500s on login.** (a) A NUL in `email` makes asyncpg reject the query, giving 500 INTERNAL_ERROR. (b) An email that grows under `.lower()` (e.g. `İ` → `i̇`) passes the 254-char schema check, then breaks the `auth_events` CHECK, giving 500. Both confirmed live. Each one also writes an ERROR traceback, and the attempt never reaches the `auth_events` audit. | Normalise in a `LoginRequest` validator: strip, lowercase, reject `[\x00-\x1f\x7f]`, and re-check `len <= 254` after lowering, so these give 422. Alternatively, send such input down the unknown-email path (generic 401 plus audit). Add tests for both inputs. |
| R1-4 | minor | `backend/app/core/config.py:42`; `.env.example:7`; `docker-compose.yml:32`, `:76` | **Unset `ENV` means development mode (fail-open).** `Settings.env` defaults to `"development"`, so every production-only check is skipped when `ENV` is unset: secret strength, the fake-LLM ban, docs off, HSTS. Also, `make env` writes `ENV=development` into `.env`, which overrides the base compose's `${ENV:-production}`. Running `docker compose up` on the production layout therefore starts in dev mode. | Default `env` to `"production"`. The dev overlay already sets `ENV: development` for api and worker; add it for `caddy` too. Then ship `.env.example` with `ENV=production` (or explain the choice there). Add a test that `Settings()` with no `ENV` and a weak secret raises. |
| R1-5 | minor | `backend/app/core/config.py:19-24` | **`is_placeholder` matches substrings, case-insensitively** (`"xxx"`, `"your-"`, …). Roughly 0.1% of random 43-char `token_urlsafe` secrets, and some real API keys, contain `xxx` in some case mix. Production then refuses to boot with a misleading "must be at least 32 random bytes" or "still a placeholder" error. | Compare the whole value against the known placeholders (`""`, `change-me`, `changeme`, `change_me`, `placeholder`, or values starting with `your-` or `<`). Add a test showing a random-looking secret that contains `xXx` is accepted. |
| R1-6 | minor | `backend/app/db/migrations/versions/0001_initial.py:250` | **`docintel_readonly` (eval/reporting) can read `users.password_hash` and all of `auth_events`** (emails, IPs, user agents). Confirmed in the live DB. That is more than an eval role needs. | Add `revoke select on users, auth_events from docintel_readonly; grant select (id, email, role, is_active, created_at, last_login_at) on users to docintel_readonly;`. Test that `select password_hash from users` as readonly is denied. |
| R1-7 | nit | `0001_initial.py:243` | The app role has table-wide `UPDATE` on `users`, so a SQL injection in any UPDATE path could set `role='admin'`. | Use a column-level grant: `grant update (failed_logins, locked_until, last_login_at, password_hash) on users`. Do role and active changes on a privileged connection when that path exists. |
| R1-8 | nit | `backend/app/core/security.py:79-82`, `auth.py:123` | The first unknown-email login in each process computes `dummy_hash()` (a full argon2 hash) **on the event loop**. That blocks every request for one hash, and that one response is about 2× slower, which reveals that the email doesn't exist. | Warm `dummy_hash()` in the lifespan through `to_thread`, or call it inside the worker thread. |
| R1-9 | nit | `backend/app/core/security.py:152` | The result of `set(..., xx=True)` is ignored, so a request racing a logout still authenticates. | Use `if not await redis.set(...): return None`. |
| R1-10 | nit | `Makefile:18`, `backend/app/core/logging.py:299` | `logs/` is world-writable with no sticky bit, and log files are created 0644. That is fine on a single-user laptop. On a shared host, other users can read the logs or replace the files. | In the dev overlay, run api and worker as the host uid (`user: "${UID:-1000}:${GID:-1000}"`) and use `install -d -m 0750 logs`. If that isn't possible, at least use `1777`. |
| R1-11 | nit | `backend/app/cli.py:84` | The CLI runs inside the api container and opens a second `RotatingFileHandler` on the API's `LOG_FILE`. A rotation done by the CLI leaves the API writing to the renamed `.1` file. | Make the CLI log to stdout only: `get_settings().model_copy(update={"log_file": None})`. |
| R1-12 | nit | `infra/caddy/Caddyfile:9-12` | A request with an unknown `Host` (SNI is `localhost`) gets an empty `200` with `server: Caddy` (confirmed live), because `-Server` only applies inside the site block. | Add `strict_sni_host on` to the global `servers {}` block, so mismatched hosts get a 421. Alternatively, add a catch-all site that calls `abort`. |
| R1-13 | nit | `backend/app/db/models.py:117`, `:166`; `0001_initial.py` | `documents.updated_at` and `invoices.updated_at` never change: there is no trigger or `onupdate`. 0001 is meant to be the complete schema, and adding a trigger later costs a migration. | Add a `set_updated_at()` trigger on both tables in 0001, or use `onupdate=func.now()` and decide how Phase 2 bumps `invoices.version`. |
| R1-14 | nit | `docker-compose.yml:226`, `docker-compose.test.yml:32` | The Redis ACL `+@all -@admin` still allows `@dangerous` commands (`FLUSHALL`, `FLUSHDB`, `KEYS`, `SWAPDB`, `MIGRATE`) to the app user. Any injection into Redis could wipe every session and the queue. | Use `-@admin -@dangerous`, then add back only what redis-py and kombu need (check with `make test` and with the Phase 2 worker). |
| R1-15 | nit | `backend/app/storage.py:89` | Keys are content-addressed, so identical uploads share one object, and `delete(key)` unlinks it without checking references. In Phase 2, purging an old document would delete a newer duplicate's original. | Before purging in Phase 2, check that no unpurged document still uses the key: `select 1 from documents where storage_key=:k and file_purged_at is null and id<>:id`. |
| R1-16 | nit | `backend/app/api/routes/auth.py:155`, `:176` | The login and `/me` responses carry `csrf_token` but have no `Cache-Control: no-store`. | Set `Cache-Control: no-store` on the auth routes. A simpler option is to set it for `/api/*` in Caddy, except page images, which get their own header. |
| R1-17 | nit | `docker-compose.yml:73-74` | In dev, Caddy publishes on `0.0.0.0`, so the stack is reachable from the LAN. | In `docker-compose.dev.yml`, use `ports: !override ["127.0.0.1:80:80", "127.0.0.1:443:443"]`. |

Considered and not raised:
- **Per-email limit and lockout used to block a victim's account.** The spec mandates 5/min per email and a lock after 10 failures, so this is a design trade-off, not a bug. Keep it in `docs/security.md`.
- **Caddy's 500 MB cap vs `MAX_UPLOAD_MB` × batch.** This is spec'd as written. Revisit in Phase 2.
- **Worker pool overflow vs `connection limit 60`.** Revisit in Phase 2, when the Celery processes exist.

## Checks I ran

| Check | Result |
|---|---|
| `make lint` | `All checks passed!` / `45 files already formatted` |
| `make typecheck` | `Success: no issues found in 23 source files` |
| `make test` | `============================= 138 passed in 8.09s ==============================` |
| `make up` | `docintel-{postgres,redis,api,worker,caddy}-1 Healthy`. `ps`: only caddy publishes ports (`0.0.0.0:80`, `0.0.0.0:443`) |
| `make migrate` | `Context impl PostgresqlImpl.` / `Will assume transactional DDL.` (already at head, so a no-op on the existing volume) |
| create-admin, stdin path | `Created admin reviewer-r1@docintel.local` (random password, never printed or stored in the repo) |
| Login through Caddy | `200`; body keys `['csrf_token', 'email', 'id', 'role']` |
| Session cookie | `set-cookie: __Host-session=<redacted>; HttpOnly; Max-Age=43200; Path=/; SameSite=lax; Secure` |
| `/me` | `200` |
| Logout without `X-CSRF-Token` | `403` `"CSRF token missing or invalid"` |
| Logout with the token but no `Origin` | `403` `"Cross-origin request blocked"` |
| Logout | `204` and `__Host-session=""; … Max-Age=0` |
| `/me` after logout | `401 UNAUTHENTICATED` |
| Replaying the pre-logout cookie | `401` |
| Response headers | `curl -skI /api/v1/health` → `HTTP/2 200`, `x-content-type-options: nosniff`, `referrer-policy: strict-origin-when-cross-origin`, `permissions-policy: camera=(), microphone=(), geolocation=()`, `x-request-id`. No `Server` and no `Via` |
| Unknown route | `404` `application/problem+json` with `request_id` |
| HTTP → HTTPS | `308 https://localhost/api/v1/health` |
| Body limit | 2 MB to `/api/v1/auth/login` → `413` (chunked as well) |
| Odd methods | `PROPFIND` → `405` problem+json. Lowercase `post` → `400` (rejected by uvicorn) |
| Client IP | Sending `X-Forwarded-For: 6.6.6.6` and `X-Real-IP: 7.7.7.7` has no effect. The log shows `ip=172.19.0.1` |
| R1-3 | NUL email → `500 INTERNAL_ERROR`. Expanding-Unicode email → `500 INTERNAL_ERROR` |
| R1-2 | The log shows `[parameters: (None, 'i̇i̇…@aaa….io', 'login_failed', '172.19.0.1', 'curl/8.1…` |
| R1-1 | 5 concurrent logins: api memory peaked at `383.6MiB / 384MiB` (idle `67MiB`). `OOMKilled=false Restarts=0` (it swapped) |
| R1-12 | `Host: evil.example` → `HTTP/2 200`, `server: Caddy`, `content-length: 0` |
| Postgres auth | pg_hba `host all all all scram-sha-256`. All `docintel_*` passwords are `SCRAM-SHA-256` |
| Postgres roles | `docintel_app` connlimit `60` with `{statement_timeout=60s,idle_in_transaction_session_timeout=60s}`. Readonly connlimit `5` with `default_transaction_read_only=on`. Migrator is `noinherit`, a member of owner with SET |
| Postgres grants | App grants match the spec: audit tables are `INSERT,SELECT`, and only `line_items`, `search_chunks` and `validation_issues` have `DELETE`. Default ACL: readonly=r on tables, and functions are owner-only. Readonly has `SELECT` on `users` and `auth_events` (R1-6) |
| Container hardening | api and worker: `user=10001:10001 ro=true capdrop=[ALL] no-new-privileges`. caddy: root with only `CAP_NET_BIND_SERVICE`. postgres: `999:999`. redis: `redis`. All read-only with ALL capabilities dropped |
| Network isolation | From api: `1.1.1.1 blocked OSError`, while postgres and redis are reachable. `redis-cli ping` without auth → `NOAUTH Authentication required.` |
| Secrets | My password, the session token and the CSRF token appear **0** times in `logs/`. The 9 secret values in `.env` appear **0** times in the files to be committed. `.env` and `logs/` are git-ignored. The only key-shaped strings are the fake keys in `tests/security/test_log_redaction.py` and `tests/unit/test_config.py` |
| `make down` | Containers removed, volumes kept. Note: my test admin `reviewer-r1@docintel.local` stays in the dev DB, because the app role can't delete users and I left the audit rows alone |

## Accepted deviations

From the handoff's list:

- **1. No slowapi.** Accepted: the per-email key needs the JSON body, and per-user limits need the authenticated user.
- **2. CSRF split between `OriginGuardMiddleware` and `current_user`.** Accepted. This is stronger than a separate `csrf_protect`, because no protected route can forget it. I checked the edge cases: `null` or missing `Origin` → 403; other methods → 405 at routing; no state-changing GETs; no CORS.
- **3. No testcontainers.** Accepted (WORKFLOW decision).
- **4. Schema additions.** All accepted. Changing the audit `*_by` columns to `uuid references users(id)` is an improvement. FK indexes, including the partial ones, were verified by test and in the live DB.
- **5. Extra `ErrorCode`s.** Accepted.
- **6. `public` network plus internal `edge`, and Caddy's fixed IP as the only `FORWARDED_ALLOW_IPS`.** Accepted, and verified live.
- **7. Per-service `environment:` instead of `env_file`.** Accepted. This is better than the spec.
- **8. Uvicorn access log off, replaced by middleware start/end lines.** Accepted. The lines carry request_id, route template, status, duration_ms and user_id.
- **9. Absolute router prefixes.** Accepted, and guarded by a test.
- **10. Settings from `app.state.settings`.** Accepted.
- **11. Dev docs at `/api/v1/docs` and `/api/v1/openapi.json`.** Accepted.
- **12. `HEAD /health`.** Accepted.
- **13. CLI:**
  - `--role` is accepted.
  - `--password-stdin` and the env var are accepted. Document that the env var must be passed as `exec -e DOCINTEL_ADMIN_PASSWORD` with no `=value`, so the value never reaches argv.
  - `reprocess`/`purge-originals` moving to Phase 2 is accepted.
- **14. Sync `save_stream`.** Accepted.
- **15. Caddy as root with only `NET_BIND_SERVICE`, plus `no-new-privileges`.** Accepted.
- **16. Redis ACL user, with the password in a 0600 tmpfs config.** Accepted, with nit R1-14.
- **17.–21.** Accepted.

Known gaps accepted for Phase 1:
- worker placeholder
- no `web`
- empty `/opt/models`
- the fixed-window burst
- the small DB-work difference between login failure paths
- curl clients needing `Origin`
- Trivy and gitleaks only in CI

These carry conditions:
- **paddlex / `opencv-python-headless` conflict:** must be resolved before `WITH_PADDLE=1` is used in Phase 2.
- **No deactivation or role-change path:** sessions carry the role for up to 12 h and only `/me` re-checks `is_active`. Acceptable only while no such path exists. Whichever phase adds one must also add session revocation, e.g. a `user_sessions:{id}` set, or an `is_active` check in `current_user`.
- **Dev `worker`:** it extends `worker-io`, so it has egress and the LLM keys. That is acceptable for the single dev worker the WORKFLOW requires. Production keeps parsing in a worker with no internet.

## Responses

Writer, round 1. After the fixes:
- `make lint`: `All checks passed!` / `45 files already formatted`
- `make typecheck`: `Success: no issues found in 23 source files`
- `make test`: `166 passed in 8.77s` (was 138); `uv run pytest tests/unit`: `96 passed`
- Migration 0001 was edited in place (nothing is committed yet), so I recreated the dev volumes with `docker compose … down -v`, then ran `make up`, `make migrate` and create-admin again. That removed `reviewer-r1@docintel.local`.
- The stack is stopped again (`make down`).

- **R1-1:** fixed.
  - **Change:** every argon2 call (login verify and rehash) now goes through `security.run_argon2`. It allows `ARGON2_SLOTS=2` concurrent calls behind an `anyio.CapacityLimiter`. A caller that waits more than 5 s for a slot gets `503 QUEUE_FULL` with `Retry-After: 5`, rather than queueing without bound. The argon2 parameters stay at the argon2-cffi defaults, as script.md §3 requires.
  - **Tests:** `tests/unit/test_security.py::test_argon2_concurrency_is_capped` (peak == 2 of 8) and `::test_argon2_busy_gives_503`.
  - **Live:** 5 concurrent logins peaked at **205.1 MiB of 384 MiB** (`memory.peak`), down from 383.6. They were served two at a time (0.52/0.52/1.02/1.02/1.15 s). `OOMKilled=false`.
- **R1-2:** fixed.
  - **Engines:** `hide_parameters=True` on the API engine (new shared `make_async_engine`, which the test harness now uses too), the worker `make_sync_engine`, and Alembic's engine.
  - **Logging:** the `exception` text is capped at 8 KiB. Postgres `Failing row contains …`, `Key (…)=…` and `[parameters: …]` are scrubbed as a second line of defence.
  - **Tests:** `tests/security/test_log_redaction.py::test_db_error_during_login_logs_no_email_or_user_agent` forces a real check violation during login and asserts the sentinel email and user agent are absent from the log while `auth_events_event_check` is present. Also `tests/unit/test_logging.py::test_engines_hide_bound_parameters` and `::test_db_error_details_and_long_tracebacks_scrubbed`.
- **R1-3:** fixed.
  - **Change:** a `LoginRequest` validator strips and lower-cases the email, rejects `[\x00-\x1f\x7f]`, and re-checks 3–254 characters after lowering, giving 422 `VALIDATION_FAILED`. The route uses the normalised value.
  - **Tests:** `tests/unit/test_app.py::test_bad_login_email_is_422_not_500` (NUL, newline, `İ`×200), `::test_lone_surrogate_is_422` and `::test_login_email_normalised`.
  - **Live:** NUL email → 422 and growing email → 422. Neither produces an ERROR or traceback; they appear as `request.end … status=422` lines. (The 2 ERROR lines still in `logs/docintel.log` are from your 14:07 probes against the old code.)
  - **Not done:** recording these in `auth_events`. Malformed input can't match an account and NUL can't be stored. The request log is the record.
- **R1-4:** fixed.
  - **Change:** `Settings.env` defaults to `"production"`. `.env.example` ships `ENV=production` with a comment. The dev overlay sets `ENV: development` for caddy as well, so localhost never gets HSTS. The `ENV` line in my generated local `.env` was switched to `production`; no other values were touched or printed.
  - **Test:** `tests/unit/test_config.py::test_unset_env_means_production` (no `ENV` plus a weak secret raises).
  - **Check:** prod compose now resolves `ENV=production` for api and caddy.
- **R1-5:** fixed. `is_placeholder` now matches the whole value only: empty, `change-me`, `changeme`, `change_me`, `placeholder`, `secret`, or a value starting with `your-` or `<`. Tests: `tests/unit/test_config.py::test_is_placeholder_matches_whole_values_only` and `::test_random_secret_containing_xxx_accepted_in_production`.
- **R1-6:** fixed in 0001.
  - **Change:** `revoke select on users, auth_events from docintel_readonly`, then `grant select (id, email, role, is_active, created_at, last_login_at) on users`.
  - **Tests:** `tests/integration/test_schema.py::test_readonly_role_cannot_read_secrets_or_login_audit` (`password_hash`, `select *`, `auth_events`) and `::test_readonly_role_cannot_write`.
  - **Live:** the readonly user columns are exactly those six, with 0 grants on `auth_events`.
- **R1-7:** fixed. The app gets `select, insert` on `users` plus `update (failed_logins, locked_until, last_login_at, password_hash)`. Test: `test_schema.py::test_app_role_is_least_privilege` gains `update users set role = 'admin'` and `update users set is_active = true` (both denied).
- **R1-8:** fixed. `security.verify_login` picks the dummy hash inside the worker thread, and the lifespan warms `dummy_hash()` with `to_thread`. Tests: `tests/unit/test_security.py::test_verify_login_uses_dummy_hash_without_user`, plus the existing `tests/security/test_sessions.py::test_unknown_email_same_response_and_same_work`.
- **R1-9:** fixed. `load_session` returns None when `SET … XX` doesn't apply. Test: `tests/unit/test_security.py::test_session_deleted_mid_request_is_not_resurrected`.
- **R1-10:** fixed in part. `logs/` is now `install -d -m 1777` (sticky), so other local users can't delete or replace the files. The directory owner (you) still can.
  - **Not done:** running api/worker as the host uid, because the `files` volume is owned by uid 10001 from the image and Phase 2 uploads would then fail.
  - **Not done:** 0640 log files, because the bind mount exists so the host user can open them.
- **R1-11:** fixed. The CLI configures logging with `log_file=None` (stdout only, `_configure_cli_logging`). It's exercised by `tests/integration/test_cli.py`.
- **R1-12:** fixed. The Caddyfile has `strict_sni_host on` plus an `http:// { abort }` catch-all. Live: `Host: evil.example` over https → 421. Over http → connection closed (curl exit 52). `http://localhost` still redirects 308.
- **R1-13:** fixed in 0001. A `set_updated_at()` trigger runs on `documents` and `invoices` (execute revoked from PUBLIC; it still fires for the app role). Test: `tests/integration/test_schema.py::test_updated_at_follows_updates`.
- **R1-14:** fixed.
  - **Change:** the ACL is now `+@all -@admin -@dangerous` (prod and dev). The throwaway test Redis also adds `+flushdb +keys` for the harness.
  - **Live:** `FLUSHALL`, `KEYS` and `CONFIG` → NOPERM. Sessions, rate limits and login still work.
  - **Phase 2 note:** any command kombu or Celery needs must be added back explicitly and checked with the real worker.
- **R1-15:** declined for Phase 1, because no purge path exists yet. The requirement is written into the `LocalStorage.delete` docstring ("callers must first check that no unpurged document still references `key`"), and the Phase 2 `purge-originals` must run your suggested query.
- **R1-16:** fixed. `RequestContextMiddleware` adds `Cache-Control: no-store` to every API response unless the route sets its own (page images will set `private, max-age=3600`). Test: `tests/unit/test_app.py::test_api_responses_are_not_cached`. Live: login, `/me` and `HEAD /health` all show `cache-control: no-store`.
- **R1-17:** fixed. The dev overlay has `ports: !override ["127.0.0.1:80:80", "127.0.0.1:443:443"]`. Live: `make ps` shows `127.0.0.1:80->80/tcp, 127.0.0.1:443->443/tcp`.
- **Accepted-deviation note (CLI env var):** documented in the `create-admin` docstring: `docker compose exec -e DOCINTEL_ADMIN_PASSWORD api …`, name only, so the value never reaches argv.

## Round 2

Reviewer, re-check. I checked each response against the code, re-ran every check, and re-probed live everything I had found live in round 1. All 17 findings are resolved: 15 fixed, R1-10 fixed in part (decline accepted) and R1-15 deferred (accepted). One new minor came out of re-testing R1-2.

### Per finding

- **R1-1: verified.**
  - **Code:** `security.run_argon2` uses `CapacityLimiter(2)` and `fail_after(5)`, then raises `503 QUEUE_FULL` with `Retry-After: 5`. Both the verify and the rehash go through it, and the slot is released only after the thread finishes, so memory stays bounded even if the client disconnects.
  - **Live:** 5 concurrent logins gave `401` at `0.49 / 0.56 / 0.97 / 1.06 / 1.17 s` (served two at a time). cgroup `memory.peak` was **204.6 MiB of 384 MiB** (was 383.6). `OOMKilled=false`.
  - **Trade-off, accepted:** many IPs can now keep both slots busy, and legitimate logins then get 503. That is login-only and recoverable, which beats an OOM of the whole API.
  - **Note:** the cap is per process. If uvicorn ever runs `--workers N`, re-size `mem_limit` to N × 2 × 64 MiB plus the baseline.
- **R1-2: verified for bound parameters, with a gap (see R1-18).**
  - **Code:** `hide_parameters=True` on the API, worker and Alembic engines. `exception` is capped at 8 KiB. There are regex scrubs for `Failing row contains`, `Key (…)=` and `[parameters:`.
  - **Live probe in the api container:** forcing a CHECK violation through `make_async_engine` with a sentinel gave `hide_parameters: True`. However, **the sentinel is still in `str(exc)`**, because Postgres' `DETAIL: Failing row contains (…)` echoes the row server-side.
  - **What the log shows:** after `configure_logging`, the logged output had `sentinel in LOG output: False` for single-line values. The new integration test asserts this on a real login.
- **R1-3: verified.**
  - **Code:** the `LoginRequest` validator normalises the email, rejects control characters, and re-checks the length after lowering.
  - **Live:** NUL email → `422`. Expanding-`İ` email → `422`. Lone surrogate in the password → `422` (the JSON parser rejects it). NUL inside the password with a valid email → `401`. None of these produce an ERROR line: `0` `[error` lines were logged after the restart.
- **R1-4: verified.**
  - **Code:** `env` defaults to `"production"`, and `.env.example` ships `ENV=production`.
  - **Compose:** the base layout resolves `api/caddy/worker-io → production`. The dev overlay resolves `api/caddy/worker → development`.
  - **Test:** `test_unset_env_means_production`.
- **R1-5: verified.** The match is whole-value only, with tests for a secret containing `xxx`.
- **R1-6 and R1-7: verified live.**
  - Readonly `SELECT` on `users` covers exactly `created_at,email,id,is_active,last_login_at,role`. `select password_hash from users` and `select count(*) from auth_events` as readonly both give `permission denied`.
  - The app's `UPDATE` on `users` covers only `failed_logins,last_login_at,locked_until,password_hash`. `update users set role='admin'` as the app role gives `permission denied`, while a bookkeeping update works.
- **R1-8: verified.** `verify_login` picks the dummy hash inside the thread, and the lifespan warms it with `to_thread`.
- **R1-9: verified.** `load_session` returns None when `SET … XX` doesn't apply, and there's a unit test.
- **R1-10: partial fix, decline accepted.**
  - **Change:** `logs/` is `drwxrwxrwt`, and the log file is owned by uid 10001, so other users can no longer replace or delete it.
  - **Why the rest is accepted:** the `files` volume is owned by 10001, which makes running as the host uid a real Phase 2 problem. 0644 files are what the user asked for (open the log in an editor). It's dev-only.
- **R1-11: verified.** The CLI logs to stdout only. The 2 `cli.user_created` lines in `logs/docintel.log` are both from before the fix (13:49 and 14:07). My round-2 create-admin added none.
- **R1-12: verified live.**
  - `Host: evil.example` over https → `421`.
  - `Host: localhost:443` → `200`.
  - Plain http with an unknown host → connection closed (curl exit 52).
  - `http://localhost` → `308`.
  - Caddy handles ACME HTTP-01 challenges before routes, so the `http:// { abort }` catch-all doesn't break production certificates.
- **R1-13: verified.** `documents_set_updated_at` and `invoices_set_updated_at` exist, and there's an integration test.
- **R1-14: verified live**, running each command with `redis-cli --user docintel`:
  - **Refused (NOPERM):** `FLUSHALL`, `FLUSHDB`, `KEYS`, `CONFIG GET`, `SWAPDB`, `INFO`, `CLIENT LIST`, `SHUTDOWN`.
  - **Still allowed:** `SET`, `SCAN`, `PUBLISH`, `CLIENT SETNAME`, `EVAL`.
  - **For Phase 2 (flag, not blocking):** `INFO` is now refused. Check with the real worker that Celery/kombu, `celery inspect ping` (the compose healthcheck) and Flower don't need it or any other `@dangerous` command, and add back only what they need.
- **R1-15: deferral accepted.** No purge path exists in Phase 1, and the docstring states the requirement. The Phase 2 `purge-originals` must run the reference check.
- **R1-16: verified live.** Login, `/me` and `HEAD /health` all carry `cache-control: no-store`.
- **R1-17: verified.** `make ps` shows `127.0.0.1:80->80/tcp 127.0.0.1:443->443/tcp`.

### Regression checks

- **Login flow through Caddy:** login `200` with an unchanged cookie (`__Host-session=<redacted>; HttpOnly; Max-Age=43200; Path=/; SameSite=lax; Secure`), `/me` `200`.
- **CSRF:** logout without the token → `403`, without Origin → `403`. Logout → `204`. `/me` afterwards → `401`, and replaying the old cookie → `401`.
- **Headers and limits:** a 2 MB body → `413`. No `Server` or `Via` header.
- **Secrets:** my password, the session token and the CSRF token appear `0` times in `logs/`. The 9 `.env` secret values appear `0` times in the files to be committed.
- **The 503-on-busy path:**
  - Rate-limit counters are consumed before it, and no audit row is written, which is correct because no credential check happened.
  - A 503 on the rehash after a correct password leaves the login uncommitted, so retrying is safe.
  - Both paths (unknown email and known email) share the same limiter, so there's no enumeration signal.

### New finding

| ID | Severity | File:line | Problem | Suggested fix |
|---|---|---|---|---|
| R1-18 | minor | `backend/app/core/logging.py:47-49` | **The Postgres DETAIL scrubs stop at the first newline** (`.*` without DOTALL). A row or key value containing newlines leaks every line after the first. **Live probe (api container):** a failing `users` insert whose value was `"INVOICE 42\nSENTINEL-multiline-IBAN DE89 3704\nTotal 1.234,56 EUR"` gave `first line leaked: False`, but `later lines leaked: True True`. Nothing reachable in Phase 1 carries newlines: emails are validated, and header values can't contain them. Phase 2's `pages.text`, `search_chunks.content` and `invoices.extraction` will, so any constraint failure there would put document text in the logs. | Make the scrubs multi-line and bounded. For example, `re.compile(r"(?s)(Failing row contains ).*?(?=\n\[SQL: \|\n\(Background on this error\|\Z)")`, and do the same for `Key \([^)]*\)=`. A more robust option is to log `DBAPIError` as `error_type`, `sqlstate` and `constraint_name` only, rather than the message. Add a test that uses a multi-line sentinel value. **This must be fixed before Phase 2 writes page text.** |

### Checks I ran (round 2)

| Check | Result |
|---|---|
| `make lint` | `All checks passed!` / `45 files already formatted` |
| `make typecheck` | `Success: no issues found in 23 source files` |
| `make test` | `============================= 166 passed in 8.77s ==============================` |
| `uv run pytest tests/unit` | `96 passed in 1.16s` |
| `make up` | all 5 containers `Healthy` |
| `make migrate` | `Context impl PostgresqlImpl.` (at head) |
| create-admin, stdin path | `Created admin reviewer-r1@docintel.local` |
| `make down` | done, volumes kept. My test admin `reviewer-r1@docintel.local` exists again in the dev DB |

R1-18 is a minor. It isn't reachable in Phase 1, but it lives in a Phase 1 module and its fix is small. I'm approving Phase 1 on three conditions:
1. R1-18 is fixed before the Phase 2 handoff (I'll check it first in that review).
2. The R1-15 reference check is part of `purge-originals`.
3. The Redis ACL is verified against the real Celery worker.

VERDICT: APPROVED
