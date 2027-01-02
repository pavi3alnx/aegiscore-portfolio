import { createHash, timingSafeEqual } from "node:crypto";
import express, { type RequestHandler } from "express";
import helmet from "helmet";
import { rateLimit } from "express-rate-limit";
import type { PrismaClient } from "../../generated/prisma/client.js";
import type {
  AuthConfig,
  ResolverCredential,
  SessionResolverConfig,
} from "../../lib/config.js";
import { ApiError } from "../../lib/errors.js";
import { createAuth } from "../auth/auth.js";

const resolverPath = "/internal/v1/session/resolve";
const policyContextPath = "/internal/v1/requests/policy-context";
const riskContextPath = "/internal/v1/requests/risk-context";
const cookieName = "__Host-aegiscore";
const riskHistoryLookbackDays = 365;
const riskHistorySampleLimit = 500;

function amountCents(amount: {
  toFixed: (decimalPlaces: number) => string;
}): bigint {
  return BigInt(amount.toFixed(2).replace(".", ""));
}

function decimalFromCents(cents: bigint): string {
  return `${cents / 100n}.${String(cents % 100n).padStart(2, "0")}`;
}

function normalizedReasonDigest(reason: string): string {
  return createHash("sha256")
    .update(reason.normalize("NFKC").trim().toLowerCase().replace(/\s+/gu, " "))
    .digest("hex");
}

function cookieIsPresent(cookieHeader: string | undefined): boolean {
  return Boolean(
    cookieHeader
      ?.split(";")
      .map((part) => part.trim())
      .some((part) => part.startsWith(`${cookieName}=`)),
  );
}

function createServiceAuthentication(
  config: SessionResolverConfig,
): RequestHandler {
  const currentDigest = createHash("sha256")
    .update(config.current.credential)
    .digest();
  const nextCredential: ResolverCredential = config.next ?? config.current;
  const nextDigest = createHash("sha256")
    .update(nextCredential.credential)
    .digest();

  return (req, _res, next) => {
    const serviceId = req.get("x-aegis-service-id") ?? "";
    const keyId = req.get("x-aegis-service-key-id") ?? "";
    const credential = req.get("x-aegis-service-credential") ?? "";
    const suppliedDigest = createHash("sha256").update(credential).digest();
    const currentMatches = timingSafeEqual(suppliedDigest, currentDigest);
    const nextMatches = timingSafeEqual(suppliedDigest, nextDigest);
    const isCurrent =
      serviceId === config.serviceId &&
      keyId === config.current.keyId &&
      currentMatches;
    const isNext =
      config.next !== undefined &&
      config.next.validUntil !== undefined &&
      Date.now() < config.next.validUntil.getTime() &&
      serviceId === config.serviceId &&
      keyId === config.next.keyId &&
      nextMatches;
    if (!isCurrent && !isNext)
      throw new ApiError(
        401,
        "SERVICE_UNAUTHENTICATED",
        "Internal service authentication failed",
      );
    next();
  };
}

function requireCookieOnlySession(): RequestHandler {
  return (req, _res, next) => {
    if (req.get("authorization") || !cookieIsPresent(req.headers.cookie))
      throw new ApiError(401, "UNAUTHENTICATED", "Session is not valid");
    next();
  };
}

