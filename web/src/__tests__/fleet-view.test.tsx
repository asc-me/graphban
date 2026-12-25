import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { FleetView } from "@/features/fleet/FleetView";
import { settingsPath } from "@/lib/routes";

const api = vi.hoisted(() => ({
  mintFleetKey: vi.fn(),
  endWavePreview: vi.fn(),
  endWave: vi.fn(),
  dismissAgent: vi.fn(),
  setAgentRole: vi.fn(),
  revokeExpiredKeys: vi.fn(),
  revokeUnusedSeats: vi.fn(),
  revokeKey: vi.fn(),
  issueSeats: vi.fn(),
  reissueSeat: vi.fn(),
  saveFleetProfile: vi.fn(),
  clearFleetProfile: vi.fn(),
  saveFleetPolicy: vi.fn(),
  fleetCollapsed: vi.fn(),
}));
let runsData: { runs: Array<Record<string, unknown>> } = { runs: [] };
vi.mock("@/lib/api", () => ({ api }));

const ctx = vi.hoisted(() => ({ activeId: "core" }));
vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({ active: { id: ctx.activeId, name: "Core", tag: ctx.activeId },
                          activeId: ctx.activeId, projects: [] }),
}));

const fleet = vi.hoisted(() => ({ data: null as unknown, isError: false, refetch: vi.fn() }));
vi.mock("@/lib/queries", () => ({
  useFleet: () => fleet,
  useConfig: () => ({ data: { hosted_mode: false } }),
  useRuns: () => ({ data: runsData }),
  // GRPH-2307: the watchers panel has its own test; here it reads an empty project.
  useWatchers: () => ({ data: { project_id: "p", watchers: [] } }),
  useSetWatcherPause: () => ({ mutateAsync: async () => undefined, isPending: false }),
}));

function renderView() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <FleetView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const AGENT = {
  id: "GB-A1", key: "GB-A1", label: "opus @ macbook:wt-2", active_role: "worker",
  enrolled: true, dismissed: false,
  state: "working", capabilities: {}, worktree: "~/wt-2", branch: "feat/x",
  branch_orphaned: false, last_seen_at: null, holdings: [],
};

const BASE = {
  agents: [], online: 0, total: 0, roles: ["planner", "worker", "reviewer"],
  by_role: {}, posture: "single-agent",
  presence_ttl_seconds: 150, heartbeat_interval_seconds: 50,
  review_queue: [], clusters: [], seats: [], credentials: [], waves: ["wave-1"],
  profile: null, policy: null, measured: [],
  matrix: { rows: [] }, mix: { n: 0, by_harness: {}, unreported: 0 },
};

/**
 * The onboarding controls live under the SEATS tab. The view is three answers to three
 * questions — who is out there, what seats are outstanding, which credential each agent is on
 * — so a test that provisions has to open the one that provisions.
 */
async function openWork(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: /^Work/ }));
}

async function openWave(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: /^Wave/ }));
}

async function openLegacyWaveKey(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: /Legacy: mint a wave key/i }));
}

/**
 * D5's job is to make a fleet usable — without it every wave costs a trip through Settings
 * and three hand-assembled pastes per terminal. These pin the parts that carry meaning rather
 * than the layout.
 */
