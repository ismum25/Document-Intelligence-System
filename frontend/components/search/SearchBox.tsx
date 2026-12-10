"use client";

import { Icon } from "@/components/ui/Icon";
import styles from "./search.module.css";

export type Mode = "hybrid" | "keyword" | "semantic";
export type Filters = {
  supplier: string;
  date_from: string;
  date_to: string;
  amount_min: string;
  amount_max: string;
  currency: string;
  review_status: string;
};

const MODES: { value: Mode; label: string; hint: string }[] = [
  { value: "hybrid", label: "Best match", hint: "Words and meaning" },
  { value: "keyword", label: "Exact words", hint: "Numbers, names, codes" },
  { value: "semantic", label: "Similar meaning", hint: "Descriptions" },
];

export function SearchBox({
  q,
  mode,
  filters,
  onQ,
  onMode,
  onFilter,
}: {
  q: string;
  mode: Mode;
  filters: Filters;
  onQ: (q: string) => void;
  onMode: (mode: Mode) => void;
  onFilter: (name: keyof Filters, value: string) => void;
}) {
  return (
    <div className={styles.box}>
      <label className={styles.query}>
        <span className="visually-hidden">Search invoices</span>
        <Icon name="search" className={styles.queryIcon} />
        <input
          className="input"
          type="search"
          value={q}
          maxLength={200}
          placeholder="Invoice number, supplier, item, amount…"
          onChange={(e) => onQ(e.target.value)}
        />
      </label>
      <fieldset className={styles.modes}>
        <legend className="visually-hidden">Match</legend>
        {MODES.map((m) => (
          <label key={m.value} className={styles.mode} title={m.hint}>
            <input
              type="radio"
              name="mode"
              value={m.value}
              checked={mode === m.value}
              onChange={() => onMode(m.value)}
            />
            {m.label}
          </label>
        ))}
      </fieldset>
      <div className={styles.filters}>
        <label className="field-label">
          Supplier
          <input
            className="input"
            value={filters.supplier}
            maxLength={200}
            onChange={(e) => onFilter("supplier", e.target.value)}
          />
        </label>
        <label className="field-label">
          Dated from
          <input
            className="input"
            type="date"
            value={filters.date_from}
            onChange={(e) => onFilter("date_from", e.target.value)}
          />
        </label>
        <label className="field-label">
          to
          <input
            className="input"
            type="date"
            value={filters.date_to}
            onChange={(e) => onFilter("date_to", e.target.value)}
          />
        </label>
        <label className="field-label">
          Total from
          <input
            className="input num"
            inputMode="decimal"
            value={filters.amount_min}
            size={8}
            onChange={(e) => onFilter("amount_min", e.target.value)}
          />
        </label>
        <label className="field-label">
          to
          <input
            className="input num"
            inputMode="decimal"
            value={filters.amount_max}
            size={8}
            onChange={(e) => onFilter("amount_max", e.target.value)}
          />
        </label>
        <label className="field-label">
          Currency
          <input
            className="input"
            value={filters.currency}
            maxLength={3}
            size={4}
            placeholder="EUR"
            onChange={(e) => onFilter("currency", e.target.value.toUpperCase())}
          />
        </label>
        <label className="field-label">
          Review
          <select
            className="select"
            value={filters.review_status}
            onChange={(e) => onFilter("review_status", e.target.value)}
          >
            <option value="">Any</option>
            <option value="needs_review">Needs review</option>
            <option value="auto_approved">Auto-approved</option>
            <option value="approved">Approved</option>
            <option value="rejected">Rejected</option>
          </select>
        </label>
      </div>
    </div>
  );
}
