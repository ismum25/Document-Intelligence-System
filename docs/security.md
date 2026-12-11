# Security

No design is free of vulnerabilities. This one has a control for every threat class below, and
`backend/tests/security/` plus the Playwright suite check those controls in the running code.

## Reporting a problem

Email the maintainer privately with the request ID from the error (every response carries
`X-Request-ID`; every problem+json body has `request_id`). Don't open a public issue with exploit
details or real invoice data.

## Threat model: threat, control, where

| Area | Threat | Controls | Where |
|---|---|---|---|
| Malicious uploads | Parser exploits, zip and decompression bombs, polyglots, oversized files | libmagic sniffing + allow-list (SVG, HTML, XML, executables, `.xlsm`, archives refused); size, page, pixel, frame, cell and zip caps checked before anything inflates; workbooks parsed in a child process under `RLIMIT_AS`; optional ClamAV; parsing only in non-root, read-only, capability-free workers with no internet; per-task time limits; process recycling; core dumps off | `pipeline/filetype.py`, `pdf.py`, `images.py`, `spreadsheets.py`, `sheet_reader.py`, `storage.py`, `docker-compose.yml`, `Caddyfile` |
| Upload DoS | Anonymous or slow bulk bodies, floods | Caddy refuses uploads without a session cookie; the API checks auth, CSRF, the rate limit, per-user quotas and queue depth before it reads a byte of the body; Caddy read timeouts; 503 + `Retry-After` when the queue is deep | `routes/documents.py`, `Caddyfile`, `core/ratelimit.py` |
| Authentication | Brute force, credential stuffing, user enumeration | argon2id; per-IP and per-email limits; lockout after 10 failures; a dummy hash for unknown emails (constant work); one generic error; `auth_events` audit | `core/security.py`, `core/ratelimit.py`, `routes/auth.py` |
| Sessions | Theft, fixation, replay after logout | 256-bit opaque tokens stored hashed in Redis; rotated at login; 30 min idle / 12 h absolute; `__Host-session` `Secure` `HttpOnly` `SameSite=Lax`; server-side logout (tested end to end) | `core/security.py`, `tests/e2e/security.spec.ts` |
| CSRF | Cross-site state changes | `X-CSRF-Token` (held in memory, never localStorage) + exact `Origin` check on every unsafe method; same-origin deployment, no CORS | `core/security.py`, `api/deps.py`, `frontend/lib/api/client.ts` |
| Authorization | Unauthenticated access, privilege escalation, mass assignment | Deny by default (a test enumerates every route); `require_role("admin")`; correction `field_path` allow-list; `extra="forbid"` on every request model; explicit response models | `api/deps.py`, `routes/*`, `schemas/*`, `tests/security/test_route_protection.py`, `test_mass_assignment.py` |
| XSS, clickjacking | Attacker text in documents shown to reviewers | React escaping only, `noDangerouslySetInnerHtml` enforced by Biome; search highlights are `\u0002…\u0003` markers turned into `<mark>`; nonce CSP with `strict-dynamic`; `frame-ancestors 'none'`; page PNGs instead of in-browser PDF; originals only as `attachment` + `nosniff` | `frontend/proxy.ts`, `lib/snippet.tsx`, `routes/documents.py` |
| SQL injection | Search and filter input | Bound parameters only; `websearch_to_tsquery` (never `to_tsquery` on raw input); constant filter fragments; HMAC-signed cursors; DML-only DB role with limited delete | `search/hybrid.py`, `api/deps.py`, `0001_initial.py`, `tests/security/test_injection.py` |
| Prompt injection | Document text steering the model | Text only inside `<document>` tags, breakout sequences stripped until none remain; prompts say the content is data; schema-only output, no tools; every value must quote evidence found on its page (grounding); arithmetic checked by code; human review | `pipeline/layout.py`, `ai/prompts.py`, `ai/grounding.py`, `validation/*`, `test_injection.py` |
| Other injection | Log, header and formula injection | JSON logs with CR/LF stripped and long strings cut; sanitized `Content-Disposition` (control, bidi and quote characters removed) | `core/logging.py`, `routes/documents.py` |
| Secrets | Leaked API keys or DB passwords | `.env` git-ignored; gitleaks in pre-commit and CI; `SecretStr`; only `worker-io` holds LLM keys; production refuses weak or placeholder secrets and the fake provider; the redaction processor drops secrets and document text from logs (tested) | `.env.example`, `core/config.py`, `core/logging.py`, `ci.yml`, `docker-compose.yml` |
| Data in transit and at rest | Sniffing, direct DB or Redis access | HTTPS via Caddy (HSTS in production); Postgres and Redis only on internal networks with `scram-sha-256` and a Redis ACL; files `0600`; retention purge of originals and page images; Postgres logs errors without row values | `Caddyfile`, `docker-compose.yml`, `01-roles.sql`, `storage.py`, `services/retention.py` |
| Third-party LLM exposure | Invoice data used for training or kept | Paid Gemini tier for real documents (the free tier may train on prompts); OpenRouter `data_collection: deny` routing and its own key with a credit limit; only the segment's text goes out, page images only on recheck; no content in logs or events | `ai/providers/*.py`, `.env.example` |
| Availability | Upload or search floods, one huge document starving others | Rate limits, per-user quotas, queue back-pressure, separate worker pools, SSE stream leases (5 per user), DB statement timeouts and pool limits | `core/ratelimit.py`, `routes/documents.py`, `routes/events.py`, `celery_app.py`, `db/session.py` |
| Cost exhaustion | Runaway LLM spend | Per-document call and token budget; daily cap from dated prices (Gemini's 2027 price change applies automatically); circuit breaker; provider-side credit limit and budget alert | `ai/budget.py`, `ai/circuit.py`, `ai/router.py` |
| Queue and worker compromise | Pickle RCE, exposed Flower, the Docker socket | JSON-only Celery; Redis unpublished and password-protected; Flower on 127.0.0.1 with basic auth, debug profile only; Docker socket never mounted | `celery_app.py`, `docker-compose.yml` |
| Repudiation | "I didn't change that" | Append-only `corrections`, `processing_events` and `auth_events` (enforced by grants); user and time on every correction, approval, rejection and reprocess; request IDs in every log line | `0001_initial.py`, `services/corrections.py`, `core/logging.py` |
| Supply chain | Vulnerable or malicious dependencies | `uv.lock` and `package-lock.json` frozen installs; images and actions pinned by digest or SHA; Dependabot; pip-audit, npm audit, Trivy; the embedding model checksum-verified at build | `ci.yml`, `dependabot.yml`, both Dockerfiles |
| Container escape | Exploit inside a worker | Non-root, read-only root filesystem, `cap_drop: ALL`, `no-new-privileges`, memory/CPU/PID limits, network zones | `docker-compose.yml` |

## Production hardening

- Set `ENV=production` (the default when unset): the app refuses placeholder or short secrets,
  plain-HTTP origins and the fake LLM provider, and hides `/docs` and `/openapi.json`.
- Put a real domain in `SITE_ADDRESS` and an ACME email in `CADDY_TLS`; HSTS switches on.
- Use a paid-tier Gemini project for real invoices; give OpenRouter its own key with a credit
  limit; set a Google Cloud budget alert.
- Run the `scan` profile (ClamAV) and set `CLAMAV_ADDRESS` if users upload from outside.
- Back up `pgdata` encrypted; keep `RETENTION_DAYS` as short as the business allows.
- Run `make audit` (pip-audit, npm audit, Trivy) before each release.

## Before submission

See script.md §14: `make audit` clean, `tests/security` green with zero unprotected routes,
`/security-review` and `/code-review` over the final diff, headers checked in devtools, only
Caddy publishing ports, `.env` absent from git, no real invoices committed.