describe("Fleet view", () => {
  beforeEach(() => {
    fleet.data = { ...BASE };
    fleet.isError = false;
    api.mintFleetKey.mockReset();
    api.endWavePreview.mockReset();
    api.endWave.mockReset();
  });

  it("says what to do when the fleet is empty", async () => {
    renderView();
    // An empty roster is the state a first-time user is in, and "no agents" alone leaves them
    // nowhere. The default posture is one agent — an API key, no seat. Sending everyone to
    // Wave taught the fleet path as the first thing, which is the rarer install.
    expect(screen.queryByText(/Mint a credential below/)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Mint an API key/ }))
      .toHaveAttribute("href", settingsPath("project/api-keys"));
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Issue seats on Wave/ }));
    expect(screen.getByRole("button", { name: /Issue the seats into/ })).toBeInTheDocument();
  });

  it("labels a wave-tagged key as swept by End wave, not as an ordinary one", () => {
    // Two minting surfaces, one list: without the mark, End wave sweeping one of them
    // is invisible until it happens.
    fleet.data = {
      ...BASE,
      credentials: [
        { id: "k1", name: "yours", prefix: "gb_sk_aaaa", wave: null, revoked: false,
          posture: null, roles: [], agents: 1, expires_at: null },
        { id: "k2", name: "wave", prefix: "gb_sk_bbbb", wave: "wave-1", revoked: false,
          posture: null, roles: [], agents: 1, expires_at: null },
      ],
    };
    renderView();
    expect(screen.getByText(/wave-1 · swept by End wave/)).toBeInTheDocument();
    expect(screen.getByText(/yours · never swept/)).toBeInTheDocument();
  });

  it("sends someone looking for MCP to API keys, not a second mint on this page", () => {
    // Fleet is seats and the roster. The key that goes in an MCP config is minted on
    // Settings → API keys. Linking to /mcp-tools or the MCP catalog would send the
    // person who asked "how do I connect" to a tool list with no key on it.
    renderView();
    expect(screen.getByRole("link", { name: /Settings → API keys/ }))
      .toHaveAttribute("href", settingsPath("project/api-keys"));
  });

  it("tucks API keys and the legacy wave key into a collapsed Advanced disclosure", () => {
    // Both are working features the design does not show. They stay, below the roster,
    // closed until someone opens them.
    renderView();
    const advanced = screen.getByTestId("connections-advanced");
    expect(advanced.tagName).toBe("DETAILS");
    expect(advanced).not.toHaveAttribute("open");
    expect(within(advanced).getByText("Advanced").tagName).toBe("SUMMARY");
    expect(within(advanced).getByRole("heading", { name: "API keys that reach this project" })).toBeInTheDocument();
    expect(within(advanced).getByRole("heading", { name: "Legacy: wave key" })).toBeInTheDocument();
    const roster = screen.getByRole("heading", { name: "Roster" });
    expect(roster.compareDocumentPosition(advanced) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("breaks the count down by role rather than totalling it", () => {
    // "4 agents online" is the same number for a balanced fleet and for four workers with
    // nobody to review them — and those need opposite actions.
    fleet.data = { ...BASE, total: 4, online: 4, posture: "fleet",
                   by_role: { planner: 1, worker: 2, reviewer: 1, "all-in-one": 0 },
                   agents: [AGENT] };
    renderView();
    expect(screen.getByText("2 worker")).toBeInTheDocument();
    expect(screen.getByText("1 reviewer")).toBeInTheDocument();
    expect(screen.getByText(/the fleet reviews itself/)).toBeInTheDocument();
  });

  it("names the single-agent posture rather than showing it as a role", () => {
    // The DEFAULT deployment. Showing it as a worker would misdescribe the commonest case —
    // and imply a server-side review gate that deliberately does not apply here.
    fleet.data = { ...BASE, total: 1, online: 1, posture: "single-agent",
                   by_role: { planner: 0, worker: 0, reviewer: 0, "all-in-one": 1 },
                   agents: [{ ...AGENT, active_role: "all-in-one" }] };
    renderView();
    expect(screen.getByText("1 all-in-one")).toBeInTheDocument();
    expect(screen.getByText(/you are the reviewer/)).toBeInTheDocument();
    expect(screen.queryByText(/1 worker/)).not.toBeInTheDocument();
  });

  it("omits roles nobody holds", () => {
    fleet.data = { ...BASE, total: 1, online: 1, posture: "fleet",
                   by_role: { planner: 0, worker: 1, reviewer: 0 }, agents: [AGENT] };
    renderView();
    expect(screen.getByText("1 worker")).toBeInTheDocument();
    expect(screen.queryByText("0 planner")).not.toBeInTheDocument();
  });

  it("shows an orphaned branch on the agent's row", async () => {
    // The fleet released the ITEM by itself. The BRANCH is state only a human can resolve, so
    // it cannot live in a log.
    fleet.data = { ...BASE, total: 1, online: 1,
                   agents: [{ ...AGENT, state: "offline", branch_orphaned: true }] };
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (1)" }));
    expect(screen.getByText("branch orphaned")).toBeInTheDocument();
  });

  it("says when an agent was last heard from, not just that it is offline", async () => {
    // `offline` alone cannot tell a process that died thirty seconds ago from one gone for
    // a week, and those call for opposite responses — wait, or clean up after it.
    fleet.data = { ...BASE, total: 1, online: 0,
                   agents: [{ ...AGENT, state: "offline", holdings: [{ id: "GB-1", title: "held work", status: "in_progress" }],
                              last_seen_at: new Date(Date.now() - 3 * 3600_000).toISOString() }] };
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (1)" }));
    expect(screen.getByText("3h ago")).toBeInTheDocument();
  });

  it("shows what an agent is DOING with its item, not only which item", () => {
    // The status alone cannot separate writing code from waiting on CI from reworking a
    // bounce — all three are `in_progress`. The phase is derived server-side (GRPH-522)
    // precisely so it works for vendor children that report nothing.
    fleet.data = { ...BASE, total: 1, online: 1,
                   agents: [{ ...AGENT, state: "working", last_seen_at: new Date().toISOString(),
                              holdings: [{ id: "GB-1", title: "held work", status: "in_progress",
                                           phase: "integrating", phase_basis: "pr recorded",
                                           bounced: false }] }] };
    renderView();
    expect(screen.getByText("integrating")).toBeInTheDocument();
    // The basis rides along, so the inference can be checked rather than trusted.
    expect(screen.getByTitle("pr recorded")).toBeInTheDocument();
  });

  it("marks rework beside the phase instead of replacing it", () => {
    // Both facts survive: a bounced item being tested is `verifying` AND rework. Folding
    // one into the other would drop the bounce the moment the agent ran a test.
    fleet.data = { ...BASE, total: 1, online: 1,
                   agents: [{ ...AGENT, state: "working", last_seen_at: new Date().toISOString(),
                              holdings: [{ id: "GB-1", title: "held work", status: "in_progress",
                                           phase: "verifying", phase_basis: "test receipt",
                                           bounced: true }] }] };
    renderView();
    expect(screen.getByText("verifying · rework")).toBeInTheDocument();
  });

  it("does not render a dead agent's frozen item as work in flight", async () => {
    // The absence-reads-as-clean case, at the last place it can still mislead: the server
    // says `stale`, and the row must not present that like an activity.
    fleet.data = { ...BASE, total: 1, online: 0,
                   agents: [{ ...AGENT, state: "offline", last_seen_at: null,
                              holdings: [{ id: "GB-1", title: "held work", status: "in_progress",
                                           phase: "stale", phase_basis: "agent offline",
                                           bounced: false }] }] };
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (1)" }));
    const label = screen.getByText("stale");
    expect(label).toBeInTheDocument();
    expect(label.className).toContain("italic");
    expect(screen.queryByText("building")).not.toBeInTheDocument();
  });

  it("distinguishes an agent that never reported from one that stopped", async () => {
    // A registered agent with no heartbeat has not run yet. Rendering that as silence,
    // identically to one that ran and died, loses the only difference that matters.
    fleet.data = { ...BASE, total: 1, online: 0,
                   agents: [{ ...AGENT, state: "offline", holdings: [{ id: "GB-1", title: "held work", status: "in_progress" }], last_seen_at: null }] };
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (1)" }));
    expect(screen.getByText("no heartbeat yet")).toBeInTheDocument();
  });

  it("keeps an offline agent reachable rather than dropping it", async () => {
    // The rule TIGHTENED here, and the distinction is holding rather than presence. An offline
    // agent that holds nothing is history — two thirds of a real roster was that, so the tab
    // answering "who is here now" was mostly answering "who was ever here". It is collapsed
    // behind a toggle, never dropped: the row is still the record that the agent existed.
    fleet.data = { ...BASE, total: 1, agents: [{ ...AGENT, state: "offline" }] };
    const user = userEvent.setup();
    renderView();

    expect(screen.queryByText("opus @ macbook:wt-2")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Show offline (1)" }));
    expect(screen.getByText("opus @ macbook:wt-2")).toBeInTheDocument();
    expect(screen.getByText("offline")).toBeInTheDocument();
  });

  it("marks a review no child can check as needing a human", async () => {
    // GRPH-1055. The row used to look like ordinary review, so five children took a clause
    // that needs `gh` and left it. The mark is what an operator reads instead of an empty hold.
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Check the draft", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: null,
      held_for_seconds: null, holder_state: null, review_takes: 0,
      clause_needs: ["gh"], needs_human: true,
    }] };
    renderView();
    await openWork(userEvent.setup());
    expect(screen.getByTestId("needs-human")).toHaveTextContent("needs a human · gh");
  });

  it("renders the review ban as a negative on the item", async () => {
    // "AGT-4 built it" — the refusal belongs to the ITEM. A list of who is eligible would make
    // the reader reconstruct the invariant instead of reading it.
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: null,
      held_for_seconds: null, holder_state: null, review_takes: 0,
    }] };
    renderView();
    await openWork(userEvent.setup());
    expect(screen.getByText("opus @ macbook built it")).toBeInTheDocument();
  });

  it("shows who holds a review and for how long", async () => {
    // GRPH-771: a hold rendered exactly like progress, so a stalled review and one under way
    // were the same row and the deployed diagnosis needed a database query.
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: "GB-A2",
      held_for_seconds: 900, holder_state: "reviewing", review_takes: 1
    }] };
    renderView();
    await openWork(userEvent.setup());
    expect(await screen.findByTestId("review-hold")).toHaveTextContent("GB-A2 · 15m");
  });

  it("flags a holder that is gone, because that is the contradiction", async () => {
    // A DEAD holder — the case the board most needs to catch. Since GRPH-991 a claim expires
    // when its holder stops heartbeating, so this arrives as a LAPSED hold: `reviewed_by` is
    // null (the item is claimable again) and `lapsed_holder` names who died on it. Rendering
    // nothing here would be the absence reading as clean in the one place an operator looks.
    // Deliberately not `idle`: the server does not emit that for a lapsed holder, and a test
    // asserting on a value that cannot occur is a test of nothing (GRPH-771, found in review).
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: null,
      held_for_seconds: null, holder_state: "offline", review_takes: 1,
      lapsed_holder: "GB-A2",
    }] };
    renderView();
    await openWork(userEvent.setup());
    const hold = await screen.findByTestId("review-hold");
    expect(hold).toHaveTextContent("GB-A2 · hold lapsed · offline");
    expect(hold.className).toContain("st-blocked");
  });

  it("names a hold the clock released without inventing a state for it", async () => {
    // The OTHER lapse. An age expiry is the lease working as designed, not an agent being
    // gone, so `holder_state` is null — and the row must still not read as "nobody ever
    // opened this", which is what `reviewed_by: null` alone says.
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: null,
      held_for_seconds: null, holder_state: null, review_takes: 1,
      lapsed_holder: "GB-A2",
    }] };
    renderView();
    await openWork(userEvent.setup());
    const hold = await screen.findByTestId("review-hold");
    expect(hold).toHaveTextContent("GB-A2 · hold lapsed");
    expect(hold).not.toHaveTextContent("null");
  });

  it("says nothing at all when nothing holds the item", async () => {
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: null,
      held_for_seconds: null, holder_state: null, review_takes: 1
    }] };
    renderView();
    await openWork(userEvent.setup());
    expect(screen.queryByTestId("review-hold")).not.toBeInTheDocument();
  });

  it("says how many times a review has been taken without a verdict", async () => {
    // A hold that lapses and is immediately re-taken renders as a fresh review every time it
    // is read. Measured on the deployed instance: GRPH-A142 called `claim_review` every 50
    // seconds for fifteen minutes and the age reset each time.
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: "GB-A2",
      held_for_seconds: 12, holder_state: "reviewing", review_takes: 7,
    }] };
    renderView();
    await openWork(userEvent.setup());
    expect(await screen.findByTestId("review-takes"))
      .toHaveTextContent("taken 7×, no verdict");
  });

  it("says nothing about takes for an ordinary first review", async () => {
    // Otherwise every row carries a count that means nothing and the one that matters stops
    // standing out.
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "opus @ macbook", reviewed_by: "GB-A2",
      held_for_seconds: 12, holder_state: "reviewing", review_takes: 1,
    }] };
    renderView();
    await openWork(userEvent.setup());
    expect(screen.queryByTestId("review-takes")).not.toBeInTheDocument();
  });

  it("shows how long items waited on a reservation, and which path", async () => {
    // The work tab is where an operator looks. A summary that exists only in the
    // drain's JSON never answers "what are we waiting on".
    fleet.data = {
      ...BASE,
      drains: [{
        id: "d1", name: "main",
        reservation_waits: {
          measured: true,
          total_seconds: 12.5,
          items: [{
            item: "GRPH-9", seconds: 12.5, holder: "GRPH-A2",
            reserved: "fleet/src/gbfleet/until.py", seated: true,
          }],
          paths: [{ path: "fleet/src/gbfleet/until.py", waits: 1, seconds: 12.5 }],
        },
      }],
    };
    renderView();
    await openWork(userEvent.setup());
    const section = await screen.findByTestId("reservation-waits");
    expect(section).toHaveTextContent("12.5s");
    expect(section).toHaveTextContent("GRPH-9");
    expect(section).toHaveTextContent("fleet/src/gbfleet/until.py");
    expect(section).toHaveTextContent("paths waited on most often");
  });

  it("does not read an unmeasured drain as nothing waited", async () => {
    // A missing field is "nobody has looked". "Nothing waited" is the other answer,
    // and it is the reassuring one.
    fleet.data = { ...BASE, drains: [{ id: "d1", name: "main" }] };
    renderView();
    await openWork(userEvent.setup());
    const section = await screen.findByTestId("reservation-waits");
    expect(section).toHaveTextContent("Reservation waits have not been measured.");
    expect(section).not.toHaveTextContent("Nothing waited");
  });

  it("says why a held-back cluster is waiting", async () => {
    // Without the reason a queued cluster looks like the fleet being stuck, and a human
    // overrides the divvy.
    fleet.data = { ...BASE, clusters: [{
      items: ["GB-13"], areas: ["backend/app/models"], predicted: false,
      held_by: "GB-A1", blocked_on: "backend/app/models",
    }] };
    renderView();
    await openWork(userEvent.setup());
    expect(screen.getByText(/queued until GB-A1 releases/)).toBeInTheDocument();
  });

  it("does not mint all-in-one as a wave key", async () => {
    // wave.ts: a wave is the specialised roles; all-in-one is an un-enrolled agent on an
    // ordinary API key. Offering it here minted a wave-tagged key that End wave swept —
    // the default install, produced as the thing the wave exists to revoke.
    const user = userEvent.setup();
    renderView();
    await openLegacyWaveKey(user);
    expect(screen.queryByRole("button", { name: "all-in-one" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /API key in Settings/ }))
      .toHaveAttribute("href", settingsPath("project/api-keys"));
    for (const r of ["planner", "worker"]) {
      expect(screen.getByRole("button", { name: r })).toBeInTheDocument();
    }
  });

  it("shows which specialised role is selected", async () => {
    // Selection is background/border, never ROLE_TONE. When all-in-one lived here its
    // tone was byte-identical to unselected, so choosing it looked like not choosing it.
    const user = userEvent.setup();
    renderView();
    await openLegacyWaveKey(user);

    for (const r of ["planner", "worker"]) {
      await user.click(screen.getByRole("button", { name: r }));
      const chosen = screen.getByRole("button", { name: r });
      expect(chosen).toHaveAttribute("aria-pressed", "true");
      for (const other of ["planner", "worker"].filter((x) => x !== r)) {
        const notChosen = screen.getByRole("button", { name: other });
        expect(notChosen).toHaveAttribute("aria-pressed", "false");
        const classes = (el: Element) => new Set((el.className || "").split(/\s+/).filter(Boolean));
        const a = classes(chosen);
        const b = classes(notChosen);
        expect([...a].some((c) => !b.has(c)) || [...b].some((c) => !a.has(c))).toBe(true);
      }
    }
  });

  it("mints a role-narrowed credential and shows all three pastes", async () => {
    api.mintFleetKey.mockResolvedValue({
      id: "k1", plaintext: "gb_sk_secret", role: "worker", wave: "wave-1", prefix: "gb_sk_ab",
    });
    const user = userEvent.setup();
    renderView();
    await openLegacyWaveKey(user);

    await user.click(screen.getByRole("button", { name: "worker" }));
    await user.click(screen.getByRole("button", { name: /Mint a worker wave key/ }));

    await waitFor(() => expect(api.mintFleetKey).toHaveBeenCalledWith(
      expect.objectContaining({ role: "worker", project_id: "core" })));
    expect(await screen.findByText(/1. Key/)).toBeInTheDocument();
    expect(screen.getByText(/3. Prime/)).toBeInTheDocument();
    // The Connect step is the SHARED generator from Settings, not a local stub. The first
    // version here handed the `claude mcp add` command to Codex, Grok and opencode alike —
    // so this asserts the real per-client picker is present rather than any snippet at all.
    expect(screen.getByText(/Connect an agent · MCP/)).toBeInTheDocument();
    for (const client of ["Claude Code", "Codex", "Cursor", "opencode", "Grok CLI"]) {
      expect(screen.getByRole("button", { name: client })).toBeInTheDocument();
    }
  });

  it("names the damage before ending a wave, and only acts on confirm", async () => {
    // "Are you sure?" teaches people to click through. "Revoke 2 keys, release 1 lease?" is a
    // decision — and the count has to arrive BEFORE anything is destroyed.
    fleet.data = { ...BASE, total: 1, agents: [AGENT] };
    api.endWavePreview.mockResolvedValue({ keys: 2, seats: 4, agents: 1, leases: 1, reservations: 3 });
    const user = userEvent.setup();
    renderView();

    await user.click(screen.getByRole("button", { pressed: false, name: /^Wave/ }));
    await user.click(screen.getByRole("button", { name: "End wave" }));

    // Names SEATS as well as keys now: a wave owns seats, and under enrolment they are the
    // part that actually stops the fleet. A confirm that counted only keys would understate
    // the damage on every wave issued since PRD-19.
    // Names the WAVE as well as the damage: with more than one wave in flight, "revoke 2 keys"
    // does not say whose. Matched on the paragraph's full text because the wave sits in its
    // own span — a substring query would pass on a sentence that never mentions the wave.
    const line = await screen.findByText(
      (_, el) => el?.tagName === "P"
        && /End wave-1 in core: revoke 4 seats and 2 wave-tagged keys, release 1 lease and 3 reservations\?/
          .test(el.textContent ?? ""),
    );
    expect(line).toBeInTheDocument();
    expect(screen.getByText(/release 1 lease and 3 reservations/)).toBeInTheDocument();
    // The irreversible confirm names the object Settings mints. "Credential" here is the
    // two-surfaces mix: an operator cannot tell whether their API key is the one that dies.
    expect(screen.getByText(/Your own API key is untouched/)).toBeInTheDocument();
    expect(screen.queryByText(/Your own credential is untouched/)).not.toBeInTheDocument();
    expect(api.endWave).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "End wave-1" }));
    await waitFor(() => expect(api.endWave).toHaveBeenCalledWith("core", "wave-1"));
  });

  it("gives each client its own connect snippet, not one command for all", async () => {
    // THE bug from the first real walk: a two-branch stub handed `claude mcp add` to Codex,
    // Grok and opencode alike, so three of five clients were told to run a command that does
    // not exist for them. An acceptance criterion of D5 is "no hand-edited config".
    api.mintFleetKey.mockResolvedValue({
      id: "k1", plaintext: "gb_sk_secret", role: "worker", wave: "wave-1", prefix: "gb_sk_ab",
    });
    const user = userEvent.setup();
    const { container } = renderView();
    await openLegacyWaveKey(user);
    await user.click(screen.getByRole("button", { name: /Mint a worker wave key/ }));
    await screen.findByText(/Connect an agent · MCP/);

    const seen = new Set<string>();
    for (const client of ["Claude Code", "Codex", "Cursor", "opencode"]) {
      await user.click(screen.getByRole("button", { name: client }));
      // McpInstall's own <pre>, not the Key or Prime blocks beside it — those correctly do
      // not vary by client, and reading one of them made this assert nothing.
      const el = container.querySelector("pre.max-h-56");
      seen.add(el?.textContent ?? "");
    }

    expect(seen.size).toBe(4);
    expect([...seen].filter((s) => s.includes("claude mcp add"))).toHaveLength(1);
  });

  it("cancelling the confirm destroys nothing", async () => {
    fleet.data = { ...BASE, total: 1, agents: [AGENT] };
    api.endWavePreview.mockResolvedValue({ keys: 1, agents: 1, leases: 0, reservations: 0 });
    const user = userEvent.setup();
    renderView();
    await openWave(user);

    await user.click(screen.getByRole("button", { name: "End wave" }));
    await user.click(await screen.findByRole("button", { name: "Cancel" }));

    expect(api.endWave).not.toHaveBeenCalled();
  });

  it("lets you pick WHICH wave to end, and never shows one wave's damage against another", async () => {
    // Ending a wave is irreversible. With two waves in flight, a dialog that reads "revoke 2
    // keys" without naming whose is an invitation to end the wrong cohort — and stale counts
    // behind a new selection are worse still, because they look authoritative.
    fleet.data = {
      ...BASE, total: 1, agents: [AGENT],
      waves: ["wave-2", "wave-1"],
      seats: [{ id: "s1", role: "worker", wave: "wave-1", state: "unused", consumed_by: null,
                reissued_from: null, expires_at: null },
              { id: "s2", role: "worker", wave: "wave-2", state: "unused", consumed_by: null,
                reissued_from: null, expires_at: null }],
    };
    api.endWavePreview
      .mockResolvedValueOnce({ keys: 0, seats: 1, agents: 1, leases: 0, reservations: 0 })
      .mockResolvedValueOnce({ keys: 9, seats: 7, agents: 3, leases: 2, reservations: 1 });
    const user = userEvent.setup();
    renderView();

    await user.click(screen.getByRole("button", { pressed: false, name: /^Wave/ }));
    await user.click(screen.getByRole("button", { name: "End wave" }));
    await screen.findByRole("button", { name: "End wave-2" });   // newest by default

    await user.click(screen.getByRole("button", { name: "wave-1" }));

    // The counts followed the selection rather than lingering from wave-2.
    const line = await screen.findByText(
      (_, el) => el?.tagName === "P" && /End wave-1 in core: revoke 7 seats and 9 wave-tagged keys/.test(el.textContent ?? ""),
    );
    expect(line).toBeInTheDocument();
    expect(api.endWavePreview).toHaveBeenLastCalledWith("core", "wave-1");

    await user.click(screen.getByRole("button", { name: "End wave-1" }));
    await waitFor(() => expect(api.endWave).toHaveBeenCalledWith("core", "wave-1"));
  });

  it("hides the previous wave's counts while a new one is being read", async () => {
    // The dangerous middle state: you pick wave-1, the request is in flight, and the dialog
    // still shows wave-2's numbers under the new label. That reads as authoritative and is
    // wrong. Needs a DEFERRED mock — with an instantly-resolving one the in-flight state
    // never exists, and a sabotage that reinstates stale counts passes unnoticed.
    fleet.data = {
      ...BASE, total: 1, agents: [AGENT],
      waves: ["wave-2", "wave-1"],
      seats: [{ id: "s1", role: "worker", wave: "wave-1", state: "unused", consumed_by: null,
                reissued_from: null, expires_at: null },
              { id: "s2", role: "worker", wave: "wave-2", state: "unused", consumed_by: null,
                reissued_from: null, expires_at: null }],
    };
    let release!: (v: unknown) => void;
    api.endWavePreview
      .mockResolvedValueOnce({ keys: 9, seats: 7, agents: 3, leases: 2, reservations: 1 })
      .mockReturnValueOnce(new Promise((r) => { release = r; }));
    const user = userEvent.setup();
    renderView();

    await user.click(screen.getByRole("button", { pressed: false, name: /^Wave/ }));
    await user.click(screen.getByRole("button", { name: "End wave" }));
    await screen.findByText((_, el) => el?.tagName === "P" && /revoke 7 seats/.test(el.textContent ?? ""));

    await user.click(screen.getByRole("button", { name: "wave-1" }));

    // In flight: wave-2's numbers must be gone, and the destructive button unavailable.
    expect(screen.queryByText((_, el) => el?.tagName === "P" && /revoke 7 seats/.test(el.textContent ?? "")))
      .not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "End wave-1" })).toBeDisabled();

    release({ keys: 0, seats: 1, agents: 1, leases: 0, reservations: 0 });
    // A wave with no keys must not say "0 keys". Under enrolment that is every new wave, and
    // a permanent zero clause buries the number that does matter behind one that never will.
    await screen.findByText((_, el) => el?.tagName === "P" && /revoke 1 seat, release/.test(el.textContent ?? ""));
  });

  it("collapses spent seats and revoked credentials instead of listing them forever", async () => {
    // After ending a wave the seats list was 19 dead rows deep and the two that still mattered
    // were invisible in it. Spent is history: kept reachable, because the chain of who took
    // what is the audit trail, but not competing with what is live.
    const seat = (id: string, state: string) => ({
      id, role: "worker", wave: "wave-1", state, consumed_by: null,
      reissued_from: null, expires_at: null,
    });
    fleet.data = {
      ...BASE,
      seats: [seat("live", "unused"), seat("gone", "revoked"), seat("old", "expired")],
      credentials: [
        { id: "k1", name: "yours", prefix: "gb_sk_aaaa", wave: null, revoked: false,
          posture: null, roles: [], agents: 1, expires_at: null },
        { id: "k2", name: "spent", prefix: "gb_sk_bbbb", wave: "wave-1", revoked: true,
          posture: null, roles: [], agents: 0, expires_at: null },
      ],
    };
    const user = userEvent.setup();
    renderView();
    await openWave(user);

    // Asserting the TOGGLE exists proves nothing — the rows have to actually be gone. The
    // first version of this checked only the toggle, and a sabotage that re-listed every seat
    // inline passed it.
    expect(screen.queryByText("revoked")).not.toBeInTheDocument();
    expect(screen.queryByText("expired")).not.toBeInTheDocument();
    expect(screen.getByText("unused")).toBeInTheDocument();

    await user.click(screen.getByText(/Show 2 spent/));
    expect(screen.getByText("revoked")).toBeInTheDocument();
    expect(screen.getByText("expired")).toBeInTheDocument();
    // The sweep names what it will actually take: unused AND expired, never consumed.
    expect(screen.getByText(/Clear the 2 unredeemed/)).toBeInTheDocument();

    // Credentials live on the ROSTER tab now, so this is a tab switch BACK, not onward.
    await user.click(screen.getByRole("button", { name: /^Connections/ }));
    expect(screen.getByText("gb_sk_aaaa")).toBeInTheDocument();
    expect(screen.queryByText("gb_sk_bbbb")).not.toBeInTheDocument();
    await user.click(screen.getByText(/Show 1 revoked/));
    expect(screen.getByText("gb_sk_bbbb")).toBeInTheDocument();
  });

  it("offers to clear EXPIRED credentials, and never merely unused ones", async () => {
    // "Unused" is the tempting second signal and is a trap: a key minted minutes ago for a
    // machine nobody has set up yet has never been used, and sweeping on that would revoke an
    // operator's own setup before they finished it. Expiry is unambiguous.
    const cred = (id: string, expires: string | null) => ({
      id, name: id, prefix: `gb_sk_${id}`, wave: null, revoked: false,
      posture: null, roles: [], agents: 0, expires_at: expires,
    });
    fleet.data = {
      ...BASE,
      credentials: [cred("dead", "2020-01-01T00:00:00Z"), cred("fresh", null)],
    };
    const user = userEvent.setup();
    renderView();

    await user.click(screen.getByText(/Revoke the 1 expired/));

    await waitFor(() => expect(api.revokeExpiredKeys).toHaveBeenCalledWith("core"));
    // The never-used one is still listed and was not swept.
    expect(screen.getByText("gb_sk_fresh")).toBeInTheDocument();
  });

  it("hides End wave entirely when no wave owns anything", async () => {
    // The state the walk was actually in: three waves existed, none had a single live seat or
    // key between them, and the selector cheerfully offered all three. Ending history is not
    // an action — and a destructive control that is always available teaches you to ignore it.
    fleet.data = { ...BASE, total: 3, agents: [AGENT], waves: [] };
    renderView();

    expect(screen.queryByRole("button", { name: "End wave" })).not.toBeInTheDocument();
  });

  it("lists only running drains, each linking to its own run report", async () => {
    runsData = { runs: [
      { id: "r1", name: "wave-9 drain", scope: "core", outcome: "running" },
      { id: "r2", name: "old drain", scope: "core", outcome: "drained" },
    ] };
    fleet.data = { ...BASE, online: 1, total: 9, agents: [{ ...AGENT }] };
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { pressed: false, name: /^Wave/ }));
    const list = await screen.findByTestId("running-drains");
    expect(list.textContent).toContain("wave-9 drain");
    expect(list.textContent).not.toContain("old drain");
    expect(screen.getByRole("link", { name: "Run report for wave-9 drain" })).toHaveAttribute("href", "/runs?run=r1");
    expect(screen.queryByRole("link", { name: /old drain/ })).not.toBeInTheDocument();
    runsData = { runs: [] };
  });

  it("shows online now / seen this week, never a lifetime total", async () => {
    fleet.data = { ...BASE, online: 1, total: 57, agents: [{ ...AGENT }] };
    renderView();
    expect(await screen.findByText(/1 online now · 1 seen this week/)).toBeInTheDocument();
    expect(screen.queryByText(/57/)).not.toBeInTheDocument();
  });

  it("does not offer End wave on the roster tab", async () => {
    fleet.data = { ...BASE, waves: ["wave-1"] };
    renderView();
    expect(screen.queryByRole("button", { name: "End wave" })).not.toBeInTheDocument();
  });

  it("shows End wave as soon as one does", async () => {
    fleet.data = { ...BASE, total: 3, agents: [AGENT], waves: ["wave-4"] };
    const user = userEvent.setup();
    renderView();
    await openWave(user);

    expect(screen.getByRole("button", { name: "End wave" })).toBeInTheDocument();
  });

  describe("offline agents (GRPH-2213)", () => {
    // Fleets are ephemeral: the roster opens on who is here NOW. Every offline agent — even
    // one still holding work — is behind "Show offline", and a notice names the holders so a
    // lease nobody can finish is not hidden silently.
    const agent = (id: string, state: string, daysAgo: number, extra = {}) => ({
      ...AGENT, id, key: id, state, holdings: [], branch_orphaned: false,
      last_seen_at: new Date(Date.now() - daysAgo * 86_400_000).toISOString(), ...extra,
    });
    const mixed = () => ({
      ...BASE,
      agents: [
        agent("GB-IDLE", "offline", 1),                                     // offline, idle, most recent
        agent("GB-A1", "working", 0),                                        // online
        agent("GB-HOLD", "offline", 9,
              { holdings: [{ id: "GB-7", title: "x", status: "in_progress" }] }),
        agent("GB-ORPH", "offline", 61, { branch_orphaned: true }),
      ],
    });
    const rowIds = () => screen.queryAllByTestId("agent-row").map(
      (r) => ["GB-A1", "GB-IDLE", "GB-HOLD", "GB-ORPH"].find((id) => r.textContent?.includes(id)));

    it("lists only agents that are not offline by default", () => {
      fleet.data = mixed();
      renderView();
      expect(rowIds()).toEqual(["GB-A1"]);
      expect(screen.getByRole("button", { name: "Show offline (3)" }))
        .toHaveAttribute("aria-expanded", "false");
    });

    it("lists every offline agent behind the toggle, holders first", async () => {
      fleet.data = mixed();
      const user = userEvent.setup();
      renderView();
      await user.click(screen.getByRole("button", { name: "Show offline (3)" }));
      expect(rowIds()).toEqual(["GB-A1", "GB-HOLD", "GB-ORPH", "GB-IDLE"]);
      await user.click(screen.getByRole("button", { name: "Hide offline (3)" }));
      expect(rowIds()).toEqual(["GB-A1"]);
    });

    it("starts with the toggle off on every page load", async () => {
      fleet.data = mixed();
      const user = userEvent.setup();
      const first = renderView();
      await user.click(screen.getByRole("button", { name: "Show offline (3)" }));
      expect(rowIds()).toContain("GB-IDLE");
      first.unmount();
      renderView();
      expect(rowIds()).toEqual(["GB-A1"]);
      expect(screen.getByRole("button", { name: "Show offline (3)" })).toBeInTheDocument();
    });

    it("names offline agents still holding work, and the notice opens the toggle", async () => {
      fleet.data = mixed();
      const user = userEvent.setup();
      renderView();
      const notice = screen.getByTestId("offline-holding-notice");
      // GRPH-2226: GB-ORPH has a branch but no lease, so it is not a holder.
      expect(notice).toHaveTextContent("1 offline agent still holds work");
      expect(screen.getByTestId("offline-orphaned-notice"))
        .toHaveTextContent("1 offline agent left an orphaned branch");
      await user.click(notice);
      expect(rowIds()).toEqual(["GB-A1", "GB-HOLD", "GB-ORPH", "GB-IDLE"]);
      expect(screen.queryByTestId("offline-holding-notice")).toBeNull();
    });

    it("counts only offline agents holding a claim or review claim (GRPH-2226)", () => {
      const held = { holdings: [{ id: "GB-7", title: "x", status: "in_progress" }] };
      const reviewing = { holdings: [{ id: "GB-8", title: "y", status: "review" }] };
      fleet.data = { ...BASE, agents: [agent("GB-H1", "offline", 2, held),
                                       agent("GB-H2", "offline", 3, reviewing),
                                       agent("GB-ORPH", "offline", 61, { branch_orphaned: true })] };
      renderView();
      expect(screen.getByTestId("offline-holding-notice"))
        .toHaveTextContent("2 offline agents still hold work");
    });

    it("says nothing is held when offline agents only have orphaned branches (GRPH-2226)", () => {
      fleet.data = { ...BASE, agents: [agent("GB-A1", "working", 0)],
                     collapsed: { count: 7352, by_state: { offline: 7352 }, by_role: {},
                                  by_kind: { quiet: 0, orphaned: 7352 }, recent_seconds: 3600 } };
      renderView();
      expect(screen.queryByTestId("offline-holding-notice")).toBeNull();
      expect(screen.queryByText(/still hold/)).toBeNull();
      expect(screen.getByTestId("offline-orphaned-notice"))
        .toHaveTextContent("7352 offline agents left an orphaned branch");
    });

    it("shows no notice when no offline agent holds anything", () => {
      fleet.data = { ...BASE, agents: [agent("GB-A1", "working", 0), agent("GB-IDLE", "offline", 1)] };
      renderView();
      expect(screen.queryByTestId("offline-holding-notice")).toBeNull();
    });

    it("no longer says offline agents fade rather than vanish", () => {
      fleet.data = mixed();
      renderView();
      expect(screen.queryByText(/fade rather than vanish/)).toBeNull();
    });
  });

  it("names the tab for what it carries: connections, not just the agent roster", async () => {
    // The tab holds the agent roster AND the credentials that can reach the project. "Roster"
    // named only the first half — and when asked, the person who built this workflow read
    // "roster" as meaning the MCP configs, which is the other half. One question, one name.
    fleet.data = { ...BASE, agents: [AGENT], total: 1 };
    renderView();

    expect(screen.getByRole("button", { name: /^Connections/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Roster \(/ })).not.toBeInTheDocument();
    // The agent list inside it is still a roster — that section keeps the word that fits it.
    expect(screen.getByText("Roster")).toBeInTheDocument();
  });

  it("points at waiting review work from the other tabs, and takes you there", async () => {
    // The cost of tabbing this page is that the review queue can be buried, and a queue nobody
    // notices is a fleet quietly stalled. The count rides the tab label AND the other tabs say
    // it in a sentence — a number is easy to miss when you are looking at something else.
    fleet.data = {
      ...BASE, total: 1, agents: [AGENT],
      review_queue: [{ id: "GB-3", key: "GB-3", title: "thing", branch: "b",
                       built_by: "GB-A1", built_by_label: "opus", reviewed_by: null }],
    };
    const user = userEvent.setup();
    renderView();

    expect(screen.getByRole("button", { name: /^Work \(1 in review\)/ })).toBeInTheDocument();
    await user.click(screen.getByRole("button", {
      name: (_, el) => /1\s*items? waiting for review/.test(el.textContent ?? ""),
    }));

    // It navigated rather than merely informing.
    expect(screen.getByText("thing")).toBeInTheDocument();
    // And the pointer is gone once you are looking at the thing it pointed to.
    expect(screen.queryByRole("button", {
      name: (_, el) => /waiting for review/.test(el.textContent ?? ""),
    })).not.toBeInTheDocument();
  });

  it("says nothing when nothing is waiting", async () => {
    // A permanent banner is one you stop reading, which would cost exactly the attention this
    // is buying.
    fleet.data = { ...BASE, total: 1, agents: [AGENT], review_queue: [] };
    renderView();

    expect(screen.queryByRole("button", {
      name: (_, el) => /waiting for review/.test(el.textContent ?? ""),
    })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Work" })).toBeInTheDocument();
  });

  it("groups un-enrolled agents apart instead of mixing them into the fleet", async () => {
    // An un-enrolled agent is the single-agent posture: legitimate, and simply not a fleet.
    // Grouped BELOW rather than hidden — these are live processes doing work, not history, so
    // the disclosure is about order, not concealment.
    fleet.data = {
      ...BASE, total: 2,
      agents: [
        { ...AGENT, id: "GB-A1", key: "GB-A1", label: "seated", enrolled: true },
        { ...AGENT, id: "GB-A2", key: "GB-A2", label: "solo", enrolled: false },
      ],
    };
    renderView();

    expect(screen.getByText("seated")).toBeInTheDocument();
    expect(screen.getByText("solo")).toBeInTheDocument();
    expect(screen.getByText(/1 un-enrolled/)).toBeInTheDocument();
    expect(screen.getByText(/API key, no seat/)).toBeInTheDocument();
  });

  it("dismisses an agent, and offers to put it back", async () => {
    fleet.data = {
      ...BASE, total: 2,
      agents: [
        { ...AGENT, id: "GB-A1", key: "GB-A1", label: "live one" },
        { ...AGENT, id: "GB-A9", key: "GB-A9", label: "done with", dismissed: true },
      ],
    };
    const user = userEvent.setup();
    renderView();

    // Dismissed rows are out of the roster entirely until asked for.
    expect(screen.queryByText("done with")).not.toBeInTheDocument();
    await user.click(screen.getByText(/Show 1 dismissed/));
    expect(screen.getByText("done with")).toBeInTheDocument();

    // And the action reverses, because hiding is a view decision rather than a verdict.
    await user.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(api.dismissAgent).toHaveBeenCalledWith("GB-A9", true));

    await user.click(screen.getAllByRole("button", { name: "Dismiss" })[0]);
    await waitFor(() => expect(api.dismissAgent).toHaveBeenCalledWith("GB-A1", false));
  });

  // ---- a seat names its project (GRPH-476) --------------------------------------------

  it("says which project it is about to mint into, on the button", () => {
    // `ProjectBar` already shows the active project in the page chrome — and an operator who
    // has misread which project is active will misread it there too. This is at the point of
    // action, which is where it was missing both times seats went to the wrong project.
    fleet.data = { ...BASE, seats: [], keys: [] };
    renderView();
    fireEvent.click(screen.getByRole("button", { name: /^Wave/ }));
    expect(screen.getByRole("button", { name: /Issue the seats into core/ })).toBeInTheDocument();
  });

  it("puts the project ON the seat, not only on the page", async () => {
    // THE one that matters. A seat used to leave this page carrying a role and nothing else,
    // so a mis-mint was undetectable from the code — diagnosing it meant querying the live
    // `enrolments` table. And it is written as a CHECK the receiving agent can run, which is
    // the only step in the chain that catches this without a human noticing first.
    const user = userEvent.setup();
    api.issueSeats.mockResolvedValue({ seats: [{ id: 1, role: "worker", code: "WORKER-AAA111" }] });
    fleet.data = { ...BASE, seats: [], keys: [] };
    renderView();

    await user.click(screen.getByRole("button", { name: /^Wave/ }));
    await user.click(screen.getByRole("button", { name: "+ worker" }));
    await user.click(screen.getByRole("button", { name: /Issue the seats into core/ }));

    const block = await screen.findByText(/This seat is for the core project/);
    expect(block.textContent).toContain("get_context");
    expect(block.textContent).toContain("WORKER-AAA111");
  });

  it("labels each copied seat with the project as well as the role", async () => {
    const user = userEvent.setup();
    api.issueSeats.mockResolvedValue({ seats: [{ id: 2, role: "planner", code: "PLANNER-BBB222" }] });
    fleet.data = { ...BASE, seats: [], keys: [] };
    renderView();

    await user.click(screen.getByRole("button", { name: /^Wave/ }));
    await user.click(screen.getByRole("button", { name: "+ planner" }));
    await user.click(screen.getByRole("button", { name: /Issue the seats into core/ }));

    expect(await screen.findByText(/planner for core — prompt \+ seat, shown once/))
      .toBeInTheDocument();
  });

  // ---- handing the seats to a supervisor (GRPH-556) -----------------------------------

  async function _issueTwo(user: ReturnType<typeof userEvent.setup>) {
    api.issueSeats.mockResolvedValue({ wave: "wave-7", seats: [
      { id: 1, role: "worker", code: "WORKER-AAA111" },
      { id: 2, role: "reviewer", code: "REVIEWER-BBB222" },
    ] });
    fleet.data = { ...BASE, seats: [], keys: [] };
    renderView();
    await user.click(screen.getByRole("button", { name: /^Wave/ }));
    await user.click(screen.getByRole("button", { name: "+ worker" }));
    await user.click(screen.getByRole("button", { name: /Issue the seats into/ }));
    await screen.findByText(/worker for core/);
  }

  it("offers nothing about supervisors until seats exist", async () => {
    // An empty advanced panel is noise on the flow that is still primary. Seat mode — paste a
    // prompt into a terminal — remains the normal way to run a fleet.
    const user = userEvent.setup();
    fleet.data = { ...BASE, seats: [], keys: [] };
    renderView();
    await user.click(screen.getByRole("button", { name: /^Wave/ }));
    expect(screen.queryByText(/under a supervisor/)).not.toBeInTheDocument();
  });

  it("tells you how to install the supervisor it just handed you a command for", async () => {
    // The panel handed over `gbfleet up …` and never said how to GET gbfleet, which makes the
    // handoff complete only for somebody who already had it — and the people who need a
    // handoff most are exactly the ones who do not.
    const user = userEvent.setup();
    await _issueTwo(user);
    await user.click(screen.getByText(/under a supervisor/));

    expect(screen.getByText("Install the supervisor, if you have not")).toBeInTheDocument();
    expect(screen.getByText("uv tool install graphban-fleet")).toBeInTheDocument();
    // And the terminal client, which is a separate package for a reason worth stating.
    expect(screen.getByText("uv tool install graphban-cli")).toBeInTheDocument();
  });

  it("keeps the supervisor path collapsed", async () => {
    const user = userEvent.setup();
    await _issueTwo(user);
    expect(screen.getByText(/under a supervisor/)).toBeInTheDocument();
    expect(screen.queryByText(/seats\.txt/)).not.toBeInTheDocument();
  });

  it("hands over a seats file gbfleet can read unmodified", async () => {
    // THE point. `gbfleet up --seats-file` splits on lines and redeems each one, so the file
    // must be codes and nothing else — a role label or a comment is a code it would try to
    // consume. Before this, the codes existed only inside prose prompts.
    const user = userEvent.setup();
    await _issueTwo(user);
    await user.click(screen.getByText(/under a supervisor/));

    const block = screen.getByText((_, el) =>
      el?.tagName === "PRE" && el.textContent === "WORKER-AAA111\nREVIEWER-BBB222");
    expect(block).toBeInTheDocument();
  });

  it("fills the command in with the real wave and adapter", async () => {
    const user = userEvent.setup();
    await _issueTwo(user);
    await user.click(screen.getByText(/under a supervisor/));

    const cmd = screen.getByText((_, el) =>
      el?.tagName === "PRE" && (el.textContent ?? "").includes("gbfleet up"));
    expect(cmd.textContent).toContain("--seats-file seats.txt");
    expect(cmd.textContent).toContain("--adapter claude");
    expect(cmd.textContent).toContain("--wave wave-7");
    // THE CALL (GRPH-556 bounce). `--server \S+` matched any token, including a dummy URL
    // substituted for window.location.origin — the value SupervisorHandoff interpolates.
    expect(cmd.textContent).toContain(`--server ${window.location.origin}`);
  });

  it("only offers adapters the supervisor can resolve", async () => {
    // The UI must not advertise a vendor `gbfleet up` would refuse at startup. `codex` is
    // declared-and-unimplemented there, so it is absent here too.
    const user = userEvent.setup();
    await _issueTwo(user);
    await user.click(screen.getByText(/under a supervisor/));

    for (const a of ["claude", "cursor-agent", "gbagent", "grok"]) {
      expect(screen.getByRole("button", { name: a })).toBeInTheDocument();
    }
    expect(screen.queryByRole("button", { name: "codex" })).not.toBeInTheDocument();
  });

  it("says the supervisor needs an API key rather than a seat", async () => {
    // The first thing an operator gets wrong: seats are for the CHILDREN. Handing the
    // supervisor a seat, or a child the key, both fail confusingly.
    const user = userEvent.setup();
    await _issueTwo(user);
    await user.click(screen.getByText(/under a supervisor/));

    const note = screen.getByText(/not\s+a seat/);
    expect(note.textContent).toMatch(/API key/);
    expect(note.textContent).toMatch(/Fleet admin/);
  });

  it("points the supervisor path at the measured-model document", async () => {
    // GRPH-557. The finding is in docs/fleet-adapters.md. A pointer nobody asserts
    // is the walk-record problem again: operators never leave this panel for it.
    const user = userEvent.setup();
    await _issueTwo(user);
    await user.click(screen.getByText(/under a supervisor/));
    expect(screen.getByText("docs/fleet-adapters.md")).toBeInTheDocument();
  });

  it("says what a wave is where the wave is named", async () => {
    const user = userEvent.setup();
    fleet.data = { ...BASE, seats: [], keys: [] };
    renderView();
    await user.click(screen.getByRole("button", { name: /^Wave/ }));
    expect(screen.getByText(/branch prefix/)).toBeInTheDocument();
  });

  it("declares the project in the heading, so every control below it is scoped", () => {
    // The two sweep buttons act on the active project too. Naming it on each would be noise;
    // declaring it once above them is not.
    fleet.data = { ...BASE };
    renderView();
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Fleet");
    expect(screen.getByTestId("place-header-tag")).toHaveTextContent("core");
  });
});


