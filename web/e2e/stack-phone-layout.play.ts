import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3647: on a phone the Stack page's header buttons ran off the right edge and the
 * legend sat on the zoom controls; an external box's last line spilled below the box.
 * jsdom has no layout, so this is measured in a real browser.
 */
test.describe.configure({ timeout: 180_000 });

async function open(page: Page, width: number) {
  await page.setViewportSize({ width, height: 800 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=stack-phone`);
  await expect(page.getByTestId("stack-canvas")).toBeVisible(COMPILE);
}

test("at 390px every header button is inside the page and Export reaches all three", async ({ page }) => {
  await open(page, 390);
  const buttons = page.getByTestId("stack-view").locator("header button, [data-testid^='stack-'][data-testid$='-toggle'], [data-testid='stack-export-menu'], [data-testid='stack-health-overlay']");
  const n = await buttons.count();
  expect(n).toBeGreaterThan(2);
  for (let i = 0; i < n; i++) {
    const b = await buttons.nth(i).boundingBox();
    if (!b) continue;
    expect(b.x, `button ${i} left`).toBeGreaterThanOrEqual(0);
    expect(b.x + b.width, `button ${i} right`).toBeLessThanOrEqual(390);
  }
  await page.getByTestId("stack-export-menu").click();
  for (const id of ["stack-export-markdown", "stack-export-json", "stack-export-print"]) {
    const b = await page.getByTestId(id).boundingBox();
    expect(b, id).not.toBeNull();
    expect(b!.x).toBeGreaterThanOrEqual(0);
    expect(b!.x + b!.width).toBeLessThanOrEqual(390);
  }
});

test("at 390px the legend and the zoom controls do not overlap and are inside the page", async ({ page }) => {
  await open(page, 390);
  const legend = await page.getByTestId("stack-legend").boundingBox();
  const zoom = await page.getByRole("button", { name: "Zoom in" }).boundingBox();
  expect(legend).not.toBeNull();
  expect(zoom).not.toBeNull();
  for (const b of [legend!, zoom!]) {
    expect(b.x).toBeGreaterThanOrEqual(0);
    expect(b.x + b.width).toBeLessThanOrEqual(390);
  }
  const apart =
    legend!.x + legend!.width <= zoom!.x || zoom!.x + zoom!.width <= legend!.x ||
    legend!.y + legend!.height <= zoom!.y || zoom!.y + zoom!.height <= legend!.y;
  expect(apart, "legend and zoom controls overlap").toBe(true);
});

test("at 1216px an external box's text stays inside the box", async ({ page }) => {
  await open(page, 1216);
  const box = page.getByTestId("stack-node-email");
  const inside = await box.evaluate((el) => {
    const r = el.getBoundingClientRect();
    return Array.from(el.querySelectorAll("div, span")).every((c) => c.getBoundingClientRect().bottom <= r.bottom + 0.5);
  });
  expect(inside).toBe(true);
});
