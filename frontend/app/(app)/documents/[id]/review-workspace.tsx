"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { FieldList } from "@/components/review/FieldList";
import { IssueList } from "@/components/review/IssueList";
import { type Box, PageViewer } from "@/components/review/PageViewer";
import { ReconciliationTape } from "@/components/review/ReconciliationTape";
import styles from "@/components/review/review.module.css";
import { StatusLabel } from "@/components/ui/StatusLabel";
import {
  ApiError,
  api,
  type DocumentOut,
  type InvoiceOut,
  type ResultsOut,
  unwrap,
} from "@/lib/api/client";
import { FIELD_ORDER, progressText } from "@/lib/labels";
import { useSession } from "@/lib/session";
import { useEventStream } from "@/lib/sse";

const FINISHED = new Set(["completed", "needs_review"]);

function evidenceBoxes(invoice: InvoiceOut): Box[] {
  const meta = (
    invoice.extraction as { _meta?: { boxes?: Record<string, { page: number; bbox: number[] }> } }
  )._meta;
  return Object.entries(meta?.boxes ?? {}).flatMap(([key, b]) =>
    b.bbox.length === 4 ? [{ key, page: b.page, bbox: b.bbox as Box["bbox"] }] : [],
  );
}

/** The page a field (or line item) points at. */
function pageOf(invoice: InvoiceOut, key: string): number | null {
  const line = /^line_items\[(\d+)\]/.exec(key);
  if (line) return invoice.line_items.find((l) => l.position === Number(line[1]))?.page_no ?? null;
  const field = (invoice.extraction as Record<string, { evidence?: { page?: number } }>)[key];
  return field?.evidence?.page ?? null;
}

function isTyping(target: EventTarget | null): boolean {
  return (
    target instanceof HTMLElement &&
    (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))
  );
}

