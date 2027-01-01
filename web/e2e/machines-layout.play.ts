import { mkdirSync, readFileSync, rmSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { expect } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3650: in Settings → Machines the tier, state and action cells of every installed row start
 * at the same x, and on a phone no row is wider than the page and every Test is on screen.
 * Measured in a real browser: jsdom has no layout.
 *
 * The shots are written under `docs/design/grph-3650/`, which is committed. `web/test-results/`
 * is gitignored, so a shot only there never reaches the pull request.
 */
test.describe.configure({ timeout: 180_000 });

const ROWS = ["claude", "grok", "codex", "agy"];
const SHOTS = resolve(dirname(fileURLToPath(import.meta.url)), "../../docs/design/grph-3650");

async function shot(page: import("@playwright/test").Page, name: string, width: number) {
  mkdirSync(SHOTS, { recursive: true });
  const path = resolve(SHOTS, name);
  rmSync(path, { force: true });
  await page.screenshot({ path, fullPage: true });
  // The acceptance clause is the committed file, not a gitignored test-results copy.
  const bytes = readFileSync(path);
  expect(bytes.subarray(0, 4).toString("hex"), name).toBe("89504e47");
  expect(bytes.readUInt32BE(16), `${name} width`).toBe(width);
}

async function open(page: import("@playwright/test").Page, width: number) {
  await page.setViewportSize({ width, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=machines`);
  await expect(page.getByTestId("harness-claude")).toBeVisible(COMPILE);
  await expect(page.getByTestId("served-tier-claude")).toBeVisible();
}

test("a day-old result uses the muted row colour for both the label and the dot", async ({ page }) => {
  await open(page, 1216);
  await page.getByRole("tab", { name: /desk/i }).click();
  const state = page.getByTestId("harness-state-claude");
  const label = state.getByText("available · not tested recently");
  await expect(label).toBeVisible();
  const muted = await page.getByTestId("harness-claude").evaluate((row) => getComputedStyle(row).color);
  await expect(label).toHaveCSS("color", muted);
  await expect(state.locator("[aria-hidden]")).toHaveCSS("background-color", muted);
});

test("at 1216px tier, state and action start at the same x in every installed row", async ({ page }) => {
  await open(page, 1216);
  const lefts = async (name: string) => ({
    tier: await page.getByTestId(`served-tier-${name}`).evaluate((e) => e.getBoundingClientRect().left),
    state: await page.getByTestId(`harness-state-${name}`).evaluate((e) => e.parentElement!.getBoundingClientRect().left),
    action: await page
      .getByTestId(`harness-${name}`)
      .locator('button, [data-testid^="test-command-"]')
      .first()
      .evaluate((e) => (e.tagName === "BUTTON" ? e.parentElement! : e).getBoundingClientRect().left),
  });
  const first = await lefts(ROWS[0]);
  for (const name of ROWS.slice(1)) {
    const l = await lefts(name);
    for (const col of ["tier", "state", "action"] as const) {
      expect(Math.abs(l[col] - first[col]), `${name} ${col}`).toBeLessThanOrEqual(2);
    }
  }
  await shot(page, "panel-1216.png", 1216);
});

test("at 390px no row is wider than the page and every Test is on screen", async ({ page }) => {
  await open(page, 390);
  for (const name of ROWS) {
    const row = await page.getByTestId(`harness-${name}`).evaluate((e) => e.getBoundingClientRect());
    expect(row.right, `${name} row`).toBeLessThanOrEqual(390);
    const test = page.getByRole("button", { name: `Test ${name}` });
    const box = await test.evaluate((e) => e.getBoundingClientRect());
    expect(box.left, `${name} Test`).toBeGreaterThanOrEqual(0);
    expect(box.right, `${name} Test`).toBeLessThanOrEqual(390);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
  await shot(page, "panel-390.png", 390);
});
