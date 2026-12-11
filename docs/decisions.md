# Decisions

Short records: the choice, why, and what it costs. Deviations from `script.md` are marked
**(deviation)**.

## Design

**One backend language (Python).** OCR, PDF, spreadsheet, LLM and embedding libraries all live
there; one language means one image for the API and every worker, and one set of types for the
data that flows between them. The frontend is the only TypeScript.

**pgvector instead of a separate vector database.** A few hundred thousand chunks fit easily in
an HNSW index. Keeping vectors next to the rows means hybrid search is one SQL statement
(full-text CTE + vector CTE + RRF + filters), filters are plain bound parameters, and there is
no second store to secure, back up and keep in sync.

**Gemini primary, OpenRouter fallback (another vendor).** Structured output against one
Pydantic schema on both; the same prompt; Pydantic validation is the real check on every answer.
A Google outage can't take out both. 400/401/403 never fall back, so configuration bugs surface
instead of being hidden by the fallback.

**Celery with a database compare-and-set instead of chords.** "All pages done → next stage" is
`update documents set stage = :to where id = :id and stage = :from returning id`. It is
idempotent, survives retries and redelivery, and is visible in SQL; Redis-backed chords can stall
when a member task dies.

**Server-rendered page images instead of PDF.js.** Pages are rendered for OCR anyway. The
browser never parses an untrusted PDF (PDF.js had CVE-2024-4367), scans and digital PDFs display
the same way, and evidence boxes are an SVG overlay in the image's own pixel space.

**Opaque server-side sessions instead of JWTs.** Logout and lockout take effect at once (the
session is deleted in Redis); tokens are stored hashed, rotated at login, with idle and absolute
timeouts. The CSRF token is held in memory in the browser and checked with the `Origin`.

**Money never touches a float.** The API sends decimal strings and computes every sum and
difference for the reconciliation tape; the UI formats strings with `Intl.NumberFormat`.

## Pipeline and AI

**Processing runs on invoices (`invoices.run_no`, migration 0003).** The app role can't delete
invoices: that would cascade into the corrections audit trail. A reprocess upserts by
`(document_id, segment_no)` and readers take only the current run's rows.

**Ledger rows are captured at ingest (deviation from "re-read in segmentation").** The CPU
worker that parses the file stores the header and rows of ledger sheets in `pages.layout`;
segmentation, which runs on the egress-enabled `io` worker, never opens an untrusted file.

**Gemini through `client.models.generate_content` (deviation).** script.md suggested checking
the newer `interactions` API. `generate_content` with `response_json_schema`, `thinking_level`
and per-request timeouts is the stable request/response API in google-genai 2.x and maps cleanly
onto the provider interface. Thinking tokens are billed (and counted) as output.

**The FakeProvider.** A deterministic regex extractor behind the same interface, allowed only
when `ENV` is development or test (configuration refuses it in production). The test settings
default to it, so no test ever reaches a paid API by accident; it also lets the UI and the eval
run without keys. Live tests (`make test-live`) call the real providers on demand.

**Scanned pages go to the model with their images on the first call (prompt `extract_v2`).**
The first real-receipt run showed OCR text alone losing decimal points and line descriptions on
phone photos. Sending up to four page images with the text costs one call; the old flow paid for
a text call plus a recheck on most photos. The recheck now runs only when the sums still fail, and
when it does, the answer whose sums add up wins.

**Gemini models, pacing and a same-key fallback model.** `gemini-3.8-flash` answered 503 "high
demand" for hours during the eval, and a free-tier key allows 20 requests per model per day
(retried 503s count). So: `LLM_RPM` paces each provider per minute (a Redis counter, shared by all
workers); `GEMINI_FALLBACK_MODEL` adds a second Gemini model right after the first in the chain,
with its own circuit, because quotas and overloads are per model. Its results are flagged for
review like any fallback. The eval ran on `gemini-3.6-flash` with `gemini-3.5-flash` as the
fallback because the free-tier quota of 3.7 and 3.8 Flash was used up that day.

**A broken fallback during a primary outage retries the task.** When the primary is down for now
(rate-limited, 5xx, or skipped by its open circuit) and the fallback answers with a configuration
error (OpenRouter 402 out of credits, a revoked key), the task is retried later instead of
failing the document with `LLM_CONFIG_ERROR`. A configuration error on the primary itself still
fails at once: that is a bug to fix, not to wait out.

