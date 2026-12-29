import { describe, expect, it } from "vitest";

import { readCanvasDiagram } from "@/lib/canvas/read";
import {
  canvasUnreadableReason,
  canvasAddBox,
  canvasAddGroup,
  canvasConnect,
  canvasMoveToGroup,
  canvasRemoveBox,
  canvasRenameBox,
} from "@/lib/diagram-edit";

const SIMPLE = [
  "flowchart LR",
  '  a["A"]',
  '  b["B"]',
  '  c["C"]',
  "  a --> b",
  "  b --> c",
  '  %% flow "f"',
  "  %%   1. a > b: a step",
].join("\n");

function boxes(source: string) {
  const diagram = readCanvasDiagram(source);
  if (!diagram) throw new Error("diagram did not read");
  return diagram;
}

function changedLines(before: string, after: string): number[] {
  const old = before.split("\n");
  const next = after.split("\n");
  const out: number[] = [];
  for (let i = 0; i < Math.max(old.length, next.length); i++) {
    if (old[i] !== next[i]) out.push(i + 1);
  }
  return out;
}

describe("GRPH-3250 editing on the canvas — each edit writes text that reads back", () => {
  it("add writes a box that reads back and leaves every other line", () => {
    const after = canvasAddBox(SIMPLE, "Fresh");
    const diagram = boxes(after);
    expect(diagram.boxes.N1).toMatchObject({ label: "Fresh" });
    expect(Object.keys(diagram.boxes).filter((id) => id !== "N1")).toEqual(["a", "b", "c"]);
    expect(diagram.connections.map((c) => [c.from, c.to])).toEqual([["a", "b"], ["b", "c"]]);
    expect(after.split("\n").slice(0, -1)).toEqual(SIMPLE.split("\n"));
  });

  it("add into a group reads back in that group", () => {
    const grouped = ["flowchart LR", '  subgraph g["G"]', '    a["A"]', "  end", '  b["B"]'].join("\n");
    const diagram = boxes(canvasAddBox(grouped, "Inside", "g"));
    expect(diagram.boxes.N1.group).toBe("g");
    expect(diagram.boxes.b.group).toBeNull();
  });

  it("rename changes only the label line and reads back", () => {
    const after = canvasRenameBox(SIMPLE, "b", "Bee");
    const diagram = boxes(after);
    expect(diagram.boxes.b.label).toBe("Bee");
    expect(diagram.boxes.a.label).toBe("A");
    expect(diagram.boxes.c.label).toBe("C");
    expect(diagram.connections.map((c) => [c.from, c.to])).toEqual([["a", "b"], ["b", "c"]]);
    expect(changedLines(SIMPLE, after)).toEqual([3]);
  });

  it("connect appends one connection that reads back", () => {
    const after = canvasConnect(SIMPLE, "a", "c");
    const diagram = boxes(after);
    expect(diagram.connections.map((c) => [c.from, c.to])).toEqual([["a", "b"], ["b", "c"], ["a", "c"]]);
    expect(after.split("\n").slice(0, -1)).toEqual(SIMPLE.split("\n"));
  });

  it("remove removes the box and its connections but leaves the flow step", () => {
    const after = canvasRemoveBox(SIMPLE, "b");
    const diagram = boxes(after);
    expect(Object.keys(diagram.boxes).sort()).toEqual(["a", "c"]);
    expect(diagram.connections).toEqual([]);
    // The flow step that used b is left as written, not shortened.
    expect(diagram.flows[0].steps[0]).toMatchObject({ from: "a", to: "b" });
    expect(after).toContain("%%   1. a > b: a step");
  });

  it("remove keeps a neighbor defined on the same line", () => {
    const source = 'flowchart LR\n  a["A"] --> b["B"]\n  b --> c["C"]';
    const diagram = boxes(canvasRemoveBox(source, "b"));
    expect(Object.keys(diagram.boxes).sort()).toEqual(["a", "c"]);
    expect(diagram.boxes.a.label).toBe("A");
    expect(diagram.boxes.c.label).toBe("C");
    expect(diagram.connections).toEqual([]);
  });

  it("add group takes its members and reads back", () => {
    const diagram = boxes(canvasAddGroup(SIMPLE, "Pair", ["a", "b"]));
    expect(diagram.groups.G1).toMatchObject({ label: "Pair" });
    expect(diagram.boxes.a.group).toBe("G1");
    expect(diagram.boxes.b.group).toBe("G1");
    expect(diagram.boxes.c.group).toBeNull();
    expect(diagram.connections.map((c) => [c.from, c.to])).toEqual([["a", "b"], ["b", "c"]]);
  });

  it("move to a group moves the box and reads back", () => {
    const grouped = [
      "flowchart LR",
      '  subgraph g["G"]',
      '    a["A"]',
      "  end",
      '  subgraph h["H"]',
      "  end",
      '  b["B"]',
    ].join("\n");
    const diagram = boxes(canvasMoveToGroup(grouped, "b", "g"));
    expect(diagram.boxes.b.group).toBe("g");
    expect(diagram.boxes.a.group).toBe("g");
  });

  it("move into a comment group keeps the box and reads back", () => {
    const source = ["flowchart LR", '  a["Alpha"]', '  b["Beta"]', '  %% group g "G": a'].join("\n");
    const after = canvasMoveToGroup(source, "b", "g");
    const diagram = boxes(after);
    expect(diagram.boxes.b).toMatchObject({ label: "Beta", group: "g" });
    expect(diagram.boxes.a.group).toBe("g");
    expect(after).toContain('b["Beta"]');
  });

  it("move of a box defined on a connection does not drag its neighbour", () => {
    const source = ["flowchart LR", '  a["Alpha"] --> b["Beta"]', '  subgraph s["S"]', "  end"].join("\n");
    const after = canvasMoveToGroup(source, "a", "s");
    const diagram = boxes(after);
    expect(diagram.boxes.a.group).toBe("s");
    expect(diagram.boxes.b.group).toBeNull();
    expect(diagram.boxes.b.label).toBe("Beta");
    expect(diagram.connections.map((c) => [c.from, c.to])).toEqual([["a", "b"]]);
  });

  it("rename to an empty label falls back the way a new box does", () => {
    const after = canvasRenameBox(SIMPLE, "a", "");
    expect(boxes(after).boxes.a.label).toBe("New");
    expect(after).not.toContain("a[]");
  });

  it("rename to a label with brackets or quotes reads back as typed", () => {
    const source = ["flowchart LR", "  a[Alpha] --> b[Beta]"].join("\n");
    const brackets = boxes(canvasRenameBox(source, "a", "Hi [x]"));
    expect(brackets.boxes.a.label).toBe("Hi [x]");
    expect(brackets.boxes.b.label).toBe("Beta");
    const quoted = boxes(canvasRenameBox(source, "a", 'say "hi"'));
    expect(quoted.boxes.a.label).toBe('say "hi"');
    expect(quoted.boxes.b.label).toBe("Beta");
  });

  it("moving the last member out of a comment group drops the emptied group", () => {
    const source = [
      "flowchart LR",
      "  a[A]",
      "  b[B]",
      '  %% group g "G": a',
      '  %% group h "H": b',
    ].join("\n");
    const after = canvasMoveToGroup(source, "a", "h");
    const diagram = boxes(after);
    expect(diagram.boxes.a.group).toBe("h");
    expect(diagram.boxes.b.group).toBe("h");
    expect(diagram.groups.g).toBeUndefined();
    expect(after).not.toMatch(/%% group g\b/);
  });

  it("move of a box defined on a connection inside a subgraph reads back in the target", () => {
    const source = [
      "flowchart LR",
      '  subgraph s["S"]',
      "    a[A] --> b[B]",
      "  end",
      '  subgraph t["T"]',
      "    c[C]",
      "  end",
    ].join("\n");
    const intoT = boxes(canvasMoveToGroup(source, "a", "t"));
    expect(intoT.boxes.a.group).toBe("t");
    expect(intoT.boxes.b.group).toBe("s");
    expect(intoT.boxes.c.group).toBe("t");
    expect(intoT.connections.map((c) => [c.from, c.to])).toContainEqual(["a", "b"]);
    const withComment = [
      source,
      '  %% group h "H": c',
    ].join("\n");
    const intoH = boxes(canvasMoveToGroup(withComment, "a", "h"));
    expect(intoH.boxes.a.group).toBe("h");
    expect(intoH.boxes.b.group).toBe("s");
    expect(intoH.connections.map((c) => [c.from, c.to])).toContainEqual(["a", "b"]);
  });

  it("each edit over small diagrams reads back the change and leaves the rest", () => {
    const diagrams = [
      SIMPLE,
      ["flowchart LR", "  a[Alpha] --> b[Beta]"].join("\n"),
      ["flowchart LR", '  subgraph g["G"]', "    a[A]", "  end", "  b[B]"].join("\n"),
    ];
    for (const source of diagrams) {
      const before = boxes(source);
      const renamed = boxes(canvasRenameBox(source, "a", "Ay"));
      expect(renamed.boxes.a.label).toBe("Ay");
      for (const id of Object.keys(before.boxes)) {
        if (id !== "a") expect(renamed.boxes[id].label).toBe(before.boxes[id].label);
      }
      const added = boxes(canvasAddBox(source, "Fresh"));
      expect(added.boxes.N1.label).toBe("Fresh");
      expect(Object.keys(added.boxes).filter((id) => id !== "N1").sort()).toEqual(Object.keys(before.boxes).sort());
    }
  });

  it("an edit that cannot find its target leaves the text as it was", () => {
    expect(canvasRenameBox(SIMPLE, "nope", "X")).toBe(SIMPLE);
    expect(canvasConnect(SIMPLE, "a", "nope")).toBe(SIMPLE);
    expect(canvasRemoveBox(SIMPLE, "nope")).toBe(SIMPLE);
    expect(canvasMoveToGroup(SIMPLE, "a", "nope")).toBe(SIMPLE);
    expect(canvasAddBox(SIMPLE, "X", "nope")).toBe(SIMPLE);
    expect(canvasAddBox("not a diagram", "X")).toBe("not a diagram");
  });
});

