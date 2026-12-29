import { describe, it } from "vitest";

import { readCanvasDiagram } from "@/lib/canvas/read";
import { canvasMoveToGroup } from "@/lib/diagram-edit";

const S_LINES = ["d[D]", "d --> e", "d{D2} --> e", "e --> d", "d -.-> e"];
const T_LINES = ["d --> b", "d[D]", "d{D2} --> b", "b --> d", "d -.-> b"];

describe("GRPH-3251 scratch fuzz (2)", () => {
  it("finds silent no-ops and wrong groups", () => {
    const fails: string[] = [];
    let count = 0;
    for (const sLine of S_LINES) {
      for (const tLine of T_LINES) {
        for (const order of ["st", "ts"] as const) {
          for (const indent of ["", "  "]) {
            const src =
              order === "st"
                ? `flowchart TD\n${indent}subgraph s\n${indent}  ${sLine}\n${indent}end\n${indent}subgraph t\n${indent}  ${tLine}\n${indent}end`
                : `flowchart TD\n${indent}subgraph t\n${indent}  ${tLine}\n${indent}end\n${indent}subgraph s\n${indent}  ${sLine}\n${indent}end`;
            for (const target of ["s", "t"]) {
              count++;
              const before = readCanvasDiagram(src);
              if (!before?.boxes.d) continue;
              const after = canvasMoveToGroup(src, "d", target);
              const afterD = readCanvasDiagram(after);
              if (after === src && before.boxes.d.group !== target) {
                fails.push(`${src}\n-> move d to ${target}: NO-OP, d.group=${before.boxes.d.group}`);
              } else if (afterD?.boxes.d && afterD.boxes.d.group !== target) {
                fails.push(`${src}\n-> move d to ${target}: d.group=${afterD.boxes.d.group}`);
              }
            }
          }
        }
      }
    }
    console.log(`tried ${count}, failures ${fails.length}`);
    for (const f of fails.slice(0, 12)) console.log("=".repeat(50) + "\n" + f);
  });
});
