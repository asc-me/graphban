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
const PHONE_HARNESS = `${LAYOUT_ORIGIN}/e2e/triage-phone/`;

// The first navigation pays for the Vite compile (GRPH-1812). The cap has to outlast COMPILE.
test.describe.configure({ timeout: 180_000 });

async function open(page: Page, width: number) {
  await page.setViewportSize({ width, height: width < 768 ? 844 : 900 });
  await page.goto(HARNESS);
  // Below md the list shows first; open the first question to reach the detail pane.
  if (width < 768) {
    const first = page.getByRole("listbox").getByRole("option").first();
    await expect(first).toBeVisible(COMPILE);
    await first.click();
  }
  // The question heading is the landmark. A harness that never paints it fails here.
  await expect(page.getByRole("heading", { name: "Which store should the export use?" })).toBeVisible(COMPILE);
}

async function selectRow(page: Page, title: string) {
  const option = page.getByRole("option").filter({ hasText: title }).first();
  if (!(await option.isVisible())) {
    await page.getByRole("button", { name: "Back to list" }).click();
  }
  await option.click();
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
  // Follow server lives inside Arbiter settings, which starts closed.
  const settings = page.getByRole("button", { name: /Arbiter settings/ });
  await expect(settings).toHaveAttribute("aria-expanded", "false");
  await expect(page.getByRole("button", { name: "Follow server" })).toHaveCount(0);

  await settings.click();
  await expect(settings).toHaveAttribute("aria-expanded", "true");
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

  // A phone shows one pane at a time (GRPH-3662). Going back shows the list, and the list
  // grows with its rows: a row cut by the list's own box is "cut off".
  const visiblePanes = () => page.evaluate(() => {
    const list = document.querySelector("[role=listbox]");
    const column = list?.parentElement;
    const detail = column?.nextElementSibling;
    if (!list || !column || !detail) return null;
    return {
      list: column.getBoundingClientRect().height > 0,
      detail: detail.getBoundingClientRect().height > 0,
    };
  });
  expect(await visiblePanes()).toEqual({ list: false, detail: true });
  await page.getByRole("button", { name: "Back to list" }).click();
  expect(await visiblePanes()).toEqual({ list: true, detail: false });
  const sliced = await page.evaluate(() => {
    const list = document.querySelector("[role=listbox]");
    if (!list) return ["missing list"];
    const bad: string[] = [];
    const lb = list.getBoundingClientRect();
    for (const el of list.querySelectorAll("[role=option]")) {
      const box = el.getBoundingClientRect();
      if (box.height < 1) continue;
      if (box.top < lb.top - 1 || box.bottom > lb.bottom + 1) {
        bad.push((el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 48));
      }
    }
    return bad;
  });
  expect(sliced).toEqual([]);
  await shot(page, "triage-390");
});

test("at 1380px the first row, the list, the detail and the divider meet the measure", async ({ page }) => {
  await open(page, 1380);
  const measure = await page.evaluate(() => {
    const row = document.querySelector("[role=option]");
    const list = document.querySelector("[role=listbox]");
    const column = list?.parentElement;
    const panel = column?.parentElement;
    const detail = document.querySelector('[class*="max-w-[780px]"]');
    const header = document.querySelector("[data-testid=place-header]");
    const title = header?.querySelector("h1");
    const tabs = header?.querySelector("[role=tablist]");
    if (!row || !list || !column || !panel || !detail || !title || !tabs) {
      throw new Error("Missing triage layout");
    }
    const panelBox = panel.getBoundingClientRect();
    const colBox = column.getBoundingClientRect();
    const borderBottom = parseFloat(getComputedStyle(panel).borderBottomWidth) || 0;
    return {
      rowY: row.getBoundingClientRect().y,
      listWidth: colBox.width,
      detailWidth: Math.max(detail.getBoundingClientRect().width, detail.scrollWidth),
      dividerGap: panelBox.bottom - borderBottom - colBox.bottom,
      headerSpread: Math.abs(title.getBoundingClientRect().top - tabs.getBoundingClientRect().top),
    };
  });
  console.log(`[1380] row y=${measure.rowY} list=${measure.listWidth} detail=${measure.detailWidth} dividerGap=${measure.dividerGap} headerSpread=${measure.headerSpread}`);
  expect(measure.rowY).toBeLessThanOrEqual(190);
  expect(measure.listWidth).toBeGreaterThanOrEqual(360);
  expect(measure.detailWidth).toBeLessThanOrEqual(780);
  expect(measure.dividerGap).toBeLessThanOrEqual(1);
  expect(measure.headerSpread).toBeLessThanOrEqual(8);
  await shot(page, "triage-1380");
});

