# Product: DocIntel

Source: the project brief and the developer's design notes (kept outside this repository). Facts below come from them; the two lines marked *(assumed)* were inferred from it, not confirmed in an interview.

## Users and job

- **Primary user:** a finance operations reviewer who checks hundreds of invoices a day.
- **Primary job:** confirm or fix an extracted value quickly, and trust what was auto-approved.
- **Secondary users:** an admin who requeues failed files and watches throughput.
- **Operating context:** office desktop screens, long sessions, keyboard-heavy *(assumed)*.

## What it does

Takes uploaded invoices (PDF, scans, photos, Excel/CSV ledgers), reads every page, extracts invoice fields with an LLM that must quote its evidence, checks the arithmetic and duplicates with deterministic rules, and puts anything doubtful in front of a reviewer with the source page beside the fields.

The distinctive mechanism is that nothing is taken on trust: every value carries the exact text it came from, and the sums are recomputed by the server, not the model.

## Surfaces

Inbox (upload and live progress), Documents (filterable list), Review workspace (page image, fields, reconciliation tape, issues), Search, Overview (throughput and backlog), Login.

## Constraints

- Money is shown exactly as the API's decimal strings; the browser never does money arithmetic.
- Document text is untrusted: no HTML injection anywhere; search highlights come as marker characters.
- Same-origin behind Caddy; session cookie plus an in-memory CSRF token; strict nonce CSP.
- WCAG AA contrast, visible keyboard focus, `prefers-reduced-motion` respected, the review screen stacks on narrow widths.
- Errors state the fix ("Page 3 couldn't be read: the file is damaged. Re-upload the original.").

## Platform

web

## Stack

Next.js (App Router, standalone output), TypeScript, TanStack Query, npm (pnpm is not installed on the build machine). Decided in `script.md` §11.

## Voice

Plain, specific, sentence case; the vocabulary of accounts payable (invoice, supplier, subtotal, tax, total, ledger) rather than system terms *(assumed)*.
