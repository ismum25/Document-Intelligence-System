# Phase 2 handoff: Ingestion & document processing

Writer → Reviewer. Scope: script.md §4 (documents and events routes, `schemas/documents.py`, `services/uploads.py`, `progress.py`, `stage.py`); §5 `pipeline/` (filetype, ingest, pdf, images, preprocess, ocr/{base,paddle,tesseract}, layout, spreadsheets; `segment.py` is Phase 3); §8 `workers/` (celery_app; tasks ingest, page ranges, finalize, purge); `cli.py` (`purge-originals`, `reprocess`); `tests/fixtures/make_fixtures.py` plus fixtures; upload-attack security tests.

Phase 1 is staged, so everything unstaged or untracked below is Phase 2.

## Phase 1 carry-overs (done first)

| Item | What was done | Proof |
|---|---|---|
| **R1-18: multi-line DB error values in logs** | See the note below the table. | `tests/unit/test_logging.py::test_multiline_detail_values_scrubbed_from_plain_text`, `::test_db_exceptions_logged_as_summary_only`; `tests/security/test_log_redaction.py::test_multiline_row_values_never_logged_async_driver` (asyncpg) and `::test_multiline_row_values_never_logged_sync_driver` (psycopg). All use a three-line sentinel. |
| **R1-15: purge must not delete objects another document uses** | `app/services/retention.py`. A key is deleted only if no other *unpurged* document uses it as its original **or a page image**. The check runs under `pg_advisory_xact_lock(hashtext(key))`. Writers take the same lock and **re-store the bytes if a purge removed them in between**: the upload path re-reads the spooled file (`services/uploads.py`), and the page path re-writes the PNG (`pipeline/ingest._store_page`). This closes the race. | `tests/integration/test_retention.py::test_purge_keeps_objects_still_used_by_a_newer_duplicate` (old duplicate purged: `{"objects_deleted": 0, "objects_shared": 2}`; the file survives; purging the newer one deletes both objects; purging again is a no-op), `::test_purge_skips_documents_in_flight`, `::test_cli_purge_and_reprocess` |
| **Redis ACL against the real Celery stack** | See the bullet list below the table. | Live: worker banner, `Connected to redis://docintel:[REDACTED]@…`, `mingle: all alone`, `ready.`, `NOPERM/error count: 0`. Flower: `/api/workers` 200, `/api/queues/length` → `{"cpu":0,"default":0,"io":0}`, `/api/tasks` showed `ingest_document SUCCESS, finalize_document SUCCESS`, `flower NOPERM/errors: 0`. Unauthenticated Flower → 401. |
| **Paddle / OpenCV `cv2` conflict** | **Not resolved; `WITH_PADDLE=1` is untested.** See the note below the table. | n/a |

**R1-18: what was done.**
- **New processor:** `hide_db_error_messages` runs before `format_exc_info`. Whenever the exception (or anything in its `orig`/cause chain) is a database error (SQLAlchemy, asyncpg or psycopg), the log line carries only:
  - `db_error = {type, sqlstate, constraint, table}`
  - the stack frames
  - a placeholder in place of the message.

  The driver message is never rendered, because Postgres echoes row and key values in its DETAIL line.
- **Fallback for plain text:** the DETAIL regexes are now multi-line (DOTALL) and bounded. A value runs until `\n[SQL: `, `\n(Background…`, the next `DETAIL:`/`HINT:`, or the end.

**Redis ACL: what was checked.** The ACL `+@all -@admin -@dangerous` was exercised against:
- the real dev worker, consuming 3 queues with mingle, events and pidbox
- the compose healthcheck `celery inspect ping` (worker reported `healthy`, health log `-> dev@…: OK pong 1 node online.`)
- Flower (`--profile debug`)

**No command needed re-allowing.** Celery uses `BRPOP`/`LPUSH`/`MULTI`/`ZADD`/`HSET`/`PUBLISH`/`(P)SUBSCRIBE`/`LLEN`, and Flower uses `LLEN` plus events and inspect. None of these is `@admin` or `@dangerous`. Only the throwaway test Redis adds `+flushdb +keys` for the harness.

