import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3651: at 390px the PRD page was 882px wide, so neither Save nor any tab could be
 * seen. Measured in a real browser against the real page and CSS (jsdom has no layout).
 */
const HARNESS = `${LAYOUT_ORIGIN}/e2e/prd-phone/`;

test.describe.configure({ timeout: 180_000 });

async function open(page: Page, width: number) {
  await page.setViewportSize({ width, height: 844 });
  await page.goto(HARNESS);
  await expect(page.getByTestId("prd-editor-tabs")).toBeVisible(COMPILE);
  // The rebaseline bar and the facts band are part of what has to fit.
  await expect(page.getByTestId("request-rebaseline")).toBeVisible();
  await expect(page.getByTestId("approved-line")).toBeVisible();
}

const overflow = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);

test("a phone fits the page, Save and every tab", async ({ page }) => {
  await open(page, 390);
  expect(await overflow(page)).toBeLessThanOrEqual(0);

  const save = page.getByTestId("prd-save");
  const box = (await save.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(390);
  await expect(save).toBeInViewport({ ratio: 1 });

  // The title has its own line, below Save, and is wide enough to read.
  const title = (await page.getByLabel("PRD title").boundingBox())!;
  expect(title.y).toBeGreaterThanOrEqual(box.y + box.height);
  expect(title.width).toBeGreaterThan(250);

  // The tab row scrolls inside itself: each tab can be brought wholly on screen.
  const row = page.getByTestId("prd-editor-tabs");
  const rowBox = (await row.boundingBox())!;
  expect(rowBox.x + rowBox.width).toBeLessThanOrEqual(390);
  const tabs = row.getByRole("button");
  await expect(tabs).toHaveCount(7);
  for (let i = 0; i < 7; i++) {
    await tabs.nth(i).scrollIntoViewIfNeeded();
    await expect(tabs.nth(i)).toBeInViewport({ ratio: 1 });
  }
  await tabs.last().click();
  expect(await overflow(page)).toBeLessThanOrEqual(0);
});

test("a phone shows one pane at a time, preview first, and keeps typed text", async ({ page }) => {
  await open(page, 390);
  const source = page.getByTestId("prd-source-pane");
  const view = page.getByTestId("prd-view-pane");
  const pane = page.getByTestId("prd-pane-switch");
  await expect(view).toBeVisible();
  await expect(source).toBeHidden();
  // The bars above take most of a phone, so the page scrolls to a pane tall enough to read.
  await view.scrollIntoViewIfNeeded();
  expect((await view.boundingBox())!.height).toBeGreaterThan(400);

  await pane.getByRole("button", { name: "Source" }).click();
  await expect(source).toBeVisible();
  await expect(view).toBeHidden();
  expect((await source.boundingBox())!.width).toBeGreaterThan(300);
  await page.getByTestId("prd-source").fill("## Problem\n\nTyped on a phone.");

  await pane.getByRole("button", { name: "Preview" }).click();
  await expect(source).toBeHidden();
  await expect(view).toContainText("Typed on a phone.");
  await pane.getByRole("button", { name: "Source" }).click();
  await expect(page.getByTestId("prd-source")).toHaveValue("## Problem\n\nTyped on a phone.");
  expect(await overflow(page)).toBeLessThanOrEqual(0);
});

test("a wide screen keeps the two panes side by side", async ({ page }) => {
  await open(page, 1216);
  await expect(page.getByTestId("prd-pane-switch")).toBeHidden();
  const source = (await page.getByTestId("prd-source-pane").boundingBox())!;
  const view = (await page.getByTestId("prd-view-pane").boundingBox())!;
  expect(view.x).toBeGreaterThanOrEqual(source.x + source.width - 1);
  expect(Math.abs(view.y - source.y)).toBeLessThanOrEqual(1);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
});
