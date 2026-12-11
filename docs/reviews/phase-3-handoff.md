# Phase 3 handoff: AI, validation, search

Writer → Reviewer. Scope: script.md §6 (`ai/`: schema, prompts, providers, circuit, budget,
router, extract, grounding, normalize, column mapping), `pipeline/segment.py`, §7
(`validation/*`, `search/*`) and the remaining worker tasks. Phases 1–2 are committed; Phase 2
round 3 responses are at the end of `phase-2-review.md`.

## Files

**New**
- `app/ai/`: `schema.py`, `prompts.py`, `prompts/{extract,recheck,segment,columns}_v1.md`, `providers/{base,gemini,openrouter,fake}.py`, `circuit.py`, `budget.py`, `router.py`, `normalize.py`, `grounding.py`, `extract.py`, `column_mapping.py`
- `app/pipeline/segment.py`
- `app/validation/`: `rules.py`, `engine.py`, `duplicates.py`, `reconcile.py`
- `app/search/`: `embed.py`, `indexer.py`, `hybrid.py`
- `app/db/migrations/versions/0003_extraction.py`: `invoices.run_no`, `invoices_total_date_idx`
- tests: `unit/test_normalize.py` (hypothesis), `unit/test_grounding.py`, `unit/test_router.py` (fallback table, circuit, budget), `unit/test_rules.py` (every rule, pass and fail), `unit/test_segment.py` (heuristics, column mapping, Gemini/OpenRouter error mapping with stubbed clients), `integration/test_extraction.py`, `integration/test_golden_mini.py`, `live/test_providers_live.py`

**Changed**
- `app/pipeline/ingest.py`: ledger sheets keep header and rows in `pages.layout`; both hand-offs enqueue `segment_document`; `lock_run`/`publish_quietly` made public; finalize uses `document_status_for` and the current run
- `app/pipeline/layout.py`: `strip_document_tags` loops until stable (a single pass turned `<<documentdocument` into `<document`)
- `app/workers/{celery_app,tasks}.py`: routes and tasks `segment_document` (io), `extract_segment` (io), `validate_document`, `index_document` (default); `enqueue(countdown=)`; LLM rows of the fallback table in `run_task` (config error → fail now, provider down → retry 1/5/15 min → `LLM_UNAVAILABLE`, daily budget → deferred re-enqueue)
- `app/core/config.py`: `llm_timeout_s`, `llm_max_tokens_per_document`, `gemini_thinking_level`, `embedding_model`, `models_dir`; `ENV=test` defaults `LLM_PROVIDERS` to `fake`
- `app/db/models.py`: `Invoice.run_no`, `current_invoice()`
- `app/api/routes/documents.py`, `schemas/invoices.py`: results show only the current run's invoices and add `pages` (image sizes for evidence boxes); invoices expose tokens and prompt version/hash
- `backend/Dockerfile`: `models` stage downloads the fastembed model and verifies its SHA-256; runtime sets `MODELS_DIR`, `HF_HUB_OFFLINE=1`
- compose: LLM settings; API memory for in-process query embeddings

## How to verify

```bash
make test                                   # 459 passed (fake LLM, real embeddings)
make test-live                              # real Gemini + OpenRouter (keys in .env)
LLM_PROVIDERS='["fake"]' make up && make migrate
# upload backend/tests/fixtures/{multi_invoice.pdf,workbook.xlsx,scanned_invoice.pdf}
```

## Check results

| Check | Result |
|---|---|
| `make lint` / `make typecheck` | clean / `Success: no issues found in 80 source files` |
| `make test` | `459 passed, 2 deselected` (live) |
| Unit only, locally | 264+ passed (normalize round-trips across 7 locales with hypothesis) |
| `make test-live` | OpenRouter (`openai/gpt-4o-mini`): structured output against our strict schema, evidence grounded. Gemini `gemini-3.8-flash`: HTTP 503 "This model is currently experiencing high demand" and 504 on every request during the session (Google side); the same config on `gemini-3.5-flash-lite` returned valid schema JSON. The provider mapped 503 to `ProviderRetryable`, so the router would fall back |
| Live stack | `multi_invoice.pdf` → 2 invoices (pages 1–2, 3) by `Page x of y`; `workbook.xlsx` → 1 LLM invoice sheet + 3 ledger rows without an LLM call; scanned PDF OCR'd and extracted; search finds them in hybrid mode |

## Deviations (see docs/decisions.md)

1. `invoices.run_no` (0003): reprocessing can't delete invoices; readers filter the current run.
2. Ledger rows captured at ingest; the egress worker never parses files.
3. Gemini via `models.generate_content` (not `interactions`); thinking tokens counted as output.
4. Extraction time limit 420 s soft (spec 180 s), indexing 600 s.
5. A `BUDGET_EXCEEDED` segment stores an empty invoice for review instead of failing the document; the daily cap defers extraction in < 1 h steps (Redis ETAs past the visibility timeout get redelivered).
6. Duplicates: only the later of two rows is flagged; ledger rows are matched only against ledger rows.
7. A late ledger revalidates the batch's finished, undecided invoices and republishes their documents.
8. "other" sheets (neither invoice nor ledger) are skipped.

## Known gaps

- No vcrpy cassettes of real responses (provider tests stub the SDK; live suite on demand).
- PaddleOCR still untested (Tesseract default).
- Indian tax rate 18 % isn't in the common-rate list, so `TAX_RATE_UNUSUAL` warns on it (kept as the plan's list; the eval shows the effect).
