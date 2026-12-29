/** Read a flowchart the canvas can draw: boxes, connections, nested groups and flows. */

/** The Mermaid shapes a box can keep. A decision is not a step, and a database is not a service. */
export type CanvasShape =
  | "rectangle"
  | "rounded"
  | "stadium"
  | "subroutine"
  | "cylinder"
  | "circle"
  | "diamond"
  | "hexagon"
  | "flag";

export interface CanvasBox {
  id: string;
  label: string;
  group: string | null;
  shape: CanvasShape;
}

export interface CanvasConnection {
  from: string;
  to: string;
  label: string;
}

export interface CanvasGroup {
  id: string;
  label: string;
  parent: string | null;
  members: string[];
  /** A lane is a role's band in a logic flow, laid out beside the other lanes. */
  lane: boolean;
}

export interface CanvasStep {
  number: number;
  from: string;
  to: string;
  text: string;
  kind: string | null;
}

export interface CanvasFlow {
  name: string;
  steps: CanvasStep[];
}

export interface CanvasDiagram {
  direction: "LR" | "RL" | "TD" | "BT";
  boxes: Record<string, CanvasBox>;
  connections: CanvasConnection[];
  groups: Record<string, CanvasGroup>;
  flows: CanvasFlow[];
  /** First appearance of each box and group, in the order the text names them. */
  order: string[];
}

const NAME = /^[A-Za-z_][\w-]*/;
const SUBGRAPH =
  /^subgraph\s+(?:([A-Za-z_][\w-]*)\s*(?:\[\s*"?(.*?)"?\s*\])?|"(.*)")\s*$/;
const GROUP_LINE = /^group\s+([A-Za-z_][\w-]*)\s*(?:"([^"]*)")?\s*:\s*(.*)$/;
const LANE_LINE = /^lane\s+([A-Za-z_][\w-]*)\s*(?:"([^"]*)")?\s*:\s*(.*)$/;
const FLOW_LINE = /^flow\s+"([^"]+)"\s*$/;
const STEP_LINE =
  /^(\d+)\.\s*(?:\((\w+)\)\s*)?([A-Za-z_][\w-]*)\s*>\s*([A-Za-z_][\w-]*)\s*:\s*(\S.*)$/;
const OPAQUE = /^(?:classDef|class|style|linkStyle|click|direction|accTitle|accDescr)\b/;
const EDGE_OPS = ["-.->", "==>", "-->", "---"] as const;
const SHAPE_OPENERS: readonly [CanvasShape, string, string][] = [
  ["subroutine", "[[", "]]"],
  ["cylinder", "[(", ")]"],
  ["stadium", "([", "])"],
  ["circle", "((", "))"],
  ["hexagon", "{{", "}}"],
  ["rectangle", "[", "]"],
  ["rounded", "(", ")"],
  ["diamond", "{", "}"],
  ["flag", ">", "]"],
];

/** A label is drawn as text, so a Mermaid line break in it reads as a space. */
function plainLabel(label: string): string {
  return label.replace(/\s*<br\s*\/?>\s*/gi, " ");
}

