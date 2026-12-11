import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UploadRow } from "@/components/upload/UploadQueue";
import type { ResultsOut } from "@/lib/api/client";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("@/lib/api/client", async (actual) => ({
  ...(await actual<typeof import("@/lib/api/client")>()),
  api: { GET: get },
}));
const { ProcessingPreview } = await import("@/components/upload/ProcessingPreview");
const ID = "22222222-2222-7222-8222-222222222222";
const row: UploadRow = {
  id: "batch:0",
  documentId: ID,
  name: "invoices.pdf",
  size: 1200,
  status: "processing",
  stage: "ocr",
  pagesDone: 1,
  pageCount: 3,
};
function result(count: number): ResultsOut {
  return {
    document_id: ID,
    status: "processing",
    invoices: [],
    pages: Array.from({ length: count }, (_, i) => ({
      page_no: i + 1,
      source: "ocr",
      has_image: true,
      width: 600,
      height: 800,
      sheet_name: null,
      ocr_confidence: 0.94,
    })),
  };
}
function setup(value: UploadRow = row) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ProcessingPreview row={value} />
    </QueryClientProvider>,
  );
  return client;
}
describe("ProcessingPreview", () => {
  beforeEach(() => {
    get.mockImplementation((url: string) =>
      Promise.resolve({
        response: new Response(),
        data: url.endsWith("/results")
          ? result(1)
          : { status: "processing", stage: "ocr", pages_done: 1, page_count: 3 },
      }),
    );
  });
  afterEach(() => vi.useRealTimers());

  it("follows new pages in order and lets the user pause, navigate and resume", async () => {
    const client = setup();
    // Later polls must see the same newly completed pages as the progress refresh.
    get.mockImplementation((url: string) =>
      Promise.resolve({
        response: new Response(),
        data: url.endsWith("/results")
          ? result(3)
          : { status: "processing", stage: "ocr", pages_done: 3, page_count: 3 },
      }),
    );
    fireEvent.load(await screen.findByAltText("Page 1 of invoices.pdf"));
    vi.useFakeTimers();
    act(() => {
      client.setQueryData(["document", ID, "results"], result(3));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1800);
    });
    expect(screen.getByAltText("Page 2 of invoices.pdf")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pause preview" }));
    fireEvent.load(screen.getByAltText("Page 2 of invoices.pdf"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(screen.getByAltText("Page 2 of invoices.pdf")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(screen.getByAltText("Page 3 of invoices.pdf")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show page 1" }));
    fireEvent.load(screen.getByAltText("Page 1 of invoices.pdf"));
    fireEvent.click(screen.getByRole("button", { name: "Follow pages" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1800);
    });
    expect(screen.getByAltText("Page 2 of invoices.pdf")).toBeInTheDocument();
  });

  it("explains spreadsheet previews and offers the extracted result", async () => {
    get.mockImplementation((url: string) =>
      Promise.resolve({
        response: new Response(),
        data: url.endsWith("/results")
          ? {
              ...result(1),
              pages: [
                {
                  ...result(1).pages[0],
                  source: "spreadsheet",
                  has_image: false,
                  sheet_name: "Sales ledger",
                },
              ],
            }
          : { status: "completed", stage: "indexing", pages_done: 1, page_count: 1 },
      }),
    );
    setup({ ...row, name: "ledger.xlsx", status: "completed" });
    expect(await screen.findByRole("heading", { name: "Sales ledger" })).toBeInTheDocument();
    expect(screen.getByText(/Spreadsheet values are read directly from cells/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open document" })).toHaveAttribute(
      "href",
      `/documents/${ID}`,
    );
  });

  it("recovers from an image-load failure without losing page controls", async () => {
    setup();
    fireEvent.error(await screen.findByAltText("Page 1 of invoices.pdf"));
    expect(screen.getByRole("heading", { name: "Page image unavailable" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry page image" }));
    expect(screen.getByAltText("Page 1 of invoices.pdf")).toBeInTheDocument();
  });

  it("bounds navigation for a large document", async () => {
    get.mockImplementation((url: string) =>
      Promise.resolve({
        response: new Response(),
        data: url.endsWith("/results")
          ? result(2000)
          : { status: "completed", stage: "indexing", pages_done: 2000, page_count: 2000 },
      }),
    );
    setup();
    await screen.findByAltText("Page 1 of invoices.pdf");
    expect(screen.getAllByRole("button", { name: /^Show page/ })).toHaveLength(7);
    fireEvent.click(screen.getByRole("button", { name: "Latest" }));
    expect(screen.getByAltText("Page 2000 of invoices.pdf")).toBeInTheDocument();
  });
});
