import path from "node:path";
import { expect, test } from "@playwright/test";
import { FIXTURES, signIn } from "./helpers";

test("upload a mixed batch, review and correct an invoice, approve it, find it in search", async ({
  page,
}) => {
  await signIn(page);

  // Upload: a digital invoice, a damaged PDF and a German CSV ledger.
  await page
    .locator('input[type="file"]')
    .setInputFiles([
      path.join(FIXTURES, "digital_invoice.pdf"),
      path.join(FIXTURES, "corrupt.pdf"),
      path.join(FIXTURES, "ledger_cp1252.csv"),
    ]);
  const invoiceRow = page.getByRole("row", { name: /digital_invoice\.pdf/ });
  const corruptRow = page.getByRole("row", { name: /corrupt\.pdf/ });
  // Live progress over SSE until each file finishes.
  await expect(invoiceRow.getByRole("link", { name: /Review|Open/ })).toBeVisible({
    timeout: 90_000,
  });
  await expect(corruptRow).toContainText("Failed", { timeout: 60_000 });
  await expect(corruptRow).toContainText(/damaged|couldn't be read|corrupt/i);
  await expect(page.getByRole("row", { name: /ledger_cp1252\.csv/ }).getByRole("link")).toBeVisible(
    { timeout: 60_000 },
  );

  // A failed file can be retried; a damaged file fails again with its reason.
  await corruptRow.getByRole("button", { name: "Retry" }).click();
  await expect(corruptRow.getByRole("button", { name: /Retry/ })).toBeVisible();

  // Review workspace: page image, fields with evidence, the tape.
  await invoiceRow.getByRole("link", { name: /Review|Open/ }).click();
  await expect(page.getByRole("heading", { name: /Invoice INV-2026-001/ })).toBeVisible();
  await expect(page.getByRole("img", { name: /Page 1 of digital_invoice\.pdf/ })).toBeVisible();
  const tape = page.getByRole("region", { name: "Reconciliation tape" });
  await expect(tape).toContainText("Printed total");

  // Correct the customer, then approve.
  await page.getByRole("button", { name: "Edit Customer" }).click();
  const input = page.getByRole("textbox", { name: "Customer" });
  await input.fill("Globex Corporation (EU)");
  await input.press("Enter");
  await expect(page.getByRole("region", { name: "Extracted fields" })).toContainText(
    "Globex Corporation (EU)",
  );
  await expect(page.getByText("Corrected by a reviewer")).toBeVisible();
  await page.getByRole("button", { name: /^Approve/ }).click();
  await expect(page.locator(".status").filter({ hasText: "Approved" }).first()).toBeVisible();

  // Search finds it (exact words), with the match highlighted.
  await page.getByRole("link", { name: "Search" }).click();
  await page.getByRole("radio", { name: "Exact words" }).check();
  await page.getByRole("searchbox", { name: "Search invoices" }).fill("INV-2026-001");
  const result = page.getByRole("link", { name: "Invoice INV-2026-001" }).first();
  await expect(result).toBeVisible();
  await expect(page.locator("mark").first()).toBeVisible();
});
