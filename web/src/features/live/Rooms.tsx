import * as React from "react";

import { useReducedMotion } from "@/components/kit/shapes";
import type { LiveRoom, LiveStage } from "@/lib/types";

import { Room, type RoomLinks, type RoomsView } from "./Room";
import { isBackwardMove, roomTickets, type TicketMove } from "./liveUtils";
import "./live.css";

interface SeenTicket {
  stage: LiveStage | null;
  bounces: number;
  escalated: boolean;
}

interface RoomMotion {
  /** `project:ticket` keys whose stage changed since the previous poll. */
  moved: Set<string>;
  /** Every changed ticket's move, keyed `project:ticket`. */
  changes: Map<string, TicketMove>;
  /** The latest hand-off, bounce or escalation per project. */
  latest: Map<string, TicketMove>;
}

const NO_MOVED: Set<string> = new Set();
const NO_TRAVEL: Map<string, TicketMove> = new Map();

/** Pill centres in viewport pixels, while the DOM still shows the previous poll. */
function pillCentres(root: HTMLElement): Map<string, { x: number; y: number }> {
  const seated = new Map<string, { x: number; y: number }>();
  for (const roomEl of root.querySelectorAll<HTMLElement>('[data-testid="live-room"]')) {
    const project = roomEl.dataset.project;
    if (!project) continue;
    for (const pill of roomEl.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')) {
      const id = pill.dataset.ticket;
      if (!id) continue;
      const rect = pill.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) continue;
      seated.set(`${project}:${id}`, {
        x: rect.left + rect.width / 2,
        y: rect.top + rect.height / 2,
      });
    }
  }
  return seated;
}

/** Which tickets changed stage since the previous poll of the rooms, and the latest change
 *  in each room. The first read moves nothing: there is no earlier stage to travel from.
 *  Held and unheld tickets are both watched; only the latest polled stage counts. Each moved
 *  ticket carries the pill centre from just before this commit, so a scroll or a layout
 *  change since the last poll is included. A viewport point saved at that poll is not. */
function useMovedTickets(
  rooms: LiveRoom[],
  rootRef: React.RefObject<HTMLDivElement | null>,
): RoomMotion {
  const prev = React.useRef<Map<string, SeenTicket> | null>(null);
  const positions = React.useRef<Map<string, { x: number; y: number }>>(new Map());
  const measuredFor = React.useRef<LiveRoom[] | null>(null);
  const kept = React.useRef<Map<string, TicketMove>>(new Map());
  const settle = React.useRef<number | null>(null);
  // Render still sees the previous commit's pills. Read them now, before this commit
  // moves a ticket into its new station. The next poll is about 50s later; the page may
  // have scrolled or a room may have been hidden since the centres were last needed.
  if (measuredFor.current !== rooms) {
    measuredFor.current = rooms;
    if (rootRef.current) {
      const fresh = pillCentres(rootRef.current);
      if (fresh.size > 0) positions.current = fresh;
    }
  }
  const [motion, setMotion] = React.useState<RoomMotion>(() => ({
    moved: new Set(),
    changes: new Map(),
    latest: new Map(),
  }));
  React.useEffect(
    () => () => {
      if (settle.current !== null) window.clearTimeout(settle.current);
    },
    [],
  );
  // Flush the move before paint so Stations can position the new pill at its old centre.
  React.useLayoutEffect(() => {
    if (settle.current !== null) {
      window.clearTimeout(settle.current);
      settle.current = null;
    }
    const now = new Map<string, SeenTicket>();
    const next = new Set<string>();
    const changes = new Map<string, TicketMove>();
    const latest = new Map(kept.current);
    for (const r of rooms) {
      let roomLatest: TicketMove | null = null;
      for (const t of roomTickets(r.board, r.unheld)) {
        const k = `${r.project_id}:${t.id}`;
        now.set(k, { stage: t.stage, bounces: t.bounces, escalated: t.escalated });
        const before = prev.current?.get(k);
        if (!before) continue;
        const stageChanged = before.stage !== t.stage;
        const bounced = t.bounces > before.bounces || isBackwardMove(before.stage, t.stage);
        const escalated = t.escalated && !before.escalated;
        if (!stageChanged && !bounced && !escalated) continue;
        const move: TicketMove = {
          id: t.id,
          from: before.stage,
          to: t.stage,
          bounced,
          escalated,
          fromPoint: positions.current.get(k) ?? null,
        };
        if (stageChanged) {
          next.add(k);
          changes.set(k, move);
        }
        roomLatest = move;
      }
      if (roomLatest) latest.set(r.project_id, roomLatest);
    }
    prev.current = now;
    kept.current = latest;
    setMotion({ moved: next, changes, latest });
    // A poll that repeats the same read does not re-render through React Query's structural
    // sharing, so clear the travel style and landing ring once they have both finished.
    if (next.size > 0) {
      const raw =
        typeof window !== "undefined"
          ? window.getComputedStyle(document.documentElement).getPropertyValue("--duration-travel").trim()
          : "";
      let travel = Number.parseFloat(raw);
      if (Number.isFinite(travel) && raw.endsWith("s") && !raw.endsWith("ms")) travel *= 1000;
      if (!Number.isFinite(travel) || travel <= 0) travel = 1100;
      settle.current = window.setTimeout(() => {
        settle.current = null;
        setMotion((prev) =>
          prev.moved.size > 0 || prev.changes.size > 0
            ? { moved: new Set(), changes: new Map(), latest: prev.latest }
            : prev,
        );
      }, travel + 800 + 50);
    }
  }, [rooms, rootRef]);
  return motion;
}

