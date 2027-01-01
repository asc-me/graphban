import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { LiveView } from "@/features/live/LiveView";
import { ProjectProvider } from "@/features/ProjectContext";
import type { AlertRow, LiveAgent, LiveBoard, LiveFeed, LiveFeedRow, LiveRoom, LiveRooms, LiveStage } from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

/** GRPH-2941 (PRD GRPH-P144 "Live side panel"): alerts in two groups, a stream a ticket id
 *  filters, and the project chat scoped to the filter. */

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
let feed: LiveFeed = { served_at: "", retention_days: 7, state: "never", rows: [] };

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => projects),
    config: vi.fn(async () => ({ hosted_mode: false, signup_mode: "closed" })),
    live: vi.fn(async () => rooms.rooms[0]?.board ?? board([])),
    liveRooms: vi.fn(async () => rooms),
    liveFeed: vi.fn(async () => ({ served_at: "", retention_days: 7, state: "never", rows: [] })),
    liveProjectFeed: vi.fn(async () => feed),
    fleet: vi.fn(async () => ({
      agents: [], online: 0, total: 0, by_role: {}, posture: "single-agent", roles: [],
      presence_ttl_seconds: 150, heartbeat_interval_seconds: 50, review_queue: [], clusters: [],
      seats: [], credentials: [], waves: [], profile: null, policy: null, measured: [],
    })),
    myAlerts: vi.fn(async () => ({ unread: alerts.length, alerts })),
    chatStream: vi.fn(async () => undefined),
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

function row(id: number, target: string, over: Partial<LiveFeedRow> = {}): LiveFeedRow {
  return {
    id, at: "2026-12-25T12:00:00Z", source: "observed", tool: "update_item", target, ok: true,
    write: true, agent_id: "a1", agent_label: "agent-a1", ...over,
  };
}

function needsPerson(id: string, project: string, title: string): AlertRow {
  return {
    id, kind: "response_needed", project, title, question: "", body: "", wait: null, ticket: null,
    prd: null, asked_by: null, created_at: null, read: false,
  };
}

