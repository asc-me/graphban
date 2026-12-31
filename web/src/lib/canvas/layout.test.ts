import { describe, expect, it, vi } from "vitest";

import {
  LABEL_H,
  TRACK,
  anySharedTrack,
  boxesOfConnection,
  labelRect,
  layoutScene,
  lineCrossesBox,
  lineEntersBox,
  pointsFromPath,
  readCanvasDiagram,
  visibleScene,
  type CanvasDiagram,
  type CanvasLayout,
  type VisibleScene,
} from "@/lib/canvas";
import * as canvasRoute from "@/lib/canvas/route";
import { labelTextWidth } from "@/lib/canvas/layout";

function lay(lines: string[], closed: string[] = []): { scene: VisibleScene; layout: CanvasLayout } {
  const diagram = readCanvasDiagram(lines.join("\n"));
  expect(diagram).not.toBeNull();
  const scene = visibleScene(diagram!, new Set(closed));
  return { scene, layout: layoutScene(diagram!, scene) };
}

/** Every box a reader sees has a place, and no two boxes side by side in one group overlap. */
function expectPlaced(scene: VisibleScene, layout: CanvasLayout): void {
  for (const box of scene.boxes) {
    const laid = layout.boxes[box.id];
    expect(laid, `box ${box.id} has a place`).toBeDefined();
    for (const n of [laid.x, laid.y, laid.w, laid.h]) expect(Number.isFinite(n)).toBe(true);
    expect(laid.w).toBeGreaterThan(0);
    expect(laid.h).toBeGreaterThan(0);
    expect(laid.x).toBeGreaterThanOrEqual(0);
    expect(laid.y).toBeGreaterThanOrEqual(0);
    expect(laid.x + laid.w).toBeLessThanOrEqual(layout.width);
    expect(laid.y + laid.h).toBeLessThanOrEqual(layout.height);
    if (box.parent !== null) {
      const frame = layout.boxes[box.parent];
      expect(laid.x).toBeGreaterThan(frame.x);
      expect(laid.y).toBeGreaterThan(frame.y);
      expect(laid.x + laid.w).toBeLessThan(frame.x + frame.w);
      expect(laid.y + laid.h).toBeLessThan(frame.y + frame.h);
    }
  }
  for (const a of scene.boxes) {
    for (const b of scene.boxes) {
      if (a.id >= b.id || a.parent !== b.parent) continue;
      const p = layout.boxes[a.id];
      const q = layout.boxes[b.id];
      const apart = p.x + p.w <= q.x || q.x + q.w <= p.x || p.y + p.h <= q.y || q.y + q.h <= p.y;
      expect(apart, `${a.id} and ${b.id} do not overlap`).toBe(true);
    }
  }
  expect(layout.connections).toHaveLength(scene.connections.length);
  for (const edge of layout.connections) {
    for (const n of [edge.x1, edge.y1, edge.x2, edge.y2, edge.labelX, edge.labelY]) {
      expect(Number.isFinite(n)).toBe(true);
    }
    expect(edge.d).not.toContain("NaN");
  }
}

describe("GRPH-3238 layout ends on a diagram with a cycle", () => {
  it("lays out a flow that loops back to its start, in the order the text reads", () => {
    const { scene, layout } = lay([
      "flowchart LR",
      "  start[Sign in] --> check{Password ok?}",
      "  check -->|no| start",
      "  check -->|yes| home[Home]",
    ]);
    expectPlaced(scene, layout);
    expect(Object.keys(layout.boxes).sort()).toEqual(["check", "home", "start"]);
    expect(layout.boxes.start.x).toBeLessThan(layout.boxes.check.x);
    expect(layout.boxes.check.x).toBeLessThan(layout.boxes.home.x);
    expect(layout.connections.map((edge) => [edge.from, edge.to, edge.label])).toEqual([
      ["start", "check", ""],
      ["check", "start", "no"],
      ["check", "home", "yes"],
    ]);
  });

  it("lays out two boxes that connect to each other, each connection on its own track", () => {
    const { scene, layout } = lay(["flowchart LR", "  web --> api", "  api --> web"]);
    expectPlaced(scene, layout);
    expect(Object.keys(layout.boxes).sort()).toEqual(["api", "web"]);
    expect(layout.boxes.web.x).toBeLessThan(layout.boxes.api.x);
    const [there, back] = layout.connections;
    expect([there.from, there.to, back.from, back.to]).toEqual(["web", "api", "api", "web"]);
    expect(there.d).not.toBe(back.d);
    expect(Math.abs(there.y1 - back.y1)).toBeGreaterThanOrEqual(10);
    // Each ends on the border of the box it points at.
    expect(there.x2).toBe(layout.boxes.api.x);
    expect(back.x2).toBe(layout.boxes.web.x + layout.boxes.web.w);
  });

  it("lays out a cycle that only closing a group makes", () => {
    const lines = [
      "flowchart LR",
      '  subgraph g["G"]',
      "    a",
      "    b",
      "  end",
      "  a --> n",
      "  n --> b",
    ];
    const open = lay(lines);
    expectPlaced(open.scene, open.layout);
    expect(Object.keys(open.layout.boxes).sort()).toEqual(["a", "b", "g", "n"]);
    const closed = lay(lines, ["g"]);
    expectPlaced(closed.scene, closed.layout);
    expect(Object.keys(closed.layout.boxes).sort()).toEqual(["g", "n"]);
    expect(closed.layout.connections.map((edge) => [edge.from, edge.to])).toEqual([
      ["g", "n"],
      ["n", "g"],
    ]);
    expect(closed.layout.boxes.g.x).toBeLessThan(closed.layout.boxes.n.x);
  });

  it("lays out a cycle reached from outside, a longer cycle and a box connected to itself", () => {
    const entered = lay(["flowchart TD", "  in --> a", "  a --> b", "  b --> c", "  c --> a", "  c --> out"]);
    expectPlaced(entered.scene, entered.layout);
    const y = (id: string) => entered.layout.boxes[id].y;
    expect([y("in"), y("a"), y("b"), y("c"), y("out")]).toEqual(
      [y("in"), y("a"), y("b"), y("c"), y("out")].slice().sort((p, q) => p - q),
    );
    expect(new Set([y("in"), y("a"), y("b"), y("c"), y("out")]).size).toBe(5);

    const ring = lay(["flowchart LR", "  a --> b", "  b --> c", "  c --> a"]);
    expectPlaced(ring.scene, ring.layout);

    const self = lay(["flowchart LR", "  retry -->|again| retry", "  retry --> done"]);
    expectPlaced(self.scene, self.layout);
    const loop = self.layout.connections[0];
    expect([loop.from, loop.to, loop.label]).toEqual(["retry", "retry", "again"]);
    expect(loop.d).toContain("C");
    expect(self.layout.width).toBeGreaterThan(loop.labelX);
  });

  it("gives every box a place for many diagrams with cycles, groups and closed groups", () => {
    // A small fixed-seed generator: the same diagrams on every run.
    let seed = 20261228;
    const random = (below: number) => {
      seed = (seed * 1103515245 + 12345) % 2147483648;
      return Math.floor((seed / 2147483648) * below);
    };
    for (let round = 0; round < 300; round++) {
      const groups = random(5);
      const boxes = 2 + random(11);
      const parentOf: (number | null)[] = [];
      for (let g = 0; g < groups; g++) parentOf.push(g > 0 && random(2) ? random(g) : null);
      const homeOf: (number | null)[] = [];
      for (let b = 0; b < boxes; b++) homeOf.push(groups > 0 && random(3) ? random(groups) : null);
      const lines = [`flowchart ${["LR", "RL", "TD", "BT"][random(4)]}`];
      const write = (group: number | null, indent: string) => {
        for (let b = 0; b < boxes; b++) if (homeOf[b] === group) lines.push(`${indent}b${b}[Box ${b}]`);
        for (let g = 0; g < groups; g++) {
          if (parentOf[g] !== group) continue;
          lines.push(`${indent}subgraph g${g}["Group ${g}"]`);
          write(g, `${indent}  `);
          lines.push(`${indent}end`);
        }
      };
      write(null, "  ");
      const ends = [
        ...Array.from({ length: boxes }, (_, b) => `b${b}`),
        ...Array.from({ length: groups }, (_, g) => `g${g}`),
      ];
      for (let e = random(boxes * 3); e > 0; e--) {
        const label = random(3) ? "" : `|label ${e}|`;
        lines.push(`  ${ends[random(ends.length)]} -->${label} ${ends[random(ends.length)]}`);
      }
      const closed = Array.from({ length: groups }, (_, g) => `g${g}`).filter(() => random(2) === 1);
      const { scene, layout } = lay(lines, closed);
      expectPlaced(scene, layout);
      expect(lay(lines, closed).layout).toEqual(layout);
    }
  });

  it("lays out 150 boxes and 300 connections, cycles included, within a load-independent size budget", () => {
    const lines = ["flowchart LR"];
    for (let g = 0; g < 10; g++) {
      lines.push(`  subgraph g${g}["Group ${g}"]`);
      for (let b = 0; b < 15; b++) lines.push(`    b${g * 15 + b}[Box ${g * 15 + b}]`);
      lines.push("  end");
    }
    for (let e = 0; e < 300; e++) lines.push(`  b${(e * 7) % 150} --> b${(e * 13 + 5) % 150}`);
    const diagram = readCanvasDiagram(lines.join("\n"))!;
    expect(Object.keys(diagram.boxes)).toHaveLength(150);
    expect(diagram.connections).toHaveLength(300);
    for (const closed of [[], ["g1", "g4", "g7"]]) {
      expectSizeHolds(diagram, "LR", closed, `LR cycles closed=${closed.length}`);
    }
  });
});

