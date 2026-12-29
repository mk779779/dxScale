import { createServer, type Server } from "node:http";
import { afterEach, expect, it, vi } from "vitest";
import { artifactBlob } from "./api";
const servers: Server[] = [];
afterEach(async () => {
  vi.unstubAllGlobals();
  await Promise.all(
    servers
      .splice(0)
      .map(
        (server) =>
          new Promise<void>((resolve) => server.close(() => resolve())),
      ),
  );
});
function listen(server: Server) {
  servers.push(server);
  return new Promise<string>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      if (!addr || typeof addr === "string") throw new Error("Missing address");
      resolve(`http://127.0.0.1:${addr.port}`);
    });
  });
}
it("rejects an off-origin artifact redirect before storage receives any request", async () => {
  let storageRequests = 0;
  let platformAuth: string | undefined;
  const storage = await listen(
    createServer((_req, res) => {
      storageRequests++;
      res.end("must not be fetched");
    }),
  );
  const platform = await listen(
    createServer((req, res) => {
      platformAuth = req.headers.authorization;
      res.writeHead(307, {
        Location: `${storage}/signed-object?signature=test`,
      });
      res.end();
    }),
  );
  const nativeFetch = globalThis.fetch;
  vi.stubGlobal("fetch", (path: string, options: RequestInit) =>
    nativeFetch(new URL(path, platform), options),
  );
  await expect(
    artifactBlob("tenant-secret", "run-id", "artifact-id"),
  ).rejects.toThrow();
  expect(platformAuth).toBe("Bearer tenant-secret");
  expect(storageRequests).toBe(0);
});
it("downloads attachment bytes directly from the authorized same-origin endpoint", async () => {
  let platformPath: string | undefined;
  let platformAuth: string | undefined;
  const platform = await listen(
    createServer((req, res) => {
      platformPath = req.url;
      platformAuth = req.headers.authorization;
      res.writeHead(200, {
        "Content-Type": "text/plain",
        "Content-Disposition": "attachment; filename=report.txt",
      });
      res.end("report contents");
    }),
  );
  const nativeFetch = globalThis.fetch;
  vi.stubGlobal("fetch", (path: string, options: RequestInit) =>
    nativeFetch(new URL(path, platform), options),
  );
  expect(
    await (await artifactBlob("tenant-secret", "run-id", "artifact-id")).text(),
  ).toBe("report contents");
  expect(platformPath).toBe(
    "/v1/console/runs/run-id/artifacts/artifact-id/download",
  );
  expect(platformAuth).toBe("Bearer tenant-secret");
});
