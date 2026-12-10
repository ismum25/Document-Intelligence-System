/** Words reviewers use, keyed by the API's status, stage and rule codes. */

export const STAGE_LABEL: Record<string, string> = {
  parsing: "Opening the file",
  ocr: "Reading pages",
  segmenting: "Finding invoices",
  extracting: "Extracting fields",
  validating: "Checking the numbers",
  indexing: "Indexing for search",
};

export const STATUS_LABEL: Record<string, string> = {
  queued: "Waiting to start",
  processing: "Processing",
  completed: "Done",
  needs_review: "Needs review",
  failed: "Failed",
  auto_approved: "Auto-approved",
  approved: "Approved",
  rejected: "Rejected",
};

export type Tone = "ok" | "warn" | "error" | "idle" | "busy";

export const STATUS_TONE: Record<string, Tone> = {
  queued: "idle",
  processing: "busy",
  completed: "ok",
  needs_review: "warn",
  failed: "error",
  auto_approved: "ok",
  approved: "ok",
  rejected: "error",
};

export const RULE_TITLE: Record<string, string> = {
  MISSING_REQUIRED_FIELD: "Missing field",
  INVALID_AMOUNT: "Amount can't be used",
  INVALID_DATE: "Date can't be used",
  LINE_ITEM_MATH: "Line doesn't multiply out",
  LINES_NE_SUBTOTAL: "Lines don't add up to the subtotal",
  TOTAL_MISMATCH: "Total doesn't add up",
  TAX_RATE_UNUSUAL: "Unusual tax rate",
  DUPLICATE_INVOICE: "Duplicate invoice",
  POSSIBLE_DUPLICATE: "Possible duplicate",
  DUPLICATE_FILE: "File uploaded before",
  LOW_CONFIDENCE_FIELD: "Hard to read",
  UNGROUNDED_FIELD: "Not found on the page",
  RECON_AMOUNT_MISMATCH: "Differs from the ledger",
  RECON_NOT_IN_LEDGER: "Missing from the ledger",
  RECON_CONFLICTING_COPIES: "Copies disagree",
};

export const FIELD_LABEL: Record<string, string> = {
  invoice_number: "Invoice number",
  invoice_date: "Invoice date",
  supplier_name: "Supplier",
  customer_name: "Customer",
  subtotal: "Subtotal",
  tax: "Tax",
  total: "Total",
  currency: "Currency",
};

export const FIELD_ORDER = [
  "invoice_number",
  "invoice_date",
  "supplier_name",
  "customer_name",
  "subtotal",
  "tax",
  "total",
  "currency",
] as const;
export type FieldName = (typeof FIELD_ORDER)[number];

export function progressText(
  status: string,
  stage: string | null,
  done: number,
  count: number | null,
) {
  if (status !== "processing") return STATUS_LABEL[status] ?? status;
  if (stage === "ocr" && count) return `Reading pages ${done} of ${count}`;
  return (stage && STAGE_LABEL[stage]) || "Processing";
}

/** What went wrong and what to do, for each error code (shown when no detail came with it). */
export const ERROR_TEXT: Record<string, { title: string; fix: string }> = {
  CORRUPT_FILE: {
    title: "Damaged file",
    fix: "The file is damaged and couldn't be read. Re-upload the original.",
  },
  ENCRYPTED_PDF: {
    title: "Password-protected PDF",
    fix: "The PDF is password-protected. Upload a copy without a password.",
  },
  UNSUPPORTED_TYPE: {
    title: "Unsupported file type",
    fix: "Upload a PDF, image (JPG, PNG, TIFF), Excel or CSV file.",
  },
  EMPTY_DOCUMENT: {
    title: "Empty file",
    fix: "The file has no pages or data. Check you picked the right file.",
  },
  TOO_MANY_PAGES: {
    title: "Too many pages",
    fix: "The file has more pages than allowed. Split it and upload the parts.",
  },
  FILE_TOO_LARGE: {
    title: "File too large",
    fix: "The file or its pages are too large. Upload a smaller or lower-resolution copy.",
  },
  ZIP_BOMB: {
    title: "Unsafe spreadsheet",
    fix: "The spreadsheet expands to an unsafe size. Re-save it from Excel and upload again.",
  },
  MALWARE_DETECTED: {
    title: "Flagged by the virus scanner",
    fix: "The file was flagged by the virus scanner and was not processed.",
  },
  PROCESSING_TIMEOUT: {
    title: "Took too long",
    fix: "Reading the file took too long. Reprocess it, or split it into smaller files.",
  },
  LLM_UNAVAILABLE: {
    title: "AI services unavailable",
    fix: "The AI services couldn't be reached. Reprocess it in a few minutes.",
  },
  LLM_CONFIG_ERROR: {
    title: "AI configuration problem",
    fix: "The AI service rejected our configuration. An admin needs to fix it, then reprocess.",
  },
  BUDGET_EXCEEDED: {
    title: "AI budget used up",
    fix: "The AI budget is used up for now. Processing resumes automatically.",
  },
  QUEUE_FULL: {
    title: "System busy",
    fix: "The system was busy. Upload the file again in a few minutes.",
  },
  INTERNAL_ERROR: {
    title: "Unexpected error",
    fix: "Something went wrong while processing. Reprocess it; if it fails again, report the file.",
  },
};

export function failureText(code: string | null | undefined, detail?: string | null): string {
  return (
    detail || (code && ERROR_TEXT[code]?.fix) || "Processing failed. Reprocess it to try again."
  );
}
