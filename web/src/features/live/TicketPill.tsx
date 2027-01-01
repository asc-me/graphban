import { useId, useLayoutEffect, useRef, useState } from "react";

import { HandOff } from "@/components/kit/HandOff";
import { ticketStatusWord, type TicketStatusState } from "@/components/kit/TicketStatus";
import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { cn } from "@/lib/cn";

import {
  PLAIN_BLOCKED,
  type RoomTicket,
  ticketFaceFill,
  ticketStatusState,
} from "./liveUtils";

/** The outline and state word colour for each ticket state. */
const PILL_TONE: Record<TicketStatusState | typeof PLAIN_BLOCKED, string> = {
  working: "border-st-in_progress text-st-in_progress",
  in_review: "border-st-review text-st-review",
  next: "border-st-next text-st-next",
  queued: "border-st-backlog text-st-backlog",
  blocked_unstick: "border-st-unstick text-st-unstick",
  blocked_needs_you: "border-st-needs_you text-st-needs_you",
  escalated: "border-st-escalated text-st-escalated",
  loaded: "border-st-done text-st-done",
  done: "border-st-done text-st-done",
  [PLAIN_BLOCKED]: "border-st-blocked text-st-blocked",
};

/** A waiting ticket has a dashed ring where its face would be: it has no holder, or it is
 *  waiting for a stage to pick it up. */
function isWaiting(t: RoomTicket, state: TicketStatusState | typeof PLAIN_BLOCKED): boolean {
  return !t.held || state === "next" || state === "queued" || state === "loaded";
}

/** The dashed ring a waiting ticket draws instead of a face. Colour comes from the parent
 *  (`border-current`); the legend passes the same blue the stage mark uses. */
export function WaitingMark({ className }: { className?: string }) {
  return (
    <span
      data-testid="ticket-pill-waiting"
      aria-hidden="true"
      className={cn(
        "inline-block h-3 w-3 shrink-0 rounded-full border border-dashed border-current bg-transparent",
        className,
      )}
    />
  );
}

/** The bounce count a pill draws: mono, in the review colour, with the same glyph. */
export function BounceCount({ count }: { count: number }) {
  return (
    <span
      data-testid="ticket-chip-bounces"
      title={`Bounced ${count} ${count === 1 ? "time" : "times"}`}
      className="whitespace-nowrap font-mono text-st-review"
    >
      <span aria-hidden="true">↺</span>
      {count}
      <span className="sr-only"> {count === 1 ? "bounce" : "bounces"}</span>
    </span>
  );
}

export interface TicketPillProps {
  t: RoomTicket;
  /** The ticket changed stage on the last poll; travel unless reduced motion is on. */
  travel?: boolean;
  /** Clicking a ticket id filters the side panel's stream to that ticket (GRPH-2941). */
  onTicket?: (id: string) => void;
  /**
   * The id sits in a stage column (a PRD lane). A long id wraps inside that column.
   * Stations leave this off: their pills stay one line.
   */
  fitId?: boolean;
}

/** True when the id's glyph run occupies more than one line. One rect per line, so a
 *  duplicated rect of the same line does not count. */
function idWraps(el: HTMLElement): boolean {
  const text = el.firstChild;
  if (!text) return false;
  const range = document.createRange();
  range.selectNodeContents(text);
  const rects = typeof range.getClientRects === "function" ? range.getClientRects() : null;
  if (!rects || typeof rects[Symbol.iterator] !== "function") return false;
  const tops = new Set<number>();
  for (const rect of rects) {
    if (rect.width > 0 && rect.height > 0) tops.add(Math.round(rect.top));
  }
  return tops.size > 1;
}

/**
 * One ticket on a station (GRPH-3519, PRD GRPH-P164 "Stations and conveyor"): the holder's
 * face with eyes, the ticket id, and a bounce count when there is one. The outline takes the
 * ticket state's colour. A waiting ticket draws a dashed ring instead of a face. At Review
 * the pair shows builder to reviewer. The state word is always in the DOM for screen readers
 * and appears visibly on hover or keyboard focus.
 */
