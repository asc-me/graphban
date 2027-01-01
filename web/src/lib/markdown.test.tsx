/**
 * GRPH-2142 — the shared markdown renderer drops HTML comments, renders an ordered list that
 * follows a blank line or a heading, and is what the item drawer's description renders through.
 */
import { execFileSync } from "node:child_process";
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import { api, type DiagramCitationBatch } from "@/lib/api";
import {
  Markdown,
  SHAPE_KINDS,
  citationHref,
  citationsIn,
  diagramCitationTokens,
  documentCitationTokens,
  extractCitationTokens,
  proseCitationTokens,
  parseSketch,
  sectionAnchor,
  serialiseSketch,
  splitLabel,
  stripComments,
  type CitationToken,
  type CitationVerdict,
  type SketchScene,
} from "@/lib/markdown";
import type { Item, Project } from "@/lib/types";

const PLAIN = "**Entity fields:** invariant holds.\n\n- one\n- two";

const itemBox = vi.hoisted(() => ({
  description: "**Entity fields:** invariant holds.\n\n- one\n- two",
}));

/** One mermaid fence and one sketch fence, the pair every body surface has to draw. */
function diagramBody(): string {
  const sketch = JSON.stringify({
    shapes: [
      { id: "a", kind: "rectangle", x: 8, y: 8, w: 80, h: 36, label: "Retry", style: "" },
      { id: "b", kind: "ellipse", x: 140, y: 8, w: 80, h: 36, label: "Ok", style: "" },
      { id: "c", kind: "diamond", x: 8, y: 80, w: 80, h: 48, label: "Choice", style: "" },
      { id: "d", kind: "text", x: 140, y: 88, w: 60, h: 18, label: "Note", style: "" },
      { id: "e", kind: "freehand", x: 250, y: 20, w: 40, h: 36, label: "Mark", style: "" },
    ],
    arrows: [{ from: "a", to: "b", label: "then" }],
  });
  return ["A flow and a sketch.", "", "```mermaid", "flowchart LR", "  Begin[Begin] --> EndNode[End]", "```", "", "```sketch", sketch, "```"].join("\n");
}

async function expectBothDiagrams(root: HTMLElement) {
  const diagram = await within(root).findByTestId("diagram-canvas", {}, { timeout: 15000 });
  expect(diagram.querySelector("svg")).not.toBeNull();
  const sketch = within(root).getByTestId("sketch-diagram");
  expect(sketch.tagName).toBe("svg");
  expect(sketch.querySelector("rect")).not.toBeNull();
  expect(sketch.querySelector("ellipse")).not.toBeNull();
  expect(sketch.querySelector("polygon")).not.toBeNull();
  expect(sketch.querySelector("path")).not.toBeNull();
  expect(sketch.textContent).toContain("Retry");
  expect(sketch.textContent).toContain("then");
  expect(sketch.textContent).toContain("Note");
  expect(sketch.textContent).toContain("Mark");
  expect(sketch.querySelector("script")).toBeNull();
}

vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({ activeId: "core", projects: [{ id: "core" }], active: { id: "core" } }),
}));
vi.mock("@/lib/queries", async () => {
  const actual = await vi.importActual<typeof import("@/lib/queries")>("@/lib/queries");
  const none = () => ({ data: undefined });
  return {
    ...actual,
    useShards: none,
    useLinks: none,
    useItems: none,
    useItem: () => ({ data: { id: "CORE-51", description: itemBox.description } }),
    useUpdateItem: () => ({ mutate: () => {} }),
  };
});
vi.mock("@/features/activity/TargetActivity", () => ({ TargetActivity: () => null }));
vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => null }));
vi.mock("@/features/code/LinkedCode", () => ({ LinkedCode: () => null }));

afterEach(() => {
  cleanup();
  itemBox.description = PLAIN;
});

describe("GRPH-2142 Markdown", () => {
  it("drops an HTML comment and renders the numbered list after it as an <ol>", () => {
    const { container } = render(<Markdown source={"## Goals\n\n<!-- framing -->\n\n1. a\n2. b"} />);
    const ol = container.querySelector("ol");
    expect(ol).not.toBeNull();
    expect(ol!.querySelectorAll("li")).toHaveLength(2);
    expect([...ol!.querySelectorAll("li")].map((li) => li.textContent)).toEqual(["a", "b"]);
    expect(container.textContent).not.toContain("framing");
    expect(container.textContent).not.toContain("<!--");
  });

  it("ends a paragraph at a numbered list, and keeps a non-1 start", () => {
    const { container } = render(<Markdown source={"Intro line\n3. c\n4. d"} />);
    expect(container.querySelector("p")!.textContent).toBe("Intro line");
    const ol = container.querySelector("ol")!;
    expect(ol.getAttribute("start")).toBe("3");
    expect(ol.querySelectorAll("li")).toHaveLength(2);
  });

  it("drops a multi-line comment but leaves comments inside a code fence alone", () => {
    expect(stripComments("a\n<!-- one\ntwo -->\nb")).toBe("a\n\nb");
    const { container } = render(<Markdown source={"```\n<!-- kept -->\n```\n<!-- gone -->"} />);
    expect(container.querySelector("pre")!.textContent).toBe("<!-- kept -->");
    expect(container.textContent).not.toContain("gone");
  });

  it("keeps a comment inside inline code and drops one beside it", () => {
    expect(stripComments("a `<!-- x -->` b <!-- y --> c")).toBe("a `<!-- x -->` b  c");
  });
});

