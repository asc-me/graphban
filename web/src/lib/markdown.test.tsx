/**
 * GRPH-2142 — the shared markdown renderer drops HTML comments, renders an ordered list that
 * follows a blank line or a heading, and is what the item drawer's description renders through.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import { Markdown, stripComments } from "@/lib/markdown";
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
