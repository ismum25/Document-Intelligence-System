# DocIntel

Invoice intelligence for a finance team. Upload PDFs, scans, phone photos and Excel/CSV ledgers;
DocIntel reads every page (text layer or OCR), splits batches into single invoices, extracts the
fields with an LLM that must quote where each value is printed, checks the arithmetic, duplicates
and ledger reconciliation with deterministic rules, and sends anything doubtful to a reviewer who
sees the source page next to the fields. Everything is searchable by keyword and meaning.

## Run it

Requirements: Docker with Compose v2, `make`, Python 3 (for `make env`). About 2 GB of free RAM
for the dev stack.

```bash
make up            # creates .env with random secrets on first run, builds, starts, waits until healthy
make migrate       # database schema (as the migrator role)
make create-admin  # prompts for an email and a password; there are no default accounts
```

Open **https://localhost** (Caddy's local certificate; accept it once) and sign in.

LLM keys: put `GEMINI_API_KEY` and `OPENROUTER_API_KEY` in `.env`, then `make up` again. Without
keys, run the offline stand-in (development only; production refuses it):

```bash
LLM_PROVIDERS='["fake"]' make up
```

`make help` lists every command; `make logs` follows all services (also written to `./logs/`).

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

## Tests

| Command | Runs |
|---|---|
| `make test` | Backend: unit, integration and security suites against throwaway Postgres + Redis (fake LLM) |
| `make test-web` | Frontend: Biome, `tsc`, Vitest |
| `make e2e` | Playwright through Caddy against the running stack: upload, progress, review, correct, approve, search, security headers, logout. Needs `E2E_EMAIL` / `E2E_PASSWORD` of a user from `make create-admin` |
| `make test-live` | Real Gemini and OpenRouter calls (needs keys; costs a fraction of a cent) |
| `make lint`, `make typecheck`, `make audit` | ruff (incl. security rules), mypy `--strict`, pip-audit / Trivy |

## Evaluation

```bash
make dataset                     # 150 synthetic invoices + variants, labelled (seeded, reproducible)
EVAL_EMAIL=... EVAL_PASSWORD=... make eval          # through the real API -> eval/report.md
make eval PROVIDER=openrouter    # the fallback model alone
make eval FORCE_OUTAGE=1         # Gemini's circuit forced open: the fallback carries everything
```

The dataset: 8 layouts in 5 languages (2 held out from prompt tuning), digital PDFs, degraded
scans, phone photos (JPG/PNG/TIFF), multi-invoice PDFs, XLSX/XLS/CSV ledgers with deliberate
mismatches, injected faults (missing tax, wrong totals, duplicates, near-duplicates) and broken
files (corrupt, truncated, encrypted, empty, disguised). The report covers field accuracy,
exact match, line-item F1, abstention and hallucination, rule precision/recall, auto-approve
precision, timings per page, failure codes and cost. See [`eval/report.md`](eval/report.md) and
the note at its top about which provider produced it.

## Data handling

- **What goes to an LLM:** the text of one invoice at a time (and up to four page images on a
  recheck), to Gemini, or to OpenRouter if Gemini fails. Use a paid-tier Gemini project for real
  invoices (the free tier may use prompts for training); OpenRouter requests exclude providers
  that collect data.
- **What is logged:** IDs, counts, stages, codes and timings. Never document text, prompts, LLM
  answers, passwords, cookies or keys (a redaction processor enforces it; a test proves it).
  Postgres logs errors without row values.
- **Retention:** originals and page images are deleted after `RETENTION_DAYS` (90 by default,
  nightly); extracted results and the audit trail are kept.
- **Access:** every route requires a session; corrections, approvals and reprocessing are
  recorded with the user and time in append-only tables.

## Documentation

| | |
|---|---|
| [Architecture](docs/architecture.md) | System, network zones, pipeline, LLM fallback, sequence diagrams |
| [Database schema](docs/schema.md) | ER diagram, roles and grants, full DDL |
| [Decisions](docs/decisions.md) | Why each design choice, including deviations from the spec |
| [Security](docs/security.md) | Threat model with the control and file for each threat |
| [AI usage](docs/ai-usage.md) | What the product sends to LLMs, and how AI was used to build it |
| [Prompts](docs/prompts/README.md) | The runtime prompts, versions and hashes |
| [Product brief](PRODUCT.md) | Users, job, constraints |

Walkthrough video: *to be recorded* (upload a mixed batch, watch progress, review and fix a
flagged invoice, search, reprocess a failed file, the eval report).

## Layout

```
backend/   FastAPI app, pipeline, AI, validation, search, Celery workers, tests
frontend/  Next.js app (App Router), Vitest and Playwright tests
eval/      dataset generator, eval runner, metrics, report
infra/     Caddyfile, Postgres role setup
docs/      architecture, schema, decisions, security, AI usage, reviews
```
