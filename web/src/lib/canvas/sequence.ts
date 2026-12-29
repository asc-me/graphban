/**
 * Read a sequence diagram in sections that fold, and pick one path through it (GRPH-3254).
 *
 * Sections come from `%% section "Name"` comment lines — the same convention as `%% flow`
 * and `%% group` in read.ts — and from Mermaid's own `alt`, `opt` and `loop` blocks.
 * The first branch of an `alt` is the working path; each `else` branch is one failure,
 * named by its label. A loop (and an opt) is part of the working path.
 */

import { blankFrontMatter } from "./read";

export interface SequenceParticipant {
  id: string;
  label: string;
  actor: boolean;
}

export interface SequenceMessage {
  kind: "message";
  from: string;
  to: string;
  arrow: string;
  text: string;
}

export interface SequenceNote {
  kind: "note";
  place: string;
  text: string;
}

export interface SequenceBranch {
  label: string;
  items: SequenceItem[];
}

export interface SequenceBlock {
  kind: "block";
  id: string;
  blockKind: "alt" | "opt" | "loop";
  label: string;
  branches: SequenceBranch[];
}

export type SequenceItem = SequenceMessage | SequenceNote | SequenceBlock;

export interface SequenceSection {
  id: string;
  name: string | null;
  items: SequenceItem[];
}

export interface SequenceAutonumber {
  start: number;
  step: number;
}

export interface SequenceDiagram {
  participants: SequenceParticipant[];
  sections: SequenceSection[];
  title: string | null;
  autonumber: SequenceAutonumber | null;
}

export interface SequenceFailure {
  /** `${blockId}:${branchIndex}` — stable for the same text. */
  id: string;
  blockId: string;
  branchIndex: number;
  name: string;
}

export type SequenceShow =
  | { kind: "all" }
  | { kind: "working" }
  | { kind: "failure"; id: string };

export interface VisibleSequence {
  participants: SequenceParticipant[];
  sections: SequenceSection[];
  title: string | null;
  autonumber: SequenceAutonumber | null;
  /** True when a failure was chosen: the request stops at the end of its branch. */
  stops: boolean;
}

const SECTION_LINE = /^section\s+"([^"]+)"\s*$/;
const PARTICIPANT = /^(participant|actor)\s+([A-Za-z_][\w-]*)(?:\s+as\s+(\S.*))?$/;
// The sender is lazy: a greedy id would eat the first hyphen of a `-->>` arrow.
const MESSAGE =
  /^([A-Za-z_][\w-]*?)\s*(<<-->>|<<->>|-->>|->>|-->|->|--x|-x|--\)|-\))\s*[+-]?([A-Za-z_][\w-]*)\s*:\s*(.*)$/;
const NOTE = /^Note\s+(over\s+[^:]+|left of\s+[^:]+|right of\s+[^:]+)\s*:\s*(.*)$/i;
const TITLE = /^title\s*:?\s+(\S.*)$/;
const AUTONUMBER = /^autonumber(?:\s+(\d+)(?:\s+(\d+))?)?\s*$/;
const SKIP = /^(?:activate|deactivate|accTitle|accDescr|links)\b/;
const BLOCK_OPEN = /^(alt|opt|loop)\s+(.+)$/;
const SECTION_WORD = /^section\b/;

/** Mermaid writes `#35;` for `#` and `<br/>` for a line break. Show the character, not the code. */
export function decodeSequenceText(text: string): string {
  return text
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/#(\d+);/g, (_, n: string) => String.fromCharCode(Number(n)));
}

function stripQuotes(label: string): string {
  const trimmed = label.trim();
  if (trimmed.length >= 2 && trimmed.startsWith('"') && trimmed.endsWith('"')) {
    return trimmed.slice(1, -1);
  }
  return trimmed;
}
const ELSE_LINE = /^else\s*(.*)$/;
const UNSUPPORTED_BLOCK = /^(par|and|critical|option|break|rect|box)\b/;

