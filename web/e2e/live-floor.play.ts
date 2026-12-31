import { mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect } from "@playwright/test";

import { test } from "./harness-test";
import { screenshotTargets, shoot } from "./live-floor/shoot";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3512: the Live fixture in a real browser, and the script that screenshots it. The
 * pictures go to a temp folder; none is committed.
 */
const E2E = fileURLToPath(new URL(".", import.meta.url));

test.describe.configure({ timeout: 300_000 });

let tmp: string;
test.beforeEach(() => {
  tmp = mkdtempSync(join(tmpdir(), "live-floor-"));
});
test.afterEach(() => {
  rmSync(tmp, { recursive: true, force: true });
});

test("room cards sit at least two per row at 1568 with the side panel open, and one per row at 800", async ({ page }) => {
  for (const width of [1568, 800]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    const rooms = page.getByTestId("live-room");
    await rooms.nth(2).waitFor({ timeout: 120_000 });
    if (width === 1568) {
      await expect(page.getByRole("complementary", { name: "Side panel" })).toBeVisible();
    }
    const boxes = await rooms.evaluateAll((els) =>
      els.map((el) => {
        const r = el.getBoundingClientRect();
        return { y: r.y, width: r.width };
      }),
    );
    expect(boxes).toHaveLength(3);
    for (const b of boxes) expect(b.width).toBeGreaterThanOrEqual(380);
    const firstRow = boxes.filter((b) => Math.abs(b.y - boxes[0]!.y) < 1);
    if (width === 1568) {
      expect(firstRow.length).toBeGreaterThanOrEqual(2);
    } else {
      expect(firstRow).toHaveLength(1);
      expect(new Set(boxes.map((b) => Math.round(b.y))).size).toBe(3);
    }
  }
});

test("writes one screenshot of the fixture at 1568px and one at 800px", async ({ page }) => {
  const out = join(tmp, "shots");
  const paths = await shoot(out, { page, origin: LAYOUT_ORIGIN });
  expect(readdirSync(out).sort()).toEqual(["live-1568.png", "live-800.png"]);
  // A PNG's width is the four bytes at offset 16.
  expect(paths.map((p) => readFileSync(p).readUInt32BE(16))).toEqual([1568, 800]);
});

test("refuses a folder inside the repo, directly or through a symlink, and writes nothing", async ({ page }) => {
  const running = { page, origin: LAYOUT_ORIGIN };
  const before = readdirSync(E2E).sort();
  symlinkSync(E2E, join(tmp, "link"));
  symlinkSync(join(E2E, "not-there"), join(tmp, "dangling"));
  for (const folder of [E2E, join(E2E, "shots"), join(tmp, "link"), join(tmp, "link", "shots")]) {
    await expect(shoot(folder, running)).rejects.toThrow("inside the repo");
  }
  await expect(shoot(join(tmp, "dangling"), running)).rejects.toThrow();
  // A screenshot name that is already a link into the repo is not written through.
  symlinkSync(join(E2E, "through.png"), join(tmp, "live-800.png"));
  expect(() => screenshotTargets(tmp)).toThrow("is a symlink");
  expect(readdirSync(E2E).sort()).toEqual(before);
});