describe("GRPH-3006 markdown links", () => {
  it("draws an https link that opens in a new tab, and a javascript: link as plain text with no anchor", () => {
    const { container } = render(
      <Markdown source={"See [the site](https://example.com) and [bad](javascript:alert(1)) here."} />,
    );
    const anchors = container.querySelectorAll("a");
    expect(anchors).toHaveLength(1);
    const link = anchors[0];
    expect(link.textContent).toBe("the site");
    expect(link.getAttribute("href")).toBe("https://example.com/");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    expect(container.querySelector('a[href^="javascript"]')).toBeNull();
    expect(container.querySelector("p")!.textContent).toBe("See the site and bad here.");
  });

  it("draws http as a link and any other scheme or a bare path as plain text", () => {
    const { container } = render(
      <Markdown source={"- [a](http://example.com/x)\n- [b](data:text/html,hi)\n- [c](/relative)\n- [d](mailto:x@y.z)"} />,
    );
    const hrefs = [...container.querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(hrefs).toEqual(["http://example.com/x"]);
    expect([...container.querySelectorAll("li")].map((li) => li.textContent)).toEqual(["a", "b", "c", "d"]);
  });

  it("leaves a link inside a code span as code", () => {
    const { container } = render(<Markdown source={"`[x](https://example.com)`"} />);
    expect(container.querySelector("a")).toBeNull();
    expect(container.querySelector("code")!.textContent).toBe("[x](https://example.com)");
  });
});

describe("GRPH-2703 diagram blocks", () => {
  it("renders a mermaid fence as a diagram and a sketch fence as an SVG", async () => {
    const { container } = render(<Markdown source={diagramBody()} />);
    await expectBothDiagrams(container);
    expect(container.textContent).toContain("A flow and a sketch.");
  });

  it("escapes a sketch label instead of parsing it as markup", () => {
    const source = [
      "```sketch",
      JSON.stringify({
        shapes: [{ id: "a", kind: "text", x: 0, y: 0, w: 40, h: 16, label: "a<b> & </text><script>", style: "" }],
        arrows: [],
      }),
      "```",
    ].join("\n");
    const { container } = render(<Markdown source={source} />);
    const sketch = screen.getByTestId("sketch-diagram");
    expect(sketch.textContent).toContain("a<b> & </text><script>");
    expect(container.querySelector("script")).toBeNull();
  });

  it("leaves a sketch that is missing shapes as its source", () => {
    const source = ["```sketch", '{"arrows":[]}', "```"].join("\n");
    const { container } = render(<Markdown source={source} />);
    expect(screen.queryByTestId("sketch-diagram")).toBeNull();
    expect(container.querySelector("pre")!.textContent).toBe('{"arrows":[]}');
  });

  it("renders both fences in an item description", async () => {
    itemBox.description = diagramBody();
    const item = { id: "CORE-51", title: "An item", status: "next", tags: [], touchpoints: [] } as unknown as Item;
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <ItemDetailPanel item={item} open onClose={() => {}} onStatus={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await expectBothDiagrams(screen.getByTestId("item-description"));
  });
});

describe("GRPH-2142 item drawer description", () => {
  it("renders the description's markdown: **bold** is a <strong>, no literal **", () => {
    const item = { id: "CORE-51", title: "An item", status: "next", tags: [], touchpoints: [] } as unknown as Item;
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <ItemDetailPanel item={item} open onClose={() => {}} onStatus={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const desc = screen.getByTestId("item-description");
    expect(desc.querySelector("strong")!.textContent).toBe("Entity fields:");
    expect(desc.textContent).not.toContain("**");
    expect(desc.querySelectorAll("ul li")).toHaveLength(2);
  });
});

/** The scene text below is JSON.stringify of SCENE with a 2-space indent — the format
 *  serialiseSketch writes, so a round-trip that only echoes its input cannot satisfy both. */
const SCENE: SketchScene = {
  shapes: [
    { id: "box", kind: "rectangle", x: 20, y: 20, w: 120, h: 60, label: "Rect", style: {} },
    { id: "disc", kind: "ellipse", x: 200, y: 20, w: 100, h: 60, label: "Disc", style: {} },
    { id: "gem", kind: "diamond", x: 20, y: 140, w: 120, h: 80, label: "Gem", style: {} },
    { id: "note", kind: "text", x: 200, y: 150, w: 100, h: 40, label: "Note <i>", style: {} },
    { id: "scrib", kind: "freehand", x: 360, y: 40, w: 80, h: 140, label: "Mark", style: {} },
  ],
  arrows: [
    { from: "box", to: "disc", label: "across" },
    { from: "gem", to: "note", label: "down" },
  ],
};

const SCENE_TEXT = `{
  "shapes": [
    {
      "id": "box",
      "kind": "rectangle",
      "x": 20,
      "y": 20,
      "w": 120,
      "h": 60,
      "label": "Rect",
      "style": {}
    },
    {
      "id": "disc",
      "kind": "ellipse",
      "x": 200,
      "y": 20,
      "w": 100,
      "h": 60,
      "label": "Disc",
      "style": {}
    },
    {
      "id": "gem",
      "kind": "diamond",
      "x": 20,
      "y": 140,
      "w": 120,
      "h": 80,
      "label": "Gem",
      "style": {}
    },
    {
      "id": "note",
      "kind": "text",
      "x": 200,
      "y": 150,
      "w": 100,
      "h": 40,
      "label": "Note <i>",
      "style": {}
    },
    {
      "id": "scrib",
      "kind": "freehand",
      "x": 360,
      "y": 40,
      "w": 80,
      "h": 140,
      "label": "Mark",
      "style": {}
    }
  ],
  "arrows": [
    {
      "from": "box",
      "to": "disc",
      "label": "across"
    },
    {
      "from": "gem",
      "to": "note",
      "label": "down"
    }
  ]
}`;

function renderSketch(body: string) {
  return render(<Markdown source={"```sketch\n" + body + "\n```\n\nAfter the sketch."} />);
}

function expectUnrendered(container: HTMLElement, body: string, reason: string) {
  expect(container.querySelector("[data-testid=sketch-drawing]")).toBeNull();
  expect(container.querySelector("svg")).toBeNull();
  expect(container.querySelector("[data-testid=sketch-reason]")!.textContent).toBe(reason);
  expect(container.querySelector("[data-testid=sketch-source]")!.textContent).toBe(body);
  expect(container.textContent).toContain("After the sketch.");
}

describe("GRPH-2702 sketch fences", () => {
  it("draws a sketch that carries a type key the same as one without (GRPH-3389)", () => {
    // The chat's mermaid_to_sketch convert writes the diagram's type into the scene, so
    // converting back can restore the tag. The reader takes shapes and arrows only.
    const typed = JSON.stringify({ ...JSON.parse(SCENE_TEXT), type: "user-flow" }, null, 2);
    const parsed = parseSketch(typed);
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.scene).toEqual(SCENE);

    const { container } = renderSketch(typed);
    const drawing = container.querySelector("[data-testid=sketch-drawing]");
    expect(drawing).not.toBeNull();
    expect(container.querySelector("[data-testid=sketch-unrendered]")).toBeNull();
    for (const kind of SHAPE_KINDS) {
      expect(drawing!.querySelector(`[data-kind="${kind}"]`)).not.toBeNull();
    }
    expect(drawing!.querySelectorAll("[data-testid=sketch-arrow]")).toHaveLength(2);
  });

  it("round-trips every shape and labelled arrows: parse, render, serialise to the same text", () => {
    expect(serialiseSketch(SCENE)).toBe(SCENE_TEXT);
    const parsed = parseSketch(SCENE_TEXT);
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.scene).toEqual(SCENE);
    expect(serialiseSketch(parsed.scene)).toBe(SCENE_TEXT);

    const { container } = renderSketch(SCENE_TEXT);
    const drawing = container.querySelector("[data-testid=sketch-drawing]");
    expect(drawing).not.toBeNull();
    expect(container.querySelector("[data-testid=sketch-unrendered]")).toBeNull();
    for (const kind of SHAPE_KINDS) {
      expect(drawing!.querySelector(`[data-kind="${kind}"]`)).not.toBeNull();
    }
    expect(drawing!.querySelectorAll("[data-testid=sketch-arrow]")).toHaveLength(2);
    expect(drawing!.textContent).toContain("across");
    expect(drawing!.textContent).toContain("down");
    expect(drawing!.textContent).toContain("Note <i>");
    expect(drawing!.querySelector("script")).toBeNull();
    expect(drawing!.querySelector("i")).toBeNull();
    expect(serialiseSketch(parsed.scene)).toBe(SCENE_TEXT);
    expect(container.textContent).toContain("After the sketch.");
  });

  it("renders a sketch that is missing shapes as its source and the reason", () => {
    const body = '{"arrows":[]}';
    const { container } = renderSketch(body);
    expectUnrendered(container, body, "did not render: missing shapes");
  });

  it("renders a sketch that names an unknown kind as its source and the reason", () => {
    const body =
      '{"shapes":[{"id":"a","kind":"blob","x":0,"y":0,"w":10,"h":10,"label":"A","style":{}}],"arrows":[]}';
    const { container } = renderSketch(body);
    expectUnrendered(container, body, 'did not render: shape "a" has unknown kind "blob"');
  });

  it("renders a sketch whose arrow from is not a shape id as its source and the reason", () => {
    const body =
      '{"shapes":[{"id":"a","kind":"rectangle","x":0,"y":0,"w":10,"h":10,"label":"A","style":{}}],"arrows":[{"from":"ghost","to":"a"}]}';
    const { container } = renderSketch(body);
    expectUnrendered(container, body, 'did not render: arrow from "ghost" is not a shape id');
  });

  it("renders a sketch whose arrow to is not a shape id as its source and the reason", () => {
    const body =
      '{"shapes":[{"id":"a","kind":"rectangle","x":0,"y":0,"w":10,"h":10,"label":"A","style":{}}],"arrows":[{"from":"a","to":"missing","label":"nope"}]}';
    const { container } = renderSketch(body);
    expectUnrendered(container, body, 'did not render: arrow to "missing" is not a shape id');
  });

  it("renders a sketch that is not JSON as its source and the reason", () => {
    const body = "{not json";
    const { container } = renderSketch(body);
    expectUnrendered(container, body, "did not render: the sketch is not valid JSON");
  });

  it("renders an empty sketch fence as empty, not a blank drawing", () => {
    const { container } = renderSketch("  ");
    expectUnrendered(container, "  ", "did not render: the sketch is empty");
  });

  it("omits an arrow label that the scene did not carry", () => {
    const scene: SketchScene = {
      shapes: [{ id: "a", kind: "rectangle", x: 0, y: 0, w: 10, h: 10, label: "A", style: {} }],
      arrows: [{ from: "a", to: "a" }],
    };
    const text = serialiseSketch(scene);
    expect(JSON.parse(text).arrows[0]).toEqual({ from: "a", to: "a" });
    const parsed = parseSketch(text);
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.scene.arrows[0].label).toBeUndefined();
    expect(serialiseSketch(parsed.scene)).toBe(text);
  });
});