// ---- PRD-37: preferences and policy (criterion 3, the view half) ---------------------------

describe("harness preferences", () => {
  beforeEach(() => {
    api.saveFleetProfile.mockReset();
    api.saveFleetPolicy.mockReset();
    api.clearFleetProfile.mockReset();
    fleet.refetch.mockReset();
  });

  it("says plainly when no profile is recorded rather than showing an empty one as a choice", async () => {
    fleet.data = { ...BASE };
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    expect(screen.getByTestId("fleet-profile-scope").textContent).toMatch(/none recorded/);
    expect(screen.getByTestId("fleet-policy-state").textContent).toMatch(/no constraint/);
  });

  it("renders the stored profile and policy and names the override scope", async () => {
    fleet.data = {
      ...BASE,
      profile: { user: "u1", project_id: "core", scope: "project", defaults: ["gbagent", "claude"],
                 weights: { cost: 1, quality: 0.25 }, excludes: ["grok"], updated_at: null },
      policy: { local_only: true, reviewer_cross_vendor: false, allowed_harnesses: ["gbagent"] },
    };
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    expect(screen.getByTestId("fleet-profile-scope").textContent).toMatch(/override for core/);
    expect((screen.getByLabelText("Default harnesses") as HTMLInputElement).value).toBe("gbagent, claude");
    expect((screen.getByLabelText("Excluded harnesses") as HTMLInputElement).value).toBe("grok");
    expect((screen.getByLabelText("Weight cost") as HTMLInputElement).value).toBe("1");
    expect((screen.getByLabelText("Allowed harnesses") as HTMLInputElement).value).toBe("gbagent");
    expect((screen.getByLabelText(/Local only/) as HTMLInputElement).checked).toBe(true);
    expect(screen.getByRole("button", { name: /Remove override/ })).toBeTruthy();
  });

  it("saves the profile with parsed names and weights, then refetches the fleet read", async () => {
    fleet.data = { ...BASE };
    api.saveFleetProfile.mockResolvedValue({ scope: "default" });
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    await user.type(screen.getByLabelText("Default harnesses"), "gbagent, claude");
    await user.type(screen.getByLabelText("Weight cost"), "1");
    await user.click(screen.getByRole("button", { name: /Save profile/ }));
    await waitFor(() => expect(api.saveFleetProfile).toHaveBeenCalledTimes(1));
    expect(api.saveFleetProfile.mock.calls[0][0]).toEqual({
      project_id: null, defaults: ["gbagent", "claude"], excludes: [], weights: { cost: 1 },
      budget_tokens: null, mix: null,
    });
    expect(fleet.refetch).toHaveBeenCalled();
    expect(screen.getByRole("status").textContent).toMatch(/Saved as your default/);
  });

  it("saves an override for the active project when asked, and the policy with the project id", async () => {
    fleet.data = { ...BASE };
    api.saveFleetProfile.mockResolvedValue({ scope: "project" });
    api.saveFleetPolicy.mockResolvedValue({ project_id: "core", policy: { local_only: true, reviewer_cross_vendor: false, allowed_harnesses: [] } });
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    await user.click(screen.getByLabelText(/Save for core only/));
    await user.click(screen.getByRole("button", { name: /Save profile/ }));
    await waitFor(() => expect(api.saveFleetProfile).toHaveBeenCalledTimes(1));
    expect(api.saveFleetProfile.mock.calls[0][0].project_id).toBe("core");

    await user.click(screen.getByLabelText(/Local only/));
    await user.click(screen.getByRole("button", { name: /Save policy/ }));
    await waitFor(() => expect(api.saveFleetPolicy).toHaveBeenCalledTimes(1));
    expect(api.saveFleetPolicy.mock.calls[0][0]).toEqual({
      project_id: "core", local_only: true, reviewer_cross_vendor: false, allowed_harnesses: [],
    });
  });

  it("saves budget_tokens and policy caps from the preferences boxes", async () => {
    fleet.data = { ...BASE };
    api.saveFleetProfile.mockResolvedValue({ scope: "default" });
    api.saveFleetPolicy.mockResolvedValue({
      project_id: "core",
      policy: { local_only: false, reviewer_cross_vendor: false, allowed_harnesses: [],
                caps: { per_item_tokens: 120000 } },
    });
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    await user.type(screen.getByLabelText("Budget tokens"), "50000");
    await user.click(screen.getByRole("button", { name: /Save profile/ }));
    await waitFor(() => expect(api.saveFleetProfile).toHaveBeenCalledTimes(1));
    expect(api.saveFleetProfile.mock.calls[0][0].budget_tokens).toBe(50000);
    expect(api.saveFleetProfile.mock.calls[0][0].mix).toBeNull();

    await user.type(screen.getByLabelText("Per-item token cap"), "120000");
    await user.click(screen.getByRole("button", { name: /Save policy/ }));
    await waitFor(() => expect(api.saveFleetPolicy).toHaveBeenCalledTimes(1));
    expect(api.saveFleetPolicy.mock.calls[0][0].caps).toEqual({ per_item_tokens: 120000 });
  });

  it("saves mix shares from harness:share text and null when the field is cleared", async () => {
    fleet.data = { ...BASE };
    api.saveFleetProfile.mockResolvedValue({ scope: "default" });
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    await user.type(screen.getByLabelText("Mix shares"), "claude:0.5, grok:0.5");
    await user.click(screen.getByRole("button", { name: /Save profile/ }));
    await waitFor(() => expect(api.saveFleetProfile).toHaveBeenCalledTimes(1));
    expect(api.saveFleetProfile.mock.calls[0][0].mix).toEqual({ claude: 0.5, grok: 0.5 });

    api.saveFleetProfile.mockClear();
    await user.clear(screen.getByLabelText("Mix shares"));
    await user.click(screen.getByRole("button", { name: /Save profile/ }));
    await waitFor(() => expect(api.saveFleetProfile).toHaveBeenCalledTimes(1));
    expect(api.saveFleetProfile.mock.calls[0][0].mix).toBeNull();
  });

  it("shows the server's refusal instead of pretending the save happened", async () => {
    fleet.data = { ...BASE };
    api.saveFleetProfile.mockRejectedValue(new Error("weight cost must be between 0 and 1, got 1.5"));
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    await user.click(screen.getByRole("button", { name: /Save profile/ }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toMatch(/between 0 and 1/));
    expect(fleet.refetch).not.toHaveBeenCalled();
  });

  it("refuses to save per_period_tokens without a period — ProfileInvalid on the server", async () => {
    // D20 trap: per_period_tokens without a period is a number without a denominator.
    // The server refuses it as ProfileInvalid; the form must not let you get that far.
    // Sabotage: omit period from the save payload when per_period_tokens is set — this test
    // must fail if the guard is removed.
    fleet.data = { ...BASE };
    api.saveFleetPolicy.mockResolvedValue({
      project_id: "core",
      policy: { local_only: false, reviewer_cross_vendor: false, allowed_harnesses: [],
                caps: { per_period_tokens: 500000, period: "week" } },
    });
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    await user.type(screen.getByLabelText("Per-period token cap"), "500000");
    await user.click(screen.getByRole("button", { name: /Save policy/ }));
    // The form refused, not the server.
    expect(api.saveFleetPolicy).not.toHaveBeenCalled();
    expect(screen.getByRole("alert").textContent).toMatch(/needs a period/);
  });

  it("saves per_period_tokens with a period in the caps payload", async () => {
    fleet.data = { ...BASE };
    api.saveFleetPolicy.mockResolvedValue({
      project_id: "core",
      policy: { local_only: false, reviewer_cross_vendor: false, allowed_harnesses: [],
                caps: { per_period_tokens: 500000, period: "week" } },
    });
    const user = userEvent.setup();
    renderView();
    await openWave(user);
    await user.type(screen.getByLabelText("Per-period token cap"), "500000");
    await user.selectOptions(screen.getByTestId("fleet-policy-period"), "week");
    await user.click(screen.getByRole("button", { name: /Save policy/ }));
    await waitFor(() => expect(api.saveFleetPolicy).toHaveBeenCalledTimes(1));
    expect(api.saveFleetPolicy.mock.calls[0][0].caps).toEqual({
      per_period_tokens: 500000, period: "week",
    });
  });
});


describe("Fleet.v1 stays the roster", () => {
  it("does not mix the catalog into this page", () => {
    fleet.data = {
      ...BASE,
      matrix: { rows: [{ harness: "gbagent", model: "qwen3.6", vendor: "gbagent",
                         lane: "any", tier: "cheap", status: "verified",
                         cost_class: "local", local: true }] },
    };
    renderView();
    expect(screen.getByTestId("fleet-v1")).toBeInTheDocument();
    expect(screen.queryByTestId("fleet-matrix")).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Harness config/ })).toHaveAttribute("aria-selected", "false");
    expect(screen.getByRole("link", { name: "Outposts" })).toHaveAttribute("href", "/outposts");
  });

  it("names itself Fleet with no project tag, links Harness performance before Outposts, and is left-aligned", () => {
    renderView();
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Fleet");
    const perf = screen.getByRole("link", { name: "Harness performance" });
    const outposts = screen.getByRole("link", { name: "Outposts" });
    expect(Boolean(perf.compareDocumentPosition(outposts) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    const body = screen.getByTestId("fleet-content");
    // Full pane, like Tracker and Harness (GRPH-2155): no capped column.
    expect(body.className).not.toMatch(/max-w-/);
    expect(body.className).not.toContain("mx-auto");
  });
});


