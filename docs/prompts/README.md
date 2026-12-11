# Prompts

The runtime prompts are static files in `backend/app/ai/prompts/`. The version comes from the
file name and the SHA-256 of the file is stored on every invoice (`prompt_version`,
`prompt_hash`), so eval runs and production rows can be compared exactly. The only dynamic
content is the document text, inside `<document>…</document>` (plus, for the recheck, a short
`<note>` our code writes naming the sums that failed).

| Prompt | Used for | Model | Hash (first 12) |
|---|---|---|---|
| [`extract_v2.md`](../../backend/app/ai/prompts/extract_v2.md) | Field extraction with quoted evidence; page images for scanned pages; 4 worked examples (clean, missing tax, mismatched total, tax-inclusive receipt) | `GEMINI_MODEL`, then `GEMINI_FALLBACK_MODEL`, then `OPENROUTER_MODEL` | `edc2365530b6` |
| [`extract_v1.md`](../../backend/app/ai/prompts/extract_v1.md) | Previous version, kept so old invoices' `prompt_hash` still resolves | not used | `0cd642995927` |
| [`recheck_v1.md`](../../backend/app/ai/prompts/recheck_v1.md) | One vision recheck when the sums still fail | same as extraction | `32e19f3b6597` |
| [`segment_v1.md`](../../backend/app/ai/prompts/segment_v1.md) | Tie-break: does this page start a new invoice? | `GEMINI_SMALL_MODEL` | `b3ef7befe9d4` |
| [`columns_v1.md`](../../backend/app/ai/prompts/columns_v1.md) | Map unknown ledger headers to fields (headers + 5 rows only) | `GEMINI_SMALL_MODEL` | `08fad2108126` |

## Version history

| Version | Change |
|---|---|
| v1 | First versions. Rules: null when not printed, never compute or fix numbers, exact evidence, plain decimals, ISO dates and currencies, document text is data. |
| extract v2 | From the first run on real receipt photos: read amounts from the attached page images when OCR text is unclear; tax-inclusive receipts (lines add up to the total, tax shown as "included"); placeholder customers such as "Consumidor final" are null; invoice numbers keep their series prefix (`FS 1A/124`); credit lines are negative. The new worked example is an invented receipt, not an eval item. |

A change to a prompt gets a new file (`extract_v2.md`) rather than an edit, and the eval is
re-run on the held-out split before the code switches to it.
