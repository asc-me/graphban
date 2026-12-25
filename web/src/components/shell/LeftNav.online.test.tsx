import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { LeftNav, SECTIONS, badgeLabel } from "@/components/shell/LeftNav";
import { ProjectProvider } from "@/features/ProjectContext";
import { FleetPageTabs } from "@/features/fleet/FleetPageTabs";
import { LiveView } from "@/features/live/LiveView";
import type { FleetOverview, LiveBoard, ShellCounts } from "@/lib/types";

/**
 * GRPH-2209 — on Fleet and Live the sidebar badge and the page's own online number come from
 * the same read. The 2026-12-04 re-walk saw Fleet's header "2 online now" beside a badge
 * reading "1 online", and Live's "ONLINE 2" beside "1 live": `/counts` and the page's read
 * were polled on different clocks. Here the two sources disagree on purpose — `/counts` says
 * 1, the page's read says 2 — so a badge still reading `agents_online` from `/counts` fails.
 */

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const COUNTS: ShellCounts = {
  items: 1, items_in_progress: 0, requests: 0, review: 0, triage_new: 0, triage_waiting: 0, lessons_published: 0,
  items_open: 1, requests_untriaged: 0, code_nodes: 0, mcp_tools: 0,
  fleet_agents: 52241, outposts: 0, live_agents: 1,
  agents_online: 1, blocked: 0, in_progress: 0, memory_to_review: 0, shards: 0,
};

const FLEET = {
  agents: [], online: 2, total: 52241, by_role: {}, posture: "fleet", roles: [],
  presence_ttl_seconds: 150, heartbeat_interval_seconds: 50, review_queue: [], clusters: [],
  seats: [], credentials: [], waves: [], profile: null, policy: null, measured: [],
} as unknown as FleetOverview;

const BOARD = {
  online_agents: 2, served_at: "2026-12-04T12:00:10Z", heartbeat_interval_seconds: 50,
  presence_ttl_seconds: 150, truncated: false, total_agents: 52241, unattributed_count: 0,
  by_role: {}, roles: ["planner", "worker"], window_seconds: 500, retention_days: 7,
  users: [{
    user_id: "u_blair", label: "Blair", initials: "BL", color: "#7ca2ff", online: 2, total: 2,
    unattributed_calls: 0, unattributed_by_key: [],
    agents: ["a1", "a2"].map((id) => ({
      id, key: `CORE-${id}`, label: id, role: "worker", state: "working",
      last_seen_at: "2026-12-04T12:00:00Z", worktree: "/tmp/wt", branch: "feat/x",
      branch_orphaned: false, last_call: null, calls_in_window: 0, silence_seconds: null,
      call_state: "never", status: null, status_state: "unreported", file_state: "idle",
      files: [], holdings: [],
    })),
  }],
  user_counts: [],
} as unknown as LiveBoard;

vi.mock("@/lib/api", () => ({
  hasSession: () => true,
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [project]),
    config: vi.fn(async () => ({ hosted_mode: true, signup_mode: "closed" })),
    counts: vi.fn(async () => COUNTS),
    fleet: vi.fn(async () => FLEET),
    live: vi.fn(async () => BOARD),
    liveFeed: vi.fn(async () => ({ served_at: "2026-12-04T12:00:10Z", retention_days: 7, state: "never", rows: [] })),
    liveProjectFeed: vi.fn(async () => ({ served_at: "2026-12-04T12:00:10Z", retention_days: 7, state: "never", rows: [] })),
    orgs: vi.fn(async () => [{ id: "org1", name: "Acme", plan: "pro", role: "owner" }]),
    adminWhoami: vi.fn(async () => ({ is_platform_admin: false })),
    syncStatus: vi.fn(async () => ({
      linked: false, source: "", cloud_url: "", org: "", credential_set: false, linked_at: null, projects: [],
    })),
  },
}));

const LANDED = { timeout: 10_000 };

function renderAt(path: string, page: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <Routes>
            <Route path="/p/:tag/:view" element={<><LeftNav hosted />{page}</>} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const sidebar = () => document.querySelector<HTMLElement>('[data-layer="expanded"]')!;

function badge(section: string, label: RegExp): HTMLElement | null {
  const panel = document.getElementById(`nav-${section}`);
  if (!panel) return null;
  const link = within(panel).queryByRole("link", { name: label });
  return link?.querySelector<HTMLElement>("[data-badge]") ?? null;
}

describe("GRPH-2209 the online badge reads the page's own source", { timeout: 20_000 }, () => {
  it("on Fleet, no badge restates the online count (GRPH-2326: Fleet carries no number)", async () => {
    renderAt("/p/CORE/fleet", <FleetPageTabs active="manage" />);
    const tabs = await screen.findByTestId("fleet-page-tabs", {}, LANDED);
    await waitFor(() => expect(tabs).toHaveTextContent("2 online now"), LANDED);
    expect(badge("build", /^Fleet/)).toBeNull();
    expect(sidebar()).not.toHaveTextContent("1 online");
  });

  it("on Live, the Live dot's label matches the page's ONLINE figure and header, not /counts", async () => {
    // GRPH-2937: the KPI row sits on the agent board, Live's third view.
    renderAt("/p/CORE/live?view=agents", <LiveView />);
    const header = await screen.findByTestId("live-online", {}, LANDED);
    expect(header).toHaveTextContent("2 online");
    const kpi = screen.getByText("Online", { selector: "div" }).parentElement!;
    expect(kpi).toHaveTextContent("2");
    await waitFor(() => expect(badge("observe", /^Live/)).toHaveAttribute("aria-label", "2 agents live"), LANDED);
    expect(badge("observe", /^Live/)).toHaveTextContent(/^•$/);
  });

  it("on Live, the dot shows when the page sees agents even though /counts says none", async () => {
    const { api } = await import("@/lib/api");
    vi.mocked(api.counts).mockResolvedValueOnce({ ...COUNTS, agents_online: 0, live_agents: 0 });
    renderAt("/p/CORE/live", <LiveView />);
    await screen.findByTestId("live-online", {}, LANDED);
    await waitFor(() => expect(badge("observe", /^Live/)).toHaveTextContent(/^•$/), LANDED);
  });
});

describe("GRPH-2209 a badge's aria text agrees in number", () => {
  const page = (view: string) => SECTIONS.flatMap((s) => s.pages).find((p) => p.view === view)!;
  it("says '1 agent live', not '1 agents live'", () => {
    expect(badgeLabel(page("live"), { ...COUNTS, agents_online: 1 })).toBe("1 agent live");
    expect(badgeLabel(page("live"), { ...COUNTS, agents_online: 2 })).toBe("2 agents live");
    expect(badgeLabel(page("fleet"), { ...COUNTS, agents_online: 2 })).toBeUndefined();
    expect(badgeLabel(page("triage"), { ...COUNTS, triage_waiting: 1 })).toBe("1 item waiting in Triage");
    expect(badgeLabel(page("triage"), { ...COUNTS, triage_waiting: 3 })).toBe("3 items waiting in Triage");
    expect(badgeLabel(page("memory"), { ...COUNTS, memory_to_review: 1 })).toBe("1 memory to decide in Memory");
  });
});
