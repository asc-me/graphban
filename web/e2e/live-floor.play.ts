import { mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, type Locator, type Page } from "@playwright/test";

import { test } from "./harness-test";
import { fetchHeaders } from "./harness-test";
import { screenshotTargets, shoot } from "./live-floor/shoot";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3512: the Live fixture in a real browser, and the script that screenshots it. The
 * pictures go to a temp folder; none is committed.
 */
const E2E = fileURLToPath(new URL(".", import.meta.url));

test.describe.configure({ timeout: 300_000 });

let tmp: string;
test.beforeEach(() => {
  tmp = mkdtempSync(join(tmpdir(), "live-floor-"));
});
test.afterEach(() => {
  rmSync(tmp, { recursive: true, force: true });
});

test("room cards sit at least two per row at 1568 with the side panel open, and one per row at 800", async ({ page }) => {
  for (const width of [1568, 800]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    const rooms = page.getByTestId("live-room");
    await rooms.nth(2).waitFor({ timeout: 120_000 });
    if (width === 1568) {
      await expect(page.getByRole("complementary", { name: "Side panel" })).toBeVisible();
    }
    const boxes = await rooms.evaluateAll((els) =>
      els.map((el) => {
        const r = el.getBoundingClientRect();
        return { y: r.y, width: r.width };
      }),
    );
    expect(boxes).toHaveLength(3);
    for (const b of boxes) expect(b.width).toBeGreaterThanOrEqual(380);
    const firstRow = boxes.filter((b) => Math.abs(b.y - boxes[0]!.y) < 1);
    if (width === 1568) {
      expect(firstRow.length).toBeGreaterThanOrEqual(2);
    } else {
      expect(firstRow).toHaveLength(1);
      expect(new Set(boxes.map((b) => Math.round(b.y))).size).toBe(3);
    }
  }
});

/** Pad `/api/me/alerts` to 20 rows so the alerts area has more than it can show (GRPH-3524). */
async function showTwentyAlerts(page: Page) {
  await page.addInitScript(() => {
    const extra = Array.from({ length: 17 }, (_, i) => ({
      id: `extra-${i}`, kind: "response_needed", project: "web", project_tag: "WEB",
      title: `Extra question ${i}?`, impact: "question", question: `Extra question ${i}?`,
      body: "build.choice · builder-3 raised it: the choice is yours",
      wait: `WEB-X${i}`, ticket: null, prd: null, asked_by: "builder-3", stage: "build",
      recommendation: null, created_at: "2026-12-31T12:00:00Z", read: false,
    }));
    let impl = window.fetch;
    Object.defineProperty(window, "fetch", {
      configurable: true,
      get: () => impl,
      set: (fn: typeof fetch) => {
        impl = async (input, init) => {
          const res = await fn(input, init);
          const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
          if (!url.includes("/api/me/alerts")) return res;
          const body = (await res.json()) as { alerts: unknown[] };
          return new Response(JSON.stringify({ unread: 20, alerts: [...body.alerts, ...extra].slice(0, 20) }), {
            status: 200, headers: { "Content-Type": "application/json" },
          });
        };
      },
    });
  });
}