/** `groups` groups of 15 boxes, and `edges` connections spread over all of them. */
function generated(direction = "LR", groups = 10, edges = 300, labeled = false): string {
  const boxes = groups * 15;
  const lines = [`flowchart ${direction}`];
  for (let g = 0; g < groups; g++) {
    lines.push(`  subgraph g${g}["Group ${g}"]`);
    for (let b = 0; b < 15; b++) lines.push(`    b${g * 15 + b}[Box ${g * 15 + b}]`);
    lines.push("  end");
  }
  for (let e = 0; e < edges; e++) {
    const label = labeled ? `|connection ${e}|` : "";
    lines.push(`  b${(e * 7) % boxes} -->${label} b${(e * 13 + 5) % boxes}`);
  }
  return lines.join("\n");
}

/**
 * GRPH-3297: a busy CI runner shares its CPU, so a single wall-clock reading against a
 * fixed 1000ms limit failed with no code change (BT took 1044ms on ubuntu-srv-ci-1 while
 * an idle Mac took ~185ms). Size is asserted as work that load cannot change instead:
 *  - routing runs exactly once per layout — a count, read by spying routeConnections,
 *    so repeating the routing step is caught however the CPU is loaded;
 *  - the full diagram costs no more than a same-boxes, tenth-the-connections diagram
 *    times a fixed factor. Both times are read in this process, so CPU contention scales
 *    them together and the ratio holds under load. A track or routing step quadratic in
 *    connections blows the factor (calibrated on an idle host: clean <= ~40x, quadratic
 *    >= ~170x; the bound sits between at 120x). The big time is the best of two runs and
 *    the baseline the median of three, so one scheduler preemption cannot move the ratio.
 */
const SIZE_RATIO_LIMIT = 120;

function median(xs: number[]): number {
  return [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];
}

function expectSizeHolds(
  diagram: CanvasDiagram,
  direction: string,
  closed: string[],
  label: string,
): { scene: VisibleScene; layout: CanvasLayout } {
  const baseDiagram = readCanvasDiagram(generated(direction, 10, 30))!;
  const baseTimes: number[] = [];
  for (let i = 0; i < 3; i++) {
    const started = performance.now();
    layoutScene(baseDiagram, visibleScene(baseDiagram, new Set(closed)));
    baseTimes.push(performance.now() - started);
  }
  const baseline = median(baseTimes);

  const routeSpy = vi.spyOn(canvasRoute, "routeConnections");
  let scene!: VisibleScene;
  let layout!: CanvasLayout;
  const bigTimes: number[] = [];
  try {
    for (let i = 0; i < 2; i++) {
      const before = routeSpy.mock.calls.length;
      const started = performance.now();
      scene = visibleScene(diagram, new Set(closed));
      layout = layoutScene(diagram, scene);
      bigTimes.push(performance.now() - started);
      expect(routeSpy.mock.calls.length - before, `${label}: routing runs once per layout`).toBe(1);
    }
  } finally {
    routeSpy.mockRestore();
  }
  const elapsed = Math.min(...bigTimes);
  const ratio = elapsed / baseline;
  expect(
    ratio,
    `${label}: ${elapsed.toFixed(1)}ms vs baseline ${baseline.toFixed(2)}ms = ${ratio.toFixed(1)}x`,
  ).toBeLessThan(SIZE_RATIO_LIMIT);
  expectPlaced(scene, layout);
  return { scene, layout };
}

describe("GRPH-3243 size", () => {
  const closedAll = Array.from({ length: 10 }, (_, g) => `g${g}`);
  const cases = ["LR", "RL", "TD", "BT"].flatMap((direction) =>
    [[], closedAll].map((closed) => ({ direction, closed, name: `${direction} closed=${closed.length}` })),
  );
  // GRPH-3310: one test per case. All eight in one test ran past the 5000ms timeout
  // on a loaded host even though every ratio held; a case alone stays far under it.
  it.each(cases)(
    "lays out the generated diagram of 150 boxes and 300 connections ($name) within a load-independent size budget",
    ({ direction, closed, name }) => {
      const diagram = readCanvasDiagram(generated(direction));
      expect(diagram).not.toBeNull();
      expect(Object.keys(diagram!.boxes)).toHaveLength(150);
      expect(diagram!.connections).toHaveLength(300);
      const { scene, layout } = expectSizeHolds(diagram!, direction, closed, name);
      if (closed.length === 0) {
        expect(scene.boxes.filter((box) => box.kind === "box")).toHaveLength(150);
        expect(layout.connections).toHaveLength(300);
      }
    },
  );
});

