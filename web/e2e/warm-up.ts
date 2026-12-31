import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { chromium } from "@playwright/test";

import { BENCH_ORIGIN, LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3608. Both vite servers start cold: "ready" means listening, not compiled. With every
 * worker opening its first page at once, vite transforms every module while the browsers
 * start, and on a loaded host the first batch froze past its limit. This runs as Playwright's
 * `globalSetup`, after the web servers are up and before the first test: it loads each page the
 * tests open once, one at a time, so vite has compiled it. A page that fails names itself.
 *
 * A harness's bare URL is not enough. The tests also open `/e2e/layout/?view=…` and the
 * harnesses' `?state=` / `?line=` variants. `import("mermaid")` in `src/lib/markdown.tsx` runs
 * only when a diagram renders, so `/e2e/layout/` never asks vite for `deps/mermaid.js` — the
 * chunk that hung. The query list is read from the `.play.ts` files, not typed beside them.
 *
 * Measured 2026-12-31 on this 18-core Mac with 72 busy processes (stress-ng is not
 * installed), 1-minute load above 60 the whole time, `CI=true` so layout uses 4
 * workers, vite's dep cache cleared. Base is origin/main's config (no globalSetup):
 * first batch 54.0s (47.4s, 49.1s, 53.6s, 54.0s), whole step 204.61s, load 130.91
 * to 126.91, 38 passed, 1 failed, the 5 canvas tests did not run. This head: first
 * batch 10.6s (4.1s, 5.2s, 8.8s, 10.6s), whole step 426.40s, load 105.55 to 103.30,
 * 42 passed, 2 failed. The longer step is the canvas bench, which base never
 * reached: under these spinners its webgl test missed the frame budget and took 4.0m.
 * Every layout test on this head passed, including mermaid-contrast in 9.6s.
 */
const E2E = new URL(".", import.meta.url);

/**
 * A query as a play file writes it: `?view=mermaid-contrast`, `?line=${line}&layout=${layout}`.
 * Every part has `=`, so optional chaining (`?.`) and ternaries do not match.
 */
const QUERY =
  /\?((?:[A-Za-z_][A-Za-z0-9_]*=(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z0-9_-]+))(?:&[A-Za-z_][A-Za-z0-9_]*=(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z0-9_-]+))*)/g;

/** `"a" | "b"` (and longer) on `name`. An interpolated query with no union is a missed page. */
function unionValues(source: string, name: string, file: string): string[] {
  const re = new RegExp(`\\b${name}\\s*:\\s*((?:"[^"]+"\\s*\\|\\s*)+"[^"]+")`, "g");
  const found = [...source.matchAll(re)].map((match) => [...match[1].matchAll(/"([^"]+)"/g)].map((part) => part[1]));
  if (found.length === 0) {
    throw new Error(`warm-up: ${file} interpolates \${${name}} and that name has no "a" | "b" union`);
  }
  const distinct = new Set(found.map((values) => values.join("|")));
  if (distinct.size > 1) {
    throw new Error(`warm-up: ${file} has more than one union for ${name}`);
  }
  return found[0];
}

function expandFragment(fragment: string, source: string, file: string): string[] {
  const parts = fragment.split("&").map((part) => {
    const eq = part.indexOf("=");
    const key = part.slice(0, eq);
    const raw = part.slice(eq + 1);
    const hole = /^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$/.exec(raw);
    if (!hole) return [`${key}=${raw}`];
    return unionValues(source, hole[1], file).map((value) => `${key}=${value}`);
  });
  return parts.reduce<string[]>(
    (acc, part) => acc.flatMap((prefix) => part.map((value) => (prefix ? `${prefix}&${value}` : value))),
    [""],
  );
}

/** Which harness a query is opened on: the `/e2e/<name>/` in front of it, else the file's HARNESS. */
function harnessAt(source: string, index: number, file: string): string {
  const inline = source.slice(0, index).match(/\/e2e\/([A-Za-z0-9_-]+)\/\s*$/);
  if (inline) return inline[1];
  const named = [...source.matchAll(/const HARNESS = `\$\{LAYOUT_ORIGIN\}\/e2e\/([A-Za-z0-9_-]+)\//g)];
  if (named.length === 1) return named[0][1];
  throw new Error(`warm-up: ${file} opens "?${source.slice(index + 1, index + 48)}" and the harness is not one path`);
}

function pageUrl(harness: string, query: string): string {
  const base = harness === "bench" ? `${BENCH_ORIGIN}/` : `${LAYOUT_ORIGIN}/e2e/${harness}/`;
  return `${base}?${query}`;
}

/** Every `?…` URL one play file opens, with each interpolated union expanded. */
export function queryUrls(source: string, file: string): string[] {
  const urls: string[] = [];
  for (const match of source.matchAll(QUERY)) {
    const harness = harnessAt(source, match.index ?? 0, file);
    for (const query of expandFragment(match[1], source, file)) urls.push(pageUrl(harness, query));
  }
  return urls;
}

/**
 * Playwright loads this file from disk (`file:`). Vitest serves it, so `import.meta.url` is not
 * a file URL there; the suite's cwd is `web/`, and `e2e/` is the same directory.
 */
function asDir(dir: URL | string): string {
  if (typeof dir === "string") return dir;
  if (dir.protocol === "file:") return fileURLToPath(dir);
  return resolve(process.cwd(), "e2e");
}

/** Every harness directory with an `index.html`, plus every query URL the tests open. */
export function warmUpPages(dir: URL | string = E2E): string[] {
  const root = asDir(dir);
  const pages = new Set<string>();
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    if (!existsSync(join(root, entry.name, "index.html"))) continue;
    // The canvas bench is the root of its own server; the rest are served from the layout root.
    pages.add(entry.name === "bench" ? `${BENCH_ORIGIN}/` : `${LAYOUT_ORIGIN}/e2e/${entry.name}/`);
  }
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    if (!entry.isFile() || !entry.name.endsWith(".play.ts")) continue;
    const source = readFileSync(join(root, entry.name), "utf8");
    for (const url of queryUrls(source, entry.name)) pages.add(url);
  }
  return [...pages].sort();
}

export default async function warmUp(): Promise<void> {
  const browser = await chromium.launch();
  try {
    for (const url of warmUpPages()) {
      const page = await browser.newPage();
      try {
        // networkidle waits out the dynamic import a view starts after first paint.
        // mermaid-contrast is the page that fetches deps/mermaid.js; the svg is that chunk having run.
        await page.goto(url, { waitUntil: "networkidle", timeout: 300_000 });
        if (url.includes("?view=mermaid-contrast")) {
          await page.locator('[data-testid="mermaid-diagram"] svg.mermaid-state').waitFor({ timeout: 300_000 });
        }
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
