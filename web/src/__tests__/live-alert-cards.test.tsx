// GRPH-3523 (PRD GRPH-P164 "Alert cards"): alert cards with question, reason, Triage and room.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveView } from "@/features/live/LiveView";
import { ProjectProvider } from "@/features/ProjectContext";
import { PERSON_LIMIT } from "@/features/live/AlertsList";
import type { AlertRow, LiveAgent, LiveBoard, LiveRoom, LiveRooms, LiveStage } from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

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
let hosted = false;

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => projects),
    config: vi.fn(async () => ({ hosted_mode: hosted, signup_mode: "closed" })),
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
    chatStream: vi.fn(async () => undefined),
  },
}));

function renderLive(path = "/live") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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

function alert(over: Partial<AlertRow> = {}): AlertRow {
  return {
    id: "al1", kind: "response_needed", project: "core", project_tag: "CORE",
    title: "Which schema?", question: "Which schema?",
    body: "spec.choice · spec-1 could not clear it: the choice is yours",
    wait: "CORE-W1", ticket: "CORE-1", prd: "CORE-P1", asked_by: "spec-1",
    stage: "spec", recommendation: null, created_at: null, read: false, ...over,
  };
}

beforeEach(() => {
  hosted = false;
  alerts = [alert()];
  rooms = {
    served_at: "2026-12-25T12:00:10Z", project_id: "core",
    rooms: [
      room("core", "Core", board([agent("a1", [holding("CORE-1", "spec")])])),
      room("side", "Side", board([]), "out"),
    ],
  };
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    configurable: true,
    writable: true,
    value: vi.fn(),
  });
});

afterEach(() => {
  delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  window.localStorage.clear();
  vi.useRealTimers();
});

