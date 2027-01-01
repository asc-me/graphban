import * as React from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";

import { LiveBoardSkeleton, PlannerEmpty, PlannerError } from "@/components/planner/PlannerStates";
import { BotThemePanel } from "@/components/kit/BotThemePanel";
import { useProjectCtx } from "@/features/ProjectContext";
import { useReducedMotion } from "@/components/kit/shapes";
import { useConfig, useFleet, useLive, useLiveFeed, useLiveProjectFeed, useLiveRooms, useLiveRoomsAll, useMyAlerts } from "@/lib/queries";
import { projectPath, tagFromPath } from "@/lib/routes";
import type { AlertRow, LiveBoard, LiveRoom } from "@/lib/types";

import { AgentBoard } from "./AgentBoard";
import { CensusChips } from "./CensusChips";
import { KpiRow } from "./KpiRow";
import { ALL_PROJECTS, LiveFilter } from "./LiveFilter";
import { LiveLegend } from "./LiveLegend";
import { LiveStreamPanel } from "./LiveStream";
import { PlannerDesk } from "./PlannerDesk";
import { PlannerStrip } from "./PlannerStrip";
import { PresenceStrip } from "./PresenceStrip";
import { ProjectChips } from "./ProjectChips";
import type { RoomsView } from "./Room";
import { Rooms, type RoomReveal } from "./Rooms";
import { SidePanel, useSideTab } from "./SidePanel";
import { TicketLanes } from "./TicketLanes";
import { WhoIsOn } from "./WhoIsOn";
import { buildTicketLanes, computeKpis, flattenAgents } from "./liveUtils";
import { formatCount } from "@/lib/format";

const MISSED_POLLS_LIMIT = 3;

/** Hidden rooms are remembered in the browser (GRPH-3525). Storage can throw (private mode). */
const HIDDEN_ROOMS_KEY = "gb_live_hidden_rooms";