**Paddle: why it's untested.**
- **The conflict:** paddlex pins `opencv-contrib-python==4.10`, which installs the same `cv2` package as our `opencv-python-headless`.
- **Why a lock override wasn't used:** the obvious lock override, dropping contrib with a never-true marker, risks paddlex's own runtime dependency checks.
- **Why it wasn't tried here:** with ~2 GB of free RAM and about 1.5 GB of extra wheels plus models, I didn't build or validate the Paddle image this phase.
- **Code:** `pipeline/ocr/paddle.py` implements the engine (lazy import, models from `/opt/models`). It raises a clear `RuntimeError` if Paddle isn't installed.
- **Defaults now point at Tesseract:** `docker-compose.yml` defaults `OCR_ENGINE` to `tesseract` (it was `paddle`), so a default `WITH_PADDLE=0` image is never misconfigured. Dev was already Tesseract.

## Files

**Changed:**
- `Makefile`: new targets `reprocess`, `purge`, `fixtures`.
- `docker-compose.yml`:
  - a `beat` service
  - `CLAMAV_ADDRESS`
  - the OCR default is now `tesseract`
- `docker-compose.dev.yml`:
  - the real worker command
  - worker healthcheck on
  - `beat` in profile `prod`
  - Caddy memory 128m
- `backend/pyproject.toml` and `uv.lock`:
  - `python-multipart`
  - dev `xlwt`
  - mypy overrides for Celery/PyMuPDF
- `app/core/logging.py` (R1-18), `app/core/errors.py` (`PROCESSING_TIMEOUT`), `app/core/config.py` (`clamav_address`)
- `app/db/models.py` (`run_no`, nullable `sha256`/`storage_key`; the `text` column no longer shadows `sqlalchemy.text`)
- `app/main.py`:
  - documents and events routers (protected)
  - upload spool directory
  - storage
- `app/api/deps.py` (`PaginationDep`), `app/storage.py` (`get_storage`; `delete()` docstring), `app/cli.py` (`purge-originals`, `reprocess`)
- tests: `conftest.py`, `unit/test_logging.py`, `security/test_log_redaction.py`

**New:**
- `app/db/migrations/versions/0002_ingestion.py`
- `app/api/routes/documents.py`, `app/api/routes/events.py`
- `app/schemas/documents.py`, `app/schemas/invoices.py` (read models plus server-side tape)
- `app/services/`: `uploads.py`, `progress.py`, `stage.py`, `reprocess.py`, `retention.py`
- `app/pipeline/`: `filetype.py`, `pdf.py`, `images.py`, `preprocess.py`, `layout.py`, `spreadsheets.py`, `ingest.py`, `ocr/{base,tesseract,paddle}.py`
- `app/workers/celery_app.py`, `app/workers/tasks.py`
- `tests/fixtures/make_fixtures.py` plus 20 generated fixtures (largest 288 KB; nothing is a real invoice)
- tests:
  - `unit/`: test_filetype, test_pdf_images, test_preprocess_layout, test_spreadsheets, test_ocr, test_upload_helpers
  - `integration/`: test_pipeline, test_documents_api, test_events, test_retention, test_stage_progress, test_tasks
  - `security/`: test_upload_attacks

## How to run and verify

```bash
make up && make migrate                       # 0001 -> 0002
# log in (as in phase 1), then upload through Caddy:
curl -sk -b jar -H 'Origin: https://localhost' -H "X-CSRF-Token: $CSRF" \
  -H 'Idempotency-Key: my-batch-0001' \
  -F files=@backend/tests/fixtures/digital_invoice.pdf -F files=@backend/tests/fixtures/invoice.jpg \
  https://localhost/api/v1/documents                         # 202 {batch_id, documents[]}
curl -skN -b jar https://localhost/api/v1/batches/$BATCH/events    # SSE until all terminal
curl -sk -b jar https://localhost/api/v1/documents/$ID              # status/stage/pages_done
curl -sk -b jar https://localhost/api/v1/documents/$ID/pages/1/image -o p1.png
curl -sk -b jar -X POST -H 'Origin: https://localhost' -H "X-CSRF-Token: $CSRF" \
  https://localhost/api/v1/documents/$ID/reprocess                  # 202
make reprocess STATUS=failed      # CLI re-queue
make purge DAYS=90                # retention (also nightly via `beat` in production)
make logs SERVICE=worker          # or logs/docintel-worker.log, logs/docintel.log
docker compose -f docker-compose.yml -f docker-compose.dev.yml --profile debug up -d flower  # 127.0.0.1:5555
make fixtures                     # regenerate tests/fixtures
make test && make lint && make typecheck
make down
```

