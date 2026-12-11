import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const uploadBatch = vi.fn();
vi.mock("@/lib/upload", async (actual) => ({
  ...(await actual<typeof import("@/lib/upload")>()),
  uploadBatch: (...args: unknown[]) => uploadBatch(...args),
}));

class FakeEventSource {
  static last: FakeEventSource | null = null;
  readyState = 1;
  listeners = new Map<string, (e: MessageEvent) => void>();
  onerror: (() => void) | null = null;
  constructor(readonly url: string) {
    FakeEventSource.last = this;
  }
  addEventListener(type: string, fn: (e: MessageEvent) => void) {
    this.listeners.set(type, fn);
  }
  emit(type: string, data: unknown) {
    this.listeners.get(type)?.({ data: JSON.stringify(data) } as MessageEvent);
  }
  close() {
    this.readyState = 2;
  }
}
vi.stubGlobal("EventSource", Object.assign(FakeEventSource, { CLOSED: 2 }));

const { BatchRows } = await import("@/components/upload/UploadQueue");
const { ApiError } = await import("@/lib/api/client");

function wrap(children: ReactNode) {
  const client = new QueryClient();
  return (
    <QueryClientProvider client={client}>
      <table>
        <tbody>{children}</tbody>
      </table>
    </QueryClientProvider>
  );
}

const file = new File(["%PDF-1.7"], "invoice.pdf", { type: "application/pdf" });
const DOC = "22222222-2222-7222-8222-222222222222";

describe("UploadQueue", () => {
  beforeEach(() => {
    uploadBatch.mockReset(); // a returned function would run as teardown
  });

  it("goes from uploading to live processing to needs review", async () => {
    uploadBatch.mockImplementation(
      async (_files: File[], _key: string, onProgress: (l: number, t: number) => void) => {
        onProgress(50, 100);
        return {
          batch_id: "b1",
          documents: [
            {
              id: DOC,
              original_filename: "invoice.pdf",
              status: "queued",
              error_code: null,
              error_detail: null,
              duplicate_of: null,
            },
          ],
        };
      },
    );
    render(wrap(<BatchRows batch={{ key: "batch-1", files: [file] }} />));
    expect(await screen.findByText("Waiting to start")).toBeInTheDocument();
    expect(uploadBatch).toHaveBeenCalledWith([file], "batch-1", expect.any(Function));
    await waitFor(() => expect(FakeEventSource.last).not.toBeNull());
    const stream = FakeEventSource.last!;
    expect(stream.url).toBe("/api/v1/batches/b1/events");
    stream.emit("progress", {
      document_id: DOC,
      batch_id: "b1",
      status: "processing",
      stage: "ocr",
      pages_done: 2,
      page_count: 5,
      error_code: null,
    });
    expect(await screen.findByText("Reading pages 2 of 5")).toBeInTheDocument();
    stream.emit("progress", {
      document_id: DOC,
      batch_id: "b1",
      status: "needs_review",
      stage: "indexing",
      pages_done: 5,
      page_count: 5,
      error_code: null,
    });
    expect(await screen.findByRole("link", { name: "Review" })).toHaveAttribute(
      "href",
      `/documents/${DOC}`,
    );
  });

  it("shows the server's reason for a rejected file", async () => {
    uploadBatch.mockResolvedValue({
      batch_id: "b2",
      documents: [
        {
          id: DOC,
          original_filename: "x.pdf",
          status: "failed",
          error_code: "UNSUPPORTED_TYPE",
          error_detail: "This type isn't supported",
          duplicate_of: null,
        },
      ],
    });
    render(wrap(<BatchRows batch={{ key: "batch-2", files: [file] }} />));
    expect(await screen.findByText("This type isn't supported")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("offers a retry with the same key when the upload fails", async () => {
    uploadBatch.mockRejectedValueOnce(new ApiError(0, "NETWORK", "The upload was interrupted."));
    render(wrap(<BatchRows batch={{ key: "batch-3", files: [file] }} />));
    const retry = await screen.findByRole("button", { name: "Retry upload" });
    expect(screen.getByText("The upload was interrupted.")).toBeInTheDocument();
    uploadBatch.mockResolvedValueOnce({ batch_id: "b3", documents: [] });
    retry.click();
    expect(uploadBatch).toHaveBeenLastCalledWith([file], "batch-3", expect.any(Function));
  });
});