interface ParsedSequence {
  isSequence: boolean;
  diagram: SequenceDiagram | null;
  problem: string | null;
}

function parseSequence(source: string): ParsedSequence {
  const lines = blankFrontMatter(source).split("\n");
  const headerIndex = lines.findIndex((line) => line.trim() !== "" && !line.trim().startsWith("%%"));
  if (headerIndex < 0 || !/^sequenceDiagram\b/i.test(lines[headerIndex].trim())) {
    return { isSequence: false, diagram: null, problem: null };
  }

  const participants: SequenceParticipant[] = [];
  const sections: SequenceSection[] = [];
  let section: SequenceSection | null = null;
  let sectionCount = 0;
  let blockCount = 0;
  const stack: SequenceBlock[] = [];
  let problem: string | null = null;
  let title: string | null = null;
  let autonumber: SequenceAutonumber | null = null;

  const participant = (id: string, label: string | null, actor: boolean): void => {
    const existing = participants.find((p) => p.id === id);
    if (existing) {
      if (label && existing.label === existing.id) existing.label = label;
      existing.actor = existing.actor || actor;
      return;
    }
    participants.push({ id, label: label ?? id, actor });
  };
  const here = (): SequenceItem[] => {
    if (stack.length) {
      const block = stack[stack.length - 1];
      return block.branches[block.branches.length - 1].items;
    }
    if (!section) {
      section = { id: `s${sectionCount++}`, name: null, items: [] };
      sections.push(section);
    }
    return section.items;
  };
  const fail = (detail: string): void => {
    if (problem === null) problem = detail;
  };

  for (let n = headerIndex + 1; n < lines.length && problem === null; n++) {
    const text = lines[n].trim();
    if (text === "") continue;
    if (text.startsWith("%%")) {
      const rest = text.slice(2).trim();
      if (SECTION_WORD.test(rest)) {
        const named = SECTION_LINE.exec(rest);
        if (!named) {
          fail(`line ${n + 1}: could not read the line: ${text}`);
          continue;
        }
        if (stack.length > 0) {
          fail(`line ${n + 1}: a %% section line sits inside a block`);
          continue;
        }
        section = { id: `s${sectionCount++}`, name: decodeSequenceText(named[1]), items: [] };
        sections.push(section);
      }
      continue;
    }
    const declared = PARTICIPANT.exec(text);
    if (declared) {
      const raw = declared[3] ? decodeSequenceText(stripQuotes(declared[3])) : null;
      participant(declared[2], raw, declared[1] === "actor");
      continue;
    }
    const message = MESSAGE.exec(text);
    if (message) {
      participant(message[1], null, false);
      participant(message[3], null, false);
      here().push({
        kind: "message",
        from: message[1],
        to: message[3],
        arrow: message[2],
        text: decodeSequenceText(message[4].trim()),
      });
      continue;
    }
    const note = NOTE.exec(text);
    if (note) {
      here().push({ kind: "note", place: note[1].trim(), text: decodeSequenceText(note[2].trim()) });
      continue;
    }
    const titled = TITLE.exec(text);
    if (titled) {
      title = decodeSequenceText(titled[1].trim());
      continue;
    }
    const numbered = AUTONUMBER.exec(text);
    if (numbered) {
      autonumber = {
        start: numbered[1] ? Number(numbered[1]) : 1,
        step: numbered[2] ? Number(numbered[2]) : 1,
      };
      continue;
    }
    if (SKIP.test(text)) continue;
    const opened = BLOCK_OPEN.exec(text);
    if (opened) {
      const blockKind = opened[1] as "alt" | "opt" | "loop";
      const label = decodeSequenceText(opened[2].trim());
      const block: SequenceBlock = {
        kind: "block",
        id: `b${blockCount++}`,
        blockKind,
        label,
        branches: [{ label: blockKind === "alt" ? label : "", items: [] }],
      };
      here().push(block);
      stack.push(block);
      continue;
    }
    const otherwise = ELSE_LINE.exec(text);
    if (otherwise) {
      const top = stack[stack.length - 1];
      if (!top || top.blockKind !== "alt") {
        fail(`line ${n + 1}: else outside an alt block`);
        continue;
      }
      top.branches.push({ label: decodeSequenceText(otherwise[1].trim()), items: [] });
      continue;
    }
    if (text === "end") {
      if (stack.length === 0) fail(`line ${n + 1} closes a block that was never opened`);
      else stack.pop();
      continue;
    }
    const unsupported = UNSUPPORTED_BLOCK.exec(text);
    if (unsupported) {
      fail(`the canvas does not read ${unsupported[1]} blocks in a sequenceDiagram yet`);
      continue;
    }
    fail(`the canvas cannot read line ${n + 1}: ${text}`);
  }
  if (problem === null && stack.length > 0) problem = "a block is not closed with end";
  if (problem !== null) return { isSequence: true, diagram: null, problem };
  return { isSequence: true, diagram: { participants, sections, title, autonumber }, problem: null };
}