for (const width of [1568, 800]) {
  for (const height of [700, 900]) {
    test(`20 alerts scroll independently and tabs stay in place at ${width}×${height}`, async ({ page }) => {
      await showTwentyAlerts(page);
      await page.setViewportSize({ width, height });
      await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
      const panel = page.getByRole("complementary", { name: "Side panel" });
      const ask = panel.getByRole("tab", { name: "Ask Graphban" });
      const stream = panel.getByRole("tab", { name: "Stream" });
      const alerts = panel.getByTestId("side-panel-alerts");
      await ask.waitFor({ timeout: 120_000 });
      await panel.getByRole("button", { name: /^Show all \d+$/ }).click();
      // Below lg the panel follows the rooms. Bring it into view once, before checking either tab.
      if (width === 800) {
        await panel.evaluate((el) => el.scrollIntoView({ block: "start" }));
      }
      const pageY = await page.evaluate(() => window.scrollY);
      if (width === 1568) expect(pageY).toBe(0);

      const panelBox = (await panel.boundingBox())!;
      expect(panelBox.height).toBeLessThanOrEqual(height);
      // The browser rounds scroll offsets to whole pixels even when the rooms end on a half pixel.
      if (width === 800) expect(Math.abs(panelBox.y)).toBeLessThanOrEqual(1);
      else expect(panelBox.y).toBeGreaterThanOrEqual(0);
      expect(panelBox.y + panelBox.height).toBeLessThanOrEqual(height);
      for (const tab of [ask, stream]) {
        await expect(tab).toBeInViewport({ ratio: 1 });
      }

      await alerts.evaluate((el) => {
        el.scrollTop = 0;
      });
      const card = alerts.getByTestId("alert-card").first();
      await expect(card).toBeInViewport({ ratio: 1 });
      const cardBox = (await card.boundingBox())!;
      const alertsBox = (await alerts.boundingBox())!;
      expect(cardBox.height).toBeGreaterThan(80);
      expect(cardBox.y).toBeGreaterThanOrEqual(alertsBox.y - 1);
      expect(cardBox.y + cardBox.height).toBeLessThanOrEqual(alertsBox.y + alertsBox.height + 1);
      expect(alertsBox.height).toBeGreaterThanOrEqual(panelBox.height / 2 - 1);

      const row = panel.getByRole("tablist", { name: "Side panel views" });
      const askY = (await row.boundingBox())!.y;
      await alerts.hover();
      await page.mouse.wheel(0, 120);
      await expect.poll(() => alerts.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
      expect(await page.evaluate(() => window.scrollY)).toBe(pageY);
      expect((await row.boundingBox())!.y).toBe(askY);

      await stream.click();
      await expect(stream).toHaveAttribute("aria-selected", "true");
      expect(await page.evaluate(() => window.scrollY)).toBe(pageY);
      const streamY = (await row.boundingBox())!.y;
      expect(Math.abs(streamY - askY), `tab row moved from ${askY} to ${streamY}`).toBeLessThanOrEqual(1);
      const streamAlerts = (await alerts.boundingBox())!;
      expect(Math.abs(streamAlerts.height - alertsBox.height)).toBeLessThanOrEqual(1);
      const panelOnStream = (await panel.boundingBox())!;
      expect(panelOnStream.y + panelOnStream.height).toBeLessThanOrEqual(height);
      await ask.click();
      expect(await page.evaluate(() => window.scrollY)).toBe(pageY);
      expect((await row.boundingBox())!.y).toBe(askY);
    });
  }
}

/** Add, resize or remove a block above the grid holding the rooms and side panel (GRPH-3619). */
async function setBlockAboveRooms(page: Page, height: number | null) {
  await page.evaluate((px) => {
    const panel = document.querySelector('[aria-label="Side panel"]');
    const grid = panel?.parentElement;
    if (!grid?.parentElement) throw new Error("side panel grid not found");
    const existing = document.querySelector<HTMLElement>('[data-testid="block-above-rooms"]');
    if (px === null) {
      existing?.remove();
      return;
    }
    const block = existing ?? document.createElement("div");
    if (!existing) {
      block.dataset.testid = "block-above-rooms";
      block.style.flex = "none";
      block.style.background = "rgba(255,255,255,0.05)";
      grid.parentElement.insertBefore(block, grid);
    }
    block.style.height = `${px}px`;
  }, height);
}

async function expectPanelFits(page: Page, panel: Locator, height: number) {
  await expect
    .poll(async () => {
      const box = await panel.boundingBox();
      return box ? box.y >= 0 && box.y + box.height <= height + 0.01 : false;
    }, { message: `side panel ends inside the ${height}px window` })
    .toBe(true);
  for (const tab of [panel.getByRole("tab", { name: "Ask Graphban" }), panel.getByRole("tab", { name: "Stream" })]) {
    await expect(tab).toBeInViewport({ ratio: 1 });
  }
}

async function expectPanelUsable(page: Page, panel: Locator, height: number) {
  const ask = panel.getByRole("tab", { name: "Ask Graphban" });
  const stream = panel.getByRole("tab", { name: "Stream" });
  const alerts = panel.getByTestId("side-panel-alerts");
  await expectPanelFits(page, panel, height);
  const panelBox = (await panel.boundingBox())!;
  expect(panelBox.height).toBeLessThanOrEqual(height);

  await alerts.evaluate((el) => {
    el.scrollTop = 0;
  });
  const card = alerts.getByTestId("alert-card").first();
  await expect(card).toBeInViewport({ ratio: 1 });
  const cardBox = (await card.boundingBox())!;
  const alertsBox = (await alerts.boundingBox())!;
  expect(cardBox.height).toBeGreaterThan(80);
  expect(cardBox.y).toBeGreaterThanOrEqual(alertsBox.y - 1);
  expect(cardBox.y + cardBox.height).toBeLessThanOrEqual(alertsBox.y + alertsBox.height + 1);

  const row = panel.getByRole("tablist", { name: "Side panel views" });
  const askY = (await row.boundingBox())!.y;
  await stream.click();
  await expect(stream).toHaveAttribute("aria-selected", "true");
  const streamY = (await row.boundingBox())!.y;
  expect(Math.abs(streamY - askY), `tab row moved from ${askY} to ${streamY}`).toBeLessThanOrEqual(1);
  const onStream = (await panel.boundingBox())!;
  expect(onStream.y + onStream.height).toBeLessThanOrEqual(height + 0.01);
  await ask.click();
  expect(Math.abs((await row.boundingBox())!.y - askY)).toBeLessThanOrEqual(1);
}

test("the side panel fits inside the window at wide widths with anything above the rooms (GRPH-3619)", async ({ page }) => {
  await showTwentyAlerts(page);
  for (const [width, height] of [[1568, 700], [1568, 900], [1100, 700]] as const) {
    for (const block of [null, 40, 80] as const) {
      await page.setViewportSize({ width, height });
      await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
      const panel = page.getByRole("complementary", { name: "Side panel" });
      await panel.getByRole("tab", { name: "Ask Graphban" }).waitFor({ timeout: 120_000 });
      await panel.getByRole("button", { name: /^Show all \d+$/ }).click();
      if (block !== null) await setBlockAboveRooms(page, block);
      await expectPanelUsable(page, panel, height);
    }
  }
});

test("the side panel follows a block above the rooms that grows or shrinks after load (GRPH-3619)", async ({ page }) => {
  await showTwentyAlerts(page);
  await page.setViewportSize({ width: 1568, height: 700 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const panel = page.getByRole("complementary", { name: "Side panel" });
  await panel.getByRole("tab", { name: "Ask Graphban" }).waitFor({ timeout: 120_000 });
  await panel.getByRole("button", { name: /^Show all \d+$/ }).click();
  for (const block of [40, 80, 40, null, 80] as const) {
    await setBlockAboveRooms(page, block);
    await expectPanelFits(page, panel, 700);
  }
});

test("after the rooms scroll on a wide window the side panel stays on screen and ends inside the window (GRPH-3619)", async ({ page }) => {
  await showTwentyAlerts(page);
  // At 1100px the rooms stack in one column, so there is room to scroll while the panel sticks.
  await page.setViewportSize({ width: 1100, height: 700 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const panel = page.getByRole("complementary", { name: "Side panel" });
  await panel.getByRole("tab", { name: "Ask Graphban" }).waitFor({ timeout: 120_000 });
  await panel.getByRole("button", { name: /^Show all \d+$/ }).click();
  // The fixture lets the page grow for full-page screenshots. Constrain it to the window like
  // the app shell, so the Live scroll container scrolls and the panel's sticky rule acts.
  await page.addStyleTag({ content: "html, body, #root { height: 100% !important; min-height: 0 !important; }" });
  const scrolled = await page.evaluate(() => {
    const rooms = document.querySelector('[data-testid="live-room"]');
    for (let node = rooms?.parentElement ?? null; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (/(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 100) {
        node.scrollTop = 500;
        return node.scrollTop;
      }
    }
    return 0;
  });
  expect(scrolled).toBeGreaterThan(0);
  await expect(panel).toBeInViewport();
  await expectPanelFits(page, panel, 700);
  const box = (await panel.boundingBox())!;
  expect(box.y).toBeGreaterThanOrEqual(0);
});

test("ticket click selects Stream, Show everything clears it, the tab reloads, and chat text survives a switch", async ({ page }) => {
  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  await page.getByRole("region", { name: "Room Core" }).waitFor({ timeout: 120_000 });
  await page.getByRole("tab", { name: "Ask Graphban" }).click();
  const input = page.getByPlaceholder("Ask the agent…");
  await input.fill("what is held?");
  await page.getByRole("tab", { name: "Stream" }).click();
  await page.getByRole("tab", { name: "Ask Graphban" }).click();
  await expect(input).toHaveValue("what is held?");

  const ticket = page.getByRole("button", { name: "Filter the stream to CORE-101" });
  const stream = page.getByRole("tab", { name: "Stream" });
  const filter = page.getByTestId("stream-ticket-filter");
  await ticket.click();
  await expect(stream).toHaveAttribute("aria-selected", "true");
  await expect(filter).toContainText("Stream filtered to CORE-101");
  await page.getByRole("tab", { name: "Ask Graphban" }).click();
  await expect(stream).toHaveAttribute("aria-selected", "false");
  await ticket.click();
  await expect(stream).toHaveAttribute("aria-selected", "true");
  await expect(filter).toContainText("Stream filtered to CORE-101");
  await page.getByRole("button", { name: "Show everything" }).click();
  await expect(filter).toHaveCount(0);

  await page.reload({ timeout: 120_000 });
  await expect(page.getByRole("tab", { name: "Stream" })).toHaveAttribute("aria-selected", "true");
  await page.getByRole("tab", { name: "Ask Graphban" }).click();
  await page.getByRole("tab", { name: "Ask Graphban" }).press("ArrowRight");
  await expect(page.getByRole("tab", { name: "Stream" })).toBeFocused();
  await expect(page.getByRole("tab", { name: "Stream" })).toHaveAttribute("aria-selected", "true");
});

test("writes one screenshot of the fixture at 1568px and one at 800px", async ({ page }) => {
  const out = join(tmp, "shots");
  const paths = await shoot(out, { page, origin: LAYOUT_ORIGIN });
  expect(readdirSync(out).sort()).toEqual(["live-1568.png", "live-800.png"]);
  // A PNG's width is the four bytes at offset 16.
  expect(paths.map((p) => readFileSync(p).readUInt32BE(16))).toEqual([1568, 800]);
});

test("no pill covers its station's name, agent count or another pill, at 380px and full room width", async ({ page }) => {
  const measure = async () => {
    const result = await page.evaluate(() => {
      const hits = (a: DOMRect, b: DOMRect) =>
        a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      const problems: string[] = [];
      let stations = 0;
      let pills = 0;
      for (const room of document.querySelectorAll<HTMLElement>('[data-testid="live-room"]')) {
        for (const station of room.querySelectorAll<HTMLElement>('[data-testid="station"]')) {
          stations += 1;
          const name = station.querySelector<HTMLElement>('[data-testid="station-name"]')!.getBoundingClientRect();
          const agents = station.querySelector<HTMLElement>('[data-testid="station-agents"]')!.getBoundingClientRect();
          const list = [...station.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')].map((el) => ({
            id: el.getAttribute("data-ticket") ?? "?",
            box: el.getBoundingClientRect(),
          }));
          pills += list.length;
          for (const p of list) {
            if (hits(p.box, name)) problems.push(`${p.id} covers the name of ${station.getAttribute("data-stage")}`);
            if (hits(p.box, agents)) problems.push(`${p.id} covers the agent count of ${station.getAttribute("data-stage")}`);
          }
          for (let i = 0; i < list.length; i += 1) {
            for (let j = i + 1; j < list.length; j += 1) {
              if (hits(list[i]!.box, list[j]!.box)) problems.push(`${list[i]!.id} overlaps ${list[j]!.id}`);
            }
          }
        }
      }
      return { problems, stations, pills };
    });
    expect(result.problems).toEqual([]);
    expect(result.stations).toBeGreaterThan(0);
    expect(result.pills).toBeGreaterThan(0);
  };

  for (const width of [420, 1568]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    await page.getByTestId("live-room").nth(2).waitFor({ timeout: 120_000 });
    const widths = await page.getByTestId("live-room").evaluateAll((els) =>
      els.map((el) => el.getBoundingClientRect().width),
    );
    const card = widths.reduce((a, b) => Math.min(a, b));
    expect(card).toBeGreaterThanOrEqual(380);
    await measure();
  }

  // Full room width: open the first room alone.
  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const first = page.getByTestId("live-room").first();
  await first.waitFor({ timeout: 120_000 });
  await first.getByRole("button", { name: "Core Platform", exact: true }).click();
  await page.getByTestId("live-room").nth(0).waitFor({ timeout: 120_000 });
  await measure();
});

test("no text inside a pill crosses its rounded outline at 380px and full room width", async ({ page }) => {
  const measure = async () => {
    const result = await page.evaluate(() => {
      const insideRounded = (
        x: number,
        y: number,
        left: number,
        top: number,
        right: number,
        bottom: number,
        radii: { tl: number; tr: number; br: number; bl: number },
      ) => {
        if (x < left || x > right || y < top || y > bottom) return false;
        const inCorner = (cx: number, cy: number, r: number, xMin: number, xMax: number, yMin: number, yMax: number) => {
          if (x < xMin || x > xMax || y < yMin || y > yMax) return true;
          return (x - cx) ** 2 + (y - cy) ** 2 <= r ** 2 + 0.01;
        };
        return (
          inCorner(left + radii.tl, top + radii.tl, radii.tl, left, left + radii.tl, top, top + radii.tl) &&
          inCorner(right - radii.tr, top + radii.tr, radii.tr, right - radii.tr, right, top, top + radii.tr) &&
          inCorner(right - radii.br, bottom - radii.br, radii.br, right - radii.br, right, bottom - radii.br, bottom) &&
          inCorner(left + radii.bl, bottom - radii.bl, radii.bl, left, left + radii.bl, bottom - radii.bl, bottom)
        );
      };
      const parseRadius = (value: string, size: number) => {
        const n = Number.parseFloat(value);
        return Number.isFinite(n) ? Math.min(n, size / 2) : 0;
      };
      const problems: string[] = [];
      let pills = 0;
      let reviewPills = 0;
      for (const pill of document.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')) {
        pills += 1;
        if (pill.closest<HTMLElement>('[data-testid="station"]')?.getAttribute("data-stage") === "review") reviewPills += 1;
        const id = pill.getAttribute("data-ticket") ?? "?";
        const r = pill.getBoundingClientRect();
        const cs = getComputedStyle(pill);
        const border = parseFloat(cs.borderTopWidth) || 0;
        const left = r.left + border;
        const top = r.top + border;
        const right = r.right - border;
        const bottom = r.bottom - border;
        const width = right - left;
        const height = bottom - top;
        const inset = (value: string, size: number) => Math.max(0, parseRadius(value, size) - border);
        const radii = {
          tl: inset(cs.borderTopLeftRadius, Math.min(width, height)),
          tr: inset(cs.borderTopRightRadius, Math.min(width, height)),
          br: inset(cs.borderBottomRightRadius, Math.min(width, height)),
          bl: inset(cs.borderBottomLeftRadius, Math.min(width, height)),
        };
        const walker = document.createTreeWalker(pill, NodeFilter.SHOW_TEXT);
        let node: Node | null;
        while ((node = walker.nextNode())) {
          const text = node.nodeValue?.trim() ?? "";
          const parent = node.parentElement;
          if (!text || !parent) continue;
          if (parent.closest('[data-testid="ticket-status"], .sr-only')) continue;
          const range = document.createRange();
          range.selectNodeContents(node);
          for (const tr of range.getClientRects()) {
            if (tr.width <= 0 || tr.height <= 0) continue;
            for (const [x, y] of [
              [tr.left, tr.top],
              [tr.right, tr.top],
              [tr.right, tr.bottom],
              [tr.left, tr.bottom],
            ] as const) {
              if (!insideRounded(x, y, left, top, right, bottom, radii)) {
                const chip = pill.querySelector('[data-testid="ticket-chip-bounces"]')?.getBoundingClientRect();
                const station = pill.closest('[data-testid="station"]')?.getBoundingClientRect().width ?? 0;
                const box = (b: DOMRect) =>
                  `${b.width.toFixed(2)}x${b.height.toFixed(2)} fromRight=${(r.right - b.right).toFixed(2)} fromTop=${(b.top - r.top).toFixed(2)}`;
                problems.push(
                  `${id}: "${text}" crosses the pill outline` +
                  ` pill=${r.width.toFixed(2)}x${r.height.toFixed(2)} pad=${cs.paddingTop}/${cs.paddingRight}` +
                  ` radius=${cs.borderTopRightRadius} station=${station.toFixed(1)}` +
                  ` chip=${chip ? box(chip) : "none"} text=${box(tr)} font=${getComputedStyle(parent).fontFamily}`,
                );
                break;
              }
            }
          }
        }
      }
      return { problems, pills, reviewPills };
    });
    expect(result.problems).toEqual([]);
    expect(result.pills).toBeGreaterThan(0);
    expect(result.reviewPills).toBeGreaterThan(0);
  };

  await page.setViewportSize({ width: 420, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  await page.getByTestId("live-room").nth(2).waitFor({ timeout: 120_000 });
  const widths = await page.getByTestId("live-room").evaluateAll((els) =>
    els.map((el) => el.getBoundingClientRect().width),
  );
  expect(Math.min(...widths)).toBeGreaterThanOrEqual(380);
  await page.evaluate(() => document.fonts.ready);

  // GRPH-3621 failed with the original fixture, which loaded only index.css.
  // Use the same system stacks even when the app's web fonts are available.
  const fallback = await page.addStyleTag({
    content: ":root { --font-sans: system-ui, sans-serif; --font-mono: ui-monospace, monospace; }",
  });
  await expect(page.getByTestId("ticket-chip-bounces").first()).toHaveCSS("font-family", "ui-monospace, monospace");
  await measure();
  await fallback.evaluate((style) => style.remove());
  await measure();

  // Check a taller text box even on machines with a short system font. Raise the
  // ascent of the loaded Plex face on the bounce chips and verify the change.
  const plexHeight = await page.evaluate(() => {
    const chip = document.querySelector('[data-ticket="CORE-1030"] [data-testid="ticket-chip-bounces"]');
    const node = [...(chip?.childNodes ?? [])].find((n) => (n.nodeValue ?? "").trim() === "2");
    const range = document.createRange();
    range.selectNodeContents(node!);
    return [...range.getClientRects()].find((b) => b.height > 0)?.height ?? 0;
  });
  const tall = await page.evaluate(async () => {
    const names = performance.getEntriesByType("resource").map((e) => e.name);
    const srcUrl = names.find((n) => n.includes("ibm-plex-mono-latin-400-normal") && n.includes(".woff2"));
    if (!srcUrl) return { loaded: false, height: 0, files: names.filter((n) => n.includes("woff")).slice(0, 6) };
    const style = document.createElement("style");
    style.textContent = `@font-face{font-family:"Tall Fallback";src:url("${srcUrl}") format("woff2");font-weight:400;font-style:normal;font-display:block;ascent-override:110%;descent-override:35%;line-gap-override:0%;}`;
    document.head.appendChild(style);
    for (const el of document.querySelectorAll<HTMLElement>('[data-testid="ticket-chip-bounces"]')) {
      el.style.fontFamily = '"Tall Fallback", ui-monospace, monospace';
    }
    await document.fonts.load('400 8.5px "Tall Fallback"');
    const chip = document.querySelector('[data-ticket="CORE-1030"] [data-testid="ticket-chip-bounces"]');
    const node = [...(chip?.childNodes ?? [])].find((n) => (n.nodeValue ?? "").trim() === "2");
    const range = document.createRange();
    range.selectNodeContents(node!);
    const height = [...range.getClientRects()].find((b) => b.height > 0)?.height ?? 0;
    return { loaded: document.fonts.check('400 8.5px "Tall Fallback"'), height };
  });
  expect(tall.loaded, JSON.stringify(tall)).toBe(true);
  expect(tall.height, `taller face did not grow the "2" (plex ${plexHeight}, tall ${tall.height})`).toBeGreaterThan(plexHeight);
  await measure();

  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const first = page.getByTestId("live-room").first();
  await first.waitFor({ timeout: 120_000 });
  await first.getByRole("button", { name: "Core Platform", exact: true }).click();
  await page.getByTestId("live-room").nth(0).waitFor({ timeout: 120_000 });
  await page.evaluate(() => document.fonts.ready);
  await measure();
});

test("a pill with a face and a nine-character id is one line tall at 380px and full room width", async ({ page }) => {
  const measure = async () => {
    const count = page.locator('[data-testid="room-ticket"][data-ticket="CORE-1030"]').getByTestId("ticket-chip-bounces");
    await expect(count).toBeVisible();
    await expect(count).toHaveText("↺2 bounces");
    await page.evaluate(() => document.fonts.ready);
    const result = await page.evaluate(() => {
      const problems: string[] = [];
      let measured = 0;
      for (const pill of document.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')) {
        const stage = pill.closest<HTMLElement>('[data-testid="station"]')?.getAttribute("data-stage");
        if (stage === "review") continue;
        const idEl = pill.querySelector<HTMLElement>('[data-testid="ticket-chip-id"]');
        const face = pill.querySelector<HTMLElement>('[data-testid="agent-face"]');
        const id = idEl?.textContent?.trim() ?? "";
        if (!idEl || !face || id.length !== 9) continue;
        measured += 1;
        const pr = pill.getBoundingClientRect();
        const ir = idEl.getBoundingClientRect();
        const fr = face.getBoundingClientRect();
        const cs = getComputedStyle(pill);
        const oneLine =
          Math.max(ir.height, fr.height) +
          parseFloat(cs.paddingTop) +
          parseFloat(cs.paddingBottom) +
          parseFloat(cs.borderTopWidth) +
          parseFloat(cs.borderBottomWidth) +
          2;
        if (pr.height > oneLine) problems.push(`${id}: ${pr.height.toFixed(1)}px tall, one line is ${oneLine.toFixed(1)}px`);
        const idCenter = (ir.top + ir.bottom) / 2;
        if (Math.abs(idCenter - (fr.top + fr.bottom) / 2) > 2) {
          problems.push(`${id}: face and id are not on one line`);
        }
        const bounces = pill.querySelector('[data-testid="ticket-chip-bounces"]')?.getBoundingClientRect();
        if (bounces && (bounces.left < ir.right || Math.abs(idCenter - (bounces.top + bounces.bottom) / 2) > 2)) {
          problems.push(`${id}: bounce count is not beside the id`);
        }
      }
      return { problems, measured };
    });
    expect(result.problems).toEqual([]);
    expect(result.measured).toBeGreaterThan(0);
  };

  await page.setViewportSize({ width: 420, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  await page.getByTestId("live-room").nth(2).waitFor({ timeout: 120_000 });
  await measure();

  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const first = page.getByTestId("live-room").first();
  await first.waitFor({ timeout: 120_000 });
  await first.getByRole("button", { name: "Core Platform", exact: true }).click();
  await page.getByTestId("live-room").nth(0).waitFor({ timeout: 120_000 });
  await measure();
});

test("each pill row is centred in its station at 380px and full room width", async ({ page }) => {
  const measure = async () => {
    const result = await page.evaluate(() => {
      const problems: string[] = [];
      let rows = 0;
      for (const station of document.querySelectorAll<HTMLElement>('[data-testid="station"]')) {
        const stage = station.getAttribute("data-stage") ?? "?";
        const items = [
          ...station.querySelectorAll<HTMLElement>(
            '[data-testid="room-ticket"], [data-testid="station-more"]',
          ),
        ];
        if (items.length === 0) continue;
        const groups = new Map<number, HTMLElement[]>();
        for (const el of items) {
          const top = Math.round(el.getBoundingClientRect().top);
          const key = [...groups.keys()].find((k) => Math.abs(k - top) <= 2) ?? top;
          groups.set(key, [...(groups.get(key) ?? []), el]);
        }
        const sr = station.getBoundingClientRect();
        for (const group of groups.values()) {
          rows += 1;
          const left = Math.min(...group.map((el) => el.getBoundingClientRect().left));
          const right = Math.max(...group.map((el) => el.getBoundingClientRect().right));
          const leftGap = left - sr.left;
          const rightGap = sr.right - right;
          const ids = group
            .map((el) => el.getAttribute("data-ticket") ?? el.textContent?.trim() ?? "?")
            .join(",");
          // A left-aligned row leaves the free space on the right. Centred, the two gaps match.
          if (rightGap - leftGap > 4) {
            problems.push(
              `${stage} ${ids}: left gap ${leftGap.toFixed(1)}px, right gap ${rightGap.toFixed(1)}px`,
            );
          }
        }
      }
      return { problems, rows };
    });
    expect(result.problems).toEqual([]);
    expect(result.rows).toBeGreaterThan(0);
  };

  await page.setViewportSize({ width: 420, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  await page.getByTestId("live-room").nth(2).waitFor({ timeout: 120_000 });
  await measure();

  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const first = page.getByTestId("live-room").first();
  await first.waitFor({ timeout: 120_000 });
  await first.getByRole("button", { name: "Core Platform", exact: true }).click();
  await page.getByTestId("live-room").nth(0).waitFor({ timeout: 120_000 });
  await measure();
});

test("a pill's state word is visible on keyboard focus", async ({ page }) => {
  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const pill = page.getByTestId("live-room").nth(2).getByTestId("room-ticket").first();
  await pill.waitFor({ timeout: 120_000 });
  await pill.focus();
  const word = pill.getByTestId("ticket-status");
  await expect(word).toBeVisible();
  const box = await word.boundingBox();
  expect(box?.width ?? 0).toBeGreaterThan(4);
  expect(box?.height ?? 0).toBeGreaterThan(4);
});

for (const missing of [false, true]) {
  const label = missing ? "Done not reported" : "Done 4";
  test(`${label} clears Learn and its pills on the 380px Core card`, async ({ page }) => {
    await page.setViewportSize({ width: 420, height: 900 });
    if (missing) {
      // The fixture serves reads in memory. Omit the field before the app reads Core.
      await page.route("**/liveFixture.ts*", async (route) => {
        const response = await route.fetch({ headers: fetchHeaders(route.request().headers()) });
        const source = await response.text();
        await route.fulfill({ response, body: `${source}\ndelete CORE.board.done_today;` });
      });
    }
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    const core = page.locator('[data-testid="live-room"][data-project="core"]');
    await expect(core.getByTestId("walkway-done")).toHaveText(`◀ ${label}`);
    await page.evaluate(() => document.fonts.ready);
    const bounds = await core.evaluate((room) => {
      const learn = room.querySelector('[data-testid="station"][data-stage="learn"]')!;
      const done = room.querySelector('[data-testid="walkway-done"]')!;
      return {
        width: room.getBoundingClientRect().width,
        right: done.getBoundingClientRect().right,
        learn: learn.getBoundingClientRect().left,
        pills: [...learn.querySelectorAll('[data-testid="room-ticket"]')].map(
          (pill) => pill.getBoundingClientRect().left,
        ),
        overflow: done.scrollWidth - done.clientWidth,
      };
    });
    expect(bounds.width).toBe(380);
    expect(bounds.pills.length).toBeGreaterThan(0);
    expect.soft(bounds.right).toBeLessThanOrEqual(bounds.learn);
    for (const left of bounds.pills) expect.soft(bounds.right).toBeLessThanOrEqual(left);
    expect(bounds.overflow).toBeLessThanOrEqual(0);
  });
}

test("the dashed walkway runs from In through all seven stations to Done at 380px and full width", async ({ page }) => {
  const problems = async () =>
    page.evaluate(() => {
      const out: string[] = [];
      const rooms = [...document.querySelectorAll<HTMLElement>('[data-testid="live-room"]')];
      for (const room of rooms) {
        const name = room.getAttribute("data-project") ?? "?";
        const wrap = room.querySelector<HTMLElement>('[data-testid="stations"] > div');
        const svg = wrap?.querySelector<SVGSVGElement>('svg[data-testid="walkway-path"]');
        const path = svg?.querySelector("path");
        if (!wrap || !svg || !path) {
          out.push(`${name}: no walkway path`);
          continue;
        }
        const box = svg.getBoundingClientRect();
        const rect = (stage: string) => {
          const el = wrap.querySelector<HTMLElement>(`[data-testid="station"][data-stage="${stage}"]`);
          if (!el) return null;
          const r = el.getBoundingClientRect();
          const left = r.left - box.left;
          const top = r.top - box.top;
          return { left, right: left + r.width, top, bottom: top + r.height, cy: top + r.height / 2 };
        };
        const spec = rect("spec")!;
        const plan = rect("plan")!;
        const build = rect("build")!;
        const review = rect("review")!;
        const merge = rect("merge")!;
        const release = rect("release")!;
        const learn = rect("learn")!;
        const level = (rows: ReturnType<typeof rect>[], label: string) => {
          const first = rows[0]!;
          if (rows.some((s) => Math.abs(s!.top - first.top) > 1 || Math.abs(s!.bottom - first.bottom) > 1)) {
            out.push(`${name}: ${label} stations are not level`);
          }
        };
        level([spec, plan, build, review], "top row");
        level([merge, release, learn], "bottom row");
        const segs = [...(path.getAttribute("d") ?? "").matchAll(/M ([\d.-]+) ([\d.-]+) L ([\d.-]+) ([\d.-]+)/g)].map(
          (m) => ({ x1: Number(m[1]), y1: Number(m[2]), x2: Number(m[3]), y2: Number(m[4]) }),
        );
        const near = (a: number, b: number) => Math.abs(a - b) <= 2;
        const seg = (ax: number, ay: number, bx: number, by: number) =>
          segs.some(
            (s) =>
              (near(s.x1, ax) && near(s.y1, ay) && near(s.x2, bx) && near(s.y2, by)) ||
              (near(s.x2, ax) && near(s.y2, ay) && near(s.x1, bx) && near(s.y1, by)),
          );
        if (
          !segs.some(
            (s) =>
              (near(s.x1, spec.left) && near(s.y1, spec.cy) && s.x2 <= spec.left + 1) ||
              (near(s.x2, spec.left) && near(s.y2, spec.cy) && s.x1 <= spec.left + 1),
          )
        ) {
          out.push(`${name}: In does not join Spec`);
        }
        if (!seg(spec.right, spec.cy, plan.left, plan.cy)) out.push(`${name}: Spec does not join Plan`);
        if (!seg(plan.right, plan.cy, build.left, build.cy)) out.push(`${name}: Plan does not join Build`);
        if (!seg(build.right, build.cy, review.left, review.cy)) out.push(`${name}: Build does not join Review`);
        const bend = segs.find(
          (s) =>
            near(s.x1, s.x2) &&
            near(s.y1, review.bottom) &&
            near(s.y2, merge.cy) &&
            s.x1 >= review.left - 1 &&
            s.x1 <= review.right + 1,
        );
        if (!bend) {
          out.push(`${name}: Review does not bend down to Merge`);
        } else if (!seg(bend.x1, merge.cy, merge.right, merge.cy)) {
          out.push(`${name}: the right bend does not join Merge`);
        }
        if (!seg(merge.left, merge.cy, release.right, release.cy)) out.push(`${name}: Merge does not join Release`);
        if (!seg(release.left, release.cy, learn.right, learn.cy)) out.push(`${name}: Release does not join Learn`);
        if (
          !segs.some(
            (s) =>
              (near(s.x1, learn.left) && near(s.y1, learn.cy) && s.x2 <= 1) ||
              (near(s.x2, learn.left) && near(s.y2, learn.cy) && s.x1 <= 1),
          )
        ) {
          out.push(`${name}: Learn does not exit to Done`);
        }
        if (!wrap.querySelector('[data-testid="walkway-in"]')) out.push(`${name}: no In label`);
        if (!wrap.querySelector('[data-testid="walkway-done"]')) out.push(`${name}: no Done label`);
      }
      return out;
    });

  for (const width of [420, 1568]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    await page.getByTestId("live-room").nth(2).waitFor({ timeout: 120_000 });
    await expect.poll(problems, { timeout: 5_000 }).toEqual([]);
  }

  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const first = page.getByTestId("live-room").first();
  await first.waitFor({ timeout: 120_000 });
  await first.getByRole("button", { name: "Core Platform", exact: true }).click();
  await page.getByTestId("live-room").nth(0).waitFor({ timeout: 120_000 });
  await expect.poll(problems, { timeout: 5_000 }).toEqual([]);
});

for (const { from, to, rowChange } of [
  { from: "spec", to: "review", rowChange: false },
  { from: "review", to: "merge", rowChange: true },
]) {
  test(`a moved ticket travels from its old station along the walkway (${from} -> ${to}, GRPH-3520)`, async ({ page }) => {
    await page.setViewportSize({ width: 1568, height: 900 });
    await page.addInitScript(
      ({ fromStage, toStage }) => {
        const state = { calls: 0, fromStage, toStage };
        (window as unknown as { __floorPathTest: typeof state }).__floorPathTest = state;
        let actual: ((input: RequestInfo | URL, init?: RequestInit) => Promise<Response>) | null = null;
        Object.defineProperty(window, "fetch", {
          configurable: true,
          get() {
            return async (input: RequestInfo | URL, init?: RequestInit) => {
              const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
              if (!actual) return new Response("{}", { status: 200 });
              const response = await actual(input, init);
              if (!url.includes("/live/rooms")) return response;
              const body = await response.clone().json() as {
                rooms?: {
                  project_id: string;
                  board: { heartbeat_interval_seconds: number };
                  unheld?: { tickets: { id: string; stage: string | null }[]; totals: Record<string, unknown> };
                }[];
              };
              state.calls += 1;
              const core = (body.rooms ?? []).find((r) => r.project_id === "core");
              if (core) {
                core.board.heartbeat_interval_seconds = 1;
                const tickets = core.unheld?.tickets ?? [];
                const ticket = tickets.find((t) => t.id === "CORE-101");
                if (ticket) {
                  ticket.stage = state.calls >= 2 ? state.toStage : state.fromStage;
                  const totals: Record<string, { total: number; backlog: number }> = {};
                  for (const t of tickets) {
                    if (!t.stage) continue;
                    totals[t.stage] = { total: (totals[t.stage]?.total ?? 0) + 1, backlog: 0 };
                  }
                  if (core.unheld) core.unheld.totals = totals;
                }
              }
              return new Response(JSON.stringify(body), { status: response.status, headers: response.headers });
            };
          },
          set(fn: typeof actual) {
            actual = fn;
          },
        });
      },
      { fromStage: from, toStage: to },
    );
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    const selector = '[data-testid="room-ticket"][data-ticket="CORE-101"]';
    const pill = page.locator(selector);
    await pill.waitFor({ timeout: 120_000 });
    const old = await pill.evaluate((el) => {
      const r = el.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    await page.waitForFunction(
      ({ sel, stage }) => {
        const el = document.querySelector(sel);
        return !!el && el.closest('[data-testid="station"]')?.getAttribute("data-stage") === stage;
      },
      { sel: selector, stage: to },
      { timeout: 20_000 },
    );
    await page.evaluate(() => document.fonts.ready);
    const result = await page.evaluate(
      ({ sel, oldPoint, changeRow }) => {
        const el = document.querySelector<HTMLElement>(sel);
        if (!el) return { error: "no pill" };
        const anims = el.getAnimations();
        const pathAnim = anims.find((a) =>
          (a.effect?.getKeyframes?.() ?? []).some((k) => "transform" in k && k.transform !== "none"),
        );
        if (!pathAnim) return { error: "no path animation", durations: anims.map((a) => a.effect?.getTiming().duration) };
        pathAnim.pause();
        const duration = Number(pathAnim.effect?.getTiming().duration);
        const samples: { x: number; y: number }[] = [];
        for (let i = 0; i <= 40; i += 1) {
          pathAnim.currentTime = (duration * i) / 40;
          const r = el.getBoundingClientRect();
          samples.push({ x: r.left + r.width / 2, y: r.top + r.height / 2 });
        }
        const ring = !!el.querySelector('[data-testid="ticket-ring"]');
        const travelling = el.classList.contains("live-travel");
        pathAnim.cancel();
        const finalRect = el.getBoundingClientRect();
        const finalPoint = { x: finalRect.left + finalRect.width / 2, y: finalRect.top + finalRect.height / 2 };
        const centers: Record<string, { x: number; y: number; right: number }> = {};
        for (const s of ["spec", "plan", "build", "review", "merge", "release", "learn"]) {
          const station = document.querySelector<HTMLElement>(
            `[data-testid="live-room"][data-project="core"] [data-testid="station"][data-stage="${s}"]`,
          );
          if (!station) continue;
          const r = station.getBoundingClientRect();
          centers[s] = { x: r.left + r.width / 2, y: r.top + r.height / 2, right: r.right };
        }
        return {
          duration,
          samples,
          ring,
          travelling,
          finalPoint,
          oldPoint,
          changeRow,
          centers,
          startGap: Math.hypot(samples[0]!.x - oldPoint.x, samples[0]!.y - oldPoint.y),
          endGap: Math.hypot(
            samples[samples.length - 1]!.x - finalRect.left - finalRect.width / 2,
            samples[samples.length - 1]!.y - finalRect.top - finalRect.height / 2,
          ),
        };
      },
      { sel: selector, oldPoint: old, changeRow: rowChange },
    );
    expect(result.error).toBeUndefined();
    const r = result as Required<typeof result>;
    expect(r.duration).toBe(1100);
    expect(r.travelling).toBe(true);
    expect(r.ring).toBe(true);
    expect(r.startGap).toBeLessThan(1.5);
    expect(r.endGap).toBeLessThan(1.5);
    const topCy = r.centers.review!.y;
    const bottomCy = r.centers.merge!.y;
    if (!r.changeRow) {
      // A same-row move runs along the top walkway row, not diagonally to the destination.
      const onRow = r.samples.filter((p) => Math.abs(p.y - topCy) < 2.5);
      expect(onRow.length).toBeGreaterThan(10);
    } else {
      // A row change travels down the right bend: it reaches the bottom row on the right
      // side (at or right of Merge), not diagonally straight across the room.
      const across = r.samples.filter((p) => p.y > topCy + 8 && p.y < bottomCy - 8);
      expect(across.length).toBeGreaterThan(0);
      expect(Math.max(...across.map((p) => p.x))).toBeGreaterThanOrEqual(r.centers.merge!.right - 2);
      expect(r.samples.some((p) => Math.abs(p.y - bottomCy) < 2.5)).toBe(true);
    }
    // The next poll clears the travel style and the landing ring.
    await page.waitForFunction(
      (sel) => {
        const el = document.querySelector(sel);
        return !!el && !el.classList.contains("live-travel") && !el.querySelector('[data-testid="ticket-ring"]');
      },
      selector,
      { timeout: 8_000 },
    );
  });
}

test("after three missed polls no element in the room has a running animation (GRPH-3520)", async ({ page }) => {
  await page.setViewportSize({ width: 1568, height: 900 });
  await page.addInitScript(() => {
    const state = { calls: 0 };
    let actual: ((input: RequestInfo | URL, init?: RequestInit) => Promise<Response>) | null = null;
    Object.defineProperty(window, "fetch", {
      configurable: true,
      get() {
        return async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
          if (!actual) return new Response("{}", { status: 200 });
          if (url.includes("/live/rooms")) {
            state.calls += 1;
            if (state.calls >= 2) throw new TypeError("down");
            const response = await actual(input, init);
            const body = await response.clone().json() as { rooms?: { board: { heartbeat_interval_seconds: number } }[] };
            for (const room of body.rooms ?? []) room.board.heartbeat_interval_seconds = 1;
            return new Response(JSON.stringify(body), { status: response.status, headers: response.headers });
          }
          return actual(input, init);
        };
      },
      set(fn: typeof actual) {
        actual = fn;
      },
    });
  });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const core = page.locator('[data-testid="live-room"][data-project="core"]');
  await core.waitFor({ timeout: 120_000 });
  await page.waitForSelector('[data-testid="rooms-not-updating"]', { timeout: 20_000 });
  await expect(core).toHaveClass(/live-stopped/);
  const moving = await core.evaluate((el) => {
    const all = typeof el.getAnimations === "function" ? el.getAnimations({ subtree: true }) : [];
    const running = all.filter((a) => a.playState === "running").length;
    let css = 0;
    for (const node of [el, ...el.querySelectorAll<HTMLElement>("*")]) {
      const cs = getComputedStyle(node);
      if (cs.animationName !== "none" && cs.animationDuration !== "0s") css += 1;
    }
    return { running, css };
  });
  expect(moving).toEqual({ running: 0, css: 0 });
});

/** Hold later room polls until the test has scrolled or hidden a room, then let one through. */
async function armCore104(page: Page) {
  await page.addInitScript(() => {
    const gate = {
      go: false,
      stage: null as string | null,
      armed: false,
      opened: false,
      waiters: [] as (() => void)[],
    };
    (window as unknown as { __core104: typeof gate }).__core104 = gate;
    let actual: ((input: RequestInfo | URL, init?: RequestInit) => Promise<Response>) | null = null;
    Object.defineProperty(window, "fetch", {
      configurable: true,
      get() {
        return async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
          if (!actual) return new Response("{}", { status: 200 });
          const response = await actual(input, init);
          if (!url.includes("/live/rooms")) return response;
          if (gate.armed && !gate.opened) {
            await new Promise<void>((resolve) => {
              gate.waiters.push(resolve);
            });
          }
          if (gate.stage) gate.opened = false;
          const body = await response.clone().json() as {
            rooms?: {
              project_id: string;
              board: { users?: { agents?: { holdings?: { id: string; stage: string | null }[] }[] }[]; heartbeat_interval_seconds: number };
            }[];
          };
          for (const room of body.rooms ?? []) {
            if (room.board) room.board.heartbeat_interval_seconds = gate.go ? 60 : 1;
            if (room.project_id !== "core") continue;
            for (const user of room.board?.users ?? []) {
              for (const agent of user.agents ?? []) {
                for (const holding of agent.holdings ?? []) {
                  if (holding.id === "CORE-104") holding.stage = gate.stage ?? (gate.go ? "build" : "review");
                }
              }
            }
          }
          return new Response(JSON.stringify(body), { status: response.status, headers: response.headers });
        };
      },
      set(fn: typeof actual) {
        actual = fn;
      },
    });
  });
}

async function pillCentre(page: Page) {
  return page.locator('[data-testid="room-ticket"][data-ticket="CORE-104"]').evaluate((el) => {
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  });
}

/** Scroll one scroller by `dy`. The shell and the Live pane can both scroll; moving both shifts the pill by more than `dy`. */
async function scrollPill(page: Page, dy: number) {
  return page.evaluate((amount) => {
    const pill = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]');
    if (!pill) return { delta: 0, room: 0 };
    const before = pill.getBoundingClientRect().top;
    const roomOf = (el: HTMLElement) => Math.max(0, el.scrollHeight - el.clientHeight - el.scrollTop);
    const scrollers: HTMLElement[] = [];
    let el: HTMLElement | null = pill.parentElement;
    while (el) {
      const style = getComputedStyle(el);
      if ((style.overflowY === "auto" || style.overflowY === "scroll") && roomOf(el) > 20) scrollers.push(el);
      el = el.parentElement;
    }
    const doc = (document.scrollingElement || document.documentElement) as HTMLElement;
    if (roomOf(doc) > 20) scrollers.push(doc);
    const pick = scrollers.find((s) => roomOf(s) >= amount) ?? scrollers[0];
    if (!pick) return { delta: 0, room: 0 };
    const room = roomOf(pick);
    if (pick === doc) window.scrollBy(0, amount);
    else pick.scrollTop += amount;
    return { delta: pill.getBoundingClientRect().top - before, room };
  }, dy);
}

async function releaseCore104(page: Page) {
  await page.evaluate(() => {
    const gate = (window as unknown as { __core104: { go: boolean; opened: boolean; waiters: (() => void)[] } }).__core104;
    gate.go = true;
    gate.opened = true;
    for (const resume of gate.waiters) resume();
    gate.waiters.length = 0;
  });
}

for (const width of [1568, 800]) {
  test(`CORE-104 never flashes at its destination before departure at ${width}px (GRPH-3520)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await armCore104(page);
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`);
    const selector = '[data-testid="room-ticket"][data-ticket="CORE-104"]';
    await page.locator(selector).waitFor();
    const trips = [];
    for (let i = 0; i < 5; i++) {
      const to = i % 2 === 0 ? "build" : "merge";
      const frames = await page.evaluate(async ({ selector, to }) => {
        const gate = (window as unknown as {
          __core104: { armed: boolean; opened: boolean; stage: string; waiters: (() => void)[] };
        }).__core104;
        gate.armed = true;
        gate.opened = true;
        gate.stage = to;
        const samples = [];
        // Start before releasing the poll. Waiting for the animation first would miss
        // a frame in the new station before the browser applies the first transform.
        for (const resume of gate.waiters.splice(0)) resume();
        const deadline = performance.now() + 15_000;
        while (performance.now() < deadline) {
          await new Promise(requestAnimationFrame);
          const pill = document.querySelector<HTMLElement>(selector)!;
          if (pill.closest('[data-testid="station"]')?.getAttribute("data-stage") !== to) continue;
          const r = pill.getBoundingClientRect();
          samples.push({ x: r.left + r.width / 2, y: r.top + r.height / 2 });
          if (pill.getAnimations().some((a) => a.playState === "finished")) return samples;
        }
        throw new Error(`CORE-104 did not finish travelling to ${to}`);
      }, { selector, to });
      const destination = frames.at(-1)!;
      const first = frames[0]!;
      trips.push({ to, frames: frames.length, startGap: Math.hypot(first.x - destination.x, first.y - destination.y) });
    }
    expect(trips.filter(({ startGap }) => startGap <= 4), JSON.stringify(trips)).toEqual([]);
  });
}

for (const { width, height } of [
  // At 1568×900 the floor fits. At 640 the pane has only ~128px of room, short of 150.
  { width: 1568, height: 560 },
  { width: 800, height: 900 },
]) {
  test(`Review to Build starts where the pill is after a 150px scroll at ${width}px (GRPH-3520)`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await armCore104(page);
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    const pill = page.locator('[data-testid="room-ticket"][data-ticket="CORE-104"]');
    await pill.waitFor({ timeout: 120_000 });
    await expect(pill.locator("xpath=ancestor::*[@data-testid='station']")).toHaveAttribute("data-stage", "review");
    await page.evaluate(() => {
      (window as unknown as { __core104: { armed: boolean } }).__core104.armed = true;
    });
    const scrolled = await scrollPill(page, 150);
    expect(Math.abs(scrolled.delta + 150), JSON.stringify(scrolled)).toBeLessThan(8);
    const expected = await pillCentre(page);
    await releaseCore104(page);
    await page.waitForFunction(
      () => document.querySelector('[data-testid="room-ticket"][data-ticket="CORE-104"]')
        ?.closest("[data-testid='station']")?.getAttribute("data-stage") === "build",
      { timeout: 15_000 },
    );
    const gap = await page.evaluate(() => {
      const el = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]');
      if (!el) return { error: "no pill" };
      const anim = el.getAnimations().find((a) =>
        (a.effect?.getKeyframes?.() ?? []).some((k) => "transform" in k && String(k.transform).includes("translate")),
      );
      if (!anim) return { error: "no path animation" };
      anim.pause();
      anim.currentTime = 0;
      const r = el.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    expect(gap).not.toHaveProperty("error");
    const start = gap as { x: number; y: number };
    expect(Math.abs(start.x - expected.x)).toBeLessThan(4);
    expect(Math.abs(start.y - expected.y)).toBeLessThan(4);
  });
}

test("Review to Build starts where the pill is after another room is hidden (GRPH-3520)", async ({ page }) => {
  await page.setViewportSize({ width: 1568, height: 900 });
  await armCore104(page);
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const pill = page.locator('[data-testid="room-ticket"][data-ticket="CORE-104"]');
  await pill.waitFor({ timeout: 120_000 });
  await page.evaluate(() => {
    (window as unknown as { __core104: { armed: boolean } }).__core104.armed = true;
  });
  const hide = page.getByRole("button", { name: "Hide Web Console" });
  await hide.scrollIntoViewIfNeeded();
  const before = await pillCentre(page);
  await hide.click();
  const expected = await pillCentre(page);
  expect(Math.abs(expected.x - before.x)).toBeGreaterThan(4);
  await releaseCore104(page);
  await page.waitForFunction(
    () => document.querySelector('[data-testid="room-ticket"][data-ticket="CORE-104"]')
      ?.closest("[data-testid='station']")?.getAttribute("data-stage") === "build",
    { timeout: 15_000 },
  );
  const start = await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]');
    if (!el) return null;
    const anim = el.getAnimations().find((a) =>
      (a.effect?.getKeyframes?.() ?? []).some((k) => "transform" in k && String(k.transform).includes("translate")),
    );
    if (!anim) return null;
    anim.pause();
    anim.currentTime = 0;
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  });
  expect(start).not.toBeNull();
  expect(Math.abs(start!.x - expected.x)).toBeLessThan(4);
  expect(Math.abs(start!.y - expected.y)).toBeLessThan(4);
});

test("clicking another ticket does not restart or replay a trip (GRPH-3520)", async ({ page }) => {
  await page.setViewportSize({ width: 1568, height: 900 });
  await armCore104(page);
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const pill = page.locator('[data-testid="room-ticket"][data-ticket="CORE-104"]');
  await pill.waitFor({ timeout: 120_000 });
  await page.evaluate(() => {
    (window as unknown as { __core104: { armed: boolean } }).__core104.armed = true;
  });
  await releaseCore104(page);
  await page.waitForFunction(
    () => document.querySelector('[data-testid="room-ticket"][data-ticket="CORE-104"]')
      ?.closest("[data-testid='station']")?.getAttribute("data-stage") === "build",
    { timeout: 15_000 },
  );
  const changedAt = Date.now();
  const origin = await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]');
    if (!el) return null;
    const anim = el.getAnimations().find((a) =>
      (a.effect?.getKeyframes?.() ?? []).some((k) => "transform" in k && String(k.transform).includes("translate")),
    );
    if (!anim) return null;
    const at = Number(anim.currentTime);
    anim.pause();
    anim.currentTime = 0;
    const r = el.getBoundingClientRect();
    const start = { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    anim.currentTime = at;
    anim.play();
    return start;
  });
  expect(origin).not.toBeNull();
  await page.waitForFunction(
    () => {
      const el = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]');
      const anim = el?.getAnimations().find((a) =>
        (a.effect?.getKeyframes?.() ?? []).some((k) => "transform" in k && String(k.transform).includes("translate")),
      );
      return !!anim && Number(anim.currentTime) >= 500;
    },
    { timeout: 5_000 },
  );
  const mid = await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]')!;
    const anim = el.getAnimations().find((a) =>
      (a.effect?.getKeyframes?.() ?? []).some((k) => "transform" in k && String(k.transform).includes("translate")),
    );
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2, t: Number(anim?.currentTime ?? 0) };
  });
  await page.locator('[data-testid="live-room"][data-project="core"]').getByRole("button", { name: "Filter the stream to CORE-101" }).click();
  const afterClick = await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]')!;
    const anim = el.getAnimations().find((a) =>
      (a.effect?.getKeyframes?.() ?? []).some((k) => "transform" in k && String(k.transform).includes("translate")),
    );
    const r = el.getBoundingClientRect();
    return {
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
      t: Number(anim?.currentTime ?? -1),
      state: anim?.playState ?? "missing",
    };
  });
  const toStart = Math.hypot(afterClick.x - origin!.x, afterClick.y - origin!.y);
  const toMid = Math.hypot(afterClick.x - mid.x, afterClick.y - mid.y);
  expect(afterClick.t).toBeGreaterThan(400);
  expect(toStart).toBeGreaterThan(toMid);
  const waitMs = Math.max(0, 1400 - (Date.now() - changedAt));
  if (waitMs > 0) await page.waitForTimeout(waitMs);
  await page.locator('[data-testid="live-room"][data-project="core"]').getByRole("button", { name: "Filter the stream to CORE-102" }).click();
  const replayed = await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="room-ticket"][data-ticket="CORE-104"]');
    if (!el) return 1;
    return el.getAnimations().filter((a) => {
      const frames = a.effect?.getKeyframes?.() ?? [];
      const path = frames.some((k) => "transform" in k && String(k.transform).includes("translate"));
      return path && a.playState === "running" && Number(a.currentTime) < 300;
    }).length;
  });
  expect(replayed).toBe(0);
});

