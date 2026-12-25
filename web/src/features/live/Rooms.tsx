import * as React from "react";

import { useReducedMotion } from "@/components/kit/shapes";
import type { LiveRoom } from "@/lib/types";

import { Room, type RoomsView } from "./Room";
import { roomTickets } from "./liveUtils";
import "./live.css";

/** Which tickets changed stage since the previous poll of the rooms. The first read moves
 *  nothing: there is no earlier stage to travel from. */
function useMovedTickets(rooms: LiveRoom[]): Set<string> {
  const prev = React.useRef<Map<string, string | null> | null>(null);
  const [moved, setMoved] = React.useState<Set<string>>(() => new Set());
  React.useEffect(() => {
    const now = new Map<string, string | null>();
    for (const r of rooms) {
      for (const t of roomTickets(r.board)) now.set(`${r.project_id}:${t.id}`, t.stage);
    }
    const next = new Set<string>();
    if (prev.current) {
      for (const [k, stage] of now) {
        if (prev.current.has(k) && prev.current.get(k) !== stage) next.add(k);
      }
    }
    prev.current = now;
    setMoved(next);
  }, [rooms]);
  return moved;
}

interface RoomsProps {
  rooms: LiveRoom[];
  view: RoomsView;
  hidden: Set<string>;
  /** Rooms not updating, by project id: their tickets stop showing as moving. */
  stale?: Set<string>;
  onHide: (projectId: string) => void;
  onShow: (projectId: string) => void;
  /** A ticket id clicked in a room: the side panel's stream filters to it (GRPH-2941). */
  onTicket?: (ticketId: string) => void;
}

/** Each project in the filter is a room (GRPH-2937). */
export function Rooms({ rooms, view, hidden, stale, onHide, onShow, onTicket }: RoomsProps) {
  const reduced = useReducedMotion();
  const moved = useMovedTickets(rooms);
  const [openId, setOpenId] = React.useState<string | null>(null);
  const shown = rooms.filter((r) => !hidden.has(r.project_id));
  const hiddenRooms = rooms.filter((r) => hidden.has(r.project_id));
  return (
    <div className="space-y-3">
      {hiddenRooms.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-[11.5px] text-muted">
          <span>Hidden:</span>
          {hiddenRooms.map((r) => (
            <button
              key={r.project_id}
              type="button"
              onClick={() => onShow(r.project_id)}
              className="rounded-md border border-control px-1.5 py-0.5 hover:border-control-hover hover:text-fg-2"
            >
              Show {r.name}
            </button>
          ))}
        </div>
      )}
      {shown.map((r) => {
        const roomMoved = new Set(
          [...moved].filter((k) => k.startsWith(`${r.project_id}:`)).map((k) => k.slice(r.project_id.length + 1)),
        );
        return (
          <Room
            key={r.project_id}
            room={r}
            view={view}
            open={openId === r.project_id}
            moved={roomMoved}
            reduced={reduced || !!stale?.has(r.project_id)}
            onToggleOpen={() => setOpenId((id) => (id === r.project_id ? null : r.project_id))}
            onHide={() => onHide(r.project_id)}
            onTicket={onTicket}
          />
        );
      })}
      {shown.length === 0 && rooms.length > 0 && (
        <p className="text-[11.5px] text-faint">Every room is hidden.</p>
      )}
    </div>
  );
}
