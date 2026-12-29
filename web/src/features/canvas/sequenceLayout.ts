/**
 * GRPH-3254 — where everything in a sequence drawing goes. Pure: the same text, "Show"
 * choice and fold state always give the same picture.
 *
 * Columns are sized once from the WHOLE diagram — each participant's name and every
 * message that crosses a gap — so a fold or a "Show" choice never moves a lifeline
 * sideways. Step numbers are counted once over the whole diagram for the same reason.
 * Only the rows depend on what is shown and what is folded.
 */

import {
  sequenceNumbers,
  type SequenceBlock,
  type SequenceDiagram,
  type SequenceItem,
  type SequenceMessage,
  type SequenceNote,
  type VisibleSequence,
} from "@/lib/canvas";
import { splitLabel, type CitationToken, type CitationVerdict } from "@/lib/markdown";

/** Width budget of one character at the type scale's small role (11px). */
export const SEQUENCE_CHAR_W = 6;
/** Height of one line of label text. */
export const SEQUENCE_LINE_H = 14;

const NAME_WRAP = 18;
const MESSAGE_WRAP = 30;
const NOTE_WRAP = 30;
const EDGE = 8;
const INSET = 8;
const NAME_PAD = 12;
const MIN_BOX_W = 72;
const MIN_GAP = 88;
const LABEL_ROOM = 28;
const SELF_W = 28;
const SECTION_H = 26;
const BLOCK_HEAD_H = 24;
const BRANCH_H = 22;
const FOLD_ROOM = 26;
const HINT_CHARS = 18;

export type SequenceCitationState = "resolved" | "unresolved" | "unchecked";

export interface SequenceCitation {
  token: CitationToken;
  state: SequenceCitationState;
  /** Why it did not resolve; null unless `state` is `unresolved`. */
  reason: string | null;
}

/** One run of a drawn line: plain text, a step number, a citation link or its unresolved mark. */
export interface SequenceRun {
  kind: "plain" | "number" | "citation" | "mark";
  text: string;
  citation?: SequenceCitation;
}

export interface SequenceLine {
  runs: SequenceRun[];
  chars: number;
}

export interface LaidParticipant {
  id: string;
  label: string;
  actor: boolean;
  /** Centre of the box and of the lifeline. */
  x: number;
  y: number;
  w: number;
  h: number;
  lines: string[];
}

export interface LaidLabel {
  x: number;
  anchor: "start" | "middle";
  y: number;
  w: number;
  h: number;
  lines: SequenceLine[];
}

export interface LaidMessage {
  key: string;
  message: SequenceMessage;
  /** The step's autonumber over the whole diagram; null without `autonumber`. */
  number: number | null;
  y: number;
  h: number;
  x1: number;
  x2: number;
  arrowY: number;
  self: boolean;
  loopH: number;
  label: LaidLabel;
}

export interface LaidNote {
  key: string;
  note: SequenceNote;
  x: number;
  y: number;
  w: number;
  h: number;
  lines: SequenceLine[];
}

export interface LaidBranch {
  key: string;
  label: string;
  y: number;
}

export interface LaidBlock {
  id: string;
  blockKind: SequenceBlock["blockKind"];
  /** The header's words: the kind and its label. */
  label: string;
  closed: boolean;
  /** Steps inside, shown as a count while the block is closed. */
  steps: number;
  depth: number;
  x: number;
  y: number;
  w: number;
  h: number;
  headerH: number;
  /** The `else` dividers inside an open block. */
  branches: LaidBranch[];
}

export interface LaidSection {
  id: string;
  name: string;
  /** Null when the diagram has no sections to tell apart: one unnamed section draws no header. */
  header: { y: number; h: number } | null;
  closed: boolean;
  steps: number;
  y: number;
  h: number;
  messages: LaidMessage[];
  notes: LaidNote[];
  blocks: LaidBlock[];
}

