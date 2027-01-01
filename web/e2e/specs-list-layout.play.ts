import { expect } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3646: the Specs PRD list's columns line up, a changed PRD keeps a readable title, and
 * on a phone every row fits and Open is on screen. Measured in a real browser: jsdom has no layout.
 */
// The first navigation pays for the Vite compile (GRPH-1812). The cap has to outlast COMPILE.
test.describe.configure({ timeout: 180_000 });

const ROWS = ["GRPH-P9", "GRPH-P110", "GRPH-P101"];

async function open(page: import("@playwright/test").Page, width: number) {
  await page.setViewportSize({ width, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=specs-list`);
  await expect(page.getByTestId("spec-row-prd-GRPH-P110")).toBeVisible(COMPILE);
}

test("at 1216px the columns line up with the header and the title keeps its width", async ({ page }) => {
  await open(page, 1216);
  const lefts = (testId: string) =>
    page.getByTestId(testId).evaluate((row) =>
      [...row.querySelectorAll('[role="gridcell"], [role="columnheader"]')].map((c) => c.getBoundingClientRect().left),
    );
  const header = await lefts("prd-header");
  expect(header).toHaveLength(7);
  for (const id of ROWS) {
    const cells = await lefts(`spec-row-prd-${id}`);
    expect(cells).toHaveLength(7);
    // Version, hash, status and sync (columns 3 to 6) start where their header does.
    for (const col of [2, 3, 4, 5]) {
      expect(Math.abs(cells[col] - header[col]), `${id} column ${col}`).toBeLessThanOrEqual(2);
    }
  }
  const title = await page
    .getByTestId("spec-row-prd-GRPH-P110")
    .locator('[role="gridcell"]')
    .nth(1)
    .evaluate((el) => el.getBoundingClientRect().width);
  expect(title).toBeGreaterThanOrEqual(150);

  const sort = page.getByTestId("prd-sort");
  const box = await sort.boundingBox();
  expect(box!.height, "sort control on one line").toBeLessThan(28);
  await sort.click();
  await expect(sort).toContainText("Sorted by ID");
});

test("at 390px no row is wider than the page and Open is on screen", async ({ page }) => {
  await open(page, 390);
  for (const id of ROWS) {
    const row = await page.getByTestId(`spec-row-prd-${id}`).evaluate((el) => el.getBoundingClientRect());
    expect(row.right, `${id} row`).toBeLessThanOrEqual(390);
    const link = await page.getByTestId(`spec-row-open-${id}`).evaluate((el) => el.getBoundingClientRect());
    expect(link.left, `${id} Open`).toBeGreaterThanOrEqual(0);
    expect(link.right, `${id} Open`).toBeLessThanOrEqual(390);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
});
