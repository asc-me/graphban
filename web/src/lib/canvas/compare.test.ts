import { describe, expect, it } from "vitest";

import {
  canvasUnchanged,
  compareCanvas,
  layoutScene,
  readCanvasDiagram,
  visibleScene,
} from "@/lib/canvas";

function read(...lines: string[]) {
  const diagram = readCanvasDiagram(lines.join("\n"));
  expect(diagram).not.toBeNull();
  return diagram!;
}

function place(diagram: ReturnType<typeof read>, id: string): { x: number; y: number } {
  const scene = visibleScene(diagram, new Set());
  const laid = layoutScene(diagram, scene).boxes[id];
  expect(laid).toBeDefined();
  return { x: laid.x, y: laid.y };
}

describe("GRPH-3242 movement never means change", () => {
  it("reports no change when the same boxes and connections sit in a different layout", () => {
    const across = read("flowchart LR", "  a[A] --> b[B]", "  b --> c[C]");
    const down = read("flowchart TD", "  a[A] --> b[B]", "  b --> c[C]");
    expect(place(across, "b")).not.toEqual(place(down, "b"));
    const change = compareCanvas(across, down);
    expect(canvasUnchanged(change)).toBe(true);
    expect(change.boxes).toEqual([]);
    expect(change.connections).toEqual([]);
  });

  it("lists a new box and a removed connection, and ignores a layout-only shift", () => {
    const before = read("flowchart LR", "  a[A] --> b[B]", "  b --> c[C]");
    const after = read("flowchart TD", "  a[A] --> b[B]", "  d[D]");
    const change = compareCanvas(before, after);
    expect(canvasUnchanged(change)).toBe(false);
    expect(change.boxes).toEqual([
      { id: "c", label: "C", kind: "gone" },
      { id: "d", label: "D", kind: "new" },
    ]);
    expect(change.connections).toEqual([{ from: "b", to: "c", label: "", kind: "gone" }]);
  });

  it("treats a renamed box as a change", () => {
    const before = read("flowchart LR", "  a[A] --> b[B]");
    const after = read("flowchart LR", "  a[Start] --> b[B]");
    expect(compareCanvas(before, after).boxes).toEqual([{ id: "a", label: "Start", kind: "changed" }]);
  });
});
