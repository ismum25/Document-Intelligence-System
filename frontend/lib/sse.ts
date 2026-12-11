"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { logger } from "@/lib/logger";

export type ProgressEvent = {
  document_id: string;
  batch_id: string;
  status: string;
  stage: string | null;
  pages_done: number;
  page_count: number | null;
  error_code: string | null;
};
export type StreamMessage =
  | { type: "snapshot"; data: ProgressEvent | { batch_id: string; documents: ProgressEvent[] } }
  | { type: "progress"; data: ProgressEvent }
  | { type: "end" };

const MAX_BACKOFF_MS = 30_000;

/**
 * Subscribe to an SSE progress stream. EventSource retries dropped connections itself; when
 * the server refuses (e.g. 429, too many streams) we back off and reconnect. Stage and status
 * changes invalidate the matching TanStack Query caches. Closes on `end` and on unmount.
 */
export function useEventStream(url: string | null, onMessage: (message: StreamMessage) => void) {
  const handler = useRef(onMessage);
  const queryClient = useQueryClient();

  useEffect(() => {
    handler.current = onMessage;
  });

  useEffect(() => {
    if (!url) return;
    let source: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    let finished = false;
    const seen = new Map<string, string>();

    const invalidate = (event: ProgressEvent) => {
      const key = `${event.status}|${event.stage}|${event.pages_done}|${event.page_count}`;
      if (seen.get(event.document_id) === key) return;
      seen.set(event.document_id, key);
      void queryClient.invalidateQueries({ queryKey: ["document", event.document_id] });
      void queryClient.invalidateQueries({ queryKey: ["documents"] });
    };

    const connect = () => {
      source = new EventSource(url, { withCredentials: true });
      source.addEventListener("snapshot", (e) => {
        attempt = 0;
        const data: StreamMessage & { type: "snapshot" } = {
          type: "snapshot",
          data: JSON.parse((e as MessageEvent).data),
        };
        handler.current(data);
        if ("documents" in data.data) data.data.documents.forEach(invalidate);
        else invalidate(data.data);
      });
      source.addEventListener("progress", (e) => {
        const data = JSON.parse((e as MessageEvent).data) as ProgressEvent;
        invalidate(data);
        handler.current({ type: "progress", data });
      });
      source.addEventListener("end", () => {
        finished = true;
        source?.close();
        handler.current({ type: "end" });
      });
      source.onerror = () => {
        if (finished || source?.readyState !== EventSource.CLOSED) return;
        const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** attempt++);
        logger.debug("sse.reconnect", { delay_ms: delay });
        timer = setTimeout(connect, delay);
      };
    };

    connect();
    return () => {
      finished = true;
      clearTimeout(timer);
      source?.close();
    };
  }, [url, queryClient]);
}