// ---- GRPH-774: the human above the fleet ------------------------------------------------

describe("re-tasking an agent", () => {
  it("offers only the roles the SERVER lists", async () => {
    // PRD-39 reduced the role set to two, and a hard-coded third here offered a role every
    // save then refused — which is what turned main red.
    fleet.data = { ...BASE, roles: ["planner", "worker"], online: 1, total: 1,
                   by_role: { planner: 0, worker: 1 }, agents: [AGENT] };
    renderView();
    const select = await screen.findByTestId("agent-role");
    expect([...select.querySelectorAll("option")].map((o) => o.textContent))
      .toEqual(["planner", "worker"]);
  });

  it("keeps showing an agent's current role even when the server no longer offers it", async () => {
    // Otherwise the selector renders as though the agent held a different role than it does.
    fleet.data = { ...BASE, roles: ["planner", "worker"], online: 1, total: 1, by_role: {},
                   agents: [{ ...AGENT, active_role: "reviewer" }] };
    renderView();
    const select = await screen.findByTestId("agent-role");
    expect(select).toHaveValue("reviewer");
    expect([...select.querySelectorAll("option")].map((o) => o.textContent))
      .toContain("reviewer");
  });

  it("offers a role selector on a roster row", async () => {
    fleet.data = { ...BASE, online: 1, total: 1,
                   by_role: { planner: 0, worker: 1, reviewer: 0 }, agents: [AGENT] };
    renderView();
    const select = await screen.findByTestId("agent-role");
    expect(select).toHaveValue("worker");
  });

  it("sends the new role and refreshes", async () => {
    fleet.data = { ...BASE, online: 1, total: 1,
                   by_role: { planner: 0, worker: 1, reviewer: 0 }, agents: [AGENT] };
    api.setAgentRole.mockResolvedValueOnce({ agent_id: "GB-A1", active_role: "planner",
                                             takes_effect: "on the agent's next poll" });
    renderView();
    fireEvent.change(await screen.findByTestId("agent-role"), { target: { value: "planner" } });
    await waitFor(() =>
      expect(api.setAgentRole).toHaveBeenCalledWith("GB-A1", "planner",
                                                    "re-tasked from the Fleet view"));
    await waitFor(() => expect(fleet.refetch).toHaveBeenCalled());
  });

  it("offers only the roles THIS AGENT'S credential permits", async () => {
    // GRPH-780, found by the PRD-40 walk. Every fleet key permitted exactly one role, so a
    // selector offering both discovered the ceiling one 409 at a time.
    fleet.data = { ...BASE, roles: ["planner", "worker"], online: 1, total: 1, by_role: {},
                   agents: [{ ...AGENT, credential_roles: ["worker", "planner"] },
                            { ...AGENT, id: "GB-A2", key: "GB-A2",
                              credential_roles: ["worker"] }] };
    renderView();
    const selects = await screen.findAllByTestId("agent-role");
    // The narrow agent gets NO selector at all: one reachable role is not a choice, and a
    // control whose only other option always fails is worse than no control.
    expect(selects).toHaveLength(1);
    expect([...selects[0].querySelectorAll("option")].map((o) => o.textContent))
      .toEqual(["planner", "worker"]);
  });

  it("treats an unrecorded ceiling as unrestricted, not as empty", async () => {
    // "No key to ask" and "no roles permitted" are different facts, and reading the first as
    // the second would silently remove the selector from every agent predating the column.
    fleet.data = { ...BASE, roles: ["planner", "worker"], online: 1, total: 1, by_role: {},
                   agents: [{ ...AGENT, credential_roles: [] }] };
    renderView();
    expect([...(await screen.findByTestId("agent-role")).querySelectorAll("option")]
      .map((o) => o.textContent)).toEqual(["planner", "worker"]);
  });

  it("shows no selector for an all-in-one credential, because narrowing it is not a role change", async () => {
    fleet.data = { ...BASE, online: 1, total: 1, by_role: {},
                   agents: [{ ...AGENT, credential_posture: "single" }] };
    renderView();
    expect(screen.queryByTestId("agent-role")).not.toBeInTheDocument();
  });

  it("surfaces the ceiling's refusal instead of failing silently", async () => {
    fleet.data = { ...BASE, online: 1, total: 1,
                   by_role: { planner: 0, worker: 1, reviewer: 0 }, agents: [AGENT] };
    api.setAgentRole.mockRejectedValueOnce(
      new Error("GB-A1's credential permits only 'worker'"));
    renderView();
    fireEvent.change(await screen.findByTestId("agent-role"), { target: { value: "planner" } });
    expect(await screen.findByText(/credential permits only/)).toBeInTheDocument();
  });

  it("says what an agent was last refused for, rather than showing it as idle", async () => {
    fleet.data = { ...BASE, online: 1, total: 1,
                   by_role: { planner: 0, worker: 1, reviewer: 0 },
                   agents: [{ ...AGENT, state: "idle", last_refusal: {
                     tool: "mint_enrolment", count: 2, at: new Date().toISOString(),
                     reason: "mint_enrolment requires role 'planner'; GB-A1 is registered as 'worker'",
                   } }] };
    renderView();
    const line = await screen.findByTestId("agent-refusal");
    expect(line).toHaveTextContent("refused mint_enrolment ×2");
    expect(line).toHaveTextContent("requires role 'planner'");
  });

  it("shows nothing when the agent has recovered", async () => {
    fleet.data = { ...BASE, online: 1, total: 1,
                   by_role: { planner: 0, worker: 1, reviewer: 0 },
                   agents: [{ ...AGENT, last_refusal: null }] };
    renderView();
    await screen.findByTestId("agent-role");
    expect(screen.queryByTestId("agent-refusal")).not.toBeInTheDocument();
  });

  it("shows a loading state, never the empty state, while the roster is in flight", () => {
    fleet.data = undefined;
    renderView();
    expect(screen.queryByText(/No agents yet/)).toBeNull();
    expect(screen.queryByText(/no agents/i)).toBeNull();
    expect(screen.getByLabelText("Loading table")).toBeTruthy();
  });

  it("still shows the empty state for a resolved roster with zero agents", () => {
    fleet.data = { ...BASE };
    renderView();
    expect(screen.getByText(/No agents yet/)).toBeTruthy();
  });

  it("shows an error state, not the empty state, when the request failed", () => {
    fleet.data = undefined;
    fleet.isError = true;
    renderView();
    expect(screen.queryByText(/No agents yet/)).toBeNull();
    expect(screen.getByText(/retry/i)).toBeTruthy();
  });
});

