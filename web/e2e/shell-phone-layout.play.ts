import { expect } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3609: at phone width the top bar and the open sidebar made signed-in pages scroll
 * sideways. Measured in a real browser against the real shell and CSS (jsdom has no layout).
 */
// The first navigation pays for the Vite compile (GRPH-1812). The cap has to outlast COMPILE.
test.describe.configure({ timeout: 180_000 });

// The warm-up reads the "a" | "b" annotation to know which pages this file opens (GRPH-3618).
function shellTest(width: number, page_: "roadmap" | "tracker") {
  test(`shell does not scroll sideways at ${width}px on ${page_}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.addInitScript(() => localStorage.setItem("gb.sidebar.collapsed", "0"));
    await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=shell&page=${page_}`);
    const aside = page.getByRole("complementary", { name: "Sidebar" });
    await expect(aside).toBeVisible(COMPILE);
    // A saved wide-screen "expanded" does not open the sidebar on a phone.
    await expect(aside).toHaveAttribute("data-collapsed", "true");

    const overflow = () =>
      page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(await overflow()).toBeLessThanOrEqual(0);
    // Every bar control is reachable: search, agent, and the account menu (which holds the rest).
    await expect(page.getByLabel("Jump to")).toBeVisible();
    await expect(page.getByRole("button", { name: "Agent" })).toBeVisible();
    const right = await page.getByRole("button", { name: "Pat Example" }).evaluate((el) => el.getBoundingClientRect().right);
    expect(right).toBeLessThanOrEqual(width);

    // Opens over the page by keyboard, without squeezing it, and closes by touch on the backdrop.
    await page.keyboard.press("[");
    await expect(aside).toHaveAttribute("data-collapsed", "false");
    expect(await overflow()).toBeLessThanOrEqual(0);
    const main = await page.locator("#main-content").evaluate((el) => el.getBoundingClientRect().width);
    expect(main).toBeGreaterThanOrEqual(width - 60 - 1);
    await page.getByTestId("sidebar-backdrop").click({ position: { x: width - 10, y: 400 } });
    await expect(aside).toHaveAttribute("data-collapsed", "true");
    // The phone toggle is not saved over the wide-screen choice.
    expect(await page.evaluate(() => localStorage.getItem("gb.sidebar.collapsed"))).toBe("0");

    await page.getByRole("button", { name: "Pat Example" }).click();
    await expect(page.getByTestId("mcp-menu-item")).toBeVisible();
  });
}

for (const width of [390, 375]) {
  shellTest(width, "roadmap");
  shellTest(width, "tracker");
}