describe("GRPH-3238 layout keeps what the text says", () => {
  it("draws two connections between the same boxes on separate tracks, each with its label apart", () => {
    for (const direction of ["LR", "TD"]) {
      const { scene, layout } = lay([`flowchart ${direction}`, "  a -->|ok| b", "  a -->|fails| b"]);
      expectPlaced(scene, layout);
      const [ok, fails] = layout.connections;
      expect([ok.label, fails.label]).toEqual(["ok", "fails"]);
      expect(ok.d).not.toBe(fails.d);
      const apart = Math.hypot(ok.labelX - fails.labelX, ok.labelY - fails.labelY);
      expect(apart).toBeGreaterThanOrEqual(14);
      // Across a flat line a label sits above it; beside a steep one, each on its outer side.
      expect([ok.labelAnchor, fails.labelAnchor].sort()).toEqual(
        direction === "LR" ? ["middle", "middle"] : ["end", "start"],
      );
    }
  });

  it("puts each label of two steep lines between the same boxes on the outer side of its own line", () => {
    for (const lines of [
      ["flowchart TD", "  a -->|ok| b", "  a -->|fails| b"],
      ["flowchart TD", "  a -->|ask| b", "  b -->|answer| a"],
    ]) {
      const { scene, layout } = lay(lines);
      expectPlaced(scene, layout);
      const [left, right] = [...layout.connections].sort((p, q) => p.x1 - q.x1);
      expect(left.x1).toBeLessThan(right.x1);
      expect(left.labelAnchor).toBe("end");
      expect(left.labelX).toBeLessThan(left.x1);
      expect(right.labelAnchor).toBe("start");
      expect(right.labelX).toBeGreaterThan(right.x1);
    }
  });

  it("keeps the labels of three steep lines between the same boxes off each other", () => {
    const { scene, layout } = lay(["flowchart TD", "  a -->|one| b", "  a -->|two| b", "  a -->|three| b"]);
    expectPlaced(scene, layout);
    const byX = [...layout.connections].sort((p, q) => p.x1 - q.x1);
    expect(byX.map((edge) => edge.labelAnchor)).toEqual(["end", "start", "start"]);
    // The two labels on the right start at different heights, a text line apart.
    expect(Math.abs(byX[1].labelY - byX[2].labelY)).toBeGreaterThanOrEqual(12);
  });

  it("draws connections between two facing boxes of different widths straight, apart, each label beside its line", () => {
    const { scene, layout } = lay([
      "flowchart TD",
      '  a["A box with a rather long name"] -->|ok| b[Home]',
      "  a -->|fails| b",
      "  b -->|again| a",
    ]);
    expectPlaced(scene, layout);
    const byX = [...layout.connections].sort((p, q) => p.x1 - q.x1);
    for (const edge of byX) {
      // One stretch, straight down or up: no bend for a label to lie across.
      expect(edge.d.match(/[ML]/g)).toEqual(["M", "L"]);
      expect(edge.x1).toBe(edge.x2);
      expect(edge.labelAnchor).not.toBe("middle");
    }
    expect(byX[1].x1 - byX[0].x1).toBeGreaterThanOrEqual(16);
    expect(byX[2].x1 - byX[1].x1).toBeGreaterThanOrEqual(16);
    // The line between the two has more room on its left here, so its label sits there.
    expect(byX[1].x1 - byX[0].x1).toBeGreaterThan(byX[2].x1 - byX[1].x1);
    expect(byX.map((edge) => edge.labelAnchor)).toEqual(["end", "end", "start"]);
    // Two labels on one side sit at different heights.
    expect(byX[0].labelY).not.toBe(byX[1].labelY);
  });

  it("makes room on the left for a label that sits left of its line", () => {
    const label = "the password does not match the stored hash";
    const { scene, layout } = lay(["flowchart TD", `  a -->|${label}| b`, "  a -->|ok| b"]);
    expectPlaced(scene, layout);
    const [edge] = layout.connections;
    expect(edge.labelAnchor).toBe("end");
    expect(edge.labelX - labelTextWidth(label)).toBeGreaterThanOrEqual(0);
  });

  it("makes the picture wide enough for a label beside a steep line", () => {
    const label = "the password does not match the stored hash";
    const { scene, layout } = lay(["flowchart TD", `  a -->|${label}| b`]);
    expectPlaced(scene, layout);
    const [edge] = layout.connections;
    expect(edge.labelAnchor).toBe("start");
    expect(layout.width).toBeGreaterThanOrEqual(edge.labelX + labelTextWidth(label));
  });

  it("reads RL and BT from the other side", () => {
    const x = (direction: string, id: string) => lay([`flowchart ${direction}`, "  a --> b"]).layout.boxes[id];
    expect(x("LR", "a").x).toBeLessThan(x("LR", "b").x);
    expect(x("RL", "a").x).toBeGreaterThan(x("RL", "b").x);
    expect(x("TD", "a").y).toBeLessThan(x("TD", "b").y);
    expect(x("BT", "a").y).toBeGreaterThan(x("BT", "b").y);
    for (const direction of ["RL", "BT"]) {
      const { scene, layout } = lay([
        `flowchart ${direction}`,
        '  subgraph g["G"]',
        "    a --> b",
        "  end",
        "  b --> n",
      ]);
      expectPlaced(scene, layout);
    }
  });

  it("makes a box as wide as its label, and the gap as wide as the label drawn across it", () => {
    const { scene, layout } = lay([
      "flowchart LR",
      "  a[Check the password against the stored hash] -->|the password does not match| b[No]",
    ]);
    expectPlaced(scene, layout);
    expect(layout.boxes.a.w).toBeGreaterThan(layout.boxes.b.w);
    expect(layout.boxes.a.w).toBeGreaterThanOrEqual("Check the password against the stored hash".length * 7);
    const gap = layout.boxes.b.x - (layout.boxes.a.x + layout.boxes.a.w);
    expect(gap).toBeGreaterThanOrEqual(labelTextWidth("the password does not match"));
  });

  it("puts a group after a box that connects into it, and before one it connects out to", () => {
    const { scene, layout } = lay([
      "flowchart TD",
      "  z --> b",
      '  subgraph g["G"]',
      '    subgraph inner["Inner"]',
      "      b",
      "    end",
      "    c",
      "  end",
      "  c --> a",
    ]);
    expectPlaced(scene, layout);
    const bottom = (id: string) => layout.boxes[id].y + layout.boxes[id].h;
    expect(bottom("z")).toBeLessThan(layout.boxes.g.y);
    expect(bottom("g")).toBeLessThan(layout.boxes.a.y);
  });

  it("orders boxes by the text, the same way in every locale", () => {
    const { layout } = lay(["flowchart LR", "  b", "  a", "  B"]);
    const order = Object.values(layout.boxes)
      .sort((p, q) => p.y - q.y)
      .map((box) => box.id);
    expect(order).toEqual(["b", "a", "B"]);
  });
});

