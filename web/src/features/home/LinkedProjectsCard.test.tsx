/** Dashboard Linked projects card (GRPH-2669). The create dialog is the settings form. */
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { LinkedProjectsCard } from "@/features/home/LinkedProjectsCard";
import { ProjectProvider } from "@/features/ProjectContext";
import type { ProjectLinkView } from "@/lib/api";
import type { Project } from "@/lib/types";

const base: Project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
};

const projects: Project[] = [
  base,
  { ...base, id: "other", tag: "OTHR", name: "Other" },
  { ...base, id: "ledger", tag: "LEDG", name: "Ledger" },
  { ...base, id: "old", tag: "OLD", name: "Old" },
  { ...base, id: "extra", tag: "XTRA", name: "Extra" },
];

const memberships = [
  { project_id: "core", project_name: "Core", accent: "#c6f24e", role: "owner", access: "write" },
  { project_id: "other", project_name: "Other", accent: "#c6f24e", role: "admin", access: "write" },
  { project_id: "extra", project_name: "Extra", accent: "#c6f24e", role: "admin", access: "write" },
];

function row(over: Partial<ProjectLinkView> & Pick<ProjectLinkView, "id" | "direction">): ProjectLinkView {
  return {
    from_project_id: "core",
    to_project_id: "other",
    created_by_agent_id: null,
    created_by_key_id: null,
    created_by_user_id: null,
    created_at: "2026-12-01T12:00:00+00:00",
    removed_at: null,
    removed_by_agent_id: null,
    removed_by_key_id: null,
    removed_by_user_id: null,
    rule_spec_ids: [],
    contract_spec_ids: [],
    filing: "open",
    ...over,
  };
}

const outgoing = row({
  id: "pjl_out", direction: "out", to_project_id: "other",
  created_by_user_id: "user_ada",
});
const incoming = row({
  id: "pjl_in", direction: "in", from_project_id: "ledger", to_project_id: "core",
  created_by_agent_id: "GRPH-A1",
});
const removed = row({
  id: "pjl_gone", direction: "out", to_project_id: "old",
  removed_at: "2026-12-10T08:00:00+00:00",
  filing: "the link from core to old is gone",
});
const created = row({
  id: "pjl_new", direction: "out", to_project_id: "extra",
  created_by_user_id: "user_ada",
});

const projectLinks = vi.fn(async () => ({ results: [outgoing, incoming, removed] }));
const createProjectLink = vi.fn(async (_id: string, _to: string) => created);
const myMemberships = vi.fn(async () => memberships);

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => projects),
    projectLinks: () => projectLinks(),
    createProjectLink: (id: string, to: string) => createProjectLink(id, to),
    myMemberships: () => myMemberships(),
  },
}));

function renderCard() {
  localStorage.setItem("gb_last_project_tag", "CORE");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <LinkedProjectsCard />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  projectLinks.mockReset();
  projectLinks.mockResolvedValue({ results: [outgoing, incoming, removed] });
  createProjectLink.mockReset();
  createProjectLink.mockResolvedValue(created);
  myMemberships.mockReset();
  myMemberships.mockResolvedValue(memberships);
});

afterEach(() => cleanup());

it("lists one outgoing and one incoming link, and says when there are none", async () => {
  renderCard();
  const card = await screen.findByTestId("linked-projects-card");
  expect(await within(card).findByRole("listitem", { name: "outgoing Other (OTHR)" })).toBeInTheDocument();
  expect(within(card).getByRole("listitem", { name: "incoming Ledger (LEDG)" })).toBeInTheDocument();
  expect(within(card).queryByRole("listitem", { name: /Old/ })).toBeNull();
  expect(within(card).queryByText("This project has no links.")).toBeNull();
  expect(within(card).getByRole("link", { name: "Remove a link or see removed links in Settings" }))
    .toHaveAttribute("href", "/settings/project#project-links");
  cleanup();

  projectLinks.mockResolvedValue({ results: [] });
  renderCard();
  const empty = await screen.findByTestId("linked-projects-card");
  expect(await within(empty).findByText("This project has no links.")).toBeInTheDocument();
  expect(within(empty).getByRole("button", { name: "Link to another project" })).toBeInTheDocument();
  expect(within(empty).queryByRole("listitem")).toBeNull();
});

