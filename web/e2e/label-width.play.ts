import { expect } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3580: a connection label's background fits its words and cannot be seen. jsdom can
 * neither measure text nor paint, so the real canvas is read here, in the app's own font:
 * against another font the widths would say nothing about what a reader sees.
 */
// The first navigation pays for the Vite compile (GRPH-1812). The cap has to outlast COMPILE.
test.describe.configure({ timeout: 180_000 });

test.beforeEach(async ({ page }) => {
  await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=canvas-labels`);
  await expect(page.locator("[data-label-background]")).toHaveCount(4, COMPILE);
  await page.evaluate(() => document.fonts.ready);
  expect(await page.evaluate(() => document.fonts.check('10px "IBM Plex Sans"')), "the app's font is loaded").toBe(true);
});

test("a label's background is at most 8 units wider than its rendered text, and covers it", async ({ page }) => {
  const labels = await page.evaluate(() =>
    [...document.querySelectorAll("[data-label-background]")].map((el) => {
      const bg = (el as SVGRectElement).getBBox();
      const text = el.parentElement!.querySelector("text")!;
      const box = text.getBBox();
      return { name: text.textContent, bg: [bg.x, bg.x + bg.width], text: [box.x, box.x + box.width] };
    }),
  );
  expect(labels.map((l) => l.name).sort()).toEqual([
    "WWW",
    "ill",
    "mint, adopt, renew, revoke",
    "sign in, refresh, sign out",
  ]);
  for (const { name, bg, text } of labels) {
    expect(bg[1] - bg[0] - (text[1] - text[0]), `${name}: spare width`).toBeLessThanOrEqual(8);
    expect(bg[0], `${name}: covers the start`).toBeLessThanOrEqual(text[0]);
    expect(bg[1], `${name}: covers the end`).toBeGreaterThanOrEqual(text[1]);
  }
});

for (const show of ["", "group"]) {
  test(`a label's background is the colour behind it${show ? ", in groups the Show filter tints" : ""}`, async ({ page }) => {
    if (show) {
      await page.getByLabel("Show", { exact: true }).selectOption(show);
      await expect(page.locator("[data-label-tint]").first()).toBeAttached();
    }
    const canvas = page.getByLabel("Diagram canvas");
    // With words and lines hidden, taking the backgrounds away must change nothing. The film
    // grain over the page is left out: it is on top of everything and rounds unevenly.
    await page.addStyleTag({
      content: "body::before { display: none } [data-canvas-wires], [data-canvas-labels] text { visibility: hidden }",
    });
    const withBackgrounds = await canvas.screenshot();
    await page.addStyleTag({ content: "[data-canvas-labels] { visibility: hidden }" });
    const without = await canvas.screenshot();
    const furthest = await page.evaluate(async (shots) => {
      const [a, b] = await Promise.all(
        shots.map(async (shot) => {
          const image = new Image();
          image.src = `data:image/png;base64,${shot}`;
          await image.decode();
          const ctx = new OffscreenCanvas(image.width, image.height).getContext("2d")!;
          ctx.drawImage(image, 0, 0);
          return ctx.getImageData(0, 0, image.width, image.height).data;
        }),
      );
      return a.reduce((most, value, i) => Math.max(most, Math.abs(value - b[i])), 0);
    }, [withBackgrounds, without].map((shot) => shot.toString("base64")));
    // Two levels of 255 is how unevenly the boxes' round corners repaint. The panel and a
    // group's fill, the closest colours a background could get wrong, are four apart.
    expect(furthest, "the backgrounds cannot be told from what is behind them").toBeLessThanOrEqual(2);
  });
}