describe("GRPH-2706 mermaid failure and security", () => {
  it("renders a mermaid block that does not parse as its source plus the parser reason, never an empty diagram", async () => {
    const body = "not a diagram at all";
    const { container } = render(<Markdown source={"```mermaid\n" + body + "\n```"} />);
    const figure = await screen.findByTestId("mermaid-unrendered", {}, { timeout: 15000 });
    expect(figure.querySelector("[data-testid=mermaid-reason]")!.textContent).toBe(
      "did not render: No diagram type detected matching given configuration for text: not a diagram at all\n" +
        "To use a plugin's diagram, register it with registerPlugins or @mermaid-js/plugin-autoload.",
    );
    expect(figure.querySelector("[data-testid=mermaid-source]")!.textContent).toBe(body);
    expect(figure.querySelector("svg")).toBeNull();
    expect(container.querySelector("[data-testid=mermaid-diagram]")).toBeNull();
    expect(figure.textContent?.trim()).not.toBe("");
  });

  it("says an empty mermaid block is empty and draws nothing", () => {
    const { container } = render(<Markdown source={"```mermaid\n\n```"} />);
    expect(screen.getByTestId("mermaid-reason").textContent).toBe("did not render: the diagram is empty");
    expect(screen.getByTestId("mermaid-source").textContent).toBe("");
    expect(container.querySelector("svg")).toBeNull();
    expect(container.querySelector("[data-testid=mermaid-diagram]")).toBeNull();
  });

  it("does not load mermaid on a page with no mermaid block", async () => {
    const mermaid = (await import("mermaid")).default;
    const spy = vi.spyOn(mermaid, "initialize");
    render(<Markdown source={"# Hello\n\nNo diagram here."} />);
    await new Promise((r) => setTimeout(r, 50));
    expect(spy).not.toHaveBeenCalled();
    spy.mockRestore();
  });

  it("runs mermaid in strict mode and renders no HTML label, click callback or script tag", async () => {
    const callback = vi.fn();
    (window as unknown as { callback: () => void }).callback = callback;
    const mermaid = (await import("mermaid")).default;
    const spy = vi.spyOn(mermaid, "initialize");
    const source = [
      "```mermaid",
      "sequenceDiagram",
      "  Alice->>Bob: <b>Hi</b>",
      "  par both",
      "    Alice->>Bob: <i>Again</i>",
      "  end",
      "```",
    ].join("\n");
    const { container } = render(<Markdown source={source} />);
    const diagram = await screen.findByTestId("mermaid-diagram", {}, { timeout: 15000 });
    expect(diagram.querySelector("svg")).not.toBeNull();
    expect(spy).toHaveBeenCalledWith(expect.objectContaining({ securityLevel: "strict" }));
    expect(diagram.querySelector("script")).toBeNull();
    expect(diagram.querySelector("b")).toBeNull();
    expect(diagram.innerHTML).not.toContain("<script");
    expect(diagram.innerHTML).not.toContain("<b>");
    expect(diagram.innerHTML.toLowerCase()).not.toContain("onclick");
    expect(diagram.innerHTML.toLowerCase()).not.toContain("javascript:");
    expect(callback).not.toHaveBeenCalled();
    expect(container.querySelector("script")).toBeNull();
    spy.mockRestore();
    delete (window as unknown as { callback?: unknown }).callback;
  });

  it("draws a flowchart on the canvas with no HTML label, click callback or script tag", async () => {
    // GRPH-3238: a flowchart is drawn on the canvas, not by Mermaid, so the canvas holds the same line.
    const callback = vi.fn();
    (window as unknown as { callback: () => void }).callback = callback;
    const source = [
      "```mermaid",
      "flowchart LR",
      '  A["<b>Hi</b><script>alert(1)</script>"]',
      "  click A callback",
      "```",
    ].join("\n");
    const { container } = render(<Markdown source={source} />);
    const diagram = await screen.findByTestId("diagram-canvas", {}, { timeout: 15000 });
    expect(diagram.querySelector("svg")).not.toBeNull();
    expect(screen.queryByTestId("mermaid-diagram")).toBeNull();
    const box = diagram.querySelector('[data-canvas-box="A"]');
    expect(box).not.toBeNull();
    // The label is drawn as text: the markup in it is never an element.
    expect(box!.textContent).toBe("<b>Hi</b><script>alert(1)</script>");
    expect(diagram.querySelector("script")).toBeNull();
    expect(diagram.querySelector("b")).toBeNull();
    expect(diagram.innerHTML).not.toContain("<script");
    expect(diagram.innerHTML).not.toContain("<b>");
    expect(diagram.innerHTML.toLowerCase()).not.toContain("onclick");
    expect(diagram.innerHTML.toLowerCase()).not.toContain("javascript:");
    fireEvent.click(box!);
    fireEvent.click(box!.querySelector("text")!);
    expect(callback).not.toHaveBeenCalled();
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    delete (window as unknown as { callback?: unknown }).callback;
  });

  it("keeps the mermaid renderer out of the main bundle", () => {
    // The public entry (mermaid/dist/index.js) statically imports @mermaid-js/mermaid-base,
    // the module that defines render and initialize. registry.js there throws this text
    // from detect(), which render calls. CALLBACK_IGNORED lives only in diagram packages
    // that registry.gen.js lazy-loads, so it stays out of main even when mermaid core does not.
    const coreMarker = "No diagram type detected matching given configuration";
    const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
    execFileSync("pnpm", ["exec", "vite", "build"], { cwd: webRoot, stdio: "pipe", timeout: 180000 });
    const html = readFileSync(path.join(webRoot, "dist/index.html"), "utf8");
    const mainRef = html.match(/assets\/main-[^"]+\.js/)?.[0];
    expect(mainRef, html).toBeTruthy();
    const main = readFileSync(path.join(webRoot, "dist", mainRef!), "utf8");
    expect(main).not.toContain(coreMarker);
    const others = readdirSync(path.join(webRoot, "dist/assets")).filter(
      (name) => name.endsWith(".js") && name !== path.basename(mainRef!),
    );
    const split = others.some((name) =>
      readFileSync(path.join(webRoot, "dist/assets", name), "utf8").includes(coreMarker),
    );
    expect(split).toBe(true);
  }, 180000);
});

describe("GRPH-3306 mermaid dark theme", () => {
  it("passes the dark theme to mermaid.initialize together with strict security", async () => {
    const mermaid = (await import("mermaid")).default;
    const spy = vi.spyOn(mermaid, "initialize");
    // A state diagram stays with Mermaid (the canvas draws flowcharts), so this fence
    // reaches mermaid.initialize rather than the canvas.
    const source = [
      "```mermaid",
      "stateDiagram-v2",
      "  [*] --> Idle",
      "  Idle --> Running: start",
      "  Running --> [*]",
      "```",
    ].join("\n");
    render(<Markdown source={source} />);
    await screen.findByTestId("mermaid-diagram", {}, { timeout: 15000 });
    expect(spy).toHaveBeenCalledWith(
      expect.objectContaining({ theme: "dark", securityLevel: "strict" }),
    );
    spy.mockRestore();
  });
});

const RESOLVED = "@code:web/src/App.tsx";
const MISSING_CODE = "@code:web/src/missing.ts";
const RESOLVED_ITEM = "@item:GRPH-1";
const MISSING_ITEM = "@item:GRPH-999";
const RESOLVED_STACK = "@stack:web";
const MISSING_STACK = "@stack:gone";
const RESOLVED_PRD = "@prd:PRD-2#Diagram blocks";
const MISSING_PRD = "@prd:PRD-9#Renamed section";

const CITATION_VERDICTS: Record<string, CitationVerdict> = {
  [RESOLVED]: { resolved: true },
  [MISSING_CODE]: { resolved: false, reason: "moved file in the code graph" },
  [RESOLVED_ITEM]: { resolved: true },
  [MISSING_ITEM]: { resolved: false, reason: "missing item" },
  [RESOLVED_STACK]: { resolved: true },
  [MISSING_STACK]: { resolved: false, reason: "removed component" },
  [RESOLVED_PRD]: { resolved: true },
  [MISSING_PRD]: { resolved: false, reason: "renamed section" },
};

function token(raw: string): CitationToken {
  const found = citationsIn(raw)[0];
  if (!found) throw new Error(`no citation in ${raw}`);
  return found;
}

function expectCitationLink(root: ParentNode, raw: string, href: string, state: "resolved" | "unresolved") {
  const link = root.querySelector(`a[data-citation="${raw}"]`);
  expect(link, raw).not.toBeNull();
  expect(link!.getAttribute("href")).toBe(href);
  expect(link!.getAttribute("data-citation-state")).toBe(state);
  if (state === "resolved") {
    expect(link!.getAttribute("data-reason")).toBeNull();
    expect(root.querySelector(`[data-testid="unresolved-citation"][data-citation="${raw}"]`)).toBeNull();
  }
}

function expectUnresolved(root: ParentNode, raw: string, reason: string) {
  const link = root.querySelector(`a[data-citation="${raw}"]`);
  expect(link, raw).not.toBeNull();
  expect(link!.getAttribute("data-citation-state")).toBe("unresolved");
  expect(link!.getAttribute("data-citation-state")).not.toBe("resolved");
  expect(link!.getAttribute("data-reason")).toBe(reason);
  expect(root.textContent).toContain(`unresolved: ${reason}`);
  const listed = root.querySelector(`[data-testid="unresolved-citation"][data-citation="${raw}"]`);
  expect(listed).not.toBeNull();
  expect(listed!.textContent).toContain(raw);
  expect(listed!.textContent).toContain(reason);
  const list = root.querySelector("[data-testid=unresolved-citations]");
  const diagram = root.querySelector("svg");
  expect(list).not.toBeNull();
  expect(diagram).not.toBeNull();
  expect(list!.compareDocumentPosition(diagram!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
}

describe("GRPH-2704 diagram citations", () => {
  it("links each citation kind to its app route, including under a project tag", () => {
    expect(citationHref(token(RESOLVED), "/prds/PRD-2")).toBe("/code?sel=web%2Fsrc%2FApp.tsx");
    expect(citationHref(token(RESOLVED_ITEM), "/")).toBe("/tracker?select=GRPH-1");
    expect(citationHref(token(RESOLVED_STACK), "/stack")).toBe("/stack?component=web");
    expect(citationHref(token(RESOLVED_PRD), "/prds/PRD-2")).toBe("/prds/PRD-2#diagram-blocks");
    expect(sectionAnchor("Diagram blocks")).toBe("diagram-blocks");
    expect(citationHref(token(RESOLVED), "/p/GRPH/prds/PRD-2")).toBe("/p/GRPH/code?sel=web%2Fsrc%2FApp.tsx");
    expect(citationHref(token(MISSING_PRD), "/p/GRPH/tracker")).toBe("/p/GRPH/prds/PRD-9#renamed-section");
    expect(splitLabel("note @item:GRPH-1 tail")[1]).toMatchObject({ token: { raw: RESOLVED_ITEM } });
  });

  it("renders resolving and missing citations of each kind on a sketch node, and lists the missing ones above it", () => {
    const scene = {
      shapes: [
        {
          id: "a",
          kind: "rectangle",
          x: 0,
          y: 0,
          w: 200,
          h: 40,
          label: `${RESOLVED} ${MISSING_CODE} ${RESOLVED_ITEM} ${MISSING_ITEM} ${RESOLVED_STACK} ${MISSING_STACK}`,
          style: "",
        },
        { id: "b", kind: "text", x: 0, y: 60, w: 180, h: 24, label: RESOLVED_PRD, style: "" },
        { id: "c", kind: "ellipse", x: 0, y: 100, w: 180, h: 36, label: MISSING_PRD, style: "" },
      ],
      arrows: [],
    };
    const source = [
      "## Diagram blocks",
      "",
      "```sketch",
      JSON.stringify(scene),
      "```",
    ].join("\n");
    const { container } = render(<Markdown source={source} citationVerdicts={CITATION_VERDICTS} />);
    const drawing = container.querySelector("[data-testid=sketch-drawing]")!;
    expect(container.querySelector("#diagram-blocks")).not.toBeNull();
    expectCitationLink(drawing, RESOLVED, "/code?sel=web%2Fsrc%2FApp.tsx", "resolved");
    expectCitationLink(drawing, RESOLVED_ITEM, "/tracker?select=GRPH-1", "resolved");
    expectCitationLink(drawing, RESOLVED_STACK, "/stack?component=web", "resolved");
    expectCitationLink(drawing, RESOLVED_PRD, "/prds/PRD-2#diagram-blocks", "resolved");
    expectUnresolved(drawing, MISSING_CODE, "moved file in the code graph");
    expectUnresolved(drawing, MISSING_ITEM, "missing item");
    expectUnresolved(drawing, MISSING_STACK, "removed component");
    expectUnresolved(drawing, MISSING_PRD, "renamed section");
    expect(drawing.querySelectorAll("[data-testid=unresolved-citation]")).toHaveLength(4);
    expect(drawing.querySelector(`a[data-citation="${MISSING_CODE}"]`)!.getAttribute("data-citation-state")).not.toBe(
      "resolved",
    );
  });

  it("renders the same resolving and missing citations inside a mermaid node label", async () => {
    const source = [
      "```mermaid",
      "flowchart LR",
      `  A["${RESOLVED} ${MISSING_CODE}"]`,
      `  B["${RESOLVED_ITEM} ${MISSING_ITEM}"]`,
      `  C["${RESOLVED_STACK} ${MISSING_STACK}"]`,
      `  D["${RESOLVED_PRD}"]`,
      `  E["${MISSING_PRD}"]`,
      "```",
    ].join("\n");
    const { container } = render(<Markdown source={source} citationVerdicts={CITATION_VERDICTS} />);
    const diagram = await within(container).findByTestId("diagram-canvas", {}, { timeout: 15000 });
    expect(diagram.querySelector("svg")).not.toBeNull();
    expectCitationLink(diagram, RESOLVED, "/code?sel=web%2Fsrc%2FApp.tsx", "resolved");
    expectCitationLink(diagram, RESOLVED_ITEM, "/tracker?select=GRPH-1", "resolved");
    expectCitationLink(diagram, RESOLVED_STACK, "/stack?component=web", "resolved");
    expectCitationLink(diagram, RESOLVED_PRD, "/prds/PRD-2#diagram-blocks", "resolved");
    expectUnresolved(diagram, MISSING_CODE, "moved file in the code graph");
    expectUnresolved(diagram, MISSING_ITEM, "missing item");
    expectUnresolved(diagram, MISSING_STACK, "removed component");
    expectUnresolved(diagram, MISSING_PRD, "renamed section");
    expect(diagram.querySelectorAll('a[data-citation-state="resolved"]')).toHaveLength(4);
    expect(diagram.querySelectorAll('a[data-citation-state="unresolved"]')).toHaveLength(4);
  });
});

function EditorHarness({ initial }: { initial: string }) {
  const [value, setValue] = React.useState(initial);
  return (
    <div>
      <Markdown source={value} onChange={setValue} />
      <textarea data-testid="edited-body" readOnly value={value} />
    </div>
  );
}

function editedBody(): string {
  return (screen.getByTestId("edited-body") as HTMLTextAreaElement).value;
}

describe("GRPH-2708 visual editor", () => {
  const sketchFence = [
    "```sketch",
    '{"shapes":[{"id":"a","kind":"rectangle","x":0,"y":0,"w":10,"h":10,"label":"A","style":{}}],"arrows":[]}',
    "```",
  ].join("\n");

  const flowchartDoc = [
    "Intro line.",
    "",
    "```mermaid",
    "flowchart TD",
    "    A[Start]",
    "    A --> B",
    "    B[End]",
    "    C[Keep]",
    "%% note",
    "```",
    "",
    sketchFence,
    "",
    "After the diagram.",
  ].join("\n");

  it("writes a flowchart edit into that block and leaves every other byte", () => {
    render(<EditorHarness initial={flowchartDoc} />);
    fireEvent.click(screen.getByTestId("diagram-add-node"));
    fireEvent.change(screen.getByLabelText("Label for N1"), { target: { value: "Ready" } });
    fireEvent.change(screen.getByTestId("diagram-connect-from"), { target: { value: "N1" } });
    fireEvent.change(screen.getByTestId("diagram-connect-to"), { target: { value: "C" } });
    fireEvent.click(screen.getByTestId("diagram-connect"));
    fireEvent.change(screen.getByLabelText("Shape for B"), { target: { value: "diamond" } });
    const edge = screen.getAllByTestId("diagram-edge").find(
      (item) => item.getAttribute("data-from") === "A" && item.getAttribute("data-to") === "B",
    );
    fireEvent.click(within(edge!).getByTestId("diagram-delete-edge"));

    const expected = [
      "Intro line.",
      "",
      "```mermaid",
      "flowchart TD",
      "    A[Start]",
      "    B{End}",
      "    C[Keep]",
      "%% note",
      "    N1[Ready]",
      "    N1 --> C",
      "```",
      "",
      sketchFence,
      "",
      "After the diagram.",
    ].join("\n");
    expect(editedBody()).toBe(expected);
  });

  it("opens a state diagram and an ER diagram in the visual editor", () => {
    const { unmount } = render(<EditorHarness initial={"```mermaid\nstateDiagram-v2\n  [*] --> Idle\n```"} />);
    expect(screen.getByTestId("diagram-editor").getAttribute("data-diagram-kind")).toBe("state");
    expect(screen.queryByTestId("diagram-text-editor")).toBeNull();
    unmount();
    render(<EditorHarness initial={"```mermaid\nerDiagram\n  CUSTOMER ||--o{ ORDER : places\n```"} />);
    expect(screen.getByTestId("diagram-editor").getAttribute("data-diagram-kind")).toBe("er");
    expect(screen.queryByTestId("diagram-text-editor")).toBeNull();
  });

  it("opens an unsupported diagram type in the text editor and names the type", () => {
    const source = ["Before", "", "```mermaid", "sequenceDiagram", "  Alice->>Bob: hi", "```", "", "After"].join("\n");
    render(<EditorHarness initial={source} />);
    const note = screen.getByTestId("diagram-editor-note");
    expect(note.textContent).toContain("sequenceDiagram");
    expect(screen.queryByTestId("diagram-add-node")).toBeNull();
    const area = screen.getByTestId("diagram-source") as HTMLTextAreaElement;
    expect(area.value).toContain("Alice->>Bob: hi");
    fireEvent.change(area, { target: { value: "sequenceDiagram\n  Alice->>Bob: edited" } });
    expect(editedBody()).toBe(
      ["Before", "", "```mermaid", "sequenceDiagram", "  Alice->>Bob: edited", "```", "", "After"].join("\n"),
    );
  });

  it("keeps a sketch arrow attached when its shape moves and writes the new position", () => {
    const scene: SketchScene = {
      shapes: [
        { id: "a", kind: "rectangle", x: 10, y: 10, w: 40, h: 20, label: "A", style: {} },
        { id: "b", kind: "ellipse", x: 120, y: 10, w: 40, h: 20, label: "B", style: {} },
      ],
      arrows: [{ from: "a", to: "b", label: "go" }],
    };
    const source = ["Head", "", "```sketch", serialiseSketch(scene), "```", "", "Tail"].join("\n");
    const { container } = render(<EditorHarness initial={source} />);
    const arrow = container.querySelector("[data-testid=sketch-arrow] line");
    const before = arrow?.getAttribute("x1");
    const shape = container.querySelector('[data-shape-id="a"]')!;
    fireEvent.pointerDown(shape, { clientX: 0, clientY: 0, pointerId: 1 });
    fireEvent.pointerMove(shape, { clientX: 25, clientY: 4, pointerId: 1 });
    fireEvent.pointerUp(shape, { clientX: 25, clientY: 4, pointerId: 1 });

    const next = editedBody();
    expect(next.startsWith("Head\n\n```sketch\n")).toBe(true);
    expect(next.endsWith("\n```\n\nTail")).toBe(true);
    const open = next.indexOf("```sketch\n") + "```sketch\n".length;
    const body = next.slice(open, next.indexOf("\n```", open));
    const parsed = parseSketch(body);
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.scene.shapes.find((item) => item.id === "a")).toMatchObject({ x: 35, y: 14 });
    expect(parsed.scene.shapes.find((item) => item.id === "b")).toMatchObject({ x: 120, y: 10 });
    expect(parsed.scene.arrows).toEqual([{ from: "a", to: "b", label: "go" }]);
    const moved = container.querySelector("[data-testid=sketch-arrow] line");
    expect(moved?.getAttribute("x1")).not.toBe(before);
  });
});

function citedSketch(label: string): string {
  return [
    "```sketch",
    JSON.stringify({
      shapes: [{ id: "n", kind: "rectangle", x: 0, y: 0, w: 80, h: 32, label, style: "" }],
      arrows: [],
    }),
    "```",
  ].join("\n");
}

const SEVERAL = [
  citedSketch("Retry @item:GRPH-1"),
  "",
  citedSketch('Box @code:web/src/lib/markdown.tsx and @prd:PRD-2#Rendering and failure states'),
].join("\n");

const PROJECT = { id: "core", tag: "GRPH", name: "GraphBan" } as Project;

function hold<T>() {
  let resolve: (value: T) => void = () => {};
  let reject: (reason?: unknown) => void = () => {};
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderDocument(source: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/p/GRPH/prds"]}>
        <Markdown source={source} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function states(): string[] {
  return screen.getAllByTestId("citation-state").map((el) => el.textContent ?? "");
}

describe("GRPH-2705 citation checks", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("reads @code, @item, @prd and @stack tokens, and a heading runs to the next token", () => {
    expect(extractCitationTokens('see @code:web/src/App.tsx] and @item:GRPH-1.')).toEqual([
      "@code:web/src/App.tsx",
      "@item:GRPH-1",
    ]);
    expect(
      extractCitationTokens("@prd:PRD-2#Rendering and failure states @stack:api"),
    ).toEqual(["@prd:PRD-2#Rendering and failure states", "@stack:api"]);
    expect(extractCitationTokens("@nope:x @code:")).toEqual([]);
  });

  it("draws several diagrams before the one request answers, with every citation checking", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    renderDocument(SEVERAL);

    expect(screen.getAllByTestId("sketch-diagram")).toHaveLength(2);
    expect(states()).toEqual(["checking", "checking", "checking"]);

    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));
    expect(screen.getAllByTestId("sketch-diagram")).toHaveLength(2);
    expect(states()).toEqual(["checking", "checking", "checking"]);
    expect(resolve.mock.calls[0][0]).toBe("core");
    expect(resolve.mock.calls[0][1]).toEqual([
      "@item:GRPH-1",
      "@code:web/src/lib/markdown.tsx",
      "@prd:PRD-2#Rendering and failure states",
    ]);
    expect(diagramCitationTokens(SEVERAL)).toEqual(resolve.mock.calls[0][1]);
  });

  it("sends every citation in one request however many diagrams the document holds", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    const labels = Array.from({ length: 6 }, (_, i) => citedSketch(`Step @item:GRPH-${i + 1}`));
    renderDocument(labels.join("\n\n"));

    expect(screen.getAllByTestId("sketch-diagram")).toHaveLength(6);
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));
    expect(resolve.mock.calls[0][1]).toEqual([
      "@item:GRPH-1",
      "@item:GRPH-2",
      "@item:GRPH-3",
      "@item:GRPH-4",
      "@item:GRPH-5",
      "@item:GRPH-6",
    ]);
    expect(states().every((state) => state === "checking")).toBe(true);
  });

  it("a failed request marks every citation could not check, never resolved or unresolved", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    renderDocument(SEVERAL);
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));

    gate.reject(new Error("down"));
    await waitFor(() => expect(states()).toEqual(["could not check", "could not check", "could not check"]));
    expect(screen.getAllByTestId("diagram-citation").map((el) => el.getAttribute("data-citation-state"))).toEqual([
      "could-not-check",
      "could-not-check",
      "could-not-check",
    ]);
    expect(screen.queryByText("resolved")).toBeNull();
    expect(screen.queryByText("unresolved")).toBeNull();
    expect(resolve).toHaveBeenCalledTimes(1);
    expect(screen.getAllByTestId("sketch-diagram")).toHaveLength(2);
  });

  it("a finished check shows resolved and unresolved, which a failure does not", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    renderDocument(citedSketch("Retry @item:GRPH-1 @item:NO-SUCH"));
    await waitFor(() => expect(screen.getAllByTestId("citation-state")).toHaveLength(2));

    gate.resolve({
      citations: [
        { token: "@item:GRPH-1", status: "resolved", reason: "" },
        { token: "@item:NO-SUCH", status: "unresolved", reason: "no such item" },
      ],
    });
    await waitFor(() => expect(states()).toEqual(["resolved", "unresolved"]));
    expect(screen.getByTestId("citation-reason").textContent).toContain("no such item");
    expect(screen.queryByText("could not check")).toBeNull();
  });

  it("does not ask when a diagram cites nothing", () => {
    const resolve = vi.spyOn(api, "resolveDiagramCitations");
    render(<Markdown source={citedSketch("Retry")} />);
    expect(screen.getByTestId("sketch-diagram")).toBeTruthy();
    expect(screen.queryByTestId("citation-state")).toBeNull();
    expect(resolve).not.toHaveBeenCalled();
  });
});

