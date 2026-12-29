/** GRPH-3332 — the reader's words and styles are the ones mermaid draws.
 *
 *  `markSpans` is a port of mermaid 13's own label reader, and a port drifts. This
 *  test renders every shared fixture with the real library and reads the label runs
 *  back out of its SVG, so a mark the reader reads differently from mermaid — or a
 *  mermaid upgrade that reads one differently — fails here, by name. */

import mermaid from "mermaid";
import { describe, expect, it } from "vitest";

import { readMindMap, type MindMapMark } from "@/lib/canvas";

import fixtures from "./mindmap.fixtures.json";

type Run = Record<string, string | true>;

const unescapeXml = (text: string): string =>
  text.replace(/&(?:#(\d+)|(amp|lt|gt|quot));/g, (_all, dec: string | undefined, name: string) =>
    dec ? String.fromCodePoint(Number(dec)) : { amp: "&", lt: "<", gt: ">", quot: '"' }[name]!);

/** Runs next to each other in one style, as one run. */
function merged(runs: Run[]): Run[] {
  const out: Run[] = [];
  for (const run of runs) {
    const last = out[out.length - 1];
    const styleOf = ({ text: _text, ...style }: Run) => JSON.stringify(Object.keys(style).sort());
    if (last && styleOf(last) === styleOf(run)) last.text = `${last.text}${run.text}`;
    else out.push({ ...run });
  }
  return out;
}

/** One `<text class="mindmap-node-label">` as the runs mermaid drew. A `<tspan>` that
 *  carries `x` starts a drawn line; lines are joined by a space, as the reader joins
 *  them. A raised or lowered run is smaller and shifted by `dy` from the baseline. */
function drawnRuns(inner: string): Run[] {
  if (!inner.includes("<tspan")) return [{ text: unescapeXml(inner) }];
  const lines: Run[][] = [];
  let shift = 0;
  for (const m of inner.matchAll(/<tspan([^>]*)>([^<]*)<\/tspan>/g)) {
    const [, attrs, text] = m;
    if (/\sx="/.test(attrs)) {
      lines.push([]);
      shift = 0;
    }
    shift += Number(/\sdy="(-?[\d.]+)"/.exec(attrs)?.[1] ?? 0);
    const run: Run = { text: unescapeXml(text) };
    if (attrs.includes('font-weight="bold"')) run.bold = true;
    if (attrs.includes('font-style="italic"')) run.italic = true;
    if (attrs.includes('font-family="monospace"')) run.mono = true;
    if (/text-decoration="[^"]*underline/.test(attrs)) run.underline = true;
    if (/text-decoration="[^"]*line-through/.test(attrs)) run.strike = true;
    if (attrs.includes("font-size=")) run[shift > 0 ? "sub" : "sup"] = true;
    lines[lines.length - 1].push(run);
  }
  const runs: Run[] = [];
  for (const line of lines) {
    // The SVG writer holds an empty line open with one space.
    if (line.length === 1 && line[0].text === " ") continue;
    if (runs.length > 0) runs.push({ text: " " });
    runs.push(...line);
  }
  return merged(runs);
}

function readerRuns(marks: MindMapMark[]): Run[] {
  return marks.map((mark) => {
    const run: Run = { text: mark.text };
    for (const style of ["bold", "italic", "mono", "underline", "strike", "sub", "sup"] as const) {
      if (mark[style]) run[style] = true;
    }
    return run;
  });
}

describe("GRPH-3332: a mind map label reads as mermaid 13 draws it", () => {
  it("every shared fixture the reader reads has mermaid's own words and styles", async () => {
    mermaid.initialize({ startOnLoad: false, securityLevel: "strict", deterministic: true });
    let compared = 0;
    for (const [k, c] of fixtures.cases.entries()) {
      const map = readMindMap(c.source);
      // A map the reader leaves to Mermaid, or one with no branches, has nothing to compare.
      if (map === null || map.nodes.length === 0) continue;
      const { svg } = await mermaid.render(`fixture-${k}`, c.source);
      const drawn = [...svg.matchAll(/<text class="mindmap-node-label"[^>]*>([\s\S]*?)<\/text>/g)]
        .map((m) => drawnRuns(m[1]));
      expect(drawn, c.name).toEqual(map.nodes.map((n) => readerRuns(n.marks)));
      compared += 1;
    }
    // The comparison ran: a reader that read nothing would pass an empty loop.
    expect(compared).toBeGreaterThanOrEqual(40);
  });

  it("the styles this test reads out of the SVG are there to be read", async () => {
    // A guard on the test itself: if mermaid's SVG stopped marking styles the way
    // `drawnRuns` looks for them, every run would read as plain and still match a
    // reader that had lost its marks.
    mermaid.initialize({ startOnLoad: false, securityLevel: "strict", deterministic: true });
    const { svg } = await mermaid.render(
      "styles",
      "mindmap\n  root\n    **b** _i_ `m` <u>u</u> <s>s</s> x<sub>1</sub> y<sup>2</sup>",
    );
    const drawn = [...svg.matchAll(/<text class="mindmap-node-label"[^>]*>([\s\S]*?)<\/text>/g)]
      .map((m) => drawnRuns(m[1]));
    expect(drawn[1]).toEqual([
      { text: "b", bold: true }, { text: " " }, { text: "i", italic: true }, { text: " " },
      { text: "m", mono: true }, { text: " " }, { text: "u", underline: true }, { text: " " },
      { text: "s", strike: true }, { text: " x" }, { text: "1", sub: true }, { text: " y" },
      { text: "2", sup: true },
    ]);
  });
});
