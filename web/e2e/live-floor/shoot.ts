/**
 * GRPH-3512: screenshot the Live fixture (`e2e/live-floor/`) at each review width.
 *
 *     pnpm shoot:live ~/somewhere/outside/the/repo
 *
 * Writes `live-1568.png` and `live-800.png`. Screenshots are never committed (GRPH-P164
 * "Design reference"), so a folder whose real path is inside the repo — this checkout or any
 * of its worktrees — is refused before anything is written.
 *
 * Node runs this file as it is (type stripping), so it takes no build step.
 */
import { execFileSync } from "node:child_process";
import { lstatSync, mkdirSync, realpathSync } from "node:fs";
import { basename, dirname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import type { Page } from "@playwright/test";

export const WIDTHS = [1568, 800];

const WEB = fileURLToPath(new URL("../..", import.meta.url));

/** The real paths of every checkout of this repository. */
function repoRoots(): string[] {
  const out = execFileSync("git", ["worktree", "list", "--porcelain"], { cwd: WEB, encoding: "utf-8" });
  const listed = out.split("\n").filter((l) => l.startsWith("worktree ")).map((l) => l.slice(9));
  return [resolve(WEB, ".."), ...listed].flatMap((p) => {
    try {
      return [realpathSync.native(p)];
    } catch {
      return []; // A worktree whose folder is gone holds nothing to protect.
    }
  });
}

function exists(path: string): boolean {
  try {
    lstatSync(path);
    return true;
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === "ENOENT") return false;
    throw e;
  }
}

/** `folder` with every symlink followed, whether or not it exists yet. A symlink that
 *  points at nothing throws: where it would write cannot be known. */
function realFolder(folder: string): string {
  let head = folder;
  const tail: string[] = [];
  while (!exists(head)) {
    tail.unshift(basename(head));
    head = dirname(head);
  }
  return join(realpathSync.native(head), ...tail);
}

function inside(path: string, root: string): boolean {
  const rel = relative(root, path);
  return rel !== ".." && !rel.startsWith(`..${sep}`) && resolve(root, rel) === path;
}

/** The files to write for `folder`, or a throw. Creates and writes nothing. */
export function screenshotTargets(folder: string): { width: number; path: string }[] {
  // `pnpm run` moves to `web/`; a relative folder means the one the caller stood in.
  // `resolve` would drop `link/..` as text, so the path is joined by hand and left to the OS.
  const from = process.env.INIT_CWD ?? process.cwd();
  if (folder.split(sep).includes("..")) throw new Error(`Refused: ${folder} holds "..". Give the folder's own path.`);
  const real = realFolder(resolve(from, folder));
  const roots = repoRoots();
  if (roots.some((root) => inside(real, root))) {
    throw new Error(`Refused: ${folder} is inside the repo (${real}). Screenshots are never committed.`);
  }
  return WIDTHS.map((width) => {
    const path = join(real, `live-${width}.png`);
    // A link already there could carry the write into the repo.
    if (exists(path) && lstatSync(path).isSymbolicLink()) throw new Error(`Refused: ${path} is a symlink.`);
    return { width, path };
  });
}

/** Load the fixture at each width and write the screenshot. */
async function capture(page: Page, origin: string, targets: ReturnType<typeof screenshotTargets>) {
  await page.emulateMedia({ reducedMotion: "reduce" });
  mkdirSync(dirname(targets[0].path), { recursive: true });
  for (const { width, path } of targets) {
    await page.setViewportSize({ width, height: 900 });
    // The first load compiles the page, which can take most of a minute (GRPH-1812).
    await page.goto(`${origin}/e2e/live-floor/`, { timeout: 120_000 });
    await page.getByRole("region", { name: /^Room / }).nth(2).waitFor({ timeout: 120_000 });
    await page.getByTestId("live-alert").first().waitFor();
    await page.evaluate(() => document.fonts.ready.then(() => undefined));
    await page.screenshot({ path, fullPage: true, animations: "disabled" });
  }
}

/** Screenshot the fixture into `folder`. `running` is a test's page and layout server;
 *  without it this starts its own browser and server. */
export async function shoot(folder: string, running?: { page: Page; origin: string }): Promise<string[]> {
  const targets = screenshotTargets(folder);
  const paths = targets.map((t) => t.path);
  if (running) {
    await capture(running.page, running.origin, targets);
    return paths;
  }
  const { chromium } = await import("@playwright/test");
  const { createServer } = await import("vite");
  const server = await createServer({
    configFile: join(WEB, "e2e/layout.vite.config.ts"),
    // Its own cache: two servers on one delete each other's dependencies (GRPH-3033).
    cacheDir: join(WEB, "node_modules/.vite-e2e/shoot"),
    server: { strictPort: false },
  });
  try {
    await server.listen(0);
    const browser = await chromium.launch();
    try {
      const origin = server.resolvedUrls!.local[0].replace(/\/$/, "");
      await capture(await browser.newPage(), origin, targets);
    } finally {
      await browser.close();
    }
  } finally {
    await server.close();
  }
  return paths;
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  const folder = process.argv[2];
  if (!folder) {
    console.error("Usage: pnpm shoot:live <folder outside the repo>");
    process.exit(2);
  }
  shoot(folder).then(
    (paths) => console.log(paths.join("\n")),
    (e: unknown) => {
      console.error(e instanceof Error ? e.message : e);
      process.exit(1);
    },
  );
}
