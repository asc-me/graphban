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
 * The layout project is capped at 4 workers (GRPH-3590). Playwright's default
 * follows CPU count and the number of test files — 12 Chromes on the 32-core
 * ms-s1-ubt runners — and that pushed the runner cgroup past its 3.5 GiB
 * memory limit (`MemoryHigh=3584M`), so the job stalled reclaiming its own
 * cache. Four workers kept the same wall time with about a third less memory.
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
  // Loads each page once, one at a time, before the first test (GRPH-3608).
  globalSetup: "./e2e/warm-up.ts",
  reporter: [["list"], ["./e2e/begin-reporter.ts"]],
  projects: [
    // In CI: at most 4, not the CPU count or the number of .play.ts files. The runner's
    // 3.5 GiB memory limit (GRPH-3590) and a cold vite (GRPH-3608) are why. Local runs keep the default.
    {
      name: "layout",
      testIgnore: "e2e/canvas-bench.play.ts",
      ...(process.env.CI ? { workers: 4 } : {}),
    },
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
