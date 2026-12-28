import { spawnSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

import {
  anySharedTrack,
  boxesOfConnection,
  layoutScene,
  lineCrossesBox,
  pointsFromPath,
  readCanvasDiagram,
  visibleScene,
} from "@/lib/canvas";

const STACK = [
  "flowchart LR",
  '  n_app__web["web"]',
  '  n_app__backend["backend"]',
  '  n_app__db["postgres"]',
  '  n_app__redis["redis"]',
  '  n_host__api["api host"]',
  '  n_host__web["web host"]',
  "  n_app__web --> n_app__backend",
  "  n_app__backend --> n_app__db",
  "  n_app__backend --> n_app__redis",
  "  n_app__web --> n_host__web",
  "  n_app__backend --> n_host__api",
  "  n_app__db --> n_host__api",
  "  n_app__redis --> n_host__api",
  "  n_host__web --> n_host__api",
].join("\n");

const CYCLE_NESTED = [
  "flowchart LR",
  "  in --> a",
  '  subgraph outer["Outer"]',
  '    subgraph inner["Inner"]',
  "      a --> b",
  "      b --> c",
  "    end",
  "    c --> d",
  "  end",
  "  d --> a",
  "  d --> out",
].join("\n");

function generated(): string {
  const lines = ["flowchart LR"];
  for (let g = 0; g < 10; g++) {
    lines.push(`  subgraph g${g}["Group ${g}"]`);
    for (let b = 0; b < 15; b++) lines.push(`    b${g * 15 + b}[Box ${g * 15 + b}]`);
    lines.push("  end");
  }
  for (let e = 0; e < 300; e++) lines.push(`  b${(e * 7) % 150} --> b${(e * 13 + 5) % 150}`);
  return lines.join("\n");
}

function inspect(source: string, closed: string[] = []) {
  const diagram = readCanvasDiagram(source)!;
  const scene = visibleScene(diagram, new Set(closed));
  const layout = layoutScene(diagram, scene);
  const paths = layout.connections.map((edge) => pointsFromPath(edge.d));
  const crosses: string[] = [];
  layout.connections.forEach((edge, i) => {
    const own = boxesOfConnection(layout.boxes, edge.from, edge.to);
    for (const box of Object.values(layout.boxes)) {
      if (own.has(box.id)) continue;
      if (lineCrossesBox(paths[i], box)) crosses.push(`${edge.from}->${edge.to} x ${box.id}`);
    }
  });
  return { layout, crosses, shared: anySharedTrack(paths) };
}

function positionsOf(source: string, closed: string[] = []): Record<string, { x: number; y: number }> {
  const diagram = readCanvasDiagram(source)!;
  const layout = layoutScene(diagram, visibleScene(diagram, new Set(closed)));
  return Object.fromEntries(Object.values(layout.boxes).map((box) => [box.id, { x: box.x, y: box.y }]));
}

function positionsInChild(source: string): Record<string, { x: number; y: number }> {
  const dir = mkdtempSync(join(tmpdir(), "canvas-layout-"));
  const loader = join(dir, "loader.mjs");
  const child = join(dir, "child.mjs");
  writeFileSync(
    loader,
    `import { register } from "node:module";
import { pathToFileURL } from "node:url";
register("data:text/javascript," + encodeURIComponent(\`
  export async function resolve(specifier, context, next) {
    try { return await next(specifier, context); }
    catch (err) {
      if ((specifier.startsWith("./") || specifier.startsWith("../")) && !specifier.endsWith(".ts")) {
        return next(specifier + ".ts", context);
      }
      throw err;
    }
  }
\`), pathToFileURL("./"));
`,
  );
  writeFileSync(
    child,
    `import { readCanvasDiagram } from ${JSON.stringify(join(process.cwd(), "src/lib/canvas/read.ts"))};
import { visibleScene } from ${JSON.stringify(join(process.cwd(), "src/lib/canvas/collapse.ts"))};
import { layoutScene } from ${JSON.stringify(join(process.cwd(), "src/lib/canvas/layout.ts"))};
const diagram = readCanvasDiagram(process.env.CANVAS_SOURCE);
const layout = layoutScene(diagram, visibleScene(diagram, new Set()));
const positions = Object.fromEntries(Object.values(layout.boxes).map((box) => [box.id, { x: box.x, y: box.y }]));
process.stdout.write(JSON.stringify(positions));
`,
  );
  const run = spawnSync(
    process.execPath,
    ["--experimental-strip-types", "--no-warnings", "--import", loader, child],
    { encoding: "utf8", env: { ...process.env, CANVAS_SOURCE: source } },
  );
  expect(run.status, run.stderr).toBe(0);
  return JSON.parse(run.stdout) as Record<string, { x: number; y: number }>;
}

describe("GRPH-3244 lines", () => {
  it("keeps every Stack map and 150/300 line off foreign boxes and off every other track", () => {
    const generatedSource = generated();
    const closed = ["g0", "g1", "g2", "g3", "g4", "g5", "g6", "g7", "g8", "g9"];
    for (const [source, shut] of [
      [STACK, []],
      [generatedSource, []],
      [generatedSource, closed],
    ] as const) {
      const { crosses, shared } = inspect(source, [...shut]);
      expect(crosses).toEqual([]);
      expect(shared).toBe(false);
    }
  });
});

describe("GRPH-3244 same text, same picture", () => {
  it("lays out the same text twice in two processes with identical positions", () => {
    for (const source of [STACK, CYCLE_NESTED]) {
      const first = positionsInChild(source);
      const second = positionsInChild(source);
      expect(second).toEqual(first);
      expect(first).toEqual(positionsOf(source));
    }
  });
});
