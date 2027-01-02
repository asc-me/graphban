import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LinkSetupView } from "@/features/links/LinkSetupView";
import { ALL_LINK_ACTIONS } from "@/features/links/LinkActionsList";
import { ProjectProvider } from "@/features/ProjectContext";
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
  { ...base, id: "mine", tag: "MINE", name: "Mine" },
  { ...base, id: "theirs", tag: "THRS", name: "Theirs" },
  { ...base, id: "ro", tag: "RO", name: "Read only" },
];
const memberships = [
  { project_id: "core", project_name: "Core", accent: "#c6f24e", role: "owner", access: "write" },
  { project_id: "mine", project_name: "Mine", accent: "#c6f24e", role: "owner", access: "write" },
  { project_id: "theirs", project_name: "Theirs", accent: "#c6f24e", role: "member", access: "write" },
  { project_id: "ro", project_name: "Read only", accent: "#c6f24e", role: "member", access: "read" },
];

const createProjectLink = vi.fn(async (..._a: unknown[]) => ({}));
const myMemberships = vi.fn(async () => memberships);

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => projects),
    projectsIncludingArchived: vi.fn(async () => projects),
    myMemberships: () => myMemberships(),
    createProjectLink: (...a: unknown[]) => createProjectLink(...a),
    config: vi.fn(async () => ({ hosted_mode: false })),
  },
}));

function renderPage() {
  localStorage.setItem("gb_last_project_tag", "CORE");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/CORE/links/new"]}>
        <ProjectProvider>
          <Routes>
            <Route path="/p/:tag/links/new" element={<LinkSetupView />} />
            <Route path="/settings/*" element={<p>linked projects page</p>} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  createProjectLink.mockReset();
  createProjectLink.mockResolvedValue({});
  myMemberships.mockReset();
  myMemberships.mockResolvedValue(memberships);
});
afterEach(() => cleanup());

describe("Link setup page (GRPH-3677)", () => {
  it("lists projects with who answers, and dims one that cannot be picked", async () => {
    renderPage();
    expect(await screen.findByRole("heading", { name: "Link Core to another project" })).toBeInTheDocument();
    expect(await screen.findByText("You own it")).toBeInTheDocument();
    expect(screen.getByText("Its owner will be asked")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Read only" })).toBeDisabled();
    expect(screen.getByText("You need write access to link it")).toBeInTheDocument();
  });

  it("all sixteen switches start on, and turning off Read tickets turns off and disables Make tickets wait", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByRole("radio", { name: "Mine" });
    const switches = screen.getAllByRole("switch").filter((s) => s.getAttribute("data-testid")?.startsWith("switch-"));
    expect(switches).toHaveLength(16);
    expect(switches.every((s) => s.getAttribute("aria-checked") === "true")).toBe(true);

    await user.click(screen.getByRole("switch", { name: "Read tickets, CORE in other" }));
    const wait = screen.getByRole("switch", { name: "Make tickets wait, CORE in other" });
    expect(wait).toHaveAttribute("aria-checked", "false");
    expect(wait).toBeDisabled();
    // The other direction is untouched.
    expect(screen.getByRole("switch", { name: "Make tickets wait, other in CORE" })).toHaveAttribute("aria-checked", "true");
  });

  it("a person who owns both links them, sending the list, then returns to Linked projects", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("radio", { name: "Mine" }));
    await user.click(screen.getByRole("switch", { name: "Edit PRDs, MINE in CORE" }));
    await user.click(screen.getByRole("switch", { name: "Have two agents agree a contract" }));
    await user.click(screen.getByRole("button", { name: "Link projects" }));
    expect(createProjectLink).toHaveBeenCalledWith("core", "mine", {
      forward_actions: ALL_LINK_ACTIONS,
      back_actions: ALL_LINK_ACTIONS.filter((a) => a !== "edit_prds"),
      agree_contract: false,
    });
    expect(await screen.findByText("linked projects page")).toBeInTheDocument();
  });

  it("a person who owns one sends a request to the other owner", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("radio", { name: "Theirs" }));
    const go = screen.getByRole("button", { name: "Ask Theirs's owner" });
    expect(screen.getByTestId("link-next")).toHaveTextContent("Theirs's owner is asked in Triage");
    await user.click(go);
    expect(createProjectLink).toHaveBeenCalledWith("core", "theirs", {
      forward_actions: ALL_LINK_ACTIONS,
      back_actions: ALL_LINK_ACTIONS,
      agree_contract: true,
    });
    expect(within(document.body).queryByRole("alert")).toBeNull();
  });

  it("a create refusal shows its server detail", async () => {
    const user = userEvent.setup();
    createProjectLink.mockRejectedValue(new Error(JSON.stringify({
      detail: "missing membership: write on project secret",
      rule_id: "project_links.write",
    })));
    renderPage();
    await user.click(await screen.findByRole("radio", { name: "Mine" }));
    await user.click(screen.getByRole("button", { name: "Link projects" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("missing membership: write on project secret");
    expect(screen.queryByText("linked projects page")).toBeNull();
  });

  it("a memberships failure shows its error and not that there is nothing to link", async () => {
    myMemberships.mockRejectedValue(new Error(JSON.stringify({ detail: "memberships unavailable" })));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("memberships unavailable");
    expect(screen.queryByText("There is no other project to link.")).toBeNull();
  });
});
