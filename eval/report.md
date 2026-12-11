# Evaluation report

Run `20261211T175831` on 2026-12-11T18:00:17+00:00, split `heldout + real`, provider setting `auto`, dataset seed 9, commit `cad43a8`.

Models that produced the results: `gemini/gemini-3.1-flash-lite` (10), `gemini/gemini-3.6-flash` (10)

Prompts: `v2 edc2365530b6`

> **Note:** The real split shows the ten single receipts (gemini-3.6-flash). Its 10-page combined PDF hit the free-tier daily quota (20 requests per model) after 4 of 10 invoices and failed with LLM_UNAVAILABLE after the 1, 5 and 15 minute retries; it is excluded here and needs a rerun (make eval SPLIT=real) once quota resets or billing is on. The held-out split ran on gemini-3.1-flash-lite, the only model with quota left that day.

> `real` is ten public receipt photos (CC BY 4.0, `eval/dataset/real-public/`) plus a
> 10-page PDF of the same receipts. Its first run shaped prompt v2, so read it as a
> tuning score; `heldout` (synthetic, never used for prompt changes) is the unbiased one.

## Accuracy

| | heldout | real |
|---|---|---|
| Invoices | 10 | 10 |
| Overall field accuracy | 100.0% | 96.2% |
| Document exact match (8 fields) | 100.0% | 70.0% |
| Segmentation (page ranges right) | 100.0% | 100.0% |
| Line-item F1 | 91.7% | 91.3% |
| Abstention accuracy (truth null) | 100.0% | 60.0% |
| Hallucination rate | 0.0% | 40.0% |
| Auto-approved invoices | 4 | 1 |
| Auto-approve precision | 100.0% | 0.0% |

### Per field

| Field | heldout | real |
|---|---|---|
| invoice_number | 100.0% | 100.0% |
| invoice_date | 100.0% | 100.0% |
| supplier_name | 100.0% | 100.0% |
| customer_name | 100.0% | 90.0% |
| subtotal | 100.0% | 100.0% |
| tax | 100.0% | 100.0% |
| total | 100.0% | 100.0% |
| currency | 100.0% | 80.0% |

![Field accuracy by split](report-assets/field_accuracy.png)

## Validation rules on injected faults

| Rule | TP | FP | FN | Precision | Recall |
|---|---|---|---|---|---|
| DUPLICATE_FILE | 0 | 0 | 0 | — | — |
| DUPLICATE_INVOICE | 0 | 0 | 0 | — | — |
| POSSIBLE_DUPLICATE | 0 | 0 | 0 | — | — |
| RECON_AMOUNT_MISMATCH | 0 | 0 | 0 | — | — |
| TOTAL_MISMATCH | 0 | 0 | 0 | — | — |

## Processing

20 documents: completed 5, needs_review 15.
Success rate (excluding files built to fail): 100.0%. Broken files that failed with the expected code: 0 of 0.

Latency per document, upload to result (includes waiting in the queue behind the rest of the run): p50 105.3 s, p95 381.6 s. Throughput: 0.4 pages/min with the stack's workers.

| Variant | Documents | p50 worker s/page | p95 worker s/page | p50 latency s/page |
|---|---|---|---|---|
| digital | 4 | 6.68 | 7.78 | 88.42 |
| photo | 11 | 42.79 | 88.42 | 313.47 |
| scanned | 5 | 13.67 | 16.04 | 86.75 |

Worker seconds are the summed task run times (what one page costs a worker); latency adds queueing on the single dev worker.

![Worker seconds per page by variant](report-assets/time_per_page.png)

## Cost

89,932 input and 20,512 output tokens over 20 invoices: $0.0000 in total, $0.00000 per invoice (dated prices from `LLM_PRICE_TABLE`). Not priced (no entry in `LLM_PRICE_TABLE`): `gemini-3.1-flash-lite`, `gemini-3.6-flash`.

Wall time of the run: 2105.4 s.
