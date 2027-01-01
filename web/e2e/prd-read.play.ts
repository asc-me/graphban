import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3682 and GRPH-3683: the Read page's outline, text column and facts column, measured in a real browser
 * (jsdom has no layout).
 */
const HARNESS = `${LAYOUT_ORIGIN}/e2e/prd-read/`;

test.describe.configure({ timeout: 180_000 });

async function open(page: Page, width: number, height = 900) {
  await page.setViewportSize({ width, height });
  await page.goto(HARNESS);
  await expect(page.getByTestId("prd-read")).toBeVisible(COMPILE);
}

const overflow = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);

test("the outline lists every ## heading, and choosing one scrolls there and changes the address", async ({ page }) => {
  await open(page, 1440);
  const links = page.getByTestId("prd-outline").getByTestId("prd-outline-link");
  await expect(links).toHaveCount(13);
  await expect(links.first()).toHaveText("Problem");
  await links.nth(10).click();
  await expect(page.getByTestId("where")).toHaveText("#section-10");
  await expect(page.locator("#section-10")).toBeInViewport();
  await expect(links.nth(10)).toHaveAttribute("aria-current", "location");
});

test("an HTML comment is hidden, and one in inline code is shown", async ({ page }) => {
  await open(page, 1440);
  const text = page.getByTestId("prd-read-text");
  await expect(text).not.toContainText("hidden note");
  await expect(text).toContainText("<!-- shown in code -->");
});

for (const width of [1440, 1000, 390]) {
  test(`at ${width}px the page is no wider than the screen and the title is not cut`, async ({ page }) => {
    await open(page, width);
    expect(await overflow(page)).toBeLessThanOrEqual(0);
    const cut = await page.getByTestId("prd-title").evaluate((el) => el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight);
    expect(cut).toBe(false);
    const box = (await page.getByTestId("prd-title").boundingBox())!;
    expect(box.x + box.width).toBeLessThanOrEqual(width);
  });
}

test("at 1440px the first heading starts within 160px of the top of the page", async ({ page }) => {
  await open(page, 1440);
  const box = (await page.locator("#problem").boundingBox())!;
  expect(box.y).toBeLessThanOrEqual(160);
});

for (const width of [1440, 1000, 390]) {
  test(`at ${width}px the facts column is ${width >= 768 ? "beside" : "under"} the text and nothing is above it`, async ({ page }) => {
    await open(page, width);
    // Read is the only view a closed PRD or a person who cannot write has, so the column stays on it.
    const facts = page.getByTestId("prd-read").getByTestId("prd-read-facts");
    await expect(facts).toHaveCount(1);
    // The facts are in the column, once, and still say this draft has no baseline.
    await expect(page.getByTestId("spec-facts")).toHaveCount(1);
    await expect(facts.getByTestId("spec-facts").getByTestId("no-baseline")).toHaveText("no baseline");
    await expect(page.getByTestId("request-rebaseline-dialog")).toHaveCount(0);
    const text = (await page.getByTestId("prd-read-text").boundingBox())!;
    const f = (await facts.boundingBox())!;
    if (width >= 768) {
      expect(f.x).toBeGreaterThanOrEqual(text.x + text.width - 0.5);
      expect(f.y).toBeLessThanOrEqual(text.y + 160);
    } else {
      expect(f.y).toBeGreaterThanOrEqual(text.y + text.height - 0.5);
    }
    expect(await overflow(page)).toBeLessThanOrEqual(0);
  });
}

test("at 390px the outline is a menu that closes after a choice", async ({ page }) => {
  await open(page, 390);
  await expect(page.getByTestId("prd-outline")).toBeHidden();
  await page.getByTestId("prd-outline-toggle").click();
  await page.getByTestId("prd-outline-menu-list").getByTestId("prd-outline-link").nth(3).click();
  await expect(page.getByTestId("prd-outline-menu-list")).toBeHidden();
  await expect(page.getByTestId("where")).toHaveText("#section-3");
});

test("selecting a chip opens the items and leaves the scroll alone, and Escape returns focus to the chip", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`${HARNESS}?approved=1`);
  const chip = page.getByTestId("prd-section-chip").first();
  await expect(chip).toHaveText("1 of 2 done", COMPILE);
  await expect(page.getByTestId("prd-section-chip").nth(1)).toHaveText("no items yet");
  const scroller = page.getByTestId("prd-read");
  await chip.scrollIntoViewIfNeeded();
  const before = await scroller.evaluate((el) => el.scrollTop);
  await chip.click();
  await expect(page.getByTestId("prd-section-item")).toHaveCount(2);
  expect(await scroller.evaluate((el) => el.scrollTop)).toBe(before);
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("prd-section-panel")).toHaveCount(0);
  await expect(chip).toBeFocused();
  expect(await scroller.evaluate((el) => el.scrollTop)).toBe(before);
});