describe("Fleet drain records (GRPH-2600)", () => {
  beforeEach(() => {
    fleet.data = { ...BASE };
    fleet.isError = false;
  });

  it("calls out a record with no capable merger and names each host", async () => {
    fleet.data = {
      ...BASE,
      drains: [{
        id: "d1", name: "main", capable_merger: false,
        hosts: [{
          host: "box-a", agent_id: "A1", capacity: null, adapters: [],
          seats: 1, leased_items: 1, live: true, seen_at: "2026-12-17T00:00:00+00:00",
          capabilities: ["push"], capabilities_known: true, missing: ["psql", "gh"],
          serves: "all", leases: ["GRPH-1"], holds_merger: false,
        }],
        unjoined: [{ host: "old-box", agent_id: "A9", version: "unknown", scope: "GRPH-P1" }],
      }],
    };
    renderView();
    await openWave(userEvent.setup());
    const record = await screen.findByTestId("drain-record-main");
    expect(record).toHaveTextContent("No live host of main declares gh.");
    expect(record).toHaveTextContent("box-a");
    expect(record).toHaveTextContent("serves all");
    expect(record).toHaveTextContent("capabilities push");
    expect(record).toHaveTextContent("box-a is missing psql, gh");
    expect(record).toHaveTextContent("leases GRPH-1");
    expect(record).toHaveTextContent(
      "old-box (gbfleet unknown) is draining GRPH-P1 and has not joined this record.");
  });

  it("does not treat a missing capable_merger as no capable merger", async () => {
    fleet.data = { ...BASE, drains: [{ id: "d1", name: "main", hosts: [] }] };
    renderView();
    await openWave(userEvent.setup());
    expect(screen.queryByTestId("drain-no-merger")).not.toBeInTheDocument();
    expect(screen.getByTestId("drain-record-main")).toHaveTextContent("No host has declared");
  });

  it("does not read a missing drains key as no records", async () => {
    renderView();
    await openWave(userEvent.setup());
    expect(screen.getByTestId("drain-records-unreported")).toBeInTheDocument();
    expect(screen.queryByTestId("drain-records-empty")).not.toBeInTheDocument();
  });

  it("says there are no records only when the list was empty", async () => {
    fleet.data = { ...BASE, drains: [] };
    renderView();
    await openWave(userEvent.setup());
    expect(screen.getByTestId("drain-records-empty")).toHaveTextContent("No drain records.");
  });
});

