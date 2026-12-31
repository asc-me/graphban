import { spawnSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

import {
  TRACK,
  anySharedTrack,
  boxesOfConnection,
  layoutScene,
  lineCrossesBox,
  lineEntersBox,
  pointsFromPath,
  readCanvasDiagram,
  visibleScene,
  type LaidBox,
} from "@/lib/canvas";
import { labelRect, routeConnections, type LabelRect } from "@/lib/canvas/route";

/**
 * A stand-in in the Stack map's shape: hosts are groups, the apps on a host are its
 * boxes, and connections run between apps, to a service outside, and between hosts.
 * The Stack page's own export arrives with GRPH-3245.
 */
const STACK = [
  "flowchart LR",
  '  subgraph n_host__web["web host"]',
  '    n_app__web["web"]',
  '    n_app__docs["docs"]',
  "  end",
  '  subgraph n_host__api["api host"]',
  '    n_app__backend["backend"]',
  '    n_app__worker["worker"]',
  '    n_app__db["postgres"]',
  '    n_app__redis["redis"]',
  "  end",
  '  n_ext__mail["mail provider"]',
  "  n_app__web --> n_app__backend",
  "  n_app__docs --> n_app__backend",
  "  n_app__backend --> n_app__db",
  "  n_app__backend --> n_app__redis",
  "  n_app__worker --> n_app__redis",
  "  n_app__worker --> n_app__db",
  "  n_app__worker --> n_ext__mail",
  "  n_app__backend --> n_ext__mail",
  "  n_host__web --> n_host__api",
].join("\n");
const STACK_GROUPS = ["n_host__web", "n_host__api"];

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

/** `groups` groups of 15 boxes, and `edges` connections spread over all of them. */
function generated(groups = 10, edges = 300): string {
  const boxes = groups * 15;
  const lines = ["flowchart LR"];
  for (let g = 0; g < groups; g++) {
    lines.push(`  subgraph g${g}["Group ${g}"]`);
    for (let b = 0; b < 15; b++) lines.push(`    b${g * 15 + b}[Box ${g * 15 + b}]`);
    lines.push("  end");
  }
  for (let e = 0; e < edges; e++) lines.push(`  b${(e * 7) % boxes} --> b${(e * 13 + 5) % boxes}`);
  return lines.join("\n");
}

function around(outer: LaidBox, inner: LaidBox): boolean {
  return (
    inner.x >= outer.x && inner.y >= outer.y && inner.x + inner.w <= outer.x + outer.w && inner.y + inner.h <= outer.y + outer.h
  );
}

function inspect(source: string, closed: string[] = []) {
  const diagram = readCanvasDiagram(source)!;
  const scene = visibleScene(diagram, new Set(closed));
  const layout = layoutScene(diagram, scene);
  // A box connected to itself is drawn as a curve beside the box, not on tracks.
  const drawn = layout.connections.filter((edge) => edge.from !== edge.to);
  const paths = drawn.map((edge) => pointsFromPath(edge.d));
  const crosses: string[] = [];
  const entersOwn: string[] = [];
  drawn.forEach((edge, i) => {
    const own = boxesOfConnection(layout.boxes, edge.from, edge.to);
    for (const box of Object.values(layout.boxes)) {
      if (own.has(box.id)) continue;
      if (lineCrossesBox(paths[i], box)) crosses.push(`${edge.from}->${edge.to} x ${box.id}`);
    }
    // A line touches the two boxes it joins at their borders and runs through neither.
    // A group around the other end is the one box it runs inside.
    const from = layout.boxes[edge.from];
    const to = layout.boxes[edge.to];
    if (!around(from, to) && lineEntersBox(paths[i], from)) entersOwn.push(`${edge.from}->${edge.to} in ${edge.from}`);
    if (!around(to, from) && lineEntersBox(paths[i], to)) entersOwn.push(`${edge.from}->${edge.to} in ${edge.to}`);
  });
  const boxes = Object.values(layout.boxes);
  const spread = {
    // How far the picture reaches past its boxes, to make room for lines.
    width: layout.width - Math.max(...boxes.map((box) => box.x + box.w)),
    height: layout.height - Math.max(...boxes.map((box) => box.y + box.h)),
    left: Math.min(...boxes.map((box) => box.x)),
    top: Math.min(...boxes.map((box) => box.y)),
  };
  return {
    layout,
    lines: drawn.length,
    crosses,
    entersOwn,
    shared: anySharedTrack(paths),
    // Side by side nearer than half a track reads as one line too.
    close: anySharedTrack(paths, TRACK / 2 - 0.01),
    spread,
  };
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
      [STACK, STACK_GROUPS],
      [generatedSource, []],
      [generatedSource, closed],
    ] as const) {
      const { layout, lines, crosses, entersOwn, shared, close } = inspect(source, [...shut]);
      // The groups named are the diagram's groups, and closing them leaves lines to check.
      for (const group of shut) expect(layout.boxes[group], group).toBeDefined();
      expect(lines).toBeGreaterThan(0);
      expect(crosses).toEqual([]);
      expect(entersOwn).toEqual([]);
      expect(shared).toBe(false);
      expect(close).toBe(false);
    }
  });

  it("keeps the rules for many diagrams with cycles, nested groups, closed groups and every direction", () => {
    // A small fixed-seed generator: the same diagrams on every run.
    let seed = 20261228;
    const random = (below: number) => {
      seed = (seed * 1103515245 + 12345) % 2147483648;
      return Math.floor((seed / 2147483648) * below);
    };
    let lines = 0;
    for (let round = 0; round < 300; round++) {
      const groups = random(5);
      const boxes = 2 + random(11);
      const parentOf: (number | null)[] = [];
      for (let g = 0; g < groups; g++) parentOf.push(g > 0 && random(2) ? random(g) : null);
      const homeOf: (number | null)[] = [];
      for (let b = 0; b < boxes; b++) homeOf.push(groups > 0 && random(3) ? random(groups) : null);
      const text = [`flowchart ${["LR", "RL", "TD", "BT"][random(4)]}`];
      const write = (group: number | null, indent: string) => {
        for (let b = 0; b < boxes; b++) if (homeOf[b] === group) text.push(`${indent}b${b}[Box ${b}]`);
        for (let g = 0; g < groups; g++) {
          if (parentOf[g] !== group) continue;
          text.push(`${indent}subgraph g${g}["Group ${g}"]`);
          write(g, `${indent}  `);
          text.push(`${indent}end`);
        }
      };
      write(null, "  ");
      const ends = [
        ...Array.from({ length: boxes }, (_, b) => `b${b}`),
        ...Array.from({ length: groups }, (_, g) => `g${g}`),
      ];
      for (let e = random(boxes * 3); e > 0; e--) text.push(`  ${ends[random(ends.length)]} --> ${ends[random(ends.length)]}`);
      const closed = Array.from({ length: groups }, (_, g) => `g${g}`).filter(() => random(2) === 1);
      const found = inspect(text.join("\n"), closed);
      const where = `round ${round}: ${text.join(" / ")} closed ${closed.join(",")}`;
      expect(found.crosses, where).toEqual([]);
      expect(found.entersOwn, where).toEqual([]);
      expect(found.shared, where).toBe(false);
      expect(found.close, where).toBe(false);
      lines += found.lines;
    }
    expect(lines).toBeGreaterThan(1000);
  });

  it("puts every line on the nearest free track, so the picture stays close to its boxes", () => {
    for (const [groups, edges] of [
      [2, 45],
      [10, 300],
    ]) {
      const { lines, spread } = inspect(generated(groups, edges));
      expect(lines).toBe(edges);
      // A line that has to go around takes the first free track outside the boxes.
      // Were every line to go around on one side, that is one track a line; a rail
      // placed by the line's number in the text reaches several times as far.
      const most = lines * TRACK + 96;
      expect(spread.height).toBeLessThanOrEqual(most);
      expect(spread.width).toBeLessThanOrEqual(most);
      expect(spread.top).toBeLessThanOrEqual(most);
      expect(spread.left).toBeLessThanOrEqual(most);
    }
    // 30 boxes and 45 lines fit with almost no room added.
    const small = inspect(generated(2, 45)).spread;
    expect(small.height + small.top).toBeLessThanOrEqual(160);
  });

  it("keeps boxes at their normal gaps however many lines meet at one box", () => {
    // 16 boxes that each connect to one hub. A gap is sized by the lines that use it,
    // so the 16 stand as close as 16 unconnected boxes do: 48 high and 36 apart across
    // the page, 148 wide and 56 apart down it.
    const normal = { high: 16 * 48 + 15 * 36, wide: 16 * 148 + 15 * 56 };
    for (const direction of ["LR", "RL", "TD", "BT"]) {
      for (const callers of [16, 24]) {
        const names = Array.from({ length: callers }, (_, i) => `c${i}`);
        const { layout, crosses, entersOwn, shared, close } = inspect(
          [`flowchart ${direction}`, ...names.map((name) => `  ${name} --> hub`)].join("\n"),
        );
        const boxes = names.map((name) => layout.boxes[name]);
        const sideways = direction === "LR" || direction === "RL";
        const span = sideways
          ? Math.max(...boxes.map((box) => box.y + box.h)) - Math.min(...boxes.map((box) => box.y))
          : Math.max(...boxes.map((box) => box.x + box.w)) - Math.min(...boxes.map((box) => box.x));
        const most = ((sideways ? normal.high : normal.wide) * callers) / 16;
        const where = `${direction} ${callers}`;
        expect(span, where).toBeLessThanOrEqual(most * 1.15);
        // The picture is the boxes and its margin, with no room added for lines.
        expect(sideways ? layout.height : layout.width, where).toBeLessThanOrEqual((most + 48) * 1.15);
        expect(crosses, where).toEqual([]);
        expect(entersOwn, where).toEqual([]);
        expect(shared, where).toBe(false);
        expect(close, where).toBe(false);
      }
    }
  });

  it("keeps the rules for a hub of any size, lines in or out, in every direction", () => {
    for (const direction of ["LR", "RL", "TD", "BT"]) {
      for (let callers = 1; callers <= 40; callers++) {
        for (const line of [(i: number) => `  c${i} --> hub`, (i: number) => `  hub --> c${i}`]) {
          const found = inspect([`flowchart ${direction}`, ...Array.from({ length: callers }, (_, i) => line(i))].join("\n"));
          const where = `${direction} ${callers} ${line(0)}`;
          expect(found.lines, where).toBe(callers);
          expect(found.crosses, where).toEqual([]);
          expect(found.entersOwn, where).toEqual([]);
          expect(found.shared, where).toBe(false);
          expect(found.close, where).toBe(false);
        }
      }
    }
  });

  it("widens only the gap its lines turn in", () => {
    // Twelve lines turn between the first two columns. One runs on to the third.
    const text = ["flowchart LR", ...Array.from({ length: 12 }, (_, i) => `  a${i} --> b`), "  b --> c"];
    const { layout, crosses, shared } = inspect(text.join("\n"));
    const { a0, b, c } = layout.boxes;
    expect(b.x - (a0.x + a0.w)).toBeGreaterThanOrEqual(12 * TRACK);
    expect(c.x - (b.x + b.w)).toBe(56);
    expect(crosses).toEqual([]);
    expect(shared).toBe(false);
  });

  it("makes room between the boxes of a column for the lines that run past it", () => {
    // The second column has three boxes. Every line from the first column to the
    // third runs past it.
    const past = (lines: number) => {
      const text = ["flowchart LR", "  a0 --> m0", "  a0 --> m1", "  a0 --> m2"];
      for (let i = 0; i < lines; i++) text.push(`  m0 --> z${i}`, `  a${i} --> z${i}`);
      const found = inspect(text.join("\n"));
      expect(found.crosses).toEqual([]);
      expect(found.entersOwn).toEqual([]);
      expect(found.shared).toBe(false);
      expect(found.close).toBe(false);
      const { m0, m1 } = found.layout.boxes;
      return m1.y - (m0.y + m0.h);
    };
    // A few lines fit in the normal gap. Many get one track each, shared out over the gaps.
    expect(past(2)).toBe(36);
    expect(past(20)).toBeGreaterThan(36);
    expect(past(20)).toBeLessThanOrEqual(TRACK + 10 * TRACK);
  });

  it("turns the line of a boxed-in box once, through the gap beside it, to its group's border", () => {
    for (const direction of ["LR", "TD"]) {
      // Nine boxes in three rows of three. The middle one has a box on every side.
      const text = [`flowchart ${direction}`, '  subgraph g["G"]'];
      for (const row of [1, 2, 3]) text.push(`    a${row} --> m${row}`, `    m${row} --> z${row}`);
      text.push("  end", "  m2 --> g", "  g --> m2");
      const { layout, crosses, entersOwn, shared, close } = inspect(text.join("\n"));
      expect(crosses, direction).toEqual([]);
      expect(entersOwn, direction).toEqual([]);
      expect(shared, direction).toBe(false);
      expect(close, direction).toBe(false);
      const g = layout.boxes.g;
      for (const edge of layout.connections.filter((line) => line.from === "g" || line.to === "g")) {
        const points = pointsFromPath(edge.d);
        expect(points, direction).toHaveLength(3);
        const atGroup = edge.to === "g" ? points[2] : points[0];
        const onBorder =
          [g.x, g.x + g.w].some((x) => Math.abs(atGroup.x - x) < 0.01) || [g.y, g.y + g.h].some((y) => Math.abs(atGroup.y - y) < 0.01);
        expect(onBorder, direction).toBe(true);
        for (const p of points) {
          expect(p.x).toBeGreaterThanOrEqual(g.x - 0.01);
          expect(p.x).toBeLessThanOrEqual(g.x + g.w + 0.01);
          expect(p.y).toBeGreaterThanOrEqual(g.y - 0.01);
          expect(p.y).toBeLessThanOrEqual(g.y + g.h + 0.01);
        }
      }
    }
  });

  it("draws a connection between a box and the group around it straight to the group's border", () => {
    for (const lines of [
      ["flowchart LR", '  subgraph g["G"]', "    a --> b", "  end", "  a --> g"],
      ["flowchart TD", '  subgraph g["G"]', "    a --> b", "  end", "  g --> b"],
    ]) {
      const { layout, crosses, shared } = inspect(lines.join("\n"));
      expect(crosses).toEqual([]);
      expect(shared).toBe(false);
      const edge = layout.connections.find((line) => line.from === "g" || line.to === "g")!;
      const points = pointsFromPath(edge.d);
      expect(points).toHaveLength(2);
      const g = layout.boxes.g;
      const atGroup = edge.to === "g" ? points[1] : points[0];
      const onBorder =
        [g.x, g.x + g.w].some((x) => Math.abs(atGroup.x - x) < 0.01) || [g.y, g.y + g.h].some((y) => Math.abs(atGroup.y - y) < 0.01);
      expect(onBorder).toBe(true);
      // It stays inside the group: it does not leave and come back.
      for (const p of points) {
        expect(p.x).toBeGreaterThanOrEqual(g.x - 0.01);
        expect(p.x).toBeLessThanOrEqual(g.x + g.w + 0.01);
        expect(p.y).toBeGreaterThanOrEqual(g.y - 0.01);
        expect(p.y).toBeLessThanOrEqual(g.y + g.h + 0.01);
      }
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

describe("GRPH-3580 crowded label fallback", () => {
  it("takes the place on its own line that hides the least of the lines crossing it", () => {
    // One flat labeled line. Tall lines cross all of it, close together on the left and
    // further apart on the right, so every place hides some and the right hides fewest.
    const boxes: Record<string, LaidBox> = {
      a: { id: "a", x: 0, y: 200, w: 60, h: 40 },
      b: { id: "b", x: 520, y: 200, w: 60, h: 40 },
    };
    const connections = [{ from: "a", to: "b" }];
    const at = [90, 102, 114, 126, 138, 150, 162, 174, 186, 198, 210, 222, 234, 270, 306, 342, 378, 414, 450, 486];
    at.forEach((x, k) => {
      boxes[`t${k}`] = { id: `t${k}`, x: x - 4, y: 0, w: 8, h: 20 };
      boxes[`u${k}`] = { id: `u${k}`, x: x - 4, y: 420, w: 8, h: 20 };
      connections.push({ from: `t${k}`, to: `u${k}` });
    });
    const WIDTH = 80;
    const { routes } = routeConnections(boxes, connections, (index) => (index === 0 ? WIDTH : 0));
    const own = routes[0]!;
    const crossing = routes.slice(1).flatMap((route) =>
      route!.points.slice(1).map((b, k) => [route!.points[k], b] as const),
    );
    const hides = (rect: LabelRect) =>
      crossing.reduce((sum, [a, b]) => {
        const w = Math.min(rect.x + rect.w, Math.max(a.x, b.x)) - Math.max(rect.x, Math.min(a.x, b.x));
        const h = Math.min(rect.y + rect.h, Math.max(a.y, b.y)) - Math.max(rect.y, Math.min(a.y, b.y));
        return w <= 0 && h <= 0 ? sum : w < 0 || h < 0 ? sum : sum + w + h;
      }, 0);
    const chosen = labelRect(own, WIDTH);
    const y = own.points[0].y;
    const everywhere: number[] = [];
    for (let x = 60; x + WIDTH <= 520; x++) everywhere.push(hides(labelRect({ labelX: x + WIDTH / 2, labelY: y - 6, labelAnchor: "middle" }, WIDTH)));
    expect(Math.min(...everywhere), "no place is clear").toBeGreaterThan(0);
    expect(Math.max(...everywhere), "some places are worse").toBeGreaterThan(Math.min(...everywhere));
    expect(hides(chosen)).toBe(Math.min(...everywhere));
    expect(Math.abs(chosen.y + chosen.h / 2 - y), "beside its own line").toBeLessThan(20);
  });
});