// What Mermaid itself reads: each box with its shape and label, each connection with its
// ends, arrow and label, and the boxes each subgraph holds. The canvas reader returns no
// arrow and no shape, so the move is judged on Mermaid's own model and on the text.
interface MermaidModel {
  vertices: { id: string; text: string; type?: string }[];
  edges: { start: string; end: string; type: string; stroke: string; text: string; style?: string[] }[];
  subgraphs: { id: string; nodes: string[] }[];
}

async function mermaidReads(text: string) {
  const mermaid = (await import("mermaid")).default;
  mermaid.initialize({ startOnLoad: false });
  const prepared = await mermaid.prepare(text);
  const model = (prepared.parse as unknown as { model: MermaidModel }).model;
  return {
    boxes: model.vertices.map((v) => `${v.id} ${v.type} ${v.text}`).sort(),
    links: model.edges.map((e) => `${e.start} ${e.end} ${e.type} ${e.stroke} ${e.text} ${(e.style ?? []).join(";")}`).sort(),
    groups: Object.fromEntries(model.subgraphs.map((g) => [g.id, [...g.nodes].sort()])),
  };
}

describe("GRPH-3250 bounce: a move never takes a connection line apart", () => {
  const inS = (line: string, more: string[] = []) =>
    ["flowchart TD", "  subgraph s", `    ${line}`, ...more, "  end", "  subgraph t", "    c[C]", "  end"].join("\n");

  // The text each stack writes for these moves; backend/tests/test_diagrams.py holds the same.
  const MOVED_OUT: Record<string, string[]> = {
    "a{Valid?} -->|yes| b[B]": ["    b[B]", "  end", "  a{Valid?} -->|yes| b[B]", "    a{Valid?}"],
    "a[A] -.-> b[B]": ["    b[B]", "  end", "  a[A] -.-> b[B]", "    a[A]"],
    "a[A] ==> b[B]": ["    b[B]", "  end", "  a[A] ==> b[B]", "    a[A]"],
    "x[X] --> a[A] --> b[B]": ["    x[X]", "    b[B]", "  end", "  x[X] --> a[A] --> b[B]", "    a[A]"],
  };

  for (const line of Object.keys(MOVED_OUT)) {
    it(`moving a out of a subgraph keeps \`${line}\` whole`, async () => {
      const source = inS(line);
      const after = canvasMoveToGroup(source, "a", "t");
      const inOld = MOVED_OUT[line].slice(0, -1);
      const inNew = MOVED_OUT[line][MOVED_OUT[line].length - 1];
      expect(after.split("\n")).toEqual(["flowchart TD", "  subgraph s", ...inOld, "  subgraph t", "    c[C]", inNew, "  end"]);
      // The connection line is in the text once, exactly as it was written.
      expect(after.split("\n").filter((text) => text.trim() === line)).toHaveLength(1);
      // No line is unread, by the canvas or by Mermaid.
      expect(canvasUnreadableReason(after)).toBeNull();
      const was = await mermaidReads(source);
      const now = await mermaidReads(after);
      // Every box keeps its label and shape, every connection its ends, label and arrow.
      expect(now.boxes).toEqual(was.boxes);
      expect(now.links).toEqual(was.links);
      // Only a changed group.
      expect(was.groups.s).toContain("a");
      expect(now.groups.s).toEqual(was.groups.s.filter((id) => id !== "a"));
      expect(now.groups.t).toEqual(["a", "c"]);
      const before = boxes(source);
      const read = boxes(after);
      for (const id of Object.keys(before.boxes)) {
        expect(read.boxes[id].label).toBe(before.boxes[id].label);
        expect(read.boxes[id].group).toBe(id === "a" ? "t" : before.boxes[id].group);
      }
      expect(read.connections).toEqual(before.connections);
    });
  }

  it("each other box on the line keeps its own definition, with its shape, in the group it stays in", () => {
    const after = canvasMoveToGroup(inS("x[X] --> a{Valid?} -->|yes| b((B))"), "a", "t").split("\n");
    const end = after.indexOf("  end");
    expect(after.slice(1, end + 1)).toEqual(["  subgraph s", "    x[X]", "    b((B))", "  end"]);
    expect(after[end + 1]).toBe("  x[X] --> a{Valid?} -->|yes| b((B))");
    expect(after).toContain("    a{Valid?}");
  });

  it("a top-level box defined on a connection moves in with its shape as written", async () => {
    const source = ["flowchart TD", "  a{Valid?} -->|yes| b[B]", "  subgraph t", "    c[C]", "  end"].join("\n");
    const after = canvasMoveToGroup(source, "a", "t");
    expect(after).toContain("    a{Valid?}");
    expect(after).not.toContain('a["Valid?"]');
    expect(changedLines(source, after)[0]).toBe(5);
    const was = await mermaidReads(source);
    const now = await mermaidReads(after);
    expect(now.boxes).toEqual(was.boxes);
    expect(now.boxes).toContain("a diamond Valid?");
    expect(now.links).toEqual(was.links);
    expect(now.groups.t).toEqual(["a", "c"]);
  });

  it("a line in a group read after the target stays where it is", async () => {
    const source = [
      "flowchart TD",
      "  subgraph t",
      "    c[C]",
      "  end",
      "  subgraph s",
      "    a{Valid?} -->|yes| b[B]",
      "  end",
    ].join("\n");
    const after = canvasMoveToGroup(source, "a", "t");
    expect(after.split("\n")).toEqual([
      "flowchart TD",
      "  subgraph t",
      "    c[C]",
      "    a{Valid?}",
      "  end",
      "  subgraph s",
      "    a{Valid?} -->|yes| b[B]",
      "  end",
    ]);
    const now = await mermaidReads(after);
    expect(now.groups).toEqual({ t: ["a", "c"], s: ["b"] });
    expect(boxes(after).boxes.a.group).toBe("t");
    expect(boxes(after).boxes.b.group).toBe("s");
  });

  it("linkStyle numbers follow their connections when a line moves past another", async () => {
    const source = [
      inS("a[A] --> b[B]", ["    b --> d[D]", "    linkStyle 0 stroke:red"]),
      "  c --> d",
      "  linkStyle 1,2 stroke:blue",
    ].join("\n");
    const after = canvasMoveToGroup(source, "a", "t");
    const was = await mermaidReads(source);
    const now = await mermaidReads(after);
    expect(was.links).toContain("a b arrow_point normal  stroke:red;fill:none");
    expect(was.links).toContain("b d arrow_point normal  stroke:blue;fill:none");
    expect(now.links).toEqual(was.links);
    expect(now.boxes).toEqual(was.boxes);
    expect(now.groups.t).toEqual(["a", "c"]);
    // The style line waits for the connection it names: Mermaid refuses one written above it.
    const lines = after.split("\n").map((text) => text.trim());
    expect(lines.indexOf("linkStyle 1 stroke:red")).toBeGreaterThan(lines.indexOf("a[A] --> b[B]"));
    expect(lines).toContain("linkStyle 0,2 stroke:blue");
  });

  it("a move out of a nested group leaves the line in the group around both", async () => {
    const source = [
      "flowchart TD",
      "  subgraph p",
      "    subgraph s",
      "      a{Valid?} -->|yes| b[B]",
      "      b --> e",
      "    end",
      "    subgraph t",
      "      c[C]",
      "    end",
      "  end",
    ].join("\n");
    const after = canvasMoveToGroup(source, "a", "t");
    const was = await mermaidReads(source);
    const now = await mermaidReads(after);
    expect(now.boxes).toEqual(was.boxes);
    expect(now.links).toEqual(was.links);
    expect(now.groups.s).toEqual(["b", "e"]);
    expect(now.groups.t).toEqual(["a", "c"]);
    const read = boxes(after);
    expect(read.boxes.a.group).toBe("t");
    expect(read.groups.s.parent).toBe("p");
    expect(read.groups.t.parent).toBe("p");
  });

  it("a move into a comment group keeps the line and adds no second definition", async () => {
    const source = `${inS("a{Valid?} -->|yes| b[B]")}\n  %% group h "H": c`;
    const after = canvasMoveToGroup(source, "a", "h");
    expect(after.match(/a\{Valid\?\}/g)).toHaveLength(1);
    expect(after).toContain('%% group h "H": c, a');
    const was = await mermaidReads(source);
    const now = await mermaidReads(after);
    expect(now.boxes).toEqual(was.boxes);
    expect(now.links).toEqual(was.links);
    expect(now.groups.s).toEqual(["b"]);
    expect(boxes(after).boxes.a.group).toBe("h");
    expect(boxes(after).boxes.b.group).toBe("s");
  });

  it("a new group takes a member defined on a connection without taking the line apart", async () => {
    const source = inS("a{Valid?} -->|yes| b[B]");
    const after = canvasAddGroup(source, "Pair", ["a", "c"]);
    const was = await mermaidReads(source);
    const now = await mermaidReads(after);
    expect(now.boxes).toEqual([...was.boxes].sort());
    expect(now.links).toEqual(was.links);
    expect(now.groups.G1).toEqual(["a", "c"]);
    expect(now.groups.s).toEqual(["b"]);
  });

  it("a box written with two shapes keeps the one Mermaid draws", async () => {
    // Mermaid draws the last shape a box is written with: the diamond here.
    const source = [
      "flowchart TD",
      "  subgraph s",
      "    a((A))",
      "    c --- a{A}",
      "  end",
      "  subgraph t",
      "    d[D]",
      "  end",
    ].join("\n");
    const after = canvasMoveToGroup(source, "a", "t");
    expect(after.split("\n")).toEqual([
      "flowchart TD",
      "  subgraph s",
      "    c",
      "  end",
      "  c --- a{A}",
      "  subgraph t",
      "    d[D]",
      "    a((A))",
      "  end",
      "  a{A}",
    ]);
    const was = await mermaidReads(source);
    const now = await mermaidReads(after);
    expect(was.boxes).toContain("a diamond A");
    expect(now.boxes).toEqual(was.boxes);
    expect(now.links).toEqual(was.links);
    expect(now.groups).toEqual({ s: ["c"], t: ["a", "d"] });
  });

  it("a move to the group the box is in writes nothing", () => {
    const source = inS("a{Valid?} -->|yes| b[B]");
    expect(canvasMoveToGroup(source, "a", "s")).toBe(source);
  });
});

