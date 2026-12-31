import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, rmSync, utimesSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

import { pruneDepsCaches } from "./ports";

/**
 * The layout and bench `cacheDir` as vite resolves them. Loaded in a child `node` because the
 * configs pull in esbuild, which refuses to load under jsdom.
 */
function cacheDirs(layoutPort: string, benchPort: string): string[] {
  const script = `
    import { loadConfigFromFile } from "vite";
    const dirs = [];
    for (const file of ["e2e/layout.vite.config.ts", "e2e/vite.config.ts"]) {
      const loaded = await loadConfigFromFile({ command: "serve", mode: "development" }, file);
      dirs.push(loaded.config.cacheDir);
    }
    process.stdout.write(JSON.stringify(dirs));
  `;
  const env = { ...process.env, LAYOUT_PORT: layoutPort, BENCH_PORT: benchPort };
  return JSON.parse(execFileSync(process.execPath, ["--input-type=module", "-e", script], { env, encoding: "utf8" }));
}

/**
 * GRPH-3033: the e2e servers and `pnpm dev` must not share a dependency cache.
 * GRPH-3543: nor may two concurrent runs of one server on the same `node_modules`.
 */
describe("e2e dependency caches", () => {
  it("differ by server and by port", () => {
    const first = cacheDirs("61104", "61105");
    const second = cacheDirs("61108", "61109");
    expect(first[0]).toMatch(/\/node_modules\/\.vite-e2e\/layout-61104$/);
    expect(first[1]).toMatch(/\/node_modules\/\.vite-e2e\/bench-61105$/);
    expect(new Set([...first, ...second]).size).toBe(4);
  }, 30_000);
});

describe("pruneDepsCaches", () => {
  it("removes only day-old per-port caches", () => {
    const root = mkdtempSync(join(tmpdir(), "deps-"));
    const old = new Date(Date.now() - 25 * 60 * 60 * 1000);
    for (const name of ["layout-1", "bench-2", "layout-3", "shoot"]) {
      mkdirSync(join(root, name, "deps"), { recursive: true });
      if (name !== "layout-3") utimesSync(join(root, name), old, old);
    }
    pruneDepsCaches(root);
    const left = ["layout-1", "bench-2", "layout-3", "shoot"].filter((n) => existsSync(join(root, n)));
    expect(left).toEqual(["layout-3", "shoot"]);
    pruneDepsCaches(join(root, "absent"));
    rmSync(root, { recursive: true, force: true });
  });
});