describe("GRPH-3244 small edits stay small", () => {
  const along = (layout: CanvasLayout, ids: string[]) =>
    ids
      .slice()
      .sort((p, q) => layout.boxes[p].y - layout.boxes[q].y || layout.boxes[p].x - layout.boxes[q].x);

  it("renaming one box keeps every box in the same order", () => {
    const before = lay([
      "flowchart LR",
      '  subgraph g["G"]',
      "    b[Beta]",
      "    a[Alpha]",
      "    c[Gamma]",
      "  end",
      "  a --> b",
      "  b --> c",
      "  n[Neighbor]",
      "  c --> n",
    ]);
    const after = lay([
      "flowchart LR",
      '  subgraph g["G"]',
      "    bee[Beta]",
      "    a[Alpha]",
      "    c[Gamma]",
      "  end",
      "  a --> bee",
      "  bee --> c",
      "  n[Neighbor]",
      "  c --> n",
    ]);
    expect(along(before.layout, ["b", "a", "c"]).map((id) => (id === "b" ? "bee" : id))).toEqual(
      along(after.layout, ["bee", "a", "c"]),
    );
    expect(along(before.layout, ["g", "n"])).toEqual(along(after.layout, ["g", "n"]));
  });

  it("adding one unconnected box keeps the order of the others in their groups", () => {
    const before = lay([
      "flowchart LR",
      '  subgraph g["G"]',
      "    b[Beta]",
      "    a[Alpha]",
      "    c[Gamma]",
      "  end",
      '  subgraph h["H"]',
      "    d[Delta]",
      "    e[Epsilon]",
      "  end",
      "  a --> d",
    ]);
    const after = lay([
      "flowchart LR",
      '  subgraph g["G"]',
      "    b[Beta]",
      "    a[Alpha]",
      "    extra[Extra]",
      "    c[Gamma]",
      "  end",
      '  subgraph h["H"]',
      "    d[Delta]",
      "    e[Epsilon]",
      "  end",
      "  a --> d",
    ]);
    expect(along(after.layout, ["b", "a", "c"])).toEqual(along(before.layout, ["b", "a", "c"]));
    expect(along(after.layout, ["d", "e"])).toEqual(along(before.layout, ["d", "e"]));
  });
});

