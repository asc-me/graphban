import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import { queryUrls, warmUpPages } from "./warm-up";

/** vitest runs from `web/`. */
const WEB = process.cwd();

function pathOf(url: string): string {
  const parsed = new URL(url);
  return parsed.pathname + parsed.search;
}

/**
 * GRPH-3608. The bare harness URL never renders a diagram, so vite never compiles
 * `deps/mermaid.js`. These are the query URLs the `.play.ts` files open.
 */
const OPENED = [
  "/e2e/fix-dialog/?line=1",
  "/e2e/layout/?view=canvas-labels",
  "/e2e/layout/?view=harness-grid",
  "/e2e/layout/?view=markdown-table",
  "/e2e/layout/?view=mermaid-contrast",
  "/e2e/layout/?view=shell&page=roadmap",
  "/e2e/layout/?view=shell&page=tracker",
  "/e2e/rules-found-bug/?state=absent",
  "/e2e/rules-found-bug/?state=off",
  "/e2e/rules-found-bug/?state=on",
  "/e2e/rules-found-bug/?state=on&flow=p74",
  "/e2e/tracker-maintenance/?line=empty&layout=board",
  "/e2e/tracker-maintenance/?line=empty&layout=list",
  "/e2e/tracker-maintenance/?line=none&layout=board",
  "/e2e/tracker-maintenance/?line=none&layout=list",
  "/e2e/tracker-maintenance/?line=populated&layout=board",
  "/e2e/tracker-maintenance/?line=populated&layout=list",
  "/e2e/triage-bug-line/?state=line",
  "/e2e/triage-bug-line/?state=none",
];

describe("warm-up pages", () => {
  it("loads every query the play files open, including the mermaid view", () => {
    const pages = warmUpPages().map(pathOf);
    for (const path of OPENED) expect(pages, path).toContain(path);
    // The canvas bench is the other server's root, and each harness entry is still loaded.
    expect(pages).toContain("/");
    for (const name of readdirSync(resolve(WEB, "e2e"))) {
      if (name === "bench") continue;
      try {
        readFileSync(resolve(WEB, "e2e", name, "index.html"));
      } catch {
        continue;
      }
      expect(pages, name).toContain(`/e2e/${name}/`);
    }
  });

  it("covers every literal query written in a play file", () => {
    const pages = warmUpPages().map(pathOf);
    const literal = /\?([A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_-]+(?:&[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_-]+)*)/g;
    for (const file of readdirSync(resolve(WEB, "e2e")).filter((name) => name.endsWith(".play.ts"))) {
      const source = readFileSync(resolve(WEB, "e2e", file), "utf8");
      for (const match of source.matchAll(literal)) {
        expect(pages.some((page) => page.includes(`?${match[1]}`)), `${file} ?${match[1]}`).toBe(true);
      }
    }
  });

  it("refuses an interpolated query whose name has no union", () => {
    const source = [
      "const HARNESS = `${LAYOUT_ORIGIN}/e2e/rules-found-bug/`;",
      "await page.goto(`${HARNESS}?state=${state}`)",
    ].join("\n");
    expect(() => queryUrls(source, "fixture.play.ts")).toThrow(/no "a" \| "b" union/);
  });

  it("expands a union into one URL per value", () => {
    const source = [
      "const HARNESS = `${LAYOUT_ORIGIN}/e2e/rules-found-bug/`;",
      "function open(page: Page, state: \"on\" | \"off\" | \"absent\") {",
      "  await page.goto(`${HARNESS}?state=${state}`);",
      "}",
    ].join("\n");
    const paths = queryUrls(source, "fixture.play.ts").map(pathOf).sort();
    expect(paths).toEqual([
      "/e2e/rules-found-bug/?state=on",
      "/e2e/rules-found-bug/?state=off",
      "/e2e/rules-found-bug/?state=absent",
    ].sort());
  });
});