describe("Live side panel (GRPH-2941)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    alerts = [];
    feed = { served_at: "2026-12-25T12:00:10Z", retention_days: 7, state: "ok", rows: [] };
    rooms = {
      served_at: "2026-12-25T12:00:10Z", project_id: "core",
      rooms: [
        room("core", "Core", board([agent("a1", [
          holding("CORE-1", "build", { status: "blocked", blocked: true, question_state: "response_needed" }),
          holding("CORE-2", "build", { status: "blocked", blocked: true, question_state: "checking" }),
          holding("CORE-12", "build"),
        ])])),
        room("side", "Side", board([]), "out"),
      ],
    };
  });

  it("a ticket whose question_state is response_needed is under needs a person; checking is under being handled", async () => {
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const person = within(list.getByRole("region", { name: "Needs a person" }));
    const handled = within(list.getByRole("region", { name: "Being handled" }));
    expect(person.getAllByTestId("alert-ticket").map((li) => li.getAttribute("data-ticket"))).toEqual(["CORE-1"]);
    expect(handled.getAllByTestId("alert-ticket").map((li) => li.getAttribute("data-ticket"))).toEqual(["CORE-2"]);
    // A held ticket with no question is in neither group.
    expect(list.queryByText("title CORE-12")).not.toBeInTheDocument();
  });

  it("an alert that already names a ticket is that ticket's one row under needs a person", async () => {
    alerts = [{ ...needsPerson("al1", "core", "Pick a schema"), ticket: "CORE-1" }];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const person = within(list.getByRole("region", { name: "Needs a person" }));
    expect(person.getAllByTestId("live-alert")).toHaveLength(1);
    expect(person.queryAllByTestId("alert-ticket")).toHaveLength(0);
  });

  it("Ask Graphban and Stream are two tabs; the selected tab is remembered across a reload", async () => {
    const first = renderLive();
    const ask = await screen.findByRole("tab", { name: "Ask Graphban" });
    const streamTab = screen.getByRole("tab", { name: "Stream" });
    expect(ask).toHaveAttribute("aria-selected", "true");
    expect(streamTab).toHaveAttribute("aria-selected", "false");
    fireEvent.click(streamTab);
    expect(streamTab).toHaveAttribute("aria-selected", "true");
    expect(ask).toHaveAttribute("aria-selected", "false");
    first.unmount();
    renderLive();
    expect(await screen.findByRole("tab", { name: "Stream" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: "Ask Graphban" })).toHaveAttribute("aria-selected", "false");
  });

  it("the selected tab is a filled control and the other is plain text", async () => {
    renderLive();
    const ask = await screen.findByRole("tab", { name: "Ask Graphban" });
    const streamTab = screen.getByRole("tab", { name: "Stream" });
    expect(ask.className).toContain("border-control");
    expect(ask.className).toContain("rounded-lg");
    expect(ask.className).toContain("bg-surface-3");
    expect(ask.className).not.toMatch(/border-line/);
    expect(ask.className).not.toContain("border-b");
    expect(streamTab.className).not.toMatch(/\bborder/);
  });

  it("the chat and the stream fill the tab area instead of a fixed height", async () => {
    feed.rows = [row(1, "CORE-1")];
    renderLive();
    const chat = await screen.findByRole("region", { name: "Chat" });
    expect(chat.className).not.toContain("h-96");
    expect(chat.className).toContain("h-full");
    expect(screen.getByTestId("side-panel-alerts")).toHaveClass("max-h-[50%]");
    fireEvent.click(screen.getByRole("tab", { name: "Stream" }));
    const list = await screen.findByRole("list", { name: "stream" });
    expect(list.className).not.toContain("max-h-64");
    expect(list.className).toContain("flex-1");
  });

  it("the panel height follows the space below its top edge and changes when the window does", async () => {
    renderLive();
    const panel = await screen.findByRole("complementary", { name: "Side panel" });
    expect(panel).toHaveClass("live-side-panel");
    expect(panel.className).not.toContain("h-[calc(100vh-10rem)]");
    const height = vi.spyOn(window, "innerHeight", "get").mockReturnValue(700);
    const rect = vi.spyOn(panel, "getBoundingClientRect").mockReturnValue({
      top: 179, left: 0, right: 340, bottom: 500, width: 340, height: 321, x: 0, y: 179,
      toJSON: () => ({}),
    } as DOMRect);
    try {
      fireEvent(window, new Event("resize"));
      await waitFor(() =>
        expect(panel.style.getPropertyValue("--live-side-panel-height")).toBe("505px"),
      );
      rect.mockReturnValue({
        top: 219, left: 0, right: 340, bottom: 500, width: 340, height: 281, x: 0, y: 219,
        toJSON: () => ({}),
      } as DOMRect);
      fireEvent(window, new Event("resize"));
      await waitFor(() =>
        expect(panel.style.getPropertyValue("--live-side-panel-height")).toBe("465px"),
      );
    } finally {
      rect.mockRestore();
      height.mockRestore();
    }
  });

  it("the tabs move with the arrow keys and report the selected tab", async () => {
    const user = userEvent.setup();
    renderLive();
    const ask = await screen.findByRole("tab", { name: "Ask Graphban" });
    const streamTab = screen.getByRole("tab", { name: "Stream" });
    ask.focus();
    await user.keyboard("{ArrowRight}");
    expect(streamTab).toHaveFocus();
    expect(streamTab).toHaveAttribute("aria-selected", "true");
    expect(ask).toHaveAttribute("aria-selected", "false");
    await user.keyboard("{ArrowLeft}");
    expect(ask).toHaveFocus();
    expect(ask).toHaveAttribute("aria-selected", "true");
    expect(streamTab).toHaveAttribute("aria-selected", "false");
  });

  it("text typed in the chat is still there after switching to Stream and back", async () => {
    renderLive();
    const chat = within(await screen.findByRole("region", { name: "Chat" }));
    const input = chat.getByPlaceholderText("Ask the agent…");
    fireEvent.change(input, { target: { value: "what is held?" } });
    expect(input).toHaveValue("what is held?");
    fireEvent.click(screen.getByRole("tab", { name: "Stream" }));
    expect(screen.queryByRole("region", { name: "Chat" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Ask Graphban" }));
    const again = within(await screen.findByRole("region", { name: "Chat" }));
    expect(again.getByPlaceholderText("Ask the agent…")).toHaveValue("what is held?");
  });

  it("clicking a ticket id in a room selects Stream and filters it; Show everything clears it", async () => {
    feed.rows = [
      row(1, "CORE-1"),
      row(2, "CORE-2 note"),
      row(3, "CORE-12"),
      row(4, "x CORE-1 status", { tool: "heartbeat" }),
    ];
    renderLive();
    const core = within(await screen.findByRole("region", { name: "Room Core" }));
    const ticket = core.getByRole("button", { name: "Filter the stream to CORE-1" });
    const streamTab = screen.getByRole("tab", { name: "Stream" });
    fireEvent.click(ticket);
    expect(streamTab).toHaveAttribute("aria-selected", "true");
    const stream = within(await screen.findByRole("region", { name: "Stream" }));
    await waitFor(() => expect(stream.getAllByRole("listitem")).toHaveLength(2));
    expect(stream.getByTestId("stream-ticket-filter")).toHaveTextContent("Stream filtered to CORE-1");
    const targets = stream.getAllByRole("listitem").map((li) => li.textContent ?? "");
    expect(targets[0]).toContain("CORE-1");
    expect(targets[1]).toContain("x CORE-1 status");
    // CORE-12 is not CORE-1.
    expect(targets.some((t) => t.includes("CORE-12") || t.includes("CORE-2"))).toBe(false);

    fireEvent.click(screen.getByRole("tab", { name: "Ask Graphban" }));
    expect(streamTab).toHaveAttribute("aria-selected", "false");
    fireEvent.click(ticket);
    expect(streamTab).toHaveAttribute("aria-selected", "true");
    expect(stream.getByTestId("stream-ticket-filter")).toHaveTextContent("Stream filtered to CORE-1");
    fireEvent.click(stream.getByRole("button", { name: "Show everything" }));
    await waitFor(() => expect(stream.getAllByRole("listitem")).toHaveLength(4));
    expect(stream.queryByTestId("stream-ticket-filter")).not.toBeInTheDocument();
  });

  it("with a filter set and one needs-a-person alert outside it, the chat header shows a badge reading 1", async () => {
    alerts = [needsPerson("in1", "core", "Core asks"), needsPerson("out1", "far", "Far asks")];
    renderLive();
    const chat = within(await screen.findByRole("region", { name: "Chat" }));
    await waitFor(() => expect(chat.getByTestId("chat-outside-badge")).toHaveTextContent(/^1$/));
    expect(chat.getByTestId("chat-header")).toHaveTextContent("Filtered to Core and linked");
  });

  it("with no needs-a-person alert outside the filter the chat says filtered and shows no badge", async () => {
    alerts = [needsPerson("in1", "core", "Core asks")];
    renderLive();
    const chat = within(await screen.findByRole("region", { name: "Chat" }));
    expect(chat.getByTestId("chat-header")).toHaveTextContent("Filtered to Core and linked");
    await screen.findByText("Core asks");
    expect(chat.queryByTestId("chat-outside-badge")).not.toBeInTheDocument();
  });

  it("with 3,000 notices at most 5 rows render, repeats collapse, and people stay above", async () => {
    const watchers = ["watch-a", "watch-b", "watch-c", "watch-d", "watch-e", "watch-f", "watch-g", "watch-h"];
    const notice = (i: number): AlertRow => {
      const watcher = watchers[i % watchers.length];
      const started = Math.floor(i / watchers.length) % 2 === 0;
      const subject = `CORE-${i}`;
      return {
        ...needsPerson(
          `n${i}`,
          "core",
          started
            ? `watcher ${watcher} started work on ${subject}`
            : `watcher ${watcher} finished (idle) on ${subject}`,
        ),
        kind: "watcher_notice",
        created_at: new Date(Date.parse("2026-12-25T00:00:00Z") + i * 1000).toISOString(),
      };
    };
    alerts = [needsPerson("p1", "core", "Pick one"), ...Array.from({ length: 3000 }, (_, i) => notice(i))];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const notices = within(await list.findByRole("region", { name: "Notices" }));
    expect(notices.getByTestId("notices-total")).toHaveTextContent("3000");
    // 8 watchers × 2 events = 16 groups, so this length fails if NOTICE_LIMIT is dropped.
    expect(notices.getAllByTestId("live-alert")).toHaveLength(5);
    expect(notices.getByRole("button", { name: "Show 11 more" })).toBeInTheDocument();
    expect(notices.getAllByTestId("notice-count").length).toBeGreaterThan(0);
    expect(within(list.getByRole("region", { name: "Needs a person" })).getAllByTestId("live-alert")).toHaveLength(1);
  });

  it("same watcher notices on different subjects collapse to one row per event", async () => {
    alerts = [
      { ...needsPerson("a", "core", "watcher watch-prd-approved started work on CORE-1"),
        kind: "watcher_notice", created_at: "2026-12-25T12:00:00Z" },
      { ...needsPerson("b", "core", "watcher watch-prd-approved started work on CORE-2"),
        kind: "watcher_notice", created_at: "2026-12-25T12:01:00Z" },
      { ...needsPerson("c", "core", "watcher watch-prd-approved finished (idle) on CORE-2"),
        kind: "watcher_notice", created_at: "2026-12-25T12:02:00Z" },
      { ...needsPerson("d", "core", "GRPH-P1 stalled"),
        kind: "drain_stalled", prd_id: "prd-1", created_at: "2026-12-25T12:03:00Z" },
      { ...needsPerson("e", "core", "GRPH-P1 stalled on CORE-9"),
        kind: "drain_stalled", prd_id: "prd-1", created_at: "2026-12-25T12:04:00Z" },
    ];
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const notices = within(await list.findByRole("region", { name: "Notices" }));
    const rows = notices.getAllByTestId("live-alert");
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("GRPH-P1 stalled on CORE-9");
    expect(rows[0]).toHaveTextContent("×2");
    expect(rows[1]).toHaveTextContent("watcher watch-prd-approved finished (idle) on CORE-2");
    expect(rows[2]).toHaveTextContent("watcher watch-prd-approved started work on CORE-2");
    expect(rows[2]).toHaveTextContent("×2");
  });

  it("distinct notices beyond 5 sit behind a bounded, scrolling control", async () => {
    alerts = Array.from({ length: 8 }, (_, i) => ({
      ...needsPerson(`d${i}`, "core", `GRPH-P${i} stalled`),
      kind: "drain_stalled" as const,
      prd_id: `prd-${i}`,
    }));
    renderLive();
    const list = within(await screen.findByRole("region", { name: "Alerts" }));
    const notices = within(await list.findByRole("region", { name: "Notices" }));
    expect(notices.getAllByTestId("live-alert")).toHaveLength(5);
    fireEvent.click(notices.getByRole("button", { name: "Show 3 more" }));
    expect(notices.getAllByTestId("live-alert")).toHaveLength(8);
    expect(notices.getByTestId("notices-rest").className).toContain("overflow-y-auto");
  });
});
