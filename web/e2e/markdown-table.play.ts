import { expect } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3303: a wide Markdown table scrolls inside its own box, and the page does not
 * scroll sideways at 375px. jsdom has no layout, so this is measured in a real browser
 * against the real Markdown component and the app's CSS.
 */
// The first navigation pays for the Vite compile (GRPH-1812). The cap has to outlast COMPILE.
test.describe.configure({ timeout: 180_000 });

test("a wide table scrolls in its own box and the page does not scroll sideways at 375px", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=markdown-table`);

  const box = page.getByTestId("md-table-scroll");
  // Six header cells is the landmark. A harness that never paints them fails here.
  await expect(box.locator("thead th")).toHaveCount(6, COMPILE);
  await expect(box.locator("a[data-citation='@item:GRPH-1']")).toHaveAttribute(
    "data-citation-state",
    "resolved",
  );

  const m = await page.evaluate(() => {
    const wrap = document.querySelector('[data-testid="md-table-scroll"]')!;
    wrap.scrollLeft = 80;
    return {
      pageWidth: document.documentElement.scrollWidth,
      viewport: window.innerWidth,
      wrapClient: wrap.clientWidth,
      wrapScroll: wrap.scrollWidth,
      scrolled: wrap.scrollLeft,
    };
  });
  const measured =
    `page scrollWidth ${m.pageWidth} · viewport ${m.viewport} · ` +
    `table box client ${m.wrapClient} scroll ${m.wrapScroll} · scrolled to ${m.scrolled}`;
  console.log(`[markdown-table 375px] ${measured}`);
  test.info().annotations.push({ type: "375px", description: measured });
  await page.screenshot({ path: test.info().outputPath("markdown-table-375.png") });

  // The table is wider than its box, and the box is the thing that scrolls.
  expect(m.wrapScroll).toBeGreaterThan(m.wrapClient);
  expect(m.scrolled).toBeGreaterThan(0);
  // The page itself does not scroll sideways.
  expect(m.pageWidth).toBeLessThanOrEqual(m.viewport);
});
