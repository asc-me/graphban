/** Line-stable edits for a diagram fence (GRPH-2708).

A visual edit rewrites the lines it means to change and copies every other line
through unchanged. Re-serialising the whole diagram would move node ids and
reformat lines the person did not touch.
*/

export type DiagramFamily = "flowchart" | "state" | "er" | "other";

export type FlowShape =
  | "rectangle"
  | "rounded"
  | "stadium"
  | "subroutine"
  | "cylinder"
  | "circle"
  | "diamond"
  | "hexagon"
  | "flag";

export const FLOW_SHAPES: readonly FlowShape[] = [
  "rectangle",
  "rounded",
  "stadium",
  "subroutine",
  "cylinder",
  "circle",
  "diamond",
  "hexagon",
  "flag",
];

export type StateShape = "plain" | "choice" | "fork" | "join";

export const STATE_SHAPES: readonly StateShape[] = ["plain", "choice", "fork", "join"];

const SHAPE_DELIM: Record<FlowShape, [string, string]> = {
  rectangle: ["[", "]"],
  rounded: ["(", ")"],
  stadium: ["([", "])"],
  subroutine: ["[[", "]]"],
  cylinder: ["[(", ")]"],
  circle: ["((", "))"],
  diamond: ["{", "}"],
  hexagon: ["{{", "}}"],
  flag: [">", "]"],
};

const SHAPE_OPENERS: readonly [FlowShape, string, string][] = [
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

const EDGE_OPS = ["-.->", "==>", "-->", "---"] as const;

export interface DiagramKind {
  family: DiagramFamily;
  /** First word of the diagram, so a note can name the type. */
  typeName: string;
}

export interface EditorNode {
  id: string;
  label: string;
  shape: string;
}

export interface EditorEdge {
  from: string;
  to: string;
}

export function diagramKind(body: string): DiagramKind {
  const first = body.split("\n").map((line) => line.trim()).find((line) => line !== "" && !line.startsWith("%%")) ?? "";
  const typeName = first.split(/\s+/)[0] ?? "";
  if (/^(?:flowchart|graph)\b/i.test(first)) return { family: "flowchart", typeName };
  if (/^stateDiagram(?:-v2)?\b/i.test(first)) return { family: "state", typeName };
  if (/^erDiagram\b/i.test(first)) return { family: "er", typeName };
  return { family: "other", typeName: typeName || "diagram" };
}

/** Splice one fence body. Every other byte of `source` — including other fences — stays. */
export function replaceDiagramFence(source: string, fenceIndex: number, nextBody: string): string {
  const lines = source.split("\n");
  let index = -1;
  let i = 0;
  while (i < lines.length) {
    if (!lines[i].startsWith("```")) {
      i++;
      continue;
    }
    index++;
    const open = i;
    i++;
    while (i < lines.length && !lines[i].startsWith("```")) i++;
    const close = i < lines.length ? i : lines.length;
    if (index === fenceIndex) {
      return lines.slice(0, open + 1).concat(nextBody.split("\n"), lines.slice(close)).join("\n");
    }
    if (i < lines.length) i++;
  }
  return source;
}

function contentIndent(lines: readonly string[]): string {
  for (const line of lines) {
    const match = /^(\s+)\S/.exec(line);
    if (match && !line.trim().startsWith("%%")) return match[1];
  }
  return "    ";
}

function freshId(used: ReadonlySet<string>, prefix: string): string {
  for (let n = 1; n < 10000; n++) {
    const id = `${prefix}${n}`;
    if (!used.has(id)) return id;
  }
  return `${prefix}${used.size + 1}`;
}

function readId(line: string, i: number): { id: string; end: number } | null {
  const match = /^[A-Za-z_][\w-]*/.exec(line.slice(i));
  if (!match) return null;
  return { id: match[0], end: i + match[0].length };
}

function parseShapeAt(line: string, i: number): { shape: FlowShape; label: string; end: number } | null {
  for (const [shape, open, close] of SHAPE_OPENERS) {
    if (!line.startsWith(open, i)) continue;
    const end = line.indexOf(close, i + open.length);
    if (end < 0) return null;
    return { shape, label: line.slice(i + open.length, end), end: end + close.length };
  }
  return null;
}

interface FlowDef {
  id: string;
  label: string;
  shape: FlowShape;
  line: number;
  span: [number, number] | null;
}

interface FlowLink {
  from: string;
  to: string;
  line: number;
  pure: boolean;
}

const OPAQUE = /^(?:classDef|class|style|linkStyle|click|subgraph|end|direction|accTitle|accDescr)\b/;

function scanFlowLine(line: string): { nodes: { id: string; shape: FlowShape | null; label: string; span: [number, number] | null }[]; edges: { from: string; to: string }[] } | null {
  const trimmed = line.trim();
  if (trimmed === "" || trimmed.startsWith("%%") || OPAQUE.test(trimmed)) return null;
  const nodes: { id: string; shape: FlowShape | null; label: string; span: [number, number] | null }[] = [];
  const edges: { from: string; to: string }[] = [];
  let lastId: string | null = null;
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
      if (line[i] === "|") {
        const end = line.indexOf("|", i + 1);
        if (end < 0) return null;
        i = end + 1;
        while (line[i] === " ") i++;
      }
      const target = readId(line, i);
      if (!target) return null;
      edges.push({ from: lastId, to: target.id });
      i = target.end;
      lastId = target.id;
      const shape = parseShapeAt(line, i);
      if (shape) {
        nodes.push({ id: target.id, shape: shape.shape, label: shape.label, span: [i, shape.end] });
        i = shape.end;
      } else {
        nodes.push({ id: target.id, shape: null, label: target.id, span: null });
      }
      continue;
    }
    const id = readId(line, i);
    if (!id) return null;
    i = id.end;
    lastId = id.id;
    const shape = parseShapeAt(line, i);
    if (shape) {
      nodes.push({ id: id.id, shape: shape.shape, label: shape.label, span: [i, shape.end] });
      i = shape.end;
    } else {
      nodes.push({ id: id.id, shape: null, label: id.id, span: null });
    }
  }
  if (nodes.length === 0 && edges.length === 0) return null;
  return { nodes, edges };
}

