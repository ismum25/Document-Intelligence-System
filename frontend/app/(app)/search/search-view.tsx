"use client";

import { keepPreviousData, useInfiniteQuery } from "@tanstack/react-query";
import { useDeferredValue, useState } from "react";
import { ResultList } from "@/components/search/ResultList";
import { type Filters, type Mode, SearchBox } from "@/components/search/SearchBox";
import { api, unwrap } from "@/lib/api/client";
import { DECIMAL } from "@/lib/validate";
import styles from "./search-page.module.css";

const EMPTY: Filters = {
  supplier: "",
  date_from: "",
  date_to: "",
  amount_min: "",
  amount_max: "",
  currency: "",
  review_status: "",
};

/** Only well-formed filter values are sent (the API would reject the rest with a 422). */
function cleanFilters(f: Filters) {
  const amount = (v: string) => (DECIMAL.test(v.trim()) ? v.trim() : undefined);
  return {
    supplier: f.supplier.trim() || undefined,
    date_from: f.date_from || undefined,
    date_to: f.date_to || undefined,
    amount_min: amount(f.amount_min),
    amount_max: amount(f.amount_max),
    currency: /^[A-Z]{3}$/.test(f.currency) ? f.currency : undefined,
    review_status: (f.review_status || undefined) as
      | "auto_approved"
      | "needs_review"
      | "approved"
      | "rejected"
      | undefined,
  };
}

export function SearchView() {
  const [q, setQ] = useState("");
  const [mode, setMode] = useState<Mode>("hybrid");
  const [filters, setFilters] = useState<Filters>(EMPTY);
  // Typing stays responsive: the query runs on the deferred values.
  const deferredQ = useDeferredValue(q.trim());
  const deferredFilters = useDeferredValue(filters);
  const query = cleanFilters(deferredFilters);
  const active = !!deferredQ || Object.values(query).some(Boolean);

  const results = useInfiniteQuery({
    queryKey: ["search", deferredQ, mode, query],
    queryFn: ({ pageParam }) =>
      unwrap(
        api.GET("/api/v1/search", {
          params: { query: { q: deferredQ, mode, ...query, cursor: pageParam, limit: 20 } },
        }),
      ),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    enabled: active,
    placeholderData: keepPreviousData,
  });

  const hits = results.data?.pages.flatMap((p) => p.items) ?? [];
  const stale = q.trim() !== deferredQ || results.isPlaceholderData;

  return (
    <div className={styles.page}>
      <h1>Search</h1>
      <SearchBox
        q={q}
        mode={mode}
        filters={filters}
        onQ={setQ}
        onMode={setMode}
        onFilter={(name, value) => setFilters((f) => ({ ...f, [name]: value }))}
      />
      <div aria-live="polite" className={styles.summary} data-stale={stale || undefined}>
        {!active
          ? "Search by invoice number, supplier, line item or amount, or narrow by the filters."
          : results.isPending
            ? "Searching…"
            : results.isError
              ? `Search failed. ${results.error.message}`
              : hits.length
                ? `${hits.length}${results.hasNextPage ? "+" : ""} result${hits.length === 1 ? "" : "s"}`
                : "No invoices match. Try fewer words, or switch to Similar meaning."}
      </div>
      <div data-stale={stale || undefined} className={styles.list}>
        <ResultList hits={hits} />
      </div>
      {results.hasNextPage ? (
        <button
          type="button"
          className="button"
          disabled={results.isFetchingNextPage}
          onClick={() => results.fetchNextPage()}
        >
          {results.isFetchingNextPage ? "Loading…" : "Show more"}
        </button>
      ) : null}
    </div>
  );
}
