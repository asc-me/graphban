import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { SECTIONS } from "@/components/shell/LeftNav";
import { ProjectProvider } from "@/features/ProjectContext";
import { ProjectHome } from "@/features/projecthome/ProjectHome";
import { RoadmapView } from "@/features/roadmap/RoadmapView";

/**
 * GRPH-2147 — one user-facing noun for `/prds`. The 2026-12-04 walk read "Specs" in the
 * sidebar, "PRDs · 105 docs" on Home's Jump-to, and "PRDs still live under PRDs." on an empty
 * Roadmap. The sidebar's label is the name; every other surface that points at the page uses it.
 */

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

vi.mock("@/lib/api", () => ({
  hasSession: () => true,
  api: {
    projects: vi.fn(async () => [project]),
    counts: vi.fn(async () => ({})),
    dashboard: vi.fn(async () => ({
      items_total: 3, items_by_status: {}, effort_total: 0, done_count: 0, in_progress_count: 0,
      blocked_count: 0, requests_total: 0, requests_by_type: {}, requests_by_status: {},
      shard_count: 0, prd_count: 105, mcp_calls: 0, recent_items: [],
    })),
    codeMap: vi.fn(async () => ({ nodes: [], edges: [], node_count: 0, edge_count: 0, outbound: [] })),
    roadmap: vi.fn(async () => []),
    roadmapLanes: vi.fn(async () => ({ lanes: [] })),
    orgs: vi.fn(async () => []),
    adminWhoami: vi.fn(async () => ({ is_platform_admin: false })),
  },
}));

const LANDED = { timeout: 10_000 };

function renderAt(element: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/CORE"]}>
        <ProjectProvider>
          <Routes><Route path="/p/:tag" element={element} /></Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const sidebarNoun = SECTIONS.flatMap((s) => s.pages).find((p) => p.view === "prds")!.label;

describe("GRPH-2147 the /prds page has one name", { timeout: 20_000 }, () => {
  it("is called Specs in the sidebar, and its description does not rename it", () => {
    const page = SECTIONS.flatMap((s) => s.pages).find((p) => p.view === "prds")!;
    expect(sidebarNoun).toBe("Specs");
    expect(page.desc).not.toMatch(/PRDs/);
  });

  it("Home's Jump-to tile uses the sidebar's noun", async () => {
    renderAt(<ProjectHome />);
    const jump = await screen.findByRole("region", { name: "Jump to" }, LANDED);
    const tile = await within(jump).findByRole("link", { name: new RegExp(`^${sidebarNoun}`) }, LANDED);
    expect(tile.getAttribute("href")).toMatch(/\/prds$/);
    expect(within(jump).queryByText("PRDs")).not.toBeInTheDocument();
  });

  it("the empty Roadmap uses the sidebar's noun and is not a tautology", async () => {
    renderAt(<RoadmapView />);
    const empty = await screen.findByText(/Nothing on the roadmap yet/, undefined, LANDED);
    const copy = empty.parentElement!.textContent!;
    expect(copy).toContain(sidebarNoun);
    expect(copy).not.toMatch(/PRDs/);
    expect(copy).not.toMatch(/(\w+) still live under \1/);
  });
});