function parseFlow(body: string): { nodes: FlowDef[]; edges: FlowLink[] } {
  const lines = body.split("\n");
  const nodes: FlowDef[] = [];
  const edges: FlowLink[] = [];
  let headerSeen = false;
  lines.forEach((line, lineNo) => {
    if (!headerSeen && line.trim() !== "" && !line.trim().startsWith("%%")) {
      headerSeen = true;
      return;
    }
    const scan = scanFlowLine(line);
    if (!scan) return;
    const pure = scan.edges.length === 1 && scan.nodes.every((node) => node.span === null);
    for (const found of scan.nodes) {
      const existing = nodes.find((node) => node.id === found.id);
      const def: FlowDef = {
        id: found.id,
        label: found.label,
        shape: found.shape ?? "rectangle",
        line: found.span ? lineNo : -1,
        span: found.span,
      };
      if (!existing) nodes.push(def);
      else if (existing.span === null && found.span) {
        existing.label = found.label;
        existing.shape = found.shape ?? "rectangle";
        existing.line = lineNo;
        existing.span = found.span;
      }
    }
    for (const edge of scan.edges) edges.push({ ...edge, line: lineNo, pure });
  });
  return { nodes, edges };
}

function shapeWrap(shape: FlowShape, label: string): string {
  const [open, close] = SHAPE_DELIM[shape];
  return open + label + close;
}

function rewriteFlowShape(body: string, id: string, shape: FlowShape, label: string): string {
  const model = parseFlow(body);
  const node = model.nodes.find((item) => item.id === id);
  if (!node) return body;
  const lines = body.split("\n");
  const wrapped = shapeWrap(shape, label);
  if (node.span && node.line >= 0) {
    const [start, end] = node.span;
    const line = lines[node.line];
    lines[node.line] = line.slice(0, start) + wrapped + line.slice(end);
    return lines.join("\n");
  }
  lines.push(`${contentIndent(lines)}${id}${wrapped}`);
  return lines.join("\n");
}

