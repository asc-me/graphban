/** Compare two canvas diagrams by boxes and connections. Positions and direction are not a change. */

import type { CanvasDiagram } from "./read";

export interface ChangedBox {
  id: string;
  label: string;
  kind: "new" | "gone" | "changed";
}

export interface ChangedConnection {
  from: string;
  to: string;
  label: string;
  kind: "new" | "gone";
}

export interface CanvasChange {
  boxes: ChangedBox[];
  connections: ChangedConnection[];
}

interface NamedBox {
  id: string;
  label: string;
  group: string | null;
}

function namedBoxes(diagram: CanvasDiagram): Map<string, NamedBox> {
  const out = new Map<string, NamedBox>();
  for (const box of Object.values(diagram.boxes)) {
    out.set(box.id, { id: box.id, label: box.label, group: box.group });
  }
  for (const group of Object.values(diagram.groups)) {
    out.set(group.id, { id: group.id, label: group.label, group: group.parent });
  }
  return out;
}

function connectionKey(from: string, to: string, label: string): string {
  return `${from}\0${to}\0${label}`;
}

function connectionBag(diagram: CanvasDiagram): Map<string, { from: string; to: string; label: string; n: number }> {
  const out = new Map<string, { from: string; to: string; label: string; n: number }>();
  for (const edge of diagram.connections) {
    const key = connectionKey(edge.from, edge.to, edge.label);
    const held = out.get(key);
    if (held) held.n += 1;
    else out.set(key, { from: edge.from, to: edge.to, label: edge.label, n: 1 });
  }
  return out;
}

function byId(a: { id: string }, b: { id: string }): number {
  return a.id.localeCompare(b.id);
}

function byEdge(a: ChangedConnection, b: ChangedConnection): number {
  return a.from.localeCompare(b.from) || a.to.localeCompare(b.to) || a.label.localeCompare(b.label);
}

/** Boxes and connections that differ. Layout, direction and positions are ignored. */
export function compareCanvas(before: CanvasDiagram, after: CanvasDiagram): CanvasChange {
  const left = namedBoxes(before);
  const right = namedBoxes(after);
  const boxes: ChangedBox[] = [];
  for (const [id, box] of right) {
    const prior = left.get(id);
    if (!prior) boxes.push({ id, label: box.label, kind: "new" });
    else if (prior.label !== box.label || prior.group !== box.group) {
      boxes.push({ id, label: box.label, kind: "changed" });
    }
  }
  for (const [id, box] of left) {
    if (!right.has(id)) boxes.push({ id, label: box.label, kind: "gone" });
  }
  boxes.sort(byId);

  const beforeEdges = connectionBag(before);
  const afterEdges = connectionBag(after);
  const connections: ChangedConnection[] = [];
  const keys = new Set([...beforeEdges.keys(), ...afterEdges.keys()]);
  for (const key of keys) {
    const was = beforeEdges.get(key);
    const now = afterEdges.get(key);
    const from = (now ?? was)!;
    const delta = (now?.n ?? 0) - (was?.n ?? 0);
    const kind: ChangedConnection["kind"] = delta > 0 ? "new" : "gone";
    for (let i = 0; i < Math.abs(delta); i++) {
      connections.push({ from: from.from, to: from.to, label: from.label, kind });
    }
  }
  connections.sort(byEdge);
  return { boxes, connections };
}

/** True when the two diagrams have the same boxes and connections. */
export function canvasUnchanged(change: CanvasChange): boolean {
  return change.boxes.length === 0 && change.connections.length === 0;
}
