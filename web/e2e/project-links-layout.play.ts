import { mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3649: the Linked projects panel at 1000px and 390px. jsdom has no layout, so the
 * phone-width "does not scroll sideways" check, and the three columns stacking, are measured
 * here against the real panel and CSS. The shots land in docs/design/grph-3649 so the pull
 * request carries them.
 */
test.describe.configure({ timeout: 180_000 });

const SHOTS = join(dirname(fileURLToPath(import.meta.url)), "../../docs/design/grph-3649");

async function open(page: Page, width: number) {
  await page.setViewportSize({ width, height: 1000 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=project-links`);
  const panel = page.getByTestId("project-links");
  await expect(panel).toBeVisible(COMPILE);
  await expect(panel.getByRole("heading", { name: "Linked projects" })).toBeVisible();
  await expect(panel.getByTestId("links-outgoing")).toBeVisible();
  await expect(panel.getByTestId("links-incoming")).toBeVisible();
  return panel;
}

function sideways(page: Page) {
  return page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
}

test("at 1000px the allows box is three columns and the row's actions stay on the right", async ({ page }) => {
  const panel = await open(page, 1000);
  const tops = await page.getByTestId("link-allows").evaluate((el) =>
    [...el.children].map((child) => child.getBoundingClientRect().top),
  );
  expect(tops).toHaveLength(3);
  expect(Math.max(...tops) - Math.min(...tops)).toBeLessThanOrEqual(2);

  const row = panel.getByTestId("links-outgoing").getByRole("listitem");
  const name = await row.locator("span.font-medium").boundingBox();
  const remove = await row.getByRole("button", { name: "Remove" }).boundingBox();
  expect(name).not.toBeNull();
  expect(remove).not.toBeNull();
  expect(remove!.x).toBeGreaterThan(name!.x + name!.width);
  expect(remove!.y).toBeLessThan(name!.y + name!.height);

  expect(await sideways(page)).toBeLessThanOrEqual(0);
  expect(await panel.innerText()).not.toContain("user_ada");
  expect(await panel.innerText()).not.toContain("key_1");

  mkdirSync(SHOTS, { recursive: true });
  await panel.screenshot({ path: join(SHOTS, "panel-1000.png"), animations: "disabled" });
});

test("at 390px the columns stack, the row's actions go under the text, and the page does not scroll sideways", async ({ page }) => {
  const panel = await open(page, 390);
  const boxes = await page.getByTestId("link-allows").evaluate((el) =>
    [...el.children].map((child) => {
      const r = child.getBoundingClientRect();
      return { top: r.top, bottom: r.bottom, right: r.right };
    }),
  );
  expect(boxes).toHaveLength(3);
  expect(boxes[1].top).toBeGreaterThanOrEqual(boxes[0].bottom - 1);
  expect(boxes[2].top).toBeGreaterThanOrEqual(boxes[1].bottom - 1);
  for (const box of boxes) expect(box.right).toBeLessThanOrEqual(390);

  const row = panel.getByTestId("links-outgoing").getByRole("listitem");
  const name = await row.locator("span.font-medium").boundingBox();
  const remove = await row.getByRole("button", { name: "Remove" }).boundingBox();
  expect(name).not.toBeNull();
  expect(remove).not.toBeNull();
  expect(remove!.y).toBeGreaterThanOrEqual(name!.y + name!.height - 1);
  expect(remove!.x + remove!.width).toBeLessThanOrEqual(390);

  expect(await sideways(page)).toBeLessThanOrEqual(0);
  await expect(panel.getByText("1 removed link")).toBeVisible();
  await expect(panel.getByRole("button", { name: "Accept" })).toBeVisible();
  await expect(panel.getByRole("button", { name: "Decline" })).toBeVisible();

  mkdirSync(SHOTS, { recursive: true });
  await panel.screenshot({ path: join(SHOTS, "panel-390.png"), animations: "disabled" });
});
