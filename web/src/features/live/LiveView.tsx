import * as React from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";

import { LiveBoardSkeleton, PlannerEmpty, PlannerError } from "@/components/planner/PlannerStates";
import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { useProjectCtx } from "@/features/ProjectContext";
import { useReducedMotion } from "@/components/kit/shapes";
import { useConfig, useFleet, useLive, useLiveFeed, useLiveProjectFeed, useLiveRooms, useLiveRoomsAll, useMyAlerts } from "@/lib/queries";
import { projectPath } from "@/lib/routes";
import type { AlertRow, LiveBoard, LiveRoom } from "@/lib/types";

import { AgentBoard } from "./AgentBoard";
import { CensusChips } from "./CensusChips";
import { KpiRow } from "./KpiRow";
import { ALL_PROJECTS, LiveFilter } from "./LiveFilter";
import { LiveStreamPanel } from "./LiveStream";
import { PlannerDesk } from "./PlannerDesk";
import { PlannerStrip } from "./PlannerStrip";
import { PresenceStrip } from "./PresenceStrip";
import { RoleCounts } from "./RoleCounts";
import { RoomAlerts, Rooms } from "./Rooms";
import { TicketLanes } from "./TicketLanes";
import { buildTicketLanes, computeKpis, flattenAgents } from "./liveUtils";
import { formatCount } from "@/lib/format";

const MISSED_POLLS_LIMIT = 3;

/** Failed polls since the last good read, and when that read was. A good read resets the
 *  count; nothing is reconciled by timestamp. */
function useMissedPolls(projectIds: string[], queries: { dataUpdatedAt: number; errorUpdatedAt: number; isFetching: boolean }[]) {
  const cache = useQueryClient().getQueryCache();
  const lastRead = queries.reduce((m, q) => Math.max(m, q.dataUpdatedAt), 0);
  // Reading `errorUpdatedAt` subscribes this render to every failed poll, not only the first.
  void queries.reduce((m, q) => Math.max(m, q.errorUpdatedAt) + (q.isFetching ? 1 : 0), 0);
  // Read from the cache: the observer's result does not carry the error count, and two
  // failures inside one millisecond share an `errorUpdatedAt`.
  const lastError = projectIds.reduce(
    (n, id) => n + (cache.find({ queryKey: ["live-rooms", id], exact: true })?.state.errorUpdateCount ?? 0),
    0,
  );
  const [missed, setMissed] = React.useState(0);
  const seen = React.useRef({ read: lastRead, error: lastError });
  React.useEffect(() => {
    if (lastRead > seen.current.read) setMissed(0);
    else if (lastError > seen.current.error) {
      const failed = lastError - seen.current.error;
      setMissed((n) => n + failed);
    }
    seen.current = { read: lastRead, error: lastError };
  }, [lastRead, lastError]);
  return { missed, lastRead };
}

type LiveViewMode = "stage" | "prd" | "agents";

const VIEWS: { id: LiveViewMode; label: string }[] = [
  { id: "stage", label: "Rooms by stage" },
  { id: "prd", label: "Rooms by PRD" },
  { id: "agents", label: "Agent board" },
];

/**
 * Observe Live. GRPH-2937 (PRD GRPH-P144 "Live rooms"): each project in the filter is a room
 * of seven stages, with a planner strip above and the rooms' alerts beside, in two views (by
 * stage, by PRD). The third view is the agent board of PRD-47 S11 — presence strip, planner
 * desk, ticket lanes, per-agent board and stream — kept as it is.
 */
