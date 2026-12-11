"use client";

import { Icon } from "@/components/ui/Icon";
import type { InvoiceOut } from "@/lib/api/client";
import { formatAmount, isZero, negate } from "@/lib/format";
import styles from "./tape.module.css";

type Mark = "tick" | "cross" | null;
type Row =
  | {
      kind: "entry";
      key: string;
      select: string | null;
      op: string;
      amount: string | null;
      label: string;
      mark: Mark;
      tone?: "error";
    }
  | { kind: "rule"; key: string; double?: boolean };

/**
 * The adding-machine tape: line items add up to a subtotal, plus tax, equals the total, each
 * row ticked or with the exact difference in red. Every sum and difference is computed by the
 * server (`invoice.tape`); this only lays the strings out. Clicking a row shows its evidence.
 */
export function buildTape(invoice: InvoiceOut): Row[] {
  const tape = invoice.tape;
  const rows: Row[] = invoice.line_items.map((line) => ({
    kind: "entry",
    key: `line-${line.position}`,
    select: `line_items[${line.position}]`,
    op: "",
    amount: line.amount,
    label: line.description || `Line ${line.position + 1}`,
    mark: null,
  }));
  if (rows.length) {
    rows.push({ kind: "rule", key: "r-lines" });
    rows.push({
      kind: "entry",
      key: "lines",
      select: null,
      op: "",
      amount: tape.lines_total,
      // Till receipts price lines with tax included: then the lines match the printed total.
      label: tape.lines_include_tax ? "Lines incl. tax = total" : "Lines",
      mark: tape.lines_include_tax ? "tick" : null,
    });
  }
  const linesMatch: Mark =
    tape.lines_vs_subtotal === null || tape.lines_include_tax
      ? null
      : isZero(tape.lines_vs_subtotal)
        ? "tick"
        : "cross";
  rows.push({
    kind: "entry",
    key: "subtotal",
    select: "subtotal",
    op: "",
    amount: tape.subtotal,
    label: "Subtotal",
    mark: linesMatch,
  });
  if (linesMatch === "cross" && tape.lines_vs_subtotal) {
    rows.push({
      kind: "entry",
      key: "lines-diff",
      select: "subtotal",
      op: "",
      tone: "error",
      amount: tape.lines_vs_subtotal,
      label: "Lines minus subtotal",
      mark: null,
    });
  }
  rows.push({
    kind: "entry",
    key: "tax",
    select: "tax",
    op: "+",
    amount: tape.tax,
    label: "Tax",
    mark: null,
  });
  rows.push({ kind: "rule", key: "r-sum", double: true });
  rows.push({
    kind: "entry",
    key: "computed",
    select: null,
    op: "=",
    amount: tape.computed_total,
    label: "Subtotal + tax",
    mark: null,
  });
  const totalMatch: Mark =
    tape.total_difference === null ? null : isZero(tape.total_difference) ? "tick" : "cross";
  rows.push({
    kind: "entry",
    key: "total",
    select: "total",
    op: "",
    amount: tape.total,
    label: "Printed total",
    mark: totalMatch,
  });
  if (totalMatch === "cross" && tape.total_difference) {
    // The API sends (subtotal + tax) - total; the reviewer reads "printed is this much off".
    rows.push({
      kind: "entry",
      key: "diff",
      select: "total",
      op: "",
      tone: "error",
      amount: negate(tape.total_difference),
      label: "Printed minus computed",
      mark: null,
    });
  }
  return rows;
}

function signed(row: Extract<Row, { kind: "entry" }>): boolean {
  return row.tone === "error";
}

export function ReconciliationTape({
  invoice,
  selected,
  onSelect,
  onPreview,
}: {
  invoice: InvoiceOut;
  selected: string | null;
  onSelect: (key: string) => void;
  onPreview?: (key: string | null) => void;
}) {
  const rows = buildTape(invoice);
  const balanced = !rows.some((r) => r.kind === "entry" && r.mark === "cross");
  const hasChecks = rows.some((r) => r.kind === "entry" && r.mark !== null);
  return (
    <section className={styles.wrap} aria-label="Reconciliation tape">
      <h2 className={styles.title}>Tape</h2>
      <div className={styles.tape} data-balanced={hasChecks ? balanced : undefined}>
        <ol className={styles.rows}>
          {rows.map((row) =>
            row.kind === "rule" ? (
              <li
                key={row.key}
                className={row.double ? styles.double : styles.rule}
                aria-hidden="true"
              />
            ) : (
              <li key={row.key}>
                <button
                  type="button"
                  className={styles.row}
                  data-tone={row.tone}
                  data-selected={(row.select && row.select === selected) || undefined}
                  disabled={!row.select}
                  onClick={() => row.select && onSelect(row.select)}
                  onPointerEnter={() => row.select && onPreview?.(row.select)}
                  onPointerLeave={() => onPreview?.(null)}
                >
                  <span className={styles.op} aria-hidden="true">
                    {row.op}
                  </span>
                  <span className={`amount ${styles.amount}`}>
                    {formatAmount(row.amount, invoice.currency, { signed: signed(row) })}
                  </span>
                  <span className={styles.label}>{row.label}</span>
                  <span className={styles.mark} data-mark={row.mark ?? undefined}>
                    {row.mark === "tick" ? <Icon name="check" title="Adds up" /> : null}
                    {row.mark === "cross" ? <Icon name="cross" title="Doesn't add up" /> : null}
                  </span>
                </button>
              </li>
            ),
          )}
        </ol>
        <p className={styles.foot}>
          {invoice.currency ?? "No currency"}
          {hasChecks
            ? balanced
              ? ", adds up"
              : ", doesn't add up"
            : ", not enough values to check"}
        </p>
      </div>
    </section>
  );
}
