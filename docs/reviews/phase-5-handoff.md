# Phase 5 handoff: eval, docs, hardening

Writer → Reviewer. Scope: §10 `eval/*`, §12 `docs/*` + `README.md`, the remaining §9 security
tests (injection, mass assignment, responses), `make audit`, lint and typecheck clean.

## Files

**Eval (new):** `eval/labels.py` (truth schema), `eval/templates/*.html.j2` (8 layouts, 2 held out: `ru_schet`, `twocol_in`), `eval/generate_dataset.py`, `eval/degrade.py` (self-check in `__main__`), `eval/ledgers.py`, `eval/run_eval.py`, `eval/metrics.py`, `eval/report.py`, `eval/ruff.toml`, `eval/report.md` + `eval/report-assets/*.png`. Generated data and raw results are git-ignored (`eval/dataset/synthetic/`, `eval/results/`); the seed reproduces them.
**Docs (new):** `README.md`, `PRODUCT.md`, `docs/architecture.md`, `docs/schema.md` (DDL dumped from a migrated database), `docs/decisions.md`, `docs/security.md`, `docs/ai-usage.md`, `docs/prompts/README.md`.
**Tests (new):** `tests/security/test_injection.py`, `tests/security/test_responses.py`, `tests/integration/test_golden_mini.py` (the CI mini golden set), `tests/live/test_providers_live.py`.
**Changed:** `Makefile` (`dataset`, `seed`, `eval`, `test-web`, `e2e`, `gen-api-types`; scripted `create-admin`), `.github/workflows/ci.yml` (frontend always on, e2e with a run-scoped admin and the fake provider, Trivy on the web image too), `.github/dependabot.yml` (frontend Dockerfile), `.pre-commit-config.yaml` (ruff on `eval/`), `backend/pyproject.toml` + `uv.lock` (`eval` dependency group: jinja2, faker, scipy, matplotlib; not in any image).

Fixes found by the new tests:
- A NUL byte in a search query reached Postgres and returned 500; control characters are now stripped from search text and refused (422) in corrections.
- Ledger reconciliation required an exact supplier spelling; a unique invoice number in the batch's ledger now matches on its own (several rows are told apart by supplier).
- `parse_amount` understands Indian digit grouping (`1,23,456.00`).

Fixes found by the real-model eval (public receipt photos, `eval/dataset/real-public/`):
- `provider_schema` dropped properties named like JSON Schema keywords, so line-item `description` never reached Gemini (line-item F1 was 0%).
- Till receipts price lines with tax included: `lines_reconcile` / `lines_include_tax` accept lines that add up to the total, and the tape shows them as matching.
- `TAX_RATE_UNUSUAL` fired on every Portuguese receipt (23%): the list now holds the common VAT rates.
- Portuguese invoice numbers (`FS 1A/124`, `Fatura Simplificada`) split multi-receipt PDFs.
- Scanned pages go to the model with their images on the first call (prompt `extract_v2`).
- Currency evidence must show a currency (`currency_not_shown`), not an amount.
- Router: a fallback with a configuration error (OpenRouter 402) while the primary is down, or skipped by its open circuit, retries the task instead of failing the file; `LLM_RPM` pacing; optional `GEMINI_FALLBACK_MODEL`.
- `make report` never passed `LLM_PRICE_TABLE` to the report (the variable reached `cd` only).

## How to verify

```bash
make lint && make typecheck && make test && make test-web && make audit
LLM_PROVIDERS='["fake"]' make up && make migrate
DOCINTEL_ADMIN_PASSWORD=... make create-admin EMAIL=eval@example.com
EVAL_EMAIL=eval@example.com EVAL_PASSWORD=... make dataset eval PROVIDER=fake
E2E_EMAIL=... E2E_PASSWORD=... make e2e
```

## Check results

| Check | Result |
|---|---|
| `make lint` / `make typecheck` | `All checks passed!` (136 files formatted) / `Success: no issues found in 80 source files` |
| `make test-report` | `469 passed, 2 deselected` (the live tests), coverage 90%; JUnit and coverage XML in `docs/test-results/` |
| Frontend | Biome clean, `tsc` clean, Vitest `20 passed`, `next build` ok |
| Playwright (`make e2e`) | `6 passed` through Caddy with a real Gemini model; `docs/test-results/e2e-junit.xml` |
| `make audit` | pip-audit: `No known vulnerabilities found`; `npm audit --omit=dev`: `found 0 vulnerabilities`; Trivy runs in CI (not installed locally) |
| `make eval SPLIT=real` (gemini-3.6-flash) | 10 real receipt photos: field accuracy 96.2%, exact match 70%, line-item F1 91.3%; invoice number, date, supplier, subtotal, tax and total 100%. Misses: currency inferred where none is printed (2), one unlabelled customer. The 10-page combined PDF hit the free-tier daily quota and is not scored yet. Tuning score: this split shaped prompt v2 |
| Pipeline run, all 66 labelled files with the offline extractor (`eval/pipeline/report.md`) | 61 of 61 valid files processed; 5 of 5 broken files failed with the expected code (corrupt ×2, empty, encrypted, unsupported); page ranges right for 96.3% (tuning) and 100% (held-out); median worker time per page 0.3 s digital, 6.2 s scanned, 1.0 s photo; 34.5 pages/min on one dev worker |
| `make eval SPLIT=heldout` (gemini-3.1-flash-lite) | 10 synthetic invoices never used for tuning: field accuracy 100%, exact match 100%, line-item F1 91.7%, hallucination 0%, auto-approve precision 100% |

## Deviations (see docs/decisions.md)

PyMuPDF Story instead of WeasyPrint; OpenCV degradation instead of augraphy; the 1,000-page stress file is opt-in (`STRESS=1`); the committed report comes from free-tier Gemini models (3.6 Flash for the real receipts, 3.1 Flash-Lite for the held-out split: 3.7 and 3.8 Flash were out of daily quota, and 3.8 had been answering 503 for hours) and says so at its top; no vcrpy cassettes (the CI golden set uses the deterministic provider).

## Known gaps

- The full synthetic set (66 files) and the real split's 10-page PDF need more than a free-tier key allows in a day (20 requests per model): rerun `make eval` and `make eval SPLIT=real` on a paid key, or after the quota resets.
- The real split is receipts only; real digital B2B invoices are still missing.
- `gemini-3.6-flash` and `gemini-3.1-flash-lite` have no `LLM_PRICE_TABLE` entry, so the report can't price this run (the free tier cost nothing).
- Walkthrough: `docs/walkthrough/walkthrough.mp4` (H.264, plays on GitHub, Windows, macOS and iOS) with `poster.png`. The committed take was recorded on the eval database; `make walkthrough` re-records it task by task on an empty demo stack (about 16 LLM calls, so after the free-tier quota resets or on a paid key).
