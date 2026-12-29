/** GRPH-3255 — a mind map read as branches that fold; selecting one dims the rest.
 *  The parser mirrors `diagram_edit.read_mindmap` on the server: a branch the reader
 *  names is the branch `start_flow` seeds from. */

import { describe, expect, it } from "vitest";

import {
  dimmedBySelection,
  hiddenByFolds,
  mindMapUnreadableReason,
  readMindMap,
  subtreeIds,
  type MindMapMark,
} from "@/lib/canvas";

import fixtures from "./mindmap.fixtures.json";

const MAP = [
  "mindmap",
  "  root((Product))",
  "    Sign in",
  "      Email",
  "      SSO",
  "    Billing",
  "      Cards",
].join("\n");

/** A mark as the shared fixtures write it: its text and only the styles it has. */
function leanMark(mark: MindMapMark): Record<string, string | true> {
  const out: Record<string, string | true> = { text: mark.text };
  for (const style of ["bold", "italic", "mono", "underline", "strike", "sub", "sup"] as const) {
    if (mark[style]) out[style] = true;
  }
  return out;
}

function idOf(map: NonNullable<ReturnType<typeof readMindMap>>, label: string): string {
  const node = map.nodes.find((n) => n.label === label);
  if (!node) throw new Error(`no node labelled ${label}`);
  return node.id;
}

