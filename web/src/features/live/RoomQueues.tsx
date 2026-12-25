import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { TicketStatus } from "@/components/kit/TicketStatus";
import { LIVE_STAGES } from "@/lib/types";

import { type RoomTicket, ticketStatusState, ticketsByStage } from "./liveUtils";

/** An open room (GRPH-2937): queues by stage, in tracker order (`sort_order`, then number),
 *  with status and holder per ticket. */
export function RoomQueues({ tickets, name }: { tickets: RoomTicket[]; name: string }) {
  const byStage = ticketsByStage(tickets);
  return (
    <div aria-label={`${name} queues`} className="mt-3 grid gap-3 md:grid-cols-2 xl:grid-cols-4">
      {LIVE_STAGES.map((s) => (
        <section key={s} data-testid="room-queue" data-stage={s} className="min-w-0">
          <h4 className="text-[11.5px] font-semibold text-fg-2">
            {STAGE_LABEL[s]} <span className="font-mono text-faint">{byStage[s].length}</span>
          </h4>
          {byStage[s].length === 0 ? (
            <p className="mt-1 text-[11px] text-faint">
              {s === "release" ? "No releases are recorded." : "Nothing here."}
            </p>
          ) : (
            <ol className="mt-1 space-y-1">
              {byStage[s].map((t) => (
                <li
                  key={t.id}
                  data-testid="queue-row"
                  data-ticket={t.id}
                  className="flex min-w-0 items-center gap-2 text-[11.5px]"
                >
                  <span className="font-mono text-fg">{t.id}</span>
                  <span className="min-w-0 flex-1 truncate text-muted" title={t.title}>
                    {t.title}
                  </span>
                  <TicketStatus state={ticketStatusState(t)} compact />
                  <span className="truncate text-faint" data-testid="queue-holder">
                    {t.holderLabel}
                  </span>
                </li>
              ))}
            </ol>
          )}
        </section>
      ))}
    </div>
  );
}
