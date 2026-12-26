import "dotenv/config";
import { readAuthConfig, readSessionResolverConfig } from "./lib/config.js";
import { createApp } from "./app.js";
import {
  createInternalResolverHttpsServer,
  readInternalResolverListenerConfig,
} from "./modules/internal/https-server.js";
import type { Server } from "node:http";

let apiServer: Server | undefined;
let internalResolverServer: Server | undefined;
let disconnectDatabase: (() => Promise<void>) | undefined;
let shuttingDown = false;

function shutdown() {
  if (shuttingDown) return;
  shuttingDown = true;
  const servers = [apiServer, internalResolverServer].filter(
    (server): server is Server => server !== undefined && server.listening,
  );
  if (servers.length === 0) {
    void disconnectDatabase?.();
    return;
  }
  let remaining = servers.length;
  for (const server of servers)
    server.close(() => {
      remaining -= 1;
      if (remaining === 0) void disconnectDatabase?.();
    });
}

try {
  const config = readAuthConfig();
  const port = Number(process.env.PORT ?? "3000");
  if (!Number.isInteger(port) || port < 1 || port > 65535)
    throw new Error("Invalid PORT");
  const { prisma } = await import("./lib/prisma.js");
  disconnectDatabase = () => prisma.$disconnect();

  const listenerConfig = readInternalResolverListenerConfig();
  if (listenerConfig) {
    internalResolverServer = createInternalResolverHttpsServer(
      prisma,
      config,
      readSessionResolverConfig(),
      listenerConfig,
    );
    await new Promise<void>((resolve, reject) => {
      const server = internalResolverServer!;
      const onError = (error: Error) => reject(error);
      server.once("error", onError);
      server.listen(listenerConfig.port, listenerConfig.bindHost, () => {
        server.off("error", onError);
        resolve();
      });
    });
    internalResolverServer.on("error", () => {
      console.error("Internal resolver HTTPS listener failed");
      process.exitCode = 1;
      shutdown();
    });
    console.log("AegisCore internal HTTPS resolver listening");
  }

  apiServer = createApp(prisma, config).listen(port, () =>
    console.log(`AegisCore API listening on port ${port}`),
  );
  apiServer.on("error", () => {
    console.error("API server failed to start");
    process.exitCode = 1;
    shutdown();
  });
  for (const signal of ["SIGINT", "SIGTERM"] as const)
    process.on(signal, shutdown);
} catch {
  shutdown();
  console.error("API startup failed; verify environment configuration");
  process.exitCode = 1;
}
