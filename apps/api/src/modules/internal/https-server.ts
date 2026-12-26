import { readFileSync } from "node:fs";
import { isIPv4 } from "node:net";
import { createServer, type Server } from "node:https";
import { X509Certificate } from "node:crypto";
import type { PrismaClient } from "../../generated/prisma/client.js";
import type {
  AuthConfig,
  SessionResolverConfig,
} from "../../lib/config.js";
import { createSessionResolverApp } from "./session-resolver.js";

export interface InternalResolverListenerConfig {
  bindHost: string;
  port: number;
  key: Buffer;
  cert: Buffer;
}

function isPrivateOrLoopbackIPv4(value: string): boolean {
  if (!isIPv4(value)) return false;
  const octets = value.split(".").map(Number);
  return (
    octets[0] === 10 ||
    octets[0] === 127 ||
    (octets[0] === 172 && octets[1]! >= 16 && octets[1]! <= 31) ||
    (octets[0] === 192 && octets[1] === 168)
  );
}

function readTlsFiles(
  keyPath: string,
  certPath: string,
): { key: Buffer; cert: Buffer } {
  try {
    const key = readFileSync(keyPath);
    const cert = readFileSync(certPath);
    const leaf = new X509Certificate(cert);
    const hostnameMatch = leaf.checkHost("aegiscore-api-internal", {
      subject: "never",
      wildcards: false,
    });
    const now = Date.now();
    const notBefore = Date.parse(leaf.validFrom);
    const notAfter = Date.parse(leaf.validTo);
    if (
      hostnameMatch !== "aegiscore-api-internal" ||
      !Number.isFinite(notBefore) ||
      !Number.isFinite(notAfter) ||
      now < notBefore ||
      now >= notAfter
    )
      throw new Error("Certificate identity or validity is invalid");
    return { key, cert };
  } catch {
    throw new Error(
      "Internal resolver TLS certificate or private key is unavailable or invalid",
    );
  }
}

export function readInternalResolverListenerConfig(
  env: NodeJS.ProcessEnv = process.env,
): InternalResolverListenerConfig | undefined {
  const bindHost = env.AI_RESOLVER_INTERNAL_BIND_HOST?.trim();
  const portText = env.AI_RESOLVER_INTERNAL_PORT?.trim();
  const keyPath = env.AI_RESOLVER_INTERNAL_TLS_KEY_FILE?.trim();
  const certPath = env.AI_RESOLVER_INTERNAL_TLS_CERT_FILE?.trim();
  const supplied = [bindHost, portText, keyPath, certPath].filter(Boolean).length;
  if (supplied === 0) return undefined;
  if (supplied !== 4)
    throw new Error("Internal resolver listener settings must be configured together");
  const port = Number(portText);
  if (
    !bindHost ||
    !isPrivateOrLoopbackIPv4(bindHost) ||
    !Number.isInteger(port) ||
    port < 1 ||
    port > 65535 ||
    !keyPath ||
    !certPath
  )
    throw new Error("Internal resolver listener settings are invalid");
  const tls = readTlsFiles(keyPath, certPath);
  return { bindHost, port, ...tls };
}

export function createInternalResolverHttpsServer(
  db: PrismaClient,
  authConfig: AuthConfig,
  resolverConfig: SessionResolverConfig,
  listenerConfig: InternalResolverListenerConfig,
): Server {
  const server = createServer(
    {
      key: listenerConfig.key,
      cert: listenerConfig.cert,
      minVersion: "TLSv1.2",
      maxHeaderSize: 16 * 1024,
    },
    createSessionResolverApp(db, authConfig, resolverConfig),
  );
  server.requestTimeout = 5_000;
  server.headersTimeout = 5_000;
  server.keepAliveTimeout = 1_000;
  return server;
}