describe("GRPH-3252 lanes", () => {
  const LANES = [
    "flowchart TD",
    "  person[Person] --> form[Sign-up form]",
    "  form --> check{Valid?}",
    "  check -->|yes| account[Account]",
    "  check -->|no| form",
    "  account --> welcome[Welcome email]",
    '  %% lane user "Person": person, form',
    '  %% lane app "App": check, account',
    '  %% lane email "Email": welcome',
  ];

  it("places each box in its role's lane, the lanes beside each other", () => {
    const { scene, layout } = lay(LANES);
    expectPlaced(scene, layout);
    const laneOf: Record<string, string> = {
      person: "user",
      form: "user",
      check: "app",
      account: "app",
      welcome: "email",
    };
    for (const [id, lane] of Object.entries(laneOf)) {
      const b = layout.boxes[id];
      const f = layout.boxes[lane];
      expect(b.x, `${id} sits in lane ${lane}`).toBeGreaterThanOrEqual(f.x);
      expect(b.y).toBeGreaterThanOrEqual(f.y);
      expect(b.x + b.w).toBeLessThanOrEqual(f.x + f.w);
      expect(b.y + b.h).toBeLessThanOrEqual(f.y + f.h);
    }
    // TD: lanes are columns side by side, and the flow reads down each one.
    expect(layout.boxes.user.x + layout.boxes.user.w).toBeLessThanOrEqual(layout.boxes.app.x);
    expect(layout.boxes.app.x + layout.boxes.app.w).toBeLessThanOrEqual(layout.boxes.email.x);
    expect(layout.boxes.person.y).toBeLessThan(layout.boxes.form.y);
    expect(layout.boxes.check.y).toBeLessThan(layout.boxes.account.y);
  });

  it("a closed lane is one box, and the same text and closed lanes give the same picture", () => {
    const first = lay(LANES, ["app"]);
    const second = lay(LANES, ["app"]);
    expect(first.layout).toEqual(second.layout);
    expect(first.scene.boxes.find((box) => box.id === "app")?.closed).toBe(true);
    expect(first.layout.boxes.check).toBeUndefined();
    expect(first.layout.boxes.app).toBeDefined();
  });

  it("LR lanes are rows, and a box no lane names still has a place", () => {
    const { scene, layout } = lay([
      "flowchart LR",
      "  a[A] --> b[B]",
      "  b --> loose[Loose]",
      '  %% lane one "One": a',
      '  %% lane two "Two": b',
    ]);
    expectPlaced(scene, layout);
    expect(layout.boxes.one.y + layout.boxes.one.h).toBeLessThanOrEqual(layout.boxes.two.y);
    expect(layout.boxes.a.x).toBeLessThan(layout.boxes.b.x);
    expect(layout.boxes.loose).toBeDefined();
  });

  it("no box in a lane overlaps the lane title's rectangle, in every direction", () => {
    for (const direction of ["TD", "LR", "BT", "RL"] as const) {
      const lines = LANES.map((line) =>
        line
          .replace("flowchart TD", `flowchart ${direction}`)
          .replace('%% lane user "Person"', '%% lane user "Person signing up"'),
      );
      const { scene, layout } = lay(lines);
      expectPlaced(scene, layout);
      for (const lane of ["user", "app", "email"]) {
        const f = layout.boxes[lane];
        // The canvas draws the title at the top left of the frame, in a band 22px high.
        const title = { x: f.x, y: f.y, w: f.w, h: 22 };
        for (const box of scene.boxes) {
          if (box.parent !== lane) continue;
          const b = layout.boxes[box.id];
          const overlaps =
            b.x < title.x + title.w && title.x < b.x + b.w && b.y < title.y + title.h && title.y < b.y + b.h;
          expect(overlaps, `${direction}: ${box.id} clears the title of lane ${lane}`).toBe(false);
        }
      }
    }
  });

  it("lanes start at the margin in RL and BT, and a box no lane names keeps its rank's column", () => {
    for (const direction of ["TD", "LR", "BT", "RL"] as const) {
      const { scene, layout } = lay([
        `flowchart ${direction}`,
        "  start[Start] --> a[A]",
        "  start --> loose[Loose]",
        '  %% lane one "One": a',
      ]);
      expectPlaced(scene, layout);
      const f = layout.boxes.one;
      expect(f.x, `${direction}: lane frame at the left margin`).toBeGreaterThanOrEqual(24);
      expect(f.y, `${direction}: lane frame at the top margin`).toBeGreaterThanOrEqual(24);
      // a and loose share a rank and a width, so they sit at the same place along the flow.
      if (direction === "TD" || direction === "BT") {
        expect(layout.boxes.a.y, `${direction}: a and loose align`).toBe(layout.boxes.loose.y);
      } else {
        expect(layout.boxes.a.x, `${direction}: a and loose align`).toBe(layout.boxes.loose.x);
      }
    }
  });

  /** 6 lanes of 10 steps, 80 connections spread over all of them. */
  function laneDiagram(direction: string): string[] {
    const lines = [`flowchart ${direction}`];
    for (let n = 0; n < 60; n++) lines.push(`  n${n}[Step ${n}]`);
    for (let e = 0; e < 80; e++) lines.push(`  n${(e * 7) % 60} --> n${(e * 13 + 5) % 60}`);
    for (let l = 0; l < 6; l++) {
      const members = Array.from({ length: 10 }, (_, s) => `n${l * 10 + s}`).join(", ");
      lines.push(`  %% lane role${l} "Role ${l}": ${members}`);
    }
    return lines;
  }

  it("60 steps and 80 connections in six lanes keep GRPH-3244's rules and small gaps, in every direction", () => {
    for (const direction of ["TD", "LR", "BT", "RL"] as const) {
      const { scene, layout } = lay(laneDiagram(direction));
      expectPlaced(scene, layout);
      const drawn = layout.connections.filter((edge) => edge.from !== edge.to);
      const paths = drawn.map((edge) => pointsFromPath(edge.d));
      const crosses: string[] = [];
      const entersOwn: string[] = [];
      const around = (outer: CanvasLayout["boxes"][string], inner: CanvasLayout["boxes"][string]) =>
        inner.x >= outer.x && inner.y >= outer.y && inner.x + inner.w <= outer.x + outer.w && inner.y + inner.h <= outer.y + outer.h;
      drawn.forEach((edge, i) => {
        const own = boxesOfConnection(layout.boxes, edge.from, edge.to);
        for (const box of Object.values(layout.boxes)) {
          // A lane is a band: a line between two others runs across it, but not over its title.
          const band = box.id.startsWith("role");
          const hit = band ? { ...box, w: Math.min(box.w, "Role 0".length * 6.5 + 20), h: 22 } : box;
          if (!own.has(box.id) && lineCrossesBox(paths[i], hit)) crosses.push(`${edge.from}->${edge.to} x ${box.id}`);
        }
        const from = layout.boxes[edge.from];
        const to = layout.boxes[edge.to];
        if (!around(from, to) && lineEntersBox(paths[i], from)) entersOwn.push(`${edge.from}->${edge.to} in ${edge.from}`);
        if (!around(to, from) && lineEntersBox(paths[i], to)) entersOwn.push(`${edge.from}->${edge.to} in ${edge.to}`);
      });
      expect(crosses, `${direction}: no line through a box`).toEqual([]);
      expect(entersOwn, `${direction}: no line through its own box`).toEqual([]);
      expect(anySharedTrack(paths), `${direction}: no shared track`).toBe(false);
      expect(anySharedTrack(paths, TRACK / 2 - 0.01), `${direction}: no two lines on one track`).toBe(false);
      // Each gap is sized by the lines that turn in it. A lane-changing line turns in at
      // most two gaps, one track each, so the whole gap space grows with the lines — not
      // with every gap times every lane-changing line, which pushed the lanes apart.
      const horizontal = direction === "LR" || direction === "RL";
      const frames = Object.values(layout.boxes)
        .filter((box) => box.id.startsWith("role"))
        .sort((a, b) => (horizontal ? a.y - b.y : a.x - b.x));
      const gapSpace = frames
        .slice(1)
        .reduce((sum, f, i) => sum + (horizontal ? f.y - (frames[i].y + frames[i].h) : f.x - (frames[i].x + frames[i].w)), 0);
      expect(gapSpace, `${direction}: lane gaps stay small`).toBeLessThanOrEqual(5 * 56 + 2 * 80 * TRACK);
    }
  });

  it("a gap grows with the lines that turn in it, not with every lane-changing line", () => {
    for (const direction of ["TD", "LR", "BT", "RL"] as const) {
      const lines = [`flowchart ${direction}`];
      // Twelve lines cross from lane A to lane B; none touch lane C.
      for (let i = 0; i < 12; i++) lines.push(`  a${i}[A${i}] --> b${i}[B${i}]`);
      lines.push("  c0[C0]", "  c1[C1]");
      lines.push('  %% lane ra "A": ' + Array.from({ length: 12 }, (_, i) => `a${i}`).join(", "));
      lines.push('  %% lane rb "B": ' + Array.from({ length: 12 }, (_, i) => `b${i}`).join(", "));
      lines.push('  %% lane rc "C": c0, c1');
      const { layout } = lay(lines);
      const horizontal = direction === "LR" || direction === "RL";
      const frames = ["ra", "rb", "rc"].map((id) => layout.boxes[id]).sort((a, b) => (horizontal ? a.y - b.y : a.x - b.x));
      const gap = (i: number) =>
        horizontal ? frames[i + 1].y - (frames[i].y + frames[i].h) : frames[i + 1].x - (frames[i].x + frames[i].w);
      const base = horizontal ? 36 : 56;
      // The A–B gap holds the twelve turning lines; the B–C gap, which none use, stays base.
      expect(gap(0), `${direction}: A–B gap sized by its twelve lines`).toBe(base + 12 * TRACK);
      expect(gap(1), `${direction}: B–C gap untouched by the A–B lines`).toBe(base);
    }
  });
});

