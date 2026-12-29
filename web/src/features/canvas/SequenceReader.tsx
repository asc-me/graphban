/**
 * GRPH-3254 — a sequence diagram read in sections that fold. "Show" offers every path,
 * everything working, or one failure; a failure ends where the request stops.
 * Reading only: the text stays the source, edited as text or in chat.
 *
 * The drawing is the reading view: participants across the top, lifelines, arrows, and
 * alt/opt/loop as labelled boxes. A section and a block fold from their own header in
 * the drawing. An arrow's label is its step number and message — the arrow already says
 * who sends to whom — and a citation in it is a link. The same steps are also listed as
 * text, with the names, for a screen reader. sequenceLayout.ts places everything.
 */

import * as React from "react";

import {
  sequenceFailures,
  sequenceNumbers,
  visibleSequence,
  type SequenceBlock,
  type SequenceDiagram,
  type SequenceItem,
  type SequenceMessage,
  type SequenceParticipant,
  type SequenceShow,
} from "@/lib/canvas";
import { citationHref, type CitationVerdict } from "@/lib/markdown";

import { openSpec } from "./DiagramCanvas";
import {
  layoutSequence,
  wrapSequenceText,
  SEQUENCE_CHAR_W,
  SEQUENCE_LINE_H,
  type LaidBlock,
  type LaidMessage,
  type LaidNote,
  type LaidSection,
  type SequenceLayout,
  type SequenceLine,
  type SequenceRun,
} from "./sequenceLayout";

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
  return (participants.find((p) => p.id === id)?.label ?? id).replace(/\n/g, " ");
}

/** One citation, as a link that carries its resolved or unresolved state. */
function runProps(run: SequenceRun) {
  const citation = run.citation!;
  return {
    href: citationHref(citation.token),
    onClick: (event: React.MouseEvent) => openSpec(event, citation.token),
    "data-citation": citation.token.raw,
    "data-citation-state": citation.state,
    "data-reason": citation.reason ?? undefined,
  };
}

/** A wrapped label in the drawing: one <text> a line, citations as links. */
function PictureLines({
  lines,
  x,
  top,
  anchor,
  className,
}: {
  lines: SequenceLine[];
  x: number;
  top: number;
  anchor: "start" | "middle";
  className: string;
}) {
  return (
    <>
      {lines.map((line, li) => (
        <text
          key={li}
          x={x}
          y={top + li * SEQUENCE_LINE_H + 10.5}
          textAnchor={anchor}
          className={className}
          data-testid="sequence-label-line"
        >
          {line.runs.map((run, i) => {
            if (run.kind === "citation") {
              return (
                <a key={i} {...runProps(run)} className="fill-accent underline">
                  <tspan>{run.text}</tspan>
                </a>
              );
            }
            if (run.kind === "mark") {
              return (
                <tspan key={i} data-citation-mark="unresolved" className="fill-danger">
                  {run.text}
                </tspan>
              );
            }
            if (run.kind === "number") {
              return (
                <tspan key={i} data-testid="sequence-number" className="fill-muted">
                  {run.text}
                </tspan>
              );
            }
            return <tspan key={i}>{run.text}</tspan>;
          })}
        </text>
      ))}
    </>
  );
}

