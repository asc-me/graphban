import { Check } from "lucide-react";
import * as React from "react";

import type { RoadmapCard, RoadmapDelivery, RoadmapFlag, RoadmapLane, RoadmapLanes, RoadmapPhase, RoadmapWait } from "@/lib/types";

/**
 * The roadmap board (GRPH-2347): four lanes built from PRD state — Now, Next, Later,
 * Shipped — and, when the project has any, its hand-entered milestones in a band above.
 *
 * Nobody drags a card. The server places each PRD on read by a stated rule; the board shows
 * that rule on hover, so a person can see why a card is where it is, and refetching moves it.
 */

const LANE_COLOR: Record<string, string> = {
  now: "#c6f24e",
  next: "#7ca2ff",
  later: "#a78bfa",
  shipped: "#5eead4",
};

const LANE_ORDER = ["now", "next", "later", "shipped"] as const;
const LANE_NAMES: Record<string, string> = { now: "Now", next: "Next", later: "Later", shipped: "Shipped" };

/** Always the four lanes, in order, even when the payload omits an empty one. */
export function normalizeLanes(data: RoadmapLanes | null | undefined): RoadmapLane[] {
  const got = Array.isArray(data?.lanes) ? data!.lanes : [];
  return LANE_ORDER.map(
    (key) => got.find((l) => l.key === key) ?? { key, name: LANE_NAMES[key], prds: [] },
  );
}

/** A roadmap with nothing to show: no PRD in any lane and no hand-entered milestone. */
export function roadmapIsEmpty(lanes: RoadmapLane[], phases: RoadmapPhase[]): boolean {
  return lanes.every((l) => l.prds.length === 0) && phases.every((p) => p.milestones.length === 0);
}

export function RoadmapBoard({ lanes, phases = [] }: { lanes: RoadmapLane[]; phases?: RoadmapPhase[] }) {
  const withMilestones = phases.filter((p) => p.milestones.length > 0);
  return (
    <div className="space-y-5">
      {withMilestones.length > 0 && <MilestonesBand phases={withMilestones} />}
      <div className="grid grid-cols-1 items-start gap-4 md:grid-cols-2 xl:grid-cols-4" aria-label="Roadmap lanes">
        {lanes.map((lane) => (
          <LaneColumn key={lane.key} lane={lane} />
        ))}
      </div>
    </div>
  );
}

function LaneColumn({ lane }: { lane: RoadmapLane }) {
  const color = LANE_COLOR[lane.key] ?? "var(--color-line)";
  return (
    <section
      aria-label={`${lane.name} lane`}
      data-lane={lane.key}
      className="flex flex-col rounded-[14px] border border-line-2 bg-surface/40 p-3"
    >
      <div className="mb-3 flex items-center gap-2 px-1">
        <span className="h-2.5 w-2.5 rounded-[3px]" style={{ background: color }} />
        <h2 className="text-lead font-semibold">{lane.name}</h2>
        <span className="ml-auto font-mono text-[10px] text-faint">{lane.prds.length}</span>
      </div>
      {lane.prds.length === 0 ? (
        <div className="px-1 py-2 text-[12px] text-faint">Nothing here.</div>
      ) : (
        <ul className="space-y-2">
          {lane.prds.map((card) => (
            <LaneCard key={card.id} card={card} color={color} />
          ))}
        </ul>
      )}
    </section>
  );
}