describe("GRPH-3304 connection labels stay readable", () => {
  // The first diagram of DOC-647c7c2dfe ("How the two apps fit together"), verbatim:
  // 9 boxes, 3 groups, 12 connections, 7 labels. Lines ran through 5 of the labels.
  const REPORTED = [
    "flowchart LR",
    "  %% type: architecture",
    '  %% flow "An hourly check"',
    "  %%   1. checker > run: Asks for the live spec's expectations",
    "  %%   2. run > specs: Reads the live version only",
    "  %%   3. checker > product: Reads the facts, changes nothing",
    "  %%   4. checker > run: Posts what it found",
    '  %% flow "A difference that needs code"',
    "  %%   1. run > line: A person releases one fix",
    "  %%   2. build > line: Agents pick up the fix, build it and review it",
    "  %%   3. build > product: A release is installed",
    "  %%   4. checker > product: The next check sees it is fixed",
    '  %% flow "The spec was wrong"',
    "  %%   1. run > specs: A person accepts a corrected version",
    "  subgraph server [One Graphban server]",
    "    build[Build]",
    "    run[Run]",
    "    subgraph shared [Shared by both]",
    "      specs[(Specs)]",
    "      line[Maintenance line]",
    "      rules[Rules]",
    "      stack[Stack map]",
    "      audit[People and history]",
    "    end",
    "  end",
    "  subgraph site [Where the product runs]",
    "    checker[Run checker]",
    "    product[Live product]",
    "  end",
    "  build -->|writes and locks| specs",
    "  build -->|takes fixes from| line",
    "  build --> rules",
    "  build --> audit",
    "  run -->|reads the live version| specs",
    "  run -->|adds released fixes| line",
    "  run --> rules",
    "  run --> stack",
    "  run --> audit",
    "  checker -->|expectations and results| run",
    "  checker -->|reads only| product",
    "  build -->|release| product",
  ];

  /** Every label carries a background that covers its text, and no two backgrounds overlap. */
  function expectReadable(layout: CanvasLayout): void {
    const labeled = layout.connections.filter((edge) => edge.label);
    expect(labeled.length, "the diagram has labels to check").toBeGreaterThan(0);
    for (const edge of labeled) {
      expect(edge.labelW, `${edge.label}: background as wide as the text`).toBeGreaterThanOrEqual(
        labelTextWidth(edge.label),
      );
      expect(edge.labelH, `${edge.label}: background has height`).toBe(LABEL_H);
      const rect = labelRect(edge, edge.labelW);
      expect(rect.x).toBeLessThan(edge.labelX);
      expect(rect.x + rect.w).toBeGreaterThan(edge.labelX);
      expect(rect.y).toBeLessThan(edge.labelY);
      expect(rect.y + rect.h).toBeGreaterThan(edge.labelY);
    }
    const rects = labeled.map((edge) => labelRect(edge, edge.labelW));
    for (let i = 0; i < rects.length; i++) {
      for (let j = i + 1; j < rects.length; j++) {
        const a = rects[i];
        const b = rects[j];
        const apart = a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y;
        expect(apart, `"${labeled[i].label}" and "${labeled[j].label}" do not overlap`).toBe(true);
      }
    }
  }

  /** The rules the router already kept: no line through a foreign box, no shared track. */
  function expectRoutesHold(layout: CanvasLayout): void {
    const paths = layout.connections.map((edge) => pointsFromPath(edge.d));
    layout.connections.forEach((edge, i) => {
      const own = boxesOfConnection(layout.boxes, edge.from, edge.to);
      for (const box of Object.values(layout.boxes)) {
        if (own.has(box.id)) continue;
        expect(lineCrossesBox(paths[i], box), `${edge.from}->${edge.to} clears ${box.id}`).toBe(false);
      }
    });
    expect(anySharedTrack(paths), "no two lines share a track").toBe(false);
  }

  it("the reported diagram: every label has a background, none overlap, none runs up against a box", () => {
    const { scene, layout } = lay(REPORTED);
    expectPlaced(scene, layout);
    expect(layout.connections).toHaveLength(12);
    expect(layout.connections.filter((edge) => edge.label)).toHaveLength(7);
    expectReadable(layout);
    expectRoutesHold(layout);
    // A label that runs up against a box is covered by the box's fill: keep it clear
    // of every box that is not an open frame around other boxes.
    const all = Object.values(layout.boxes);
    const leaves = all.filter((box) => !all.some((other) => other.id !== box.id &&
      other.x >= box.x && other.y >= box.y &&
      other.x + other.w <= box.x + box.w && other.y + other.h <= box.y + box.h));
    for (const edge of layout.connections.filter((e) => e.label)) {
      const rect = labelRect(edge, edge.labelW);
      for (const box of leaves) {
        const overlaps =
          rect.x < box.x + box.w && box.x < rect.x + rect.w &&
          rect.y < box.y + box.h && box.y < rect.y + rect.h;
        expect(overlaps, `"${edge.label}" clears box ${box.id}`).toBe(false);
      }
    }
    expect(lay(REPORTED).layout, "the same text gives the same positions").toEqual(layout);
  });

  it("the generated diagram of 150 boxes and 300 labeled connections keeps every label readable", () => {
    const diagram = readCanvasDiagram(generated("LR", 10, 300, true))!;
    expect(Object.keys(diagram.boxes)).toHaveLength(150);
    expect(diagram.connections).toHaveLength(300);
    const scene = visibleScene(diagram, new Set());
    const layout = layoutScene(diagram, scene);
    expect(layout.connections).toHaveLength(300);
    expectReadable(layout);
    expectRoutesHold(layout);
    const again = layoutScene(diagram, visibleScene(diagram, new Set()));
    expect(again, "the same text gives the same positions").toEqual(layout);
  });
});

