/** Read a flowchart the canvas can draw: boxes, connections and nested groups. */

export interface CanvasBox {
  id: string;
  label: string;
  group: string | null;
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
}

export interface CanvasDiagram {
  direction: "LR" | "RL" | "TD" | "BT";
  boxes: Record<string, CanvasBox>;
  connections: CanvasConnection[];
  groups: Record<string, CanvasGroup>;
}

const NAME = /^[A-Za-z_][\w-]*/;
const SUBGRAPH =
  /^subgraph\s+(?:([A-Za-z_][\w-]*)\s*(?:\[\s*"?(.*?)"?\s*\])?|"(.*)")\s*$/;
const GROUP_LINE = /^group\s+([A-Za-z_][\w-]*)\s*(?:"([^"]*)")?\s*:\s*(.*)$/;
const OPAQUE = /^(?:classDef|class|style|linkStyle|click|direction|accTitle|accDescr)\b/;
const EDGE_OPS = ["-.->", "==>", "-->", "---"] as const;
const SHAPE_OPENERS: readonly [string, string][] = [
  ["[[", "]]"],
  ["[(", ")]"],
  ["([", "])"],
  ["((", "))"],
  ["{{", "}}"],
  ["[", "]"],
  ["(", ")"],
  ["{", "}"],
  [">", "]"],
];

function stripQuotes(label: string): string {
  const text = label.trim();
  if (
    (text.startsWith('"') && text.endsWith('"')) ||
    (text.startsWith("'") && text.endsWith("'"))
  ) {
    return text.slice(1, -1);
  }
  return text;
}

function readId(line: string, i: number): { id: string; end: number } | null {
  const match = NAME.exec(line.slice(i));
  if (!match) return null;
  return { id: match[0], end: i + match[0].length };
}

function parseShapeAt(line: string, i: number): { label: string; end: number } | null {
  for (const [open, close] of SHAPE_OPENERS) {
    if (!line.startsWith(open, i)) continue;
    const end = line.indexOf(close, i + open.length);
    if (end < 0) return null;
    return { label: stripQuotes(line.slice(i + open.length, end)), end: end + close.length };
  }
  return null;
}

function scanFlowLine(
  line: string,
): { nodes: { id: string; label: string }[]; edges: { from: string; to: string; label: string }[] } | null {
  const trimmed = line.trim();
  if (trimmed === "" || trimmed.startsWith("%%") || OPAQUE.test(trimmed)) return null;
  const nodes: { id: string; label: string }[] = [];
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
        pendingLabel = line.slice(i + 1, end);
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
        nodes.push({ id: target.id, label: shape.label });
        i = shape.end;
      } else {
        nodes.push({ id: target.id, label: target.id });
      }
      continue;
    }
    const id = readId(line, i);
    if (!id) return null;
    i = id.end;
    lastId = id.id;
    const shape = parseShapeAt(line, i);
    if (shape) {
      nodes.push({ id: id.id, label: shape.label });
      i = shape.end;
    } else {
      nodes.push({ id: id.id, label: id.id });
    }
  }
  if (nodes.length === 0 && edges.length === 0) return null;
  return { nodes, edges };
}

function blankFrontMatter(source: string): string {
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

function addBox(diagram: CanvasDiagram, id: string, label: string, group: string | null): void {
  const existing = diagram.boxes[id];
  if (!existing) {
    diagram.boxes[id] = { id, label, group };
    if (group && diagram.groups[group] && !diagram.groups[group].members.includes(id)) {
      diagram.groups[group].members.push(id);
    }
    return;
  }
  if (existing.label === existing.id && label !== id) existing.label = label;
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
  };
  const stack: (string | null)[] = [];
  const pendingGroups: { group: CanvasGroup; members: string[] }[] = [];

  const parent = (): string | null => (stack.length ? stack[stack.length - 1] : null);

  for (let n = headerIndex + 1; n < lines.length; n++) {
    const raw = lines[n];
    const text = raw.trim();
    if (text === "") continue;
    if (text.startsWith("%%")) {
      const comment = text.slice(2).trim();
      const grouped = GROUP_LINE.exec(comment);
      if (!grouped) continue;
      const id = grouped[1];
      if (diagram.groups[id] || diagram.boxes[id]) continue;
      const members = grouped[3]
        .split(",")
        .map((part) => part.trim())
        .filter(Boolean);
      const group: CanvasGroup = {
        id,
        label: grouped[2] || id,
        parent: parent(),
        members: [],
      };
      diagram.groups[id] = group;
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
      const label = match[2] || match[3] || id;
      if (!diagram.groups[id]) {
        diagram.groups[id] = { id, label, parent: parent(), members: [] };
        const outer = parent();
        if (outer && !diagram.groups[outer].members.includes(id)) {
          diagram.groups[outer].members.push(id);
        }
      }
      stack.push(id);
      continue;
    }
    const scan = scanFlowLine(raw);
    if (!scan) continue;
    const here = parent();
    for (const node of scan.nodes) addBox(diagram, node.id, node.label, here);
    for (const edge of scan.edges) diagram.connections.push(edge);
  }

  for (const { group, members } of pendingGroups) {
    for (const member of members) {
      if (!group.members.includes(member)) group.members.push(member);
      if (diagram.groups[member] && diagram.groups[member].parent === null && member !== group.id) {
        diagram.groups[member].parent = group.id;
      } else if (diagram.boxes[member] && diagram.boxes[member].group === null) {
        diagram.boxes[member].group = group.id;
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