describe("GRPH-2709 diagram modes", () => {
  it("opens a mermaid block the visual editor cannot parse in the text editor with a note", () => {
    const source = ["```mermaid", "flowchart TD", "  A[Start] -->", "```"].join("\n");
    render(<EditorHarness initial={source} />);
    const note = screen.getByTestId("diagram-editor-note");
    expect(note.textContent).toContain("could not parse");
    expect(screen.getByTestId("diagram-text-editor")).toBeTruthy();
    expect((screen.getByTestId("diagram-source") as HTMLTextAreaElement).value).toContain("A[Start] -->");
    expect(screen.queryByTestId("diagram-editor")).toBeNull();
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("text");
  });

  it("keeps one mode open, and switching from text to visual shows the edited text", () => {
    render(<EditorHarness initial={"```mermaid\nflowchart TD\n  A[Start]\n```"} />);
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("visual");
    expect(screen.queryByTestId("diagram-text-editor")).toBeNull();
    expect(screen.getByLabelText("Label for A")).toHaveValue("Start");

    fireEvent.click(screen.getByTestId("diagram-mode-text"));
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("text");
    expect(screen.queryByTestId("diagram-editor")).toBeNull();
    const area = screen.getByTestId("diagram-source") as HTMLTextAreaElement;
    expect(area.value).toContain("A[Start]");

    fireEvent.change(area, { target: { value: "flowchart TD\n  A[Ready]" } });
    fireEvent.click(screen.getByTestId("diagram-mode-visual"));

    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("visual");
    expect(screen.queryByTestId("diagram-text-editor")).toBeNull();
    expect(screen.getByLabelText("Label for A")).toHaveValue("Ready");
    expect(editedBody()).toBe("```mermaid\nflowchart TD\n  A[Ready]\n```");
  });

  it("re-parses on the way back to visual and stays in text when that edit does not parse", () => {
    render(<EditorHarness initial={"```mermaid\nflowchart TD\n  A[Start]\n```"} />);
    fireEvent.click(screen.getByTestId("diagram-mode-text"));
    const area = screen.getByTestId("diagram-source") as HTMLTextAreaElement;
    fireEvent.change(area, { target: { value: "flowchart TD\n  A[Start] -->" } });
    fireEvent.click(screen.getByTestId("diagram-mode-visual"));
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("text");
    expect(screen.getByTestId("diagram-editor-note").textContent).toContain("could not parse");
    expect(screen.queryByTestId("diagram-editor")).toBeNull();
    expect((screen.getByTestId("diagram-source") as HTMLTextAreaElement).value).toContain("A[Start] -->");
    expect(editedBody()).toBe("```mermaid\nflowchart TD\n  A[Start] -->\n```");
  });

  it("keeps node ids and leaves untouched lines byte for byte after a mode round-trip", () => {
    const source = ["```mermaid", "flowchart TD", "    A[Start]", "    B[End]", "%% keep", "```"].join("\n");
    render(<EditorHarness initial={source} />);
    fireEvent.click(screen.getByTestId("diagram-mode-text"));
    fireEvent.click(screen.getByTestId("diagram-mode-visual"));
    expect(editedBody()).toBe(source);
    expect(screen.getByLabelText("Label for A")).toHaveValue("Start");
    fireEvent.change(screen.getByLabelText("Label for A"), { target: { value: "Ready" } });
    expect(screen.getByLabelText("Label for A")).toHaveValue("Ready");
    expect(screen.getByLabelText("Label for B")).toHaveValue("End");
    expect(editedBody()).toBe(
      ["```mermaid", "flowchart TD", "    A[Ready]", "    B[End]", "%% keep", "```"].join("\n"),
    );
  });

  it("keeps an ER entity block in the visual editor, including a node the editor just added", () => {
    const body = ["erDiagram", "  CUSTOMER ||--o{ ORDER : places", "  CUSTOMER {", "    string name", "  }"].join("\n");
    render(<EditorHarness initial={["```mermaid", body, "```"].join("\n")} />);
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("visual");
    expect(screen.queryByTestId("diagram-editor-note")).toBeNull();
    expect(screen.getByTestId("diagram-editor").getAttribute("data-diagram-kind")).toBe("er");
    fireEvent.click(screen.getByTestId("diagram-add-node"));
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("visual");
    expect(screen.getByLabelText("Label for E1")).toHaveValue("E1");
    expect(editedBody()).toBe(["```mermaid", body, "  E1 {", "  }", "```"].join("\n"));
  });

  it("opens an ER line outside an entity block, and an unclosed block, in the text editor", () => {
    const stray = ["```mermaid", "erDiagram", "  CUSTOMER ||--o{ ORDER : places", "  nope", "```"].join("\n");
    const { unmount } = render(<EditorHarness initial={stray} />);
    expect(screen.getByTestId("diagram-editor-note").textContent).toContain("could not parse");
    expect(screen.queryByTestId("diagram-editor")).toBeNull();
    unmount();
    const unclosed = ["```mermaid", "erDiagram", "  CUSTOMER {", "    string name", "```"].join("\n");
    render(<EditorHarness initial={unclosed} />);
    expect(screen.getByTestId("diagram-editor-note").textContent).toContain("could not parse");
    expect(screen.queryByTestId("diagram-editor")).toBeNull();
  });
});