describe("GRPH-3364 labels stay off other lines, and lanes are crossed, not gone around", () => {
  // Three flowcharts from real specs, without their flows: the drawing is the same.
  const TASK = [
    "flowchart TB",
    `    ASK["Agent asks for this task"]`,
    `    B{"Blocked, or has a blocker?"}`,
    `    K{"A question for a person, or built elsewhere?"}`,
    `    L{"Held by a live claim?"}`,
    `    O{"Lease run out?"}`,
    `    ST{"Backlog or Next?"}`,
    `    M{"Maintenance task with acceptance and files listed?"}`,
    `    P{"Held for the builder it was bounced to?"}`,
    `    SE{"Within this agent's seat and tier?"}`,
    `    YES["Claimed: In progress"]`,
    `    NO["Not offered"]`,
    `    REF["Refused, with the reason"]`,
    "    ASK --> B",
    "    B -->|yes| NO",
    "    B -->|no| K",
    "    K -->|yes| NO",
    "    K -->|no| L",
    "    L -->|yes| NO",
    "    L -->|no| O",
    "    O -->|yes, someone left it| P",
    "    O -->|never claimed| ST",
    "    ST -->|no| NO",
    "    ST -->|yes| M",
    "    M -->|details missing| NO",
    "    M -->|ready, or not maintenance| P",
    "    P -->|yes| NO",
    "    P -->|no| SE",
    "    SE -->|yes| YES",
    "    SE -->|no| REF",
  ];
  const FIRST_DAY = [
    "flowchart LR",
    `  which{"Which agent?"}`,
    `  tools["Install the gban tools"]`,
    `  pair["Terminal shows a code"]`,
    `  approve["Type the code in step 3"]`,
    `  setup["gban setup or gban adopt"]`,
    `  report["Computer reports itself healthy"]`,
    `  key["Create a key in step 3"]`,
    `  paste["Paste the command or settings"]`,
    `  restart["Restart the agent"]`,
    `  call["Agent makes its first call"]`,
    `  ticked["Step 3 ticked"]`,
    "  which -->|Claude Code, Grok| tools",
    "  tools --> pair",
    "  pair --> approve",
    "  approve --> setup",
    "  setup --> report",
    "  report --> ticked",
    "  which -->|any other| key",
    "  key --> paste",
    "  paste --> restart",
    "  restart --> call",
    "  call --> ticked",
    `  %% lane person "Person": which, approve, key, paste, restart`,
    `  %% lane terminal "Terminal": tools, pair, setup, report`,
    `  %% lane server "Graphban": ticked`,
    `  %% lane agent "Agent": call`,
  ];
  const SHIP = [
    "flowchart LR",
    `  opt["Turns on building by service"]`,
    `  start["Finds the approved PRD"]`,
    `  claim["Claims a task"]`,
    `  code["Builds and pushes"]`,
    `  pr["Opens a draft pull request"]`,
    `  ci{"CI green?"}`,
    `  review{"Is it right?"}`,
    `  may{"May the service merge?"}`,
    `  land["Merges"]`,
    `  hand["Merges on GitHub, records it"]`,
    `  done["On main"]`,
    "  opt --> start",
    "  start --> claim",
    "  claim --> code",
    "  code --> pr",
    "  pr --> ci",
    "  ci -->|no| claim",
    "  ci -->|yes| review",
    "  review -->|no, with a reason| claim",
    "  review -->|yes| may",
    "  may -->|yes| land",
    "  may -->|no| hand",
    "  land -->|conflict| claim",
    "  land --> done",
    "  hand --> done",
    `  %% lane person "Person": opt, hand`,
    `  %% lane service "Build service": start, pr, may, land, done`,
    `  %% lane builder "Building agent": claim, code`,
    `  %% lane checks "CI and reviewing agent": ci, review`,
  ];

  function expectLabelsOwnTheirPlace(layout: CanvasLayout): void {
    const paths = layout.connections.map((edge) => pointsFromPath(edge.d));
    const rects = layout.connections.map((edge) => (edge.label ? labelRect(edge, edge.labelW) : null));
    const faults: string[] = [];
    rects.forEach((rect, i) => {
      if (!rect) return;
      const name = `"${layout.connections[i].label}" ${layout.connections[i].from}->${layout.connections[i].to}`;
      layout.connections.forEach((other, j) => {
        if (i === j) return;
        const on = paths[j].slice(1).some((b, k) => {
          const a = paths[j][k];
          return (
            Math.max(a.x, b.x) > rect.x && Math.min(a.x, b.x) < rect.x + rect.w &&
            Math.max(a.y, b.y) > rect.y && Math.min(a.y, b.y) < rect.y + rect.h
          );
        });
        if (on) faults.push(`${name} is on the line ${other.from}->${other.to}`);
        const q = rects[j];
        if (j > i && q && rect.x < q.x + q.w && q.x < rect.x + rect.w && rect.y < q.y + q.h && q.y < rect.y + rect.h) {
          faults.push(`${name} is on the label of ${other.from}->${other.to}`);
        }
      });
    });
    expect(faults).toEqual([]);
  }

  function expectRules(layout: CanvasLayout, lanes: string[]): void {
    const paths = layout.connections.map((edge) => pointsFromPath(edge.d));
    layout.connections.forEach((edge, i) => {
      const own = boxesOfConnection(layout.boxes, edge.from, edge.to);
      for (const box of Object.values(layout.boxes)) {
        if (own.has(box.id) || lanes.includes(box.id)) continue;
        expect(lineCrossesBox(paths[i], box), `${edge.from}->${edge.to} clears ${box.id}`).toBe(false);
      }
    });
    expect(anySharedTrack(paths), "no two lines share a track").toBe(false);
  }

  it("the task diagram: no label is on another line or label", () => {
    const { scene, layout } = lay(TASK);
    expectPlaced(scene, layout);
    expect(layout.connections.filter((edge) => edge.to === "NO")).toHaveLength(6);
    expectLabelsOwnTheirPlace(layout);
    expectRules(layout, []);
  });

  it.each([
    { name: "first day", lines: FIRST_DAY, lanes: ["person", "terminal", "server", "agent"], forward: ["restart", "call"] },
    { name: "idea to shipped", lines: SHIP, lanes: ["person", "service", "builder", "checks"], forward: ["pr", "ci"] },
  ])("the $name lanes: forward lines stay inside the lanes and labels stay readable", ({ lines, lanes, forward }) => {
    const { scene, layout } = lay(lines);
    expectPlaced(scene, layout);
    const frames = lanes.map((id) => layout.boxes[id]);
    const left = Math.min(...frames.map((f) => f.x));
    const right = Math.max(...frames.map((f) => f.x + f.w));
    const top = Math.min(...frames.map((f) => f.y));
    const bottom = Math.max(...frames.map((f) => f.y + f.h));
    // These diagrams read left to right, so a later step is further right.
    const later = layout.connections.filter((edge) => layout.boxes[edge.to].x > layout.boxes[edge.from].x);
    expect(later.map((edge) => [edge.from, edge.to])).toContainEqual(forward);
    for (const edge of later) {
      for (const p of pointsFromPath(edge.d)) {
        const inside = p.x >= left && p.x <= right && p.y >= top && p.y <= bottom;
        expect(inside, `${edge.from}->${edge.to} stays in the lanes`).toBe(true);
      }
    }
    expectLabelsOwnTheirPlace(layout);
    expectRules(layout, lanes);
  });
});