/** The same label in "Steps as text": a <br/> between Mermaid's lines, citations as links. */
function SequenceText({
  text,
  citationVerdicts,
}: {
  text: string;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const lines = wrapSequenceText(text, Number.POSITIVE_INFINITY, citationVerdicts);
  return (
    <>
      {lines.map((line, li) => (
        <React.Fragment key={li}>
          {li > 0 ? <br /> : null}
          {line.runs.map((run, i) => {
            if (run.kind === "citation") {
              return (
                <a key={i} {...runProps(run)}>
                  {run.text}
                </a>
              );
            }
            return <React.Fragment key={i}>{run.text}</React.Fragment>;
          })}
        </React.Fragment>
      ))}
    </>
  );
}

function stepsHidden(steps: number): string {
  return steps === 1 ? "1 step hidden" : `${steps} steps hidden`;
}

/**
 * The fold control of one section or block, drawn on its own header. A button in the
 * drawing: it takes focus, Enter and Space toggle it, and it says whether it is open.
 */
function FoldControl({
  id,
  name,
  label,
  closed,
  steps,
  toggle,
  x,
  y,
  w,
  h,
  labelClass,
}: {
  id: string;
  name: string;
  label: string;
  closed: boolean;
  steps: number;
  toggle: (id: string) => void;
  x: number;
  y: number;
  w: number;
  h: number;
  labelClass: string;
}) {
  return (
    <g
      role="button"
      tabIndex={0}
      data-testid={`sequence-fold-${id}`}
      aria-expanded={!closed}
      aria-label={name}
      onClick={() => toggle(id)}
      onKeyDown={(event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        toggle(id);
      }}
      className="group cursor-pointer"
    >
      {/* Inset, so the app's own focus outline around this control stays inside the drawing. */}
      <rect
        x={x + 4}
        y={y + 4}
        width={Math.max(w - 8, 0)}
        height={h - 8}
        rx={3}
        className="fill-transparent group-hover:fill-fg/5"
      />
      <text x={x + 10} y={y + h / 2 + 4} className="fill-muted text-small" aria-hidden="true">
        {closed ? "▸" : "▾"}
      </text>
      <text x={x + 24} y={y + h / 2 + 4} className={labelClass}>
        {label}
        {closed ? (
          <tspan data-testid={`sequence-hidden-${id}`} className="fill-muted font-normal">
            {` · ${stepsHidden(steps)}`}
          </tspan>
        ) : null}
      </text>
    </g>
  );
}

function BlockBox({ block, toggle }: { block: LaidBlock; toggle: (id: string) => void }) {
  return (
    <g data-testid={`sequence-block-${block.id}`} data-block-kind={block.blockKind} data-depth={block.depth}>
      <rect
        data-testid="sequence-block-box"
        x={block.x}
        y={block.y}
        width={block.w}
        height={block.h}
        rx={4}
        className="fill-none stroke-line-3"
        strokeWidth={1}
      />
      <g data-testid={`sequence-block-header-${block.id}`}>
        <rect
          x={block.x}
          y={block.y}
          width={block.w}
          height={block.headerH}
          rx={4}
          className="fill-surface-3 stroke-line-3"
          strokeWidth={1}
        />
        <FoldControl
          id={block.id}
          name={`${block.label}, ${block.blockKind} block`}
          label={block.label}
          closed={block.closed}
          steps={block.steps}
          toggle={toggle}
          x={block.x}
          y={block.y}
          w={block.w}
          h={block.headerH}
          labelClass="fill-fg-2 text-small"
        />
      </g>
      {block.branches.map((branch) => (
        <g key={branch.key} data-testid={`sequence-branch-line-${branch.key}`}>
          <line
            x1={block.x}
            y1={branch.y}
            x2={block.x + block.w}
            y2={branch.y}
            className="stroke-line-3"
            strokeDasharray="4 3"
            strokeWidth={1}
          />
          <rect
            x={block.x + 6}
            y={branch.y + 3}
            width={Math.ceil(branch.label.length * SEQUENCE_CHAR_W) + 12}
            height={16}
            rx={3}
            className="fill-surface-2"
          />
          <text x={block.x + 12} y={branch.y + 15} className="fill-muted text-small">
            {branch.label}
          </text>
        </g>
      ))}
    </g>
  );
}

function NoteBox({ note }: { note: LaidNote }) {
  return (
    <g data-testid="sequence-note" data-place={note.note.place}>
      <rect
        x={note.x}
        y={note.y}
        width={note.w}
        height={note.h}
        rx={2}
        className="fill-surface-3 stroke-line-3"
        strokeWidth={1}
      />
      <PictureLines lines={note.lines} x={note.x + 8} top={note.y + 5} anchor="start" className="fill-fg-2 text-small italic" />
    </g>
  );
}

function MessageArrow({
  laid,
  participants,
  markers,
}: {
  laid: LaidMessage;
  participants: SequenceParticipant[];
  markers: { end: string; start: string; open: string };
}) {
  const { message, label, x1, x2, arrowY: y } = laid;
  const kind = arrowKind(message.arrow);
  const dashed = message.arrow.includes("--");
  // Mermaid's own heads: `>>` is an arrowhead, `)` an open one, `x` a cross, and a bare
  // `->` is a line with none.
  const head = message.arrow.endsWith(">>") ? markers.end : message.arrow.endsWith(")") ? markers.open : undefined;
  const labelLeft = label.anchor === "middle" ? label.x - label.w / 2 : label.x;
  const said = message.text.replace(/\n/g, " ");
  return (
    <g
      data-testid="sequence-message"
      data-from={message.from}
      data-to={message.to}
      data-arrow={message.arrow}
      data-arrow-kind={kind}
      data-number={laid.number ?? undefined}
      aria-label={`${laid.number != null ? `${laid.number}. ` : ""}${participantName(participants, message.from)} ${arrowGlyph(kind)} ${participantName(participants, message.to)}: ${said}`}
    >
      {laid.self ? (
        <path
          data-testid="sequence-arrow"
          d={`M ${x1} ${y} h 28 v ${laid.loopH} h -28`}
          className="fill-none stroke-fg"
          strokeWidth={1.5}
          strokeDasharray={dashed ? "5 3" : undefined}
          markerEnd={head}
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
          markerEnd={head}
          markerStart={kind === "two-way" ? markers.start : undefined}
        />
      )}
      {kind === "lost" ? (
        <g data-testid="sequence-lost" transform={`translate(${laid.self ? x1 : x2}, ${laid.self ? y + laid.loopH : y})`}>
          <line x1={-5} y1={-5} x2={5} y2={5} className="stroke-fg" strokeWidth={1.5} />
          <line x1={-5} y1={5} x2={5} y2={-5} className="stroke-fg" strokeWidth={1.5} />
        </g>
      ) : null}
      {label.lines.length ? (
        <g data-testid="sequence-label">
          <rect
            x={labelLeft - 3}
            y={label.y - 1}
            width={label.w + 6}
            height={label.h + 2}
            rx={2}
            className="fill-surface-2"
          />
          <PictureLines lines={label.lines} x={label.x} top={label.y} anchor={label.anchor} className="fill-fg text-small" />
        </g>
      ) : null}
    </g>
  );
}

function SectionBand({
  section,
  width,
  participants,
  markers,
  toggle,
}: {
  section: LaidSection;
  width: number;
  participants: SequenceParticipant[];
  markers: { end: string; start: string; open: string };
  toggle: (id: string) => void;
}) {
  // Top to bottom, so Tab meets a fold control and a link in the order they are read.
  const rows = [
    ...section.blocks.map((block) => ({ y: block.y, node: <BlockBox key={block.id} block={block} toggle={toggle} /> })),
    ...section.notes.map((note) => ({ y: note.y, node: <NoteBox key={note.key} note={note} /> })),
    ...section.messages.map((laid) => ({
      y: laid.y,
      node: <MessageArrow key={laid.key} laid={laid} participants={participants} markers={markers} />,
    })),
  ].sort((a, b) => a.y - b.y);
  return (
    <g data-testid={`sequence-section-${section.id}`} data-closed={section.closed ? "true" : undefined}>
      {section.header ? (
        <g data-testid={`sequence-section-header-${section.id}`}>
          <rect
            x={0}
            y={section.header.y}
            width={width}
            height={section.header.h}
            className="fill-surface stroke-line-2"
            strokeWidth={1}
          />
          <FoldControl
            id={section.id}
            name={`${section.name}, section`}
            label={section.name}
            closed={section.closed}
            steps={section.steps}
            toggle={toggle}
            x={0}
            y={section.header.y}
            w={width}
            h={section.header.h}
            labelClass="fill-fg text-small font-semibold"
          />
        </g>
      ) : null}
      {rows.map((row) => row.node)}
    </g>
  );
}

function SequencePicture({
  layout,
  participants,
  markerId,
  toggle,
}: {
  layout: SequenceLayout;
  participants: SequenceParticipant[];
  markerId: string;
  toggle: (id: string) => void;
}) {
  const markers = {
    end: `url(#${markerId}-end)`,
    start: `url(#${markerId}-start)`,
    open: `url(#${markerId}-open)`,
  };
  return (
    <svg
      data-testid="sequence-picture"
      role="group"
      aria-label="Drawing"
      viewBox={`0 0 ${layout.width} ${layout.height}`}
      width={layout.width}
      height={layout.height}
      className="mx-auto block max-w-none shrink-0 text-fg"
    >
      <defs>
        <marker id={`${markerId}-end`} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto" markerUnits="userSpaceOnUse">
          <path d="M0,0 L8,4 L0,8 z" fill="currentColor" />
        </marker>
        <marker id={`${markerId}-start`} markerWidth="8" markerHeight="8" refX="1" refY="4" orient="auto" markerUnits="userSpaceOnUse">
          <path d="M8,0 L0,4 L8,8 z" fill="currentColor" />
        </marker>
        <marker id={`${markerId}-open`} markerWidth="9" markerHeight="8" refX="8" refY="4" orient="auto" markerUnits="userSpaceOnUse">
          <path d="M1,0.5 L8,4 L1,7.5" fill="none" stroke="currentColor" strokeWidth="1.2" />
        </marker>
      </defs>
      {layout.participants.map((p) => (
        <line
          key={p.id}
          data-testid="sequence-lifeline"
          data-id={p.id}
          x1={p.x}
          y1={layout.lifelineTop}
          x2={p.x}
          y2={layout.lifelineBottom}
          className="stroke-line-3"
          strokeDasharray="4 3"
          strokeWidth={1}
        />
      ))}
      {layout.sections.map((section) => (
        <SectionBand
          key={section.id}
          section={section}
          width={layout.width}
          participants={participants}
          markers={markers}
          toggle={toggle}
        />
      ))}
      {layout.participants.map((p) => (
        <g key={p.id} data-testid="sequence-participant" data-id={p.id} data-label={p.label}>
          <rect
            data-testid="sequence-participant-box"
            x={p.x - p.w / 2}
            y={p.y}
            width={p.w}
            height={p.h}
            rx={p.actor ? 12 : 4}
            className="fill-surface stroke-line-3"
            strokeWidth={1}
          />
          {p.lines.map((line, i) => (
            <text
              key={i}
              x={p.x}
              y={p.y + (p.h - p.lines.length * SEQUENCE_LINE_H) / 2 + i * SEQUENCE_LINE_H + 10.5}
              textAnchor="middle"
              className="fill-fg text-small font-medium"
            >
              {line}
            </text>
          ))}
        </g>
      ))}
    </svg>
  );
}

function AccessibleItems({
  items,
  closed,
  participants,
  citationVerdicts,
  numbers,
}: {
  items: SequenceItem[];
  closed: ReadonlySet<string>;
  participants: SequenceParticipant[];
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  numbers: ReadonlyMap<SequenceMessage, number>;
}) {
  return (
    <div className="mt-1 space-y-0.5">
      {items.map((item, i) => {
        if (item.kind === "message") {
          const kind = arrowKind(item.arrow);
          const number = numbers.get(item);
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
              {number !== undefined ? <span className="text-muted">{number}. </span> : null}
              <span className="font-mono text-fg-2">
                {participantName(participants, item.from)} {arrowGlyph(kind)} {participantName(participants, item.to)}
              </span>{" "}
              <SequenceText text={item.text} citationVerdicts={citationVerdicts} />
            </p>
          );
        }
        if (item.kind === "note") {
          return (
            <p key={`n${i}`} className="text-sm italic text-muted">
              Note {item.place}: <SequenceText text={item.text} citationVerdicts={citationVerdicts} />
            </p>
          );
        }
        return (
          <AccessibleBlock
            key={item.id}
            block={item}
            closed={closed}
            participants={participants}
            citationVerdicts={citationVerdicts}
            numbers={numbers}
          />
        );
      })}
    </div>
  );
}