export interface SequenceLayout {
  width: number;
  height: number;
  lifelineTop: number;
  lifelineBottom: number;
  participants: LaidParticipant[];
  sections: LaidSection[];
}

function citationOf(
  token: CitationToken,
  verdicts: Readonly<Record<string, CitationVerdict>> | undefined,
): SequenceCitation {
  const verdict = verdicts?.[token.raw];
  if (!verdict) return { token, state: "unchecked", reason: null };
  if (verdict.resolved) return { token, state: "resolved", reason: null };
  return { token, state: "unresolved", reason: verdict.reason?.trim() || "unresolved" };
}

type Atom = SequenceRun[];

/** The unbreakable pieces of one paragraph: a word, or a word glued to a citation. */
function atomsOf(
  paragraph: string,
  verdicts: Readonly<Record<string, CitationVerdict>> | undefined,
): Atom[] {
  const atoms: Atom[] = [];
  let current: Atom = [];
  const close = (): void => {
    if (current.length) atoms.push(current);
    current = [];
  };
  for (const part of splitLabel(paragraph)) {
    if (part.token) {
      const citation = citationOf(part.token, verdicts);
      current.push({ kind: "citation", text: part.token.raw, citation });
      if (citation.state === "unresolved") {
        close();
        for (const word of `— unresolved: ${citation.reason}`.split(/\s+/)) {
          if (word) atoms.push([{ kind: "mark", text: word }]);
        }
      }
      continue;
    }
    for (const chunk of part.text.split(/(\s+)/)) {
      if (chunk === "") continue;
      if (/^\s+$/.test(chunk)) close();
      else current.push({ kind: "plain", text: chunk });
    }
  }
  close();
  return atoms;
}

function addRun(runs: SequenceRun[], run: SequenceRun): void {
  const last = runs[runs.length - 1];
  if (last && last.kind === run.kind && run.kind !== "citation" && run.kind !== "number") {
    last.text += run.text;
    return;
  }
  runs.push({ ...run });
}

function addSpace(runs: SequenceRun[]): void {
  const last = runs[runs.length - 1];
  if (last && (last.kind === "plain" || last.kind === "mark")) last.text += " ";
  else runs.push({ kind: "plain", text: " " });
}

/**
 * Wrap a label to `max` characters a line. A `\n` (Mermaid's `<br/>`) always breaks. A
 * word longer than the line stays whole on a line of its own, and a citation is never
 * split. `lead` (a step number) opens the first line.
 */
export function wrapSequenceText(
  text: string,
  max: number,
  verdicts?: Readonly<Record<string, CitationVerdict>>,
  lead?: string,
): SequenceLine[] {
  const lines: SequenceLine[] = [];
  let pendingLead = lead ? lead : null;
  for (const paragraph of text.split("\n")) {
    let runs: SequenceRun[] = [];
    let chars = 0;
    let filled = false;
    // The step number is not counted against the line: a message wraps the same with
    // and without `autonumber`.
    let lead = 0;
    if (pendingLead) {
      runs.push({ kind: "number", text: pendingLead });
      chars = pendingLead.length;
      lead = chars;
      pendingLead = null;
    }
    for (const atom of atomsOf(paragraph, verdicts)) {
      const length = atom.reduce((sum, run) => sum + run.text.length, 0);
      if (filled && chars - lead + 1 + length > max) {
        lead = 0;
        lines.push({ runs, chars });
        runs = [];
        chars = 0;
        filled = false;
      }
      if (filled) {
        addSpace(runs);
        chars += 1;
      }
      for (const run of atom) addRun(runs, run);
      chars += length;
      filled = true;
    }
    if (runs.length) lines.push({ runs, chars });
  }
  return lines;
}

function wrapPlain(text: string, max: number): string[] {
  const lines = wrapSequenceText(text, max).map((line) => line.runs.map((run) => run.text).join(""));
  return lines.length ? lines : [""];
}

