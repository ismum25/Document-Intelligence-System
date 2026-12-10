"use client";

import Link from "next/link";
import { useState } from "react";
import { Dropzone } from "@/components/upload/Dropzone";
import { BatchRows, type QueuedBatch } from "@/components/upload/UploadQueue";
import queue from "@/components/upload/upload.module.css";
import { checkFile, MAX_FILES_PER_BATCH } from "@/lib/upload";
import styles from "./inbox.module.css";

type Refused = { name: string; reason: string };

export default function InboxPage() {
  const [batches, setBatches] = useState<QueuedBatch[]>([]);
  const [refused, setRefused] = useState<Refused[]>([]);

  function onFiles(files: File[]) {
    const checked = files.map((file) => ({ file, reason: checkFile(file) }));
    setRefused(checked.flatMap((c) => (c.reason ? [{ name: c.file.name, reason: c.reason }] : [])));
    const ok = checked.flatMap((c) => (c.reason ? [] : [c.file]));
    const fresh: QueuedBatch[] = [];
    for (let i = 0; i < ok.length; i += MAX_FILES_PER_BATCH) {
      fresh.push({
        key: `batch-${crypto.randomUUID()}`,
        files: ok.slice(i, i + MAX_FILES_PER_BATCH),
      });
    }
    setBatches((current) => [...fresh, ...current]);
  }

  return (
    <div className={styles.page}>
      <h1>Inbox</h1>
      <Dropzone onFiles={onFiles} />
      {refused.length ? (
        <ul className={styles.refused} aria-live="polite">
          {refused.map((r) => (
            <li key={r.name}>
              <strong>{r.name}</strong>: {r.reason}
            </li>
          ))}
        </ul>
      ) : null}
      {batches.length ? (
        <table className={queue.table}>
          <caption className="visually-hidden">Uploads in this session</caption>
          <thead>
            <tr>
              <th scope="col">File</th>
              <th scope="col">Size</th>
              <th scope="col">Progress</th>
              <th scope="col">
                <span className="visually-hidden">Action</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {batches.map((batch) => (
              <BatchRows key={batch.key} batch={batch} />
            ))}
          </tbody>
        </table>
      ) : (
        <p className={styles.empty}>
          Files you upload here are read, split into invoices and checked. Anything that needs a
          person lands in <Link href="/documents?status=needs_review">Needs review</Link>.
        </p>
      )}
    </div>
  );
}