it("opens the shared create dialog, posts this project as source, and shows the new row", async () => {
  projectLinks.mockResolvedValue({ results: [outgoing, incoming] });
  createProjectLink.mockImplementation(async (id: string, to: string) => {
    projectLinks.mockResolvedValue({ results: [outgoing, incoming, created] });
    return { ...created, from_project_id: id, to_project_id: to };
  });
  renderCard();
  await screen.findByRole("listitem", { name: "outgoing Other (OTHR)" });
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Link to another project" }));
  const dialog = await screen.findByTestId("create-project-link-dialog");
  expect(dialog).toHaveAttribute("data-component", "CreateProjectLinkDialog");
  await user.selectOptions(within(dialog).getByLabelText("Project to link"), "extra");
  await user.click(within(dialog).getByRole("button", { name: "Add outgoing link" }));
  expect(createProjectLink).toHaveBeenCalledWith("core", "extra");
  expect(await screen.findByRole("listitem", { name: "outgoing Extra (XTRA)" })).toBeInTheDocument();
});

it("shows a server refusal in the dialog", async () => {
  projectLinks.mockResolvedValue({ results: [] });
  createProjectLink.mockRejectedValue(new Error(JSON.stringify({
    detail: "missing membership: write on project secret",
    rule_id: "project_links.write",
  })));
  renderCard();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Link to another project" }));
  const dialog = await screen.findByTestId("create-project-link-dialog");
  await user.selectOptions(within(dialog).getByLabelText("Project to link"), "other");
  await user.click(within(dialog).getByRole("button", { name: "Add outgoing link" }));
  expect(await within(dialog).findByText("missing membership: write on project secret")).toBeInTheDocument();
});

it("does not read a failed links load, or a reply with no list, as no links", async () => {
  projectLinks.mockRejectedValue(new Error(JSON.stringify({ detail: "links unavailable" })));
  renderCard();
  expect(await screen.findByText("links unavailable")).toBeInTheDocument();
  expect(screen.queryByText("This project has no links.")).toBeNull();
  cleanup();

  projectLinks.mockResolvedValue({} as { results: ProjectLinkView[] });
  renderCard();
  expect(await screen.findByText("The links reply did not say whether any links exist.")).toBeInTheDocument();
  expect(screen.queryByText("This project has no links.")).toBeNull();
});

it("shows a waiting request as waiting for the owner, not as no live links (GRPH-3496)", async () => {
  const waiting = row({
    id: "pjl_wait", direction: "out", to_project_id: "other",
    consent: "requested",
    filing: "the link from core to other is waiting for the owner of other",
  });
  projectLinks.mockResolvedValue({ results: [waiting] });
  renderCard();
  const card = await screen.findByTestId("linked-projects-card");
  expect(await within(card).findByRole("listitem", { name: "outgoing Other (OTHR)" })).toBeInTheDocument();
  expect(within(card).getByTestId("link-waiting")).toHaveTextContent("waiting for the owner");
  expect(within(card).queryByText("This project has no live links.")).toBeNull();
});

it("lists a link made before owners were asked as live (GRPH-3645)", async () => {
  const early = row({
    id: "pjl_early", direction: "in", from_project_id: "ledger", to_project_id: "core",
    consent: "live", made_before_owners_asked: true,
  });
  projectLinks.mockResolvedValue({ results: [early] });
  renderCard();
  const card = await screen.findByTestId("linked-projects-card");
  expect(await within(card).findByRole("listitem", { name: "incoming Ledger (LEDG)" })).toBeInTheDocument();
  expect(within(card).queryByText("This project has no live links.")).toBeNull();
});

it("mounts the card from project home and opens the settings dialog, not a second create path", () => {
  const card = readFileSync(join(__dirname, "LinkedProjectsCard.tsx"), "utf8");
  const home = readFileSync(join(__dirname, "../projecthome/ProjectHome.tsx"), "utf8");
  const panel = readFileSync(join(__dirname, "../settings/ProjectLinksPanel.tsx"), "utf8");
  expect(home).toContain("<LinkedProjectsCard");
  expect(card).toMatch(/CreateProjectLinkDialog[\s\S]*from "@\/features\/settings\/ProjectLinksPanel"/);
  expect(card).not.toContain("useCreateProjectLink");
  expect(card).not.toContain("createProjectLink");
  expect(panel.match(/function CreateProjectLinkForm/g)).toHaveLength(1);
  expect(panel.match(/<CreateProjectLinkForm/g)).toHaveLength(1);
  expect(panel).toContain('id="project-links"');
});
