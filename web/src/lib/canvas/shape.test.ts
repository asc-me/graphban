import { describe, expect, it } from "vitest";

import { readCanvasDiagram, type CanvasShape } from "@/lib/canvas/read";
import { meetEdge, outlineOf, pathMeetingShapes } from "@/lib/canvas/shape";
import { pointsFromPath, type LaidBox, type Point } from "@/lib/canvas/route";

const BOX: LaidBox = { id: "b", x: 20, y: 10, w: 148, h: 48 };

function ports(box: LaidBox): { side: string; p: Point }[] {
  const { x, y, w, h } = box;
  const out: { side: string; p: Point }[] = [];
  for (const at of [h / 2, 8, h - 8, h / 3]) {
    out.push({ side: "left", p: { x, y: y + at } });
    out.push({ side: "right", p: { x: x + w, y: y + at } });
  }
  for (const at of [w / 2, 8, w - 8, w / 3]) {
    out.push({ side: "top", p: { x: x + at, y } });
    out.push({ side: "bottom", p: { x: x + at, y: y + h } });
  }
  return out;
}

function distToSegment(p: Point, a: Point, b: Point): number {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const len2 = dx * dx + dy * dy;
  const t = len2 === 0 ? 0 : Math.max(0, Math.min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / len2));
  return Math.hypot(p.x - (a.x + t * dx), p.y - (a.y + t * dy));
}

function onPolygon(points: string, p: Point): boolean {
  const pts = points.split(" ").map((pair) => {
    const [x, y] = pair.split(",").map(Number);
    return { x, y };
  });
  return pts.some((a, i) => distToSegment(p, a, pts[(i + 1) % pts.length]) < 1e-6);
}

/** True when p sits on the outline the shape draws inside the box, checked geometrically. */
function onOutline(shape: CanvasShape, box: LaidBox, p: Point): boolean {
  const { x, y, w, h } = box;
  const cx = x + w / 2;
  const cy = y + h / 2;
  const near = (a: number, b: number) => Math.abs(a - b) < 1e-6;
  if (shape === "diamond") return near(Math.abs(p.x - cx) / (w / 2) + Math.abs(p.y - cy) / (h / 2), 1);
  if (shape === "circle") return near(((p.x - cx) / (w / 2)) ** 2 + ((p.y - cy) / (h / 2)) ** 2, 1);
  if (shape === "hexagon" || shape === "flag") {
    const outline = outlineOf(shape, box);
    return outline.tag === "polygon" && onPolygon(outline.points, p);
  }
  if (shape === "stadium" || shape === "rounded") {
    const r = shape === "stadium" ? Math.min(h / 2, w / 2) : Math.min(16, h / 2, w / 2);
    if (p.x >= x + r && p.x <= x + w - r) return near(p.y, y) || near(p.y, y + h);
    if (p.y >= y + r && p.y <= y + h - r) return near(p.x, x) || near(p.x, x + w);
    const xc = p.x < cx ? x + r : x + w - r;
    const yc = p.y < cy ? y + r : y + h - r;
    return near(Math.hypot(p.x - xc, p.y - yc), r);
  }
  if (shape === "cylinder") {
    const e = Math.min(10, h / 4);
    if (p.y >= y + e && p.y <= y + h - e) return near(p.x, x) || near(p.x, x + w);
    const yc = p.y < cy ? y + e : y + h - e;
    return near(((p.x - cx) / (w / 2)) ** 2 + ((p.y - yc) / e) ** 2, 1);
  }
  return near(p.x, x) || near(p.x, x + w) || near(p.y, y) || near(p.y, y + h);
}

describe("GRPH-3307 the reader keeps the shape", () => {
  it("every Mermaid shape survives parsing", () => {
    const diagram = readCanvasDiagram(
      [
        "flowchart LR",
        "  a[Step] --> b(Rounded) --> c([Start]) --> d[[Sub]] --> e[(DB)]",
        "  e --> f((Circle)) --> g{Decision} --> h{{Hex}} --> i>Flag]",
      ].join("\n"),
    )!;
    expect(Object.fromEntries(Object.values(diagram.boxes).map((box) => [box.id, box.shape]))).toEqual({
      a: "rectangle",
      b: "rounded",
      c: "stadium",
      d: "subroutine",
      e: "cylinder",
      f: "circle",
      g: "diamond",
      h: "hexagon",
      i: "flag",
    });
  });

  it("a bare mention takes no shape away, and a definition after one gives its shape", () => {
    const kept = readCanvasDiagram(["flowchart TD", "  q{Ask}", "  q --> a"].join("\n"))!;
    expect(kept.boxes.q).toMatchObject({ label: "Ask", shape: "diamond" });
    const late = readCanvasDiagram(["flowchart TD", "  q --> a", "  q{Ask}"].join("\n"))!;
    expect(late.boxes.q).toMatchObject({ label: "Ask", shape: "diamond" });
    const bare = readCanvasDiagram(["flowchart TD", "  q --> a"].join("\n"))!;
    expect(bare.boxes.q.shape).toBe("rectangle");
  });

  it("a definition whose label equals the id still keeps its shape after a bare mention", () => {
    const db = readCanvasDiagram("flowchart LR\na --> db\ndb[(db)]")!;
    expect(db.boxes.db).toMatchObject({ id: "db", label: "db", shape: "cylinder" });
    const q = readCanvasDiagram("flowchart LR\na --> q\nq{q}")!;
    expect(q.boxes.q).toMatchObject({ id: "q", label: "q", shape: "diamond" });
    const s = readCanvasDiagram("flowchart LR\na --> s\ns([s])")!;
    expect(s.boxes.s).toMatchObject({ id: "s", label: "s", shape: "stadium" });
    const keptDb = readCanvasDiagram("flowchart LR\ndb[(db)]\na --> db")!;
    expect(keptDb.boxes.db).toMatchObject({ id: "db", label: "db", shape: "cylinder" });
    const keptQ = readCanvasDiagram("flowchart LR\nq{q}\na --> q")!;
    expect(keptQ.boxes.q).toMatchObject({ id: "q", label: "q", shape: "diamond" });
    const keptS = readCanvasDiagram("flowchart LR\ns([s])\na --> s")!;
    expect(keptS.boxes.s).toMatchObject({ id: "s", label: "s", shape: "stadium" });
  });
});

