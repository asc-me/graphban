import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { OutpostsView } from "@/features/fleet/OutpostsView";
import { groupOutposts, outpostHost } from "@/features/fleet/outposts";
import type { FleetAgent } from "@/lib/types";

const fleet = vi.hoisted(() => ({ data: null as unknown, isLoading: false }));
vi.mock("@/lib/queries", () => ({
  useFleet: () => fleet,
  useConfig: () => ({ data: { hosted_mode: false } }),
}));
vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({ active: { id: "core", name: "Core", tag: "CORE" },
                          activeId: "core", projects: [] }),
}));

function agent(partial: Partial<FleetAgent>): FleetAgent {
  return {
    id: "A1", key: "GRPH-A1", label: "", active_role: "worker", state: "working",
    capabilities: {}, credential: null, credential_posture: null, enrolment_id: null,
    enrolled: true, dismissed: false, worktree: "", branch: "", branch_orphaned: false,
    last_seen_at: null, holdings: [],
    ...partial,
  };
}

describe("groupOutposts", () => {
  it("groups by capabilities.host, then label @host, and keeps unspecified as its own group", () => {
    const posts = groupOutposts([
      agent({ id: "1", key: "A1", capabilities: { host: "box-a", vendor: "claude", model: "opus" } }),
      agent({ id: "2", key: "A2", label: "grok @ box-a:wt" }),
      agent({ id: "3", key: "A3", label: "lonely" }),
    ]);
    expect(posts.map((p) => p.host)).toEqual(["box-a", "unspecified"]);
    expect(posts[0].agents.map((a) => a.id)).toEqual(["1", "2"]);
    expect(posts[1].specified).toBe(false);
  });

  it("does not invent localhost when host is missing", () => {
    expect(outpostHost(agent({ label: "opus" }))).toBe("");
  });
});

describe("OutpostsView", () => {
  it("says nobody has registered rather than listing zero outposts", () => {
    fleet.data = { agents: [] };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("outposts-empty")).toHaveTextContent(/No host has registered/);
    expect(screen.getByRole("link", { name: "Fleet catalog" })).toHaveAttribute("href", "/fleet.v2");
  });

  it("renders declared build info for a host", () => {
    fleet.data = {
      agents: [agent({
        label: "opus @ macbook:wt-2",
        capabilities: { host: "macbook", vendor: "claude", model: "opus", tier: "frontier", os: "darwin" },
        worktree: "~/wt-2", branch: "feat/x", enrolled: false,
      })],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const card = screen.getByTestId("outpost-card");
    expect(card).toHaveTextContent("macbook");
    expect(card).toHaveTextContent("claude");
    expect(card).toHaveTextContent("opus");
    expect(card).toHaveTextContent("darwin");
    expect(card).toHaveTextContent("feat/x");
    expect(card).toHaveTextContent("gban");
  });

  it("shows via as gbfleet when the agent is enrolled", () => {
    fleet.data = {
      agents: [agent({
        key: "GRPH-A1",
        label: "opus @ macbook",
        enrolled: true,
        capabilities: { host: "macbook", vendor: "claude", model: "opus" },
      })],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const card = screen.getByTestId("outpost-card");
    expect(card).toHaveTextContent("gbfleet");
    expect(card).not.toHaveTextContent("gban");
  });

  it("shows a fix hint when agents are offline", () => {
    fleet.data = {
      agents: [
        agent({ id: "1", key: "A1", state: "offline", capabilities: { host: "box-a" } }),
        agent({ id: "2", key: "A2", state: "working", capabilities: { host: "box-a" } }),
      ],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const hint = screen.getByTestId("fix-hint");
    expect(hint).toHaveTextContent("1 agent offline");
    expect(hint).toHaveTextContent(/Check the machine/);
  });

  it("does not show fix hint when all agents are online", () => {
    fleet.data = {
      agents: [agent({ id: "1", key: "A1", state: "working", capabilities: { host: "box-a" } })],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("fix-hint")).toBeNull();
  });

  it("renders the three-tools section with gban, gbfleet, gbagent", () => {
    fleet.data = {
      agents: [agent({ capabilities: { host: "box-a" } })],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const section = screen.getByTestId("three-tools");
    expect(section).toHaveTextContent("Three tools, one machine");
    expect(section).toHaveTextContent("gban");
    expect(section).toHaveTextContent("gbfleet");
    expect(section).toHaveTextContent("gbagent");
  });

  it("renders the set-up-machine section with install and adapter pickers", () => {
    fleet.data = {
      agents: [agent({ capabilities: { host: "box-a" } })],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const section = screen.getByTestId("set-up-machine");
    expect(section).toHaveTextContent("Set up this machine");
    expect(screen.getByTestId("install-method-picker")).toBeInTheDocument();
    expect(screen.getByTestId("adapter-picker")).toBeInTheDocument();
    expect(section).toHaveTextContent("npm install -g @graphban/cli");
  });

  it("switches steps when the adapter picker changes", async () => {
    fleet.data = {
      agents: [agent({ capabilities: { host: "box-a" } })],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const picker = screen.getByTestId("adapter-picker");
    await userEvent.selectOptions(picker, "claude");
    const section = screen.getByTestId("set-up-machine");
    expect(section).toHaveTextContent("gban adapter install claude");
  });
});
