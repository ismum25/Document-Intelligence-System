import Link from "next/link";
import { StatusLabel } from "@/components/ui/StatusLabel";
import type { Schemas } from "@/lib/api/client";
import { formatAmount, formatDate } from "@/lib/format";
import { Snippet } from "@/lib/snippet";
import styles from "./search.module.css";

type Hit = Schemas["SearchHitOut"];

function href(hit: Hit): string {
  const params = new URLSearchParams();
  if (hit.invoice_id) params.set("invoice", hit.invoice_id);
  if (hit.page_no) params.set("page", String(hit.page_no));
  const query = params.toString();
  return `/documents/${hit.document_id}${query ? `?${query}` : ""}`;
}

export function ResultList({ hits }: { hits: Hit[] }) {
  return (
    <ol className={styles.results}>
      {hits.map((hit) => (
        <li key={`${hit.document_id}-${hit.invoice_id ?? hit.page_no}`} className={styles.result}>
          <div className={styles.resultHead}>
            <Link href={href(hit)} className={styles.resultTitle}>
              {hit.invoice_number ? `Invoice ${hit.invoice_number}` : hit.original_filename}
            </Link>
            {hit.supplier_name ? <span>{hit.supplier_name}</span> : null}
            <span className={`num ${styles.total}`}>
              {hit.total ? `${formatAmount(hit.total, hit.currency)} ${hit.currency ?? ""}` : null}
            </span>
          </div>
          <div className={styles.resultMeta}>
            {hit.invoice_date ? <span className="num">{formatDate(hit.invoice_date)}</span> : null}
            <StatusLabel status={hit.review_status ?? hit.document_status} />
            {hit.invoice_number ? (
              <span className={styles.file}>{hit.original_filename}</span>
            ) : null}
          </div>
          {hit.snippet ? (
            <p className={styles.snippet}>
              <Snippet text={hit.snippet} />
            </p>
          ) : null}
        </li>
      ))}
    </ol>
  );
}