describe("GRPH-3250 bounce: a rename writes only what the person changed", () => {
  const UNTOUCHED: [string, string][] = [
    ['a["One<br/>Two"]', "One Two"],
    ["a --> b[B]", "a"],
    ['a["Alpha"]', "Alpha"],
    ['a{"Ok; go | x"}', "Ok; go | x"],
  ];

  for (const [line, shown] of UNTOUCHED) {
    it(`a rename to the label already shown leaves \`${line}\` as written`, () => {
      const source = `flowchart TD\n  ${line}`;
      expect(boxes(source).boxes.a.label).toBe(shown);
      expect(canvasRenameBox(source, "a", shown)).toBe(source);
    });
  }

  it("renaming a quoted label keeps the quotes and the shape", () => {
    expect(canvasRenameBox('flowchart TD\n  a["Alpha"]', "a", "Beta")).toBe('flowchart TD\n  a["Beta"]');
    expect(canvasRenameBox('flowchart TD\n  a{"Ok; go | x"}', "a", "Go")).toBe('flowchart TD\n  a{"Go"}');
    expect(canvasRenameBox('flowchart TD\n  a(["Alpha"]) --> b', "a", "Beta")).toBe('flowchart TD\n  a(["Beta"]) --> b');
  });

  it("a plain label stays unquoted, and any other character is quoted", async () => {
    const source = "flowchart TD\n  a{Alpha} --> b[B]";
    expect(canvasRenameBox(source, "a", "Step 2: it's done, ok?")).toBe("flowchart TD\n  a{Step 2: it's done, ok?} --> b[B]");
    for (const label of ["Ok; go | x", "Hi [x]", "a/b", "50% & more", "the end", 'say "hi"', "café"]) {
      const after = canvasRenameBox(source, "a", label);
      expect(after.split("\n")[1].startsWith('  a{"')).toBe(true);
      expect(boxes(after).boxes.a.label).toBe(label);
      const now = await mermaidReads(after);
      expect(now.boxes).toHaveLength(2);
      expect(now.boxes.some((box) => box.startsWith("a diamond "))).toBe(true);
    }
  });

  it("a rename changes every place the label is written, so Mermaid shows it too", async () => {
    const moved = canvasMoveToGroup(
      ["flowchart TD", "  subgraph s", "    a{Valid?} -->|yes| b[B]", "  end", "  subgraph t", "    c[C]", "  end"].join("\n"),
      "a",
      "t",
    );
    const after = canvasRenameBox(moved, "a", "Checked");
    expect(after).not.toContain("Valid?");
    expect(boxes(after).boxes.a.label).toBe("Checked");
    const now = await mermaidReads(after);
    expect(now.boxes).toContain("a diamond Checked");
    expect(now.links).toEqual(["a b arrow_point normal yes "]);
  });
});

