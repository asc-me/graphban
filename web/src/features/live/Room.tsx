import { Fragment, useState } from "react";

import { HandOff } from "@/components/kit/HandOff";
import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { TicketChip } from "@/components/kit/TicketChip";
import { formatCount } from "@/lib/format";
import { LIVE_STAGES, type LiveRoom } from "@/lib/types";
import { cn } from "@/lib/cn";

import { QueueStatus, RoomQueues } from "./RoomQueues";
import { StageCells } from "./StageCells";
import {
  type RoomTicket,
  roomCounts,
  roomTickets,
  ticketUrgency,
  unheldMore,
  ticketsByPrd,
  ticketFaceFill,
  ticketsByStage,
} from "./liveUtils";

export type RoomsView = "stage" | "prd";

/** One project a room links to or is linked from: its id to open, and the name to show. */
export interface RoomLink {
  id: string;
  label: string;
}

/** Projects a room links to or is linked from, named by their tags when known. */
export interface RoomLinks {
  to: RoomLink[];
  from: RoomLink[];
}

interface RoomProps {
  room: LiveRoom;
  /** The room's project tag, from the project read. */
  tag: string;
  links: RoomLinks;
  /** The room's initial view: `stage`, or `prd` for an old `view=prd` link. */
  initialView: RoomsView;
  /** True when the room is opened alone at full width with its queues. */
  open: boolean;
  /** A new Show room request for this project. */
  revealNonce?: number;
  /** Tickets that changed stage on the last poll; they travel unless motion is reduced. */
  moved: Set<string>;
  reduced: boolean;
  onOpenAlone: () => void;
  /** Clicking a linked project's name opens that project's room. */
  onOpenRoom?: (projectId: string) => void;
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

/** One room (GRPH-2937, GRPH-3518): a project's seven stages, its tickets as Ticket Chips,
 *  the ticket total and state above each stage, a count line, a view choice per room, and
 *  collapse / open-alone. A ticket that needs a person borders the card and adds its badge. */
export function Room({
  room,
  tag,
  links,
  initialView,
  open,
  revealNonce,
  moved,
  reduced,
  onOpenAlone,
  onOpenRoom,
  onHide,
  onTicket,
}: RoomProps) {
  const tickets = roomTickets(room.board, room.unheld);
  const counts = roomCounts(room.board, tickets);
  const needsYou = tickets.filter((t) => ticketUrgency(t) === "needs_you").length;
  const [view, setView] = useState<RoomsView>(initialView);
  const [collapse, setCollapse] = useState({ collapsed: false, nonce: revealNonce });
  // Expand in this render so Rooms can find the mounted ticket in its reveal effect.
  if (revealNonce !== undefined && revealNonce !== collapse.nonce) {
    setCollapse({ collapsed: false, nonce: revealNonce });
  }
  const { collapsed } = collapse;
  return (
    <section
      data-testid="live-room"
      data-project={room.project_id}
      data-needs-you={needsYou > 0 ? needsYou : undefined}
      aria-label={`Room ${room.name}`}
      className={cn(
        "rounded-[11px] border bg-surface-2 p-3.5",
        needsYou > 0 ? "border-st-needs_you" : "border-line-2",
      )}
    >
      <header
        className={cn(
          "-mx-3.5 border-b border-line-2 px-3.5 pb-2.5",
          open ? "flex flex-wrap items-center gap-x-3 gap-y-2" : "space-y-2",
        )}
      >
        <div className="flex min-w-0 flex-wrap items-baseline gap-2">
          <h3 className="min-w-0 text-[15px] font-semibold">
            <button
              type="button"
              onClick={onOpenAlone}
              title={`Open ${room.name} alone`}
              className="truncate text-left hover:underline"
            >
              {room.name}
            </button>
          </h3>
          <span data-testid="room-tag" className="font-mono text-small text-faint">
            {tag}
          </span>
          {(links.to.length > 0 || links.from.length > 0) && (
            <span
              data-testid="room-links"
              className="rounded-md border border-line-2 px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-wide text-muted"
            >
              {links.to.length > 0 && (
                <span data-testid="room-linked-to" className="text-st-next">
                  Linked to{" "}
                  {links.to.map((l, i) => (
                    <Fragment key={l.id}>
                      {i > 0 && ", "}
                      <button
                        type="button"
                        onClick={() => onOpenRoom?.(l.id)}
                        className="hover:underline"
                      >
                        {l.label}
                      </button>
                    </Fragment>
                  ))}
                </span>
              )}
              {links.to.length > 0 && links.from.length > 0 && " · "}
              {links.from.length > 0 && (
                <span data-testid="room-linked-from">
                  Linked from{" "}
                  {links.from.map((l, i) => (
                    <Fragment key={l.id}>
                      {i > 0 && ", "}
                      <button
                        type="button"
                        onClick={() => onOpenRoom?.(l.id)}
                        className="hover:underline"
                      >
                        {l.label}
                      </button>
                    </Fragment>
                  ))}
                </span>
              )}
            </span>
          )}
        </div>
        <div className={cn("flex flex-wrap items-center gap-2", open && "ml-auto")}>
          <p data-testid="room-counts" className="text-small text-muted">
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
            {counts.held === null ? "held back not reported" : `${formatCount(counts.held)} held back`}
          </p>
          {needsYou > 0 && (
            <span
              data-testid="room-needs-you"
              className="inline-flex items-center gap-1.5 rounded-md border border-st-needs_you/70 bg-st-needs_you/10 px-2 py-0.5 text-small font-medium text-st-needs_you"
            >
              <span aria-hidden="true" className="h-2 w-2 rounded-[1px] bg-current" />
              {needsYou} needs you
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <div
            role="group"
            aria-label={`${room.name} view`}
            className="inline-flex overflow-hidden rounded-lg border border-control"
          >
            <button
              type="button"
              aria-pressed={view === "stage"}
              onClick={() => setView("stage")}
              className={cn(
                "px-2 py-1 text-[11.5px]",
                view === "stage" ? "bg-surface-3 text-fg" : "text-muted hover:text-fg-2",
              )}
            >
              By stage
            </button>
            <button
              type="button"
              aria-pressed={view === "prd"}
              onClick={() => setView("prd")}
              className={cn(
                "border-l border-control px-2 py-1 text-[11.5px]",
                view === "prd" ? "bg-surface-3 text-fg" : "text-muted hover:text-fg-2",
              )}
            >
              PRDs and maintenance
            </button>
          </div>
          <button
            type="button"
            onClick={() => setCollapse((c) => ({ ...c, collapsed: !c.collapsed }))}
            aria-expanded={!collapsed}
            className="rounded-lg border border-control px-2 py-1 text-[11.5px] text-muted hover:border-control-hover hover:text-fg-2"
          >
            {collapsed ? "Expand" : "Collapse"}
          </button>
          <button
            type="button"
            onClick={onHide}
            aria-label={`Hide ${room.name}`}
            className="rounded-lg border border-control px-2 py-1 text-[11.5px] text-muted hover:border-control-hover hover:text-fg-2"
          >
            Hide
          </button>
        </div>
      </header>
      <div data-testid="stage-row" className="-mx-3.5 border-b border-line-2 px-3.5 pb-2">
        <StageCells tickets={tickets} unheld={room.unheld} />
      </div>
      {!collapsed &&
        (view === "stage" ? (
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
        ))}
      {!collapsed && open && <RoomQueues tickets={tickets} name={room.name} unheld={room.unheld} />}
    </section>
  );
}