describe("Fleet drain GitHub budget (GRPH-2633)", () => {
  const host = (name: string) => ({
    host: name, agent_id: `A-${name}`, capacity: null, adapters: [],
    seats: 1, leased_items: 0, live: true, seen_at: "2026-12-20T00:00:00+00:00",
    capabilities: ["gh", "push"], capabilities_known: true, missing: [],
    serves: "all", leases: [], holds_merger: false,
  });
  const identity = (over = {}) => ({
    identity: "octocat", kind: "person", limit: "graphql",
    reset_at: "2026-12-20T12:00:00+00:00", remaining: 0,
    seen_at: "2026-12-20T11:00:00+00:00", active: true, hosts: ["box-a"],
    ...over,
  });
  const record = (budget: unknown) => ({
    id: "d1", name: "main", hosts: [host("box-a"), host("box-b")],
    github_rate_limits: budget,
  });

  beforeEach(() => {
    fleet.data = { ...BASE };
    fleet.isError = false;
  });

  it("shows the wait and its reset on each affected host, not on the others", async () => {
    fleet.data = { ...BASE, drains: [record({ measured: true, identities: [identity()] })] };
    renderView();
    await openWave(userEvent.setup());
    const a = await screen.findByTestId("drain-host-box-a");
    expect(a).toHaveTextContent(
      "waiting on GitHub's GraphQL limit for octocat until 2026-12-20T12:00:00+00:00");
    const b = screen.getByTestId("drain-host-box-b");
    expect(b).not.toHaveTextContent("waiting on GitHub's");
    expect(screen.queryByTestId("drain-rate-unreported")).not.toBeInTheDocument();
    expect(screen.queryByTestId("drain-rate-clear")).not.toBeInTheDocument();
  });

  it("names the REST limit and says when the reset could not be read", async () => {
    fleet.data = {
      ...BASE,
      drains: [record({ measured: true, identities: [
        identity({ limit: "rest", reset_at: null }),
      ] })],
    };
    renderView();
    await openWave(userEvent.setup());
    expect(await screen.findByTestId("drain-host-rate-limit")).toHaveTextContent(
      "waiting on GitHub's REST limit for octocat until the reset could not be read");
  });

  it("reads an absent budget as not reported, not as no limit", async () => {
    fleet.data = { ...BASE, drains: [{ id: "d1", name: "main", hosts: [host("box-a")] }] };
    renderView();
    await openWave(userEvent.setup());
    expect(await screen.findByTestId("drain-rate-unreported")).toHaveTextContent(
      "GitHub rate limits have not been reported for this record.");
    expect(screen.queryByTestId("drain-rate-clear")).not.toBeInTheDocument();
  });

  it("reads an unmeasured budget as not reported too", async () => {
    fleet.data = { ...BASE, drains: [record({ measured: false, identities: [] })] };
    renderView();
    await openWave(userEvent.setup());
    expect(await screen.findByTestId("drain-rate-unreported")).toBeInTheDocument();
    expect(screen.queryByTestId("drain-rate-clear")).not.toBeInTheDocument();
  });

  it("says nothing holds only when the budget was measured and nothing is active", async () => {
    fleet.data = { ...BASE, drains: [record({ measured: true, identities: [] })] };
    renderView();
    await openWave(userEvent.setup());
    expect(await screen.findByTestId("drain-rate-clear")).toHaveTextContent(
      "Measured. No GitHub rate limit holds this record.");
    expect(screen.queryByTestId("drain-host-rate-limit")).not.toBeInTheDocument();
  });

  it("treats an expired hold as history, not a wait", async () => {
    fleet.data = { ...BASE, drains: [record({ measured: true, identities: [
      identity({ active: false }),
    ] })] };
    renderView();
    await openWave(userEvent.setup());
    expect(await screen.findByTestId("drain-rate-clear")).toBeInTheDocument();
    expect(screen.queryByTestId("drain-host-rate-limit")).not.toBeInTheDocument();
  });
});

