import createClient, { type Middleware } from "openapi-fetch";
import { logger } from "@/lib/logger";
import type { components, paths } from "./schema";

export type Schemas = components["schemas"];
export type Me = Schemas["MeResponse"];
export type DocumentOut = Schemas["DocumentOut"];
export type InvoiceOut = Schemas["InvoiceOut"];
export type ResultsOut = Schemas["ResultsOut"];
export type IssueOut = Schemas["IssueOut"];
export type PageInfo = Schemas["PageInfo"];

/** A problem+json error from the API, with the request ID users can quote. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    readonly detail: string,
    readonly requestId: string | null = null,
  ) {
    super(detail);
    this.name = "ApiError";
  }
}

// The CSRF token lives in memory only (never localStorage): it is re-read from /auth/me on load.
let csrfToken: string | null = null;
export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}
export function getCsrfToken(): string | null {
  return csrfToken;
}

const UNSAFE = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export function goToLogin(): void {
  csrfToken = null;
  const here = window.location.pathname + window.location.search;
  window.location.assign(`/login?next=${encodeURIComponent(here)}`);
}

const auth: Middleware = {
  onRequest({ request }) {
    if (UNSAFE.has(request.method) && csrfToken) request.headers.set("X-CSRF-Token", csrfToken);
    return request;
  },
  onResponse({ response }) {
    const onLogin = typeof window !== "undefined" && window.location.pathname === "/login";
    if (response.status === 401 && typeof window !== "undefined" && !onLogin) goToLogin();
    return response;
  },
};

export const api = createClient<paths>({ baseUrl: "", credentials: "same-origin" });
api.use(auth);

export function toApiError(response: Response, body: unknown): ApiError {
  const problem = (body ?? {}) as { code?: string; detail?: unknown; request_id?: string };
  const detail =
    typeof problem.detail === "string" ? problem.detail : `Request failed (${response.status})`;
  const error = new ApiError(
    response.status,
    problem.code ?? "ERROR",
    detail,
    problem.request_id ?? null,
  );
  logger.warn("api.error", { status: error.status, code: error.code, request_id: error.requestId });
  return error;
}

/** Await an openapi-fetch call: the data, or a thrown ApiError. */
export async function unwrap<T>(
  call: Promise<{ data?: T; error?: unknown; response: Response }>,
): Promise<T> {
  const { data, error, response } = await call;
  if (error !== undefined || !response.ok) throw toApiError(response, error);
  return data as T;
}
