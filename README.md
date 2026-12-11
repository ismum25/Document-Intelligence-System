# DocIntel

AI document intelligence for invoices. Upload PDFs, scans, photos and Excel/CSV ledgers; DocIntel
reads every page, extracts the invoice fields with an LLM that must quote where each value is
printed, checks the sums, duplicates and ledgers with fixed rules, and sends anything doubtful to
a reviewer. Everything is searchable through a REST API and a web interface.

[![DocIntel walkthrough (3x speed). Click for the full video with captions.](docs/walkthrough/preview.gif)](docs/walkthrough/walkthrough.mp4)

**▶ [Full walkthrough with captions](docs/walkthrough/walkthrough.mp4)** (2 min): every task of the
brief on a fresh stack, with a real vision LLM (`meta/muse-ember-1.1` through OpenRouter).

## What it does

| Brief | DocIntel | Evidence |
|---|---|---|
| 1. Document processing | PDF, JPG, PNG, TIFF, XLSX, XLS, CSV in one upload. Text layer for digital PDFs, Tesseract OCR for scans and photos, every spreadsheet sheet. Multi-invoice PDFs are split. Damaged, encrypted and empty files fail with a reason; the batch carries on. | 120 tests; 61 of 61 valid files processed, 5 of 5 broken files failed correctly |
| 2. AI extraction | Invoice number, date, supplier, customer, subtotal, tax, total, currency and line items as JSON. Every value must quote text found on its page; values that aren't printed stay empty. | 77 tests; 96.2% field accuracy on real receipt photos, 100% on held-out invoices |
| 3. Validation | Missing fields, bad amounts and dates, line maths, subtotal + tax vs total. **PDF↔PDF**: duplicate files, duplicate and near-duplicate invoices. **PDF↔Excel**: each invoice checked against its ledger row. Doubtful records go to review. | 21 rule tests |
| 4. Backend API | REST API for upload, status, live progress, results, search, corrections and reprocessing; OCR and AI run in background workers (Celery, Redis). | 65 API tests |
| 5. Database and search | PostgreSQL with pgvector: documents, page text, invoices, issues, corrections, processing history. Keyword plus semantic search with filters. | [Schema](docs/schema.md) |
| 6. Frontend | Next.js: upload, live progress, review with evidence on the page, inline correction, approve or reject, search, overview. | 23 component and 6 browser tests |
| 7. Testing and evaluation | 498 automated tests and a labelled evaluation (below). | [Test results](docs/test-results/), [report](eval/report.md) |
| Security | Admin-created accounts, server-side sessions, CSRF and Origin checks, strict CSP, upload limits, prompt-injection containment, no document text in logs. | 9 security test suites, [threat model](docs/security.md) |

## Results

**Automated tests: 498 passing** (469 backend with 90% coverage, 23 frontend, 6 end-to-end).

| Area | Tests |
|---|---|
| Document processing | 102 |
| OCR and image preparation | 9 |
| Spreadsheet parsing | 9 |
| AI extraction | 77 |
| Validation | 21 |
| API endpoints | 65 |
| Failure scenarios and security | 104 |
| Database, configuration, CLI, logging | 82 |
| Frontend components | 23 |
| End to end in a browser | 6 |

**Evaluation on a labelled dataset:**

| Measure | Result |
|---|---|
| Extraction accuracy | 96.2% on 10 real receipt photos (`gemini-3.6-flash`); 100% on 10 held-out invoices (`gemini-3.1-flash-lite`); line items F1 91% |
| Processing time per page (median) | With the LLM: digital 6.7 s, scanned 13.7 s, photo 42.8 s. Without: 0.3 s, 6.2 s, 1.0 s |
| Document success rate | 100% (20 of 20 in the model run; 61 of 61 valid files in the 66-file run) |
| Failure rate | 0% of valid files; all 5 deliberately broken files failed with the right reason |

Details: [model report](eval/report.md) and [66-file pipeline report](eval/pipeline/report.md).
The model run covers 20 invoices because a free Gemini key allows 20 requests per model per day.

## Set it up, step by step

### Step 1: Install the requirements

**Linux:** Docker Engine with Compose v2, `make`, `git`, Python 3.

