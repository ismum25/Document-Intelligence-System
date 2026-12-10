import { ApiError, getCsrfToken, goToLogin, type Schemas } from "@/lib/api/client";

export type BatchOut = Schemas["BatchOut"];

// Same accept-list and limits as the server (for UX only: the API enforces them again).
export const ACCEPT = ".pdf,.jpg,.jpeg,.png,.tif,.tiff,.xlsx,.xls,.csv";
export const MAX_FILE_BYTES = 500 * 1024 * 1024;
export const MAX_FILES_PER_BATCH = 50;
const EXTENSIONS = new Set(ACCEPT.split(","));

export function checkFile(file: File): string | null {
  const dot = file.name.lastIndexOf(".");
  const ext = dot >= 0 ? file.name.slice(dot).toLowerCase() : "";
  if (!EXTENSIONS.has(ext))
    return "This type isn't supported. Upload PDF, image, Excel or CSV files.";
  if (file.size === 0) return "The file is empty.";
  if (file.size > MAX_FILE_BYTES) return "The file is over 500 MB.";
  return null;
}

/** POST one batch with upload progress (fetch has none). The key makes a retry safe. */
export function uploadBatch(
  files: File[],
  idempotencyKey: string,
  onProgress: (loaded: number, total: number) => void,
): Promise<BatchOut> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/v1/documents");
    xhr.withCredentials = true;
    xhr.responseType = "json";
    xhr.setRequestHeader("Idempotency-Key", idempotencyKey);
    const csrf = getCsrfToken();
    if (csrf) xhr.setRequestHeader("X-CSRF-Token", csrf);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(event.loaded, event.total);
    };
    xhr.onload = () => {
      if (xhr.status === 202) {
        resolve(xhr.response as BatchOut);
        return;
      }
      if (xhr.status === 401) goToLogin();
      const body = (xhr.response ?? {}) as { code?: string; detail?: string; request_id?: string };
      reject(
        new ApiError(
          xhr.status,
          body.code ?? "ERROR",
          body.detail ?? `The upload failed (${xhr.status}).`,
          body.request_id ?? null,
        ),
      );
    };
    xhr.onerror = () =>
      reject(
        new ApiError(
          0,
          "NETWORK",
          "The upload was interrupted. Check your connection, then retry.",
        ),
      );
    const form = new FormData();
    for (const file of files) form.append("files", file, file.name);
    xhr.send(form);
  });
}
