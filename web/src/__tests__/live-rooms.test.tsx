import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveView } from "@/features/live/LiveView";
import { ProjectProvider } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import type { AlertRow, LiveAgent, LiveBoard, LiveRoom, LiveRooms, LiveStage } from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

/** GRPH-2937 (PRD GRPH-P144 "Live rooms"): each project in the filter is a room. */

const base = {
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};
const projects = [
  { ...base, id: "core", tag: "CORE", name: "Core", accent: "#c6f24e" },
  { ...base, id: "side", tag: "SIDE", name: "Side", accent: "#7ca2ff" },
];

type Holding = LiveAgent["holdings"][number];

function holding(id: string, stage: LiveStage | null, over: Partial<Holding> = {}): Holding {
  return {
    id, title: `title ${id}`, status: "in_progress", phase: "building", phase_basis: "x",
    pr: { state: "unrecorded" }, stage, blocked: false, bounces: 0, escalated: false,
    sort_order: 0, number: Number(id.split("-")[1]), kind: "feature", prd: null, line: null,
    ...over,
  };
}

function agent(id: string, holdings: Holding[], over: Partial<LiveAgent> = {}): LiveAgent {
  return {
    id, key: id.toUpperCase(), label: `agent-${id}`, role: "worker", vendor: "anthropic",
    model: "opus", state: "working", last_seen_at: "2026-12-25T12:00:00Z", worktree: null,
    branch: null, branch_orphaned: false, last_call: null, calls_in_window: 0,
    silence_seconds: null, call_state: "never", status: null, status_state: "unreported",
    file_state: "leased", files: [], holdings, ...over,
  };
}

function board(agents: LiveAgent[], over: Partial<LiveBoard> = {}): LiveBoard {
  return {
    served_at: "2026-12-25T12:00:10Z", heartbeat_interval_seconds: 50, presence_ttl_seconds: 150,
    truncated: false, total_agents: agents.length, online_agents: agents.length,
    unattributed_count: 0, by_role: {}, roles: ["planner", "worker", "reviewer"],
    window_seconds: 500, retention_days: 7,
    users: agents.length
      ? [{ user_id: "u1", label: "Blair", initials: "BL", color: null, online: agents.length,
           total: agents.length, unattributed_calls: 0, unattributed_by_key: [], agents }]
      : [],
    user_counts: [],
    stages: LIVE_STAGES.map((stage) => ({ stage, agents: 0 })),
    ...over,
  };
}

function room(project_id: string, name: string, b: LiveBoard, direction: LiveRoom["direction"] = "self"): LiveRoom {
  return { project_id, name, direction, board: b };
}

let rooms: LiveRooms;
let alerts: AlertRow[] = [];

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => projects),
    config: vi.fn(async () => ({ hosted_mode: false, signup_mode: "closed" })),
    live: vi.fn(async () => rooms.rooms[0]?.board ?? board([])),
    liveRooms: vi.fn(async () => rooms),
    liveFeed: vi.fn(async () => ({ served_at: "", retention_days: 7, state: "never", rows: [] })),
    liveProjectFeed: vi.fn(async () => ({ served_at: "", retention_days: 7, state: "never", rows: [] })),
    fleet: vi.fn(async () => ({
      agents: [], online: 0, total: 0, by_role: {}, posture: "single-agent", roles: [],
      presence_ttl_seconds: 150, heartbeat_interval_seconds: 50, review_queue: [], clusters: [],
      seats: [], credentials: [], waves: [], profile: null, policy: null, measured: [],
    })),
    myAlerts: vi.fn(async () => ({ unread: alerts.length, alerts })),
  },
}));

let qc: QueryClient;

function renderLive(path = "/live") {
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <Routes>
            <Route path="/live" element={<LiveView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function roomEl(name: string) {
  return within(await screen.findByRole("region", { name: `Room ${name}` }));
}

function stageCell(r: ReturnType<typeof within>, stage: LiveStage) {
  return r.getAllByTestId("room-stage").find((el: HTMLElement) => el.getAttribute("data-stage") === stage)!;
}

function setReducedMotion(on: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: on && query.includes("reduce"), media: query, onchange: null,
      addEventListener: () => {}, removeEventListener: () => {},
      addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
    }),
  });
}

