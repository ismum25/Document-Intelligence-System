/**
 * Display-only formatting. Amounts arrive from the API as decimal strings and are formatted
 * from the string itself (Intl.NumberFormat accepts numeric strings exactly): no money ever
 * becomes a JavaScript float, and nothing here does arithmetic.
 */

const DECIMAL = /^-?\d+(\.\d+)?$/;

function currencyDigits(currency: string | null | undefined): number {
  if (!currency) return 2;
  try {
    return (
      new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions()
        .maximumFractionDigits ?? 2
    );
  } catch {
    return 2;
  }
}

/** Digits after the point once trailing zeros are dropped ("1190.5000" -> 1). */
function significantDecimals(value: string): number {
  const fraction = value.split(".")[1] ?? "";
  return fraction.replace(/0+$/, "").length;
}

export function formatAmount(
  value: string | null | undefined,
  currency?: string | null,
  options: { signed?: boolean; locale?: string } = {},
): string {
  if (value === null || value === undefined || value === "") return "—";
  if (!DECIMAL.test(value)) return value;
  const digits = currencyDigits(currency);
  const format = new Intl.NumberFormat(options.locale, {
    minimumFractionDigits: digits,
    maximumFractionDigits: Math.max(digits, Math.min(4, significantDecimals(value))),
    signDisplay: options.signed ? "exceptZero" : "auto",
  });
  return format.format(value as Intl.StringNumericLiteral);
}

/** Is this decimal string zero? (String test, not arithmetic.) */
export function isZero(value: string | null | undefined): boolean {
  return !!value && /^-?0+(\.0+)?$/.test(value);
}

export function formatDate(iso: string | null | undefined, locale?: string): string {
  if (!iso) return "—";
  const [y, m, d] = iso.slice(0, 10).split("-").map(Number);
  if (!y || !m || !d) return iso;
  return new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" }).format(
    new Date(Date.UTC(y, m - 1, d)),
  );
}

export function formatDateTime(iso: string | null | undefined, locale?: string): string {
  if (!iso) return "—";
  return new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" }).format(
    new Date(iso),
  );
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let size = bytes / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit++;
  }
  return `${size.toFixed(size < 10 ? 1 : 0)} ${units[unit]}`;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 90) return `${Math.round(seconds)} s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  return `${(seconds / 3600).toFixed(1)} h`;
}

/** Quantities: no forced decimals ("10", "2.5"). */
export function formatQuantity(value: string | null | undefined, locale?: string): string {
  if (value === null || value === undefined || value === "") return "—";
  if (!DECIMAL.test(value)) return value;
  return new Intl.NumberFormat(locale, { maximumFractionDigits: 4 }).format(
    value as Intl.StringNumericLiteral,
  );
}

/** Flip the sign of a decimal string (text only: "12.50" <-> "-12.50"). */
export function negate(value: string): string {
  if (isZero(value)) return value;
  return value.startsWith("-") ? value.slice(1) : `-${value}`;
}
