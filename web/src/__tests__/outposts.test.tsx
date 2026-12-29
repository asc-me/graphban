import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { OutpostsView } from "@/features/fleet/OutpostsView";
import { drainSeats, groupOutposts, hostHint, outpostAgent, outpostHost } from "@/features/fleet/outposts";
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

  // GRPH-3348: a worktree or line name after @ is a checkout, not a machine.
  it("does not read a worktree or line name in the label as a host", () => {
    expect(outpostHost(agent({ label: "qwen4-max @ line-86 GRPH-3344" }))).toBe("");
    expect(outpostHost(agent({ label: "opus @ wt-2" }))).toBe("");
    expect(outpostHost(agent({ label: "opus @ review-GRPH-3336-1 GRPH-3336" }))).toBe("");
    expect(outpostHost(agent({ label: "opus @ review-A1-42-12" }))).toBe("");
    expect(outpostHost(agent({ label: "opus @ review-box-1:wt-2" }))).toBe("review-box-1");
    // A recorded host still wins over a worktree-shaped label.
    expect(outpostHost(agent({ label: "qwen4-max @ line-86", capabilities: { host: "box-9" } })))
      .toBe("box-9");
    // The documented form still reads the host before the colon, or the bare host.
    expect(outpostHost(agent({ label: "opus @ mac:wt-2" }))).toBe("mac");
    expect(outpostHost(agent({ label: "opus-5 @ macbook" }))).toBe("macbook");
  });

  it("groups a worktree-labelled agent with no host under unspecified, not its checkout", () => {
    const posts = groupOutposts([
      agent({ id: "1", key: "A1", label: "qwen4-max @ line-86 GRPH-3344" }),
      agent({ id: "2", key: "A2", label: "opus @ review-GRPH-3336-1 GRPH-3336" }),
    ]);
    expect(posts.map((p) => p.host)).toEqual(["unspecified"]);
    expect(posts[0].specified).toBe(false);
  });

  // GRPH-3348: gbfleet names a worktree <wave>-<slot>, and the default wave is `wave`. The
  // folder the agent registered from is the general test; the shapes above are a fallback.
  it("does not read the agent's own worktree folder in the label as a host", () => {
    const wave = { label: "opus @ wave-1", worktree: "/home/u/repo-gbfleet/wave-1" };
    expect(outpostHost(agent(wave))).toBe("");
    expect(outpostHost(agent({
      label: "opus @ watch-review-ready-GRPH-3336-1 GRPH-3336",
      worktree: "/home/u/repo-gbfleet/watch-review-ready-GRPH-3336-1/",
    }))).toBe("");
    expect(outpostHost(agent({
      label: "fable @ line-89-bounce GRPH-3348", worktree: "C:\\drain\\line-89-bounce",
    }))).toBe("");
    // Another folder, or none: the word stays a host.
    expect(outpostHost(agent({ label: "opus @ wave-1", worktree: "/srv/other" }))).toBe("wave-1");
    expect(outpostHost(agent({ label: "opus @ wave-1" }))).toBe("wave-1");
    // The documented host:worktree form is a host whatever the folder is called.
    expect(outpostHost(agent({ label: "opus @ mac:wt-2", worktree: "/Users/u/mac" }))).toBe("mac");
    // A recorded host wins over all of it.
    expect(outpostHost(agent({ ...wave, capabilities: { host: "box-9" } }))).toBe("box-9");
    const posts = groupOutposts([
      agent({ id: "1", key: "A1", ...wave }),
      agent({ id: "2", key: "A2", label: "no host here" }),
    ]);
    expect(posts.map((p) => p.host)).toEqual(["unspecified"]);
  });

  // GRPH-2411: each host shows the drains it serves and the seats it holds now.
  it("puts each drain a host serves on that host, with its seats, even with no roster agent", () => {
    const posts = groupOutposts(
      [agent({ id: "1", key: "A1", capabilities: { host: "box-a" } })],
      [
        { id: "drn_1", name: "main", hosts: [
          { host: "box-a", agent_id: "A1", capacity: 2, adapters: ["claude"], seats: 3,
            leased_items: 4, seen_at: null, live: true },
          { host: "box-b", agent_id: "B1", capacity: null, adapters: [], seats: 1,
            leased_items: 1, seen_at: null, live: false },
        ] },
        { id: "drn_2", name: "docs", hosts: [
          { host: "box-a", agent_id: "A1", capacity: 2, adapters: ["claude"], seats: 0,
            leased_items: 0, seen_at: null, live: true },
        ] },
      ],
    );
    expect(posts.map((p) => p.host)).toEqual(["box-a", "box-b"]);
    expect(posts[0].drains.map((d) => [d.drain, d.seats])).toEqual([["docs", 0], ["main", 3]]);
    expect(posts[1].agents).toEqual([]);
    expect(drainSeats(posts[0].drains[1])).toBe("3 seats now");
    expect(drainSeats(posts[1].drains[0])).toBe("not declaring; last held 1 seat");
  });
});