## Check results (real output)

| Check | Result |
|---|---|
| `make lint` | `All checks passed!` / `85 files already formatted` |
| `make typecheck` | `Success: no issues found in 48 source files` |
| `make test` | `============================= 284 passed in 17.56s ==============================` (was 166) |
| `uv run pytest tests/unit` (local) | `160 passed, 1 skipped` (the Tesseract test runs only in the container) |
| `make up` | all of `api caddy postgres redis worker` `Healthy`; the worker is healthy through `celery inspect ping` |
| `make migrate` | `Running upgrade 0001 -> 0002, Ingestion: files rejected before storage have no hash/key; indexes for the purge check.` |
| Upload of 9 good files through Caddy | `202 in 0.36s`, all `queued`. The batch SSE stream: `snapshot`, then 42 `progress` events, then `end` (exit 0). |
| DB after processing | Every document is `needs_review` / stage `segmenting` / `pages_done == page_count`. See the per-file breakdown below the table. |
| 12 bad files through Caddy | Rejected at upload: `renamed_exe.pdf`, `script.svg` and `polyglot.html` → UNSUPPORTED_TYPE; `zipbomb.xlsx` → ZIP_BOMB; `nested_zip.xlsx` → ZIP_BOMB ("Nested archives are rejected"); `macro.xlsm` → UNSUPPORTED_TYPE; `empty.csv` → EMPTY_DOCUMENT. Those bytes are deleted (`purged=t`). In the worker: `corrupt.pdf` → CORRUPT_FILE, `encrypted.pdf` → ENCRYPTED_PDF, `empty.pdf` → EMPTY_DOCUMENT, `bomb.png` → FILE_TOO_LARGE. The filename `../../etc/passwd";evil.pdf` was stored as `passwd%22`, with key `objects/…`. |
| Reprocess (API) | Scanned PDF: `202 -> queued 0`. Its SSE stream ended in `needs_review`. History shows a second ingest/pages/finalize and `reprocess_requested` with `{previous_status: needs_review, previous_run: 1, forced: False}`. Pages were re-written with `run_no=2`. `corrupt.pdf` reprocessed failed again with CORRUPT_FILE. |
| Peak memory (cgroup `memory.peak`) during the run | api 146/384 MiB, worker 482/768 MiB, postgres 55/384, redis 14/96, caddy 57/64 (raised to 128m) |
| Logs | 0 matches for document text (`Consulting services`, `Globex`, `Müller`, `Rechnungsnr`, `1,190.00`) in `docker compose logs` and in `logs/*.log`. 0 tracebacks or `[error` lines in the worker log. |

DB after processing, per file:
- `digital_invoice.pdf` and `multi_invoice.pdf` (3 pages): `text_layer`.
- `scanned_invoice.pdf`: `ocr`, conf 0.91.
- `invoice.jpg` 0.93, `invoice.png` 0.94, `invoice_multipage.tiff` 2 pages at 0.94/0.95: all `ocr`.
- `workbook.xlsx` (2 sheets), `ledger.xls` and `ledger_cp1252.csv`: `spreadsheet`.
- Every OCR and text-layer page has a PNG `image_key`.

Tests per file (284 total):
- **integration:** schema 31, pipeline 16, documents_api 14, events 4, retention 3, stage_progress 3, tasks 3, cli 3, auth_flow 2, health 2
- **security:** csrf 12, sessions 10, log_redaction 8, upload_attacks 8, route_protection 4
- **unit:** config 29, filetype 25, security 20, app 15, storage 12, logging 10, pdf_images 10, upload_helpers 10, spreadsheets 9, cli 7, preprocess_layout 6, ocr 3, ratelimit 3, deps 2

