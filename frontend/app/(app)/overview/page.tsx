"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { api, unwrap } from "@/lib/api/client";
import { formatDateTime, formatDuration } from "@/lib/format";
import { ERROR_TEXT, STATUS_LABEL, STATUS_TONE } from "@/lib/labels";
import styles from "./overview.module.css";

const ORDER = ["completed", "needs_review", "processing", "queued", "failed"];

export default function OverviewPage() {
  const stats = useQuery({
    queryKey: ["stats"],
    queryFn: () => unwrap(api.GET("/api/v1/stats")),
    refetchInterval: 30_000,
  });

  if (stats.isPending)
    return (
      <div className={styles.page}>
        <div className={`skeleton ${styles.skeleton}`} />
      </div>
    );
  if (stats.isError) {
    return (
      <div className={styles.page}>
        <p className="notice" role="alert">
          The numbers couldn't be loaded. {stats.error.message}
        </p>
      </div>
    );
  }
  const s = stats.data;
  const byStatus = new Map(s.documents_by_status.map((c) => [c.key, c.count]));
  const total = [...byStatus.values()].reduce((a, b) => a + b, 0);

  return (
    <div className={styles.page}>
      <h1>Overview</h1>

      <section className={styles.section} aria-labelledby="docs">
        <h2 id="docs">Documents</h2>
        {total ? (
          <>
            <div
              className={styles.stack}
              role="img"
              aria-label={ORDER.map((k) => `${STATUS_LABEL[k]}: ${byStatus.get(k) ?? 0}`).join(
                ", ",
              )}
            >
              {ORDER.map((k) =>
                byStatus.get(k) ? (
                  <span key={k} data-tone={STATUS_TONE[k]} style={{ flexGrow: byStatus.get(k) }} />
                ) : null,
              )}
            </div>
            <dl className={styles.legend}>
              {ORDER.map((k) => (
                <div key={k}>
                  <dt>
                    <span className="status" data-tone={STATUS_TONE[k]}>
                      {STATUS_LABEL[k]}
                    </span>
                  </dt>
                  <dd className="num">
                    {k === "needs_review" || k === "failed" ? (
                      <Link href={`/documents?status=${k}`}>{byStatus.get(k) ?? 0}</Link>
                    ) : (
                      (byStatus.get(k) ?? 0)
                    )}
                  </dd>
                </div>
              ))}
            </dl>
          </>
        ) : (
          <p className={styles.muted}>
            Nothing processed yet. <Link href="/inbox">Upload invoices</Link> to see numbers here.
          </p>
        )}
      </section>

      <section className={styles.section} aria-labelledby="flow">
        <h2 id="flow">Throughput</h2>
        <dl className={styles.facts}>
          <div>
            <dt>Finished in the last 24 hours</dt>
            <dd className="num">
              {s.completed_last_24h} documents, {s.pages_last_24h} pages
            </dd>
          </div>
          <div>
            <dt>Finished in the last 7 days</dt>
            <dd className="num">{s.completed_last_7d} documents</dd>
          </div>
          <div>
            <dt>Typical time from upload to result (7 days)</dt>
            <dd className="num">{formatDuration(s.median_seconds_to_finish_7d)}</dd>
          </div>
        </dl>
      </section>

      <section className={styles.section} aria-labelledby="review">
        <h2 id="review">Review backlog</h2>
        <p>
          <span className="num">{s.review_backlog}</span> invoice{s.review_backlog === 1 ? "" : "s"}{" "}
          waiting
          {s.oldest_in_review ? (
            <>
              , the oldest since <span className="num">{formatDateTime(s.oldest_in_review)}</span>
            </>
          ) : null}
          .
          {s.review_backlog ? (
            <>
              {" "}
              <Link href="/documents?status=needs_review">Start reviewing</Link>
            </>
          ) : null}
        </p>
      </section>

      <section className={styles.section} aria-labelledby="fail">
        <h2 id="fail">Why files failed</h2>
        {s.failure_reasons.length ? (
          <table className={styles.table}>
            <thead>
              <tr>
                <th scope="col">Reason</th>
                <th scope="col" className={styles.right}>
                  Files
                </th>
              </tr>
            </thead>
            <tbody>
              {s.failure_reasons.map((f) => (
                <tr key={f.key}>
                  <td>{ERROR_TEXT[f.key]?.title ?? f.key}</td>
                  <td className={`num ${styles.right}`}>{f.count}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className={styles.muted}>No failed files.</p>
        )}
      </section>
    </div>
  );
}