function LaneCard({ card, color }: { card: RoadmapCard; color: string }) {
  const pct = card.total ? Math.round((card.done / card.total) * 100) : 0;
  const placed = `${LANE_NAMES[card.lane] ?? card.lane}: ${card.rule}`;
  return (
    <li
      data-card={card.id}
      title={`Placed by rule — ${placed}`}
      className="group relative rounded-[10px] border border-line bg-surface p-3"
    >
      <div className="text-body font-medium leading-snug text-fg">{card.title}</div>
      <div className="mt-1 text-[12px] text-muted" data-reason>
        {card.reason}
      </div>
      <div className="mt-2 flex items-center gap-2">
        <div className="h-1 flex-1 overflow-hidden rounded-full bg-surface-4">
          <div className="h-full rounded-full" style={{ width: `${pct}%`, background: color }} />
        </div>
        <span className="font-mono text-[10px] text-faint" data-progress>
          {card.done} / {card.total}
        </span>
      </div>
      {card.note && <div className="mt-1.5 text-small font-medium text-accent">{card.note}</div>}
      {card.delivery && <Delivery d={card.delivery} />}
      {card.flags.length > 0 && (
        <ul className="mt-2 flex flex-wrap gap-1.5" aria-label="Flags">
          {card.flags.map((f) => (
            <FlagChip key={f.kind} flag={f} />
          ))}
        </ul>
      )}
      {/* The placing rule, visible on hover and focus as well as in the native tooltip. */}
      <div
        role="note"
        className="pointer-events-none mt-2 hidden font-mono text-[10px] uppercase tracking-wide text-faint group-hover:block group-focus-within:block"
      >
        Rule: {card.rule}
      </div>
    </li>
  );
}

function deliverySummary(d: RoadmapDelivery): string {
  const base = `${d.tasks} tasks, ${d.done} done`;
  if (!d.has_releases || d.released === null) return base;
  return `${base}, ${d.released} released${d.latest_release ? `, latest in ${d.latest_release}` : ""}`;
}

/** Counts, and the merged pull requests behind them. Already in the board's reply: opening
 * the card makes no further server call. An empty list is counts only — nothing to open. */
function Delivery({ d }: { d: RoadmapDelivery }) {
  const summary = deliverySummary(d);
  if (d.pull_requests.length === 0) {
    return (
      <div className="mt-2 text-[12px] text-muted break-words" data-delivery>
        {summary}
      </div>
    );
  }
  return (
    <details className="mt-2 text-[12px] text-muted" data-delivery>
      <summary className="cursor-pointer break-words">{summary}</summary>
      <ul className="mt-1 space-y-1" aria-label="Merged pull requests">
        {d.pull_requests.map((p) => (
          <li key={p.task} className="break-words">
            {p.url ? (
              <a href={p.url} className="text-accent underline" rel="noreferrer">
                #{p.number}
              </a>
            ) : null}{" "}
            <span className="text-fg">{p.title}</span>{" "}
            <span className="font-mono text-[10px] uppercase text-faint">{p.type}</span>
            {d.has_releases ? (
              <>
                {" "}
                <span>
                  {p.state === "released"
                    ? `released in ${p.release}`
                    : p.state === "unreleased"
                      ? "merged, not released"
                      : "merged, release unknown"}
                </span>
              </>
            ) : null}
          </li>
        ))}
      </ul>
    </details>
  );
}

function refLabel(r: { key: string | null; title: string | null; id: string }): string {
  return r.key ?? r.title ?? r.id;
}

function waitLabel(w: RoadmapWait): string {
  if (w.kind === "item") return w.key ?? w.title ?? w.id ?? "an item";
  return w.label ?? w.kind;
}

/** A flag's chip text and its hover detail. */
export function flagText(flag: RoadmapFlag): { label: string; detail: string } {
  if (flag.kind === "blocked") {
    const n = flag.items.length;
    const detail = flag.items
      .map((it) => {
        const waits = it.waits_on.map(waitLabel).join(", ");
        return waits ? `${refLabel(it)} waits on ${waits}` : refLabel(it);
      })
      .join("; ");
    return { label: n === 1 ? "Blocked · 1 item" : `Blocked · ${n} items`, detail };
  }
  if (flag.kind === "follow_up_of") {
    const p = flag.parent;
    const name = p.title ? `${p.key ?? p.id} ${p.title}` : (p.key ?? p.id);
    return { label: `Follow-up of ${p.key ?? p.id}`, detail: `Follow-up of ${name}` };
  }
  const names = flag.prds.map((p) => p.key ?? p.title ?? p.id);
  const detail = flag.prds
    .map((p) => `${p.key ?? p.title ?? p.id}${p.items.length ? ` (${p.items.join(", ")})` : ""}`)
    .join("; ");
  return { label: `Waiting on ${names.join(", ")}`, detail: `Waiting on ${detail}` };
}

