import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { LIVE_STAGES, type LiveRoom } from "@/lib/types";
import { cn } from "@/lib/cn";

import {
  STAGE_URGENCY,
  type RoomTicket,
  type StageUrgency,
  stageUrgency,
  ticketUrgency,
  ticketsByStage,
  unheldBacklog,
  unheldMore,
} from "./liveUtils";

const MAX_MARKS = 5;

/** Round marks move or wait; square marks are stopped (as Ticket Status). The word and mark
 *  colours differ for the moving/handled states: their words stay muted (the pictures keep
 *  only the mark in colour), and a waiting mark is a hollow blue ring with a blue word. */
const LOOK: Record<
  StageUrgency,
  { square: boolean; hollow?: boolean; tone: string; wordTone: string }
> = {
  needs_you: { square: true, tone: "text-st-needs_you", wordTone: "text-st-needs_you" },
  unstick: { square: true, tone: "text-st-unstick", wordTone: "text-muted" },
  escalated: { square: false, tone: "text-st-escalated", wordTone: "text-st-escalated" },
  blocked: { square: true, tone: "text-st-blocked", wordTone: "text-st-blocked" },
  in_review: { square: false, tone: "text-st-review", wordTone: "text-muted" },
  working: { square: false, tone: "text-st-in_progress", wordTone: "text-muted" },
  queued: { square: false, hollow: true, tone: "text-st-next", wordTone: "text-st-next" },
};

/** Stopped or escalated states say how many; moving and waiting ones are just the word. */
function phrase(state: StageUrgency, count: number): string {
  switch (state) {
    case "needs_you":
      return `${count} needs you`;
    case "unstick":
      return `${count} unstick`;
    case "escalated":
      return `${count} escalated`;
    case "blocked":
      return `${count} blocked`;
    case "in_review":
      return "in review";
    case "working":
      return "working";
    case "queued":
      return "queued";
  }
}

/** Seven cells above a room's stages: short name, ticket total, up to five marks, and the most
 *  urgent state in words. The total is held tickets plus the room's unheld total (GRPH-3404). */
export function StageCells({ tickets, unheld }: { tickets: RoomTicket[]; unheld?: LiveRoom["unheld"] }) {
  const byStage = ticketsByStage(tickets);
  return (
    <ol className="mt-2 grid grid-cols-7 gap-px">
      {LIVE_STAGES.map((s) => {
        const total = byStage[s].length + unheldMore(unheld, s) + unheldBacklog(unheld, s);
        const urgency = stageUrgency(byStage[s], total);
        // Most urgent first, so the five marks never hide it. A ticket the read did not
        // list (backlog, over the cap) is a waiting mark.
        const states = byStage[s]
          .map(ticketUrgency)
          .sort((a, b) => STAGE_URGENCY.indexOf(a) - STAGE_URGENCY.indexOf(b));
        const marks = Array.from(
          { length: Math.min(total, MAX_MARKS) },
          (_, i): StageUrgency => states[i] ?? "queued",
        );
        return (
          <li
            key={s}
            data-testid="stage-cell"
            data-stage={s}
            data-state={urgency?.state ?? "empty"}
            className={cn(
              "flex min-w-0 flex-col items-center gap-0.5 rounded-md px-0.5 py-1 text-center",
              urgency?.state === "needs_you" && "bg-st-needs_you/10",
            )}
          >
            <abbr
              title={STAGE_LABEL[s]}
              className="font-mono text-small uppercase tracking-wider text-faint no-underline"
            >
              {STAGE_LABEL[s].slice(0, 4)}
            </abbr>
            <span
              data-testid="stage-count"
              className={cn("font-mono text-[13px] font-semibold tabular-nums", total === 0 && "text-faint")}
            >
              {total}
            </span>
            <span aria-hidden="true" className="flex h-2 items-center gap-0.5">
              {marks.map((m, i) => (
                <span
                  key={i}
                  data-testid="stage-mark"
                  data-state={m}
                  data-mark={LOOK[m].square ? "square" : "round"}
                  data-hollow={LOOK[m].hollow ? "true" : undefined}
                  className={cn(
                    "h-2 w-2",
                    LOOK[m].hollow
                      ? "border-[1.5px] border-current bg-transparent"
                      : "bg-current",
                    LOOK[m].square ? "rounded-[1px]" : "rounded-full",
                    LOOK[m].tone,
                  )}
                />
              ))}
            </span>
            <span
              data-testid="stage-phrase"
              className={cn("text-small leading-tight", urgency ? LOOK[urgency.state].wordTone : "text-faint")}
            >
              {urgency ? phrase(urgency.state, urgency.count) : "—"}
            </span>
          </li>
        );
      })}
    </ol>
  );
}
