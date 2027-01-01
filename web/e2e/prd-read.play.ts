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
  test(`at ${width}px the facts column is ${width >= 768 ? "beside" : "under"} the text and nothing is above it`, async ({ page }) => {
    await open(page, width);
    // Read is the only view a closed PRD or a person who cannot write has, so the column stays on it.
    const facts = page.getByTestId("prd-read").getByTestId("prd-read-facts");
    await expect(facts).toHaveCount(1);
    await expect(page.getByTestId("spec-facts")).toHaveCount(0);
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
