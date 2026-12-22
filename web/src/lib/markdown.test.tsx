/**
 * GRPH-2142 — the shared markdown renderer drops HTML comments, renders an ordered list that
 * follows a blank line or a heading, and is what the item drawer's description renders through.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import {
  Markdown,
  SHAPE_KINDS,
  parseSketch,
  serialiseSketch,
  stripComments,
  type SketchScene,
} from "@/lib/markdown";
import type { Item } from "@/lib/types";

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
