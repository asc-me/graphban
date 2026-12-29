import { describe, expect, it } from "vitest";

import {
  groupsAround,
  joinConnections,
  layoutScene,
  readCanvasDiagram,
  representative,
  visibleScene,
} from "@/lib/canvas";

function read(...lines: string[]) {
  const diagram = readCanvasDiagram(lines.join("\n"));
  expect(diagram).not.toBeNull();
  return diagram!;
}

function drawnIds(diagram: ReturnType<typeof read>, ...closed: string[]): string[] {
  return visibleScene(diagram, new Set(closed)).boxes.map((box) => `${box.id}:${box.kind}`);
}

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

  it("a box used in a connection first joins the group that lists it later", () => {
    const diagram = read(
      "flowchart LR",
      "  a --> n",
      "  b --> n",
      '  subgraph g["G"]',
      "    a",
      "    b",
      "  end",
    );
    expect(diagram.boxes.a.group).toBe("g");
    expect(diagram.boxes.b.group).toBe("g");
    expect(diagram.boxes.n.group).toBeNull();
    expect(diagram.groups.g.members).toEqual(["a", "b"]);
    expect(drawnIds(diagram)).toEqual(["g:group", "a:box", "b:box", "n:box"]);
    expect(drawnIds(diagram, "g")).toEqual(["g:group", "n:box"]);
    const closed = visibleScene(diagram, new Set(["g"]));
    expect(closed.boxes.find((box) => box.id === "g")?.count).toBe(2);
    expect(closed.connections).toEqual([{ from: "g", to: "n", label: "", joined: 2 }]);
    expect(visibleScene(diagram, new Set()).connections).toHaveLength(2);
  });

  it("a box named by a connection inside a group joins that group", () => {
    const diagram = read("flowchart LR", "  a[A]", '  subgraph g["G"]', "    a --> b", "  end");
    expect(diagram.boxes.a).toEqual({ id: "a", label: "A", group: "g", shape: "rectangle" });
    expect(diagram.groups.g.members).toEqual(["a", "b"]);
  });

  it("a box stays in the first group that closed around it, and goes to the inner of two open ones", () => {
    const first = read(
      "flowchart LR",
      "  subgraph one",
      "    a",
      "  end",
      "  subgraph two",
      "    a --> b",
      "  end",
    );
    expect(first.boxes.a.group).toBe("one");
    expect(first.groups.one.members).toEqual(["a"]);
    expect(first.groups.two.members).toEqual(["b"]);

    const nested = read(
      "flowchart LR",
      "  subgraph outer",
      "    a",
      "    subgraph inner",
      "      a",
      "    end",
      "  end",
    );
    expect(nested.boxes.a.group).toBe("inner");
    expect(nested.groups.outer.members).toEqual(["inner"]);
    expect(nested.groups.inner.members).toEqual(["a"]);
  });

  it("a connection to a group ends at the group, which stays one group", () => {
    const diagram = read("flowchart LR", '  subgraph g["G"]', "    a", "  end", "  g --> n");
    expect(diagram.boxes.g).toBeUndefined();
    expect(Object.keys(diagram.boxes).sort()).toEqual(["a", "n"]);
    expect(drawnIds(diagram)).toEqual(["g:group", "a:box", "n:box"]);
    expect(drawnIds(diagram, "g")).toEqual(["g:group", "n:box"]);
    for (const closed of [[], ["g"]]) {
      const scene = visibleScene(diagram, new Set(closed));
      expect(scene.connections).toEqual([{ from: "g", to: "n", label: "", joined: 1 }]);
      const laid = layoutScene(diagram, scene);
      expect(laid.connections.map((edge) => [edge.from, edge.to])).toEqual([["g", "n"]]);
    }
  });

  it("a connection that names a group before its subgraph line still ends at the group", () => {
    const diagram = read(
      "flowchart LR",
      "  subgraph outer",
      "    g --> n",
      "  end",
      '  subgraph g["G"]',
      "    a",
      "  end",
    );
    expect(diagram.boxes.g).toBeUndefined();
    expect(diagram.groups.outer.members).toEqual(["n"]);
    expect(diagram.groups.g).toEqual({ id: "g", label: "G", parent: null, members: ["a"], lane: false });
    expect(drawnIds(diagram)).toEqual(["g:group", "a:box", "outer:group", "n:box"]);
    expect(visibleScene(diagram, new Set(["g"])).connections).toEqual([
      { from: "g", to: "n", label: "", joined: 1 },
    ]);
  });

  it("a group named inside another group nests in it, and never in itself", () => {
    const diagram = read(
      "flowchart LR",
      "  subgraph g",
      "    a",
      "    g --> n",
      "  end",
      "  subgraph outer",
      "    g",
      "  end",
    );
    expect(diagram.groups.g.parent).toBe("outer");
    expect(diagram.groups.outer.members).toEqual(["g"]);
    expect(diagram.groups.g.members).toEqual(["a", "n"]);
    expect(drawnIds(diagram)).toEqual(["outer:group", "g:group", "a:box", "n:box"]);
    expect(drawnIds(diagram, "outer")).toEqual(["outer:group"]);
  });

  it("a %% group line draws a box once when a subgraph holds it, and two that name each other do not loop", () => {
    const held = read(
      "flowchart LR",
      '  %% group extra "Extra": a, c, missing',
      "  subgraph g",
      "    a",
      "  end",
      "  c",
    );
    expect(held.boxes.a.group).toBe("g");
    expect(held.groups.extra.members).toEqual(["c"]);
    expect(drawnIds(held)).toEqual(["extra:group", "c:box", "g:group", "a:box"]);

    const loop = read("flowchart LR", "  %% group one: two, a", "  %% group two: one, b", "  a --> b");
    expect(loop.groups.two.parent).toBe("one");
    expect(loop.groups.one.parent).toBeNull();
    expect(drawnIds(loop)).toEqual(["one:group", "a:box", "two:group", "b:box"]);
    expect(visibleScene(loop, new Set(["one"])).boxes.map((box) => box.count)).toEqual([2]);
  });

  it("a connection from a closed group inside closed groups ends at the outermost one", () => {
    const diagram = read(
      "flowchart LR",
      "  subgraph outer",
      "    subgraph mid",
      "      subgraph inner",
      "        a",
      "      end",
      "    end",
      "  end",
      "  inner --> n",
      "  a --> n",
    );
    const closed = new Set(["outer", "mid", "inner"]);
    expect(representative(diagram, "inner", closed)).toBe("outer");
    expect(representative(diagram, "a", closed)).toBe("outer");
    expect(visibleScene(diagram, closed).connections).toEqual([
      { from: "outer", to: "n", label: "", joined: 2 },
    ]);
    expect(representative(diagram, "inner", new Set(["inner"]))).toBe("inner");
  });

  it("reads a Mermaid line break in a label as a space", () => {
    const diagram = read(
      "flowchart LR",
      '  subgraph g["Group<br/>one"]',
      '    a["First<br>second"]',
      "  end",
      "  a -->|goes<br />on| n",
    );
    expect(diagram.groups.g.label).toBe("Group one");
    expect(diagram.boxes.a.label).toBe("First second");
    expect(diagram.connections).toEqual([{ from: "a", to: "n", label: "goes on" }]);
  });

  it("keeps two connections between the same boxes apart while both boxes are drawn", () => {
    const diagram = read(
      "flowchart LR",
      '  subgraph g["G"]',
      "    a",
      "  end",
      "  a -->|ok| b",
      "  a -->|fails| b",
      "  b --> a",
    );
    expect(visibleScene(diagram, new Set()).connections).toEqual([
      { from: "a", to: "b", label: "ok", joined: 1 },
      { from: "a", to: "b", label: "fails", joined: 1 },
      { from: "b", to: "a", label: "", joined: 1 },
    ]);
    // Closed, the group's connections join into one per neighbor and direction, and keep every label.
    expect(visibleScene(diagram, new Set(["g"])).connections).toEqual([
      { from: "g", to: "b", label: "ok / fails", joined: 2 },
      { from: "b", to: "g", label: "", joined: 1 },
    ]);
    expect(visibleScene(diagram, new Set()).connections).toHaveLength(3);
  });

  it("joins only what ends at a closed group, and says a repeated label once", () => {
    const diagram = read(
      "flowchart LR",
      '  subgraph g["G"]',
      "    a",
      "    b",
      "  end",
      "  a -->|reads| n",
      "  b -->|reads| n",
      "  b --> n",
      "  n -->|one| m",
      "  n -->|two| m",
    );
    expect(visibleScene(diagram, new Set(["g"])).connections).toEqual([
      { from: "g", to: "n", label: "reads", joined: 3 },
      { from: "n", to: "m", label: "one", joined: 1 },
      { from: "n", to: "m", label: "two", joined: 1 },
    ]);
  });

  it("draws a box connected to itself as a loop, and nothing for one inside a closed group", () => {
    const diagram = read(
      "flowchart LR",
      '  subgraph g["G"]',
      "    a -->|again| a",
      "    a --> b",
      "  end",
    );
    expect(visibleScene(diagram, new Set()).connections).toEqual([
      { from: "a", to: "a", label: "again", joined: 1 },
      { from: "a", to: "b", label: "", joined: 1 },
    ]);
    expect(visibleScene(diagram, new Set(["g"])).connections).toEqual([]);
  });

  it("names every group a nested box sits in, innermost first", () => {
    const diagram = read(
      "flowchart TD",
      '  subgraph outer["Outer"]',
      '    subgraph inner["Inner"]',
      "      t[Target]",
      "    end",
      "  end",
    );
    expect(groupsAround(diagram, "t")).toEqual(["inner", "outer"]);
    expect(groupsAround(diagram, "inner")).toEqual(["outer"]);
    expect(groupsAround(diagram, "outer")).toEqual([]);
  });
});

