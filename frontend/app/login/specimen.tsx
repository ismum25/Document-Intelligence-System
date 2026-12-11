"use client";

import { useEffect, useState } from "react";
import { ReconciliationTape } from "@/components/review/ReconciliationTape";
import type { InvoiceOut } from "@/lib/api/client";
import styles from "./specimen.module.css";

/* An invented invoice (no real supplier or data) that shows what review looks like: each
   number traced to where it is printed, and the server's tape adding it up. */
const LINES = [
  { description: "Ergonomic chair", quantity: "2", unit_price: "189.00", amount: "378.00" },
  { description: "Desk lamp", quantity: "3", unit_price: "42.50", amount: "127.50" },
  { description: "Cable tray", quantity: "4", unit_price: "12.00", amount: "48.00" },
];

export const SPECIMEN: InvoiceOut = {
  id: "00000000-0000-7000-8000-000000000000",
  segment_no: 0,
  page_start: 1,
  page_end: 1,
  sheet_row: null,
  invoice_number: "NH-2026-0418",
  invoice_date: "2026-03-14",
  supplier_name: "Noordhaven Kantoor B.V.",
  customer_name: "Brightline Logistics",
  subtotal: "553.50",
  tax: "116.24",
  total: "669.74",
  currency: "EUR",
  review_status: "needs_review",
  provider: null,
  model: null,
  prompt_version: null,
  prompt_hash: null,
  input_tokens: null,
  output_tokens: null,
  version: 1,
  extraction: {},
  line_items: LINES.map((line, position) => ({ position, page_no: 1, ...line })),
  issues: [],
  tape: {
    lines_total: "553.50",
    subtotal: "553.50",
    tax: "116.24",
    computed_total: "669.74",
    total: "669.74",
    lines_vs_subtotal: "0.00",
    lines_include_tax: false,
    total_difference: "0.00",
  },
};

const SEQUENCE = ["line_items[0]", "line_items[1]", "line_items[2]", "subtotal", "tax", "total"];

export function Specimen() {
  const [step, setStep] = useState(-1);
  const [hovered, setHovered] = useState<string | null>(null);

  // One pass on arrival: every number lights up with its source, ending on the total.
  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      setStep(SEQUENCE.length - 1);
      return;
    }
    let at = -1;
    const timer = window.setInterval(() => {
      at += 1;
      setStep(at);
      if (at >= SEQUENCE.length - 1) window.clearInterval(timer);
    }, 700);
    return () => window.clearInterval(timer);
  }, []);

  const active = hovered ?? SEQUENCE[step] ?? null;
  const source = (key: string) => ({
    "data-active": active === key || undefined,
    onPointerEnter: () => setHovered(key),
    onPointerLeave: () => setHovered(null),
  });

  return (
    <figure className={styles.specimen}>
      <div className={styles.desk}>
        <div className={styles.sheet} aria-hidden="true">
          <p className={styles.supplier}>{SPECIMEN.supplier_name}</p>
          <p className={styles.meta}>
            Invoice {SPECIMEN.invoice_number}
            <br />
            14 March 2026
          </p>
          <table className={styles.lines}>
            <tbody>
              {LINES.map((line, i) => (
                <tr key={line.description}>
                  <td>
                    {line.quantity} × {line.description}
                  </td>
                  <td className="num">
                    <span className={styles.value} {...source(`line_items[${i}]`)}>
                      {line.amount}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr>
                <td>Subtotal</td>
                <td className="num">
                  <span className={styles.value} {...source("subtotal")}>
                    553.50
                  </span>
                </td>
              </tr>
              <tr>
                <td>VAT 21%</td>
                <td className="num">
                  <span className={styles.value} {...source("tax")}>
                    116.24
                  </span>
                </td>
              </tr>
              <tr className={styles.total}>
                <td>Total EUR</td>
                <td className="num">
                  <span className={styles.value} {...source("total")}>
                    669.74
                  </span>
                </td>
              </tr>
            </tfoot>
          </table>
        </div>
        <div className={styles.tape}>
          <ReconciliationTape
            invoice={SPECIMEN}
            selected={active}
            onSelect={setHovered}
            onPreview={setHovered}
          />
        </div>
      </div>
      <figcaption className={styles.caption}>
        Every value points to where it is printed, and the sums are checked on the server. Point at
        a line on the tape to find it on the invoice.
      </figcaption>
    </figure>
  );
}
