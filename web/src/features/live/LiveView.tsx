import * as React from "react";
import { useLocation, useSearchParams, Link } from "react-router-dom";

import { LiveBoardSkeleton, PlannerEmpty, PlannerError } from "@/components/planner/PlannerStates";
import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { Avatar } from "@/components/ui/avatar";
import { useProjectCtx } from "@/features/ProjectContext";
import { cn } from "@/lib/cn";
import { useConfig, useEvents, useFleet, useLive, useLiveFeed } from "@/lib/queries";
import { projectPath } from "@/lib/routes";
import type {
  Event,
  FleetOverview,
  LiveAgent,
  LiveBoard,
  LiveDelegationRow,
  LiveFeedRow,
  LiveFileKind,
  LiveFileState,
  LiveUser,
} from "@/lib/types";

/** Same mapping as Fleet: role colour is the status that role produces. */
const ROLE_TONE: Record<string, string> = {
  planner: "text-[#b794f6] border-[#b794f6]/40",
  worker: "text-[color:var(--color-st-in_progress)] border-[color:var(--color-st-in_progress)]/40",
  "all-in-one": "text-muted border-line-2",
};

/**
 * Observe Live (PRD-33): who is on this project right now.
 *
 * Reads GET /live. Does not join Fleet + presence + items on the client. A missing
 * measurement is a named third state — unreserved is not idle, unrecorded is not
 * "no PRs", Unattributed is not dropped.
 */
