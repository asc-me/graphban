import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3685: in Edit with Preview open, the source and the preview follow each other by
 * heading. Measured in a real browser (jsdom has no layout or scrolling).
 */
const HARNESS = `${LAYOUT_ORIGIN}/e2e/prd-phone/`;

test.describe.configure({ timeout: 180_000 });

async function open(page: Page) {
  await page.setViewportSize({ width: 1400, height: 800 });
  await page.goto(HARNESS);
  await expect(page.getByTestId("prd-editor-tabs")).toBeVisible(COMPILE);
  await expect(page.getByTestId("prd-scroll-together")).toHaveAttribute("aria-checked", "true");
  await expect(page.locator("#section-9")).toBeAttached();
  // The positions are measured a frame after the text lands.
  await page.waitForTimeout(400);
}

/** Where the heading "## Section 9" starts in the source: every line is its own row. */
const sourceTopOf = (page: Page, heading: string) =>
  page.getByTestId("prd-source").evaluate((ta: HTMLTextAreaElement, h) => {
    const line = ta.value.split("\n").indexOf(h);
    const cs = getComputedStyle(ta);
    return line * parseFloat(cs.lineHeight);
  }, heading);

const offsetInPreview = (page: Page, id: string) =>
  page.getByTestId("prd-view-pane").evaluate((pane, i) => {
    const h = document.getElementById(i)!;
    return h.getBoundingClientRect().top - pane.getBoundingClientRect().top;
  }, id);

test("scrolling the source to a section brings it into view in the preview", async ({ page }) => {
  await open(page);
  const top = await sourceTopOf(page, "## Section 9");
  await page.getByTestId("prd-source").evaluate((ta, y) => { ta.scrollTop = y; }, top);
  await expect.poll(() => offsetInPreview(page, "section-9"), { timeout: 5000 }).toBeLessThan(60);
  expect(await offsetInPreview(page, "section-9")).toBeGreaterThan(-60);
});

test("scrolling the preview to a section brings it into view in the source", async ({ page }) => {
  await open(page);
  const top = await sourceTopOf(page, "## Section 9");
  await page.getByTestId("prd-view-pane").evaluate((pane) => {
    const h = document.getElementById("section-9")!;
    pane.scrollTop += h.getBoundingClientRect().top - pane.getBoundingClientRect().top;
  });
  await expect
    .poll(() => page.getByTestId("prd-source").evaluate((ta) => ta.scrollTop), { timeout: 5000 })
    .toBeGreaterThan(top - 80);
  const now = await page.getByTestId("prd-source").evaluate((ta) => ta.scrollTop);
  expect(now).toBeLessThan(top + 80);
});

test("turning the switch off stops both", async ({ page }) => {
  await open(page);
  await page.getByTestId("prd-scroll-together").click();
  await expect(page.getByTestId("prd-scroll-together")).toHaveAttribute("aria-checked", "false");
  const top = await sourceTopOf(page, "## Section 9");
  await page.getByTestId("prd-source").evaluate((ta, y) => { ta.scrollTop = y; }, top);
  await page.waitForTimeout(500);
  expect(await page.getByTestId("prd-view-pane").evaluate((p) => p.scrollTop)).toBe(0);
  await page.getByTestId("prd-view-pane").evaluate((p) => { p.scrollTop = 900; });
  await page.waitForTimeout(500);
  expect(Math.abs((await page.getByTestId("prd-source").evaluate((t) => t.scrollTop)) - top)).toBeLessThan(2);
});

test("the switch is remembered in this browser", async ({ page }) => {
  await open(page);
  await page.getByTestId("prd-scroll-together").click();
  await page.reload();
  await expect(page.getByTestId("prd-scroll-together")).toHaveAttribute("aria-checked", "false", COMPILE);
});
