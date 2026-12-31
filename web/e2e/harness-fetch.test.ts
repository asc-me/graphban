import { readFileSync } from "node:fs";
import { Agent, createServer, request as httpRequest } from "node:http";
import type { AddressInfo } from "node:net";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import { CONNECTIONS_PER_PAGE, fetchHeaders, limiter } from "./harness-test";

function freeCount(agent: Agent): number {
  return Object.values(agent.freeSockets).flat().length;
}

/**
 * GRPH-3379. Playwright's `route.fetch` keeps a Node keep-alive socket. Vite's HTTP server
 * destroys an idle one after `keepAliveTimeout` (5s). The next module then reused that
 * socket and the layout runs printed `read ECONNRESET` before the page stayed blank.
 * Destroying the idle socket and reading the next request is a race: the same reuse can
 * hang up, reset, or — once the close has been processed — open a new socket and succeed.
 * CI at 2b80150ac3ff took the last of those. `fetchHeaders` sets `connection: close`, so
 * the agent has no socket left to reuse, and that is what this file asserts.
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

  it("holds calls past the limit and runs each one once", async () => {
    const inTurn = limiter(CONNECTIONS_PER_PAGE);
    let active = 0;
    let peak = 0;
    const runs: number[] = [];
    const call = (i: number) =>
      inTurn(async () => {
        peak = Math.max(peak, ++active);
        runs.push(i);
        await new Promise((r) => setTimeout(r, i % 3));
        active--;
        // A failed call must give its slot back.
        if (i % 7 === 0) throw new Error(`boom ${i}`);
        return i;
      });
    const settled = await Promise.allSettled(Array.from({ length: 40 }, (_, i) => call(i)));
    expect(peak).toBe(6);
    expect([...runs].sort((a, b) => a - b)).toEqual(Array.from({ length: 40 }, (_, i) => i));
    expect(settled.filter((s) => s.status === "rejected")).toHaveLength(6);
  });

  it("route.fetch goes through the limiter", () => {
    const source = readFileSync(resolve(process.cwd(), "e2e/harness-test.ts"), "utf8");
    expect(source).toContain("const inTurn = limiter(CONNECTIONS_PER_PAGE);");
    expect(source).toMatch(/await inTurn\(\(\) =>\s+route\.fetch\(/);
  });

  it("keep-alive leaves a socket to reuse; connection close does not", async () => {
    const server = createServer((_req, res) => {
      res.end("ok");
    });
    await new Promise<void>((resolveListen) => server.listen(0, "127.0.0.1", () => resolveListen()));
    const port = (server.address() as AddressInfo).port;

    const get = (agent: Agent, headers?: Record<string, string>) =>
      new Promise<{ ok: boolean; reused: boolean; shouldKeepAlive: boolean }>((done) => {
        const req = httpRequest({ host: "127.0.0.1", port, path: "/", agent, headers }, (res) => {
          res.resume();
          res.on("end", () => done({ ok: true, reused: req.reusedSocket, shouldKeepAlive: req.shouldKeepAlive }));
        });
        req.on("error", () =>
          done({ ok: false, reused: req.reusedSocket, shouldKeepAlive: req.shouldKeepAlive }),
        );
        req.end();
      });

    const kept = new Agent({ keepAlive: true });
    const closed = new Agent({ keepAlive: true });
    try {
      const firstKeep = await get(kept);
      expect(firstKeep).toMatchObject({ ok: true, shouldKeepAlive: true, reused: false });
      expect(freeCount(kept)).toBe(1);
      const secondKeep = await get(kept);
      expect(secondKeep).toMatchObject({ ok: true, reused: true });

      const firstClose = await get(closed, fetchHeaders({ connection: "keep-alive" }));
      expect(firstClose).toMatchObject({ ok: true, shouldKeepAlive: false, reused: false });
      expect(freeCount(closed)).toBe(0);
      const secondClose = await get(closed, fetchHeaders({ connection: "keep-alive" }));
      expect(secondClose).toMatchObject({ ok: true, reused: false });
      expect(freeCount(closed)).toBe(0);
    } finally {
      kept.destroy();
      closed.destroy();
      await new Promise<void>((resolveClose) => server.close(() => resolveClose()));
    }
  });
});
