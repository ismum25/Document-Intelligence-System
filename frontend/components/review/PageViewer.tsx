"use client";

import { useEffect, useRef, useState } from "react";
import { Icon } from "@/components/ui/Icon";
import type { PageInfo } from "@/lib/api/client";
import styles from "./review.module.css";

export type Box = { key: string; page: number; bbox: [number, number, number, number] };

const ZOOMS = [0.5, 0.75, 1, 1.25, 1.5, 2, 3] as const;
const MIN_ZOOM = 0.5;
const MAX_ZOOM = 3;
const PAD = 4; // evidence boxes breathe a little around the text line

/**
 * The server-rendered page image (never the original file, never PDF.js) with an SVG overlay
 * of evidence boxes. Boxes are in the page image's own pixels, so the overlay's viewBox is the
 * image size and it scales with any zoom.
 */
export function PageViewer({
  documentId,
  fileName,
  pages,
  page,
  onPage,
  boxes,
  selected,
  preview = null,
}: {
  documentId: string;
  fileName: string;
  pages: PageInfo[];
  page: number;
  onPage: (page: number) => void;
  boxes: Box[];
  selected: string | null;
  preview?: string | null; // hovered field: shown, not scrolled to
}) {
  const [zoom, setZoom] = useState(1);
  const [loaded, setLoaded] = useState<number | null>(null);
  const selectedRect = useRef<SVGRectElement>(null);
  const info = pages.find((p) => p.page_no === page) ?? pages[0];
  const index = info ? pages.indexOf(info) : -1;
  const onPageBoxes = boxes.filter((b) => b.page === page);

  // Bring the selected field's evidence into view once its page image is on screen.
  useEffect(() => {
    if (selected && loaded === page) {
      const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      selectedRect.current?.scrollIntoView({
        block: "center",
        inline: "nearest",
        behavior: reduce ? "auto" : "smooth",
      });
    }
  }, [selected, loaded, page]);

  if (!info) return <div className={styles.viewerEmpty}>This document has no pages to show.</div>;

  const step = (dir: 1 | -1) => {
    const at = ZOOMS.indexOf(zoom as (typeof ZOOMS)[number]);
    setZoom(ZOOMS[Math.min(ZOOMS.length - 1, Math.max(0, at + dir))] ?? 1);
  };

  return (
    <section className={styles.viewer} aria-label="Source page">
      <div className={styles.toolbar}>
        <div className={styles.group}>
          <button
            type="button"
            className="button"
            data-variant="quiet"
            aria-label="Previous page"
            disabled={index <= 0}
            onClick={() => onPage(pages[index - 1]!.page_no)}
          >
            <Icon name="left" />
          </button>
          <span className="num" aria-live="polite">
            {info.sheet_name ? `${info.sheet_name}, ` : ""}page {index + 1} of {pages.length}
          </span>
          <button
            type="button"
            className="button"
            data-variant="quiet"
            aria-label="Next page"
            disabled={index >= pages.length - 1}
            onClick={() => onPage(pages[index + 1]!.page_no)}
          >
            <Icon name="right" />
          </button>
        </div>
        <div className={styles.group}>
          <button
            type="button"
            className="button"
            data-variant="quiet"
            aria-label="Zoom out"
            disabled={zoom <= MIN_ZOOM}
            onClick={() => step(-1)}
          >
            <Icon name="minus" />
          </button>
          <button
            type="button"
            className="button num"
            data-variant="quiet"
            aria-label="Fit to width"
            onClick={() => setZoom(1)}
          >
            {Math.round(zoom * 100)}%
          </button>
          <button
            type="button"
            className="button"
            data-variant="quiet"
            aria-label="Zoom in"
            disabled={zoom >= MAX_ZOOM}
            onClick={() => step(1)}
          >
            <Icon name="plus" />
          </button>
        </div>
      </div>

      {info.has_image ? (
        <div className={styles.scroller}>
          <div className={styles.canvas} style={{ width: `${zoom * 100}%` }}>
            {/* biome-ignore lint/performance/noImgElement: an authenticated API image, not a static asset */}
            <img
              key={page}
              src={`/api/v1/documents/${documentId}/pages/${info.page_no}/image`}
              alt={`Page ${index + 1} of ${fileName}`}
              className={styles.image}
              onLoad={() => setLoaded(page)}
              draggable={false}
            />
            {info.width && info.height ? (
              <svg
                className={styles.overlay}
                viewBox={`0 0 ${info.width} ${info.height}`}
                preserveAspectRatio="none"
                aria-hidden="true"
              >
                {onPageBoxes.map((box) => {
                  const [x0, y0, x1, y1] = box.bbox;
                  const active = box.key === selected;
                  return (
                    <rect
                      key={box.key}
                      ref={active ? selectedRect : undefined}
                      x={x0 - PAD}
                      y={y0 - PAD}
                      width={x1 - x0 + 2 * PAD}
                      height={y1 - y0 + 2 * PAD}
                      rx={2}
                      className={
                        active
                          ? styles.boxActive
                          : box.key === preview
                            ? styles.boxPreview
                            : styles.box
                      }
                    />
                  );
                })}
              </svg>
            ) : null}
          </div>
        </div>
      ) : (
        <div className={styles.viewerEmpty}>
          {info.source === "spreadsheet"
            ? "Spreadsheet sheets have no page image. Each value below quotes the cell it came from, such as Sheet1!D7."
            : "The page image is no longer stored (originals are purged after the retention period)."}
        </div>
      )}
    </section>
  );
}