describe("readMindMap", () => {
  it("reads nodes in text order with the line they are written on, indentation as depth", () => {
    const map = readMindMap(MAP)!;
    expect(map.nodes.map((n) => n.label)).toEqual([
      "Product", "Sign in", "Email", "SSO", "Billing", "Cards",
    ]);
    // `n<line>`, 1-based in the fence — the same name the server's reader gives.
    expect(map.nodes.map((n) => n.id)).toEqual(["n2", "n3", "n4", "n5", "n6", "n7"]);
    expect(map.roots).toEqual(["n2"]);
    const signIn = map.byId[idOf(map, "Sign in")];
    expect(signIn.parent).toBe("n2");
    expect(signIn.depth).toBe(1);
    expect(signIn.children).toEqual([idOf(map, "Email"), idOf(map, "SSO")]);
    expect(map.byId[idOf(map, "Email")].parent).toBe(signIn.id);
    expect(map.byId[idOf(map, "Billing")].parent).toBe("n2");
  });

  it("unwraps shapes after an id; mermaid 13 reads a space before ( as a shape", () => {
    const map = readMindMap([
      "mindmap",
      "  root((Product))",
      "    id1[Square]",
      "    ))Bang((",
      "    {{Hex}}",
      "    (Round)",
      '    "Quoted words"',
      "    Research (on effectiveness)",
      "    Two<br/>lines",
    ].join("\n"))!;
    expect(map.nodes.map((n) => n.label)).toEqual([
      "Product", "Square", "Bang", "Hex", "Round", '"Quoted words"',
      "on effectiveness", "Two lines",
    ]);
  });

  it("GRPH-3332: bold and italic marks read as styled spans; the label is the plain words", () => {
    const map = readMindMap([
      "mindmap",
      "  root((Product))",
      '    id1["`**Root** with a second line`"]',
      "    *it* plain",
      "    <b>Bold</b> and <i>italic</i> word",
      "    2 * 3 * 4",
      "    <span>Span</span> word",
    ].join("\n"))!;
    expect(map.nodes.map((n) => n.label)).toEqual([
      "Product", "Root with a second line", "it plain", "Bold and italic word",
      "2 * 3 * 4", "<span>Span</span> word",
    ]);
    expect(map.nodes[1].marks).toEqual([
      { text: "Root", bold: true, italic: false },
      { text: " with a second line", bold: false, italic: false },
    ]);
    expect(map.nodes[2].marks).toEqual([
      { text: "it", bold: false, italic: true },
      { text: " plain", bold: false, italic: false },
    ]);
    expect(map.nodes[3].marks).toEqual([
      { text: "Bold", bold: true, italic: false },
      { text: " and ", bold: false, italic: false },
      { text: "italic", bold: false, italic: true },
      { text: " word", bold: false, italic: false },
    ]);
    // A mark flanked by spaces and a tag mermaid does not read stay literal, one plain span.
    expect(map.nodes[4].marks).toEqual([{ text: "2 * 3 * 4", bold: false, italic: false }]);
    expect(map.nodes[5].marks).toEqual([{ text: "<span>Span</span> word", bold: false, italic: false }]);
  });

  it("GRPH-3332: underscores, strong and em, backslash escapes and backtick spans, as mermaid draws them", () => {
    const map = readMindMap([
      "mindmap",
      "  root",
      "    _it_ plain",
      "    __Bold__ word",
      "    <strong>Bold</strong> and <em>It</em>",
      "    \\*not\\* it",
      "    snake_case_name",
      '    id1["a `code *x*` b"]',
      "    #42;x#42; star",
    ].join("\n"))!;
    expect(map.nodes.map((n) => n.label)).toEqual([
      "root", "it plain", "Bold word", "Bold and It", "*not* it", "snake_case_name",
      "a code *x* b", "*x* star",
    ]);
    expect(map.nodes[1].marks).toEqual([
      { text: "it", bold: false, italic: true },
      { text: " plain", bold: false, italic: false },
    ]);
    expect(map.nodes[2].marks).toEqual([
      { text: "Bold", bold: true, italic: false },
      { text: " word", bold: false, italic: false },
    ]);
    expect(map.nodes[3].marks).toEqual([
      { text: "Bold", bold: true, italic: false },
      { text: " and ", bold: false, italic: false },
      { text: "It", bold: false, italic: true },
    ]);
    // An escaped mark, an underscore inside a word and an entity are words, never marks.
    expect(map.nodes[4].marks).toEqual([{ text: "*not* it", bold: false, italic: false }]);
    expect(map.nodes[5].marks).toEqual([{ text: "snake_case_name", bold: false, italic: false }]);
    expect(map.nodes[6].marks).toEqual([
      { text: "a ", bold: false, italic: false },
      { text: "code *x*", bold: false, italic: false, mono: true },
      { text: " b", bold: false, italic: false },
    ]);
    expect(map.nodes[7].marks).toEqual([{ text: "*x* star", bold: false, italic: false }]);
  });

  it("GRPH-3332: u, s, sub and sup tags are styles; a mark stops at its line, a tag does not", () => {
    const map = readMindMap([
      "mindmap",
      "  root",
      "    <u>Under</u> <s>gone</s> H<sub>2</sub>O x<sup>2</sup>",
      '    id1["**bold<br>across**"]',
      '    id2["<b>bold<br/>across</b> after"]',
    ].join("\n"))!;
    expect(map.nodes[1].marks).toEqual([
      { text: "Under", bold: false, italic: false, underline: true },
      { text: " ", bold: false, italic: false },
      { text: "gone", bold: false, italic: false, strike: true },
      { text: " H", bold: false, italic: false },
      { text: "2", bold: false, italic: false, sub: true },
      { text: "O x", bold: false, italic: false },
      { text: "2", bold: false, italic: false, sup: true },
    ]);
    expect(map.nodes[1].label).toBe("Under gone H2O x2");
    expect(map.nodes[2].marks).toEqual([{ text: "**bold across**", bold: false, italic: false }]);
    expect(map.nodes[3].marks).toEqual([
      { text: "bold", bold: true, italic: false },
      { text: " ", bold: false, italic: false },
      { text: "across", bold: true, italic: false },
      { text: " after", bold: false, italic: false },
    ]);
  });

  it("GRPH-3332: overlapping delimiters, HTML whitespace and a dotted capital I", () => {
    const dotted = "\u0130";
    const map = readMindMap([
      "mindmap",
      "  root",
      "    ***Both***",
      "    **Bold *inner***",
      "    <b> Bold </b>",
      `    ${dotted} **bold**`,
    ].join("\n"))!;
    expect(map.nodes.map((n) => n.label)).toEqual([
      "root", "Both", "Bold inner", "Bold", `${dotted} bold`,
    ]);
    expect(map.nodes[1].marks).toEqual([{ text: "Both", bold: true, italic: true }]);
    expect(map.nodes[2].marks).toEqual([
      { text: "Bold ", bold: true, italic: false },
      { text: "inner", bold: true, italic: true },
    ]);
    expect(map.nodes[3].marks).toEqual([{ text: "Bold", bold: true, italic: false }]);
    expect(map.nodes[4].marks).toEqual([
      { text: `${dotted} `, bold: false, italic: false },
      { text: "bold", bold: true, italic: false },
    ]);
  });

  it("reads the shared mermaid-13 sources the same way the server does", () => {
    for (const c of fixtures.cases) {
      const map = readMindMap(c.source);
      if (c.labels === null) {
        expect(map, c.name).toBeNull();
      } else {
        expect(map, c.name).not.toBeNull();
        expect(map!.nodes.map((n) => n.label), c.name).toEqual(c.labels);
        // The styled runs too, where the case lists them: only the styles a run has.
        if ("marks" in c) expect(map!.nodes.map((n) => n.marks.map(leanMark)), c.name).toEqual(c.marks);
      }
    }
  });

  it("a line the reader cannot draw is unreadable, so Mermaid draws the map", () => {
    const src = 'mindmap\n  root\n    id1["[docs](https://example.com)"]';
    expect(readMindMap(src)).toBeNull();
    expect(mindMapUnreadableReason(src)).toBe(
      "the mind map has lines this reader cannot draw; Mermaid draws it instead",
    );
  });

  it("skips frontmatter and comment lines before and inside the map", () => {
    const map = readMindMap([
      "---",
      "title: A map",
      "---",
      "%% a comment",
      "mindmap",
      "  root((Product))",
      "  %% another",
      "    Sign in",
    ].join("\n"))!;
    expect(map.nodes.map((n) => n.label)).toEqual(["Product", "Sign in"]);
    expect(map.byId[idOf(map, "Sign in")].parent).toBe(idOf(map, "Product"));
  });

  it("an empty mind map is a map with no branches, not 'not a mind map'", () => {
    const map = readMindMap("mindmap");
    expect(map).not.toBeNull();
    expect(map!.nodes).toEqual([]);
    expect(mindMapUnreadableReason("mindmap")).toBe("the mind map has no branches");
    expect(mindMapUnreadableReason(MAP)).toBeNull();
  });

  it("anything that is not a mind map reads as null", () => {
    expect(readMindMap("flowchart TD\n  A --> B")).toBeNull();
    expect(readMindMap("")).toBeNull();
    expect(readMindMap("   \n  ")).toBeNull();
    expect(readMindMap("---\ntitle: x\n")).toBeNull();
    expect(mindMapUnreadableReason("flowchart TD\n  A --> B")).toBe("not a mind map");
  });
});

