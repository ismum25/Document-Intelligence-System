import path from "node:path";
import { expect, type Page, test } from "@playwright/test";
import type { DocumentOut } from "../../lib/api/client";
import { FIXTURES } from "./helpers";

const ID = "22222222-2222-7222-8222-222222222222";

async function progress(page: Page, doc: DocumentOut) {
  await page.evaluate(
    (event) => {
      const win = window as unknown as {
        previewStreams: { emit: (name: string, data: unknown) => void }[];
      };
      win.previewStreams.at(-1)?.emit("progress", event);
    },
    {
      document_id: ID,
      batch_id: "preview-batch",
      status: doc.status,
      stage: doc.stage,
      pages_done: doc.pages_done,
      page_count: doc.page_count,
      error_code: doc.error_code,
    },
  );
}

test("live previews follow real page availability and support pause and manual navigation", async ({
  page,
  context,
  baseURL,
}, testInfo) => {
  const doc: DocumentOut = {
    id: ID,
    batch_id: "preview-batch",
    original_filename: "Sample invoice batch.pdf",
    detected_type: "pdf",
    mime_type: "application/pdf",
    size_bytes: 10240,
    status: "queued",
    stage: null,
    page_count: 3,
    pages_done: 0,
    error_code: null,
    error_detail: null,
    duplicate_of: null,
    file_available: true,
    created_at: "2026-12-11T00:00:00Z",
    updated_at: "2026-12-11T00:00:00Z",
    completed_at: null,
  };
  let available = 0;
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await context.addCookies([
    {
      name: "__Host-session",
      value: "ui-test",
      url: baseURL!,
      secure: true,
      httpOnly: true,
      sameSite: "Lax",
    },
  ]);
  await page.addInitScript(() => {
    class PreviewStream {
      static CLOSED = 2;
      readyState = 1;
      listeners = new Map<string, (event: { data: string }) => void>();
      constructor() {
        const win = window as unknown as { previewStreams: PreviewStream[] };
        win.previewStreams ??= [];
        win.previewStreams.push(this);
      }
      addEventListener(name: string, listener: (event: { data: string }) => void) {
        this.listeners.set(name, listener);
      }
      emit(name: string, data: unknown) {
        this.listeners.get(name)?.({ data: JSON.stringify(data) });
      }
      close() {
        this.readyState = 2;
      }
    }
    Object.defineProperty(window, "EventSource", { value: PreviewStream });
  });
  // API fixtures isolate the browser test from credentials, workers and paid AI calls.
  await page.route("**/api/v1/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/auth/me"))
      return route.fulfill({
        json: {
          id: "preview-user",
          email: "reviewer@example.com",
          role: "reviewer",
          csrf_token: "preview",
        },
      });
    if (url.pathname === "/api/v1/documents" && route.request().method() === "POST")
      return route.fulfill({ status: 202, json: { batch_id: "preview-batch", documents: [doc] } });
    if (url.pathname === "/api/v1/documents")
      return route.fulfill({ json: { items: [], next_cursor: null } });
    if (url.pathname.endsWith("/results"))
      return route.fulfill({
        json: {
          document_id: ID,
          status: doc.status,
          invoices: [],
          pages: Array.from({ length: available }, (_, i) => ({
            page_no: i + 1,
            source: "ocr",
            has_image: true,
            width: 1000,
            height: 1300,
            sheet_name: null,
            ocr_confidence: 0.94,
          })),
        },
      });
    if (url.pathname.endsWith("/image"))
      return route.fulfill({ path: path.join(FIXTURES, "invoice.png"), contentType: "image/png" });
    return route.fulfill({ json: doc });
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto("/inbox");
  await expect(page.getByRole("heading", { name: "Watch your document take shape" })).toBeVisible();
  const chooser = page.waitForEvent("filechooser");
  await page.getByText("Choose files", { exact: true }).click();
  await (await chooser).setFiles({
    name: doc.original_filename,
    mimeType: "application/pdf",
    buffer: Buffer.from("%PDF-ui-fixture"),
  });
  await expect
    .poll(() =>
      page.evaluate(
        () => (window as unknown as { previewStreams?: unknown[] }).previewStreams?.length ?? 0,
      ),
    )
    .toBeGreaterThan(0);
  doc.status = "processing";
  doc.stage = "ocr";
  doc.pages_done = 1;
  available = 1;
  await progress(page, doc);
  await expect(page.getByAltText("Page 1 of Sample invoice batch.pdf")).toBeVisible();
  // Same stage, new page count: the page feed must still refresh.
  doc.pages_done = 3;
  available = 3;
  await progress(page, doc);
  await expect(page.getByAltText("Page 2 of Sample invoice batch.pdf")).toBeVisible();
  await page.getByRole("button", { name: "Pause preview" }).click();
  await page.waitForTimeout(2200); // Longer than the follow interval: pausing must hold page 2.
  await expect(page.getByAltText("Page 2 of Sample invoice batch.pdf")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("processing-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole("button", { name: "Next page" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
  await page.screenshot({ path: testInfo.outputPath("processing-mobile.png"), fullPage: true });
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(page.getByAltText("Page 3 of Sample invoice batch.pdf")).toBeVisible();
  await page.getByRole("button", { name: "Show page 1" }).click();
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.getByRole("button", { name: "Follow pages" }).click();
  await expect(page.getByAltText("Page 2 of Sample invoice batch.pdf")).toBeVisible();
  doc.status = "needs_review";
  doc.stage = "indexing";
  await progress(page, doc);
  await expect(page.getByRole("link", { name: "Review document", exact: true })).toHaveAttribute(
    "href",
    `/documents/${ID}`,
  );
  expect(errors).toEqual([]);
});
