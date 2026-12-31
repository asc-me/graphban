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
 * A stalled run must end inside Playwright, before CI's 480s guard kills it (GRPH-3590):
 * `globalTimeout` reports the tests still running, and `begin-reporter.ts` names each test
 * as it starts. A full run takes about a minute.
 *
 * Ports and commands come from `e2e/ports.ts`: each run takes its own ports unless
 * BENCH_PORT / LAYOUT_PORT pin them, and vite runs through `node` because the shell
 * playwright spawns has no pnpm on PATH (GRPH-2179).
 *
 * `reuseExistingServer` is off everywhere (GRPH-3541): a server this run did not start may be
 * serving another worktree's source, and goes away when its owner's run ends.
 */
export default defineConfig({
  testMatch: "e2e/**/*.play.ts",
  timeout: 120_000,
  globalTimeout: 420_000,
  reporter: [["list"], ["./e2e/begin-reporter.ts"]],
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
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      command: viteCommand("e2e/layout.vite.config.ts", LAYOUT_PORT),
      url: LAYOUT_ORIGIN,
      stdout: "pipe",
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
