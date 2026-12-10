"use client";

import { Icon } from "@/components/ui/Icon";
import type { IssueOut } from "@/lib/api/client";
import { FIELD_LABEL, RULE_TITLE } from "@/lib/labels";
import styles from "./review.module.css";

export function IssueList({
  issues,
  onSelect,
}: {
  issues: IssueOut[];
  onSelect: (field: string) => void;
}) {
  const sorted = issues.toSorted(
    (a, b) => Number(a.severity !== "error") - Number(b.severity !== "error"),
  );
  return (
    <section className={styles.issues} aria-label="Issues">
      <h2 className={styles.panelTitle}>
        Issues <span className={`num ${styles.count}`}>{issues.length}</span>
      </h2>
      {sorted.length ? (
        <ul className={styles.issueList}>
          {sorted.map((issue) => {
            const field =
              issue.field
                ?.replace(/\.\w+$/, "")
                .replace(/^line_items\[(\d+)\]$/, "line_items[$1]") ?? null;
            return (
              <li key={issue.id} className={styles.issue} data-severity={issue.severity}>
                <Icon
                  name={issue.severity === "error" ? "cross" : "alert"}
                  title={issue.severity === "error" ? "Error" : "Warning"}
                />
                <div>
                  <p className={styles.issueTitle}>
                    {RULE_TITLE[issue.rule_code] ?? issue.rule_code}
                  </p>
                  <p>{issue.message}</p>
                </div>
                {field ? (
                  <button
                    type="button"
                    className="button"
                    data-variant="quiet"
                    onClick={() => onSelect(field)}
                  >
                    Show {FIELD_LABEL[field]?.toLowerCase() ?? "line"}
                  </button>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : (
        <p className={styles.muted}>No open issues. Approve it if the values match the page.</p>
      )}
    </section>
  );
}
