import { cn } from "@/lib/cn";

import "./kit.css";
import { useReducedMotion } from "./shapes";

/**
 * Ticket Status (PRD-144, Kit components): one mark and one word. Props only.
 *   - Round marks move or wait; square marks are stopped.
 *   - Only "blocked (needs you)" pulses — and under reduced motion its ring stays, still.
 *   - The word is always in the DOM: `compact` hides it visually, never from a screen reader.
 */
export type TicketStatusState =
  | "working"
  | "in_review"
  | "next"
  | "queued"
  | "blocked_unstick"
  | "blocked_needs_you"
  | "escalated"
  | "loaded"
  | "done";

export const TICKET_STATUS_STATES: TicketStatusState[] = [
  "working",
  "in_review",
  "next",
  "queued",
  "blocked_unstick",
  "blocked_needs_you",
  "escalated",
  "loaded",
  "done",
];

interface Look {
  mark: "round" | "square";
  tone: string;
}

const LOOK: Record<TicketStatusState, Look> = {
  working: { mark: "round", tone: "text-st-in_progress" },
  in_review: { mark: "round", tone: "text-st-review" },
  next: { mark: "round", tone: "text-st-next" },
  queued: { mark: "round", tone: "text-st-backlog" },
  blocked_unstick: { mark: "square", tone: "text-st-unstick" },
  blocked_needs_you: { mark: "square", tone: "text-st-needs_you" },
  escalated: { mark: "round", tone: "text-st-escalated" },
  loaded: { mark: "round", tone: "text-st-done" },
  done: { mark: "square", tone: "text-st-done" },
};

/** The word for a state. `queued` carries its place in line when one is given. */
export function ticketStatusWord(state: TicketStatusState, position?: number | null): string {
  switch (state) {
    case "working":
      return "working";
    case "in_review":
      return "in review";
    case "next":
      return "next";
    case "queued":
      return position != null ? `queued #${position}` : "queued";
    case "blocked_unstick":
      return "blocked (unstick on it)";
    case "blocked_needs_you":
      return "blocked (needs you)";
    case "escalated":
      return "escalated";
    case "loaded":
      return "loaded";
    case "done":
      return "done";
  }
}

export interface TicketStatusProps {
  state: TicketStatusState;
  /** Place in the queue, for `queued`. */
  position?: number | null;
  /** Mark only on screen; the word stays for screen readers. */
  compact?: boolean;
  className?: string;
}

export function TicketStatus({ state, position, compact, className }: TicketStatusProps) {
  const reduced = useReducedMotion();
  const look = LOOK[state];
  const word = ticketStatusWord(state, position);
  const needsYou = state === "blocked_needs_you";
  return (
    <span
      data-testid="ticket-status"
      data-state={state}
      data-mark={look.mark}
      title={compact ? word : undefined}
      className={cn("inline-flex items-center gap-1.5 text-xs", look.tone, className)}
    >
      <span aria-hidden="true" className="relative inline-grid h-2 w-2 place-items-center">
        <span
          data-testid="ticket-status-mark"
          className={cn("h-2 w-2 bg-current", look.mark === "round" ? "rounded-full" : "rounded-[1px]")}
        />
        {needsYou && (
          <span
            data-testid="ticket-status-ring"
            className={cn("kit-ring", !reduced && "kit-pulse")}
          />
        )}
      </span>
      <span className={compact ? "sr-only" : undefined}>{word}</span>
    </span>
  );
}