describe("FleetView collapsed offline agents (GRPH-1229)", () => {
  const gone = (n: number) => ({ ...AGENT, id: `GB-A${n}`, key: `GB-A${n}`, label: `gone ${n}`,
                                 state: "offline" });
  beforeEach(() => {
    ctx.activeId = "core";
    fleet.data = { ...BASE, collapsed: { count: 2, by_state: { offline: 2 }, by_role: {},
                                         recent_seconds: 86400 } };
    api.fleetCollapsed.mockReset();
    api.dismissAgent.mockReset().mockResolvedValue({});
    api.fleetCollapsed.mockResolvedValue({ total: 2, offset: 0, limit: 100,
                                           agents: [gone(7), gone(8)] });
  });

  it("drops a collapsed row once it is dismissed", async () => {
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (2)" }));
    await screen.findByText("gone 7");
    // The roster holds only the two collapsed rows, in page order.
    await user.click(screen.getAllByRole("button", { name: "Dismiss" })[0]);
    await waitFor(() => expect(screen.queryByText("gone 7")).toBeNull());
    expect(api.dismissAgent).toHaveBeenCalledWith("GB-A7", false);
    expect(screen.getByText("gone 8")).toBeInTheDocument();
  });

  it("keeps the next page's offset and the total in step after a dismissal", async () => {
    // The server stops counting a dismissed agent as collapsed, so its list shrinks by one:
    // the next page starts one earlier, and "Load more" must still be reachable.
    fleet.data = { ...BASE, collapsed: { count: 3, by_state: { offline: 3 }, by_role: {},
                                         recent_seconds: 86400 } };
    api.fleetCollapsed.mockResolvedValueOnce({ total: 3, offset: 0, limit: 2,
                                               agents: [gone(7), gone(8)] });
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (3)" }));
    await screen.findByRole("button", { name: /Load more \(2 of 3\)/ });
    await user.click(screen.getAllByRole("button", { name: "Dismiss" })[0]);
    await screen.findByRole("button", { name: /Load more \(1 of 2\)/ });
    api.fleetCollapsed.mockResolvedValueOnce({ total: 2, offset: 1, limit: 2, agents: [gone(9)] });
    await user.click(screen.getByRole("button", { name: /Load more/ }));
    await screen.findByText("gone 9");
    expect(api.fleetCollapsed).toHaveBeenLastCalledWith("core", 1, 100, "quiet");
    expect(screen.queryByRole("button", { name: /Load more/ })).toBeNull();
  });

  it("forgets the previous project's collapsed rows on a project switch", async () => {
    const user = userEvent.setup();
    const view = renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (2)" }));
    await screen.findByText("gone 7");
    ctx.activeId = "other";
    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <FleetView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(screen.queryByText("gone 7")).toBeNull());
  });
});

