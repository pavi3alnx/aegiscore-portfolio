export interface AuthConfig {
  secret: string;
  issuer: string;
  audience: string;
  ttl: number;
  webOrigin: string;
  trustProxyHops: number;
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
