import { defineConfig } from "@playwright/test";

import { BENCH_ORIGIN, BENCH_PORT, LAYOUT_ORIGIN, LAYOUT_PORT, viteCommand } from "./e2e/ports";

/**
 * Canvas perf bench and real-browser layout checks. Kept out of `pnpm test` (vitest) by the `.play.ts`
 * suffix. Playwright 1.x `webServer.url` waits until the page accepts
 * connections (https://playwright.dev/docs/test-webserver).
 *
 * The canvas bench times frames, so it runs as its own project on one worker
 * (`TestProject.workers`, Playwright 1.52+) and only after the layout project,
 * never beside it on a shared CI runner. The `list` reporter prints each test's
 * stdout, which is where the bench logs its measured numbers.
 *
 * Ports and commands come from `e2e/ports.ts`: CI sets BENCH_PORT / LAYOUT_PORT per job
 * because the runners share a host, and vite runs through `node` because the shell
 * playwright spawns has no pnpm on PATH (GRPH-2179).
 */
export default defineConfig({
  testMatch: "e2e/**/*.play.ts",
  timeout: 120_000,
  reporter: "list",
  projects: [
    { name: "layout", testIgnore: "e2e/canvas-bench.play.ts" },
    {
      name: "canvas-bench",
      testMatch: "e2e/canvas-bench.play.ts",
      workers: 1,
      dependencies: ["layout"],
    },
  ],
  use: {
    baseURL: BENCH_ORIGIN,
    viewport: { width: 1200, height: 800 },
  },
  webServer: [
    {
      command: viteCommand("e2e/vite.config.ts", BENCH_PORT),
      url: BENCH_ORIGIN,
      stdout: "pipe",
      reuseExistingServer: !process.env.CI,
      timeout: 120_000,
    },
    {
      command: viteCommand("e2e/layout.vite.config.ts", LAYOUT_PORT),
      url: LAYOUT_ORIGIN,
      stdout: "pipe",
      reuseExistingServer: !process.env.CI,
      timeout: 120_000,
    },
  ],
});