export function flowNodes(body: string): EditorNode[] {
  return parseFlow(body).nodes.map((node) => ({ id: node.id, label: node.label, shape: node.shape }));
}

export function flowEdges(body: string): EditorEdge[] {
  return parseFlow(body).edges.map((edge) => ({ from: edge.from, to: edge.to }));
}

export function addFlowNode(body: string): string {
  const used = new Set(parseFlow(body).nodes.map((node) => node.id));
  const id = freshId(used, "N");
  const lines = body.split("\n");
  lines.push(`${contentIndent(lines)}${id}[New]`);
  return lines.join("\n");
}

export function renameFlowNode(body: string, id: string, label: string): string {
  const node = parseFlow(body).nodes.find((item) => item.id === id);
  if (!node) return body;
  return rewriteFlowShape(body, id, node.shape, label);
}

export function reshapeFlowNode(body: string, id: string, shape: string): string {
  if (!FLOW_SHAPES.includes(shape as FlowShape)) return body;
  const node = parseFlow(body).nodes.find((item) => item.id === id);
  if (!node) return body;
  return rewriteFlowShape(body, id, shape as FlowShape, node.label);
}

export function connectFlow(body: string, from: string, to: string): string {
  if (!from || !to) return body;
  const lines = body.split("\n");
  lines.push(`${contentIndent(lines)}${from} --> ${to}`);
  return lines.join("\n");
}

export function deleteFlowEdge(body: string, index: number): string {
  const edge = parseFlow(body).edges[index];
  if (!edge?.pure) return body;
  const lines = body.split("\n");
  lines.splice(edge.line, 1);
  return lines.join("\n");
}

const STATE_EDGE = /^(\s*)(\[\*\]|[A-Za-z_][\w]*)\s*-->\s*(\[\*\]|[A-Za-z_][\w]*)\s*(?::.*)?$/;
const STATE_ALIAS = /^(\s*)state\s+"([^"]*)"\s+as\s+([A-Za-z_][\w]*)\s*$/;
const STATE_STEREO = /^(\s*)state\s+([A-Za-z_][\w]*)\s+<<(\w+)>>\s*$/;

function isStateId(id: string): boolean {
  return id !== "[*]";
}

function parseState(body: string): { nodes: EditorNode[]; edges: { from: string; to: string; line: number }[] } {
  const lines = body.split("\n");
  const labels = new Map<string, string>();
  const shapes = new Map<string, StateShape>();
  const order: string[] = [];
  const edges: { from: string; to: string; line: number }[] = [];
  const seen = (id: string) => {
    if (!isStateId(id) || labels.has(id)) return;
    labels.set(id, id);
    shapes.set(id, "plain");
    order.push(id);
  };
  lines.forEach((line, lineNo) => {
    const alias = STATE_ALIAS.exec(line);
    if (alias) {
      seen(alias[3]);
      labels.set(alias[3], alias[2]);
      return;
    }
    const stereo = STATE_STEREO.exec(line);
    if (stereo && STATE_SHAPES.includes(stereo[3] as StateShape)) {
      seen(stereo[2]);
      shapes.set(stereo[2], stereo[3] as StateShape);
      return;
    }
    const edge = STATE_EDGE.exec(line);
    if (edge) {
      seen(edge[2]);
      seen(edge[3]);
      edges.push({ from: edge[2], to: edge[3], line: lineNo });
    }
  });
  return {
    nodes: order.map((id) => ({ id, label: labels.get(id) ?? id, shape: shapes.get(id) ?? "plain" })),
    edges,
  };
}

export function stateNodes(body: string): EditorNode[] {
  return parseState(body).nodes;
}

export function stateEdges(body: string): EditorEdge[] {
  return parseState(body).edges.map((edge) => ({ from: edge.from, to: edge.to }));
}

export function addStateNode(body: string): string {
  const used = new Set(parseState(body).nodes.map((node) => node.id));
  const id = freshId(used, "S");
  const lines = body.split("\n");
  lines.push(`${contentIndent(lines)}state "New" as ${id}`);
  return lines.join("\n");
}