describe("GRPH-3252 lanes read as roles", () => {
  it("a %% lane line groups its members and marks the group a lane", () => {
    const diagram = read("flowchart TD", "  a --> b", '  %% lane role "Role": a, b');
    expect(diagram.groups.role.lane).toBe(true);
    expect(diagram.groups.role.label).toBe("Role");
    expect(diagram.groups.role.members).toEqual(["a", "b"]);
    const scene = visibleScene(diagram, new Set());
    expect(scene.boxes.find((box) => box.id === "role")?.lane).toBe(true);
    expect(scene.boxes.find((box) => box.id === "a")?.parent).toBe("role");
    expect(scene.boxes.find((box) => box.id === "b")?.parent).toBe("role");
  });

  it("a subgraph is not a lane, and a connection from a lane stays one connection", () => {
    const diagram = read(
      "flowchart LR",
      '  subgraph g["G"]',
      "    a[A]",
      "  end",
      "  g --> n[N]",
      '  %% lane role "Role": a',
    );
    expect(diagram.groups.g.lane).toBe(false);
    // The subgraph holds `a` already, so the lane takes nothing from it.
    expect(diagram.boxes.a.group).toBe("g");
    expect(diagram.connections).toEqual([{ from: "g", to: "n", label: "" }]);
  });
});