### Sample log lines (dev, console format; never document text)

```
[info] upload.accepted  [app.services.uploads] detected_type=pdf document_id=01a256bd-ea0a-… duplicate=False request_id=29f502d5…
[info] upload.rejected  [app.services.uploads] reason=UNSUPPORTED_TYPE request_id=3ecd7dbe… size_bytes=1092 user_id=01a25697-…
[info] upload.batch     [app.services.uploads] batch_id=01a256bd-e9ff-… files=9 queued=9 request_id=29f502d5…
[info] stage.advanced   [app.services.stage] document_id=01a256bd-ea0a-… from_stage=parsing job_id=1 task=ingest_document to_stage=ocr
[info] ingest.fanned_out [app.pipeline.ingest] chunk=25 document_id=01a256bd-ea22-… job_id=3 kind=pdf page_count=3 task=ingest_document
[info] task.end         [app.workers.tasks] document_id=01a256bd-ea0a-… duration_ms=27 error_code=None job_id=1 outcome=succeeded task=ingest_document
[info] ocr.page_done    [app.pipeline.ingest] document_id=01a256bd-ea19-… duration_ms=1489 engine=tesseract job_id=15 lines=10 mean_confidence=0.907 page_no=1 profile=default task=process_page_range
[info] page.text_layer_done [app.pipeline.ingest] document_id=01a256bd-ea22-… duration_ms=53 job_id=17 lines=5 page_no=2 task=process_page_range
[info] sheet.parsed     [app.pipeline.ingest] classification=ledger document_id=01a256bd-ea55-… job_id=7 page_no=2 rows=4 task=ingest_document truncated=False
[info] document.finalized [app.pipeline.ingest] document_id=01a256bd-ea55-… invoices=0 job_id=8 status=needs_review task=finalize_document
[warning] task.file_rejected [app.workers.tasks] document_id=01a256be-5549-… error_code=CORRUPT_FILE job_id=25 task=ingest_document
```

`progress.published` events log at DEBUG (`LOG_LEVEL=DEBUG` to see them).

## Deviations from script.md (with reasons)

1. **Pipeline end-point until Phase 3.** After the last page, `ocr → segmenting` (compare-and-set) enqueues `finalize_document` instead of `segment_document`.
   - **Effect:** documents finish `needs_review` with 0 invoices, which is also the rule Phase 3 keeps (no invoices means a human must look).
   - **Why:** SSE streams, reprocess and tests can then reach terminal states. Phase 3 replaces the enqueue in `ingest.after_pages` and `_ingest_sheets`.
2. **Processing runs: `documents.run_no` and `pages.run_no` (migration 0002).** The app role can't delete pages, and pages are upserted.
   - **Why it's needed:** without a run marker, a reprocess would count the previous run's pages as already done and advance the stage early.
   - **Effect:** `stage.all_pages_done` and `pages_done` count only the current run, and stale page writes from an older run are dropped.
3. **0002 makes `documents.sha256` and `storage_key` nullable**, with a both-or-neither check, because a file cut off at `MAX_UPLOAD_MB` is recorded (FILE_TOO_LARGE) but never stored. It also adds partial indexes for the purge reference check.
4. **Preprocessing profiles were chosen by measurement** (Tesseract confidence on the fixtures).
   - **What lost:** CLAHE and adaptive thresholding made noisy scans worse: 0.41–0.43, against 0.77 for raw greyscale.
   - **Default profile:** `[remove_speckle]` (3×3 median), at 0.91–0.94.
   - **Aggressive profile:** `[denoise (NLM), binarize (Otsu)]`.
   - **Skew estimation:** removes speckle first. Before that change, noise made every page read as 0°; it now measures -1.49° on the 1.5° fixture and +2.01° on the -2° one.
   - **Viewer images:** OCR pages use the geometry-normalised greyscale image, so OCR boxes and the viewer line up.