function widthOf(lines: readonly { chars: number }[]): number {
  return Math.ceil(lines.reduce((most, line) => Math.max(most, line.chars), 0) * SEQUENCE_CHAR_W);
}

function messageLines(
  message: SequenceMessage,
  numbers: ReadonlyMap<SequenceMessage, number>,
  verdicts: Readonly<Record<string, CitationVerdict>> | undefined,
): SequenceLine[] {
  const number = numbers.get(message);
  return wrapSequenceText(message.text, MESSAGE_WRAP, verdicts, number === undefined ? undefined : `${number}. `);
}

function countSteps(items: SequenceItem[]): number {
  let n = 0;
  for (const item of items) {
    if (item.kind === "message") n += 1;
    else if (item.kind === "block") for (const branch of item.branches) n += countSteps(branch.items);
  }
  return n;
}

/** The words on a block's header. An alt filtered to one `else` branch says so. */
function blockHeader(block: SequenceBlock): string {
  if (block.blockKind !== "alt") return `${block.blockKind}${block.label ? ` ${block.label}` : ""}`;
  const first = block.branches[0];
  if (first && first.label !== block.label) return `else${first.label ? ` ${first.label}` : ""}`;
  return `alt${block.label ? ` ${block.label}` : ""}`;
}

function branchHeader(label: string): string {
  return `else${label ? ` ${label}` : ""}`;
}

interface Columns {
  width: number;
  xs: number[];
  heads: { lines: string[]; w: number; h: number }[];
}

function columnsOf(
  diagram: SequenceDiagram,
  numbers: ReadonlyMap<SequenceMessage, number>,
  verdicts: Readonly<Record<string, CitationVerdict>> | undefined,
): Columns {
  const heads = diagram.participants.map((p) => {
    const lines = p.label.split("\n").flatMap((line) => wrapPlain(line, NAME_WRAP));
    const longest = lines.reduce((most, line) => Math.max(most, line.length), 0);
    return {
      lines,
      w: Math.max(MIN_BOX_W, Math.ceil(longest * SEQUENCE_CHAR_W) + NAME_PAD * 2),
      h: lines.length * SEQUENCE_LINE_H + 14,
    };
  });
  const count = heads.length;
  const indexOf = new Map(diagram.participants.map((p, i) => [p.id, i]));
  const gaps: number[] = [];
  for (let i = 0; i + 1 < count; i++) {
    gaps.push(Math.max(MIN_GAP, Math.ceil((heads[i].w + heads[i + 1].w) / 2) + 16));
  }
  let rightRoom = 0;
  let depth = 0;
  let wide = 0;
  const spans: { lo: number; hi: number; need: number }[] = [];

  const walk = (items: SequenceItem[], at: number): void => {
    for (const item of items) {
      if (item.kind === "message") {
        const w = widthOf(messageLines(item, numbers, verdicts));
        const a = indexOf.get(item.from) ?? 0;
        const b = indexOf.get(item.to) ?? 0;
        const lo = Math.min(a, b);
        const hi = Math.max(a, b);
        if (lo === hi) {
          const need = SELF_W + 8 + w + 12;
          if (lo < count - 1) gaps[lo] = Math.max(gaps[lo], need);
          else rightRoom = Math.max(rightRoom, need);
        } else if (hi - lo === 1) {
          gaps[lo] = Math.max(gaps[lo], w + LABEL_ROOM);
        } else {
          spans.push({ lo, hi, need: w + LABEL_ROOM });
        }
        continue;
      }
      if (item.kind === "note") {
        wide = Math.max(wide, widthOf(wrapSequenceText(item.text, NOTE_WRAP, verdicts)) + 16 + EDGE * 2);
        continue;
      }
      depth = Math.max(depth, at + 1);
      const side = (EDGE + at * INSET) * 2 + FOLD_ROOM + 12;
      const head = `${item.blockKind} ${item.label}`.length + HINT_CHARS;
      wide = Math.max(wide, side + Math.ceil(head * SEQUENCE_CHAR_W));
      for (const branch of item.branches) {
        wide = Math.max(wide, side + Math.ceil(branchHeader(branch.label).length * SEQUENCE_CHAR_W));
        walk(branch.items, at + 1);
      }
    }
  };
  for (const section of diagram.sections) {
    wide = Math.max(
      wide,
      EDGE * 2 + FOLD_ROOM + 12 + Math.ceil(((section.name ?? "Steps").length + HINT_CHARS) * (SEQUENCE_CHAR_W + 0.6)),
    );
    walk(section.items, 0);
  }
  for (const span of spans) {
    let total = 0;
    for (let i = span.lo; i < span.hi; i++) total += gaps[i];
    if (total >= span.need) continue;
    const add = Math.ceil((span.need - total) / (span.hi - span.lo));
    for (let i = span.lo; i < span.hi; i++) gaps[i] += add;
  }

  // The innermost block's border still clears the first and last lifeline.
  const clear = EDGE + depth * INSET + 16;
  const first = count ? Math.max(clear, EDGE + Math.ceil(heads[0].w / 2)) : EDGE;
  const xs: number[] = [];
  let x = first;
  for (let i = 0; i < count; i++) {
    xs.push(x);
    if (i < gaps.length) x += gaps[i];
  }
  const lastX = count ? xs[count - 1] : EDGE;
  const right = count ? Math.max(clear, EDGE + Math.ceil(heads[count - 1].w / 2), rightRoom + EDGE) : EDGE;
  const natural = lastX + right;
  const width = Math.max(natural, wide, 240);
  // A header or a note wider than the columns: keep the columns in the middle.
  const shift = Math.floor((width - natural) / 2);
  return { width, xs: xs.map((value) => value + shift), heads };
}

