/**
 * GRPH-3254 — a sequence diagram read in sections that fold. "Show" offers every path,
 * everything working, or one failure; a failure ends where the request stops.
 * Reading only: the text stays the source, edited as text or in chat.
 *
 * The drawing is the reading view: participants across the top, lifelines, arrows, and
 * alt/opt/loop as labelled boxes. The same steps are also listed as text for a screen
 * reader. Driven by visibleSequence and the fold state.
 */

import * as React from "react";

import {
  sequenceFailures,
  visibleSequence,
  type SequenceBlock,
  type SequenceDiagram,
  type SequenceItem,
  type SequenceMessage,
  type SequenceParticipant,
  type SequenceShow,
} from "@/lib/canvas";
import { citationHref, splitLabel, type CitationVerdict } from "@/lib/markdown";

import { openSpec } from "./DiagramCanvas";

const COL = 96;
const ROW = 40;
const HEAD = 52;
const PAD = 12;
const BOX_PAD = 8;

type ArrowKind = "request" | "reply" | "lost" | "two-way" | "async";

function arrowKind(arrow: string): ArrowKind {
  if (arrow.includes("<<") && arrow.includes(">>")) return "two-way";
  if (arrow.includes("x")) return "lost";
  if (arrow.endsWith(")")) return "async";
  if (arrow.startsWith("--") || arrow.startsWith("<--")) return "reply";
  return "request";
}

function arrowGlyph(kind: ArrowKind): string {
  if (kind === "reply") return "⇢";
  if (kind === "lost") return "✕";
  if (kind === "two-way") return "↔";
  if (kind === "async") return "↦";
  return "→";
}

function participantName(participants: SequenceParticipant[], id: string): string {
  return participants.find((p) => p.id === id)?.label ?? id;
}