test("PRD lanes: neighbouring stage tickets do not overlap at a 380px room (GRPH-3521)", async ({ page }) => {
  await page.setViewportSize({ width: 420, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const core = page.locator('[data-testid="live-room"][data-project="core"]');
  await core.waitFor({ timeout: 120_000 });
  const widths = await page.getByTestId("live-room").evaluateAll((els) =>
    els.map((el) => el.getBoundingClientRect().width),
  );
  expect(Math.min(...widths)).toBeGreaterThanOrEqual(380);
  await core.getByRole("button", { name: "PRDs and maintenance" }).click();
  await expect(core.getByTestId("room-prd").first()).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  const result = await page.evaluate(() => {
    const hits = (a: DOMRect, b: DOMRect) =>
      a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
    const problems: string[] = [];
    let pills = 0;
    let neighbouring = 0;
    for (const room of document.querySelectorAll<HTMLElement>('[data-testid="live-room"]')) {
      for (const lane of room.querySelectorAll<HTMLElement>('[data-testid="room-prd"]')) {
        const laneKey = lane.getAttribute("data-prd") ?? "?";
        for (const cellEl of lane.querySelectorAll<HTMLElement>('[data-testid="lane-stage"]')) {
          const cellRect = cellEl.getBoundingClientRect();
          for (const el of cellEl.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')) {
            const b = el.getBoundingClientRect();
            if (b.left < cellRect.left - 0.5 || b.right > cellRect.right + 0.5) {
              problems.push(`${laneKey} ${el.getAttribute("data-ticket") ?? "?"} leaves its ${cellEl.getAttribute("data-stage") ?? "?"} column`);
            }
          }
        }
        const list = [...lane.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')].map((el) => ({
          id: el.getAttribute("data-ticket") ?? "?",
          stage: el.closest<HTMLElement>('[data-testid="lane-stage"]')?.getAttribute("data-stage") ?? "?",
          box: el.getBoundingClientRect(),
        }));
        pills += list.length;
        for (let i = 0; i < list.length; i += 1) {
          for (let j = i + 1; j < list.length; j += 1) {
            if (list[i]!.stage !== list[j]!.stage) neighbouring += 1;
            if (hits(list[i]!.box, list[j]!.box)) {
              problems.push(`${laneKey} ${list[i]!.id} overlaps ${list[j]!.id}`);
            }
          }
        }
      }
    }
    return { problems, pills, neighbouring };
  });
  expect(result.problems).toEqual([]);
  expect(result.pills).toBeGreaterThan(0);
  expect(result.neighbouring).toBeGreaterThan(0);
});

