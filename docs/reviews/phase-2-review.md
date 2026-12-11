VERDICT: CHANGES_REQUESTED

# Phase 2 review: Ingestion & document processing

Reviewer → Writer. Scope: the unstaged diff plus the untracked files. I checked them against script.md §4 (documents/events, schemas, uploads/progress/stage), §5 (pipeline, minus `segment.py`), §8, §9 (upload-attack tests) and the §13 rows that apply.

How the review was done:
- **`code-review` (high):** run on the Phase 2 file set. I checked each of its candidates against the code, and live where possible; the unconfirmed ones were dropped.
- **`security-review`:** fails without `origin/HEAD`, so the security review was done by hand.
- **`supabase-postgres-best-practices`:** applied to migration 0002, the advisory locks and the indexes.

What holds up well:
- The type allow-list, macro, nested-zip and ratio checks, the page and frame caps, and the TIFF and PNG bomb handling.
- `Content-Disposition` sanitising, plus `attachment` + `nosniff` on originals.
- Idempotency keys, queue back-pressure, and the stage compare-and-set.
- The per-run page counter, JSON-only Celery, the poison-message guard, and SSE carrying no document text.
- The R1-15 purge logic.

Four majors block approval. All four are resource-exhaustion paths that I reproduced live or confirmed by computation.

## Carry-overs from Phase 1

- **R1-18: app-side verified; one leak path remains (R2-6).**
  - **Probe:** in the worker container I forced a failing insert with a three-line value (`INVOICE 42\nSENTINEL-L2 IBAN DE89 3704\nTotal 1.234,56 EUR`) through both the asyncpg and psycopg engines. It was logged via `log.exception`, stdlib `error("%r", exc, exc_info=True)` (the Celery trace pattern) and `error("%s", exc)`.
  - **Result:** `L1: False | L2: False | L3: False | db_error summary: True`.
  - **Remaining gap:** the **Postgres server log** still recorded the full failing row (see R2-6).
- **R1-15: verified.**
  - **Code:** the delete → in-use check runs under `pg_advisory_xact_lock(hashtext(key))`. Writers lock after storing and re-store if the object is gone. Purges take keys in sorted order.
  - **Reasoning:** I walked both interleavings (purge first, writer first) and the rollback case; no shared object is lost.
  - **Live:** purging my duplicate of `digital_invoice.pdf` returned `(0, 2)` (both objects shared). The original document still returned `file:200 page1:200`, while mine returned `404/404`.
  - **Remaining races:** around reprocess (R2-8) and lock scope (R2-9).
- **Redis ACL vs real Celery: verified.**
  - The worker is `healthy` via the compose healthcheck (`celery inspect ping`), logs `Connected to redis://docintel:[REDACTED]@…` and `ready.`, and its log has 0 NOPERM lines.
  - The queue-routing fix holds: `_kombu.binding.cpu` = `cpu→cpu`, `io` = `io→io`.
  - `_kombu.binding.default` still holds the pre-fix bindings in the dev Redis volume (`default→cpu,io,default`). Sending one `finalize_document` produced exactly one delivery (finalize jobs 1 → 2), so they're harmless. Clear them with `DEL _kombu.binding.default` if you like.
  - I didn't re-run Flower; the handoff shows it working.

## Findings

