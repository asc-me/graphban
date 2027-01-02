import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3678: the link page (harness: `e2e/link-page/`). A turn the agents add shows up on the next
 * poll without a refresh; at 390 px the page is no wider than the screen; with reduced motion on,
 * nothing on it moves.
 */
test.describe.configure({ timeout: 180_000 });

async function open(page: Page, width: number) {
  await page.setViewportSize({ width, height: 1000 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/link-page/`);
  await expect(page.getByTestId("link-clauses")).toBeVisible(COMPILE);
}

const sideways = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);

test("a new turn appears without a refresh", async ({ page }) => {
  await open(page, 1280);
  await page.getByText("Pay within thirty days of every invoice", { exact: true }).first().click();
  await expect(page.getByText("Thirty days, with a week of grace")).toHaveCount(0);
  await page.evaluate(() => (window as unknown as { __addTurn: () => void }).__addTurn());
  await expect(page.getByText("Thirty days, with a week of grace")).toBeVisible({ timeout: 15_000 });
});

test("at 390px the page is no wider than the screen", async ({ page }) => {
  await open(page, 390);
  await page.getByText("Pay within thirty days of every invoice", { exact: true }).first().click();
  expect(await sideways(page)).toBeLessThanOrEqual(0);
});

test("with reduced motion on nothing moves", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, 1280);
  await page.evaluate(() => (window as unknown as { __addTurn: () => void }).__addTurn());
  await expect(page.getByTestId("link-agent-dots")).toBeVisible();
  const running = await page.evaluate(() => document.getAnimations().filter((a) => a.playState === "running").length);
  expect(running).toBe(0);
});

test("without reduced motion the turn-holder's dots move", async ({ page }) => {
  await open(page, 1280);
  const running = await page.evaluate(() => document.getAnimations().filter((a) => a.playState === "running").length);
  expect(running).toBeGreaterThan(0);
});