for (const width of [390, 1380]) {
  test(`different recommendations at ${width}px: only the arbiter's Accept is primary`, async ({ page }) => {
    await open(page, width);
    const asker = page.getByTestId("asker-recommendation");
    await expect(asker).toContainText("SQLite");
    await expect(asker.getByRole("button", { name: /Accept the asking agent's answer/ })).toBeVisible();
    await expect(page.getByRole("button", { name: "Send my answer" })).toBeEnabled();

    const primary = page.locator("button.bg-accent:visible");
    await expect(primary).toHaveCount(1);
    await expect(primary).toHaveText(/Accept recommendation/);
  });

  test(`answered question at ${width}px: drain text is at least 11px`, async ({ page }) => {
    await open(page, width);
    await page.getByRole("tab", { name: /^All/ }).click();
    await selectRow(page, "Which cache should we use?");
    const drain = page.getByTestId("drain-block");
    await expect(drain.getByTestId("drain-tag")).toHaveText("PROJECT-WIDE · NO PRD");
    await expect(drain.locator("code")).toHaveText("$ gban fleet until");

    const undersized = await drain.evaluate((block) => {
      const text = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
      const bad: string[] = [];
      while (text.nextNode()) {
        const node = text.currentNode;
        const label = node.textContent?.trim();
        if (!label || !node.parentElement) continue;
        const size = getComputedStyle(node.parentElement).fontSize;
        if (parseFloat(size) < 11) bad.push(`${label} (${size})`);
      }
      return bad;
    });
    expect(undersized).toEqual([]);
    expect(await overflow(page)).toEqual({ page: 0, detail: 0 });
    await shot(page, `answered-${width}`);
  });
}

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

test("at 390 by 844 in the app frame a question has full height, Accept works and back returns to the list", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(PHONE_HARNESS);
  const list = page.getByRole("listbox");
  await expect(list).toBeVisible(COMPILE);
  await expect(page.getByTestId("triage-detail-pane")).toBeHidden();

  await page.getByRole("option").filter({ hasText: "Which store should the export use?" }).click();
  await expect(page.getByRole("heading", { name: "Which store should the export use?" })).toBeVisible();
  await expect(list).toBeHidden();
  const pane = page.getByTestId("triage-detail-pane");
  const box = (await pane.boundingBox())!;
  console.log(`[390x844 phone] question pane ${box.width}x${box.height}`);
  expect(box.height).toBeGreaterThanOrEqual(844 / 2);
  // The long recommendation makes the question taller than one screen; the page scrolls.
  expect(await pane.evaluate((el) => el.scrollHeight)).toBeGreaterThan(844);

  const accept = page.getByRole("button", { name: /Accept recommendation/ });
  await expect(accept).toBeVisible();
  await accept.scrollIntoViewIfNeeded();
  await expect(accept).toBeInViewport({ ratio: 1 });
  await accept.click();
  type Call = { method: string; path: string; body?: unknown };
  await expect.poll(() => page.evaluate(() => (window as unknown as { __calls: Call[] }).__calls.length)).toBe(1);
  expect(await page.evaluate(() => (window as unknown as { __calls: Call[] }).__calls)).toEqual([
    { method: "POST", path: "/api/items/CP-W1/answer", body: { accept_ruling: 7, question_version: "v1" } },
  ]);

  await page.getByRole("button", { name: "Back to list" }).click();
  await expect(list).toBeVisible();
  await expect(list.getByRole("option").first()).toBeVisible();
  await expect(page.getByTestId("triage-detail-pane")).toBeHidden();
});

test("at 1280 the list and the open question stay side by side", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(PHONE_HARNESS);
  await expect(page.getByRole("heading", { name: "Which store should the export use?" })).toBeVisible(COMPILE);
  await expect(page.getByRole("button", { name: "Back to list" })).toBeHidden();
  const listBox = (await page.getByRole("listbox").boundingBox())!;
  const detailBox = (await page.getByTestId("triage-detail-pane").boundingBox())!;
  expect(detailBox.x).toBeGreaterThanOrEqual(listBox.x + listBox.width - 1);
  expect(Math.abs(detailBox.y - listBox.y)).toBeLessThanOrEqual(1);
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
