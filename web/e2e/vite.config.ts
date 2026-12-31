import { fileURLToPath, URL } from "node:url";

import { defineConfig } from "vite";

import { BENCH_PORT, depsCacheDir } from "./ports";

/** Bench page only. Root is `e2e/bench` so it does not boot the app shell. */
export default defineConfig({
  root: fileURLToPath(new URL("./bench", import.meta.url)),
  // Not shared with the layout server; see layout.vite.config.ts.
  cacheDir: fileURLToPath(new URL(`../${depsCacheDir("bench", BENCH_PORT)}`, import.meta.url)),
  resolve: {
    alias: { "@": fileURLToPath(new URL("../src", import.meta.url)) },
  },
  server: { host: "127.0.0.1", port: BENCH_PORT, strictPort: true },
});