**macOS** (13 or later, 8 GB RAM):
1. Install [Docker Desktop for Mac](https://www.docker.com/products/docker-desktop/) (*Apple chip*
   or *Intel chip*), open it, and set *Settings → Resources → Memory* to at least 4 GB.
2. In Terminal run `xcode-select --install` (installs `git`, `make` and Python 3).

**Windows 10 or 11** (8 GB RAM):
1. In PowerShell as administrator: `wsl --install -d Ubuntu`. Restart, open **Ubuntu** from the
   Start menu and create a user.
2. Install [Docker Desktop](https://www.docker.com/products/docker-desktop/). In *Settings →
   Resources → WSL integration* turn on **Ubuntu**, then *Apply & restart*.
3. In the Ubuntu window: `sudo apt update && sudo apt install -y make git python3`.
4. Run every command below in the Ubuntu window.

Check: `docker --version && docker compose version` prints two versions.

### Step 2: Start DocIntel

```bash
cd ~
git clone https://github.com/ismum25/Document-Intelligence-System.git docintel
cd docintel
make up            # first run: creates .env and builds the images (several minutes)
make migrate       # creates the database tables
make create-admin  # asks for your email and a password
```

On Windows, keep the folder in the Ubuntu home (`~`), not under `/mnt/c`.

### Step 3: Sign in

Open **https://localhost**. The browser warns that the connection isn't private (the certificate
is local): choose *Advanced → Continue* (Safari: *Show Details → visit this website*). Sign in
with the account from step 2.

### Step 4: Add an API key

