"use client";

import { type DragEvent, useId, useRef, useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { ACCEPT } from "@/lib/upload";
import styles from "./upload.module.css";

/** Drop files or pick them. The native input stays in the tab order (keyboard and screen
 *  readers use it directly); the drop area is an enhancement around it. */
export function Dropzone({
  onFiles,
  disabled,
}: {
  onFiles: (files: File[]) => void;
  disabled?: boolean;
}) {
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const hintId = useId();

  function onDrop(event: DragEvent) {
    event.preventDefault();
    setOver(false);
    if (!disabled && event.dataTransfer.files.length) onFiles([...event.dataTransfer.files]);
  }

  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: a drop target; keyboard users use the file input inside it
    <div
      className={styles.drop}
      data-over={over || undefined}
      onDragOver={(e) => {
        e.preventDefault();
        setOver(true);
      }}
      onDragLeave={() => setOver(false)}
      onDrop={onDrop}
    >
      <Icon name="upload" width={24} height={24} className={styles.dropIcon} />
      <p className={styles.dropTitle}>Drop invoices here</p>
      <p id={hintId} className={styles.dropHint}>
        PDF, JPG, PNG, TIFF, Excel and CSV, up to 500 MB each and 50 files at a time
      </p>
      <label className="button" data-variant="primary">
        Choose files
        <input
          ref={input}
          className="visually-hidden"
          type="file"
          multiple
          accept={ACCEPT}
          disabled={disabled}
          aria-describedby={hintId}
          onChange={(e) => {
            if (e.target.files?.length) onFiles([...e.target.files]);
            e.target.value = "";
          }}
        />
      </label>
    </div>
  );
}
