import { fileURLToPath, URL } from "node:url";

import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

import { depsCacheDir, LAYOUT_PORT, pruneDepsCaches } from "./ports";

pruneDepsCaches(fileURLToPath(new URL("../node_modules/.vite-e2e", import.meta.url)));

/**
 * Layout harness only: real components and CSS, no app shell, no API. The page is
 * `/e2e/layout/`. Root stays `web/` because Tailwind v4 scans for class names from the
 * Vite root — rooted at `e2e/layout` it never sees `src/` and the panel renders unstyled.
 */
export default defineConfig({
  plugins: [react(), tailwindcss()],
  root: fileURLToPath(new URL("..", import.meta.url)),
  // Its own dependency cache (GRPH-3033). The default is the `node_modules/.vite` beside
  // package.json, which `pnpm dev` and both e2e servers would share: each start deletes the
  // other's `deps`, and a server whose `deps` is gone answers 504 until it restarts. Concurrent
  // runs of this server are kept apart by port; see `depsCacheDir`.
  cacheDir: fileURLToPath(new URL(`../${depsCacheDir("layout", LAYOUT_PORT)}`, import.meta.url)),
  resolve: {
    alias: { "@": fileURLToPath(new URL("../src", import.meta.url)) },
  },
  server: { host: "127.0.0.1", port: LAYOUT_PORT, strictPort: true },
});
