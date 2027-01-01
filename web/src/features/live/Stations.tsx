import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { cn } from "@/lib/cn";
import { LIVE_STAGES, type LiveRoom, type LiveStage, type LiveStageCount } from "@/lib/types";

import { TicketPill } from "./TicketPill";
import {
  type RoomTicket,
  type TicketMove,
  ticketUrgency,
  ticketsByStage,
  unheldMore,
} from "./liveUtils";

const MAX_PILLS = 4;
const TOP: LiveStage[] = ["spec", "plan", "build", "review"];
const BOTTOM: LiveStage[] = ["merge", "release", "learn"];

interface Point {
  x: number;
  y: number;
}

interface StageBox {
  left: number;
  right: number;
  top: number;
  bottom: number;
  cx: number;
  cy: number;
}

/** Waypoints from the old pill centre to the new one along the walkway: top row left to
 *  right (Spec..Review), down the bend by Review/Merge, bottom row right to left (Merge..Learn),
 *  and the same route in reverse for a bounce. The pill starts exactly where it was and lands
 *  exactly where it is drawn now. */
function travelPoints(
  from: LiveStage,
  to: LiveStage,
  start: Point,
  final: Point,
  boxes: Partial<Record<LiveStage, StageBox>>,
  bendX: number,
): Point[] {
  const pts: Point[] = [start];
  const push = (p: Point | null | undefined) => {
    if (!p) return;
    const last = pts[pts.length - 1]!;
    if (Math.hypot(p.x - last.x, p.y - last.y) > 0.5) pts.push(p);
  };
  const center = (stage: LiveStage): Point | null => {
    const b = boxes[stage];
    return b ? { x: b.cx, y: b.cy } : null;
  };
  const a = LIVE_STAGES.indexOf(from);
  const b = LIVE_STAGES.indexOf(to);
  if (a < 0 || b < 0) {
    push(final);
    return pts;
  }
  const topRow = a <= 3 && b <= 3;
  const bottomRow = a >= 4 && b >= 4;
  const review = boxes.review;
  const merge = boxes.merge;
  if (topRow || bottomRow) {
    push(center(from));
    push(center(to));
  } else if (a <= 3) {
    // Forward from the top row to the bottom row: along the top to Review, down the bend.
    push(center(from));
    if (a < 3) push(center("review"));
    push({ x: bendX, y: review?.cy ?? start.y });
    push({ x: bendX, y: merge?.cy ?? final.y });
    push(center(b === 4 ? "merge" : to));
  } else {
    // Backward from the bottom row to the top row: along the bottom to the bend, then up.
    push(center(from));
    push({ x: bendX, y: merge?.cy ?? start.y });
    push({ x: bendX, y: review?.cy ?? final.y });
    if (b < 3) push(center("review"));
    push(center(to));
  }
  push(final);
  return pts;
}

/** One string per distinct trip. A new Map with the same moves must not count as a new trip. */
function flightKey(travel: Map<string, TicketMove> | undefined): string {
  if (!travel || travel.size === 0) return "";
  const parts: string[] = [];
  for (const [id, move] of travel) {
    if (!move.from || !move.to || move.from === move.to) continue;
    parts.push(`${id}:${move.from}>${move.to}`);
  }
  parts.sort();
  return parts.join("|");
}