export function LiveView() {
  const { activeId, active } = useProjectCtx();
  const { data: config } = useConfig();
  const { pathname } = useLocation();
  const [params] = useSearchParams();
  const user = params.get("user");
  const { data, isLoading, isError, refetch } = useLive(activeId, user);
  const { data: fleet } = useFleet(activeId);
  const { data: events } = useEvents(activeId);
  const [focusedAgent, setFocusedAgent] = React.useState<string | null>(null);
  const [paused, setPaused] = React.useState(false);
  const fleetTo = config?.hosted_mode && active?.tag
    ? projectPath(active.tag, "fleet.v1")
    : "/fleet.v1";

  const payloadAgents = data?.users.reduce((n, u) => n + u.agents.length, 0) ?? 0;
  const censusTotal = data?.user_counts.reduce((n, c) => n + c.total, 0) ?? 0;
  const emptyProject = !!data && data.users.length === 0 && !user;
  const emptyFilter = !!data && data.users.length === 0 && !!user;

  const allAgents = data?.users.flatMap((u) => u.agents) ?? [];
  const onlineAgents = allAgents.filter((a) => a.state !== "offline");

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PlaceHeader
        viewName="Live"
        purpose="Who is on this project right now, what they hold, and whether a PR was recorded."
        action={
          <div className="flex items-center gap-3">
            {data ? (
              <RoleCounts byRole={data.by_role ?? {}} roles={data.roles ?? []} />
            ) : (
              <div className="h-5 w-24 animate-pulse rounded-md bg-surface-3" aria-hidden />
            )}
            <Link to={fleetTo} className="text-[12.5px] text-muted hover:text-fg-2">
              Fleet.v1
            </Link>
          </div>
        }
      />

      {data?.truncated && (
        <div
          role="status"
          className="flex-none border-b border-st-review/30 bg-st-review/[0.06] px-5 py-2 font-mono text-[11px] text-st-review"
        >
          Showing {payloadAgents} of {data.total_agents} agents
        </div>
      )}

      <div className="flex flex-none flex-wrap items-center gap-1.5 border-b border-line px-5 py-2.5">
        {isLoading || !data ? (
          <>
            <div className="h-7 w-16 animate-pulse rounded-lg bg-surface-3" />
            <div className="h-7 w-20 animate-pulse rounded-lg bg-surface-3" />
          </>
        ) : (
          <>
            <Chip
              to={pathname}
              active={!user}
              label="All"
              count={censusTotal}
            />
            {data.user_counts.map((c) => {
              const id = c.user_id ?? "unattributed";
              return (
                <Chip
                  key={id}
                  to={`${pathname}?user=${encodeURIComponent(id)}`}
                  active={user === id}
                  label={c.label}
                  count={c.total}
                />
              );
            })}
          </>
        )}
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {isLoading ? (
          <LiveBoardSkeleton />
        ) : isError || !data ? (
          <PlannerError message="The live board could not be loaded." onRetry={() => refetch()} />
        ) : emptyProject ? (
          <PlannerEmpty
            title="No agents on this project yet"
            description="Live shows who is working here right now — what they hold, what they called, and whether a PR was recorded. An agent appears here the moment it registers."
            action={
              <Link
                to={fleetTo}
                className="inline-flex items-center gap-1.5 rounded-lg border border-line px-3 py-1.5 text-[12px] text-muted transition-colors hover:border-line-hover hover:text-fg-2"
              >
                Open Fleet.v1
              </Link>
            }
          />
        ) : emptyFilter ? (
          <PlannerEmpty
            title="No agents for this person"
            description="This person has credentials on the project but no agent has registered under their name yet."
          />
        ) : (
          <div className="flex flex-col gap-5 p-5">
            <PresenceStrip
              agents={onlineAgents}
              servedAt={data.served_at}
              focused={focusedAgent}
              onFocus={setFocusedAgent}
            />
            <KpiRow board={data} fleet={fleet} agents={allAgents} />
            <PlannerDesk fleet={fleet} agents={allAgents} />
            <TicketsInMotion events={events?.results ?? []} servedAt={data.served_at} />
            <EventStream
              events={events?.results ?? []}
              agents={allAgents}
              focusedAgent={focusedAgent}
              paused={paused}
              onTogglePause={() => setPaused((p) => !p)}
            />
            <div className="mx-auto flex w-full max-w-3xl flex-col gap-5">
              {data.users.map((u) => (
                <UserBlock key={u.user_id ?? "unattributed"} user={u} board={data} projectId={activeId} />
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function Chip({
  to, active, label, count,
}: { to: string; active: boolean; label: string; count: number }) {
  return (
    <Link
      to={to}
      aria-pressed={active}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[12px] transition-colors",
        active
          ? "border-line-hover bg-surface-3 text-fg"
          : "border-line-2 bg-surface-2 text-muted hover:border-line-3 hover:text-fg-2",
      )}
    >
      {label}
      <span className="font-mono text-[10px] text-faint">{count}</span>
    </Link>
  );
}

/** PRD-33 D12 says fade, never hide. An offline agent that still HOLDS work — a holding, a
 *  file lease, a delegation nobody claimed — is the row that rule exists for, and it stays in
 *  view. The rest collapse under headers that STATE their counts (GRPH-708); nothing is
 *  dropped. Two groups, because they are two different facts: an agent holding nothing is a
 *  dead process with nothing to show, and an agent whose only hold is an orphaned branch is a
 *  dead process that left a branch behind — read on the deployed board, 78 of the 134 offline
 *  rows were the second kind, so folding them into "holding nothing" would have hidden a
 *  count worth knowing, and leaving them out of the collapse kept the page a scroll. */
type OfflineKind = "held" | "orphan" | "quiet";

function offlineKind(a: LiveAgent): OfflineKind {
  const d = a.delegations;
  if (a.holdings.length > 0 || a.files.length > 0 || (!!d && d.open + d.expired > 0)) {
    return "held";
  }
  return a.branch_orphaned ? "orphan" : "quiet";
}

// ── PRD-47 S11: Observe planner desk ─────────────────────────────────────────

/** Presence strip: one chip per online agent, role-coloured, click to focus. */
function PresenceStrip({
  agents, servedAt, focused, onFocus,
}: {
  agents: LiveAgent[];
  servedAt: string;
  focused: string | null;
  onFocus: (id: string | null) => void;
}) {
  if (agents.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="online agents">
      {agents.map((a) => {
        const tone = ROLE_TONE[a.role ?? "all-in-one"] ?? "text-muted border-line-2";
        const isFocused = focused === a.id;
        return (
          <button
            key={a.id}
            type="button"
            aria-pressed={isFocused}
            onClick={() => onFocus(isFocused ? null : a.id)}
            className={cn(
              "inline-flex items-center gap-1.5 rounded-lg border px-2 py-1 text-[11.5px] transition-all",
              tone,
              isFocused
                ? "bg-surface-3 ring-1 ring-current"
                : "hover:bg-surface-2",
            )}
          >
            <span
              className={cn(
                "h-1.5 w-1.5 flex-none rounded-full",
                a.state !== "offline" ? "bg-st-done hold-pulse" : "bg-faint",
              )}
              aria-hidden
            />
            <span className="truncate text-fg-2">
              {a.label || a.id.slice(0, 8)}
            </span>
            <span className="max-w-[120px] truncate text-faint">
              {a.status?.text || (a.last_call ? a.last_call.tool : "—")}
            </span>
            <span className="font-mono text-[9.5px] text-faint">
              {ageLabel(a.last_seen_at, servedAt)}
            </span>
          </button>
        );
      })}
    </div>
  );
}

/** KPI row: online agents, in-progress, review queue, blocked. */
function KpiRow({
  board, fleet, agents,
}: {
  board: LiveBoard;
  fleet: FleetOverview | undefined;
  agents: LiveAgent[];
}) {
  const online = agents.filter((a) => a.state !== "offline").length;
  const holdings = agents.flatMap((a) => a.holdings);
  const inProgress = holdings.filter((h) => h.status === "in_progress").length;
  const review = fleet?.review_queue?.length ?? holdings.filter((h) => h.status === "review").length;
  const blocked = holdings.filter((h) => h.status === "blocked").length;

  const kpis = [
    { label: "online", value: online },
    { label: "in progress", value: inProgress },
    { label: "review", value: review },
    { label: "blocked", value: blocked },
  ];

  return (
    <div className="flex items-center gap-4" role="group" aria-label="key metrics">
      {kpis.map((k) => (
        <div key={k.label} className="flex items-baseline gap-1.5">
          <span className="font-mono text-[18px] font-semibold text-fg">{k.value}</span>
          <span className="font-mono text-[10px] uppercase tracking-wide text-faint">
            {k.label}
          </span>
        </div>
      ))}
      <span className="font-mono text-[9.5px] text-faint">
        window {durationLabel(board.window_seconds)}
      </span>
    </div>
  );
}

/** Planner desk: worker-to-ticket allocations and collision clusters. */
function PlannerDesk({
  fleet, agents,
}: {
  fleet: FleetOverview | undefined;
  agents: LiveAgent[];
}) {
  if (!fleet) {
    return (
      <div className="rounded-[11px] border border-dashed border-line-2 px-4 py-3 text-[12px] text-faint">
        no fleet data
      </div>
    );
  }

  const workers = agents.filter(
    (a) => a.state !== "offline" && (a.role === "worker" || a.role === "all-in-one"),
  );
  const withHoldings = workers.filter((a) => a.holdings.length > 0);
  const collisions = (fleet.clusters ?? []).filter(
    (c) => c.held_by && c.items.length > 1,
  );

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center justify-between">
        <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">
          allocations
        </h3>
        {collisions.length > 0 && (
          <span className="font-mono text-[10px] text-st-review">
            {collisions.length} collision{collisions.length !== 1 ? "s" : ""}
          </span>
        )}
      </div>

      {withHoldings.length === 0 ? (
        <div className="rounded-[11px] border border-dashed border-line-2 px-4 py-3 text-[12px] text-faint">
          no active allocations
        </div>
      ) : (
        <div className="flex flex-col gap-1.5">
          {withHoldings.map((a) => (
            <div
              key={a.id}
              className="flex flex-wrap items-center gap-2 rounded-[9px] border border-line-2 px-3 py-1.5"
            >
              <span
                className={cn(
                  "rounded-md border px-1.5 py-0.5 font-mono text-[10px]",
                  ROLE_TONE[a.role ?? "all-in-one"] ?? "text-muted border-line-2",
                )}
              >
                {a.label || a.id.slice(0, 8)}
              </span>
              <span className="font-mono text-[9.5px] text-faint">→</span>
              {a.holdings.map((h) => (
                <span
                  key={h.id}
                  className="rounded border border-line-2 px-1.5 py-0.5 font-mono text-[10.5px] text-fg-2"
                >
                  {h.id}
                </span>
              ))}
              <span
                className="ml-auto rounded border border-st-done/30 bg-st-done/10 px-1.5 py-0.5 font-mono text-[9.5px] text-st-done"
              >
                allocate
              </span>
            </div>
          ))}
        </div>
      )}

      {collisions.length > 0 && (
        <Collisions clusters={collisions} fleet={fleet} />
      )}
    </div>
  );
}

/** Held-back panel: which areas collide and who holds them. */
function Collisions({
  clusters, fleet,
}: {
  clusters: NonNullable<FleetOverview["clusters"]>;
  fleet: FleetOverview;
}) {
  return (
    <div className="rounded-[11px] border border-st-review/30 bg-st-review/[0.04] px-3.5 py-2.5">
      <h4 className="mb-1.5 font-mono text-[9.5px] uppercase tracking-wide text-st-review">
        held back
      </h4>
      <div className="flex flex-col gap-1.5">
        {clusters.map((c, i) => {
          const holder = c.held_by
            ? fleet.agents.find((a) => a.id === c.held_by)
            : null;
          return (
            <div key={`${c.held_by}-${i}`} className="flex flex-wrap items-center gap-2 text-[11.5px]">
              {c.areas.length > 0 ? (
                c.areas.map((area) => (
                  <span key={area} className="rounded border border-line-2 px-1.5 py-0.5 font-mono text-[10px] text-muted">
                    {area}
                  </span>
                ))
              ) : (
                <span className="font-mono text-[10px] text-muted">
                  {c.items.join(", ")}
                </span>
              )}
              <span className="text-faint">held by</span>
              <span className="font-mono text-[10.5px] text-fg-2">
                {holder?.label || c.held_by || "?"}
              </span>
              {c.blocked_on && (
                <>
                  <span className="text-faint">waiting on</span>
                  <span className="font-mono text-[10px] text-st-blocked">
                    {c.blocked_on}
                  </span>
                </>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

const TEN_MINUTES = 10 * 60 * 1000;

/** Tickets in motion: one lane per ticket with events in the last 10 minutes. */
function TicketsInMotion({
  events, servedAt,
}: { events: Event[]; servedAt: string }) {
  const now = servedAt ? Date.parse(servedAt) : Date.now();
  const recent = events.filter((e) => {
    if (!e.ts) return false;
    return now - Date.parse(e.ts) <= TEN_MINUTES;
  });

  const byTicket = new Map<string, Event[]>();
  for (const e of recent) {
    if (!e.target_id || !/^[A-Z][A-Z0-9]*-\d+$/.test(e.target_id)) continue;
    const arr = byTicket.get(e.target_id);
    if (arr) arr.push(e);
    else byTicket.set(e.target_id, [e]);
  }

  if (byTicket.size === 0) {
    return (
      <div className="rounded-[11px] border border-dashed border-line-2 px-4 py-3 text-[12px] text-faint">
        no tickets in motion
      </div>
    );
  }

  const lanes = [...byTicket.entries()]
    .map(([id, evts]) => ({ id, events: evts.sort((a, b) => (a.ts ?? "").localeCompare(b.ts ?? "")) }))
    .sort((a, b) => b.events.length - a.events.length);

  return (
    <div className="flex flex-col gap-2">
      <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">
        tickets in motion
      </h3>
      <div className="flex flex-col gap-1.5">
        {lanes.map((lane) => {
          const last = lane.events[lane.events.length - 1];
          return (
            <div
              key={lane.id}
              className="flex items-center gap-3 rounded-[9px] border border-line-2 px-3 py-1.5"
            >
              <span className="w-20 flex-none font-mono text-[11px] text-fg-2">
                {lane.id}
              </span>
              <div className="flex flex-1 items-center gap-0.5 overflow-hidden">
                {lane.events.map((e, i) => (
                  <span
                    key={i}
                    className={cn(
                      "h-2 w-2 flex-none rounded-full",
                      streamDotTone(e),
                    )}
                    title={`${e.action}${e.agent ? ` · ${e.agent}` : ""}`}
                  />
                ))}
              </div>
              <span className="w-28 flex-none truncate font-mono text-[10px] text-muted">
                {last.action}
              </span>
              <span className="w-16 flex-none text-right font-mono text-[9.5px] text-faint">
                {ageLabel(last.ts, servedAt)}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

type StreamFilter = "all" | "writes" | "reads" | "planner" | "failures";
const STREAM_FILTERS: StreamFilter[] = ["all", "writes", "reads", "planner", "failures"];

function streamVerb(e: Event): StreamFilter {
  const a = e.action;
  if (/^(create|update|delete|set|add|remove|claim|release|bounce|sign_off|publish|reject|link|unlink|delegate|assign|mint|revoke|reorder)/.test(a)) return "writes";
  if (/^(get|list|search|read|fetch|check|describe|claim_review|claim_next|claim_cluster)/.test(a)) return "reads";
  if (/^(propose_allocation|decompose_prd|close_prd|create_prd|update_prd|grill|submit_verdict|retire_wave|assign_role)/.test(a)) return "planner";
  return "reads";
}

function streamDotTone(e: Event): string {
  if (!e.action) return "bg-faint";
  const v = streamVerb(e);
  switch (v) {
    case "writes": return "bg-st-in_progress";
    case "reads": return "bg-muted";
    case "planner": return "bg-[#b794f6]";
    default: return "bg-faint";
  }
}

function streamVerbTone(v: StreamFilter): string {
  switch (v) {
    case "writes": return "bg-st-in_progress";
    case "reads": return "bg-muted";
    case "planner": return "bg-[#b794f6]";
    case "failures": return "bg-st-blocked";
    default: return "bg-faint";
  }
}

/** Event stream with filters, honouring the focused agent. */
function EventStream({
  events, agents, focusedAgent, paused, onTogglePause,
}: {
  events: Event[];
  agents: LiveAgent[];
  focusedAgent: string | null;
  paused: boolean;
  onTogglePause: () => void;
}) {
  const [filter, setFilter] = React.useState<StreamFilter>("all");

  const filtered = React.useMemo(() => {
    let xs = events;
    if (focusedAgent) {
      xs = xs.filter((e) => e.agent === focusedAgent || e.actor_id === focusedAgent);
    }
    if (filter !== "all") {
      xs = xs.filter((e) => {
        if (filter === "failures") return false;
        return streamVerb(e) === filter;
      });
    }
    return xs.slice(0, 50);
  }, [events, focusedAgent, filter]);

  const agentMap = React.useMemo(() => {
    const m = new Map<string, string>();
    for (const a of agents) m.set(a.id, a.label || a.id.slice(0, 8));
    return m;
  }, [agents]);

  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center justify-between">
        <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">
          stream
        </h3>
        <div className="flex items-center gap-2">
          {focusedAgent && (
            <span className="font-mono text-[10px] text-faint">
              focused: {agentMap.get(focusedAgent) || focusedAgent.slice(0, 8)}
            </span>
          )}
          <button
            type="button"
            onClick={onTogglePause}
            className={cn(
              "rounded border px-1.5 py-0.5 font-mono text-[10px] transition-colors",
              paused
                ? "border-st-review/40 bg-st-review/10 text-st-review"
                : "border-line-2 text-muted hover:text-fg-2",
            )}
          >
            {paused ? "resume" : "pause"}
          </button>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-1" role="group" aria-label="stream filter">
        {STREAM_FILTERS.map((f) => (
          <button
            key={f}
            type="button"
            aria-pressed={filter === f}
            onClick={() => setFilter(f)}
            className={cn(
              "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono text-[10px] transition-colors",
              filter === f
                ? "border-line-hover bg-surface-3 text-fg"
                : "border-line-2 text-muted hover:text-fg-2",
            )}
          >
            {f !== "all" && (
              <span className={cn("h-1.5 w-1.5 rounded-full", streamVerbTone(f))} aria-hidden />
            )}
            {f}
          </button>
        ))}
      </div>

      {!paused && filtered.length === 0 ? (
        <div className="rounded-[11px] border border-dashed border-line-2 px-4 py-3 text-[12px] text-faint">
          no events
        </div>
      ) : (
        <ul className="flex flex-col gap-0.5 border-l border-line-2 pl-2.5" aria-label="event stream">
          {filtered.map((e) => (
            <li
              key={e.id}
              className="flex flex-wrap items-baseline gap-x-2 text-[11.5px]"
            >
              <span
                className={cn(
                  "h-1.5 w-1.5 flex-none rounded-full",
                  streamDotTone(e),
                )}
                aria-hidden
              />
              <span className="font-mono text-[10px] text-faint">
                {e.ts ? ageLabel(e.ts, events[0]?.ts ?? new Date().toISOString()) : "—"}
              </span>
              <span className="font-mono text-fg-2">{e.action}</span>
              {e.target_id && (
                <span className="font-mono text-[10.5px] text-muted">
                  {e.target_id}
                </span>
              )}
              <span className="text-faint">
                {agentMap.get(e.agent ?? e.actor_id) || e.actor_label || e.agent || "—"}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Collapsed({
  agents, label, row,
}: { agents: LiveAgent[]; label: string; row: (a: LiveAgent) => React.ReactNode }) {
  const [show, setShow] = React.useState(false);
  if (agents.length === 0) return null;
  return (
    <div className="rounded-[11px] border border-dashed border-line-2 px-3.5 py-2 text-[12px]">
      <button
        type="button"
        aria-expanded={show}
        onClick={() => setShow((v) => !v)}
        className="text-muted hover:text-fg-2"
      >
        {agents.length} offline {agents.length === 1 ? "agent" : "agents"} {label}
        <span className="ml-1.5 font-mono text-[10px] text-faint">{show ? "hide" : "show"}</span>
      </button>
      {show && <div className="mt-1.5 flex flex-col gap-1.5">{agents.map(row)}</div>}
    </div>
  );
}

function UserBlock({ user, board, projectId }: { user: LiveUser; board: LiveBoard; projectId?: string }) {
  const shown = user.agents.filter((a) => a.state !== "offline" || offlineKind(a) === "held");
  const orphans = user.agents.filter((a) => a.state === "offline" && offlineKind(a) === "orphan");
  const quiet = user.agents.filter((a) => a.state === "offline" && offlineKind(a) === "quiet");
  const row = (a: LiveAgent) => (
    <AgentRow
      key={a.id}
      agent={a}
      servedAt={board.served_at}
      projectId={projectId}
      intervalMs={board.heartbeat_interval_seconds * 1000}
    />
  );
  return (
    <section>
      <div className="mb-2 flex items-center gap-2.5">
        <Avatar
          initials={user.initials || "?"}
          color={user.color || "#8b949e"}
          size={22}
        />
        <h2 className="text-[13.5px] font-semibold">{user.label}</h2>
        <span className="font-mono text-[10px] text-faint">
          {user.online}/{user.total}
        </span>
      </div>
      {/* PRD-34 D15: calls that named no agent are counted on the credential, by key name,
          so the operator knows which harness to fix. Never assigned to an agent. */}
      {(user.unattributed_by_key ?? []).map((k) => (
        <div
          key={k.key}
          role="note"
          className="mb-1.5 rounded-[9px] border border-dashed border-line-2 px-3 py-1.5 text-[11.5px] text-muted"
        >
          {k.calls} {k.calls === 1 ? "call" : "calls"} on credential{" "}
          <span className="font-mono text-fg-2">{k.key}</span> not attributable to an agent
        </div>
      ))}
      <div className="flex flex-col gap-1.5">
        {shown.map(row)}
        <Collapsed agents={orphans} label="with only an orphaned branch" row={row} />
        <Collapsed agents={quiet} label="holding nothing" row={row} />
      </div>
    </section>
  );
}

function AgentRow({
  agent: a, servedAt, projectId, intervalMs,
}: { agent: LiveAgent; servedAt: string; projectId?: string; intervalMs: number }) {
  const offline = a.state === "offline";
  const [open, setOpen] = React.useState(false);
  return (
    <div
      className={cn(
        "rounded-[11px] border border-line-2 bg-surface-2 px-3.5 py-2.5",
        // Offline fades rather than vanishes (D12). Dropping a dead agent holding
        // a branch is the quieter board this page exists to refuse.
        offline && "opacity-55",
      )}
    >
      <div className="flex items-start gap-2.5">
        <span
          className={cn(
            "mt-1.5 h-1.5 w-1.5 flex-none rounded-full",
            offline ? "bg-faint" : "bg-st-done hold-pulse",
          )}
          aria-hidden
        />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="truncate text-[13px] text-fg-2">{a.label || "unnamed agent"}</span>
            {a.role && (
              <span className="rounded-md border border-line-2 px-1.5 py-0.5 font-mono text-[10px] text-muted">
                {a.role}
              </span>
            )}
            {a.parent_agent_id && (
              <span className="font-mono text-[10px] text-faint">child</span>
            )}
            <span className="font-mono text-[10px] text-faint">{a.state}</span>
          </div>
          <div className="mt-0.5 font-mono text-[10.5px] text-faint">
            {a.worktree || "no worktree"}
            {a.branch ? ` · ${a.branch}` : ""}
            {a.branch_orphaned && (
              <span className="ml-2 text-[color:var(--color-st-blocked)]">branch orphaned</span>
            )}
            <span className="ml-2" title={a.last_seen_at ?? undefined}>
              {ageLabel(a.last_seen_at, servedAt)}
            </span>
          </div>
          {/* PRD-34: what it is doing. Two named sources; silence is a word with an age. */}
          <div className="mt-1.5 flex flex-wrap items-baseline gap-x-3 gap-y-0.5 text-[11.5px]">
            <button
              type="button"
              onClick={() => setOpen((o) => !o)}
              aria-expanded={open}
              className="text-left text-fg-2 hover:text-fg"
            >
              <CallSummary agent={a} servedAt={servedAt} />
            </button>
            <StatusSummary agent={a} servedAt={servedAt} />
          </div>
          {open && (
            <Feed agentId={a.id} projectId={projectId} intervalMs={intervalMs} servedAt={servedAt} />
          )}
          {/* PRD-35 D11: what this agent handed to children. null is a word; expired is the
              third state — a spawn that never claimed. Absent on a server behind this build. */}
          {a.delegations !== undefined && <Delegations agent={a} />}
          <div className="mt-1.5 text-[12px] text-fg-2">{fileStateCopy(a.file_state)}</div>
          {a.files.length > 0 && (
            <ul className="mt-1 space-y-0.5 font-mono text-[10.5px] text-muted">
              {a.files.map((f, i) => (
                <li key={`${f.area}-${i}`}>
                  {f.area}
                  <span className="ml-1.5 text-faint">{fileKindCopy(f.kind)}{f.reason ? ` · ${f.reason}` : ""}</span>
                </li>
              ))}
            </ul>
          )}
          {a.holdings.length > 0 && (
            <div className="mt-2">
              <div className="font-mono text-[9.5px] uppercase tracking-wide text-faint">
                Recorded PRs
              </div>
              <ul className="mt-0.5 space-y-0.5 text-[12px]">
                {a.holdings.map((h) => (
                  <li key={h.id} className="flex flex-wrap items-baseline gap-2">
                    <span className="font-mono text-[11px] text-muted">{h.id}</span>
                    <span className="truncate text-fg-2">{h.title}</span>
                    {h.pr.state === "recorded" && h.pr.url ? (
                      <a href={h.pr.url} className="truncate font-mono text-[11px]" target="_blank" rel="noreferrer">
                        {h.pr.url}
                      </a>
                    ) : (
                      <span className="font-mono text-[11px] text-muted">unrecorded</span>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

/** PRD-35 D11: per-delegator counts and rows. Every state is a word; `expired, nothing
 *  claimed` is the one this block exists for. Tier text names requested and declared
 *  side by side and never hides a mismatch (D8). */
function Delegations({ agent: a }: { agent: LiveAgent }) {
  const d = a.delegations;
  const trackerTo = useTrackerTo();
  if (!d) {
    return <div className="mt-1.5 text-[11.5px] text-faint">no delegations</div>;
  }
  const total = d.open + d.claimed + d.finished + d.expired + d.closed;
  const parts: string[] = [];
  if (d.claimed) parts.push(`${d.claimed} claimed`);
  if (d.open) parts.push(`${d.open} open${d.oldest_open_seconds != null ? ` (oldest ${durationLabel(d.oldest_open_seconds)})` : ""}`);
  if (d.expired) parts.push(`${d.expired} expired`);
  if (d.finished) parts.push(`${d.finished} finished`);
  if (d.closed) parts.push(`${d.closed} closed`);
  return (
    <div className="mt-1.5 text-[11.5px]">
      <div className="text-fg-2">
        <span className="font-mono text-[10px] uppercase tracking-wide text-faint">delegated</span>{" "}
        {total}: {parts.join(", ")}
      </div>
      {d.rows.length > 0 && (
        <ul className="mt-0.5 space-y-0.5 font-mono text-[10.5px] text-muted">
          {d.rows.map((r) => (
            <li key={r.id} className={cn(r.state === "expired" && "text-[color:var(--color-st-blocked)]")}>
              <Link to={trackerTo} className="text-fg-2 underline decoration-dotted" title="open the tracker">
                {r.item}
              </Link>
              <span className="ml-1.5">{r.lane}</span>
              <span className="ml-1.5">{delegationCopy(r)}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function delegationCopy(r: LiveDelegationRow): string {
  const age = r.age_seconds != null ? ` · ${durationLabel(r.age_seconds)} ago` : "";
  switch (r.state) {
    case "open":
      return `open, requested ${r.requested_tier}${age}`;
    case "expired":
      return `expired, nothing claimed · requested ${r.requested_tier}${age}`;
    case "claimed":
      return `claimed by ${r.agent_id ?? "?"} (${tierCopy(r)})${age}`;
    case "finished":
      return `${outcomeCopy(r.outcome)} · ${r.agent_id ?? "?"} (${tierCopy(r)})`;
    case "closed":
      return r.closed_reason === "superseded"
        ? `superseded by ${r.closed_by ?? "another agent"}`
        : "withdrawn";
  }
}

/** Requested and declared, side by side. A mismatch is stated, an undeclared tier is a
 *  word — neither reads as satisfied (D8). */
function tierCopy(r: LiveDelegationRow): string {
  const model = r.declared_model ? `, ${r.declared_model}` : "";
  if (r.declared_tier === "undeclared" || !r.declared_tier) {
    return `requested ${r.requested_tier}, undeclared${model}`;
  }
  if (r.mismatch) {
    return `requested ${r.requested_tier}, declared ${r.declared_tier}${model}`;
  }
  return `${r.declared_tier}${model}`;
}

function outcomeCopy(o: LiveDelegationRow["outcome"]): string {
  switch (o) {
    case "signed_off": return "signed off";
    case "bounced": return "bounced";
    case "blocked": return "blocked";
    case "released": return "released";
    default: return "finished";
  }
}

/** Observed: what Graphban measured. `never` / `quiet` are words, not blanks (D7, D11). */
function CallSummary({ agent: a, servedAt }: { agent: LiveAgent; servedAt: string }) {
  if (a.call_state === "never" || !a.last_call) {
    return <span className="text-muted">no calls recorded</span>;
  }
  const age = ageLabel(a.last_call.at, servedAt);
  return (
    <span>
      <span className="font-mono text-[10px] uppercase tracking-wide text-faint">observed</span>{" "}
      <span className={cn("font-mono", !a.last_call.ok && "text-[color:var(--color-st-blocked)]")}>
        {a.last_call.tool}
      </span>
      {a.last_call.target && <span className="ml-1 text-muted">{a.last_call.target}</span>}
      <span className="ml-1.5 text-faint">{age}</span>
      {a.call_state === "quiet" && a.silence_seconds != null && (
        <span className="ml-1.5 text-faint">· no calls for {durationLabel(a.silence_seconds)}</span>
      )}
    </span>
  );
}

/** Reported: what the agent SAID, with its age. Never rendered in the observed style (D1). */
function StatusSummary({ agent: a, servedAt }: { agent: LiveAgent; servedAt: string }) {
  if (a.status_state === "unreported" || !a.status) {
    return <span className="text-faint">no status reported</span>;
  }
  return (
    <span>
      <span className="rounded border border-line-2 px-1 font-mono text-[9.5px] uppercase tracking-wide text-faint">
        reported
      </span>{" "}
      <span className={cn("text-fg-2", a.status.stale && "text-faint line-through decoration-faint")}>
        {a.status.text}
      </span>
      <span className="ml-1.5 text-faint">{ageLabel(a.status.at, servedAt)}</span>
      {a.status_state === "stale" && (
        <span className="ml-1.5 text-[color:var(--color-st-review)]">stale</span>
      )}
    </span>
  );
}

type FeedFilter = "all" | "reads" | "writes" | "failures";
const FEED_FILTERS: FeedFilter[] = ["all", "reads", "writes", "failures"];

function matchesFilter(r: LiveFeedRow, f: FeedFilter): boolean {
  if (f === "all") return true;
  if (f === "failures") return !r.ok;
  if (r.source === "reported") return f === "writes"; // a report is something the agent did
  return f === "writes" ? r.write : !r.write;
}

/** A run of identical consecutive observed rows, folded for display (PRD-34 D16). The table
 *  stays one row per call; only the view folds, and only on (tool, target, ok, source). */
interface FeedRun { row: LiveFeedRow; count: number; last: LiveFeedRow }

function collapseRuns(rows: LiveFeedRow[]): FeedRun[] {
  const out: FeedRun[] = [];
  for (const r of rows) {
    const prev = out[out.length - 1];
    if (
      prev
      && r.source === "observed"
      && prev.row.source === "observed"
      && prev.row.tool === r.tool
      && prev.row.target === r.target
      && prev.row.ok === r.ok
    ) {
      prev.count += 1;
      prev.last = r;
      continue;
    }
    out.push({ row: r, count: 1, last: r });
  }
  return out;
}

/** The tracker has no per-item URL yet, so an item id links to the page, not the row. */
function useTrackerTo(): string {
  const { active } = useProjectCtx();
  const { data: config } = useConfig();
  return config?.hosted_mode && active?.tag ? projectPath(active.tag, "tracker") : "/tracker";
}

function Feed({
  agentId, projectId, intervalMs, servedAt,
}: { agentId: string; projectId?: string; intervalMs: number; servedAt: string }) {
  const { data, isLoading, isError } = useLiveFeed(projectId, agentId, intervalMs, true);
  const [filter, setFilter] = React.useState<FeedFilter>("all");
  const trackerTo = useTrackerTo();
  if (isError) {
    return <div className="mt-1.5 text-[11.5px] text-muted">The feed could not be loaded.</div>;
  }
  if (isLoading || !data) {
    return <div className="mt-1.5 text-[11.5px] text-muted">Loading…</div>;
  }
  if (data.state === "never") {
    return (
      <div className="mt-1.5 text-[11.5px] text-muted">
        No calls recorded in the last {data.retention_days} days.
      </div>
    );
  }
  const shown = data.rows.filter((r) => matchesFilter(r, filter));
  const runs = collapseRuns(shown);
  return (
    <div className="mt-1.5">
      <div className="mb-1 flex items-center gap-1" role="group" aria-label="feed filter">
        {FEED_FILTERS.map((f) => (
          <button
            key={f}
            type="button"
            aria-pressed={filter === f}
            onClick={() => setFilter(f)}
            className={cn(
              "rounded border px-1.5 py-0.5 font-mono text-[10px]",
              filter === f ? "border-line-hover bg-surface-3 text-fg" : "border-line-2 text-muted hover:text-fg-2",
            )}
          >
            {f}
          </button>
        ))}
      </div>
      {runs.length === 0 ? (
        <div className="text-[11.5px] text-muted">No {filter} in this feed.</div>
      ) : (
        <ul className="space-y-0.5 border-l border-line-2 pl-2.5" aria-label="feed">
          {runs.map((run) => (
            <FeedRowView
              key={run.row.id}
              row={run.row}
              count={run.count}
              servedAt={data.served_at || servedAt}
              trackerTo={trackerTo}
            />
          ))}
        </ul>
      )}
    </div>
  );
}

const ITEM_ID = /^[A-Z][A-Z0-9]*-\d+$/;

function FeedRowView({
  row: r, count, servedAt, trackerTo,
}: { row: LiveFeedRow; count: number; servedAt: string; trackerTo: string }) {
  if (r.source === "reported") {
    return (
      <li className="flex flex-wrap items-baseline gap-x-2 text-[11.5px]">
        <span className="rounded border border-line-2 px-1 font-mono text-[9.5px] uppercase tracking-wide text-faint">
          reported
        </span>
        <span className="text-fg-2">{r.status}</span>
        {(r.files ?? []).length > 0 && (
          <span className="font-mono text-[10.5px] text-muted">{(r.files ?? []).join(", ")}</span>
        )}
        <span className="text-faint">{ageLabel(r.at, servedAt)}</span>
      </li>
    );
  }
  return (
    <li
      className={cn(
        "flex flex-wrap items-baseline gap-x-2 text-[11.5px]",
        !r.ok && "text-[color:var(--color-st-blocked)]",
      )}
    >
      <span className="font-mono">{r.tool}</span>
      {r.target && (
        // A failed call on an item links to the tracker (the tracker has no per-item URL
        // yet, so this is the page, not the row).
        !r.ok && ITEM_ID.test(r.target) ? (
          <Link to={trackerTo} className="text-muted underline decoration-dotted" title="open the tracker">
            {r.target}
          </Link>
        ) : (
          <span className="text-muted">{r.target}</span>
        )
      )}
      {count > 1 && <span className="font-mono text-[10px] text-faint" aria-label={`${count} calls`}>×{count}</span>}
      {!r.ok && r.error_code && <span className="font-mono text-[10px]">{r.error_code}</span>}
      <span className="text-faint">{ageLabel(r.at, servedAt)}</span>
    </li>
  );
}

function durationLabel(s: number): string {
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}

function RoleCounts({ byRole, roles }: { byRole: Record<string, number>; roles: string[] }) {
  const shown = [...roles, "all-in-one"].filter((r) => byRole[r]);
  if (shown.length === 0) return null;
  return (
    <span className="flex items-center gap-1.5">
      {shown.map((r) => (
        <span
          key={r}
          className={cn(
            "rounded-md border px-1.5 py-0.5 font-mono text-[10px]",
            ROLE_TONE[r] ?? "text-muted border-line-2",
          )}
        >
          {byRole[r]} {r}
        </span>
      ))}
    </span>
  );
}

function fileStateCopy(state: LiveFileState): string {
  if (state === "unreserved") return "holds work with no area lease";
  return state;
}

function fileKindCopy(kind: LiveFileKind): string {
  if (kind === "declared") return "declared on item, not reserved";
  if (kind === "reported") return "reported by agent, not reserved";
  return kind;
}

/** Age against the payload clock (D6), not the browser clock. */
function ageLabel(at: string | null, servedAt: string): string {
  if (!at) return "no heartbeat yet";
  const then = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(at) ? at : `${at}Z`);
  const now = Date.parse(/(Z|[+-]\d{2}:?\d{2})$/.test(servedAt) ? servedAt : `${servedAt}Z`);
  if (Number.isNaN(then) || Number.isNaN(now)) return "no heartbeat yet";
  const s = Math.max(0, Math.floor((now - then) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}