/** Which projects a room links to or is linked from, as tags when the project read has them.
 *  Directions on the read are relative to the filter's home room (`self`); invert them for a
 *  linked room so its header still describes its own links. */
function roomLinks(
  room: LiveRoom,
  rooms: LiveRoom[],
  label: (r: LiveRoom) => string,
): RoomLinks {
  const to: string[] = [];
  const from: string[] = [];
  if (room.direction === "self") {
    for (const other of rooms) {
      if (other.project_id === room.project_id) continue;
      if (other.direction === "out" || other.direction === "both") to.push(label(other));
      if (other.direction === "in" || other.direction === "both") from.push(label(other));
    }
  } else {
    const home = rooms.find((r) => r.direction === "self");
    if (home && home.project_id !== room.project_id) {
      if (room.direction === "in" || room.direction === "both") to.push(label(home));
      if (room.direction === "out" || room.direction === "both") from.push(label(home));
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
  initialView: RoomsView;
  /** Project id -> tag, from the project read. */
  projectTags?: Record<string, string>;
  hidden: Set<string>;
  /** Rooms not updating, by project id: their tickets stop showing as moving. */
  stale?: Set<string>;
  onHide: (projectId: string) => void;
  onShow: (projectId: string) => void;
  /** A ticket id clicked in a room: the side panel's stream filters to it (GRPH-2941). */
  onTicket?: (ticketId: string) => void;
  /** Bring a room into view and mark one ticket for a moment (GRPH-3523). */
  reveal?: RoomReveal | null;
}

/** Each project in the filter is a room card in a grid (GRPH-2937, GRPH-3518). Clicking a
 *  project name opens that room alone at full width with its queues; "All rooms" goes back. */
export function Rooms({
  rooms,
  initialView,
  projectTags,
  hidden,
  stale,
  onHide,
  onShow,
  onTicket,
  reveal,
}: RoomsProps) {
  const reduced = useReducedMotion();
  const rootRef = React.useRef<HTMLDivElement>(null);
  const { moved, changes, latest } = useMovedTickets(rooms, rootRef);
  // One map per poll. A fresh Map on every render restarts a trip that is already flying,
  // because the flight effect would see a new prop when the reader clicks a ticket.
  const motionByRoom = React.useMemo(() => {
    const travel = new Map<string, Map<string, TicketMove>>();
    const movedIds = new Map<string, Set<string>>();
    const splitKey = (key: string) => {
      const at = key.indexOf(":");
      return [key.slice(0, at), key.slice(at + 1)] as const;
    };
    for (const key of moved) {
      const [project, id] = splitKey(key);
      let set = movedIds.get(project);
      if (!set) {
        set = new Set();
        movedIds.set(project, set);
      }
      set.add(id);
    }
    for (const [key, move] of changes) {
      const [project, id] = splitKey(key);
      let map = travel.get(project);
      if (!map) {
        map = new Map();
        travel.set(project, map);
      }
      map.set(id, move);
    }
    return { travel, movedIds };
  }, [moved, changes]);
  const [soloId, setSoloId] = React.useState<string | null>(null);
  const lastReveal = React.useRef(0);
  const marked = React.useRef<{ el: HTMLElement; timer: number } | null>(null);
  const shown = rooms.filter((r) => !hidden.has(r.project_id));
  const hiddenRooms = rooms.filter((r) => hidden.has(r.project_id));
  const solo = soloId && shown.some((r) => r.project_id === soloId) ? soloId : null;
  const visible = solo ? shown.filter((r) => r.project_id === solo) : shown;
  const label = (r: LiveRoom) => projectTags?.[r.project_id] ?? r.name;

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
          const roomMoved = motionByRoom.movedIds.get(r.project_id) ?? NO_MOVED;
          const roomTravel = motionByRoom.travel.get(r.project_id) ?? NO_TRAVEL;
          return (
            <Room
              key={r.project_id}
              room={r}
              tag={projectTags?.[r.project_id] ?? r.project_id.toUpperCase()}
              links={roomLinks(r, rooms, label)}
              initialView={initialView}
              open={solo === r.project_id}
              revealNonce={reveal?.projectId === r.project_id ? reveal.nonce : undefined}
              moved={roomMoved}
              travel={roomTravel}
              latest={latest.get(r.project_id) ?? null}
              reduced={reduced || !!stale?.has(r.project_id)}
              onOpenAlone={() => setSoloId(r.project_id)}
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