test("PRD lanes draw the grid, a dashed belt per lane and seven dashed column lines at 380px and full width (GRPH-3521)", async ({ page }) => {
  const measure = () =>
    page.evaluate(() => {
      const hits = (a: DOMRect, b: DOMRect) =>
        a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      const problems: string[] = [];
      let lanes = 0;
      for (const root of document.querySelectorAll<HTMLElement>('[data-testid="prd-lanes"]')) {
        if (!root.className.includes("live-floor-grid")) problems.push("lanes are off the floor grid");
        if (getComputedStyle(root).backgroundImage === "none") problems.push("grid background is not drawn");
        const lines = [...root.querySelectorAll<HTMLElement>('[data-testid="lane-column-line"]')];
        if (lines.length !== 7) problems.push(`${lines.length} column lines, expected 7`);
        for (const line of lines) {
          const r = line.getBoundingClientRect();
          if (getComputedStyle(line).borderLeftStyle !== "dashed") problems.push("column line is not dashed");
          if (r.height < 20) problems.push(`column line is ${r.height.toFixed(1)}px tall`);
        }
        for (const lane of root.querySelectorAll<HTMLElement>('[data-testid="room-prd"]')) {
          lanes += 1;
          const key = lane.getAttribute("data-prd") ?? "?";
          const beltEl = lane.querySelector<HTMLElement>('[data-testid="lane-belt"]');
          if (!beltEl) {
            problems.push(`${key}: no lane belt`);
            continue;
          }
          const belt = beltEl.getBoundingClientRect();
          if (getComputedStyle(beltEl).borderTopStyle !== "dashed") problems.push(`${key}: lane belt is not dashed`);
          if (belt.width < 20 || belt.height < 1) problems.push(`${key}: lane belt is not drawn`);
          for (const pill of lane.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')) {
            const walker = document.createTreeWalker(pill, NodeFilter.SHOW_TEXT);
            let node: Node | null;
            while ((node = walker.nextNode())) {
              const parent = node.parentElement;
              if (!node.nodeValue?.trim() || !parent) continue;
              if (parent.closest('[data-testid="ticket-status"], .sr-only')) continue;
              const range = document.createRange();
              range.selectNodeContents(node);
              for (const tr of range.getClientRects()) {
                if (tr.width <= 0 || tr.height <= 0) continue;
                if (hits(tr, belt)) problems.push(`${key}: lane belt crosses pill text`);
                for (const line of lines) {
                  if (hits(tr, line.getBoundingClientRect())) problems.push(`${key}: column line crosses pill text`);
                }
              }
            }
          }
        }
      }
      return { problems, lanes };
    });

  await page.setViewportSize({ width: 420, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const core = page.locator('[data-testid="live-room"][data-project="core"]');
  await core.waitFor({ timeout: 120_000 });
  await core.getByRole("button", { name: "PRDs and maintenance" }).click();
  await core.getByTestId("room-prd").first().waitFor();
  await page.evaluate(() => document.fonts.ready);
  const small = await measure();
  expect(small.problems).toEqual([]);
  expect(small.lanes).toBeGreaterThan(0);

  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  const first = page.getByTestId("live-room").first();
  await first.waitFor({ timeout: 120_000 });
  await first.getByRole("button", { name: "Core Platform", exact: true }).click();
  const full = page.getByTestId("live-room").nth(0);
  await full.getByRole("button", { name: "PRDs and maintenance" }).click();
  await full.getByTestId("room-prd").first().waitFor();
  await page.evaluate(() => document.fonts.ready);
  const wide = await measure();
  expect(wide.problems).toEqual([]);
  expect(wide.lanes).toBeGreaterThan(0);
});

test("PRD lanes keep long ticket ids inside their columns at a 380px room (GRPH-3521)", async ({ page }) => {
  // Chromium serves the transformed module from cache on the second length. The bounce
  // measured both CORE-10000 and one more digit, so each load has to see its own ids.
  const client = await page.context().newCDPSession(page);
  await client.send("Network.setCacheDisabled", { cacheDisabled: true });

  const lengths = [
    ["CORE-10000", "CORE-10001", "CORE-10002"],
    ["CORE-100000", "CORE-100001", "CORE-100002"],
  ] as const;

  for (const [plan, build, review] of lengths) {
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await page.route("**/*liveFixture*", async (route) => {
      const response = await route.fetch();
      const body = (await response.text())
        .replaceAll("CORE-1030", build)
        .replaceAll("CORE-104", review)
        .replaceAll("CORE-102", plan);
      await route.fulfill({ response, body });
    });
    await page.setViewportSize({ width: 420, height: 900 });
    await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
    const core = page.locator('[data-testid="live-room"][data-project="core"]');
    await core.waitFor({ timeout: 120_000 });
    const widths = await page.getByTestId("live-room").evaluateAll((els) =>
      els.map((el) => el.getBoundingClientRect().width),
    );
    expect(Math.min(...widths)).toBeGreaterThanOrEqual(380);
    await core.getByRole("button", { name: "PRDs and maintenance" }).click();
    await expect(core.locator(`[data-ticket="${plan}"]`)).toBeVisible();
    await expect(core.locator(`[data-ticket="${build}"]`)).toBeVisible();
    await expect(core.locator(`[data-ticket="${review}"]`)).toBeVisible();
    await page.evaluate(() => document.fonts.ready);

    const result = await page.evaluate(() => {
      const hits = (a: DOMRect, b: DOMRect) =>
        a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      const insideRounded = (
        x: number, y: number, left: number, top: number, right: number, bottom: number,
        radii: { tl: number; tr: number; br: number; bl: number },
      ) => {
        if (x < left || x > right || y < top || y > bottom) return false;
        const inCorner = (cx: number, cy: number, r: number, xMin: number, xMax: number, yMin: number, yMax: number) => {
          if (x < xMin || x > xMax || y < yMin || y > yMax) return true;
          return (x - cx) ** 2 + (y - cy) ** 2 <= r ** 2 + 0.01;
        };
        return (
          inCorner(left + radii.tl, top + radii.tl, radii.tl, left, left + radii.tl, top, top + radii.tl) &&
          inCorner(right - radii.tr, top + radii.tr, radii.tr, right - radii.tr, right, top, top + radii.tr) &&
          inCorner(right - radii.br, bottom - radii.br, radii.br, right - radii.br, right, bottom - radii.br, bottom) &&
          inCorner(left + radii.bl, bottom - radii.bl, radii.bl, left, left + radii.bl, bottom - radii.bl, bottom)
        );
      };
      const parseRadius = (value: string, size: number) => {
        const n = Number.parseFloat(value);
        return Number.isFinite(n) ? Math.min(n, size / 2) : 0;
      };
      const problems: string[] = [];
      const room = document.querySelector<HTMLElement>('[data-testid="live-room"][data-project="core"]');
      const root = room?.querySelector<HTMLElement>('[data-testid="prd-lanes"]');
      if (!room || !root) return { problems: ["core PRD lanes are not open"] };
      const lines = [...root.querySelectorAll<HTMLElement>('[data-testid="lane-column-line"]')];
      if (lines.length !== 7) problems.push(`${lines.length} column lines, expected 7`);
      const seen: { id: string; rects: DOMRect[] }[] = [];
      for (const pill of room.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')) {
        const id = pill.getAttribute("data-ticket") ?? "?";
        const title = pill.getAttribute("title") ?? "";
        const name = pill.getAttribute("aria-label") ?? pill.textContent ?? "";
        if (!title.includes(id)) problems.push(`${id}: tooltip omits the full id`);
        if (!name.includes(id)) problems.push(`${id}: accessible name omits the full id`);
        const chip = pill.querySelector<HTMLElement>('[data-testid="ticket-chip-id"]');
        if (chip?.textContent?.trim() !== id) problems.push(`${id}: visible id is "${chip?.textContent}"`);
        const cell = pill.closest<HTMLElement>('[data-testid="lane-stage"]');
        const cellRect = cell?.getBoundingClientRect();
        const pr = pill.getBoundingClientRect();
        const cs = getComputedStyle(pill);
        const border = parseFloat(cs.borderTopWidth) || 0;
        const left = pr.left + border;
        const top = pr.top + border;
        const right = pr.right - border;
        const bottom = pr.bottom - border;
        const width = right - left;
        const height = bottom - top;
        const inset = (value: string, size: number) => Math.max(0, parseRadius(value, size) - border);
        const radii = {
          tl: inset(cs.borderTopLeftRadius, Math.min(width, height)),
          tr: inset(cs.borderTopRightRadius, Math.min(width, height)),
          br: inset(cs.borderBottomRightRadius, Math.min(width, height)),
          bl: inset(cs.borderBottomLeftRadius, Math.min(width, height)),
        };
        const rects: DOMRect[] = [];
        const walker = document.createTreeWalker(pill, NodeFilter.SHOW_TEXT);
        let node: Node | null;
        let idLines = 0;
        const idTops = new Set<number>();
        while ((node = walker.nextNode())) {
          const text = node.nodeValue?.trim() ?? "";
          const parent = node.parentElement;
          if (!text || !parent) continue;
          if (parent.closest('[data-testid="ticket-status"], .sr-only')) continue;
          const range = document.createRange();
          range.selectNodeContents(node);
          for (const tr of range.getClientRects()) {
            if (tr.width <= 0 || tr.height <= 0) continue;
            rects.push(tr);
            if (parent.closest('[data-testid="ticket-chip-id"]')) idTops.add(Math.round(tr.top));
            if (cellRect && (tr.left < cellRect.left - 0.5 || tr.right > cellRect.right + 0.5)) {
              problems.push(`${id}: "${text}" leaves its column (${tr.left.toFixed(1)}–${tr.right.toFixed(1)}, cell ${cellRect.left.toFixed(1)}–${cellRect.right.toFixed(1)})`);
            }
            for (const line of lines) {
              if (hits(tr, line.getBoundingClientRect())) problems.push(`${id}: column line crosses "${text}"`);
            }
            for (const [x, y] of [[tr.left, tr.top], [tr.right, tr.top], [tr.right, tr.bottom], [tr.left, tr.bottom]] as const) {
              if (!insideRounded(x, y, left, top, right, bottom, radii)) {
                problems.push(`${id}: "${text}" crosses the pill outline`);
                break;
              }
            }
          }
        }
        idLines = idTops.size;
        if (id.length <= 9 && idLines > 1) problems.push(`${id}: a short id wrapped onto ${idLines} lines`);
        seen.push({ id, rects });
      }
      for (let i = 0; i < seen.length; i += 1) {
        for (let j = i + 1; j < seen.length; j += 1) {
          for (const a of seen[i]!.rects) {
            for (const b of seen[j]!.rects) {
              if (hits(a, b)) problems.push(`${seen[i]!.id} text overlaps ${seen[j]!.id}`);
            }
          }
        }
      }
      return { problems: [...new Set(problems)] };
    });
    expect(result.problems).toEqual([]);
  }
});


test("refuses a folder inside the repo, directly or through a symlink, and writes nothing", async ({ page }) => {
  const running = { page, origin: LAYOUT_ORIGIN };
  const before = readdirSync(E2E).sort();
  symlinkSync(E2E, join(tmp, "link"));
  symlinkSync(join(E2E, "not-there"), join(tmp, "dangling"));
  for (const folder of [E2E, join(E2E, "shots"), join(tmp, "link"), join(tmp, "link", "shots")]) {
    await expect(shoot(folder, running)).rejects.toThrow("inside the repo");
  }
  await expect(shoot(join(tmp, "dangling"), running)).rejects.toThrow();
  // A screenshot name that is already a link into the repo is not written through.
  symlinkSync(join(E2E, "through.png"), join(tmp, "live-800.png"));
  expect(() => screenshotTargets(tmp)).toThrow("is a symlink");
  expect(readdirSync(E2E).sort()).toEqual(before);
});

test("legend waiting and bounce marks match the room, and no mark overlaps its words", async ({ page }) => {
  const appearance = () => page.evaluate(() => {
    const styleOf = (el: Element) => {
      const cs = getComputedStyle(el);
      return {
        borderStyle: cs.borderTopStyle,
        borderColor: cs.borderTopColor,
        radius: cs.borderTopLeftRadius,
        background: cs.backgroundColor,
        color: cs.color,
        font: cs.fontFamily,
      };
    };
    const legendWait = document.querySelector('[data-testid="legend-waiting"] [data-testid="ticket-pill-waiting"]');
    const roomWait = document.querySelector('[data-ticket="CORE-101"] [data-testid="ticket-pill-waiting"]');
    const legendBounce = document.querySelector('[data-testid="legend-bounced"] [data-testid="ticket-chip-bounces"]');
    const roomBounce = document.querySelector('[data-ticket="CORE-1030"] [data-testid="ticket-chip-bounces"]');
    if (!legendWait || !roomWait || !legendBounce || !roomBounce) {
      return { missing: true, legendWait: !!legendWait, roomWait: !!roomWait, legendBounce: !!legendBounce, roomBounce: !!roomBounce };
    }
    return {
      missing: false,
      wait: { legend: styleOf(legendWait), room: styleOf(roomWait) },
      bounce: { legend: styleOf(legendBounce), room: styleOf(roomBounce) },
      glyph: {
        legend: legendBounce.textContent ?? "",
        room: roomBounce.textContent ?? "",
      },
    };
  });

  const overlaps = () => page.evaluate(() => {
    const problems: string[] = [];
    const button = document.querySelector<HTMLElement>('[data-testid="live-legend"] button');
    if (!button?.textContent?.includes("Legend") || button.querySelector(".sr-only")) {
      problems.push(`legend control text is "${button?.textContent ?? ""}"`);
    }
    const buttonBox = button?.getBoundingClientRect();
    let sharesRow = false;
    const items = document.querySelectorAll<HTMLElement>(
      '[data-testid="legend-face-shape"], [data-testid="legend-ticket-color"], [data-testid="legend-waiting"], [data-testid="legend-needs-you"], [data-testid="legend-bounced"], [data-testid="legend-unstick"], [data-testid="legend-escalation"]',
    );
    for (const item of items) {
      const marks = [
        ...item.querySelectorAll<HTMLElement>(
          '[data-testid="ticket-status-ring"], [data-testid="ticket-pill-waiting"], [data-testid="agent-face"], [data-testid="ticket-chip-bounces"]',
        ),
      ];
      const range = document.createRange();
      let text: { left: number; top: number; right: number; bottom: number } | null = null;
      const words: string[] = [];
      const walker = document.createTreeWalker(item, NodeFilter.SHOW_TEXT);
      let node: Node | null;
      while ((node = walker.nextNode())) {
        const value = node.nodeValue?.trim() ?? "";
        if (!value || node.parentElement?.closest(".sr-only")) continue;
        // A bounce mark is the glyph and the count. Those characters sit inside the mark,
        // so measuring them as the words reports the mark overlapping itself. The words
        // are the label beside the mark, such as "bounced back".
        if (marks.some((mark) => mark.contains(node))) continue;
        words.push(value);
        range.selectNodeContents(node);
        for (const rect of range.getClientRects()) {
          if (rect.width <= 0 || rect.height <= 0) continue;
          text = text
            ? {
                left: Math.min(text.left, rect.left),
                top: Math.min(text.top, rect.top),
                right: Math.max(text.right, rect.right),
                bottom: Math.max(text.bottom, rect.bottom),
              }
            : { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom };
        }
      }
      if (!text || marks.length === 0) {
        problems.push(`${item.getAttribute("data-testid")}: no mark or no words`);
        continue;
      }
      if (item.getAttribute("data-testid") === "legend-bounced" && !words.join(" ").includes("bounced back")) {
        problems.push(`legend-bounced words are "${words.join(" ")}"`);
      }
      for (const mark of marks) {
        const box = mark.getBoundingClientRect();
        if (buttonBox && Math.abs(box.top - buttonBox.top) < 8) sharesRow = true;
        const gap = text.left - box.right;
        const beside = box.bottom > text.top + 1 && box.top < text.bottom - 1;
        if (beside && gap < 1) {
          problems.push(
            `${item.getAttribute("data-testid")} ${mark.getAttribute("data-testid")}: gap ${gap.toFixed(1)}px`,
          );
        }
      }
    }
    if (buttonBox && !sharesRow) problems.push("legend control sits on a row with no mark");
    return { problems, items: items.length };
  });

  await page.setViewportSize({ width: 1568, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  await page.getByTestId("live-room").first().waitFor({ timeout: 120_000 });
  await page.getByTestId("legend-waiting").waitFor();
  const look = await appearance();
  expect(look.missing, JSON.stringify(look)).toBe(false);
  if (look.missing) return;
  expect(look.wait.legend.borderStyle).toBe("dashed");
  expect(look.wait.room.borderStyle).toBe("dashed");
  expect(look.wait.legend.borderColor).toBe(look.wait.room.borderColor);
  expect(look.wait.legend.radius).toBe(look.wait.room.radius);
  expect(look.wait.legend.background).toBe(look.wait.room.background);
  expect(look.wait.legend.color).toBe(look.wait.room.color);
  expect(look.bounce.legend.font).toBe(look.bounce.room.font);
  expect(look.bounce.legend.color).toBe(look.bounce.room.color);
  expect(look.glyph.legend).toContain("↺");
  expect(look.glyph.room).toContain("↺");

  for (const width of [1568, 800, 420]) {
    await page.setViewportSize({ width, height: 900 });
    const hit = await overlaps();
    expect(hit.items).toBeGreaterThan(0);
    expect(hit.problems, `${width}px`).toEqual([]);
  }
});

test("at 420px every Live header control is inside the window and the header does not widen the page (GRPH-3631)", async ({ page }) => {
  await page.setViewportSize({ width: 420, height: 900 });
  await page.goto(`${LAYOUT_ORIGIN}/e2e/live-floor/`, { timeout: 120_000 });
  await page.getByTestId("live-room").first().waitFor({ timeout: 120_000 });
  await page.evaluate(() => document.fonts.ready);

  const header = page.getByTestId("place-header");
  const controls: [string, Locator][] = [
    ["Show", header.getByRole("combobox", { name: "Project filter" })],
    ["Show benchmark projects", header.locator("label", { hasText: "Show benchmark projects" })],
    ["Bot theme", header.getByRole("button", { name: "Bot theme" })],
    ["Pause", header.getByRole("button", { name: "Pause" })],
    ["Fleet", header.getByRole("link", { name: "Fleet" })],
  ];
  const check = async (when: string) => {
    for (const [name, control] of controls) {
      const box = (await control.boundingBox())!;
      expect(box.x, `${when}: ${name} left edge`).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width, `${when}: ${name} right edge`).toBeLessThanOrEqual(420);
    }
    // The header's own overflow, and the page's: either one cuts a control off.
    expect(await header.evaluate((el) => el.scrollWidth - el.clientWidth), when).toBeLessThanOrEqual(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth), when).toBeLessThanOrEqual(420);
  };
  await check("fixture names");
  // The select is as wide as its longest option, and real project names are longer.
  await controls[0]![1].evaluate((s: HTMLSelectElement) => {
    s.add(new Option("A rather long project name for a real team and linked"));
  });
  await check("long project name");
});
