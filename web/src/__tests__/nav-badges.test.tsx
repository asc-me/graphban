import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LeftNav, SIDEBAR_STORAGE_KEY } from "@/components/shell/LeftNav";
import { ProjectProvider } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import type { ShellCounts } from "@/lib/types";

/**
 * GRPH-1151 (PRD GRPH-P59 §D4) — every page with a badge shows its own `ShellCounts` field,
 * inline (in every folded-out section, GRPH-1222), in the rail tooltip and on rail flyout rows. Absent is not zero: loading or failed, no
 * number renders; a `0` renders only when the read succeeded.
 */

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

// Every badge field distinct from the legacy ones, so a page wired to the wrong field fails.
const COUNTS: ShellCounts = {
  items: 900, items_in_progress: 901, requests: 902, review: 7, triage_new: 903, lessons_published: 904,
  items_open: 10, requests_untriaged: 6, code_nodes: 2184, mcp_tools: 24, fleet_agents: 3, outposts: 2, live_agents: 905,
  // The canonical measures (GRPH-2143): Fleet and Live read `agents_online`, Memory reads
  // `memory_to_review`. The legacy fields above are decoys for a page wired to them.
  agents_online: 5, memory_to_review: 7, triage_waiting: 11, blocked: 2, in_progress: 3, shards: 40,
};

vi.mock("@/lib/api", () => ({
  hasSession: () => true,
  api: {
    projects: vi.fn(async () => [project]),
    counts: vi.fn(),
    waitingOnYou: vi.fn(),
    orgs: vi.fn(async () => [{ id: "org1", name: "Acme", plan: "pro", role: "owner" }]),
    adminWhoami: vi.fn(async () => ({ is_platform_admin: false })),
    syncStatus: vi.fn(async () => ({
      linked: false, source: "", cloud_url: "", org: "", credential_set: false, linked_at: null, projects: [],
    })),
  },
}));

const counts = vi.mocked(api.counts);
const waitingOnYou = vi.mocked(api.waitingOnYou);

/** GRPH-2342's read: 4 items in review, distinct from every `/counts` field above. */
function waiting(review_unsigned = 4) {
  return {
    project_id: "core", review_unsigned,
    stalled_drains: { count: 0, drains: [], watcher: { reporting: true, reported_at: null, every: 60 } },
  };
}

