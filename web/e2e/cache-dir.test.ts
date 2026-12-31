import { execFileSync } from "node:child_process";

import { describe, expect, it } from "vitest";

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
