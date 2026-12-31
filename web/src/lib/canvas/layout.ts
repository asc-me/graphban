/** Deterministic layout of the visible canvas: same text and closed groups, same picture. */

import type { CanvasDiagram } from "./read";
import type { VisibleBox, VisibleConnection, VisibleScene } from "./collapse";
import { LABEL_H, TRACK, labelRect, routeConnections } from "./route";

export interface LaidBox {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface LaidConnection {
  from: string;
  to: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  /** The drawn line, as an SVG path. A box connected to itself is a loop. */
  d: string;
  /** Where the label is drawn. Connections between the same two boxes get separate places. */
  labelX: number;
  labelY: number;
  /** A label on a steep line sits beside it, on the outer side of its track. */
  labelAnchor: "start" | "middle" | "end";
  /** The opaque background drawn behind the label, so no line crosses out its text. */
  labelW: number;
  labelH: number;
  label: string;
  joined: number;
}

export interface CanvasLayout {
  width: number;
  height: number;
  boxes: Record<string, LaidBox>;
  connections: LaidConnection[];
}

const BOX_W = 148;
const BOX_MAX_W = 360;
const BOX_H = 48;
const GROUP_BOX_H = 56;
const PAD = 16;
const TITLE = 22;
const GAP_X = 56;
const GAP_Y = 36;
const MARGIN = 24;
/** Room in a gap between two columns before any line turns in it: across, and down. */
const TURN_ROOM_X = 32;
const TURN_ROOM_Y = 24;
/** Rough width of one character: 12px in a box, 11px in a group title, 10px on a connection. */
const BOX_CHAR_W = 7;
const TITLE_CHAR_W = 6.5;
/** Per-character estimate for a connection label (10px sans), used where text cannot be measured. */
const LABEL_CHAR_W = 4.7;
const NARROW = /[ijl.,:;'!|]/;
const WIDE = /[mwMW@%]/;
const measured = new Map<string, number>();
let measurer: CanvasRenderingContext2D | OffscreenCanvasRenderingContext2D | null | undefined;

function measureContext(): CanvasRenderingContext2D | OffscreenCanvasRenderingContext2D | null {
  if (measurer !== undefined) return measurer;
  measurer = null;
  try {
    if (typeof navigator !== "undefined" && /jsdom/i.test(navigator.userAgent)) return measurer;
    const canvas =
      typeof OffscreenCanvas !== "undefined"
        ? new OffscreenCanvas(1, 1)
        : typeof document !== "undefined"
          ? document.createElement("canvas")
          : null;
    const ctx = canvas?.getContext("2d") as CanvasRenderingContext2D | OffscreenCanvasRenderingContext2D | null | undefined;
    if (ctx) {
      const family =
        typeof document !== "undefined"
          ? getComputedStyle(document.documentElement).getPropertyValue("--font-sans").trim()
          : "";
      ctx.font = `10px ${family || "system-ui, sans-serif"}`;
      measurer = ctx;
    }
  } catch {
    measurer = null;
  }
  return measurer;
}

/**
 * How wide a connection label is drawn at 10px. Measured with a canvas where the
 * browser has one; otherwise estimated per character class, which tracks "ill"
 * and "WWW" far better than one width for every character.
 */
export function labelTextWidth(text: string): number {
  const hit = measured.get(text);
  if (hit !== undefined) return hit;
  const ctx = measureContext();
  let width = 0;
  if (ctx) width = Math.ceil(ctx.measureText(text).width);
  if (!width) {
    for (const ch of text) width += NARROW.test(ch) ? 3 : ch === " " ? 3.4 : WIDE.test(ch) ? 8 : /[A-Z0-9]/.test(ch) ? 6.4 : LABEL_CHAR_W;
    width = Math.ceil(width);
  }
  measured.set(text, width);
  return width;
}

function sizeOf(box: VisibleBox, degree: number): { w: number; h: number } {
  const need = 16 + Math.max(1, degree) * 8;
  const w = Math.min(BOX_MAX_W, Math.max(BOX_W, box.label.length * BOX_CHAR_W + 28, need));
  if (box.kind === "group" && box.closed) return { w, h: Math.max(GROUP_BOX_H, need) };
  return { w, h: Math.max(BOX_H, need) };
}

function degreesOf(scene: VisibleScene): Map<string, number> {
  const degree = new Map<string, number>();
  for (const box of scene.boxes) degree.set(box.id, 0);
  for (const edge of scene.connections) {
    if (edge.from === edge.to) {
      degree.set(edge.from, (degree.get(edge.from) ?? 0) + 2);
      continue;
    }
    degree.set(edge.from, (degree.get(edge.from) ?? 0) + 1);
    degree.set(edge.to, (degree.get(edge.to) ?? 0) + 1);
  }
  return degree;
}

function childrenOfVisible(
  scene: VisibleScene,
  parent: string | null,
  order: readonly string[],
): VisibleBox[] {
  const rank = new Map(order.map((id, i) => [id, i]));
  // Text order, not id order: renaming a box leaves every other box where it was.
  return scene.boxes
    .filter((box) => box.parent === parent)
    .sort((a, b) => (rank.get(a.id) ?? order.length) - (rank.get(b.id) ?? order.length));
}

/**
 * The column of each box: one past the furthest box that leads to it. Every box is walked
 * once. A connection that leads back to a box still being walked closes a cycle, and is
 * left out of the ranking, so a loop in the diagram ends. The walk starts at the boxes
 * nothing leads to, then at the others in the order the connections name them, so a cycle
 * is read from where the text starts it.
 */
function ranksOf(
  nodes: VisibleBox[],
  connections: VisibleConnection[],
): Map<string, number> {
  const ids = nodes.map((node) => node.id);
  const known = new Set(ids);
  const outgoing = new Map<string, string[]>();
  for (const id of ids) outgoing.set(id, []);
  const led = new Set<string>();
  const named: string[] = [];
  for (const edge of connections) {
    if (!known.has(edge.from) || !known.has(edge.to) || edge.from === edge.to) continue;
    const targets = outgoing.get(edge.from)!;
    if (!targets.includes(edge.to)) targets.push(edge.to);
    led.add(edge.to);
    named.push(edge.from, edge.to);
  }
  const starts = [...ids.filter((id) => !led.has(id)), ...named, ...ids];

  const WALKING = 1;
  const DONE = 2;
  const state = new Map<string, number>();
  const kept = new Map<string, string[]>();
  for (const id of ids) kept.set(id, []);
  const finished: string[] = [];
  for (const start of starts) {
    if (state.has(start)) continue;
    state.set(start, WALKING);
    const stack: { id: string; next: number }[] = [{ id: start, next: 0 }];
    while (stack.length) {
      const top = stack[stack.length - 1];
      const targets = outgoing.get(top.id)!;
      if (top.next >= targets.length) {
        state.set(top.id, DONE);
        finished.push(top.id);
        stack.pop();
        continue;
      }
      const to = targets[top.next++];
      const seen = state.get(to);
      if (seen === WALKING) continue;
      kept.get(top.id)!.push(to);
      if (seen === undefined) {
        state.set(to, WALKING);
        stack.push({ id: to, next: 0 });
      }
    }
  }

  // Last finished first is an order in which every kept connection points forward.
  const rank = new Map<string, number>();
  for (const id of ids) rank.set(id, 0);
  for (let i = finished.length - 1; i >= 0; i--) {
    const id = finished[i];
    const next = rank.get(id)! + 1;
    for (const to of kept.get(id)!) rank.set(to, Math.max(rank.get(to)!, next));
  }
  return rank;
}

interface Packed {
  w: number;
  h: number;
  boxes: Record<string, LaidBox>;
}

function pack(
  scene: VisibleScene,
  parent: string | null,
  direction: CanvasDiagram["direction"],
  order: readonly string[],
  degree: Map<string, number>,
): Packed {
  const horizontal = direction === "LR" || direction === "RL";
  const kids = childrenOfVisible(scene, parent, order);
  const inner: Record<string, Packed> = {};
  for (const kid of kids) {
    if (kid.kind === "group" && !kid.closed) inner[kid.id] = pack(scene, kid.id, direction, order, degree);
  }
  // A connection to a box inside a group here orders that group, so it is read at this
  // level as a connection to the group.
  const here = new Set(kids.map((kid) => kid.id));
  const parents = new Map(scene.boxes.map((box) => [box.id, box.parent]));
  const lift = (id: string): string | null => {
    let at: string | null | undefined = id;
    for (let hops = 0; at != null && !here.has(at) && hops <= scene.boxes.length; hops++) at = parents.get(at);
    return at != null && here.has(at) ? at : null;
  };
  const lifted: VisibleConnection[] = [];
  for (const edge of scene.connections) {
    const from = lift(edge.from);
    const to = lift(edge.to);
    if (from !== null && to !== null && from !== to) lifted.push({ ...edge, from, to });
  }
  const rank = ranksOf(kids, lifted);
  const columns = new Map<number, VisibleBox[]>();
  for (const kid of kids) {
    const r = rank.get(kid.id) ?? 0;
    const list = columns.get(r) ?? [];
    list.push(kid);
    columns.set(r, list);
  }
  // A label is drawn across the gap between two columns: the gap is as wide as the longest.
  let longest = 0;
  for (const edge of lifted) longest = Math.max(longest, labelTextWidth(edge.label));
  const labelGap = longest ? longest + 24 : 0;

  // Each gap has room for the lines that use it, and no more: a gap sized by every
  // line of the diagram pushes the boxes apart by boxes times lines.
  const ranks = [...columns.keys()].sort((a, b) => a - b);
  const columnOf = new Map(ranks.map((r, i) => [r, i]));
  /** Lines that turn in the gap after column `i`: one track each. */
  const turns = ranks.map(() => 0);
  /** Lines that run past column `i`, between its boxes. */
  const through = ranks.map(() => 0);
  for (const edge of lifted) {
    const a = columnOf.get(rank.get(edge.from) ?? 0) ?? 0;
    const b = columnOf.get(rank.get(edge.to) ?? 0) ?? 0;
    const lo = Math.min(a, b);
    const hi = Math.max(a, b);
    if (lo === hi) continue;
    // A line turns beside the box it leaves and beside the box it reaches.
    turns[lo]++;
    if (hi - 1 > lo) turns[hi - 1]++;
    for (let i = lo + 1; i < hi; i++) through[i]++;
  }
  // Down the page a turn gets half a track: a line that finds the gap full leaves
  // its box by another side.
  const gapAfter = (i: number): number =>
    horizontal ? Math.max(GAP_X, labelGap, TURN_ROOM_X + turns[i] * TRACK) : Math.max(GAP_Y, TURN_ROOM_Y + turns[i] * (TRACK / 2));
  const gapWithin = (i: number): number => {
    // The lines that pass share the gaps of the column. With none, it is the normal gap.
    const gaps = columns.get(ranks[i])!.length - 1;
    const room = gaps > 0 && through[i] > 0 ? TRACK + Math.ceil(through[i] / gaps) * TRACK : 0;
    return horizontal ? Math.max(GAP_Y, room) : Math.max(GAP_X, labelGap, room);
  };

  const own: LaidBox[] = [];
  let cursor = 0;
  let cross = 0;
  ranks.forEach((r, i) => {
    const column = columns.get(r)!;
    const gapAlong = gapWithin(i);
    let along = 0;
    let thick = 0;
    for (const kid of column) {
      const packed = inner[kid.id];
      const title = Math.min(BOX_MAX_W, kid.label.length * TITLE_CHAR_W + 20);
      const w = packed ? Math.max(packed.w + PAD * 2, title) : sizeOf(kid, degree.get(kid.id) ?? 0).w;
      const h = packed ? packed.h + PAD * 2 + TITLE : sizeOf(kid, degree.get(kid.id) ?? 0).h;
      own.push({ id: kid.id, x: horizontal ? cursor : along, y: horizontal ? along : cursor, w, h });
      along += (horizontal ? h : w) + gapAlong;
      thick = Math.max(thick, horizontal ? w : h);
    }
    cross = Math.max(cross, along - gapAlong);
    cursor += thick + (i + 1 < ranks.length ? gapAfter(i) : 0);
  });
  const width = horizontal ? cursor : cross;
  const height = horizontal ? cross : cursor;

  // RL and BT read the other way: the first column is at the right, or at the bottom.
  if (direction === "RL") for (const box of own) box.x = width - box.x - box.w;
  if (direction === "BT") for (const box of own) box.y = height - box.y - box.h;

  const placed: Record<string, LaidBox> = {};
  for (const box of own) {
    placed[box.id] = box;
    const packed = inner[box.id];
    if (!packed) continue;
    for (const [id, within] of Object.entries(packed.boxes)) {
      placed[id] = { id, x: within.x + box.x + PAD, y: within.y + box.y + PAD + TITLE, w: within.w, h: within.h };
    }
  }
  return { w: width, h: height, boxes: placed };
}

/**
 * Swimlanes: one band per role beside the others across the flow, each step placed
 * along the flow at the rank the connections give it. A closed lane is one box in a
 * band of its own; boxes no lane names follow in a band with no frame.
 */
function lanePack(
  scene: VisibleScene,
  direction: CanvasDiagram["direction"],
  order: readonly string[],
  degree: Map<string, number>,
): Packed {
  const horizontal = direction === "LR" || direction === "RL";
  const rank = new Map(order.map((id, i) => [id, i]));
  const inOrder = (a: VisibleBox, b: VisibleBox) =>
    (rank.get(a.id) ?? order.length) - (rank.get(b.id) ?? order.length);
  const lanes = scene.boxes
    .filter((box) => box.parent === null && box.kind === "group" && box.lane)
    .sort(inOrder);
  const bands: { lane: VisibleBox | null; cells: VisibleBox[] }[] = lanes.map((lane) =>
    lane.closed
      ? { lane: null, cells: [lane] }
      : { lane, cells: childrenOfVisible(scene, lane.id, order) },
  );
  const loose = scene.boxes
    .filter((box) => box.parent === null && !(box.kind === "group" && box.lane))
    .sort(inOrder);
  if (loose.length) bands.push({ lane: null, cells: loose });

  // One ranking across every lane, so a step sits at the same place along the flow
  // whichever role owns it. A connection into a nested group orders its cell here.
  const cells = bands.flatMap((band) => band.cells);
  const cellIds = new Set(cells.map((cell) => cell.id));
  const parents = new Map(scene.boxes.map((box) => [box.id, box.parent]));
  const lift = (id: string): string | null => {
    let at: string | null | undefined = id;
    for (let hops = 0; at != null && !cellIds.has(at) && hops <= scene.boxes.length; hops++) at = parents.get(at);
    return at != null && cellIds.has(at) ? at : null;
  };
  const lifted: VisibleConnection[] = [];
  for (const edge of scene.connections) {
    const from = lift(edge.from);
    const to = lift(edge.to);
    if (from !== null && to !== null && from !== to) lifted.push({ ...edge, from, to });
  }
  const ranks = ranksOf(cells, lifted);
  const columns = [...new Set(cells.map((cell) => ranks.get(cell.id) ?? 0))].sort((a, b) => a - b);
  const columnOf = new Map(columns.map((r, i) => [r, i]));

  const inner: Record<string, Packed> = {};
  const size = new Map<string, { w: number; h: number }>();
  for (const cell of cells) {
    if (cell.kind === "group" && !cell.closed) {
      const packed = pack(scene, cell.id, direction, order, degree);
      inner[cell.id] = packed;
      const title = Math.min(BOX_MAX_W, cell.label.length * TITLE_CHAR_W + 20);
      size.set(cell.id, { w: Math.max(packed.w + PAD * 2, title), h: packed.h + PAD * 2 + TITLE });
    } else {
      size.set(cell.id, sizeOf(cell, degree.get(cell.id) ?? 0));
    }
  }
  const alongOf = (s: { w: number; h: number }) => (horizontal ? s.w : s.h);
  const crossOf = (s: { w: number; h: number }) => (horizontal ? s.h : s.w);

  let longest = 0;
  for (const edge of lifted) longest = Math.max(longest, labelTextWidth(edge.label));
  const labelGap = longest ? longest + 24 : 0;
  const turns = columns.map(() => 0);
  const bandOf = new Map<string, number>();
  bands.forEach((band, i) => band.cells.forEach((cell) => bandOf.set(cell.id, i)));
  // Lines that turn in the gap after band `i`: one track each, as gapAfter sizes a
  // column gap. A gap sized by every lane-changing line pushes the lanes apart by
  // lanes times lines.
  const laneTurns = bands.map(() => 0);
  for (const edge of lifted) {
    const a = columnOf.get(ranks.get(edge.from) ?? 0) ?? 0;
    const b = columnOf.get(ranks.get(edge.to) ?? 0) ?? 0;
    const lo = Math.min(a, b);
    const hi = Math.max(a, b);
    if (lo !== hi) {
      turns[lo]++;
      if (hi - 1 > lo) turns[hi - 1]++;
    }
    const fa = bandOf.get(edge.from)!;
    const fb = bandOf.get(edge.to)!;
    if (fa !== fb) {
      const first = Math.min(fa, fb);
      const last = Math.max(fa, fb);
      laneTurns[first]++;
      if (last - 1 > first) laneTurns[last - 1]++;
    }
  }
  const colAlong = columns.map((r) =>
    Math.max(...cells.filter((cell) => (ranks.get(cell.id) ?? 0) === r).map((cell) => alongOf(size.get(cell.id)!))),
  );
  const gapAfter = (i: number): number =>
    horizontal
      ? Math.max(GAP_X, labelGap, TURN_ROOM_X + turns[i] * TRACK)
      : Math.max(GAP_Y, TURN_ROOM_Y + turns[i] * (TRACK / 2));
  const colStart: number[] = [];
  let cursor = 0;
  columns.forEach((_, i) => {
    colStart.push(cursor);
    cursor += colAlong[i] + (i + 1 < columns.length ? gapAfter(i) : 0);
  });
  const totalAlong = cursor;

  const gapCross = horizontal ? GAP_Y : GAP_X;
  const laneGapAfter = (i: number): number => gapCross + laneTurns[i] * TRACK;
  const place = (along: number, cross: number, alongSize: number, crossSize: number) =>
    horizontal
      ? { x: along, y: cross, w: alongSize, h: crossSize }
      : { x: cross, y: along, w: crossSize, h: alongSize };

  // The canvas draws a group's title at the top left of its frame in every direction,
  // so the title's room sits above the boxes, never along the flow: at the top of each
  // band in TD, across the flow in LR/RL, and in BT the flip moves it to the top. The
  // frame's along size is the extent along, so a flip leaves it at the margin.
  const titled = bands.some((band) => band.lane !== null);
  const titleAlong = titled && !horizontal && direction !== "BT" ? TITLE : 0;
  const titleCross = titled && horizontal ? TITLE : 0;
  const extentAlong = totalAlong + PAD * 2 + (titled && !horizontal ? TITLE : 0);

  const own: LaidBox[] = [];
  let laneCross = 0;
  bands.forEach((band, bi) => {
    const stacks = columns.map((r) => band.cells.filter((cell) => (ranks.get(cell.id) ?? 0) === r));
    const stackCross = stacks.map(
      (stack) =>
        stack.reduce((sum, cell) => sum + crossOf(size.get(cell.id)!), 0) +
        Math.max(0, stack.length - 1) * gapCross,
    );
    const thickness = Math.max(0, ...stackCross) + PAD * 2;
    const frameCross = thickness + (band.lane ? titleCross : 0);
    if (band.lane) {
      own.push({ id: band.lane.id, ...place(0, laneCross, extentAlong, frameCross) });
    }
    stacks.forEach((stack, i) => {
      let cross = laneCross + PAD + (band.lane ? titleCross : 0);
      for (const cell of stack) {
        const s = size.get(cell.id)!;
        const centering = (colAlong[i] - alongOf(s)) / 2;
        own.push({
          id: cell.id,
          ...place(PAD + titleAlong + colStart[i] + centering, cross, alongOf(s), crossOf(s)),
        });
        cross += crossOf(s) + gapCross;
      }
    });
    laneCross += frameCross + (bi + 1 < bands.length ? laneGapAfter(bi) : 0);
  });
  const width = horizontal ? extentAlong : laneCross;
  const height = horizontal ? laneCross : extentAlong;

  if (direction === "RL") for (const box of own) box.x = width - box.x - box.w;
  if (direction === "BT") for (const box of own) box.y = height - box.y - box.h;

  const placed: Record<string, LaidBox> = {};
  for (const box of own) {
    placed[box.id] = box;
    const packed = inner[box.id];
    if (!packed) continue;
    for (const [id, within] of Object.entries(packed.boxes)) {
      placed[id] = { id, x: within.x + box.x + PAD, y: within.y + box.y + PAD + TITLE, w: within.w, h: within.h };
    }
  }
  return { w: width, h: height, boxes: placed };
}

/** Lay out a visible scene. Direction comes from the diagram header. */
export function layoutScene(diagram: CanvasDiagram, scene: VisibleScene): CanvasLayout {
  const hasLanes = scene.boxes.some((box) => box.parent === null && box.kind === "group" && box.lane);
  const packed = hasLanes
    ? lanePack(scene, diagram.direction, diagram.order, degreesOf(scene))
    : pack(scene, null, diagram.direction, diagram.order, degreesOf(scene));
  const boxes: Record<string, LaidBox> = {};
  for (const [id, box] of Object.entries(packed.boxes)) {
    boxes[id] = { ...box, x: box.x + MARGIN, y: box.y + MARGIN };
  }
  let width = Math.max(320, packed.w + MARGIN * 2);
  let height = Math.max(180, packed.h + MARGIN * 2);

  const lanes = scene.boxes.filter((box) => box.parent === null && box.kind === "group" && box.lane && !box.closed);
  const routed = routeConnections(
    boxes,
    scene.connections,
    (index) => labelTextWidth(scene.connections[index].label),
    {
      open: new Set(lanes.map((lane) => lane.id)),
      titles: lanes.map((lane) => ({
        id: lane.id,
        x: boxes[lane.id].x,
        y: boxes[lane.id].y,
        w: Math.min(boxes[lane.id].w, lane.label.length * TITLE_CHAR_W + 20),
        h: TITLE,
      })),
    },
  );
  width = Math.max(width, routed.width + MARGIN);
  height = Math.max(height, routed.height + MARGIN);

  const connections: LaidConnection[] = [];
  scene.connections.forEach((edge, i) => {
    const route = routed.routes[i];
    if (!route) return;
    const labelW = labelTextWidth(edge.label);
    if (edge.label) {
      const rect = labelRect(route, labelW);
      width = Math.max(width, rect.x + rect.w + MARGIN);
      height = Math.max(height, rect.y + rect.h + MARGIN);
    }
    connections.push({
      ...edge,
      x1: route.x1,
      y1: route.y1,
      x2: route.x2,
      y2: route.y2,
      d: route.d,
      labelX: route.labelX,
      labelY: route.labelY,
      labelAnchor: route.labelAnchor,
      labelW,
      labelH: LABEL_H,
    });
  });
  return { width, height, boxes, connections };
}