function notePlace(
  place: string,
  w: number,
  xOf: (id: string) => number | null,
  width: number,
): { x: number; w: number } {
  const clamp = (x: number, boxW: number): number => Math.max(EDGE, Math.min(x, width - EDGE - boxW));
  const beside = /^(left|right) of\s+(.+)$/i.exec(place);
  if (beside) {
    const at = xOf(beside[2].trim());
    if (at !== null) {
      return { x: clamp(beside[1].toLowerCase() === "left" ? at - 10 - w : at + 10, w), w };
    }
  }
  const over = /^over\s+(.+)$/i.exec(place);
  const ats = (over ? over[1].split(",") : [])
    .map((id) => xOf(id.trim()))
    .filter((value): value is number => value !== null);
  if (ats.length === 0) return { x: clamp((width - w) / 2, w), w };
  const lo = Math.min(...ats);
  const hi = Math.max(...ats);
  const boxW = Math.min(Math.max(w, hi - lo + 24), width - EDGE * 2);
  return { x: clamp((lo + hi) / 2 - boxW / 2, boxW), w: boxW };
}

/**
 * Lay the drawing out. `diagram` is the whole text and fixes the columns and the step
 * numbers; `visible` is what "Show" keeps and `closed` what the reader folded, and they
 * fix the rows.
 */
