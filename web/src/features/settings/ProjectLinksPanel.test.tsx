/** Settings → Project → Linked projects (GRPH-2658). Rendered through SettingsView, so a
 * panel that exists but is never mounted does not pass. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { SettingsView } from "@/features/settings/SettingsView";
import type { ProjectLinkView } from "@/lib/api";
import { settingsPath } from "@/lib/routes";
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
  { ...base, id: "ro", tag: "RO", name: "Read only" },
];

const memberships = [
  { project_id: "core", project_name: "Core", accent: "#c6f24e", role: "owner", access: "write" },
  { project_id: "other", project_name: "Other", accent: "#c6f24e", role: "admin", access: "write" },
  { project_id: "ro", project_name: "Read only", accent: "#c6f24e", role: "member", access: "read" },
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
  created_by_user_id: "user_ada", created_at: "2026-12-01T12:00:00+00:00",
});
const incoming = row({
  id: "pjl_in", direction: "in", from_project_id: "ledger", to_project_id: "core",
  created_by_agent_id: "GRPH-A1", created_at: "2026-11-02T09:00:00+00:00",
});
const removed = row({
  id: "pjl_gone", direction: "out", to_project_id: "old",
  created_by_key_id: "key_1", created_at: "2026-10-03T09:00:00+00:00",
  removed_at: "2026-12-10T08:00:00+00:00",
  filing: "the link from core to old is gone",
});

const projectLinks = vi.fn(async () => ({ results: [outgoing, incoming, removed] }));
const createProjectLink = vi.fn(async (_id: string, _to: string) => outgoing);
const removeProjectLink = vi.fn(async (_id: string, _linkId: string) => removed);
const answerProjectLink = vi.fn(async (_id: string, _accept: boolean) => outgoing);
const myMemberships = vi.fn(async () => memberships);

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => projects),
    projectsIncludingArchived: vi.fn(async () => projects),
    myMemberships: () => myMemberships(),
    projectLinks: () => projectLinks(),
    createProjectLink: (id: string, to: string) => createProjectLink(id, to),
    answerProjectLink: (id: string, accept: boolean) => answerProjectLink(id, accept),
    removeProjectLink: (id: string, linkId: string) => removeProjectLink(id, linkId),
    config: vi.fn(async () => ({ hosted_mode: false, signup_mode: "closed" })),
    syncStatus: vi.fn(async () => ({ linked: false, url: "", projects: [] })),
    platform: vi.fn(async () => null),
    members: vi.fn(async () => []),
  },
}));

function renderSettings() {
  localStorage.setItem("gb_last_project_tag", "CORE");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[settingsPath("project")]}>
        <ProjectProvider>
          <Routes>
            <Route path="/settings/*" element={<SettingsView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  projectLinks.mockReset();
  projectLinks.mockResolvedValue({ results: [outgoing, incoming, removed] });
  createProjectLink.mockReset();
  createProjectLink.mockResolvedValue(outgoing);
  removeProjectLink.mockReset();
  removeProjectLink.mockResolvedValue(removed);
  myMemberships.mockReset();
  myMemberships.mockResolvedValue(memberships);
});

afterEach(() => cleanup());

it("groups live links into Outgoing and Incoming and folds a removed link away", async () => {
  renderSettings();
  expect(await screen.findByText(
    "A link lets this project's agents work with another project on this box, with no person relaying tickets. It runs one way: each project that needs to reach the other creates its own link.",
  )).toBeInTheDocument();
  expect(await screen.findByText("Projects CORE's agents can reach.")).toBeInTheDocument();
  expect(screen.getByText("Projects whose agents can reach CORE. A person here can remove one.")).toBeInTheDocument();

  const outGroup = await screen.findByTestId("links-outgoing");
  const out = within(outGroup).getByRole("listitem", { name: "outgoing Other (OTHR)" });
  expect(within(out).getByText("CORE → OTHR")).toBeInTheDocument();
  expect(within(out).getByText("OTHR")).toBeInTheDocument();
  expect(within(out).getByText(/Linked by a person/)).toBeInTheDocument();
  expect(within(out).getByText("Dec 1")).toBeInTheDocument();

  const inGroup = screen.getByTestId("links-incoming");
  const inc = within(inGroup).getByRole("listitem", { name: "incoming Ledger (LEDG)" });
  expect(within(inc).getByText("LEDG → CORE")).toBeInTheDocument();
  expect(within(inc).getByText(/Linked by GRPH-A1/)).toBeInTheDocument();
  expect(within(inc).getByRole("button", { name: "Remove" })).toBeInTheDocument();

  // The removed link is only in the folded list.
  const fold = screen.getByTestId("links-removed") as HTMLDetailsElement;
  expect(within(fold).getByText("1 removed link")).toBeInTheDocument();
  expect(fold.open).toBe(false);
  expect(within(outGroup).queryByText("Old")).toBeNull();
  expect(within(inGroup).queryByText("Old")).toBeNull();
  await userEvent.click(within(fold).getByText("1 removed link"));
  expect(fold.open).toBe(true);
  const gone = within(fold).getByRole("listitem", { name: "outgoing Old (OLD)" });
  expect(within(gone).getByText(/removed 2026-12-10/)).toBeInTheDocument();
  expect(within(gone).queryByRole("button", { name: /Remove/ })).toBeNull();
});

it("leaves out an empty group", async () => {
  projectLinks.mockResolvedValue({ results: [outgoing] });
  renderSettings();
  expect(await screen.findByTestId("links-outgoing")).toBeInTheDocument();
  expect(screen.queryByTestId("links-incoming")).toBeNull();
  expect(screen.queryByTestId("links-waiting")).toBeNull();
  expect(screen.queryByTestId("links-removed")).toBeNull();
});

it("shows no raw user or key id in any row", async () => {
  renderSettings();
  await screen.findByTestId("links-outgoing");
  const text = screen.getByTestId("project-links").textContent ?? "";
  expect(text).not.toContain("user_ada");
  expect(text).not.toContain("key_1");
  expect(text).toContain("Linked by an API key");
});

it("shows the dashed box with no links, and its button opens the link dialog", async () => {
  projectLinks.mockResolvedValue({ results: [] });
  renderSettings();
  const box = await screen.findByTestId("links-empty");
  expect(within(box).getByText("Not linked to any project")).toBeInTheDocument();
  expect(within(box).getByText(/CORE's agents can only reach CORE/)).toBeInTheDocument();
  await userEvent.click(within(box).getByRole("button", { name: "Link to another project" }));
  expect(await screen.findByTestId("create-project-link-dialog")).toBeInTheDocument();
});

it("adds an outgoing link to a project this person can write, and shows a refusal", async () => {
  renderSettings();
  const user = userEvent.setup();
  await screen.findByTestId("links-outgoing");
  await user.click(screen.getAllByRole("button", { name: "Link to another project" })[0]!);
  const select = await screen.findByLabelText("Project to link");
  expect(within(select).getByRole("option", { name: "Other (OTHR)" })).toBeInTheDocument();
  expect(within(select).queryByRole("option", { name: "Read only (RO)" })).toBeNull();
  expect(within(select).queryByRole("option", { name: "Core (CORE)" })).toBeNull();

  createProjectLink.mockRejectedValue(new Error(JSON.stringify({
    detail: "missing membership: write on project secret",
    rule_id: "project_links.write",
  })));
  await user.selectOptions(select, "other");
  await user.click(screen.getByRole("button", { name: "Add outgoing link" }));
  expect(createProjectLink).toHaveBeenCalledWith("core", "other");
  expect(await screen.findByText("missing membership: write on project secret")).toBeInTheDocument();
});

it("asks in a dialog before removing: Keep link sends nothing, Remove link deletes", async () => {
  renderSettings();
  const out = await screen.findByRole("listitem", { name: "outgoing Other (OTHR)" });
  const user = userEvent.setup();
  await user.click(within(out).getByRole("button", { name: "Remove" }));
  const dialog = await screen.findByTestId("remove-project-link-dialog");
  expect(within(dialog).getByText("Remove the link CORE → OTHR?")).toBeInTheDocument();
  expect(within(dialog).getByText(/New filing through it stops right away/)).toBeInTheDocument();
  await user.click(within(dialog).getByRole("button", { name: "Keep link" }));
  expect(removeProjectLink).not.toHaveBeenCalled();
  expect(screen.queryByTestId("remove-project-link-dialog")).toBeNull();

  await user.click(within(out).getByRole("button", { name: "Remove" }));
  await user.click(within(await screen.findByTestId("remove-project-link-dialog")).getByRole("button", { name: "Remove link" }));
  expect(removeProjectLink).toHaveBeenCalledWith("core", "pjl_out");
});

it("shows a failed removal's error in the dialog", async () => {
  removeProjectLink.mockRejectedValue(new Error(JSON.stringify({ detail: "cannot remove this link" })));
  renderSettings();
  const out = await screen.findByRole("listitem", { name: "outgoing Other (OTHR)" });
  const user = userEvent.setup();
  await user.click(within(out).getByRole("button", { name: "Remove" }));
  const dialog = await screen.findByTestId("remove-project-link-dialog");
  await user.click(within(dialog).getByRole("button", { name: "Remove link" }));
  expect(await within(dialog).findByText("cannot remove this link")).toBeInTheDocument();
});

it("does not read a failed links load as no links", async () => {
  projectLinks.mockRejectedValue(new Error(JSON.stringify({ detail: "links unavailable" })));
  renderSettings();
  expect(await screen.findByText("links unavailable")).toBeInTheDocument();
  expect(screen.queryByText("Not linked to any project")).toBeNull();
});

it("does not read a links reply with no results list as no links", async () => {
  projectLinks.mockResolvedValue({} as { results: ProjectLinkView[] });
  renderSettings();
  expect(await screen.findByText("The links reply did not say whether any links exist.")).toBeInTheDocument();
  expect(screen.queryByText("Not linked to any project")).toBeNull();
});

it("does not say there is nothing to link when memberships failed", async () => {
  myMemberships.mockRejectedValue(new Error(JSON.stringify({ detail: "memberships unavailable" })));
  renderSettings();
  await userEvent.click((await screen.findAllByRole("button", { name: "Link to another project" }))[0]!);
  expect(await screen.findByText("memberships unavailable")).toBeInTheDocument();
  expect(screen.queryByText("You have write access on no other project.")).toBeNull();
});

it("shows \"no contract\" for a link without one and links to the reader for a link with one (GRPH-3014)", async () => {
  const withContract = { ...outgoing, contract_spec_ids: ["DOC-9"] };
  projectLinks.mockResolvedValue({ results: [withContract, incoming, removed] });
  renderSettings();

  const out = await screen.findByRole("listitem", { name: "outgoing Other (OTHR)" });
  const read = within(out).getByRole("link", { name: "Read the contract" });
  expect(read).toHaveAttribute("href", "/prds/contracts/pjl_out");
  expect(within(out).queryByText(/no contract/)).toBeNull();

  const inc = screen.getByRole("listitem", { name: "incoming Ledger (LEDG)" });
  expect(within(inc).getByTestId("link-contract")).toHaveTextContent(/^no contract/);
  expect(within(inc).queryByRole("link", { name: "Read the contract" })).toBeNull();
  // The owning end of a live link with no contract can start one in the reader.
  expect(within(inc).getByRole("link", { name: "Write one" })).toHaveAttribute("href", "/prds/contracts/pjl_in");

  await userEvent.click(screen.getByText("1 removed link"));
  const gone = screen.getByRole("listitem", { name: "outgoing Old (OLD)" });
  expect(within(gone).getByTestId("link-contract")).toHaveTextContent("no contract");
  expect(within(gone).queryByRole("link")).toBeNull();
});

it("shows a waiting request with Accept and Decline to the owner only, and \"waiting for the owner\" to the asker (GRPH-3496)", async () => {
  const ask = row({
    id: "pjl_ask", direction: "in", from_project_id: "ledger", to_project_id: "core",
    consent: "requested", filing: "the link from ledger to core is waiting for the owner of core",
    can_answer: true,
  });
  const mine = row({
    id: "pjl_mine", direction: "out", to_project_id: "other", consent: "requested",
    filing: "the link from core to other is waiting for the owner of other",
  });
  const notOwner = { ...ask, id: "pjl_ask2", from_project_id: "old", can_answer: false };
  projectLinks.mockResolvedValue({ results: [ask, mine, notOwner] });
  renderSettings();

  const inc = await screen.findByRole("listitem", { name: "incoming Ledger (LEDG)" });
  await userEvent.click(within(inc).getByRole("button", { name: "Accept" }));
  expect(answerProjectLink).toHaveBeenCalledWith("pjl_ask", true);
  expect(within(inc).getByRole("button", { name: "Decline" })).toBeInTheDocument();

  const out = screen.getByRole("listitem", { name: "outgoing Other (OTHR)" });
  expect(within(out).getByTestId("link-waiting")).toHaveTextContent("waiting for the owner");
  expect(within(out).queryByRole("button", { name: "Accept" })).toBeNull();

  const other = screen.getByRole("listitem", { name: "incoming Old (OLD)" });
  expect(within(other).queryByRole("button", { name: "Accept" })).toBeNull();
});

it.each(["out", "in"] as const)(
  "keeps Remove and the contract on an %s link made before owners were asked (GRPH-3645)",
  async (direction) => {
    const old = row({
      id: "pjl_early", direction,
      from_project_id: direction === "out" ? "core" : "ledger",
      to_project_id: direction === "out" ? "other" : "core",
      consent: "live", made_before_owners_asked: true, contract_spec_ids: ["DOC-9"],
    });
    projectLinks.mockResolvedValue({ results: [old] });
    renderSettings();

    const item = await screen.findByRole("listitem", {
      name: direction === "out" ? "outgoing Other (OTHR)" : "incoming Ledger (LEDG)",
    });
    expect(within(item).getByText(/live — made before owners were asked/)).toBeInTheDocument();
    expect(within(item).getByRole("button", { name: "Remove" })).toBeInTheDocument();
    expect(within(item).getByRole("link", { name: "Read the contract" }))
      .toHaveAttribute("href", "/prds/contracts/pjl_early");
  },
);

it("names the other project as the one gaining access on incoming links that can be accepted (GRPH-3645)", async () => {
  const ask = row({
    id: "pjl_ask", direction: "in", from_project_id: "ledger", to_project_id: "core",
    consent: "requested", filing: "the link from ledger to core is waiting for the owner of core",
    can_answer: true,
  });
  const early = row({
    id: "pjl_early", direction: "in", from_project_id: "old", to_project_id: "core",
    consent: "live", made_before_owners_asked: true, can_answer: true,
  });
  projectLinks.mockResolvedValue({ results: [ask, early] });
  renderSettings();

  for (const other of ["Ledger (LEDG)", "Old (OLD)"]) {
    const item = await screen.findByRole("listitem", { name: `incoming ${other}` });
    expect(within(item).getByRole("button", { name: "Accept" })).toBeInTheDocument();
    expect(item).toHaveTextContent(
      `Accepting lets ${other}'s agents read this project, file items here, and make their own items wait on ours.`,
    );
    expect(item).not.toHaveTextContent("An outgoing link lets this project's agents");
  }
});

it.each([
  ["waiting", { consent: "requested", filing: "waiting for the owner of other" }],
  ["declined", { consent: "declined", filing: "the link was declined" }],
  ["removed", { consent: "live", removed_at: "2026-12-10T08:00:00+00:00", filing: "the link is gone" }],
] as const)("shows no Remove button on a %s link (GRPH-3645)", async (_name, over) => {
  projectLinks.mockResolvedValue({
    results: [row({ id: "pjl_dead", direction: "out", made_before_owners_asked: false, ...over })],
  });
  renderSettings();
  const item = await screen.findByRole("listitem", { name: "outgoing Other (OTHR)" });
  expect(within(item).queryByRole("button", { name: /Remove/ })).toBeNull();
});
