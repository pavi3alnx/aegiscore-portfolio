import { readFileSync } from "node:fs";

export interface AuthConfig {
  secret: string;
  issuer: string;
  audience: string;
  ttl: number;
  webOrigin: string;
  trustProxyHops: number;
}

export interface ResolverCredential {
  keyId: string;
  credential: string;
  validUntil?: Date;
}

export interface SessionResolverConfig {
  serviceId: "ai-service";
  current: ResolverCredential;
  next?: ResolverCredential;
}

function readCredentialFile(path: string, label: string): string {
  let credential: string;
  try {
    credential = readFileSync(path, "utf8").replace(/[\r\n]+$/, "");
  } catch {
    throw new Error(`${label} credential file is unavailable`);
  }
  if (!/^[A-Za-z0-9_-]{43,256}$/.test(credential))
    throw new Error(`${label} credential file is invalid`);
  return credential;
}

function parseKeyId(value: string | undefined, label: string): string {
  const keyId = value?.trim();
  if (!keyId || !/^[A-Za-z0-9._-]{1,64}$/.test(keyId))
    throw new Error(`${label} key ID is invalid`);
  return keyId;
}

export function readSessionResolverConfig(
  env: NodeJS.ProcessEnv = process.env,
  now = Date.now(),
): SessionResolverConfig {
  if (env.AI_RESOLVER_SERVICE_ID !== "ai-service")
    throw new Error("AI_RESOLVER_SERVICE_ID must be ai-service");
  const currentKeyId = parseKeyId(
    env.AI_RESOLVER_CURRENT_KEY_ID,
    "Current resolver",
  );
  const currentPath = env.AI_RESOLVER_CURRENT_CREDENTIAL_FILE?.trim();
  if (!currentPath)
    throw new Error("Current resolver credential file is required");
  const current: ResolverCredential = {
    keyId: currentKeyId,
    credential: readCredentialFile(currentPath, "Current resolver"),
  };

  const nextKeyId = env.AI_RESOLVER_NEXT_KEY_ID?.trim();
  const nextPath = env.AI_RESOLVER_NEXT_CREDENTIAL_FILE?.trim();
  const nextValidUntilText = env.AI_RESOLVER_NEXT_VALID_UNTIL?.trim();
  const hasNext = Boolean(nextKeyId || nextPath || nextValidUntilText);
  if (!hasNext) return { serviceId: "ai-service", current };
  if (!nextKeyId || !nextPath || !nextValidUntilText)
    throw new Error(
      "Next resolver credential settings must be configured together",
    );
  const parsedValidUntil = Date.parse(nextValidUntilText);
  if (
    !Number.isFinite(parsedValidUntil) ||
    parsedValidUntil <= now ||
    parsedValidUntil > now + 10 * 60 * 1000
  )
    throw new Error(
      "Next resolver credential overlap must end within ten minutes",
    );
  const keyId = parseKeyId(nextKeyId, "Next resolver");
  if (keyId === current.keyId)
    throw new Error("Current and next resolver key IDs must differ");
  const nextCredential = readCredentialFile(nextPath, "Next resolver");
  if (nextCredential === current.credential)
    throw new Error("Current and next resolver credentials must differ");
  return {
    serviceId: "ai-service",
    current,
    next: {
      keyId,
      credential: nextCredential,
      validUntil: new Date(parsedValidUntil),
    },
  };
}

export function readAuthConfig(
  env: NodeJS.ProcessEnv = process.env,
): AuthConfig {
  const secret = env.JWT_SECRET;
  if (
    !secret ||
    Buffer.byteLength(secret) < 32 ||
    /placeholder|change-me|replace/i.test(secret)
  )
    throw new Error(
      "JWT_SECRET must be a non-placeholder secret of at least 32 bytes",
    );
  const ttl = Number(env.JWT_TTL_SECONDS ?? "3600");
  if (!Number.isInteger(ttl) || ttl < 60 || ttl > 3600)
    throw new Error("JWT_TTL_SECONDS must be an integer from 60 to 3600");
  const issuer = env.JWT_ISSUER?.trim();
  const audience = env.JWT_AUDIENCE?.trim();
  const webOrigin = env.WEB_ORIGIN?.trim();
  const trustProxyHops = Number(env.TRUST_PROXY_HOPS ?? "0");
  if (!issuer || !audience || !webOrigin)
    throw new Error("JWT_ISSUER, JWT_AUDIENCE and WEB_ORIGIN are required");
  let origin: URL;
  try {
    origin = new URL(webOrigin);
  } catch {
    throw new Error("WEB_ORIGIN must be a valid origin URL");
  }
  if (
    origin.origin !== webOrigin ||
    !["http:", "https:"].includes(origin.protocol)
  )
    throw new Error("WEB_ORIGIN must contain only a valid HTTP(S) origin");
  if (
    !Number.isInteger(trustProxyHops) ||
    trustProxyHops < 0 ||
    trustProxyHops > 3
  )
    throw new Error("TRUST_PROXY_HOPS must be an integer from 0 to 3");
  return { secret, issuer, audience, ttl, webOrigin, trustProxyHops };
}
