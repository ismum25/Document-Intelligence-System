# Evaluation report

Run `20261211T200458` on 2026-12-11T20:06:54+00:00, split `all`, provider setting `fake`, dataset seed 9, commit `cad43a8`.

Models that produced the results: `fake/fake-heuristic-v1` (63), `ledger rows (rules)` (9)

Prompts: `v2 edc2365530b6`

> Run with the offline stand-in extractor, not an LLM: it measures file handling,
> OCR, splitting, failure handling and speed. Extraction and rule scores would describe
> the stand-in, so they are left out; model accuracy comes from `make eval PROVIDER=auto`.

> **Note:** All 66 labelled files through the pipeline: digital, scanned and photographed invoices, multi-invoice PDFs, XLSX/XLS/CSV ledgers, duplicates and deliberately broken files. Model accuracy is in eval/report.md.

## Splitting

- `heldout`: page ranges right for 100.0% of 10 invoices
- `tuning`: page ranges right for 96.3% of 54 invoices

## Processing

66 documents: completed 16, failed 5, needs_review 45.
Success rate (excluding files built to fail): 100.0%. Broken files that failed with the expected code: 5 of 5.

Latency per document, upload to result (includes waiting in the queue behind the rest of the run): p50 34.2 s, p95 98.4 s. Throughput: 34.5 pages/min on one development worker.

| Variant | Documents | p50 worker s/page | p95 worker s/page | p50 latency s/page |
|---|---|---|---|---|
| digital | 37 | 0.34 | 0.91 | 23.89 |
| ledger | 3 | 0.86 | 1.32 | 1.88 |
| multi | 3 | 0.38 | 0.43 | 32.79 |
| photo | 6 | 1.03 | 2.86 | 67.01 |
| scanned | 12 | 6.24 | 7.04 | 88.31 |

Worker seconds are the summed task run times (what one page costs a worker); latency adds queueing on the single dev worker.

![Worker seconds per page by variant](report-assets/time_per_page.png)

Failures by code: `CORRUPT_FILE` 2, `EMPTY_DOCUMENT` 1, `ENCRYPTED_PDF` 1, `UNSUPPORTED_TYPE` 1.
