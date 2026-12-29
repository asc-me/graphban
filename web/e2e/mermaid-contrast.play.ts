import { expect } from "@playwright/test";

import { COMPILE } from "./compile-wait";
import { test } from "./harness-test";
import { LAYOUT_ORIGIN } from "./ports";

/**
 * GRPH-3306: Mermaid drew state and ER diagrams in its light theme on the dark page —
 * lines at ~1.3:1. jsdom computes no SVG paint, so the ink is measured here in a real
 * browser against the real Markdown renderer and index.css: every line, arrowhead and
 * cardinality mark at ≥3:1 against the page, every text at ≥4.5:1 against what is behind
 * it, and the same floors on white paper under print media. The measured values are
 * logged before the floors are checked, so a failing run shows its margin too.
 */
test.describe.configure({ timeout: 180_000 });

interface Sample {
  group: string;
  label: string;
  fg: string;
  bg: string;
  ratio: number;
}

interface Measurement {
  pageBg: [number, number, number];
  samples: Sample[];
  markerClasses: string[];
  counts: Record<string, number>;
}

/**
 * Runs in the page. `paper` is the background the graphics sit on: the dark page on
 * screen, white under print (printers drop the page background; SVG fills are content
 * and still print). Text is measured against the rect painted behind it, not the page.
 */
