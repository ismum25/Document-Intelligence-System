# DocIntel

AI document intelligence for invoices. Upload PDFs, scans, phone photos and Excel/CSV ledgers;
DocIntel reads every page (text layer or OCR), splits batches into single invoices, extracts the
fields with an LLM that must quote where each value is printed, checks the arithmetic, duplicates
and ledger reconciliation with deterministic rules, and sends anything doubtful to a reviewer who
sees the source page next to the fields. Everything is searchable by keyword and meaning, through
a REST API and a web interface.

[![Walkthrough: a real receipt photo reviewed with its evidence and the reconciliation tape](docs/walkthrough/poster.png)](docs/walkthrough/walkthrough.mp4)

**▶ [Watch the walkthrough](docs/walkthrough/walkthrough.mp4)**: the working application on a live
stack with a real Gemini model, captioned by task of the brief (what each part shows is
[listed below](#walkthrough)).

## What DocIntel does, and the evidence

| Brief | What DocIntel does | Evidence |
|---|---|---|
| 1. Document processing | PDF, JPG, PNG, TIFF, XLSX, XLS and CSV in one upload (up to 500 MB each, 50 per batch). Text layer for digital PDFs, Tesseract OCR for scans and photos, calamine for XLSX/XLS (every sheet; cached values, formulas never run) and encoding detection for CSV. Multi-invoice PDFs are split into invoices. Damaged, encrypted, empty and disguised files fail with a plain reason without stopping the batch. | 120 tests ([below](#automated-tests)); 61 of 61 valid files processed and 5 of 5 broken files failed correctly in the [pipeline run](eval/pipeline/report.md) |
| 2. AI extraction | Gemini with JSON-schema output for invoice number, date, supplier, customer, subtotal, tax, total, currency and line items. Every value must quote text that is found on its page, or it is flagged; values that aren't printed stay empty. Scanned pages go to the model with their images. Versioned prompts; the prompt hash is stored on every invoice. | 77 tests; 96.2% field accuracy on real receipt photos, 100% on held-out invoices, 0% hallucination on held-out ([report](eval/report.md)) |
| 3. Data validation | Missing fields, unusable amounts and dates, line maths, lines vs subtotal, subtotal + tax vs total, unusual tax rates. **PDF↔PDF**: same file, same invoice (supplier + number), near-duplicates, copies that disagree. **PDF↔Excel**: each invoice matched to its ledger row (total, date, currency). Anything doubtful is flagged for manual review. | 21 rule tests plus the extraction and API tests that run the rules |
| 4. Backend API | REST API ([below](#api)) for uploads, processing status, live progress (SSE), results, search, corrections, approval and failed-job reprocessing. OCR and AI run in Celery background workers (CPU, I/O and default queues on Redis). | 65 API tests |
| 5. Database and search | PostgreSQL 18 with pgvector: documents, page text, invoices, line items, validation issues, corrections and processing history ([schema](docs/schema.md)). Hybrid search in one query: keyword (`tsvector`) and semantic (HNSW over local `bge-small` embeddings) fused with RRF, plus filters. | Schema and search tests |
| 6. Frontend | Next.js 16: multi-file upload, live progress with page preview, review with evidence boxes and the reconciliation tape, validation issues, inline correction with audit, approve or reject, search, overview. | 20 Vitest and 6 Playwright end-to-end tests |
| 7. Testing and evaluation | 495 automated tests, all passing; evaluation on a labelled dataset with accuracy, processing time, success and failure rates. | [Numbers below](#testing-and-evaluation) |
| Reliability | Retries with backoff, a circuit breaker per provider, Gemini → optional second Gemini model → OpenRouter, per-document and daily spend caps, idempotent uploads, reprocessing as numbered runs. | Router tests, [architecture](docs/architecture.md) |
| Security | Admin-created accounts only, argon2id, server-side sessions in a `__Host-` cookie, CSRF token and Origin checks, nonce CSP, file sniffing and decompression-bomb limits, prompt-injection containment, no document text in logs. | 9 security suites, [threat model](docs/security.md) |

## Testing and evaluation

### Automated tests

**495 tests, all passing**: 469 backend (90% line coverage), 20 frontend, 6 end-to-end. JUnit XML
and coverage are in [`docs/test-results/`](docs/test-results/).

| Area (as the brief lists them) | Tests | Where |
|---|---|---|
| Document processing: file types, PDF pages, splitting, pipeline stages, storage | 102 | `test_pipeline`, `test_filetype`, `test_pdf_images`, `test_segment`, `test_tasks`, `test_storage`, … |
| OCR and image preparation | 9 | `test_ocr`, `test_preprocess_layout` (plus the scanned and photo cases in the pipeline tests) |
| Spreadsheet parsing: XLSX, XLS, CSV encodings, sheets, ledgers | 9 | `test_spreadsheets` |
| AI extraction: providers, fallback, grounding, normalisation, prompt injection, golden set | 77 | `test_extraction`, `test_router`, `test_grounding`, `test_normalize`, `test_injection`, `test_golden_mini` |
| Validation: rules, duplicates, ledger reconciliation | 21 | `test_rules` |
| API endpoints: uploads, status, events, results, review, search, auth | 65 | `test_documents_api`, `test_review_api`, `test_events`, `test_auth_flow`, `test_app` |
| Failure scenarios and security: hostile and oversized uploads, limits, CSRF, sessions, access control, log redaction | 104 | `tests/security/*`, `test_resource_limits`, `test_security` |
| Database schema, configuration, CLI, logging | 82 | `test_schema`, `test_config`, `test_cli`, `test_logging` |
| Frontend components | 20 | Vitest |
| End to end in a browser, through the real stack | 6 | Playwright |

Across all areas, 151 backend test names describe a failure case: corrupt, encrypted or empty
files, timeouts, retries, provider outages, limits and invalid input.

### Evaluation on a labelled dataset

| The brief asks for | Result |
|---|---|
| **Extraction accuracy** | **96.2%** of fields right on 10 real receipt photos (`gemini-3.6-flash`): invoice number, date, supplier, subtotal, tax and total 100%. **100%** on 10 held-out synthetic invoices (`gemini-3.1-flash-lite`). Line items F1 91.3% and 91.7%. Hallucination 0% on the held-out set. |
| **Processing time** | Worker seconds per page (median) with the LLM: digital 6.7 s, scanned 13.7 s, photo 42.8 s. Without the LLM: digital 0.3 s, scanned 6.2 s, photo 1.0 s; 34.5 pages per minute on one development worker. |
| **Document success rate** | **100%**: 20 of 20 documents in the model run; 61 of 61 valid files in the 66-file pipeline run. |
| **Failure rate** | **0%** of valid files. The 5 deliberately broken files all failed with the right reason (corrupt ×2, empty, encrypted, unsupported type): 5 of 5. |
| Invoice splitting | Page ranges right for 96.3% of invoices in the tuning split (which holds the multi-invoice PDFs) and 100% of the held-out split |

Two reports, both generated by `make eval`:

- [`eval/report.md`](eval/report.md): model accuracy. Ten real receipt photos (Portuguese receipts
  from Cruz and Castelli's public dataset, Zenodo 7213544, CC BY 4.0, labels checked against the
  photos; see [`ATTRIBUTION.md`](eval/dataset/real-public/ATTRIBUTION.md)) and the ten synthetic
  invoices held out from prompt tuning. The real receipts shaped prompt v2, so that score is a
  tuning score; the held-out one is unbiased.
- [`eval/pipeline/report.md`](eval/pipeline/report.md): the whole labelled set of 66 files (8
  layouts in 5 languages; digital, scanned and photographed invoices; multi-invoice PDFs; XLSX,
  XLS and CSV ledgers with planted mismatches; duplicates; broken files) through the pipeline
  with the offline extractor. It measures file handling, OCR, splitting, failure handling and
  speed; its extraction scores are the regex stand-in's, not a model's.

Limits: the model run covers 20 invoices, because a free-tier Gemini key allows 20 requests per
model per day. Accuracy on the ledger and duplicate cross-checks and the 10-page real PDF needs
the full set on a paid key (`make eval`, about $1). A ~1,000-page file has not been measured with
a model yet; it needs `LLM_MAX_TOKENS_PER_DOCUMENT` raised from 400,000 (about 70 invoices).

## Run it

Requirements: Docker with Compose v2, `make`, `git` and Python 3. About 4 GB of memory for
Docker.

```bash
git clone https://github.com/ismum25/Document-Intelligence-System.git docintel && cd docintel
make up            # creates .env with random secrets on first run, builds, starts, waits until healthy
make migrate       # database schema (as the migrator role)
make create-admin  # prompts for an email and a password; there are no default accounts
```

Open **https://localhost** (Caddy's local certificate; accept the browser warning once) and sign
in.

LLM keys: put `GEMINI_API_KEY` (and optionally `OPENROUTER_API_KEY`) in `.env`, then `make up`
again. With a free-tier Gemini key, set `LLM_RPM={"gemini": 5}` to pace calls and
`GEMINI_FALLBACK_MODEL` to a second Flash model, which has its own quota. Without keys, run the
offline extractor (development only; production refuses it): `LLM_PROVIDERS='["fake"]' make up`.

`make help` lists every command; `make logs` follows all services (also written to `./logs/`).

### Windows 10/11

1. In PowerShell as administrator: `wsl --install -d Ubuntu`, then restart and create the Ubuntu
   user when asked.
2. Install [Docker Desktop](https://www.docker.com/products/docker-desktop/). In *Settings →
   General* keep "Use the WSL 2 based engine" on; in *Resources → WSL integration* turn Ubuntu on.
3. In the Ubuntu terminal: `sudo apt update && sudo apt install -y make git python3`.
4. Clone inside the Linux home folder (`cd ~`), not under `/mnt/c`, then run the commands above.
5. Open **https://localhost** in Edge or Chrome.

### macOS

1. Install [Docker Desktop for Mac](https://www.docker.com/products/docker-desktop/) and give it
   at least 4 GB of memory (*Settings → Resources*).
2. Install the command-line tools (`git`, `make`, Python 3): `xcode-select --install`.
3. In Terminal, run the commands above and open **https://localhost**.

The images are built for Intel and Apple Silicon alike.

## Using it

- **Inbox:** drop files (PDF, JPG, PNG, TIFF, XLSX, XLS, CSV; up to 500 MB each, 50 per batch).
  Each file shows live progress ("Reading pages 3 of 10", "Extracting fields") and ends in
  *Done*, *Needs review* or *Failed* with the reason and a *Retry* button.
- **Review:** the page image on the left with evidence boxes, the extracted fields with the text
  they were read from, and the reconciliation tape: line items add up to the subtotal, plus tax,
  equals the total, each line ticked or showing the exact difference. Click a field or a tape
  line to see it on the page; edit inline; approve or reject. Keys: `j`/`k` move between fields,
  `e` edits, `a` approves, `n` opens the next document to review.
- **Search:** one box, three match modes (best match, exact words, similar meaning) and filters
  for supplier, dates, amounts, currency and review status.
- **Overview:** documents by status, throughput, the review backlog and why files failed.

## API

REST under `https://localhost/api/v1`, JSON in and out, errors as `application/problem+json`.
Interactive docs are at **https://localhost/api/v1/docs** in development (turned off when
`ENV=production`), with the schema at `/api/v1/openapi.json`; the frontend's typed client is
generated from it ([`frontend/lib/api/schema.d.ts`](frontend/lib/api/schema.d.ts)).

Authentication is a server-side session: `POST /auth/login` sets the `__Host-session` cookie and
returns a `csrf_token`. Requests that change something also send `X-CSRF-Token: <token>` and
`Origin: https://localhost`.

| Method and path | Does |
|---|---|
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/me` | Sign in (returns the CSRF token), sign out (ends the session on the server), current user |
| `POST /documents` | Upload files (multipart field `files`, repeatable); `202` with `batch_id` and one document per file. An optional `Idempotency-Key` header makes a retried upload safe |
| `GET /documents` | List documents; filters `status`, `detected_type`, `batch_id`; cursor pagination |
| `GET /documents/{id}` | Status and stage of one document (`queued`, `processing`, `completed`, `needs_review`, `failed` with `error_code`) |
| `GET /batches/{id}/events`, `GET /documents/{id}/events` | Live progress as Server-Sent Events |
| `GET /documents/{id}/results` | Pages (source, size, OCR confidence) and invoices: fields with evidence, line items, issues and the arithmetic tape |
| `GET /documents/{id}/history` | Processing history: every job, stage, attempt and outcome |
| `GET /documents/{id}/pages/{n}/image`, `GET /documents/{id}/file` | Page image, original file |
| `PATCH /invoices/{id}` | Correct fields: `{"version": n, "changes": [{"field_path": "total", "value": "119.00"}]}`; audited and revalidated, `409` on a stale version |
| `POST /invoices/{id}/approve`, `POST /invoices/{id}/reject` | Review decision: `{"version": n}` |
| `POST /documents/{id}/reprocess` | Run a document again (failed-job reprocessing). Reviewed results need an admin and `?force=true` |
| `POST /jobs/reprocess-failed` | Re-queue every failed document (admin) |
| `GET /search` | `q`, `mode` (`hybrid`, `keyword`, `semantic`), `supplier`, `date_from`, `date_to`, `amount_min`, `amount_max`, `currency`, `review_status`, `cursor` |
| `GET /stats` | Counts by status, throughput, review backlog, failure reasons |
| `GET /health`, `GET /ready` | Liveness, and readiness of Postgres and Redis |

A session with `curl` (`-k` accepts the local certificate; `jq` reads the token):

```bash
BASE=https://localhost
CSRF=$(curl -sk -c jar -H "Origin: $BASE" -H 'Content-Type: application/json' \
  -d '{"email":"you@example.com","password":"..."}' $BASE/api/v1/auth/login | jq -r .csrf_token)

curl -sk -b jar -H "Origin: $BASE" -H "X-CSRF-Token: $CSRF" -H 'Idempotency-Key: upload-0001' \
  -F files=@invoice.pdf -F files=@ledger.xlsx $BASE/api/v1/documents     # -> batch_id, documents[].id

curl -skN -b jar $BASE/api/v1/batches/<batch_id>/events                  # live progress
curl -sk -b jar $BASE/api/v1/documents/<document_id>/results             # fields, evidence, issues
curl -sk -b jar "$BASE/api/v1/search?q=INV-2026-001&mode=keyword"

curl -sk -b jar -X PATCH -H "Origin: $BASE" -H "X-CSRF-Token: $CSRF" -H 'Content-Type: application/json' \
  -d '{"version":1,"changes":[{"field_path":"customer_name","value":"Globex Corporation (EU)"}]}' \
  $BASE/api/v1/invoices/<invoice_id>
curl -sk -b jar -X POST -H "Origin: $BASE" -H "X-CSRF-Token: $CSRF" $BASE/api/v1/documents/<document_id>/reprocess
```

## Commands for tests and evaluation

| Command | Runs |
|---|---|
| `make test` | Backend unit, integration and security suites against throwaway Postgres and Redis |
| `make test-report` | Backend and frontend suites with JUnit XML and coverage into [`docs/test-results/`](docs/test-results/) |
| `make test-web` | Frontend: Biome, `tsc`, Vitest |
| `make e2e` | Playwright through Caddy against the running stack (needs `E2E_EMAIL` / `E2E_PASSWORD` of a user from `make create-admin`) |
| `make test-live` | Real Gemini and OpenRouter calls (needs keys) |
| `make lint`, `make typecheck`, `make audit` | ruff (incl. security rules), mypy `--strict`, pip-audit / Trivy |
| `make dataset` | Generate the labelled synthetic set (seeded, reproducible) |
| `make eval` | The labelled set through the real API → `eval/report.md` (`SPLIT=real` for the real receipts, `SPLIT=heldout` for the held-out layouts, `PROVIDER=openrouter` for the fallback alone, `FORCE_OUTAGE=1` to test failover) |

## Data handling

- **What goes to an LLM:** the text of one invoice at a time (and up to four page images when
  the pages were scanned or on a recheck), to Gemini, or to OpenRouter if Gemini fails. Use a
  paid-tier Gemini project for real invoices (the free tier may use prompts for training);
  OpenRouter requests exclude providers that collect data.
- **What is logged:** IDs, counts, stages, codes and timings. Never document text, prompts, LLM
  answers, passwords, cookies or keys (a redaction processor enforces it; a test proves it).
- **Retention:** originals and page images are deleted after `RETENTION_DAYS` (90 by default,
  nightly); extracted results and the audit trail are kept.
- **Access:** every route requires a session; corrections, approvals and reprocessing are
  recorded with the user and time in append-only tables.

## Documentation

| | |
|---|---|
| [Architecture](docs/architecture.md) | System diagram, network zones, pipeline, LLM fallback, sequence diagrams |
| [Database schema](docs/schema.md) | ER diagram, roles and grants, full DDL |
| [Decisions](docs/decisions.md) | Why each design choice, including deviations |
| [Security](docs/security.md) | Threat model with the control and file for each threat |
| [AI usage](docs/ai-usage.md) | What the product sends to LLMs, and how AI was used to build it |
| [Prompts](docs/prompts/README.md) | The runtime prompts, versions and hashes |
| [Evaluation](eval/report.md) and [pipeline run](eval/pipeline/report.md) | Measured metrics |
| [Test results](docs/test-results/) | JUnit XML, coverage, summaries |

### Walkthrough

[`docs/walkthrough/walkthrough.mp4`](docs/walkthrough/walkthrough.mp4), captioned by task:

| Brief | Shown |
|---|---|
| 1. Document processing | One upload of digital, scanned and multi-invoice PDFs, JPG/PNG/TIFF photos and a real receipt; a damaged PDF failing with its reason; Excel, CSV and XLS ledgers and a two-sheet workbook |
| 2. AI extraction | Fields with the quoted evidence highlighted on the photo; the result as structured JSON from the API |
| 3. Data validation | Arithmetic tape, a total that doesn't add up, PDF↔PDF duplicates (exact and re-issued), PDF↔Excel ledger mismatch |
| 4. Backend API | Live progress over SSE while workers run; Retry calling the reprocess endpoint |
| 5. Search | Similar-meaning search and exact words with filters |
| 6. Frontend | Upload, progress, review, inline correction with audit, approval |
| 7. Testing and evaluation | Test totals and the evaluation report |

`make walkthrough` re-records it on an empty demo stack (setup in
[`record.sh`](frontend/tests/walkthrough/record.sh)).

## Layout

```
backend/   FastAPI app, pipeline, AI, validation, search, Celery workers, tests
frontend/  Next.js app (App Router), Vitest and Playwright tests, walkthrough recorder
eval/      dataset generator, eval runner, metrics, reports, public real receipts
infra/     Caddyfile, Postgres role setup
docs/      architecture, schema, decisions, security, AI usage, test results, walkthrough
```