describe("Live rooms (GRPH-2937)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    // Reset here, not at the end of the test that changed it: a failing test must not leak
    // its implementation into the next.
    vi.mocked(api.liveRooms).mockReset().mockImplementation(async () => rooms);
    alerts = [];
    rooms = {
      served_at: "2026-12-25T12:00:10Z", project_id: "core",
      rooms: [
        room("core", "Core", board([agent("a1", [holding("CORE-1", "build")])])),
        room("side", "Side", board([]), "out"),
      ],
    };
  });

  afterEach(() => {
    delete (window as { matchMedia?: unknown }).matchMedia;
    window.localStorage.clear();
  });

  it("never shows the Showing N of M agents bar on the rooms view", async () => {
    rooms.rooms[0] = room("core", "Core",
      board([agent("a1", [holding("CORE-1", "build")])], { truncated: true, online_truncated: true, total_agents: 500 }));
    renderLive();
    await roomEl("Core");
    expect(screen.queryByText(/Showing .* agents/)).not.toBeInTheDocument();
  });

  it("renders two rooms with two projects in the filter, each with seven stages", async () => {
    renderLive();
    const core = await roomEl("Core");
    const side = await roomEl("Side");
    expect(core.getAllByTestId("room-stage")).toHaveLength(7);
    expect(side.getAllByTestId("room-stage")).toHaveLength(7);
    expect(core.getAllByTestId("stage-cell")).toHaveLength(7);
    expect(screen.getAllByTestId("live-room")).toHaveLength(2);
    expect(within(stageCell(core, "build")).getByText("CORE-1")).toBeInTheDocument();
  });

  it("draws unheld tickets with no holder, +N more over the cap, and needs-you for a response_needed block (GRPH-3404)", async () => {
    const u = (id: string, stage: LiveStage, status: string, over = {}) => ({
      id, title: `t ${id}`, status, stage, blocked: false, question_state: null,
      sort_order: 0, number: Number(id.split("-")[1]), kind: "feature", prd: null, line: null, ...over,
    });
    rooms = {
      served_at: "2026-12-25T12:00:10Z", project_id: "core",
      rooms: [{
        ...room("core", "Core", board([agent("a1", [holding("CORE-1", "build")])])),
        unheld: {
          cap: 2,
          tickets: [
            u("CORE-2", "plan", "next"),
            u("CORE-3", "plan", "blocked", { blocked: true, question_state: "response_needed" }),
            u("CORE-1", "build", "in_progress"),
          ],
          totals: { plan: { total: 6, backlog: 1 }, build: { total: 1, backlog: 0 } },
        },
      }],
    };
    renderLive();
    const core = await roomEl("Core");
    const plan = within(stageCell(core, "plan"));
    expect(plan.getByText("CORE-2")).toBeInTheDocument();
    expect(plan.getByText("+3 more")).toBeInTheDocument();
    expect(plan.getAllByTestId("ticket-status").some((e) => e.getAttribute("data-state") === "blocked_needs_you")).toBe(true);
    // CORE-1 is held, so it is drawn once, with its holder.
    expect(core.getAllByText("CORE-1")).toHaveLength(1);
    fireEvent.click(core.getByRole("button", { name: "Core" }));
    const rows = core.getAllByTestId("queue-row");
    expect(rows.find((r) => r.getAttribute("data-ticket") === "CORE-2")!.querySelector("[data-testid=queue-holder]")!.textContent).toBe("");
    expect(core.getByTestId("queue-backlog")).toHaveTextContent("1 in backlog");
  });

  it("shows the ticket total above a stage with no agent working there (GRPH-3517)", async () => {
    const u = (id: string, stage: LiveStage, status: string) => ({
      id, title: `t ${id}`, status, stage, blocked: false, question_state: null,
      sort_order: 0, number: Number(id.split("-")[1]), kind: "feature", prd: null, line: null,
    });
    // Plan has two waiting tickets and no agent working there: the cell counts tickets.
    rooms = {
      served_at: "2026-12-25T12:00:10Z", project_id: "core",
      rooms: [{
        ...room("core", "Core", board([], {
          stages: LIVE_STAGES.map((stage) => ({ stage, agents: 0 })),
        })),
        unheld: {
          cap: 8,
          tickets: [u("CORE-2", "plan", "next"), u("CORE-3", "plan", "next")],
          totals: { plan: { total: 2, backlog: 0 } },
        },
      }],
    };
    renderLive();
    const core = await roomEl("Core");
    const planStrip = core.getAllByTestId("stage-cell").find((c) => c.getAttribute("data-stage") === "plan")!;
    expect(within(planStrip).getByTestId("stage-count")).toHaveTextContent("2");
    const plan = within(stageCell(core, "plan"));
    expect(plan.getByText("CORE-2")).toBeInTheDocument();
    expect(plan.getByText("CORE-3")).toBeInTheDocument();
    fireEvent.click(core.getByRole("button", { name: "Core" }));
    const queue = core.getAllByTestId("room-queue").find((q) => q.getAttribute("data-stage") === "plan")!;
    expect(within(queue).getByTitle("tickets at this stage")).toHaveTextContent("2");
  });

  it("an older server without unheld still renders held tickets (GRPH-3404)", async () => {
    renderLive();
    const core = await roomEl("Core");
    expect(within(stageCell(core, "build")).getByText("CORE-1")).toBeInTheDocument();
  });

  it("a ticket at Review with no reviewer draws a Hand-off reading no one yet; a ticket at Build draws none", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("a1", [holding("CORE-1", "build"), holding("CORE-2", "review", { status: "review" })]),
    ]));
    renderLive();
    const core = await roomEl("Core");
    const review = within(stageCell(core, "review"));
    expect(review.getByTestId("hand-off")).toBeInTheDocument();
    expect(review.getByTestId("hand-off-no-reviewer")).toHaveTextContent("no one yet");
    expect(review.getByTestId("hand-off-builder")).toHaveAttribute("data-vendor", "Anthropic");
    const build = within(stageCell(core, "build"));
    expect(build.getByText("CORE-1")).toBeInTheDocument();
    expect(build.getByTestId("ticket-status")).toBeInTheDocument();
    expect(build.queryByTestId("hand-off")).toBeNull();
  });

  it("a ticket's face is coloured by its issue type, not the holder's model (GRPH-3403)", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("b1", [
        holding("CORE-1", "build", { kind: "fix" }),
        holding("CORE-2", "build", { kind: "feature" }),
        holding("CORE-3", "build", { kind: "chore" }),
      ]),
    ]));
    renderLive();
    const core = await roomEl("Core");
    const build = within(stageCell(core, "build"));
    const faceOf = (id: string) => {
      const chip = build.getAllByTestId("room-ticket").find((el) => el.getAttribute("data-ticket") === id)!;
      return within(chip).getAllByTestId("agent-face")[0];
    };
    expect(faceOf("CORE-1").getAttribute("data-fill")).toBe("issue:bug");
    expect(faceOf("CORE-2").getAttribute("data-fill")).toBe("issue:feature");
    const chore = faceOf("CORE-3");
    expect(within(chore).getByTestId("agent-face-shape")).toHaveAttribute("fill", "var(--color-faint)");
    // The shape still follows the holder's family.
    expect(faceOf("CORE-1").getAttribute("data-shape")).toBe("square");
  });

  it("a ticket at Review hands off from its builder to the agent holding the review claim", async () => {
    // The reviewer's row comes first: the builder is still the holder and the reviewer the
    // far side of the Hand-off, on one chip.
    rooms.rooms[0] = room("core", "Core", board([
      agent("r1", [holding("CORE-2", "review", { status: "review", hold: "review" })],
        { vendor: "openai", model: "gpt-5" }),
      agent("b1", [holding("CORE-2", "review", { status: "review", hold: "build" })]),
    ]));
    renderLive();
    const core = await roomEl("Core");
    const review = within(stageCell(core, "review"));
    expect(review.getAllByTestId("room-ticket")).toHaveLength(1);
    expect(review.getByTestId("hand-off-builder")).toHaveAttribute("title", expect.stringContaining("agent-b1"));
    expect(review.getByTestId("hand-off-reviewer")).toHaveAttribute("title", expect.stringContaining("agent-r1"));
    expect(review.queryByTestId("hand-off-no-reviewer")).toBeNull();
    expect(review.getByTestId("room-ticket")).toHaveAttribute("title", expect.stringContaining("agent-b1"));
  });

  it("a ticket at Review held only by its reviewer draws the builder the item records (GRPH-3119)", async () => {
    // A fleet builder hands off and exits: only the reviewer holds the ticket on the board.
    rooms.rooms[0] = room("core", "Core", board([
      agent("r1", [holding("CORE-2", "review", {
        status: "review", hold: "review",
        builder: { id: "b9", key: "CORE-A9", label: "gone-builder", vendor: "openai", model: "gpt-5" },
      })], { vendor: "anthropic", model: "opus" }),
    ]));
    renderLive();
    const core = await roomEl("Core");
    const review = within(stageCell(core, "review"));
    const builder = review.getByTestId("hand-off-builder");
    expect(builder).toHaveAttribute("data-vendor", "OpenAI");
    expect(builder).toHaveAttribute("title", expect.stringContaining("gone-builder"));
    expect(review.getByTestId("hand-off-reviewer")).toHaveAttribute("title", expect.stringContaining("agent-r1"));
  });

  it("a ticket at Review whose item records no builder still draws the builder undeclared", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("r1", [holding("CORE-2", "review", { status: "review", hold: "review", builder: null })]),
    ]));
    renderLive();
    const core = await roomEl("Core");
    const builder = within(stageCell(core, "review")).getByTestId("hand-off-builder");
    expect(builder).toHaveAttribute("data-vendor", "undeclared");
    expect(builder).toHaveAttribute("title", expect.stringContaining("no builder recorded"));
  });

  it("a builder on the board takes over from the recorded one when the reviewer's row comes first", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("r1", [holding("CORE-2", "review", {
        status: "review", hold: "review",
        builder: { id: "b1", key: "CORE-A1", label: "recorded", vendor: "anthropic", model: "opus" },
      })], { vendor: "openai", model: "gpt-5" }),
      agent("b1", [holding("CORE-2", "review", { status: "review", hold: "build" })]),
    ]));
    renderLive();
    const core = await roomEl("Core");
    const review = within(stageCell(core, "review"));
    expect(review.getAllByTestId("room-ticket")).toHaveLength(1);
    expect(review.getByTestId("room-ticket")).toHaveAttribute("title", expect.stringContaining("agent-b1"));
    expect(review.getByTestId("hand-off-builder")).toHaveAttribute("title", expect.stringContaining("agent-b1"));
  });

  it("counts a stage's tickets, not its agents, and draws the Release stage empty", async () => {
    rooms.rooms[0] = room("core", "Core", board(
      [agent("a1", [holding("CORE-1", "build")]), agent("a2", [holding("CORE-2", "build")])],
      { stages: LIVE_STAGES.map((stage) => ({ stage, agents: stage === "build" ? 9 : 0 })) },
    ));
    renderLive();
    const core = await roomEl("Core");
    const cells = core.getAllByTestId("stage-cell");
    const build = cells.find((c) => c.getAttribute("data-stage") === "build")!;
    const release = cells.find((c) => c.getAttribute("data-stage") === "release")!;
    expect(within(build).getByTestId("stage-count")).toHaveTextContent("2");
    expect(within(release).getByTestId("stage-count")).toHaveTextContent("0");
    expect(within(stageCell(core, "release")).queryAllByTestId("room-ticket")).toHaveLength(0);
    expect(core.getByTestId("room-counts")).toHaveTextContent("2 in flight");
  });

  it("prints the read's done-today count, 0 when it is 0, and not reported from an older server (GRPH-3121)", async () => {
    const day = { since: "2026-12-25T00:00:00+00:00", timezone: "UTC" };
    rooms.rooms = [
      room("core", "Core", board([], { done_today: { count: 4, ...day } })),
      room("side", "Side", board([], { done_today: { count: 0, ...day } }), "out"),
      room("old", "Old", board([]), "out"),
    ];
    renderLive();
    const counts = async (name: string) => (await roomEl(name)).getByTestId("room-counts");
    expect(await counts("Core")).toHaveTextContent("· 4 done today ·");
    expect(within(await counts("Core")).getByTitle("Done since 00:00 UTC")).toBeInTheDocument();
    expect(await counts("Side")).toHaveTextContent("· 0 done today ·");
    expect(await counts("Side")).not.toHaveTextContent("done today not reported");
    expect(await counts("Old")).toHaveTextContent("· done today not reported ·");
    expect(await counts("Old")).toHaveTextContent("held back not reported");
  });

  it("moves a ticket whose stage changed between two polls, travelling only with motion on", async () => {
    setReducedMotion(false);
    renderLive();
    let core = await roomEl("Core");
    expect(within(stageCell(core, "build")).getByText("CORE-1")).toBeInTheDocument();
    rooms = { ...rooms, rooms: [room("core", "Core", board([agent("a1", [holding("CORE-1", "review")])])), rooms.rooms[1]] };
    await act(async () => {
      await qc.invalidateQueries({ queryKey: ["live-rooms"] });
    });
    await waitFor(async () => {
      core = await roomEl("Core");
      const chip = within(stageCell(core, "review")).getByTestId("room-ticket");
      expect(chip).toHaveAttribute("data-travel", "moving");
      expect(chip).toHaveClass("live-travel");
    });
    expect(within(stageCell(core, "build")).queryByText("CORE-1")).not.toBeInTheDocument();
  });

  it("under reduced motion the ticket cuts to its new stage with no transition", async () => {
    setReducedMotion(true);
    renderLive();
    let core = await roomEl("Core");
    expect(screen.getByRole("button", { name: /Pause/ })).toHaveTextContent("Motion is off");
    rooms = { ...rooms, rooms: [room("core", "Core", board([agent("a1", [holding("CORE-1", "review")])])), rooms.rooms[1]] };
    await act(async () => {
      await qc.invalidateQueries({ queryKey: ["live-rooms"] });
    });
    await waitFor(async () => {
      core = await roomEl("Core");
      expect(within(stageCell(core, "review")).getByText("CORE-1")).toBeInTheDocument();
    });
    const chip = within(stageCell(core, "review")).getByTestId("room-ticket");
    expect(chip).not.toHaveAttribute("data-travel");
    expect(chip).not.toHaveClass("live-travel");
  });

  it("the open room lists a stage's tickets in sort_order, then number", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("a1", [holding("CORE-9", "build", { sort_order: 1 })]),
      agent("a2", [holding("CORE-3", "build", { sort_order: 2 })]),
      agent("a3", [holding("CORE-5", "build", { sort_order: 1 })]),
    ]));
    renderLive();
    const core = await roomEl("Core");
    fireEvent.click(core.getByRole("button", { name: "Core" }));
    const queue = core.getAllByTestId("room-queue").find((q) => q.getAttribute("data-stage") === "build")!;
    const ids = within(queue).getAllByTestId("queue-row").map((r) => r.getAttribute("data-ticket"));
    expect(ids).toEqual(["CORE-5", "CORE-9", "CORE-3"]);
    const first = within(queue).getAllByTestId("queue-row")[0];
    expect(within(first).getByTestId("queue-holder")).toHaveTextContent("agent-a3");
    expect(within(first).getByText("working")).toBeInTheDocument();
  });

  it("the open room lists held and unheld tickets together in sort_order, then number (GRPH-3404)", async () => {
    const u = (id: string, sort_order: number) => ({
      id, title: `t ${id}`, status: "next", stage: "build" as const, blocked: false,
      question_state: null, sort_order, number: Number(id.split("-")[1]),
      kind: "feature", prd: null, line: null,
    });
    rooms.rooms[0] = {
      ...room("core", "Core", board([
        agent("a1", [holding("CORE-5", "build", { sort_order: 1 })]),
        agent("a2", [holding("CORE-9", "build", { sort_order: 2 })]),
      ])),
      unheld: {
        cap: 8,
        tickets: [u("CORE-3", 1), u("CORE-7", 2)],
        totals: { build: { total: 4, backlog: 0 } },
      },
    };
    renderLive();
    const core = await roomEl("Core");
    fireEvent.click(core.getByRole("button", { name: "Core" }));
    const queue = core.getAllByTestId("room-queue").find((q) => q.getAttribute("data-stage") === "build")!;
    const ids = within(queue).getAllByTestId("queue-row").map((r) => r.getAttribute("data-ticket"));
    expect(ids).toEqual(["CORE-3", "CORE-5", "CORE-7", "CORE-9"]);
    const holderOf = (id: string) =>
      within(queue).getAllByTestId("queue-row").find((r) => r.getAttribute("data-ticket") === id)!
        .querySelector("[data-testid=queue-holder]")!.textContent;
    expect(holderOf("CORE-3")).toBe("");
    expect(holderOf("CORE-7")).toBe("");
    expect(holderOf("CORE-5")).toBe("agent-a1");
    expect(holderOf("CORE-9")).toBe("agent-a2");
  });

  it("a hidden room's needs-a-person alert still appears in the alerts list", async () => {
    alerts = [{
      id: "al1", kind: "response_needed", project: "side", title: "Pick a schema", question: "",
      body: "", wait: "w1", ticket: null, prd: null, asked_by: null, created_at: null, read: false,
    }];
    renderLive();
    const side = await roomEl("Side");
    fireEvent.click(side.getByRole("button", { name: "Hide Side" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Room Side" })).not.toBeInTheDocument());
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    expect(list.getByText("Needs a person")).toBeInTheDocument();
    expect(list.getByText("Pick a schema")).toBeInTheDocument();
    const chips = within(screen.getByTestId("project-chips"));
    expect(chips.getByRole("button", { name: "Side" })).toHaveAttribute("aria-pressed", "false");
    expect(chips.getByRole("button", { name: "Show all" })).toBeInTheDocument();
  });

  it("an alert outside the filter has no row; its needs-a-person ones count in the outside badge (GRPH-2940)", async () => {
    const mk = (id: string, project: string, kind: AlertRow["kind"], title: string): AlertRow => ({
      id, kind, project, title, question: "", body: "", wait: null, ticket: null, prd: null,
      asked_by: null, created_at: null, read: false,
    });
    alerts = [
      mk("in1", "core", "drain_stuck", "core drain is stuck"),
      mk("out1", "far", "response_needed", "Far asks a question"),
      mk("out2", "far", "response_needed", "Far asks another"),
      mk("out3", "far", "drain_stuck", "far drain is stuck"),
    ];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    expect(list.getAllByTestId("live-alert").map((li) => li.getAttribute("data-project"))).toEqual(["core"]);
    expect(list.queryByText(/Far asks/)).not.toBeInTheDocument();
    expect(list.queryByText("far drain is stuck")).not.toBeInTheDocument();
    // Only the two that need a person count; the stuck drain outside the filter does not.
    expect(list.getByTestId("alerts-outside-filter")).toHaveTextContent("2 need a person outside the filter");
  });

  it("with only outside alerts the list still shows the badge and says none are in the filter", async () => {
    alerts = [{
      id: "o1", kind: "response_needed", project: "far", title: "Far asks", question: "", body: "",
      wait: null, ticket: null, prd: null, asked_by: null, created_at: null, read: false,
    }];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    expect(list.getByTestId("alerts-outside-filter")).toHaveTextContent("1 needs a person outside the filter");
    expect(list.getByText("None in the filter.")).toBeInTheDocument();
    expect(list.queryAllByTestId("live-alert")).toHaveLength(0);
  });

  it("choosing one project and linked hides rooms outside that set", async () => {
    vi.mocked(api.liveRooms).mockImplementation(async (id: string) => ({
      served_at: "", project_id: id,
      rooms: id === "core"
        ? [room("core", "Core", board([])), room("side", "Side", board([]), "out")]
        : [room("side", "Side", board([]))],
    }));
    renderLive();
    await roomEl("Core");
    await roomEl("Side");
    fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "side" } });
    await waitFor(() => expect(screen.queryByRole("region", { name: "Room Core" })).not.toBeInTheDocument());
    expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project"))).toEqual(["side"]);
  });

  it("groups by PRD with a maintenance line for tickets with no PRD", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("a1", [holding("CORE-1", "build", { prd: "CORE-P1" })]),
      agent("a2", [holding("CORE-2", "plan", { kind: "fix" })]),
    ]));
    renderLive("/live?view=prd");
    const core = await roomEl("Core");
    const groups = core.getAllByTestId("room-prd").map((g) => g.getAttribute("data-prd"));
    expect(groups).toEqual(["CORE-P1", "Maintenance line"]);
  });

  it("the agent board view renders an agent's tool calls and holdings from the existing Live read", async () => {
    rooms.rooms[0] = room("core", "Core", board([agent("a1", [holding("CORE-1", "build")], {
      call_state: "active", calls_in_window: 3,
      last_call: { tool: "search_code", target: "lease", at: "2026-12-25T12:00:00Z", ok: true },
    })]));
    renderLive();
    await roomEl("Core");
    fireEvent.click(screen.getByRole("tab", { name: "Agent board" }));
    const agents = within(await screen.findByLabelText("Agent board"));
    expect(agents.getByText("search_code")).toBeInTheDocument();
    expect(agents.getAllByText("CORE-1").length).toBeGreaterThan(0);
  });

  it("the planner strip renders a held ticket with its reason, and not reported when the drain sent none", async () => {
    rooms.rooms[0] = room("core", "Core", board([], {
      held: [
        { drain: "wave-a", prd_id: "CORE-P1", reported: true, posted_at: null,
          items: [{ item: "CORE-4", kind: "contention", detail: "shares api.ts with CORE-2" }] },
        { drain: "wave-b", prd_id: null, reported: false, items: null, posted_at: null },
      ],
    }));
    renderLive();
    const strip = within(await screen.findByRole("region", { name: "Planner strip" }));
    fireEvent.click(strip.getByRole("button", { name: "Planner detail" }));
    expect(strip.getByText(/shares api.ts with CORE-2/)).toBeInTheDocument();
    expect(strip.getByText("CORE-4")).toBeInTheDocument();
    expect(strip.getByText(/not reported/)).toBeInTheDocument();
    const counts = (await roomEl("Core")).getByTestId("room-counts");
    const line = counts.textContent?.replace(/\s+/g, " ") ?? "";
    expect(line).toContain("1 held back");
    expect(line).not.toMatch(/1 held(?! back)/);
  });
  it("the planner strip says held once, and repeats no kind of held (GRPH-3406)", async () => {
    rooms.rooms[0] = room("core", "Core", board([], {
      held: [
        { drain: "w", prd_id: null, reported: true, posted_at: null, items: [
          { item: "CORE-5", kind: "held", detail: "held: none of its touchpoints is here" },
          { item: "CORE-6", kind: "held", detail: "no touchpoints" },
          { item: "CORE-7", kind: "not_offered", detail: "held: gone" },
          { item: "CORE-8", kind: "held", detail: "" },
        ] },
      ],
    }));
    renderLive();
    const strip = within(await screen.findByRole("region", { name: "Planner strip" }));
    fireEvent.click(strip.getByRole("button", { name: "Planner detail" }));
    const rows = (await screen.findAllByTestId("planner-held")).map((r) => r.textContent ?? "");
    const row = (id: string) => rows.find((t) => t.includes(id)) ?? "";
    expect(row("CORE-5")).toContain("CORE-5 held: none of its touchpoints is here");
    expect(row("CORE-5").match(/held/gi)).toHaveLength(1);
    expect(row("CORE-6")).toContain("CORE-6 held: no touchpoints");
    expect(row("CORE-6").match(/held/gi)).toHaveLength(1);
    expect(row("CORE-7")).toContain("held: gone (not_offered)");
    expect(row("CORE-8")).toContain("CORE-8 held");
    expect(row("CORE-8").match(/held/gi)).toHaveLength(1);
  });
  it("All projects draws each readable project's own room once, from one rooms read per project", async () => {
    vi.mocked(api.liveRooms).mockImplementation(async (id: string) => ({
      served_at: "", project_id: id,
      rooms: id === "core"
        ? [room("core", "Core", board([])), room("side", "Side", board([]), "out")]
        : [room("side", "Side", board([])), room("core", "Core", board([]), "in")],
    }));
    renderLive();
    await roomEl("Core");
    fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "__all__" } });
    await waitFor(() => expect(vi.mocked(api.liveRooms).mock.calls.map((c) => c[0])).toContain("side"));
    await waitFor(() => expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project")))
      .toEqual(["core", "side"]));
    const core = await roomEl("Core");
    const side = await roomEl("Side");
    expect(core.getByTestId("room-linked-to")).toHaveTextContent("Linked to SIDE");
    expect(side.getByTestId("room-linked-from")).toHaveTextContent("Linked from CORE");
    fireEvent.click(core.getByRole("button", { name: "SIDE" }));
    expect(screen.getByLabelText("Project filter")).toHaveValue("__all__");
    expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project"))).toEqual(["side"]);
  });

  const alert = (over: Partial<AlertRow>): AlertRow => ({
    id: "al", kind: "response_needed", project: "core", title: "t", question: "", body: "",
    wait: null, ticket: null, prd: null, asked_by: null, created_at: null, read: false, ...over,
  });

  it("a blocked ticket needs you only on response_needed; checking is handled, anything else is plainly blocked", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("a1", [holding("CORE-1", "build", { status: "blocked", blocked: true, question_state: "response_needed" })]),
      agent("a2", [holding("CORE-2", "build", { status: "blocked", blocked: true, question_state: "checking" })]),
      // A dependency wait: status still in_progress, a blocker recorded, nobody asked.
      agent("a3", [holding("CORE-3", "build", { status: "in_progress", blocked: true, question_state: null })]),
      // A gate wait: status blocked, and an old server that sends no question_state at all.
      agent("a4", [holding("CORE-4", "build", { status: "blocked", blocked: true })]),
    ]));
    renderLive();
    const core = await roomEl("Core");
    fireEvent.click(core.getByRole("button", { name: "Core" }));
    const queue = core.getAllByTestId("room-queue").find((q) => q.getAttribute("data-stage") === "build")!;
    const states = Object.fromEntries(within(queue).getAllByTestId("queue-row").map((r) => [
      r.getAttribute("data-ticket"),
      within(r).getByTestId("ticket-status").getAttribute("data-state"),
    ]));
    expect(states).toEqual({
      "CORE-1": "blocked_needs_you", "CORE-2": "blocked_unstick", "CORE-3": "blocked", "CORE-4": "blocked",
    });
    // Only the one a person must answer says so, and only it carries the pulsing ring.
    expect(within(queue).getAllByText("blocked (needs you)")).toHaveLength(1);
    expect(within(queue).getAllByTestId("ticket-status-ring")).toHaveLength(1);
    expect(within(queue).getAllByText("blocked")).toHaveLength(2);
  });

  it("names each notice by its own kind and calls no alert row handled (GRPH-2941 groups)", async () => {
    alerts = [
      alert({ id: "a1", kind: "drain_stuck", title: "drain wave-a is stuck" }),
      alert({ id: "a2", kind: "watcher_refused", title: "watcher refused to start" }),
      alert({ id: "a3", kind: "response_needed", title: "Pick a schema" }),
    ];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const words = list.getAllByTestId("live-alert").map((li) => [li.getAttribute("data-kind"), li.textContent]);
    // The one a person must answer sits under Needs a person; the rest are notices under their
    // own word. The alerts read cannot say an unstick seat is live, so no alert is handled.
    expect(words).toEqual([
      ["response_needed", expect.stringMatching(/^Core.*Pick a schema/)],
      ["drain_stuck", expect.stringMatching(/^Drain stuck Core drain wave-a is stuck$/)],
      ["watcher_refused", expect.stringMatching(/^Watcher refused Core watcher refused to start$/)],
    ]);
    const person = within(list.getByRole("region", { name: "Needs a person" }));
    expect(person.getAllByTestId("live-alert").map((li) => li.getAttribute("data-kind"))).toEqual(["response_needed"]);
    const handled = within(list.getByRole("region", { name: "Being handled" }));
    expect(handled.queryAllByTestId("live-alert")).toHaveLength(0);
    expect(list.getAllByTestId("live-alert").some((li) => /handled/i.test(li.textContent ?? ""))).toBe(false);
  });

  const selfRooms = (id: string): LiveRooms => ({
    served_at: "", project_id: id,
    rooms: [room(id, id === "core" ? "Core" : "Side", board([]))],
  });

  async function chooseAllProjects() {
    renderLive();
    await roomEl("Core");
    vi.mocked(api.liveRooms).mockClear();
    fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "__all__" } });
  }

  it("All projects: when every read fails, Retry retries each project and never an undefined one", async () => {
    renderLive();
    await roomEl("Core");
    vi.mocked(api.liveRooms).mockImplementation(async () => {
      throw new Error("boom");
    });
    // The page keeps the last good read, so drop the single-room cache to start with none.
    qc.removeQueries({ queryKey: ["live-rooms"] });
    fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "__all__" } });
    expect(await screen.findByText("The live rooms could not be loaded: Core, Side.")).toBeInTheDocument();
    vi.mocked(api.liveRooms).mockClear();
    vi.mocked(api.liveRooms).mockImplementation(async (id: string) => selfRooms(id));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getAllByTestId("live-room")).toHaveLength(2));
    const asked = vi.mocked(api.liveRooms).mock.calls.map((c) => c[0]);
    expect([...asked].sort()).toEqual(["core", "side"]);
  });

  it("All projects: a project whose read fails is named, the rest still render, and Retry asks only for it", async () => {
    vi.mocked(api.liveRooms).mockImplementation(async (id: string) => {
      if (id === "side") throw new Error("boom");
      return id === "core" && !screen.queryByLabelText("Project filter") ? rooms : selfRooms(id);
    });
    await chooseAllProjects();
    const failed = await screen.findByTestId("rooms-failed");
    expect(failed).toHaveTextContent("Could not load: Side.");
    expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project"))).toEqual(["core"]);
    vi.mocked(api.liveRooms).mockClear();
    vi.mocked(api.liveRooms).mockImplementation(async (id: string) => selfRooms(id));
    fireEvent.click(within(failed).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getAllByTestId("live-room")).toHaveLength(2));
    expect(screen.queryByTestId("rooms-failed")).not.toBeInTheDocument();
    expect(vi.mocked(api.liveRooms).mock.calls.map((c) => c[0])).toEqual(["side"]);
  });

  it("Pause stops every poll the page owns, and Resume starts them again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderLive();
      await roomEl("Core");
      const polled = [api.live, api.liveRooms, api.myAlerts, api.fleet].map((f) => vi.mocked(f));
      // Unpaused, the reads repeat: this is what Pause has to stop.
      polled.forEach((f) => f.mockClear());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000);
      });
      expect(polled.map((f) => f.mock.calls.length > 0)).toEqual([true, true, true, true]);

      fireEvent.click(screen.getByRole("button", { name: /Pause/ }));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000);
      });
      polled.forEach((f) => f.mockClear());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(300_000);
      });
      expect(polled.map((f) => f.mock.calls.length)).toEqual([0, 0, 0, 0]);

      fireEvent.click(screen.getByRole("button", { name: /Resume/ }));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000);
      });
      expect(polled.map((f) => f.mock.calls.length > 0)).toEqual([true, true, true, true]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("after three missed polls everything in the room stops (GRPH-3520)", async () => {
    setReducedMotion(false);
    rooms.rooms[0] = room("core", "Core", board(
      [agent("a1", [holding("CORE-1", "build")])],
      { stages: LIVE_STAGES.map((stage) => ({ stage, agents: stage === "build" ? 1 : 0 })) },
    ));
    renderLive();
    const core0 = await roomEl("Core");
    expect(core0.getByTestId("walkway-dashes")).not.toHaveClass("live-stopped");
    expect(core0.getByTestId("station-bar")).not.toHaveClass("live-stopped");
    vi.mocked(api.liveRooms).mockImplementation(async () => {
      throw new Error("down");
    });
    const poll = () => act(async () => { await qc.refetchQueries({ queryKey: ["live-rooms"] }); });
    await poll();
    await poll();
    expect(screen.getByRole("region", { name: "Room Core" })).not.toHaveClass("live-stopped");
    await poll();
    await screen.findByTestId("rooms-not-updating");
    const core = await roomEl("Core");
    expect(screen.getByRole("region", { name: "Room Core" })).toHaveClass("live-stopped");
    expect(core.getByTestId("walkway-dashes")).toHaveClass("live-stopped");
    expect(core.getByTestId("station-bar")).toHaveClass("live-stopped");
  });

  it("after three failed polls shows Not updating with the last read's time and keeps the rooms; a good read removes it (GRPH-2939)", async () => {
    renderLive();
    await roomEl("Core");
    expect(screen.queryByTestId("rooms-not-updating")).toBeNull();
    vi.mocked(api.liveRooms).mockImplementation(async () => {
      throw new Error("down");
    });
    const poll = () => act(async () => { await qc.refetchQueries({ queryKey: ["live-rooms"] }); });
    await poll();
    await poll();
    expect(screen.queryByTestId("rooms-not-updating")).toBeNull();
    await poll();
    const notice = await screen.findByTestId("rooms-not-updating");
    expect(notice).toHaveTextContent("Not updating");
    expect(notice).toHaveTextContent(/last read/);
    expect(screen.getAllByTestId("live-room").length).toBeGreaterThan(0);
    vi.mocked(api.liveRooms).mockImplementation(async () => rooms);
    await poll();
    await waitFor(() => expect(screen.queryByTestId("rooms-not-updating")).toBeNull());
  });

  describe("All projects: missed polls are counted per project (GRPH-2939)", () => {
    const names: Record<string, string> = { core: "Core", side: "Side", third: "Third" };
    const roomsOf = (id: string): LiveRooms => ({
      served_at: "", project_id: id, rooms: [room(id, names[id], board([]))],
    });
    const poll = () => act(async () => { await qc.refetchQueries({ queryKey: ["live-rooms"] }); });

    beforeEach(() => {
      projects.push({ ...base, id: "third", tag: "THIRD", name: "Third", accent: "#ff9f6b" });
      vi.mocked(api.liveRooms).mockImplementation(async (id: string) => roomsOf(id));
    });
    afterEach(() => {
      projects.splice(2);
    });

    async function allProjects() {
      renderLive();
      await roomEl("Core");
      fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "__all__" } });
      await waitFor(() => expect(screen.getAllByTestId("live-room")).toHaveLength(3));
    }

    it("three projects failing one poll is one missed poll, not three: no notice until the third", async () => {
      await allProjects();
      vi.mocked(api.liveRooms).mockImplementation(async () => {
        throw new Error("down");
      });
      await poll();
      expect(screen.queryByTestId("rooms-not-updating")).toBeNull();
      await poll();
      expect(screen.queryByTestId("rooms-not-updating")).toBeNull();
      await poll();
      expect(await screen.findByTestId("rooms-not-updating")).toHaveTextContent("Not updating");
      expect(screen.getAllByTestId("live-room")).toHaveLength(3);
    });

    it("a project that keeps failing shows the notice even while the others read fine", async () => {
      await allProjects();
      vi.mocked(api.liveRooms).mockImplementation(async (id: string) => {
        if (id === "side") throw new Error("down");
        return roomsOf(id);
      });
      await poll();
      await poll();
      expect(screen.queryByTestId("rooms-not-updating")).toBeNull();
      await poll();
      const notice = await screen.findByTestId("rooms-not-updating");
      expect(notice).toHaveTextContent("Side");
      expect(notice).not.toHaveTextContent("Core");
      vi.mocked(api.liveRooms).mockImplementation(async (id: string) => roomsOf(id));
      await poll();
      await waitFor(() => expect(screen.queryByTestId("rooms-not-updating")).toBeNull());
    });
  });
  describe("Room cards (GRPH-3518)", () => {
    it("shows the tag and linked projects, and a needs-you border and badge only when a ticket needs a person", async () => {
      rooms.rooms = [
        room("core", "Core", board([
          agent("a1", [holding("CORE-1", "build", { status: "blocked", blocked: true })]),
        ])),
        room("side", "Side", board([
          agent("a2", [holding("SIDE-1", "build", {
            status: "blocked", blocked: true, question_state: "response_needed",
          })]),
        ]), "out"),
      ];
      renderLive();
      const core = await roomEl("Core");
      const side = await roomEl("Side");
      const coreCard = screen.getByRole("region", { name: "Room Core" });
      const sideCard = screen.getByRole("region", { name: "Room Side" });
      expect(core.getByTestId("room-tag")).toHaveTextContent("CORE");
      expect(core.getByTestId("room-links")).toHaveTextContent("Linked to SIDE");
      expect(core.getByTestId("room-linked-to").className).toContain("text-st-next");
      expect(core.getByTestId("room-counts").className).not.toContain("font-mono");
      expect(coreCard.querySelector("header")?.className).toContain("border-b");
      expect(core.getByTestId("stage-row").className).toContain("border-b");
      // A ticket that is stopped waiting on another ticket needs no person.
      expect(coreCard.className).not.toContain("border-st-needs_you");
      expect(core.queryByTestId("room-needs-you")).toBeNull();
      expect(sideCard.className).toContain("border-st-needs_you");
      expect(side.getByTestId("room-needs-you")).toHaveTextContent("1 needs you");
    });

    it("switches one room to PRDs and leaves the others by stage", async () => {
      rooms.rooms = [
        room("core", "Core", board([
          agent("a1", [holding("CORE-1", "build", { prd: "CORE-P1" })]),
        ])),
        room("side", "Side", board([
          agent("a2", [holding("SIDE-1", "build", { prd: "SIDE-P1" })]),
        ]), "out"),
      ];
      renderLive();
      const core = await roomEl("Core");
      const side = await roomEl("Side");
      fireEvent.click(core.getByRole("button", { name: "PRDs and maintenance" }));
      expect(core.getAllByTestId("room-prd").map((g) => g.getAttribute("data-prd"))).toEqual(["CORE-P1"]);
      expect(core.getByRole("button", { name: "PRDs and maintenance" })).toHaveAttribute("aria-pressed", "true");
      expect(side.queryByTestId("room-prd")).toBeNull();
      expect(side.getByRole("button", { name: "By stage" })).toHaveAttribute("aria-pressed", "true");
      fireEvent.click(side.getByRole("button", { name: "PRDs and maintenance" }));
      expect(side.getAllByTestId("room-prd").map((g) => g.getAttribute("data-prd"))).toEqual(["SIDE-P1"]);
      expect(core.getAllByTestId("room-prd").map((g) => g.getAttribute("data-prd"))).toEqual(["CORE-P1"]);
    });

    it("view=prd in the address opens Rooms with every room set to PRDs", async () => {
      rooms.rooms = [
        room("core", "Core", board([
          agent("a1", [holding("CORE-1", "build", { prd: "CORE-P1" })]),
        ])),
        room("side", "Side", board([
          agent("a2", [holding("SIDE-1", "build", { prd: "SIDE-P1" })]),
        ]), "out"),
      ];
      renderLive("/live?view=prd");
      const core = await roomEl("Core");
      const side = await roomEl("Side");
      expect(screen.getByRole("tab", { name: "Rooms" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByRole("tab", { name: "Agent board" })).toHaveAttribute("aria-selected", "false");
      expect(core.getByRole("button", { name: "PRDs and maintenance" })).toHaveAttribute("aria-pressed", "true");
      expect(side.getByRole("button", { name: "PRDs and maintenance" })).toHaveAttribute("aria-pressed", "true");
      expect(core.getAllByTestId("room-prd").map((g) => g.getAttribute("data-prd"))).toEqual(["CORE-P1"]);
      expect(side.getAllByTestId("room-prd").map((g) => g.getAttribute("data-prd"))).toEqual(["SIDE-P1"]);
    });

    it("a collapsed room keeps its header and stage row and renders nothing below them", async () => {
      rooms.rooms[0] = room("core", "Core", board([
        agent("a1", [holding("CORE-1", "build")]),
      ]));
      renderLive();
      const core = await roomEl("Core");
      expect(core.getAllByTestId("stage-cell")).toHaveLength(7);
      expect(core.queryAllByTestId("room-ticket").length).toBeGreaterThan(0);
      const collapse = core.getByRole("button", { name: "Collapse" });
      expect(collapse).toHaveAttribute("aria-expanded", "true");
      fireEvent.click(collapse);
      expect(core.getByRole("button", { name: "Expand" })).toHaveAttribute("aria-expanded", "false");
      expect(core.getByRole("button", { name: "Core" })).toBeInTheDocument();
      expect(core.getByTestId("room-counts")).toBeInTheDocument();
      expect(core.getAllByTestId("stage-cell")).toHaveLength(7);
      expect(core.queryAllByTestId("room-ticket")).toHaveLength(0);
      expect(core.queryAllByTestId("room-stage")).toHaveLength(0);
    });

    it("clicking a project name opens that room alone with its queues, and All rooms brings the rest back", async () => {
      renderLive();
      const core = await roomEl("Core");
      await roomEl("Side");
      fireEvent.click(core.getByRole("button", { name: "Core" }));
      await waitFor(() => expect(screen.getAllByTestId("live-room")).toHaveLength(1));
      expect(screen.getAllByTestId("live-room")[0]).toHaveAttribute("data-project", "core");
      const solo = await roomEl("Core");
      expect(solo.getAllByTestId("room-queue")).toHaveLength(7);
      fireEvent.click(screen.getByRole("button", { name: "All rooms" }));
      await waitFor(() => expect(screen.getAllByTestId("live-room")).toHaveLength(2));
      expect(screen.queryByRole("button", { name: "All rooms" })).not.toBeInTheDocument();
      expect((await roomEl("Core")).queryByTestId("room-queue")).toBeNull();
    });
  });

  describe("Bot theme on Live", () => {
    beforeEach(() => window.localStorage.clear());
    afterEach(() => window.localStorage.clear());

    const shapes = (el: HTMLElement) =>
      within(el).getAllByTestId("agent-face").map((f) => f.getAttribute("data-shape"));

    it("the header button opens and closes the panel; a vendor's new shape and Reset reach the room faces", async () => {
      rooms.rooms[0] = room("core", "Core", board([
        agent("r1", [holding("CORE-2", "review", { status: "review", hold: "review" })],
          { vendor: "openai", model: "gpt-5" }),
        agent("b1", [holding("CORE-2", "review", { status: "review", hold: "build" })]),
      ]));
      renderLive();
      const core0 = await roomEl("Core");
      const core = () => core0;
      const review = stageCell(core0, "review");
      // Default: Anthropic square (chip + builder), OpenAI circle (reviewer).
      expect(shapes(review)).toEqual(["square", "square", "circle"]);

      const btn = screen.getByRole("button", { name: "Bot theme" });
      expect(btn).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByTestId("bot-theme-panel")).toBeNull();
      fireEvent.click(btn);
      expect(btn).toHaveAttribute("aria-expanded", "true");
      fireEvent.change(screen.getByLabelText("Anthropic shape"), { target: { value: "star" } });
      fireEvent.change(screen.getByLabelText("OpenAI shape"), { target: { value: "diamond" } });
      await waitFor(() => expect(shapes(stageCell(core(), "review"))).toEqual(["star", "star", "diamond"]));

      fireEvent.click(screen.getByRole("button", { name: "Reset" }));
      await waitFor(() => expect(shapes(stageCell(core(), "review"))).toEqual(["square", "square", "circle"]));

      fireEvent.click(btn);
      expect(btn).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByTestId("bot-theme-panel")).toBeNull();
    });
  });
});