function FlagChip({ flag }: { flag: RoadmapFlag }) {
  const { label, detail } = flagText(flag);
  const tone =
    flag.kind === "blocked"
      ? "border-[#f87171]/50 text-[#f87171]"
      : flag.kind === "waiting_on"
        ? "border-[#fbbf24]/50 text-[#fbbf24]"
        : "border-line-2 text-muted";
  return (
    <li
      data-flag={flag.kind}
      title={detail}
      className={`rounded-full border px-2 py-0.5 font-mono text-[10px] ${tone}`}
    >
      {label}
    </li>
  );
}

/** Hand-entered milestones, kept while a project has any; a project with none shows no band. */
function MilestonesBand({ phases }: { phases: RoadmapPhase[] }) {
  return (
    <section aria-label="Milestones" className="rounded-[14px] border border-line-2 bg-surface/40 p-4">
      <h2 className="mb-3 text-lead font-semibold">Milestones</h2>
      <div className="grid grid-cols-1 items-start gap-4 md:grid-cols-3">
        {phases.map((p) => {
          const pct = p.total ? Math.round((p.done / p.total) * 100) : 0;
          return (
            <div key={p.key} className="flex flex-col">
              <div className="mb-1 flex items-center gap-2">
                <span className="h-2.5 w-2.5 rounded-[3px]" style={{ background: p.color }} />
                <span className="text-body font-semibold">{p.name}</span>
                <span className="ml-auto font-mono text-[10px] text-faint">{p.window}</span>
              </div>
              <div className="mb-2 font-mono text-[10px] text-muted">
                {p.done} / {p.total} shipped
              </div>
              <div className="mb-3 h-1.5 overflow-hidden rounded-full bg-surface-4">
                <div className="h-full rounded-full" style={{ width: `${pct}%`, background: p.color }} />
              </div>
              <div className="space-y-2">
                {p.milestones.map((m, i) => (
                  <div key={i} className="flex items-start gap-2.5">
                    <span
                      className="mt-0.5 flex h-4 w-4 flex-none items-center justify-center rounded-[5px] border"
                      style={{
                        borderColor: m.done ? p.color : "var(--color-line)",
                        background: m.done ? p.color : "transparent",
                      }}
                    >
                      {m.done && <Check size={11} className="text-bg" />}
                    </span>
                    <div className="min-w-0">
                      <div className="text-body leading-snug text-fg-2">{m.title}</div>
                      <div className="font-mono text-meta uppercase tracking-wide text-faint">{m.tag}</div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}

// ── Public reads (no session): /embed/roadmap and the public roadmap page ─────────────────

export type PublicRoadmap = { lanes: RoadmapLane[]; phases: RoadmapPhase[] } | { notFound: true };

const POLL_MS = 60_000;

/**
 * Both roadmap reads from the public route, kept current the way the app's pages are: on
 * window focus and once a minute. `qs` is the token/project query, e.g. `token=abc`.
 * Returns null until the first read lands; `{ notFound: true }` when the route 404s.
 */
export function usePublicRoadmap(qs: string | null): PublicRoadmap | null {
  const [state, setState] = React.useState<PublicRoadmap | null>(null);

  React.useEffect(() => {
    if (qs === null) return;
    let live = true;
    const sep = qs ? "&" : "";
    const read = async () => {
      try {
        const [lr, pr] = await Promise.all([
          fetch(`/api/public/roadmap?view=lanes${sep}${qs}`),
          fetch(`/api/public/roadmap${qs ? `?${qs}` : ""}`),
        ]);
        if (!live) return;
        if (lr.status === 404 || pr.status === 404) {
          setState({ notFound: true });
          return;
        }
        const lanes = lr.ok ? ((await lr.json()) as RoadmapLanes) : null;
        const phases = pr.ok ? ((await pr.json()) as RoadmapPhase[]) : [];
        if (!live) return;
        setState({ lanes: normalizeLanes(lanes), phases: Array.isArray(phases) ? phases : [] });
      } catch {
        if (live) setState((prev) => prev ?? { lanes: normalizeLanes(null), phases: [] });
      }
    };
    void read();
    const timer = window.setInterval(read, POLL_MS);
    const onFocus = () => void read();
    window.addEventListener("focus", onFocus);
    return () => {
      live = false;
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocus);
    };
  }, [qs]);

  return state;
}