/** Parse a sequenceDiagram body. Returns null when the text is not one, or cannot be read yet. */
export function readSequenceDiagram(source: string): SequenceDiagram | null {
  return parseSequence(source).diagram;
}

/**
 * Why the sequence reader cannot read this body, or null when the source is not a
 * sequenceDiagram or reads fine. A body it cannot read is still drawn by Mermaid.
 */
export function sequenceUnreadableReason(source: string): string | null {
  const parsed = parseSequence(source);
  return parsed.isSequence ? parsed.problem : null;
}

function walkBlocks(items: SequenceItem[], visit: (block: SequenceBlock) => void): void {
  for (const item of items) {
    if (item.kind !== "block") continue;
    visit(item);
    for (const branch of item.branches) walkBlocks(branch.items, visit);
  }
}

/** Every else branch of every alt, in the order the text writes them, with a unique name. */
export function sequenceFailures(diagram: SequenceDiagram): SequenceFailure[] {
  const out: (SequenceFailure & { blockLabel: string; sectionName: string | null })[] = [];
  for (const section of diagram.sections) {
    walkBlocks(section.items, (block) => {
      if (block.blockKind !== "alt") return;
      for (let i = 1; i < block.branches.length; i++) {
        out.push({
          id: `${block.id}:${i}`,
          blockId: block.id,
          branchIndex: i,
          name: block.branches[i].label || `else ${i}`,
          blockLabel: block.label,
          sectionName: section.name,
        });
      }
    });
  }
  const colliding = (names: string[]): boolean => new Set(names).size !== names.length;
  let names = out.map((failure) => failure.name);
  if (colliding(names)) {
    names = out.map((failure) =>
      failure.blockLabel ? `${failure.blockLabel} — ${failure.name}` : `${failure.name} (${failure.blockId})`,
    );
  }
  if (colliding(names)) {
    names = out.map((failure, i) =>
      failure.sectionName ? `${failure.sectionName} — ${names[i]}` : names[i],
    );
  }
  if (colliding(names)) {
    const seen = new Map<string, number>();
    const total = new Map<string, number>();
    for (const name of names) total.set(name, (total.get(name) ?? 0) + 1);
    names = names.map((name) => {
      if ((total.get(name) ?? 0) <= 1) return name;
      const n = (seen.get(name) ?? 0) + 1;
      seen.set(name, n);
      return `${name} (${n})`;
    });
  }
  return out.map((failure, i) => ({
    id: failure.id,
    blockId: failure.blockId,
    branchIndex: failure.branchIndex,
    name: names[i],
  }));
}

function containsBlock(items: SequenceItem[], id: string): boolean {
  for (const item of items) {
    if (item.kind !== "block") continue;
    if (item.id === id) return true;
    if (item.branches.some((branch) => containsBlock(branch.items, id))) return true;
  }
  return false;
}