function AccessibleBlock({
  block,
  closed,
  participants,
  citationVerdicts,
  numbers,
}: {
  block: SequenceBlock;
  closed: ReadonlySet<string>;
  participants: SequenceParticipant[];
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  numbers: ReadonlyMap<SequenceMessage, number>;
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
                participants={participants}
                citationVerdicts={citationVerdicts}
                numbers={numbers}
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
  // Numbered once over the whole diagram: a fold or a "Show" choice never renumbers a step.
  const numbers = React.useMemo(() => sequenceNumbers(diagram), [diagram]);
  const layout = React.useMemo(
    () => layoutSequence(diagram, visible, closed, citationVerdicts),
    [diagram, visible, closed, citationVerdicts],
  );
  const headers = layout.sections.some((section) => section.header !== null);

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
            .map((p) => (p.label === p.id ? p.id : `${p.label.replace(/\n/g, " ")} (${p.id})`))
            .join(", ")}
        </p>
      </div>
      {visible.title ? (
        <p data-testid="sequence-title" className="border-b border-line-2 px-3 py-2 text-sm font-semibold text-fg">
          {visible.title}
        </p>
      ) : null}
      {/* A wide drawing scrolls sideways in its own box, at a size that stays readable;
          the page never does. The box takes focus so the keyboard can scroll it. */}
      <div
        data-testid="sequence-scroll"
        role="region"
        aria-label={visible.title ? `Sequence diagram: ${visible.title}` : "Sequence diagram"}
        tabIndex={0}
        className="max-w-full overflow-x-auto px-2 py-2"
      >
        <SequencePicture
          layout={layout}
          participants={visible.participants}
          markerId={`seq-${reactId}`}
          toggle={toggle}
        />
      </div>
      <details className="border-t border-line-2 px-3 py-2 text-sm">
        <summary className="cursor-pointer text-muted">Steps as text</summary>
        {visible.sections.map((section) => {
          const isClosed = headers && closed.has(section.id);
          return (
            <section key={section.id} aria-label={section.name ?? "Steps"} className="mt-1">
              {headers ? (
                <p data-testid={`sequence-section-text-${section.id}`} className="font-semibold text-fg">
                  {section.name ?? "Steps"}
                </p>
              ) : null}
              {isClosed ? null : (
                <AccessibleItems
                  items={section.items}
                  closed={closed}
                  participants={visible.participants}
                  citationVerdicts={citationVerdicts}
                  numbers={numbers}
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
