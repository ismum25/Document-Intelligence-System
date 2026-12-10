"use client";

import { type FormEvent, useId, useState } from "react";
import { type FieldKind, validateField } from "@/lib/validate";
import styles from "./review.module.css";

const HINT: Record<FieldKind, string> = {
  amount: "1234.56",
  date: "2026-03-14",
  currency: "EUR",
  text: "",
};

/** One inline correction. Checked with the API's own rules before it is sent; Enter saves,
 *  Escape cancels, an empty value clears the field. */
export function FieldEditor({
  label,
  kind,
  initial,
  onSave,
  onCancel,
}: {
  label: string;
  kind: FieldKind;
  initial: string | null;
  onSave: (value: string | null) => void;
  onCancel: () => void;
}) {
  const [value, setValue] = useState(initial ?? "");
  const [error, setError] = useState<string | null>(null);
  const errorId = useId();

  function submit(event: FormEvent) {
    event.preventDefault();
    const problem = validateField(kind, value);
    setError(problem);
    if (problem) return;
    const clean = value.trim();
    onSave(clean ? (kind === "currency" ? clean.toUpperCase() : clean) : null);
  }

  return (
    <form
      className={styles.editor}
      onSubmit={submit}
      onKeyDown={(e) => e.key === "Escape" && onCancel()}
    >
      <input
        // biome-ignore lint/a11y/noAutofocus: the reviewer just asked to edit this field
        autoFocus
        className={`input ${kind === "amount" ? "num" : ""}`}
        aria-label={label}
        value={value}
        placeholder={HINT[kind]}
        inputMode={kind === "amount" ? "decimal" : undefined}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? errorId : undefined}
        onChange={(e) => {
          setValue(e.target.value);
          if (error) setError(validateField(kind, e.target.value));
        }}
      />
      <button type="submit" className="button" data-variant="primary">
        Save
      </button>
      <button type="button" className="button" data-variant="quiet" onClick={onCancel}>
        Cancel
      </button>
      {error ? (
        <p id={errorId} className={styles.editorError} role="alert">
          {error}
        </p>
      ) : null}
    </form>
  );
}
