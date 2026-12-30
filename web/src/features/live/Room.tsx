import { HandOff } from "@/components/kit/HandOff";
import { STAGE_LABEL, StageStrip } from "@/components/kit/StageStrip";
import { TicketChip } from "@/components/kit/TicketChip";
import { formatCount } from "@/lib/format";
import { LIVE_STAGES, type LiveRoom } from "@/lib/types";
import { cn } from "@/lib/cn";

import { QueueStatus, RoomQueues } from "./RoomQueues";
import {
  type RoomTicket,
  roomCounts,
  roomTickets,
  stageAgentCounts,
  unheldMore,
  ticketsByPrd,
  ticketFaceFill,
  ticketsByStage,
} from "./liveUtils";

export type RoomsView = "stage" | "prd";

const DIRECTION: Record<LiveRoom["direction"], string> = {
  self: "this project",
  out: "linked from here",
  in: "links here",
  both: "linked both ways",
};

interface RoomProps {
  room: LiveRoom;
  view: RoomsView;
  open: boolean;
  /** Tickets that changed stage on the last poll; they travel unless motion is reduced. */
  moved: Set<string>;
  reduced: boolean;
  onToggleOpen: () => void;
  onHide: () => void;
  /** Clicking a ticket id filters the side panel's stream to that ticket (GRPH-2941). */
  onTicket?: (ticketId: string) => void;
}

/** A ticket in a stage cell: its chip and status. A ticket at Review also draws a Hand-off,
 *  builder to reviewer — or to "no one yet" while no reviewer has claimed it (GRPH-2938).
 *  A builder off the board is the one the item records (GRPH-3119); an item that records
 *  none is undeclared, never guessed from the reviewer. */
function Chip({ t, travel, onTicket }: { t: RoomTicket; travel: boolean; onTicket?: (id: string) => void }) {
  return (
    <span
      data-testid="room-ticket"
      data-ticket={t.id}
      data-travel={travel ? "moving" : undefined}
      className={cn("inline-flex flex-wrap items-center gap-1", travel && "live-travel")}
      title={t.held ? `${t.id} · ${t.title} · ${t.holderLabel}` : `${t.id} · ${t.title} · no holder`}
    >
      {onTicket ? (
        <button
          type="button"
          onClick={() => onTicket(t.id)}
          aria-label={`Filter the stream to ${t.id}`}
          className="rounded-md hover:bg-surface-3"
        >
          <TicketChip
            id={t.id}
            bounces={t.bounces}
            face={t.held ? { vendor: t.vendor, model: t.model, name: t.holderLabel, ...ticketFaceFill(t.kind) } : null}
          />
        </button>
      ) : (
        <TicketChip
          id={t.id}
          bounces={t.bounces}
          face={t.held ? { vendor: t.vendor, model: t.model, name: t.holderLabel, ...ticketFaceFill(t.kind) } : null}
        />
      )}
      <QueueStatus t={t} />
      {t.stage === "review" && (
        <HandOff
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
    </span>
  );
}

function StageRow({
  tickets,
  moved,
  reduced,
  label,
  onTicket,
  unheld,
}: {
  tickets: RoomTicket[];
  moved: Set<string>;
  reduced: boolean;
  label?: string;
  onTicket?: (id: string) => void;
  unheld?: LiveRoom["unheld"];
}) {
  const byStage = ticketsByStage(tickets);
  return (
    <div className="grid grid-cols-7 gap-px" aria-label={label}>
      {LIVE_STAGES.map((s) => (
        <div
          key={s}
          data-testid="room-stage"
          data-stage={s}
          aria-label={STAGE_LABEL[s]}
          className="flex min-h-7 min-w-0 flex-wrap content-start gap-1 px-1 py-1"
        >
          {byStage[s].map((t) => (
            <Chip key={t.id} t={t} travel={moved.has(t.id) && !reduced} onTicket={onTicket} />
          ))}
          {unheld && unheldMore(unheld, s) > 0 && (
            <span data-testid="room-more" className="text-small text-faint">
              +{unheldMore(unheld, s)} more
            </span>
          )}
        </div>
      ))}
    </div>
  );
}

/** One room (GRPH-2937): a project's seven stages, its tickets as Ticket Chips, the agents
 *  working at each stage, and a count line. */
export function Room({ room, view, open, moved, reduced, onToggleOpen, onHide, onTicket }: RoomProps) {
  const tickets = roomTickets(room.board, room.unheld);
  const counts = roomCounts(room.board, tickets);
  return (
    <section
      data-testid="live-room"
      data-project={room.project_id}
      aria-label={`Room ${room.name}`}
      className="rounded-[11px] border border-line-2 bg-surface-2 p-3.5"
    >
      <header className="flex flex-wrap items-baseline gap-2">
        <h3 className="text-[13px] font-semibold">{room.name}</h3>
        <span className="text-small text-faint">{DIRECTION[room.direction]}</span>
        <p data-testid="room-counts" className="ml-auto font-mono text-small text-muted">
          {formatCount(counts.inFlight)} in flight ·{" "}
          <span
            title={
              room.board.done_today
                ? `Done since 00:00 ${room.board.done_today.timezone}`
                : "This server does not send a done-today count."
            }
          >
            {counts.doneToday === null
              ? "done today not reported"
              : `${formatCount(counts.doneToday)} done today`}
          </span>{" "}
          · {formatCount(counts.bounces)} {counts.bounces === 1 ? "bounce" : "bounces"} ·{" "}
          {counts.held === null ? "held not reported" : `${formatCount(counts.held)} held`}
        </p>
        <button
          type="button"
          onClick={onToggleOpen}
          aria-expanded={open}
          className="text-[11.5px] text-muted hover:text-fg-2"
        >
          {open ? "Close" : "Open"} {room.name}
        </button>
        <button type="button" onClick={onHide} className="text-[11.5px] text-muted hover:text-fg-2">
          Hide {room.name}
        </button>
      </header>
      <p className="mt-2 text-small text-faint">Number above each stage: agents working there</p>
      <StageStrip counts={stageAgentCounts(room.board)} />
      {view === "stage" ? (
        <StageRow tickets={tickets} moved={moved} reduced={reduced} onTicket={onTicket} unheld={room.unheld} />
      ) : (
        <div className="mt-1 space-y-1">
          {ticketsByPrd(tickets).map((g) => (
            <div key={g.key} data-testid="room-prd" data-prd={g.key}>
              <div className="px-1 text-small font-medium text-fg-2">{g.key}</div>
              <StageRow tickets={g.tickets} moved={moved} reduced={reduced} label={g.key} onTicket={onTicket} />
            </div>
          ))}
          {tickets.length === 0 && <p className="px-1 text-small text-faint">No tickets.</p>}
        </div>
      )}
      {open && <RoomQueues tickets={tickets} name={room.name} unheld={room.unheld} />}
    </section>
  );
}
