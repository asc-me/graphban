import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import { DEFAULT_BENCH_PORT, portFrom, viteCommand } from "./ports";

/** vitest runs from `web/`, which is also playwright's cwd for the server commands. */
const WEB = process.cwd();

/**
 * GRPH-2179: the playwright web servers must start in the `/bin/sh` playwright spawns,
 * which has no pnpm on PATH on the self-hosted runners, and on a per-job port because
 * those runners share a host.
 */
describe("playwright web servers", () => {
  afterEach(() => {
    delete process.env.BENCH_PORT;
    delete process.env.LAYOUT_PORT;
  });

  it("start without a bare pnpm and follow the configured ports", async () => {
    process.env.BENCH_PORT = "6123";
    process.env.LAYOUT_PORT = "6124";
    vi.resetModules();
    const { default: config } = await import("../playwright.config");
    const servers = Array.isArray(config.webServer) ? config.webServer : [config.webServer!];
    expect(servers).toHaveLength(2);
    for (const server of servers) {
      expect(server.command).not.toMatch(/\bpnpm\b/);
      expect(server.command).not.toMatch(/\bnpx\b/);
      expect(server.command).toMatch(/^node node_modules\/vite\/bin\/vite\.js /);
    }
    expect(servers.map((s) => s.url)).toEqual(["http://127.0.0.1:6123", "http://127.0.0.1:6124"]);
    expect(servers[0].command).toContain("--port 6123 --strictPort");
    expect(servers[1].command).toContain("--port 6124 --strictPort");
    expect(config.use?.baseURL).toBe("http://127.0.0.1:6123");
    // GRPH-3081: the first import of the config loads `@playwright/test`, which took 7.7 s on a
    // busy CI runner and tripped vitest's 5 s default; this one test gets its own longer limit.
  }, 30_000);

  it("the vite binary the commands name is installed", () => {
    const bin = resolve(WEB, "node_modules/vite/bin/vite.js");
    expect(readFileSync(bin, "utf8")).toMatch(/^#!/);
  });

  it("no layout test hard-codes the layout port", () => {
    for (const name of [
      "item-detail-layout",
      "harness-grid-layout",
      "fix-dialog-states",
      "triage-bug-line",
      "tracker-maintenance",
      "rules-found-bug",
    ]) {
      const src = readFileSync(resolve(WEB, "e2e", `${name}.play.ts`), "utf8");
      expect(src, name).not.toMatch(/127\.0\.0\.1:51\d\d/);
    }
  });
});

describe("portFrom", () => {
  it("falls back when unset and rejects junk", () => {
    expect(portFrom(undefined, DEFAULT_BENCH_PORT, "BENCH_PORT")).toBe(5199);
    expect(portFrom("", DEFAULT_BENCH_PORT, "BENCH_PORT")).toBe(5199);
    expect(portFrom("40001", DEFAULT_BENCH_PORT, "BENCH_PORT")).toBe(40001);
    expect(() => portFrom("abc", 1, "BENCH_PORT")).toThrow(/not a TCP port/);
    expect(() => portFrom("70000", 1, "BENCH_PORT")).toThrow(/not a TCP port/);
  });

  it("viteCommand names the config and port", () => {
    expect(viteCommand("e2e/x.ts", 7)).toBe(
      "node node_modules/vite/bin/vite.js --config e2e/x.ts --host 127.0.0.1 --port 7 --strictPort",
    );
  });
});

/**
 * GRPH-3033: a layout page loaded over Chrome's own network goes blank for good when the
 * host gains a network interface mid-load. `harness-test.ts` is what keeps it off that path.
 * GRPH-3034: the canvas bench page is loaded the same way, so no `.play.ts` file is exempt.
 */
describe("playwright test files", () => {
  const files = readdirSync(resolve(WEB, "e2e")).filter((f) => f.endsWith(".play.ts"));

  it("take `test` from harness-test, not from playwright", () => {
    expect(files).toContain("canvas-bench.play.ts");
    expect(files.length).toBeGreaterThan(1);
    for (const file of files) {
      const source = readFileSync(resolve(WEB, "e2e", file), "utf-8");
      expect(source, file).toContain('import { test } from "./harness-test";');
      expect(source, file).not.toMatch(/import \{[^}]*\btest\b[^}]*\} from "@playwright\/test"/);
    }
  });

  it("each e2e server has its own dependency cache", () => {
    // Read, not imported: esbuild refuses to load under jsdom.
    const cacheDir = (config: string) =>
      /^ {2}cacheDir: .*"\.\.\/(node_modules\/[^"]+)"/m.exec(readFileSync(resolve(WEB, "e2e", config), "utf-8"))?.[1];
    expect(cacheDir("layout.vite.config.ts")).toBe("node_modules/.vite-e2e/layout");
    expect(cacheDir("vite.config.ts")).toBe("node_modules/.vite-e2e/bench");
  });
});