describe("subtreeIds, hiddenByFolds, dimmedBySelection", () => {
  it("a branch is itself and everything under it", () => {
    const map = readMindMap(MAP)!;
    const branch = subtreeIds(map, idOf(map, "Sign in"));
    expect([...branch].sort()).toEqual(
      [idOf(map, "Sign in"), idOf(map, "Email"), idOf(map, "SSO")].sort());
  });

  it("folding hides the descendants and keeps the folded branch; nested folds stay hidden", () => {
    const map = readMindMap(MAP)!;
    const signIn = idOf(map, "Sign in");
    const hidden = hiddenByFolds(map, new Set([signIn]));
    expect(hidden.has(signIn)).toBe(false);
    expect(hidden.has(idOf(map, "Email"))).toBe(true);
    expect(hidden.has(idOf(map, "SSO"))).toBe(true);
    expect(hidden.has(idOf(map, "Billing"))).toBe(false);
    // Folding the root hides every other node, even one already under a fold.
    const all = hiddenByFolds(map, new Set([map.roots[0], signIn]));
    expect(all.size).toBe(map.nodes.length - 1);
    expect(all.has(map.roots[0])).toBe(false);
    expect(hiddenByFolds(map, new Set()).size).toBe(0);
  });

  it("selecting a branch dims every node outside it; no selection dims nothing", () => {
    const map = readMindMap(MAP)!;
    const dimmed = dimmedBySelection(map, idOf(map, "Sign in"));
    expect([...dimmed].sort()).toEqual(
      [idOf(map, "Product"), idOf(map, "Billing"), idOf(map, "Cards")].sort());
    expect(dimmedBySelection(map, null).size).toBe(0);
    expect(dimmedBySelection(map, "n999").size).toBe(0);
  });
});