describe("GRPH-3250 bounce: a remove leaves text Mermaid still draws", () => {
  it("a box taken from the middle of a chain leaves each side on its own line", async () => {
    const after = canvasRemoveBox("flowchart TD\n  x[X] --> b[B] -.->|no| y{Y}\n  y ==> z", "b");
    expect(after.split("\n")).toEqual(["flowchart TD", "  x[X]", "  y{Y}", "  y ==> z"]);
    const now = await mermaidReads(after);
    expect(now.boxes).toEqual(["x square X", "y diamond Y", "z undefined z"]);
    expect(now.links).toEqual(["y z arrow_point thick  "]);
  });

  it("a box that only the removed connection named stays in the picture", async () => {
    const after = canvasRemoveBox("flowchart TD\n  x --> b\n  b --> x\n  b --> y", "b");
    expect(Object.keys(boxes(after).boxes).sort()).toEqual(["x", "y"]);
    expect(after.split("\n")).toEqual(["flowchart TD", "  x", "  y"]);
    expect((await mermaidReads(after)).boxes).toHaveLength(2);
  });

  it("the connections that stay keep their label, arrow and linkStyle", async () => {
    const source = [
      "flowchart TD",
      "  a{Valid?} -->|yes| b[B]",
      "  b -.-> c[C]",
      "  a ==>|no| c",
      "  linkStyle 0 stroke:red",
      "  linkStyle 1,2 stroke:blue",
    ].join("\n");
    const after = canvasRemoveBox(source, "b");
    expect(after.split("\n")).toEqual([
      "flowchart TD",
      "  a{Valid?}",
      "  c[C]",
      "  a ==>|no| c",
      "  linkStyle 0 stroke:blue",
    ]);
    const now = await mermaidReads(after);
    expect(now.boxes).toEqual(["a diamond Valid?", "c square C"]);
    expect(now.links).toEqual(["a c arrow_point thick no stroke:blue;fill:none"]);
  });

  it("a style line for a box whose name starts the same stays", () => {
    const after = canvasRemoveBox("flowchart TD\n  a[A] --> a-b[AB]\n  style a-b fill:red\n  style a fill:blue", "a");
    expect(after.split("\n")).toEqual(["flowchart TD", "  a-b[AB]", "  style a-b fill:red"]);
  });

  it("a move into a comment group whose title holds a colon lists the box once", () => {
    const source = 'flowchart TD\n  a[A]\n  b[B]\n  %% group h "Step: one": b';
    const after = canvasMoveToGroup(source, "a", "h");
    expect(after.split("\n")[3]).toBe('  %% group h "Step: one": b, a');
    expect(boxes(after).boxes.a.group).toBe("h");
  });

  it("a box named like the diagram's direction does not touch the first line", () => {
    const after = canvasRemoveBox("flowchart LR\n  LR[Left] --> b[B]", "LR");
    expect(after).toBe("flowchart LR\n  b[B]");
  });
});