export function LiveView() {
  const { activeId, active, projects } = useProjectCtx();
  const { data: config } = useConfig();
  const { pathname } = useLocation();
  const [params, setParams] = useSearchParams();
  const user = params.get("user");
  const viewParam = params.get("view");
  const view: LiveViewMode = viewParam === "prd" || viewParam === "agents" ? viewParam : "stage";
  const reduced = useReducedMotion();
  const [filter, setFilter] = React.useState<string | null>(null);
  const filterId = filter ?? activeId ?? "";
  const [hidden, setHidden] = React.useState<Set<string>>(() => new Set());
  // Pause stops every poll this page owns: the board, the fleet, the rooms, the alerts and
  // the feeds. The shell's sidebar badge and bell observe two of the same reads with their
  // own interval; that is theirs, so what Live draws while paused is a snapshot.
  const [paused, setPaused] = React.useState(false);
  const { data, isLoading, isError, refetch } = useLive(activeId, user, paused);
  const { data: fleet } = useFleet(activeId, paused);
  const fleetTo = config?.hosted_mode && active?.tag
    ? projectPath(active.tag, "fleet")
    : "/fleet";
  const trackerTo = config?.hosted_mode && active?.tag ? projectPath(active.tag, "tracker") : "/tracker";

  const allMode = filterId === ALL_PROJECTS;
  const roomsOne = useLiveRooms(view !== "agents" && !allMode ? filterId : undefined, paused);
  const roomsAll = useLiveRoomsAll(
    projects.map((p) => p.id),
    view !== "agents" && allMode,
    paused,
  );
  const rooms: LiveRoom[] = allMode
    ? roomsAll.flatMap((q) => q.data?.rooms.filter((r) => r.direction === "self") ?? [])
    : roomsOne.data?.rooms ?? [];
  // Pending, not only fetching: before the project resolves the read has not started, and an
  // empty room list then would read as "no rooms" rather than "not loaded yet".
  const roomsLoading = allMode ? roomsAll.some((q) => q.isPending) && rooms.length === 0 : roomsOne.isPending;
  // "All projects": a project whose read failed has no room, so it is named rather than
  // dropped. `roomsAll` is index-aligned with `projects`.
  const failedProjects = allMode ? projects.filter((_, i) => roomsAll[i]?.isError && !roomsAll[i]?.data) : [];
  const roomsError = allMode
    ? projects.length > 0 && failedProjects.length === projects.length && rooms.length === 0
    : roomsOne.isError && !roomsOne.data;
  // The page keeps the last good read (GRPH-2939): a failed poll keeps `data`, so a project
  // that has a read is not "failed"; only a project with nothing to show is named.
  const queries = allMode ? roomsAll : [roomsOne];
  const { missed, lastRead } = useMissedPolls(allMode ? projects.map((p) => p.id) : [filterId], queries);
  const notUpdating = missed >= MISSED_POLLS_LIMIT && rooms.length > 0;
  const failedNames = failedProjects.map((p) => p.name).join(", ");
  function retryRooms() {
    if (allMode) roomsAll.forEach((q) => q.isError && void q.refetch());
    else void roomsOne.refetch();
  }
  const { data: liveAlerts } = useMyAlerts(paused);
  const [alertsSnapshot, setAlertsSnapshot] = React.useState<AlertRow[] | null>(null);
  const alerts = paused && alertsSnapshot ? alertsSnapshot : liveAlerts?.alerts ?? [];
  const [snapshot, setSnapshot] = React.useState<LiveBoard | null>(null);
  const [focusId, setFocusId] = React.useState<string | null>(null);
  const board = paused && snapshot ? snapshot : data;
  const flat = React.useMemo(() => flattenAgents(board?.users ?? []), [board?.users]);
  const [showOffline, setShowOffline] = React.useState(false);
  const online = React.useMemo(() => flat.filter(({ agent }) => agent.state !== "offline"), [flat]);
  // The project's offline count comes from the server, not from the payload: the board caps
  // the agents it lists, so counting the listed offline rows undercounts a large fleet.
  // A user filter narrows it to that person's groups, which carry their own totals.
  const offlineCount = !board
    ? 0
    : user
      ? board.users.reduce((n, u) => n + (u.total - u.online), 0)
      : board.total_agents - board.online_agents;
  const listedOffline = flat.length - online.length;
  const shown = showOffline ? flat : online;
  const focusAgent = focusId ? flat.find(({ agent }) => agent.id === focusId)?.agent : null;
  const emptyProject = !!board && board.users.length === 0 && !user;
  const emptyFilter = !!board && board.users.length === 0 && !!user;

  const intervalMs = (board?.heartbeat_interval_seconds ?? 50) * 1000;
  const streamEnabled = !paused && !!focusId;
  const { data: focusFeed } = useLiveFeed(activeId, focusId ?? "", intervalMs, streamEnabled);
  const { data: projectFeed } = useLiveProjectFeed(activeId, intervalMs, !paused && !focusId && !!board);

  const feed = focusId ? focusFeed : projectFeed;
  const lanes = React.useMemo(
    () => buildTicketLanes(flat, board?.served_at ?? "", feed?.rows ?? []),
    [flat, board?.served_at, feed?.rows],
  );
  const kpis = board ? computeKpis(board, flat) : null;
  const planners = shown.filter(({ agent }) => agent.role === "planner").map(({ agent }) => agent);

  const payloadAgents = board?.users.reduce((n, u) => n + u.agents.length, 0) ?? 0;
  const censusTotal = board?.user_counts.reduce((n, c) => n + c.total, 0) ?? 0;

  function togglePause() {
    if (!paused && data) setSnapshot(data);
    if (!paused) setAlertsSnapshot(liveAlerts?.alerts ?? []);
    setPaused((p) => !p);
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PlaceHeader
        viewName="Live"
        purpose="Who is on this project right now, what they hold, and whether a PR was recorded."
        action={
          <div className="flex items-center gap-3">
            {board && (
              <span className="font-mono text-small text-muted" data-testid="live-online">
                {board.online_agents} online
              </span>
            )}
            {board ? (
              <RoleCounts byRole={board.by_role ?? {}} roles={board.roles ?? []} />
            ) : (
              <div className="h-5 w-24 animate-pulse rounded-md bg-surface-3" aria-hidden />
            )}
            {view !== "agents" && (
              <LiveFilter
                value={filterId}
                projects={projects}
                onChange={(v) => {
                  setFilter(v);
                  setHidden(new Set());
                }}
              />
            )}
            <button
              type="button"
              onClick={togglePause}
              className="rounded-lg border border-control px-2.5 py-1 text-[12px] text-muted hover:border-control-hover hover:text-fg-2"
            >
              {paused ? "Resume" : "Pause"}
              {/* Under reduced motion nothing travels; the control says so. */}
              {reduced && <span className="ml-1.5 text-faint">Motion is off</span>}
            </button>
            <Link to={fleetTo} className="text-body text-muted hover:text-fg-2">
              Fleet
            </Link>
          </div>
        }
      />

      {board?.truncated && (
        <div
          role="status"
          className="flex-none border-b border-st-review/30 bg-st-review/[0.06] px-5 py-2 font-mono text-small text-st-review"
        >
          Showing {formatCount(payloadAgents)} of {formatCount(board.total_agents)} agents
        </div>
      )}

      <div role="tablist" aria-label="Live view" className="flex flex-none gap-1 border-b border-line px-5 py-1.5">
        {VIEWS.map((v) => (
          <button
            key={v.id}
            type="button"
            role="tab"
            aria-selected={view === v.id}
            onClick={() => {
              const next = new URLSearchParams(params);
              if (v.id === "stage") next.delete("view");
              else next.set("view", v.id);
              setParams(next, { replace: true });
            }}
            className={
              view === v.id
                ? "rounded-md bg-surface-3 px-2 py-0.5 text-[12px] text-fg"
                : "rounded-md px-2 py-0.5 text-[12px] text-muted hover:text-fg-2"
            }
          >
            {v.label}
          </button>
        ))}
      </div>

      {view === "agents" && (
        <CensusChips board={board} pathname={pathname} user={user} loading={isLoading && !board} />
      )}

      <div className="min-h-0 flex-1 overflow-y-auto">
        {view !== "agents" ? (
          roomsLoading ? (
            <LiveBoardSkeleton />
          ) : roomsError ? (
            <PlannerError
              message={
                allMode
                  ? `The live rooms could not be loaded: ${failedNames}.`
                  : "The live rooms could not be loaded."
              }
              onRetry={retryRooms}
            />
          ) : (
            <div className="space-y-4 p-5">
              {failedProjects.length > 0 && (
                <div
                  role="status"
                  data-testid="rooms-failed"
                  className="flex items-center gap-3 rounded-[11px] border border-st-blocked/30 bg-st-blocked/[0.06] px-3.5 py-2 text-[11.5px] text-st-blocked"
                >
                  <span>Could not load: {failedNames}.</span>
                  <button type="button" onClick={retryRooms} className="underline hover:text-fg-2">
                    Retry
                  </button>
                </div>
              )}
              {notUpdating && (
                <div
                  role="status"
                  data-testid="rooms-not-updating"
                  className="rounded-[11px] border border-st-blocked/30 bg-st-blocked/[0.06] px-3.5 py-2 text-[11.5px] text-st-blocked"
                >
                  Not updating — last read {lastRead ? new Date(lastRead).toLocaleTimeString() : "unknown"}
                </div>
              )}
              <RoomAlerts rooms={rooms} alerts={alerts} />
              <PlannerStrip rooms={rooms.filter((r) => !hidden.has(r.project_id))} />
              <Rooms
                rooms={rooms}
                view={view}
                stale={notUpdating}
                hidden={hidden}
                onHide={(id) => setHidden((h) => new Set(h).add(id))}
                onShow={(id) =>
                  setHidden((h) => {
                    const n = new Set(h);
                    n.delete(id);
                    return n;
                  })
                }
              />
            </div>
          )
        ) : isLoading && !board ? (
          <LiveBoardSkeleton />
        ) : isError || !board ? (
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
                Open Fleet
              </Link>
            }
          />
        ) : emptyFilter ? (
          <PlannerEmpty
            title="No agents for this person"
            description="This person has credentials on the project but no agent has registered under their name yet."
          />
        ) : (
          <>
            {kpis && <KpiRow kpis={kpis} />}
            <PresenceStrip
              agents={shown}
              offlineCount={offlineCount}
              listedOffline={listedOffline}
              showOffline={showOffline}
              onToggleOffline={() => setShowOffline((s) => !s)}
              servedAt={board.served_at}
              focusId={focusId}
              onFocus={setFocusId}
            />
            <div className="p-5">
              <div className="grid gap-4 lg:grid-cols-2">
                <PlannerDesk planners={planners} fleet={fleet} trackerTo={trackerTo} />
                <TicketLanes lanes={lanes} servedAt={board.served_at} />
              </div>
              <AgentBoard users={board.users} board={board} projectId={activeId} />
              <section className="mt-4 rounded-[11px] border border-line-2 bg-surface-2 p-3.5">
                <h2 className="text-[13px] font-semibold">Stream</h2>
                <p className="mt-0.5 text-[11.5px] text-muted">
                  {focusId
                    ? "Filtered to the focused agent."
                    : "The last calls across every agent — focus an agent above to narrow it."}
                </p>
                <div className="mt-2">
                  <LiveStreamPanel
                    feed={feed}
                    servedAt={board.served_at}
                    trackerTo={trackerTo}
                    focusId={focusId}
                    focusLabel={focusAgent?.label ?? focusId}
                  />
                </div>
              </section>
              {!user && censusTotal > 0 && (
                <div className="mt-3 font-mono text-[10px] text-faint">
                  {censusTotal} agents across {board.user_counts.length} people
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