function loadHiddenRooms(): Set<string> {
  try {
    const raw = window.localStorage.getItem(HIDDEN_ROOMS_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : null;
    return Array.isArray(parsed)
      ? new Set(parsed.filter((id): id is string => typeof id === "string"))
      : new Set();
  } catch {
    return new Set();
  }
}

function saveHiddenRooms(hidden: Set<string>): void {
  try {
    window.localStorage.setItem(HIDDEN_ROOMS_KEY, JSON.stringify([...hidden]));
  } catch {
    // Storage disabled: hiding still works for this visit.
  }
}

type PollQuery = { dataUpdatedAt: number; errorUpdatedAt: number; isFetching: boolean };

/** Per project, the polls missed in a row since its last good read, and when that read was.
 *  Counted per project, so one poll round with many failing projects is one miss for each of
 *  them — not one miss per project for the page — and a project that reads fine never clears
 *  another's count. A good read resets that project; nothing is reconciled by timestamp.
 *  `queries` is index-aligned with `projectIds`. */
function useMissedPolls(projectIds: string[], queries: PollQuery[]) {
  const cache = useQueryClient().getQueryCache();
  // Reading `errorUpdatedAt` subscribes this render to every failed poll, not only the first.
  void queries.reduce((m, q) => Math.max(m, q.errorUpdatedAt) + (q.isFetching ? 1 : 0), 0);
  // The error count is read from the cache: the observer's result does not carry it, and two
  // failures inside one millisecond share an `errorUpdatedAt`. Each project's read is one
  // query, so each failed fetch of it is one missed poll of that project.
  const now = projectIds.map((id, i) => ({
    id,
    read: queries[i]?.dataUpdatedAt ?? 0,
    error: cache.find({ queryKey: ["live-rooms", id], exact: true })?.state.errorUpdateCount ?? 0,
  }));
  const signature = now.map((p) => `${p.id}:${p.read}:${p.error}`).join("|");
  const seen = React.useRef(new Map<string, { read: number; error: number }>());
  const [missed, setMissed] = React.useState<Record<string, number>>({});
  React.useEffect(() => {
    const deltas: Record<string, number | "reset"> = {};
    for (const p of now) {
      const prev = seen.current.get(p.id);
      if (prev && p.read > prev.read) deltas[p.id] = "reset";
      else if (prev && p.error > prev.error) deltas[p.id] = p.error - prev.error;
      seen.current.set(p.id, { read: p.read, error: p.error });
    }
    if (Object.keys(deltas).length === 0) return;
    setMissed((m) => {
      const next = { ...m };
      for (const [id, d] of Object.entries(deltas)) next[id] = d === "reset" ? 0 : (next[id] ?? 0) + d;
      return next;
    });
    // `signature` carries every value of `now`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [signature]);
  const stale = now.filter((p) => p.read > 0 && (missed[p.id] ?? 0) >= MISSED_POLLS_LIMIT);
  return {
    staleIds: new Set(stale.map((p) => p.id)),
    // The oldest last read among the projects not updating: the time the notice can vouch for.
    lastRead: stale.reduce((m, p) => (m === 0 ? p.read : Math.min(m, p.read)), 0),
  };
}

type LiveViewMode = "rooms" | "agents";

const VIEWS: { id: LiveViewMode; label: string }[] = [
  { id: "rooms", label: "Rooms" },
  { id: "agents", label: "Agent board" },
];

/**
 * Observe Live. GRPH-2937 (PRD GRPH-P144 "Live rooms"): each project in the filter is a room
 * of seven stages, with a planner strip above and the rooms' alerts beside. GRPH-3518 gives
 * each room its own By stage / PRDs and maintenance choice, so the page keeps two views:
 * Rooms and the agent board of PRD-47 S11 — presence strip, planner desk, ticket lanes,
 * per-agent board and stream — kept as it is. An old `view=prd` link opens Rooms with every
 * room set to PRDs and maintenance.
 */
export function LiveView() {
  const { activeId, active, projects } = useProjectCtx();
  const { data: config } = useConfig();
  const { pathname } = useLocation();
  const [params, setParams] = useSearchParams();
  const user = params.get("user");
  const viewParam = params.get("view");
  const view: LiveViewMode = viewParam === "agents" ? "agents" : "rooms";
  const initialRoomView: RoomsView = viewParam === "prd" ? "prd" : "stage";
  const projectTags = React.useMemo(
    () => Object.fromEntries(projects.map((p) => [p.id, p.tag])),
    [projects],
  );
  const reduced = useReducedMotion();
  const [filter, setFilter] = React.useState<string | null>(null);
  const filterId = filter ?? activeId ?? "";
  const [hidden, setHidden] = React.useState<Set<string>>(loadHiddenRooms);
  React.useEffect(() => saveHiddenRooms(hidden), [hidden]);
  // Opening a room alone is temporary. Only explicit hides survive a reload.
  const [soloId, setSoloId] = React.useState<string | null>(null);
  // Only a direct benchmark link overrides saved visibility. Open it once on arrival
  // so the chip can still hide the room afterwards.
  const routedId = tagFromPath(pathname) && active?.is_benchmark ? active.id : null;
  const openedRoute = React.useRef<string | null>(null);
  React.useEffect(() => {
    if (!routedId || openedRoute.current === routedId) return;
    openedRoute.current = routedId;
    setHidden((h) => {
      if (!h.has(routedId)) return h;
      const n = new Set(h);
      n.delete(routedId);
      return n;
    });
  }, [routedId]);
  // Benchmark projects are left out of the Show list and "All projects" until asked for
  // (GRPH-3525). A direct link to one still reads its room: that is the single-project path.
  const [showBenchmark, setShowBenchmark] = React.useState(false);
  const allProjects = React.useMemo(
    () => projects.filter((p) => showBenchmark || !p.is_benchmark),
    [projects, showBenchmark],
  );
  const allProjectIds = React.useMemo(() => allProjects.map((p) => p.id), [allProjects]);
  // Pause stops every poll this page owns: the board, the fleet, the rooms, the alerts and
  // the feeds. The shell's sidebar badge and bell observe two of the same reads with their
  // own interval; that is theirs, so what Live draws while paused is a snapshot.
  const [paused, setPaused] = React.useState(false);
  const [themeOpen, setThemeOpen] = React.useState(false);
  const { data, isLoading, isError, refetch } = useLive(activeId, user, paused);
  const { data: fleet } = useFleet(activeId, paused);
  const fleetTo = config?.hosted_mode && active?.tag
    ? projectPath(active.tag, "fleet")
    : "/fleet";
  const trackerTo = config?.hosted_mode && active?.tag ? projectPath(active.tag, "tracker") : "/tracker";

  const allMode = filterId === ALL_PROJECTS;
  const roomsOne = useLiveRooms(view !== "agents" && !allMode ? filterId : undefined, paused);
  const roomsAll = useLiveRoomsAll(
    allProjectIds,
    view !== "agents" && allMode,
    paused,
  );
  // Each read describes links relative to its own project. Keep those links for the
  // headers even when All projects draws only the self room from each read.
  const roomReads = new Map<string, LiveRoom[]>();
  if (allMode) {
    for (const { data } of roomsAll) {
      if (data) roomReads.set(data.project_id, data.rooms);
    }
  }
  const rooms = allMode
    ? [...roomReads.values()].flatMap((read) => read.filter((r) => r.direction === "self"))
    : roomsOne.data?.rooms ?? [];
  const shownRooms = rooms.filter((r) => !hidden.has(r.project_id));
  const solo = shownRooms.some((r) => r.project_id === soloId) ? soloId : null;
  const visibleRooms = solo ? shownRooms.filter((r) => r.project_id === solo) : shownRooms;

  function hideRoom(id: string) {
    setSoloId(null);
    setHidden((h) => new Set(h).add(id));
  }

  function unhideRoom(id: string) {
    setHidden((h) => {
      if (!h.has(id)) return h;
      const next = new Set(h);
      next.delete(id);
      return next;
    });
  }

  function toggleRoom(id: string) {
    if (visibleRooms.some((r) => r.project_id === id)) {
      hideRoom(id);
    } else {
      setSoloId(null);
      unhideRoom(id);
    }
  }

  // Pending, not only fetching: before the project resolves the read has not started, and an
  // empty room list then would read as "no rooms" rather than "not loaded yet".
  const roomsLoading = allMode ? roomsAll.some((q) => q.isPending) && rooms.length === 0 : roomsOne.isPending;
  // "All projects": a project whose read failed has no room, so it is named rather than
  // dropped. `roomsAll` is index-aligned with `projects`.
  const failedProjects = allMode ? allProjects.filter((_, i) => roomsAll[i]?.isError && !roomsAll[i]?.data) : [];
  const roomsError = allMode
    ? allProjects.length > 0 && failedProjects.length === allProjects.length && rooms.length === 0
    : roomsOne.isError && !roomsOne.data;
  // The page keeps the last good read (GRPH-2939): a failed poll keeps `data`, so a project
  // that has a read is not "failed"; only a project with nothing to show is named.
  const queries = allMode ? roomsAll : [roomsOne];
  const pollIds = allMode ? allProjectIds : [filterId];
  const { staleIds, lastRead } = useMissedPolls(pollIds, queries);
  // One project's read draws every room in single-project mode (its linked rooms included);
  // in "All projects" each room is its own project's read.
  const staleRooms = new Set(
    rooms.filter((r) => (allMode ? staleIds.has(r.project_id) : staleIds.size > 0)).map((r) => r.project_id),
  );
  const notUpdating = staleRooms.size > 0;
  const staleNames = allMode
    ? rooms.filter((r) => staleRooms.has(r.project_id)).map((r) => r.name).join(", ")
    : "";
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
  // The side panel's stream follows the filter (GRPH-2941): one project and linked reads that
  // project's feed; "All projects" reads the active project's.
  const streamProject = allMode ? activeId : filterId;
  const { data: roomsFeed } = useLiveProjectFeed(streamProject || undefined, intervalMs, !paused && view !== "agents");
  const [ticket, setTicket] = React.useState<string | null>(null);
  const { tab, selectTab } = useSideTab();
  function showTicketStream(ticketId: string) {
    setTicket(ticketId);
    selectTab("stream");
  }

  const [reveal, setReveal] = React.useState<RoomReveal | null>(null);
  const revealSeq = React.useRef(0);
  function showRoom(projectId: string, ticketId: string) {
    unhideRoom(projectId);
    revealSeq.current += 1;
    setReveal({ projectId, ticket: ticketId, nonce: revealSeq.current });
  }
  const filterLabel = allMode ? null : `${projects.find((p) => p.id === filterId)?.name ?? filterId} and linked`;
  function selectProject(id: string) {
    setFilter(id);
    setSoloId(null);
    setTicket(null);
  }

  const feed = focusId ? focusFeed : projectFeed;
  const lanes = React.useMemo(
    () => buildTicketLanes(flat, board?.served_at ?? "", feed?.rows ?? []),
    [flat, board?.served_at, feed?.rows],
  );
  const kpis = board ? computeKpis(board, flat) : null;
  const planners = shown.filter(({ agent }) => agent.role === "planner").map(({ agent }) => agent);

  const onlineListed = online.length;
  const onlineTotal = user
    ? (board?.users.reduce((n, u) => n + u.online, 0) ?? 0)
    : (board?.online_agents ?? 0);
  const censusTotal = board?.user_counts.reduce((n, c) => n + c.total, 0) ?? 0;

  function togglePause() {
    if (!paused && data) setSnapshot(data);
    if (!paused) setAlertsSnapshot(liveAlerts?.alerts ?? []);
    setPaused((p) => !p);
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header
        data-testid="place-header"
        className="flex-none border-b border-line px-5 py-4"
      >
        {/* Show and the buttons sit beside the title, as they did before the legend.
            Leaving them on the legend's row adds a wrap and pushes the side panel down. */}
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <div className="min-w-[18rem] flex-1">
            <div className="flex items-baseline gap-2.5">
              <h1 className="text-title font-semibold text-fg">Live</h1>
              {active?.tag && (
                <span className="font-mono text-small text-muted" data-testid="place-header-tag">
                  {active.tag}
                </span>
              )}
            </div>
            <p className="mt-1 text-body text-muted">
              Who is on this project right now, what they hold, and whether a PR was recorded.
            </p>
          </div>
          <div className="flex flex-none flex-wrap items-center gap-2">
            {view !== "agents" && (
              <LiveFilter
                value={filterId}
                projects={projects}
                onChange={selectProject}
                showBenchmark={showBenchmark}
                onShowBenchmarkChange={setShowBenchmark}
              />
            )}
            <button
              type="button"
              aria-expanded={themeOpen}
              aria-controls="live-bot-theme"
              onClick={() => setThemeOpen((o) => !o)}
              className="rounded-lg border border-control px-2.5 py-1 text-[12px] text-muted hover:border-control-hover hover:text-fg-2"
            >
              Bot theme
            </button>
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
        </div>
        <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1">
          {board ? (
            <WhoIsOn users={board.users} onlineAgents={board.online_agents} />
          ) : (
            <div className="h-5 w-40 animate-pulse rounded-md bg-surface-3" aria-hidden />
          )}
          {/* A min width of 0 lets the legend sit in the leftover beside who-is-on.
              At 420px that leftover holds only the word Legend, so the marks drop
              onto the next row. 16rem keeps the control beside a mark, and the
              legend wraps onto its own row when the line is narrower than that. */}
          <LiveLegend className="min-w-[16rem] flex-1" />
        </div>
      </header>

      {themeOpen && (
        <div id="live-bot-theme" className="flex-none border-b border-line px-5 py-3">
          <BotThemePanel />
        </div>
      )}

      {view === "agents" && board?.online_truncated && (
        <div
          role="status"
          className="flex-none border-b border-st-review/30 bg-st-review/[0.06] px-5 py-2 font-mono text-small text-st-review"
        >
          Showing {formatCount(onlineListed)} of {formatCount(onlineTotal)} online agents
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
              if (v.id === "rooms") next.delete("view");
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
              <ProjectChips
                rooms={rooms}
                visibleRooms={visibleRooms}
                hidden={hidden}
                onToggle={toggleRoom}
                onShowAll={() => {
                  setHidden(new Set());
                  setSoloId(null);
                }}
              />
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
                  Not updating{staleNames ? ` (${staleNames})` : ""} — last read{" "}
                  {lastRead ? new Date(lastRead).toLocaleTimeString() : "unknown"}
                </div>
              )}
              <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_340px]">
                <div className="min-w-0 space-y-4">
                  <PlannerStrip
                    rooms={shownRooms}
                    feed={roomsFeed}
                    fleet={fleet}
                    servedAt={roomsFeed?.served_at ?? ""}
                  />
                  <Rooms
                    rooms={rooms}
                    roomReads={roomReads}
                    onSelectProject={selectProject}
                    initialView={initialRoomView}
                    projectTags={projectTags}
                    stale={staleRooms}
                    hidden={hidden}
                    visibleRooms={visibleRooms}
                    solo={solo}
                    onSoloChange={setSoloId}
                    onHide={hideRoom}
                    onShow={unhideRoom}
                    onTicket={showTicketStream}
                    reveal={reveal}
                  />
                </div>
                <SidePanel
                  rooms={rooms}
                  alerts={alerts}
                  feed={roomsFeed}
                  servedAt={roomsFeed?.served_at ?? ""}
                  trackerTo={trackerTo}
                  filterLabel={filterLabel}
                  projectId={allMode ? undefined : filterId}
                  tab={tab}
                  selectTab={selectTab}
                  ticket={ticket}
                  onClearTicket={() => setTicket(null)}
                  onShowRoom={showRoom}
                />
              </div>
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
