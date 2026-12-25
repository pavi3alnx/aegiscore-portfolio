export function databaseUrlFromEnv(env: NodeJS.ProcessEnv): string {
  const explicitUrl = env.DATABASE_URL?.trim();
  if (explicitUrl) return explicitUrl;

  const host = env.DATABASE_HOST;
  const port = env.DATABASE_PORT;
  const database = env.DATABASE_NAME;
  const username = env.DATABASE_USER;
  const password = env.DATABASE_PASSWORD;
  if (!host || !port || !database || !username || password === undefined)
    throw new Error("DATABASE_URL or all DATABASE_* fields are required");

  const schema = env.DATABASE_SCHEMA ?? "public";
  const url = new URL(
    `postgresql://${encodeURIComponent(username)}:${encodeURIComponent(password)}@${host}:${port}/${encodeURIComponent(database)}?schema=${encodeURIComponent(schema)}`,
  );
  return url.toString();
}