describe("GRPH-3580 labels hide as little as they can, and stay on their line", () => {
  // The first diagrams of three real specs, without their flows: the drawing is the same.
  const GRAPHBAN_RUN = [
    "flowchart LR",
    "  subgraph server [One Graphban server]",
    "    build[Build]",
    "    run[Run]",
    "    subgraph shared [Shared by both]",
    "      specs[(Specs)]",
    "      line[Maintenance line]",
    "      rules[Rules]",
    "      stack[Stack map]",
    "      audit[People and history]",
    "    end",
    "  end",
    "  subgraph site [Where the product runs]",
    "    checker[Run checker]",
    "    product[Live product]",
    "  end",
    "  build -->|writes and locks| specs",
    "  build -->|takes fixes from| line",
    "  build --> rules",
    "  build --> audit",
    "  run -->|reads the live version| specs",
    "  run -->|adds released fixes| line",
    "  run --> rules",
    "  run --> stack",
    "  run --> audit",
    "  checker -->|expectations and results| run",
    "  checker -->|reads only| product",
    "  build -->|release| product",
  ];
  const AUTH = [
    "flowchart TB",
    "    subgraph Clients",
    "        WEB[\"Web app\"]",
    "        CLI[\"gban CLI\"]",
    "        AGENT[\"Agent or MCP client\"]",
    "    end",
    "    subgraph Boundary[\"API boundary\"]",
    "        AUTH[\"Auth routes\"]",
    "        KEYS[\"Key routes\"]",
    "        OAUTH[\"OAuth routes\"]",
    "        REST[\"Other REST routes\"]",
    "        MCP[\"MCP endpoint\"]",
    "        DEPS[\"Identity dependencies\"]",
    "    end",
    "    subgraph Core",
    "        JWT[\"JWT\"]",
    "        SESS[\"Sessions\"]",
    "        APIKEY[\"API-key verification\"]",
    "        AUTHZ[\"Authorization\"]",
    "        SIGNIN[\"MCP sign-in\"]",
    "    end",
    "    DB[(\"Database\")]",
    "    WEB -->|sign in, refresh, sign out| AUTH",
    "    WEB -->|access token| REST",
    "    CLI -->|sign in, refresh, sign out| AUTH",
    "    CLI -->|mint, adopt, renew| KEYS",
    "    AGENT -->|register, approve, get tokens| OAUTH",
    "    AGENT -->|API key or sign-in token| MCP",
    "    AUTH --> DEPS",
    "    KEYS --> DEPS",
    "    OAUTH --> DEPS",
    "    REST --> DEPS",
    "    MCP --> DEPS",
    "    AUTH -->|mint and decode| JWT",
    "    AUTH -->|start, refresh, revoke| SESS",
    "    KEYS -->|mint, adopt, renew, revoke| APIKEY",
    "    KEYS -->|project access| AUTHZ",
    "    REST -->|project access| AUTHZ",
    "    MCP -->|key reach and limits| AUTHZ",
    "    OAUTH --> SIGNIN",
    "    DEPS -->|decode| JWT",
    "    DEPS -->|verify| APIKEY",
    "    DEPS -->|resolve sign-in token| SIGNIN",
    "    DEPS -->|user and session row| DB",
    "    SIGNIN -->|person-owned key| APIKEY",
    "    APIKEY -->|is the owning session live| SESS",
    "    SESS -->|revoke the keys it owns| APIKEY",
    "    SESS --> DB",
    "    APIKEY --> DB",
    "    AUTHZ --> DB",
    "    SIGNIN --> DB",
  ];
  const IDEA = [
    "flowchart LR",
    "  subgraph ask[\"Someone asks\"]",
    "    form[\"Feedback form\"]",
    "    triage[\"Triage\"]",
    "  end",
    "  subgraph decide[\"Agree what to build\"]",
    "    prd[\"PRD draft\"]",
    "    grill[\"Grill\"]",
    "    approved[\"Approved PRD\"]",
    "  end",
    "  subgraph build[\"Build it\"]",
    "    tasks[\"Tasks\"]",
    "    drain[\"Agents build and review\"]",
    "    merged[\"Merged to main\"]",
    "  end",
    "  subgraph release[\"Put it on a server\"]",
    "    beta[\"Beta release\"]",
    "    stable[\"Stable release\"]",
    "    server[\"Installed\"]",
    "  end",
    "  form --> triage",
    "  triage --> tasks",
    "  triage -.->|no button| prd",
    "  prd --> grill",
    "  grill --> approved",
    "  approved --> tasks",
    "  tasks --> drain",
    "  drain --> merged",
    "  merged --> beta",
    "  beta --> stable",
    "  beta -->|Beta boxes| server",
    "  stable --> server",
  ];

  type Rect = { x: number; y: number; w: number; h: number };
  const over = (a: Rect, b: Rect) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;

  /** What each label's background hides, and how far the label stands from its own line. */
  function faultsOf(scene: VisibleScene, layout: CanvasLayout): string[] {
    const paths = layout.connections.map((edge) => pointsFromPath(edge.d));
    const open = scene.boxes.filter((box) => box.kind === "group" && !box.closed);
    const faults: string[] = [];
    layout.connections.forEach((edge, i) => {
      if (!edge.label) return;
      const rect = labelRect(edge, edge.labelW);
      const say = (what: string) => faults.push(`"${edge.label}" ${edge.from}->${edge.to} ${what}`);
      const stretch = (a: { x: number; y: number }, b: { x: number; y: number }) => {
        const w = Math.min(rect.x + rect.w, Math.max(a.x, b.x)) - Math.max(rect.x, Math.min(a.x, b.x));
        const h = Math.min(rect.y + rect.h, Math.max(a.y, b.y)) - Math.max(rect.y, Math.min(a.y, b.y));
        return w < 0 || h < 0 ? 0 : w + h;
      };
      paths.forEach((points, j) => {
        const name = `${layout.connections[j].from}->${layout.connections[j].to}`;
        points.slice(1).forEach((b, k) => {
          // Straight across a background is its height. Anything longer runs along it.
          if (j !== i && stretch(points[k], b) > LABEL_H + 0.01) say(`lies along ${name}`);
        });
        for (const p of points.slice(1, -1)) if (over(rect, { ...p, w: 0.01, h: 0.01 })) say(`hides a bend of ${name}`);
        const tip = points[points.length - 1];
        if (over(rect, { x: tip.x - 5, y: tip.y - 5, w: 10, h: 10 })) say(`hides the arrowhead of ${name}`);
      });
      for (const group of open) {
        const f = layout.boxes[group.id];
        if (over(rect, { x: f.x + 10, y: f.y + 4, w: group.label.length * 5.5, h: 13 })) say(`hides the title of ${group.id}`);
        const corners = [
          { x: f.x, y: f.y }, { x: f.x + f.w, y: f.y }, { x: f.x + f.w, y: f.y + f.h }, { x: f.x, y: f.y + f.h },
        ];
        corners.forEach((a, k) => {
          if (stretch(a, corners[(k + 1) % 4]) > LABEL_H + 0.01) say(`lies along the border of ${group.id}`);
        });
      }
      const gap = Math.min(...paths[i].slice(1).map((b, k) => {
        const a = paths[i][k];
        const dx = Math.max(Math.min(a.x, b.x) - rect.x - rect.w, rect.x - Math.max(a.x, b.x), 0);
        const dy = Math.max(Math.min(a.y, b.y) - rect.y - rect.h, rect.y - Math.max(a.y, b.y), 0);
        return Math.hypot(dx, dy);
      }));
      if (gap > 8) say(`stands ${Math.round(gap)} away from its line`);
    });
    return faults;
  }

  it.each([
    { name: "graphban-run", lines: GRAPHBAN_RUN, labels: 7 },
    { name: "auth", lines: AUTH, labels: 19 },
    { name: "idea to shipped", lines: IDEA, labels: 2 },
  ])("the $name diagram", ({ lines, labels }) => {
    const { scene, layout } = lay(lines);
    expectPlaced(scene, layout);
    expect(layout.connections.filter((edge) => edge.label)).toHaveLength(labels);
    expect(faultsOf(scene, layout)).toEqual([]);
  });
});

describe("GRPH-3580 label width", () => {
  it("is wider for wide letters than narrow ones and tracks the text, not a flat width", () => {
    expect(labelTextWidth("WWW")).toBeGreaterThan(labelTextWidth("ill") * 2);
// What Chromium draws at 10px in IBM Plex Sans; label-width.play.ts checks the rest there.
    expect(labelTextWidth("sign in, refresh, sign out")).toBeCloseTo(106.5, 0);
    // A character the table does not know still gets a background that covers it.
    expect(labelTextWidth("漢字")).toBe(20);
  });
});