export function renameStateNode(body: string, id: string, label: string): string {
  if (label.includes('"')) return body;
  const lines = body.split("\n");
  const index = lines.findIndex((line) => {
    const alias = STATE_ALIAS.exec(line);
    return alias?.[3] === id;
  });
  if (index >= 0) {
    lines[index] = lines[index].replace(/"([^"]*)"/, `"${label}"`);
    return lines.join("\n");
  }
  lines.push(`${contentIndent(lines)}state "${label}" as ${id}`);
  return lines.join("\n");
}

export function reshapeStateNode(body: string, id: string, shape: string): string {
  if (!STATE_SHAPES.includes(shape as StateShape)) return body;
  const lines = body.split("\n");
  const index = lines.findIndex((line) => STATE_STEREO.exec(line)?.[2] === id);
  if (shape === "plain") {
    if (index >= 0) lines.splice(index, 1);
    return lines.join("\n");
  }
  if (index >= 0) {
    lines[index] = lines[index].replace(/<<\w+>>/, `<<${shape}>>`);
    return lines.join("\n");
  }
  lines.push(`${contentIndent(lines)}state ${id} <<${shape}>>`);
  return lines.join("\n");
}

export function connectState(body: string, from: string, to: string): string {
  if (!from || !to) return body;
  const lines = body.split("\n");
  lines.push(`${contentIndent(lines)}${from} --> ${to}`);
  return lines.join("\n");
}

export function deleteStateEdge(body: string, index: number): string {
  const edge = parseState(body).edges[index];
  if (!edge) return body;
  const lines = body.split("\n");
  if (!STATE_EDGE.test(lines[edge.line] ?? "")) return body;
  lines.splice(edge.line, 1);
  return lines.join("\n");
}

const ER_REL = /^(\s*)([A-Za-z_][\w]*)\s+([|o{}]+--[|o{}]+)\s+([A-Za-z_][\w]*)\s*(?::.*)?$/;
const ER_BLOCK = /^(\s*)([A-Za-z_][\w]*)\s*\{\s*$/;

function parseEr(body: string): { nodes: EditorNode[]; edges: { from: string; to: string; line: number }[] } {
  const lines = body.split("\n");
  const order: string[] = [];
  const seen = new Set<string>();
  const edges: { from: string; to: string; line: number }[] = [];
  const add = (id: string) => {
    if (seen.has(id)) return;
    seen.add(id);
    order.push(id);
  };
  lines.forEach((line, lineNo) => {
    const rel = ER_REL.exec(line);
    if (rel) {
      add(rel[2]);
      add(rel[4]);
      edges.push({ from: rel[2], to: rel[4], line: lineNo });
      return;
    }
    const block = ER_BLOCK.exec(line);
    if (block) add(block[2]);
  });
  return { nodes: order.map((id) => ({ id, label: id, shape: "" })), edges };
}

export function erNodes(body: string): EditorNode[] {
  return parseEr(body).nodes;
}

export function erEdges(body: string): EditorEdge[] {
  return parseEr(body).edges.map((edge) => ({ from: edge.from, to: edge.to }));
}

export function addErNode(body: string): string {
  const used = new Set(parseEr(body).nodes.map((node) => node.id));
  const id = freshId(used, "E");
  const lines = body.split("\n");
  const indent = contentIndent(lines);
  lines.push(`${indent}${id} {`);
  lines.push(`${indent}}`);
  return lines.join("\n");
}

export function renameErNode(body: string, id: string, label: string): string {
  if (!/^[A-Za-z_][\w]*$/.test(label) || label === id) return body;
  const lines = body.split("\n");
  const token = new RegExp(`\\b${id}\\b`, "g");
  for (let i = 1; i < lines.length; i++) lines[i] = lines[i].replace(token, label);
  return lines.join("\n");
}

export function connectEr(body: string, from: string, to: string): string {
  if (!from || !to) return body;
  const lines = body.split("\n");
  lines.push(`${contentIndent(lines)}${from} ||--o{ ${to} : links`);
  return lines.join("\n");
}

export function deleteErEdge(body: string, index: number): string {
  const edge = parseEr(body).edges[index];
  if (!edge) return body;
  const lines = body.split("\n");
  if (!ER_REL.test(lines[edge.line] ?? "")) return body;
  lines.splice(edge.line, 1);
  return lines.join("\n");
}

/** Whether the visual editor can read every line. A line the scanner rejects is a failed parse.

Blanks, `%%` comments and opaque directives stay as written. So does the inside of an ER
entity block: `addErNode` writes the closing brace, and attribute lines are not structure
the editor rewrites. An unclosed block is a failed parse, as is any other line it cannot read.
*/
export function visualEditorParse(body: string): { ok: true } | { ok: false; reason: string } {
  const kind = diagramKind(body);
  if (kind.family === "other") {
    return { ok: false, reason: `${kind.typeName} is not supported by the visual editor. Edit the text instead.` };
  }
  if (firstUnparsedLine(body, kind.family) !== null) {
    return { ok: false, reason: `The visual editor could not parse this ${kind.typeName}. Edit the text instead.` };
  }
  return { ok: true };
}

function firstUnparsedLine(body: string, family: DiagramFamily): string | null {
  let headerSeen = false;
  let erOpen: string | null = null;
  for (const line of body.split("\n")) {
    const trimmed = line.trim();
    if (!headerSeen && trimmed !== "" && !trimmed.startsWith("%%")) {
      headerSeen = true;
      continue;
    }
    if (trimmed === "" || trimmed.startsWith("%%")) continue;
    if (family === "er" && erOpen !== null) {
      if (trimmed === "}") erOpen = null;
      continue;
    }
    const understood =
      family === "flowchart"
        ? OPAQUE.test(trimmed) || scanFlowLine(line) !== null
        : family === "state"
          ? STATE_ALIAS.test(line) || STATE_STEREO.test(line) || STATE_EDGE.test(line)
          : ER_REL.test(line) || ER_BLOCK.test(line);
    if (!understood) return line;
    if (family === "er" && ER_BLOCK.test(line)) erOpen = line;
  }
  return erOpen;
}

const SUBGRAPH_LINE = /^subgraph\s+(?:[A-Za-z_][\w-]*\s*(?:\[[^\]]*\])?|"[^"]*")\s*$/;

