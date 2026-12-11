"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { StatusLabel } from "@/components/ui/StatusLabel";
import { api, unwrap } from "@/lib/api/client";
import { failureText, progressText } from "@/lib/labels";
import styles from "./processing-preview.module.css";
import type { UploadRow } from "./UploadQueue";

const STEPS = ["Read pages", "Extract fields", "Check values", "Ready to review"];
const NO_PAGES: never[] = [];

function isActive(status: string) {
  return status === "queued" || status === "processing";
}

export function ProcessingPreview({ row, fraction = 0 }: { row?: UploadRow; fraction?: number }) {
  const id = row?.documentId;
  const doc = useQuery({
    queryKey: ["document", id],
    queryFn: () =>
      unwrap(
        api.GET("/api/v1/documents/{document_id}", { params: { path: { document_id: id! } } }),
      ),
    enabled: !!id,
    refetchInterval: (q) => (isActive(q.state.data?.status ?? row?.status ?? "") ? 2000 : false),
  });
  const status = doc.data?.status ?? row?.status ?? "";
  const active = isActive(status);
  const results = useQuery({
    queryKey: ["document", id, "results"],
    queryFn: () =>
      unwrap(
        api.GET("/api/v1/documents/{document_id}/results", {
          params: { path: { document_id: id! } },
        }),
      ),
    enabled: !!id,
    refetchInterval: active ? 2000 : false,
  });
  const [following, setFollowing] = useState(
    () => !row || row.status === "uploading" || isActive(row.status),
  );
  const [selectedPage, setSelectedPage] = useState<number | null>(null);
  const [loadedPage, setLoadedPage] = useState<number | null>(null);
  const [failedPage, setFailedPage] = useState<number | null>(null);
  const pages = results.data?.pages ?? NO_PAGES;
  const index = Math.max(
    0,
    pages.findIndex((p) => p.page_no === selectedPage),
  );
  const page = pages[index];
  const pageNo = page?.page_no;
  const nextPage = pages[index + 1]?.page_no;
  const previousPage = pages[index - 1]?.page_no;
  const firstPage = pages[0]?.page_no;
  const lastPage = pages[pages.length - 1]?.page_no;
  const ready = !page?.has_image || loadedPage === pageNo || failedPage === pageNo;

  // Show each available page in order, even when several finish between progress events.
  useEffect(() => {
    if (!following || nextPage === undefined || !ready) return;
    const timer = window.setTimeout(() => setSelectedPage(nextPage), 1800);
    return () => window.clearTimeout(timer);
  }, [following, nextPage, ready]);

  if (!row) {
    return (
      <section className={styles.preview} aria-label="Live page preview">
        <div className={styles.heading}>
          <h2>Live page preview</h2>
          <span className={styles.muted}>Ready for your first file</span>
        </div>
        <div className={styles.empty}>
          <div className={styles.emptyPage} aria-hidden="true">
            <Icon name="file" width={48} height={48} />
            <span>Read</span>
            <span>Extract</span>
            <span>Check</span>
          </div>
          <h3>Watch your document take shape</h3>
          <p>Upload a file or select a recent document. Its pages appear here as they’re read.</p>
          <p className={styles.emptyNote}>
            Follow every page automatically, or pause and inspect one at your own pace.
          </p>
        </div>
        <div className={styles.explanation}>
          <Icon name="check" />
          <p>Extracted values are checked against the source. Anything uncertain goes to review.</p>
        </div>
      </section>
    );
  }

  const stage = doc.data?.stage ?? row.stage;
  const done = doc.data?.pages_done ?? row.pagesDone;
  const total = doc.data?.page_count ?? row.pageCount;
  const finished = status === "completed" || status === "needs_review";
  const phase = finished
    ? 3
    : stage === "validating" || stage === "indexing"
      ? 2
      : stage === "segmenting" || stage === "extracting"
        ? 1
        : status === "processing"
          ? 0
          : -1;
  const error = doc.isError || results.isError;
  const invoices = results.data?.invoices ?? [];
  const issues = invoices.reduce((sum, invoice) => sum + invoice.issues.length, 0);
  const imageFailed = failedPage === pageNo && pageNo !== undefined;
  const visiblePages = pages.slice(Math.max(0, index - 3), Math.max(7, index + 4));

  function choosePage(no: number) {
    setFollowing(false);
    setSelectedPage(no);
  }

  return (
    <section className={styles.preview} aria-label="Live page preview">
      <div className={styles.heading}>
        <div className={styles.documentTitle}>
          <h2 title={row.name}>{row.name}</h2>
          <span className={styles.muted}>Live page preview</span>
        </div>
        {status === "uploading" ? (
          <span className="status" data-tone="busy">
            Uploading {Math.round(fraction * 100)}%
          </span>
        ) : status === "upload_failed" ? (
          <span className="status" data-tone="error">
            Upload interrupted
          </span>
        ) : (
          <StatusLabel status={status} text={progressText(status, stage, done, total)} />
        )}
      </div>

      <ol className={styles.steps} aria-label="Document processing">
        {STEPS.map((step, i) => (
          <li
            key={step}
            data-state={
              i < phase || (finished && i === 3) ? "done" : i === phase ? "active" : "waiting"
            }
            aria-current={i === phase ? "step" : undefined}
          >
            <Icon name={i < phase || finished ? "check" : "file"} />
            {step}
          </li>
        ))}
      </ol>

      {status === "failed" || status === "upload_failed" ? (
        <div className={styles.problem} role="status">
          <Icon name="alert" />
          <p>
            {status === "failed"
              ? failureText(
                  doc.data?.error_code ?? row.errorCode,
                  doc.data?.error_detail ?? row.detail,
                )
              : "The upload was interrupted. Use Retry upload in the queue to send this batch again."}
          </p>
        </div>
      ) : null}

      {error ? (
        <div className={styles.problem} role="status">
          <p>The preview couldn’t be refreshed. Your upload is still listed in the queue.</p>
          <button
            type="button"
            className="button"
            onClick={() => {
              void doc.refetch();
              void results.refetch();
            }}
          >
            Retry preview
          </button>
        </div>
      ) : null}

      <div className={styles.toolbar}>
        <span className="num" aria-live="polite">
          {page ? `Page ${page.page_no}${total ? ` of ${total}` : ""}` : "Waiting for pages"}
        </span>
        <div className={styles.controls}>
          <button
            type="button"
            className="button"
            disabled={!page || index === 0}
            aria-label="Previous page"
            onClick={() => previousPage !== undefined && choosePage(previousPage)}
          >
            <Icon name="left" />
          </button>
          <button
            type="button"
            className="button"
            disabled={nextPage === undefined}
            aria-label="Next page"
            onClick={() => nextPage !== undefined && choosePage(nextPage)}
          >
            <Icon name="right" />
          </button>
          <button
            type="button"
            className="button"
            disabled={!page}
            aria-pressed={following}
            onClick={() => setFollowing((value) => !value)}
          >
            <Icon name={following ? "pause" : "play"} />
            {following ? "Pause preview" : "Follow pages"}
          </button>
        </div>
      </div>

      <div className={styles.pageWell}>
        {page?.has_image && !imageFailed ? (
          <div className={styles.sheet} key={`${id}:${page.page_no}`}>
            {loadedPage !== page.page_no ? (
              <div className={styles.imageLoading} role="status">
                Loading page {page.page_no}…
              </div>
            ) : null}
            {/* biome-ignore lint/performance/noImgElement: authenticated server-rendered PNG; never parse untrusted PDFs in the browser */}
            <img
              src={`/api/v1/documents/${id}/pages/${page.page_no}/image`}
              alt={`Page ${page.page_no} of ${row.name}`}
              draggable={false}
              width={page.width ?? undefined}
              height={page.height ?? undefined}
              onLoad={() => setLoadedPage(page.page_no)}
              onError={() => setFailedPage(page.page_no)}
            />
            {following && loadedPage === page.page_no ? (
              <span className={styles.readLine} aria-hidden="true" />
            ) : null}
          </div>
        ) : (
          <div className={styles.waiting}>
            <Icon
              name={status === "failed" || imageFailed ? "alert" : "file"}
              width={36}
              height={36}
            />
            <h3>
              {page?.source === "spreadsheet"
                ? (page.sheet_name ?? "Spreadsheet sheet")
                : page || imageFailed
                  ? "Page image unavailable"
                  : status === "uploading"
                    ? "Sending your document"
                    : status === "failed" || status === "upload_failed"
                      ? "This file needs attention"
                      : "Your pages will appear here"}
            </h3>
            <p>
              {page?.source === "spreadsheet"
                ? "Spreadsheet values are read directly from cells. Open the result to inspect the extracted values."
                : page
                  ? "This page has no stored preview. You can still open its extracted results."
                  : active
                    ? "The first preview appears once a page has been read. New pages will follow in order."
                    : status === "uploading"
                      ? "Page previews start after the upload finishes. You can add more files while you wait."
                      : "Select another file in the queue, or upload a new document."}
            </p>
            {imageFailed ? (
              <button
                type="button"
                className="button"
                onClick={() => {
                  setFailedPage(null);
                  setLoadedPage(null);
                }}
              >
                Retry page image
              </button>
            ) : null}
          </div>
        )}
      </div>

      {pages.length ? (
        <div className={styles.pageNavigation}>
          <nav className={styles.pageButtons} aria-label="Available pages">
            {index > 3 && firstPage !== undefined ? (
              <button type="button" className="button" onClick={() => choosePage(firstPage)}>
                First
              </button>
            ) : null}
            {visiblePages.map((p) => (
              <button
                type="button"
                key={p.page_no}
                className={styles.pageButton}
                aria-label={`Show page ${p.page_no}`}
                aria-pressed={p.page_no === pageNo}
                onClick={() => choosePage(p.page_no)}
              >
                <Icon name="file" />
                <span className="num">{p.page_no}</span>
              </button>
            ))}
            {index + 4 < pages.length && lastPage !== undefined ? (
              <button type="button" className="button" onClick={() => choosePage(lastPage)}>
                Latest
              </button>
            ) : null}
          </nav>
          <p className={styles.muted}>
            {following ? "Following pages" : "Preview paused"}. {pages.length}{" "}
            {pages.length === 1 ? "page" : "pages"} available.
          </p>
        </div>
      ) : null}

      <div className={styles.resultBar}>
        <div>
          <p>
            {invoices.length
              ? `${invoices.length} ${invoices.length === 1 ? "invoice" : "invoices"} found`
              : finished
                ? "Processing finished"
                : "From pages to checked invoices"}
          </p>
          <span className={styles.muted}>
            {invoices.length
              ? issues
                ? `${issues} ${issues === 1 ? "finding needs" : "findings need"} a closer look.`
                : "Open the result to inspect fields and evidence."
              : "Invoice fields and checks appear after the pages are read."}
          </span>
        </div>
        {finished && id ? (
          <Link className="button" data-variant="primary" href={`/documents/${id}`}>
            {status === "needs_review" ? "Review document" : "Open document"}
            <Icon name="right" />
          </Link>
        ) : null}
      </div>
    </section>
  );
}
