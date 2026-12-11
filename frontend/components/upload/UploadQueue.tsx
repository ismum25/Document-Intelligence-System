"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { StatusLabel } from "@/components/ui/StatusLabel";
import { ApiError, api, unwrap } from "@/lib/api/client";
import { formatBytes } from "@/lib/format";
import { failureText, progressText } from "@/lib/labels";
import { type ProgressEvent, type StreamMessage, useEventStream } from "@/lib/sse";
import { type BatchOut, uploadBatch } from "@/lib/upload";
import styles from "./upload.module.css";

export type QueuedBatch = { key: string; files: File[] };

export type UploadRow = {
  id: string;
  name: string;
  size: number;
  documentId?: string;
  status: string; // uploading | upload_failed | API document status
  stage: string | null;
  pagesDone: number;
  pageCount: number | null;
  detail?: string | null;
  errorCode?: string | null;
};

type Row = UploadRow;

function Progress({ value }: { value: number }) {
  return (
    <span
      className={styles.bar}
      role="progressbar"
      aria-valuenow={Math.round(value * 100)}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-label="Upload progress"
    >
      <span style={{ transform: `scaleX(${value})` }} />
    </span>
  );
}

/** One uploaded batch: XHR upload with progress, then live processing state over SSE. */
export function BatchRows({
  batch,
  selectedId,
  onSelect,
  onRowsChange,
}: {
  batch: QueuedBatch;
  selectedId?: string;
  onSelect?: (row: UploadRow) => void;
  onRowsChange?: (key: string, rows: UploadRow[], fraction: number) => void;
}) {
  const [rows, setRows] = useState<Row[]>(() =>
    batch.files.map((f, i) => ({
      id: `${batch.key}:${i}`,
      name: f.name,
      size: f.size,
      status: "uploading",
      stage: null,
      pagesDone: 0,
      pageCount: null,
    })),
  );
  const [fraction, setFraction] = useState(0);
  const [result, setResult] = useState<BatchOut | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const started = useRef(false);

  useEffect(() => {
    onRowsChange?.(batch.key, rows, fraction);
  }, [batch.key, rows, fraction, onRowsChange]);

  const send = useCallback(() => {
    setFailure(null);
    setFraction(0);
    setRows((current) => current.map((r) => ({ ...r, status: "uploading" })));
    uploadBatch(batch.files, batch.key, (loaded, total) => setFraction(loaded / total))
      .then((out) => {
        setResult(out);
        setRows((current) =>
          current.map((row, i) => {
            const doc = out.documents[i];
            return doc
              ? {
                  ...row,
                  documentId: doc.id,
                  status: doc.status,
                  detail: doc.error_detail,
                  errorCode: doc.error_code,
                }
              : row;
          }),
        );
      })
      .catch((error: unknown) => {
        setFailure(error instanceof ApiError ? error.detail : "The upload failed.");
        setRows((current) => current.map((r) => ({ ...r, status: "upload_failed" })));
      });
  }, [batch]);

  useEffect(() => {
    if (started.current) return; // strict mode runs effects twice in dev
    started.current = true;
    send();
  }, [send]);

  const apply = useCallback((events: ProgressEvent[]) => {
    setRows((current) =>
      current.map((row) => {
        const e = events.find((ev) => ev.document_id === row.documentId);
        return e
          ? {
              ...row,
              status: e.status,
              stage: e.stage,
              pagesDone: e.pages_done,
              pageCount: e.page_count,
              errorCode: e.error_code,
            }
          : row;
      }),
    );
  }, []);

  const onMessage = useCallback(
    (message: StreamMessage) => {
      if (message.type === "progress") apply([message.data]);
      if (message.type === "snapshot" && "documents" in message.data) apply(message.data.documents);
    },
    [apply],
  );
  const live = result && rows.some((r) => r.status === "queued" || r.status === "processing");
  useEventStream(live ? `/api/v1/batches/${result.batch_id}/events` : null, onMessage);

  return (
    <>
      {rows.map((row) => (
        <tr key={row.id} data-selected={selectedId === row.id || undefined}>
          <td className={styles.name}>
            {onSelect ? (
              <button
                type="button"
                className={styles.fileSelect}
                aria-pressed={selectedId === row.id}
                onClick={() => onSelect(row)}
                title={row.name}
              >
                {row.name}
              </button>
            ) : (
              row.name
            )}
          </td>
          <td className="num">{formatBytes(row.size)}</td>
          <td>
            <RowState row={row} fraction={fraction} failure={failure} />
          </td>
          <td className={styles.actions}>
            <RowAction
              row={row}
              onRetry={send}
              onReprocessed={() =>
                setRows((current) =>
                  current.map((r) =>
                    r.id === row.id
                      ? { ...r, status: "queued", stage: null, pagesDone: 0, errorCode: null }
                      : r,
                  ),
                )
              }
            />
          </td>
        </tr>
      ))}
    </>
  );
}

function RowState({
  row,
  fraction,
  failure,
}: {
  row: Row;
  fraction: number;
  failure: string | null;
}) {
  if (row.status === "uploading") {
    return (
      <span className={styles.uploading}>
        <span className="num">Uploading {Math.round(fraction * 100)}%</span>
        <Progress value={fraction} />
      </span>
    );
  }
  if (row.status === "upload_failed") return <span className={styles.error}>{failure}</span>;
  if (row.status === "failed") {
    return (
      <span className={styles.failed}>
        <StatusLabel status="failed" />
        <span className={styles.detail}>{failureText(row.errorCode, row.detail)}</span>
      </span>
    );
  }
  return (
    <StatusLabel
      status={row.status}
      text={progressText(row.status, row.stage, row.pagesDone, row.pageCount)}
    />
  );
}

function RowAction({
  row,
  onRetry,
  onReprocessed,
}: {
  row: Row;
  onRetry: () => void;
  onReprocessed: () => void;
}) {
  const [state, setState] = useState<"idle" | "sent" | "refused">("idle");
  if (row.status === "upload_failed") {
    return (
      <button type="button" className="button" onClick={onRetry}>
        Retry upload
      </button>
    );
  }
  if (!row.documentId) return null;
  if (row.status === "failed") {
    return state === "refused" ? (
      <span className={styles.detail}>Upload it again</span>
    ) : (
      <button
        type="button"
        className="button"
        disabled={state === "sent"}
        onClick={async () => {
          setState("sent");
          try {
            await unwrap(
              api.POST("/api/v1/documents/{document_id}/reprocess", {
                params: { path: { document_id: row.documentId! }, query: {} },
              }),
            );
            setState("idle");
            onReprocessed();
          } catch {
            setState("refused");
          }
        }}
      >
        {state === "sent" ? "Retrying…" : "Retry"}
      </button>
    );
  }
  if (row.status === "needs_review" || row.status === "completed") {
    return (
      <Link className="button" href={`/documents/${row.documentId}`}>
        {row.status === "needs_review" ? "Review" : "Open"}
      </Link>
    );
  }
  return null;
}
