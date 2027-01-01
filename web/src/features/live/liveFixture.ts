/**
 * The Live fixture (GRPH-3512, PRD GRPH-P164 "Design reference"): fixed data that fills the
 * real Live page without a server. Every visual task of that PRD is reviewed with a
 * screenshot of it, so it is typed with the API's own types — a changed read breaks the build.
 *
 * Three linked projects. Core holds one ticket at each stage but Release, its Review ticket
 * with no reviewer. Web has a ticket that needs a person and one with an unstick agent on it.
 * Ops has an escalated ticket and one bounced twice.
 *
 * Not imported by the app: `e2e/live-floor/` and `live-fixture.test.tsx` read it.
 */
import {
  LIVE_STAGES,
  type AlertsFeed,
  type AppConfig,
  type FleetOverview,
  type LiveAgent,
  type LiveBoard,
  type LiveFeed,
  type LiveRoom,
  type LiveRooms,
  type LiveStage,
  type LiveUnheld,
  type LiveUnheldTicket,
  type Project,
} from "@/lib/types";

/** Every time in the fixture counts from here, so two screenshots of it match. */
const SERVED_AT = "2026-12-31T12:00:00Z";

type Holding = LiveAgent["holdings"][number];

const PROJECT: Omit<Project, "id" | "tag" | "name" | "accent"> = {
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const PROJECTS: Project[] = [
  { ...PROJECT, id: "core", tag: "CORE", name: "Core Platform", accent: "#c6f24e" },
  { ...PROJECT, id: "web", tag: "WEB", name: "Web Console", accent: "#7ca2ff" },
  { ...PROJECT, id: "ops", tag: "OPS", name: "Operations", accent: "#f2a24e" },
];

function holding(id: string, title: string, stage: LiveStage, over: Partial<Holding> = {}): Holding {
  return {
    id, title, status: "in_progress", phase: "building", phase_basis: "claim",
    pr: { state: "unrecorded" }, stage, blocked: false, bounces: 0, escalated: false,
    sort_order: 0, number: Number(id.split("-")[1]), kind: "feature", prd: null, line: null,
    hold: "build", question_state: null, ...over,
  };
}

function agent(id: string, label: string, holdings: Holding[], over: Partial<LiveAgent> = {}): LiveAgent {
  return {
    id, key: id, label, role: "worker", vendor: "anthropic", model: "opus", state: "working",
    last_seen_at: SERVED_AT, worktree: null, branch: null, branch_orphaned: false,
    last_call: null, calls_in_window: 0, silence_seconds: null, call_state: "never",
    status: null, status_state: "unreported", file_state: "unreserved", files: [], holdings,
    ...over,
  };
}

function unheldTicket(
  id: string,
  title: string,
  stage: LiveStage,
  status: string,
  over: Partial<LiveUnheldTicket> = {},
): LiveUnheldTicket {
  return {
    id, title, status, stage, blocked: false, question_state: null, sort_order: 0,
    number: Number(id.split("-")[1]), kind: "feature", prd: null, line: null, ...over,
  };
}

function unheld(tickets: LiveUnheldTicket[]): LiveUnheld {
  const totals: LiveUnheld["totals"] = {};
  for (const t of tickets) {
    if (t.stage) totals[t.stage] = { total: (totals[t.stage]?.total ?? 0) + 1, backlog: 0 };
  }
  return { cap: 20, tickets, totals };
}

function board(agents: LiveAgent[], doneToday: number, over: Partial<LiveBoard> = {}): LiveBoard {
  return {
    served_at: SERVED_AT, heartbeat_interval_seconds: 50, presence_ttl_seconds: 150,
    truncated: false, total_agents: agents.length, online_agents: agents.length,
    unattributed_count: 0, by_role: {}, online_by_role: { worker: agents.length },
    roles: ["planner", "worker", "reviewer"], window_seconds: 500, retention_days: 7,
    users: [{
      user_id: "u1", label: "Blair", initials: "BL", color: null, online: agents.length,
      total: agents.length, unattributed_calls: 0, unattributed_by_key: [], agents,
    }],
    user_counts: [{ user_id: "u1", label: "Blair", online: agents.length, total: agents.length }],
    stages: LIVE_STAGES.map((stage) => ({
      stage,
      agents: agents.filter((a) => a.holdings.some((h) => h.stage === stage)).length,
    })),
    held: [],
    done_today: { count: doneToday, since: "2026-12-31T00:00:00Z", timezone: "UTC" },
    ...over,
  };
}

const CORE: LiveRoom = {
  project_id: "core",
  name: "Core Platform",
  direction: "self",
  board: board(
    [
      agent("CORE-A1", "builder-1", [
        holding("CORE-1030", "Cache the board read", "build", { bounces: 2, prd: "CORE-P1" }),
      ]),
      agent("CORE-A2", "builder-2", [
        holding("CORE-104", "Export the audit log", "review", { status: "review", prd: "CORE-P1" }),
      ], { model: "sonnet" }),
      agent("CORE-PLN", "planner-1", [], {
        role: "planner",
        last_call: { tool: "delegate", target: "CORE-102", at: SERVED_AT, ok: true },
        delegations: {
          open: 1, claimed: 0, finished: 0, expired: 0, closed: 0, oldest_open_seconds: 120,
          rows: [{
            id: "d1", item: "CORE-102", state: "open", lane: "backend", requested_tier: "cheap",
            declared_tier: null, declared_model: null, mismatch: false, delegated_by: "CORE-PLN",
            agent_id: null, linked_by: null, outcome: null, closed_reason: null, closed_by: null,
            note: "", created_at: SERVED_AT, claimed_at: null, age_seconds: 120,
          }],
        },
      }),
      // The rooms read sends a `done` ticket only while an agent still holds it: `unheld`
      // never lists one (GRPH-3539).
      agent("CORE-A3", "builder-6", [
        holding("CORE-105", "Index the delegation table", "merge", {
          status: "done", kind: "chore", phase: "integrating", phase_basis: "pr recorded",
          pr: { state: "recorded", url: "https://github.com/example/core/pull/105" },
        }),
        holding("CORE-106", "Fix the stale presence dot", "learn", {
          status: "in_progress", kind: "fix", prd: "CORE-P3",
          phase: "building", phase_basis: "claim",
        }),
      ]),
    ],
    4,
    {
      held: [{
        drain: "drain-1", prd_id: "CORE-P1", reported: true, posted_at: SERVED_AT,
        items: [{ item: "CORE-102", kind: "collision", detail: "held: shares files with CORE-1030" }],
      }],
    },
  ),
  unheld: unheld([
    unheldTicket("CORE-101", "Spec the retention window", "spec", "next", {
      prd: "CORE-P2", question_state: "response_needed",
    }),
    unheldTicket("CORE-102", "Page the item list", "plan", "next", { prd: "CORE-P1" }),
  ]),
  prds: [
    { key: "CORE-P1", title: "Cache the board read", done: 1, total: 4, last_activity_at: "2026-12-31T11:59:00Z" },
    { key: "CORE-P3", title: "Fix the stale presence dot", done: 0, total: 1, last_activity_at: "2026-12-31T11:58:00Z" },
    { key: "CORE-P2", title: "Spec the retention window", done: 0, total: 1, last_activity_at: "2026-12-31T11:57:00Z" },
  ],
  maintenance: null,
};

const WEB: LiveRoom = {
  project_id: "web",
  name: "Web Console",
  direction: "out",
  board: board(
    [
      agent("WEB-A1", "builder-3", [
        holding("WEB-201", "Pick the sign-in provider", "build", {
          status: "blocked", blocked: true, question_state: "response_needed", prd: "WEB-P1",
        }),
      ], { vendor: "openai", model: "gpt", state: "idle" }),
      agent("WEB-A2", "unstick-1", [
        holding("WEB-202", "Repair the flaky layout check", "build", {
          status: "blocked", blocked: true, question_state: "checking", kind: "fix",
          line: "WEB-L1",
        }),
      ], { model: "sonnet" }),
    ],
    1,
  ),
  unheld: unheld([]),
  prds: [
    { key: "WEB-P1", title: "Pick the sign-in provider", done: 1, total: 2, last_activity_at: "2026-12-31T11:55:00Z" },
  ],
  maintenance: { done: 0, total: 1, last_activity_at: "2026-12-31T11:54:00Z" },
};

const OPS: LiveRoom = {
  project_id: "ops",
  name: "Operations",
  direction: "both",
  board: board(
    [
      agent("OPS-A1", "builder-4", [
        holding("OPS-301", "Rotate the runner images", "build", { question_state: "response_needed", kind: "chore" }),
      ], { model: "fable" }),
      agent("OPS-A2", "builder-5", [
        holding("OPS-302", "Alert on a stuck drain", "build", { bounces: 2, escalated: true, prd: "OPS-P1" }),
      ], { vendor: "xai", model: "grok" }),
    ],
    0,
  ),
  unheld: unheld([]),
  prds: [
    { key: "OPS-P1", title: "Alert on a stuck drain", done: 1, total: 3, last_activity_at: "2026-12-31T11:50:00Z" },
  ],
  maintenance: null,
};

export const LIVE_FIXTURE_ROOMS: LiveRooms = {
  served_at: SERVED_AT,
  project_id: "core",
  rooms: [CORE, WEB, OPS],
};

const ALERTS: AlertsFeed = {
  unread: 3,
  alerts: [
    {
      id: "al1", kind: "response_needed", project: "web", project_tag: "WEB",
      title: "Which sign-in provider should the console use?", impact: "blocks",
      question: "Which sign-in provider should the console use?",
      body: "build.choice · builder-3 could not clear it: the choice is yours",
      wait: "WEB-W1", ticket: "WEB-201", prd: "WEB-P1", asked_by: "builder-3",
      stage: "build", recommendation: null, created_at: SERVED_AT, read: false,
    },
    {
      id: "al2", kind: "response_needed", project: "core", project_tag: "CORE",
      title: "Keep the 30-day retention window?", impact: "question",
      question: "Keep the 30-day retention window?",
      body: "spec.choice · spec-1 raised it: only a person can decide",
      wait: "CORE-W1", ticket: "CORE-101", prd: "CORE-P2", asked_by: "spec-1",
      stage: "spec",
      recommendation: {
        text: "Keep 30 days and document the exception.",
        reason: "The spec already sets the window.",
        source: "asker",
      },
      created_at: SERVED_AT, read: false,
    },
    {
      id: "al3", kind: "response_needed", project: "ops", project_tag: "OPS",
      title: "Rotate the runner images now?", impact: "question",
      question: "Rotate the runner images now?",
      body: "build.choice · builder-4 raised it: the choice is yours",
      wait: "OPS-W1", ticket: "OPS-301", prd: null, asked_by: "builder-4",
      stage: "build", recommendation: null, created_at: SERVED_AT, read: false,
    },
  ],
};

const FEED: LiveFeed = {
  served_at: SERVED_AT,
  retention_days: 7,
  state: "ok",
  rows: [
    {
      id: 3, at: "2026-12-31T11:59:45Z", source: "observed", tool: "delegate", target: "CORE-102",
      ok: true, write: true, agent_id: "CORE-PLN", agent_label: "planner-1",
    },
    {
      id: 2, at: "2026-12-31T11:59:30Z", source: "observed", tool: "update_item", target: "CORE-104",
      ok: true, write: true, agent_id: "CORE-A2", agent_label: "builder-2",
    },
    {
      id: 1, at: "2026-12-31T11:58:00Z", source: "observed", tool: "get_item_details",
      target: "CORE-1030", ok: true, write: false, agent_id: "CORE-A1", agent_label: "builder-1",
    },
  ],
};

const FLEET: FleetOverview = {
  agents: [], online: 0, total: 0, by_role: {}, posture: "single-agent", roles: [],
  presence_ttl_seconds: 150, heartbeat_interval_seconds: 50, review_queue: [], clusters: [],
  seats: [], credentials: [], waves: [], profile: null, policy: null, measured: [],
};

const CONFIG: Pick<AppConfig, "hosted_mode" | "signup_mode"> = { hosted_mode: false, signup_mode: "closed" };

/** What the API answers for one GET, by path below `/api`; `undefined` = not in the fixture. */
function liveFixtureResponse(path: string, query: URLSearchParams): unknown {
  switch (path) {
    case "/config":
      return CONFIG;
    case "/projects":
      return PROJECTS;
    case "/live/rooms": {
      const id = query.get("project_id") ?? "core";
      // Another project's read is its own room first, as `self`.
      const own = LIVE_FIXTURE_ROOMS.rooms.find((r) => r.project_id === id);
      return id === "core" || !own
        ? LIVE_FIXTURE_ROOMS
        : { served_at: SERVED_AT, project_id: id, rooms: [{ ...own, direction: "self" }] };
    }
    case "/live":
      return (LIVE_FIXTURE_ROOMS.rooms.find((r) => r.project_id === query.get("project_id")) ?? CORE).board;
    case "/live/feed":
      return FEED;
    case "/fleet":
      return FLEET;
    case "/me/alerts":
      return ALERTS;
    default:
      return undefined;
  }
}

/** A `fetch` that serves the fixture and answers 404 for anything else. */
export async function liveFixtureFetch(input: RequestInfo | URL): Promise<Response> {
  const raw = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  const url = new URL(raw, "http://fixture.invalid");
  const body = liveFixtureResponse(url.pathname.replace(/^\/api/, ""), url.searchParams);
  return new Response(JSON.stringify(body ?? { detail: "not served by the fixture" }), {
    status: body === undefined ? 404 : 200,
    headers: { "Content-Type": "application/json" },
  });
}
