/** Deterministic layout of the visible canvas: same text and closed groups, same picture. */

import type { CanvasDiagram } from "./read";
import type { VisibleBox, VisibleConnection, VisibleScene } from "./collapse";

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
/** Rough width of one character: 12px in a box, 11px in a group title, 10px on a connection. */
const BOX_CHAR_W = 7;
const TITLE_CHAR_W = 6.5;
const LABEL_CHAR_W = 6;
/** Distance between two connections that join the same two boxes. */
const LANE = 14;
const LANE_SPREAD = 36;
const LOOP = 30;

/** Order by code unit, not by locale: every reader gets the same picture. */
function compareIds(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

function sizeOf(box: VisibleBox): { w: number; h: number } {
  const w = Math.min(BOX_MAX_W, Math.max(BOX_W, box.label.length * BOX_CHAR_W + 28));
  if (box.kind === "group" && box.closed) return { w, h: GROUP_BOX_H };
  return { w, h: BOX_H };
}

function childrenOfVisible(scene: VisibleScene, parent: string | null): VisibleBox[] {
  return scene.boxes.filter((box) => box.parent === parent).sort((a, b) => compareIds(a.id, b.id));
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
  const ids = nodes.map((node) => node.id).sort(compareIds);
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
): Packed {
  const horizontal = direction === "LR" || direction === "RL";
  const kids = childrenOfVisible(scene, parent);
  const inner: Record<string, Packed> = {};
  for (const kid of kids) {
    if (kid.kind === "group" && !kid.closed) inner[kid.id] = pack(scene, kid.id, direction);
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
  for (const edge of lifted) longest = Math.max(longest, edge.label.length);
  const gapX = Math.max(GAP_X, longest ? longest * LABEL_CHAR_W + 24 : 0);
  const gapAlong = horizontal ? GAP_Y : gapX;
  const gapAcross = horizontal ? gapX : GAP_Y;

  const ranks = [...columns.keys()].sort((a, b) => a - b);
  const own: LaidBox[] = [];
  let cursor = 0;
  let cross = 0;
  for (const r of ranks) {
    const column = columns.get(r)!.sort((a, b) => compareIds(a.id, b.id));
    let along = 0;
    let thick = 0;
    for (const kid of column) {
      const packed = inner[kid.id];
      const title = Math.min(BOX_MAX_W, kid.label.length * TITLE_CHAR_W + 20);
      const w = packed ? Math.max(packed.w + PAD * 2, title) : sizeOf(kid).w;
      const h = packed ? packed.h + PAD * 2 + TITLE : sizeOf(kid).h;
      own.push({ id: kid.id, x: horizontal ? cursor : along, y: horizontal ? along : cursor, w, h });
      along += (horizontal ? h : w) + gapAlong;
      thick = Math.max(thick, horizontal ? w : h);
    }
    cross = Math.max(cross, along - gapAlong);
    cursor += thick + gapAcross;
  }
  cursor = Math.max(0, cursor - (ranks.length ? gapAcross : 0));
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

interface Point {
  x: number;
  y: number;
}

function center(box: LaidBox): Point {
  return { x: box.x + box.w / 2, y: box.y + box.h / 2 };
}

/** Where a line that leaves `from`, a point inside `box`, toward (dx, dy) crosses its border. */
function leave(box: LaidBox, from: Point, dx: number, dy: number): Point {
  const sx = dx === 0 ? Infinity : (dx > 0 ? box.x + box.w - from.x : from.x - box.x) / Math.abs(dx);
  const sy = dy === 0 ? Infinity : (dy > 0 ? box.y + box.h - from.y : from.y - box.y) / Math.abs(dy);
  const s = Math.min(sx, sy);
  if (!Number.isFinite(s)) return from;
  return { x: from.x + dx * s, y: from.y + dy * s };
}

/** A straight line between two boxes, moved `shift` to the side of the line between their centers. */
function straight(
  from: LaidBox,
  to: LaidBox,
  shift: number,
  flip: boolean,
): { start: Point; end: Point; side: number } {
  const a = center(from);
  const b = center(to);
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const length = Math.hypot(dx, dy);
  if (length === 0) return { start: a, end: b, side: 0 };
  // The side is measured the same way for a-->b and b-->a, so the two do not share a track.
  const side = flip ? -1 : 1;
  const nx = (-dy / length) * shift * side;
  const ny = (dx / length) * shift * side;
  const start = leave(from, { x: a.x + nx, y: a.y + ny }, dx, dy);
  const end = leave(to, { x: b.x + nx, y: b.y + ny }, -dx, -dy);
  return { start, end, side: nx };
}

function round(n: number): number {
  return Math.round(n * 100) / 100;
}

/** Lay out a visible scene. Direction comes from the diagram header. */
export function layoutScene(diagram: CanvasDiagram, scene: VisibleScene): CanvasLayout {
  const packed = pack(scene, null, diagram.direction);
  const boxes: Record<string, LaidBox> = {};
  for (const [id, box] of Object.entries(packed.boxes)) {
    boxes[id] = { ...box, x: box.x + MARGIN, y: box.y + MARGIN };
  }
  let width = Math.max(320, packed.w + MARGIN * 2);
  const height = Math.max(180, packed.h + MARGIN * 2);

  // Connections that join the same two boxes, in either direction, each get a track.
  const pairOf = (edge: VisibleConnection) =>
    compareIds(edge.from, edge.to) <= 0 ? `${edge.from}\0${edge.to}` : `${edge.to}\0${edge.from}`;
  const tracks = new Map<string, number>();
  for (const edge of scene.connections) {
    if (edge.from !== edge.to) tracks.set(pairOf(edge), (tracks.get(pairOf(edge)) ?? 0) + 1);
  }
  const used = new Map<string, number>();

  const connections: LaidConnection[] = [];
  for (const edge of scene.connections) {
    const from = boxes[edge.from];
    const to = boxes[edge.to];
    if (!from || !to) continue;
    if (edge.from === edge.to) {
      const x = from.x + from.w;
      const y = from.y + from.h / 2;
      width = Math.max(width, x + LOOP + MARGIN);
      connections.push({
        ...edge,
        x1: x,
        y1: y - 8,
        x2: x,
        y2: y + 8,
        d: `M ${round(x)} ${round(y - 8)} C ${round(x + LOOP)} ${round(y - 26)} ${round(x + LOOP)} ${round(y + 26)} ${round(x)} ${round(y + 8)}`,
        labelX: x + LOOP,
        labelY: y - 24,
        labelAnchor: "middle",
      });
      width = Math.max(width, x + LOOP + (edge.label.length * LABEL_CHAR_W) / 2 + MARGIN);
      continue;
    }
    const pair = pairOf(edge);
    const count = tracks.get(pair) ?? 1;
    const index = used.get(pair) ?? 0;
    used.set(pair, index + 1);
    const lane = count > 1 ? Math.min(LANE, LANE_SPREAD / (count - 1)) : 0;
    const shift = (index - (count - 1) / 2) * lane;
    const { start, end, side } = straight(from, to, shift, compareIds(edge.from, edge.to) > 0);
    // Labels of connections on neighboring tracks sit at different points along the line.
    const along = (index + 1) / (count + 1);
    const px = start.x + (end.x - start.x) * along;
    const py = start.y + (end.y - start.y) * along;
    // Across a flat line the label sits above it. A steep line would run through the
    // words, so there the label sits beside the line, away from the other tracks.
    const steep = Math.abs(end.y - start.y) > Math.abs(end.x - start.x);
    const labelAnchor = !steep ? "middle" : side < 0 ? "end" : "start";
    const labelX = !steep ? px : side < 0 ? px - 6 : px + 6;
    const reach = edge.label.length * LABEL_CHAR_W * (labelAnchor === "start" ? 1 : labelAnchor === "middle" ? 0.5 : 0);
    width = Math.max(width, labelX + reach + MARGIN);
    connections.push({
      ...edge,
      x1: start.x,
      y1: start.y,
      x2: end.x,
      y2: end.y,
      d: `M ${round(start.x)} ${round(start.y)} L ${round(end.x)} ${round(end.y)}`,
      labelX,
      labelY: steep ? py + 3 : py - 6,
      labelAnchor,
    });
  }
  return { width, height, boxes, connections };
}
