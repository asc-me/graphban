/** Orthogonal routes: a line never runs through a box it does not belong to, and never shares a track. */

export interface LaidBox {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface Point {
  x: number;
  y: number;
}

export interface Segment {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface RoutedLine {
  points: Point[];
  d: string;
  labelX: number;
  labelY: number;
  labelAnchor: "start" | "middle" | "end";
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

/** Distance between two tracks. */
export const TRACK = 8;
/**
 * Cost of laying a line on a track another line already uses. Removing this cost
 * lets two connections share a track, which a reader sees as a connection that
 * does not exist.
 */
export const SHARED_TRACK_COST = 800;
const EPS = 0.51;
const STUB = 10;
const PORT = 8;

function round(n: number): number {
  return Math.round(n * 100) / 100;
}

export function pathFromPoints(points: Point[]): string {
  if (points.length === 0) return "";
  const [first, ...rest] = points;
  return `M ${round(first.x)} ${round(first.y)}` + rest.map((p) => ` L ${round(p.x)} ${round(p.y)}`).join("");
}

export function pointsFromPath(d: string): Point[] {
  const nums = d.match(/-?[\d.]+/g)?.map(Number) ?? [];
  const points: Point[] = [];
  for (let i = 0; i + 1 < nums.length; i += 2) points.push({ x: nums[i], y: nums[i + 1] });
  return points;
}

export function segmentsOf(points: Point[]): Segment[] {
  const segs: Segment[] = [];
  for (let i = 0; i + 1 < points.length; i++) {
    const a = points[i];
    const b = points[i + 1];
    if (a.x === b.x && a.y === b.y) continue;
    segs.push({ x1: a.x, y1: a.y, x2: b.x, y2: b.y });
  }
  return segs;
}

function overlap(a1: number, a2: number, b1: number, b2: number): number {
  const left = Math.max(Math.min(a1, a2), Math.min(b1, b2));
  const right = Math.min(Math.max(a1, a2), Math.max(b1, b2));
  return Math.max(0, right - left);
}

/** Length two axis-aligned segments share on one track. A crossing at a point is 0. */
export function sharedTrackLength(a: Segment, b: Segment): number {
  const aH = Math.abs(a.y1 - a.y2) < EPS;
  const bH = Math.abs(b.y1 - b.y2) < EPS;
  const aV = Math.abs(a.x1 - a.x2) < EPS;
  const bV = Math.abs(b.x1 - b.x2) < EPS;
  if (aH && bH && Math.abs(a.y1 - b.y1) < EPS) return overlap(a.x1, a.x2, b.x1, b.x2);
  if (aV && bV && Math.abs(a.x1 - b.x1) < EPS) return overlap(a.y1, a.y2, b.y1, b.y2);
  return 0;
}

function segmentHitsBox(seg: Segment, box: LaidBox): boolean {
  const pad = 1;
  const left = box.x - pad;
  const right = box.x + box.w + pad;
  const top = box.y - pad;
  const bottom = box.y + box.h + pad;
  const horiz = Math.abs(seg.y1 - seg.y2) < EPS;
  if (horiz) {
    const y = seg.y1;
    if (y <= top || y >= bottom) return false;
    return overlap(seg.x1, seg.x2, left, right) > EPS;
  }
  const x = seg.x1;
  if (x <= left || x >= right) return false;
  return overlap(seg.y1, seg.y2, top, bottom) > EPS;
}

export function lineCrossesBox(points: Point[], box: LaidBox): boolean {
  return segmentsOf(points).some((seg) => segmentHitsBox(seg, box));
}

function contains(outer: LaidBox, inner: LaidBox): boolean {
  return (
    inner.x >= outer.x - EPS &&
    inner.y >= outer.y - EPS &&
    inner.x + inner.w <= outer.x + outer.w + EPS &&
    inner.y + inner.h <= outer.y + outer.h + EPS
  );
}

/** Boxes a connection may touch: its ends, and a group frame that holds an end. */
export function boxesOfConnection(
  boxes: Record<string, LaidBox>,
  from: string,
  to: string,
): Set<string> {
  const own = new Set<string>([from, to]);
  const a = boxes[from];
  const b = boxes[to];
  if (!a || !b) return own;
  for (const box of Object.values(boxes)) {
    if (box.id === from || box.id === to) continue;
    if ((a && contains(box, a)) || (b && contains(box, b))) own.add(box.id);
  }
  return own;
}

function obstaclesOf(boxes: Record<string, LaidBox>, from: string, to: string): LaidBox[] {
  const own = boxesOfConnection(boxes, from, to);
  return Object.values(boxes).filter((box) => !own.has(box.id));
}

function hitsAny(points: Point[], obstacles: LaidBox[]): boolean {
  return obstacles.some((box) => lineCrossesBox(points, box));
}

interface TrackIndex {
  horiz: Map<number, Segment[]>;
  vert: Map<number, Segment[]>;
  all: Segment[];
}

function trackKey(n: number): number {
  return Math.round(n * 2) / 2;
}

function addUsed(index: TrackIndex, points: Point[]): void {
  for (const seg of segmentsOf(points)) {
    index.all.push(seg);
    if (Math.abs(seg.y1 - seg.y2) < EPS) {
      const key = trackKey(seg.y1);
      const list = index.horiz.get(key) ?? [];
      list.push(seg);
      index.horiz.set(key, list);
    } else {
      const key = trackKey(seg.x1);
      const list = index.vert.get(key) ?? [];
      list.push(seg);
      index.vert.set(key, list);
    }
  }
}

function sharedWith(points: Point[], used: TrackIndex): number {
  let total = 0;
  for (const seg of segmentsOf(points)) {
    const bucket =
      Math.abs(seg.y1 - seg.y2) < EPS
        ? used.horiz.get(trackKey(seg.y1)) ?? []
        : used.vert.get(trackKey(seg.x1)) ?? [];
    for (const other of bucket) total += sharedTrackLength(seg, other);
  }
  return total;
}

function simplify(points: Point[]): Point[] {
  const out: Point[] = [];
  for (const point of points) {
    const last = out[out.length - 1];
    if (last && last.x === point.x && last.y === point.y) continue;
    if (out.length >= 2) {
      const a = out[out.length - 2];
      const b = out[out.length - 1];
      const colinear = (a.x === b.x && b.x === point.x) || (a.y === b.y && b.y === point.y);
      if (colinear) {
        out[out.length - 1] = point;
        continue;
      }
    }
    out.push(point);
  }
  return out;
}

type Side = "left" | "right" | "top" | "bottom";

function facesFor(s: LaidBox, t: LaidBox): { sSide: Side; tSide: Side } {
  if (t.x >= s.x + s.w) return { sSide: "right", tSide: "left" };
  if (s.x >= t.x + t.w) return { sSide: "left", tSide: "right" };
  if (t.y >= s.y + s.h) return { sSide: "bottom", tSide: "top" };
  if (s.y >= t.y + t.h) return { sSide: "top", tSide: "bottom" };
  const dx = t.x + t.w / 2 - (s.x + s.w / 2);
  const dy = t.y + t.h / 2 - (s.y + s.h / 2);
  if (Math.abs(dx) >= Math.abs(dy)) {
    return { sSide: dx >= 0 ? "right" : "left", tSide: dx >= 0 ? "left" : "right" };
  }
  return { sSide: dy >= 0 ? "bottom" : "top", tSide: dy >= 0 ? "top" : "bottom" };
}

function portAt(box: LaidBox, side: Side, slot: number, slots: number): Point {
  const span = side === "left" || side === "right" ? box.h : box.w;
  const along =
    SHARED_TRACK_COST <= 0 || slots <= 1
      ? span / 2
      : Math.max(PORT, Math.min(span - PORT, ((slot + 1) * span) / (slots + 1)));
  if (side === "left") return { x: box.x, y: box.y + along };
  if (side === "right") return { x: box.x + box.w, y: box.y + along };
  if (side === "top") return { x: box.x + along, y: box.y };
  return { x: box.x + along, y: box.y + box.h };
}

function outward(side: Side, p: Point, dist: number): Point {
  if (side === "left") return { x: p.x - dist, y: p.y };
  if (side === "right") return { x: p.x + dist, y: p.y };
  if (side === "top") return { x: p.x, y: p.y - dist };
  return { x: p.x, y: p.y + dist };
}

function extent(boxes: Record<string, LaidBox>): { minX: number; minY: number; maxX: number; maxY: number } {
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const box of Object.values(boxes)) {
    minX = Math.min(minX, box.x);
    minY = Math.min(minY, box.y);
    maxX = Math.max(maxX, box.x + box.w);
    maxY = Math.max(maxY, box.y + box.h);
  }
  if (!Number.isFinite(minX)) return { minX: 0, minY: 0, maxX: 0, maxY: 0 };
  return { minX, minY, maxX, maxY };
}

function interiorHit(seg: Segment, box: LaidBox): boolean {
  const shrunk: LaidBox = { ...box, x: box.x + 1, y: box.y + 1, w: box.w - 2, h: box.h - 2 };
  if (shrunk.w <= 0 || shrunk.h <= 0) return false;
  return segmentHitsBox(seg, shrunk);
}

function runsThroughOwnBox(points: Point[], from: LaidBox, to: LaidBox): boolean {
  const segs = segmentsOf(points);
  return segs.some((seg, i) => {
    if (interiorHit(seg, from) && i !== 0) return true;
    if (interiorHit(seg, to) && i !== segs.length - 1) return true;
    return false;
  });
}

/** The stretch of a line its label is drawn on: the longest one. */
function labelSegment(points: Point[]): Segment | undefined {
  let best: Segment | undefined;
  let bestLen = -1;
  for (const seg of segmentsOf(points)) {
    const len = Math.hypot(seg.x2 - seg.x1, seg.y2 - seg.y1);
    if (len > bestLen) {
      best = seg;
      bestLen = len;
    }
  }
  return best;
}

function isSteep(seg: Segment): boolean {
  return Math.abs(seg.y2 - seg.y1) > Math.abs(seg.x2 - seg.x1);
}

function labelOn(points: Point[]): { labelX: number; labelY: number; labelAnchor: "start" | "middle" | "end" } {
  const best = labelSegment(points);
  if (!best) {
    const p = points[0] ?? { x: 0, y: 0 };
    return { labelX: p.x, labelY: p.y, labelAnchor: "middle" };
  }
  const px = (best.x1 + best.x2) / 2;
  const py = (best.y1 + best.y2) / 2;
  if (!isSteep(best)) return { labelX: px, labelY: py - 6, labelAnchor: "middle" };
  return { labelX: px + 6, labelY: py + 3, labelAnchor: "start" };
}

/**
 * Connections between the same two boxes run side by side. Beside a steep line a
 * label would lie over the neighboring line, so each label sits on the outer side
 * of its own track: left of the leftmost line, right of the rightmost. Labels that
 * share a side sit at different heights, so they do not run into each other.
 */
function placeParallelLabels(
  connections: { from: string; to: string }[],
  routes: (RoutedLine | null)[],
): void {
  const pairs = new Map<string, { route: RoutedLine; seg: Segment; index: number }[]>();
  connections.forEach((edge, index) => {
    const route = routes[index];
    if (!route || edge.from === edge.to) return;
    const seg = labelSegment(route.points);
    if (!seg || !isSteep(seg)) return;
    const key = edge.from < edge.to ? `${edge.from}\0${edge.to}` : `${edge.to}\0${edge.from}`;
    const list = pairs.get(key) ?? [];
    list.push({ route, seg, index });
    pairs.set(key, list);
  });
  for (const lines of pairs.values()) {
    if (lines.length < 2) continue;
    lines.sort((p, q) => p.seg.x1 - q.seg.x1 || p.index - q.index);
    // The outer lines take the outer sides. A line between two others takes the side
    // with more room before the next line.
    const onLeft = (rank: number): boolean => {
      if (rank === 0) return true;
      if (rank === lines.length - 1) return false;
      const x = lines[rank].seg.x1;
      return x - lines[rank - 1].seg.x1 > lines[rank + 1].seg.x1 - x;
    };
    const sides = [lines.filter((_, rank) => onLeft(rank)), lines.filter((_, rank) => !onLeft(rank))];
    sides.forEach((side, sideIndex) => {
      const left = sideIndex === 0;
      side.forEach(({ route, seg }, k) => {
        const top = Math.min(seg.y1, seg.y2);
        const bottom = Math.max(seg.y1, seg.y2);
        route.labelAnchor = left ? "end" : "start";
        route.labelX = seg.x1 + (left ? -6 : 6);
        route.labelY = top + ((bottom - top) * (k + 1)) / (side.length + 1) + 3;
      });
    });
  }
}

export function routeLoop(box: LaidBox, index: number): RoutedLine {
  const lane = SHARED_TRACK_COST > 0 ? index : 0;
  const x = box.x + box.w;
  const y = box.y + box.h / 2 + lane * TRACK;
  const loop = 30 + lane * 6;
  return {
    points: [
      { x, y: y - 8 },
      { x: x + loop, y: y - 26 },
      { x: x + loop, y: y + 26 },
      { x, y: y + 8 },
    ],
    d: `M ${round(x)} ${round(y - 8)} C ${round(x + loop)} ${round(y - 26)} ${round(x + loop)} ${round(y + 26)} ${round(x)} ${round(y + 8)}`,
    labelX: x + loop,
    labelY: y - 24,
    labelAnchor: "middle",
    x1: x,
    y1: y - 8,
    x2: x,
    y2: y + 8,
  };
}

function finish(points: Point[]): RoutedLine {
  const ends = points[0];
  const last = points[points.length - 1];
  return {
    points,
    d: pathFromPoints(points),
    ...labelOn(points),
    x1: ends.x,
    y1: ends.y,
    x2: last.x,
    y2: last.y,
  };
}

function clearPath(points: Point[], obstacles: LaidBox[], from: LaidBox, to: LaidBox): boolean {
  return !hitsAny(points, obstacles) && !runsThroughOwnBox(points, from, to);
}

function usable(points: Point[], obstacles: LaidBox[], used: TrackIndex, from: LaidBox, to: LaidBox): boolean {
  if (!clearPath(points, obstacles, from, to)) return false;
  if (SHARED_TRACK_COST > 0 && sharedWith(points, used) > EPS) return false;
  return true;
}

function elbow(start: Point, startStub: Point, endStub: Point, end: Point, viaX: boolean): Point[] {
  if (viaX) {
    return simplify([start, startStub, { x: endStub.x, y: startStub.y }, endStub, end]);
  }
  return simplify([start, startStub, { x: startStub.x, y: endStub.y }, endStub, end]);
}

/** True when a line would run closer than `gap` beside a line already drawn. */
function crowds(points: Point[], used: TrackIndex, gap: number): boolean {
  for (const seg of segmentsOf(points)) {
    const flat = Math.abs(seg.y1 - seg.y2) < EPS;
    const tracks = flat ? used.horiz : used.vert;
    const at = flat ? seg.y1 : seg.x1;
    for (let off = 0.5 - gap; off < gap; off += 0.5) {
      for (const other of tracks.get(trackKey(at + off)) ?? []) {
        const beside = flat
          ? overlap(seg.x1, seg.x2, other.x1, other.x2)
          : overlap(seg.y1, seg.y2, other.y1, other.y2);
        if (beside > EPS) return true;
      }
    }
  }
  return false;
}

/**
 * Straight lines between two sides that face each other, nearest the ports first.
 * A line with no bend is the easiest to follow, and its label has a place beside
 * it. Both ports move together, as far as both sides reach.
 */
function straightAcross(start: Point, end: Point, sSide: Side, from: LaidBox, to: LaidBox): Point[][] {
  const upright = sSide === "top" || sSide === "bottom";
  const low = upright ? Math.max(from.x, to.x) + PORT : Math.max(from.y, to.y) + PORT;
  const high = upright ? Math.min(from.x + from.w, to.x + to.w) - PORT : Math.min(from.y + from.h, to.y + to.h) - PORT;
  const out: Point[][] = [];
  const seen = new Set<number>();
  for (const at of [...nearby(upright ? start.x : start.y, 1, 6), ...nearby(upright ? end.x : end.y, 1, 6)]) {
    if (at < low || at > high || seen.has(at)) continue;
    seen.add(at);
    out.push(upright ? [{ x: at, y: start.y }, { x: at, y: end.y }] : [{ x: start.x, y: at }, { x: end.x, y: at }]);
  }
  const from0 = upright ? start.x : start.y;
  const to0 = upright ? end.x : end.y;
  const far = (line: Point[]) => {
    const at = upright ? line[0].x : line[0].y;
    return Math.min(Math.abs(at - from0), Math.abs(at - to0));
  };
  return out.sort((p, q) => far(p) - far(q));
}

function nearby(origin: number, prefer: number, steps: number): number[] {
  const out = [origin];
  for (let k = 1; k <= steps; k++) {
    out.push(origin + prefer * k * TRACK, origin - prefer * k * TRACK);
  }
  return out;
}

function gutterYs(obstacles: LaidBox[], stub: Point, bounds: { minY: number; maxY: number }): number[] {
  const ys = [stub.y, bounds.minY - 24, bounds.maxY + 24];
  for (const box of obstacles) {
    ys.push(box.y - 8, box.y + box.h + 8);
  }
  for (let k = 1; k <= 48; k++) ys.push(stub.y + k * TRACK, stub.y - k * TRACK);
  return [...new Set(ys.map((y) => Math.round(y * 2) / 2))].sort(
    (a, b) => Math.abs(a - stub.y) - Math.abs(b - stub.y),
  );
}

function gutterXs(obstacles: LaidBox[], stub: Point, bounds: { minX: number; maxX: number }): number[] {
  const xs = [stub.x, bounds.minX - 24, bounds.maxX + 24];
  for (const box of obstacles) {
    xs.push(box.x - 8, box.x + box.w + 8);
  }
  for (let k = 1; k <= 48; k++) xs.push(stub.x + k * TRACK, stub.x - k * TRACK);
  return [...new Set(xs.map((x) => Math.round(x * 2) / 2))].sort(
    (a, b) => Math.abs(a - stub.x) - Math.abs(b - stub.x),
  );
}

/** Path from stub to a horizontal rail, on tracks no other line uses. */
function reachY(
  stub: Point,
  rail: number,
  prefer: number,
  obstacles: LaidBox[],
  used: TrackIndex,
  from: LaidBox,
  to: LaidBox,
  bounds: { minX: number; minY: number; maxX: number; maxY: number },
  lane: number,
): Point[] | null {
  const xs = [
    ...nearby(stub.x, prefer, 360),
    bounds.minX - 48 - lane * TRACK,
    bounds.maxX + 48 + lane * TRACK,
    bounds.minX - 48 - (lane + 300) * TRACK,
    bounds.maxX + 48 + (lane + 300) * TRACK,
  ];
  const tryAt = (origin: Point, x: number): Point[] | null => {
    const path = simplify([origin, { x, y: origin.y }, { x, y: rail }]);
    return usable(path, obstacles, used, from, to) ? path : null;
  };
  for (const x of xs) {
    const found = tryAt(stub, x);
    if (found) return found;
  }
  const origins: Point[] = [stub];
  for (const x of nearby(stub.x, prefer, 40)) {
    if (Math.abs(x - stub.x) < EPS) continue;
    if (usable([stub, { x, y: stub.y }], obstacles, used, from, to)) origins.push({ x, y: stub.y });
    if (origins.length >= 12) break;
  }
  const climbXs = [...nearby(stub.x, prefer, 80), ...xs.slice(-4)];
  for (const origin of origins) {
    for (const y of gutterYs(obstacles, origin, bounds)) {
      if (Math.abs(y - origin.y) < EPS) continue;
      if (!usable([origin, { x: origin.x, y }], obstacles, used, from, to)) continue;
      for (const x of climbXs) {
        const rest = tryAt({ x: origin.x, y }, x);
        if (rest) return simplify([stub, origin, ...rest]);
      }
    }
  }
  return null;
}

/** Path from stub to a vertical rail, on tracks no other line uses. */
function reachX(
  stub: Point,
  rail: number,
  prefer: number,
  obstacles: LaidBox[],
  used: TrackIndex,
  from: LaidBox,
  to: LaidBox,
  bounds: { minX: number; minY: number; maxX: number; maxY: number },
  lane: number,
): Point[] | null {
  const ys = [
    ...nearby(stub.y, prefer, 360),
    bounds.minY - 48 - lane * TRACK,
    bounds.maxY + 48 + lane * TRACK,
    bounds.minY - 48 - (lane + 300) * TRACK,
    bounds.maxY + 48 + (lane + 300) * TRACK,
  ];
  const tryAt = (origin: Point, y: number): Point[] | null => {
    const path = simplify([origin, { x: origin.x, y }, { x: rail, y }]);
    return usable(path, obstacles, used, from, to) ? path : null;
  };
  for (const y of ys) {
    const found = tryAt(stub, y);
    if (found) return found;
  }
  const origins: Point[] = [stub];
  for (const y of nearby(stub.y, prefer, 40)) {
    if (Math.abs(y - stub.y) < EPS) continue;
    if (usable([stub, { x: stub.x, y }], obstacles, used, from, to)) origins.push({ x: stub.x, y });
    if (origins.length >= 12) break;
  }
  const climbYs = [...nearby(stub.y, prefer, 80), ...ys.slice(-4)];
  for (const origin of origins) {
    for (const x of gutterXs(obstacles, origin, bounds)) {
      if (Math.abs(x - origin.x) < EPS) continue;
      if (!usable([origin, { x, y: origin.y }], obstacles, used, from, to)) continue;
      for (const y of climbYs) {
        const rest = tryAt({ x, y: origin.y }, y);
        if (rest) return simplify([stub, origin, ...rest]);
      }
    }
  }
  return null;
}

function viaY(
  start: Point,
  startStub: Point,
  end: Point,
  endStub: Point,
  rail: number,
  prefer: number,
  obstacles: LaidBox[],
  used: TrackIndex,
  from: LaidBox,
  to: LaidBox,
  bounds: { minX: number; minY: number; maxX: number; maxY: number },
  lane: number,
): Point[] | null {
  const out = reachY(startStub, rail, prefer, obstacles, used, from, to, bounds, lane);
  const inn = reachY(endStub, rail, -prefer, obstacles, used, from, to, bounds, lane);
  if (!out || !inn) return null;
  const path = simplify([start, ...out, { x: inn[inn.length - 1].x, y: rail }, ...[...inn].reverse(), end]);
  return usable(path, obstacles, used, from, to) ? path : null;
}

function viaX(
  start: Point,
  startStub: Point,
  end: Point,
  endStub: Point,
  rail: number,
  prefer: number,
  obstacles: LaidBox[],
  used: TrackIndex,
  from: LaidBox,
  to: LaidBox,
  bounds: { minX: number; minY: number; maxX: number; maxY: number },
  lane: number,
): Point[] | null {
  const out = reachX(startStub, rail, prefer, obstacles, used, from, to, bounds, lane);
  const inn = reachX(endStub, rail, -prefer, obstacles, used, from, to, bounds, lane);
  if (!out || !inn) return null;
  const path = simplify([start, ...out, { x: rail, y: inn[inn.length - 1].y }, ...[...inn].reverse(), end]);
  return usable(path, obstacles, used, from, to) ? path : null;
}

interface FaceUse {
  edge: number;
  end: "from" | "to";
  side: Side;
}

/**
 * Route every connection. Order is the text order, so the picture stays the same.
 * `labelWidth` is how wide the label of connection `index` is drawn: a label that
 * sits left of its line gets that much room, so it never runs off the picture.
 */
export function routeConnections(
  boxes: Record<string, LaidBox>,
  connections: { from: string; to: string }[],
  labelWidth: (index: number) => number = () => 0,
): { routes: (RoutedLine | null)[]; used: Segment[]; width: number; height: number } {
  const used: TrackIndex = { horiz: new Map(), vert: new Map(), all: [] };
  const routes: (RoutedLine | null)[] = [];
  const bounds = extent(boxes);
  let width = bounds.maxX;
  let height = bounds.maxY;
  const loops = new Map<string, number>();
  const faceUses = new Map<string, FaceUse[]>();
  connections.forEach((edge, index) => {
    const from = boxes[edge.from];
    const to = boxes[edge.to];
    if (!from || !to || edge.from === edge.to) return;
    const { sSide, tSide } = facesFor(from, to);
    const a = `${edge.from}:${sSide}`;
    const b = `${edge.to}:${tSide}`;
    const listA = faceUses.get(a) ?? [];
    listA.push({ edge: index, end: "from", side: sSide });
    faceUses.set(a, listA);
    const listB = faceUses.get(b) ?? [];
    listB.push({ edge: index, end: "to", side: tSide });
    faceUses.set(b, listB);
  });

  const slotOf = (edge: number, end: "from" | "to", boxId: string, side: Side): { slot: number; slots: number } => {
    const list = faceUses.get(`${boxId}:${side}`) ?? [];
    const slot = list.findIndex((item) => item.edge === edge && item.end === end);
    return { slot: Math.max(0, slot), slots: Math.max(1, list.length) };
  };

  connections.forEach((edge, index) => {
    const from = boxes[edge.from];
    const to = boxes[edge.to];
    if (!from || !to) {
      routes.push(null);
      return;
    }
    if (edge.from === edge.to) {
      const n = loops.get(edge.from) ?? 0;
      loops.set(edge.from, n + 1);
      const loop = routeLoop(from, n);
      addUsed(used, loop.points);
      routes.push(loop);
      width = Math.max(width, loop.labelX + 24);
      return;
    }
    const obstacles = obstaclesOf(boxes, edge.from, edge.to);
    const { sSide, tSide } = facesFor(from, to);
    const s = slotOf(index, "from", edge.from, sSide);
    const t = slotOf(index, "to", edge.to, tSide);
    const startDist = SHARED_TRACK_COST > 0 ? STUB + s.slot * TRACK : STUB;
    const endDist = SHARED_TRACK_COST > 0 ? STUB + t.slot * TRACK : STUB;
    let start = portAt(from, sSide, s.slot, s.slots);
    let end = portAt(to, tSide, t.slot, t.slots);
    let startStub = outward(sSide, start, startDist);
    let endStub = outward(tSide, end, endDist);
    if (SHARED_TRACK_COST > 0) {
      for (let nudge = 1; nudge <= 24; nudge++) {
        if (usable([start, startStub], obstacles, used, from, to)) break;
        start = portAt(from, sSide, s.slot + nudge, s.slots + nudge);
        startStub = outward(sSide, start, startDist);
      }
      for (let nudge = 1; nudge <= 24; nudge++) {
        if (usable([end, endStub], obstacles, used, from, to)) break;
        end = portAt(to, tSide, t.slot + nudge, t.slots + nudge);
        endStub = outward(tSide, end, endDist);
      }
    }
    const prefer = sSide === "left" || sSide === "top" ? -1 : 1;
    const lane = SHARED_TRACK_COST > 0 ? index : 0;

    // A straight line that keeps its distance from the others is best, then any
    // straight line, then one bend.
    const straight = straightAcross(start, end, sSide, from, to).filter((cand) =>
      usable(cand, obstacles, used, from, to),
    );
    const candidates = [
      elbow(start, startStub, endStub, end, true),
      elbow(start, startStub, endStub, end, false),
    ];
    let points: Point[] | null =
      straight.find((cand) => !crowds(cand, used, 2 * TRACK)) ??
      straight[0] ??
      candidates.find((cand) => usable(cand, obstacles, used, from, to)) ??
      null;

    if (!points) {
      const sky = bounds.minY - 48 - lane * TRACK;
      const floor = bounds.maxY + 48 + lane * TRACK;
      points = viaY(start, startStub, end, endStub, sky, prefer, obstacles, used, from, to, bounds, lane);
      if (!points) points = viaY(start, startStub, end, endStub, floor, prefer, obstacles, used, from, to, bounds, lane);
    }
    if (!points) {
      const left = bounds.minX - 48 - lane * TRACK;
      const right = bounds.maxX + 48 + lane * TRACK;
      points = viaX(start, startStub, end, endStub, left, prefer, obstacles, used, from, to, bounds, lane);
      if (!points) points = viaX(start, startStub, end, endStub, right, prefer, obstacles, used, from, to, bounds, lane);
    }
    if (!points && SHARED_TRACK_COST > 0) {
      for (let extra = 1; extra <= 12 && !points; extra++) {
        const sky = bounds.minY - 48 - (lane + extra * connections.length) * TRACK;
        points = viaY(start, startStub, end, endStub, sky, prefer, obstacles, used, from, to, bounds, lane + extra * connections.length);
      }
    }
    if (!points) {
      const rail =
        SHARED_TRACK_COST > 0
          ? bounds.minY - 48 - (lane + 16 * connections.length) * TRACK
          : bounds.minY - 48;
      points =
        viaY(start, startStub, end, endStub, rail, prefer, obstacles, used, from, to, bounds, lane + 16 * connections.length) ??
        simplify([start, startStub, { x: startStub.x, y: rail }, { x: endStub.x, y: rail }, endStub, end]);
    }

    addUsed(used, points);
    for (const p of points) {
      width = Math.max(width, p.x);
      height = Math.max(height, p.y);
      if (p.y < 0) height = Math.max(height, bounds.maxY - p.y);
      if (p.x < 0) width = Math.max(width, bounds.maxX - p.x);
    }
    routes.push(finish(points));
  });

  placeParallelLabels(connections, routes);

  let liftX = 0;
  let liftY = 0;
  routes.forEach((route, index) => {
    if (!route) return;
    for (const p of route.points) {
      liftX = Math.min(liftX, p.x);
      liftY = Math.min(liftY, p.y);
    }
    if (route.labelAnchor === "end") liftX = Math.min(liftX, route.labelX - labelWidth(index));
  });
  const dx = liftX < 8 ? 8 - liftX : 0;
  const dy = liftY < 8 ? 8 - liftY : 0;
  if (dx || dy) {
    for (const box of Object.values(boxes)) {
      box.x += dx;
      box.y += dy;
    }
    width += dx;
    height += dy;
    for (const route of routes) {
      if (!route) continue;
      for (const p of route.points) {
        p.x += dx;
        p.y += dy;
      }
      route.x1 += dx;
      route.x2 += dx;
      route.y1 += dy;
      route.y2 += dy;
      route.labelX += dx;
      route.labelY += dy;
      if (route.d.includes("C")) {
        const nums = route.d.match(/-?[\d.]+/g)?.map(Number) ?? [];
        const lifted = nums.map((n, i) => (i % 2 === 0 ? n + dx : n + dy));
        route.d = `M ${round(lifted[0])} ${round(lifted[1])} C ${round(lifted[2])} ${round(lifted[3])} ${round(lifted[4])} ${round(lifted[5])} ${round(lifted[6])} ${round(lifted[7])}`;
      } else {
        route.d = pathFromPoints(route.points);
      }
    }
  }
  return { routes, used: used.all, width: width + 16, height: height + 16 };
}

/** True when two drawn connections share a track. */
export function anySharedTrack(paths: Point[][]): boolean {
  const seen: Segment[] = [];
  for (const points of paths) {
    for (const seg of segmentsOf(points)) {
      for (const other of seen) {
        if (sharedTrackLength(seg, other) > EPS) return true;
      }
      seen.push(seg);
    }
  }
  return false;
}
