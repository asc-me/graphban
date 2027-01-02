import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ContributionsView } from "@/features/contributions/ContributionsView";
import { ProjectProvider } from "@/features/ProjectContext";
import type { ContributionReadyGroup, ContributionSetting } from "@/lib/types";

const ready = vi.fn(async (..._a: unknown[]): Promise<{ groups: ContributionReadyGroup[] }> => ({
  groups: [],
}));
const contributions = vi.fn(
  async (..._a: unknown[]): Promise<{ contributions: ContributionSetting[] }> => ({
    contributions: [],
  }),
);

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    contributionReady: (...a: unknown[]) => ready(...a),
    contributions: (...a: unknown[]) => contributions(...a),
  },
}));

function setting(method: ContributionSetting["method"]): ContributionSetting {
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

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/contributions"]}>
        <ProjectProvider>
          <ContributionsView />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const APP = Object.values(
  import.meta.glob("../../App.tsx", { query: "?raw", import: "default", eager: true }) as Record<
    string,
    string
  >,
)[0];

beforeEach(() => {
  ready.mockReset();
  ready.mockResolvedValue({ groups: [] });
  contributions.mockReset();
  contributions.mockResolvedValue({ contributions: [] });
});

describe("Contributions route", () => {
  it("is a project view at /contributions", () => {
    expect(APP).toContain('["contributions", <ContributionsView />]');
  });
});

describe("ContributionsView", () => {
  it("lists finished not_sent tickets under their PRD or line", async () => {
    ready.mockResolvedValue({
      groups: [
        {
          kind: "prd",
          id: "GRPH-P170",
          title: "Contributing",
          items: [
            {
              id: "GRPH-1",
              title: "A finished ticket",
              status: "done",
              contribution_state: "not_sent",
              prd_id: "GRPH-P170",
              line_id: null,
              repo: "github.com/acme/app",
            },
          ],
        },
        {
          kind: "line",
          id: "GRPH-L1",
          title: "Maintenance",
          items: [
            {
              id: "GRPH-2",
              title: "A finished fix",
              status: "done",
              contribution_state: "not_sent",
              prd_id: null,
              line_id: "GRPH-L1",
              repo: "github.com/acme/app",
            },
          ],
        },
      ],
    });
    show();
    const prd = await screen.findByTestId("contribution-group-GRPH-P170");
    expect(prd).toHaveTextContent("Contributing");
    expect(prd).toHaveTextContent("GRPH-1");
    expect(prd).toHaveTextContent("A finished ticket");
    const line = await screen.findByTestId("contribution-group-GRPH-L1");
    expect(line).toHaveTextContent("Maintenance");
    expect(line).toHaveTextContent("GRPH-2");
    expect(line).toHaveTextContent("A finished fix");
    expect(ready).toHaveBeenCalledWith("core");
  });

  it("says nothing is ready when a repository sends work and no groups are ready", async () => {
    contributions.mockResolvedValue({ contributions: [setting("fork")] });
    show();
    expect(await screen.findByTestId("contributions-empty")).toHaveTextContent(
      "Nothing is ready to send.",
    );
  });

  it("says no repository sends work when none is fork or shared", async () => {
    contributions.mockResolvedValue({
      contributions: [setting("own"), setting("follow")],
    });
    show();
    await waitFor(() =>
      expect(screen.getByTestId("contributions-empty")).toHaveTextContent(
        "No repository in this project sends work to another one.",
      ),
    );
  });
});
