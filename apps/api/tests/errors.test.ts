import test from "node:test";
import assert from "node:assert/strict";
import { errorHandler } from "../src/lib/errors.js";

test("unexpected API errors are logged safely but hidden from clients", () => {
  const logged: unknown[][] = [];
  const originalError = console.error;
  let status = 0;
  let response: unknown;
  console.error = (...args: unknown[]) => logged.push(args);
  try {
    errorHandler(
      Object.assign(
        new Error(
          "query failed at postgres://user:password@localhost/db password=secret-value",
        ),
        { code: "P2010" },
      ),
      {
        method: "PUT",
        path: "/api/v1/admin/requests/example/assignments/1",
      } as never,
      {
        status(value: number) {
          status = value;
          return this;
        },
        json(value: unknown) {
          response = value;
          return this;
        },
      } as never,
      (() => undefined) as never,
    );
  } finally {
    console.error = originalError;
  }

  assert.equal(status, 500);
  assert.deepEqual(response, {
    error: {
      code: "INTERNAL_ERROR",
      message: "An internal error occurred",
    },
  });
  assert.equal(logged.length, 1);
  assert.equal(logged[0][0], "Unhandled API exception");
  const details = logged[0][1] as Record<string, unknown>;
  assert.equal(details.code, "P2010");
  assert.equal(details.method, "PUT");
  assert.equal(typeof details.stack, "string");
  const diagnostic = JSON.stringify(details);
  assert(!diagnostic.includes("password@"));
  assert(!diagnostic.includes("secret-value"));
  assert(diagnostic.includes("[redacted]"));
});