**Tax-inclusive receipts and wider VAT rates.** Retail receipts print line prices with tax
included, so the lines may add up to the total instead of the subtotal (`lines_reconcile`).
`TAX_RATE_UNUSUAL` knows the standard and reduced rates of the common VAT systems (Portugal's 23 %,
Hungary's 27 %, and so on), so it no longer fires on every Portuguese receipt.

**A currency must be shown in its evidence.** On receipts that print no currency, the model
returned EUR (inferred from a Portuguese address) and quoted an amount such as "8,91" as
evidence. Grounding now reports `currency_not_shown` when the evidence holds no currency code or
symbol, so the value is kept but marked low confidence with a review issue, like any other
ungrounded field.

**The tape follows the same tax-inclusive rule as validation.** `TapeOut.lines_include_tax` is
set by the same `lines_include_tax` function the rules use, so a till receipt whose lines add up
to the printed total shows "Lines incl. tax = total" with a tick instead of a false mismatch.

**Replay cassettes not recorded (deviation, gap).** Provider tests stub the SDK clients (error
mapping, blocked and truncated answers) and the live suite checks real response shapes. vcrpy
cassettes of real responses are not committed yet.

**Time limits longer than script.md (deviation).** Extraction gets 420 s soft / 450 s hard
instead of 180 s: the worst case is two providers × (call + retry) at a 45 s timeout plus one
image recheck. Indexing gets 600 s: embedding a 2,000-page document on one CPU takes minutes.

**Embeddings: `BAAI/bge-small-en-v1.5` (384 dims, quantized ONNX, 67 MB).** Small enough for the
API to embed queries in-process (the API's memory limit is raised for it); keyword search covers
non-English text and codes. The model file is checksum-verified at image build.

**OCR: Tesseract by default; PaddleOCR optional and untested (gap).** PaddleOCR needs
`WITH_PADDLE=1` and about 1.5 GB more image; its `cv2` packaging conflicts with
`opencv-python-headless`. A worker configured for an engine the image lacks refuses to start.

**Search pagination over the fused top 100.** Hybrid results are the top 50 keyword and top 50
vector hits, fused with RRF; the cursor pages through that list. With no query text, search is a
filtered invoice list with keyset pagination over all invoices.

## Frontend

**npm instead of pnpm (deviation).** pnpm isn't installed on the build machine;
`package-lock.json` with `npm ci` gives the same frozen install.

**Next.js 16 `proxy.ts` instead of `middleware.ts` (deviation).** Next 16 renamed the
convention; the file sets the per-request nonce CSP and redirects signed-out visitors.

**Fewer dependencies than script.md listed (deviation).** Native drag-and-drop plus a file input
instead of react-dropzone; the backend's own regexes instead of react-hook-form + zod (one
inline editor at a time); native elements styled with tokens instead of Radix/shadcn;
`content-visibility: auto` on long lists instead of a virtualization library. Runtime
dependencies are Next, React, TanStack Query and openapi-fetch.

## Evaluation

**PyMuPDF's HTML Story engine instead of WeasyPrint (deviation).** WeasyPrint needs Pango and
other system libraries; PyMuPDF is already a dependency, renders HTML/CSS without network
access, and embeds DejaVu for the Cyrillic held-out layout. Templates are still Jinja2 with
autoescape on.

**OpenCV degradation instead of augraphy (deviation).** Skew, blur, noise, low resolution, JPEG
artifacts, uneven light and a perspective warp for phone photos, in about 80 lines with libraries
already installed, deterministic per seed.

**A real split from a public dataset.** Ten receipt photos from Cruz and Castelli's dataset
(Zenodo 7213544, CC BY 4.0) in `eval/dataset/real-public/`, with labels checked against the
photos and `aliases` for values that are equally correct (trading name or legal name). A 10-page
PDF of the same receipts tests splitting and the duplicate flag. It covers what the synthetic set
can't (real photos, Portuguese receipts, thermal print), but it is all receipts; real digital B2B
invoices are still a gap. Public data only, because the eval used a free-tier key. The
first run on it shaped prompt v2 and the fixes above, so its scores are tuning scores, not
held-out ones.

**Two reports: model accuracy and the pipeline.** `eval/report.md` scores real models; with a
free-tier key it covers 20 invoices. `eval/pipeline/report.md` runs all 66 labelled files with
the offline extractor, which costs nothing, to measure what doesn't depend on the model: file
handling, OCR, splitting, failure codes, success and failure rates and speed. The report leaves
out extraction, rule and cost figures for such a run: they would describe the regex stand-in.

**The ~1,000-page stress file is opt-in** (`make dataset STRESS=1`): it measures throughput,
not accuracy, and takes long on one dev worker.

## Infrastructure

**Upload spooling on the files volume, not `/tmp`.** The containers' `/tmp` is RAM (tmpfs)
counted against the memory limit; a 500 MB upload would OOM the API.

**Lean dev stack.** `make up` runs one worker for all queues at concurrency 1 with Tesseract, to
fit a ~2 GB machine budget; `docker-compose.yml` alone is the production layout with three pools
and network zones.
