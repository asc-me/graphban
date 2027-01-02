import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CommandPalette } from "@/components/shell/CommandPalette";
import { LeftNav } from "@/components/shell/LeftNav";
import { ProjectProvider } from "@/features/ProjectContext";
import { keys } from "@/lib/queries";
import type { ContributionMethod, ContributionSetting } from "@/lib/types";

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const contributions = vi.fn(
  async (..._a: unknown[]): Promise<{ contributions: ContributionSetting[] }> => ({
    contributions: [],
  }),
);

vi.mock("@/lib/api", () => ({
  hasSession: () => true,
  api: {
    projects: vi.fn(async () => [project]),
    config: vi.fn(async () => ({ hosted_mode: false })),
    counts: vi.fn(async () => ({
      items: 0, items_in_progress: 0, requests: 0, review: 0, triage_waiting: 0,
      lessons_published: 0, items_open: 0, requests_untriaged: 0, code_nodes: 0,
      mcp_tools: 0, fleet_agents: 0, outposts: 0, live_agents: 0,
    })),
    orgs: vi.fn(async () => []),
    adminWhoami: vi.fn(async () => ({ is_platform_admin: false })),
    syncStatus: vi.fn(async () => ({
      linked: false, source: "", cloud_url: "", org: "", credential_set: false,
      linked_at: null, projects: [],
    })),
    items: vi.fn(async () => []),
    prds: vi.fn(async () => []),
    contributions: (...a: unknown[]) => contributions(...a),
  },
}));

function setting(method: ContributionMethod): ContributionSetting {
  return {
    repo: "github.com/acme/app",
    method,
    target_repo: method === "own" || method === "follow" ? null : "github.com/upstream/project",
    target_branch: null,
    auto_merge: false,
    never_sent_paths: [],
    target_state: "unknown",
    target_checked_at: null,
    target_can_open_pr: null,
    branches: [],
    last_look: null,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderNav(path = "/p/CORE/tracker") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <LeftNav hosted />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function renderPalette(preload?: { contributions: ContributionSetting[] }) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: preload ? Infinity : 0 } },
  });
  if (preload) {
    // The positive case has a real answer already in the cache, so it does not depend on
    // how fast two async queries settle on a loaded runner.
    qc.setQueryData(keys.projects, [project]);
    qc.setQueryData(keys.contributions("core"), { contributions: preload.contributions });
  }
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/CORE/tracker"]}>
        <ProjectProvider>
          <CommandPalette open onOpenChange={() => {}} />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function openBuild() {
  const user = userEvent.setup();
  await screen.findByText("Tracker");
  await user.click(within(document.querySelector<HTMLElement>('[data-layer="expanded"]')!).getByRole("button", { name: "Build" }));
  return document.getElementById("nav-build")!;
}

const contributionsLink = (menu: HTMLElement) =>
  within(menu).queryByRole("link", { name: /Contributions/ });

beforeEach(() => {
  contributions.mockReset();
});

describe("Contributions menu entry", () => {
  it.each(["fork", "shared"] as const)("is shown for %s", async (method) => {
    contributions.mockResolvedValue({ contributions: [setting(method)] });
    renderNav();
    const menu = await openBuild();
    await waitFor(() => expect(contributionsLink(menu)).toBeInTheDocument());
  });

  it.each(["own", "follow"] as const)("is absent for %s", async (method) => {
    contributions.mockResolvedValue({ contributions: [setting(method)] });
    renderNav();
    const menu = await openBuild();
    await waitFor(() => expect(contributions).toHaveBeenCalled());
    await act(async () => { await Promise.resolve(); });
    expect(contributionsLink(menu)).toBeNull();
  });

  it("is absent while loading", async () => {
    const d = deferred<{ contributions: ContributionSetting[] }>();
    contributions.mockReturnValue(d.promise);
    renderNav();
    const menu = await openBuild();
    expect(contributionsLink(menu)).toBeNull();
  });

  it("is absent when the query fails", async () => {
    const d = deferred<{ contributions: ContributionSetting[] }>();
    contributions.mockReturnValue(d.promise);
    renderNav();
    const menu = await openBuild();
    await waitFor(() => expect(contributions).toHaveBeenCalled());
    await act(async () => { d.reject(new Error("boom")); });
    expect(contributionsLink(menu)).toBeNull();
  });
});

describe("Contributions command palette entry", () => {
  it("is shown for fork", () => {
    contributions.mockResolvedValue({ contributions: [setting("fork")] });
    // The positive case preloads the project and contributions caches, so it does not
    // depend on how fast two async queries settle on a loaded runner.
    renderPalette({ contributions: [setting("fork")] });
    expect(screen.getByRole("option", { name: /Contributions/ })).toBeInTheDocument();
  });

  it("is absent for own", async () => {
    contributions.mockResolvedValue({ contributions: [setting("own")] });
    renderPalette();
    await waitFor(() => expect(contributions).toHaveBeenCalled());
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByRole("option", { name: /Contributions/ })).toBeNull();
  });

  it("is absent while loading", async () => {
    const d = deferred<{ contributions: ContributionSetting[] }>();
    contributions.mockReturnValue(d.promise);
    renderPalette();
    expect(screen.queryByRole("option", { name: /Contributions/ })).toBeNull();
  });

  it("is absent when the query fails", async () => {
    const d = deferred<{ contributions: ContributionSetting[] }>();
    contributions.mockReturnValue(d.promise);
    renderPalette();
    await waitFor(() => expect(contributions).toHaveBeenCalled());
    await act(async () => { d.reject(new Error("boom")); });
    expect(screen.queryByRole("option", { name: /Contributions/ })).toBeNull();
  });
});
