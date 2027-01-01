import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LEGEND_CLOSED_KEY } from "@/features/live/LiveLegend";
import { LiveView } from "@/features/live/LiveView";
import { ProjectProvider } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import type { LiveAgent, LiveBoard, LiveRoom, LiveRooms, LiveUser } from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

/** GRPH-3526 (PRD GRPH-P164 "Project chips and header"): the header's who-is-on line and
 *  the legend of marks, including its remembered closed state. */

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false, is_benchmark: false,
};

function agent(id: string): LiveAgent {
  return {
    id, key: id.toUpperCase(), label: id, role: "worker", vendor: "anthropic", model: "opus",
    state: "working", last_seen_at: "2026-12-31T12:00:00Z", worktree: null, branch: null,
    branch_orphaned: false, last_call: null, calls_in_window: 0, silence_seconds: null,
    call_state: "never", status: null, status_state: "unreported", file_state: "unreserved",
    files: [], holdings: [],
  };
}

function person(over: Partial<LiveUser>): LiveUser {
  return {
    user_id: "u1", label: "Blair", initials: "BL", color: null, online: 1, total: 1,
    unattributed_calls: 0, unattributed_by_key: [], agents: [agent("a1")],
    ...over,
  };
}

function boardWith(users: LiveUser[], over: Partial<LiveBoard> = {}): LiveBoard {
  const online = users.reduce((n, u) => n + u.online, 0);
  return {
    served_at: "2026-12-31T12:00:10Z", heartbeat_interval_seconds: 50, presence_ttl_seconds: 150,
    truncated: false, total_agents: online, online_agents: online, unattributed_count: 0,
    by_role: {}, online_by_role: { worker: online }, roles: ["planner", "worker", "reviewer"],
    window_seconds: 500, retention_days: 7, users, user_counts: [], stages: LIVE_STAGES.map((stage) => ({ stage, agents: 0 })),
    ...over,
  };
}

function room(b: LiveBoard): LiveRoom {
  return { project_id: "core", name: "Core", direction: "self", board: b };
}

let rooms: LiveRooms;
let board: LiveBoard;

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [project]),
    config: vi.fn(async () => ({ hosted_mode: false, signup_mode: "closed" })),
    live: vi.fn(async () => board),
    liveRooms: vi.fn(async () => rooms),
    liveFeed: vi.fn(async () => ({ served_at: "", retention_days: 7, state: "never", rows: [] })),
    liveProjectFeed: vi.fn(async () => ({ served_at: "", retention_days: 7, state: "never", rows: [] })),
    fleet: vi.fn(async () => ({
      agents: [], online: 0, total: 0, by_role: {}, posture: "single-agent", roles: [],
      presence_ttl_seconds: 150, heartbeat_interval_seconds: 50, review_queue: [], clusters: [],
      seats: [], credentials: [], waves: [], profile: null, policy: null, measured: [],
    })),
    myAlerts: vi.fn(async () => ({ unread: 0, alerts: [] })),
  },
}));

