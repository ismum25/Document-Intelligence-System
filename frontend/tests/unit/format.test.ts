import { describe, expect, it } from "vitest";
import { formatAmount, formatDate, formatQuantity, isZero, negate } from "@/lib/format";
import { validateField } from "@/lib/validate";

describe("formatAmount", () => {
  it("formats the decimal string exactly, never through a float", () => {
    expect(formatAmount("1234.5600", "EUR", { locale: "en-US" })).toBe("1,234.56");
    expect(formatAmount("1234.5600", "EUR", { locale: "de-DE" })).toBe("1.234,56");
    // 0.1 + 0.2 style float noise can't appear: the string is formatted as is.
    expect(formatAmount("0.3000", "USD", { locale: "en-US" })).toBe("0.30");
    expect(formatAmount("99999999999999.9999", "USD", { locale: "en-US" })).toBe(
      "99,999,999,999,999.9999",
    );
  });

  it("follows the currency's minor units and shows extra precision only when present", () => {
    expect(formatAmount("1500.0000", "JPY", { locale: "en-US" })).toBe("1,500");
    expect(formatAmount("12.3450", "EUR", { locale: "en-US" })).toBe("12.345");
    expect(formatAmount("-20.0000", "USD", { locale: "en-US", signed: true })).toBe("-20.00");
    expect(formatAmount("20.0000", "USD", { locale: "en-US", signed: true })).toBe("+20.00");
    expect(formatAmount(null, "USD")).toBe("—");
  });

  it("handles quantities, signs and dates as text", () => {
    expect(formatQuantity("10.0000", "en-US")).toBe("10");
    expect(formatQuantity("2.5000", "en-US")).toBe("2.5");
    expect(negate("-20.00")).toBe("20.00");
    expect(negate("20.00")).toBe("-20.00");
    expect(isZero("0.0000") && isZero("-0.00") && !isZero("0.01")).toBe(true);
    expect(formatDate("2026-03-14", "en-US")).toBe("Mar 14, 2026");
  });
});

describe("validateField", () => {
  it("uses the API's rules", () => {
    expect(validateField("amount", "1234.56")).toBeNull();
    expect(validateField("amount", "1,234.56")).toMatch(/plain number/);
    expect(validateField("amount", "1e5")).toMatch(/plain number/);
    expect(validateField("date", "2026-02-30")).toMatch(/2026-03-14/);
    expect(validateField("date", "2026-02-28")).toBeNull();
    expect(validateField("currency", "eur")).toBeNull();
    expect(validateField("currency", "EURO")).toMatch(/3-letter/);
    expect(validateField("text", "")).toBeNull();
  });
});
