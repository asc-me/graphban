import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { RoadmapView } from "@/features/roadmap/RoadmapView";
import type { RoadmapPhase } from "@/lib/types";

/**
 * GRPH-2328 — an empty Roadmap says what the roadmap shows and offers "Write a PRD";
 * "Copy public link" waits until there is at least one card to share.
 */

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const m = vi.hoisted(() => ({ roadmap: vi.fn(), roadmapLanes: vi.fn() }));

vi.mock("@/lib/api", () => ({
  hasSession: () => true,
  api: {
    projects: vi.fn(async () => [project]),
    counts: vi.fn(async () => ({})),
    roadmap: m.roadmap,
    roadmapLanes: m.roadmapLanes,
    orgs: vi.fn(async () => []),
    adminWhoami: vi.fn(async () => ({ is_platform_admin: false })),
  },
}));

const LANDED = { timeout: 10_000 };

function renderRoadmap() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/CORE"]}>
        <ProjectProvider>
          <Routes><Route path="/p/:tag" element={<RoadmapView />} /></Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const phase = (milestones: RoadmapPhase["milestones"]): RoadmapPhase => ({
  key: "mvp", name: "MVP", window: "2–4 weeks", color: "#c6f24e",
  done: milestones.filter((x) => x.done).length, total: milestones.length, milestones,
});

describe("GRPH-2328 Roadmap empty state", { timeout: 20_000 }, () => {
  beforeEach(() => {
    m.roadmap.mockReset();
    m.roadmapLanes.mockReset();
    m.roadmapLanes.mockResolvedValue({ lanes: [] });
  });

  it("says what the roadmap shows, offers Write a PRD, and hides Copy public link", async () => {
    m.roadmap.mockResolvedValue([]);
    renderRoadmap();
    const title = await screen.findByText("Nothing on the roadmap yet", undefined, LANDED);
    expect(title.parentElement!.textContent).toMatch(/The roadmap shows where this project's plan stands/);
    const write = screen.getByRole("link", { name: "Write a PRD" });
    expect(write.getAttribute("href")).toBe("/prds/new");
    expect(screen.queryByRole("button", { name: /Copy public link/ })).not.toBeInTheDocument();
  });

  it("treats phases with no cards as empty", async () => {
    m.roadmap.mockResolvedValue([phase([])]);
    renderRoadmap();
    expect(await screen.findByText("Nothing on the roadmap yet", undefined, LANDED)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Copy public link/ })).not.toBeInTheDocument();
  });

  it("offers Copy public link once the roadmap has a card", async () => {
    m.roadmap.mockResolvedValue([phase([{ title: "Ship it", tag: "CORE-1", done: false }])]);
    renderRoadmap();
    expect(await screen.findByRole("button", { name: /Copy public link/ }, LANDED)).toBeInTheDocument();
    expect(screen.queryByText("Nothing on the roadmap yet")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Write a PRD" })).not.toBeInTheDocument();
  });
});
