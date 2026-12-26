import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { PrismaClient } from "../src/generated/prisma/client.js";
import type { AuthConfig, SessionResolverConfig } from "../src/lib/config.js";
import {
  createInternalResolverHttpsServer,
  readInternalResolverListenerConfig,
} from "../src/modules/internal/https-server.js";

const authConfig: AuthConfig = {
  secret: "synthetic-test-secret-that-is-never-used-for-a-real-token",
  issuer: "internal-https-test",
  audience: "internal-https-test",
  webOrigin: "https://portfolio.example",
  trustProxyHops: 0,
  ttl: 900,
};
const resolverConfig: SessionResolverConfig = {
  serviceId: "ai-service",
  current: { keyId: "test-key", credential: "s".repeat(43) },
};

function createCertificate(directory: string, dnsName: string) {
  const keyPath = join(directory, `${dnsName}.key`);
  const certPath = join(directory, `${dnsName}.pem`);
  const result = spawnSync(
    process.env.OPENSSL_BIN ?? "openssl",
    [
      "req",
      "-x509",
      "-newkey",
      "rsa:2048",
      "-nodes",
      "-days",
      "2",
      "-keyout",
      keyPath,
      "-out",
      certPath,
      "-subj",
      `/CN=${dnsName}`,
      "-addext",
      `subjectAltName=DNS:${dnsName}`,
    ],
    { encoding: "utf8", timeout: 20_000, windowsHide: true },
  );
  assert.equal(
    result.status,
    0,
    `test-only OpenSSL certificate generation failed (${result.error?.name ?? `exit ${result.status}`})`,
  );
  return { keyPath, certPath };
}

function listenerEnv(
  bindHost: string,
  files: { keyPath: string; certPath: string },
): NodeJS.ProcessEnv {
  return {
    AI_RESOLVER_INTERNAL_BIND_HOST: bindHost,
    AI_RESOLVER_INTERNAL_PORT: "3443",
    AI_RESOLVER_INTERNAL_TLS_KEY_FILE: files.keyPath,
    AI_RESOLVER_INTERNAL_TLS_CERT_FILE: files.certPath,
  };
}

test("internal resolver listener requires an explicit private IPv4 bind", () => {
  for (const bindHost of [
    "0.0.0.0",
    "::",
    "203.0.113.7",
    "aegiscore-api-internal",
  ])
    assert.throws(
      () =>
        readInternalResolverListenerConfig({
          AI_RESOLVER_INTERNAL_BIND_HOST: bindHost,
          AI_RESOLVER_INTERNAL_PORT: "3443",
          AI_RESOLVER_INTERNAL_TLS_KEY_FILE: "unused-key",
          AI_RESOLVER_INTERNAL_TLS_CERT_FILE: "unused-cert",
        }),
      /invalid/,
    );

  assert.equal(readInternalResolverListenerConfig({}), undefined);
});

test("listener validates the exact DNS SAN and binds only to the configured interface", async (t) => {
  const directory = mkdtempSync(join(tmpdir(), "aegiscore-internal-https-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const validFiles = createCertificate(directory, "aegiscore-api-internal");
  const wrongHostFiles = createCertificate(directory, "wrong.example");

  assert.throws(
    () =>
      readInternalResolverListenerConfig(
        listenerEnv("127.0.0.1", wrongHostFiles),
      ),
    /unavailable or invalid/,
  );
  const config = readInternalResolverListenerConfig(
    listenerEnv("127.0.0.1", validFiles),
  );
  assert(config);
  assert.equal(config.bindHost, "127.0.0.1");

  const server = createInternalResolverHttpsServer(
    {} as PrismaClient,
    authConfig,
    resolverConfig,
    { ...config, port: 0 },
  );
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });
  const address = server.address();
  assert(address && typeof address !== "string");
  assert.equal(address.address, "127.0.0.1");
  assert(address.port > 0);
  await new Promise<void>((resolve, reject) =>
    server.close((error) => (error ? reject(error) : resolve())),
  );
});
