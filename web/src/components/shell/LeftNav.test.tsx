import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LeftNav } from "@/components/shell/LeftNav";
import { ProjectProvider } from "@/features/ProjectContext";
import { ProjectHome } from "@/features/projecthome/ProjectHome";
import type { ShellCounts } from "@/lib/types";

/**
 * GRPH-2143 — one measure, one number. The 2026-12-04 walk read "Agents live 1" on Home beside
 * "Fleet 52,112" in the sidebar, and "Triage 0 new" on Home above a Triage page reading
 * "109 waiting". Home and the sidebar now read the same `/counts` fields, and a sidebar badge
 * says what it counts and is never a lifetime total.
 */

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

// Every canonical measure differs from the legacy field a surface used to read, so a
// surface wired to the old one shows the decoy and fails.
const COUNTS: ShellCounts = {
  items: 148, items_in_progress: 905, requests: 1, review: 906, triage_new: 4, lessons_published: 3,
  items_open: 148, requests_untriaged: 1, code_nodes: 2231, mcp_tools: 24,
  fleet_agents: 52112, outposts: 1027, live_agents: 907,
  agents_online: 2, triage_waiting: 109, blocked: 105, in_progress: 5,
  memory_to_review: 227, shards: 1849,
};

const DASH = {
  items_total: 148,
  items_by_status: { backlog: 10, next: 10, in_progress: 5, review: 5, done: 13, blocked: 105 },
  effort_total: 0, done_count: 13, in_progress_count: 908, blocked_count: 909,
  requests_total: 1, requests_by_type: { bug: 1 }, requests_by_status: { new: 1 },
  shard_count: 910, prd_count: 4, mcp_calls: 0, recent_items: [],
};

vi.mock("@/lib/api", () => ({
  hasSession: () => true,
  api: {
    projects: vi.fn(async () => [project]),
    counts: vi.fn(),
    dashboard: vi.fn(async () => DASH),
    codeMap: vi.fn(async () => ({ nodes: [], edges: [], node_count: 911, edge_count: 0, outbound: [] })),
    orgs: vi.fn(async () => [{ id: "org1", name: "Acme", plan: "pro", role: "owner" }]),
    orgGalaxy: vi.fn(async () => ({ nodes: [], edges: [], collisions: [] })),
    adminWhoami: vi.fn(async () => ({ is_platform_admin: false })),
    syncStatus: vi.fn(async () => ({
      linked: false, source: "", cloud_url: "", org: "", credential_set: false, linked_at: null, projects: [],
    })),
  },
}));

const LANDED = { timeout: 10_000 };

async function counts() {
  const { api } = await import("@/lib/api");
  return vi.mocked(api.counts);
}

function renderShell() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/CORE"]}>
        <ProjectProvider>
          <Routes>
            <Route
              path="/p/:tag"
              element={
                <>
                  <LeftNav hosted />
                  <ProjectHome />
                </>
              }
            />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const sidebar = () => document.querySelector<HTMLElement>('[data-layer="expanded"]')!;

async function foldOut(user: ReturnType<typeof userEvent.setup>, section: string) {
  const panel = document.getElementById(`nav-${section.toLowerCase()}`)!;
  if (panel.getAttribute("data-inline") !== "open") {
    await user.click(within(sidebar()).getByRole("button", { name: section }));
  }
  await waitFor(() => expect(panel).toHaveAttribute("data-inline", "open"), LANDED);
  return panel;
}

function navBadge(panel: HTMLElement, label: RegExp): HTMLElement {
  const node = within(panel).getByRole("link", { name: label }).querySelector("[data-badge]");
  if (!(node instanceof HTMLElement)) throw new Error(`${label} has no badge yet`);
  return node;
}

/** A figure in Home's stat grid (the status-bar legend also says "Blocked"). */
function homeTile(label: string): HTMLElement {
  const grid = screen.getByText("Agents online", { selector: "span" }).closest<HTMLElement>(".grid")!;
  return within(grid).getByText(label, { selector: "span" }).parentElement!;
}

afterEach(async () => {
  (await counts()).mockReset();
});

