import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { cn } from "@/lib/cn";
import type { LiveRoom, LiveStage, LiveStageCount } from "@/lib/types";

import { TicketPill } from "./TicketPill";
import { type RoomTicket, ticketUrgency, ticketsByStage, unheldMore } from "./liveUtils";

const MAX_PILLS = 4;
const TOP: LiveStage[] = ["spec", "plan", "build", "review"];
const BOTTOM: LiveStage[] = ["merge", "release", "learn"];

interface StationsProps {
  tickets: RoomTicket[];
  unheld?: LiveRoom["unheld"];
  /** Agents working at each stage now, from the board read. */
  stages?: LiveStageCount[];
  /** Today's done count; null when the server does not send one. */
  doneToday: number | null;
  moved: Set<string>;
  reduced: boolean;
  /** "+N more" opens the room. */
  onOpenRoom: () => void;
  onTicket?: (id: string) => void;
}

function agentCount(stage: LiveStage, stages: LiveStageCount[] | undefined, tickets: RoomTicket[]): number {
  const sent = stages?.find((s) => s.stage === stage)?.agents;
  if (sent !== undefined) return sent;
  // An older server sends no per-stage agent count; fall back to the holders on the board.
  return new Set(tickets.filter((t) => t.held && t.stage === stage).map((t) => t.holderId)).size;
}

/**
 * A room's seven stations on a faint grid (GRPH-3519, PRD GRPH-P164 "Stations and conveyor").
 * Spec, Plan, Build and Review run left to right on top; Merge, Release and Learn run right
 * to left below, joined by a dashed walkway from "In" to "Done N". Release is empty with a
 * dashed outline. Each station holds at most four ticket pills and then "+N more".
 */
export function Stations({
  tickets,
  unheld,
  stages,
  doneToday,
  moved,
  reduced,
  onOpenRoom,
  onTicket,
}: StationsProps) {
  const byStage = ticketsByStage(tickets);

  const station = (s: LiveStage) => {
    const list = s === "release" ? [] : byStage[s];
    const shown = list.slice(0, MAX_PILLS);
    const more = Math.max(0, list.length - MAX_PILLS) + (s === "release" ? 0 : unheldMore(unheld, s));
    const agents = agentCount(s, stages, tickets);
    const needsYou = list.some((t) => ticketUrgency(t) === "needs_you");
    const release = s === "release";
    return (
      <div key={s} data-testid="room-stage" data-stage={s} className="min-w-0 flex-1">
        <section
          data-testid="station"
          data-stage={s}
          aria-label={`${STAGE_LABEL[s]} station`}
          className={cn(
            "live-station flex min-h-[112px] flex-col rounded-[10px] border bg-surface-1",
            release
              ? "border-dashed border-line-2"
              : needsYou
                ? "border-st-needs_you"
                : "border-line-2",
          )}
        >
          <div className="live-station-body flex flex-1 flex-col">
          <div className="text-center">
            <div
              data-testid="station-name"
              className="font-mono text-small uppercase tracking-wider text-fg-2"
            >
              {STAGE_LABEL[s]}
            </div>
            <div data-testid="station-agents" className="text-small text-faint">
              {agents} {agents === 1 ? "agent" : "agents"}
            </div>
            {agents > 0 && (
              <span
                data-testid="station-bar"
                aria-hidden="true"
                className={cn(
                  "live-station-bar mt-1 inline-block h-0.5 w-8 rounded-full bg-st-in_progress",
                  reduced && "live-stopped",
                )}
              />
            )}
          </div>
          {!release && (
            <div data-testid="station-pills" className="mt-2.5 flex flex-wrap content-start gap-1.5">
              {shown.map((t) => (
                <TicketPill key={t.id} t={t} travel={moved.has(t.id) && !reduced} onTicket={onTicket} />
              ))}
              {more > 0 && (
                <button
                  type="button"
                  data-testid="station-more"
                  onClick={onOpenRoom}
                  className="rounded-full border border-dashed border-line-2 px-2 py-0.5 text-xs text-muted hover:border-control-hover hover:text-fg-2"
                >
                  +{more} more
                </button>
              )}
            </div>
          )}
          </div>
        </section>
      </div>
    );
  };

  const row = (list: LiveStage[], reverse: boolean) => (
    <div
      data-testid={reverse ? "stations-bottom" : "stations-top"}
      className={cn("flex items-stretch gap-0.5", reverse && "flex-row-reverse px-7")}
    >
      {list.flatMap((s, i) => {
        const parts = [];
        if (i > 0) {
          parts.push(
            <span
              key={`${s}-walkway`}
              aria-hidden="true"
              className="my-auto w-1 shrink-0 border-t border-dashed border-line-2"
            />,
          );
        }
        parts.push(station(s));
        return parts;
      })}
    </div>
  );

  const done = doneToday === null ? "Done not reported" : `Done ${doneToday}`;
  return (
    <div className="live-floor-grid relative mt-2 rounded-lg p-1" data-testid="stations">
      <div className="relative">
        {row(TOP, false)}
        <div className="relative my-1.5 flex items-center justify-end pr-10">
          <span
            data-testid="walkway-in"
            className="mr-1 font-mono text-[10px] uppercase tracking-wide text-faint"
          >
            In
          </span>
          <span aria-hidden="true" className="h-3 border-l border-dashed border-line-2" />
        </div>
        {row(BOTTOM, true)}
      </div>
      <div className="mt-1.5 flex items-center gap-1.5 text-small text-faint">
        <span
          data-testid="walkway-done"
          className="font-mono text-[10px] uppercase tracking-wide"
          title={
            doneToday === null
              ? "This server does not send a done-today count."
              : "Tickets done since the start of today"
          }
        >
          ◀ {done}
        </span>
        <span aria-hidden="true" className="h-px flex-1 border-t border-dashed border-line-2" />
      </div>
    </div>
  );
}
