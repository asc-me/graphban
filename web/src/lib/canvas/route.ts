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
/** Height of the background drawn behind a connection label (fontSize 10 plus padding). */
export const LABEL_H = 14;
const LABEL_PAD_X = 3;
const LABEL_TOP = 10;

export interface LabelRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

/**
 * The background a label is drawn on: its text extent plus padding. The renderer
 * fills it opaquely so a line passing behind the label cannot cross out the text.
 */
export function labelRect(
  label: { labelX: number; labelY: number; labelAnchor: "start" | "middle" | "end" },
  width: number,
): LabelRect {
  const left =
    label.labelAnchor === "start"
      ? label.labelX
      : label.labelAnchor === "end"
        ? label.labelX - width
        : label.labelX - width / 2;
  return { x: left - LABEL_PAD_X, y: label.labelY - LABEL_TOP, w: width + LABEL_PAD_X * 2, h: LABEL_H };
}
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

/**
 * Length two axis-aligned segments share on one track. A crossing at a point is 0.
 * With `within`, two segments side by side nearer than that count as on one track.
 */
export function sharedTrackLength(a: Segment, b: Segment, within = EPS): number {
  const aH = Math.abs(a.y1 - a.y2) < EPS;
  const bH = Math.abs(b.y1 - b.y2) < EPS;
  const aV = Math.abs(a.x1 - a.x2) < EPS;
  const bV = Math.abs(b.x1 - b.x2) < EPS;
  if (aH && bH && Math.abs(a.y1 - b.y1) < within) return overlap(a.x1, a.x2, b.x1, b.x2);
  if (aV && bV && Math.abs(a.x1 - b.x1) < within) return overlap(a.y1, a.y2, b.y1, b.y2);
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

/**
 * Swimlanes are bands, not boxes: a connection between two lanes runs across the
 * ones between them. Only the title of such a lane is kept clear.
 */
export interface Lanes {
  /** Frames a line may run across. */
  open: ReadonlySet<string>;
  /** The title of each open frame, by the frame's id. */
  titles: readonly LaidBox[];
  /** The title of every open group, lane or not: a line may cross one, a label may not cover it. */
  groupTitles?: readonly LaidBox[];
}

const NO_LANES: Lanes = { open: new Set(), titles: [] };

function obstaclesOf(boxes: Record<string, LaidBox>, from: string, to: string, lanes: Lanes): LaidBox[] {
  const own = boxesOfConnection(boxes, from, to);
  return [
    ...Object.values(boxes).filter((box) => !own.has(box.id) && !lanes.open.has(box.id)),
    ...lanes.titles.filter((title) => !own.has(title.id)),
  ];
}

function hitsAny(points: Point[], obstacles: LaidBox[]): boolean {
  return obstacles.some((box) => lineCrossesBox(points, box));
}

interface TrackIndex {
  horiz: Map<number, Segment[]>;
  vert: Map<number, Segment[]>;
  all: Segment[];
}

/**
 * Two lines nearer than this, side by side, read as one line: the router treats
 * them as sharing a track.
 */
const CLOSE = TRACK / 2;

function bucketOf(n: number): number {
  return Math.floor(n / CLOSE);
}

function addUsed(index: TrackIndex, points: Point[]): void {
  for (const seg of segmentsOf(points)) {
    index.all.push(seg);
    const flat = Math.abs(seg.y1 - seg.y2) < EPS;
    const tracks = flat ? index.horiz : index.vert;
    const key = bucketOf(flat ? seg.y1 : seg.x1);
    const list = tracks.get(key) ?? [];
    list.push(seg);
    tracks.set(key, list);
  }
}

/**
 * True when a line already drawn runs along the track at `at`, or nearer to it
 * than `within`, and `test` holds for the stretch it covers.
 */
function someBeside(
  tracks: Map<number, Segment[]>,
  flat: boolean,
  at: number,
  within: number,
  test: (lo: number, hi: number) => boolean,
): boolean {
  for (let key = bucketOf(at - within); key <= bucketOf(at + within); key++) {
    for (const seg of tracks.get(key) ?? []) {
      if (Math.abs((flat ? seg.y1 : seg.x1) - at) >= within) continue;
      if (flat ? test(Math.min(seg.x1, seg.x2), Math.max(seg.x1, seg.x2)) : test(Math.min(seg.y1, seg.y2), Math.max(seg.y1, seg.y2))) {
        return true;
      }
    }
  }
  return false;
}

/** True when a line would run closer than `gap` beside a line already drawn. */
function crowds(points: Point[], used: TrackIndex, gap: number): boolean {
  return segmentsOf(points).some((seg) => {
    const flat = Math.abs(seg.y1 - seg.y2) < EPS;
    const a = flat ? seg.x1 : seg.y1;
    const b = flat ? seg.x2 : seg.y2;
    return someBeside(flat ? used.horiz : used.vert, flat, flat ? seg.y1 : seg.x1, gap, (lo, hi) => overlap(a, b, lo, hi) > EPS);
  });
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

/**
 * True when a line runs inside a box. A line that only touches the border, as a
 * connection does where it starts and ends, does not.
 */
export function lineEntersBox(points: Point[], box: LaidBox): boolean {
  return segmentsOf(points).some((seg) => interiorHit(seg, box));
}

/**
 * A connection leaves its two boxes at their borders and never runs through them.
 * A group around the other end is the one box it runs inside.
 */
function runsThroughOwnBox(points: Point[], from: LaidBox, to: LaidBox): boolean {
  return (!contains(from, to) && lineEntersBox(points, from)) || (!contains(to, from) && lineEntersBox(points, to));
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

function rectsOverlap(a: LabelRect, b: LabelRect): boolean {
  return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
}

function shifted(rect: LabelRect, dx: number, dy: number): LabelRect {
  return { ...rect, x: rect.x + dx, y: rect.y + dy };
}

/** How far a label keeps from a line that is not its own, when there is room. */
const LABEL_CLEAR = 3;
/** Half the size of an arrowhead's box around the end of its line. */
const ARROW = 8;
/** What hiding a bend or an arrowhead costs, in units of hidden line length. */
const MARK_COST = 200;
const CELL = 64;

/** Rectangles filed by the grid cells they cover, so a lookup reads only its neighbors. */
class Grid<T extends LabelRect> {
  private cells = new Map<string, T[]>();

  private keys(rect: LabelRect): string[] {
    const out: string[] = [];
    for (let x = Math.floor(rect.x / CELL); x <= Math.floor((rect.x + rect.w) / CELL); x++) {
      for (let y = Math.floor(rect.y / CELL); y <= Math.floor((rect.y + rect.h) / CELL); y++) out.push(`${x},${y}`);
    }
    return out;
  }

  add(item: T): void {
    for (const key of this.keys(item)) {
      const list = this.cells.get(key);
      if (list) list.push(item);
      else this.cells.set(key, [item]);
    }
  }

  remove(item: T): void {
    for (const key of this.keys(item)) this.cells.set(key, (this.cells.get(key) ?? []).filter((one) => one !== item));
  }

  some(rect: LabelRect, test: (item: T) => boolean): boolean {
    return this.keys(rect).some((key) => (this.cells.get(key) ?? []).some(test));
  }
}

/** The area one stretch of a line covers, and which connection it belongs to. */
type Stroke = LabelRect & { index: number };
/** The `index` of a stroke that is a group's border, not a connection. */
const GROUP_BORDER = -1;

type Anchor = "start" | "middle" | "end";

interface Place {
  labelX: number;
  labelY: number;
  labelAnchor: Anchor;
  cost: number;
}

/**
 * Places a label could stand on its own line: along every stretch of it, beside
 * a steep one on either side, above, below or over a flat one. The nearest to
 * where the label started comes first. A label is never drawn over a steep line,
 * where its background would read as a break in the line.
 */
function placesOn(points: Point[], base: LabelRect, width: number): Place[] {
  const out: Place[] = [];
  const add = (labelX: number, labelY: number, labelAnchor: Anchor, over: boolean) => {
    const rect = labelRect({ labelX, labelY, labelAnchor }, width);
    // Over its own line, or off the picture, is the lesser choice.
    const cost =
      Math.abs(rect.x + rect.w / 2 - base.x - base.w / 2) +
      Math.abs(rect.y - base.y) +
      (over ? 2 * TRACK : 0) +
      (rect.x < 0 || rect.y < 0 ? 40 * TRACK : 0);
    out.push({ labelX, labelY, labelAnchor, cost });
  };
  for (const seg of segmentsOf(points)) {
    const steep = isSteep(seg);
    const lo = steep ? Math.min(seg.y1, seg.y2) : Math.min(seg.x1, seg.x2);
    const hi = steep ? Math.max(seg.y1, seg.y2) : Math.max(seg.x1, seg.x2);
    // Two labels fit one above the other beside a short line only at the right heights.
    const step = hi - lo < 10 * TRACK ? TRACK / 4 : Math.max(TRACK / 2, (hi - lo) / 40);
    for (let at = lo; at <= hi; at += step) {
      if (steep) {
        add(seg.x1 - 6, at + 3, "end", false);
        add(seg.x1 + 6, at + 3, "start", false);
      } else {
        add(at, seg.y1 - 6, "middle", false);
        add(at, seg.y1 + LABEL_TOP + 2, "middle", false);
        add(at, seg.y1 + 3, "middle", true);
      }
    }
  }
  return out.sort((p, q) => p.cost - q.cost);
}

/**
 * Keep label backgrounds off each other, off the lines of other connections and
 * off the boxes they would run up against. Labels are placed in text order, each
 * beside its own line. Where no such place is clear, it takes the
 * place on its own line that hides the least of other lines: a label away from its line
 * says nothing about which connection it names. When labels already placed fill the whole
 * line, one of them moves along its own line to make room. Only when none can does the
 * label step off. Open group frames are not obstacles — a label inside a
 * frame is where it belongs — but their borders count as lines and their titles as boxes.
 */
function separateLabels(
  routes: (RoutedLine | null)[],
  labelWidth: (index: number) => number,
  boxes: Record<string, LaidBox>,
  lanes: Lanes,
): void {
  const all = Object.values(boxes);
  const blockers = new Grid<LabelRect>();
  for (const box of [...all.filter((box) => !all.some((other) => other.id !== box.id && contains(box, other))), ...(lanes.groupTitles ?? lanes.titles)]) {
    blockers.add({ x: box.x - 2, y: box.y - 2, w: box.w + 4, h: box.h + 4 });
  }
  const lines = new Grid<Stroke>();
  // A group's border is a line a label must not lie along. Its title is among the blockers.
  for (const group of all.filter((box) => all.some((other) => other.id !== box.id && contains(box, other)))) {
    const edge = (x: number, y: number, w: number, h: number) => lines.add({ x, y, w, h, index: GROUP_BORDER });
    edge(group.x, group.y, group.w, 0);
    edge(group.x, group.y + group.h, group.w, 0);
    edge(group.x, group.y, 0, group.h);
    edge(group.x + group.w, group.y, 0, group.h);
  }
  routes.forEach((route, index) => {
    for (const seg of route ? segmentsOf(route.points) : []) {
      lines.add({
        x: Math.min(seg.x1, seg.x2),
        y: Math.min(seg.y1, seg.y2),
        w: Math.abs(seg.x2 - seg.x1),
        h: Math.abs(seg.y2 - seg.y1),
        index,
      });
    }
  });
  const placed = new Grid<LabelRect>();
  const standing = new Map<number, LabelRect>();
  const put = (index: number, place: Pick<Place, "labelX" | "labelY" | "labelAnchor">): void => {
    const route = routes[index]!;
    const before = standing.get(index);
    if (before) placed.remove(before);
    route.labelX = place.labelX;
    route.labelY = place.labelY;
    route.labelAnchor = place.labelAnchor;
    const rect = labelRect(route, labelWidth(index));
    standing.set(index, rect);
    placed.add(rect);
  };
  const free = (rect: LabelRect, against: Grid<LabelRect>): boolean =>
    !against.some(rect, (other) => rectsOverlap(rect, other));
  const offLines = (rect: LabelRect, index: number, gap: number): boolean => {
    const wide = { x: rect.x - gap, y: rect.y - gap, w: rect.w + 2 * gap, h: rect.h + 2 * gap };
    return !lines.some(wide, (line) => line.index !== index && rectsOverlap(wide, line));
  };
  // Bends and arrowheads carry the direction of a line: hiding one costs more than hiding
  // a straight stretch as long as a label.
  const marks = new Grid<LabelRect>();
  const ownBends: LabelRect[][] = routes.map((route) => {
    if (!route) return [];
    const bends = route.points.slice(1, -1).map((p) => ({ x: p.x - 1, y: p.y - 1, w: 2, h: 2 }));
    const tip = route.points[route.points.length - 1];
    const arrow = { x: tip.x - ARROW, y: tip.y - ARROW, w: 2 * ARROW, h: 2 * ARROW };
    for (const mark of [...bends, arrow]) marks.add(mark);
    return bends;
  });
  // How much a background here would hide: the length of other lines and group borders under
  // it, and the bends and arrowheads.
  const hidden = (rect: LabelRect, index: number): number => {
    // A long line is filed under several grid cells; count it once.
    const under = new Set<Stroke>();
    lines.some(rect, (line) => {
      if (line.index !== index && rectsOverlap(rect, line)) under.add(line);
      return false;
    });
    const seen = new Set<LabelRect>();
    marks.some(rect, (mark) => {
      if (rectsOverlap(rect, mark)) seen.add(mark);
      return false;
    });
    let total = seen.size * MARK_COST;
    for (const line of under) {
      const length =
        Math.min(rect.x + rect.w, line.x + line.w) - Math.max(rect.x, line.x) +
        Math.min(rect.y + rect.h, line.y + line.h) - Math.max(rect.y, line.y);
      // A break in a group's border reads as a gap in the group: worse than a line crossed.
      total += line.index === GROUP_BORDER ? 2 * length : length;
    }
    return total;
  };
  /** Move one label along its own line so this one fits on its line too. False when none can. */
  const makeRoom = (index: number, places: Place[]): boolean => {
    const width = labelWidth(index);
    const open = places
      .map((place) => ({ place, rect: labelRect(place, width) }))
      .filter(({ rect }) => free(rect, blockers));
    let best: { cost: number; place: Place; other: number; moved: Place } | undefined;
    for (const [other, stood] of standing) {
      // Only this label may be in the way.
      const mine = open.filter(
        ({ rect }) => rectsOverlap(rect, stood) && !placed.some(rect, (one) => one !== stood && rectsOverlap(rect, one)),
      );
      if (mine.length === 0) continue;
      const otherWidth = labelWidth(other);
      const theirs = placesOn(routes[other]!.points, stood, otherWidth)
        .map((place) => ({ place, rect: labelRect(place, otherWidth) }))
        .filter(({ rect }) => free(rect, blockers) && !placed.some(rect, (one) => one !== stood && rectsOverlap(rect, one)))
        .map((one) => ({ ...one, cost: hidden(one.rect, other) + one.place.cost }));
      for (const { place, rect } of mine) {
        const cost = hidden(rect, index) + place.cost;
        for (const their of theirs) {
          if (best && cost + their.cost >= best.cost) continue;
          if (!rectsOverlap(rect, their.rect)) best = { cost: cost + their.cost, place, other, moved: their.place };
        }
      }
    }
    if (!best) return false;
    put(best.other, best.moved);
    put(index, best.place);
    return true;
  };
  routes.forEach((route, index) => {
    if (!route) return;
    const width = labelWidth(index);
    if (width <= 0) return;
    const base = labelRect(route, width);
    const clear = (rect: LabelRect, gap: number): boolean =>
      free(rect, placed) &&
      free(rect, blockers) &&
      offLines(rect, index, gap) &&
      !ownBends[index].some((bend) => rectsOverlap(rect, bend));
    if (clear(base, LABEL_CLEAR)) {
      put(index, route);
      return;
    }
    const places = placesOn(route.points, base, width);
    for (const gap of [LABEL_CLEAR, 0]) {
      const place = places.find((p) => clear(labelRect(p, width), gap));
      if (!place) continue;
      put(index, place);
      return;
    }
    // No clear place: the place on its own line that hides the least, nearest first on a tie.
    let least: Place | undefined;
    let leastHidden = Infinity;
    for (const place of places) {
      const rect = labelRect(place, width);
      if (!free(rect, placed) || !free(rect, blockers)) continue;
      const cost = hidden(rect, index);
      if (cost < leastHidden) {
        least = place;
        leastHidden = cost;
      }
    }
    if (least) {
      put(index, least);
      return;
    }
    if (makeRoom(index, places)) return;
    const seg = labelSegment(route.points);
    const steep = seg ? isSteep(seg) : false;
    const along = Math.max(TRACK, width / 2 + LABEL_PAD_X + 1);
    const candidates: { rect: LabelRect; dist: number; slide: boolean }[] = [
      { rect: base, dist: 0, slide: true },
    ];
    for (let k = 1; k <= 6; k++) {
      for (const sign of [-1, 1]) {
        candidates.push({
          rect: shifted(base, steep ? 0 : sign * k * along, steep ? sign * k * along : 0),
          dist: k * along,
          slide: true,
        });
        candidates.push({
          rect: shifted(base, steep ? sign * k * TRACK : 0, steep ? 0 : sign * k * TRACK),
          dist: k * TRACK,
          slide: false,
        });
      }
    }
    // Nearest place first, so a label stays beside its line; a slide along the
    // line wins a tie with a step across it.
    candidates.sort((p, q) => p.dist - q.dist || Number(q.slide) - Number(p.slide));
    // Among places clear of other labels, take the one hiding the least and nearest its line:
    // a unit further away counts like a unit hidden. A box under the label is the lesser evil: two labels over each other cannot be read.
    let chosen: LabelRect | undefined;
    let best = Infinity;
    for (const { rect, dist } of candidates) {
      if (!free(rect, placed)) continue;
      const cost = hidden(rect, index) + dist + (free(rect, blockers) ? 0 : 1e6);
      if (cost < best) {
        best = cost;
        chosen = rect;
      }
    }
    // Every place near the line is taken: step up the page until one is free.
    for (let k = 7; k <= 500 && !chosen; k++) {
      const rect = shifted(base, 0, -k * TRACK);
      if (free(rect, placed)) chosen = rect;
    }
    chosen ??= base;
    put(index, {
      labelX: route.labelX + chosen.x - base.x,
      labelY: route.labelY + chosen.y - base.y,
      labelAnchor: route.labelAnchor,
    });
  });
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
  if (SHARED_TRACK_COST > 0 && crowds(points, used, CLOSE)) return false;
  return true;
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

/**
 * The space one connection is routed in. `u` runs the way the line leaves its
 * box and `v` across it: for a line that leaves through a left or right side `u`
 * is x, and for one that leaves through the top or bottom `u` is y.
 */
interface Space {
  upright: boolean;
  /** Where the line may not run: around foreign boxes, and inside its own two. */
  blocks: { u1: number; u2: number; v1: number; v2: number }[];
  used: TrackIndex;
}

function spaceOf(upright: boolean, obstacles: LaidBox[], from: LaidBox, to: LaidBox, used: TrackIndex): Space {
  const block = (box: LaidBox, pad: number) => {
    const x1 = box.x - pad;
    const x2 = box.x + box.w + pad;
    const y1 = box.y - pad;
    const y2 = box.y + box.h + pad;
    return upright ? { u1: y1, u2: y2, v1: x1, v2: x2 } : { u1: x1, u2: x2, v1: y1, v2: y2 };
  };
  // A line keeps as far from a foreign box as from another line.
  return { upright, blocks: [...obstacles.map((box) => block(box, CLOSE)), block(from, 0), block(to, 0)], used };
}

/** True when another line already uses the track at `at` somewhere from `a` to `b`. */
function takenOn(space: Space, alongU: boolean, at: number, a: number, b: number): boolean {
  if (SHARED_TRACK_COST <= 0) return false;
  const flat = alongU !== space.upright;
  return someBeside(flat ? space.used.horiz : space.used.vert, flat, at, CLOSE, (lo, hi) => overlap(a, b, lo, hi) > EPS);
}

/** True when the track at `at` is free from `a` to `b`: no box in the way, no other line on it. */
function freeOn(space: Space, alongU: boolean, at: number, a: number, b: number): boolean {
  for (const block of space.blocks) {
    const inside = alongU ? at > block.v1 && at < block.v2 : at > block.u1 && at < block.u2;
    if (inside && (alongU ? overlap(a, b, block.u1, block.u2) : overlap(a, b, block.v1, block.v2)) > EPS) return false;
  }
  return !takenOn(space, alongU, at, a, b);
}

/** How far a line can run straight out of its box at `(u, v)`, the way `dir` points. */
function reachOut(space: Space, u: number, v: number, dir: number): number {
  let limit = dir > 0 ? Infinity : -Infinity;
  const stop = (lo: number, hi: number) => {
    if (dir > 0 && hi > u + EPS) limit = Math.min(limit, Math.max(lo, u));
    if (dir < 0 && lo < u - EPS) limit = Math.max(limit, Math.min(hi, u));
  };
  for (const block of space.blocks) if (v > block.v1 && v < block.v2) stop(block.u1, block.u2);
  if (SHARED_TRACK_COST > 0) {
    const flat = !space.upright;
    someBeside(flat ? space.used.horiz : space.used.vert, flat, v, CLOSE, (lo, hi) => {
      stop(lo, hi);
      return false;
    });
  }
  return limit;
}

/** The next track at or past `n`, the way `dir` points. Every bend sits on one grid. */
function nextTrack(n: number, dir: number): number {
  return (dir > 0 ? Math.ceil(n / TRACK - 1e-9) : Math.floor(n / TRACK + 1e-9)) * TRACK;
}

/** Tracks from `center` outward, nearest first, between `lo` and `hi`. */
function tracksAround(center: number, lo: number, hi: number): number[] {
  const first = nextTrack(Math.min(Math.max(center, lo), hi), 1);
  const out: number[] = [];
  for (let step = 0; ; step++) {
    const up = first + step * TRACK;
    const down = first - (step + 1) * TRACK;
    if (up > hi && down < lo) return out;
    if (up <= hi && up >= lo) out.push(up);
    if (down >= lo && down <= hi) out.push(down);
  }
}

/** Sorted stretches joined where they touch or overlap. */
function joined(stretches: [number, number][]): [number, number][] {
  const out: [number, number][] = [];
  for (const [lo, hi] of stretches.sort((p, q) => p[0] - q[0])) {
    const last = out[out.length - 1];
    if (last && lo <= last[1]) last[1] = Math.max(last[1], hi);
    else out.push([lo, hi]);
  }
  return out;
}

/** Where a route may put its rail and the leg beside each box. */
interface Room {
  railLo: number;
  railHi: number;
  legLo: number;
  legHi: number;
}

/**
 * A route on the nearest free tracks, from a port that leaves its box the way
 * `ds` points to a port that leaves its box the way `de` points.
 *
 * One jog: out of the box, across on the nearest free track between the two
 * boxes, into the other box. Else a rail: out to a free track beside each box,
 * and along the free rail nearest the two ends, between the boxes if one is
 * free there and around them if not.
 */
function nearestFree(space: Space, start: Point, end: Point, ds: number, de: number, room: Room): Point[] | null {
  const at = (u: number, v: number): Point => (space.upright ? { x: v, y: u } : { x: u, y: v });
  const su = space.upright ? start.y : start.x;
  const sv = space.upright ? start.x : start.y;
  const eu = space.upright ? end.y : end.x;
  const ev = space.upright ? end.x : end.y;
  const sFar = reachOut(space, su, sv, ds);
  const eFar = reachOut(space, eu, ev, de);

  if (Math.abs(sv - ev) >= TRACK) {
    let lo = -Infinity;
    let hi = Infinity;
    for (const [dir, near, far] of [
      [ds, su + ds * STUB, sFar],
      [de, eu + de * STUB, eFar],
    ]) {
      lo = Math.max(lo, dir > 0 ? near : far);
      hi = Math.min(hi, dir > 0 ? far : near);
    }
    if (Number.isFinite(lo) && Number.isFinite(hi)) {
      const inWay = space.blocks.filter((block) => overlap(sv, ev, block.v1, block.v2) > EPS);
      for (const jog of tracksAround((lo + hi) / 2, lo, hi)) {
        if (inWay.some((block) => jog > block.u1 && jog < block.u2)) continue;
        if (takenOn(space, false, jog, sv, ev)) continue;
        return [start, at(jog, sv), at(jog, ev), end];
      }
    }
  }

  // The leg beside each box stands where the line can still run straight out of
  // the box: a few tracks out when there is room, so the tracks next to the box
  // stay free for lines that have nowhere else to go.
  const stand = (u0: number, dir: number, far: number) => {
    const near = u0 + dir * STUB;
    const cap = dir > 0 ? Math.min(far, room.legHi) : Math.max(far, room.legLo);
    if (dir * (cap - near) < 0) return null;
    const lo = Math.min(near, cap);
    const hi = Math.max(near, cap);
    const places = tracksAround(near + dir * Math.min(Math.abs(cap - near) / 2, 4 * TRACK), lo, hi);
    if (places.length === 0) return null;
    return { lo, hi, places, blocks: space.blocks.filter((block) => block.u1 < hi && block.u2 > lo) };
  };
  const sStand = stand(su, ds, sFar);
  const eStand = stand(eu, de, eFar);
  if (!sStand || !eStand) return null;
  // The first few places a leg can run from its box to the rail.
  const legsTo = (side: NonNullable<typeof sStand>, v0: number, rail: number): number[] => {
    const shut = side.blocks.filter((block) => overlap(v0, rail, block.v1, block.v2) > EPS);
    const out: number[] = [];
    for (const u of side.places) {
      if (shut.some((block) => u > block.u1 && u < block.u2)) continue;
      if (takenOn(space, false, u, v0, rail)) continue;
      out.push(u);
      if (out.length === 3) break;
    }
    return out;
  };
  // Whatever legs are chosen, the rail runs at least from one box's side of the
  // gap between them to the other's. Rails a box closes there are never tried.
  const gapLo = Math.min(sStand.hi, eStand.hi);
  const gapHi = Math.max(sStand.lo, eStand.lo);
  const closed = joined(
    gapLo < gapHi
      ? space.blocks
          .filter((block) => overlap(gapLo, gapHi, block.u1, block.u2) > EPS)
          .map((block): [number, number] => [block.v1, block.v2])
      : [],
  );
  for (const rail of tracksAround((sv + ev) / 2, room.railLo, room.railHi)) {
    if (Math.abs(rail - sv) < TRACK || Math.abs(rail - ev) < TRACK) continue;
    if (closed.some(([lo, hi]) => rail > lo && rail < hi)) continue;
    if (gapLo < gapHi && takenOn(space, true, rail, gapLo, gapHi)) continue;
    const sLegs = legsTo(sStand, sv, rail);
    if (sLegs.length === 0) continue;
    const eLegs = legsTo(eStand, ev, rail);
    for (const sLeg of sLegs) {
      for (const eLeg of eLegs) {
        if (Math.abs(sLeg - eLeg) < TRACK) continue;
        if (!freeOn(space, true, rail, sLeg, eLeg)) continue;
        return [start, at(sLeg, sv), at(sLeg, rail), at(eLeg, rail), at(eLeg, ev), end];
      }
    }
  }
  return null;
}

/**
 * A connection between a box and a group around it: straight from a side of the
 * box to the same side of the group, the nearest side that is free.
 */
function routeInside(inner: LaidBox, outer: LaidBox, obstacles: LaidBox[], used: TrackIndex): Point[] {
  const sides: { gap: number; line: (v: number) => Point[]; lo: number; hi: number }[] = [
    { gap: inner.x - outer.x, line: (y) => [{ x: inner.x, y }, { x: outer.x, y }], lo: inner.y, hi: inner.y + inner.h },
    { gap: outer.x + outer.w - inner.x - inner.w, line: (y) => [{ x: inner.x + inner.w, y }, { x: outer.x + outer.w, y }], lo: inner.y, hi: inner.y + inner.h },
    { gap: inner.y - outer.y, line: (x) => [{ x, y: inner.y }, { x, y: outer.y }], lo: inner.x, hi: inner.x + inner.w },
    { gap: outer.y + outer.h - inner.y - inner.h, line: (x) => [{ x, y: inner.y + inner.h }, { x, y: outer.y + outer.h }], lo: inner.x, hi: inner.x + inner.w },
  ];
  sides.sort((p, q) => p.gap - q.gap);
  for (const side of sides) {
    for (const v of tracksAround((side.lo + side.hi) / 2, side.lo + PORT, side.hi - PORT)) {
      const points = side.line(v);
      if (hitsAny(points, obstacles)) continue;
      if (SHARED_TRACK_COST > 0 && crowds(points, used, CLOSE)) continue;
      return points;
    }
  }
  return bentInside(inner, outer, obstacles, used) ?? sides[0].line((sides[0].lo + sides[0].hi) / 2);
}

/**
 * A box with other boxes on every side has no straight line to its group's
 * border. Its line then takes one turn: out of the box into the gap beside it,
 * and along that gap to the border. The shortest free one is drawn.
 */
function bentInside(inner: LaidBox, outer: LaidBox, obstacles: LaidBox[], used: TrackIndex): Point[] | null {
  // A line keeps as far from a foreign box as from another line.
  const pad = CLOSE - 1;
  const kept = obstacles.map((box) => ({ ...box, x: box.x - pad, y: box.y - pad, w: box.w + 2 * pad, h: box.h + 2 * pad }));
  const found: { points: Point[]; length: number }[] = [];
  for (const upright of [false, true]) {
    const at = (u: number, v: number): Point => (upright ? { x: v, y: u } : { x: u, y: v });
    const [boxU, boxV, boxAlong, boxAcross] = upright ? [inner.y, inner.x, inner.h, inner.w] : [inner.x, inner.y, inner.w, inner.h];
    const [outU, outV, outAlong, outAcross] = upright ? [outer.y, outer.x, outer.h, outer.w] : [outer.x, outer.y, outer.w, outer.h];
    const ports = tracksAround(boxV + boxAcross / 2, boxV + PORT, boxV + boxAcross - PORT).slice(0, 5);
    for (const dir of [-1, 1]) {
      const edge = dir > 0 ? boxU + boxAlong : boxU;
      const first = nextTrack(edge + dir * STUB, dir);
      for (let step = 0; step < 8; step++) {
        const turn = first + dir * step * TRACK;
        if (turn <= outU + CLOSE || turn >= outU + outAlong - CLOSE) break;
        for (const v of ports) {
          for (const border of [outV, outV + outAcross]) {
            found.push({ points: [at(edge, v), at(turn, v), at(turn, border)], length: Math.abs(turn - edge) + Math.abs(border - v) });
          }
        }
      }
    }
  }
  // Shortest first; lines of one length keep the order they were made in.
  found.sort((p, q) => p.length - q.length);
  for (const { points } of found) {
    if (hitsAny(points, kept)) continue;
    if (SHARED_TRACK_COST > 0 && crowds(points, used, CLOSE)) continue;
    return points;
  }
  return null;
}

const OPPOSITE: Record<Side, Side> = { left: "right", right: "left", top: "bottom", bottom: "top" };

/** The free place on a side of a box nearest its middle, where a line has room to leave. */
function openPort(space: Space, box: LaidBox, side: Side): Point | null {
  const upright = side === "top" || side === "bottom";
  const dir = side === "right" || side === "bottom" ? 1 : -1;
  const u = upright ? (dir > 0 ? box.y + box.h : box.y) : dir > 0 ? box.x + box.w : box.x;
  const lo = (upright ? box.x : box.y) + PORT;
  const hi = (upright ? box.x + box.w : box.y + box.h) - PORT;
  for (const v of tracksAround((lo + hi) / 2, lo, hi)) {
    if (dir * (reachOut(space, u, v, dir) - u) >= STUB + TRACK) return upright ? { x: v, y: u } : { x: u, y: v };
  }
  return null;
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
  lanes: Lanes = NO_LANES,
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
    if (contains(from, to) || contains(to, from)) return;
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
    const obstacles = obstaclesOf(boxes, edge.from, edge.to, lanes);
    if (contains(from, to) || contains(to, from)) {
      const inward = contains(from, to);
      const line = routeInside(inward ? to : from, inward ? from : to, obstacles, used);
      const points = inward ? [...line].reverse() : line;
      addUsed(used, points);
      routes.push(finish(points));
      return;
    }
    const { sSide, tSide } = facesFor(from, to);
    const s = slotOf(index, "from", edge.from, sSide);
    const t = slotOf(index, "to", edge.to, tSide);
    let start = portAt(from, sSide, s.slot, s.slots);
    let end = portAt(to, tSide, t.slot, t.slots);
    if (SHARED_TRACK_COST > 0) {
      // A place on the side where another line already leaves, or a box stands
      // right in front, is no port: the port moves along its side.
      const leaves = (side: Side, port: Point): boolean => {
        const out = [port, outward(side, port, STUB + TRACK)];
        return !hitsAny(out, obstacles) && !crowds(out, used, CLOSE);
      };
      for (let nudge = 1; nudge <= 24 && !leaves(sSide, start); nudge++) {
        start = portAt(from, sSide, s.slot + nudge, s.slots + nudge);
      }
      for (let nudge = 1; nudge <= 24 && !leaves(tSide, end); nudge++) {
        end = portAt(to, tSide, t.slot + nudge, t.slots + nudge);
      }
    }

    // A straight line that keeps its distance from the others is best, then any
    // straight line.
    const straight = straightAcross(start, end, sSide, from, to).filter((cand) =>
      usable(cand, obstacles, used, from, to),
    );
    let points: Point[] | null = straight.find((cand) => !crowds(cand, used, 2 * TRACK)) ?? straight[0] ?? null;

    if (!points) {
      // Then the nearest free tracks: a rail is looked for near the two ends first,
      // and outside every box only when nothing nearer is free.
      const out = 24 + (connections.length + 4) * TRACK;
      const near = (space: Space, s: Point, e: Point, sFace: Side, eFace: Side): Point[] | null => {
        const flat: Room = { railLo: bounds.minY - out, railHi: bounds.maxY + out, legLo: bounds.minX - out, legHi: bounds.maxX + out };
        const tall: Room = { railLo: flat.legLo, railHi: flat.legHi, legLo: flat.railLo, legHi: flat.railHi };
        const found = nearestFree(
          space,
          s,
          e,
          sFace === "right" || sFace === "bottom" ? 1 : -1,
          eFace === "right" || eFace === "bottom" ? 1 : -1,
          space.upright ? tall : flat,
        );
        return found && usable(found, obstacles, used, from, to) ? found : null;
      };
      const upright = sSide === "top" || sSide === "bottom";
      const spaces = [spaceOf(upright, obstacles, from, to, used), spaceOf(!upright, obstacles, from, to, used)];
      points = near(spaces[0], start, end, sSide, tSide);
      if (!points && SHARED_TRACK_COST > 0) {
        // The side that faces the other box is full. A line may leave by any side:
        // the same two sides at other places first, then the others.
        const turned: Side = upright
          ? to.x + to.w / 2 >= from.x + from.w / 2 ? "right" : "left"
          : to.y + to.h / 2 >= from.y + from.h / 2 ? "bottom" : "top";
        const pairs: [Space, Side, Side][] = [];
        for (const [space, first, second] of [
          [spaces[0], sSide, tSide],
          [spaces[1], turned, OPPOSITE[turned]],
        ] as const) {
          pairs.push([space, first, second], [space, first, OPPOSITE[second]]);
          pairs.push([space, OPPOSITE[first], second], [space, OPPOSITE[first], OPPOSITE[second]]);
        }
        for (const [space, sFace, eFace] of pairs) {
          const s = openPort(space, from, sFace);
          const e = s && openPort(space, to, eFace);
          points = s && e ? near(space, s, e, sFace, eFace) : null;
          if (points) break;
        }
      }
    }
    if (!points) {
      // No track is free on any side. The connection is still drawn, with one jog
      // straight across, so a reader does not lose it.
      const upright = sSide === "top" || sSide === "bottom";
      const mid = upright ? (start.y + end.y) / 2 : (start.x + end.x) / 2;
      points = simplify(
        upright
          ? [start, { x: start.x, y: mid }, { x: end.x, y: mid }, end]
          : [start, { x: mid, y: start.y }, { x: mid, y: end.y }, end],
      );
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
  separateLabels(routes, labelWidth, boxes, lanes);

  let liftX = 0;
  let liftY = 0;
  routes.forEach((route, index) => {
    if (!route) return;
    for (const p of route.points) {
      liftX = Math.min(liftX, p.x);
      liftY = Math.min(liftY, p.y);
    }
    const width = labelWidth(index);
    if (width > 0) {
      const rect = labelRect(route, width);
      liftX = Math.min(liftX, rect.x);
      liftY = Math.min(liftY, rect.y);
    }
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

/**
 * True when two drawn connections share a track. With `within`, also when two run
 * side by side nearer than that.
 */
export function anySharedTrack(paths: Point[][], within = EPS): boolean {
  const seen: Segment[] = [];
  for (const points of paths) {
    const own = segmentsOf(points);
    for (const seg of own) {
      for (const other of seen) {
        if (sharedTrackLength(seg, other, within) > EPS) return true;
      }
    }
    seen.push(...own);
  }
  return false;
}