describe("GRPH-2143 Home and the sidebar read one counts fixture", { timeout: 20_000 }, () => {
  it("agrees on agents online between Home and the Fleet badge, and Home's Triage reads waiting", async () => {
    const user = userEvent.setup();
    (await counts()).mockResolvedValue(COUNTS);
    renderShell();

    await screen.findByText("Agents online", { selector: "span" }, LANDED);
    expect(homeTile("Agents online")).toHaveTextContent("2");

    const build = await foldOut(user, "Build");
    await waitFor(() => expect(within(build).getByRole("link", { name: /^Fleet/ })).toBeInTheDocument(), LANDED);
    // Fleet is not a call to action: no badge (GRPH-2326).
    expect(within(build).getByRole("link", { name: /^Fleet/ }).querySelector("[data-badge]")).toBeNull();

    // The rest of Home's figures are the counts read too, not the dashboard's or the map's.
    expect(homeTile("In progress")).toHaveTextContent("5");
    expect(homeTile("Blocked")).toHaveTextContent("105");
    expect(homeTile("Memory shards")).toHaveTextContent("1,849");
    expect(homeTile("Graph nodes")).toHaveTextContent("2,231");

    const jump = screen.getByRole("region", { name: "Jump to" });
    const tile = (name: RegExp) => within(jump).getByRole("link", { name });
    // The Triage page's own number, not the "new requests" subset of it.
    expect(tile(/Triage/)).toHaveTextContent("109 waiting");
    expect(tile(/Triage/)).not.toHaveTextContent("new");
    expect(tile(/^Fleet/)).toHaveTextContent("2 online");
    expect(tile(/^Memory/)).toHaveTextContent("227 to review");

    const observe = await foldOut(user, "Observe");
    expect(navBadge(observe, /^Memory/)).toHaveTextContent(/^227$/);
    expect(navBadge(observe, /^Live/)).toHaveTextContent(/^•$/);
  });

  it("names each sidebar badge's measure and shows Fleet no lifetime total", async () => {
    const user = userEvent.setup();
    (await counts()).mockResolvedValue(COUNTS);
    renderShell();

    const expected: Record<string, [RegExp, string][]> = {
      // The Triage page's own "waiting" number, as Home's tile (GRPH-2352) — not `triage_new`.
      Plan: [[/^Triage/, "109 items waiting in Triage"]],
      Observe: [[/^Memory/, "227 memories to decide in Memory"], [/^Live/, "2 agents live"]],
    };
    let drawn = 0;
    for (const [section, rows] of Object.entries(expected)) {
      const panel = await foldOut(user, section);
      await waitFor(() => expect(navBadge(panel, rows[0][0])).toBeInTheDocument(), LANDED);
      for (const [label, measure] of rows) {
        const badge = navBadge(panel, label);
        expect(badge).toHaveAttribute("aria-label", measure);
        expect(badge).toHaveAttribute("title", measure);
      }
      // Every badge drawn says what it counts — none is a bare number.
      const all = panel.querySelectorAll<HTMLElement>("[data-badge]");
      expect(all.length).toBe(rows.length);
      for (const badge of all) {
        expect(badge.getAttribute("aria-label")).toMatch(/^[\d,]+ [a-z]+/);
        expect(badge.getAttribute("title")).toBe(badge.getAttribute("aria-label"));
      }
      drawn += all.length;
    }
    expect(drawn).toBe(3);

    // Fleet is who is online now, never every agent ever registered.
    const build = await foldOut(user, "Build");
    const fleet = within(build).getByRole("link", { name: /^Fleet/ });
    expect(fleet).not.toHaveTextContent("52,112");
    expect(fleet).not.toHaveTextContent("52112");
    expect(sidebar()).not.toHaveTextContent("52,112");
    // Nor any other lifetime total: hosts ever seen, nodes, tools.
    expect(sidebar()).not.toHaveTextContent("1,027");
    expect(within(build).getByRole("link", { name: /^Code graph/ }).querySelector("[data-badge]")).toBeNull();
  });

  it("the sidebar and Home ask the counts read for triage_waiting, one payload for both", async () => {
    // GRPH-2352: the Triage badge reads `triage_waiting`, so the sidebar names it in `include`
    // as Home does — the same React Query key, so the badge and Home's tile cannot disagree.
    // The server holds its blocker and collision part, which keeps the per-route read bounded.
    const mock = await counts();
    mock.mockResolvedValue(COUNTS);
    renderShell();
    await screen.findByText("Agents online", { selector: "span" }, LANDED);
    await waitFor(() => expect(mock).toHaveBeenCalled(), LANDED);
    const includes = mock.mock.calls.map((c) => [...((c[1] as readonly string[] | undefined) ?? [])]);
    expect(includes).toContainEqual(["triage_waiting"]);
    for (const [, include] of mock.mock.calls) {
      for (const name of (include as readonly string[] | undefined) ?? []) expect(name).toBe("triage_waiting");
    }
  });

  it("renders 216px expanded and 60px as a rail, and the choice survives a remount", async () => {
    localStorage.removeItem("gb.sidebar.collapsed");
    (await counts()).mockResolvedValue(COUNTS);
    const first = renderShell();
    const width = () => (document.querySelector("[data-collapsed]") as HTMLElement).style.width;
    await waitFor(() => expect(document.querySelector("[data-collapsed]")).not.toBeNull());
    expect(width()).toBe("216px");
    await userEvent.keyboard("[[");
    await waitFor(() => expect(width()).toBe("60px"));
    first.unmount();
    renderShell();
    await waitFor(() => expect(document.querySelector("[data-collapsed]")).not.toBeNull());
    expect(width()).toBe("60px");
    localStorage.removeItem("gb.sidebar.collapsed");
  });
});
