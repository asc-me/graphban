import * as React from "react";
import { QueryClientContext } from "@tanstack/react-query";
import {
  FLOW_SHAPES,
  STATE_SHAPES,
  addErNode,
  addFlowNode,
  addStateNode,
  connectEr,
  connectFlow,
  connectState,
  deleteErEdge,
  deleteFlowEdge,
  deleteStateEdge,
  diagramKind,
  erEdges,
  erNodes,
  flowEdges,
  flowNodes,
  renameErNode,
  renameFlowNode,
  renameStateNode,
  replaceDiagramFence,
  reshapeFlowNode,
  reshapeStateNode,
  stateEdges,
  stateNodes,
  visualEditorParse,
  canvasUnreadableReason,
  type EditorEdge,
  type EditorNode,
} from "@/lib/diagram-edit";
import { BoardReader } from "@/features/canvas/BoardReader";
import { DiagramCanvas } from "@/features/canvas/DiagramCanvas";
import { MindMapReader } from "@/features/canvas/MindMapReader";
import { SequenceReader } from "@/features/canvas/SequenceReader";
import type { FlowSource } from "@/features/canvas/StartFlowControl";
import { readMindMap, readSequenceDiagram, sequenceUnreadableReason } from "@/lib/canvas";
import { useInRouterContext, useLocation } from "react-router-dom";

import type { DiagramCitationBatch, SpecStackId } from "@/lib/api";
import { DiagramBaselineRefusal } from "@/lib/diagram-baseline";
import { PALETTE_ITEM_PARAM } from "@/lib/palette-nav";
import { useDiagramCitations, useProjects, useSpecStackIds } from "@/lib/queries";
import { lastProjectTag, projectPath, tagFromPath } from "@/lib/routes";

/** Bare ids (`redis`) a `%% stack` line may write for an infrastructure map entry. */
const InfraIdsContext = React.createContext<ReadonlySet<string> | undefined>(undefined);

/** Markdown renderer for PRD bodies, spec documents and item descriptions.
 *  Supports: # to ###### headings, - lists (nested and wrapped), 1. ordered lists,
 *  | tables | (a wide one scrolls inside its own box), > quotes, ``` code fences,
 *  ```mermaid diagrams, ```sketch scenes, `inline code`, **bold**, *italic*, --- rules,
 *  `[text](https://…)` links (opened in a new tab; any scheme but http/https is plain text),
 *  and paragraphs. HTML comments (`<!-- framing -->`) outside code fences are dropped,
 *  as a markdown renderer would.
 *  A ```sketch fence is a freeform scene — shapes and arrows — drawn as SVG this module
 *  generates. The scene text is what is stored; raw SVG is not editable by those fields and
 *  is not safe to render as-is. A scene that does not parse is the source plus the reason,
 *  never a blank drawing. A ```mermaid fence the canvas can read as a flowchart is
 *  drawn on the diagram canvas. Any other ```mermaid fence is drawn by mermaid in
 *  strict security mode, and only when a fence is on the page. One that does not parse, is empty,
 *  or whose renderer fails to load shows its source and the reason — never a blank
 *  diagram. A node label in either kind, a paragraph, a list item and a heading
 *  may carry `@code:`, `@item:`, `@prd:<id>`, `@prd:<id>#<section>`, `@stack:`
 *  `@doc:<id>` and `@spec:[<project>/]<slug>[@<version>]` citations. Each one links to that thing. Text in a code span
 *  or a non-diagram fence is never read for tokens. A verdict of unresolved is
 *  drawn as unresolved, with its reason (in a diagram, also listed above it) —
 *  never as a resolved link. A document resolves every citation, prose and
 *  diagrams together, in one request. While that request has not answered, each
 *  citation reads as checking, and the diagram is already drawn. A failed
 *  request reads as could not check, which is neither resolved nor unresolved.
 *  React escapes text. */

const ORDERED = /^\s*\d+[.)]\s+/;
const BULLET = /^\s*[-*]\s+/;
const QUOTE = /^\s*>\s?/;
const CODE_FENCE =
  "my-3 overflow-x-auto rounded-lg border border-line-2 bg-surface-2 p-3 font-mono text-[12px] text-fg-2";