describe("GRPH-3251: a remove keeps every other box's group; a move into a group that names it", () => {
  it("remove leaves both flow steps that named the box as written", () => {
    const source = [
      "flowchart TD",
      "a[A] --> b[B]",
      "b --> c[C]",
      '%% flow "f"',
      "%%   1. a > b: first",
      "%%   2. b > c: second",
    ].join("\n");
    const after = canvasRemoveBox(source, "b");
    // The steps are not shortened: the server reports each one broken at its own line.
    expect(after.split("\n").slice(3)).toEqual(source.split("\n").slice(3));
    expect(boxes(after).flows[0].steps.map((step) => [step.from, step.to])).toEqual([["a", "b"], ["b", "c"]]);
  });

  it("remove keeps a neighbour in the group the removed connection put it in", async () => {
    const source = "flowchart TD\ne(e) --> d\nsubgraph t\ne -.-> a\nend";
    expect(boxes(source).boxes.e.group).toBe("t");
    const after = canvasRemoveBox(source, "a");
    // The bare `e` is what holds e in t: the connection that named it there is gone.
    expect(after.split("\n")).toEqual(["flowchart TD", "e(e) --> d", "subgraph t", "e", "end"]);
    const read = boxes(after);
    expect(read.boxes.e.group).toBe("t");
    expect(read.boxes.d.group).toBeNull();
    expect(canvasUnreadableReason(after)).toBeNull();
    const was = await mermaidReads(source);
    const now = await mermaidReads(after);
    expect(now.groups.t).toEqual(was.groups.t.filter((node) => node !== "a"));
    expect(now.boxes).toEqual(was.boxes.filter((box) => !box.startsWith("a ")));
    expect(now.links).toEqual(was.links.filter((link) => !link.split(" ").slice(0, 2).includes("a")));
  });

  it("remove drops a bare line the same group already names", () => {
    const source = "flowchart TD\ne(e) --> d\nsubgraph t\ne -.-> a\ne --> f\nend";
    const after = canvasRemoveBox(source, "a");
    expect(after.split("\n")).toEqual(["flowchart TD", "e(e) --> d", "subgraph t", "e --> f", "end"]);
    expect(boxes(after).boxes.e.group).toBe("t");
  });

  for (const indent of ["", "  "]) {
    for (const [first, second] of [["s", "t"], ["t", "s"]] as const) {
      it(`move into ${second} when it names the box with another shape keeps its label`, async () => {
        const source = [
          "flowchart TD",
          `${indent}subgraph ${first}`,
          `${indent}  d[D]`,
          `${indent}end`,
          `${indent}subgraph ${second}`,
          `${indent}  d{D2} --> b`,
          `${indent}end`,
        ].join("\n");
        expect(boxes(source).boxes.d).toMatchObject({ group: first, label: "D" });
        const after = canvasMoveToGroup(source, "d", second);
        expect(after).not.toBe(source);
        const read = boxes(after);
        // The definition goes in first, so the label the reader reports stays the one it was.
        expect(read.boxes.d).toMatchObject({ group: second, label: "D" });
        expect(read.boxes.b.group).toBe(second);
        expect(read.connections.map((c) => [c.from, c.to])).toEqual([["d", "b"]]);
        expect(canvasUnreadableReason(after)).toBeNull();
        const was = await mermaidReads(source);
        const now = await mermaidReads(after);
        expect(now.boxes).toEqual(was.boxes);
        expect(now.links).toEqual(was.links);
        expect(now.groups[second]).toEqual([...was.groups[second], "d"].sort());
        expect(now.groups[first]).toEqual(was.groups[first].filter((node) => node !== "d"));
      });
    }
  }
});