export function layoutSequence(
  diagram: SequenceDiagram,
  visible: VisibleSequence,
  closed: ReadonlySet<string>,
  verdicts?: Readonly<Record<string, CitationVerdict>>,
): SequenceLayout {
  const numbers = sequenceNumbers(diagram);
  const { width, xs, heads } = columnsOf(diagram, numbers, verdicts);
  const headH = heads.reduce((most, head) => Math.max(most, head.h), 0);
  const participants: LaidParticipant[] = diagram.participants.map((p, i) => ({
    id: p.id,
    label: p.label,
    actor: p.actor,
    x: xs[i],
    y: EDGE,
    w: heads[i].w,
    h: headH,
    lines: heads[i].lines,
  }));
  const xById = new Map(participants.map((p) => [p.id, p.x]));
  const xOf = (id: string): number | null => xById.get(id) ?? null;
  const lifelineTop = EDGE + headH;
  const headers = diagram.sections.length > 1 || diagram.sections.some((section) => section.name !== null);

  let y = lifelineTop + 10;
  const sections: LaidSection[] = [];

  for (const section of visible.sections) {
    const laid: LaidSection = {
      id: section.id,
      name: section.name ?? "Steps",
      header: null,
      closed: headers && closed.has(section.id),
      steps: countSteps(section.items),
      y,
      h: 0,
      messages: [],
      notes: [],
      blocks: [],
    };
    if (headers) {
      laid.header = { y, h: SECTION_H };
      y += SECTION_H;
    }

    const walk = (items: SequenceItem[], depth: number): void => {
      for (const item of items) {
        if (item.kind === "message") {
          const lines = messageLines(item, numbers, verdicts);
          const labelW = widthOf(lines);
          const labelH = lines.length * SEQUENCE_LINE_H;
          const x1 = xOf(item.from) ?? EDGE;
          const x2 = xOf(item.to) ?? EDGE;
          const self = item.from === item.to;
          const key = `${section.id}-m${laid.messages.length}`;
          const number = numbers.get(item) ?? null;
          if (self) {
            const boxH = Math.max(labelH, 20);
            laid.messages.push({
              key,
              message: item,
              number,
              y,
              h: boxH + 14,
              x1,
              x2,
              arrowY: y + 9,
              self,
              loopH: boxH - 6,
              label: { x: x1 + SELF_W + 8, anchor: "start", y: y + 6, w: labelW, h: labelH, lines },
            });
            y += boxH + 14;
          } else {
            laid.messages.push({
              key,
              message: item,
              number,
              y,
              h: labelH + 22,
              x1,
              x2,
              arrowY: y + 6 + labelH + 6,
              self,
              loopH: 0,
              label: { x: (x1 + x2) / 2, anchor: "middle", y: y + 6, w: labelW, h: labelH, lines },
            });
            y += labelH + 22;
          }
          continue;
        }
        if (item.kind === "note") {
          const lines = wrapSequenceText(item.text, NOTE_WRAP, verdicts);
          const h = Math.max(lines.length, 1) * SEQUENCE_LINE_H + 10;
          const placed = notePlace(item.place, widthOf(lines) + 16, xOf, width);
          laid.notes.push({
            key: `${section.id}-n${laid.notes.length}`,
            note: item,
            x: placed.x,
            y: y + 5,
            w: placed.w,
            h,
            lines,
          });
          y += h + 10;
          continue;
        }
        const x = EDGE + depth * INSET;
        const block: LaidBlock = {
          id: item.id,
          blockKind: item.blockKind,
          label: blockHeader(item),
          closed: closed.has(item.id),
          steps: item.branches.reduce((sum, branch) => sum + countSteps(branch.items), 0),
          depth,
          x,
          y,
          w: width - x * 2,
          h: 0,
          headerH: BLOCK_HEAD_H,
          branches: [],
        };
        laid.blocks.push(block);
        y += BLOCK_HEAD_H;
        if (!block.closed) {
          item.branches.forEach((branch, i) => {
            if (i > 0) {
              block.branches.push({ key: `${item.id}-${i}`, label: branchHeader(branch.label), y });
              y += BRANCH_H;
            }
            walk(branch.items, depth + 1);
          });
          y += 6;
        }
        block.h = y - block.y;
        y += 6;
      }
    };

    if (!laid.closed) {
      y += 4;
      walk(section.items, 0);
    }
    laid.h = y - laid.y;
    y += 4;
    sections.push(laid);
  }

  const lifelineBottom = y + 4;
  return { width, height: lifelineBottom + EDGE, lifelineTop, lifelineBottom, participants, sections };
}