interface StationsProps {
  tickets: RoomTicket[];
  unheld?: LiveRoom["unheld"];
  /** Agents working at each stage now, from the board read. */
  stages?: LiveStageCount[];
  /** Today's done count; null when the server does not send one. */
  doneToday: number | null;
  moved: Set<string>;
  /** Every moved ticket's origin, for travel along the walkway. */
  travel?: Map<string, TicketMove>;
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
  travel,
  reduced,
  onOpenRoom,
  onTicket,
}: StationsProps) {
  const byStage = ticketsByStage(tickets);
  const routeRef = useRef<HTMLDivElement>(null);
  const [route, setRoute] = useState("");
  const flights = useRef<{ anim: Animation; pill: HTMLElement }[]>([]);
  const travelKey = flightKey(travel);
  const travelRef = useRef(travel);
  travelRef.current = travel;
  const flownKey = useRef("");
  const stopFlights = () => {
    for (const flight of flights.current) {
      flight.anim.cancel();
      flight.pill.style.zIndex = "";
    }
    flights.current = [];
  };
  useEffect(() => () => stopFlights(), []);

  // A moved ticket travels from its old station to its new one along the walkway waypoints,
  // over --duration-travel. Only the new pill is in the DOM; its transform starts at the old
  // centre and follows the route to its own place. Each trip starts once: a later render
  // (a click, a poll that repeats the same move) must not cancel it and play it again.
  // Reduced motion (or a stale room) skips it.
  useLayoutEffect(() => {
    if (reduced) {
      stopFlights();
      if (travelKey) flownKey.current = travelKey;
      return;
    }
    if (!travelKey) {
      flownKey.current = "";
      return;
    }
    if (flownKey.current === travelKey) return;
    const travelNow = travelRef.current;
    if (!travelNow || travelNow.size === 0) return;
    const wrap = routeRef.current;
    if (!wrap) return;
    const raw = getComputedStyle(wrap).getPropertyValue("--duration-travel").trim();
    let duration = Number.parseFloat(raw);
    if (Number.isFinite(duration) && raw.endsWith("s") && !raw.endsWith("ms")) duration *= 1000;
    if (!Number.isFinite(duration) || duration <= 0) duration = 1100;

    const boxes: Partial<Record<LiveStage, StageBox>> = {};
    for (const s of LIVE_STAGES) {
      const el = wrap.querySelector<HTMLElement>(`[data-testid="station"][data-stage="${s}"]`);
      if (!el) continue;
      const r = el.getBoundingClientRect();
      boxes[s] = {
        left: r.left,
        right: r.right,
        top: r.top,
        bottom: r.bottom,
        cx: r.left + r.width / 2,
        cy: r.top + r.height / 2,
      };
    }
    const review = boxes.review;
    const merge = boxes.merge;
    if (!review || !merge) return;
    flownKey.current = travelKey;
    const bendX = Math.min(Math.max(review.cx, merge.right + 6), review.right - 4);
    stopFlights();
    for (const [id, move] of travelNow) {
      if (!move.from || !move.to || move.from === move.to) continue;
      const pill = [...wrap.querySelectorAll<HTMLElement>('[data-testid="room-ticket"]')].find(
        (el) => el.dataset.ticket === id,
      );
      if (!pill || typeof pill.animate !== "function") continue;
      const pr = pill.getBoundingClientRect();
      const final = { x: pr.left + pr.width / 2, y: pr.top + pr.height / 2 };
      const fromBox = boxes[move.from];
      const start = move.fromPoint ?? (fromBox ? { x: fromBox.cx, y: fromBox.cy } : final);
      const pts = travelPoints(move.from, move.to, start, final, boxes, bendX);
      if (pts.length < 2) continue;
      const distances = [0];
      for (let i = 1; i < pts.length; i += 1) {
        const prev = pts[i - 1]!;
        const cur = pts[i]!;
        distances.push(distances[i - 1]! + Math.hypot(cur.x - prev.x, cur.y - prev.y));
      }
      const total = distances[distances.length - 1]!;
      if (total < 1) continue;
      const frames: Keyframe[] = pts.map((p, i) => ({
        offset: i === 0 ? 0 : i === pts.length - 1 ? 1 : distances[i]! / total,
        transform: `translate(${(p.x - final.x).toFixed(2)}px, ${(p.y - final.y).toFixed(2)}px)`,
      }));
      pill.style.zIndex = "30";
      const anim = pill.animate(frames, {
        duration,
        easing: "cubic-bezier(0.45, 0.05, 0.25, 1)",
        fill: "both",
      });
      const flight = { anim, pill };
      flights.current.push(flight);
      const restore = () => {
        pill.style.zIndex = "";
      };
      anim.finished.then(restore).catch(restore);
    }
  }, [travelKey, reduced]);

  // The walkway is drawn from the measured station boxes so every segment touches the two
  // stations it joins: In -> Spec ... Review -> Merge (the bend at the right) ... -> Learn ->
  // Done N. It is redrawn when the layout or the stations' content changes.
  useEffect(() => {
    const wrap = routeRef.current;
    if (!wrap) return;
    const measure = () => {
      const box = wrap.getBoundingClientRect();
      const rect = (stage: LiveStage) => {
        const el = wrap.querySelector<HTMLElement>(
          `[data-testid="station"][data-stage="${stage}"]`,
        );
        if (!el) return null;
        const r = el.getBoundingClientRect();
        const left = r.left - box.left;
        const top = r.top - box.top;
        return {
          left,
          right: left + r.width,
          top,
          bottom: top + r.height,
          cx: left + r.width / 2,
          cy: top + r.height / 2,
        };
      };
      const spec = rect("spec");
      const plan = rect("plan");
      const build = rect("build");
      const review = rect("review");
      const merge = rect("merge");
      const release = rect("release");
      const learn = rect("learn");
      if (!spec || !plan || !build || !review || !merge || !release || !learn) return;
      const inEl = wrap.querySelector<HTMLElement>('[data-testid="walkway-in"]');
      const startX = inEl ? inEl.getBoundingClientRect().right - box.left : 0;
      // Review's bottom centre is to the right of Merge; clamp inside Review so the bend
      // never cuts through a station.
      const bendX = Math.min(Math.max(review.cx, merge.right + 6), review.right - 4);
      const p = (x: number, y: number) => `${x.toFixed(1)} ${y.toFixed(1)}`;
      const seg = (x1: number, y1: number, x2: number, y2: number) =>
        `M ${p(x1, y1)} L ${p(x2, y2)}`;
      const d = [
        seg(startX, spec.cy, spec.left, spec.cy),
        seg(spec.right, spec.cy, plan.left, plan.cy),
        seg(plan.right, plan.cy, build.left, build.cy),
        seg(build.right, build.cy, review.left, review.cy),
        seg(bendX, review.bottom, bendX, merge.cy),
        seg(bendX, merge.cy, merge.right, merge.cy),
        seg(merge.left, merge.cy, release.right, release.cy),
        seg(release.left, release.cy, learn.right, learn.cy),
        seg(learn.left, learn.cy, 0, learn.cy),
      ].join(" ");
      setRoute(d);
    };
    measure();
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    ro?.observe(wrap);
    window.addEventListener("resize", measure);
    return () => {
      ro?.disconnect();
      window.removeEventListener("resize", measure);
    };
  }, [tickets, unheld, stages, doneToday, moved, reduced]);

  const station = (s: LiveStage) => {
    const list = s === "release" ? [] : byStage[s];
    const shown = list.slice(0, MAX_PILLS);
    const more = Math.max(0, list.length - MAX_PILLS) + (s === "release" ? 0 : unheldMore(unheld, s));
    const agents = agentCount(s, stages, tickets);
    const needsYou = list.some((t) => ticketUrgency(t) === "needs_you");
    const release = s === "release";
    // An occupied station (one with a ticket) takes the lighter hairline. An empty one stays
    // on the faint token. A blocked station that needs a person stays red, and Release stays
    // dashed — those two outlines are the picture's, and the lighter token must not replace them.
    const occupied = list.length > 0 || more > 0;
    return (
      <div key={s} data-testid="room-stage" data-stage={s} className="min-w-0 flex-1">
        <section
          data-testid="station"
          data-stage={s}
          aria-label={`${STAGE_LABEL[s]} station`}
          className={cn(
            "live-station flex h-full min-h-[112px] flex-col rounded-[10px] border bg-surface-1",
            release
              ? "border-dashed border-line-3"
              : needsYou
                ? "border-st-needs_you"
                : occupied
                  ? "border-line-3"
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
            <div
              data-testid="station-pills"
              className="mt-2.5 flex w-full flex-wrap content-start justify-center gap-1.5"
            >
              {shown.map((t) => (
                <TicketPill key={t.id} t={t} travel={moved.has(t.id) && !reduced} onTicket={onTicket} />
              ))}
              {more > 0 && (
                <button
                  type="button"
                  data-testid="station-more"
                  onClick={onOpenRoom}
                  className="rounded-full border border-dashed border-control px-2 py-0.5 text-xs text-muted hover:border-control-hover hover:text-fg-2"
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

  const done = doneToday === null ? "Done not reported" : `Done ${doneToday}`;
  return (
    <div className="live-floor-grid relative mt-2 rounded-lg p-1" data-testid="stations">
      <div ref={routeRef} className="relative">
        <svg
          data-testid="walkway-path"
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 h-full w-full overflow-visible"
        >
          <path
            d={route}
            data-testid="walkway-dashes"
            className={cn("live-walkway", reduced && "live-stopped")}
            fill="none"
            stroke="var(--color-line-3)"
            strokeWidth={2}
            strokeDasharray="2 2"
          />
        </svg>
        <div
          data-testid="stations-top"
          className="relative z-10 flex items-stretch gap-1.5"
        >
          <span
            data-testid="walkway-in"
            className="w-3 shrink-0 self-center text-center font-mono text-[10px] uppercase tracking-wide text-faint"
          >
            In
          </span>
          {TOP.map((s) => station(s))}
        </div>
        <div
          data-testid="stations-bottom"
          className="relative z-10 mt-2 flex flex-row-reverse items-stretch gap-1.5 px-[14%]"
        >
          {BOTTOM.map((s) => station(s))}
          <span
            data-testid="walkway-done"
            className={cn(
              "absolute left-0 top-1/2 w-[14%] translate-y-1 wrap-anywhere font-sans text-[10px] leading-tight text-faint",
              doneToday !== null && "uppercase",
            )}
            title={
              doneToday === null
                ? "This server does not send a done-today count."
                : "Tickets done since the start of today"
            }
          >
            ◀ {done}
          </span>
        </div>
      </div>
    </div>
  );
}