function wrap(ui: ReactNode, path: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <Routes>
            <Route path="*" element={ui} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const layer = (name: "rail" | "expanded") => document.querySelector<HTMLElement>(`[data-layer="${name}"]`)!;
const row = (label: string) => within(layer("expanded")).getByRole("link", { name: new RegExp(`^${label}`) });
/** Every badge in the expanded layer, folded up or out. */
const badges = () => layer("expanded").querySelectorAll("[data-badge]");

/**
 * The row label is in the first paint. The badge is a later commit: the project
 * list resolves, then `/counts`. On a loaded runner that exceeds Testing Library's
 * 1s default, and a read of the row reports the label — expected "10", got
 * "Tracker" (GRPH-1759). The wait is real (GRPH-1536).
 */
const COUNTS_LANDED = { timeout: 10_000 };

/** The badge span for a page row. Absent until the counts read lands. */
function badgeOf(label: string): HTMLElement {
  const node = row(label).querySelector("[data-badge]");
  if (!(node instanceof HTMLElement)) throw new Error(`${label} has no badge yet`);
  return node;
}

async function shownBadge(label: string): Promise<HTMLElement> {
  return waitFor(() => {
    const node = badgeOf(label);
    expect(node).toBeInTheDocument();
    return node;
  }, COUNTS_LANDED);
}

/** Fold a section out of the expanded accordion and return its panel. */
async function fold(user: ReturnType<typeof userEvent.setup>, section: string) {
  await user.click(within(layer("expanded")).getByRole("button", { name: section }));
  const panel = document.getElementById(`nav-${section.toLowerCase()}`)!;
  await waitFor(() => expect(panel).toHaveAttribute("data-inline", "open"), COUNTS_LANDED);
  return panel;
}

afterEach(() => {
  localStorage.clear();
  counts.mockReset();
  waitingOnYou.mockReset();
  waitingOnYou.mockResolvedValue(waiting());
});

beforeEach(() => {
  waitingOnYou.mockResolvedValue(waiting());
});

describe("GRPH-1151 badge counts", { timeout: 20_000 }, () => {
  it("shows Triage and review-unsigned numbers and no number on Requests or Specs", async () => {
    counts.mockResolvedValue(COUNTS);
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    expect(await shownBadge("Triage")).toHaveTextContent(/^11$/);
    expect(await shownBadge("Tracker")).toHaveTextContent(/^4$/);
    for (const l of ["Requests", "Specs"]) expect(row(l).querySelector("[data-badge]")).toBeNull();
  });

  it("shows no number on Build rows", async () => {
    const user = userEvent.setup();
    counts.mockResolvedValue(COUNTS);
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await shownBadge("Triage");
    const build = await fold(user, "Build");
    expect(build.querySelectorAll("[data-badge]")).toHaveLength(0);
  });

  it("shows counts on the collapsed rail's flyout rows", async () => {
    const user = userEvent.setup();
    localStorage.setItem(SIDEBAR_STORAGE_KEY, "1");
    counts.mockResolvedValue(COUNTS);
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await waitFor(() => expect(counts).toHaveBeenCalled(), COUNTS_LANDED);
    await user.click(within(layer("rail")).getByRole("button", { name: "Build" }));
    const build = await screen.findByRole("dialog", { name: "Build" }, COUNTS_LANDED);
    expect(within(build).getByRole("link", { name: /Fleet/ })).not.toHaveTextContent(/\d/);
  });

  it("puts the Live dot in the rail tooltip", async () => {
    localStorage.setItem(SIDEBAR_STORAGE_KEY, "1");
    counts.mockResolvedValue(COUNTS);
    wrap(<LeftNav hosted />, "/p/CORE/live");
    const tip = document.querySelector<HTMLElement>('[role="tooltip"]')!;
    const live = within(layer("rail")).getByRole("link", { name: "Live" });
    await waitFor(() => {
      fireEvent.mouseEnter(live);
      expect(tip).toHaveTextContent("OBSERVE");
      expect(tip).toHaveTextContent("•");
    }, COUNTS_LANDED);
  });

  it("renders no badge while the counts are loading", async () => {
    counts.mockReturnValue(new Promise<ShellCounts>(() => {}));
    waitingOnYou.mockReturnValue(new Promise(() => {}));
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await waitFor(() => expect(counts).toHaveBeenCalled(), COUNTS_LANDED);
    expect(badges()).toHaveLength(0);
  });

  it("renders no badge, and no 0 stand-in, after a failed read", async () => {
    const user = userEvent.setup();
    counts.mockRejectedValue(new Error("500"));
    waitingOnYou.mockRejectedValue(new Error("500"));
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await waitFor(() => expect(counts).toHaveBeenCalled(), COUNTS_LANDED);
    await waitFor(() => expect(waitingOnYou).toHaveBeenCalled(), COUNTS_LANDED);
    await new Promise((r) => setTimeout(r, 0));
    expect(badges()).toHaveLength(0);
    const observe = await fold(user, "Observe");
    expect(observe).not.toHaveTextContent(/\d/);
  });

  it("renders a real zero as 0 when the read succeeded; Live shows no dot at zero", async () => {
    const user = userEvent.setup();
    counts.mockResolvedValue({ ...COUNTS, triage_waiting: 0, memory_to_review: 0, agents_online: 0 });
    waitingOnYou.mockResolvedValue(waiting(0));
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    expect(await shownBadge("Triage")).toHaveTextContent(/^0$/);
    expect(await shownBadge("Tracker")).toHaveTextContent(/^0$/);
    const observe = await fold(user, "Observe");
    expect(within(observe).getByRole("link", { name: /Memory/ })).toHaveTextContent("0");
    expect(within(observe).getByRole("link", { name: /Live/ }).querySelector("[data-badge]")).toBeNull();
  });
});

describe("GRPH-2326 badges ask for action", { timeout: 20_000 }, () => {
  it("allow-lists only Triage, Memory, review-unsigned and Rules for numbers; every other entry has none", async () => {
    const { SECTIONS, NUMERIC_BADGE_PAGES } = await import("@/components/shell/LeftNav");
    const pages = SECTIONS.flatMap((s) => s.pages).filter((p) => p.count);
    const numeric = pages.map((p) => p.view).sort();
    expect(numeric).toEqual([...NUMERIC_BADGE_PAGES].sort());
    expect(numeric).toEqual(["memory", "rules", "tracker", "triage"]);
    // The four measures, one each: Tracker's number is review-unsigned and nothing else.
    expect(Object.fromEntries(pages.map((p) => [p.view, p.count]))).toEqual({
      triage: "triage_waiting", tracker: "review_unsigned", memory: "memory_to_review", rules: "rule_proposals",
    });
  });

  it("counts open rule recommendations on Rules, and shows no number when the server sends none", async () => {
    const user = userEvent.setup();
    counts.mockResolvedValue(COUNTS);
    waitingOnYou.mockResolvedValue({ ...waiting(), rule_proposals: 2 });
    const first = wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await shownBadge("Tracker");
    const badge = within(await fold(user, "Build")).getByRole("link", { name: /Rules/ }).querySelector("[data-badge]")!;
    expect(badge).toHaveTextContent(/^2$/);
    expect(badge.getAttribute("title")).toBe("2 rule recommendations to decide");
    first.unmount();
    waitingOnYou.mockResolvedValue(waiting());
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await shownBadge("Tracker");
    expect(within(await fold(user, "Build")).getByRole("link", { name: /Rules/ }).querySelector("[data-badge]")).toBeNull();
  });

  it("shows no review-unsigned number when that read fails, while the other badges still show", async () => {
    counts.mockResolvedValue(COUNTS);
    waitingOnYou.mockRejectedValue(new Error("500"));
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await shownBadge("Triage");
    await waitFor(() => expect(waitingOnYou).toHaveBeenCalled(), COUNTS_LANDED);
    await new Promise((r) => setTimeout(r, 0));
    expect(row("Tracker").querySelector("[data-badge]")).toBeNull();
  });

  it("names the measure in each tooltip and shows Live as a dot without a number", async () => {
    const user = userEvent.setup();
    counts.mockResolvedValue(COUNTS);
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    const triage = await shownBadge("Triage");
    expect(triage).toHaveTextContent(/^11$/);
    // The Triage page's own "waiting" number (GRPH-2352), not `triage_new` (903 here).
    expect(triage.getAttribute("title")).toBe("11 items waiting in Triage");
    const tracker = await shownBadge("Tracker");
    expect(tracker).toHaveTextContent(/^4$/);
    expect(tracker.getAttribute("title")).toBe("4 items in Review waiting for a sign-off");
    expect(row("Requests").querySelector("[data-badge]")).toBeNull();
    const observe = await fold(user, "Observe");
    expect(within(observe).getByRole("link", { name: /Memory/ }).querySelector("[data-badge]")!.getAttribute("title")).toBe("7 memories to decide in Memory");
    const live = within(observe).getByRole("link", { name: /Live/ }).querySelector("[data-badge]")!;
    expect(live).toHaveTextContent(/^•$/);
    expect(live).not.toHaveTextContent(/\d/);
    expect(live.className).not.toContain("text-st-done");
  });
});

describe("GRPH-2352 the Triage badge is the Triage page's waiting number", { timeout: 20_000 }, () => {
  it("counts blockers and collisions waiting when no request is untriaged", async () => {
    // The walk: the badge read 0 ("0 untriaged requests") above a Triage page saying 112
    // waiting — 104 blockers, 3 collisions, no new requests. Revert the badge to `triage_new`
    // and this reads 0.
    counts.mockResolvedValue({ ...COUNTS, triage_new: 0, requests_untriaged: 0, triage_waiting: 112 });
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    const triage = await shownBadge("Triage");
    expect(triage).toHaveTextContent(/^112$/);
    expect(triage.getAttribute("title")).toBe("112 items waiting in Triage");
    expect(triage.getAttribute("aria-label")).toBe("112 items waiting in Triage");
    expect(counts.mock.calls.some(([, include]) => (include ?? []).includes("triage_waiting"))).toBe(true);
  });

  it("says item, not items, for one", async () => {
    counts.mockResolvedValue({ ...COUNTS, triage_new: 0, triage_waiting: 1 });
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    expect((await shownBadge("Triage")).getAttribute("title")).toBe("1 item waiting in Triage");
  });

  it("draws no Triage number when a triage source failed (null), never a 0", async () => {
    counts.mockResolvedValue({ ...COUNTS, triage_new: 0, triage_waiting: null });
    wrap(<LeftNav hosted />, "/p/CORE/tracker");
    await shownBadge("Tracker");
    expect(row("Triage").querySelector("[data-badge]")).toBeNull();
  });
});