const INLINE_CODE_OR_COMMENT = /(`+)(?:(?!\n[ \t]*\n)[\s\S])*?\1|<!--[\s\S]*?-->/g;

/** Drop `<!-- … -->` comments (single- or multi-line) everywhere except inside ``` fences.
 *  A line left empty by the removal becomes blank, so it separates blocks like any blank line. */
export function stripComments(source: string): string {
  const out: string[] = [];
  let seg: string[] = [];
  const flush = () => {
    // An inline code span keeps its comment: there it is part of the text, not a comment.
    if (seg.length) out.push(seg.join("\n").replace(INLINE_CODE_OR_COMMENT, (m) => (m.startsWith("<") ? "" : m)));
    seg = [];
  };
  let fenced = false;
  for (const line of source.split("\n")) {
    if (line.startsWith("```")) {
      if (!fenced) flush();
      fenced = !fenced;
      out.push(line);
      continue;
    }
    if (fenced) out.push(line);
    else seg.push(line);
  }
  flush();
  return out.join("\n");
}

export const SHAPE_KINDS = ["rectangle", "ellipse", "diamond", "text", "freehand"] as const;
export type ShapeKind = (typeof SHAPE_KINDS)[number];

const SHAPE_KIND_SET: ReadonlySet<string> = new Set(SHAPE_KINDS);

export type SketchStyle =
  | null
  | boolean
  | number
  | string
  | SketchStyle[]
  | { [key: string]: SketchStyle };

export interface SketchShape {
  id: string;
  kind: ShapeKind;
  x: number;
  y: number;
  w: number;
  h: number;
  label: string;
  style: SketchStyle;
}

export interface SketchArrow {
  from: string;
  to: string;
  label?: string;
}

export interface SketchScene {
  shapes: SketchShape[];
  arrows: SketchArrow[];
}

export type SketchParse = { ok: true; scene: SketchScene } | { ok: false; reason: string };

function isShapeKind(value: unknown): value is ShapeKind {
  return typeof value === "string" && SHAPE_KIND_SET.has(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function finiteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function fail(detail: string): SketchParse {
  return { ok: false, reason: `did not render: ${detail}` };
}

function endpoint(which: "from" | "to", value: unknown, ids: ReadonlySet<string>): string | null {
  if (typeof value === "string" && ids.has(value)) return null;
  const shown = typeof value === "string" ? `"${value}"` : String(value);
  return `arrow ${which} ${shown} is not a shape id`;
}

/** Parse a sketch fence body. `reason` is the line a reader sees when it cannot be drawn. */
export function parseSketch(source: string): SketchParse {
  if (source.trim() === "") return fail("the sketch is empty");
  let value: unknown;
  try {
    value = JSON.parse(source);
  } catch {
    return fail("the sketch is not valid JSON");
  }
  if (!isRecord(value)) return fail("the sketch is not a scene object");
  if (!("shapes" in value) || !Array.isArray(value.shapes)) return fail("missing shapes");
  if (!("arrows" in value) || !Array.isArray(value.arrows)) return fail("missing arrows");

  const shapes: SketchShape[] = [];
  const ids = new Set<string>();
  for (const raw of value.shapes) {
    if (!isRecord(raw)) return fail("a shape is not an object");
    if (typeof raw.id !== "string" || raw.id === "") return fail("a shape is missing id");
    if (!isShapeKind(raw.kind)) {
      return fail(`shape "${raw.id}" has unknown kind "${String(raw.kind)}"`);
    }
    if (!finiteNumber(raw.x) || !finiteNumber(raw.y) || !finiteNumber(raw.w) || !finiteNumber(raw.h)) {
      return fail(`shape "${raw.id}" has a non-numeric x, y, w or h`);
    }
    if (typeof raw.label !== "string") return fail(`shape "${raw.id}" is missing label`);
    if (!("style" in raw)) return fail(`shape "${raw.id}" is missing style`);
    if (ids.has(raw.id)) return fail(`duplicate shape id "${raw.id}"`);
    ids.add(raw.id);
    shapes.push({
      id: raw.id,
      kind: raw.kind,
      x: raw.x,
      y: raw.y,
      w: raw.w,
      h: raw.h,
      label: raw.label,
      style: raw.style as SketchStyle,
    });
  }

  const arrows: SketchArrow[] = [];
  for (const raw of value.arrows) {
    if (!isRecord(raw)) return fail("an arrow is not an object");
    const fromProblem = endpoint("from", raw.from, ids);
    if (fromProblem) return fail(fromProblem);
    const toProblem = endpoint("to", raw.to, ids);
    if (toProblem) return fail(toProblem);
    if ("label" in raw && raw.label !== undefined) {
      if (typeof raw.label !== "string") return fail("an arrow label is not text");
      arrows.push({ from: raw.from as string, to: raw.to as string, label: raw.label });
    } else {
      arrows.push({ from: raw.from as string, to: raw.to as string });
    }
  }
  return { ok: true, scene: { shapes, arrows } };
}

/** Canonical scene text. Key order is the format, so a parsed scene serialises identically. */
export function serialiseSketch(scene: SketchScene): string {
  const shapes = scene.shapes.map((s) => ({
    id: s.id,
    kind: s.kind,
    x: s.x,
    y: s.y,
    w: s.w,
    h: s.h,
    label: s.label,
    style: s.style,
  }));
  const arrows = scene.arrows.map((a) =>
    a.label === undefined ? { from: a.from, to: a.to } : { from: a.from, to: a.to, label: a.label },
  );
  return JSON.stringify({ shapes, arrows }, null, 2);
}

export type CitationKind = "code" | "item" | "prd" | "stack" | "doc" | "spec";

export interface CitationToken {
  /** The token as written, including the `@kind:` prefix. */
  raw: string;
  kind: CitationKind;
  /** Path, item id, PRD id, stack component id, document id, or `[<project>/]<slug>[@<version>]` for a spec. */
  target: string;
  /** Heading text after `#`, only for `@prd:`. Absent cites the whole PRD. */
  section?: string;
}

/** What a lookup already decided. Absent means not checked, which is not resolved. */
export interface CitationVerdict {
  resolved: boolean;
  /** Shown when `resolved` is false. Empty falls back to the kind's own reason. */
  reason?: string;
  /** `idea` when the cited document is a system-spec idea (GRPH-3257). */
  label?: string;
  /** The locked spec version a `@spec:` token names: its document id and the owning project's tag (GRPH-3264). */
  spec?: SpecTarget;
}

/** Where a resolved `@spec:` citation opens: the exact locked document, in the project that owns it. */
export interface SpecTarget {
  id: string;
  project: string;
}

const UNRESOLVED_REASON: Record<CitationKind, string> = {
  code: "moved file in the code graph",
  item: "missing item",
  prd: "renamed section",
  stack: "removed component",
  doc: "missing document",
  spec: "missing spec version",
};

function fallbackReason(token: CitationToken): string {
  if (token.kind === "prd" && !token.section) return "missing PRD";
  return UNRESOLVED_REASON[token.kind];
}

const PRD_ID = "[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*";
const NEXT_TOKEN = "\\s+@(?:code|item|stack|prd|doc|spec):";

/**
 * Where a token is read decides where a `@prd:<id>#<section>` heading ends; the
 * other kinds stop at whitespace in both places.
 *
 * - `label`: a diagram node label. The heading, which may contain spaces, runs
 *   through the end of the label or up to the next citation.
 * - `prose`: a paragraph, list item or heading. The heading also ends at the end
 *   of a line, at a closing bracket, and at `. , ; : ! ?` followed by a space or
 *   the end, so a sentence can go on after it.
 *
 * `@prd:<id>` with no `#` cites the whole PRD. A `%%` mermaid comment is not a
 * node label; callers drop those lines first.
 */
export type CitationContext = "label" | "prose";

const SIMPLE_TOKEN = "@(?:code|item|stack|doc|spec):[^\\s\"'`[\\](){}|]+";
const CITATION_SOURCE: Record<CitationContext, string> = {
  label: `${SIMPLE_TOKEN}|@prd:${PRD_ID}(?:#(?:(?!${NEXT_TOKEN})[^"'[\\]|\\n])+)?`,
  prose:
    `${SIMPLE_TOKEN}|@prd:${PRD_ID}` +
    `(?:#(?:(?!${NEXT_TOKEN}|[.,;:!?](?:\\s|$))[^"'\`[\\](){}|\\n])+)?`,
};

function citationRe(context: CitationContext): RegExp {
  return new RegExp(CITATION_SOURCE[context], "g");
}

/** Drop a trailing sentence mark the regex consumed. A path's own dot stays. */
function matchedRaw(re: RegExp, m: RegExpExecArray): string {
  const raw = m[0].replace(/\s+$/u, "").replace(/[.,;:!?]+$/u, "");
  if (raw.length < m[0].length) re.lastIndex = m.index + raw.length;
  return raw;
}

function tokenFromRaw(raw: string): CitationToken | null {
  const simple = /^@(code|item|stack|doc|spec):(\S+)$/.exec(raw);
  if (simple) {
    const target = simple[2];
    if (!target) return null;
    return { raw, kind: simple[1] as CitationKind, target };
  }
  const prd = /^@prd:([^#\s]+)(?:#(.+))?$/.exec(raw);
  if (!prd) return null;
  if (prd[2] === undefined) return { raw, kind: "prd", target: prd[1] };
  const section = prd[2].trim();
  if (!section) return null;
  return { raw, kind: "prd", target: prd[1], section };
}

/** Citation tokens in `text`, in order, de-duplicated by their raw spelling. */
export function citationsIn(text: string, context: CitationContext = "label"): CitationToken[] {
  const out: CitationToken[] = [];
  const seen = new Set<string>();
  const re = citationRe(context);
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    const raw = matchedRaw(re, m);
    const token = tokenFromRaw(raw);
    if (!token || seen.has(token.raw)) continue;
    seen.add(token.raw);
    out.push(token);
  }
  return out;
}

type LabelPart = { text: string; token: null } | { text: null; token: CitationToken };

/** Split a node label (or, with `prose`, a run of prose) into plain runs and citation tokens. */
export function splitLabel(text: string, context: CitationContext = "label"): LabelPart[] {
  const parts: LabelPart[] = [];
  const re = citationRe(context);
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    const raw = matchedRaw(re, m);
    const token = tokenFromRaw(raw);
    if (!token) continue;
    if (m.index > last) parts.push({ text: text.slice(last, m.index), token: null });
    parts.push({ text: null, token });
    last = m.index + raw.length;
  }
  if (last < text.length) parts.push({ text: text.slice(last), token: null });
  if (parts.length === 0) parts.push({ text, token: null });
  return parts;
}

/** Heading slug shared by a `@prd:` link and the heading it points at. */
export function sectionAnchor(heading: string): string {
  const slug = heading
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "");
  return slug || "section";
}

/** The ids of the headings in document order. The first heading with some words keeps the
 *  anchor `sectionAnchor` gives it, so a link written today still lands; the second and
 *  later get `-2`, `-3`, … (GRPH-3682). */
export function uniqueAnchors(headings: string[]): string[] {
  const seen = new Map<string, number>();
  const used = new Set(headings.map(sectionAnchor));
  return headings.map((h) => {
    const base = sectionAnchor(h);
    const n = (seen.get(base) ?? 0) + 1;
    seen.set(base, n);
    if (n === 1) return base;
    let id = `${base}-${n}`;
    let k = n;
    while (used.has(id)) id = `${base}-${++k}`;
    used.add(id);
    return id;
  });
}

/** The `##` headings of a document, in order, with the id each one is given. A `##` inside
 *  a code fence or a comment is not a heading. */
export function outlineOf(source: string): { id: string; text: string }[] {
  const all = parseBlocks(source).filter((b) => b.kind === "heading");
  const ids = uniqueAnchors(all.map((b) => (b as { text: string }).text));
  const out: { id: string; text: string }[] = [];
  all.forEach((b, i) => {
    if ((b as { level: number }).level === 2) out.push({ id: ids[i], text: (b as { text: string }).text });
  });
  return out;
}

/** App route for a citation. A `/p/:tag/` page keeps the tag; a flat route stays flat. */
export function citationHref(token: CitationToken, pathname?: string, spec?: SpecTarget): string {
  const path = pathname ?? (typeof window === "undefined" ? "/" : window.location.pathname);
  const tag = tagFromPath(path);
  const under = (sub: string) => (tag ? projectPath(tag, sub) : `/${sub}`);
  switch (token.kind) {
    case "code":
      return under(`code?sel=${encodeURIComponent(token.target)}`);
    case "item":
      return under(`tracker?${PALETTE_ITEM_PARAM}=${encodeURIComponent(token.target)}`);
    case "prd":
      return token.section === undefined
        ? under(`prds/${encodeURIComponent(token.target)}`)
        : under(`prds/${encodeURIComponent(token.target)}#${sectionAnchor(token.section)}`);
    case "doc":
      return under(`prds/documents/${encodeURIComponent(token.target)}`);
    case "stack":
      return under(`stack?component=${encodeURIComponent(token.target)}`);
    case "spec":
      // The exact locked version, in the project that owns it. Until the check has said
      // which version that is, the link opens the specs library.
      return spec
        ? projectPath(spec.project, `prds/documents/${encodeURIComponent(spec.id)}`)
        : under("prds");
  }
}

type DrawnVerdict =
  | { state: "resolved"; label?: string; spec?: SpecTarget }
  | { state: "unresolved"; reason: string; label?: string; spec?: SpecTarget }
  | { state: "unchecked"; label?: string; spec?: SpecTarget };

function verdictFor(
  token: CitationToken,
  verdicts: Readonly<Record<string, CitationVerdict>> | undefined,
): DrawnVerdict {
  const found = verdicts?.[token.raw];
  if (!found) return { state: "unchecked" };
  if (found.resolved) return { state: "resolved", label: found.label, spec: found.spec };
  const reason = found.reason?.trim() || fallbackReason(token);
  return { state: "unresolved", reason };
}

function mermaidProse(source: string): string {
  return source
    .split("\n")
    .filter((line) => !line.trim().startsWith("%%"))
    .join("\n");
}

export type CitationState = "checking" | "could-not-check" | "resolved" | "unresolved";

export interface CitationView {
  token: string;
  state: CitationState;
  reason: string;
  /** `idea` when the cited document is a system-spec idea (GRPH-3257). */
  label?: string;
  spec?: SpecTarget;
}

const CITATION_PHRASE: Record<CitationState, string> = {
  checking: "checking",
  "could-not-check": "could not check",
  resolved: "resolved",
  unresolved: "unresolved",
};

/** Citation tokens in `text`, as written. Same reader as the links in a label. */
export function extractCitationTokens(text: string): string[] {
  return citationsIn(text).map((token) => token.raw);
}

function uniqueTokens(tokens: string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const token of tokens) {
    if (seen.has(token)) continue;
    seen.add(token);
    out.push(token);
  }
  return out;
}

function fenceCitationTokens(lang: string, body: string): string[] {
  if (lang === "mermaid") return uniqueTokens(extractCitationTokens(mermaidProse(body)));
  if (lang === "sketch") {
    const parsed = parseSketch(body);
    if (!parsed.ok) return [];
    return uniqueTokens(parsed.scene.shapes.flatMap((shape) => extractCitationTokens(shape.label)));
  }
  return [];
}

interface ListItem {
  text: string;
  children: ListBlock[];
}

type ListBlock =
  | { kind: "ol"; start: number; items: ListItem[] }
  | { kind: "ul"; items: ListItem[] };

type Block =
  | { kind: "fence"; lang: string; body: string; index: number }
  | { kind: "heading"; level: number; text: string }
  | { kind: "rule" }
  | ListBlock
  | { kind: "quote"; text: string }
  | { kind: "table"; header: string[]; rows: string[][] }
  | { kind: "p"; text: string };

function indentOf(line: string): number {
  return /^\s*/.exec(line)![0].length;
}

/** A line parseBlocks would open as its own block. It is not a wrapped continuation. */
function isOwnBlock(lines: string[], i: number): boolean {
  const line = lines[i];
  return (
    line.startsWith("```") ||
    /^(#{1,6})\s+/.test(line) ||
    line.trim() === "---" ||
    QUOTE.test(line) ||
    isTableStart(lines, i)
  );
}

/** A list from `start`: items at its own indent, deeper-indented lists as children of the
 *  item above them, and a plain line — indented or not — as the wrapped continuation of
 *  that item. A blank line or another block at the marker's column ends the list. */
function parseList(lines: string[], start: number): { block: ListBlock; next: number } {
  const ordered = ORDERED.test(lines[start]);
  const base = indentOf(lines[start]);
  const startNum = ordered ? Number(/\d+/.exec(lines[start])![0]) : 1;
  const items: ListItem[] = [];
  let i = start;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim() === "") break;
    const ind = indentOf(line);
    const isItem = ORDERED.test(line) || BULLET.test(line);
    if (isItem && ind <= base) {
      if (ind < base || ORDERED.test(line) !== ordered) break;
      items.push({ text: line.replace(ordered ? ORDERED : BULLET, ""), children: [] });
      i++;
      continue;
    }
    if (items.length === 0) break;
    const last = items[items.length - 1];
    if (isItem && ind > base) {
      const nested = parseList(lines, i);
      last.children.push(nested.block);
      i = nested.next;
      continue;
    }
    // ind > base: an indented plain line. ind === base: the same line with no extra
    // indent ("- a bullet that wraps\nonto a second line"). A heading, quote, fence,
    // rule or table at that column stays its own block.
    if (!isItem && (ind > base || (ind === base && !isOwnBlock(lines, i)))) {
      last.text += "\n" + line.trim();
      i++;
      continue;
    }
    break;
  }
  return {
    block: ordered ? { kind: "ol", start: startNum, items } : { kind: "ul", items },
    next: i,
  };
}