function stripQuotes(label: string): string {
  const text = label.trim();
  const unquoted =
    (text.startsWith('"') && text.endsWith('"')) ||
    (text.startsWith("'") && text.endsWith("'"))
      ? text.slice(1, -1)
      : text;
  return plainLabel(unquoted).replace(/#quot;/g, '"');
}

function readId(line: string, i: number): { id: string; end: number } | null {
  const match = NAME.exec(line.slice(i));
  if (!match) return null;
  return { id: match[0], end: i + match[0].length };
}

function parseShapeAt(line: string, i: number): { shape: CanvasShape; label: string; end: number } | null {
  for (const [shape, open, close] of SHAPE_OPENERS) {
    if (!line.startsWith(open, i)) continue;
    let start = i + open.length;
    if (line[start] === '"') {
      const quote = line.indexOf('"', start + 1);
      if (quote < 0) return null;
      start = quote + 1;
    }
    const end = line.indexOf(close, start);
    if (end < 0) return null;
    return { shape, label: stripQuotes(line.slice(i + open.length, end)), end: end + close.length };
  }
  return null;
}

function scanFlowLine(
  line: string,
): {
  nodes: { id: string; label: string; shape: CanvasShape; defined: boolean }[];
  edges: { from: string; to: string; label: string }[];
} | null {
  const trimmed = line.trim();
  if (trimmed === "" || trimmed.startsWith("%%") || OPAQUE.test(trimmed)) return null;
  const nodes: { id: string; label: string; shape: CanvasShape; defined: boolean }[] = [];
  const edges: { from: string; to: string; label: string }[] = [];
  let lastId: string | null = null;
  let pendingLabel = "";
  let i = 0;
  while (i < line.length) {
    if (line[i] === " " || line[i] === "\t") {
      i++;
      continue;
    }
    const op = EDGE_OPS.find((candidate) => line.startsWith(candidate, i));
    if (op) {
      if (!lastId) return null;
      i += op.length;
      while (line[i] === " ") i++;
      pendingLabel = "";
      if (line[i] === "|") {
        const end = line.indexOf("|", i + 1);
        if (end < 0) return null;
        pendingLabel = plainLabel(line.slice(i + 1, end).trim());
        i = end + 1;
        while (line[i] === " ") i++;
      }
      const target = readId(line, i);
      if (!target) return null;
      edges.push({ from: lastId, to: target.id, label: pendingLabel });
      i = target.end;
      lastId = target.id;
      const shape = parseShapeAt(line, i);
      if (shape) {
        nodes.push({ id: target.id, label: shape.label, shape: shape.shape, defined: true });
        i = shape.end;
      } else {
        nodes.push({ id: target.id, label: target.id, shape: "rectangle", defined: false });
      }
      continue;
    }
    const id = readId(line, i);
    if (!id) return null;
    i = id.end;
    lastId = id.id;
    const shape = parseShapeAt(line, i);
    if (shape) {
      nodes.push({ id: id.id, label: shape.label, shape: shape.shape, defined: true });
      i = shape.end;
    } else {
      nodes.push({ id: id.id, label: id.id, shape: "rectangle", defined: false });
    }
  }
  if (nodes.length === 0 && edges.length === 0) return null;
  return { nodes, edges };
}

export function blankFrontMatter(source: string): string {
  const all = source.split("\n");
  const first = all.findIndex((line) => line.trim() !== "");
  if (first >= 0 && all[first].trim() === "---") {
    const close = all.findIndex((line, i) => i > first && line.trim() === "---");
    const stop = close < 0 ? all.length : close + 1;
    for (let i = first; i < stop; i++) all[i] = "";
  }
  return all.join("\n");
}

function directionOf(header: string): CanvasDiagram["direction"] {
  const word = header.trim().split(/\s+/)[1]?.toUpperCase() ?? "TD";
  if (word === "LR" || word === "RL" || word === "BT") return word;
  return "TD";
}

/** True when `inner` is `outer`, or sits somewhere inside it. */
function isWithin(diagram: CanvasDiagram, inner: string, outer: string): boolean {
  const seen = new Set<string>();
  let at: string | null = inner;
  while (at !== null && !seen.has(at)) {
    if (at === outer) return true;
    seen.add(at);
    at = diagram.groups[at]?.parent ?? null;
  }
  return false;
}

/** The group a box or a group sits in, or null at the top of the diagram. */
function containerOf(diagram: CanvasDiagram, id: string): string | null {
  return diagram.boxes[id]?.group ?? diagram.groups[id]?.parent ?? null;
}

/** Move a box or a group into `group`, out of wherever it was. */
function moveInto(diagram: CanvasDiagram, id: string, group: string): void {
  const from = containerOf(diagram, id);
  if (from === group) return;
  if (from !== null && diagram.groups[from]) {
    diagram.groups[from].members = diagram.groups[from].members.filter((member) => member !== id);
  }
  if (diagram.boxes[id]) diagram.boxes[id].group = group;
  else diagram.groups[id].parent = group;
  if (!diagram.groups[group].members.includes(id)) diagram.groups[group].members.push(id);
}

/**
 * A subgraph names a box or a group that exists already. As in Mermaid, it joins the
 * subgraph when it was at the top of the diagram, or in a subgraph that is still open
 * around this one. One that an earlier, closed subgraph holds stays there. A group never
 * moves into itself or into a group inside it.
 */
function mentionInside(diagram: CanvasDiagram, id: string, here: string | null): void {
  if (here === null || !diagram.groups[here]) return;
  if (diagram.groups[id] && isWithin(diagram, here, id)) return;
  const from = containerOf(diagram, id);
  if (from === here) return;
  if (from === null || isWithin(diagram, here, from)) moveInto(diagram, id, here);
}

function addBox(
  diagram: CanvasDiagram,
  id: string,
  label: string,
  group: string | null,
  shape: CanvasShape,
  defined: boolean,
  definedIds: Set<string>,
): void {
  // A name that is a group stays a group: a connection to it ends at the group.
  if (diagram.groups[id]) {
    mentionInside(diagram, id, group);
    return;
  }
  const existing = diagram.boxes[id];
  if (!existing) {
    diagram.boxes[id] = { id, label, group: null, shape };
    if (defined) definedIds.add(id);
    if (group !== null && diagram.groups[group]) moveInto(diagram, id, group);
    return;
  }
  // A bare mention carries no shape. The first written definition gives the box its
  // label and its shape, even when that label equals the id; a later bare mention
  // takes neither away. Tracking the definition separately from label equality is
  // what keeps `db[(db)]` a cylinder after `a --> db`.
  if (defined && !definedIds.has(id)) {
    existing.label = label;
    existing.shape = shape;
    definedIds.add(id);
  }
  mentionInside(diagram, id, group);
}

/** Parse a flowchart body. Returns null when the first line is not a flowchart. */
export function readCanvasDiagram(source: string): CanvasDiagram | null {
  const body = blankFrontMatter(source);
  const lines = body.split("\n");
  const headerIndex = lines.findIndex((line) => line.trim() !== "" && !line.trim().startsWith("%%"));
  if (headerIndex < 0) return null;
  const header = lines[headerIndex].trim();
  if (!/^(?:flowchart|graph)\b/i.test(header)) return null;

  const diagram: CanvasDiagram = {
    direction: directionOf(header),
    boxes: {},
    connections: [],
    groups: {},
    flows: [],
    order: [],
  };
  const note = (id: string) => {
    if (!diagram.order.includes(id)) diagram.order.push(id);
  };
  const stack: (string | null)[] = [];
  const pendingGroups: { group: CanvasGroup; members: string[] }[] = [];
  const definedIds = new Set<string>();
  let currentFlow: CanvasFlow | null = null;

  const parent = (): string | null => (stack.length ? stack[stack.length - 1] : null);

  for (let n = headerIndex + 1; n < lines.length; n++) {
    const raw = lines[n];
    const text = raw.trim();
    if (text === "") continue;
    if (text.startsWith("%%")) {
      const comment = text.slice(2).trim();
      const started = FLOW_LINE.exec(comment);
      if (started) {
        currentFlow = { name: started[1], steps: [] };
        diagram.flows.push(currentFlow);
        continue;
      }
      const stepped = STEP_LINE.exec(comment);
      if (stepped) {
        if (currentFlow) {
          currentFlow.steps.push({
            number: Number(stepped[1]),
            kind: stepped[2] ?? null,
            from: stepped[3],
            to: stepped[4],
            text: stepped[5].trim(),
          });
        }
        continue;
      }
      const grouped = GROUP_LINE.exec(comment);
      const laned = grouped ? null : LANE_LINE.exec(comment);
      const declared = grouped ?? laned;
      if (!declared) continue;
      const id = declared[1];
      if (diagram.groups[id] || diagram.boxes[id]) continue;
      const members = declared[3]
        .split(",")
        .map((part) => part.trim())
        .filter(Boolean);
      const group: CanvasGroup = {
        id,
        label: declared[2] || id,
        parent: null,
        members: [],
        lane: laned !== null,
      };
      diagram.groups[id] = group;
      note(id);
      pendingGroups.push({ group, members });
      continue;
    }
    if (text === "end") {
      stack.pop();
      continue;
    }
    if (/^subgraph\b/.test(text)) {
      const match = SUBGRAPH.exec(text);
      if (!match) {
        stack.push(null);
        continue;
      }
      const id = match[1] || match[3];
      const label = plainLabel(match[2] || match[3] || id);
      const outer = parent();
      if (!diagram.groups[id]) {
        // A connection above can name the group before this line opens it.
        const early = diagram.boxes[id];
        if (early) {
          if (early.group !== null && diagram.groups[early.group]) {
            const held = diagram.groups[early.group];
            held.members = held.members.filter((member) => member !== id);
          }
          delete diagram.boxes[id];
        }
        diagram.groups[id] = { id, label, parent: null, members: [], lane: false };
        note(id);
        if (outer !== null && diagram.groups[outer]) moveInto(diagram, id, outer);
      } else {
        mentionInside(diagram, id, outer);
      }
      stack.push(id);
      continue;
    }
    const scan = scanFlowLine(raw);
    if (!scan) continue;
    const here = parent();
    for (const node of scan.nodes) {
      addBox(diagram, node.id, node.label, here, node.shape, node.defined, definedIds);
      note(node.id);
    }
    for (const edge of scan.edges) diagram.connections.push(edge);
  }

  // A `%% group` line takes what no subgraph holds. A member is in one group only, so it
  // is drawn once, and a group never ends up inside itself.
  for (const { group, members } of pendingGroups) {
    for (const member of members) {
      if (member === group.id) continue;
      const inner = diagram.groups[member];
      if (inner) {
        if (inner.parent === null && !isWithin(diagram, group.id, member)) {
          moveInto(diagram, member, group.id);
        }
      } else if (diagram.boxes[member] && diagram.boxes[member].group === null) {
        moveInto(diagram, member, group.id);
      }
    }
  }
  return diagram;
}

/** Direct children of a group, or of the diagram when `groupId` is null. */
export function childrenOf(diagram: CanvasDiagram, groupId: string | null): string[] {
  if (groupId === null) {
    const nested = new Set(
      Object.values(diagram.groups)
        .filter((group) => group.parent !== null)
        .map((group) => group.id),
    );
    const boxed = new Set(
      Object.values(diagram.boxes)
        .filter((box) => box.group !== null)
        .map((box) => box.id),
    );
    const ids = [
      ...Object.keys(diagram.groups).filter((id) => !nested.has(id)),
      ...Object.keys(diagram.boxes).filter((id) => !boxed.has(id)),
    ];
    return ids.sort();
  }
  return [...diagram.groups[groupId].members].sort();
}

/** Leaf boxes inside a group, including nested groups. */
export function boxesInside(diagram: CanvasDiagram, groupId: string): string[] {
  const out: string[] = [];
  const walk = (id: string) => {
    const group = diagram.groups[id];
    if (!group) {
      if (diagram.boxes[id]) out.push(id);
      return;
    }
    for (const member of group.members) walk(member);
  };
  walk(groupId);
  return out;
}
