import type { ErrorRequestHandler } from "express";
export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message);
  }
}
function redact(value: string) {
  return value
    .replace(/(postgres(?:ql)?:\/\/)[^\s@]+@/gi, "$1[redacted]@")
    .replace(/\b(password|secret|token)=([^&\s]+)/gi, "$1=[redacted]");
}

export const errorHandler: ErrorRequestHandler = (error, req, res, _next) => {
  const status =
    error instanceof ApiError
      ? error.status
      : error?.type === "entity.parse.failed"
        ? 400
        : error?.type === "entity.too.large"
          ? 413
          : 500;
  if (status === 500) {
    const exception =
      error instanceof Error ? error : new Error("Unknown thrown value");
    const details: Record<string, unknown> = {
      method: req.method,
      path: req.path,
      name: exception.name,
      message: redact(exception.message),
      stack: exception.stack ? redact(exception.stack) : undefined,
    };
    const prismaError = error as { code?: unknown };
    if (typeof prismaError?.code === "string") details.code = prismaError.code;
    console.error("Unhandled API exception", details);
  }
  res.status(status).json({
    error: {
      code:
        error instanceof ApiError
          ? error.code
          : status === 400
            ? "INVALID_JSON"
            : status === 413
              ? "BODY_TOO_LARGE"
              : "INTERNAL_ERROR",
      message:
        error instanceof ApiError
          ? error.message
          : status === 500
            ? "An internal error occurred"
            : "Invalid request body",
    },
  });
};