/** Cells of a `| a | b |` row; the outer pipes are framing, not content. */
function tableCells(line: string): string[] {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
}

/** A table's second line: one `---` (optionally `:`-aligned) per header cell. */
function isTableDivider(line: string | undefined, width: number): boolean {
  if (line === undefined || !line.trim().startsWith("|")) return false;
  const cells = tableCells(line);
  return cells.length === width && cells.every((cell) => /^:?-+:?$/.test(cell));
}

function isTableStart(lines: string[], i: number): boolean {
  return lines[i].trim().startsWith("|") && isTableDivider(lines[i + 1], tableCells(lines[i]).length);
}

/** The document's blocks. The renderer and the citation reader both walk this, so they read the same text. */
function parseBlocks(source: string): Block[] {
  const lines = stripComments(source).split("\n");
  const blocks: Block[] = [];
  let i = 0;
  let fenceIndex = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("```")) {
      const lang = fenceLang(line);
      const buf: string[] = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) buf.push(lines[i++]);
      i++; // closing fence
      blocks.push({ kind: "fence", lang, body: buf.join("\n"), index: fenceIndex++ });
      continue;
    }
    const h = /^(#{1,6})\s+(.*)$/.exec(line);
    if (h) {
      blocks.push({ kind: "heading", level: h[1].length, text: h[2] });
      i++;
      continue;
    }
    if (line.trim() === "---") {
      blocks.push({ kind: "rule" });
      i++;
      continue;
    }
    if (isTableStart(lines, i)) {
      const header = tableCells(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) rows.push(tableCells(lines[i++]));
      blocks.push({ kind: "table", header, rows });
      continue;
    }
    if (QUOTE.test(line)) {
      const buf: string[] = [];
      while (i < lines.length && QUOTE.test(lines[i])) buf.push(lines[i++].replace(QUOTE, ""));
      blocks.push({ kind: "quote", text: buf.join("\n") });
      continue;
    }
    if (ORDERED.test(line) || BULLET.test(line)) {
      const parsed = parseList(lines, i);
      blocks.push(parsed.block);
      i = parsed.next;
      continue;
    }
    if (line.trim() === "") {
      i++;
      continue;
    }
    // Paragraph: gather consecutive plain lines. The line breaks are kept, so a
    // `@prd:` heading in prose ends with its line; HTML draws them as spaces.
    const buf: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !/^(#{1,6}\s|```)/.test(lines[i]) &&
      !ORDERED.test(lines[i]) &&
      !BULLET.test(lines[i]) &&
      !QUOTE.test(lines[i]) &&
      !isTableStart(lines, i)
    ) {
      buf.push(lines[i++]);
    }
    blocks.push({ kind: "p", text: buf.join("\n") });
  }
  return blocks;
}

/** Every citation in the document's diagrams, once, in first-seen order. */
export function diagramCitationTokens(source: string): string[] {
  return uniqueTokens(
    parseBlocks(source).flatMap((block) => (block.kind === "fence" ? fenceCitationTokens(block.lang, block.body) : [])),
  );
}

function listCitationTokens(items: ListItem[]): string[] {
  return items.flatMap((item) => [
    ...proseCitationTokens(item.text),
    ...item.children.flatMap((child) => listCitationTokens(child.items)),
  ]);
}

/** Every citation in the document — prose, list items, headings, quotes, table cells and
 *  diagram labels — once, in first-seen order.
 *  A code span and a non-diagram fence are not read. This is the list the one resolve request carries. */
export function documentCitationTokens(source: string): string[] {
  const found: string[] = [];
  for (const block of parseBlocks(source)) {
    if (block.kind === "fence") found.push(...fenceCitationTokens(block.lang, block.body));
    else if (block.kind === "heading" || block.kind === "p" || block.kind === "quote") {
      found.push(...proseCitationTokens(block.text));
    } else if (block.kind === "ol" || block.kind === "ul") found.push(...listCitationTokens(block.items));
    else if (block.kind === "table") {
      for (const cell of [...block.header, ...block.rows.flat()]) found.push(...proseCitationTokens(cell));
    }
  }
  return uniqueTokens(found);
}

function viewsFor(tokens: string[], byToken: ReadonlyMap<string, CitationView>): CitationView[] {
  return tokens.map((token) => byToken.get(token) ?? { token, state: "checking", reason: "" });
}

