import * as React from "react";

import { useReducedMotion } from "@/components/kit/shapes";
import type { LiveRoom } from "@/lib/types";

import { Room, type RoomLinks, type RoomsView } from "./Room";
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

/** Which projects a room links to or is linked from, as tags when the project read has them.
 *  Directions on the read are relative to the filter's home room (`self`); invert them for a
 *  linked room so its header still describes its own links. */
function roomLinks(
  room: LiveRoom,
  rooms: LiveRoom[],
  label: (r: LiveRoom) => string,
): RoomLinks {
  const to: RoomLinks["to"] = [];
  const from: RoomLinks["from"] = [];
  const add = (list: RoomLinks["to"], other: LiveRoom) =>
    list.push({ id: other.project_id, label: label(other) });
  if (room.direction === "self") {
    for (const other of rooms) {
      if (other.project_id === room.project_id) continue;
      if (other.direction === "out" || other.direction === "both") add(to, other);
      if (other.direction === "in" || other.direction === "both") add(from, other);
    }
  } else {
    const home = rooms.find((r) => r.direction === "self");
    if (home && home.project_id !== room.project_id) {
      if (room.direction === "in" || room.direction === "both") add(to, home);
      if (room.direction === "out" || room.direction === "both") add(from, home);
    }
  }
  return { to, from };
}

export interface RoomReveal {
  projectId: string;
  ticket: string;
  /** Changes on every request, so showing the same room twice marks again. */
  nonce: number;
}

interface RoomsProps {
  rooms: LiveRoom[];
  /** Full reads by home project in All projects, including links outside the grid. */
  roomReads: Map<string, LiveRoom[]>;
  onSelectProject: (projectId: string) => void;
  initialView: RoomsView;
  /** Project id -> tag, from the project read. */
  projectTags?: Record<string, string>;
  hidden: Set<string>;
  /** Rooms not updating, by project id: their tickets stop showing as moving. */
  stale?: Set<string>;
  onHide: (projectId: string) => void;
  onShow: (projectId: string) => void;
  /** Bumped by "Show all". A room opened alone would stay the only one drawn after the
   *  page clears `hidden`, so this epoch drops that solo and every room comes back. */
  showAllEpoch: number;
  /** A ticket id clicked in a room: the side panel's stream filters to it (GRPH-2941). */
  onTicket?: (ticketId: string) => void;
  /** Bring a room into view and mark one ticket for a moment (GRPH-3523). */
  reveal?: RoomReveal | null;
}

/** Each project in the filter is a room card in a grid (GRPH-2937, GRPH-3518). Clicking a
 *  project name opens that room alone at full width with its queues; "All rooms" goes back. */
export function Rooms({
  rooms,
  roomReads,
  onSelectProject,
  initialView,
  projectTags,
  hidden,
  stale,
  onHide,
  onShow,
  showAllEpoch,
  onTicket,
  reveal,
}: RoomsProps) {
  const reduced = useReducedMotion();
  const moved = useMovedTickets(rooms);
  const [soloId, setSoloId] = React.useState<string | null>(null);
  const rootRef = React.useRef<HTMLDivElement>(null);
  const lastReveal = React.useRef(0);
  const marked = React.useRef<{ el: HTMLElement; timer: number } | null>(null);
  const [seenEpoch, setSeenEpoch] = React.useState(showAllEpoch);
  // Adjust during render so the click that shows every room does not paint one more
  // frame of the room that was open alone.
  if (showAllEpoch !== seenEpoch) {
    setSeenEpoch(showAllEpoch);
    setSoloId(null);
  }
  const shown = rooms.filter((r) => !hidden.has(r.project_id));
  const solo = soloId && shown.some((r) => r.project_id === soloId) ? soloId : null;
  const visible = solo ? shown.filter((r) => r.project_id === solo) : shown;
  const label = (r: LiveRoom) => projectTags?.[r.project_id] ?? r.name;
  // Open a room already in the grid alone. A link outside it (e.g. a benchmark)
  // selects that project explicitly, so only the click starts its rooms read.
  function openRoom(projectId: string) {
    if (hidden.has(projectId)) onShow(projectId);
    if (rooms.some((r) => r.project_id === projectId)) setSoloId(projectId);
    else onSelectProject(projectId);
  }

  React.useEffect(
    () => () => {
      if (marked.current) {
        window.clearTimeout(marked.current.timer);
        marked.current.el.classList.remove("live-ticket-marked");
        delete marked.current.el.dataset.marked;
        marked.current = null;
      }
    },
    [],
  );

  React.useEffect(() => {
    if (!reveal || reveal.nonce === lastReveal.current) return;
    // A room opened alone hides the other rooms: go back to the grid so the room can show.
    if (solo && solo !== reveal.projectId) {
      setSoloId(null);
      return;
    }
    const root = rootRef.current;
    if (!root) return;
    const roomEl = [...root.querySelectorAll<HTMLElement>('[data-testid="live-room"]')].find(
      (el) => el.dataset.project === reveal.projectId,
    );
    if (!roomEl) return;
    lastReveal.current = reveal.nonce;
    if (typeof roomEl.scrollIntoView === "function") {
      roomEl.scrollIntoView({
        behavior: reduced ? "auto" : "smooth",
        block: "center",
      });
    }
    const ticketEl = [...roomEl.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')].find(
      (el) => el.dataset.ticket === reveal.ticket,
    );
    if (!ticketEl) return;
    if (marked.current) {
      window.clearTimeout(marked.current.timer);
      marked.current.el.classList.remove("live-ticket-marked");
      delete marked.current.el.dataset.marked;
    }
    ticketEl.classList.add("live-ticket-marked");
    ticketEl.dataset.marked = "true";
    const timer = window.setTimeout(() => {
      ticketEl.classList.remove("live-ticket-marked");
      delete ticketEl.dataset.marked;
      if (marked.current?.el === ticketEl) marked.current = null;
    }, 2200);
    marked.current = { el: ticketEl, timer };
  }, [reveal, solo, hidden, reduced]);

  return (
    <div ref={rootRef} className="space-y-3">
      {solo && (
        <button
          type="button"
          onClick={() => setSoloId(null)}
          className="rounded-lg border border-control px-2.5 py-1 text-[12px] text-muted hover:border-control-hover hover:text-fg-2"
        >
          All rooms
        </button>
      )}
      <div className="live-rooms-grid">
        {visible.map((r) => {
          const roomMoved = new Set(
            [...moved].filter((k) => k.startsWith(`${r.project_id}:`)).map((k) => k.slice(r.project_id.length + 1)),
          );
          return (
            <Room
              key={r.project_id}
              room={r}
              tag={projectTags?.[r.project_id] ?? r.project_id.toUpperCase()}
              links={roomLinks(r, roomReads.get(r.project_id) ?? rooms, label)}
              initialView={initialView}
              open={solo === r.project_id}
              revealNonce={reveal?.projectId === r.project_id ? reveal.nonce : undefined}
              moved={roomMoved}
              reduced={reduced || !!stale?.has(r.project_id)}
              onOpenAlone={() => setSoloId(r.project_id)}
              onOpenRoom={openRoom}
              onHide={() => {
                if (solo === r.project_id) setSoloId(null);
                onHide(r.project_id);
              }}
              onTicket={onTicket}
            />
          );
        })}
      </div>
      {shown.length === 0 && rooms.length > 0 && (
        <p className="text-[11.5px] text-faint">Every room is hidden.</p>
      )}
    </div>
  );
}
