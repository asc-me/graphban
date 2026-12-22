/**
 * GRPH-2142 — the shared markdown renderer drops HTML comments, renders an ordered list that
 * follows a blank line or a heading, and is what the item drawer's description renders through.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import { api, type DiagramCitationBatch } from "@/lib/api";
import {
  Markdown,
  SHAPE_KINDS,
  diagramCitationTokens,
  extractCitationTokens,
  parseSketch,
  serialiseSketch,
  stripComments,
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
  const diagram = await within(root).findByTestId("mermaid-diagram", {}, { timeout: 15000 });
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