export function createSessionResolverApp(
  db: PrismaClient,
  authConfig: AuthConfig,
  resolverConfig: SessionResolverConfig,
) {
  const app = express();
  app.disable("x-powered-by");
  app.use(helmet());
  app.use((_req, res, next) => {
    res.set("Cache-Control", "no-store");
    res.set("Pragma", "no-cache");
    next();
  });

  const auth = createAuth(db, authConfig);
  const serviceAuthentication = createServiceAuthentication(resolverConfig);
  const resolverRateLimit = rateLimit({
    windowMs: 60_000,
    limit: 30,
    standardHeaders: "draft-8",
    legacyHeaders: false,
    handler: (_req, res) => {
      res.status(429).json({
        error: { code: "RATE_LIMITED", message: "Too many requests" },
      });
    },
  });
  app.post(
    resolverPath,
    resolverRateLimit,
    serviceAuthentication,
    express.json({ limit: "1kb" }),
    (req, _res, next) => {
      if (
        req.body !== undefined &&
        (typeof req.body !== "object" ||
          req.body === null ||
          Array.isArray(req.body) ||
          Object.keys(req.body).length > 0)
      )
        throw new ApiError(400, "INVALID_INPUT", "Request body must be empty");
      next();
    },
    requireCookieOnlySession(),
    auth.authenticate,
    (req, res) => {
      const identity = req.identity;
      const token = req.token;
      if (!identity || !token || token.source !== "cookie")
        throw new ApiError(401, "UNAUTHENTICATED", "Session is not valid");
      const now = Date.now();
      const validUntilMs = Math.min(now + 30_000, token.expiresAt.getTime());
      res.status(200).json({
        userId: identity.id,
        active: identity.isActive,
        roles: identity.roles,
        sessionExpiresAt: token.expiresAt.toISOString(),
        validUntil: new Date(validUntilMs).toISOString(),
      });
    },
  );
  app.post(
    policyContextPath,
    resolverRateLimit,
    serviceAuthentication,
    express.json({ limit: "1kb", strict: true }),
    (req, _res, next) => {
      const body = req.body as Record<string, unknown> | undefined;
      if (
        !body ||
        Array.isArray(body) ||
        Object.keys(body).length !== 1 ||
        typeof body.requestId !== "string" ||
        !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(
          body.requestId,
        )
      )
        throw new ApiError(
          400,
          "INVALID_INPUT",
          "Request context input is invalid",
        );
      next();
    },
    requireCookieOnlySession(),
    auth.authenticate,
    async (req, res) => {
      const identity = req.identity;
      const token = req.token;
      if (!identity || !token || token.source !== "cookie")
        throw new ApiError(401, "UNAUTHENTICATED", "Session is not valid");
      const requestId = (req.body as { requestId: string }).requestId;
      const request = await db.request.findUnique({
        where: { id: requestId },
        select: {
          id: true,
          version: true,
          status: true,
          requesterId: true,
          type: true,
          category: true,
          reason: true,
          submittedAt: true,
          activeStage: true,
          assignments: {
            select: { approverId: true, stage: true },
          },
        },
      });
      const requester = request?.requesterId === identity.id;
      const administrator = identity.roles.includes("ADMIN");
      const hasApproverRole = identity.roles.includes("APPROVER");
      const assigned = Boolean(
        hasApproverRole &&
        request?.assignments.some((a) => a.approverId === identity.id),
      );
      const currentAssignedApprover = Boolean(
        assigned &&
        request?.status === "PENDING" &&
        request.activeStage !== null &&
        request.assignments.some(
          (a) =>
            a.approverId === identity.id && a.stage === request.activeStage,
        ),
      );
      if (!request || !(requester || administrator || assigned))
        throw new ApiError(404, "NOT_FOUND", "Request not found");
      const now = Date.now();
      const validUntilMs = Math.min(now + 30_000, token.expiresAt.getTime());
      res.status(200).json({
        requestId: request.id,
        version: request.version,
        status: request.status,
        submittedAt: request.submittedAt.toISOString(),
        type: request.type,
        category: request.category,
        reason: request.reason,
        caller: {
          requester,
          administrator,
          currentAssignedApprover,
          historicalAssignment: assigned && !currentAssignedApprover,
        },
        validUntil: new Date(validUntilMs).toISOString(),
      });
    },
  );
  app.post(
    riskContextPath,
    resolverRateLimit,
    serviceAuthentication,
    express.json({ limit: "1kb", strict: true }),
    (req, _res, next) => {
      const body = req.body as Record<string, unknown> | undefined;
      if (
        !body ||
        Array.isArray(body) ||
        Object.keys(body).length !== 1 ||
        typeof body.requestId !== "string" ||
        !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(
          body.requestId,
        )
      )
        throw new ApiError(
          400,
          "INVALID_INPUT",
          "Risk context input is invalid",
        );
      next();
    },
    requireCookieOnlySession(),
    auth.authenticate,
    async (req, res) => {
      const identity = req.identity;
      const token = req.token;
      if (!identity || !token || token.source !== "cookie")
        throw new ApiError(401, "UNAUTHENTICATED", "Session is not valid");
      const requestId = (req.body as { requestId: string }).requestId;
      const request = await db.request.findUnique({
        where: { id: requestId },
        select: {
          id: true,
          requesterId: true,
          version: true,
          status: true,
          type: true,
          category: true,
          reason: true,
          amount: true,
          submittedAt: true,
          activeStage: true,
          assignments: {
            select: {
              approverId: true,
              stage: true,
              decision: { select: { id: true } },
            },
          },
        },
      });
      const administrator = identity.roles.includes("ADMIN");
      const currentlyAssigned = Boolean(
        request?.status === "PENDING" &&
        request.activeStage !== null &&
        identity.roles.includes("APPROVER") &&
        request.assignments.some(
          (assignment) =>
            assignment.approverId === identity.id &&
            assignment.stage === request.activeStage &&
            assignment.decision === null,
        ),
      );
      if (
        !request ||
        request.status !== "PENDING" ||
        (!administrator && !currentlyAssigned)
      )
        throw new ApiError(404, "NOT_FOUND", "Request not found");

      // Do not query requester history until current approver/admin access passes.
      const windowStart = new Date(
        request.submittedAt.getTime() -
          riskHistoryLookbackDays * 24 * 60 * 60 * 1000,
      );
      const historicalRows = await db.request.findMany({
        where: {
          requesterId: request.requesterId,
          id: { not: request.id },
          type: request.type,
          category: request.category,
          submittedAt: { gte: windowStart, lt: request.submittedAt },
        },
        orderBy: [{ submittedAt: "desc" }, { id: "desc" }],
        take: riskHistorySampleLimit + 1,
        select: { amount: true, reason: true },
      });
      const sampledRows = historicalRows.slice(0, riskHistorySampleLimit);
      const amounts = sampledRows
        .map((row) => amountCents(row.amount))
        .sort((left, right) => (left < right ? -1 : left > right ? 1 : 0));
      const middle = Math.floor(amounts.length / 2);
      const medianCents =
        amounts.length === 0
          ? null
          : amounts.length % 2 === 1
            ? amounts[middle]!
            : (amounts[middle - 1]! + amounts[middle]! + 1n) / 2n;
      const currentAmountCents = amountCents(request.amount);
      const currentReasonDigest = normalizedReasonDigest(request.reason);
      const sameAmountCount = sampledRows.filter(
        (row) => amountCents(row.amount) === currentAmountCents,
      ).length;
      const exactReasonMatchCount = sampledRows.filter(
        (row) => normalizedReasonDigest(row.reason) === currentReasonDigest,
      ).length;
      const now = Date.now();
      const validUntilMs = Math.min(now + 30_000, token.expiresAt.getTime());
      res.status(200).json({
        request: {
          requestId: request.id,
          requesterId: request.requesterId,
          requestVersion: request.version,
          status: request.status,
          type: request.type,
          category: request.category,
          reason: request.reason,
          amount: request.amount.toFixed(2),
          submittedAt: request.submittedAt.toISOString(),
          validUntil: new Date(validUntilMs).toISOString(),
        },
        history: {
          lookbackDays: riskHistoryLookbackDays,
          sampleCount: sampledRows.length,
          comparableAmountCount: amounts.length,
          sameAmountCount,
          exactReasonMatchCount,
          sampleTruncated: historicalRows.length > riskHistorySampleLimit,
          medianAmount:
            medianCents === null ? null : decimalFromCents(medianCents),
          maximumAmount:
            amounts.length === 0 ? null : decimalFromCents(amounts.at(-1)!),
          windowStart: windowStart.toISOString(),
          windowEnd: request.submittedAt.toISOString(),
        },
      });
    },
  );
  app.use((_req, res) => {
    res.status(404).json({
      error: { code: "NOT_FOUND", message: "Route not found" },
    });
  });
  app.use(
    (
      error: unknown,
      _req: express.Request,
      res: express.Response,
      _next: express.NextFunction,
    ) => {
      const typed = error as {
        type?: string;
      };
      const status =
        error instanceof ApiError
          ? error.status
          : typed?.type === "entity.parse.failed"
            ? 400
            : typed?.type === "entity.too.large"
              ? 413
              : 500;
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
                : status === 413
                  ? "Request body is too large"
                  : "Invalid request body",
        },
      });
    },
  );
  return app;
}
