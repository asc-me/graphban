import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import { portFrom, viteCommand } from "./ports";

/** vitest runs from `web/`, which is also playwright's cwd for the server commands. */
const WEB = process.cwd();

/**
 * GRPH-2179: the playwright web servers must start in the `/bin/sh` playwright spawns,
 * which has no pnpm on PATH on the self-hosted runners, and on a port of the run's own
 * because runs share a host.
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

  it("take two free ports of their own when none are set, and keep them", async () => {
    delete process.env.BENCH_PORT;
    delete process.env.LAYOUT_PORT;
    vi.resetModules();
    const first = await import("./ports");
    expect(first.BENCH_PORT).not.toBe(first.LAYOUT_PORT);
    for (const port of [first.BENCH_PORT, first.LAYOUT_PORT]) expect([5198, 5199]).not.toContain(port);
    // A playwright worker loads the module again with the runner's environment.
    vi.resetModules();
    const worker = await import("./ports");
    expect([worker.BENCH_PORT, worker.LAYOUT_PORT]).toEqual([first.BENCH_PORT, first.LAYOUT_PORT]);
  });

  it("caps layout at 4 workers in CI and leaves a local run on the default", async () => {
    const layoutOf = (config: { projects?: { name?: string; workers?: number }[] }) =>
      config.projects?.find((p) => p.name === "layout");
    const benchOf = (config: { projects?: { name?: string; workers?: number }[] }) =>
      config.projects?.find((p) => p.name === "canvas-bench");

    vi.stubEnv("CI", "true");
    vi.resetModules();
    const ci = (await import("../playwright.config")).default;
    // GRPH-3590: an unset `workers` follows CPU count (12 on the 32-core hosts)
    // and the runner stalls at its 3.5 GiB memory limit.
    expect(layoutOf(ci)?.workers).toBe(4);
    expect(benchOf(ci)?.workers).toBe(1);
    expect(ci.globalSetup).toBe("./e2e/warm-up.ts");

    vi.stubEnv("CI", "");
    vi.resetModules();
    const local = (await import("../playwright.config")).default;
    // GRPH-3608: a local run keeps Playwright's own worker count.
    expect(layoutOf(local)?.workers).toBeUndefined();
    expect(benchOf(local)?.workers).toBe(1);
    vi.unstubAllEnvs();
  }, 30_000);

  it("never adopt a server the run did not start, locally or in CI", async () => {
    for (const ci of ["", "true"]) {
      vi.stubEnv("CI", ci);
      vi.resetModules();
      const { default: config } = await import("../playwright.config");
      const servers = Array.isArray(config.webServer) ? config.webServer : [config.webServer!];
      expect(servers.map((s) => s.reuseExistingServer)).toEqual([false, false]);
    }
    vi.unstubAllEnvs();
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
  it("reads a port and rejects junk", () => {
    expect(portFrom("40001", "BENCH_PORT")).toBe(40001);
    expect(() => portFrom("abc", "BENCH_PORT")).toThrow(/not a TCP port/);
    expect(() => portFrom("70000", "BENCH_PORT")).toThrow(/not a TCP port/);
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
});
