import { readdirSync, existsSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { chromium } from "@playwright/test";

import { BENCH_ORIGIN, LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3608. Both vite servers start cold: "ready" means listening, not compiled. With every
 * worker opening its first page at once, vite transforms every module while the browsers
 * start, and on a loaded host the first batch froze past its limit. This runs as Playwright's
 * `globalSetup`, after the web servers are up and before the first test: it loads each page the
 * tests open once, one at a time, so vite has compiled it. A page that fails names itself.
 */
const E2E = new URL(".", import.meta.url);

/** Every harness directory with an `index.html`, as the page that its tests open. */
export function warmUpPages(dir: URL = E2E): string[] {
  const pages: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    if (!existsSync(fileURLToPath(new URL(`${entry.name}/index.html`, dir)))) continue;
    // The canvas bench is the root of its own server; the rest are served from the layout root.
    pages.push(entry.name === "bench" ? `${BENCH_ORIGIN}/` : `${LAYOUT_ORIGIN}/e2e/${entry.name}/`);
  }
  return pages.sort();
}

export default async function warmUp(): Promise<void> {
  const browser = await chromium.launch();
  try {
    for (const url of warmUpPages()) {
      const page = await browser.newPage();
      try {
        await page.goto(url, { waitUntil: "networkidle", timeout: 300_000 });
      } catch (error) {
        throw new Error(`warm-up: ${url} did not load: ${(error as Error).message}`);
      } finally {
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
}