export function TicketPill({ t, travel, onTicket, fitId = false }: TicketPillProps) {
  const state = ticketStatusState(t);
  const word = state === PLAIN_BLOCKED ? "blocked" : ticketStatusWord(state);
  const tone = PILL_TONE[state];
  const face = ticketFaceFill(t.kind);
  const waiting = isWaiting(t, state);
  const title = t.held ? `${t.id} · ${t.title} · ${t.holderLabel}` : `${t.id} · ${t.title} · no holder`;
  const stateId = useId();
  const idRef = useRef<HTMLSpanElement>(null);
  const [idWrapped, setIdWrapped] = useState(false);
  useLayoutEffect(() => {
    if (!fitId) return;
    const el = idRef.current;
    if (!el) return;
    const read = () => setIdWrapped(idWraps(el));
    read();
    const cell = el.closest<HTMLElement>('[data-testid="lane-stage"]');
    const ro = typeof ResizeObserver !== "undefined" && cell ? new ResizeObserver(read) : null;
    if (cell) ro?.observe(cell);
    const fonts = document.fonts;
    void fonts?.ready.then(read);
    if (fonts) fonts.addEventListener("loadingdone", read);
    return () => {
      ro?.disconnect();
      fonts?.removeEventListener("loadingdone", read);
    };
  }, [fitId, t.id, t.bounces]);

  const content = (
    <>
      <span className="live-pill-main flex max-w-full flex-wrap items-center justify-center">
        {waiting ? (
          <WaitingMark />
        ) : (
          <ThemedAgentFace
            vendor={t.vendor}
            model={t.model}
            issueType={face.issueType}
            color={face.color}
            eyes
            name={t.holderLabel}
            size={12}
          />
        )}
        <span ref={idRef} data-testid="ticket-chip-id" className="whitespace-nowrap font-mono text-fg">
          {t.id}
        </span>
        {t.bounces > 0 && <BounceCount count={t.bounces} />}
      </span>
      {t.stage === "review" && (
        <HandOff
          className="mt-0.5 max-w-full flex-wrap justify-center text-[10px]"
          builder={
            t.builder
              ? { vendor: t.builder.vendor, model: t.builder.model, name: t.builder.label }
              : { vendor: "undeclared", model: "undeclared", name: "no builder recorded" }
          }
          reviewer={
            t.reviewer
              ? { vendor: t.reviewer.vendor, model: t.reviewer.model, name: t.reviewer.label }
              : null
          }
        />
      )}
      <span id={stateId} data-testid="ticket-status" data-state={state} className="live-pill-state">
        {word}
      </span>
      {travel && (
        <span
          data-testid="ticket-ring"
          aria-hidden="true"
          className="live-ring pointer-events-none absolute inset-0"
        />
      )}
    </>
  );

  // A Review pill carries the builder-to-reviewer pair on a second line, and a lane id that
  // had to wrap does too. A multi-line pill takes small rounded corners so its text never
  // crosses a full-radius bottom curve.
  const multiLine = t.stage === "review" || idWrapped;
  const classes = cn(
    "live-pill group relative inline-flex max-w-full flex-col items-center gap-0.5 border bg-surface-1 py-1",
    t.bounces > 0 && "live-pill-bounced",
    multiLine ? "rounded-md" : "rounded-full",
    "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-accent",
    tone,
    travel && "live-travel",
  );

  if (onTicket) {
    return (
      <button
        type="button"
        data-testid="room-ticket"
        data-ticket={t.id}
        data-travel={travel ? "moving" : undefined}
        aria-label={`Filter the stream to ${t.id}`}
        aria-describedby={stateId}
        title={title}
        onClick={() => onTicket(t.id)}
        className={cn(classes, "text-left hover:bg-surface-2")}
      >
        {content}
      </button>
    );
  }

  return (
    <span
      data-testid="room-ticket"
      data-ticket={t.id}
      data-travel={travel ? "moving" : undefined}
      tabIndex={0}
      aria-describedby={stateId}
      title={title}
      className={cn(classes, "hover:bg-surface-2")}
    >
      {content}
    </span>
  );
}
