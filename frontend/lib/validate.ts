/** Client-side checks for corrections, the same rules the API applies (it re-checks them). */

export const DECIMAL = /^-?\d{1,14}(\.\d{1,4})?$/; // schemas.common.DecimalStr
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const CURRENCY = /^[A-Z]{3}$/;

export type FieldKind = "amount" | "date" | "currency" | "text";

export const FIELD_KIND: Record<string, FieldKind> = {
  invoice_number: "text",
  invoice_date: "date",
  supplier_name: "text",
  customer_name: "text",
  subtotal: "amount",
  tax: "amount",
  total: "amount",
  currency: "currency",
  description: "text",
  quantity: "amount",
  unit_price: "amount",
  amount: "amount",
};

function validDate(value: string): boolean {
  if (!ISO_DATE.test(value)) return false;
  const [y, m, d] = value.split("-").map(Number);
  const date = new Date(Date.UTC(y ?? 0, (m ?? 1) - 1, d ?? 0));
  return date.getUTCFullYear() === y && date.getUTCMonth() + 1 === m && date.getUTCDate() === d;
}

/** null when the value is acceptable (empty clears the field), else what to fix. */
export function validateField(kind: FieldKind, raw: string): string | null {
  const value = raw.trim();
  if (!value) return null;
  switch (kind) {
    case "amount":
      return DECIMAL.test(value) ? null : "Use a plain number such as 1234.56";
    case "date":
      return validDate(value) ? null : "Use a date such as 2026-03-14";
    case "currency":
      return CURRENCY.test(value.toUpperCase()) ? null : "Use a 3-letter code such as EUR";
    default:
      return value.length > 500 ? "Keep it under 500 characters" : null;
  }
}
