import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3579. jsdom has no layout, so the two measurements the spec reader owes live here:
 * a five-diagram spec at 1616×757 leaves at least 60% of the height below the top bar for
 * the scrolling body, and choosing a diagram tab (click or keyboard) brings that drawing
 * up past the prose in front of it. Opening the page does not scroll.
 */
const HARNESS = `${LAYOUT_ORIGIN}/e2e/spec-reader/`;

test.describe.configure({ timeout: 180_000 });

async function open(page: Page) {
  await page.setViewportSize({ width: 1616, height: 757 });
  await page.goto(HARNESS);
  await expect(page.getByTestId("diagram-tabs").getByRole("tab")).toHaveCount(5, COMPILE);
  await expect(page.getByTestId("type-menu")).toHaveCount(1);
  await expect(page.getByTestId("diagram-canvas")).toBeVisible();
}

/** The drawing's top relative to the scrolling body's top, and whether the lead is still in the panel. */
async function placement(page: Page) {
  return page.evaluate(() => {
    const header = document.querySelector("header");
    const body = document.querySelector("[data-testid='spec-reader-body']");
    const drawing = document.querySelector("[data-testid='diagram-canvas']");
    const panel = document.getElementById("diagram-tabpanel");
    if (!header || !body || !drawing || !panel) throw new Error("missing spec reader chrome");
    const headerBottom = header.getBoundingClientRect().bottom;
    const below = window.innerHeight - headerBottom;
    const bodyBox = body.getBoundingClientRect();
    const drawingBox = drawing.getBoundingClientRect();
    return {
      innerWidth: window.innerWidth,
      innerHeight: window.innerHeight,
      headerBottom,
      below,
      bodyHeight: bodyBox.height,
      ratio: bodyBox.height / below,
      scrollTop: body.scrollTop,
      drawingTop: drawingBox.top,
      drawingBottom: drawingBox.bottom,
      // The drawing overlaps the body's visible box. A scroll that stops on the
      // lead-in leaves the drawing entirely below that box.
      drawingInView: drawingBox.bottom > bodyBox.top + 8 && drawingBox.top < bodyBox.bottom - 8,
      drawingBelowFold: drawingBox.top >= bodyBox.bottom - 1,
      leadInPanel: (panel.textContent ?? "").includes("Lead paragraph 0"),
      leadInDrawing: (drawing.textContent ?? "").includes("Lead paragraph"),
      leadOffScreen: (() => {
        const first = [...panel.querySelectorAll("p")].find((p) => (p.textContent ?? "").includes("Lead paragraph 0"));
        return !!first && first.getBoundingClientRect().bottom <= bodyBox.top + 1;
      })(),
    };
  });
}

test("five diagrams at 1616×757 leave 60% of the height below the top bar for the body", async ({ page }) => {
  await open(page);
  const measured = await placement(page);
  expect(measured.innerWidth).toBe(1616);
  expect(measured.innerHeight).toBe(757);
  expect(measured.below).toBeGreaterThan(0);
  expect(measured.leadInPanel).toBe(true);
  expect(measured.ratio).toBeGreaterThanOrEqual(0.6);
});

test("activating the already selected diagram brings it into view", async ({ page }) => {
  await open(page);
  const first = page.getByRole("tab", { name: "Diagram 1 · User flow" });
  await expect(first).toHaveAttribute("aria-selected", "true");
  expect((await placement(page)).drawingBelowFold).toBe(true);
  await first.click();
  expect((await placement(page)).drawingInView).toBe(true);

  await page.getByTestId("spec-reader-body").evaluate((body) => { body.scrollTop = 0; });
  expect((await placement(page)).drawingBelowFold).toBe(true);
  await first.press("Enter");
  expect((await placement(page)).drawingInView).toBe(true);
});

test("opening does not scroll, and click or keyboard brings the drawing above the lead-in", async ({ page }) => {
  await open(page);
  const opened = await placement(page);
  expect(opened.scrollTop).toBe(0);
  expect(opened.drawingBelowFold).toBe(true);
  expect(opened.leadInPanel).toBe(true);

  await page.getByRole("tab", { name: "Diagram 2 · Logic flow" }).click();
  await expect(page.getByTestId("diagram-canvas")).toContainText("PayInvoice");
  await expect.poll(() => placement(page).then((m) => m.drawingInView)).toBe(true);
  const clicked = await placement(page);
  expect(clicked.scrollTop).toBeGreaterThan(opened.scrollTop);
  expect(clicked.leadInPanel).toBe(true);
  expect(clicked.leadInDrawing).toBe(false);
  expect(clicked.leadOffScreen).toBe(true);
  expect(clicked.drawingBelowFold).toBe(false);

  await page.getByRole("tab", { name: "Diagram 3 · Architecture" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("diagram-canvas")).toContainText("ServiceMap");
  await expect.poll(() => placement(page).then((m) => m.drawingInView)).toBe(true);
  const keyed = await placement(page);
  expect(keyed.scrollTop).toBeGreaterThan(0);
  expect(keyed.leadInPanel).toBe(true);
  expect(keyed.leadInDrawing).toBe(false);
  expect(keyed.leadOffScreen).toBe(true);
});