function measure(paper: [number, number, number]): Measurement {
  const parse = (c: string): [number, number, number, number] => {
    let m = /rgba?\(([^)]+)\)/.exec(c);
    if (m) {
      const p = m[1].split(/[\s,/]+/).filter(Boolean).map(Number);
      return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1];
    }
    m = /color\(srgb\s+([^)]+)\)/.exec(c);
    if (m) {
      const p = m[1].split(/[\s/]+/).filter(Boolean).map(Number);
      return [p[0] * 255, p[1] * 255, p[2] * 255, p.length > 3 ? p[3] : 1];
    }
    throw new Error(`unparsed color: ${c}`);
  };
  const over = (fg: [number, number, number, number], bg: [number, number, number]): [number, number, number] => {
    const a = fg[3];
    return [a * fg[0] + (1 - a) * bg[0], a * fg[1] + (1 - a) * bg[1], a * fg[2] + (1 - a) * bg[2]];
  };
  const lum = ([r, g, b]: [number, number, number]): number => {
    const f = (v: number) => {
      const c = v / 255;
      return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const ratio = (fg: [number, number, number, number], bg: [number, number, number]): number => {
    const l1 = lum(over(fg, bg));
    const l2 = lum(bg);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const css = (el: Element, prop: "fill" | "stroke"): string => getComputedStyle(el).getPropertyValue(prop);
  const bodyBg = parse(getComputedStyle(document.body).backgroundColor);
  const pageBg: [number, number, number] = [bodyBg[0], bodyBg[1], bodyBg[2]];

  const samples: Sample[] = [];
  const counts: Record<string, number> = {};
  const markerClasses = new Set<string>();
  const add = (group: string, label: string, fg: string, bg: [number, number, number]) => {
    counts[group] = (counts[group] ?? 0) + 1;
    samples.push({ group, label, fg, bg: `rgb(${bg.join(", ")})`, ratio: ratio(parse(fg), bg) });
  };

  for (const svg of document.querySelectorAll('[data-testid="mermaid-diagram"] svg')) {
    const kind = svg.classList.contains("mermaid-er") ? "er" : "state";
    if (kind === "state") {
      svg.querySelectorAll("g.edgePaths path:not(.marker)").forEach((p, i) =>
        add("state.line", `transition ${i}`, css(p, "stroke"), paper));
      svg.querySelectorAll("g.edgePaths path.marker").forEach((p, i) =>
        add("state.arrowhead", `arrowhead ${i}`, css(p, "fill"), paper));
      svg.querySelectorAll("g.node rect, g.node circle").forEach((r, i) =>
        add("state.node-border", `node shape ${i}`, css(r, "stroke"), paper));
    } else {
      svg.querySelectorAll("g.edge.relationshipLine > path").forEach((p, i) =>
        add("er.line", `relation ${i}`, css(p, "stroke"), paper));
      svg.querySelectorAll("g.marker").forEach((g) => {
        const cls = [...g.classList].find((c) => c !== "marker") ?? "unknown";
        markerClasses.add(cls);
        g.querySelectorAll("path").forEach((p) => add("er.mark", `${cls} path`, css(p, "stroke"), paper));
        g.querySelectorAll("circle").forEach((c) => {
          const stroke = css(c, "stroke");
          add("er.mark", `${cls} circle stroke`, stroke, paper);
          // The fill is the node colour in both themes; what makes the circle read is
          // its outline, so the fill is measured against that outline, not the page.
          const s = parse(stroke);
          add("er.mark-fill", `${cls} circle fill`, css(c, "fill"), [s[0], s[1], s[2]]);
        });
      });
      svg.querySelectorAll("rect.outer-path, path.divider").forEach((r, i) =>
        add("er.node-border", `entity outline ${i}`, css(r, "stroke"), paper));
    }
    svg.querySelectorAll("text").forEach((t) => {
      // The paint behind a label is the nearest ancestor group's rect: the node box,
      // the attribute row, or the edge-label chip.
      let g: Element | null = t.closest("g");
      let bg: [number, number, number] = paper;
      while (g) {
        const rect = g.querySelector("rect");
        if (rect) {
          const fill = parse(css(rect, "fill"));
          bg = over(fill, paper);
          break;
        }
        g = g.parentElement ? g.parentElement.closest("g") : null;
      }
      add(`${kind}.text`, (t.textContent ?? "").trim() || "(empty)", css(t, "fill"), bg);
    });
  }
  return { pageBg, samples, markerClasses: [...markerClasses].sort(), counts };
}

function report(mode: string, m: Measurement): void {
  for (const s of m.samples) {
    console.log(`[mermaid-contrast] ${mode} ${s.group} "${s.label}" fg ${s.fg} on ${s.bg} = ${s.ratio.toFixed(2)}:1`);
  }
  const min = (groups: string[]) =>
    Math.min(...m.samples.filter((s) => groups.includes(s.group)).map((s) => s.ratio));
  const line =
    `${mode}: page rgb(${m.pageBg.join(", ")}) · min graphics ${min(["state.line", "state.arrowhead", "state.node-border", "er.line", "er.mark", "er.node-border"]).toFixed(2)}:1` +
    ` · min mark-fill ${min(["er.mark-fill"]).toFixed(2)}:1 · min text ${min(["state.text", "er.text"]).toFixed(2)}:1` +
    ` · counts ${JSON.stringify(m.counts)} · marks ${m.markerClasses.join("/")}`;
  console.log(`[mermaid-contrast] ${line}`);
  test.info().annotations.push({ type: `mermaid-contrast-${mode}`, description: line });
}

function checkFloors(m: Measurement): void {
  // Counts first: an empty collection must not read as a clean contrast pass.
  expect(m.counts["state.line"] ?? 0, "state transitions measured").toBeGreaterThanOrEqual(4);
  expect(m.counts["state.arrowhead"] ?? 0, "state arrowheads measured").toBeGreaterThanOrEqual(4);
  expect(m.counts["er.line"] ?? 0, "ER relations measured").toBeGreaterThanOrEqual(2);
  expect(m.counts["er.mark"] ?? 0, "ER cardinality marks measured").toBeGreaterThanOrEqual(4);
  // 3 entity boxes + a divider per entity that has attributes (LINE_ITEM has none).
  expect(m.counts["er.node-border"] ?? 0, "ER entity outlines measured").toBeGreaterThanOrEqual(5);
  expect(m.counts["state.text"] ?? 0, "state labels measured").toBeGreaterThanOrEqual(4);
  expect(m.counts["er.text"] ?? 0, "ER labels measured").toBeGreaterThanOrEqual(11);
  expect(m.markerClasses, "all three cardinality mark kinds measured").toEqual(
    expect.arrayContaining(["onlyOne", "zeroOrMore", "oneOrMore"]),
  );
  for (const s of m.samples) {
    const floor = s.group.endsWith(".text") ? 4.5 : 3;
    expect(s.ratio, `${s.group} "${s.label}" (${s.fg} on ${s.bg})`).toBeGreaterThanOrEqual(floor);
  }
}

test("state and ER diagrams hold WCAG contrast on the dark page and on white paper", async ({ page }) => {
  await page.goto(`${LAYOUT_ORIGIN}/e2e/layout/?view=mermaid-contrast`);
  // Both diagrams are drawn by Mermaid itself (the canvas draws flowcharts only).
  await expect(page.locator('[data-testid="mermaid-diagram"] svg.mermaid-state')).toBeVisible(COMPILE);
  await expect(page.locator('[data-testid="mermaid-diagram"] svg.mermaid-er')).toBeVisible(COMPILE);

  const screen = await page.evaluate(measure, [10, 11, 13] as [number, number, number]);
  report("screen", screen);
  // The harness must sit on the app's dark page; a white body would measure the wrong bg.
  expect(screen.pageBg).toEqual([10, 11, 13]);
  checkFloors(screen);
  await page.screenshot({ path: test.info().outputPath("mermaid-screen.png"), fullPage: true });

  await page.emulateMedia({ media: "print" });
  const print = await page.evaluate(measure, [255, 255, 255] as [number, number, number]);
  report("print", print);
  checkFloors(print);
  // The print re-ink must actually have landed: the same transition's stroke differs.
  const ink = (m: Measurement) => m.samples.find((s) => s.group === "state.line")!.fg;
  expect(ink(print), "print media re-inked the lines").not.toBe(ink(screen));
  await page.screenshot({ path: test.info().outputPath("mermaid-print.png"), fullPage: true });
});