import type { PrismaClient } from "../generated/prisma/client.js";

export function assertTestDatabaseName(actual: string | undefined): void {
  if (actual !== "aegiscore_test")
    throw new Error(
      `Refusing database-backed API tests: expected database aegiscore_test, connected to ${actual ?? "unknown"}`,
    );
}

export async function assertTestDatabase(db: PrismaClient): Promise<void> {
  const rows = await db.$queryRaw<{ database_name: string }[]>`
    SELECT current_database() AS database_name
  `;
  assertTestDatabaseName(rows[0]?.database_name);
}