export function ReviewWorkspace({ documentId }: { documentId: string }) {
  const queryClient = useQueryClient();
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const me = useSession();

  const doc = useQuery({
    queryKey: ["document", documentId],
    queryFn: () =>
      unwrap(
        api.GET("/api/v1/documents/{document_id}", {
          params: { path: { document_id: documentId } },
        }),
      ),
  });
  const finished = !!doc.data && FINISHED.has(doc.data.status);
  const results = useQuery({
    queryKey: ["document", documentId, "results"],
    queryFn: () =>
      unwrap(
        api.GET("/api/v1/documents/{document_id}/results", {
          params: { path: { document_id: documentId } },
        }),
      ),
    enabled: finished,
  });

  // Live progress while the pipeline runs; stage/status events refresh the queries above.
  const live = doc.data && (doc.data.status === "queued" || doc.data.status === "processing");
  const [progress, setProgress] = useState<string | null>(null);
  useEventStream(live ? `/api/v1/documents/${documentId}/events` : null, (message) => {
    if (message.type === "progress" || (message.type === "snapshot" && "status" in message.data)) {
      const e = message.data as {
        status: string;
        stage: string | null;
        pages_done: number;
        page_count: number | null;
      };
      setProgress(progressText(e.status, e.stage, e.pages_done, e.page_count));
    }
  });

  const invoices = results.data?.invoices ?? [];
  const requested = params.get("invoice");
  const invoice =
    invoices.find((i) => i.id === requested) ??
    invoices.find((i) => i.review_status === "needs_review") ??
    invoices[0];

  const [selected, setSelected] = useState<string | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [page, setPage] = useState<number | null>(null);
  const [notice, setNotice] = useState<{ text: string; reload?: boolean; force?: boolean } | null>(
    null,
  );
  const shownPage =
    page ??
    (Number(params.get("page")) || invoice?.page_start || results.data?.pages[0]?.page_no || 1);

  const select = useCallback(
    (key: string) => {
      setSelected(key);
      const target = invoice ? pageOf(invoice, key) : null;
      if (target) setPage(target);
    },
    [invoice],
  );

  const chooseInvoice = (id: string) => {
    const next = new URLSearchParams(params);
    next.set("invoice", id);
    next.delete("page");
    setSelected(null);
    setEditing(null);
    setPage(null);
    router.replace(`${pathname}?${next}`, { scroll: false });
  };

  const resultsKey = ["document", documentId, "results"];
  const replaceInvoice = (updated: InvoiceOut) =>
    queryClient.setQueryData<ResultsOut>(resultsKey, (old) =>
      old
        ? { ...old, invoices: old.invoices.map((i) => (i.id === updated.id ? updated : i)) }
        : old,
    );

  const onFailure = (error: unknown) => {
    if (error instanceof ApiError && error.status === 409) {
      setNotice({
        text: "Someone else changed this invoice. Reload to see their changes.",
        reload: true,
      });
    } else {
      setNotice({
        text: error instanceof ApiError ? error.detail : "That didn't save. Try again.",
      });
    }
  };

  const correct = useMutation({
    mutationFn: (vars: { invoice: InvoiceOut; path: string; value: string | null }) =>
      unwrap(
        api.PATCH("/api/v1/invoices/{invoice_id}", {
          params: { path: { invoice_id: vars.invoice.id } },
          body: {
            version: vars.invoice.version,
            changes: [{ field_path: vars.path, value: vars.value }],
          },
        }),
      ),
    onMutate: async (vars) => {
      // Optimistic: show the new header value at once; the server's answer replaces it.
      await queryClient.cancelQueries({ queryKey: resultsKey });
      const before = queryClient.getQueryData<ResultsOut>(resultsKey);
      if (!vars.path.startsWith("line_items"))
        replaceInvoice({ ...vars.invoice, [vars.path]: vars.value });
      setEditing(null);
      return { before };
    },
    onError: (error, _vars, context) => {
      if (context?.before) queryClient.setQueryData(resultsKey, context.before);
      onFailure(error);
    },
    onSuccess: (updated) => {
      replaceInvoice(updated);
      setNotice(null);
      void queryClient.invalidateQueries({ queryKey: ["document", documentId], exact: true });
    },
  });

  const decide = useMutation({
    mutationFn: (vars: { invoice: InvoiceOut; decision: "approve" | "reject" }) => {
      const options = {
        params: { path: { invoice_id: vars.invoice.id } },
        body: { version: vars.invoice.version },
      };
      return unwrap(
        vars.decision === "approve"
          ? api.POST("/api/v1/invoices/{invoice_id}/approve", options)
          : api.POST("/api/v1/invoices/{invoice_id}/reject", options),
      );
    },
    onError: onFailure,
    onSuccess: (updated) => {
      replaceInvoice(updated);
      setNotice(null);
      void queryClient.invalidateQueries({ queryKey: ["document", documentId], exact: true });
      void queryClient.invalidateQueries({ queryKey: ["documents"] });
    },
  });

  const reprocess = useMutation({
    mutationFn: (force: boolean) =>
      unwrap(
        api.POST("/api/v1/documents/{document_id}/reprocess", {
          params: { path: { document_id: documentId }, query: { force } },
        }),
      ),
    onError: (error) => {
      const canForce =
        error instanceof ApiError && error.code === "FORBIDDEN" && me.role === "admin";
      setNotice({
        text: error instanceof ApiError ? error.detail : "Reprocessing couldn't start.",
        force: canForce,
      });
    },
    onSuccess: (updated: DocumentOut) => {
      setNotice(null);
      queryClient.setQueryData(["document", documentId], updated);
      queryClient.removeQueries({ queryKey: resultsKey });
    },
  });

  const nextForReview = async () => {
    const list = await unwrap(
      api.GET("/api/v1/documents", { params: { query: { status: "needs_review", limit: 5 } } }),
    );
    const next = list.items.find((d) => d.id !== documentId);
    if (next) router.push(`/documents/${next.id}`);
    else setNotice({ text: "No other documents need review right now." });
  };

  // Keyboard: j/k move between fields, e edits, a approves, n opens the next document to review.
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.metaKey || event.ctrlKey || event.altKey || isTyping(event.target) || !invoice)
        return;
      const at = FIELD_ORDER.indexOf(selected as (typeof FIELD_ORDER)[number]);
      if (event.key === "j" || event.key === "k") {
        const next =
          event.key === "j" ? Math.min(FIELD_ORDER.length - 1, at + 1) : Math.max(0, at - 1);
        select(FIELD_ORDER[at < 0 ? 0 : next]!);
      } else if (event.key === "e" && selected) {
        setEditing(selected);
      } else if (event.key === "a" && !decide.isPending) {
        decide.mutate({ invoice, decision: "approve" });
      } else if (event.key === "n") {
        void nextForReview();
      } else {
        return;
      }
      event.preventDefault();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  if (doc.isPending) {
    return (
      <div className={styles.loading}>
        <div className={`skeleton ${styles.loadingTitle}`} />
      </div>
    );
  }
  if (doc.isError) {
    return (
      <div className={styles.message}>
        <h1>
          {doc.error instanceof ApiError && doc.error.status === 404
            ? "Document not found"
            : "This document couldn't be loaded"}
        </h1>
        <p>
          <Link href="/documents">Back to documents</Link>
        </p>
      </div>
    );
  }
  const document = doc.data;

  if (!finished) {
    const failed = document.status === "failed";
    return (
      <div className={styles.message}>
        <p className={styles.fileName}>{document.original_filename}</p>
        <h1>{failed ? "This file couldn't be processed" : "Processing"}</h1>
        {failed ? (
          <>
            <p>{document.error_detail ?? "Something went wrong while reading it."}</p>
            {document.file_available ? (
              <button
                type="button"
                className="button"
                data-variant="primary"
                disabled={reprocess.isPending}
                onClick={() => reprocess.mutate(false)}
              >
                Reprocess
              </button>
            ) : (
              <p className={styles.muted}>
                The original is no longer stored. <Link href="/inbox">Upload it again</Link>.
              </p>
            )}
          </>
        ) : (
          <p className="num" aria-live="polite">
            {progress ??
              progressText(
                document.status,
                document.stage,
                document.pages_done,
                document.page_count,
              )}
          </p>
        )}
        {notice ? (
          <p className="notice" role="alert">
            {notice.text}
          </p>
        ) : null}
      </div>
    );
  }

  const pages = results.data?.pages ?? [];
  return (
    <div className={styles.workspace}>
      <header className={styles.head}>
        <div className={styles.titleBlock}>
          <p className={styles.fileName}>{document.original_filename}</p>
          <h1>
            {invoice
              ? `Invoice ${invoice.invoice_number ?? "without a number"}`
              : "No invoices found"}
          </h1>
          {invoice?.supplier_name ? (
            <p className={styles.supplier}>{invoice.supplier_name}</p>
          ) : null}
        </div>
        {invoice ? <StatusLabel status={invoice.review_status} /> : null}
        <div className={styles.actions}>
          <button
            type="button"
            className="button"
            disabled={reprocess.isPending}
            onClick={() => reprocess.mutate(false)}
          >
            Reprocess
          </button>
          {invoice ? (
            <>
              <button
                type="button"
                className="button"
                data-variant="danger"
                disabled={decide.isPending}
                onClick={() => decide.mutate({ invoice, decision: "reject" })}
              >
                Reject
              </button>
              <button
                type="button"
                className="button"
                data-variant="primary"
                disabled={decide.isPending}
                onClick={() => decide.mutate({ invoice, decision: "approve" })}
              >
                Approve <kbd>A</kbd>
              </button>
            </>
          ) : null}
        </div>
      </header>

      {notice ? (
        <div className={`notice ${styles.notice}`} role="alert">
          <span>{notice.text}</span>
          {notice.reload ? (
            <button
              type="button"
              className="button"
              onClick={() => {
                setNotice(null);
                void results.refetch();
              }}
            >
              Reload
            </button>
          ) : null}
          {notice.force ? (
            <button
              type="button"
              className="button"
              data-variant="danger"
              onClick={() => reprocess.mutate(true)}
            >
              Reprocess anyway (replaces reviewed results)
            </button>
          ) : null}
        </div>
      ) : null}

      {invoices.length > 1 ? (
        <nav className={styles.invoiceTabs} aria-label="Invoices in this document">
          {invoices.map((inv, i) => (
            <button
              key={inv.id}
              type="button"
              className={styles.invoiceTab}
              aria-current={inv.id === invoice?.id ? "true" : undefined}
              onClick={() => chooseInvoice(inv.id)}
            >
              <span>{inv.invoice_number ?? `Invoice ${i + 1}`}</span>
              <StatusLabel status={inv.review_status} />
            </button>
          ))}
        </nav>
      ) : null}

      <div className={styles.grid}>
        <PageViewer
          documentId={documentId}
          fileName={document.original_filename}
          pages={pages}
          page={shownPage}
          onPage={setPage}
          boxes={invoice ? evidenceBoxes(invoice) : []}
          selected={selected}
          preview={preview}
        />
        {invoice ? (
          <>
            <FieldList
              invoice={invoice}
              selected={selected}
              editing={editing}
              onSelect={select}
              onEdit={setEditing}
              onSave={(path, value) => correct.mutate({ invoice, path, value })}
              onPreview={setPreview}
            />
            <ReconciliationTape
              invoice={invoice}
              selected={selected}
              onSelect={select}
              onPreview={setPreview}
            />
            <IssueList issues={invoice.issues} onSelect={select} />
          </>
        ) : results.isPending ? (
          <div className={`skeleton ${styles.loadingPanel}`} />
        ) : (
          <div className={styles.fields}>
            <p>
              No invoices were found in this file. If it has one, reprocess it or check that it is
              an invoice.
            </p>
          </div>
        )}
      </div>
      <p className={styles.keys}>
        Keys: <kbd>j</kbd> <kbd>k</kbd> move between fields, <kbd>e</kbd> edits, <kbd>a</kbd>{" "}
        approves, <kbd>n</kbd> opens the next document to review.
      </p>
    </div>
  );
}
