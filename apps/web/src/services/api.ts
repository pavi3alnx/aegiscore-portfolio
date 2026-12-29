let csrfToken: string | null = null;
let onUnauthorized: (() => void) | undefined;
export function setCsrfToken(value: string | null) {
  csrfToken = value;
}
export function registerUnauthorized(handler: () => void) {
  onUnauthorized = handler;
  return () => {
    if (onUnauthorized === handler) onUnauthorized = undefined;
  };
}
export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message);
  }
}
const base = (import.meta.env.VITE_API_BASE_URL || "/api/v1").replace(
  /\/$/,
  "",
);
export async function api<T>(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    rawBody?: BodyInit;
    signal?: AbortSignal;
    authenticated?: boolean;
    headers?: Record<string, string>;
    baseUrl?: string;
  } = {},
): Promise<T> {
  let response: Response;
  if (options.body !== undefined && options.rawBody !== undefined)
    throw new TypeError("Use either a JSON body or a raw body.");
  try {
    response = await fetch(`${options.baseUrl ?? base}${path}`, {
      method: options.method || "GET",
      headers: {
        Accept: "application/json",
        ...options.headers,
        ...(options.body === undefined
          ? {}
          : { "Content-Type": "application/json" }),
        ...(options.authenticated !== false &&
        csrfToken &&
        !["GET", "HEAD", "OPTIONS"].includes(
          (options.method || "GET").toUpperCase(),
        )
          ? { "X-CSRF-Token": csrfToken }
          : {}),
      },
      ...(options.rawBody !== undefined
        ? { body: options.rawBody }
        : options.body === undefined
          ? {}
          : { body: JSON.stringify(options.body) }),
      signal: options.signal,
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError")
      throw error;
    throw new ApiError(
      0,
      "NETWORK_ERROR",
      "Unable to connect. Check your connection and try again.",
    );
  }
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    if (response.status === 401 && options.authenticated !== false)
      onUnauthorized?.();
    throw new ApiError(
      response.status,
      data?.error?.code || "REQUEST_FAILED",
      response.status === 429
        ? "Too many sign-in attempts. Please try again later."
        : response.status >= 500
          ? "The service is temporarily unavailable. Please try again."
          : data?.error?.message || "The request could not be completed.",
    );
  }
  return response.status === 204
    ? (undefined as T)
    : (response.json() as Promise<T>);
}
