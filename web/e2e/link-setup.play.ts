import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3677: the link setup page (harness: `e2e/link-setup/`) is no wider than the screen at 1280
 * and 390 px, with a project picked so the whole action table is on the page. At 390 px each
 * action stacks its name above its two switches, which keep their direction labels.
 */
test.describe.configure({ timeout: 180_000 });

async function open(page: Page, width: number) {
  await page.setViewportSize({ width, height: 1000 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/link-setup/`);
  await expect(page.getByRole("heading", { name: "Link Core Platform to another project" })).toBeVisible(COMPILE);
  await page.getByRole("radio", { name: "A project with a rather long name indeed" }).check();
  await expect(page.getByRole("switch", { name: /Read PRDs/ }).first()).toBeVisible();
}

const sideways = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);

for (const width of [1280, 390]) {
  test(`at ${width}px the page is no wider than the screen`, async ({ page }) => {
    await open(page, width);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    const table = await page.getByTestId("link-actions").boundingBox();
    expect(table!.x + table!.width).toBeLessThanOrEqual(width);
    expect(await page.getByRole("switch").count()).toBe(17);
  });
}

test("at 390px a row stacks the name above its two labelled switches", async ({ page }) => {
  await open(page, 390);
  const row = page.getByTestId("link-action-read_prds");
  const name = await row.getByText("Read PRDs", { exact: true }).boundingBox();
  const a = await row.getByTestId("switch-read_prds-forward").boundingBox();
  const b = await row.getByTestId("switch-read_prds-back").boundingBox();
  expect(a!.y).toBeGreaterThan(name!.y + name!.height - 1);
  expect(b!.y).toBeGreaterThan(a!.y);
  await expect(row.getByText("CP in LONG")).toBeVisible();
  await expect(row.getByText("LONG in CP")).toBeVisible();
});
