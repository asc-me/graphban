import { describe, expect, it } from "vitest";

import { joinConnections, readCanvasDiagram, visibleScene } from "@/lib/canvas";

const THREE_TO_ONE = [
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
].join("\n");

describe("GRPH-3238 groups", () => {
  it("closing a group with three connections to one neighbor draws one, and opening it draws three", () => {
    const diagram = readCanvasDiagram(THREE_TO_ONE);
    expect(diagram).not.toBeNull();
    const open = visibleScene(diagram!, new Set());
    expect(open.connections.filter((edge) => edge.to === "n")).toHaveLength(3);
    const closed = visibleScene(diagram!, new Set(["g"]));
    const joined = closed.connections.filter((edge) => edge.from === "g" && edge.to === "n");
    expect(joined).toHaveLength(1);
    expect(joined[0].joined).toBe(3);
    const opened = visibleScene(diagram!, new Set());
    expect(opened.connections.filter((edge) => edge.to === "n")).toHaveLength(3);
  });

  it("a closed group is one box that says how many boxes are inside", () => {
    const diagram = readCanvasDiagram(THREE_TO_ONE)!;
    const closed = visibleScene(diagram, new Set(["g"]));
    const group = closed.boxes.find((box) => box.id === "g");
    expect(group?.kind).toBe("group");
    expect(group?.closed).toBe(true);
    expect(group?.count).toBe(3);
    expect(closed.boxes.filter((box) => box.kind === "box").map((box) => box.id)).toEqual(["n"]);
  });

  it("groups nest: closing the outer group hides the inner one", () => {
    const diagram = readCanvasDiagram(
      [
        "flowchart TD",
        '  subgraph outer["Outer"]',
        '    subgraph inner["Inner"]',
        "      a[A]",
        "      b[B]",
        "    end",
        "    c[C]",
        "  end",
        "  n[N]",
        "  a --> n",
      ].join("\n"),
    )!;
    const innerClosed = visibleScene(diagram, new Set(["inner"]));
    expect(innerClosed.boxes.find((box) => box.id === "inner")?.count).toBe(2);
    expect(innerClosed.boxes.some((box) => box.id === "a")).toBe(false);
    const outerClosed = visibleScene(diagram, new Set(["outer"]));
    expect(outerClosed.boxes.find((box) => box.id === "outer")?.count).toBe(3);
    expect(outerClosed.boxes.some((box) => box.id === "inner")).toBe(false);
    expect(outerClosed.connections).toEqual([
      expect.objectContaining({ from: "outer", to: "n", joined: 1 }),
    ]);
  });

  it("joinConnections is what turns three neighbor edges into one", () => {
    const diagram = readCanvasDiagram(THREE_TO_ONE)!;
    expect(joinConnections(diagram, new Set(["g"]))).toHaveLength(1);
    expect(joinConnections(diagram, new Set())).toHaveLength(3);
  });

  it("%% group lines nest, and closing the outer group joins its connections", () => {
    const diagram = readCanvasDiagram(
      [
        "flowchart TD",
        '  %% group outer "Outer": inner, c',
        '  %% group inner "Inner": a, b',
        "  a[A]",
        "  b[B]",
        "  c[C]",
        "  n[N]",
        "  a --> n",
        "  b --> n",
        "  c --> n",
      ].join("\n"),
    )!;
    const innerClosed = visibleScene(diagram, new Set(["inner"]));
    expect(innerClosed.boxes.find((box) => box.id === "inner")?.count).toBe(2);
    expect(innerClosed.boxes.some((box) => box.id === "a")).toBe(false);
    const outerClosed = visibleScene(diagram, new Set(["outer"]));
    expect(outerClosed.boxes.find((box) => box.id === "outer")?.count).toBe(3);
    expect(outerClosed.boxes.some((box) => box.id === "inner")).toBe(false);
    expect(outerClosed.connections).toEqual([
      expect.objectContaining({ from: "outer", to: "n", joined: 3 }),
    ]);
    const opened = visibleScene(diagram, new Set());
    expect(opened.connections.filter((edge) => edge.to === "n")).toHaveLength(3);
  });
});
