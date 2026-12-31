import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { TicketStatus } from "@/components/kit/TicketStatus";
import { LIVE_STAGES, type LiveRoom } from "@/lib/types";

import { PLAIN_BLOCKED, type RoomTicket, ticketStatusState, ticketsByStage, unheldBacklog, unheldMore } from "./liveUtils";

/** A ticket's status: the kit's mark and word, or a still square and the word "blocked" for
 *  a block the read attributes to nobody. */
export function QueueStatus({ t, compact = true }: { t: RoomTicket; compact?: boolean }) {
  const state = ticketStatusState(t);
  if (state !== PLAIN_BLOCKED) return <TicketStatus state={state} compact={compact} />;
  return (
    <span
      data-testid="ticket-status"
      data-state={PLAIN_BLOCKED}
      title={compact ? "blocked" : undefined}
      className="inline-flex items-center gap-1.5 text-xs text-st-blocked"
    >
      <span aria-hidden="true" className="h-2 w-2 rounded-[1px] bg-current" />
      <span className={compact ? "sr-only" : undefined}>blocked</span>
    </span>
  );
}

/** An open room (GRPH-2937, GRPH-3518): queues by stage across the full width, in tracker
 *  order (`sort_order`, then number), with status and holder per ticket. */
export function RoomQueues({ tickets, name, unheld }: { tickets: RoomTicket[]; name: string; unheld?: LiveRoom["unheld"] }) {
  const byStage = ticketsByStage(tickets);
  return (
    <div
      aria-label={`${name} queues`}
      className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-4 xl:grid-cols-7"
    >
      {LIVE_STAGES.map((s) => (
        <section
          key={s}
          data-testid="room-queue"
          data-stage={s}
          className="min-w-0 rounded-lg border border-line-2 bg-surface-1 p-2.5"
        >
          <h4 className="font-mono text-[11.5px] font-semibold uppercase tracking-wide text-fg-2">
            {STAGE_LABEL[s]}{" "}
            <span className="font-mono text-faint" title="tickets at this stage">
              {byStage[s].length + unheldMore(unheld, s) + unheldBacklog(unheld, s)}
            </span>
          </h4>
          {byStage[s].length === 0 ? (
            <p className="mt-1 text-small text-faint">
              {s === "release" ? "No releases are recorded." : "Nothing here."}
            </p>
          ) : (
            <ol className="mt-1.5 space-y-1.5">
              {byStage[s].map((t) => (
                <li
                  key={t.id}
                  data-testid="queue-row"
                  data-ticket={t.id}
                  className="rounded-md border border-line-2 bg-surface-2 px-2 py-1.5 text-[11.5px]"
                >
                  <div className="font-mono text-fg">{t.id}</div>
                  <div className="truncate text-muted" title={t.title}>
                    {t.title}
                  </div>
                  <QueueStatus t={t} compact={false} />
                  <span className="block truncate text-faint" data-testid="queue-holder">
                    {t.held ? t.holderLabel : ""}
                  </span>
                </li>
              ))}
              {unheldMore(unheld, s) > 0 && (
                <li data-testid="queue-more" className="text-small text-faint">
                  +{unheldMore(unheld, s)} more
                </li>
              )}
            </ol>
          )}
          {unheldBacklog(unheld, s) > 0 && (
            <p data-testid="queue-backlog" className="mt-1 text-small text-faint">
              {unheldBacklog(unheld, s)} in backlog
            </p>
          )}
        </section>
      ))}
    </div>
  );
}
