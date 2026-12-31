import { QueryClient, QueryClientProvider, focusManager } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { PublicRoadmapPage } from "@/features/public/PublicRoadmapPage";
import { RoadmapView } from "@/features/roadmap/RoadmapView";
import type { RoadmapCard, RoadmapLanes, RoadmapPhase } from "@/lib/types";

/**
 * GRPH-2347 — the Roadmap board renders the four PRD lanes the server places on read: each
 * card's state reason, done/total and flags, the placing rule on hover, and a refetch on
 * window focus so a changed item status moves its card with no manual edit. Hand-entered
 * milestones render in a Milestones band only when the project has any.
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

function card(over: Partial<RoadmapCard>): RoadmapCard {
  return {
    id: "P1", title: "Spec one", status: "approved", lane: "next",
    rule: "approved, decomposed, nothing started", reason: "approved, 3 tasks, none started",
    done: 0, total: 3, active: 0, drain_live: false, note: null, flags: [], ...over,
  };
}

function lanes(cards: RoadmapCard[]): RoadmapLanes {
  const keys = ["now", "next", "later", "shipped"] as const;
  const names = { now: "Now", next: "Next", later: "Later", shipped: "Shipped" };
  return { lanes: keys.map((k) => ({ key: k, name: names[k], prds: cards.filter((c) => c.lane === k) })) };
}

const phase: RoadmapPhase = {
  key: "mvp", name: "MVP", window: "2–4 weeks", color: "#c6f24e", done: 1, total: 2,
  milestones: [
    { title: "Hand-kept milestone", tag: "CORE-1", done: true },
    { title: "Another one", tag: "CORE-2", done: false },
  ],
};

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

function lane(name: string) {
  return screen.getByRole("region", { name: `${name} lane` });
}

describe("GRPH-2347 Roadmap board", { timeout: 20_000 }, () => {
  beforeEach(() => {
    m.roadmap.mockReset();
    m.roadmapLanes.mockReset();
    m.roadmap.mockResolvedValue([]);
  });
  afterEach(() => focusManager.setFocused(undefined));

  it("renders the four lanes with each card's reason, done/total, flags and the placing rule", async () => {
    m.roadmapLanes.mockResolvedValue(lanes([
      card({
        id: "P2", title: "Building now", lane: "now", rule: "item started",
        reason: "approved, 4 tasks, 1 done, 2 in flight", done: 1, total: 4, active: 2,
        flags: [
          { kind: "blocked", items: [{ id: "i9", key: "CORE-9", title: "x",
            waits_on: [{ kind: "item", id: "i7", key: "CORE-7", title: "y" }] }] },
          { kind: "follow_up_of", parent: { id: "P0", key: "CORE-P0", title: "First spec" } },
          { kind: "waiting_on", prds: [{ id: "P5", key: "CORE-P5", title: "Other", items: ["CORE-51"] }] },
        ],
      }),
      card({ id: "P1", title: "Up next" }),
      card({ id: "P3", title: "Still a draft", lane: "later", status: "draft",
        rule: "draft or under grill", reason: "draft, not decomposed", total: 0 }),
      card({ id: "P4", title: "Done and closed", lane: "shipped", status: "approved",
        rule: "closed", reason: "closed, 2 tasks, all done", done: 2, total: 2 }),
    ]));
    renderRoadmap();
    await screen.findByText("Building now", undefined, LANDED);

    for (const name of ["Now", "Next", "Later", "Shipped"]) expect(lane(name)).toBeInTheDocument();
    expect(within(lane("Next")).getByText("Up next")).toBeInTheDocument();
    expect(within(lane("Later")).getByText("Still a draft")).toBeInTheDocument();
    expect(within(lane("Shipped")).getByText("Done and closed")).toBeInTheDocument();

    const now = within(lane("Now")).getByText("Building now").closest("li")!;
    expect(now).toHaveTextContent("approved, 4 tasks, 1 done, 2 in flight");
    expect(now).toHaveTextContent("1 / 4");
    // The rule that placed the card, on hover.
    expect(now.getAttribute("title")).toBe("Placed by rule — Now: item started");
    expect(within(now).getByRole("note")).toHaveTextContent("Rule: item started");

    const flags = within(now).getByRole("list", { name: "Flags" });
    const blocked = flags.querySelector('[data-flag="blocked"]')!;
    expect(blocked).toHaveTextContent("Blocked · 1 item");
    expect(blocked.getAttribute("title")).toBe("CORE-9 waits on CORE-7");
    expect(flags.querySelector('[data-flag="follow_up_of"]')).toHaveTextContent("Follow-up of CORE-P0");
    const waiting = flags.querySelector('[data-flag="waiting_on"]')!;
    expect(waiting).toHaveTextContent("Waiting on CORE-P5");
    expect(waiting.getAttribute("title")).toBe("Waiting on CORE-P5 (CORE-51)");

    // No milestones: no band.
    expect(screen.queryByRole("region", { name: "Milestones" })).not.toBeInTheDocument();
  });

  it("refetches on window focus, so a changed item status moves its card", async () => {
    m.roadmapLanes.mockResolvedValue(lanes([card({ id: "P1", title: "Moving spec" })]));
    renderRoadmap();
    await screen.findByText("Moving spec", undefined, LANDED);
    expect(within(lane("Next")).getByText("Moving spec")).toBeInTheDocument();

    // An agent picks up an item: the server now places the PRD in Now.
    m.roadmapLanes.mockResolvedValue(lanes([card({
      id: "P1", title: "Moving spec", lane: "now", rule: "item started",
      reason: "approved, 3 tasks, 0 done, 1 in flight", active: 1,
    })]));
    const calls = m.roadmapLanes.mock.calls.length;
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(m.roadmapLanes.mock.calls.length).toBeGreaterThan(calls), LANDED);
    await waitFor(() => expect(within(lane("Now")).getByText("Moving spec")).toBeInTheDocument(), LANDED);
    expect(within(lane("Next")).queryByText("Moving spec")).not.toBeInTheDocument();
  });

  it("shows hand-entered milestones in a Milestones band above the lanes", async () => {
    m.roadmapLanes.mockResolvedValue(lanes([card({})]));
    m.roadmap.mockResolvedValue([phase]);
    renderRoadmap();
    const band = await screen.findByRole("region", { name: "Milestones" }, LANDED);
    expect(within(band).getByText("Hand-kept milestone")).toBeInTheDocument();
    expect(within(band).getByText("1 / 2 shipped")).toBeInTheDocument();
    // The band sits above the lanes.
    const firstLane = lane("Now");
    expect(band.compareDocumentPosition(firstLane) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("treats a phase list with no milestones as no band", async () => {
    m.roadmapLanes.mockResolvedValue(lanes([card({})]));
    m.roadmap.mockResolvedValue([{ ...phase, milestones: [], done: 0, total: 0 }]);
    renderRoadmap();
    await screen.findByText("Spec one", undefined, LANDED);
    expect(screen.queryByRole("region", { name: "Milestones" })).not.toBeInTheDocument();
  });
});

describe("GRPH-2347 public roadmap reads the lanes", { timeout: 20_000 }, () => {
  afterEach(() => vi.unstubAllGlobals());

  it("renders lanes from ?view=lanes and the milestone band from the default view", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      const body = url.includes("view=lanes")
        ? lanes([card({ id: "P1", title: "Public spec", lane: "now", rule: "drain live" })])
        : [phase];
      return new Response(JSON.stringify(body), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(
      <MemoryRouter initialEntries={["/r/tok"]}>
        <Routes><Route path="/r/:token" element={<PublicRoadmapPage />} /></Routes>
      </MemoryRouter>,
    );
    const title = await screen.findByText("Public spec", undefined, LANDED);
    expect(title.closest("li")!.getAttribute("title")).toBe("Placed by rule — Now: drain live");
    expect(screen.getByRole("region", { name: "Milestones" })).toBeInTheDocument();
    const urls = fetchMock.mock.calls.map((c) => c[0]);
    expect(urls).toContain("/api/public/roadmap?view=lanes&token=tok");
    expect(urls).toContain("/api/public/roadmap?token=tok");
  });

  it("says Not found when the public route 404s", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 404 })));
    render(
      <MemoryRouter initialEntries={["/r/nope"]}>
        <Routes><Route path="/r/:token" element={<PublicRoadmapPage />} /></Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText("Not found", undefined, LANDED)).toBeInTheDocument();
  });

  it("shows released counts and merged pull requests inside the card, with no extra call", async () => {
    const delivery = {
      tasks: 8, done: 6, released: 4, latest_release: "2026.12.91", has_releases: true,
      pull_requests: [
        { task: "T1", title: "Ship it", type: "feature", state: "released" as const, release: "2026.12.91",
          number: "5", url: "https://github.com/a/b/pull/5" },
        { task: "T2", title: "Not out", type: "fix", state: "unreleased" as const, release: null },
      ],
    };
    m.roadmap.mockResolvedValue([]);
    m.roadmapLanes.mockResolvedValue(lanes([card({ id: "P9", lane: "now", delivery })]));
    renderRoadmap();
    expect(await screen.findByText("8 tasks, 6 done, 4 released, latest in 2026.12.91", undefined, LANDED))
      .toBeInTheDocument();
    const calls = m.roadmapLanes.mock.calls.length;
    screen.getByText("8 tasks, 6 done, 4 released, latest in 2026.12.91").click();
    expect(screen.getByText("released in 2026.12.91")).toBeInTheDocument();
    expect(screen.getByText("merged, not released")).toBeInTheDocument();
    expect(screen.getByText("#5")).toHaveAttribute("href", "https://github.com/a/b/pull/5");
    expect(m.roadmapLanes.mock.calls.length).toBe(calls);
  });

  it("says nothing about releases when the project recorded none", async () => {
    const delivery = { tasks: 2, done: 1, released: null, latest_release: null, has_releases: false,
      pull_requests: [
        { task: "T3", title: "Landed work", type: "fix", state: "merged" as const, release: null },
      ] };
    m.roadmap.mockResolvedValue([]);
    m.roadmapLanes.mockResolvedValue(lanes([card({ id: "P8", lane: "now", delivery })]));
    renderRoadmap();
    expect(await screen.findByText("2 tasks, 1 done", undefined, LANDED)).toBeInTheDocument();
    screen.getByText("2 tasks, 1 done").click();
    expect(screen.getByText("Landed work")).toBeInTheDocument();
    expect(screen.getByText("fix")).toBeInTheDocument();
    expect(screen.queryByText(/release/i)).toBeNull();
  });

  it("does not present an empty pull request list as something to open", async () => {
    const delivery = {
      tasks: 8, done: 6, released: 4, latest_release: "2026.12.91", has_releases: true,
      pull_requests: [],
    };
    m.roadmap.mockResolvedValue([]);
    m.roadmapLanes.mockResolvedValue(lanes([card({ id: "P7", lane: "now", delivery })]));
    renderRoadmap();
    expect(await screen.findByText("8 tasks, 6 done, 4 released, latest in 2026.12.91", undefined, LANDED))
      .toBeInTheDocument();
    expect(document.querySelector("details[data-delivery]")).toBeNull();
  });
});
