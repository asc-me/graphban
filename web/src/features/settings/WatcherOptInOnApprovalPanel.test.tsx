/** Settings → Project → Standing watcher (GRPH-2406): off by default, and the toggle sends the
 * project setting through api.ts. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { WatcherOptInOnApprovalPanel } from "@/features/settings/WatcherOptInOnApprovalPanel";
import type { Project } from "@/lib/types";

const proj: Project = {
  id: "core", tag: "CORE", name: "core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "", watcher_opt_in_on_approval: false,
};

const setWatcherOptInOnApproval = vi.fn(async (_id: string, on: boolean) => ({ ...proj, watcher_opt_in_on_approval: on }));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [proj]),
    setWatcherOptInOnApproval: (id: string, on: boolean) => setWatcherOptInOnApproval(id, on),
  },
}));

it("is off by default, says what it leaves alone, and turns the setting on", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <WatcherOptInOnApprovalPanel />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const box = await screen.findByLabelText("New approvals start opted in to the standing watcher");
  expect(box).not.toBeChecked();
  expect(screen.getByText(/PRDs already approved are left as they are/)).toBeInTheDocument();
  await userEvent.setup().click(box);
  expect(setWatcherOptInOnApproval).toHaveBeenCalledWith("core", true);
});
