import bcrypt from "bcrypt";
import { readFile } from "node:fs/promises";
import { prisma } from "../src/lib/prisma.js";
import { databaseUrlFromEnv } from "../src/lib/database-url.js";
import { Prisma, RoleName } from "../src/generated/prisma/client.js";
import {
  demoCredentialsPath,
  demoUsers,
  parseDemoCredentials,
} from "../src/lib/demo-users.js";

const testProfiles = [
  {
    email: "admin@aegiscore.example",
    displayName: "admin",
    roles: ["ADMIN", "REQUESTER"],
  },
  {
    email: "requester@aegiscore.example",
    displayName: "requester",
    roles: ["REQUESTER"],
  },
  {
    email: "approver-one@aegiscore.example",
    displayName: "approver-one",
    roles: ["APPROVER"],
  },
  {
    email: "approver-two@aegiscore.example",
    displayName: "approver-two",
    roles: ["APPROVER"],
  },
] as const;

function verifiedDatabaseName() {
  const rawUrl = databaseUrlFromEnv(process.env);
  const confirmedName = process.env.SEED_TARGET_DATABASE;
  if (!rawUrl || !confirmedName)
    throw new Error("DATABASE_URL and SEED_TARGET_DATABASE are required");
  let actualName: string;
  let host: string;
  try {
    const url = new URL(rawUrl);
    if (!new Set(["postgres:", "postgresql:"]).has(url.protocol))
      throw new Error();
    actualName = decodeURIComponent(url.pathname.replace(/^\/+/, ""));
    host = url.hostname.toLowerCase();
  } catch {
    throw new Error("DATABASE_URL must be a valid PostgreSQL URL");
  }
  if (
    !actualName ||
    actualName !== confirmedName ||
    !new Set([
      "aegiscore",
      "aegiscore_demo",
      "aegiscore_test",
      "aegiscore_app",
    ]).has(actualName) ||
    (!new Set(["localhost", "127.0.0.1", "::1"]).has(host) &&
      !(
        host === "db" &&
        actualName === "aegiscore_app" &&
        process.env.ALLOW_COMPOSE_SEED === "1"
      )) ||
    (actualName === "aegiscore" && process.env.ALLOW_AEGISCORE_SEED !== "1")
  )
    throw new Error(
      "Refusing seed because the target must be an explicitly confirmed local development database",
    );
  return actualName;
}

let seedPhase = "startup";

