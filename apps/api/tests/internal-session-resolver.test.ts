import test from "node:test";
import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import {
  existsSync,
  mkdtempSync,
  rmdirSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import jwt from "jsonwebtoken";
import request from "supertest";
import type { PrismaClient } from "../src/generated/prisma/client.js";
import type { AuthConfig, SessionResolverConfig } from "../src/lib/config.js";
import { readSessionResolverConfig } from "../src/lib/config.js";
import { assertTestDatabase } from "../src/lib/test-database.js";
import { createApp } from "../src/app.js";
import { createSessionResolverApp } from "../src/modules/internal/session-resolver.js";
import { prisma } from "../src/lib/prisma.js";

const authConfig: AuthConfig = {
  secret: randomBytes(48).toString("hex"),
  issuer: "resolver-tests",
  audience: "resolver-tests",
  webOrigin: "http://127.0.0.1:5173",
  trustProxyHops: 0,
  ttl: 900,
};
const currentCredential = randomBytes(48).toString("base64url");
const nextCredential = randomBytes(48).toString("base64url");
const resolverConfig: SessionResolverConfig = {
  serviceId: "ai-service",
  current: { keyId: "current-test", credential: currentCredential },
  next: {
    keyId: "next-test",
    credential: nextCredential,
    validUntil: new Date(Date.now() + 5 * 60 * 1000),
  },
};

function cookieFor(userId: string, expiresIn: number | string = 900) {
  const csrf = randomBytes(32).toString("base64url");
  const token = jwt.sign({ csrf }, authConfig.secret, {
    algorithm: "HS256",
    subject: userId,
    issuer: authConfig.issuer,
    audience: authConfig.audience,
    expiresIn: expiresIn as jwt.SignOptions["expiresIn"],
  });
  return { cookie: `__Host-aegiscore=${token}`, csrf, token };
}

function serviceHeaders(
  keyId = resolverConfig.current.keyId,
  credential = currentCredential,
) {
  return {
    "X-Aegis-Service-ID": resolverConfig.serviceId,
    "X-Aegis-Service-Key-ID": keyId,
    "X-Aegis-Service-Credential": credential,
  };
}

function resolver(db: PrismaClient = prisma, config = resolverConfig) {
  return createSessionResolverApp(db, authConfig, config);
}

test("private session resolver enforces the service and cookie trust contract", async (t) => {
  await assertTestDatabase(prisma);
  t.after(async () => prisma.$disconnect());
  assert.equal(process.env.NODE_ENV, "development");
  const user = await prisma.user.findUniqueOrThrow({
    where: { email: "requester@aegiscore.example" },
    include: { roles: { include: { role: true } } },
  });
  const originalRoleIds = user.roles.map((role) => role.roleId);

  await t.test(
    "service authentication precedes all user/database resolution",
    async () => {
      const dbThatMustNotBeUsed = new Proxy(
        {},
        {
          get() {
            throw new Error(
              "user database access occurred before service auth",
            );
          },
        },
      ) as PrismaClient;
      const app = resolver(dbThatMustNotBeUsed);
      const response = await request(app)
        .post("/internal/v1/session/resolve")
        .set("Cookie", "__Host-aegiscore=malformed")
        .expect(401);
      assert.equal(response.body.error.code, "SERVICE_UNAUTHENTICATED");
      assert.equal(response.headers["cache-control"], "no-store");
    },
  );

  await t.test(
    "current and next service credentials resolve a cookie session",
    async () => {
      for (const headers of [
        serviceHeaders(),
        serviceHeaders(resolverConfig.next!.keyId, nextCredential),
      ]) {
        const session = cookieFor(user.id);
        const response = await request(resolver())
          .post("/internal/v1/session/resolve")
          .set(headers)
          .set("X-Aegis-User-ID", "00000000-0000-4000-8000-000000000000")
          .set("X-Aegis-User-Roles", "ADMIN")
          .set("Cookie", session.cookie)
          .set("Origin", authConfig.webOrigin)
          .set("X-CSRF-Token", session.csrf)
          .expect(200);
        assert.deepEqual(response.body, {
          userId: user.id,
          active: true,
          roles: user.roles.map((role) => role.role.name),
          sessionExpiresAt: response.body.sessionExpiresAt,
          validUntil: response.body.validUntil,
        });
        const expiresAt = Date.parse(response.body.sessionExpiresAt);
        const validUntil = Date.parse(response.body.validUntil);
        assert(Number.isFinite(expiresAt));
        assert(Number.isFinite(validUntil));
        assert(validUntil <= expiresAt);
        assert(validUntil <= Date.now() + 30_000);
        assert.equal(response.headers["cache-control"], "no-store");
        assert.equal(response.headers.pragma, "no-cache");
        const serialized = JSON.stringify(response.body);
        assert(!serialized.includes(user.email));
        assert(!serialized.includes(session.cookie));
        assert(!serialized.includes(session.csrf));
        assert(!serialized.includes(currentCredential));
        assert(!serialized.includes(nextCredential));
      }
    },
  );

  await t.test("resolver route is absent from the public API app", async () => {
    await request(createApp(prisma, authConfig))
      .post("/internal/v1/session/resolve")
      .set(serviceHeaders())
      .expect(404);
    await request(createApp(prisma, authConfig))
      .post("/internal/v1/requests/policy-context")
      .set(serviceHeaders())
      .expect(404);
    await request(createApp(prisma, authConfig))
      .post("/internal/v1/requests/risk-context")
      .set(serviceHeaders())
      .expect(404);
  });

  await t.test(
    "risk context authorizes the current approver before returning bounded same-requester history",
    async () => {
      const requestRow = await prisma.request.findFirstOrThrow({
        where: {
          status: "PENDING",
          activeStage: { not: null },
          assignments: { some: { decision: null } },
        },
        orderBy: { submittedAt: "desc" },
        select: {
          id: true,
          requesterId: true,
          version: true,
          type: true,
          category: true,
          reason: true,
          amount: true,
          submittedAt: true,
          activeStage: true,
          assignments: {
            where: { decision: null },
            select: { approverId: true, stage: true },
          },
        },
      });
      const assignment = requestRow.assignments.find(
        (candidate) => candidate.stage === requestRow.activeStage,
      );
      assert(assignment, "fixture must have a current pending approver");
      const approverSession = cookieFor(assignment.approverId);
      const response = await request(resolver())
        .post("/internal/v1/requests/risk-context")
        .set(serviceHeaders())
        .set("Cookie", approverSession.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", approverSession.csrf)
        .send({ requestId: requestRow.id })
        .expect(200);
      assert.equal(response.body.request.requestId, requestRow.id);
      assert.equal(response.body.request.requesterId, requestRow.requesterId);
      assert.equal(response.body.request.requestVersion, requestRow.version);
      assert.equal(response.body.request.status, "PENDING");
      assert.equal(response.body.request.type, requestRow.type);
      assert.equal(response.body.request.category, requestRow.category);
      assert.equal(response.body.request.reason, requestRow.reason);
      assert.equal(response.body.request.amount, requestRow.amount.toFixed(2));
      assert(response.body.history.sampleCount <= 500);
      assert.equal(response.headers["cache-control"], "no-store");
      assert.equal("priorRequestIds" in response.body.history, false);
      assert.equal("priorReasons" in response.body.history, false);

      const requesterSession = cookieFor(requestRow.requesterId);
      let historyQueries = 0;
      const requestDelegate = new Proxy(prisma.request, {
        get(target, property, receiver) {
          if (property === "findMany")
            return async () => {
              historyQueries += 1;
              throw new Error(
                "historical rows were queried before authorization",
              );
            };
          const value = Reflect.get(target, property, receiver);
          return typeof value === "function" ? value.bind(target) : value;
        },
      });
      const guardedDb = new Proxy(prisma, {
        get(target, property) {
          if (property === "request") return requestDelegate;
          const value = Reflect.get(target, property, target);
          return typeof value === "function" ? value.bind(target) : value;
        },
      });
      await request(resolver(guardedDb))
        .post("/internal/v1/requests/risk-context")
        .set(serviceHeaders())
        .set("Cookie", requesterSession.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", requesterSession.csrf)
        .send({ requestId: requestRow.id })
        .expect(404);
      assert.equal(historyQueries, 0);

      const outsider = await prisma.user.findFirstOrThrow({
        where: {
          id: { not: requestRow.requesterId },
          roles: { some: { role: { name: "APPROVER" } } },
          assignments: { none: { requestId: requestRow.id } },
        },
        select: { id: true },
      });
      const outsiderSession = cookieFor(outsider.id);
      await request(resolver())
        .post("/internal/v1/requests/risk-context")
        .set(serviceHeaders())
        .set("Cookie", outsiderSession.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", outsiderSession.csrf)
        .send({ requestId: requestRow.id })
        .expect(404);

      await request(resolver())
        .post("/internal/v1/requests/risk-context")
        .set(serviceHeaders())
        .set("Cookie", approverSession.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", approverSession.csrf)
        .send({
          requestId: requestRow.id,
          requesterId: user.id,
          roles: ["ADMIN"],
        })
        .expect(400);
    },
  );

  await t.test(
    "policy context matches request-history visibility and returns only bounded request facts",
    async () => {
      const requestRow = await prisma.request.findFirstOrThrow({
        where: { requesterId: user.id },
        orderBy: { submittedAt: "asc" },
        select: {
          id: true,
          version: true,
          status: true,
          type: true,
          category: true,
          reason: true,
          submittedAt: true,
          assignments: { select: { approverId: true, stage: true } },
        },
      });
      const session = cookieFor(user.id);
      const response = await request(resolver())
        .post("/internal/v1/requests/policy-context")
        .set(serviceHeaders())
        .set("Cookie", session.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", session.csrf)
        .send({ requestId: requestRow.id })
        .expect(200);
      assert.deepEqual(response.body, {
        requestId: requestRow.id,
        version: requestRow.version,
        status: requestRow.status,
        submittedAt: requestRow.submittedAt.toISOString(),
        type: requestRow.type,
        category: requestRow.category,
        reason: requestRow.reason,
        caller: {
          requester: true,
          administrator: false,
          currentAssignedApprover: false,
          historicalAssignment: false,
        },
        validUntil: response.body.validUntil,
      });
      const validUntil = Date.parse(response.body.validUntil);
      assert(Number.isFinite(validUntil));
      assert(validUntil > Date.now());
      assert(validUntil <= Date.now() + 30_000);
      assert.equal("amount" in response.body, false);
      assert.equal(response.headers["cache-control"], "no-store");
    },
  );

  await t.test(
    "assigned approvers retain current and historical request visibility",
    async () => {
      const requestRow = await prisma.request.findFirstOrThrow({
        where: { assignments: { some: {} } },
        orderBy: { submittedAt: "asc" },
        select: {
          id: true,
          status: true,
          activeStage: true,
          assignments: { select: { approverId: true, stage: true } },
        },
      });
      const assignment = requestRow.assignments[0]!;
      const approver = await prisma.user.findUniqueOrThrow({
        where: { id: assignment.approverId },
      });
      const session = cookieFor(approver.id);
      const response = await request(resolver())
        .post("/internal/v1/requests/policy-context")
        .set(serviceHeaders())
        .set("Cookie", session.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", session.csrf)
        .send({ requestId: requestRow.id })
        .expect(200);
      assert.equal(
        response.body.caller.currentAssignedApprover,
        Boolean(
          requestRow.status === "PENDING" &&
          requestRow.activeStage === assignment.stage,
        ),
      );
      assert.equal(
        response.body.caller.historicalAssignment,
        !response.body.caller.currentAssignedApprover,
      );

      const closedRequest = await prisma.request.findFirst({
        where: { status: "REJECTED", assignments: { some: {} } },
        orderBy: { submittedAt: "asc" },
        select: { id: true, assignments: { select: { approverId: true } } },
      });
      if (closedRequest) {
        const priorApprover = await prisma.user.findUniqueOrThrow({
          where: { id: closedRequest.assignments[0]!.approverId },
        });
        const priorSession = cookieFor(priorApprover.id);
        const historical = await request(resolver())
          .post("/internal/v1/requests/policy-context")
          .set(serviceHeaders())
          .set("Cookie", priorSession.cookie)
          .set("Origin", authConfig.webOrigin)
          .set("X-CSRF-Token", priorSession.csrf)
          .send({ requestId: closedRequest.id })
          .expect(200);
        assert.equal(historical.body.status, "REJECTED");
        assert.equal(historical.body.caller.currentAssignedApprover, false);
        assert.equal(historical.body.caller.historicalAssignment, true);
      }
    },
  );

  await t.test(
    "admins can resolve context and unauthorized or forged context is rejected",
    async () => {
      const admin = await prisma.user.findUniqueOrThrow({
        where: { email: "admin@aegiscore.example" },
      });
      const outsider = await prisma.user.findUniqueOrThrow({
        where: { email: "approver-two@aegiscore.example" },
      });
      const requestRow = await prisma.request.findFirstOrThrow({
        where: {
          requesterId: user.id,
          assignments: { none: { approverId: outsider.id } },
        },
        select: { id: true },
      });
      const adminSession = cookieFor(admin.id);
      const adminResponse = await request(resolver())
        .post("/internal/v1/requests/policy-context")
        .set(serviceHeaders())
        .set("Cookie", adminSession.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", adminSession.csrf)
        .send({ requestId: requestRow.id })
        .expect(200);
      assert.equal(adminResponse.body.caller.administrator, true);

      const outsiderSession = cookieFor(outsider.id);
      await request(resolver())
        .post("/internal/v1/requests/policy-context")
        .set(serviceHeaders())
        .set("Cookie", outsiderSession.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", outsiderSession.csrf)
        .send({ requestId: requestRow.id })
        .expect(404);

      const forgedSession = cookieFor(user.id);
      await request(resolver())
        .post("/internal/v1/requests/policy-context")
        .set(serviceHeaders())
        .set("Cookie", forgedSession.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", forgedSession.csrf)
        .send({ requestId: requestRow.id, amount: "1", roles: ["ADMIN"] })
        .expect(400);
    },
  );

  await t.test(
    "runtime credential files and bounded rotation configuration are validated",
    () => {
      const directory = mkdtempSync(
        join(tmpdir(), "aegiscore-resolver-config-"),
      );
      const currentPath = join(directory, "current-credential");
      const nextPath = join(directory, "next-credential");
      const current = randomBytes(48).toString("base64url");
      const next = randomBytes(48).toString("base64url");
      try {
        writeFileSync(currentPath, `${current}\n`, { mode: 0o600, flag: "wx" });
        writeFileSync(nextPath, `${next}\n`, { mode: 0o600, flag: "wx" });
        const now = Date.now();
        const loaded = readSessionResolverConfig(
          {
            AI_RESOLVER_SERVICE_ID: "ai-service",
            AI_RESOLVER_CURRENT_KEY_ID: "current-rotation-test",
            AI_RESOLVER_CURRENT_CREDENTIAL_FILE: currentPath,
            AI_RESOLVER_NEXT_KEY_ID: "next-rotation-test",
            AI_RESOLVER_NEXT_CREDENTIAL_FILE: nextPath,
            AI_RESOLVER_NEXT_VALID_UNTIL: new Date(
              now + 9 * 60 * 1000,
            ).toISOString(),
          },
          now,
        );
        assert.equal(loaded.current.credential, current);
        assert.equal(loaded.next?.credential, next);
        assert.equal(loaded.next?.keyId, "next-rotation-test");
        assert.throws(() =>
          readSessionResolverConfig(
            {
              AI_RESOLVER_SERVICE_ID: "ai-service",
              AI_RESOLVER_CURRENT_KEY_ID: "current-rotation-test",
              AI_RESOLVER_CURRENT_CREDENTIAL_FILE: currentPath,
              AI_RESOLVER_NEXT_KEY_ID: "next-rotation-test",
              AI_RESOLVER_NEXT_CREDENTIAL_FILE: nextPath,
              AI_RESOLVER_NEXT_VALID_UNTIL: new Date(
                now + 10 * 60 * 1000 + 1,
              ).toISOString(),
            },
            now,
          ),
        );
        writeFileSync(nextPath, current, { mode: 0o600 });
        assert.throws(() =>
          readSessionResolverConfig(
            {
              AI_RESOLVER_SERVICE_ID: "ai-service",
              AI_RESOLVER_CURRENT_KEY_ID: "current-rotation-test",
              AI_RESOLVER_CURRENT_CREDENTIAL_FILE: currentPath,
              AI_RESOLVER_NEXT_KEY_ID: "next-rotation-test",
              AI_RESOLVER_NEXT_CREDENTIAL_FILE: nextPath,
              AI_RESOLVER_NEXT_VALID_UNTIL: new Date(
                now + 9 * 60 * 1000,
              ).toISOString(),
            },
            now,
          ),
        );
      } finally {
        for (const path of [currentPath, nextPath])
          if (existsSync(path)) unlinkSync(path);
        rmdirSync(directory);
      }
    },
  );

  await t.test(
    "missing, invalid, retired, and expired-next credentials fail closed",
    async () => {
      const app = resolver();
      const session = cookieFor(user.id);
      const response = await request(app)
        .post("/internal/v1/session/resolve")
        .set("Cookie", session.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", session.csrf)
        .expect(401);
      assert.equal(response.body.error.code, "SERVICE_UNAUTHENTICATED");
      for (const headers of [
        serviceHeaders(
          resolverConfig.current.keyId,
          randomBytes(48).toString("base64url"),
        ),
        serviceHeaders("retired-test", randomBytes(48).toString("base64url")),
        {
          ...serviceHeaders(),
          "X-Aegis-Service-ID": "unapproved-service",
        },
      ])
        await request(app)
          .post("/internal/v1/session/resolve")
          .set(headers)
          .set("Cookie", session.cookie)
          .set("Origin", authConfig.webOrigin)
          .set("X-CSRF-Token", session.csrf)
          .expect(401);

      const expiredNext = resolver({} as PrismaClient, {
        ...resolverConfig,
        next: {
          ...resolverConfig.next!,
          validUntil: new Date(Date.now() - 1),
        },
      });
      await request(expiredNext)
        .post("/internal/v1/session/resolve")
        .set(serviceHeaders(resolverConfig.next!.keyId, nextCredential))
        .expect(401);
    },
  );

  await t.test(
    "cookie is mandatory and bearer-only identity is rejected",
    async () => {
      const app = resolver();
      const session = cookieFor(user.id);
      await request(app)
        .post("/internal/v1/session/resolve")
        .set(serviceHeaders())
        .set("Authorization", `Bearer ${session.token}`)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", session.csrf)
        .expect(401);
    },
  );

  await t.test("caller-supplied identity fields are rejected", async () => {
    const session = cookieFor(user.id);
    const response = await request(resolver())
      .post("/internal/v1/session/resolve")
      .set(serviceHeaders())
      .set("Cookie", session.cookie)
      .set("Origin", authConfig.webOrigin)
      .set("X-CSRF-Token", session.csrf)
      .send({ userId: "00000000-0000-4000-8000-000000000000" })
      .expect(400);
    assert.equal(response.body.error.code, "INVALID_INPUT");
  });

  await t.test("Origin and CSRF must match exactly", async () => {
    const session = cookieFor(user.id);
    const app = resolver();
    await request(app)
      .post("/internal/v1/session/resolve")
      .set(serviceHeaders())
      .set("Cookie", session.cookie)
      .set("X-CSRF-Token", session.csrf)
      .expect(403);
    await request(app)
      .post("/internal/v1/session/resolve")
      .set(serviceHeaders())
      .set("Cookie", session.cookie)
      .set("Origin", "https://attacker.example")
      .set("X-CSRF-Token", session.csrf)
      .expect(403);
    await request(app)
      .post("/internal/v1/session/resolve")
      .set(serviceHeaders())
      .set("Cookie", session.cookie)
      .set("Origin", authConfig.webOrigin)
      .expect(403);
    await request(app)
      .post("/internal/v1/session/resolve")
      .set(serviceHeaders())
      .set("Cookie", session.cookie)
      .set("Origin", authConfig.webOrigin)
      .set("X-CSRF-Token", `${session.csrf}x`)
      .expect(403);
  });

  await t.test(
    "expired, revoked, and inactive sessions are rejected",
    async () => {
      const app = resolver();
      const expired = cookieFor(user.id, -1);
      await request(app)
        .post("/internal/v1/session/resolve")
        .set(serviceHeaders())
        .set("Cookie", expired.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", expired.csrf)
        .expect(401);

      const revoked = cookieFor(user.id);
      const tokenHash = createHash("sha256")
        .update(revoked.token)
        .digest("hex");
      await prisma.revokedToken.create({
        data: { tokenHash, expiresAt: new Date(Date.now() + 60_000) },
      });
      try {
        await request(app)
          .post("/internal/v1/session/resolve")
          .set(serviceHeaders())
          .set("Cookie", revoked.cookie)
          .set("Origin", authConfig.webOrigin)
          .set("X-CSRF-Token", revoked.csrf)
          .expect(401);
      } finally {
        await prisma.revokedToken.delete({ where: { tokenHash } });
      }

      await prisma.user.update({
        where: { id: user.id },
        data: { isActive: false },
      });
      try {
        const inactive = cookieFor(user.id);
        await request(app)
          .post("/internal/v1/session/resolve")
          .set(serviceHeaders())
          .set("Cookie", inactive.cookie)
          .set("Origin", authConfig.webOrigin)
          .set("X-CSRF-Token", inactive.csrf)
          .expect(401);
      } finally {
        await prisma.user.update({
          where: { id: user.id },
          data: { isActive: true },
        });
      }
    },
  );

  await t.test("current roles are loaded for each resolution", async () => {
    const session = cookieFor(user.id);
    const app = resolver();
    const before = await request(app)
      .post("/internal/v1/session/resolve")
      .set(serviceHeaders())
      .set("Cookie", session.cookie)
      .set("Origin", authConfig.webOrigin)
      .set("X-CSRF-Token", session.csrf)
      .expect(200);
    const approverRole = await prisma.role.findUniqueOrThrow({
      where: { name: "APPROVER" },
    });
    await prisma.userRole.deleteMany({ where: { userId: user.id } });
    await prisma.userRole.create({
      data: { userId: user.id, roleId: approverRole.id },
    });
    try {
      const after = await request(app)
        .post("/internal/v1/session/resolve")
        .set(serviceHeaders())
        .set("Cookie", session.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", session.csrf)
        .expect(200);
      assert.deepEqual(
        before.body.roles,
        user.roles.map((role) => role.role.name),
      );
      assert.deepEqual(after.body.roles, ["APPROVER"]);
    } finally {
      await prisma.userRole.deleteMany({ where: { userId: user.id } });
      if (originalRoleIds.length)
        await prisma.userRole.createMany({
          data: originalRoleIds.map((roleId) => ({ userId: user.id, roleId })),
        });
    }
  });

  await t.test(
    "unexpected backend errors return a generic failure",
    async () => {
      const backendFailure = Object.assign(
        new Error("synthetic secret-bearing backend failure"),
        { status: 401, code: "SENSITIVE_BACKEND_CODE" },
      );
      const dbThatFailsAfterAuthentication = new Proxy(
        {},
        {
          get(_target, property) {
            if (property === "revokedToken")
              return { findUnique: () => Promise.reject(backendFailure) };
            throw new Error("Unexpected database access in error test");
          },
        },
      ) as PrismaClient;
      const session = cookieFor(user.id);
      const response = await request(resolver(dbThatFailsAfterAuthentication))
        .post("/internal/v1/session/resolve")
        .set(serviceHeaders())
        .set("Cookie", session.cookie)
        .set("Origin", authConfig.webOrigin)
        .set("X-CSRF-Token", session.csrf)
        .expect(500);
      assert.deepEqual(response.body, {
        error: {
          code: "INTERNAL_ERROR",
          message: "An internal error occurred",
        },
      });
      assert(
        !JSON.stringify(response.body).includes("synthetic secret-bearing"),
      );
      assert(!JSON.stringify(response.body).includes("SENSITIVE_BACKEND_CODE"));
    },
  );

  await t.test("rate limiting and response redaction are enabled", async () => {
    const app = resolver();
    const logCapture: string[] = [];
    const originalError = console.error;
    console.error = (...values: unknown[]) => {
      logCapture.push(values.map((value) => String(value)).join(" "));
    };
    try {
      const invalid = await request(app)
        .post("/internal/v1/session/resolve")
        .set("X-Aegis-Service-ID", resolverConfig.serviceId)
        .set("X-Aegis-Service-Key-ID", resolverConfig.current.keyId)
        .set("X-Aegis-Service-Credential", currentCredential)
        .set("Cookie", "__Host-aegiscore=synthetic-session-value")
        .expect(401);
      assert(!JSON.stringify(invalid.body).includes(currentCredential));
      assert(!JSON.stringify(invalid.body).includes("synthetic-session-value"));
    } finally {
      console.error = originalError;
    }
    assert.deepEqual(logCapture, []);
    for (let index = 0; index < 29; index++)
      await request(app)
        .post("/internal/v1/session/resolve")
        .set("X-Aegis-Service-Credential", currentCredential)
        .expect(401);
    const blocked = await request(app)
      .post("/internal/v1/session/resolve")
      .set("X-Aegis-Service-Credential", currentCredential)
      .expect(429);
    assert.equal(blocked.body.error.code, "RATE_LIMITED");
    assert.equal(blocked.headers["cache-control"], "no-store");
    assert(!JSON.stringify(blocked.body).includes(currentCredential));
    assert(!JSON.stringify(blocked.body).includes(nextCredential));
  });
});
