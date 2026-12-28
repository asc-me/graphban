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
const BOX_H = 48;
const GROUP_BOX_H = 56;
const PAD = 16;
const TITLE = 22;
const GAP_X = 56;
const GAP_Y = 36;
const MARGIN = 24;

function sizeOf(box: VisibleBox): { w: number; h: number } {
  if (box.kind === "group" && box.closed) return { w: BOX_W, h: GROUP_BOX_H };
  return { w: BOX_W, h: BOX_H };
}

function childrenOfVisible(scene: VisibleScene, parent: string | null): VisibleBox[] {
  return scene.boxes.filter((box) => box.parent === parent).sort((a, b) => a.id.localeCompare(b.id));
}

function ranksOf(
  nodes: VisibleBox[],
  connections: VisibleConnection[],
): Map<string, number> {
  const ids = new Set(nodes.map((node) => node.id));
  const incoming = new Map<string, number>();
  const outgoing = new Map<string, string[]>();
  for (const id of ids) {
    incoming.set(id, 0);
    outgoing.set(id, []);
  }
  for (const edge of connections) {
    if (!ids.has(edge.from) || !ids.has(edge.to) || edge.from === edge.to) continue;
    outgoing.get(edge.from)!.push(edge.to);
    incoming.set(edge.to, (incoming.get(edge.to) ?? 0) + 1);
  }
  const rank = new Map<string, number>();
  const queue = [...ids].filter((id) => (incoming.get(id) ?? 0) === 0).sort();
  if (queue.length === 0) {
    for (const id of [...ids].sort()) queue.push(id);
  }
  for (const id of queue) rank.set(id, 0);
  const pending = new Map(incoming);
  while (queue.length) {
    const id = queue.shift()!;
    const nextRank = (rank.get(id) ?? 0) + 1;
    for (const to of (outgoing.get(id) ?? []).slice().sort()) {
      rank.set(to, Math.max(rank.get(to) ?? 0, nextRank));
      pending.set(to, (pending.get(to) ?? 1) - 1);
      if ((pending.get(to) ?? 0) <= 0 && !queue.includes(to)) queue.push(to);
    }
  }
  for (const id of ids) if (!rank.has(id)) rank.set(id, 0);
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
  horizontal: boolean,
): Packed {
  const kids = childrenOfVisible(scene, parent);
  const inner: Record<string, Packed> = {};
  for (const kid of kids) {
    if (kid.kind === "group" && !kid.closed) inner[kid.id] = pack(scene, kid.id, horizontal);
  }
  const rank = ranksOf(kids, scene.connections);
  const columns = new Map<number, VisibleBox[]>();
  for (const kid of kids) {
    const r = rank.get(kid.id) ?? 0;
    const list = columns.get(r) ?? [];
    list.push(kid);
    columns.set(r, list);
  }
  const ranks = [...columns.keys()].sort((a, b) => a - b);
  const placed: Record<string, LaidBox> = {};
  let cursor = 0;
  let cross = 0;
  for (const r of ranks) {
    const column = columns.get(r)!.sort((a, b) => a.id.localeCompare(b.id));
    let along = 0;
    let thick = 0;
    for (const kid of column) {
      const packed = inner[kid.id];
      const w = packed ? packed.w + PAD * 2 : sizeOf(kid).w;
      const h = packed ? packed.h + PAD * 2 + TITLE : sizeOf(kid).h;
      const x = horizontal ? cursor : along;
      const y = horizontal ? along : cursor;
      placed[kid.id] = { id: kid.id, x, y, w, h };
      if (packed) {
        for (const [id, box] of Object.entries(packed.boxes)) {
          placed[id] = {
            id,
            x: box.x + x + PAD,
            y: box.y + y + PAD + TITLE,
            w: box.w,
            h: box.h,
          };
        }
      }
      along += (horizontal ? h : w) + (horizontal ? GAP_Y : GAP_X);
      thick = Math.max(thick, horizontal ? w : h);
    }
    along = Math.max(0, along - (horizontal ? GAP_Y : GAP_X));
    cross = Math.max(cross, along);
    cursor += thick + (horizontal ? GAP_X : GAP_Y);
  }
  cursor = Math.max(0, cursor - (ranks.length ? (horizontal ? GAP_X : GAP_Y) : 0));
  return {
    w: horizontal ? cursor : cross,
    h: horizontal ? cross : cursor,
    boxes: placed,
  };
}

function center(box: LaidBox): { x: number; y: number } {
  return { x: box.x + box.w / 2, y: box.y + box.h / 2 };
}

function edgePoint(from: LaidBox, to: LaidBox): { x1: number; y1: number; x2: number; y2: number } {
  const a = center(from);
  const b = center(to);
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const clip = (box: LaidBox, towardX: number, towardY: number) => {
    const cx = box.x + box.w / 2;
    const cy = box.y + box.h / 2;
    const hw = box.w / 2;
    const hh = box.h / 2;
    const sx = towardX === 0 ? Infinity : hw / Math.abs(towardX);
    const sy = towardY === 0 ? Infinity : hh / Math.abs(towardY);
    const s = Math.min(sx, sy);
    return { x: cx + towardX * s, y: cy + towardY * s };
  };
  const start = clip(from, dx, dy);
  const end = clip(to, -dx, -dy);
  return { x1: start.x, y1: start.y, x2: end.x, y2: end.y };
}

/** Lay out a visible scene. Direction comes from the diagram header. */
export function layoutScene(diagram: CanvasDiagram, scene: VisibleScene): CanvasLayout {
  const horizontal = diagram.direction === "LR" || diagram.direction === "RL";
  const packed = pack(scene, null, horizontal);
  const boxes: Record<string, LaidBox> = {};
  for (const [id, box] of Object.entries(packed.boxes)) {
    boxes[id] = { ...box, x: box.x + MARGIN, y: box.y + MARGIN };
  }
  const connections: LaidConnection[] = [];
  for (const edge of scene.connections) {
    const from = boxes[edge.from];
    const to = boxes[edge.to];
    if (!from || !to) continue;
    connections.push({ ...edge, ...edgePoint(from, to) });
  }
  return {
    width: Math.max(320, packed.w + MARGIN * 2),
    height: Math.max(180, packed.h + MARGIN * 2),
    boxes,
    connections,
  };
}
