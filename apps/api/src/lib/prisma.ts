import "dotenv/config";
import { PrismaPg } from "@prisma/adapter-pg";
import { PrismaClient } from "../generated/prisma/client.js";
import { databaseUrlFromEnv } from "./database-url.js";
const connectionString = databaseUrlFromEnv(process.env);
const globalDatabase = globalThis as unknown as { prisma?: PrismaClient };
export const prisma =
  globalDatabase.prisma ??
  new PrismaClient({ adapter: new PrismaPg({ connectionString }), log: [] });
if (process.env.NODE_ENV !== "production") globalDatabase.prisma = prisma;