function CitationList({ citations }: { citations: CitationView[] }) {
  if (citations.length === 0) return null;
  return (
    <ul data-testid="diagram-citations" className="mb-1 list-none space-y-0.5 pl-0 text-[12px] text-muted">
      {citations.map((citation) => (
        <li key={citation.token} data-testid="diagram-citation" data-citation-state={citation.state}>
          <span className="font-mono text-fg-2">{citation.token}</span>{" "}
          <span data-testid="citation-state">{CITATION_PHRASE[citation.state]}</span>
          {citation.state === "unresolved" && citation.reason ? (
            <span data-testid="citation-reason"> {citation.reason}</span>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

function UnresolvedCitations({
  labels,
  citationVerdicts,
}: {
  labels: string[];
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const rows: { raw: string; reason: string }[] = [];
  const seen = new Set<string>();
  for (const label of labels) {
    for (const token of citationsIn(label)) {
      if (seen.has(token.raw)) continue;
      seen.add(token.raw);
      const verdict = verdictFor(token, citationVerdicts);
      if (verdict.state !== "unresolved") continue;
      rows.push({ raw: token.raw, reason: verdict.reason });
    }
  }
  if (rows.length === 0) return null;
  return (
    <ul data-testid="unresolved-citations" className="mb-2 list-disc space-y-1 pl-5 text-[13px] text-fg-2">
      {rows.map((row) => (
        <li key={row.raw} data-testid="unresolved-citation" data-citation={row.raw}>
          <span className="font-mono">{row.raw}</span>
          {" — unresolved: "}
          {row.reason}
        </li>
      ))}
    </ul>
  );
}

function CitationAnchor({
  token,
  citationVerdicts,
}: {
  token: CitationToken;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const verdict = verdictFor(token, citationVerdicts);
  return (
    <>
      <a
        href={citationHref(token, undefined, verdict.spec)}
        data-citation={token.raw}
        data-citation-state={verdict.state}
        data-reason={verdict.state === "unresolved" ? verdict.reason : undefined}
      >
        {token.raw}
      </a>
      {verdict.label === "idea" ? (
        <tspan data-testid="citation-idea-label"> Idea</tspan>
      ) : null}
      {verdict.state === "unresolved" ? (
        <tspan data-citation-mark="unresolved" className="fill-danger">
          {` — unresolved: ${verdict.reason}`}
        </tspan>
      ) : null}
    </>
  );
}

function CitationText({
  label,
  x,
  y,
  citationVerdicts,
}: {
  label: string;
  x: number;
  y: number;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const parts = splitLabel(label);
  return (
    <text
      x={x}
      y={y}
      textAnchor="middle"
      dominantBaseline="middle"
      fontSize={12}
      className="fill-fg font-sans"
    >
      {parts.map((part, i) =>
        part.token ? (
          <CitationAnchor key={i} token={part.token} citationVerdicts={citationVerdicts} />
        ) : (
          <tspan key={i}>{part.text}</tspan>
        ),
      )}
    </text>
  );
}

type InlineSegment =
  | { kind: "text" | "strong" | "em" | "code"; text: string }
  | { kind: "link"; text: string; href: string | null };

/** A `[text](address)` link. The address may hold one level of balanced parentheses. */
const LINK = /^\[([^\]\n]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)$/;

/** The address when it is `http` or `https`; any other scheme (or none) is not a link. */
export function safeLinkHref(address: string): string | null {
  try {
    const url = new URL(address);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

/** Split prose into plain, bold, italic, code-span and link runs. A code span or a link is never read for tokens. */
function inlineSegments(text: string): InlineSegment[] {
  const out: InlineSegment[] = [];
  const re = /(`[^`]+`|\[[^\]\n]+\]\((?:[^()\s]|\([^()\s]*\))+\)|\*\*[^*]+\*\*|\*[^*]+\*)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push({ kind: "text", text: text.slice(last, m.index) });
    const tok = m[0];
    const link = LINK.exec(tok);
    if (link) out.push({ kind: "link", text: link[1], href: safeLinkHref(link[2]) });
    else if (tok.startsWith("**")) out.push({ kind: "strong", text: tok.slice(2, -2) });
    else if (tok.startsWith("`")) out.push({ kind: "code", text: tok.slice(1, -1) });
    else out.push({ kind: "em", text: tok.slice(1, -1) });
    last = m.index + tok.length;
  }
  if (last < text.length) out.push({ kind: "text", text: text.slice(last) });
  return out;
}

/** Citation tokens in a run of prose, as written. Code spans are skipped. Same reader as its links. */
export function proseCitationTokens(text: string): string[] {
  return inlineSegments(text)
    .filter((segment) => segment.kind !== "code" && segment.kind !== "link")
    .flatMap((segment) => citationsIn(segment.text, "prose").map((token) => token.raw));
}

interface CitationLookup {
  /** Keyed by the token as written. Omitted tokens are links that are not yet checked. */
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  /** Per-token check from the one document request. */
  byToken?: ReadonlyMap<string, CitationView>;
}

const CitationLookupContext = React.createContext<CitationLookup>({});

type ProseVerdict = { state: CitationState | "unchecked"; reason: string; label?: string; spec?: SpecTarget };

function proseVerdict(token: CitationToken, lookup: CitationLookup): ProseVerdict {
  const view = lookup.byToken?.get(token.raw);
  if (view) {
    if (view.state === "unresolved") return { state: "unresolved", reason: view.reason.trim() || fallbackReason(token) };
    return { state: view.state, reason: "", label: view.label, spec: view.spec };
  }
  const verdict = verdictFor(token, lookup.citationVerdicts);
  if (verdict.state === "unresolved") return verdict;
  return { state: verdict.state, reason: "", label: verdict.label, spec: verdict.spec };
}

/** A citation in prose: a link in one of the four states, never drawn as resolved before the check says so. */
function ProseCitation({ token }: { token: CitationToken }) {
  const lookup = React.useContext(CitationLookupContext);
  const verdict = proseVerdict(token, lookup);
  const phrase =
    verdict.state === "unchecked"
      ? "not checked"
      : verdict.state === "unresolved"
        ? `unresolved: ${verdict.reason}`
        : CITATION_PHRASE[verdict.state];
  return (
    <>
      <a
        href={citationHref(token, undefined, verdict.spec)}
        data-citation={token.raw}
        data-citation-state={verdict.state}
        data-reason={verdict.state === "unresolved" ? verdict.reason : undefined}
        title={phrase}
        className={
          verdict.state === "resolved"
            ? "font-mono text-[12px] text-accent underline"
            : verdict.state === "unresolved"
              ? "font-mono text-[12px] text-danger underline decoration-wavy"
              : "font-mono text-[12px] text-fg-2 underline decoration-dotted"
        }
      >
        {token.raw}
      </a>
      {verdict.label === "idea" ? (
        <span data-testid="citation-idea-label" className="ml-1 font-mono text-[10px] uppercase tracking-wide text-muted">
          Idea
        </span>
      ) : null}
      {verdict.state === "unresolved" ? (
        <span data-citation-mark="unresolved" className="text-[12px] text-danger">
          {` — unresolved: ${verdict.reason}`}
        </span>
      ) : null}
    </>
  );
}

function proseRuns(text: string, keyBase: string): React.ReactNode[] {
  return splitLabel(text, "prose").map((part, i) =>
    part.token ? <ProseCitation key={`${keyBase}-c${i}`} token={part.token} /> : part.text,
  );
}

function inline(text: string, keyBase: string): React.ReactNode[] {
  return inlineSegments(text).flatMap((segment, i): React.ReactNode[] => {
    const key = `${keyBase}-${i}`;
    if (segment.kind === "code") {
      return [
        <code key={key} className="rounded bg-surface-4 px-1 py-0.5 font-mono text-[12px] text-accent">
          {segment.text}
        </code>,
      ];
    }
    if (segment.kind === "link") {
      if (segment.href === null) return [segment.text];
      return [
        <a
          key={key}
          href={segment.href}
          target="_blank"
          rel="noopener noreferrer"
          data-link="external"
          className="text-accent underline"
        >
          {segment.text}
        </a>,
      ];
    }
    if (segment.kind === "strong") return [<strong key={key}>{proseRuns(segment.text, key)}</strong>];
    if (segment.kind === "em") return [<em key={key}>{proseRuns(segment.text, key)}</em>];
    return proseRuns(segment.text, key).map((node, j) =>
      typeof node === "string" ? node : <React.Fragment key={`${key}-${j}`}>{node}</React.Fragment>,
    );
  });
}

function centerOf(shape: SketchShape): { x: number; y: number } {
  return { x: shape.x + shape.w / 2, y: shape.y + shape.h / 2 };
}

/** Where the segment from this shape's center toward `toward` crosses its box. */
function borderToward(shape: SketchShape, toward: { x: number; y: number }): { x: number; y: number } {
  const c = centerOf(shape);
  const vx = toward.x - c.x;
  const vy = toward.y - c.y;
  if (vx === 0 && vy === 0) return c;
  const hx = Math.abs(shape.w) / 2;
  const hy = Math.abs(shape.h) / 2;
  const sx = vx === 0 ? Number.POSITIVE_INFINITY : hx / Math.abs(vx);
  const sy = vy === 0 ? Number.POSITIVE_INFINITY : hy / Math.abs(vy);
  const t = Math.min(sx, sy);
  return { x: c.x + vx * t, y: c.y + vy * t };
}

function paintOf(style: SketchStyle): { stroke?: string; fill?: string } | undefined {
  if (typeof style !== "object" || style === null || Array.isArray(style)) return undefined;
  const stroke = typeof style.stroke === "string" ? style.stroke : undefined;
  const fill = typeof style.fill === "string" ? style.fill : undefined;
  if (!stroke && !fill) return undefined;
  return { stroke, fill };
}

function ShapeGlyph({
  shape,
  citationVerdicts,
  onPointerDown,
  onResizeDown,
}: {
  shape: SketchShape;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  onPointerDown?: (event: React.PointerEvent<SVGGElement>) => void;
  onResizeDown?: (event: React.PointerEvent<SVGRectElement>) => void;
}) {
  const { x, y, w, h, kind, label } = shape;
  const paint = paintOf(shape.style);
  const labelNode =
    label === "" ? null : (
      <CitationText
        label={label}
        x={x + w / 2}
        y={y + h / 2}
        citationVerdicts={citationVerdicts}
      />
    );
  const ink = "fill-surface-3 stroke-fg-2";
  const inkStyle = paint ? { stroke: paint.stroke, fill: paint.fill } : undefined;
  let glyph: React.ReactNode;
  if (kind === "ellipse") {
    glyph = (
      <ellipse
        cx={x + w / 2}
        cy={y + h / 2}
        rx={Math.abs(w) / 2}
        ry={Math.abs(h) / 2}
        className={ink}
        strokeWidth={1.5}
        style={inkStyle}
      />
    );
  } else if (kind === "diamond") {
    const cx = x + w / 2;
    const cy = y + h / 2;
    const points = `${cx},${y} ${x + w},${cy} ${cx},${y + h} ${x},${cy}`;
    glyph = <polygon points={points} className={ink} strokeWidth={1.5} style={inkStyle} />;
  } else if (kind === "text") {
    glyph = labelNode;
  } else if (kind === "freehand") {
    const d = [
      `M ${x + w * 0.08} ${y + h * 0.72}`,
      `Q ${x + w * 0.28} ${y + h * 0.12}, ${x + w * 0.52} ${y + h * 0.58}`,
      `T ${x + w * 0.92} ${y + h * 0.28}`,
    ].join(" ");
    glyph = (
      <path d={d} fill="none" className="stroke-fg-2" strokeWidth={1.5} style={paint?.stroke ? { stroke: paint.stroke } : undefined} />
    );
  } else {
    glyph = <rect x={x} y={y} width={w} height={h} className={ink} strokeWidth={1.5} style={inkStyle} />;
  }
  return (
    <g
      data-kind={kind}
      data-shape-id={shape.id}
      onPointerDown={onPointerDown}
      style={onPointerDown ? { cursor: "grab" } : undefined}
    >
      {glyph}
      {kind !== "text" ? labelNode : null}
      {onResizeDown ? (
        <rect
          data-testid="sketch-resize"
          x={x + w - 6}
          y={y + h - 6}
          width={6}
          height={6}
          className="fill-fg-2"
          onPointerDown={onResizeDown}
        />
      ) : null}
    </g>
  );
}

export function SketchDrawing({
  scene,
  citationVerdicts,
  onCommit,
  citations,
  draggable = "all",
}: {
  scene: SketchScene;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  onCommit?: (id: string, patch: Partial<Pick<SketchShape, "x" | "y" | "w" | "h">>) => void;
  citations?: CitationView[];
  /** "all": every shape moves and resizes (the editor). "notes": only text shapes
   *  move and nothing resizes (the board reader, GRPH-3255 — a section dragged would
   *  leave its notes behind, and a resize handle the reader ignores is a lie). */
  draggable?: "all" | "notes";
}) {
  const svgRef = React.useRef<SVGSVGElement>(null);
  const drag = React.useRef<null | {
    id: string;
    mode: "move" | "resize";
    x: number;
    y: number;
    w: number;
    h: number;
    cx: number;
    cy: number;
  }>(null);

  function userDelta(event: React.PointerEvent, cx: number, cy: number): { dx: number; dy: number } {
    const svg = svgRef.current;
    const ctm = svg && typeof svg.getScreenCTM === "function" ? svg.getScreenCTM() : null;
    if (svg && ctm && typeof svg.createSVGPoint === "function") {
      const point = svg.createSVGPoint();
      point.x = event.clientX;
      point.y = event.clientY;
      const current = point.matrixTransform(ctm.inverse());
      point.x = cx;
      point.y = cy;
      const start = point.matrixTransform(ctm.inverse());
      return { dx: current.x - start.x, dy: current.y - start.y };
    }
    return { dx: event.clientX - cx, dy: event.clientY - cy };
  }

  function applyDrag(event: React.PointerEvent) {
    const current = drag.current;
    if (!current || !onCommit) return;
    const { dx, dy } = userDelta(event, current.cx, current.cy);
    if (current.mode === "move") onCommit(current.id, { x: current.x + dx, y: current.y + dy });
    else onCommit(current.id, { w: Math.max(8, current.w + dx), h: Math.max(8, current.h + dy) });
  }

  function begin(event: React.PointerEvent, shape: SketchShape, mode: "move" | "resize") {
    if (!onCommit) return;
    if (mode === "resize" && draggable !== "all") return;
    if (mode === "move" && draggable === "notes" && shape.kind !== "text") return;
    event.stopPropagation();
    drag.current = {
      id: shape.id,
      mode,
      x: shape.x,
      y: shape.y,
      w: shape.w,
      h: shape.h,
      cx: event.clientX,
      cy: event.clientY,
    };
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      // jsdom has no pointer capture; the test dispatches the later events on this node.
    }
  }
  const pad = 16;
  let minX = 0;
  let minY = 0;
  let maxX = 32;
  let maxY = 32;
  if (scene.shapes.length) {
    minX = Infinity;
    minY = Infinity;
    maxX = -Infinity;
    maxY = -Infinity;
    for (const s of scene.shapes) {
      minX = Math.min(minX, s.x, s.x + s.w);
      minY = Math.min(minY, s.y, s.y + s.h);
      maxX = Math.max(maxX, s.x, s.x + s.w);
      maxY = Math.max(maxY, s.y, s.y + s.h);
    }
  }
  const vbX = minX - pad;
  const vbY = minY - pad;
  const vbW = Math.max(1, maxX - minX + pad * 2);
  const vbH = Math.max(1, maxY - minY + pad * 2);
  const markerId = `sketch-arrow-${React.useId().replace(/:/g, "")}`;
  const byId = new Map(scene.shapes.map((s) => [s.id, s]));
  const caption = scene.shapes.map((s) => s.label || s.kind).join(", ") || "empty sketch";

  return (
    <div data-testid="diagram-block">
    <CitationList citations={citations ?? []} />
    <figure data-testid="sketch-drawing" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      <UnresolvedCitations
        labels={scene.shapes.map((s) => s.label)}
        citationVerdicts={citationVerdicts}
      />
      <svg
        ref={svgRef}
        data-testid="sketch-diagram"
        role="img"
        aria-label={`Sketch: ${caption}`}
        viewBox={`${vbX} ${vbY} ${vbW} ${vbH}`}
        style={{ aspectRatio: `${vbW} / ${vbH}`, width: "100%", height: "auto" }}
        onPointerMove={onCommit ? applyDrag : undefined}
        onPointerUp={onCommit ? (event) => { applyDrag(event); drag.current = null; } : undefined}
      >
        <defs>
          <marker
            id={markerId}
            markerWidth="8"
            markerHeight="8"
            refX="7"
            refY="4"
            orient="auto"
            markerUnits="userSpaceOnUse"
          >
            <path d="M 0 0 L 8 4 L 0 8 z" className="fill-fg-2" />
          </marker>
        </defs>
        {scene.shapes.map((s) => (
          <ShapeGlyph
            key={s.id}
            shape={s}
            citationVerdicts={citationVerdicts}
            onPointerDown={onCommit && (draggable === "all" || s.kind === "text")
              ? (event) => begin(event, s, "move") : undefined}
            onResizeDown={onCommit && draggable === "all"
              ? (event) => begin(event, s, "resize") : undefined}
          />
        ))}
        {scene.arrows.map((a, i) => {
          const from = byId.get(a.from);
          const to = byId.get(a.to);
          if (!from || !to) return null;
          const start = borderToward(from, centerOf(to));
          const end = borderToward(to, centerOf(from));
          const mx = (start.x + end.x) / 2;
          const my = (start.y + end.y) / 2;
          return (
            <g key={`${a.from}-${a.to}-${i}`} data-testid="sketch-arrow">
              <line
                x1={start.x}
                y1={start.y}
                x2={end.x}
                y2={end.y}
                className="stroke-fg-2"
                strokeWidth={1.5}
                markerEnd={`url(#${markerId})`}
              />
              {a.label ? (
                <text x={mx} y={my - 6} textAnchor="middle" fontSize={11} className="fill-muted font-sans">
                  {a.label}
                </text>
              ) : null}
            </g>
          );
        })}
      </svg>
    </figure>
    </div>
  );
}

function SketchUnrendered({ source, reason }: { source: string; reason: string }) {
  return (
    <figure data-testid="sketch-unrendered" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      <figcaption data-testid="sketch-reason" className="mb-2 text-[13px] text-fg-2">
        {reason}
      </figcaption>
      <pre data-testid="sketch-source" className="overflow-x-auto font-mono text-[12px] text-muted">
        {source}
      </pre>
    </figure>
  );
}

function fenceLang(open: string): string {
  return (open.slice(3).trim().split(/\s+/)[0] ?? "").toLowerCase();
}

function CodeFence({ text }: { text: string }) {
  return <pre className={CODE_FENCE}>{text}</pre>;
}

function MermaidUnrendered({ source, reason }: { source: string; reason: string }) {
  return (
    <figure data-testid="mermaid-unrendered" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      <figcaption data-testid="mermaid-reason" className="mb-2 text-[13px] text-fg-2">
        {reason}
      </figcaption>
      <pre data-testid="mermaid-source" className="overflow-x-auto font-mono text-[12px] text-muted">
        {source}
      </pre>
    </figure>
  );
}

const SVG_NS = "http://www.w3.org/2000/svg";

interface CitationMarker {
  marker: string;
  token: CitationToken;
}

/**
 * Mermaid draws each word as its own positioned run and keeps no space character
 * between them, so a section heading would no longer match the token that was
 * written. Swap each token for a spaceless marker, then put the real link back
 * on the marker mermaid left in the SVG.
 */
function withCitationMarkers(source: string): { source: string; markers: CitationMarker[] } {
  const tokens = [...citationsIn(mermaidProse(source))].sort((a, b) => b.raw.length - a.raw.length);
  const markers = tokens.map((token, i) => ({ marker: `GBCITE${i}X`, token }));
  let next = source;
  for (const { marker, token } of markers) next = next.split(token.raw).join(marker);
  return { source: next, markers };
}

function collapsed(text: string): string {
  return text.replace(/\s+/g, "");
}

function appendSvgCitation(
  el: Element,
  doc: Document,
  token: CitationToken,
  citationVerdicts: Readonly<Record<string, CitationVerdict>> | undefined,
) {
  const verdict = verdictFor(token, citationVerdicts);
  const svgParent = el.namespaceURI === SVG_NS;
  const a = svgParent ? doc.createElementNS(SVG_NS, "a") : doc.createElement("a");
  a.setAttribute("href", citationHref(token, undefined, verdict.spec));
  a.setAttribute("data-citation", token.raw);
  a.setAttribute("data-citation-state", verdict.state);
  if (verdict.state === "unresolved") a.setAttribute("data-reason", verdict.reason);
  a.textContent = token.raw;
  el.appendChild(a);
  if (verdict.label === "idea") {
    el.appendChild(doc.createTextNode(" Idea"));
  }
  if (verdict.state === "unresolved") {
    el.appendChild(doc.createTextNode(` — unresolved: ${verdict.reason}`));
  }
}

/** Turn citation markers mermaid left as text into links. A marker split across tspans is joined on the parent. */
function annotateCitationSvg(
  svg: string,
  markers: readonly CitationMarker[],
  citationVerdicts: Readonly<Record<string, CitationVerdict>> | undefined,
): string {
  if (markers.length === 0 || typeof DOMParser === "undefined") return svg;
  let doc: Document;
  try {
    doc = new DOMParser().parseFromString(svg, "image/svg+xml");
  } catch {
    return svg;
  }
  if (doc.querySelector("parsererror")) return svg;

  const present = (text: string) => markers.filter((item) => collapsed(text).includes(item.marker));
  const holds = (el: Element) => {
    const mine = present(el.textContent ?? "");
    if (mine.length === 0) return false;
    for (const child of el.children) {
      const childs = present(child.textContent ?? "");
      if (mine.every((item) => childs.includes(item))) return false;
    }
    return true;
  };
  const holders = [...doc.querySelectorAll("text, tspan, span, p, div")].filter(holds);
  const roots = holders.filter((el) => !holders.some((other) => other !== el && el.contains(other)));
  for (const el of roots) {
    let rest = collapsed(el.textContent ?? "");
    while (el.firstChild) el.removeChild(el.firstChild);
    while (rest.length > 0) {
      let at = -1;
      let found: CitationMarker | null = null;
      for (const item of markers) {
        const i = rest.indexOf(item.marker);
        if (i >= 0 && (at < 0 || i < at)) {
          at = i;
          found = item;
        }
      }
      if (!found || at < 0) {
        el.appendChild(doc.createTextNode(rest));
        break;
      }
      if (at > 0) el.appendChild(doc.createTextNode(rest.slice(0, at)));
      appendSvgCitation(el, doc, found.token, citationVerdicts);
      rest = rest.slice(at + found.marker.length);
    }
  }
  return new XMLSerializer().serializeToString(doc.documentElement);
}

function MermaidDiagram({
  source,
  citationVerdicts,
  citations,
  flowSource,
}: {
  source: string;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  citations?: CitationView[];
  flowSource?: FlowSource;
}) {
  const infraIds = React.useContext(InfraIdsContext);
  const reactId = React.useId();
  const seq = React.useRef(0);
  const prepared = React.useMemo(() => withCitationMarkers(source), [source]);
  const [svg, setSvg] = React.useState<string | null>(null);
  const [failure, setFailure] = React.useState<string | null>(null);
  const canvasReason = React.useMemo(() => canvasUnreadableReason(source), [source]);
  const sequence = React.useMemo(() => readSequenceDiagram(source), [source]);
  const sequenceReason = React.useMemo(() => sequenceUnreadableReason(source), [source]);
  const mindmap = React.useMemo(() => readMindMap(source), [source]);
  const reason = sequenceReason ?? canvasReason;
  const drawCanvas = canvasReason === null && diagramKind(source).family === "flowchart";

  React.useEffect(() => {
    if (source.trim() === "" || drawCanvas || sequence || mindmap) return;
    let cancelled = false;
    const n = ++seq.current;
    const id = `gb-mmd-${reactId.replace(/[^A-Za-z0-9_-]/g, "")}-${n}`;
    setSvg(null);
    setFailure(null);
    (async () => {
      let mermaid: typeof import("mermaid").default;
      try {
        // A dynamic import keeps mermaid out of the main bundle until a fence is on the page.
        ({ default: mermaid } = await import("mermaid"));
      } catch {
        if (!cancelled) setFailure("did not render: the diagram renderer failed to load");
        return;
      }
      if (cancelled) return;
      if (!mermaid || typeof mermaid.render !== "function") {
        setFailure("did not render: the diagram renderer failed to load");
        return;
      }
      try {
        // strict: no HTML labels, no click callbacks, no script. Diagram text cannot turn this off.
        // dark: the page is dark-only (index.css); Mermaid's default light theme draws its lines
        // near-black on near-black (GRPH-3306). Print re-inks the SVG for white paper in index.css.
        mermaid.initialize({ startOnLoad: false, securityLevel: "strict", deterministic: true, theme: "dark" });
        const { svg: out } = await mermaid.render(id, prepared.source);
        if (cancelled) return;
        if (!out.includes("<svg")) {
          setFailure("did not render: the diagram renderer returned no drawing");
          return;
        }
        setSvg(out);
      } catch (err) {
        if (cancelled) return;
        const message = err instanceof Error && err.message ? err.message : String(err);
        setFailure(`did not render: ${message}`);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [drawCanvas, mindmap, prepared.source, reactId, sequence, source]);

  const list = <CitationList citations={citations ?? []} />;
  if (mindmap) {
    return (
      <>
        {list}
        <MindMapReader
          map={mindmap}
          flowSource={flowSource}
          header={<UnresolvedCitations labels={[mermaidProse(source)]} citationVerdicts={citationVerdicts} />}
        />
      </>
    );
  }
  if (drawCanvas) {
    return (
      <>
        {list}
        <DiagramCanvas
          source={source}
          citationVerdicts={citationVerdicts}
          header={<UnresolvedCitations labels={[mermaidProse(source)]} citationVerdicts={citationVerdicts} />}
          infraIds={infraIds}
        />
      </>
    );
  }
  if (sequence) {
    return (
      <>
        {list}
        <SequenceReader
          diagram={sequence}
          citationVerdicts={citationVerdicts}
          header={<UnresolvedCitations labels={[mermaidProse(source)]} citationVerdicts={citationVerdicts} />}
        />
      </>
    );
  }
  if (source.trim() === "") {
    return (
      <>
        {list}
        <MermaidUnrendered source={source} reason="did not render: the diagram is empty" />
      </>
    );
  }
  if (failure) {
    return (
      <>
        {list}
        <MermaidUnrendered source={source} reason={failure} />
      </>
    );
  }
  if (!svg) {
    return (
      <>
        {list}
        <p data-testid="mermaid-pending" className="my-3 text-[13px] text-muted">
          Drawing diagram…
        </p>
      </>
    );
  }
  return (
    <>
      {list}
      <div data-testid="mermaid-diagram" className="my-3 overflow-x-auto">
        <UnresolvedCitations labels={[mermaidProse(source)]} citationVerdicts={citationVerdicts} />
        {reason ? (
          // GRPH-3237: a diagram the canvas cannot read is drawn by Mermaid as before, and says why.
          <p data-testid="diagram-canvas-reason" className="mb-1 text-[12px] text-muted">
            Drawn by Mermaid: {reason}.
          </p>
        ) : null}
        <div
          // mermaid.render returns an SVG document. strict mode has refused HTML labels, click handlers and script.
          // Citation links are written into that SVG afterwards, from the label text mermaid kept.
          dangerouslySetInnerHTML={{ __html: annotateCitationSvg(svg, prepared.markers, citationVerdicts) }}
        />
      </div>
    </>
  );
}

function StructuredEditor({
  kind,
  body,
  nodes,
  edges,
  shapes,
  citationVerdicts,
  citations,
  onRename,
  onReshape,
  onAdd,
  onConnect,
  onDelete,
}: {
  kind: string;
  body: string;
  nodes: readonly EditorNode[];
  edges: readonly EditorEdge[];
  shapes: readonly string[];
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  citations?: CitationView[];
  onRename: (id: string, label: string) => void;
  onReshape?: (id: string, shape: string) => void;
  onAdd: () => void;
  onConnect: (from: string, to: string) => void;
  onDelete: (index: number) => void;
}) {
  const [from, setFrom] = React.useState("");
  const [to, setTo] = React.useState("");
  const fromId = nodes.some((node) => node.id === from) ? from : (nodes[0]?.id ?? "");
  const toId = nodes.some((node) => node.id === to) ? to : (nodes[1]?.id ?? nodes[0]?.id ?? "");
  return (
    <div data-testid="diagram-editor" data-diagram-kind={kind} className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      <MermaidDiagram source={body} citationVerdicts={citationVerdicts} citations={citations} />
      <ul className="mt-2 space-y-1">
        {nodes.map((node) => (
          <li key={node.id} data-testid="diagram-node" data-node-id={node.id} className="flex flex-wrap items-center gap-2 text-[12px]">
            <span className="font-mono text-muted">{node.id}</span>
            <input
              aria-label={`Label for ${node.id}`}
              value={node.label}
              onChange={(event) => onRename(node.id, event.target.value)}
              className="rounded border border-control bg-surface px-1.5 py-0.5 text-[12px] text-fg"
            />
            {onReshape && shapes.length > 0 ? (
              <select
                aria-label={`Shape for ${node.id}`}
                value={node.shape}
                onChange={(event) => onReshape(node.id, event.target.value)}
                className="rounded border border-control bg-surface px-1 py-0.5 text-[12px] text-fg"
              >
                {shapes.map((shape) => (
                  <option key={shape} value={shape}>
                    {shape}
                  </option>
                ))}
              </select>
            ) : null}
          </li>
        ))}
      </ul>
      <div className="mt-2 flex flex-wrap items-center gap-2 text-[12px]">
        <button type="button" data-testid="diagram-add-node" onClick={onAdd} className="rounded border border-control px-2 py-0.5">
          Add node
        </button>
        <select aria-label="Connect from" data-testid="diagram-connect-from" value={fromId} onChange={(event) => setFrom(event.target.value)} className="rounded border border-control bg-surface px-1 py-0.5">
          {nodes.map((node) => (
            <option key={node.id} value={node.id}>{node.id}</option>
          ))}
        </select>
        <select aria-label="Connect to" data-testid="diagram-connect-to" value={toId} onChange={(event) => setTo(event.target.value)} className="rounded border border-control bg-surface px-1 py-0.5">
          {nodes.map((node) => (
            <option key={node.id} value={node.id}>{node.id}</option>
          ))}
        </select>
        <button type="button" data-testid="diagram-connect" onClick={() => onConnect(fromId, toId)} className="rounded border border-control px-2 py-0.5">
          Connect
        </button>
      </div>
      <ul className="mt-2 space-y-1">
        {edges.map((edge, index) => (
          <li key={`${edge.from}-${edge.to}-${index}`} data-testid="diagram-edge" data-from={edge.from} data-to={edge.to} className="flex items-center gap-2 text-[12px]">
            <span>{edge.from} → {edge.to}</span>
            <button type="button" data-testid="diagram-delete-edge" onClick={() => onDelete(index)} className="rounded border border-control px-2 py-0.5">
              Delete
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

function MermaidVisual({
  body,
  onBody,
  citationVerdicts,
  citations,
}: {
  body: string;
  onBody: (next: string) => void;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  citations?: CitationView[];
}) {
  const kind = diagramKind(body);
  if (kind.family === "flowchart") {
    return (
      <StructuredEditor
        citationVerdicts={citationVerdicts}
        citations={citations}
        kind="flowchart"
        body={body}
        nodes={flowNodes(body)}
        edges={flowEdges(body)}
        shapes={FLOW_SHAPES}
        onRename={(id, label) => onBody(renameFlowNode(body, id, label))}
        onReshape={(id, shape) => onBody(reshapeFlowNode(body, id, shape))}
        onAdd={() => onBody(addFlowNode(body))}
        onConnect={(from, to) => onBody(connectFlow(body, from, to))}
        onDelete={(index) => onBody(deleteFlowEdge(body, index))}
      />
    );
  }
  if (kind.family === "state") {
    return (
      <StructuredEditor
        citationVerdicts={citationVerdicts}
        citations={citations}
        kind="state"
        body={body}
        nodes={stateNodes(body)}
        edges={stateEdges(body)}
        shapes={STATE_SHAPES}
        onRename={(id, label) => onBody(renameStateNode(body, id, label))}
        onReshape={(id, shape) => onBody(reshapeStateNode(body, id, shape))}
        onAdd={() => onBody(addStateNode(body))}
        onConnect={(from, to) => onBody(connectState(body, from, to))}
        onDelete={(index) => onBody(deleteStateEdge(body, index))}
      />
    );
  }
  return (
    <StructuredEditor
      citationVerdicts={citationVerdicts}
      citations={citations}
      kind="er"
      body={body}
      nodes={erNodes(body)}
      edges={erEdges(body)}
      shapes={[]}
      onRename={(id, label) => onBody(renameErNode(body, id, label))}
      onAdd={() => onBody(addErNode(body))}
      onConnect={(from, to) => onBody(connectEr(body, from, to))}
      onDelete={(index) => onBody(deleteErEdge(body, index))}
    />
  );
}

function MermaidBlock({
  body,
  onBody,
  locked,
  citationVerdicts,
  citations,
}: {
  body: string;
  onBody: (next: string) => void;
  /** A locked version or the Stack map: the canvas shows no editing controls and refuses writes. */
  locked?: boolean;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  citations?: CitationView[];
}) {
  const infraIds = React.useContext(InfraIdsContext);
  const parsed = visualEditorParse(body);
  const [mode, setMode] = React.useState<"text" | "visual" | "canvas">(parsed.ok ? "visual" : "text");
  const visual = mode === "visual" && parsed.ok;
  const kind = diagramKind(body);
  const canvasOk = kind.family === "flowchart" && canvasUnreadableReason(body) === null;
  const canvas = mode === "canvas" && canvasOk;

  return (
    <div data-testid="diagram-block" data-diagram-mode={canvas ? "canvas" : visual ? "visual" : "text"}>
      <div className="mb-2 flex gap-1 text-[12px]">
        <button
          type="button"
          data-testid="diagram-mode-text"
          aria-pressed={!visual}
          onClick={() => setMode("text")}
          className="rounded border border-control px-2 py-0.5"
        >
          Text
        </button>
        <button
          type="button"
          data-testid="diagram-mode-visual"
          aria-pressed={visual}
          onClick={() => setMode(visualEditorParse(body).ok ? "visual" : "text")}
          className="rounded border border-control px-2 py-0.5"
        >
          Visual
        </button>
        {canvasOk ? (
          <button
            type="button"
            data-testid="diagram-mode-canvas"
            aria-pressed={canvas}
            onClick={() => setMode("canvas")}
            className="rounded border border-control px-2 py-0.5"
          >
            Canvas
          </button>
        ) : null}
      </div>
      {canvas ? (
        <DiagramCanvas source={body} onSource={onBody} locked={locked} citationVerdicts={citationVerdicts} infraIds={infraIds} />
      ) : visual ? (
        <MermaidVisual body={body} onBody={onBody} citationVerdicts={citationVerdicts} citations={citations} />
      ) : (
        <div data-testid="diagram-text-editor" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
          <CitationList citations={citations ?? []} />
          {parsed.ok ? null : (
            <p data-testid="diagram-editor-note" className="mb-2 text-[13px] text-fg-2">
              {parsed.reason}
            </p>
          )}
          <textarea
            data-testid="diagram-source"
            aria-label={`${kind.typeName} source`}
            value={body}
            onChange={(event) => onBody(event.target.value)}
            spellCheck={false}
            className="w-full resize-y rounded-lg border border-control bg-surface-2 p-3 font-mono text-[12px] text-fg-2 outline-none"
          />
        </div>
      )}
    </div>
  );
}

function styleRecord(style: SketchStyle): Record<string, SketchStyle> | null {
  if (typeof style !== "object" || style === null || Array.isArray(style)) return null;
  return style;
}

function SketchBlock({
  body,
  onBody,
  citationVerdicts,
  citations,
}: {
  body: string;
  onBody: (next: string) => void;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  citations?: CitationView[];
}) {
  const parsed = parseSketch(body);
  if (!parsed.ok) return <SketchUnrendered source={body} reason={parsed.reason} />;
  const scene = parsed.scene;
  const commit = (next: SketchScene) => onBody(serialiseSketch(next));
  const [selected, setSelected] = React.useState(scene.shapes[0]?.id ?? "");
  const [from, setFrom] = React.useState(scene.shapes[0]?.id ?? "");
  const [to, setTo] = React.useState(scene.shapes[1]?.id ?? scene.shapes[0]?.id ?? "");
  const current = scene.shapes.find((shape) => shape.id === selected) ?? scene.shapes[0];
  const fromId = scene.shapes.some((shape) => shape.id === from) ? from : (scene.shapes[0]?.id ?? "");
  const toId = scene.shapes.some((shape) => shape.id === to) ? to : (scene.shapes[1]?.id ?? scene.shapes[0]?.id ?? "");

  function patchShape(id: string, patch: Partial<SketchShape>) {
    commit({ ...scene, shapes: scene.shapes.map((shape) => (shape.id === id ? { ...shape, ...patch } : shape)) });
  }

  function addShape(kind: ShapeKind) {
    const used = new Set(scene.shapes.map((shape) => shape.id));
    let id = "s1";
    for (let n = 1; n < 10000; n++) {
      if (!used.has(`s${n}`)) {
        id = `s${n}`;
        break;
      }
    }
    const shape: SketchShape = {
      id,
      kind,
      x: 24 + scene.shapes.length * 12,
      y: 24,
      w: kind === "text" ? 80 : 72,
      h: kind === "text" ? 24 : 48,
      label: kind === "text" ? "Text" : "",
      style: {},
    };
    commit({ ...scene, shapes: [...scene.shapes, shape] });
    setSelected(id);
  }

  return (
    <div data-testid="sketch-editor" className="my-3">
      <SketchDrawing
        scene={scene}
        citationVerdicts={citationVerdicts}
        citations={citations}
        onCommit={(id, patch) => {
          setSelected(id);
          patchShape(id, patch);
        }}
      />
      <div className="flex flex-wrap gap-1 text-[12px]">
        {SHAPE_KINDS.map((kind) => (
          <button key={kind} type="button" data-testid={`sketch-add-${kind}`} onClick={() => addShape(kind)} className="rounded border border-control px-2 py-0.5">
            Add {kind}
          </button>
        ))}
        <select aria-label="Arrow from" data-testid="sketch-arrow-from" value={fromId} onChange={(event) => setFrom(event.target.value)} className="rounded border border-control bg-surface px-1 py-0.5">
          {scene.shapes.map((shape) => (
            <option key={shape.id} value={shape.id}>{shape.id}</option>
          ))}
        </select>
        <select aria-label="Arrow to" data-testid="sketch-arrow-to" value={toId} onChange={(event) => setTo(event.target.value)} className="rounded border border-control bg-surface px-1 py-0.5">
          {scene.shapes.map((shape) => (
            <option key={shape.id} value={shape.id}>{shape.id}</option>
          ))}
        </select>
        <button
          type="button"
          data-testid="sketch-add-arrow"
          onClick={() => commit({ ...scene, arrows: [...scene.arrows, { from: fromId, to: toId }] })}
          className="rounded border border-control px-2 py-0.5"
        >
          Add arrow
        </button>
      </div>
      {current ? (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-[12px]" data-testid="sketch-inspector">
          <input
            aria-label={`Sketch label for ${current.id}`}
            value={current.label}
            onChange={(event) => patchShape(current.id, { label: event.target.value })}
            className="rounded border border-control bg-surface px-1.5 py-0.5"
          />
          <input
            aria-label={`Width for ${current.id}`}
            type="number"
            value={current.w}
            onChange={(event) => patchShape(current.id, { w: Number(event.target.value) })}
            className="w-16 rounded border border-control bg-surface px-1.5 py-0.5"
          />
          <input
            aria-label={`Height for ${current.id}`}
            type="number"
            value={current.h}
            onChange={(event) => patchShape(current.id, { h: Number(event.target.value) })}
            className="w-16 rounded border border-control bg-surface px-1.5 py-0.5"
          />
          <input
            aria-label={`Stroke for ${current.id}`}
            value={styleRecord(current.style)?.stroke && typeof styleRecord(current.style)?.stroke === "string" ? String(styleRecord(current.style)?.stroke) : ""}
            onChange={(event) => {
              const record = styleRecord(current.style);
              const style: SketchStyle = record ? { ...record, stroke: event.target.value } : { stroke: event.target.value };
              patchShape(current.id, { style });
            }}
            className="w-24 rounded border border-control bg-surface px-1.5 py-0.5"
          />
        </div>
      ) : null}
    </div>
  );
}

/** A list and its nested lists. A nested list draws inside its parent item, not as a sibling. */
function renderList(block: ListBlock, keyBase: string, nested: boolean): React.ReactNode {
  const items = block.items.map((item, idx) => (
    <li key={idx}>
      {inline(item.text, `${keyBase}-${idx}`)}
      {item.children.map((child, j) => renderList(child, `${keyBase}-${idx}-${j}`, true))}
    </li>
  ));
  const spacing = nested ? "mt-1" : "my-2";
  if (block.kind === "ol") {
    return (
      <ol
        key={keyBase}
        start={block.start === 1 ? undefined : block.start}
        className={`${spacing} list-decimal space-y-1 pl-5 text-[13px] text-fg-2`}
      >
        {items}
      </ol>
    );
  }
  return (
    <ul key={keyBase} className={`${spacing} list-disc space-y-1 pl-5 text-[13px] text-fg-2`}>
      {items}
    </ul>
  );
}

/** How a read-only sketch board drags (GRPH-3256). Absent: reader-local, as GRPH-3255
 *  pinned. `"off"`: no drag — a position this reader cannot save is not offered as a move
 *  that would be silently lost. A callback: drags stay in the reader, and each commit
 *  reports the fence's moved scene with its diagram index — the order `diagramBlocks`
 *  counts mermaid and sketch fences — so the caller can collect moves and save once. */
/** What to put beside a `##` heading: the heading's words in, a node or null out. */
export type HeadingAside = (text: string) => React.ReactNode;

export type BoardMoves = "off" | ((diagramIndex: number, scene: SketchScene) => void);

function MarkdownBody({
  source,
  citationVerdicts,
  byToken,
  onChange,
  diagramLocked,
  flowSource,
  boardMoves,
  headingAside,
}: {
  source: string;
  /** Keyed by the token as written. Omitted tokens are links that are not yet checked. */
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  /** Per-token check from the one document request. Absent means the caller supplied verdicts. */
  byToken?: ReadonlyMap<string, CitationView>;
  onChange?: (next: string) => void;
  /** An approved PRD: the visual editor names the rebaseline action and does not write. */
  diagramLocked?: { prdId: string };
  /** The document this body is shown in: a mind map branch or a board section can start a
   *  flow from it (GRPH-3255). Absent: the readers draw without the start control. */
  flowSource?: FlowSource;
  boardMoves?: BoardMoves;
  /** Something drawn at the right of a `##` heading, from its text; null draws none (GRPH-3684). */
  headingAside?: HeadingAside;
}) {
  const nodes: React.ReactNode[] = [];
  let key = 0;
  let diagramIndex = 0;
  const blocks = parseBlocks(source);
  const headingIds = uniqueAnchors(blocks.flatMap((b) => (b.kind === "heading" ? [b.text] : [])));
  let headingAt = 0;

  for (const block of blocks) {
    if (block.kind === "fence") {
      const { lang, body } = block;
      const thisFence = block.index;
      const thisDiagram = lang === "mermaid" || lang === "sketch" ? diagramIndex++ : -1;
      // A locked diagram still offers the editor so the refusal is visible on the
      // control the person used. The write is dropped; the body stays the baseline.
      const writeBody = onChange
        ? (next: string) => {
            if (diagramLocked) return;
            onChange(replaceDiagramFence(source, thisFence, next));
          }
        : undefined;
      const refusal = diagramLocked && writeBody
        ? <DiagramBaselineRefusal prdId={diagramLocked.prdId} />
        : null;
      const fenceCitations = byToken ? viewsFor(fenceCitationTokens(lang, body), byToken) : undefined;
      const place = (node: React.ReactNode) => {
        nodes.push(
          refusal
            ? <div key={key++}>{refusal}{node}</div>
            : <React.Fragment key={key++}>{node}</React.Fragment>,
        );
      };
      if (lang === "mermaid") {
        place(writeBody ? (
          <MermaidBlock body={body} onBody={writeBody} locked={Boolean(diagramLocked)} citationVerdicts={citationVerdicts} citations={fenceCitations} />
        ) : (
          <MermaidDiagram source={body} citationVerdicts={citationVerdicts} citations={fenceCitations} flowSource={flowSource} />
        ));
        continue;
      }
      if (lang === "sketch") {
        if (writeBody) {
          place(<SketchBlock body={body} onBody={writeBody} citationVerdicts={citationVerdicts} citations={fenceCitations} />);
        } else {
          const parsed = parseSketch(body);
          place(parsed.ok ? (
            <BoardReader
              scene={parsed.scene}
              flowSource={flowSource}
              citationVerdicts={citationVerdicts}
              citations={fenceCitations}
              noDrag={boardMoves === "off"}
              onMoved={typeof boardMoves === "function" ? (moved) => boardMoves(thisDiagram, moved) : undefined}
            />
          ) : (
            <SketchUnrendered source={body} reason={parsed.reason} />
          ));
        }
        continue;
      }
      nodes.push(<CodeFence key={key++} text={body} />);
      continue;
    }

    if (block.kind === "heading") {
      const level = block.level;
      const cls =
        level === 1
          ? "mt-4 mb-2 text-[19px] font-bold tracking-tight"
          : level === 2
            ? "mt-4 mb-1.5 text-[15px] font-semibold text-fg"
            : "mt-3 mb-1 text-[13px] font-semibold text-muted-2";
      const content = inline(block.text, `h${key}`);
      const aside = level === 2 && headingAside ? headingAside(block.text) : null;
      const heading = React.createElement(`h${level}`, { key: aside ? undefined : key++, id: headingIds[headingAt++], className: cls }, content);
      nodes.push(
        aside ? (
          <div key={key++} className="flex items-baseline justify-between gap-3">
            {heading}
            <span className="flex-none">{aside}</span>
          </div>
        ) : heading,
      );
      continue;
    }

    if (block.kind === "rule") {
      nodes.push(<hr key={key++} className="my-4 border-line-2" />);
      continue;
    }

    if (block.kind === "ol" || block.kind === "ul") {
      nodes.push(renderList(block, `list${key++}`, false));
      continue;
    }

    if (block.kind === "quote") {
      nodes.push(
        <blockquote
          key={key++}
          className="my-2 border-l-2 border-line-2 pl-3 text-[13px] leading-relaxed text-fg-2"
        >
          {inline(block.text, `q${key}`)}
        </blockquote>,
      );
      continue;
    }

    if (block.kind === "table") {
      // The box scrolls, not the page: a wide table overflows this wrapper alone.
      nodes.push(
        <div key={key++} data-testid="md-table-scroll" className="my-3 max-w-full overflow-x-auto">
          <table className="w-max min-w-full border-collapse text-[13px] text-fg-2">
            <thead>
              <tr>
                {block.header.map((cell, c) => (
                  <th
                    key={c}
                    className="border border-line-2 bg-surface-2 px-2 py-1 text-left font-semibold text-fg"
                  >
                    {inline(cell, `th${key}-${c}`)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, r) => (
                <tr key={r}>
                  {row.map((cell, c) => (
                    <td key={c} className="border border-line-2 px-2 py-1 align-top">
                      {inline(cell, `td${key}-${r}-${c}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    nodes.push(
      <p key={key++} className="my-2 text-[13px] leading-relaxed text-fg-2">
        {inline(block.text, `p${key}`)}
      </p>,
    );
  }

  return (
    <CitationLookupContext.Provider value={{ citationVerdicts, byToken }}>
      <div>{nodes}</div>
    </CitationLookupContext.Provider>
  );
}

function useCitationProjectId(): { projectId: string; pending: boolean } {
  const { pathname } = useLocation();
  const projects = useProjects();
  if (projects.isPending) return { projectId: "", pending: true };
  const list = projects.data ?? [];
  const tag = tagFromPath(pathname);
  if (tag) {
    const match = list.find((project) => project.tag?.toLowerCase() === tag.toLowerCase());
    return { projectId: match?.id ?? "", pending: false };
  }
  const last = lastProjectTag();
  const fallback = list.find((project) => project.tag === last) ?? list[0];
  return { projectId: fallback?.id ?? "", pending: false };
}

/** Bare written ids (`redis`) for infrastructure entries of the project's map. */
function bareInfraIds(rows: readonly SpecStackId[] | undefined): ReadonlySet<string> | undefined {
  if (!rows) return undefined;
  const out = new Set<string>();
  for (const row of rows) {
    if (row.id.startsWith("infra:") && row.id.length > "infra:".length) {
      out.add(row.id.slice("infra:".length));
    }
  }
  return out;
}

/** Loads the project's infra ids when a QueryClient and a router are present.
 *  Markdown tests that render without those keep drawing, with no bare-id stores. */
function MarkdownInfraIds({ children }: { children: React.ReactNode }) {
  const client = React.useContext(QueryClientContext);
  const inRouter = useInRouterContext();
  if (!client || !inRouter) return <>{children}</>;
  return <MarkdownInfraIdsReady>{children}</MarkdownInfraIdsReady>;
}

function MarkdownInfraIdsReady({ children }: { children: React.ReactNode }) {
  const { projectId } = useCitationProjectId();
  const { data } = useSpecStackIds(projectId || undefined);
  const ids = React.useMemo(() => bareInfraIds(data?.ids), [data]);
  return <InfraIdsContext.Provider value={ids}>{children}</InfraIdsContext.Provider>;
}

function stateFor(
  token: string,
  projectId: string,
  projectsPending: boolean,
  query: { isError: boolean; data: DiagramCitationBatch | undefined },
): CitationView {
  // Still finding the project, or the one request has not answered: checking.
  // A failed request is could-not-check, which is neither resolved nor unresolved.
  if (projectsPending) return { token, state: "checking", reason: "" };
  if (!projectId || query.isError) return { token, state: "could-not-check", reason: "" };
  if (!query.data) return { token, state: "checking", reason: "" };
  const row = query.data.citations.find((citation) => citation.token === token);
  if (!row || (row.status !== "resolved" && row.status !== "unresolved")) {
    return { token, state: "could-not-check", reason: "" };
  }
  if (row.status === "resolved") return { token, state: "resolved", reason: "", label: row.label, spec: row.spec };
  return { token, state: "unresolved", reason: row.reason };
}

function verdictsFromViews(byToken: ReadonlyMap<string, CitationView>): Record<string, CitationVerdict> | undefined {
  const out: Record<string, CitationVerdict> = {};
  for (const view of byToken.values()) {
    if (view.state === "resolved") out[view.token] = { resolved: true, label: view.label, spec: view.spec };
    else if (view.state === "unresolved") out[view.token] = { resolved: false, reason: view.reason };
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

function MarkdownResolving({
  source,
  tokens,
  onChange,
  diagramLocked,
  flowSource,
  boardMoves,
  headingAside,
}: {
  source: string;
  tokens: readonly string[];
  onChange?: (next: string) => void;
  diagramLocked?: { prdId: string };
  flowSource?: FlowSource;
  boardMoves?: BoardMoves;
  /** Something drawn at the right of a `##` heading, from its text; null draws none (GRPH-3684). */
  headingAside?: HeadingAside;
}) {
  const { projectId, pending } = useCitationProjectId();
  const query = useDiagramCitations(projectId, tokens);
  const byToken = new Map<string, CitationView>();
  for (const token of tokens) {
    byToken.set(token, stateFor(token, projectId, pending, query));
  }
  return (
    <MarkdownBody
      source={source}
      citationVerdicts={verdictsFromViews(byToken)}
      byToken={byToken}
      onChange={onChange}
      diagramLocked={diagramLocked}
      flowSource={flowSource}
      boardMoves={boardMoves}
      headingAside={headingAside}
    />
  );
}

export function Markdown({
  source,
  citationVerdicts,
  onChange,
  diagramLocked,
  flowSource,
  boardMoves,
  headingAside,
}: {
  source: string;
  /** Keyed by the token as written. When set, the caller already checked; no request is made. */
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  onChange?: (next: string) => void;
  /** An approved PRD: the visual editor names the rebaseline action and does not write. */
  diagramLocked?: { prdId: string };
  /** The document this body is shown in (GRPH-3255): mind map branches and board sections
   *  offer to start a flow from it. Absent: the readers draw without the start control. */
  flowSource?: FlowSource;
  /** How read-only sketch boards drag in this document (GRPH-3256). Absent: reader-local. */
  boardMoves?: BoardMoves;
  /** Something drawn at the right of a `##` heading, from its text; null draws none (GRPH-3684). */
  headingAside?: HeadingAside;
}) {
  const tokens = React.useMemo(() => documentCitationTokens(source), [source]);
  // A caller that already holds verdicts, or a document with nothing to check, draws
  // without a request and without looking up the project.
  if (citationVerdicts || tokens.length === 0) {
    return (
      <MarkdownInfraIds>
        <MarkdownBody
          source={source}
          citationVerdicts={citationVerdicts}
          onChange={onChange}
          diagramLocked={diagramLocked}
          flowSource={flowSource}
          boardMoves={boardMoves}
          headingAside={headingAside}
        />
      </MarkdownInfraIds>
    );
  }
  return (
    <MarkdownInfraIds>
      <MarkdownResolving
        source={source}
        tokens={tokens}
        onChange={onChange}
        diagramLocked={diagramLocked}
        flowSource={flowSource}
        boardMoves={boardMoves}
        headingAside={headingAside}
      />
    </MarkdownInfraIds>
  );
}
