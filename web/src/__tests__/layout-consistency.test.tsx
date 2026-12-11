// The Home banners need the plain-http page the secure-address note appears on.
// @vitest-environment-options {"url": "http://localhost:28080/"}
/**
 * GRPH-2155 — layout consistency from the 2026-12-04 visual walk.
 *
 * 1. The closed agent rail is translated off the right edge. The frame row clips it, so it
 *    adds no horizontal scroll to every page.
 * 2. One content width per page: Home's banners sit in the dashboard's own column; Activity's
 *    list spans the width its chart does; Live, Fleet and Outposts use the full pane.
 * 3. Every dismissible card on Home uses the same dismiss control.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppFrame } from "@/components/shell/AppFrame";
import { HomeView } from "@/features/home/HomeView";
import { ProjectProvider } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import { HOME_COLUMN } from "@/lib/layout";

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  hasSession: () => true,
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH", accent: "#c6f24e", description: "" }]),
    config: vi.fn(async () => ({ hosted_mode: false })),
    orgs: vi.fn(async () => []),
    onboarding: vi.fn(async () => ({ onboarding: { quickstart_finished_at: "t", tour_offered_at: "t" } })),
    markOnboarding: vi.fn(),
    dashboard: vi.fn(),
    counts: vi.fn(),
    codeMap: vi.fn(),
    fleet: vi.fn(),
    httpsStatus: vi.fn(),
    projectSetup: vi.fn(),
    machines: vi.fn(),
    removeMachine: vi.fn(),
  },
}));

// The frame's own children, reduced to what this test reads: the rail is a plain aside
// carrying its open state, so the test sees exactly where the frame puts it.
vi.mock("@/components/shell/AgentSidebar", () => ({
  AgentSidebar: ({ open }: { open: boolean }) => (
    <aside data-testid="agent-rail" className="gb-agent-rail" data-open={open ? "true" : "false"} />
  ),
}));
vi.mock("@/components/shell/ProjectBar", () => ({ ProjectBar: () => null }));
vi.mock("@/components/shell/CommandPalette", () => ({ CommandPalette: () => null }));
vi.mock("@/components/shell/LeftNav", () => ({ LeftNav: () => null, readSidebarCollapsed: () => false }));
vi.mock("@/components/shell/TopBar", () => ({ TopBar: () => null }));
vi.mock("@/features/docs/DocsReader", () => ({ DocsReader: () => null }));
vi.mock("@/features/tour/AppTour", () => ({ AppTour: () => null }));
vi.mock("@/features/onboarding/QuickStartDialog", () => ({
  QuickStartDialog: () => null,
  useQuickStart: () => ({ setupSettled: true }),
}));

const dashboard = {
  items_total: 3,
  items_by_status: { backlog: 1, next: 1, in_progress: 1, review: 0, done: 0, blocked: 0 },
  effort_total: 3, done_count: 0, in_progress_count: 1, blocked_count: 0,
  requests_total: 0, requests_by_type: {}, requests_by_status: {},
  shard_count: 0, prd_count: 0, mcp_calls: 0, recent_items: [],
};

function wrap(ui: React.ReactNode, path = "/home") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const src = (rel: string) => readFileSync(resolve(__dirname, "..", rel), "utf8");

beforeEach(() => {
  localStorage.clear();
  vi.mocked(api.dashboard).mockResolvedValue(dashboard as never);
  vi.mocked(api.counts).mockResolvedValue({ items: 3, live_agents: 1 } as never);
  vi.mocked(api.codeMap).mockResolvedValue({ nodes: [], edges: [], node_count: 4, edge_count: 0, outbound: [] } as never);
  vi.mocked(api.fleet).mockResolvedValue({ agents: [], online: 1, total: 1 } as never);
  vi.mocked(api.httpsStatus).mockResolvedValue(
    { tier: "box-ca", ready: true, names: [{ name: "box", source: "auto", origin: "" }] } as never,
  );
  vi.mocked(api.projectSetup).mockResolvedValue({
    project_id: "core", offline: false, onboarding: null,
    steps: [{ step: 5, name: "Connect your agent", status: "pending", detail: "", how: "" }],
  } as never);
  vi.mocked(api.machines).mockResolvedValue([] as never);
  vi.stubGlobal("fetch", vi.fn(async () => ({})));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("the closed agent rail adds no horizontal overflow (GRPH-2155)", () => {
  it("renders the rail closed inside a row that clips it", async () => {
    wrap(<AppFrame />);
    const rail = await screen.findByTestId("agent-rail");
    expect(rail).toHaveAttribute("data-open", "false");
    // The rail's wrapper is the frame row; it clips, so the off-screen rail cannot widen the page.
    const row = rail.parentElement!;
    expect(row).toHaveAttribute("data-testid", "frame-row");
    expect(row.className.split(/\s+/)).toContain("overflow-hidden");
  });

  it("drops the closed rail's 1px border, which kept it 1px wide while translated off-screen", () => {
    const css = src("index.css");
    const closed = css.match(/\.gb-agent-rail\[data-open="false"\]\s*\{([^}]+)\}/);
    expect(closed?.[1]).toMatch(/width:\s*0/);
    expect(closed?.[1]).toMatch(/border-left-width:\s*0/);
  });
});

describe("one content width per page (GRPH-2155)", () => {
  it("Home's banners and dashboard cards share one column", async () => {
    wrap(<ProjectProvider><HomeView /></ProjectProvider>);
    const secure = await screen.findByTestId("secure-address-note");
    const setup = await screen.findByTestId("setup-status-card");
    const agentLoop = await screen.findByText("Put agents on the backlog");

    const columns = [secure, setup, agentLoop].map((el) => el.closest("[data-home-column]") as HTMLElement);
    for (const c of columns) {
      expect(c).not.toBeNull();
      for (const cls of HOME_COLUMN.split(" ")) expect(c.className.split(/\s+/)).toContain(cls);
    }
    // No banner sits in a wider or narrower box than the cards below it.
    expect(new Set(columns.map((c) => c.className.match(/max-w-\S+/)?.[0])).size).toBe(1);
  });

  it("Activity's list spans the same width as its chart strip — no centred column", () => {
    const activity = src("features/activity/ActivityView.tsx");
    const list = activity.match(/<div className="([^"]*)" data-testid="activity-list">/);
    expect(list).not.toBeNull();
    expect(list![1]).not.toMatch(/max-w-|mx-auto/);
    expect(activity).not.toMatch(/mx-auto max-w-3xl/);
  });

  it.each([
    "features/live/LiveView.tsx",
    "features/live/AgentBoard.tsx",
    "features/fleet/FleetView.tsx",
    "features/fleet/FleetV2View.tsx",
  ])("%s uses the full pane, not a capped column", (rel) => {
    expect(src(rel)).not.toMatch(/max-w-(3xl|5xl|\[930px\]|\[1080px\])/);
  });

  it("Outposts' page body uses the full pane", () => {
    expect(src("features/fleet/OutpostsView.tsx")).not.toMatch(/max-w-\[1080px\]/);
  });
});

describe("Home's dismissible cards use one dismiss control (GRPH-2155)", () => {
  it("every Dismiss on Home is the shared DismissButton", async () => {
    wrap(<ProjectProvider><HomeView /></ProjectProvider>);
    const secure = await screen.findByTestId("secure-address-note");
    const setup = await screen.findByTestId("setup-status-card");
    fireEvent.click(screen.getByTestId("box-health-toggle"));
    const prompts = (await screen.findByRole("heading", { name: "Start-up prompts" })).closest("section")!;
    const agentLoop = (await screen.findByText("Put agents on the backlog")).closest("div.rounded-\\[14px\\]") as HTMLElement;

    for (const card of [secure, setup, prompts, agentLoop]) {
      const buttons = within(card).getAllByRole("button", { name: /^Dismiss/ });
      expect(buttons).toHaveLength(1);
      expect(buttons[0]).toHaveAttribute("data-dismiss");
      expect(buttons[0]).toHaveTextContent(/^Dismiss$/);
    }
    // No icon-only × dismiss is left anywhere on the page.
    for (const b of screen.getAllByRole("button", { name: /^Dismiss/ })) expect(b).toHaveAttribute("data-dismiss");
  });

  it("the verified banner can be dismissed too", async () => {
    vi.mocked(api.projectSetup).mockResolvedValue({
      project_id: "core", offline: false, onboarding: null,
      steps: [{ step: 5, name: "Connect your agent", status: "done", detail: "", how: "", proof: "first_call" }],
    } as never);
    wrap(<ProjectProvider><HomeView /></ProjectProvider>);
    const card = await screen.findByText(/Agent connection verified/);
    fireEvent.click(screen.getByTestId("box-health-toggle"));
    const section = card.closest("section")!;
    expect(within(section).getByRole("button", { name: "Dismiss" })).toHaveAttribute("data-dismiss");
  });

  it("the stale-report banner (GRPH-2150) uses the shared DismissButton", async () => {
    const at = new Date(Date.now() - 16 * 86400_000).toISOString();
    vi.mocked(api.projectSetup).mockResolvedValue({
      project_id: "core", offline: false, onboarding: null,
      steps: [{ step: 5, name: "Connect your agent", status: "done", detail: "", how: "", proof: "machine_report",
        machine: "laptop", machines: [{ id: "a", machine: "laptop", state: "clean", fails: 0, unknowns: 0, at, failing: [] }] }],
    } as never);
    wrap(<ProjectProvider><HomeView /></ProjectProvider>);
    const section = (await screen.findByText(/Last clean report: laptop/)).closest("section")!;
    fireEvent.click(screen.getByTestId("box-health-toggle"));
    expect(section.dataset.state).toBe("stale");
    expect(within(section).getByRole("button", { name: "Dismiss" })).toHaveAttribute("data-dismiss");
  });
});
