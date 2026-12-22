import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { TopBar } from "@/components/shell/TopBar";
import { ProjectProvider } from "@/features/ProjectContext";
import type { ApiKey, Project } from "@/lib/types";

const { barProject } = vi.hoisted(() => {
  function barProject(id: string): Project {
    return {
      id, tag: id.toUpperCase().slice(0, 4), name: id, accent: "#c6f24e",
      visibility: "private", description: "", share_global_memory: false, auto_extract: true,
      mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
      memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
      credential_id: null, model_override: "",
    };
  }
  return { barProject };
});

vi.mock("@/features/auth/AuthContext", () => ({
  useAuth: () => ({ user: null, logout: vi.fn() }),
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [barProject("core"), barProject("other")]),
    apiKeys: vi.fn(async () => []),
    mcpTools: vi.fn(async () => ({ live: 7, tools: [] })),
  },
}));

function barKey(over: Partial<ApiKey>): ApiKey {
  return {
    id: "k", name: "k", prefix: "gb_k", scopes: ["read", "write"],
    project_id: "core", last_used: null, created_at: "2026-01-01T00:00:00Z",
    expires_at: null, revoked: false, ...over,
  };
}

function renderBar() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <TopBar agentOpen={false} onToggleAgent={() => {}} onOpenPalette={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("TopBar (GRPH-1174)", () => {
  it("renders the brand subline as mono uppercase", () => {
    renderBar();
    const sub = screen.getByText("Agent memory · linear execution");
    expect(sub.className).toMatch(/font-mono/);
    expect(sub.className).toMatch(/uppercase/);
    expect(sub.className).toMatch(/text-meta/);
  });

  it("renders the MCP pill with a blinking dot", async () => {
    renderBar();
    const pill = await screen.findByText(/MCP · 7 tools live/);
    expect(pill.className).toMatch(/font-mono/);
    expect(pill.className).toMatch(/uppercase/);
    expect(pill.querySelector(".blink")).toBeInTheDocument();
  });

  it("counts working keys for this project and All projects, not every key (GRPH-2698)", async () => {
    const { api } = await import("@/lib/api");
    vi.mocked(api.apiKeys).mockResolvedValue([
      barKey({ id: "mine", project_id: "core" }),
      barKey({ id: "dead", project_id: "core", revoked: true }),
      barKey({ id: "glob", project_id: null }),
      barKey({ id: "theirs", project_id: "other" }),
    ]);
    localStorage.removeItem("gb_last_project_tag");
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <ProjectProvider>
            <TopBar agentOpen={false} onToggleAgent={() => {}} onOpenPalette={() => {}} />
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("working-keys-count")).toHaveTextContent("2 working keys");
    vi.mocked(api.apiKeys).mockResolvedValue([]);
  });

  it("a live count, then the API goes down: the chip re-reads and says unavailable, with the reason (GRPH-1547)", async () => {
    const { api } = await import("@/lib/api");
    const { mcpToolsTiming } = await import("@/lib/queries");
    const saved = mcpToolsTiming.pollMs;
    mcpToolsTiming.pollMs = 30;
    try {
      vi.mocked(api.mcpTools).mockResolvedValue({ live: 78, tools: [] });
      renderBar();
      expect(await screen.findByText(/MCP · 78 tools live/)).toBeInTheDocument();
      vi.mocked(api.mcpTools).mockRejectedValue(new Error("the API is unreachable (502 from the proxy)"));
      const chip = await screen.findByText(/MCP · unavailable/, {}, { timeout: 2000 });
      expect(chip).toHaveAttribute("title", "the API is unreachable (502 from the proxy)");
      expect(chip.querySelector(".blink")).toBeNull();
      expect(screen.queryByText(/tools live/)).toBeNull();
    } finally {
      mcpToolsTiming.pollMs = saved;
    }
  });
});
