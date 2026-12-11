# AI usage

Two different things: AI inside the product (what the running system sends to an LLM), and AI
used to build it.

## In the product

| Step | AI? | Why |
|---|---|---|
| Text layer, OCR, spreadsheet parsing | No (Tesseract is an OCR model, not an LLM) | Deterministic and cheap |
| Page segmentation | Only for boundaries the heuristics can't settle (small model) | Most pages are decided by titles, invoice numbers and `Page x of y` |
| Field extraction | Yes: one call per invoice (with the page images when the pages were scanned), one recheck at most when the sums fail | Layouts vary too much for rules |
| Ledger column mapping | Only for headers the synonym table doesn't know (headers + 5 rows) | Never the whole sheet |
| Normalisation, arithmetic, duplicates, reconciliation | No | Must be exact and explainable |
| Search | Local embedding model (fastembed), no external call | Semantic recall without sending data out |

What leaves the system: the text of one invoice segment (and, for scanned pages or a recheck, up
to four page images of it), sent to Gemini (`GEMINI_MODEL`, then `GEMINI_FALLBACK_MODEL` if set)
or, on failure, to OpenRouter. Nothing is logged: processing events
record provider, model, outcome, latency and token counts only. Prompts are in
[`docs/prompts/`](prompts/README.md).

Data handling: use a paid-tier Gemini project for real invoices (the free tier may use prompts
for training and human review); OpenRouter requests ask for providers that don't collect data
(`data_collection: deny`). Synthetic invoices and public-dataset receipts only on free tiers;
the eval in `eval/report.md` used a free-tier Gemini key on exactly those.

## Building it

The project was built with Claude Code (Anthropic's coding agent), working from two documents
written first by the developer: `plan.md` (design and reasons) and `script.md` (file by file
specification; both kept outside this repository), with `docs/reviews/WORKFLOW.md` defining a
writer / reviewer / tester loop.

| Phase | What the AI did | Review |
|---|---|---|
| 1. Foundation | Wrote infra, backend core, auth, tests to script.md | Reviewed by a separate reviewer pass (`docs/reviews/phase-1-review.md`); findings fixed |
| 2. Ingestion | Wrote the upload path, pipeline, workers and attack tests | Reviewer pass with live probes found 4 majors (`phase-2-review.md`); fixed over three rounds |
| 3. AI, validation, search | Wrote providers, router, budget, circuit, extraction, grounding, normalisation, rules, duplicates, reconciliation, hybrid search and their tests | Unit, integration and live-provider tests; no separate reviewer pass for this phase |
| 4. API and frontend | Wrote the review API and the Next.js app (design from plan.md §7.3), Vitest and Playwright tests | Playwright through Caddy and screenshots checked; no separate reviewer pass for this phase |
| 5. Eval and docs | Wrote the dataset generator, eval runner, metrics, report and these docs; ran the eval on real Gemini models; fixed what the first real run exposed (a schema bug that dropped line descriptions, tax-inclusive receipts, Portuguese invoice numbers, router handling of a fallback without credits) | Real-split labels checked against the photos. The real split shaped prompt v2, so its scores are not held-out numbers; the synthetic held-out split was never used for prompt changes |

What the developer decided and checked by hand: the architecture and every trade-off in
`plan.md` and `script.md`, the provider choices and data-handling position, the review findings
to accept, and the final code review before submission.

Development prompts: the specification documents above are the prompts the agent worked from,
together with short instructions per session (for example: "check docs/reviews, script.md and
the whole project and finish the remaining work; use the ponytail, frontend-design, impeccable,
vercel-react-best-practices, supabase-postgres-best-practices and webapp-testing skills").
