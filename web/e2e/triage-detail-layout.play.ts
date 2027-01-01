import { expect, type Page } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3343: the approved Triage detail design in a real browser (harness:
 * `e2e/triage-detail/`). jsdom has no layout, so the phone-width clause — "the page works at
 * phone width with no sideways scrolling" — is measured here against the real pane and CSS,
 * alongside the section order and the arbiter's own Accept above the options.
 */
const HARNESS = `${LAYOUT_ORIGIN}/e2e/triage-detail/`;

// The first navigation pays for the Vite compile (GRPH-1812). The cap has to outlast COMPILE.
test.describe.configure({ timeout: 180_000 });

async function open(page: Page, width: number) {
  await page.setViewportSize({ width, height: 900 });
  await page.goto(HARNESS);
  // The question heading is the landmark. A harness that never paints it fails here.
  await expect(page.getByRole("heading", { name: "Which store should the export use?" })).toBeVisible(COMPILE);
}

async function selectRow(page: Page, title: string) {
  await page.getByRole("option").filter({ hasText: title }).first().click();
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
}

/** Sideways overflow of the page and of the detail pane: both must be <= 0. */
async function overflow(page: Page) {
  return page.evaluate(() => {
    const doc = document.documentElement;
    const detail = document.querySelector("h2")?.closest(".overflow-y-auto");
    if (!detail) throw new Error("Missing Triage detail pane");
    return {
      page: doc.scrollWidth - window.innerWidth,
      detail: detail.scrollWidth - detail.clientWidth,
    };
  });
}

async function expectSectionOrder(page: Page) {
  const issue = await page.getByText("THE ISSUE", { exact: true }).boundingBox();
  const holds = await page.getByText("WHAT IT HOLDS UP", { exact: true }).boundingBox();
  const moves = await page.getByText("WHAT MOVES IT FORWARD", { exact: true }).boundingBox();
  expect(issue).not.toBeNull();
  expect(holds).not.toBeNull();
  expect(moves).not.toBeNull();
  expect(issue!.y).toBeLessThan(holds!.y);
  expect(holds!.y).toBeLessThan(moves!.y);
}

const shot = (page: Page, name: string) => page.screenshot({ path: test.info().outputPath(`${name}.png`), fullPage: true });

test("question detail at phone width: no sideways scroll, sections in order, arbiter Accept above the options", async ({ page }) => {
  await open(page, 375);
  await expectSectionOrder(page);

  // The arbiter's section is above the options and carries its own Accept.
  const rec = page.getByTestId("recommendation");
  const options = page.getByTestId("answer-options");
  await expect(rec).toBeVisible();
  await expect(rec.getByTestId("ruling")).toContainText(
    "storage.export.primary.tenant.application.regional.cluster.production.postgres");
  await rec.getByRole("button", { name: "What it's based on" }).click();
  await expect(rec.getByTestId("ruling-source")).toContainText(
    "m_store_export_primary_tenant_application_regional_cluster_production_postgres");
  await expect(rec.getByRole("button", { name: /Accept recommendation/ })).toBeVisible();
  // The stub feed matches the ledger: vendor and model for the asker, model only for the ruling.
  await expect(page.getByTestId("context-fields")).toContainText("opus · harness not recorded");
  await expect(page.getByTestId("context-fields")).not.toContainText("in anthropic");
  await expect(rec.getByTestId("ruling-maker")).toContainText(
    "Made by an agent (opus · harness not recorded · vendor not recorded). You decide.");
  const recBox = await rec.boundingBox();
  const optBox = await options.boundingBox();
  expect(recBox!.y).toBeLessThan(optBox!.y);
  // The recommended option is marked with text.
  await expect(options.getByTestId("recommended-option")).toHaveText("Arbiter's answer");

  const o = await overflow(page);
  console.log(`[375 question] page overflow ${o.page}px · detail overflow ${o.detail}px`);
  expect(o.page).toBeLessThanOrEqual(0);
  expect(o.detail).toBeLessThanOrEqual(0);
  await shot(page, "question-375");
});

