import bcrypt from "bcrypt";
import jwt from "jsonwebtoken";
import { createHash, randomUUID, randomBytes } from "node:crypto";
import type { RequestHandler } from "express";
import type { PrismaClient, RoleName } from "../../generated/prisma/client.js";
import type { AuthConfig } from "../../lib/config.js";
import { ApiError } from "../../lib/errors.js";
const identitySelect = {
  id: true,
  email: true,
  displayName: true,
  isActive: true,
  roles: { select: { role: { select: { name: true } } } },
} as const;
export type Identity = {
  id: string;
  email: string;
  displayName: string;
  isActive: boolean;
  roles: RoleName[];
};
declare global {
  namespace Express {
    interface Request {
      identity?: Identity;
      token?: {
        hash: string;
        expiresAt: Date;
        csrf: string;
        source: "cookie" | "bearer";
      };
    }
  }
}
export function createAuth(db: PrismaClient, config: AuthConfig) {
  const cookieName = "__Host-aegiscore";
  const cookieOptions = `Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=${config.ttl}`;
  const clearCookie = `${cookieName}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0`;
  // Equal-cost bcrypt verification for unknown users; no reusable plaintext credential.
  const dummyHash = bcrypt.hash(randomBytes(32).toString("hex"), 12);
  const invalid = () =>
    new ApiError(401, "INVALID_CREDENTIALS", "Invalid email or password");
  const login: RequestHandler = async (req, res) => {
    const origin = req.get("origin");
    if (origin && origin !== config.webOrigin)
      throw new ApiError(
        403,
        "ORIGIN_REJECTED",
        "Request origin is not allowed",
      );
    const { email, password } = req.body ?? {};
    if (
      typeof email !== "string" ||
      !email.trim() ||
      email.length > 254 ||
      !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim()) ||
      typeof password !== "string" ||
      !password ||
      Buffer.byteLength(password) > 72
    )
      throw new ApiError(
        400,
        "INVALID_INPUT",
        "Valid email and password are required",
      );
    const user = await db.user.findUnique({
      where: { email: email.trim() },
      select: { ...identitySelect, passwordHash: true },
    });
    const matches = await bcrypt.compare(
      password,
      user?.passwordHash ?? (await dummyHash),
    );
    if (!user || !matches || !user.isActive) throw invalid();
    const csrf = randomBytes(32).toString("base64url");
    const accessToken = jwt.sign({ csrf }, config.secret, {
      jwtid: randomUUID(),
      algorithm: "HS256",
      subject: user.id,
      issuer: config.issuer,
      audience: config.audience,
      expiresIn: config.ttl,
    });
    const response = {
      expiresIn: config.ttl,
      user: {
        id: user.id,
        email: user.email,
        displayName: user.displayName,
        roles: user.roles.map((r) => r.role.name),
      },
    };
    res.set("Cache-Control", "no-store");
    if (origin) {
      res
        .set("Set-Cookie", `${cookieName}=${accessToken}; ${cookieOptions}`)
        .json({
          ...response,
          csrfToken: csrf,
        });
    } else {
      // Non-browser API clients may opt into bearer auth; browsers always send Origin on POST.
      res.json({ ...response, accessToken, tokenType: "Bearer" });
    }
  };
  const authenticate: RequestHandler = async (req, res, next) => {
    const header = req.get("authorization");
    const bearer = header?.match(/^Bearer ([^\s]+)$/i)?.[1];
    const cookieHeader = req.headers.cookie ?? "";
    const cookie = cookieHeader
      .split(";")
      .map((part) => part.trim())
      .find((part) => part.startsWith(`${cookieName}=`))
      ?.slice(cookieName.length + 1);
    const tokenValue = bearer ?? cookie;
    const source = bearer ? "bearer" : "cookie";
    if (!tokenValue || tokenValue.length > 4096)
      throw new ApiError(
        401,
        "UNAUTHENTICATED",
        "A valid bearer token is required",
      );
    let subject: string;
    let expiresAt: Date;
    let csrf = "";
    try {
      const payload = jwt.verify(tokenValue, config.secret, {
        algorithms: ["HS256"],
        issuer: config.issuer,
        audience: config.audience,
        maxAge: config.ttl,
      });
      if (
        typeof payload === "string" ||
        typeof payload.exp !== "number" ||
        typeof payload.iat !== "number" ||
        typeof payload.sub !== "string" ||
        !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(
          payload.sub,
        )
      )
        throw new Error("Invalid claims");
      subject = payload.sub;
      expiresAt = new Date(payload.exp * 1000);
      if (typeof payload.csrf === "string") csrf = payload.csrf;
    } catch {
      throw new ApiError(
        401,
        "UNAUTHENTICATED",
        "A valid bearer token is required",
      );
    }
    if (source === "cookie") {
      if (csrf.length < 32)
        throw new ApiError(
          401,
          "UNAUTHENTICATED",
          "A valid session cookie is required",
        );
      if (
        req.method !== "GET" &&
        req.method !== "HEAD" &&
        req.method !== "OPTIONS" &&
        (req.get("origin") !== config.webOrigin ||
          req.get("x-csrf-token") !== csrf)
      )
        throw new ApiError(403, "CSRF_REJECTED", "CSRF validation failed");
    }
    const hash = createHash("sha256").update(tokenValue).digest("hex");
    if (await db.revokedToken.findUnique({ where: { tokenHash: hash } }))
      throw new ApiError(
        401,
        "UNAUTHENTICATED",
        "A valid bearer token is required",
      );
    req.token = { hash, expiresAt, csrf, source };
    const user = await db.user.findUnique({
      where: { id: subject },
      select: identitySelect,
    });
    if (!user?.isActive)
      throw new ApiError(
        401,
        "UNAUTHENTICATED",
        "A valid bearer token is required",
      );
    req.identity = {
      id: user.id,
      email: user.email,
      displayName: user.displayName,
      isActive: user.isActive,
      roles: user.roles.map((r) => r.role.name),
    };
    res.set("Cache-Control", "no-store");
    next();
  };
  const logout: RequestHandler = async (req, res) => {
    await db.$transaction(async (tx) => {
      await tx.revokedToken.deleteMany({
        where: { expiresAt: { lte: new Date() } },
      });
      await tx.revokedToken.upsert({
        where: { tokenHash: req.token!.hash },
        update: {},
        create: { tokenHash: req.token!.hash, expiresAt: req.token!.expiresAt },
      });
    });
    res.set("Set-Cookie", clearCookie).status(204).end();
  };
  return { login, authenticate, logout };
}
