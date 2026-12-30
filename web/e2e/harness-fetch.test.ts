import { readFileSync } from "node:fs";
import { Agent, createServer, request as httpRequest } from "node:http";
import type { AddressInfo, Socket } from "node:net";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import { fetchHeaders } from "./harness-test";

/**
 * GRPH-3379. Playwright's `route.fetch` keeps a Node keep-alive socket. Vite's HTTP server
 * destroys an idle one after `keepAliveTimeout` (5s), and the next read is `read ECONNRESET`
 * — the line both layout runs printed before the page stayed blank. Destroying the idle
 * socket here is that timeout, without waiting 5s for it. `fetchHeaders` sets
 * `connection: close`, so the agent has no socket left to reuse.
 */
describe("harness route.fetch", () => {
  it("drops a keep-alive the browser sent", () => {
    expect(fetchHeaders({ connection: "keep-alive", accept: "text/css" })).toEqual({
      accept: "text/css",
      connection: "close",
    });
    expect(fetchHeaders({ Connection: "keep-alive" })).toEqual({ connection: "close" });
  });

  it("route.fetch sends those headers", () => {
    const source = readFileSync(resolve(process.cwd(), "e2e/harness-test.ts"), "utf8");
    expect(source).toContain("headers: fetchHeaders(route.request().headers())");
  });

  it("a reused socket the server closed is read ECONNRESET; connection close is not reused", async () => {
    const server = createServer((_req, res) => {
      res.end("ok");
    });
    let sock: Socket | undefined;
    server.on("connection", (next) => {
      sock = next;
    });
    await new Promise<void>((resolveListen) => server.listen(0, "127.0.0.1", () => resolveListen()));
    const port = (server.address() as AddressInfo).port;

    const get = (agent: Agent, headers?: Record<string, string>) =>
      new Promise<{ ok: boolean; message?: string; reused: boolean; shouldKeepAlive: boolean }>((done) => {
        const req = httpRequest({ host: "127.0.0.1", port, path: "/", agent, headers }, (res) => {
          res.resume();
          res.on("end", () => done({ ok: true, reused: req.reusedSocket, shouldKeepAlive: req.shouldKeepAlive }));
        });
        req.on("error", (err) =>
          done({ ok: false, message: err.message, reused: req.reusedSocket, shouldKeepAlive: req.shouldKeepAlive }),
        );
        req.end();
      });

    const kept = new Agent({ keepAlive: true });
    const closed = new Agent({ keepAlive: true });
    try {
      await get(kept);
      sock!.destroy();
      const reset = await get(kept);
      expect(reset).toMatchObject({ ok: false, message: "read ECONNRESET", reused: true });

      const first = await get(closed, fetchHeaders({ connection: "keep-alive" }));
      expect(first).toMatchObject({ ok: true, shouldKeepAlive: false, reused: false });
      sock!.destroy();
      const second = await get(closed, fetchHeaders({ connection: "keep-alive" }));
      expect(second).toMatchObject({ ok: true, reused: false });
    } finally {
      kept.destroy();
      closed.destroy();
      await new Promise<void>((resolveClose) => server.close(() => resolveClose()));
    }
  });
});
