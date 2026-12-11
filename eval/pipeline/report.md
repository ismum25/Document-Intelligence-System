# Evaluation report

Run `20261211T200458` on 2026-12-11T20:06:54+00:00, split `all`, provider setting `fake`, dataset seed 9, commit `cad43a8`.

Models that produced the results: `fake/fake-heuristic-v1` (63), `ledger rows (rules)` (9)

Prompts: `v2 edc2365530b6`

> These numbers come from the **FakeProvider**, the offline regex stand-in used for
> development and CI, not from an LLM. They measure the pipeline (OCR, segmentation,
> grounding, validation, timing), not model quality. Run `make eval PROVIDER=auto`
> with API keys in `.env` for Gemini/OpenRouter numbers.

> **Note:** Pipeline run: all 66 labelled files with the offline extractor (no LLM). It measures file handling, OCR, splitting, validation rules, failure handling, success and failure rates and processing time. Extraction accuracy here is the regex stand-in's, not a model's: model accuracy is in eval/report.md.

## Accuracy

| | heldout | tuning |
|---|---|---|
| Invoices | 10 | 54 |
| Overall field accuracy | 23.8% | 64.6% |
| Document exact match (8 fields) | 0.0% | 0.0% |
| Segmentation (page ranges right) | 100.0% | 96.3% |
| Line-item F1 | 20.7% | 61.1% |
| Abstention accuracy (truth null) | 100.0% | 100.0% |
| Hallucination rate | 0.0% | 0.0% |
| Auto-approved invoices | 0 | 17 |
| Auto-approve precision | — | 0.0% |

### Per field

| Field | heldout | tuning |
|---|---|---|
| invoice_number | 20.0% | 59.3% |
| invoice_date | 40.0% | 87.0% |
| supplier_name | 20.0% | 50.0% |
| customer_name | 0.0% | 27.8% |
| subtotal | 0.0% | 74.1% |
| tax | 50.0% | 72.2% |
| total | 20.0% | 77.8% |
| currency | 40.0% | 68.5% |

![Field accuracy by split](report-assets/field_accuracy.png)

## Validation rules on injected faults

| Rule | TP | FP | FN | Precision | Recall |
|---|---|---|---|---|---|
| DUPLICATE_FILE | 3 | 0 | 0 | 100.0% | 100.0% |
| DUPLICATE_INVOICE | 1 | 0 | 2 | 100.0% | 33.3% |
| POSSIBLE_DUPLICATE | 1 | 0 | 2 | 100.0% | 33.3% |
| RECON_AMOUNT_MISMATCH | 0 | 0 | 3 | — | 0.0% |
| TOTAL_MISMATCH | 2 | 8 | 1 | 20.0% | 66.7% |

## Processing

66 documents: completed 16, failed 5, needs_review 45.
Success rate (excluding files built to fail): 100.0%. Broken files that failed with the expected code: 5 of 5.

Latency per document, upload to result (includes waiting in the queue behind the rest of the run): p50 34.2 s, p95 98.4 s. Throughput: 34.5 pages/min with the stack's workers.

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

## Cost

167,283 input and 28,800 output tokens over 72 invoices: $0.0000 in total, $0.00000 per invoice (dated prices from `LLM_PRICE_TABLE`).

Wall time of the run: 116.9 s.
