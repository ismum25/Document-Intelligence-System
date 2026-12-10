# Evaluation report

Run `20261209T085744` on 2026-12-09T09:05:05+00:00, split `all`, provider setting `fake`, dataset seed 8, commit `9bd6e77`.

Models that produced the results: `fake/fake-heuristic-v1` (172), `ledger rows (rules)` (9)

Prompts: `v1 0cd642995927`

> These numbers come from the **FakeProvider**, the offline regex stand-in used for
> development and CI, not from an LLM. They measure the pipeline (OCR, segmentation,
> grounding, validation, timing), not model quality. Run `make eval PROVIDER=auto`
> with API keys in `.env` for Gemini/OpenRouter numbers.

## Accuracy

| | heldout | tuning |
|---|---|---|
| Invoices | 39 | 135 |
| Overall field accuracy | 30.8% | 63.0% |
| Document exact match (8 fields) | 0.0% | 0.0% |
| Segmentation (page ranges right) | 100.0% | 97.0% |
| Line-item F1 | 27.6% | 53.1% |
| Abstention accuracy (truth null) | 100.0% | 100.0% |
| Hallucination rate | 0.0% | 0.0% |
| Auto-approved invoices | 0 | 43 |
| Auto-approve precision | — | 0.0% |

### Per field

| Field | heldout | tuning |
|---|---|---|
| invoice_number | 43.6% | 59.3% |
| invoice_date | 38.5% | 86.7% |
| supplier_name | 30.8% | 48.1% |
| customer_name | 0.0% | 25.2% |
| subtotal | 0.0% | 73.3% |
| tax | 48.7% | 72.6% |
| total | 41.0% | 72.6% |
| currency | 43.6% | 65.9% |

![Field accuracy by split](report-assets/field_accuracy.png)

## Validation rules on injected faults

| Rule | TP | FP | FN | Precision | Recall |
|---|---|---|---|---|---|
| DUPLICATE_FILE | 3 | 0 | 0 | 100.0% | 100.0% |
| DUPLICATE_INVOICE | 2 | 0 | 1 | 100.0% | 66.7% |
| POSSIBLE_DUPLICATE | 2 | 0 | 1 | 100.0% | 66.7% |
| RECON_AMOUNT_MISMATCH | 1 | 0 | 2 | 100.0% | 33.3% |
| TOTAL_MISMATCH | 10 | 14 | 5 | 41.7% | 66.7% |

## Processing

176 documents: completed 42, failed 5, needs_review 129.
Success rate (excluding files built to fail): 100.0%. Broken files that failed with the expected code: 5 of 5.

Latency per document, upload to result (includes waiting in the queue behind the rest of the run): p50 33.0 s, p95 55.9 s. Throughput: 24.1 pages/min with the stack's workers.

| Variant | Documents | p50 worker s/page | p95 worker s/page | p50 latency s/page |
|---|---|---|---|---|
| digital | 105 | 0.32 | 1.02 | 31.05 |
| ledger | 3 | 0.74 | 0.74 | 1.89 |
| multi | 3 | 0.24 | 0.37 | 12.84 |
| photo | 20 | 1.16 | 3.69 | 34.34 |
| scanned | 40 | 6.09 | 7.40 | 38.62 |

Worker seconds are the summed task run times (what one page costs a worker); latency adds queueing on the single dev worker.

![Worker seconds per page by variant](report-assets/time_per_page.png)

Failures by code: `CORRUPT_FILE` 2, `EMPTY_DOCUMENT` 1, `ENCRYPTED_PDF` 1, `UNSUPPORTED_TYPE` 1.

## Cost

346,060 input and 93,600 output tokens over 181 invoices: $0.0000 in total, $0.00000 per invoice (dated prices from `LLM_PRICE_TABLE`).

Wall time of the run: 440.3 s.