function SequenceText({
  text,
  citationVerdicts,
}: {
  text: string;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const lines = text.split("\n");
  return (
    <>
      {lines.map((line, li) => (
        <React.Fragment key={li}>
          {li > 0 ? <br /> : null}
          {splitLabel(line).map((part, i) => {
            const token = part.token;
            if (!token) return <React.Fragment key={i}>{part.text}</React.Fragment>;
            const verdict = citationVerdicts?.[token.raw];
            const state = !verdict ? "unchecked" : verdict.resolved ? "resolved" : "unresolved";
            const reason = verdict?.reason?.trim() || "unresolved";
            return (
              <a
                key={i}
                href={citationHref(token)}
                onClick={(event) => openSpec(event, token)}
                data-citation={token.raw}
                data-citation-state={state}
                data-reason={state === "unresolved" ? reason : undefined}
              >
                {token.raw}
                {state === "unresolved" ? ` — unresolved: ${reason}` : null}
              </a>
            );
          })}
        </React.Fragment>
      ))}
    </>
  );
}

function FoldButton({
  id,
  label,
  closed,
  toggle,
}: {
  id: string;
  label: string;
  closed: boolean;
  toggle: (id: string) => void;
}) {
  return (
    <button
      type="button"
      data-testid={`sequence-fold-${id}`}
      aria-expanded={!closed}
      onClick={() => toggle(id)}
      className="flex items-center gap-1 text-left font-semibold text-fg"
    >
      <span aria-hidden="true">{closed ? "▸" : "▾"}</span>
      {label}
    </button>
  );
}

function walkBlocks(items: SequenceItem[], visit: (block: SequenceBlock) => void): void {
  for (const item of items) {
    if (item.kind !== "block") continue;
    visit(item);
    for (const branch of item.branches) walkBlocks(branch.items, visit);
  }
}

interface DrawRow {
  key: string;
  kind: "message" | "note" | "block-start" | "block-end" | "branch" | "section";
  y: number;
  height: number;
  message?: SequenceMessage;
  note?: { place: string; text: string };
  block?: SequenceBlock;
  branchLabel?: string;
  sectionId?: string;
  sectionName?: string;
  number?: number;
}

function collectRows(
  sections: { id: string; name: string | null; items: SequenceItem[] }[],
  closed: ReadonlySet<string>,
  autonumber: { start: number; step: number } | null,
): DrawRow[] {
  const rows: DrawRow[] = [];
  let y = HEAD;
  let n = autonumber?.start ?? 0;
  const step = autonumber?.step ?? 1;

  const push = (row: Omit<DrawRow, "y" | "height">, height = ROW): void => {
    rows.push({ ...row, y, height });
    y += height;
  };

  const walk = (items: SequenceItem[]): void => {
    for (const item of items) {
      if (item.kind === "message") {
        const number = autonumber ? n : undefined;
        if (autonumber) n += step;
        push({ key: `m${rows.length}`, kind: "message", message: item, number });
        continue;
      }
      if (item.kind === "note") {
        push({ key: `n${rows.length}`, kind: "note", note: { place: item.place, text: item.text } });
        continue;
      }
      const isClosed = closed.has(item.id);
      push({ key: `bs${item.id}`, kind: "block-start", block: item }, 28);
      if (!isClosed) {
        item.branches.forEach((branch, i) => {
          if (item.blockKind === "alt" && (branch.label !== item.label || item.branches.length > 1)) {
            push(
              {
                key: `br${item.id}-${i}`,
                kind: "branch",
                branchLabel: branch.label || `branch ${i + 1}`,
              },
              22,
            );
          }
          walk(branch.items);
        });
      }
      push({ key: `be${item.id}`, kind: "block-end", block: item }, 10);
    }
  };

  for (const section of sections) {
    push(
      {
        key: `s${section.id}`,
        kind: "section",
        sectionId: section.id,
        sectionName: section.name ?? "Steps",
      },
      28,
    );
    if (!closed.has(section.id)) walk(section.items);
  }
  return rows;
}

function colX(index: number, count: number, width: number): number {
  const inner = Math.max(width - PAD * 2, count * 24);
  return PAD + ((index + 0.5) * inner) / Math.max(count, 1);
}

function SequencePicture({
  participants,
  rows,
  markerId,
}: {
  participants: SequenceParticipant[];
  rows: DrawRow[];
  markerId: string;
}) {
  const count = Math.max(participants.length, 1);
  const width = Math.max(count * COL + PAD * 2, 240);
  const last = rows[rows.length - 1];
  const height = (last ? last.y + last.height : HEAD) + PAD;
  const indexOf = (id: string): number => {
    const i = participants.findIndex((p) => p.id === id);
    return i < 0 ? 0 : i;
  };
  const endMark = `url(#${markerId}-end)`;
  const startMark = `url(#${markerId}-start)`;

  const blockBoxes: { id: string; y: number; h: number; label: string; kind: string }[] = [];
  const open: { id: string; y: number; label: string; kind: string }[] = [];
  for (const row of rows) {
    if (row.kind === "block-start" && row.block) {
      open.push({
        id: row.block.id,
        y: row.y,
        label: `${row.block.blockKind}${row.block.label ? ` ${row.block.label}` : ""}`,
        kind: row.block.blockKind,
      });
    }
    if (row.kind === "block-end" && row.block) {
      const started = open.pop();
      if (started) {
        blockBoxes.push({
          id: started.id,
          y: started.y,
          h: row.y + row.height - started.y,
          label: started.label,
          kind: started.kind,
        });
      }
    }
  }

  const sectionBands: { id: string; y: number; h: number; name: string }[] = [];
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    if (row.kind !== "section" || !row.sectionId) continue;
    let end = row.y + row.height;
    for (let j = i + 1; j < rows.length; j++) {
      if (rows[j].kind === "section") break;
      end = rows[j].y + rows[j].height;
    }
    sectionBands.push({ id: row.sectionId, y: row.y, h: end - row.y, name: row.sectionName ?? "Steps" });
  }

  const messages = rows.filter((row) => row.kind === "message" && row.message);
  const notes = rows.filter((row) => row.kind === "note" && row.note);
  const branches = rows.filter((row) => row.kind === "branch");

  return (
    <svg
      data-testid="sequence-picture"
      role="img"
      aria-label="Sequence diagram"
      viewBox={`0 0 ${width} ${height}`}
      width="100%"
      height={height}
      className="block max-w-full"
      preserveAspectRatio="xMidYMin meet"
    >
      <defs>
        <marker id={`${markerId}-end`} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
          <path d="M0,0 L8,4 L0,8 z" fill="currentColor" />
        </marker>
        <marker id={`${markerId}-start`} markerWidth="8" markerHeight="8" refX="1" refY="4" orient="auto">
          <path d="M8,0 L0,4 L8,8 z" fill="currentColor" />
        </marker>
      </defs>
      {participants.map((p, i) => {
        const x = colX(i, count, width);
        return (
          <g key={p.id} data-testid="sequence-participant" data-id={p.id} data-label={p.label}>
            <rect
              x={x - 40}
              y={8}
              width={80}
              height={32}
              rx={4}
              className="fill-surface stroke-line-2"
              strokeWidth={1}
            />
            <text x={x} y={28} textAnchor="middle" className="fill-fg text-[11px]">
              {p.label}
            </text>
            <line
              data-testid="sequence-lifeline"
              data-id={p.id}
              x1={x}
              y1={40}
              x2={x}
              y2={height - 4}
              className="stroke-line-2"
              strokeDasharray="4 3"
              strokeWidth={1}
            />
          </g>
        );
      })}
      {sectionBands.map((band) => (
        <g key={band.id} data-testid={`sequence-section-${band.id}`}>
          <rect x={0} y={band.y} width={width} height={band.h} className="fill-surface-2/40" />
          <text x={PAD} y={band.y + 18} className="fill-fg text-[12px] font-semibold">
            {band.name}
          </text>
          {messages
            .filter((row) => row.y >= band.y && row.y < band.y + band.h)
            .map((row) => (
              <MessageArrow
                key={row.key}
                row={row}
                participants={participants}
                count={count}
                width={width}
                indexOf={indexOf}
                endMark={endMark}
                startMark={startMark}
              />
            ))}
          {notes
            .filter((row) => row.y >= band.y && row.y < band.y + band.h)
            .map((row) => (
              <g key={row.key} data-testid="sequence-note">
                <rect
                  x={PAD}
                  y={row.y + 6}
                  width={width - PAD * 2}
                  height={28}
                  className="fill-surface stroke-line-2"
                  strokeWidth={1}
                />
                <text x={PAD + 8} y={row.y + 24} className="fill-muted text-[11px] italic">
                  Note {row.note!.place}: {row.note!.text}
                </text>
              </g>
            ))}
        </g>
      ))}
      {blockBoxes.map((box) => (
        <g key={box.id} data-testid={`sequence-block-${box.id}`} data-block-kind={box.kind}>
          <rect
            x={BOX_PAD}
            y={box.y}
            width={width - BOX_PAD * 2}
            height={box.h}
            rx={4}
            className="fill-none stroke-line-2"
            strokeWidth={1}
          />
          <text x={BOX_PAD + 8} y={box.y + 16} className="fill-muted text-[11px]">
            {box.label}
          </text>
        </g>
      ))}
      {branches.map((row) => (
        <text key={row.key} x={PAD + 8} y={row.y + 14} className="fill-muted text-[11px]">
          {row.branchLabel}
        </text>
      ))}
    </svg>
  );
}