describe("FleetView orphaned-branch group (GRPH-1237)", () => {
  const orphan = (n: number) => ({ ...AGENT, id: `GB-O${n}`, key: `GB-O${n}`, label: `orphan ${n}`,
                                   state: "offline", branch_orphaned: true });
  beforeEach(() => {
    ctx.activeId = "core";
    fleet.data = { ...BASE, collapsed: { count: 3, by_state: { offline: 3 }, by_role: {},
                                         by_kind: { quiet: 0, orphaned: 3 }, recent_seconds: 3600 } };
    api.fleetCollapsed.mockReset().mockResolvedValue({ total: 3, offset: 0, limit: 100,
                                                       agents: [orphan(1), orphan(2), orphan(3)] });
  });

  it("renders the group collapsed with its exact count, and expands on demand", async () => {
    const user = userEvent.setup();
    renderView();
    expect(screen.queryByText("orphan 1")).toBeNull();
    expect(api.fleetCollapsed).not.toHaveBeenCalled();
    // GRPH-2226: orphaned agents hold no lease — named as having a branch, not as holding work.
    expect(screen.queryByTestId("offline-holding-notice")).toBeNull();
    expect(screen.getByTestId("offline-orphaned-notice")).toHaveTextContent("3 offline agents left an orphaned branch");
    await user.click(screen.getByRole("button", { name: "Show offline (3)" }));
    await screen.findByText("orphan 1");
    expect(api.fleetCollapsed).toHaveBeenCalledWith("core", 0, 100, "orphaned");
    expect(api.fleetCollapsed).not.toHaveBeenCalledWith("core", 0, 100, "quiet");
    expect(screen.getByRole("button", { name: "Hide offline (3)" })).toBeInTheDocument();
  });
});

describe("FleetView roster order (GRPH-2157)", () => {
  it("renders the online agent's row first, ahead of offline agents", async () => {
    const agent = (id: string, state: string, daysAgo: number) => ({
      ...AGENT, id, key: id, state, branch_orphaned: true,
      last_seen_at: new Date(Date.now() - daysAgo * 86_400_000).toISOString(),
    });
    fleet.data = { ...BASE, total: 3, online: 1,
                   agents: [agent("GB-OLD", "offline", 61), agent("GB-MID", "offline", 12),
                            agent("GB-LIVE", "working", 0)] };
    const user = userEvent.setup();
    renderView();
    await user.click(screen.getByRole("button", { name: "Show offline (2)" }));
    const rows = screen.getAllByTestId("agent-row");
    expect(rows[0]).toHaveTextContent("GB-LIVE");
    expect(rows[1]).toHaveTextContent("GB-MID");
    expect(rows[2]).toHaveTextContent("GB-OLD");
  });
});

/** GRPH-2844: builds beside a review, and reviews waiting on a conflicted rebase. */
describe("Fleet view: review siblings", () => {
  const SIBLINGS = {
    building: [{ id: "i2", key: "GB-2", title: "Sibling", builder: "GB-A1",
                 review_id: "i1", review_key: "GB-1", files: ["src/a.py", "src/b.py"] }],
    rechecks: [
      { id: "i3", key: "GB-3", title: "Resolved", commit: "c0ffee3", recheck_only: true,
        hunks: ["src/a.py:4-9"] },
      { id: "i4", key: "GB-4", title: "Never signed", commit: "c0ffee4", recheck_only: false,
        hunks: ["src/b.py:1-2"] },
    ],
    undeclared: ["GB-5"],
  };

  it("lists items building on files held by an item in review", async () => {
    fleet.data = { ...BASE, review_siblings: SIBLINGS };
    const user = userEvent.setup();
    renderView();
    await openWork(user);
    const list = within(screen.getByTestId("building-on-review"));
    expect(list.getByText("GB-2")).toBeInTheDocument();
    expect(list.getByText("shares files with GB-1")).toBeInTheDocument();
    expect(list.getByText("src/a.py, src/b.py")).toBeInTheDocument();
    expect(list.getByText(/Not known for GB-5/)).toBeInTheDocument();
  });

  it("lists items waiting for a recheck, and says when the review is a full one", async () => {
    fleet.data = { ...BASE, review_siblings: SIBLINGS };
    const user = userEvent.setup();
    renderView();
    await openWork(user);
    const list = within(screen.getByTestId("waiting-for-recheck"));
    expect(list.getByText("1 hunk to recheck")).toBeInTheDocument();
    expect(list.getByText("src/a.py:4-9")).toBeInTheDocument();
    expect(list.getByText(/full review/)).toBeInTheDocument();
  });

  it("does not read an older server's silence as nothing overlapping", async () => {
    fleet.data = { ...BASE };
    const user = userEvent.setup();
    renderView();
    await openWork(user);
    expect(screen.getAllByText("This server does not report it.")).toHaveLength(2);
    expect(screen.queryByText(/shares a declared file/)).not.toBeInTheDocument();
  });

  it("says so when it looked and found none", async () => {
    fleet.data = { ...BASE, review_siblings: { building: [], rechecks: [], undeclared: [] } };
    const user = userEvent.setup();
    renderView();
    await openWork(user);
    expect(screen.getByText(/No item being built shares a declared file/)).toBeInTheDocument();
    expect(screen.getByText(/No item in review is waiting/)).toBeInTheDocument();
  });
});

describe("kit on the Fleet page (GRPH-2942)", () => {
  beforeEach(() => {
    fleet.isError = false;
  });

  it("renders a Ticket Chip per held ticket and the agent's face on a roster row", () => {
    fleet.data = { ...BASE, online: 1, total: 1, agents: [{
      ...AGENT, capabilities: { vendor: "anthropic", model: "opus" },
      holdings: [
        { id: "GB-1", title: "one", status: "in_progress", phase: "editing", phase_basis: "", bounced: false },
        { id: "GB-2", title: "two", status: "in_progress", phase: "testing", phase_basis: "", bounced: false },
      ],
    }] };
    renderView();
    const row = screen.getByTestId("agent-row");
    const chips = within(row).getAllByTestId("ticket-chip");
    expect(chips).toHaveLength(2);
    expect(chips.map((c) => within(c).getByTestId("ticket-chip-id").textContent)).toEqual(["GB-1", "GB-2"]);
    // The row's own face, plus one on each chip — all the same family.
    const faces = within(row).getAllByTestId("agent-face");
    expect(faces).toHaveLength(3);
    expect(new Set(faces.map((f) => f.getAttribute("data-family")))).toEqual(new Set(["Anthropic"]));
  });

  it("a review-queue row with no reviewer renders a Hand-off to no one yet", async () => {
    fleet.data = { ...BASE, agents: [{ ...AGENT, capabilities: { vendor: "openai", model: "gpt-5" } }],
                   review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: "gpt @ box", reviewed_by: null,
      held_for_seconds: null, holder_state: null, review_takes: 0, lapsed_holder: null,
    }] };
    renderView();
    await openWork(userEvent.setup());
    const handOff = screen.getByTestId("hand-off");
    expect(within(handOff).getByTestId("hand-off-no-reviewer")).toHaveTextContent("no one yet");
    expect(within(handOff).getByTestId("hand-off-builder").getAttribute("data-vendor")).toBe("OpenAI");
  });

  it("a review-queue row with no recorded builder still renders a Hand-off to no one yet", async () => {
    // `built_by` is nullable. The row keeps its Hand-off: an undeclared builder, and no reviewer.
    fleet.data = { ...BASE, review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: null, built_by_label: null, reviewed_by: null,
      held_for_seconds: null, holder_state: null, review_takes: 0, lapsed_holder: null,
    }] };
    renderView();
    await openWork(userEvent.setup());
    const handOff = screen.getByTestId("hand-off");
    expect(within(handOff).getByTestId("hand-off-builder").getAttribute("data-vendor")).toBe("undeclared");
    expect(within(handOff).getByTestId("hand-off-no-reviewer")).toHaveTextContent("no one yet");
    expect(within(handOff).queryByTestId("hand-off-same-vendor")).toBeNull();
  });

  it("every review-queue row gets a Hand-off, with or without a builder", async () => {
    const row = { title: "t", branch: "b", reviewed_by: null, held_for_seconds: null,
                  holder_state: null, review_takes: 0, lapsed_holder: null };
    fleet.data = { ...BASE, review_queue: [
      { ...row, id: "i1", key: "GB-1", built_by: "GB-A1", built_by_label: "opus @ box" },
      { ...row, id: "i2", key: "GB-2", built_by: null, built_by_label: null },
    ] };
    renderView();
    await openWork(userEvent.setup());
    expect(screen.getAllByTestId("hand-off")).toHaveLength(2);
    expect(screen.getAllByTestId("hand-off-no-reviewer")).toHaveLength(2);
  });

  it("a review-queue row with a reviewer draws both faces", async () => {
    fleet.data = { ...BASE, agents: [
      { ...AGENT, capabilities: { vendor: "openai", model: "gpt-5" } },
      { ...AGENT, id: "GB-A2", key: "GB-A2", capabilities: { vendor: "anthropic", model: "opus" } },
    ], review_queue: [{
      id: "i1", key: "GB-12", title: "Add the guard", branch: "feat/x",
      built_by: "GB-A1", built_by_label: null, reviewed_by: "GB-A2",
      held_for_seconds: 60, holder_state: "reviewing", review_takes: 1, lapsed_holder: null,
    }] };
    renderView();
    await openWork(userEvent.setup());
    const handOff = screen.getByTestId("hand-off");
    expect(within(handOff).queryByTestId("hand-off-no-reviewer")).toBeNull();
    expect(within(handOff).getByTestId("hand-off-builder").getAttribute("data-vendor")).toBe("OpenAI");
    expect(within(handOff).getByTestId("hand-off-reviewer").getAttribute("data-vendor")).toBe("Anthropic");
  });
});