function blockParents(diagram: SequenceDiagram): Map<string, string | null> {
  const parents = new Map<string, string | null>();
  const walk = (items: SequenceItem[], parent: string | null): void => {
    for (const item of items) {
      if (item.kind !== "block") continue;
      parents.set(item.id, parent);
      for (const branch of item.branches) walk(branch.items, item.id);
    }
  };
  for (const section of diagram.sections) walk(section.items, null);
  return parents;
}

/**
 * The sections and steps one "Show" choice keeps. Every path keeps everything; everything
 * working keeps the first branch of each alt plus loops and opts; one failure keeps the
 * steps that lead to it and ends where the request stops — the other failures and every
 * step after the failure branch are hidden.
 */
export function visibleSequence(diagram: SequenceDiagram, show: SequenceShow): VisibleSequence {
  const shown = {
    participants: diagram.participants,
    title: diagram.title,
    autonumber: diagram.autonumber,
  };
  if (show.kind === "all") {
    return { ...shown, sections: diagram.sections, stops: false };
  }
  const failure = show.kind === "failure" ? sequenceFailures(diagram).find((f) => f.id === show.id) : undefined;
  if (show.kind === "failure" && !failure) {
    return { ...shown, sections: diagram.sections, stops: false };
  }
  const parents = blockParents(diagram);
  const isAncestor = (ancestor: string, id: string): boolean => {
    let at = parents.get(id) ?? null;
    while (at !== null) {
      if (at === ancestor) return true;
      at = parents.get(at) ?? null;
    }
    return false;
  };
  const state = { stopped: false };

  const workingBranch = (block: SequenceBlock): SequenceBranch => ({
    ...block.branches[0],
    items: filterItems(block.branches[0].items, "working"),
  });

  function filterItems(items: SequenceItem[], mode: "working" | "failure"): SequenceItem[] {
    const out: SequenceItem[] = [];
    for (const item of items) {
      if (state.stopped) break;
      if (item.kind !== "block") {
        out.push(item);
        continue;
      }
      if (mode === "working" || !failure) {
        out.push({ ...item, branches: [workingBranch(item)] });
        continue;
      }
      if (item.id === failure.blockId) {
        const branch = item.branches[failure.branchIndex];
        out.push({
          ...item,
          branches: [{ ...branch, items: filterItems(branch.items, "working") }],
        });
        state.stopped = true;
        continue;
      }
      if (isAncestor(item.id, failure.blockId)) {
        const branch = item.branches.find((b) => containsBlock(b.items, failure.blockId))!;
        out.push({ ...item, branches: [{ ...branch, items: filterItems(branch.items, "failure") }] });
        continue;
      }
      // A block the failure does not sit in: the working path through it led here.
      out.push({ ...item, branches: [workingBranch(item)] });
    }
    return out;
  }

  const sections: SequenceSection[] = [];
  for (const section of diagram.sections) {
    if (state.stopped) break;
    sections.push({ ...section, items: filterItems(section.items, failure ? "failure" : "working") });
  }
  return { ...shown, sections, stops: state.stopped };
}

/**
 * The autonumber of every message, counted once over the whole diagram in the order the
 * text writes them. Keyed by the message itself, which visibleSequence passes through
 * unchanged — so a fold or a "Show" choice never renumbers a step. Empty without
 * `autonumber`.
 */
export function sequenceNumbers(diagram: SequenceDiagram): Map<SequenceMessage, number> {
  const numbers = new Map<SequenceMessage, number>();
  if (!diagram.autonumber) return numbers;
  let next = diagram.autonumber.start;
  const walk = (items: SequenceItem[]): void => {
    for (const item of items) {
      if (item.kind === "message") {
        numbers.set(item, next);
        next += diagram.autonumber!.step;
      } else if (item.kind === "block") {
        for (const branch of item.branches) walk(branch.items);
      }
    }
  };
  for (const section of diagram.sections) walk(section.items);
  return numbers;
}