/**
 * Why the diagram canvas cannot read this Mermaid body, or null when it can (GRPH-3237).
 * A body the canvas cannot read is still drawn by Mermaid, with this reason beside it.
 * The `%%` lines are checked by the document service (`diagram_problems`), not here.
 */
export function canvasUnreadableReason(source: string): string | null {
  // Front matter (`---` … `---`) holds config, not the diagram: blank it so line numbers hold.
  const all = source.split("\n");
  const first = all.findIndex((line) => line.trim() !== "");
  if (first >= 0 && all[first].trim() === "---") {
    const close = all.findIndex((line, i) => i > first && line.trim() === "---");
    const stop = close < 0 ? all.length : close + 1;
    for (let i = first; i < stop; i++) all[i] = "";
  }
  const body = all.join("\n");
  const kind = diagramKind(body);
  if (kind.family === "other") return `the canvas does not read ${kind.typeName} diagrams yet`;
  if (kind.family !== "flowchart") return null;
  const lines = body.split("\n");
  let headerSeen = false;
  let depth = 0;
  for (let n = 0; n < lines.length; n++) {
    const text = lines[n].trim();
    if (text === "" || text.startsWith("%%")) continue;
    if (!headerSeen) {
      headerSeen = true;
      continue;
    }
    if (text === "end") {
      if (depth === 0) return `line ${n + 1} closes a group that was never opened`;
      depth--;
      continue;
    }
    if (/^subgraph\b/.test(text)) {
      if (!SUBGRAPH_LINE.test(text)) return `the canvas cannot read line ${n + 1}: ${text}`;
      depth++;
      continue;
    }
    if (OPAQUE.test(text)) continue;
    if (!scanFlowLine(text)) return `the canvas cannot read line ${n + 1}: ${text}`;
  }
  if (depth > 0) return "a group is not closed with end";
  return null;
}
