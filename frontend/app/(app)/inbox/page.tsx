"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useCallback, useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { StatusLabel } from "@/components/ui/StatusLabel";
import { Dropzone } from "@/components/upload/Dropzone";
import { ProcessingPreview } from "@/components/upload/ProcessingPreview";
import { BatchRows, type QueuedBatch, type UploadRow } from "@/components/upload/UploadQueue";
import queue from "@/components/upload/upload.module.css";
import { api, type DocumentOut, unwrap } from "@/lib/api/client";
import { formatBytes } from "@/lib/format";
import { checkFile, MAX_FILES_PER_BATCH } from "@/lib/upload";
import styles from "./inbox.module.css";

type Refused = { id: string; name: string; reason: string };

function recentRow(doc: DocumentOut): UploadRow {
  return {
    id: doc.id,
    documentId: doc.id,
    name: doc.original_filename,
    size: doc.size_bytes,
    status: doc.status,
    stage: doc.stage,
    pagesDone: doc.pages_done,
    pageCount: doc.page_count,
    errorCode: doc.error_code,
    detail: doc.error_detail,
  };
}

export default function InboxPage() {
  const [batches, setBatches] = useState<QueuedBatch[]>([]);
  const [refused, setRefused] = useState<Refused[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [uploadStates, setUploadStates] = useState<
    Record<string, { rows: UploadRow[]; fraction: number }>
  >({});
  const recent = useQuery({
    queryKey: ["documents", "inbox"],
    queryFn: () => unwrap(api.GET("/api/v1/documents", { params: { query: { limit: 5 } } })),
  });
  const onRowsChange = useCallback((key: string, rows: UploadRow[], fraction: number) => {
    setUploadStates((current) => ({ ...current, [key]: { rows, fraction } }));
  }, []);
  const onSelect = useCallback((row: UploadRow) => setSelectedId(row.id), []);
  const sessionRows = batches.flatMap((batch) => uploadStates[batch.key]?.rows ?? []);
  const selected =
    sessionRows.find((r) => r.id === selectedId) ??
    recent.data?.items.filter((d) => d.id === selectedId).map(recentRow)[0] ??
    sessionRows[0];
  const selectedFraction = Object.values(uploadStates).find((state) =>
    state.rows.some((r) => r.id === selected?.id),
  )?.fraction;

  function onFiles(files: File[]) {
    const checked = files.map((file) => ({ file, reason: checkFile(file) }));
    setRefused(
      checked.flatMap((c) =>
        c.reason ? [{ id: crypto.randomUUID(), name: c.file.name, reason: c.reason }] : [],
      ),
    );
    const ok = checked.flatMap((c) => (c.reason ? [] : [c.file]));
    const fresh: QueuedBatch[] = [];
    for (let i = 0; i < ok.length; i += MAX_FILES_PER_BATCH) {
      fresh.push({
        key: `batch-${crypto.randomUUID()}`,
        files: ok.slice(i, i + MAX_FILES_PER_BATCH),
      });
    }
    setBatches((current) => [...fresh, ...current]);
    const first = fresh[0];
    if (first) setSelectedId(`${first.key}:0`);
  }

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div>
          <h1>Inbox</h1>
          <p>Upload your invoices. Follow every page from file to review.</p>
        </div>
        <Link className="button" href="/documents?status=needs_review">
          Open review queue
          <Icon name="right" />
        </Link>
      </header>
      {refused.length ? (
        <ul className={styles.refused} aria-live="polite">
          {refused.map((r) => (
            <li key={r.id}>
              <strong>{r.name}</strong>: {r.reason}
            </li>
          ))}
        </ul>
      ) : null}
      <div className={styles.workspace}>
        <div className={styles.intake}>
          <Dropzone onFiles={onFiles} />
          <section className={styles.uploads} aria-label="Uploads in this session">
            <div className={styles.sectionHeading}>
              <h2>This session</h2>
              <span className={styles.muted}>
                {sessionRows.length} {sessionRows.length === 1 ? "file" : "files"}
              </span>
            </div>
            {batches.length ? (
              <div className={styles.tableWrap}>
                <table className={queue.table}>
                  <caption className="visually-hidden">Uploads in this session</caption>
                  <thead>
                    <tr>
                      <th scope="col">File</th>
                      <th scope="col" className={styles.sizeHeading}>
                        Size
                      </th>
                      <th scope="col">Progress</th>
                      <th scope="col">
                        <span className="visually-hidden">Action</span>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {batches.map((batch) => (
                      <BatchRows
                        key={batch.key}
                        batch={batch}
                        selectedId={selected?.id}
                        onSelect={onSelect}
                        onRowsChange={onRowsChange}
                      />
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className={styles.sessionEmpty}>
                Your upload queue starts here. Add a batch, then select a file to follow its pages.
              </p>
            )}
          </section>
          <section className={styles.recent} aria-labelledby="recent-documents">
            <div className={styles.sectionHeading}>
              <h2 id="recent-documents">Recent documents</h2>
              <Link href="/documents">View all</Link>
            </div>
            {recent.isPending ? (
              <p className={styles.sessionEmpty} role="status">
                Loading recent documents…
              </p>
            ) : recent.isError ? (
              <div className={styles.sessionEmpty}>
                <p>Recent documents couldn’t be loaded.</p>
                <button type="button" className="button" onClick={() => void recent.refetch()}>
                  Try again
                </button>
              </div>
            ) : recent.data.items.length ? (
              <ul className={styles.recentList}>
                {recent.data.items.map((doc) => (
                  <li key={doc.id}>
                    <button
                      type="button"
                      className={styles.recentDocument}
                      aria-pressed={selected?.documentId === doc.id}
                      onClick={() => onSelect(recentRow(doc))}
                    >
                      <Icon name="file" width={20} height={20} />
                      <span className={styles.recentName}>
                        <strong>{doc.original_filename}</strong>
                        <span className={styles.muted}>
                          {formatBytes(doc.size_bytes)}
                          {doc.page_count
                            ? ` / ${doc.page_count} ${doc.page_count === 1 ? "page" : "pages"}`
                            : ""}
                        </span>
                      </span>
                      <StatusLabel status={doc.status} />
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p className={styles.sessionEmpty}>
                Previously uploaded files will stay within reach here. Start with a PDF, photo or
                spreadsheet above.
              </p>
            )}
          </section>
          <aside className={styles.tip}>
            <Icon name="file" />
            <p>
              Multiple invoices in one PDF? Upload the whole file. Pages are read individually and
              grouped into invoices for review.
            </p>
          </aside>
        </div>
        <ProcessingPreview
          key={selected?.id ?? "empty"}
          row={selected}
          fraction={selectedFraction}
        />
      </div>
    </div>
  );
}
