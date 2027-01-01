import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { cn } from "@/lib/cn";
import { LIVE_STAGES, type LiveRoomProgress, type LiveRoomPrd } from "@/lib/types";

import { TicketPill } from "./TicketPill";
import { type RoomTicket, prdLanes, ticketsByStage } from "./liveUtils";

interface PrdLanesProps {
  tickets: RoomTicket[];
  prds?: LiveRoomPrd[];
  maintenance?: LiveRoomProgress | null;
  /** Tickets that changed stage on the last poll; they travel unless motion is reduced. */
  moved: Set<string>;
  reduced: boolean;
  /** "+N more PRDs" opens the room alone. */
  onOpenRoom: () => void;
  onTicket?: (id: string) => void;
}

function progressWord(done: number | null, total: number | null): string {
  if (done === null || total === null) return "done not reported";
  return `${done}/${total} done`;
}

/**
 * One room's PRD lanes (GRPH-3521, PRD GRPH-P164 "PRDs and maintenance"): one lane per PRD
 * with a ticket on the board, ordered by most recent activity, five at most then "+N more
 * PRDs", and the maintenance lane last (fixes with no PRD; tickets on neither a PRD nor the
 * line stay here too, never dropped). Stages are the columns; tickets are the station pills.
 */
export function PrdLanes({
  tickets,
  prds,
  maintenance,
  moved,
  reduced,
  onOpenRoom,
  onTicket,
}: PrdLanesProps) {
  const { lanes, morePrds } = prdLanes(tickets, prds, maintenance);
  if (tickets.length === 0) return <p className="px-1 text-small text-faint">No tickets.</p>;
  const prdOnly = lanes.filter((l) => l.kind === "prd");
  const maintenanceOnly = lanes.filter((l) => l.kind === "maintenance");
  const renderLane = (lane: (typeof lanes)[number]) => {
    const byStage = ticketsByStage(lane.tickets);
    const maintenanceLane = lane.kind === "maintenance";
    return (
      <section
        key={lane.key}
        data-testid="room-prd"
        data-prd={lane.key}
        data-kind={lane.kind}
        data-done={lane.done ?? undefined}
        data-total={lane.total ?? undefined}
        aria-label={maintenanceLane ? "Maintenance lane" : `${lane.key} lane`}
        className="live-lane rounded-md"
      >
        <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5 px-1.5 pt-1">
          <span
            className={cn(
              "font-mono text-micro uppercase tracking-wide",
              maintenanceLane ? "text-st-review" : "text-st-next",
            )}
          >
            {maintenanceLane ? "Maintenance line" : "PRD"}
          </span>
          <span data-testid="lane-title" className="min-w-0 text-small text-fg">
            {lane.title ?? "Title not reported"}
          </span>
          <span data-testid="lane-meta" className="font-mono text-micro text-muted">
            {maintenanceLane ? "" : `${lane.key} · `}
            {progressWord(lane.done, lane.total)}
          </span>
        </div>
        <div data-testid="lane-belt" aria-hidden="true" className="live-lane-belt mx-1.5 my-1" />
        <div className="grid grid-cols-7 gap-px">
          {LIVE_STAGES.map((s) => (
            <div
              key={s}
              data-testid="lane-stage"
              data-stage={s}
              aria-label={STAGE_LABEL[s]}
              className="live-lane-stage flex min-h-7 min-w-0 flex-wrap content-start items-start justify-center gap-1 px-0 py-1"
            >
              {byStage[s].map((t) => (
                <TicketPill
                  key={t.id}
                  t={t}
                  travel={moved.has(t.id) && !reduced}
                  onTicket={onTicket}
                  fitId
                />
              ))}
            </div>
          ))}
        </div>
      </section>
    );
  };
  return (
    <div data-testid="prd-lanes" className="live-floor-grid relative mt-2 rounded-lg p-1">
      <div aria-hidden="true" className="live-lane-cols grid grid-cols-7 gap-px">
        {LIVE_STAGES.map((s) => (
          <span
            key={s}
            data-testid="prd-col"
            data-stage={s}
            className="text-center font-mono text-micro uppercase tracking-wider text-faint"
          >
            {STAGE_LABEL[s].slice(0, 4)}
          </span>
        ))}
      </div>
      <div className="relative mt-1">
        <div
          aria-hidden="true"
          data-testid="lane-column-lines"
          className="live-lane-lines pointer-events-none absolute inset-0 grid grid-cols-7 gap-px"
        >
          {LIVE_STAGES.map((s) => (
            <span
              key={s}
              data-testid="lane-column-line"
              data-stage={s}
              className="live-lane-col-line"
            />
          ))}
        </div>
        <div className="relative z-10 space-y-1.5">
          {prdOnly.map(renderLane)}
          {morePrds > 0 && (
            <button
              type="button"
              data-testid="room-prd-more"
              onClick={onOpenRoom}
              className="rounded-lg border border-control px-2 py-1 text-small text-muted hover:border-control-hover hover:text-fg-2"
            >
              +{morePrds} more PRDs
            </button>
          )}
          {maintenanceOnly.map(renderLane)}
        </div>
      </div>
    </div>
  );
}
