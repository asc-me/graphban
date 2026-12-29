import { describe, expect, it } from "vitest";

import { readCanvasDiagram } from "@/lib/canvas/read";
import { canvasMoveToGroup, canvasRemoveBox } from "@/lib/diagram-edit";

describe("GRPH-3251 scratch reproduction", () => {
  it("(1) remove drops neighbour out of its group", () => {
    const src = "flowchart TD\ne(e) --> d\nsubgraph t\ne -.-> a\nend";
    const before = readCanvasDiagram(src)!;
    console.log("before e.group:", before.boxes.e.group);
    const after = canvasRemoveBox(src, "a");
    console.log(after);
    console.log("after e.group:", readCanvasDiagram(after)!.boxes.e.group);
    expect(readCanvasDiagram(after)!.boxes.e.group).toBe("t");
  });

  it("(2) move to a group that already names the box", () => {
    const src = "flowchart TD\nsubgraph s\nd[D]\nend\nsubgraph t\nd --> b\nend";
    const before = readCanvasDiagram(src)!;
    console.log("before d.group:", before.boxes.d.group);
    const after = canvasMoveToGroup(src, "d", "t");
    console.log(after);
    console.log("after d.group:", readCanvasDiagram(after)!.boxes.d.group);
    console.log("unchanged:", after === src);
    expect(readCanvasDiagram(after)!.boxes.d.group).toBe("t");
  });

  it("(2b) reverse order", () => {
    const src = "flowchart TD\nsubgraph s\nd --> b\nend\nsubgraph t\nd[D]\nend";
    console.log("before d.group:", readCanvasDiagram(src)!.boxes.d.group);
    const after = canvasMoveToGroup(src, "d", "t");
    console.log(after);
    console.log("after d.group:", readCanvasDiagram(after)!.boxes.d.group);
    console.log("unchanged:", after === src);
    expect(readCanvasDiagram(after)!.boxes.d.group).toBe("t");
  });
});
