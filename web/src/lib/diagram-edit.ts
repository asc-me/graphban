/** Line-stable edits for a diagram fence (GRPH-2708).

A visual edit rewrites the lines it means to change and copies every other line
through unchanged. Re-serialising the whole diagram would move node ids and
reformat lines the person did not touch.
*/

import { blankFrontMatter, readCanvasDiagram, type CanvasDiagram } from "@/lib/canvas/read";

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
    let start = i + open.length;
    if (line[start] === '"') {
      const quote = line.indexOf('"', start + 1);
      if (quote < 0) return null;
      start = quote + 1;
    }
    const end = line.indexOf(close, start);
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

/** A `%% flow`, `%% group` or `%% lane` line, as the document service reads one. */
const FLOW_OR_GROUP_LINE = /^[ \t]*%%[ \t]*(?:flow[ \t]+"[^"\n]+"[ \t]*$|(?:group|lane)[ \t]+[A-Za-z_][\w-]*[ \t]*(?:"[^"\n]*"[ \t]*)?:)/m;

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
  // GRPH-3369: only a flowchart reaches the canvas, so anywhere else these lines show nothing.
  const unshown = FLOW_OR_GROUP_LINE.test(body);
  if (kind.family === "other") {
    const why = `the canvas does not read ${kind.typeName} diagrams yet`;
    return unshown ? `${why}, so flows and groups are not shown` : why;
  }
  if (kind.family !== "flowchart") {
    return unshown ? `flows and groups are not shown for ${kind.typeName} diagrams` : null;
  }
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

// ---- editing on the canvas (GRPH-3250, PRD-157 "Editing on the canvas") ----
// A person adds, renames, connects, removes, groups and moves boxes on an idea or a
// draft. Each edit rewrites only the lines it means to change, so the text reads back
// to the picture it drew. A box that cannot be found leaves the text as it was.

