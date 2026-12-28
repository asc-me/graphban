/** Close groups into one box and join their connections, one per neighbor. */

import {
  boxesInside,
  childrenOf,
  type CanvasDiagram,
} from "./read";

export interface VisibleBox {
  id: string;
  label: string;
  kind: "box" | "group";
  closed: boolean;
  count: number;
  parent: string | null;
}

export interface VisibleConnection {
  from: string;
  to: string;
  label: string;
  joined: number;
}

export interface VisibleScene {
  boxes: VisibleBox[];
  connections: VisibleConnection[];
}

function ancestors(diagram: CanvasDiagram, id: string): string[] {
  const out: string[] = [];
  let group = diagram.boxes[id]?.group ?? diagram.groups[id]?.parent ?? null;
  const seen = new Set<string>();
  while (group && !seen.has(group)) {
    seen.add(group);
    out.push(group);
    group = diagram.groups[group]?.parent ?? null;
  }
  return out;
}

/** The drawn node that stands for `id` when some groups are closed. */
export function representative(
  diagram: CanvasDiagram,
  id: string,
  closed: ReadonlySet<string>,
): string {
  let drawn = id;
  for (const group of ancestors(diagram, id)) {
    if (closed.has(group)) drawn = group;
  }
  if (diagram.groups[id] && closed.has(id)) {
    for (const group of ancestors(diagram, id)) {
      if (closed.has(group)) return group;
    }
    return id;
  }
  return drawn;
}

function visibleParent(
  diagram: CanvasDiagram,
  id: string,
  closed: ReadonlySet<string>,
): string | null {
  const start = diagram.boxes[id]?.group ?? diagram.groups[id]?.parent ?? null;
  let group = start;
  while (group) {
    if (!closed.has(group) && representative(diagram, group, closed) === group) return group;
    group = diagram.groups[group]?.parent ?? null;
  }
  return null;
}

function isDrawn(diagram: CanvasDiagram, id: string, closed: ReadonlySet<string>): boolean {
  return representative(diagram, id, closed) === id;
}

/** Join connections that share a visible from-box and to-box. */
export function joinConnections(
  diagram: CanvasDiagram,
  closed: ReadonlySet<string>,
): VisibleConnection[] {
  const joined = new Map<string, VisibleConnection>();
  for (const edge of diagram.connections) {
    const from = representative(diagram, edge.from, closed);
    const to = representative(diagram, edge.to, closed);
    if (from === to) continue;
    const key = `${from}\0${to}`;
    const existing = joined.get(key);
    if (existing) {
      existing.joined += 1;
      if (!existing.label && edge.label) existing.label = edge.label;
      continue;
    }
    joined.set(key, { from, to, label: edge.label, joined: 1 });
  }
  return [...joined.values()];
}

/** Boxes and connections a reader sees for this set of closed groups. */
export function visibleScene(
  diagram: CanvasDiagram,
  closed: ReadonlySet<string>,
): VisibleScene {
  const boxes: VisibleBox[] = [];
  const visit = (id: string) => {
    if (!isDrawn(diagram, id, closed)) return;
    const group = diagram.groups[id];
    if (group) {
      const shut = closed.has(id);
      boxes.push({
        id,
        label: group.label,
        kind: "group",
        closed: shut,
        count: boxesInside(diagram, id).length,
        parent: visibleParent(diagram, id, closed),
      });
      if (!shut) {
        for (const child of childrenOf(diagram, id)) visit(child);
      }
      return;
    }
    const box = diagram.boxes[id];
    if (!box) return;
    boxes.push({
      id,
      label: box.label,
      kind: "box",
      closed: false,
      count: 1,
      parent: visibleParent(diagram, id, closed),
    });
  };
  for (const id of childrenOf(diagram, null)) visit(id);
  return { boxes, connections: joinConnections(diagram, closed) };
}