describe("GRPH-3003 citations in every body", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  const WHOLE_PRD = "@prd:PRD-3";
  const DOC = "@doc:DOC-7";
  /** Every kind, each with the route it must link to from a flat page. */
  const KINDS: [string, string][] = [
    [RESOLVED, "/code?sel=web%2Fsrc%2FApp.tsx"],
    [RESOLVED_ITEM, "/tracker?select=GRPH-1"],
    [WHOLE_PRD, "/prds/PRD-3"],
    [RESOLVED_PRD, "/prds/PRD-2#diagram-blocks"],
    [RESOLVED_STACK, "/stack?component=web"],
    [DOC, "/prds/documents/DOC-7"],
  ];
  const ALL_RESOLVED: Record<string, CitationVerdict> = Object.fromEntries(
    KINDS.map(([raw]) => [raw, { resolved: true }]),
  );

  it("links @prd:<id> to the whole PRD and @doc:<id> to the document reader, under a project tag too", () => {
    expect(citationHref(token(WHOLE_PRD), "/p/GRPH/tracker")).toBe("/p/GRPH/prds/PRD-3");
    expect(citationHref(token(DOC), "/p/GRPH/prds")).toBe("/p/GRPH/prds/documents/DOC-7");
    expect(token(WHOLE_PRD)).toMatchObject({ kind: "prd", target: "PRD-3" });
    expect(token(WHOLE_PRD).section).toBeUndefined();
  });

  it("renders every kind as a link to its route in a paragraph, a list item, a heading and a diagram label", () => {
    const prose = `See ${KINDS.map(([raw]) => raw).filter((raw) => raw !== RESOLVED_PRD).join(", ")} and ${RESOLVED_PRD}.`;
    const label = KINDS.map(([raw]) => raw).join(" ");
    const source = [
      `## Cites ${RESOLVED_ITEM}`,
      "",
      prose,
      "",
      ...KINDS.map(([raw]) => `- item ${raw}`),
      "",
      citedSketch(label),
    ].join("\n");
    const { container } = render(<Markdown source={source} citationVerdicts={ALL_RESOLVED} />);
    const paragraph = container.querySelector("p")!;
    const list = container.querySelector("ul")!;
    const heading = container.querySelector("h2")!;
    const drawing = container.querySelector("[data-testid=sketch-drawing]")!;
    for (const [raw, href] of KINDS) {
      expectCitationLink(paragraph, raw, href, "resolved");
      expectCitationLink(list, raw, href, "resolved");
      expectCitationLink(drawing, raw, href, "resolved");
    }
    expectCitationLink(heading, RESOLVED_ITEM, "/tracker?select=GRPH-1", "resolved");
    expect(paragraph.querySelectorAll("a[data-citation]")).toHaveLength(KINDS.length);
    expect(list.querySelectorAll("a[data-citation]")).toHaveLength(KINDS.length);
    // The sentence goes on after the tokens: their punctuation is not part of a link.
    expect(paragraph.textContent).toContain(`${RESOLVED}, ${RESOLVED_ITEM}`);
  });

  it("renders every kind in a mermaid node label as a link to its route", async () => {
    const source = ["```mermaid", "flowchart LR", ...KINDS.map(([raw], i) => `  N${i}["${raw}"]`), "```"].join("\n");
    const { container } = render(<Markdown source={source} citationVerdicts={ALL_RESOLVED} />);
    const diagram = await within(container).findByTestId("diagram-canvas", {}, { timeout: 15000 });
    for (const [raw, href] of KINDS) expectCitationLink(diagram, raw, href, "resolved");
  });

  it("a heading in prose ends at a sentence mark or the end of its line, not at the end of the paragraph", () => {
    expect(documentCitationTokens("See @prd:PRD-2#Goals, then the rest.")).toEqual(["@prd:PRD-2#Goals"]);
    expect(documentCitationTokens("Per @prd:PRD-2#Non-goals\nthe next line is prose.")).toEqual(["@prd:PRD-2#Non-goals"]);
    expect(documentCitationTokens("(cites @prd:PRD-2#Storage port) and @prd:PRD-4.")).toEqual([
      "@prd:PRD-2#Storage port",
      "@prd:PRD-4",
    ]);
    // A diagram label still runs to its end, as before.
    expect(extractCitationTokens("@prd:PRD-2#Failure and switching, part 2")).toEqual([
      "@prd:PRD-2#Failure and switching, part 2",
    ]);
  });

  it("a token in a code span or a non-diagram fence is text and is not sent for resolving", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    const source = [
      "Cites @item:GRPH-1 but not `@item:GRPH-5` in code.",
      "",
      "- also not `@doc:DOC-9`",
      "",
      "```text",
      "@item:GRPH-6 @prd:PRD-8",
      "```",
    ].join("\n");
    const { container } = renderDocument(source);
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));
    expect(resolve.mock.calls[0][1]).toEqual(["@item:GRPH-1"]);
    expect(documentCitationTokens(source)).toEqual(["@item:GRPH-1"]);
    for (const raw of ["@item:GRPH-5", "@doc:DOC-9", "@item:GRPH-6", "@prd:PRD-8"]) {
      expect(container.querySelector(`a[data-citation="${raw}"]`), raw).toBeNull();
      expect(container.textContent).toContain(raw);
    }
    expect(container.querySelector('a[data-citation="@item:GRPH-1"]')).not.toBeNull();
  });

  it("a prose citation reads checking, then resolved or unresolved with its reason, from the one request", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    const { container } = renderDocument("Cites @item:GRPH-1 and @item:NO-SUCH.");
    const state = (raw: string) => container.querySelector(`a[data-citation="${raw}"]`)!.getAttribute("data-citation-state");
    expect(state("@item:GRPH-1")).toBe("checking");
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));
    expect(state("@item:NO-SUCH")).toBe("checking");

    gate.resolve({
      citations: [
        { token: "@item:GRPH-1", status: "resolved", reason: "" },
        { token: "@item:NO-SUCH", status: "unresolved", reason: "no such item" },
      ],
    });
    await waitFor(() => expect(state("@item:GRPH-1")).toBe("resolved"));
    expect(state("@item:NO-SUCH")).toBe("unresolved");
    const missing = container.querySelector('a[data-citation="@item:NO-SUCH"]')!;
    expect(missing.getAttribute("data-reason")).toBe("no such item");
    // The route reads the browser path, as diagram links do; MemoryRouter leaves it at "/".
    expect(missing.getAttribute("href")).toBe("/tracker?select=NO-SUCH");
    expect(container.textContent).toContain("unresolved: no such item");
  });

  it("a failed request leaves a prose citation could not check, never resolved or unresolved", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    const { container } = renderDocument("- Cites @code:web/src/App.tsx");
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));
    gate.reject(new Error("down"));
    const link = () => container.querySelector('a[data-citation="@code:web/src/App.tsx"]')!;
    await waitFor(() => expect(link().getAttribute("data-citation-state")).toBe("could-not-check"));
    expect(link().getAttribute("title")).toBe("could not check");
    expect(container.textContent).not.toContain("unresolved");
  });

  it("prose and two diagrams resolve in one request", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    renderDocument(["Intro cites @doc:DOC-7.", "", SEVERAL].join("\n"));
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));
    expect(resolve.mock.calls[0][1]).toEqual([
      "@doc:DOC-7",
      "@item:GRPH-1",
      "@code:web/src/lib/markdown.tsx",
      "@prd:PRD-2#Rendering and failure states",
    ]);
    await new Promise((r) => setTimeout(r, 50));
    expect(resolve).toHaveBeenCalledTimes(1);
  });

  it("labels a resolved idea citation as Idea (GRPH-3257)", async () => {
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    vi.spyOn(api, "resolveDiagramCitations").mockResolvedValue({
      citations: [{ token: "@doc:DOC-idea", status: "resolved", reason: "", label: "idea" }],
    });
    const { container } = renderDocument("See @doc:DOC-idea.");
    await waitFor(() =>
      expect(container.querySelector('a[data-citation="@doc:DOC-idea"]')!.getAttribute("data-citation-state")).toBe("resolved"),
    );
    expect(screen.getByTestId("citation-idea-label")).toHaveTextContent("Idea");
  });
});

