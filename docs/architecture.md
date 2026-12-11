# Architecture

DocIntel takes uploaded invoices (PDF, scans, photos, Excel/CSV ledgers), reads every page,
extracts invoice fields with an LLM that must quote its evidence, checks the numbers with
deterministic rules, and puts anything doubtful in front of a reviewer with the source page
beside the fields.

## System and network zones

```mermaid
flowchart LR
  browser([Browser]) -- HTTPS --> caddy

  subgraph edge["edge network (internal)"]
    caddy[Caddy<br/>TLS, body limits,<br/>security headers]
    web[Next.js<br/>standalone server]
  end

  subgraph backend["backend network (internal: no internet)"]
    api[FastAPI<br/>Uvicorn]
    cpu[worker-cpu<br/>parse, render, OCR]
    def[worker-default<br/>validate, index, finalize]
    pg[(Postgres 18<br/>pgvector)]
    redis[(Redis<br/>broker, sessions,<br/>SSE pub/sub)]
    files[(files volume<br/>originals, page PNGs)]
  end

  subgraph egress["egress network"]
    io[worker-io<br/>segment, extract]
  end

  caddy -- "/api/*" --> api
  caddy -- "everything else" --> web
  api --> pg & redis & files
  cpu --> pg & redis & files
  def --> pg & redis & files
  io --> pg & redis & files
  io -- HTTPS --> gemini[Gemini API]
  io -. fallback .-> openrouter[OpenRouter]
```

- **Caddy** is the only service with published ports. `POST /api/v1/documents` may carry up to
  500 MB and goes straight to FastAPI (never through Node.js); every other API route is capped
  at 1 MB. SSE passes through unbuffered (`flush_interval -1`).
- **Next.js** serves the UI only. Browsers call `/api` on the same origin, so the session
  cookie (`__Host-session`, HttpOnly) and SSE need no CORS, and the web container needs no
  secrets and no backend network. It sets a per-request nonce CSP (`proxy.ts`).
- **Workers** are split by queue. Only `worker-io` (LLM calls) has internet egress and the LLM
  keys; the workers that parse untrusted files (`worker-cpu`) cannot reach anything outside.
  The dev stack (`make up`) runs one worker for all three queues.
- **Models are baked into the image** (the fastembed embedding model, checksum-verified at
  build), so nothing downloads at runtime (`HF_HUB_OFFLINE=1`).

## Pipeline

```mermaid
flowchart TD
  up[Upload] --> chk{Sniff type, size,<br/>hash, quotas}
  chk -->|rejected| fail[failed + reason]
  chk -->|ok| ingest[ingest_document<br/>re-sniff, count pages]
  ingest -->|PDF / image| pages[process_page_range x N<br/>25 pages each]
  pages -->|text layer| txt[PyMuPDF words + boxes]
  pages -->|scanned| ocr[render 300 DPI, preprocess,<br/>Tesseract, retry if < 0.80]
  ingest -->|XLSX / XLS / CSV| sheets[sheets in a memory-limited<br/>child process]
  txt & ocr --> cas{last page in?<br/>compare-and-set ocr -> segmenting}
  sheets --> seg
  cas --> seg[segment_document<br/>heuristics + small-model tie-breaks]
  seg -->|invoice segments| ext[extract_segment x N<br/>LLM router, grounding, recheck]
  seg -->|ledger sheets| ledger[column mapping<br/>rows become invoices]
  ext & ledger --> val[validate_document<br/>rules, duplicates, reconciliation]
  val --> idx[index_document<br/>chunks + embeddings]
  idx --> fin[finalize_document<br/>completed or needs_review]
```

Each arrow between stages is a Celery task sent by name. "All pages done" and "all segments
extracted" are compare-and-set updates on `documents.stage` in Postgres, so retries and
redeliveries can never start the next stage twice (no Celery chords). Every task carries the
document's processing run number and skips itself when the document has moved on.

### Document status

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> processing
  processing --> completed: every invoice clean
  processing --> needs_review: any issue or low confidence
  processing --> failed: unrecoverable error (error_code)
  failed --> queued: reprocess
  needs_review --> completed: reviewer approves or rejects every invoice
  completed --> queued: reprocess
```

`documents.stage` (`parsing → ocr → segmenting → extracting → validating → indexing`) and
`pages_done` drive the progress shown in the UI.

## LLM fallback chain

```mermaid
flowchart LR
  req[LLMRequest] --> budget{per-document<br/>budget}
  budget -->|over| review[placeholder invoice,<br/>needs_review]
  budget --> circ{Gemini circuit<br/>closed?}
  circ -->|yes| gem[Gemini]
  circ -->|open| or[OpenRouter]
  gem -->|5xx/timeout: retry once| gem
  gem -->|bad JSON: repair once| gem
  gem -->|429, blocked, still failing| or
  gem -->|400/401/403| cfg[LLM_CONFIG_ERROR,<br/>no fallback]
  or -->|both down| celery[Celery retry 1, 5, 15 min<br/>then LLM_UNAVAILABLE]
```

Every attempt writes a `processing_events` row (provider, model, outcome, latency, tokens,
never content) and adds its cost to the daily budget in Redis.

Two optional settings sit on top. `GEMINI_FALLBACK_MODEL` adds a second Gemini model between
Gemini and OpenRouter, with its own circuit, since quotas and overloads are per model. `LLM_RPM`
paces each provider to N requests per minute across all workers. When OpenRouter answers with a
configuration error (402 no credits, 401) while Gemini is only down for now, the task takes the
Celery retry path instead of failing the document.

## Upload to review

```mermaid
sequenceDiagram
  participant B as Browser
  participant C as Caddy
  participant A as API
  participant R as Redis
  participant W as Workers
  B->>C: POST /api/v1/documents (multipart, Idempotency-Key)
  C->>A: proxied only with a session cookie
  A->>A: auth, CSRF, limits, quotas, then read the body
  A->>A: per file: store (hash), sniff, record, commit
  A->>R: enqueue ingest_document (after each commit)
  A-->>B: 202 {batch_id, documents}
  B->>C: GET /api/v1/batches/{id}/events (SSE)
  A-->>B: snapshot from Postgres
  W->>R: PUBLISH progress (ids, counts, stage names only)
  R-->>A: progress
  A-->>B: event: progress ... event: end
  B->>A: GET /documents/{id}/results, page images
  B->>A: PATCH /invoices/{id} {version, changes} (409 if stale)
  B->>A: POST /invoices/{id}/approve {version}
```

## Code map

| Area | Where |
|---|---|
| API routes, deps (auth, CSRF, pagination) | `backend/app/api/` |
| Settings, logging (redaction), sessions, rate limits, errors | `backend/app/core/` |
| Upload, progress, stage transitions, corrections, retention | `backend/app/services/` |
| File types, PDF, images, preprocessing, OCR, sheets, layout, segmentation | `backend/app/pipeline/` |
| Prompts, providers, router, circuit, budget, extraction, grounding, normalisation | `backend/app/ai/` |
| Rules, duplicates, reconciliation, review status | `backend/app/validation/` |
| Embeddings, indexing, hybrid search | `backend/app/search/` |
| Celery config and task wrappers | `backend/app/workers/` |
| UI (App Router), components, API client, SSE | `frontend/` |
| Synthetic dataset, eval runner, metrics, report | `eval/` |
