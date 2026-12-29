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
  lane: boolean;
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

/** Groups that hide `id` when they are closed, innermost first. */
export function groupsAround(diagram: CanvasDiagram, id: string): string[] {
  return ancestors(diagram, id);
}

/** The drawn node that stands for `id` when some groups are closed. */
export function representative(
  diagram: CanvasDiagram,
  id: string,
  closed: ReadonlySet<string>,
): string {
  // The outermost closed group around `id` is the one box a reader sees for it.
  let drawn = id;
  for (const group of ancestors(diagram, id)) {
    if (closed.has(group)) drawn = group;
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

/**
 * The connections a reader sees. Those that end at a closed group join into one per
 * neighbor, which keeps every label they carried. Between two boxes that are both drawn,
 * each connection in the text stays its own, as Mermaid draws it.
 */
export function joinConnections(
  diagram: CanvasDiagram,
  closed: ReadonlySet<string>,
): VisibleConnection[] {
  const out: VisibleConnection[] = [];
  const joined = new Map<string, { connection: VisibleConnection; labels: string[] }>();
  for (const edge of diagram.connections) {
    const from = representative(diagram, edge.from, closed);
    const to = representative(diagram, edge.to, closed);
    if (from === to) {
      // Both ends are inside one closed group: nothing to draw. A box the text connects
      // to itself is a loop on that box.
      if (edge.from === edge.to && from === edge.from) {
        out.push({ from, to, label: edge.label, joined: 1 });
      }
      continue;
    }
    if (!closed.has(from) && !closed.has(to)) {
      out.push({ from, to, label: edge.label, joined: 1 });
      continue;
    }
    const key = `${from}\0${to}`;
    const existing = joined.get(key);
    if (existing) {
      existing.connection.joined += 1;
      if (edge.label && !existing.labels.includes(edge.label)) {
        existing.labels.push(edge.label);
        existing.connection.label = existing.labels.join(" / ");
      }
      continue;
    }
    const connection = { from, to, label: edge.label, joined: 1 };
    joined.set(key, { connection, labels: edge.label ? [edge.label] : [] });
    out.push(connection);
  }
  return out;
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
        lane: group.lane,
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
      lane: false,
    });
  };
  for (const id of childrenOf(diagram, null)) visit(id);
  return { boxes, connections: joinConnections(diagram, closed) };
}