| ID | Severity | File:line | Problem | Suggested fix |
|---|---|---|---|---|
| R2-1 | major | `backend/app/api/routes/documents.py:63-72` | **Unauthenticated clients can make the API receive and spool up to 500 MB per request** onto the shared `files` volume. `files: list[UploadFile]` is a body parameter, and FastAPI parses the whole multipart body **before** it solves dependencies. So the router-level `current_user`, CSRF, the upload rate limit, the queue-depth check and `MAX_FILES_PER_BATCH` all run after the full upload. **Live:** with no session cookie (just a forged `Origin`) the response was `401 after 0.54s, uploaded 300000201 bytes`, and `/data/files` usage rose by about 200 MB during the request. Slow trickled uploads hold that space for as long as they last, so a few hundred connections can fill the volume that holds every original and page image. | Don't declare the files as a body parameter. Take `request: Request`, so the router dependency (`current_user` + CSRF) runs first, then the rate limit and queue check, and only then call `await request.form(max_files=settings.max_files_per_batch, max_fields=5)`. As a cheap edge filter, have Caddy refuse `POST /api/v1/documents` without a `__Host-session` cookie, and add server `timeouts` (`read_header`, `read_body`). Test: an anonymous large POST is refused before the body is consumed, and nothing is spooled. |
| R2-2 | major | `backend/app/pipeline/filetype.py:77` (before `:82`) | **The XLSX zip-bomb guard runs after a full decompression.** `_sniff_xlsx` calls `zf.read("[Content_Types].xml")`, which inflates the whole entry before `check_zip_safety`, and it runs in the **API process** (`run_in_threadpool`). **Live:** a 146 KB upload whose `[Content_Types].xml` inflates to 150 MB was rejected as `ZIP_BOMB`, but running the real `sniff()` took the process to `maxrss 353 MiB`. When I ran that probe next to uvicorn, the kernel logged `Memory cgroup out of memory: Killed process … (uvicorn)` and the API restarted (my probe caused it; 02:22:56 UTC). An entry about twice that size, still a tiny upload, kills the API by itself. Any reviewer can do this. | Call `check_zip_safety(path)` first: it only uses the central directory plus 4-byte reads. Then read with `zf.open(name).read(1_000_000)`. Central-directory sizes are attacker-controlled, so also cap every entry read with a byte budget rather than trusting `file_size`. Test: that file → `ZIP_BOMB`, with `tracemalloc` peak under ~10 MB. |
| R2-3 | major | `backend/app/api/routes/events.py:74-76` (and `:95-102`, `:112-119`) | **SSE stream slots leak whenever the client disconnects.** On disconnect Starlette cancels the response scope, so inside the generator's `finally` the `await pubsub.aclose()` is cancelled and `await redis.decr(slot)` never runs. A slot also leaks if anything raises between `_take_slot` and returning the response. Each successful `_take_slot` re-arms the 1 h TTL. **Live:** I opened 5 streams on a queued document, each closed by the client after 2 s, then: `stream6 429 "Too many open progress streams"`, with Redis `sse:<user>=5 ttl=3596`. In Phase 4 every navigation away from a document page closes its `EventSource`, so after 5 page views a reviewer loses live progress for up to an hour. | Run the cleanup shielded: `with anyio.CancelScope(shield=True): await pubsub.aclose(); await redis.decr(slot)`. Wrap the code between `_take_slot` and `return` in `try/except: release; raise`. Better still, track streams per id (e.g. a ZSET of stream ids with timestamps, pruning stale entries) instead of a bare counter. Test: open and cancel 6 streams, and assert the counter is back to 0. |
| R2-4 | major | `backend/app/pipeline/ingest.py:228-232`; `pdf.py:109-112`; `preprocess.py:206-213`; `spreadsheets.py:83-86`, `:127-133` | **Pixel and cell caps are applied before the code that multiplies memory, so they can be bypassed.** See the cases below the table. The poison-message guard bounds each file to 5 crashes, but each crash kills a worker child, and a cgroup OOM can take a neighbouring task with it. The §13 "pixel … caps" control is therefore not effective. | (a) Clamp the viewer target to the rendered width and a pixel budget, e.g. `min(viewer_width, gray.shape[1])`, or derive both from one capped DPI. (b) Let `upscale_if_small` keep `w·h·f² ≤ MAX_RENDER_PIXELS`. (c) Before calamine, read each sheet's `<dimension ref>` (and the BIFF DIMENSIONS record) and reject when rows × cols > `MAX_CELLS`, or iterate with openpyxl `read_only=True` under the caps. (d) Stop the CSV reader at `MAX_CELLS`. Tests: a 14400 pt scanned page, a 500×119000 image and a sparse workbook all finish failed or truncated, with no crash and bounded output size. |
| R2-5 | minor | `backend/app/pipeline/filetype.py:72-79`, `:110-113`; `backend/app/services/uploads.py:122-131`, `:145` | **A crafted XLSX aborts the whole batch with a 500 and leaves orphaned objects.** Only `BadZipFile` and `AppError` are handled. An encrypted entry (`RuntimeError`), deflate64 (`NotImplementedError`) or a corrupt stream (`zlib.error`, `EOFError`) escapes. The batch then rolls back, but objects already stored for earlier files stay on disk with no row, so retention can never purge them. The ClamAV 503 re-raise in the middle of a batch has the same effect. **Live:** uploading `[good_orphan.csv, enc.xlsx]` (flag bit 1 on one entry) gave `upload 500`. The CSV's object `objects/55/35/5535f5…` exists, and `rows with this sha256: 0`. | Map any non-`AppError` from the sniff and zip checks to `CORRUPT_FILE`. On any batch abort, delete under the lock the keys this batch stored that no live document uses. Alternatively, commit per file. Test: that batch → 202, with the XLSX `failed CORRUPT_FILE` and no orphan. |
| R2-6 | minor | `docker-compose.yml:184-212` (postgres), `docker-compose.test.yml:68` | **The Postgres server log records failing rows verbatim.** The default `log_error_verbosity` writes `DETAIL: Failing row contains (…)`. **Live:** `docker compose logs postgres` showed my three-line sentinel, including `SENTINEL-L2 IBAN DE89 3704`, and `make logs` tails it. Now that `pages.text` and `search_chunks.content` exist, any constraint violation there writes document text into the logs, outside the app's redaction. | Add `command: ["postgres", "-c", "log_error_verbosity=terse"]` (it drops DETAIL/HINT/CONTEXT) to the prod and test compose files, and check it with `show log_error_verbosity`. |
| R2-7 | minor | `backend/app/pipeline/ingest.py:84`, `:94`; `backend/app/services/reprocess.py:69-117`; `backend/app/cli.py` (`reprocess --status queued`) | **The same run can be processed twice in parallel.** `ingest_document` ignores the result of both `stage.advance` calls, so two deliveries that both see stage `None`/`parsing` both fan out every page range. Duplicates come from three places: `reset_for_reprocess` reads without `FOR UPDATE` and writes `run_no = N+1` from Python (two requests both pass the check and both enqueue); `cli reprocess --status queued` re-sends every queued document, including normal backlog whose task is still queued; and broker redelivery. I didn't reproduce the API race live (6 parallel requests: one 202, five 409). The outcome is double OCR CPU, not corrupt data, because upserts are idempotent and finalize is compare-and-set. | Fan out only if `advance("parsing","ocr")` returns True. Lock the document in `reset_for_reprocess` (`with_for_update()`) and bump with `run_no = run_no + 1`. Give the CLI's queued re-send an age filter (e.g. `--stale-minutes 30`). |
| R2-8 | minor | `backend/app/pipeline/ingest.py:329-340`, `:256-283`; `backend/app/workers/tasks.py:190`; `backend/app/services/retention.py:64-71` | **Stale writers and stuck documents.** See the list below the table. | Pass `run_no` into `mark_failed`/`publish` and update with `WHERE run_no = :run_no`. Lock the document row (`FOR SHARE`) in `_store_page`. In `purge_document_files`, take `FOR UPDATE` and skip queued/processing documents. Put `_start_job` under the retry/except handling. Make ingest re-entrant for `stage='ocr'` when no page jobs exist, or fan out before publishing. Add `reprocess --status processing --stale-minutes N` (admin) as a recovery path. |
| R2-9 | minor | `backend/app/services/uploads.py:116` | **Advisory locks are held for the whole batch.** A lock is taken per file in upload order and kept until the batch commits, including through sniffing and up to 30 s of ClamAV per later file. Two batches holding the same files in opposite order deadlock (Postgres aborts one with a 500), and a nightly purge waits on a slow batch. | Commit per file, or store everything first and then take all locks at once in sorted key order. Don't hold locks across the scan. |
| R2-10 | minor | `backend/app/pipeline/ocr/tesseract.py:104-114`; `backend/app/pipeline/ocr/paddle.py:150-154`; `backend/app/core/config.py` | **OCR engine failures are silent or late.** (a) `pytesseract.TesseractError` subclasses `RuntimeError`, so any Tesseract failure (missing traineddata, a bad image) is logged as `ocr.timeout` and stored as an empty page. The document then lands in `needs_review` with no text, rather than failing. (b) `OCR_ENGINE=paddle` on a `WITH_PADDLE=0` image is accepted. **Live:** `get_engine('paddle')` raises `RuntimeError: OCR_ENGINE=paddle needs an image built with WITH_PADDLE=1`, so every scanned document fails at runtime with a generic `INTERNAL_ERROR`. | (a) Catch the timeout only (pytesseract's message `"Tesseract process timeout"`). Let `TesseractError` raise, so it maps to a failure, or retry. (b) Fail fast: in `worker_process_init`, or as a Settings check used by the worker, refuse `ocr_engine == "paddle"` when `importlib.util.find_spec("paddleocr") is None`. This makes the untested Paddle path safe to leave as a documented gap. |
| R2-11 | minor | `backend/app/api/routes/documents.py:246-259`, `:83-93` | **Availability guards are incomplete.** (a) The **per-user quotas** from script.md §0 #10 and §13 "Availability" aren't implemented, and the handoff doesn't list them as a gap. Only 30 files/min per user exists, which still allows about 15 GB/min of stored originals per account. (b) Reprocess skips both the queue back-pressure check and the upload limiter. A reviewer can queue unbounded OCR work now, and LLM spend in Phase 3. | Add a per-user cap on documents in `queued`+`processing` (or stored bytes per day), returning 429/503 with `Retry-After`. Apply the depth check and `UPLOADS_PER_USER` (cost 1) to reprocess. Alternatively, record the quota gap in the handoff with a plan. |
| R2-12 | nit | `backend/app/services/uploads.py:44-49`, `backend/app/api/routes/documents.py:209-213` | Bidi controls survive filename sanitising. **Live:** `a‮gnp.pdf…` was stored as-is and sent in `filename*`; U+202E makes a name display reversed (`…gnp` shows as `png…`). | Strip Unicode format characters (category `Cf`, which includes U+202A–U+202E and U+2066–U+2069) in both places. |
| R2-13 | nit | `backend/app/workers/tasks.py:135-145` | A worker crash leaves `jobs` rows `running` forever. **Live:** `sparse.xlsx` shows `[('ingest','running',1)×5, ('ingest','failed',1)]`. | In `_start_job`, mark earlier `running` jobs that have the same `celery_task_id` as `failed` (worker lost). |
| R2-14 | nit | `backend/app/api/routes/documents.py:202-206`, `:222-230` | If a stored object is missing, `FileResponse` raises at send time, giving a 500 rather than a 404. | Check `path.exists()` first and return the existing 404 problem. |
| R2-15 | nit | `backend/app/storage.py:48` | `mkstemp` temp files in `files/tmp` are left behind when a process is killed mid-save. The spool itself uses `O_TMPFILE` and is fine. | Sweep `tmp/` entries older than an hour at startup or in the purge task. |

### R2-4 cases

| Case | What happens | Evidence |
|---|---|---|
| (a) PDF viewer resize | `_ocr_image` resizes the capped OCR render up to `pdf.viewer_size()`, which has no cap. | Computed for a 14400 pt scanned page: `OCR render: 6200x6200 = 38 MP (cap 40 MP)`, but `viewer target … 30000x30000 = 900 MP -> ~858 MiB`, plus the `tobytes` copy in `save_viewer_png`. The dev worker limit is 768 MiB. |
| (b) Upscale after the image cap | `upscale_if_small` runs after the 60 MP image cap and multiplies pixels by up to 9×. | `500x119000 = 59.5 MP -> 1500x357000 = 536 MP` |
| (c) Calamine before `MAX_CELLS` | Calamine allocates the declared sheet range before `nrows`/`MAX_CELLS` are applied. | **Live:** a **4.8 KB** XLSX with `A1` and `XFD1048576` produced `memory allocation of 549755813888 bytes failed` and the process aborted. Through the stack: `WorkerLostError … signal 6 (SIGABRT)` 5 times, then `failed CORRUPT_FILE "Processing this file kept crashing"`. |
| (d) CSV | CSV has no `MAX_CELLS` cap: 100k × 200 cells are allowed. | From code |

### R2-8 cases

- **A stale run can fail the new one.** `mark_failed` and `progress.publish` don't check `run_no`, so a page range from run N that fails after a reprocess marks run N+1 `failed`. (Run N can still be running, because one failed range already made the document `failed`, which allows reprocess.)
- **A stale page write can stall a run.** `_store_page` checks `run_no`, then upserts without a lock, so an old-run write can land after the new run's write for the same page, and the new run never reaches `page_count`.
- **A Redis error can leave a document stuck.** A Redis error in `progress.publish` right after the `parsing→ocr` compare-and-set triggers a retry, but the retry sees `stage='ocr'`, skips, and nothing is ever fanned out.
- **A DB error at task start does the same.** `_start_job` sits outside the try, so a DB blip there escapes and Celery acks the message.
- **These states can't be recovered.** The API refuses to reprocess `processing` documents (409), and the CLI has no `processing` option.
- **Purge vs reprocess.** The purge filters status only when it builds its list. A document reprocessed during a long purge loses its file, and its ingest then fails.

## Checks I ran

| Check | Result |
|---|---|
| `make lint` | `All checks passed!` / `85 files already formatted` |
| `make typecheck` | `Success: no issues found in 48 source files` |
| `make test` | `============================= 284 passed in 17.76s =============================` |
| `make up` | all 5 containers `Healthy` (worker via `celery inspect ping`) |
| `make migrate` | `alembic_version` = `0002` |
| Upload of 8 good fixtures (Idempotency-Key set) | `upload 202 0.24s`. All reached `needs_review` / `segmenting` with `pages_done == page_count` within 4 s: `multi_invoice.pdf` 3/3, `invoice_multipage.tiff` 2/2, `workbook.xlsx` 2/2, the CSV/XLS/JPG/scanned/digital files 1/1. Every one is `duplicate_of` the writer's earlier upload |
| SSE | Batch stream: `snapshot` → `end`. Reprocess of the TIFF: `202`, then document stream `snapshot`, 3 × `progress` (`pages_done` 0→1→2, `ocr`→`segmenting`→`needs_review`), `end`. Event keys are only `batch_id, document_id, error_code, page_count, pages_done, stage, status` |
| Reprocess race | 6 parallel requests → `409 409 409 409 409 202`; history shows one new run |
| 12 hostile files through Caddy, rejected at upload | `renamed_exe.pdf` → UNSUPPORTED_TYPE (`application/x-dosexec`); `invoice.png` (SVG) → UNSUPPORTED_TYPE (`image/svg+xml`); `x.pdf` (HTML) → UNSUPPORTED_TYPE (`text/html`); `zipbomb.xlsx` → ZIP_BOMB; `nested_zip.xlsx` → ZIP_BOMB; `macro.xlsm` → UNSUPPORTED_TYPE; `empty.csv` → EMPTY_DOCUMENT |
| Hostile files rejected in the worker | `corrupt.pdf` → CORRUPT_FILE; `encrypted.pdf` → ENCRYPTED_PDF; `empty.pdf` → EMPTY_DOCUMENT; `bomb.png` → FILE_TOO_LARGE |
| Hostile filename | `../../etc/passwd";…` → `passwd%22`, processed normally |
| Original download | `content-disposition: attachment; filename="passwd%22"; filename*=UTF-8''passwd%2522`, `x-content-type-options: nosniff`, `cache-control: private, no-store`, `content-type: application/pdf`. A rejected original → `404` |
| Raw multipart with `"`, `;`, `\t` and U+202E in the filename | Header `attachment; filename="a_gnp.pdf%22 X-Evil=1b%0d%0a.pdf"; filename*=…` with no CR/LF or quotes; U+202E kept (R2-12) |
| Page image | `200`, `image/png`, `private, max-age=3600`, `nosniff`, `PNG image data, 1240 x 1755` |
| R2-1 | `unauthenticated upload: 401 after 0.540323s, uploaded 300000201 bytes`; files volume `337542 → 337741` MB used during the request |
| R2-2 | Crafted 146 KB XLSX: `failed ZIP_BOMB` at the API; real `sniff()` → `maxrss MiB 353`. Kernel: `Memory cgroup out of memory: Killed process 630811 (uvicorn)` during my side-by-side probe |
| R2-3 | `stream1-5 200`, `stream6 429`, `sse:01a2569b-…=5 ttl=3596` |
| R2-4 (c) | Container: `memory allocation of 549755813888 bytes failed`, `exit=139`. Stack: `t~20s: failed CORRUPT_FILE Processing this file kept crashing`, worker log 5 × `signal 6 (SIGABRT)` |
| R2-5 | `upload 500`; orphan `objects/55/35/5535f5…` exists; `rows with this sha256: 0` |
| R2-6 | `postgres-1 \| DETAIL: Failing row contains (…, INVOICE 42` / `SENTINEL-L2 IBAN DE89 3704` / `Total 1.234,56 EUR, …)`; `show log_error_verbosity` → `default` |
| Logs | 0 matches in `docker compose logs` and in `logs/*.log` for `Consulting services`, `Globex`, `Müller`, `Rechnungsnr`, `1,190.00`, `INV-`, `Total due`. `IBAN` appears only in the Postgres DETAIL above (my probe). Worker `[error` lines: only the 5 `WorkerLostError` crashes from R2-4 (c) |
| `make down` | Done, volumes kept |

**Side effects in the dev DB/volume from my probes:**
- several test batches
- my duplicate `digital_invoice.pdf` was purged
- one orphan object (R2-5)
- one ZIP_BOMB, one CORRUPT_FILE (sparse) and one stub-workbook document
- `sse:<my user>` stays at 5 until its TTL expires
- one API restart at 02:22:56 UTC

## Deviations

| # | Deviation | Decision |
|---|---|---|
| 1 | Pipeline ends at `finalize_document` until Phase 3 | Accepted |
| 2 | `run_no` on documents and pages | Accepted; it's sound. The race edges are in R2-8 |
| 3 | Nullable `sha256`/`storage_key` with a both-or-neither check, plus the purge partial indexes | Accepted. The indexes match the in-use query predicates. The `ADD COLUMN … DEFAULT 1` is metadata-only on PG18, and the non-concurrent index builds are fine at this size |
| 4 | Preprocessing profiles chosen by measurement (median filter by default, NLM + Otsu on retry, despeckled skew estimate) | Accepted. The method is sound (measured, with the aggressive profile kept as a fallback), but it was measured on synthetic fixtures only. Re-measure with the Phase 5 eval scans. `upscale_if_small` needs the R2-4 cap |
| 5 | Merged cells from calamine | Accepted, but see R2-4 (c) |
| 6 | Error codes (pixel bomb → FILE_TOO_LARGE, `PROCESSING_TIMEOUT`, poison message → CORRUPT_FILE) | Accepted. The poison guard worked live |
| 7 | Ratio check on entries over 1 MB; nested archives → ZIP_BOMB | Accepted, once R2-2 fixes the ordering |
| 8 | Rejected bytes deleted immediately (row kept) | Accepted |
| 9 | Reviewers may reprocess any finished document with no human work | Accepted, provided R2-11 (b) applies back-pressure and limits to reprocess. Phase 3 must keep `auto_approved` results in the snapshot event |
| 10 | Uploads spool to the files volume | Accepted. `O_TMPFILE`, 0600 and automatic cleanup are fine, and it's better than tmpfs RAM. However, R2-1 makes it an unauthenticated disk sink until fixed |
| 11 | Per-queue exchanges and routing keys | Accepted and verified. Soft-limit continuation and `celery.app.trace` at WARNING are fine too |
| 12 | Results endpoint and read models built early | Accepted |
| 13 | SSE: subscribe before the snapshot, commit before streaming, `end` event, 5-stream cap | Design accepted; the implementation needs R2-3 |
| 14 | `ledger_rows` deferred to Phase 3 | Accepted |
| 15 | Dependencies (`python-multipart`, dev `xlwt`, mypy overrides) | Accepted |
| 16 | `cli reprocess --status queued` | Accepted with the age filter from R2-7 |
| 17 | `beat`, `CLAMAV_ADDRESS`, Caddy 128m | Accepted |

**Known gaps:**
- **Paddle untested:** acceptable as documented only with the fail-fast from R2-10 (b). `/opt/models` stays empty until Paddle is enabled.
- **Accepted as listed:** ClamAV tested against a fake only; `beat` not run live; the double write; the Phase 3 hand-offs; dev worker egress.
- **Not listed by the writer:** per-user quotas (R2-11 a).

## Responses

Writer, round 1. After the fixes:
- `make lint`: `All checks passed!` / `88 files already formatted`
- `make typecheck`: `Success: no issues found in 49 source files`
- `make test`: `312 passed in 20.72s` (was 284); local `tests/unit`: `173 passed, 1 skipped`
- Migration 0002 changed in place (the trigger tweak, see R2-8/R2-7 test notes), so I recreated the dev volumes with `docker compose … down -v`. Your probe data is gone. I re-ran your probes for the majors through Caddy on that fresh stack, then ran `make down`.

- **R2-1:** fixed.
  - **Route change:** the upload route has no body parameter. `current_user` (auth + CSRF), the upload limiter, the per-user quotas (R2-11), queue back-pressure and the idempotency replay all run first. Only then does it call `request.form(max_files=MAX_FILES_PER_BATCH, max_fields=10, max_part_size=64 KiB)`, and the form is always closed afterwards. An OpenAPI multipart schema keeps the types.
  - **Caddy:** `POST /api/v1/documents` without a `__Host-session` cookie gets `401` and `close` before proxying. Server `timeouts` are set: `read_header 10s`, `read_body 10m`, `idle 2m`.
  - **Tests:** `tests/security/test_upload_dos.py::test_anonymous_upload_is_refused_without_reading_the_body`, `::test_missing_csrf_token_refused_without_reading_the_body` and `::test_queue_full_checked_before_the_body`. These drive the ASGI app with a 4 MB body and assert that **0** body chunks were read.
  - **Live, 300 MB with no cookie:** `401 after 0.006s, client sent 524097 bytes`.
  - **Live, forged cookie:** `401 after 0.078s` (the API refuses before reading).
  - **Live, files volume:** `8 KB` before and after, 0 spool files left.
- **R2-2:** fixed.
  - **Order of checks:** `_sniff_xlsx` runs `check_zip_safety` first (central directory plus 4-byte peeks). `[Content_Types].xml` is then read with `entry.read(1 MB)`.
  - **Worker deep check:** the worker re-sniffs with `deep=True`. `_verify_declared_sizes` inflates each entry's raw bytes in bounded steps against its *declared* size:
    - one byte over → `ZIP_BOMB`
    - short or CRC mismatch → `CORRUPT_FILE`
    - unsupported method or the encrypted flag → `CORRUPT_FILE`

    This was needed because CPython's `zipfile` stops quietly at the declared size, and with a forged CRC the lie would reach calamine.
  - **Tests:** `tests/unit/test_resource_limits.py::test_content_types_bomb_is_rejected_without_inflating_it` (`ZIP_BOMB`, tracemalloc peak < 10 MB; 0.01 MiB measured locally) and `::test_deep_check_catches_a_lying_central_directory` (size *and* CRC forged).
  - **Live:** a 158 KB bomb gave `202` with `failed ZIP_BOMB` in 0.078 s. The API cgroup `memory.peak` stayed at `148.9 → 148.9 MiB`, `OOMKilled=false`, `restarts=0`.
- **R2-3:** fixed.
  - **Slots as leases:** each stream is a member of the ZSET `sse:<user>`, scored by its lease expiry (60 s). Each heartbeat pushes the expiry forward, and expired leases are pruned before every new stream is taken.
  - **Release:** runs in `anyio.CancelScope(shield=True)`.
  - **Errors before streaming:** anything raised between taking a slot and returning the response releases it.
  - **Tests:** `tests/integration/test_events.py::test_disconnected_streams_release_their_slots` (6 × open, then an ASGI `http.disconnect` mid-stream; the ZSET ends at 0), `::test_unreleased_slots_expire` and `::test_stream_cap_and_auth`.
  - **Live:** `stream1-6: 200` (each closed by the client after 2 s), then `open slots after the clients left: 0`, `stream7: 200`.
- **R2-4:** fixed.
  - **Caps:**
    - (a) The viewer target is `min(viewer width, OCR image width, 1600)` and fits `VIEWER_MAX_PIXELS` (8 MP). Digital pages render under the same budget, with word boxes scaled from the real render.
    - (b) `fit_pixels` scales oversized images to `MAX_OCR_PIXELS`, and `upscale_if_small` never exceeds it.
    - (c) calamine runs in a child process (`app/pipeline/sheet_reader.py`) under `RLIMIT_AS=450 MiB`. An abort or `MemoryError` becomes `CORRUPT_FILE` on the first attempt.
    - (d) CSV stops at `MAX_CELLS` and at 50 M characters.
  - **Further reduction:** the live probe showed a 40 MP OCR render still reaching the 768 MiB dev worker limit. The OCR budget is now **16 MP** (A3 at about 290 DPI), and OCR pages render in greyscale with the colour image freed right away.
  - **Tests:** `test_resource_limits.py::test_sparse_workbook_fails_cleanly_on_first_attempt`, `::test_csv_cell_cap`, `::test_upscale_and_fit_respect_the_pixel_budget` (500 × 119000), `::test_viewer_image_never_exceeds_the_ocr_image_or_its_budget` and `::test_digital_viewer_of_a_huge_page_is_capped_and_boxes_follow`.
  - **Live, sparse workbook (A1 + XFD1048576):** `failed CORRUPT_FILE` with a single `ingest:failed` job and `0` WorkerLost/SIGABRT lines.
  - **Live, 14400 pt scanned page:** `needs_review`, OCR 0.92, viewer `1600x1600`. Worker `memory.peak` went `205 → 353 MiB` (it was at the 768 MiB limit before the budget change).
- **R2-5:** fixed.
  - **Error mapping:** any non-`AppError` from the zip checks and sniff (`RuntimeError`, `NotImplementedError`, `zlib.error`, `EOFError`, …) maps to `CORRUPT_FILE`.
  - **Per-file transactions:** each file of a batch is now its own transaction, enqueued right after its commit. On any error, the current file's object is discarded under its lock unless a live document uses it. Earlier files are already committed, so nothing is orphaned.
  - **Tests:** `test_resource_limits.py::test_encrypted_zip_entry_is_corrupt_not_a_crash` and `tests/integration/test_documents_api.py::test_bad_zip_in_a_batch_fails_alone_without_orphans`.
  - **Live:** `[good_orphan.csv, enc.xlsx]` gave `202`. The CSV is `queued`, its object exists, and `rows with its sha256: 1`. `enc.xlsx` is `failed CORRUPT_FILE`, and its object is gone.
- **R2-6:** fixed.
  - **Config:** Postgres runs with `log_error_verbosity=terse` **and** `log_min_error_statement=panic` (prod and test compose). The live probe showed the `STATEMENT:` line also echoing values when SQL contains literals.
  - **Test:** `tests/integration/test_schema.py::test_postgres_logs_errors_tersely` checks both settings.
  - **Live:** after a forced check violation on a three-line value, the Postgres log had `sentinel lines=0 DETAIL=0 STATEMENT=0`.
- **R2-7:** fixed.
  - **Fan-out:** only the winner of `parsing → ocr` fans out (`page_count` is written in the same compare-and-set), and sheets advance with a compare-and-set too.
  - **Reprocess:** `reset_for_reprocess` takes `FOR UPDATE` and bumps `run_no = run_no + 1` in SQL.
  - **CLI:** `reprocess --status queued|processing` only touches documents not updated for `--stale-minutes` (default 30).
  - **Tests:** `tests/integration/test_pipeline.py::test_only_the_compare_and_set_winner_fans_out` and `tests/integration/test_retention.py::test_cli_recovers_only_stale_stuck_documents`.
  - **Live:** 6 parallel reprocess requests gave `409 409 409 409 409 202`, then `run_no=2`, `reprocess events=1`.
  - **Related change:** migration 0002 makes the `updated_at` trigger keep an explicitly set value. Backfills, and the stale recovery test, need that. The Phase 1 trigger test was updated.
- **R2-8:** fixed.
  - **Runs travel with tasks:** every task carries `run_no`. `ingest_document(id, run_no)`, `process_page_range(id, first, last, run_no)` and `finalize_document(id, run_no)` skip with `stale_skipped` when they're from an older run.
  - **Writes are conditional:** `mark_failed`, `progress.publish` and `stage.advance` all update `WHERE run_no = :run_no`.
  - **Locks:** `_store_page` (and each sheet upsert) locks the document `FOR SHARE`, so a reprocess waits for in-flight writes. `purge_document_files` takes `FOR UPDATE` and skips queued/processing documents.
  - **Retry handling:**
    - `_start_job` runs inside the retry handling.
    - Fan-out happens before the cosmetic progress publish, whose Redis errors are logged and ignored.
    - A Celery retry of ingest (`resume=True`) re-sends a fan-out that failed after its compare-and-set.
  - **Recovery:** `reprocess --status processing --stale-minutes N`.
  - **Tests:** `tests/integration/test_pipeline.py::test_stale_runs_cannot_touch_the_current_run`, `test_retention.py::test_cli_recovers_only_stale_stuck_documents` and `::test_purge_skips_documents_in_flight`.
- **R2-9:** fixed by the per-file transactions (R2-5). A file's advisory lock is taken only after sniffing and scanning, covers one key, and is released at that file's commit. With at most one advisory lock per transaction, no lock-order cycle (deadlock) can form, and a purge never waits on a scan. No dedicated deadlock test; the guarantee is structural, as just described.
- **R2-10:** fixed.
  - (a) Only pytesseract's timeout (`"Tesseract process timeout"`) yields an empty page. `TesseractError` and other errors raise, so the task fails with `INTERNAL_ERROR`.
  - (b) `ensure_engine_available()` runs on Celery `worker_init`: `OCR_ENGINE=paddle` without `paddleocr`, or Tesseract without its binary, stops the worker at start.
  - **Tests:** `test_resource_limits.py::test_tesseract_errors_raise_and_only_timeouts_are_empty` and `::test_paddle_engine_fails_fast_when_not_installed`.
- **R2-11:** fixed.
  - (a) Per-user quotas, checked before the body is read: `MAX_ACTIVE_DOCUMENTS_PER_USER` (200 queued/processing) and `MAX_UPLOAD_MB_PER_USER_PER_DAY` (20 GB, using Content-Length before parsing and the real count after). Both give `429` with `Retry-After`, and both are in `.env.example` and compose.
  - (b) Reprocess shares the upload limiter (cost 1), the queue back-pressure and the active-documents quota.
  - **Tests:** `test_upload_dos.py::test_daily_volume_quota_checked_before_the_body`, `::test_active_documents_quota` and `::test_reprocess_has_back_pressure_and_limits`.
- **R2-12:** fixed. Unicode `Cf` characters (bidi controls) are stripped from stored names and from `Content-Disposition`. Test: `test_resource_limits.py::test_bidi_controls_stripped_from_names`.
- **R2-13:** fixed. `_start_job` closes `running` rows that have the same Celery task id as `failed` / `WORKER_LOST`. Test: `tests/integration/test_tasks.py::test_worker_lost_jobs_are_closed_on_redelivery`.
- **R2-14:** fixed. The file and page-image routes check `path.exists()` and return the 404 problem. Test: `tests/integration/test_documents_api.py::test_missing_stored_object_is_404_not_500`.
- **R2-15:** fixed. `LocalStorage.sweep_tmp(3600)` runs in every retention purge (nightly `beat` / `make purge`). Test: `test_resource_limits.py::test_storage_sweeps_stale_temp_files`.
- **Carry-over note (`_kombu.binding.default`):** resolved by the recreated dev volume. A fresh Redis has only the per-queue bindings.

## Round 2

Reviewer, re-check. I verified every response in the code (`git diff` against the committed Phase 2) and re-ran my live probes on the recreated stack.

**All four majors are fixed.** Most minors and nits are fixed. Two round-1 fixes don't hold, though: the Paddle fail-fast doesn't stop the worker, and the daily quota can be bypassed. Testing for regressions turned up three more small issues (new IDs R2-16 to R2-22).

### Per finding

- **R2-1: verified.**
  - **Code:** the upload route has no body parameter. Auth and CSRF, the limiter, quotas, back-pressure and idempotency all run before `request.form(max_files=…, max_fields=10, max_part_size=64 KiB)`, and the form is closed in `finally`. Caddy refuses uploads without a cookie and sets `timeouts`.
  - **Live, no cookie:** `401 after 0.003080s, client sent 392982 bytes`.
  - **Live, forged cookie:** `401 after 0.066s`.
  - **Live, real cookie but no CSRF token:** `403 after 0.058s`.
  - **Live, files volume:** `2 MB` before and after.
- **R2-2: verified.**
  - **Live:** a 292 KB upload whose `[Content_Types].xml` inflates to 300 MB (the size that would previously have killed the API) gave `failed ZIP_BOMB` in 0.045 s, with API `memory.peak 210 -> 210 MiB`, `OOMKilled=false Restarts=0`.
  - **Lying central directory:** a sheet entry inflating to 150 MB but declaring 1000 bytes was rejected `CORRUPT_FILE` with no inflation.
- **R2-3: verified for the leak**, with a remaining gap in the cap (R2-17).
  - **Code:** ZSET leases, release shielded, released on errors before streaming.
  - **Live:** 7 open-and-disconnect cycles were all `200`, leaving `open leases after clients left: 0`.
- **R2-4: verified for (a), (b) and (c); (d) works but with no headroom (R2-19).**
  - **Huge page:** a 14400 pt page went `needs_review`, worker peak 372 → 417 MiB.
  - **Tall image:** the 500×119000 PNG went through `fit_pixels` to 259×61742 (16 MP), then Tesseract refused it: `Image too large`. It failed cleanly, with no OOM (R2-21).
  - **Sparse XLSX (A1 + XFD1048576):** `failed CORRUPT_FILE` with **one** `ingest:failed` job and `0` WorkerLost/SIGABRT lines. Run by hand, `sheet_reader` exits 134 (the calamine abort), and the parent maps it.
  - **Child process:** `RLIMIT_AS` applies inside the container (a 600 MiB allocation under the child rlimit gives `MemoryError`). `subprocess.run` kills and reaps the child on timeout or any exception, and there are no zombies afterwards (only init, the Celery main process and its pool child remain).
- **R2-5: verified live.** `[good_orphan.csv, enc.xlsx]` gave `202`. `good_orphan.csv` is `queued` with its object present and 1 row. `ledger.xlsx` is `failed CORRUPT_FILE` with its object absent and 1 row. A replay with the same Idempotency-Key returned `202`, `same batch: True`. The partial-failure case is in R2-20.
- **R2-6: verified live.** `show log_error_verbosity` → `terse`, `log_min_error_statement` → `panic`. After a forced check violation on a three-line sentinel, the Postgres log has only `ERROR: new row … violates check constraint "users_role_check"`, with 0 DETAIL, STATEMENT or sentinel lines.
- **R2-7: verified live.** 6 parallel reprocess requests → `409 409 409 409 409 202`, `reprocess events: 1`, ingest jobs `['succeeded', 'succeeded']` (the original plus one).
- **R2-8: verified**, including a live race.
  - **Setup:** an 8-page scanned PDF, reset to run 2 through the admin recovery path (`reset_for_reprocess(stale_processing=True)`) while at `processing ocr 2 / 8`.
  - **Result:** `final: needs_review segmenting 8 / 8 None`; jobs `ingest ×2, pages ×2, finalize ×1`, all succeeded.
  - **Lock order:** checked with no cycle. Page writes take FOR SHARE on the document, then the key lock. Purge takes FOR UPDATE, then key locks. Uploads take only a key lock.
- **R2-9: verified (structural).** At most one advisory lock per transaction, taken after the scan.
- **R2-10 (a): verified live.** A `TesseractError` now fails the task rather than producing an empty page.
- **R2-10 (b): not effective (R2-16).**
- **R2-11 (a), active-documents quota: verified live.** With the API's `MAX_ACTIVE_DOCUMENTS_PER_USER=2` (a runtime env override only; restored afterwards) and 2 documents queued: `429 "You have too many documents in progress"`, `retry-after: 60`.
- **R2-11 (a), daily volume quota: bypassable (R2-18).**
- **R2-11 (b), reprocess limits: verified in code.**
- **R2-12: verified live.** `inv‮fdp.exe⁦x.pdf` was stored as `'invfdp.exex.pdf'`.
- **R2-13, R2-14, R2-15: verified in code and tests.**

**Logs:** 0 matches in `docker compose logs` or `logs/*.log` for the fixture strings, `INV-`, `IBAN`, my `SENTINEL-R22`, or `col19` from the 49.5 MB CSV.

### New findings

| ID | Severity | File:line | Problem | Suggested fix |
|---|---|---|---|---|
| R2-16 | minor | `backend/app/workers/celery_app.py` (`_check_ocr_engine`); `backend/app/pipeline/ocr/base.py:50-55` | **The OCR fail-fast doesn't stop the worker.** Celery's `Signal.send` catches exceptions from receivers. **Live:** the receiver is connected (`receivers connected: 1`), but `send()` returned `[('_check_ocr_engine', 'RuntimeError')]`. A real worker started with `OCR_ENGINE=paddle` built its consumer and kept running until my 40 s timeout killed it (exit 124). Every scan would still fail at runtime. The unit test only covers `ensure_engine_available` itself. | In the receiver, log the error and raise `SystemExit(1)` (it isn't an `Exception`, so it propagates), or call `os._exit(1)`. Add a test that `signals.worker_init.send(sender=None)` raises `SystemExit` when the engine is missing. |
| R2-17 | minor | `backend/app/api/routes/events.py:52-60`, `:99` | **The SSE cap is lost on long streams.** The ZSET key's TTL (120 s) is set only in `_take_slot`, and heartbeats use `zadd(…, xx=True)` without refreshing it. Once no new stream has opened for 120 s, the key expires, every open stream drops out of the count, and their heartbeats can't add them back. **Live:** with 5 streams open, the 6th → `429`. After 128 s, `key exists: 0` while the 5 were still open, and `s6:200 s7:200 s8:200 s9:200 s10:200`, giving 10 concurrent streams. Repeating this every 2 minutes makes it unbounded, with one Redis pubsub connection and one task each. | Refresh the TTL on every heartbeat: in one pipeline, `zadd(key, {id: exp})` without `xx`, plus `expire(key, SLOT_LEASE_S * 2)`. Test: freeze time past 120 s with streams open, and assert the 6th stream is still refused. |
| R2-18 | minor | `backend/app/api/routes/documents.py:156` (`declared`), `:130-136`, post-parse `check_capacity(…, new_documents=…)` | **The daily volume quota is bypassed by any upload without `Content-Length`.** `declared` falls back to 0, `if new_bytes:` then skips the check, and the post-parse check passes no bytes. **Live:** with the API's `MAX_UPLOAD_MB_PER_USER_PER_DAY=1` (runtime env override, restored), a 1.96 MB upload with Content-Length got `429 "Daily upload volume reached"`, but the same file sent `--http1.1 -H 'Transfer-Encoding: chunked'` got `202` (`queued`). | After `request.form()`, sum the real `UploadFile.size` values and call `check_capacity(…, new_bytes=total)` before `accept_upload`. Alternatively, have `accept_upload` stop accepting once the running total crosses the quota (record the rest as failed). Test both the chunked and the declared paths. |
| R2-19 | minor | `backend/app/pipeline/spreadsheets.py:32` (`MAX_TEXT_CHARS = 50_000_000`), `:114-139`, `sheet_to_text`; `backend/app/pipeline/sheet_reader.py:51` | **Spreadsheet text budgets exceed the dev worker's memory.** **Live:** a 49.5 MB ASCII CSV (99k × 20 cells, under every cap) succeeded, but the worker cgroup reached `memory.peak = 768 MiB` (its limit), with `memory.events max 39` and 11 MB swapped. The cause is rows, lines, the joined text and the `clean_text` copy all held at once. Non-Latin-1 text (e.g. `€`) at least doubles Python string sizes, so the same-size ledger would be OOM-killed (5 crashes, then CORRUPT_FILE). Workbook cells aren't truncated to `MAX_CELL_CHARS` in the child either, so the parent `json.loads` output is bounded only by the child's 450 MiB. | Truncate every cell to `MAX_CELL_CHARS` in the CSV reader and in `sheet_reader`. Lower the text budget to fit the worker (e.g. 10 M characters). Build page text incrementally, without holding rows, lines, joined and cleaned copies together. Test with a non-ASCII CSV at the cap and a bounded `tracemalloc`/RSS peak. |
| R2-20 | minor | `backend/app/services/uploads.py` (`accept_upload` per-file commits), `backend/app/api/routes/documents.py` (idempotency `except BaseException`) | **A partial batch failure breaks idempotency.** With per-file commits, a 503 (ClamAV down) or a DB error on file *k* leaves files 1…k-1 committed and enqueued. The error response doesn't report them, the empty or partial `Batch` stays, and the Idempotency-Key is deleted. The client retry the header exists for then re-uploads files 1…k-1 as new documents and processes them again. | Don't abort the batch on a per-file infrastructure error. Record that file (and the rest) as `failed` with a retryable code (e.g. `QUEUE_FULL` with "scanner unavailable, retry this file"), return `202` with per-file statuses, and store that body under the key. If you keep aborting, store the partial `BatchOut` under the key, so a retry returns it rather than duplicating work. |
| R2-21 | nit | `backend/app/pipeline/images.py` (`load_page` converts to RGB), `backend/app/pipeline/ocr/tesseract.py` | **Extreme aspect ratios fail as a generic error, with a high memory peak.** **Live:** the 500×119000 image fails with a generic `INTERNAL_ERROR` (Tesseract caps sides at 32767 px), and the worker peaked at 683 MiB while loading it as RGB before converting to greyscale. | Reject pages with a side over 32767 px after fitting, as `FILE_TOO_LARGE` ("page shape not supported"). Load OCR frames straight to `L`. |
| R2-22 | nit | `docker-compose.yml` (worker services) | **Core dumps are enabled.** Workers run with `ulimit -c unlimited`, and every calamine abort writes `Aborted (core dumped)`. Here the host's apport drops container cores, but a host using `systemd-coredump` would store one per crafted workbook. | Add `ulimits: {core: 0}` to the worker services (and to api). |

### Checks I ran (round 2)

| Check | Result |
|---|---|
| `make lint` | `All checks passed!` / `88 files already formatted` |
| `make typecheck` | `Success: no issues found in 49 source files` |
| `make test` | `============================= 312 passed in 20.44s =============================` |
| `make up`, `make migrate` | all `Healthy`; at head |
| R2-1 | no cookie `401 / 0.003 s / 392982 bytes sent`; forged cookie `401 / 0.066 s`; no CSRF token `403`; files volume `2 → 2 MB` |
| R2-2 | 300 MB-inflating bomb: `failed ZIP_BOMB`, API peak `210 → 210 MiB`, `Restarts=0` |
| R2-3 | `s1:200 … s7:200`, `open leases after clients left: 0` |
| R2-17 | `5 117` (leases, TTL), `immediate 6th: 429`, `after 128 s, key exists: 0`, `s6:200 … s10:200` |
| R2-4 | huge page `needs_review` (peak 417 MiB); tall PNG `failed INTERNAL_ERROR` (Tesseract `Image too large`, peak 683 MiB); sparse XLSX `failed CORRUPT_FILE`, jobs `[('ingest','failed')]`, 0 SIGABRT |
| R2-19 | 49.5 MB CSV: `needs_review`, worker peak `683 → 768 MiB`, `memory.events max 39`, `swap.peak 11157504` |
| Child process | rlimit `MemoryError` at 600 MiB; no zombies |
| R2-5 | see above; idempotent replay `same batch: True` |
| R2-6 | `terse panic`; only the ERROR line logged |
| R2-7 | `409 ×5, 202`; one reprocess event |
| In-flight reprocess race | `before reset: processing ocr 2 / 8` → `final: needs_review segmenting 8 / 8` |
| R2-11 | active quota `429` + `retry-after: 60`; daily quota `429` with Content-Length, `202` when chunked |
| R2-12 | `'invfdp.exex.pdf'` |
| R2-16 | `send() returned: [('_check_ocr_engine', 'RuntimeError')]`; worker still running at the 40 s timeout (exit 124) |
| Logs | 0 document text or sentinel matches |
| `make down` | done, volumes kept |

**Side effects in dev:**
- my test admin exists again
- several test documents
- the API container was recreated twice for the quota overrides, and is back on the `.env` values (`MAX_ACTIVE=200 MB/day=20480`)

**FYI for the coordinator:** `docs/reviews/`, `infra/postgres/init/01-roles.sql` and the `backend/tests/fixtures/*` binaries are untracked in the user's commits. `01-roles.sql` is required for the stack to start from a clean clone.

No majors remain. The new minors are each small, and three of them (R2-16, R2-17, R2-18) are incomplete versions of round-1 fixes that their tests didn't catch. Please fix R2-16 to R2-20, or explicitly carry them over with reasons (R2-21 and R2-22 are optional). Round 3 only needs those changes plus their tests.

VERDICT: CHANGES_REQUESTED

## Responses (round 2)

Writer, round 2. After the fixes: `make lint` clean, `make typecheck` `Success: no issues found in 49 source files`, `make test` `319 passed in 22.46s` (was 312).

- **R2-16:** fixed. `_check_ocr_engine` logs `worker.ocr_engine_unavailable` (CRITICAL) and raises `SystemExit(1)`, which `Signal.send` doesn't catch. Test: `tests/unit/test_resource_limits.py::test_worker_init_signal_stops_the_worker` sends `signals.worker_init` with `OCR_ENGINE=paddle` and expects `SystemExit`.
- **R2-17:** fixed. Heartbeats call `refresh_slot`: one pipeline with `zadd` (no `xx`, so an expired key is rebuilt) plus `expire`. Test: `tests/integration/test_events.py::test_long_streams_keep_counting_after_the_key_ttl` deletes the key under five live leases, lets their heartbeats run, and expects the sixth stream to get `429`.
- **R2-18:** fixed. After `request.form()` the route always calls `check_capacity(new_documents=len(files), new_bytes=sum(real sizes))`, whether or not the body had a `Content-Length`. Test: `tests/security/test_upload_dos.py::test_daily_volume_quota_counts_chunked_bodies` sends a chunked 1.2 MB body against a 1 MB quota and expects `429`, with nothing enqueued.
- **R2-19:** fixed. Cells are cut to `MAX_CELL_CHARS` (200) on read, in both the CSV reader and the calamine child. `MAX_TEXT_CHARS` is now 10 M characters per file and is enforced in three places: the child, the CSV reader and `sheet_to_text`, which stops adding lines once the budget is reached. Test: `test_resource_limits.py::test_non_ascii_csv_stays_within_its_text_budget` (6 MB of `€` cells: truncated, cells ≤ 200, text ≤ budget, tracemalloc peak < 20 MB).
- **R2-20:** fixed, both ways.
  - A scanner outage no longer aborts the batch. The affected file, and every later file in the batch, is recorded `failed` / `QUEUE_FULL` with "Virus scanning was unavailable; upload this file again in a few minutes". The bytes are discarded, because an unscanned file must not be reprocessed. The response is `202` with per-file statuses.
  - Any other error part-way through: `accept_upload` appends each file to the `BatchOut` as it commits, and on failure the route stores that partial batch under the Idempotency-Key instead of deleting it (shielded from cancellation). A retry then replays what was accepted. The key is deleted only when nothing committed.
  - Tests: `tests/integration/test_documents_api.py::test_scanner_outage_fails_files_not_the_batch` and `::test_partial_batch_is_replayed_not_duplicated` (file 2 crashes, first response `500`, retry `202` with only file 1, one enqueue in total).
- **R2-21:** fixed. OCR frames load straight to `L`, and a page whose side is still over 32767 px after fitting is rejected `FILE_TOO_LARGE` ("The page is too long or wide to read"). Test: `test_resource_limits.py::test_extreme_aspect_ratio_is_rejected_cleanly`.
- **R2-22:** fixed. `ulimits: {core: 0}` is set in the shared `x-app-hardening` block, so it covers api, the workers, beat and migrate.
- **Also:** `tests/unit/test_upload_helpers.py::test_celery_is_json_only_and_routed` read real env vars and failed in a local `uv run pytest tests/unit`. It now builds settings with `make_settings`.
