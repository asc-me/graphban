import { describe, expect, it } from "vitest";

import { closedGroupOfStep, drawnInFlow, flowIds, numbersOnDrawn, readCanvasDiagram } from "@/lib/canvas";

const SOURCE = [
  "flowchart LR",
  '  subgraph g["Group"]',
  "    a[A]",
  "    b[B]",
  "  end",
  "  c[C]",
  "  d[D]",
  "  a --> b",
  "  b --> c",
  '  %% flow "Walk"',
  "  %%   1. a > b: Inside",
  "  %%   2. b > c: Out",
].join("\n");

describe("GRPH-3239 follow a flow", () => {
  it("reads a named flow and its steps from %% lines", () => {
    const diagram = readCanvasDiagram(SOURCE);
    expect(diagram?.flows).toEqual([
      {
        name: "Walk",
        steps: [
          { number: 1, from: "a", to: "b", text: "Inside", kind: null },
          { number: 2, from: "b", to: "c", text: "Out", kind: null },
        ],
      },
    ]);
  });

  it("keeps a group bright when a box inside it is in the flow, and names the closed group of an inner step", () => {
    const diagram = readCanvasDiagram(SOURCE)!;
    const flow = diagram.flows[0];
    const inFlow = flowIds(flow);
    expect(drawnInFlow(diagram, "d", inFlow)).toBe(false);
    expect(drawnInFlow(diagram, "g", inFlow)).toBe(true);
    expect(drawnInFlow(diagram, "c", inFlow)).toBe(true);
    expect(closedGroupOfStep(diagram, flow.steps[0], new Set(["g"]))).toBe("g");
    expect(closedGroupOfStep(diagram, flow.steps[1], new Set(["g"]))).toBeNull();
    expect(numbersOnDrawn(diagram, flow, "g", new Set(["g"]))).toEqual([1, 2]);
  });
});