function MessageArrow({
  row,
  participants,
  count,
  width,
  indexOf,
  endMark,
  startMark,
}: {
  row: DrawRow;
  participants: SequenceParticipant[];
  count: number;
  width: number;
  indexOf: (id: string) => number;
  endMark: string;
  startMark: string;
}) {
  const message = row.message!;
  const from = indexOf(message.from);
  const to = indexOf(message.to);
  const x1 = colX(from, count, width);
  const x2 = colX(to, count, width);
  const kind = arrowKind(message.arrow);
  const y = row.y + 24;
  const dashed = kind === "reply" || message.arrow.startsWith("--");
  const self = message.from === message.to;
  void participants;
  return (
    <g
      data-testid="sequence-message"
      data-from={message.from}
      data-to={message.to}
      data-arrow={message.arrow}
      data-arrow-kind={kind}
    >
      {self ? (
        <path
          data-testid="sequence-arrow"
          d={`M ${x1} ${y - 8} h 28 v 16 h -28`}
          className="fill-none stroke-fg"
          strokeWidth={1.5}
          strokeDasharray={dashed ? "5 3" : undefined}
          markerEnd={kind === "lost" ? undefined : endMark}
        />
      ) : (
        <line
          data-testid="sequence-arrow"
          x1={x1}
          y1={y}
          x2={x2}
          y2={y}
          className="stroke-fg"
          strokeWidth={1.5}
          strokeDasharray={dashed ? "5 3" : undefined}
          markerEnd={kind === "lost" ? undefined : endMark}
          markerStart={kind === "two-way" ? startMark : undefined}
        />
      )}
      {kind === "lost" ? (
        <g data-testid="sequence-lost" transform={`translate(${x2}, ${y})`}>
          <line x1={-5} y1={-5} x2={5} y2={5} className="stroke-fg" strokeWidth={1.5} />
          <line x1={-5} y1={5} x2={5} y2={-5} className="stroke-fg" strokeWidth={1.5} />
        </g>
      ) : null}
      <text x={(x1 + x2) / 2} y={row.y + 14} textAnchor="middle" className="fill-fg text-[11px]">
        {row.number != null ? `${row.number}. ` : ""}
        {participantName(participants, message.from)} {arrowGlyph(kind)} {participantName(participants, message.to)}{" "}
        {message.text.replace(/\n/g, " ")}
      </text>
    </g>
  );
}