describe("GRPH-3237 a diagram the canvas cannot read", () => {
  it("is drawn by Mermaid with the reason shown", async () => {
    const source = [
      "```mermaid",
      "sequenceDiagram",
      "  Alice->>Bob: Hello",
      "  par both",
      "    Alice->>Bob: Again",
      "  end",
      "```",
    ].join("\n");
    render(<Markdown source={source} />);
    const diagram = await screen.findByTestId("mermaid-diagram", {}, { timeout: 15000 });
    expect(diagram.querySelector("svg")).not.toBeNull();
    expect(screen.getByTestId("diagram-canvas-reason").textContent).toBe(
      "Drawn by Mermaid: the canvas does not read par blocks in a sequenceDiagram yet.",
    );
  });

  it("reads a sequence diagram in the sequence reader, not Mermaid (GRPH-3254)", async () => {
    const source = [
      "```mermaid",
      "sequenceDiagram",
      "  Alice->>Bob: Hello",
      "  alt ok",
      "    Bob-->>Alice: Hi",
      "  else denied",
      "    Bob-->>Alice: No",
      "  end",
      "```",
    ].join("\n");
    render(<Markdown source={source} />);
    const reader = await screen.findByTestId("sequence-reader");
    expect(reader.textContent).toContain("Hello");
    expect(screen.queryByTestId("mermaid-diagram")).toBeNull();
    expect(screen.queryByTestId("mermaid-pending")).toBeNull();
  });

  it("names the flowchart line it cannot read, and says nothing for one it can", async () => {
    const unreadable = ["```mermaid", "flowchart LR", "  a --> b", "  a & b --> c", "```"].join("\n");
    const { unmount } = render(<Markdown source={unreadable} />);
    await screen.findByTestId("mermaid-diagram", {}, { timeout: 15000 });
    expect(screen.getByTestId("diagram-canvas-reason").textContent).toBe(
      "Drawn by Mermaid: the canvas cannot read line 3: a & b --> c.",
    );
    unmount();
    const readable = [
      "```mermaid",
      "flowchart LR",
      '  subgraph server["Graphban server"]',
      '    web["Web app"]',
      "  end",
      '  browser["Browser"] -->|HTTPS| web',
      '  %% flow "A person signs in"',
      "  %%   1. browser > web: Opens the sign-in page",
      "```",
    ].join("\n");
    render(<Markdown source={readable} />);
    await screen.findByTestId("diagram-canvas", {}, { timeout: 15000 });
    expect(screen.queryByTestId("mermaid-diagram")).toBeNull();
    expect(screen.queryByTestId("diagram-canvas-reason")).toBeNull();
  });

  it("GRPH-3369: says a state diagram's flows and groups are not shown", async () => {
    const source = [
      "```mermaid",
      "stateDiagram-v2",
      "  [*] --> Ready",
      "  Ready --> Held: claim",
      '  %% group live "Live": Ready, Held',
      '  %% flow "Claim"',
      "  %%   1. Ready > Held: An agent claims it",
      "```",
    ].join("\n");
    render(<Markdown source={source} />);
    await screen.findByTestId("mermaid-diagram", {}, { timeout: 15000 });
    expect(screen.getByTestId("diagram-canvas-reason").textContent).toBe(
      "Drawn by Mermaid: flows and groups are not shown for stateDiagram-v2 diagrams.",
    );
    expect(screen.queryByTestId("diagram-canvas")).toBeNull();
  });
});

