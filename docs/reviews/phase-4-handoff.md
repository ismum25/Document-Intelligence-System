# Phase 4 handoff: remaining API and frontend

Writer → Reviewer. Scope: `routes/{invoices,search,jobs,stats}.py`, `services/corrections.py`,
§11 frontend, Playwright baseline.

## Files

**Backend, new:** `app/api/routes/{invoices,search,jobs,stats}.py`, `app/services/corrections.py`, `app/schemas/search.py`; tests `integration/test_review_api.py`, `security/test_mass_assignment.py`.
**Backend, changed:** `app/main.py` (routers, all behind `current_user`; jobs also `require_role("admin")`), `app/api/deps.py` (`sign_token`/`verify_token` for search cursors), `schemas/invoices.py` (`CorrectionIn`, `DecisionIn`, field-path allow-list), `tests/conftest.py` (jobs enqueue patched).

**Frontend (new):** `frontend/` — Next.js 16 App Router: `proxy.ts` (nonce CSP, sign-in redirect), `app/{login,(app)/inbox,(app)/documents,(app)/documents/[id],(app)/search,(app)/overview}`, `components/{upload,review,search,ui}`, `lib/{api/client.ts,api/schema.d.ts,session.tsx,sse.ts,format.ts,snippet.tsx,validate.ts,labels.ts,upload.ts,logger.ts}`, `styles/tokens.css`, `Dockerfile`, Vitest (`tests/unit`), Playwright (`tests/e2e`). Compose `web` service; Caddy depends on it. Makefile: `test-web`, `e2e`, `gen-api-types`; `create-admin` accepts `DOCINTEL_ADMIN_PASSWORD` for scripts.

## API behaviour

- `PATCH /invoices/{id}` `{version, changes:[{field_path, value}]}`: allow-listed paths only (422 otherwise, incl. `review_status`, `document_id`, unknown keys); typed values (plain decimals, ISO dates, ISO 4217, ≤ 500 chars, no control characters); 409 `VERSION_CONFLICT` on a stale version or while the document is reprocessing; a `corrections` row per change, revalidation, a `processing_events` row, `version + 1`, document status refreshed — one transaction under `FOR UPDATE`. Corrected fields become `high` confidence and leave the grounding findings.
- `POST /invoices/{id}/approve|reject` `{version}`: resolves open issues (kept for the audit), event row, document status refreshed.
- `GET /search`: hybrid/keyword/semantic, filters, signed cursors, `\u0002…\u0003` snippets; `hnsw.ef_search = 100` per request; control characters stripped; keyword fallback if the embedder can't load.
- `POST /jobs/reprocess-failed` (admin): filters, returns queued/skipped. `GET /stats`.

## Frontend

Design from plan.md §7.3 (palette, Public Sans self-hosted, tabular numerals, rules not cards). The reconciliation tape is the signature element: an adding-machine strip with torn edges, amounts first with `+`/`=` operators, ticks or the exact difference in red, all values server-computed. Review workspace: page PNG + SVG evidence overlay (selected field filled, others dashed), fields with quoted evidence and inline editing (Enter saves, Escape cancels), line items, issues, invoice tabs for multi-invoice files, optimistic corrections with rollback, 409 message with Reload, keys `j k e a n`. Inbox: native drop zone + file input, XHR upload with progress, Idempotency-Key per batch reused on retry, live progress from the batch SSE stream, plain-language failure reasons. Documents: URL filters, cursor "Show more", `content-visibility`. Money is only ever formatted from decimal strings.

## Check results

| Check | Result |
|---|---|
| `make test` | 459 passed (incl. review API, mass assignment) |
| Biome / `tsc --noEmit` / Vitest | clean / clean / `15 passed` |
| `next build` | all routes dynamic (per-request nonce) |
| Playwright through Caddy | `4 passed`: mixed upload → live progress → review → correct → approve → search with highlight; failed file retry; CSP nonce + headers, fresh nonce per response; signed-out redirect; logout invalidates the cookie server-side |
| Python Playwright recon (webapp-testing) | every screen at 1440, 1100 and 390 px: 0 console errors, 0 CSP violations, 0 5xx |

## Deviations (see docs/decisions.md)

npm not pnpm; `proxy.ts` (Next 16) not `middleware.ts`; no react-dropzone / react-hook-form / zod / Radix / virtualization library (native elements, the backend's regexes, `content-visibility`); data fetched client-side through same-origin `/api` (the web container has no secrets or backend network).

## Known gaps

- "Related invoice" on duplicate issues isn't a link yet (the API returns the invoice id, not its document).
- The Documents list shows documents, not invoice counts per document.
