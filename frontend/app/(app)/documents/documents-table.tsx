"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { StatusLabel } from "@/components/ui/StatusLabel";
import { api, type DocumentOut, unwrap } from "@/lib/api/client";
import { formatDateTime } from "@/lib/format";
import { failureText, progressText, STATUS_LABEL } from "@/lib/labels";
import styles from "./documents.module.css";

const STATUSES = ["needs_review", "processing", "queued", "completed", "failed"] as const;
const TYPES = {
  pdf: "PDF",
  image: "Image",
  xlsx: "Excel",
  xls: "Excel (old)",
  csv: "CSV",
  unsupported: "Unsupported",
} as const;
type Status = (typeof STATUSES)[number];
const SKELETON_ROWS = ["s1", "s2", "s3", "s4", "s5", "s6"];
type Kind = keyof typeof TYPES;

export function DocumentsTable() {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const status = (params.get("status") as Status | null) ?? undefined;
  const type = (params.get("type") as Kind | null) ?? undefined;

  const query = useInfiniteQuery({
    queryKey: ["documents", { status, type }],
    queryFn: ({ pageParam }) =>
      unwrap(
        api.GET("/api/v1/documents", {
          params: { query: { status, detected_type: type, cursor: pageParam, limit: 50 } },
        }),
      ),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    refetchInterval: 15_000,
  });

  function setFilter(name: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value);
    else next.delete(name);
    router.replace(`${pathname}?${next}`, { scroll: false });
  }

  const rows: DocumentOut[] = query.data?.pages.flatMap((p) => p.items) ?? [];

  return (
    <div className={styles.page}>
      <div className={styles.head}>
        <h1>Documents</h1>
        <div className={styles.filters}>
          <label className="field-label">
            Status
            <select
              className="select"
              value={status ?? ""}
              onChange={(e) => setFilter("status", e.target.value)}
            >
              <option value="">Any status</option>
              {STATUSES.map((s) => (
                <option key={s} value={s}>
                  {STATUS_LABEL[s]}
                </option>
              ))}
            </select>
          </label>
          <label className="field-label">
            Type
            <select
              className="select"
              value={type ?? ""}
              onChange={(e) => setFilter("type", e.target.value)}
            >
              <option value="">Any type</option>
              {Object.entries(TYPES).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        </div>
      </div>

      {query.isError ? (
        <p className="notice" role="alert">
          The list couldn't be loaded. {query.error.message}
        </p>
      ) : null}

      <table className={styles.table}>
        <thead>
          <tr>
            <th scope="col">File</th>
            <th scope="col">Status</th>
            <th scope="col" className={styles.right}>
              Pages
            </th>
            <th scope="col">Uploaded</th>
          </tr>
        </thead>
        <tbody>
          {query.isPending
            ? SKELETON_ROWS.map((key) => (
                <tr key={key}>
                  <td colSpan={4}>
                    <div className={`skeleton ${styles.skeleton}`} aria-hidden="true" />
                  </td>
                </tr>
              ))
            : rows.map((doc) => (
                <tr key={doc.id} className={styles.row}>
                  <td className={styles.file}>
                    <Link href={`/documents/${doc.id}`}>{doc.original_filename}</Link>
                    <span className={styles.kind}>{TYPES[doc.detected_type]}</span>
                  </td>
                  <td>
                    <StatusLabel
                      status={doc.status}
                      text={progressText(doc.status, doc.stage, doc.pages_done, doc.page_count)}
                    />
                    {doc.status === "failed" ? (
                      <span className={styles.detail}>
                        {failureText(doc.error_code, doc.error_detail)}
                      </span>
                    ) : null}
                  </td>
                  <td className={`num ${styles.right}`}>{doc.page_count ?? "—"}</td>
                  <td className="num">{formatDateTime(doc.created_at)}</td>
                </tr>
              ))}
        </tbody>
      </table>

      {!query.isPending && rows.length === 0 ? (
        <p className={styles.empty}>
          {status || type ? (
            "No documents match these filters."
          ) : (
            <>
              Nothing uploaded yet. <Link href="/inbox">Upload invoices</Link> to get started.
            </>
          )}
        </p>
      ) : null}

      {query.hasNextPage ? (
        <button
          type="button"
          className="button"
          onClick={() => query.fetchNextPage()}
          disabled={query.isFetchingNextPage}
        >
          {query.isFetchingNextPage ? "Loading…" : "Show more"}
        </button>
      ) : null}
    </div>
  );
}