describe("OutpostsView", () => {
  function show() {
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  // GRPH-2146: the title does not repeat the tag; the chip carries it.
  it("the heading is Outposts, with the tag only in the chip", () => {
    show();
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(/^Outposts$/);
    expect(screen.getByTestId("place-header-tag")).toHaveTextContent("CORE");
  });

  // GRPH-2144: an unread host list is not an empty one.
  it("the Hosts tab does not say 'none yet' while the hosts read is pending", () => {
    fleet.data = null;
    fleet.isLoading = true;
    const view = show();
    const tab = screen.getByRole("tab", { name: /Hosts/ });
    try {
      expect(tab).not.toHaveTextContent(/none yet/);
      expect(tab).toHaveTextContent(/loading/);
    } finally {
      fleet.isLoading = false; // the mock is shared; a failure here must not leak into later tests
    }

    fleet.data = {
      agents: ["a", "b", "c", "d", "e"].map((h, i) =>
        agent({ id: String(i), key: `A${i}`, capabilities: { host: `box-${h}` } })),
    };
    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByRole("tab", { name: /Hosts/ })).toHaveTextContent("5 checked in");
  });

  it("says nobody has registered rather than listing zero outposts", () => {
    fleet.data = { agents: [] };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("outposts-empty")).toHaveTextContent(/No host has checked in/);
    expect(screen.getByTestId("outposts-empty")).toHaveTextContent(/not a list of zero machines/i);
    expect(screen.getByRole("link", { name: "Fleet catalog" })).toHaveAttribute("href", "/fleet?tab=harness");
  });

  // ---- PRD-47 S7 (GRPH-958) ------------------------------------------------------------------
  //
  // The slice is mostly COPY, and copy is what nothing was holding. This work was recovered from
  // an abandoned wave branch where the child never committed it; the version of GRPH-955
  // recovered the same way was bounced precisely because "removing any of these leaves the suite
  // green". These four assertions are the difference between shipping the slice and shipping a
  // file that happens to contain some sentences today.

  it("GRPH-2145: an agent id in a host row never wraps mid-id", () => {
    fleet.data = { agents: [agent({ id: "1", key: "GRPH-A47666", capabilities: { host: "box-a" } })] };
    show();
    const key = screen.getByText("GRPH-A47666");
    expect(key).toHaveAttribute("data-testid", "outpost-agent-key");
    expect(key).toHaveClass("whitespace-nowrap");
  });

  it("defines what a host IS, rather than leaving the grouping to be guessed", () => {
    fleet.data = { agents: [agent({ id: "1", key: "A1", capabilities: { host: "box-a" } })] };
    show();

    // The footnote is the whole reason `unspecified` is a named group and not a silent
    // localhost: without it a reader has no way to know the grouping was a decision.
    const body = document.body;
    expect(body).toHaveTextContent(/registered an agent with a host capability/i);
    expect(body).toHaveTextContent(/"Unspecified" is a real group, never silently localhost/i);
  });

  it("says tool versions are only what the host last declared", () => {
    fleet.data = { agents: [agent({ id: "1", key: "A1", capabilities: { host: "box-a" } })] };
    show();

    // Not measured, not fetched — declared. A version shown without that caveat reads as
    // something the server checked.
    expect(document.body).toHaveTextContent(/what the host last declared/i);
  });

  it("names the three tools and which machines need which", async () => {
    fleet.data = { agents: [] };
    show();
    await userEvent.setup().click(screen.getByRole("button", { name: /Set up a host/i }));

    expect(document.body).toHaveTextContent(/Three tools, one machine/i);
    // gbagent ships with gbfleet — the sentence exists so nobody installs a third thing.
    expect(document.body).toHaveTextContent(/gbfleet/);
    expect(document.body).toHaveTextContent(/gbagent/);
    expect(document.body).toHaveTextContent(/ships with gbfleet/);
  });

  it("offers the set-up steps a machine with no outpost actually needs", async () => {
    fleet.data = { agents: [] };
    show();
    await userEvent.setup().click(screen.getByRole("tab", { name: /Set up a host/ }));

    expect(document.body).toHaveTextContent(/Set up this machine/i);
    expect(document.body).toHaveTextContent("uv tool install graphban-cli");
    // --server is a top-level gban option: `gban login --server x` exits 2 in argparse.
    expect(document.body).toHaveTextContent(`gban --server ${window.location.origin} login`);
    expect(document.body).not.toHaveTextContent("gban login --server");
    expect(document.body).toHaveTextContent("uv tool install graphban-fleet");
    expect(document.body).not.toHaveTextContent("npm install");
    expect(document.body).not.toHaveTextContent("gban adapter install");
    expect(document.body).not.toHaveTextContent("gban host set");
  });

  it("renders declared build info for a host", () => {
    fleet.data = {
      agents: [agent({
        label: "opus @ macbook:wt-2",
        capabilities: { host: "macbook", vendor: "claude", model: "opus", tier: "frontier", os: "darwin" },
        worktree: "~/wt-2", branch: "feat/x",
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
    expect(card).toHaveTextContent("gbfleet");
  });

  // GRPH-2411: the page shows, for each host, the drains it serves and its seats now.
  it("shows the drains a host serves and how many seats it holds now", () => {
    fleet.data = {
      agents: [agent({ capabilities: { host: "macbook" } })],
      drains: [{ id: "drn_1", name: "main", hosts: [
        { host: "macbook", agent_id: "A1", capacity: 2, adapters: ["claude", "codex"], seats: 3,
          leased_items: 3, seen_at: null, live: true },
      ] }],
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <OutpostsView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const [row] = screen.getAllByTestId("outpost-drain");
    expect(row).toHaveTextContent("main");
    expect(row).toHaveTextContent("3 seats now");
    expect(row).toHaveTextContent("room for 2 more");
    expect(row).toHaveTextContent("claude, codex");
  });

  it("derives via from enrolment: a seat is gbfleet, a key is gban", () => {
    expect(outpostAgent(agent({ enrolled: true })).via).toBe("gbfleet");
    expect(outpostAgent(agent({ enrolled: false })).via).toBe("gban");
  });

  it("hostHint is null when every agent on a specified host is up", () => {
    const [post] = groupOutposts([
      agent({ id: "1", key: "A1", state: "working", capabilities: { host: "box-a" } }),
    ]);
    expect(hostHint(post)).toBeNull();
  });

  it("shows a fix hint for an offline host and hides it when everyone is up", () => {
    fleet.data = {
      agents: [agent({
        id: "1", key: "A1", state: "offline",
        capabilities: { host: "box-a" }, branch: "wave-6/grph-862",
      })],
    };
    const { unmount } = show();
    expect(screen.getByTestId("fix-hint")).toHaveTextContent(/Offline while holding/);
    expect(screen.getByRole("link", { name: /Open on Fleet/ })).toHaveAttribute("href", "/fleet");
    unmount();

    fleet.data = {
      agents: [agent({ id: "1", key: "A1", state: "working", capabilities: { host: "box-a" } })],
    };
    show();
    expect(screen.queryByTestId("fix-hint")).not.toBeInTheDocument();
  });
});
