import { expect, test } from "@playwright/test";

import { labelTextWidth } from "../src/lib/canvas/layout";

/**
 * GRPH-3580: a connection label's background is at most 8 units wider than its text.
 * jsdom cannot measure text, so the real width of 10px sans text is read here in a
 * browser and compared with the width the layout reserves (text plus 3 each side).
 */
test("label background is within 8 units of the rendered text", async ({ page }) => {
  await page.setContent(
    `<svg xmlns="http://www.w3.org/2000/svg" width="400" height="60"><text id="t" font-size="10" font-family="system-ui, sans-serif"></text></svg>`,
  );
  for (const label of ["ill", "WWW", "sign in, refresh, sign out", "writes and locks"]) {
    const real = await page.evaluate((text) => {
      const el = document.getElementById("t") as unknown as SVGTextElement;
      el.textContent = text;
      return el.getBBox().width;
    }, label);
    const background = labelTextWidth(label) + 6;
    expect(background - real, `${label}: background minus text`).toBeLessThanOrEqual(8);
    expect(background, `${label}: background covers the text`).toBeGreaterThanOrEqual(real);
  }
});
