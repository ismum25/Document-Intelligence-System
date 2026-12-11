"use client";

import { Icon, type IconName } from "@/components/ui/Icon";
import type { InvoiceOut } from "@/lib/api/client";
import { formatAmount, formatDate, formatQuantity } from "@/lib/format";
import { FIELD_LABEL, FIELD_ORDER, type FieldName } from "@/lib/labels";
import { FIELD_KIND } from "@/lib/validate";
import { FieldEditor } from "./FieldEditor";
import styles from "./review.module.css";

type Extracted = {
  value?: string | null;
  evidence?: { page?: number | null; text?: string | null } | null;
  confidence?: string;
  corrected?: boolean;
};
type Grounding = { field: string; reason: string };

export type FieldState = "ok" | "warn" | "error" | "empty";

const MARK: Record<FieldState, { icon: IconName | null; label: string }> = {
  ok: { icon: "check", label: "Checked against the page" },
  warn: { icon: "alert", label: "Needs a look" },
  error: { icon: "cross", label: "Has an error" },
  empty: { icon: null, label: "Not printed" },
};

export function extracted(invoice: InvoiceOut, field: string): Extracted {
  return ((invoice.extraction as Record<string, unknown>)[field] ?? {}) as Extracted;
}

export function fieldState(invoice: InvoiceOut, field: FieldName): FieldState {
  const issues = invoice.issues.filter((i) => i.field === field);
  if (issues.some((i) => i.severity === "error")) return "error";
  const meta = (invoice.extraction as { _meta?: { grounding?: Grounding[] } })._meta;
  const ungrounded = meta?.grounding?.some((g) => g.field === field);
  if (issues.length || ungrounded || extracted(invoice, field).confidence === "low") return "warn";
  return displayValue(invoice, field) === null ? "empty" : "ok";
}

function displayValue(invoice: InvoiceOut, field: FieldName): string | null {
  const raw = invoice[field];
  if (raw === null || raw === undefined) return null;
  if (field === "subtotal" || field === "tax" || field === "total")
    return formatAmount(raw, invoice.currency);
  if (field === "invoice_date") return formatDate(raw);
  return String(raw);
}

/** The editable value of a field, in the format the API accepts. */
export function editValue(invoice: InvoiceOut, field: FieldName): string | null {
  const raw = invoice[field];
  if (raw === null || raw === undefined) return null;
  return String(raw)
    .replace(/(\.\d*?)0+$/, "$1")
    .replace(/\.$/, "");
}

export function FieldList({
  invoice,
  selected,
  editing,
  onSelect,
  onEdit,
  onSave,
  onPreview,
}: {
  invoice: InvoiceOut;
  selected: string | null;
  editing: string | null;
  onSelect: (field: string) => void;
  onEdit: (field: string | null) => void;
  onSave: (path: string, value: string | null) => void;
  onPreview?: (field: string | null) => void;
}) {
  return (
    <section className={styles.fields} aria-label="Extracted fields">
      <h2 className={styles.panelTitle}>Fields</h2>
      <ul className={styles.fieldList}>
        {FIELD_ORDER.map((field) => {
          const state = fieldState(invoice, field);
          const value = displayValue(invoice, field);
          const ex = extracted(invoice, field);
          const mark = MARK[state];
          return (
            <li
              key={field}
              className={styles.fieldRow}
              data-selected={selected === field || undefined}
            >
              {editing === field ? (
                <>
                  <span className={styles.fieldLabel}>{FIELD_LABEL[field]}</span>
                  <FieldEditor
                    label={FIELD_LABEL[field] ?? field}
                    kind={FIELD_KIND[field] ?? "text"}
                    initial={editValue(invoice, field)}
                    onSave={(v) => onSave(field, v)}
                    onCancel={() => onEdit(null)}
                  />
                </>
              ) : (
                <>
                  <button
                    type="button"
                    className={styles.fieldButton}
                    onClick={() => onSelect(field)}
                    onPointerEnter={() => onPreview?.(field)}
                    onPointerLeave={() => onPreview?.(null)}
                    aria-current={selected === field ? "true" : undefined}
                  >
                    <span className={styles.fieldLabel}>{FIELD_LABEL[field]}</span>
                    <span
                      className={`${styles.fieldValue} ${FIELD_KIND[field] === "amount" ? "num" : ""}`}
                      data-empty={value === null || undefined}
                    >
                      {value ?? "Not printed"}
                    </span>
                    <span className={styles.mark} data-state={state}>
                      {mark.icon ? <Icon name={mark.icon} title={mark.label} /> : null}
                    </span>
                    {ex.corrected ? (
                      <span className={styles.evidence}>Corrected by a reviewer</span>
                    ) : ex.evidence?.text ? (
                      <span className={styles.evidence}>
                        “{ex.evidence.text}”{ex.evidence.page ? `, page ${ex.evidence.page}` : ""}
                      </span>
                    ) : null}
                  </button>
                  <button
                    type="button"
                    className={`button ${styles.editButton}`}
                    data-variant="quiet"
                    onClick={() => onEdit(field)}
                    aria-label={`Edit ${FIELD_LABEL[field]}`}
                  >
                    Edit
                  </button>
                </>
              )}
            </li>
          );
        })}
      </ul>
      <LineItems
        invoice={invoice}
        editing={editing}
        onEdit={onEdit}
        onSave={onSave}
        onSelect={onSelect}
      />
    </section>
  );
}