describe("GRPH-3250 bounce: every move and remove over made-up diagrams, as Mermaid reads them", () => {
  function seeded(seed: number) {
    let state = seed >>> 0;
    return () => {
      state = (state * 1664525 + 1013904223) >>> 0;
      return state / 4294967296;
    };
  }
  const SHAPES: [string, string][] = [["[", "]"], ["{", "}"], ["((", "))"], ["([", "])"], ["", ""]];
  const ARROWS = ["-->", "-.->", "==>", "---", "-->|yes|", "-.->|no|"];

  /** Nested subgraphs holding chains of up to three boxes, each box with any shape or none. */
  function madeUp(seed: number): string {
    const next = seeded(seed);
    const pick = <T,>(from: readonly T[]) => from[Math.floor(next() * from.length)];
    const ids = ["a", "b", "c", "d", "e", "f"].slice(0, 3 + Math.floor(next() * 4));
    const node = () => {
      const id = pick(ids);
      const [open, close] = pick(SHAPES);
      return open ? `${id}${open}${id.toUpperCase()} box${close}` : id;
    };
    const chain = () => {
      let text = node();
      for (let k = Math.floor(next() * 3); k > 0; k--) text += ` ${pick(ARROWS)} ${node()}`;
      return text;
    };
    const lines = ["flowchart TD"];
    let groups = 0;
    const block = (depth: number, indent: string) => {
      for (let k = 1 + Math.floor(next() * 3); k > 0; k--) {
        if (depth < 2 && next() < 0.35) {
          lines.push(`${indent}subgraph g${groups++}`);
          block(depth + 1, `${indent}  `);
          lines.push(`${indent}end`);
        } else lines.push(indent + chain());
      }
    };
    block(0, "  ");
    if (groups < 2) lines.push(`  subgraph g${groups++}`, `    ${chain()}`, "  end");
    if (next() < 0.5) lines.push("  linkStyle 0 stroke:red");
    return lines.join("\n");
  }

  it("a move changes the group of one box and nothing else; a remove takes one box and its connections", async () => {
    const homes = (groups: Record<string, string[]>) => {
      const home: Record<string, string> = {};
      for (const [gid, nodes] of Object.entries(groups)) for (const node of nodes) home[node] = gid;
      return home;
    };
    let moves = 0;
    let removes = 0;
    for (let seed = 1; seed <= 60; seed++) {
      const source = madeUp(seed);
      if (canvasUnreadableReason(source) !== null) continue;
      // A made-up diagram Mermaid refuses as it stands (a linkStyle with no connection) proves nothing.
      const was = await mermaidReads(source).catch(() => null);
      if (!was) continue;
      const wasHome = homes(was.groups);
      const diagram = boxes(source);
      for (const id of Object.keys(diagram.boxes)) {
        for (const group of Object.keys(diagram.groups)) {
          if (diagram.boxes[id].group === group) continue;
          const after = canvasMoveToGroup(source, id, group);
          const where = `seed ${seed}: move ${id} to ${group}`;
          expect(after, where).not.toBe(source);
          const now = await mermaidReads(after);
          expect(now.boxes, where).toEqual(was.boxes);
          expect(now.links, where).toEqual(was.links);
          expect(homes(now.groups), where).toEqual({ ...wasHome, [id]: group });
          moves++;
        }
        const after = canvasRemoveBox(source, id);
        const where = `seed ${seed}: remove ${id}`;
        const now = await mermaidReads(after);
        // Without the style: a linkStyle goes with the connection it styled.
        const plain = (links: string[]) => links.map((link) => link.split(" ").slice(0, 5).join(" "));
        expect(now.boxes, where).toEqual(was.boxes.filter((box) => !box.startsWith(`${id} `)));
        expect(plain(now.links), where).toEqual(
          plain(was.links.filter((link) => link.split(" ")[0] !== id && link.split(" ")[1] !== id)),
        );
        // Every other box keeps its group: the removed connection may have been what put it there.
        const homeWas = { ...wasHome };
        delete homeWas[id];
        expect(homes(now.groups), where).toEqual(homeWas);
        removes++;
      }
    }
    expect(moves).toBeGreaterThan(150);
    expect(removes).toBeGreaterThan(150);
  });
});
