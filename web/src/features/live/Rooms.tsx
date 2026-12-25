import * as React from "react";

import { useReducedMotion } from "@/components/kit/shapes";
import type { AlertRow, LiveRoom } from "@/lib/types";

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

/** Each alert kind's own word. Only `response_needed` says a person is needed. No kind is
 *  called handled: the alerts read does not say whether an unstick seat is live on a stuck
 *  drain, so the list claims nothing it cannot show. */
const ALERT_WORD: Record<AlertRow["kind"], string> = {
  response_needed: "Needs a person",
  drain_drained: "Drain drained",
  drain_stalled: "Drain stalled",
  drain_stuck: "Drain stuck",
  watcher_cap: "Watcher cap",
  watcher_refused: "Watcher refused",
  watcher_notice: "Watcher notice",
};

/** The alerts of every room in the filter, hidden rooms included: hiding a room hides its
 *  stages, never what needs a person. A project outside the filter has no row here; its
 *  alerts that need a person are counted in a badge instead (GRPH-2940). The shell's bell
 *  is not this list: it shows every project's alerts whatever the filter. */
export function RoomAlerts({ rooms, alerts }: { rooms: LiveRoom[]; alerts: AlertRow[] }) {
  const names = new Map(rooms.map((r) => [r.project_id, r.name]));
  const mine = alerts.filter((a) => names.has(a.project));
  const outside = alerts.filter((a) => !names.has(a.project) && a.kind === "response_needed").length;
  if (mine.length === 0 && outside === 0) return null;
  return (
    <section aria-label="Alerts" className="rounded-[11px] border border-line-2 bg-surface-2 p-3.5">
      <div className="flex items-center gap-2">
        <h2 className="text-[13px] font-semibold">Alerts</h2>
        {outside > 0 && (
          <span
            data-testid="alerts-outside-filter"
            className="rounded-md border border-st-blocked/40 px-1.5 py-0.5 text-[11px] text-st-blocked"
          >
            {outside} {outside === 1 ? "needs" : "need"} a person outside the filter
          </span>
        )}
      </div>
      {mine.length === 0 ? (
        <p className="mt-1.5 text-[11.5px] text-faint">None in the filter.</p>
      ) : (
        <ul className="mt-1.5 space-y-1">
          {mine.map((a) => (
            <li
              key={a.id}
              data-testid="live-alert"
              data-project={a.project}
              data-kind={a.kind}
              className="text-[11.5px]"
            >
              <span className={a.kind === "response_needed" ? "text-st-blocked" : "text-muted"}>
                {ALERT_WORD[a.kind] ?? a.kind}
              </span>{" "}
              <span className="text-faint">{names.get(a.project)}</span>{" "}
              <span className="text-fg-2">{a.title || a.question}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

interface RoomsProps {
  rooms: LiveRoom[];
  view: RoomsView;
  hidden: Set<string>;
  /** Rooms not updating, by project id: their tickets stop showing as moving. */
  stale?: Set<string>;
  onHide: (projectId: string) => void;
  onShow: (projectId: string) => void;
}

/** Each project in the filter is a room (GRPH-2937). */
export function Rooms({ rooms, view, hidden, stale, onHide, onShow }: RoomsProps) {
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
          />
        );
      })}
      {shown.length === 0 && rooms.length > 0 && (
        <p className="text-[11.5px] text-faint">Every room is hidden.</p>
      )}
    </div>
  );
}