1. Get a key from [Google AI Studio](https://aistudio.google.com/apikey) (Gemini), or from
   [OpenRouter](https://openrouter.ai/keys).
2. Open `.env` (`nano .env`, or `open -e .env` on macOS) and set:

   ```bash
   GEMINI_API_KEY=your-key
   GEMINI_MODEL=gemini-3.6-flash
   GEMINI_FALLBACK_MODEL=gemini-3.5-flash
   LLM_RPM={"gemini": 5, "gemini-fallback": 5}   # free key only; use {} on a paid key
   ```

   With OpenRouter instead: `LLM_PROVIDERS=["openrouter"]`, `OPENROUTER_API_KEY=your-key`,
   `OPENROUTER_MODEL=meta/muse-ember-1.1:free` and `LLM_RPM={"openrouter": 12}`.
3. Run `make up` again.
4. Run `make test-live`: it sends one small extraction to each provider with a key and fails with
   the reason if the key, billing or quota is wrong.

Without a key, `LLM_PROVIDERS='["fake"]' make up` runs an offline stand-in extractor (for trying
the interface only).

### Step 5: Try it

In **Inbox**, upload files from `backend/tests/fixtures/` (`digital_invoice.pdf`,
`scanned_invoice.pdf`, `invoice.jpg`, `invoice_multipage.tiff`, `multi_invoice.pdf`,
`workbook.xlsx`, `ledger.xls`, `ledger_cp1252.csv`, and `corrupt.pdf`, which fails on purpose) or
the real receipts in `eval/dataset/real-public/pdfs/`. Each file ends in *Done*, *Needs review*
or *Failed* with the reason. Open a file to see the fields, their evidence on the page and any
issues; correct a value, approve it, then find it in **Search**.

### Step 6: Run the tests and the evaluation

```bash
make test                                        # backend tests (no API key needed)
make test-web                                    # frontend checks and tests
E2E_EMAIL=you@example.com E2E_PASSWORD='...' make e2e   # browser tests against the running app

export EVAL_EMAIL=you@example.com EVAL_PASSWORD='...'   # the account from step 2
make dataset COUNT=40 SEED=9                     # the labelled set used above (66 files)
make eval SPLIT=heldout                          # 10 invoices, about 12 model calls
make eval SPLIT=real                             # 10 real receipts, about 25 model calls
make eval                                        # all 66 files, about 85 calls (use a paid key)
```

Each evaluation writes `eval/report.md`. `make test-report` writes the test results to
`docs/test-results/`.

### If something goes wrong

| You see | Fix |
|---|---|
| *AI configuration problem* on a file | The key, model name or billing was refused: fix `.env`, `make up`, then *Retry* |
| *AI services unavailable* on a file | The provider is overloaded or out of quota (a free Gemini key resets at midnight Pacific time): wait or use a paid key, then *Retry* |
| *AI budget used up* | Raise `LLM_DAILY_BUDGET_USD` in `.env`, then `make up` |
| Files stay in *Extracting fields* for minutes | Normal on a free key (calls are paced) |
| `make up` says port 443 is in use | Stop the other web server, then `make up` |
| `docker: command not found` on Windows | Turn on Ubuntu in Docker Desktop's *WSL integration* |

`make logs SERVICE=worker` shows what the workers are doing, `make reprocess` retries every
failed file, and `make down` stops DocIntel (your data is kept).

## Speed

A free key is slow on purpose: calls are paced to a few per minute, capped at 20 per model per
day, and the development stack runs one task at a time. The model run therefore took about
105 s per document, while the pipeline alone processed 34.5 pages a minute.

**Estimate for a 1,000-page scanned PDF** (about 500 invoices) on one machine with a paid key and
the production workers (4 OCR processes, 8 parallel LLM calls):

| Step | Time |
|---|---|
| OCR: 1,000 pages × 6.2 s ÷ 4 | about 26 min |
| Extraction: 500 calls × about 8 s ÷ 8 | about 8 min |
| Checks and search indexing | a few minutes |
| **Total** | **about 35–40 min** (a digital PDF: about 15 min) |

A second worker machine halves the OCR time. The LLM cost is about $2–4 for 500 invoices
(about 5,500 tokens each). For files this large, set `LLM_MAX_TOKENS_PER_DOCUMENT=3000000`,
raise `LLM_DAILY_BUDGET_USD` and set `LLM_RPM={}`. This is estimated from the measured per-page
times, not measured on a 1,000-page file.

## API

REST under `https://localhost/api/v1`; interactive docs at
**https://localhost/api/v1/docs**. Sign in with `POST /auth/login`: it sets a session cookie and
returns a `csrf_token`; requests that change data send it as `X-CSRF-Token` with
`Origin: https://localhost`.

| Endpoint | Does |
|---|---|
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/me` | Sign in, sign out, current user |
| `POST /documents` | Upload files (multipart `files`, repeatable) |
| `GET /documents`, `GET /documents/{id}` | List documents, status of one |
| `GET /batches/{id}/events`, `GET /documents/{id}/events` | Live progress (Server-Sent Events) |
| `GET /documents/{id}/results` | Extracted fields with evidence, line items, issues |
| `GET /documents/{id}/history` | Processing history |
| `PATCH /invoices/{id}` | Correct fields: `{"version": n, "changes": [{"field_path": "total", "value": "119.00"}]}` |
| `POST /invoices/{id}/approve`, `POST /invoices/{id}/reject` | Review decision: `{"version": n}` |
| `POST /documents/{id}/reprocess`, `POST /jobs/reprocess-failed` | Reprocess one document, or every failed one |
| `GET /search` | `q`, `mode` (`hybrid`, `keyword`, `semantic`) and filters |
| `GET /stats`, `GET /health`, `GET /ready` | Dashboard numbers, health checks |

Example with `curl` (`-k` accepts the local certificate):

```bash
BASE=https://localhost
CSRF=$(curl -sk -c jar -H "Origin: $BASE" -H 'Content-Type: application/json' \
  -d '{"email":"you@example.com","password":"..."}' $BASE/api/v1/auth/login | jq -r .csrf_token)
curl -sk -b jar -H "Origin: $BASE" -H "X-CSRF-Token: $CSRF" \
  -F files=@invoice.pdf -F files=@ledger.xlsx $BASE/api/v1/documents
curl -sk -b jar $BASE/api/v1/documents/<document_id>/results
curl -sk -b jar "$BASE/api/v1/search?q=INV-2026-001&mode=keyword"
```

## Documentation

[Architecture](docs/architecture.md) · [Database schema](docs/schema.md) ·
[Decisions](docs/decisions.md) · [Security](docs/security.md) ·
[AI usage and disclosure](docs/ai-usage.md) · [Prompts](docs/prompts/README.md) ·
[Evaluation](eval/report.md) · [Test results](docs/test-results/)