async function main() {
  seedPhase = "environment validation";
  if (process.env.NODE_ENV !== "development")
    throw new Error("Seed requires NODE_ENV=development");
  const databaseName = verifiedDatabaseName();
  const [connected] = await prisma.$queryRaw<{ name: string }[]>`
    SELECT current_database() AS name
  `;
  if (connected?.name !== databaseName)
    throw new Error("Connected database identity did not match target");
  const isTestDatabase = databaseName === "aegiscore_test";
  const fixturePassword = process.env.SEED_PASSWORD;
  if (
    isTestDatabase &&
    (!fixturePassword || Buffer.byteLength(fixturePassword, "utf8") > 72)
  )
    throw new Error("SEED_PASSWORD must be set and no more than 72 bytes");
  seedPhase = "demo credential file validation";
  const credentials = parseDemoCredentials(
    await readFile(demoCredentialsPath, "utf8").catch(() => {
      throw new Error("Run npm run db:demo-credentials before seeding");
    }),
  );
  seedPhase = "fixture password hashing";
  const fixtureHash = isTestDatabase
    ? await bcrypt.hash(fixturePassword!, 12)
    : null;
  seedPhase = "demo password hashing";
  const demoPasswordHashes = new Map<string, string>();
  for (const profile of demoUsers)
    demoPasswordHashes.set(
      profile.email,
      await bcrypt.hash(credentials.get(profile.email)!, 12),
    );

  seedPhase = "database seed transaction";
  await prisma.$transaction(async (tx) => {
    const roleIds = new Map<RoleName, string>();
    for (const name of Object.values(RoleName)) {
      const role = await tx.role.upsert({
        where: { name },
        update: {},
        create: { name },
      });
      roleIds.set(name, role.id);
    }

    seedPhase = "demo account upserts";
    const demoAccounts = new Map<string, string>();
    for (const profile of demoUsers) {
      const passwordHash = demoPasswordHashes.get(profile.email)!;
      const user = await tx.user.upsert({
        where: { email: profile.email },
        update: {
          displayName: profile.displayName,
          passwordHash,
          isActive: true,
        },
        create: {
          email: profile.email,
          displayName: profile.displayName,
          passwordHash,
          isActive: true,
        },
      });
      const roleId = roleIds.get(profile.role as RoleName)!;
      demoAccounts.set(profile.email, user.id);
      await tx.userRole.upsert({
        where: { userId_roleId: { userId: user.id, roleId } },
        update: {},
        create: { userId: user.id, roleId },
      });
      await tx.userRole.deleteMany({
        where: { userId: user.id, roleId: { not: roleId } },
      });
    }

    seedPhase = "isolated test fixture upserts";
    const fixtures: { id: string }[] = [];
    if (isTestDatabase) {
      for (const profile of testProfiles) {
        const user = await tx.user.upsert({
          where: { email: profile.email },
          update: { passwordHash: fixtureHash!, isActive: true },
          create: {
            email: profile.email,
            displayName: profile.displayName,
            passwordHash: fixtureHash!,
          },
        });
        fixtures.push(user);
        for (const roleName of profile.roles) {
          const roleId = roleIds.get(roleName as RoleName)!;
          await tx.userRole.upsert({
            where: { userId_roleId: { userId: user.id, roleId } },
            update: {},
            create: { userId: user.id, roleId },
          });
        }
        await tx.userRole.deleteMany({
          where: {
            userId: user.id,
            roleId: { notIn: profile.roles.map((name) => roleIds.get(name)!) },
          },
        });
      }
    }

    seedPhase = "request fixture creation";
    const examples = isTestDatabase
      ? [
          {
            requester: fixtures[1]?.id,
            approvers: [fixtures[2]?.id],
            amount: "9999",
            type: "EXPENSE" as const,
            category: "TRAVEL",
            reason: "Development workflow fixture",
            rejected: false,
          },
          {
            requester: fixtures[1]?.id,
            approvers: [fixtures[2]?.id],
            amount: "10000",
            type: "EXPENSE" as const,
            category: "EQUIPMENT",
            reason: "Development workflow fixture",
            rejected: false,
          },
          {
            requester: fixtures[1]?.id,
            approvers: [fixtures[2]?.id, fixtures[3]?.id],
            amount: "10001",
            type: "ACCESS" as const,
            category: "SYSTEM_ACCESS",
            reason: "Development workflow fixture",
            rejected: false,
          },
          {
            requester: fixtures[1]?.id,
            approvers: [fixtures[2]?.id],
            amount: "250",
            type: "EXPENSE" as const,
            category: "TRAVEL",
            reason: "Development workflow fixture",
            rejected: true,
          },
        ]
      : databaseName === "aegiscore_demo"
        ? [
            {
              requester: demoAccounts.get("requester1@example.com"),
              approvers: [demoAccounts.get("approver1@example.com")],
              amount: "9999",
              type: "EXPENSE" as const,
              category: "Customer travel",
              reason: "Travel to the regional customer workshop.",
              rejected: false,
            },
            {
              requester: demoAccounts.get("requester2@example.com"),
              approvers: [demoAccounts.get("approver2@example.com")],
              amount: "10000",
              type: "EXPENSE" as const,
              category: "Office equipment",
              reason: "Replace the shared conference room display.",
              rejected: false,
            },
            {
              requester: demoAccounts.get("requester3@example.com"),
              approvers: [
                demoAccounts.get("approver3@example.com"),
                demoAccounts.get("approver4@example.com"),
              ],
              amount: "10001",
              type: "ACCESS" as const,
              category: "System access",
              reason: "Request temporary access to the reporting workspace.",
              rejected: false,
            },
            {
              requester: demoAccounts.get("requester1@example.com"),
              approvers: [demoAccounts.get("approver5@example.com")],
              amount: "250",
              type: "EXPENSE" as const,
              category: "Training",
              reason: "Request reimbursement for an approved training course.",
              rejected: true,
            },
          ]
        : [];
    for (let index = 0; index < examples.length; index++) {
      const example = examples[index];
      if (!example.requester || example.approvers.some((approver) => !approver))
        throw new Error("Required seed users are unavailable");
      const id = `00000000-0000-4000-8000-00000000000${index + 1}`;
      if (await tx.request.findUnique({ where: { id } })) continue;
      const requiredStages = example.approvers.length;
      const rejected = example.rejected;
      const request = await tx.request.create({
        data: {
          id,
          requesterId: example.requester,
          type: example.type,
          category: example.category,
          reason: example.reason,
          amount: new Prisma.Decimal(example.amount),
          requiredStages,
          activeStage: rejected ? null : 1,
          status: rejected ? "REJECTED" : "PENDING",
        },
      });
      let firstAssignment = "";
      for (let stage = 1; stage <= requiredStages; stage++) {
        const assignment = await tx.approvalAssignment.create({
          data: {
            requestId: id,
            stage,
            approverId: example.approvers[stage - 1]!,
          },
        });
        if (stage === 1) firstAssignment = assignment.id;
      }
      await tx.auditEvent.create({
        data: {
          actorId: example.requester,
          requestId: id,
          action: "REQUEST_SUBMITTED",
          occurredAt: request.submittedAt,
          newState: { status: "PENDING", activeStage: 1 },
        },
      });
      if (rejected) {
        const decision = await tx.approvalDecision.create({
          data: {
            assignmentId: firstAssignment,
            actorId: example.approvers[0]!,
            stage: 1,
            outcome: "REJECTED",
            rejectionReason: "Sample request lacks supporting evidence",
          },
        });
        await tx.auditEvent.create({
          data: {
            actorId: example.approvers[0]!,
            requestId: id,
            stage: 1,
            action: "REQUEST_REJECTED",
            occurredAt: decision.decidedAt,
            previousState: { status: "PENDING", activeStage: 1 },
            newState: { status: "REJECTED", activeStage: null },
          },
        });
      }
    }
  });

  console.log(
    isTestDatabase
      ? "Isolated test seed complete: 10 demo accounts, 4 integration fixtures, and 4 workflow fixtures."
      : databaseName === "aegiscore_demo"
        ? "Development demo seed complete: 10 demo accounts and 4 deliberate demonstration requests."
        : "AegisCore development account seed complete: 10 demo accounts; request tables remain unchanged.",
  );
}

main()
  .catch((error: unknown) => {
    const value = error as { name?: unknown; code?: unknown };
    const name = typeof value?.name === "string" ? value.name : "UnknownError";
    const code = typeof value?.code === "string" ? ` ${value.code}` : "";
    console.error(
      `Seed failed during ${seedPhase} (${name}${code}); check the confirmed development database and local credential file.`,
    );
    process.exitCode = 1;
  })
  .finally(() => prisma.$disconnect());