describe("GRPH-3238 canvas groups", () => {
  it("closing a group with three connections to one neighbor draws one, and opening it draws three", async () => {
    const source = [
      "```mermaid",
      "flowchart LR",
      '  subgraph g["Group"]',
      "    a[A]",
      "    b[B]",
      "    c[C]",
      "  end",
      "  n[Neighbor]",
      "  a --> n",
      "  b --> n",
      "  c --> n",
      "```",
    ].join("\n");
    render(<Markdown source={source} />);
    const canvas = await screen.findByTestId("diagram-canvas", {}, { timeout: 15000 });
    const connections = () => [...canvas.querySelectorAll("[data-canvas-connection]")];
    expect(connections()).toHaveLength(3);
    fireEvent.click(screen.getByText("Group"));
    const closed = canvas.querySelector('[data-canvas-group="g"]');
    expect(closed).toHaveAttribute("data-closed", "true");
    expect(closed?.textContent).toContain("3 boxes");
    expect(connections()).toHaveLength(1);
    fireEvent.click(closed!);
    expect(connections()).toHaveLength(3);
  });

  it("draws a flowchart that loops back to its start and one with two connections between two boxes", async () => {
    const source = [
      "```mermaid",
      "flowchart LR",
      "  start[Sign in] --> check{Password ok?}",
      "  check -->|no| start",
      "  check -->|yes| home[Home]",
      "```",
      "",
      "```mermaid",
      "flowchart LR",
      "  web -->|asks| api",
      "  api -->|answers| web",
      "  web -->|retries| api",
      "```",
    ].join("\n");
    render(<Markdown source={source} />);
    const [flow, pair] = await screen.findAllByTestId("diagram-canvas", {}, { timeout: 15000 });
    const read = (canvas: HTMLElement) => ({
      boxes: [...canvas.querySelectorAll("[data-canvas-box]")].map((el) => el.getAttribute("data-canvas-box")),
      connections: [...canvas.querySelectorAll("[data-canvas-connection]")].map(
        (el) => `${el.getAttribute("data-from")}>${el.getAttribute("data-to")}:${el.textContent}`,
      ),
    });
    expect(read(flow)).toEqual({
      boxes: ["check", "home", "start"],
      connections: ["start>check:", "check>start:no", "check>home:yes"],
    });
    expect(read(pair)).toEqual({
      boxes: ["api", "web"],
      connections: ["web>api:asks", "api>web:answers", "web>api:retries"],
    });
    expect(screen.queryByTestId("mermaid-diagram")).toBeNull();
  });
});

describe("GRPH-3250 editing on the canvas", () => {
  const flowDoc = ["Intro.", "", "```mermaid", "flowchart TD", "    A[Start]", "```", "", "After."].join("\n");

  it("offers the canvas on a draft and writes an add into that fence only", () => {
    render(<EditorHarness initial={flowDoc} />);
    fireEvent.click(screen.getByTestId("diagram-mode-canvas"));
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("canvas");
    fireEvent.click(screen.getByTestId("canvas-add-box"));
    expect(editedBody()).toBe(flowDoc.replace("    A[Start]", '    A[Start]\n    N1["New"]'));
  });

  it("a locked PRD's canvas shows no editing controls", () => {
    render(
      <MemoryRouter>
        <Markdown source={flowDoc} onChange={() => {}} diagramLocked={{ prdId: "GRPH-P2" }} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByTestId("diagram-mode-canvas"));
    expect(screen.getByTestId("diagram-block").getAttribute("data-diagram-mode")).toBe("canvas");
    expect(screen.queryByTestId("canvas-edit-bar")).toBeNull();
  });
});

