import test from "node:test";
import assert from "node:assert/strict";
import { assertTestDatabaseName } from "../src/lib/test-database.js";
import { databaseUrlFromEnv } from "../src/lib/database-url.js";

test("database test guard accepts only aegiscore_test", () => {
  assert.doesNotThrow(() => assertTestDatabaseName("aegiscore_test"));
  assert.throws(() => assertTestDatabaseName("aegiscore"), {
    message:
      "Refusing database-backed API tests: expected database aegiscore_test, connected to aegiscore",
  });
  assert.throws(() => assertTestDatabaseName(undefined), {
    message:
      "Refusing database-backed API tests: expected database aegiscore_test, connected to unknown",
  });
});

test("database URL fields safely encode reserved credentials", () => {
  const password = "special @:/?#[]%+ value";
  const connection = new URL(
    databaseUrlFromEnv({
      DATABASE_HOST: "db",
      DATABASE_PORT: "5432",
      DATABASE_NAME: "aegiscore_app",
      DATABASE_USER: "user@name",
      DATABASE_PASSWORD: password,
    }),
  );
  assert.equal(connection.hostname, "db");
  assert.equal(decodeURIComponent(connection.username), "user@name");
  assert.equal(decodeURIComponent(connection.password), password);
  assert.equal(connection.pathname, "/aegiscore_app");
});
