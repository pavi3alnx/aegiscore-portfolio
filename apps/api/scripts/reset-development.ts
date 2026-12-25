import { demoUsers } from "../src/lib/demo-users.js";
import { prisma } from "../src/lib/prisma.js";

const demoEmails = demoUsers.map((user) => user.email);

function confirmDevelopmentTarget() {
  const rawUrl = process.env.DATABASE_URL;
  const configuredName = process.env.SEED_TARGET_DATABASE;
  if (!rawUrl || configuredName !== "aegiscore")
    throw new Error("Explicit aegiscore target confirmation is required");
  let url: URL;
  try {
    url = new URL(rawUrl);
  } catch {
    throw new Error("DATABASE_URL must be a valid PostgreSQL URL");
  }
  const database = decodeURIComponent(url.pathname.replace(/^\/+/, ""));
  if (
    !["postgres:", "postgresql:"].includes(url.protocol) ||
    !["localhost", "127.0.0.1", "::1"].includes(url.hostname.toLowerCase()) ||
    database !== "aegiscore"
  )
    throw new Error("Refusing reset outside local development aegiscore");
}

async function main() {
  if (process.env.NODE_ENV !== "development")
    throw new Error("Development-only reset required");
  confirmDevelopmentTarget();
  if (!process.argv.includes("--confirm-development-reset"))
    throw new Error("Pass --confirm-development-reset to confirm cleanup");
  const [connected] = await prisma.$queryRaw<{ name: string }[]>`
    SELECT current_database() AS name
  `;
  if (connected?.name !== "aegiscore")
    throw new Error("Connected database identity did not match aegiscore");

  const result = await prisma.$transaction(async (tx) => {
    await tx.$executeRaw`SELECT pg_advisory_xact_lock(73103, 1)`;
    await tx.$executeRawUnsafe("ALTER TABLE audit_events DISABLE TRIGGER USER");
    const audits = await tx.auditEvent.deleteMany();
    const decisions = await tx.approvalDecision.deleteMany();
    const assignments = await tx.approvalAssignment.deleteMany();
    const receipts = await tx.submissionReceipt.deleteMany();
    const requests = await tx.request.deleteMany();
    const revokedTokens = await tx.revokedToken.deleteMany();
    const userRoles = await tx.userRole.deleteMany();
    const users = await tx.user.deleteMany({
      where: { email: { notIn: demoEmails } },
    });

    const [unexpectedUsers, remainingRequests, remainingAudits] =
      await Promise.all([
        tx.user.count({ where: { email: { notIn: demoEmails } } }),
        tx.request.count(),
        tx.auditEvent.count(),
      ]);
    if (
      unexpectedUsers !== 0 ||
      remainingRequests !== 0 ||
      remainingAudits !== 0
    )
      throw new Error("Development cleanup verification failed");
    await tx.$executeRawUnsafe("ALTER TABLE audit_events ENABLE TRIGGER USER");
    return {
      removed: {
        users: users.count,
        userRoles: userRoles.count,
        requests: requests.count,
        assignments: assignments.count,
        decisions: decisions.count,
        auditEvents: audits.count,
        submissionReceipts: receipts.count,
        revokedTokens: revokedTokens.count,
      },
    };
  });
  console.log(`Development reset complete: ${JSON.stringify(result.removed)}`);
}

main()
  .catch((error: unknown) => {
    const value = error as { name?: unknown; code?: unknown };
    const name = typeof value?.name === "string" ? value.name : "UnknownError";
    const code = typeof value?.code === "string" ? ` ${value.code}` : "";
    console.error(
      `Development reset failed (${name}${code}); no success claimed.`,
    );
    process.exitCode = 1;
  })
  .finally(() => prisma.$disconnect());