5. **Merged cells come from calamine** (`merged_cell_ranges`, available since python-calamine 0.10) rather than openpyxl. This avoids loading whole workbooks into memory. openpyxl is still used to generate fixtures.
6. **Error codes:**
   - A decompression-bomb image maps to `FILE_TOO_LARGE`, because there is no pixel-bomb code.
   - New `PROCESSING_TIMEOUT` for soft time limits that make no progress.
   - The poison-message guard (a task redelivered more than 5 times) maps to `CORRUPT_FILE`.
7. **Zip safety:**
   - The 100× ratio check applies to entries over 1 MB; tiny repetitive XML parts are harmless.
   - Nested archives are reported as `ZIP_BOMB`.
8. **Rejected uploads:** their bytes are deleted right away (unless a live document shares them), and `file_purged_at` is set. The row is kept.
9. **Reprocess rules:**
   - A reviewer may reprocess any finished or failed document that has no human work on it. The spec says "failed".
   - Approved, rejected or corrected invoices need admin plus `force=true`.
   - `queued`/`processing` → 409. A purged original → 409.
10. **Uploads spool to the files volume** (`tempfile.tempdir` is set in the lifespan). The container's `/tmp` is a tmpfs counted against the API's 384 MiB limit, so a 500 MB upload would OOM it there.
11. **Celery:**
    - Each queue has its own exchange and routing key. **This fixed a real bug seen in the worker banner:** all three queues had been bound as `default/default`, which would copy every task into every queue.
    - The pipeline is Celery-agnostic; `tasks.run_task` wraps it.
    - A page range that hits its soft time limit hands the remaining pages to a new task.
    - `celery.app.trace` is set to WARNING, so exception reprs and "succeeded in" lines aren't duplicated.
12. **Results endpoint and `schemas/invoices.py` (read models) are built now**, because `GET /documents/{id}/results` belongs to the Phase 2 routes. It returns decimal strings and the server-computed tape. Invoices are empty until Phase 3.
13. **SSE:**
    - The route subscribes **before** taking the snapshot, so no event is lost.
    - It commits its read transaction before streaming, so no pooled connection is held.
    - A final `event: end` is sent.
    - There's a cap of 5 streams per user (Redis counter, 1 h TTL as a safety net).
14. **`ledger_rows` is deferred to Phase 3:** it needs `ColumnMapping` from `ai/column_mapping.py`.
15. **Dependencies and config:**
    - `python-multipart` (FastAPI file uploads) and dev-only `xlwt` (writes the `.xls` fixture) were added.
    - mypy overrides cover Celery, kombu and parts of PyMuPDF, which ship without types.
16. **CLI:** `reprocess --status queued` re-sends without resetting, for documents stuck because the broker was down at upload.
17. **Compose:**
    - A production `beat` service runs the nightly purge (profile `prod` in dev; use `make purge` there).
    - `CLAMAV_ADDRESS` enables the clamd INSTREAM scan.
    - Dev Caddy's memory limit goes from 64m to 128m, because it peaked at 57 MiB during uploads.

## Known gaps

- **Paddle is untested** (see above), and `/opt/models` is still empty. The pinned, checksummed model downloads (PaddleOCR in this phase, fastembed in Phase 3) aren't written yet.
- **ClamAV** is tested only against an in-test fake clamd (clean, infected, down → 503). I didn't run the real `scan` profile, because clamd needs about 3 GB of RAM.
- **`beat`** didn't run live (it's prod-only in dev). The purge task and the CLI path are tested.
- **Uploads are written twice** (the Starlette spool, then content-addressed storage). Streaming multipart directly into storage would remove the second write.
- **Phase 3 hand-offs:**
  - `segment_document` and the ledger path (where `finalize_document` is enqueued today)
  - the `DUPLICATE_FILE` warning (from `duplicate_of`)
  - `ledger_rows`
- **Dev worker egress:** the dev `worker` extends `worker-io`, so it has egress and the LLM keys (accepted in Phase 1). In production the `cpu` pool has none.
- **Header classification:** ledger detection knows a few German words (`rechnung`, `betrag`, …). Anything else falls to LLM column mapping in Phase 3.
