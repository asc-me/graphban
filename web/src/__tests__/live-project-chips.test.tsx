import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveView } from "@/features/live/LiveView";
import { ProjectProvider } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import type { AlertRow, LiveAgent, LiveBoard, LiveRoom, LiveRooms, LiveStage } from "@/lib/types";
import { LIVE_STAGES } from "@/lib/types";

/** GRPH-3525 (PRD GRPH-P164 "Project chips and header"): project chips show and hide rooms,
 *  hidden rooms are remembered in the browser, and the Show list leaves benchmark projects
 *  out until "Show benchmark projects" is on. */

const base = {
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const projects = [
  { ...base, id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", is_benchmark: false },
  { ...base, id: "side", tag: "SIDE", name: "Side", accent: "#7ca2ff", is_benchmark: false },
  { ...base, id: "bench", tag: "BNCH", name: "Bench Lab", accent: "#f2a24e", is_benchmark: true },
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

function selfRooms(id: string): LiveRooms {
  const p = projects.find((x) => x.id === id)!;
  return { served_at: "", project_id: id, rooms: [room(id, p.name, board([]))] };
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

function renderLive(path = "/live") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <Routes>
            <Route path="/live" element={<LiveView />} />
            <Route path="/p/:tag/live" element={<LiveView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function roomEl(name: string) {
  return within(await screen.findByRole("region", { name: `Room ${name}` }));
}

function chips() {
  return within(screen.getByTestId("project-chips"));
}

function chip(name: string) {
  return chips().getByRole("button", { name: new RegExp(`^${name}`) });
}

function expectVisible(...names: string[]) {
  for (const name of ["Core", "Side"]) {
    const room = screen.queryByRole("region", { name: `Room ${name}` });
    expect(room !== null, `Room ${name} on the page`).toBe(names.includes(name));
    expect(chip(name)).toHaveAttribute("aria-pressed", String(room !== null));
  }
}

describe("Live project chips and Show list (GRPH-3525)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.mocked(api.liveRooms).mockReset();
    alerts = [];
    rooms = {
      served_at: "2026-12-25T12:00:10Z", project_id: "core",
      rooms: [
        room("core", "Core", board([
          agent("a1", [holding("CORE-1", "build", {
            status: "blocked", blocked: true, question_state: "response_needed",
          })]),
        ])),
        room("side", "Side", board([]), "out"),
      ],
    };
    vi.mocked(api.liveRooms).mockImplementation(async () => rooms);
  });

  afterEach(() => {
    window.localStorage.clear();
  });

  it("a chip hides its room with aria-pressed, keeps the needs-you mark while hidden, and Show all brings it back", async () => {
    renderLive();
    await roomEl("Core");
    await roomEl("Side");
    const coreChip = chips().getByRole("button", { name: /^Core/ });
    const sideChip = chips().getByRole("button", { name: "Side" });
    expect(coreChip).toHaveAttribute("aria-pressed", "true");
    expect(sideChip).toHaveAttribute("aria-pressed", "true");
    expect(within(coreChip).getByTestId("project-chip-needs-you")).toBeInTheDocument();
    expect(within(sideChip).queryByTestId("project-chip-needs-you")).toBeNull();
    expect(chips().queryByRole("button", { name: "Show all" })).toBeNull();

    fireEvent.click(coreChip);
    await waitFor(() => expect(screen.queryByRole("region", { name: "Room Core" })).not.toBeInTheDocument());
    expect(chips().getByRole("button", { name: /^Core/ })).toHaveAttribute("aria-pressed", "false");
    // The room is hidden, yet its needs-you mark stays on the chip.
    expect(within(chips().getByRole("button", { name: /^Core/ })).getByTestId("project-chip-needs-you"))
      .toBeInTheDocument();

    const showAll = chips().getByRole("button", { name: "Show all" });
    fireEvent.click(showAll);
    await roomEl("Core");
    expect(chips().getByRole("button", { name: /^Core/ })).toHaveAttribute("aria-pressed", "true");
    expect(chips().queryByRole("button", { name: "Show all" })).toBeNull();
  });

  it.each([
    { path: "/live", hidden: "Side", visible: "Core", chip: { name: "Side" } },
    { path: "/p/CORE/live", hidden: "Core", visible: "Side", chip: { name: /^Core/ } },
  ])("a hidden room stays hidden after reloading $path, and Show all brings it back", async ({
    path, hidden, visible, chip,
  }) => {
    const room = { name: `Room ${hidden}` };
    const first = renderLive(path);
    await roomEl(hidden);
    fireEvent.click(chips().getByRole("button", chip));
    await waitFor(() => expect(screen.queryByRole("region", room)).not.toBeInTheDocument());
    first.unmount();

    renderLive(path);
    await roomEl(visible);
    expect(screen.queryByRole("region", room)).not.toBeInTheDocument();
    expect(chips().getByRole("button", chip)).toHaveAttribute("aria-pressed", "false");
    expect(chips().getByRole("button", { name: "Show all" })).toBeInTheDocument();

    fireEvent.click(chips().getByRole("button", { name: "Show all" }));
    await roomEl(hidden);
    expect(chips().getByRole("button", chip)).toHaveAttribute("aria-pressed", "true");
  });

  it("a chip whose project needs a person says so to a screen reader, also while its room is hidden", async () => {
    renderLive();
    await roomEl("Core");
    const shown = chips().getByRole("button", { name: /^Core/ });
    expect(shown.className).toContain("rounded-full");
    expect(shown).toHaveAccessibleName(/needs a person/);
    expect(chips().getByRole("button", { name: "Side" })).not.toHaveAccessibleName(/needs a person/);

    fireEvent.click(shown);
    await waitFor(() => expect(screen.queryByRole("region", { name: "Room Core" })).not.toBeInTheDocument());
    const hidden = chips().getByRole("button", { name: /^Core/ });
    expect(hidden).toHaveAttribute("aria-pressed", "false");
    expect(hidden).toHaveAccessibleName(/needs a person/);
    expect(within(hidden).getByTestId("project-chip-needs-you")).toBeInTheDocument();
  });

  it("Show all brings every room back after one was opened alone", async () => {
    renderLive();
    await roomEl("Core");
    await roomEl("Side");
    fireEvent.click(chips().getByRole("button", { name: "Side" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Room Side" })).not.toBeInTheDocument());

    const core = await roomEl("Core");
    fireEvent.click(core.getByRole("button", { name: "Core" }));
    expect(screen.getByRole("button", { name: "All rooms" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Room Side" })).not.toBeInTheDocument();

    fireEvent.click(chips().getByRole("button", { name: "Show all" }));
    await roomEl("Core");
    await roomEl("Side");
    expect(chips().getByRole("button", { name: "Side" })).toHaveAttribute("aria-pressed", "true");
    expect(chips().getByRole("button", { name: /^Core/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("button", { name: "All rooms" })).not.toBeInTheDocument();
    expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project")).sort()).toEqual(["core", "side"]);
  });

  describe.each([
    { path: "/live", all: false },
    { path: "/p/CORE/live", all: false },
    { path: "/live", all: true },
  ])("$path (All projects: $all)", ({ path, all }) => {
    async function open() {
      // All projects reads each project's own room, including Side's separate read.
      vi.mocked(api.liveRooms).mockImplementation(async (id) => id === "side" ? selfRooms(id) : rooms);
      const page = renderLive(path);
      const filter = await screen.findByLabelText("Project filter");
      if (all) fireEvent.change(filter, { target: { value: "__all__" } });
      await waitFor(() => expect(chip("Side")).toBeInTheDocument());
      return page;
    }

    it("shows a hidden room from its chip even when another room is open alone", async () => {
      await open();
      expectVisible("Core", "Side");
      fireEvent.click(chip("Side"));
      expectVisible("Core");
      fireEvent.click(screen.getByRole("button", { name: "Core" }));
      expectVisible("Core");
      fireEvent.click(chip("Side"));
      expectVisible("Core", "Side");
      expect(screen.queryByRole("button", { name: "All rooms" })).toBeNull();
      expect(chips().queryByRole("button", { name: "Show all" })).toBeNull();
    });

    it("returns to the grid when a chip shows a room excluded only by the solo view", async () => {
      await open();
      fireEvent.click(screen.getByRole("button", { name: "Core" }));
      expectVisible("Core");
      fireEvent.click(chip("Side"));
      expectVisible("Core", "Side");
    });

    it.each([false, true])("persists only chip hides across reload (opened alone: %s)", async (alone) => {
      const page = await open();
      if (alone) fireEvent.click(screen.getByRole("button", { name: "Core" }));
      fireEvent.click(chip("Core"));
      expectVisible("Side");
      expect(screen.queryByRole("button", { name: "All rooms" })).toBeNull();
      page.unmount();

      await open();
      expectVisible("Side");
      fireEvent.click(chips().getByRole("button", { name: "Show all" }));
      expectVisible("Core", "Side");
      fireEvent.click(chip("Core"));
      expectVisible("Side");
      fireEvent.click(chip("Core"));
      expectVisible("Core", "Side");
    });

    it("Show all clears both the hidden set and the room open alone", async () => {
      await open();
      fireEvent.click(chip("Side"));
      fireEvent.click(screen.getByRole("button", { name: "Core" }));
      fireEvent.click(chips().getByRole("button", { name: "Show all" }));
      expectVisible("Core", "Side");
      expect(screen.queryByRole("button", { name: "All rooms" })).toBeNull();
    });

    it("keeps the other room hidden when the open room is hidden from its card", async () => {
      const page = await open();
      fireEvent.click(chip("Side"));
      fireEvent.click(screen.getByRole("button", { name: "Core" }));
      fireEvent.click(screen.getByRole("button", { name: "Hide Core" }));
      expectVisible();
      page.unmount();

      await open();
      expectVisible();
      fireEvent.click(chip("Core"));
      expectVisible("Core");
      fireEvent.click(chips().getByRole("button", { name: "Show all" }));
      expectVisible("Core", "Side");
    });
  });

  it("changing the project filter exits the solo view and keeps explicit hides", async () => {
    renderLive();
    await roomEl("Side");
    fireEvent.click(chip("Side"));
    fireEvent.click(screen.getByRole("button", { name: "Core" }));
    vi.mocked(api.liveRooms).mockImplementation(async (id) => id === "side" ? selfRooms(id) : rooms);
    fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "__all__" } });
    await waitFor(() => expect(chip("Side")).toBeInTheDocument());
    expectVisible("Core");
    expect(screen.queryByRole("button", { name: "All rooms" })).toBeNull();
    fireEvent.click(chip("Side"));
    expectVisible("Core", "Side");
  });

  it("benchmark projects are not in the Show list by default and are listed once Show benchmark projects is on", async () => {
    renderLive();
    await roomEl("Core");
    const select = screen.getByLabelText("Project filter");
    expect(within(select).queryByRole("option", { name: "Bench Lab and linked" })).toBeNull();
    expect(within(select).getByRole("option", { name: "All projects" })).toBeInTheDocument();

    const toggle = screen.getByLabelText("Show benchmark projects");
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);
    expect(within(select).getByRole("option", { name: "Bench Lab and linked" })).toBeInTheDocument();

    fireEvent.click(toggle);
    expect(within(select).queryByRole("option", { name: "Bench Lab and linked" })).toBeNull();
  });

  it("with benchmark projects hidden, All projects makes no rooms request for one", async () => {
    vi.mocked(api.liveRooms).mockImplementation(async (id?: string) => selfRooms(id ?? "core"));
    renderLive();
    await roomEl("Core");
    vi.mocked(api.liveRooms).mockClear();

    fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "__all__" } });
    await waitFor(() => expect(vi.mocked(api.liveRooms).mock.calls.map((c) => c[0])).toContain("side"));
    const asked = vi.mocked(api.liveRooms).mock.calls.map((c) => c[0]);
    expect(asked).not.toContain("bench");
    expect(asked.length).toBeGreaterThan(0);
    expect(asked.every((id) => id === "core" || id === "side")).toBe(true);

    fireEvent.click(screen.getByLabelText("Show benchmark projects"));
    await waitFor(() => expect(vi.mocked(api.liveRooms).mock.calls.map((c) => c[0])).toContain("bench"));
    await roomEl("Bench Lab");
  });

  it("with benchmark projects hidden, a direct link to one opens its room", async () => {
    vi.mocked(api.liveRooms).mockImplementation(async (id?: string) => selfRooms(id ?? "bench"));
    renderLive("/p/BNCH/live");
    await roomEl("Bench Lab");
    expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project"))).toEqual(["bench"]);
    expect(screen.getByLabelText("Show benchmark projects")).not.toBeChecked();
  });

  it("a direct link opens its room even when that room was saved as hidden", async () => {
    window.localStorage.setItem("gb_live_hidden_rooms", JSON.stringify(["bench"]));
    vi.mocked(api.liveRooms).mockImplementation(async (id?: string) => selfRooms(id ?? "bench"));
    renderLive("/p/BNCH/live");
    await roomEl("Bench Lab");
    expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project"))).toEqual(["bench"]);
    expect(chips().getByRole("button", { name: "Bench Lab" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByLabelText("Show benchmark projects")).not.toBeChecked();
  });

  it("hiding the room after that direct link still hides it", async () => {
    window.localStorage.setItem("gb_live_hidden_rooms", JSON.stringify(["bench"]));
    vi.mocked(api.liveRooms).mockImplementation(async (id?: string) => selfRooms(id ?? "bench"));
    renderLive("/p/BNCH/live");
    await roomEl("Bench Lab");
    fireEvent.click(chips().getByRole("button", { name: "Bench Lab" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Room Bench Lab" })).not.toBeInTheDocument());
    expect(chips().getByRole("button", { name: "Bench Lab" })).toHaveAttribute("aria-pressed", "false");
  });

  it.each(["Core and linked", "All projects"])("shows a clickable benchmark link in %s", async (filter) => {
    vi.mocked(api.liveRooms).mockImplementation(async (id?: string) => {
      if (id === "core") {
        return {
          served_at: "", project_id: "core",
          rooms: [
            room("core", "Core", board([])),
            room("bench", "Bench Lab", board([]), "out"),
          ],
        };
      }
      return selfRooms(id ?? "core");
    });
    renderLive();
    await roomEl("Core");
    if (filter === "All projects") {
      fireEvent.change(screen.getByLabelText("Project filter"), { target: { value: "__all__" } });
      const side = await roomEl("Side");
      expect(side.queryByTestId("room-links")).toBeNull();
      expect(screen.queryByRole("region", { name: "Room Bench Lab" })).toBeNull();
      expect(chips().queryByRole("button", { name: "Bench Lab" })).toBeNull();
      expect(vi.mocked(api.liveRooms).mock.calls.map(([id]) => id)).not.toContain("bench");
    }
    expect(screen.getByLabelText("Show benchmark projects")).not.toBeChecked();
    const core = await roomEl("Core");
    const link = within(core.getByTestId("room-links")).getByRole("button", { name: "BNCH" });
    fireEvent.click(link);
    if (filter === "All projects") {
      expect(screen.getByLabelText("Project filter")).toHaveValue("bench");
      await waitFor(() => expect(vi.mocked(api.liveRooms).mock.calls.map(([id]) => id)).toContain("bench"));
    }
    await waitFor(() =>
      expect(screen.getAllByTestId("live-room").map((r) => r.getAttribute("data-project"))).toEqual(["bench"]),
    );
  });
});