describe("GRPH-3303 tables, quotes, deep headings and nested lists", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders a table with header cells, and a citation in a cell as a link", () => {
    const source = [
      "| Part | Build | Run |",
      "| --- | --- | --- |",
      "| Specs | drafts @item:GRPH-1 | reads |",
    ].join("\n");
    const { container } = render(
      <Markdown source={source} citationVerdicts={{ "@item:GRPH-1": { resolved: true } }} />,
    );
    const table = container.querySelector("table");
    expect(table).not.toBeNull();
    expect([...table!.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual([
      "Part",
      "Build",
      "Run",
    ]);
    expect([...table!.querySelectorAll("tbody td")].map((td) => td.textContent)).toEqual([
      "Specs",
      "drafts @item:GRPH-1",
      "reads",
    ]);
    expectCitationLink(table!, "@item:GRPH-1", "/tracker?select=GRPH-1", "resolved");
    // The raw pipes and the divider row are gone: it is a table, not a run-on line.
    expect(container.textContent).not.toContain("|");
    expect(container.textContent).not.toContain("---");
    expect(documentCitationTokens(source)).toEqual(["@item:GRPH-1"]);
  });

  it("renders a two-line quote as one blockquote without > characters, citation included", () => {
    const source = "> first line @item:GRPH-1\n> second line";
    const { container } = render(
      <Markdown source={source} citationVerdicts={{ "@item:GRPH-1": { resolved: true } }} />,
    );
    const quotes = container.querySelectorAll("blockquote");
    expect(quotes).toHaveLength(1);
    expect(quotes[0].textContent).toContain("first line");
    expect(quotes[0].textContent).toContain("second line");
    expect(quotes[0].textContent).not.toContain(">");
    expectCitationLink(quotes[0], "@item:GRPH-1", "/tracker?select=GRPH-1", "resolved");
    expect(documentCitationTokens(source)).toEqual(["@item:GRPH-1"]);
  });

  it("renders #### to ###### as headings, not paragraphs", () => {
    const { container } = render(
      <Markdown source={"#### Small\n##### Smaller\n###### Smallest"} />,
    );
    for (const [tag, text] of [
      ["h4", "Small"],
      ["h5", "Smaller"],
      ["h6", "Smallest"],
    ] as const) {
      const el = container.querySelector(tag);
      expect(el, tag).not.toBeNull();
      expect(el!.textContent).toBe(text);
    }
    expect(container.textContent).not.toContain("#");
    expect(container.querySelector("p")).toBeNull();
  });

  it("renders a nested list inside its parent item and keeps a wrapped bullet one item", () => {
    // The wrap under "a bullet that wraps" has no indent. Two spaces still continue
    // the following item. Either way the line stays in that li, not a new paragraph.
    const source = [
      "- parent",
      "  - child one",
      "  - child two",
      "- a bullet that wraps",
      "onto a second line",
      "- indented wrap",
      "  stays one item",
      "- last",
    ].join("\n");
    const { container } = render(<Markdown source={source} />);
    const lists = container.querySelectorAll("ul");
    expect(lists).toHaveLength(2); // the outer list and one nested inside its first item
    const topItems = [...lists[0].children].filter((el) => el.tagName === "LI");
    expect(topItems).toHaveLength(4);
    const nested = topItems[0].querySelector("ul");
    expect(nested).not.toBeNull();
    expect([...nested!.querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "child one",
      "child two",
    ]);
    expect(topItems[1].textContent!.replace(/\s+/g, " ")).toBe(
      "a bullet that wraps onto a second line",
    );
    expect(topItems[2].textContent!.replace(/\s+/g, " ")).toBe("indented wrap stays one item");
    expect(topItems[3].textContent).toBe("last");
    // No stray paragraph: the wrap and the children stayed in the list.
    expect(container.querySelectorAll("p")).toHaveLength(0);
  });

  it("keeps an unindented wrap in the item and leaves the next block outside it", () => {
    const source = [
      "- a bullet that wraps",
      "onto a second line",
      "- last",
      "#### Heading",
      "> a quote",
      "---",
      "```",
      "code",
      "```",
      "| A | B |",
      "| --- | --- |",
      "| c | d |",
      "",
      "a paragraph",
    ].join("\n");
    const { container } = render(<Markdown source={source} />);
    const topItems = [...container.querySelectorAll("ul")[0].children].filter((el) => el.tagName === "LI");
    expect(topItems).toHaveLength(2);
    expect(topItems[0].textContent!.replace(/\s+/g, " ").trim()).toBe(
      "a bullet that wraps onto a second line",
    );
    expect(topItems[1].textContent).toBe("last");
    expect(topItems[0].querySelector("h4, blockquote, hr, pre, table, p")).toBeNull();
    expect(container.querySelector("h4")!.textContent).toBe("Heading");
    expect(container.querySelector("blockquote")!.textContent).toBe("a quote");
    expect(container.querySelector("hr")).not.toBeNull();
    expect(container.querySelector("pre")!.textContent).toBe("code");
    const table = container.querySelector("table")!;
    expect([...table.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["A", "B"]);
    expect([...table.querySelectorAll("tbody td")].map((td) => td.textContent)).toEqual(["c", "d"]);
    expect(container.querySelector("p")!.textContent).toBe("a paragraph");
  });

  it("finds citations in a table cell, a quote and a nested item, and resolves them in one request", async () => {
    const gate = hold<DiagramCitationBatch>();
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    const resolve = vi.spyOn(api, "resolveDiagramCitations").mockReturnValue(gate.promise);
    const source = [
      "| Part | Owner |",
      "| --- | --- |",
      "| Specs | @item:GRPH-1 |",
      "",
      "> quoted @doc:DOC-7",
      "",
      "- parent",
      "  - child @code:web/src/App.tsx",
    ].join("\n");
    const { container } = renderDocument(source);
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));
    expect(resolve.mock.calls[0][1]).toEqual([
      "@item:GRPH-1",
      "@doc:DOC-7",
      "@code:web/src/App.tsx",
    ]);
    gate.resolve({
      citations: [
        { token: "@item:GRPH-1", status: "resolved", reason: "" },
        { token: "@doc:DOC-7", status: "resolved", reason: "" },
        { token: "@code:web/src/App.tsx", status: "resolved", reason: "" },
      ],
    });
    const state = (raw: string) =>
      container.querySelector(`a[data-citation="${raw}"]`)!.getAttribute("data-citation-state");
    await waitFor(() => expect(state("@item:GRPH-1")).toBe("resolved"));
    expect(state("@doc:DOC-7")).toBe("resolved");
    expect(state("@code:web/src/App.tsx")).toBe("resolved");
    expect(container.querySelector("td a[data-citation='@item:GRPH-1']")).not.toBeNull();
    expect(container.querySelector("blockquote a[data-citation='@doc:DOC-7']")).not.toBeNull();
    expect(container.querySelector("li ul li a[data-citation='@code:web/src/App.tsx']")).not.toBeNull();
  });
});

describe("GRPH-3264 @spec: citations", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("reads a local and a cross-project spec token, with the sentence's full stop left out", () => {
    expect(extractCitationTokens("@spec:auth-flow@1.0 and @spec:WA/auth-flow@2.1")).toEqual([
      "@spec:auth-flow@1.0",
      "@spec:WA/auth-flow@2.1",
    ]);
    expect(proseCitationTokens("Rely on @spec:auth-flow@1.0.")).toEqual(["@spec:auth-flow@1.0"]);
  });

  it("links a resolved token in prose and in a diagram label to that exact version", async () => {
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    vi.spyOn(api, "resolveDiagramCitations").mockResolvedValue({
      citations: [
        { token: "@spec:auth-flow@1.0", status: "resolved", reason: "", spec: { id: "DOC-lock1", project: "GRPH" } },
        { token: "@spec:WA/auth-flow@2.0", status: "resolved", reason: "", spec: { id: "DOC-web2", project: "WA" } },
      ],
    });
    const { container } = renderDocument(
      ["Rely on @spec:auth-flow@1.0.", "", citedSketch("Web @spec:WA/auth-flow@2.0")].join("\n"),
    );
    const prose = () => container.querySelector('a[data-citation="@spec:auth-flow@1.0"]')!;
    const drawn = () => container.querySelector('a[data-citation="@spec:WA/auth-flow@2.0"]')!;
    await waitFor(() => expect(prose().getAttribute("data-citation-state")).toBe("resolved"));
    await waitFor(() => expect(drawn().getAttribute("data-citation-state")).toBe("resolved"));
    expect(prose().getAttribute("href")).toBe("/p/GRPH/prds/documents/DOC-lock1");
    expect(drawn().getAttribute("href")).toBe("/p/WA/prds/documents/DOC-web2");
  });

  it("draws a missing version as unresolved with its reason, in prose and in a diagram", async () => {
    vi.spyOn(api, "projects").mockResolvedValue([PROJECT]);
    vi.spyOn(api, "resolveDiagramCitations").mockResolvedValue({
      citations: [
        { token: "@spec:auth-flow@9.9", status: "unresolved", reason: "no such version" },
        { token: "@spec:WA/auth-flow@1.0", status: "unresolved", reason: "no link to that project" },
      ],
    });
    const { container } = renderDocument(
      ["Rely on @spec:auth-flow@9.9.", "", citedSketch("Web @spec:WA/auth-flow@1.0")].join("\n"),
    );
    const prose = () => container.querySelector('a[data-citation="@spec:auth-flow@9.9"]')!;
    const drawn = () => container.querySelector('a[data-citation="@spec:WA/auth-flow@1.0"]')!;
    await waitFor(() => expect(prose().getAttribute("data-citation-state")).toBe("unresolved"));
    await waitFor(() => expect(drawn().getAttribute("data-citation-state")).toBe("unresolved"));
    expect(prose().getAttribute("data-reason")).toBe("no such version");
    expect(drawn().getAttribute("data-reason")).toBe("no link to that project");
    expect(container.textContent).toContain("unresolved: no such version");
    expect(container.textContent).toContain("unresolved: no link to that project");
  });
});

describe("GRPH-3684 heading aside", () => {
  afterEach(cleanup);
  it("draws what the prop returns beside a ## heading and nothing for a null or a ### heading", () => {
    render(
      <MemoryRouter>
        <Markdown source={"## Build\n\ntext\n\n## Plain\n\n### Build"} headingAside={(t) => (t === "Build" ? <button>chip</button> : null)} />
      </MemoryRouter>,
    );
    expect(screen.getAllByRole("button", { name: "chip" })).toHaveLength(1);
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.id)).toEqual(["build", "plain"]);
  });
});