describe("GRPH-3307 outlines", () => {
  it("a decision is a diamond on the midpoints of its box's sides", () => {
    const outline = outlineOf("diamond", BOX);
    expect(outline).toEqual({
      tag: "polygon",
      points: "94,10 168,34 94,58 20,34",
    });
  });

  it("a database is a path with a cap, a start or end a stadium, a step the plain rect", () => {
    const cylinder = outlineOf("cylinder", BOX);
    expect(cylinder.tag).toBe("path");
    expect(cylinder.tag === "path" && cylinder.d).toContain("A 74 10");
    const stadium = outlineOf("stadium", BOX);
    expect(stadium).toEqual({ tag: "rect", rx: 24 });
    expect(outlineOf("rectangle", BOX)).toEqual({ tag: "rect", rx: 6 });
    expect(outlineOf("subroutine", BOX)).toEqual({ tag: "rect", rx: 6, inset: 8 });
    expect(outlineOf("circle", BOX)).toEqual({ tag: "ellipse", cx: 94, cy: 34, rx: 74, ry: 24 });
  });
});

describe("GRPH-3307 lines meet the shape's edge", () => {
  const shapes = ["diamond", "cylinder", "stadium", "circle", "hexagon", "flag", "rounded"] as const;
  for (const shape of shapes) {
    it(`${shape}: every port moves onto the outline, along its own inward line`, () => {
      for (const { side, p } of ports(BOX)) {
        const met = meetEdge(shape, BOX, p);
        expect(onOutline(shape, BOX, met), `${shape} ${side} ${p.x},${p.y} -> ${met.x},${met.y}`).toBe(true);
        if (side === "left" || side === "right") {
          expect(met.y).toBe(p.y);
          expect(met.x).toBeGreaterThanOrEqual(BOX.x - 1e-6);
          expect(met.x).toBeLessThanOrEqual(BOX.x + BOX.w + 1e-6);
        } else {
          expect(met.x).toBe(p.x);
          expect(met.y).toBeGreaterThanOrEqual(BOX.y - 1e-6);
          expect(met.y).toBeLessThanOrEqual(BOX.y + BOX.h + 1e-6);
        }
      }
    });
  }

  it("a rectangle and a subroutine keep the port where the route put it", () => {
    for (const { p } of ports(BOX)) {
      expect(meetEdge("rectangle", BOX, p)).toEqual(p);
      expect(meetEdge("subroutine", BOX, p)).toEqual(p);
    }
  });

  it("an orthogonal path keeps its middle points and moves only its ends", () => {
    const from: LaidBox = { id: "q", x: 0, y: 0, w: 148, h: 48 };
    const to: LaidBox = { id: "p", x: 248, y: 0, w: 148, h: 48 };
    const d = pathMeetingShapes(
      "M 148 16 L 200 16 L 200 24 L 248 24",
      { shape: "diamond", box: from },
      { shape: "rectangle", box: to },
    );
    const pts = pointsFromPath(d);
    expect(pts).toHaveLength(4);
    // The diamond's edge at y=16: x = 74 + 74 * (1 - 8/24).
    expect(pts[0].x).toBeCloseTo(74 + 74 * (2 / 3), 1);
    expect(pts[0].y).toBe(16);
    expect(pts[1]).toEqual({ x: 200, y: 16 });
    expect(pts[2]).toEqual({ x: 200, y: 24 });
    expect(pts[3]).toEqual({ x: 248, y: 24 });
  });

  it("a self-loop stays a cubic with its control points, ends on the shape", () => {
    const box: LaidBox = { id: "q", x: 0, y: 0, w: 148, h: 48 };
    const d = pathMeetingShapes(
      "M 148 16 C 178 -2 178 50 148 32",
      { shape: "diamond", box },
      { shape: "diamond", box },
    );
    expect(d).toContain("C");
    const pts = pointsFromPath(d);
    expect(pts).toHaveLength(4);
    expect(pts[0].x).toBeCloseTo(74 + 74 * (2 / 3), 1);
    expect(pts[0].y).toBe(16);
    expect(pts[1]).toEqual({ x: 178, y: -2 });
    expect(pts[2]).toEqual({ x: 178, y: 50 });
    expect(pts[3].x).toBeCloseTo(74 + 74 * (2 / 3), 1);
    expect(pts[3].y).toBe(32);
  });

  it("two plain steps keep the routed path byte for byte", () => {
    const box: LaidBox = { id: "a", x: 0, y: 0, w: 148, h: 48 };
    const d = "M 148 24 L 248 24";
    expect(pathMeetingShapes(d, { shape: "rectangle", box }, { shape: "rectangle", box })).toBe(d);
    expect(pathMeetingShapes(d, null, null)).toBe(d);
  });
});
describe("GRPH-3363 connection labels", () => {
  it("a quoted connection label reads the same as an unquoted one", () => {
    const quoted = readCanvasDiagram('flowchart LR\n  a -->|"yes"| b\n')!;
    const plain = readCanvasDiagram("flowchart LR\n  a -->|yes| b\n")!;
    expect(quoted.connections[0].label).toBe("yes");
    expect(plain.connections[0].label).toBe("yes");
  });
});
