/** Settings → Project → Standing watcher (GRPH-2406, GRPH-2726): a project inherits the org default (on)
 * and says where its value comes from; the override goes through api.ts. The org page shows the org
 * default and only an owner/admin can change it. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { OrgWatcherOptInDefault, WatcherOptInOnApprovalPanel } from "@/features/settings/WatcherOptInOnApprovalPanel";
import type { Org, Project } from "@/lib/types";

const base: Project = {
  id: "core", tag: "CORE", name: "core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "", watcher_opt_in_on_approval: null,
  watcher_opt_in_resolved: true, watcher_opt_in_on_approval_source: "org",
};
let proj: Project = base;

const setWatcherOptInOnApproval = vi.fn(async (_id: string, on: boolean | null) => ({
  ...proj, watcher_opt_in_on_approval: on,
}));
const setOrgWatcherOptIn = vi.fn(async (_id: string, on: boolean) => ({ on }));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [proj]),
    orgs: vi.fn(async () => []),
    setWatcherOptInOnApproval: (id: string, on: boolean | null) => setWatcherOptInOnApproval(id, on),
    setOrgWatcherOptIn: (id: string, on: boolean) => setOrgWatcherOptIn(id, on),
  },
}));

beforeEach(() => {
  proj = base;
  setWatcherOptInOnApproval.mockClear();
  setOrgWatcherOptIn.mockClear();
});

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>{ui}</ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("inherits on from the org by default, says so, and sets an off override", async () => {
  wrap(<WatcherOptInOnApprovalPanel />);
  const select = await screen.findByLabelText("New approvals start opted in to the standing watcher");
  expect(select).toHaveValue("inherit");
  expect(screen.getByTestId("watcher-opt-in-resolved")).toHaveTextContent("on, from the org");
  expect(screen.getByText(/PRDs already approved are left as they are/)).toBeInTheDocument();
  await userEvent.setup().selectOptions(select, "off");
  expect(setWatcherOptInOnApproval).toHaveBeenCalledWith("core", false);
});

it("shows a project's own override and can go back to inheriting", async () => {
  proj = { ...base, watcher_opt_in_on_approval: false, watcher_opt_in_resolved: false,
    watcher_opt_in_on_approval_source: "project" };
  wrap(<WatcherOptInOnApprovalPanel />);
  const select = await screen.findByLabelText("New approvals start opted in to the standing watcher");
  expect(select).toHaveValue("off");
  expect(screen.getByTestId("watcher-opt-in-resolved")).toHaveTextContent("off, set on this project");
  await userEvent.setup().selectOptions(select, "inherit");
  expect(setWatcherOptInOnApproval).toHaveBeenCalledWith("core", null);
});

const org: Org = { id: "o1", name: "Acme", plan: "team", role: "owner", watcher_opt_in_on_approval: true };

it("shows the org default on and lets an owner turn it off", async () => {
  wrap(<OrgWatcherOptInDefault org={org} />);
  const box = screen.getByLabelText("Approved PRDs start opted in to the standing watcher (org default)");
  expect(box).toBeChecked();
  expect(box).toBeEnabled();
  await userEvent.setup().click(box);
  expect(setOrgWatcherOptIn).toHaveBeenCalledWith("o1", false);
});

it("is read-only for an org member", () => {
  wrap(<OrgWatcherOptInDefault org={{ ...org, role: "member", watcher_opt_in_on_approval: false }} />);
  const box = screen.getByLabelText("Approved PRDs start opted in to the standing watcher (org default)");
  expect(box).not.toBeChecked();
  expect(box).toBeDisabled();
});