const COLUMNS = [
  { key: "description", label: "Description" },
  { key: "quantity", label: "Qty" },
  { key: "unit_price", label: "Unit price" },
  { key: "amount", label: "Amount" },
] as const;

function LineItems({
  invoice,
  editing,
  onEdit,
  onSave,
  onSelect,
}: {
  invoice: InvoiceOut;
  editing: string | null;
  onEdit: (path: string | null) => void;
  onSave: (path: string, value: string | null) => void;
  onSelect: (key: string) => void;
}) {
  const lines = invoice.line_items;
  const addPath = `line_items[${lines.length}].description`;
  return (
    <div className={styles.lines}>
      <h3 className={styles.panelTitle}>Line items</h3>
      {lines.length ? (
        <table className={styles.lineTable}>
          <thead>
            <tr>
              {COLUMNS.map((c) => (
                <th
                  key={c.key}
                  scope="col"
                  className={c.key === "description" ? undefined : styles.right}
                >
                  {c.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {lines.map((line) => (
              <tr key={line.position}>
                {COLUMNS.map((c) => {
                  const path = `line_items[${line.position}].${c.key}`;
                  const raw = line[c.key];
                  return (
                    <td
                      key={c.key}
                      className={c.key === "description" ? undefined : `num ${styles.right}`}
                    >
                      {editing === path ? (
                        <FieldEditor
                          label={`Line ${line.position + 1} ${c.label}`}
                          kind={FIELD_KIND[c.key] ?? "text"}
                          initial={
                            raw === null
                              ? null
                              : String(raw)
                                  .replace(/(\.\d*?)0+$/, "$1")
                                  .replace(/\.$/, "")
                          }
                          onSave={(v) => onSave(path, v)}
                          onCancel={() => onEdit(null)}
                        />
                      ) : (
                        <button
                          type="button"
                          className={styles.cellButton}
                          onClick={() => {
                            onSelect(`line_items[${line.position}]`);
                            onEdit(path);
                          }}
                          aria-label={`Edit line ${line.position + 1} ${c.label}`}
                        >
                          {c.key === "description"
                            ? (raw ?? "—")
                            : c.key === "quantity"
                              ? formatQuantity(raw)
                              : formatAmount(raw, invoice.currency)}
                        </button>
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className={styles.muted}>No line items were read.</p>
      )}
      {editing === addPath ? (
        <FieldEditor
          label="New line description"
          kind="text"
          initial={null}
          onSave={(v) => onSave(addPath, v)}
          onCancel={() => onEdit(null)}
        />
      ) : (
        <button
          type="button"
          className="button"
          data-variant="quiet"
          onClick={() => onEdit(addPath)}
        >
          <Icon name="plus" /> Add a line
        </button>
      )}
    </div>
  );
}
