/**
 * GRPH-3254 — a sequence diagram read in sections that fold. "Show" offers every path,
 * everything working, or one failure; a failure ends where the request stops.
 * Reading only: the text stays the source, edited as text or in chat.
 */

import * as React from "react";

import {
  sequenceFailures,
  visibleSequence,
  type SequenceBlock,
  type SequenceDiagram,
  type SequenceItem,
  type SequenceShow,
} from "@/lib/canvas";
import { citationHref, splitLabel, type CitationVerdict } from "@/lib/markdown";

import { openSpec } from "./DiagramCanvas";

function SequenceText({
  text,
  citationVerdicts,
}: {
  text: string;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const parts = splitLabel(text);
  return (
    <>
      {parts.map((part, i) => {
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

function Items({
  items,
  closed,
  toggle,
  citationVerdicts,
}: {
  items: SequenceItem[];
  closed: ReadonlySet<string>;
  toggle: (id: string) => void;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  return (
    <div className="mt-1 space-y-0.5">
      {items.map((item, i) => {
        if (item.kind === "message") {
          return (
            <p
              key={`m${i}`}
              data-testid="sequence-message"
              data-from={item.from}
              data-to={item.to}
              className="text-sm text-fg"
            >
              <span className="font-mono text-fg-2">
                {item.from} → {item.to}
              </span>{" "}
              <SequenceText text={item.text} citationVerdicts={citationVerdicts} />
            </p>
          );
        }
        if (item.kind === "note") {
          return (
            <p key={`n${i}`} data-testid="sequence-note" className="text-sm italic text-muted">
              Note {item.place}:{" "}
              <SequenceText text={item.text} citationVerdicts={citationVerdicts} />
            </p>
          );
        }
        return (
          <BlockView
            key={item.id}
            block={item}
            closed={closed}
            toggle={toggle}
            citationVerdicts={citationVerdicts}
          />
        );
      })}
    </div>
  );
}

function BlockView({
  block,
  closed,
  toggle,
  citationVerdicts,
}: {
  block: SequenceBlock;
  closed: ReadonlySet<string>;
  toggle: (id: string) => void;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const isClosed = closed.has(block.id);
  return (
    <div data-testid={`sequence-block-${block.id}`} className="ml-2 border-l border-line-2 pl-3">
      <FoldButton
        id={block.id}
        label={`${block.blockKind}${block.label ? ` — ${block.label}` : ""}`}
        closed={isClosed}
        toggle={toggle}
      />
      {isClosed
        ? null
        : block.branches.map((branch, i) => (
            <div key={`${block.id}-${i}`} data-testid={`sequence-branch-${block.id}-${i}`} className="mt-1">
              {block.blockKind === "alt" && (branch.label !== block.label || block.branches.length > 1) ? (
                <p className="text-[12px] text-muted">{branch.label || `branch ${i + 1}`}</p>
              ) : null}
              <Items items={branch.items} closed={closed} toggle={toggle} citationVerdicts={citationVerdicts} />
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

  return (
    <div
      data-testid="sequence-reader"
      className="my-3 max-w-full min-w-0 overflow-hidden rounded-lg border border-line-2 bg-surface-2"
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
      {visible.sections.map((section) => {
        const isClosed = closed.has(section.id);
        return (
          <section
            key={section.id}
            data-testid={`sequence-section-${section.id}`}
            aria-label={section.name ?? "Steps"}
            className="border-b border-line-2 px-3 py-2 text-sm last:border-b-0"
          >
            <FoldButton
              id={section.id}
              label={section.name ?? "Steps"}
              closed={isClosed}
              toggle={toggle}
            />
            {isClosed ? null : (
              <Items
                items={section.items}
                closed={closed}
                toggle={toggle}
                citationVerdicts={citationVerdicts}
              />
            )}
          </section>
        );
      })}
      {visible.stops ? (
        <p data-testid="sequence-stops" className="px-3 py-2 text-sm text-muted">
          The request stops here.
        </p>
      ) : null}
    </div>
  );
}