function escapeRe(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function canvasLabel(label: string): string {
  return (label || "New").replace(/"/g, "#quot;").replace(/[\r\n]+/g, " ");
}

// A label of letters, digits, spaces and simple punctuation reads the same unquoted. Any
// other character can end the shape or the statement (`]`, `|`, `;`), so it is quoted.
const SIMPLE_LABEL = /^[A-Za-z0-9 .,!?'_:-]*$/;
// Words Mermaid reads as its own when they stand unquoted in a label.
const MERMAID_WORD = /\b(?:end|graph|subgraph|flowchart|style|default|class|classDef|click|linkStyle|direction)\b/i;

/** The label as it is written: quoted when it was quoted, or when it holds more than plain text. */
function canvasWrittenLabel(label: string, wasQuoted = false): string {
  const encoded = canvasLabel(label);
  if (wasQuoted || !SIMPLE_LABEL.test(encoded) || MERMAID_WORD.test(encoded)) return `"${encoded}"`;
  return encoded;
}

function subgraphOpenLine(lines: readonly string[], gid: string): number {
  const pat = new RegExp(`^subgraph\\s+(?:${escapeRe(gid)}\\b|"${escapeRe(gid)}")`);
  for (let i = 0; i < lines.length; i++) if (pat.test(lines[i].trim())) return i;
  return -1;
}

function subgraphEndLine(lines: readonly string[], openIdx: number): number {
  let depth = 0;
  for (let i = openIdx; i < lines.length; i++) {
    const text = lines[i].trim();
    if (/^subgraph\b/.test(text)) depth++;
    else if (text === "end") {
      depth--;
      if (depth === 0) return i;
    }
  }
  return -1;
}

/** True when `text` is only this box: a bare id, or the id plus its own shape. */
function isOwnDefinition(text: string, id: string): boolean {
  if (!text.startsWith(id)) return false;
  const next = text[id.length];
  if (next !== undefined && /[\w-]/.test(next)) return false;
  let i = id.length;
  while (text[i] === " " || text[i] === "\t") i++;
  if (i >= text.length) return true;
  const shape = parseShapeAt(text, i);
  if (!shape) return false;
  i = shape.end;
  while (text[i] === " " || text[i] === "\t") i++;
  if (text.startsWith(":::", i)) {
    const cls = /^[A-Za-z_][\w-]*/.exec(text.slice(i + 3));
    if (!cls) return false;
    i += 3 + cls[0].length;
    while (text[i] === " " || text[i] === "\t") i++;
  }
  return i >= text.length;
}

/** Remove `id` from a `%% group`/`%% lane` member list or a `class` node list; null drops the line. */
function stripMember(line: string, id: string): string | null {
  const indent = line.slice(0, line.length - line.trimStart().length);
  const text = line.trim();
  let m = /^class\s+(.+?)\s+(\S+)\s*$/.exec(text);
  if (m) {
    const kept = m[1].split(",").map((s) => s.trim()).filter((s) => s && s !== id);
    if (kept.length === 0) return null;
    return `${indent}class ${kept.join(",")} ${m[2]}`;
  }
  m = /^(%%\s*(?:group|lane)\s+\S+(?:\s+"[^"]*")?\s*:\s*)(.*)$/.exec(text);
  if (m) {
    const kept = m[2].split(",").map((s) => s.trim()).filter((s) => s && s !== id);
    if (kept.length === 0) return null;
    return indent + m[1] + kept.join(", ");
  }
  return line;
}

function appendToCommentGroup(lines: string[], gid: string, member: string): boolean {
  const pat = new RegExp(`^(\\s*%%\\s*(?:group|lane)\\s+${escapeRe(gid)}(?:\\s+"[^"]*")?\\s*:\\s*)(.*)$`);
  for (let i = 0; i < lines.length; i++) {
    const m = pat.exec(lines[i]);
    if (m) {
      lines[i] = m[1] + m[2].trimEnd() + `, ${member}`;
      return true;
    }
  }
  return false;
}

export function canvasAddBox(body: string, label = "New", group: string | null = null): string {
  const diagram = readCanvasDiagram(body);
  if (!diagram) return body;
  const used = new Set([...Object.keys(diagram.boxes), ...Object.keys(diagram.groups)]);
  const id = freshId(used, "N");
  const lines = body.split("\n");
  const indent = contentIndent(lines);
  const node = `${id}["${canvasLabel(label)}"]`;
  if (group === null) {
    lines.push(`${indent}${node}`);
    return lines.join("\n");
  }
  if (!diagram.groups[group]) return body;
  const openIdx = subgraphOpenLine(lines, group);
  if (openIdx >= 0) {
    const endIdx = subgraphEndLine(lines, openIdx);
    if (endIdx < 0) return body;
    lines.splice(endIdx, 0, `${indent}  ${node}`);
  } else {
    lines.push(`${indent}${node}`);
    appendToCommentGroup(lines, group, id);
  }
  return lines.join("\n");
}

/** Every line of the body that can hold a box or a connection, by index. */
function flowLineIndexes(lines: readonly string[]): number[] {
  const out: number[] = [];
  let headerSeen = false;
  for (let i = 0; i < lines.length; i++) {
    const text = lines[i].trim();
    if (text === "" || text.startsWith("%%")) continue;
    if (!headerSeen) {
      headerSeen = true;
      continue;
    }
    if (OPAQUE.test(text)) continue;
    out.push(i);
  }
  return out;
}

/**
 * Change the label a box shows. Every place that writes the label changes, so Mermaid and
 * the canvas show the same text. The shape stays as written, and so do the quotes. A label
 * that is the one shown already writes nothing.
 */
export function canvasRenameBox(body: string, id: string, label: string): string {
  const diagram = readCanvasDiagram(body);
  if (!diagram || !diagram.boxes[id]) return body;
  if (canvasLabel(label).replace(/#quot;/g, '"') === diagram.boxes[id].label) return body;
  const lines = body.split("\n");
  const scanned = blankFrontMatter(body).split("\n");
  let written = false;
  for (const i of flowLineIndexes(scanned)) {
    const scan = scanFlowLine(scanned[i]);
    if (!scan) continue;
    const sites = scan.nodes.filter((node) => node.id === id && node.span !== null && node.shape !== null);
    let line = lines[i];
    for (const site of [...sites].reverse()) {
      const [start, end] = site.span as [number, number];
      const raw = site.label.trim();
      const wasQuoted = raw.length >= 2 && raw.startsWith('"') && raw.endsWith('"');
      line = line.slice(0, start) + shapeWrap(site.shape as FlowShape, canvasWrittenLabel(label, wasQuoted)) + line.slice(end);
      written = true;
    }
    lines[i] = line;
  }
  if (!written) lines.push(`${contentIndent(lines)}${id}${shapeWrap("rectangle", canvasWrittenLabel(label))}`);
  return lines.join("\n");
}

export function canvasConnect(body: string, from: string, to: string): string {
  const diagram = readCanvasDiagram(body);
  if (!diagram || !from || !to) return body;
  const ends = [from, to];
  if (ends.some((end) => !diagram.boxes[end] && !diagram.groups[end])) return body;
  return connectFlow(body, from, to);
}

interface LeftOver {
  text: string;
  /** Set when the line is one box with no shape of its own: kept only if nothing else names it. */
  bare: string | null;
}

/**
 * What is left of a line without the box and the connections that touch it, as the lines
 * to write in its place. A box taken from the middle of a chain leaves each side on a line
 * of its own: two boxes with no connection between them are not a line Mermaid reads.
 */
function removeBoxFromLine(line: string, box: string): LeftOver[] {
  const trimmed = line.trim();
  const asWritten = [{ text: line, bare: null }];
  if (trimmed === "" || trimmed.startsWith("%%") || OPAQUE.test(trimmed)) return asWritten;
  const pieces: { kind: "node" | "link"; id?: string; text: string; shape?: boolean }[] = [];
  let i = 0;
  while (i < line.length) {
    if (line[i] === " " || line[i] === "\t") {
      i++;
      continue;
    }
    const op = EDGE_OPS.find((candidate) => line.startsWith(candidate, i));
    if (op) {
      let j = i + op.length;
      while (line[j] === " ") j++;
      let text = op;
      if (line[j] === "|") {
        const end = line.indexOf("|", j + 1);
        if (end < 0) return asWritten;
        text = op + line.slice(j, end + 1);
        j = end + 1;
        while (line[j] === " ") j++;
      }
      pieces.push({ kind: "link", text });
      i = j;
      continue;
    }
    const idMatch = /^[A-Za-z_][\w-]*/.exec(line.slice(i));
    if (!idMatch) return asWritten;
    const id = idMatch[0];
    let j = i + id.length;
    const shape = parseShapeAt(line, j);
    let nodeText = id;
    let hasShape = false;
    if (shape) {
      nodeText = line.slice(i, shape.end);
      hasShape = true;
      j = shape.end;
    }
    if (line.startsWith(":::", j)) {
      const cls = /^[A-Za-z_][\w-]*/.exec(line.slice(j + 3));
      if (cls) {
        nodeText = line.slice(i, j + 3 + cls[0].length);
        j += 3 + cls[0].length;
      }
    }
    pieces.push({ kind: "node", id, text: nodeText, shape: hasShape });
    i = j;
  }
  if (!pieces.some((p) => p.kind === "node" && p.id === box)) return asWritten;
  const indent = indentOf(line);
  const out: LeftOver[] = [];
  let run: string[] = [];
  let nodes = 0;
  let last = "";
  let pendingLink: string | null = null;
  const flush = () => {
    if (nodes === 1 && run[0] === last) out.push({ text: indent + run[0], bare: last });
    else if (nodes > 0) out.push({ text: indent + run.join(" "), bare: null });
    run = [];
    nodes = 0;
  };
  for (const piece of pieces) {
    if (piece.kind === "link") {
      pendingLink = piece.text;
      continue;
    }
    if (piece.id === box) {
      flush();
      pendingLink = null;
      continue;
    }
    if (nodes > 0 && pendingLink === null) flush();
    if (nodes > 0 && pendingLink !== null) run.push(pendingLink);
    run.push(piece.text);
    nodes++;
    last = piece.id ?? "";
    pendingLink = null;
  }
  flush();
  return out;
}

/**
 * Remove a box and the connections that touch it. Every other box stays, with its label,
 * shape and group, and every other connection stays as written. linkStyle numbers follow
 * the connections that are left; a style for a removed connection goes with it.
 */
export function canvasRemoveBox(body: string, id: string): string {
  const diagram = readCanvasDiagram(body);
  if (!diagram || !diagram.boxes[id]) return body;
  const lines = body.split("\n");
  const scanned = blankFrontMatter(body).split("\n");
  const flow = new Set(flowLineIndexes(scanned));
  const { inner } = readBlocks(scanned);
  const styleOrClick = new RegExp(`^(?:style|click)\\s+${escapeRe(id)}(?![\\w-])`);
  // The connections in the order Mermaid numbers them, and whether each one stays.
  const stays: boolean[] = [];
  const kept: (LeftOver & { flow: boolean; block: number })[] = [];
  lines.forEach((line, i) => {
    const text = scanned[i].trim();
    if (flow.has(i)) {
      for (const edge of scanFlowLine(scanned[i])?.edges ?? []) stays.push(edge.from !== id && edge.to !== id);
      for (const left of removeBoxFromLine(line, id)) kept.push({ ...left, flow: true, block: inner[i] });
      return;
    }
    if (/^%%\s*(?:group|lane)\b/.test(text) || /^class\s+/.test(text)) {
      const stripped = stripMember(line, id);
      if (stripped !== null) kept.push({ text: stripped, bare: null, flow: false, block: -1 });
      return;
    }
    if (styleOrClick.test(text)) return;
    kept.push({ text: line, bare: null, flow: false, block: -1 });
  });

  // A box that only this line named stays as a line of its own; one named elsewhere does not.
  const named = new Set<string>();
  // A bare line inside a subgraph is what holds its box there: it stays when no other line
  // in that subgraph names the box, even one the diagram names elsewhere.
  const inBlock = new Map<number, Set<string>>();
  const nameIn = (block: number, nid: string) => {
    const ids = inBlock.get(block) ?? new Set<string>();
    ids.add(nid);
    inBlock.set(block, ids);
  };
  for (const line of kept) {
    if (!line.flow || line.bare !== null) continue;
    for (const node of scanFlowLine(line.text)?.nodes ?? []) {
      named.add(node.id);
      nameIn(line.block, node.id);
    }
  }
  const numbers: number[] = [];
  let next = 0;
  for (const alive of stays) numbers.push(alive ? next++ : -1);
  const out: string[] = [];
  for (const line of kept) {
    if (line.bare !== null) {
      if (named.has(line.bare) && (line.block < 0 || inBlock.get(line.block)?.has(line.bare))) continue;
      named.add(line.bare);
      nameIn(line.block, line.bare);
    }
    const match = line.flow ? null : LINK_STYLE.exec(line.text);
    if (!match) {
      out.push(line.text);
      continue;
    }
    const left = match[2]
      .split(",")
      .map((n) => Number(n.trim()))
      .map((n) => (n < numbers.length ? numbers[n] : n))
      .filter((n) => n >= 0);
    if (left.length > 0) out.push(match[1] + left.join(",") + match[3]);
  }
  return out.join("\n");
}

export function canvasAddGroup(body: string, label: string, members: readonly string[] = []): string {
  const diagram = readCanvasDiagram(body);
  if (!diagram) return body;
  const used = new Set([...Object.keys(diagram.boxes), ...Object.keys(diagram.groups)]);
  const gid = freshId(used, "G");
  if (members.some((m) => !diagram.boxes[m] && !diagram.groups[m])) return body;
  const lines = body.split("\n");
  const indent = contentIndent(lines);
  lines.push(`${indent}subgraph ${gid}["${canvasLabel(label)}"]`);
  // A group that joins is named inside; a box is moved, so its connections stay whole.
  for (const member of members) if (diagram.groups[member]) lines.push(`${indent}  ${member}`);
  lines.push(`${indent}end`);
  let next = lines.join("\n");
  for (const member of members) if (diagram.boxes[member]) next = canvasMoveToGroup(next, member, gid);
  return next;
}

interface FlowBlock {
  id: string | null;
  open: number;
  end: number;
  /** Index of the block around this one, or -1 at the top of the diagram. */
  parent: number;
}

const SUBGRAPH_ID = /^subgraph\s+(?:([A-Za-z_][\w-]*)\s*(?:\[.*\])?|"(.*)")\s*$/;

/** The subgraph blocks of a body, and for each line the block it sits in directly (-1: none). */
function readBlocks(lines: readonly string[]): { blocks: FlowBlock[]; inner: number[] } {
  const blocks: FlowBlock[] = [];
  const inner: number[] = [];
  const stack: number[] = [];
  let headerSeen = false;
  for (let i = 0; i < lines.length; i++) {
    const text = lines[i].trim();
    inner.push(stack.length ? stack[stack.length - 1] : -1);
    if (text === "" || text.startsWith("%%")) continue;
    if (!headerSeen) {
      headerSeen = true;
      continue;
    }
    if (text === "end") {
      const closed = stack.pop();
      if (closed !== undefined) {
        blocks[closed].end = i;
        inner[i] = blocks[closed].parent;
      }
      continue;
    }
    if (/^subgraph\b/.test(text)) {
      const match = SUBGRAPH_ID.exec(text);
      blocks.push({ id: match ? match[1] || match[2] : null, open: i, end: -1, parent: inner[i] });
      stack.push(blocks.length - 1);
    }
  }
  return { blocks, inner };
}

function indentOf(line: string): string {
  return line.slice(0, line.length - line.trimStart().length);
}

/** The indent a new line inside a block takes: that of its first line, or one step in. */
function blockIndent(lines: readonly string[], block: FlowBlock): string {
  for (let i = block.open + 1; i < block.end; i++) {
    if (lines[i].trim() !== "") return indentOf(lines[i]);
  }
  return `${indentOf(lines[block.open])}  `;
}

const LINK_STYLE = /^(\s*linkStyle\s+)(\d+(?:\s*,\s*\d+)*)(.*)$/;

/**
 * The shape Mermaid draws each box with: where a box is written with a shape more than
 * once, the last one wins. Each is given as written, with its label.
 */
function drawnShapes(body: string): Map<string, string> {
  const lines = blankFrontMatter(body).split("\n");
  const drawn = new Map<string, string>();
  for (const i of flowLineIndexes(lines)) {
    for (const node of scanFlowLine(lines[i])?.nodes ?? []) {
      if (node.span) drawn.set(node.id, node.id + lines[i].slice(node.span[0], node.span[1]));
    }
  }
  return drawn;
}

/** True when the move changed the group of `id` and nothing else a reader sees. */
function onlyTheGroupChanged(before: CanvasDiagram, after: CanvasDiagram | null, id: string, group: string): boolean {
  if (!after) return false;
  const ids = Object.keys(before.boxes);
  if (ids.length !== Object.keys(after.boxes).length) return false;
  for (const box of ids) {
    const was = before.boxes[box];
    const now = after.boxes[box];
    if (!now || now.label !== was.label) return false;
    if (now.group !== (box === id ? group : was.group)) return false;
  }
  const key = (c: { from: string; to: string; label: string }) => `${c.from}\u0000${c.to}\u0000${c.label}`;
  const wasLinks = before.connections.map(key).sort();
  const nowLinks = after.connections.map(key).sort();
  if (wasLinks.length !== nowLinks.length || wasLinks.some((link, i) => link !== nowLinks[i])) return false;
  for (const gid of Object.keys(after.groups)) {
    const was = before.groups[gid];
    if (!was || was.parent !== after.groups[gid].parent || was.label !== after.groups[gid].label) return false;
  }
  // The one group that may go is a comment group the box was the last member of.
  for (const gid of Object.keys(before.groups)) {
    if (after.groups[gid]) continue;
    const members = before.groups[gid].members;
    if (members.length !== 1 || members[0] !== id) return false;
  }
  return true;
}

/**
 * Move one box into `group`. A line that names the box is never taken apart: its label,
 * its arrow and the shapes on it stay as written. Where the line would hold the box in
 * the group it leaves, the whole line moves out to just after that group, and each other
 * box on it keeps its own definition there. linkStyle numbers follow their connections.
 */
function moveBoxToGroup(body: string, diagram: CanvasDiagram, id: string, group: string): string {
  if (diagram.boxes[id].group === group) return body;
  const lines = body.split("\n");
  const scanned = blankFrontMatter(body).split("\n");
  const { blocks, inner } = readBlocks(scanned);
  if (blocks.some((block) => block.end < 0)) return body;
  const target = blocks.findIndex((block) => block.id === group);
  // A line directly in the target, or in a group around it, leaves the box in the target.
  const allowed = new Set<number>([-1]);
  for (let at = target; at >= 0; at = blocks[at].parent) allowed.add(at);
  const targetEnd = target >= 0 ? blocks[target].end : Number.POSITIVE_INFINITY;

  const scans = new Map<number, { nodes: { id: string; text: string }[]; links: number }>();
  for (const i of flowLineIndexes(scanned)) {
    const line = scanned[i];
    const scan = scanFlowLine(line);
    if (scan) {
      scans.set(i, {
        nodes: scan.nodes.map((node) => ({
          id: node.id,
          text: node.id + (node.span ? line.slice(node.span[0], node.span[1]) : ""),
        })),
        links: scan.edges.length,
      });
    } else if (isOwnDefinition(line.trim(), id)) {
      scans.set(i, { nodes: [{ id, text: line.trim() }], links: 0 });
    }
  }
  const mentions = [...scans.keys()].filter((i) => scans.get(i)!.nodes.some((node) => node.id === id));
  const ownDef = mentions.find((i) => isOwnDefinition(scanned[i].trim(), id));

  // What the target subgraph gains: the box's own line, or its definition as written.
  let moved = -1;
  let defText: string | null = null;
  if (target >= 0) {
    if (ownDef !== undefined) {
      if (inner[ownDef] !== target) {
        moved = ownDef;
        defText = lines[ownDef].trim();
      }
    } else if (!mentions.some((i) => inner[i] === target)) {
      const tokens = mentions.flatMap((i) => scans.get(i)!.nodes.filter((node) => node.id === id));
      defText = (tokens.find((node) => node.text !== id) ?? { text: id }).text;
    }
  }

  // The target already names the box on another line: the definition goes in first, so the
  // shape written first — the label the reader reports — stays the one it was.
  let insertAt = targetEnd;
  if (moved >= 0 && mentions.some((i) => i !== moved && inner[i] === target)) {
    insertAt = blocks[target].open + 1;
  }

  // The lines that would hold the box where it was: a group closed before the target's
  // definition is read takes the box first, as Mermaid does.
  const hoisted = mentions.filter((i) => i !== moved && !allowed.has(inner[i]) && i < targetEnd);
  const gone = new Set<number>(hoisted);
  if (moved >= 0) gone.add(moved);
  const replaced = new Map<number, string[]>();
  const after = new Map<number, { text: string; src: number }[]>();
  const stubbed = new Map<number, Set<string>>();
  for (const i of hoisted) {
    const block = inner[i];
    const seen = stubbed.get(block) ?? new Set<string>();
    stubbed.set(block, seen);
    const nodes = scans.get(i)!.nodes;
    const stubs: string[] = [];
    for (const node of nodes) {
      if (node.id === id || seen.has(node.id)) continue;
      const home = diagram.boxes[node.id]?.group ?? diagram.groups[node.id]?.parent ?? null;
      if (home !== blocks[block].id) continue;
      const namedElsewhere = [...scans.entries()].some(
        ([other, scan]) =>
          other !== i && !gone.has(other) && inner[other] === block && scan.nodes.some((n) => n.id === node.id),
      );
      if (namedElsewhere) continue;
      seen.add(node.id);
      const written = nodes.find((n) => n.id === node.id && n.text !== n.id) ?? node;
      stubs.push(indentOf(lines[i]) + written.text);
    }
    replaced.set(i, stubs);
    let outer = block;
    while (!allowed.has(blocks[outer].parent)) outer = blocks[outer].parent;
    const list = after.get(blocks[outer].end) ?? [];
    list.push({ text: indentOf(lines[blocks[outer].open]) + lines[i].trim(), src: i });
    after.set(blocks[outer].end, list);
  }

  let out: { text: string; src: number | null }[] = [];
  for (let i = 0; i < lines.length; i++) {
    if (i === insertAt && defText !== null) {
      out.push({ text: blockIndent(lines, blocks[target]) + defText, src: null });
    }
    if (replaced.has(i)) for (const stub of replaced.get(i)!) out.push({ text: stub, src: null });
    else if (i !== moved) out.push({ text: lines[i], src: i });
    for (const line of after.get(i) ?? []) out.push(line);
  }

  // `%% group` and `%% lane` lines: the box leaves every list but the target's.
  const targetList = new RegExp(`^\\s*%%\\s*(?:group|lane)\\s+${escapeRe(group)}(?![\\w-])`);
  out = out.flatMap((line) => {
    if (!/^\s*%%\s*(?:group|lane)\b/.test(line.text) || targetList.test(line.text)) return [line];
    const stripped = stripMember(line.text, id);
    return stripped === null ? [] : [{ text: stripped, src: line.src }];
  });
  if (target < 0) {
    const at = out.findIndex((line) => targetList.test(line.text));
    if (at < 0) return body;
    const list = /^\s*%%\s*(?:group|lane)\s+\S+(?:\s+"[^"]*")?\s*:(.*)$/.exec(out[at].text);
    const listed = (list ? list[1] : "").split(",").map((part) => part.trim());
    if (!listed.includes(id)) {
      const texts = out.map((line) => line.text);
      if (!appendToCommentGroup(texts, group, id)) return body;
      out[at] = { text: texts[at], src: out[at].src };
    }
  }

  // A connection keeps its linkStyle: when a line moved past another, the numbers follow.
  const renumber = new Map<number, number>();
  const firstLink = new Map<number, number>();
  let count = 0;
  for (let i = 0; i < lines.length; i++) {
    firstLink.set(i, count);
    count += scans.get(i)?.links ?? 0;
  }
  count = 0;
  let reordered = false;
  for (const line of out) {
    if (line.src === null) continue;
    const links = scans.get(line.src)?.links ?? 0;
    for (let k = 0; k < links; k++) {
      const was = firstLink.get(line.src)! + k;
      renumber.set(was, count + k);
      if (was !== count + k) reordered = true;
    }
    count += links;
  }
  // A linkStyle line that named connections above it still does: Mermaid refuses one that
  // comes before its connection, so it waits until that connection is written.
  const texts: string[] = [];
  let waiting: { text: string; last: number }[] = [];
  let written = 0;
  for (const line of out) {
    let text = line.text;
    const match = reordered && line.src !== null ? LINK_STYLE.exec(text) : null;
    if (match && line.src !== null) {
      const named = match[2].split(",").map((n) => Number(n.trim()));
      const numbers = named.map((n) => renumber.get(n) ?? n);
      text = match[1] + numbers.join(",") + match[3];
      const last = Math.max(...numbers);
      if (Math.max(...named) < firstLink.get(line.src)! && last >= written) {
        waiting.push({ text, last });
        continue;
      }
    }
    texts.push(text);
    written += line.src === null ? 0 : (scans.get(line.src)?.links ?? 0);
    const ready = waiting.filter((held) => held.last < written);
    if (ready.length > 0) {
      texts.push(...ready.map((held) => held.text));
      waiting = waiting.filter((held) => held.last >= written);
    }
  }
  texts.push(...waiting.map((held) => held.text));

  // A box written with two shapes is drawn with the last. Where the move changed which
  // one is last, the one that was drawn is written again below, where it names no group.
  const drawn = drawnShapes(body);
  const now = drawnShapes(texts.join("\n"));
  for (const [box, shape] of drawn) {
    if (now.get(box) !== shape) texts.push(contentIndent(lines) + shape);
  }

  const next = texts.join("\n");
  if (!onlyTheGroupChanged(diagram, readCanvasDiagram(next), id, group)) return body;
  const kept = drawnShapes(next);
  return [...drawn].every(([box, shape]) => kept.get(box) === shape) ? next : body;
}

function dropMember(lines: string[], id: string): string[] {
  const out: string[] = [];
  for (const line of lines) {
    if (/^\s*%%\s*(?:group|lane)\b/.test(line)) {
      const stripped = stripMember(line, id);
      if (stripped !== null) out.push(stripped);
    } else {
      out.push(line);
    }
  }
  return out;
}

function extractSubgraphBlock(lines: string[], gid: string): string[] | null {
  const openIdx = subgraphOpenLine(lines, gid);
  if (openIdx < 0) return null;
  const endIdx = subgraphEndLine(lines, openIdx);
  if (endIdx < 0) return null;
  return lines.splice(openIdx, endIdx - openIdx + 1);
}

export function canvasMoveToGroup(body: string, id: string, group: string): string {
  const diagram = readCanvasDiagram(body);
  if (!diagram) return body;
  if (!diagram.boxes[id] && !diagram.groups[id]) return body;
  if (!diagram.groups[group] || id === group) return body;
  if (diagram.groups[id]) {
    const seen = new Set<string>();
    let parent: string | null = diagram.groups[group].parent;
    while (parent !== null && !seen.has(parent)) {
      if (parent === id) return body;
      seen.add(parent);
      parent = diagram.groups[parent]?.parent ?? null;
    }
  }
  if (diagram.groups[id]) {
    let lines = body.split("\n");
    if (subgraphOpenLine(lines, group) < 0) return body;
    const block = extractSubgraphBlock(lines, id);
    if (!block) return body;
    lines = dropMember(lines, id);
    const openIdx = subgraphOpenLine(lines, group);
    const endIdx = subgraphEndLine(lines, openIdx);
    if (openIdx < 0 || endIdx < 0) return body;
    lines.splice(endIdx, 0, ...block);
    return lines.join("\n");
  }
  return moveBoxToGroup(body, diagram, id, group);
}

/** The box ids a mermaid block draws, for the Stack link picker (GRPH-3460). A plain read
 *  of `id[`, `id(`, `id{` and `id>` openers and the ends of `-->` lines. */
export function boxIds(text: string): string[] {
  const ids = new Set<string>();
  for (const line of text.split("\n")) {
    if (/^\s*(%%|subgraph|end\b|class|style|click|linkStyle|flowchart|graph)/.test(line)) continue;
    for (const m of line.matchAll(/(?:^|[\s&>|-])([A-Za-z_][\w-]*)\s*(?=[[({>]|-->|---|==>|$|\s*&)/g)) ids.add(m[1]);
  }
  return [...ids];
}

/** Add `%% stack <box>: <id>` to a block, replacing the box's own line when it has one. One
 *  box links to one id. Only called with a box and an id a person chose. */
export function addStackLink(text: string, box: string, id: string): string {
  const own = new RegExp(`^\\s*%%\\s*stack\\s+${box.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\s*:`);
  const lines = text.split("\n").filter((l) => !own.test(l));
  while (lines.length > 0 && lines[lines.length - 1] === "") lines.pop();
  lines.push(`%% stack ${box}: ${id}`);
  return lines.join("\n");
}


/** Replace the `%%` line that matches `own`, or append `line` when there is none. With a
 *  null `line` the matching line is removed (GRPH-3461). */
function setCommentLine(text: string, own: RegExp, line: string | null): string {
  const lines = text.split("\n").filter((l) => !own.test(l));
  while (lines.length > 0 && lines[lines.length - 1] === "") lines.pop();
  if (line !== null) lines.push(line);
  return lines.join("\n");
}

/** Mark a group as a trust boundary, or stop marking it: `%% boundary <group>`. */
export function setBoundary(text: string, group: string, on: boolean): string {
  return setCommentLine(text, new RegExp(`^\\s*%%\\s*boundary\\s+${escapeRe(group)}\\s*$`),
    on ? `%% boundary ${group}` : null);
}

/** Say what a store holds: `%% data <box>: personal, credentials`. An empty list removes it. */
export function setDataClasses(text: string, box: string, classes: string[]): string {
  return setCommentLine(text, new RegExp(`^\\s*%%\\s*data\\s+${escapeRe(box)}\\s*:`),
    classes.length ? `%% data ${box}: ${classes.join(", ")}` : null);
}

/** Label a connection: `%% link <a> > <b>: auth=session, transit=tls`. With neither value
 *  the line is removed. */
export function setLinkLabel(text: string, a: string, b: string,
                             label: { auth?: string; transit?: string },
                             opposite = false): string {
  // One connection between the boxes: a label written in either direction is its one label.
  // With both `a --> b` and `b --> a` drawn, each direction has its own line: touch only ours.
  const reverse = opposite ? "" : `|${escapeRe(b)}\\s*>\\s*${escapeRe(a)}`;
  const own = new RegExp(
    `^\\s*%%\\s*link\\s+(?:${escapeRe(a)}\\s*>\\s*${escapeRe(b)}${reverse})\\s*:`);
  const parts = [label.auth ? `auth=${label.auth}` : "", label.transit ? `transit=${label.transit}` : ""]
    .filter(Boolean);
  return setCommentLine(text, own, parts.length ? `%% link ${a} > ${b}: ${parts.join(", ")}` : null);
}

/** The boxes whose `%% stack` line names an infrastructure entry (`infra:...`) of the Stack
 *  map: the server counts each of them as a store. */
export function infraStoreBoxes(text: string, infraIds?: ReadonlySet<string>): Set<string> {
  const out = new Set<string>();
  for (const raw of text.split("\n")) {
    const m = /^\s*%%\s*stack\s+([A-Za-z_][\w-]*)\s*:\s*(\S+)/.exec(raw);
    if (!m) continue;
    // `infra:<id>`, or the bare id of an infrastructure entry of the project's map.
    if (/^infra:\S/.test(m[2]) || infraIds?.has(m[2])) out.add(m[1]);
  }
  return out;
}

/** The five data classes a `%% data` line may name (GRPH-3461). */
export const DATA_CLASSES = ["public", "internal", "personal", "credentials", "payment"] as const;
/** The auth values a `%% link` line may name. */
export const LINK_AUTH = ["none", "session", "token", "key", "mtls", "sso"] as const;
/** The transit values a `%% link` line may name. */
export const LINK_TRANSIT = ["tls", "ssh", "local", "none"] as const;

export type LinkLabel = { auth?: string; transit?: string };

export type SecurityLabels = {
  boundaries: Set<string>;
  data: Record<string, string[]>;
  links: Record<string, LinkLabel>;
};

/** Read the `%% boundary`, `%% data` and `%% link` lines the canvas draws (GRPH-3461).
 *  A line the backend would report as a problem is left out: the canvas shows what it can. */
export function readSecurityLabels(text: string): SecurityLabels {
  const boundaries = new Set<string>();
  const data: Record<string, string[]> = {};
  const links: Record<string, LinkLabel> = {};
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line.startsWith("%%")) continue;
    const comment = line.slice(2).trim();
    const boundary = /^boundary\s+([A-Za-z_][\w-]*)\s*$/.exec(comment);
    if (boundary) {
      boundaries.add(boundary[1]);
      continue;
    }
    const held = /^data\s+([A-Za-z_][\w-]*)\s*:\s*(\S.*)$/.exec(comment);
    if (held) {
      const classes = held[2].split(",").map((part) => part.trim()).filter(Boolean);
      if (classes.length && classes.every((name) => (DATA_CLASSES as readonly string[]).includes(name))) {
        data[held[1]] = classes;
      }
      continue;
    }
    const linked = /^link\s+([A-Za-z_][\w-]*)\s*>\s*([A-Za-z_][\w-]*)\s*:\s*(\S.*)$/.exec(comment);
    if (!linked) continue;
    const got: LinkLabel = {};
    let ok = true;
    for (const pair of linked[3].split(",")) {
      const [key, value] = pair.split("=").map((part) => part.trim());
      if (key === "auth" && (LINK_AUTH as readonly string[]).includes(value)) got.auth = value;
      else if (key === "transit" && (LINK_TRANSIT as readonly string[]).includes(value)) got.transit = value;
      else ok = false;
    }
    if (ok && (got.auth || got.transit)) links[`${linked[1]}>${linked[2]}`] = got;
  }
  return { boundaries, data, links };
}

/** The label on a connection, in either direction. */
export function linkLabelOf(labels: SecurityLabels, a: string, b: string,
                            opposite = false): LinkLabel | undefined {
  return labels.links[`${a}>${b}`] ?? (opposite ? undefined : labels.links[`${b}>${a}`]);
}

/** The words the canvas draws on a labelled connection. */
export function linkLabelText(label: LinkLabel | undefined): string {
  if (!label) return "";
  return [label.auth ? `auth=${label.auth}` : "", label.transit ? `transit=${label.transit}` : ""]
    .filter(Boolean)
    .join(", ");
}