function AccessibleItems({
  items,
  closed,
  toggle,
  participants,
  citationVerdicts,
  autonumber,
  counter,
}: {
  items: SequenceItem[];
  closed: ReadonlySet<string>;
  toggle: (id: string) => void;
  participants: SequenceParticipant[];
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  autonumber: { start: number; step: number } | null;
  counter: { n: number };
}) {
  return (
    <div className="mt-1 space-y-0.5">
      {items.map((item, i) => {
        if (item.kind === "message") {
          const kind = arrowKind(item.arrow);
          const from = participantName(participants, item.from);
          const to = participantName(participants, item.to);
          const number = autonumber ? counter.n : null;
          if (autonumber) counter.n += autonumber.step;
          return (
            <p
              key={`m${i}`}
              data-testid="sequence-message-text"
              data-from={item.from}
              data-to={item.to}
              data-arrow={item.arrow}
              data-arrow-kind={kind}
              className="text-sm text-fg"
            >
              {number != null ? <span className="text-muted">{number}. </span> : null}
              <span className="font-mono text-fg-2">
                {from} {arrowGlyph(kind)} {to}
              </span>{" "}
              <SequenceText text={item.text} citationVerdicts={citationVerdicts} />
            </p>
          );
        }
        if (item.kind === "note") {
          return (
            <p key={`n${i}`} className="text-sm italic text-muted">
              Note {item.place}:{" "}
              <SequenceText text={item.text} citationVerdicts={citationVerdicts} />
            </p>
          );
        }
        return (
          <AccessibleBlock
            key={item.id}
            block={item}
            closed={closed}
            toggle={toggle}
            participants={participants}
            citationVerdicts={citationVerdicts}
            autonumber={autonumber}
            counter={counter}
          />
        );
      })}
    </div>
  );
}

function AccessibleBlock({
  block,
  closed,
  toggle,
  participants,
  citationVerdicts,
  autonumber,
  counter,
}: {
  block: SequenceBlock;
  closed: ReadonlySet<string>;
  toggle: (id: string) => void;
  participants: SequenceParticipant[];
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  autonumber: { start: number; step: number } | null;
  counter: { n: number };
}) {
  const isClosed = closed.has(block.id);
  return (
    <div className="ml-2 border-l border-line-2 pl-3">
      {isClosed
        ? null
        : block.branches.map((branch, i) => (
            <div key={`${block.id}-${i}`} data-testid={`sequence-branch-${block.id}-${i}`} className="mt-1">
              {block.blockKind === "alt" && (branch.label !== block.label || block.branches.length > 1) ? (
                <p className="text-[12px] text-muted">{branch.label || `branch ${i + 1}`}</p>
              ) : null}
              <AccessibleItems
                items={branch.items}
                closed={closed}
                toggle={toggle}
                participants={participants}
                citationVerdicts={citationVerdicts}
                autonumber={autonumber}
                counter={counter}
              />
            </div>
          ))}
    </div>
  );
}

