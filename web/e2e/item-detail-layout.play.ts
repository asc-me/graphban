import { expect, test } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-1172: the Assistant model selector in the item detail panel ran past the panel's
 * right edge, because its widest <option> set its intrinsic width. jsdom has no layout,
 * so this is measured in a real browser against the real panel and CSS.
 */
// The first navigation pays for the Vite compile (GRPH-1812). The cap has to outlast COMPILE.
test.describe.configure({ timeout: 180_000 });

for (const width of [1280, 1600]) {
  test(`assistant model selector stays inside the item detail panel at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1000 });
    await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/`);

    const panel = page.getByRole("dialog");
    const select = panel.locator("select").filter({ has: page.locator("option", { hasText: "qwen2.5-coder" }) });
    // Five options is the landmark. A harness that never paints them fails here.
    await expect(select.locator("option")).toHaveCount(5, COMPILE);
    await select.scrollIntoViewIfNeeded();

    // The sheet animates in (gbDialogIn). Three separate boundingBox() calls could land on
    // different frames of that slide, so wait for every animation to finish, then read all
    // three boxes in one synchronous evaluate. (GRPH-2331)
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => undefined))));
    const { p, s, box } = await page.evaluate(() => {
      const rect = (el: Element) => {
        const r = el.getBoundingClientRect();
        return { x: r.x, width: r.width };
      };
      const dialog = document.querySelector('[role="dialog"]')!;
      const sel = [...dialog.querySelectorAll("select")].find((el) =>
        [...el.options].some((o) => o.textContent?.includes("qwen2.5-coder")),
      )!;
      return { p: rect(dialog), s: rect(sel), box: rect(sel.closest("div[class*='h-[420px]']")!) };
    });

    await page.screenshot({ path: test.info().outputPath(`item-detail-${width}.png`) });
    test.info().annotations.push({
      type: `${width}px`,
      description: `panel ${p.x}..${p.x + p.width} · assistant box ${box.x}..${box.x + box.width} · select ${s.x}..${s.x + s.width}`,
    });

    expect(s.x).toBeGreaterThanOrEqual(box.x);
    expect(s.x + s.width).toBeLessThanOrEqual(box.x + box.width);
    expect(s.x + s.width).toBeLessThanOrEqual(p.x + p.width);
  });
}