function renderLive() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/live"]}>
        <ProjectProvider>
          <LiveView />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Live header and legend (GRPH-3526)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.mocked(api.liveRooms).mockClear();
    board = boardWith([person({})]);
    rooms = { served_at: "2026-12-31T12:00:10Z", project_id: "core", rooms: [room(board)] };
  });

  afterEach(() => {
    window.localStorage.clear();
  });

  it("shows the online agent number and two people as initials, each named for screen readers", async () => {
    board = boardWith(
      [
        person({ user_id: "u1", label: "Maya", initials: "MK", online: 2, total: 2, agents: [agent("m1"), agent("m2")] }),
        person({ user_id: "u2", label: "Sam", initials: "SR", online: 1, total: 1, agents: [agent("s1")] }),
        person({ user_id: "u3", label: "Offline", initials: "OF", online: 0, total: 1, agents: [agent("o1")] }),
      ],
      { online_agents: 3 },
    );
    rooms = { served_at: "2026-12-31T12:00:10Z", project_id: "core", rooms: [room(board)] };
    renderLive();
    const who = within(await screen.findByTestId("who-is-on"));
    expect(who.getByTestId("live-online")).toHaveTextContent("3 online agents");
    expect(who.getAllByTestId("who-is-on-person")).toHaveLength(2);
    expect(who.getByRole("img", { name: "Maya" })).toHaveTextContent("MK");
    expect(who.getByRole("img", { name: "Sam" })).toHaveTextContent("SR");
    expect(who.queryByRole("img", { name: "Offline" })).toBeNull();
  });

  it("the legend shows every mark the section lists with the real kit components", async () => {
    renderLive();
    const legend = within(await screen.findByRole("region", { name: "Legend" }));
    const wrapper = screen.getByTestId("live-legend");
    expect(legend.getByText(/Face shapes:/)).toBeInTheDocument();
    const faces = legend.getAllByTestId("legend-face-shape");
    expect(faces).toHaveLength(4);
    expect(new Set(faces.map((el) => within(el).getByTestId("agent-face").getAttribute("data-shape"))))
      .toEqual(new Set(["square", "circle", "diamond", "hex"]));
    expect(legend.getByText(/Ticket colors:/)).toBeInTheDocument();
    const colors = legend.getByTestId("legend-ticket-colors");
    expect(colors).toHaveTextContent("Feature");
    expect(colors).toHaveTextContent("Bug");
    expect(colors).toHaveTextContent("Chore");
    expect(within(colors).getAllByTestId("agent-face")).toHaveLength(3);
    const waiting = within(legend.getByTestId("legend-waiting")).getByTestId("ticket-pill-waiting");
    expect(waiting.className).toContain("border-dashed");
    expect(waiting.className).toContain("text-st-next");
    expect(waiting.className).not.toContain("bg-current");
    expect(waiting.className).not.toContain("text-st-backlog");
    expect(within(legend.getByTestId("legend-needs-you")).getByTestId("ticket-status"))
      .toHaveAttribute("data-state", "blocked_needs_you");
    expect(legend.getByTestId("legend-needs-you").className).toContain("gap-3");
    expect(within(legend.getByTestId("legend-bounced")).getByTestId("ticket-chip-bounces"))
      .toBeInTheDocument();
    expect(within(legend.getByTestId("legend-unstick")).getByTestId("agent-face"))
      .toHaveAttribute("data-variant", "unstick");
    expect(within(legend.getByTestId("legend-escalation")).getByTestId("agent-face"))
      .toHaveAttribute("data-variant", "escalation");
    expect(wrapper).toHaveTextContent("bounced back");
    expect(wrapper).toHaveTextContent("needs you");
    expect(wrapper).toHaveTextContent("escalation agent");
  });

  it("waiting and bounced marks in the legend match the ones in a room", async () => {
    const holder = agent("a1");
    holder.holdings = [{
      id: "CORE-1030", title: "Bounced work", status: "in_progress", hold: "build",
      phase: "building", phase_basis: "x", pr: { state: "unrecorded" }, stage: "build",
      blocked: false, bounces: 2, escalated: false, sort_order: 1, number: 1030,
      kind: "bug", question_state: null,
    }];
    board = boardWith([person({ agents: [holder] })]);
    rooms = {
      served_at: "2026-12-31T12:00:10Z",
      project_id: "core",
      rooms: [{
        ...room(board),
        unheld: {
          cap: 20,
          tickets: [{
            id: "CORE-101", title: "Spec the retention window", status: "next", stage: "spec",
            blocked: false, question_state: null, sort_order: 1, number: 101, kind: "feature",
            prd: null, line: null,
          }],
          totals: { spec: { total: 1, backlog: 0 } },
        },
      }],
    };
    renderLive();
    const legend = within(await screen.findByRole("region", { name: "Legend" }));
    const legendWait = within(legend.getByTestId("legend-waiting")).getByTestId("ticket-pill-waiting");
    const roomPill = await screen.findByRole("button", { name: "Filter the stream to CORE-101" });
    const roomWait = within(roomPill).getByTestId("ticket-pill-waiting");
    for (const token of ["rounded-full", "border-dashed", "border-current", "bg-transparent", "h-3", "w-3"]) {
      expect(legendWait.className, token).toContain(token);
      expect(roomWait.className, token).toContain(token);
    }
    expect(legendWait.className).toContain("text-st-next");
    expect(roomPill.className).toContain("text-st-next");
    expect(legendWait.className).not.toContain("text-st-backlog");
    expect(legendWait.className).not.toContain("bg-current");

    const legendBounce = within(legend.getByTestId("legend-bounced")).getByTestId("ticket-chip-bounces");
    const roomBounce = within(await screen.findByRole("button", { name: "Filter the stream to CORE-1030" }))
      .getByTestId("ticket-chip-bounces");
    for (const token of ["font-mono", "text-st-review"]) {
      expect(legendBounce.className, token).toContain(token);
      expect(roomBounce.className, token).toContain(token);
    }
    expect(legendBounce.textContent).toContain("↺");
    expect(roomBounce.textContent).toContain("↺");
  });

  it("a closed legend stays closed after a reload and can be opened again", async () => {
    const first = renderLive();
    const button = await screen.findByRole("button", { name: "Legend" });
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(button).toHaveTextContent("Legend");
    expect(button.querySelector(".sr-only")).toBeNull();
    expect(button.className).toContain("border-control");
    expect(screen.getByRole("region", { name: "Legend" })).toBeInTheDocument();
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("region", { name: "Legend" })).not.toBeInTheDocument();
    expect(window.localStorage.getItem(LEGEND_CLOSED_KEY)).toBe("1");
    first.unmount();

    renderLive();
    const reopened = await screen.findByRole("button", { name: "Legend" });
    expect(reopened).toHaveAttribute("aria-expanded", "false");
    expect(reopened).toHaveTextContent("Legend");
    expect(reopened.querySelector(".sr-only")).toBeNull();
    expect(screen.queryByRole("region", { name: "Legend" })).not.toBeInTheDocument();
    fireEvent.click(reopened);
    expect(reopened).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("region", { name: "Legend" })).toBeInTheDocument();
    expect(window.localStorage.getItem(LEGEND_CLOSED_KEY)).toBeNull();
  });
});