export function SequenceReader({
  diagram,
  citationVerdicts,
  header,
}: {
  diagram: SequenceDiagram;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  header?: React.ReactNode;
}) {
  const reactId = React.useId().replace(/[^A-Za-z0-9_-]/g, "");
  const [show, setShow] = React.useState<string>("all");
  const [closed, setClosed] = React.useState<Set<string>>(() => new Set());
  React.useEffect(() => {
    setShow("all");
    setClosed(new Set());
  }, [diagram]);
  const failures = React.useMemo(() => sequenceFailures(diagram), [diagram]);
  const visible = React.useMemo(() => {
    const choice: SequenceShow =
      show === "working" ? { kind: "working" } : show === "all" ? { kind: "all" } : { kind: "failure", id: show };
    return visibleSequence(diagram, choice);
  }, [diagram, show]);
  const toggle = React.useCallback((id: string) => {
    setClosed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);
  const rows = React.useMemo(
    () => collectRows(visible.sections, closed, visible.autonumber),
    [visible, closed],
  );
  const blocks: SequenceBlock[] = [];
  for (const section of visible.sections) {
    if (closed.has(section.id)) continue;
    walkBlocks(section.items, (block) => blocks.push(block));
  }
  const counter = { n: visible.autonumber?.start ?? 1 };

  return (
    <div
      data-testid="sequence-reader"
      className="my-3 max-w-full min-w-0 overflow-hidden overflow-x-hidden rounded-lg border border-line-2 bg-surface-2"
    >
      {header}
      <div
        data-testid="sequence-show"
        className="flex flex-wrap items-center gap-2 border-b border-line-2 px-3 py-2 text-sm"
      >
        <label className="flex items-center gap-2 text-muted">
          Show
          <select
            aria-label="Show"
            className="rounded border border-control bg-surface px-2 py-1 text-fg"
            value={show}
            onChange={(event) => setShow(event.target.value)}
          >
            <option value="all">Every path</option>
            <option value="working">Everything working</option>
            {failures.map((failure) => (
              <option key={failure.id} value={failure.id}>
                {failure.name}
              </option>
            ))}
          </select>
        </label>
        <p data-testid="sequence-participants" className="text-muted">
          {visible.participants
            .map((p) => (p.label === p.id ? p.id : `${p.label} (${p.id})`))
            .join(", ")}
        </p>
      </div>
      {visible.title ? (
        <p data-testid="sequence-title" className="border-b border-line-2 px-3 py-2 text-sm font-semibold text-fg">
          {visible.title}
        </p>
      ) : null}
      <div className="px-2 py-2">
        {visible.sections.map((section) => (
          <div key={section.id} className="mb-1">
            <FoldButton
              id={section.id}
              label={section.name ?? "Steps"}
              closed={closed.has(section.id)}
              toggle={toggle}
            />
          </div>
        ))}
        {blocks.map((block) => (
          <div key={block.id} className="mb-1 ml-2">
            <FoldButton
              id={block.id}
              label={`${block.blockKind}${block.label ? ` — ${block.label}` : ""}`}
              closed={closed.has(block.id)}
              toggle={toggle}
            />
          </div>
        ))}
        <SequencePicture participants={visible.participants} rows={rows} markerId={`seq-${reactId}`} />
      </div>
      <details className="border-t border-line-2 px-3 py-2 text-sm">
        <summary className="cursor-pointer text-muted">Steps as text</summary>
        {visible.sections.map((section) => {
          const isClosed = closed.has(section.id);
          return (
            <section key={section.id} aria-label={section.name ?? "Steps"}>
              {isClosed ? null : (
                <AccessibleItems
                  items={section.items}
                  closed={closed}
                  toggle={toggle}
                  participants={visible.participants}
                  citationVerdicts={citationVerdicts}
                  autonumber={visible.autonumber}
                  counter={counter}
                />
              )}
            </section>
          );
        })}
      </details>
      {visible.stops ? (
        <p data-testid="sequence-stops" className="px-3 py-2 text-sm text-muted">
          The request stops here.
        </p>
      ) : null}
    </div>
  );
}