for (const activation of ["r", "click"] as const) {
  test(`focused Accept ignores Enter and sends the versioned ruling once on ${activation}`, async ({ page }) => {
    await open(page, 375);
    // The harness serves fetch in the page, before a network request reaches Playwright.
    const answers = await page.evaluateHandle(() => {
      const bodies: unknown[] = [];
      const fetch = window.fetch;
      window.fetch = (input, init) => {
        if (String(input).endsWith("/answer")) bodies.push(JSON.parse(String(init?.body)));
        return fetch(input, init);
      };
      return bodies;
    });
    const accept = page.getByRole("button", { name: /Accept recommendation/ });
    await accept.focus();
    await expect(accept).toBeFocused();
    await page.keyboard.press("Enter");
    expect(await answers.jsonValue()).toEqual([]);

    if (activation === "r") await page.keyboard.press("r");
    else await accept.click();
    expect(await answers.jsonValue()).toEqual([{ accept_ruling: 7, question_version: "v1" }]);
  });
}

test("at 390px no button text is cut off and the page does not scroll sideways", async ({ page }) => {
  await open(page, 390);
  const follow = page.getByRole("button", { name: "Follow server" });
  const standards = page.getByRole("switch", { name: "Look up industry standards" });
  await expect(follow).toBeVisible();
  await expect(standards).toContainText("Look up industry standards: off");

  const clipped = await page.evaluate(() => {
    const bad: string[] = [];
    for (const el of document.querySelectorAll("button")) {
      const text = (el.textContent || "").replace(/\s+/g, " ").trim();
      if (!text) continue;
      const range = document.createRange();
      range.selectNodeContents(el);
      const textBox = range.getBoundingClientRect();
      const box = el.getBoundingClientRect();
      if (textBox.width === 0 && textBox.height === 0) continue;
      const outside = textBox.left < box.left - 1 || textBox.right > box.right + 1
        || textBox.top < box.top - 1 || textBox.bottom > box.bottom + 1
        || textBox.right > window.innerWidth + 1 || textBox.left < -1;
      if (outside) bad.push(text);
    }
    return bad;
  });
  expect(clipped).toEqual([]);

  const overflowPx = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflowPx).toBeLessThanOrEqual(0);
  await shot(page, "triage-390");
});

test("bug detail at phone width: no sideways scroll and sections in order", async ({ page }) => {
  await open(page, 375);
  await selectRow(page, "Export to CSV drops the last row");
  await expectSectionOrder(page);
  await expect(page.getByRole("button", { name: /Accept to Backlog/ })).toBeVisible();
  const o = await overflow(page);
  console.log(`[375 bug] page overflow ${o.page}px · detail overflow ${o.detail}px`);
  expect(o.page).toBeLessThanOrEqual(0);
  expect(o.detail).toBeLessThanOrEqual(0);
  await shot(page, "bug-375");
});

test("blocked detail: next step in words and the full original blocker text opens", async ({ page }) => {
  await open(page, 1280);
  await page.keyboard.press("4"); // All: the blocked ticket is Waiting on other work
  await selectRow(page, "Decider falls back silently");
  await expectSectionOrder(page);
  await expect(page.getByText("Waiting on CP-898, which is also blocked").first()).toBeVisible();
  const details = page.locator("details", { hasText: "Full blocker text" });
  await expect(details).not.toHaveAttribute("open", "");
  await details.getByText("Full blocker text").click();
  await expect(details).toHaveAttribute("open", "");
  await expect(details).toContainText("Needs the key API before it can decide");
  const o = await overflow(page);
  console.log(`[1280 blocked] page overflow ${o.page}px · detail overflow ${o.detail}px`);
  expect(o.page).toBeLessThanOrEqual(0);
  await shot(page, "blocked-1280");
});