describe("Alert cards (GRPH-3523)", () => {
  it("a person's alert renders project, stage, asker, question, reason and a Triage link", async () => {
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const person = within(list.getByRole("region", { name: "Needs a person" }));
    const card = person.getByTestId("alert-card");
    expect(card).toHaveTextContent("Core");
    expect(card).toHaveTextContent("Spec");
    expect(card.className).toContain("bg-st-needs_you/");
    expect(within(card).getByTestId("alert-card-stage").className).not.toContain("uppercase");
    expect(within(card).getByTestId("alert-show-room").className).toContain("underline");
    expect(within(card).getByTestId("alert-show-room").className).not.toContain("decoration-dotted");
    expect(card).toHaveTextContent("raised by spec-1");
    expect(card).toHaveTextContent("Which schema?");
    expect(card).toHaveTextContent("spec.choice · spec-1 could not clear it: the choice is yours");
    expect(within(card).getByRole("link", { name: "Answer in Triage" })).toHaveAttribute(
      "href",
      "/triage?item=CORE-W1",
    );
  });

  it("the Triage link opens the alert's own project in hosted mode", async () => {
    hosted = true;
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const link = within(list.getByTestId("alert-card")).getByRole("link", { name: "Answer in Triage" });
    await waitFor(() => expect(link).toHaveAttribute("href", "/p/CORE/triage?item=CORE-W1"));
  });

  it("two questions blocking one ticket link to their own waits and show the same ticket", async () => {
    alerts = [
      alert({ question: "Which store?" }),
      alert({ id: "al2", wait: "CORE-W2", question: "Which region?" }),
    ];
    renderLive();
    await screen.findByText("Which region?");
    const ticket = await screen.findByTestId("room-ticket");
    expect(ticket).toHaveAttribute("data-ticket", "CORE-1");
    for (const [question, wait] of [["Which store?", "CORE-W1"], ["Which region?", "CORE-W2"]]) {
      const card = within(screen.getByText(question).closest("article")!);
      expect(card.getByRole("link", { name: "Answer in Triage" })).toHaveAttribute("href", `/triage?item=${wait}`);
      fireEvent.click(card.getByRole("button", { name: "Show room" }));
      expect(ticket).toHaveAttribute("data-marked", "true");
    }
  });

  it("falls back to the ticket for Triage when the alert has no wait ID", async () => {
    alerts = [alert({ wait: null })];
    renderLive();
    const card = within(await screen.findByTestId("alert-card"));
    expect(card.getByRole("link", { name: "Answer in Triage" })).toHaveAttribute("href", "/triage?item=CORE-1");
  });

  it("an alert with a recommended answer shows it as text and has no control that accepts it", async () => {
    alerts = [alert({
      recommendation: { text: "Use the SQLite store.", reason: "It is already configured.", source: "asker" },
    })];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const card = list.getByTestId("alert-card");
    const rec = within(card).getByTestId("alert-recommendation");
    expect(rec).toHaveTextContent("Use the SQLite store.");
    expect(within(rec).queryAllByRole("button")).toHaveLength(0);
    expect(within(card).queryByRole("button", { name: /accept/i })).toBeNull();
    expect(within(card).queryByRole("link", { name: /accept/i })).toBeNull();
    expect(within(card).queryByRole("button", { name: /accept the/i })).toBeNull();
  });

  it("Show room brings the ticket's room into view, shows it first when hidden, and marks the ticket for a moment", async () => {
    renderLive();
    await screen.findByRole("region", { name: "Room Core" });
    fireEvent.click(screen.getByRole("button", { name: "Hide Core" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Room Core" })).not.toBeInTheDocument());
    const list = within(screen.getByRole("region", { name: "Alerts" }));
    fireEvent.click(within(list.getByTestId("alert-card")).getByRole("button", { name: "Show room" }));
    const core = await screen.findByRole("region", { name: "Room Core" });
    const ticket = await waitFor(() => within(core).getByTestId("room-ticket"));
    expect(ticket).toHaveAttribute("data-marked", "true");
    expect(ticket.className).toContain("live-ticket-marked");
    expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
    await waitFor(() => expect(ticket).not.toHaveAttribute("data-marked"), { timeout: 3500 });
    expect(ticket.className).not.toContain("live-ticket-marked");
  });

  it("Show room expands a collapsed room and marks its ticket on each request", async () => {
    renderLive();
    const core = within(await screen.findByRole("region", { name: "Room Core" }));
    const show = within(await screen.findByTestId("alert-card")).getByRole("button", { name: "Show room" });
    for (let request = 1; request <= 2; request++) {
      fireEvent.click(core.getByRole("button", { name: "Collapse" }));
      expect(core.queryByTestId("room-ticket")).toBeNull();
      fireEvent.click(show);
      expect(core.getByRole("button", { name: "Collapse" })).toHaveAttribute("aria-expanded", "true");
      expect(core.getByTestId("room-ticket")).toHaveAttribute("data-marked", "true");
      expect(Element.prototype.scrollIntoView).toHaveBeenCalledTimes(request);
    }
  });

  it("an alert with no ticket renders no Show room", async () => {
    alerts = [alert({ ticket: null, wait: "CORE-W1" })];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const card = list.getByTestId("alert-card");
    expect(within(card).queryByRole("button", { name: "Show room" })).toBeNull();
    expect(within(card).getByRole("link", { name: "Answer in Triage" })).toHaveAttribute(
      "href",
      "/triage?item=CORE-W1",
    );
  });

  it("an alert being handled is an unstick-colour card naming the agent and offering no Answer in Triage", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("u1", [holding("CORE-2", "build", {
        status: "blocked", blocked: true, question_state: "checking",
      })], { label: "unstick-1" }),
    ]));
    alerts = [];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const handled = within(list.getByRole("region", { name: "Being handled" }));
    const card = handled.getByTestId("alert-card");
    expect(card).toHaveAttribute("data-variant", "handled");
    expect(card.className).toContain("border-st-unstick");
    expect(card.className).toContain("bg-st-unstick/");
    expect(within(card).getByTestId("alert-card-stage")).toHaveTextContent("Build");
    expect(within(card).getByTestId("alert-card-stage").className).not.toContain("uppercase");
    // The holder is the handler. WEB-202 records no builder, so the asker is unknown.
    expect(within(card).getByTestId("alert-card-asker")).toHaveTextContent("raised by not reported");
    expect(within(card).getByTestId("alert-card-asker")).not.toHaveTextContent("unstick-1");
    const working = within(card).getByTestId("alert-handled");
    expect(working).toHaveTextContent("unstick-1 is working this.");
    expect(working).toHaveTextContent("Nothing for you to do yet.");
    expect(working).not.toHaveTextContent("An agent");
    expect(within(working).getByTestId("agent-face")).toHaveAttribute("data-variant", "unstick");
    expect(within(card).getByTestId("alert-show-room").className).not.toContain("decoration-dotted");
    expect(within(card).queryByRole("link", { name: "Answer in Triage" })).toBeNull();
  });

  it("a handled card names the recorded builder as the asker and the holder as the handler", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("u1", [holding("CORE-2", "build", {
        status: "blocked", blocked: true, question_state: "checking",
        builder: { id: "b3", key: "B3", label: "builder-3", vendor: "anthropic", model: "opus" },
      })], { label: "unstick-1" }),
    ]));
    alerts = [];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const card = within(list.getByRole("region", { name: "Being handled" })).getByTestId("alert-card");
    expect(within(card).getByTestId("alert-card-asker")).toHaveTextContent("raised by builder-3");
    expect(within(card).getByTestId("alert-handled")).toHaveTextContent("unstick-1 is working this.");
  });

  it("an unheld blocked ticket with question_state checking is not being handled", async () => {
    alerts = [];
    rooms.rooms[0] = {
      ...room("core", "Core", board([])),
      unheld: {
        cap: 20,
        totals: { spec: { total: 1, backlog: 0 } },
        tickets: [{
          id: "CORE-2", title: "No holder", stage: "spec", status: "blocked", blocked: true,
          question_state: "checking", sort_order: 0, number: 2, kind: "feature", prd: null, line: null,
        }],
      },
    };
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    expect(list.queryByTestId("alert-handled")).toBeNull();
    expect(list.queryByText(/An agent is working this/)).toBeNull();
    expect(list.queryByText("No holder")).toBeNull();
    expect(list.getByTestId("alerts-counts")).toHaveTextContent("0 need you · 0 being handled");
  });

  it("a checking ticket whose holder has no name is not being handled", async () => {
    alerts = [];
    rooms.rooms[0] = room("core", "Core", board([
      agent("u1", [holding("CORE-2", "build", {
        status: "blocked", blocked: true, question_state: "checking",
      })], { label: "   " }),
    ]));
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    expect(list.queryByTestId("alert-handled")).toBeNull();
    expect(list.getByTestId("alerts-counts")).toHaveTextContent("0 need you · 0 being handled");
  });

  it("with eight alerts that need a person, five cards and Show all 8 render, and the heading counts both groups", async () => {
    rooms.rooms[0] = room("core", "Core", board([
      agent("u1", [holding("CORE-9", "build", {
        status: "blocked", blocked: true, question_state: "checking",
      })], { label: "unstick-1" }),
    ]));
    alerts = Array.from({ length: 8 }, (_, i) => alert({
      id: `al${i + 1}`, ticket: `CORE-${i + 1}`, wait: `CORE-W${i + 1}`,
      title: `Question ${i + 1}`, question: `Question ${i + 1}`,
    }));
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    expect(list.getByTestId("alerts-counts")).toHaveTextContent("8 need you · 1 being handled");
    const person = within(list.getByRole("region", { name: "Needs a person" }));
    expect(person.getAllByTestId("alert-card")).toHaveLength(PERSON_LIMIT);
    const showAll = person.getByRole("button", { name: "Show all 8" });
    expect(showAll).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(showAll);
    expect(person.getAllByTestId("alert-card")).toHaveLength(8);
  });

  it("notices stay below the cards as GRPH-3401 left them", async () => {
    alerts = [
      alert(),
      {
        ...alert({ id: "n1", kind: "drain_stuck", title: "drain wave-a is stuck" }),
      },
    ];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const person = list.getByRole("region", { name: "Needs a person" });
    const notices = list.getByRole("region", { name: "Notices" });
    expect(person.compareDocumentPosition(notices) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(notices).getByTestId("live-alert")).toHaveTextContent("Drain stuck Core drain wave-a is stuck");
  });
});
