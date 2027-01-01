/** Settings → Project → Repositories (GRPH-2689): lists the project's repositories, and add and
 * remove each send the whole list through api.updateProject. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { ProjectReposPanel, projectRepos } from "@/features/settings/ProjectReposPanel";
import { api } from "@/lib/api";
import type { Project } from "@/lib/types";

const proj: Project = {
  id: "core", tag: "CORE", name: "core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
  repo_url: "github.com/acme/web", repos: ["github.com/acme/web", "github.com/acme/api"],
};

const updateProject = vi.fn(async (_id: string, body: Partial<Project>) => ({ ...proj, ...body }));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [proj]),
    updateProject: (id: string, body: Partial<Project>) => updateProject(id, body),
  },
}));

beforeEach(() => updateProject.mockClear());

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <ProjectReposPanel />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("lists every repository, the first marked primary", async () => {
  mount();
  expect(await screen.findByText("github.com/acme/api")).toBeInTheDocument();
  expect(screen.getByText("github.com/acme/web")).toBeInTheDocument();
  expect(screen.getByText("primary")).toBeInTheDocument();
});

it("adds a repository by sending the whole list", async () => {
  mount();
  const box = await screen.findByLabelText("Add a repository");
  const user = userEvent.setup();
  await user.type(box, "git@github.com:Acme/Docs.git");
  await user.click(screen.getByRole("button", { name: "Add" }));
  expect(updateProject).toHaveBeenCalledWith("core", {
    repos: ["github.com/acme/web", "github.com/acme/api", "git@github.com:Acme/Docs.git"],
  });
});

it("preserves a stored literal .git name when adding a raw .git remote", async () => {
  const key = "github.com/acme/app.git";
  vi.mocked(api.projects).mockResolvedValueOnce([{ ...proj, repo_url: key, repos: [key] }]);
  mount();
  const box = await screen.findByLabelText("Add a repository");
  const user = userEvent.setup();
  await user.type(box, key);
  await user.click(screen.getByRole("button", { name: "Add" }));
  expect(updateProject).toHaveBeenCalledWith("core", { repos: [key + ".git", key] });
});

it("removes a repository and keeps the rest in order", async () => {
  mount();
  const remove = await screen.findByRole("button", { name: "Remove github.com/acme/web" });
  await userEvent.setup().click(remove);
  expect(updateProject).toHaveBeenCalledWith("core", { repos: ["github.com/acme/api"] });
});

it("reads an older server's repo_url as the one repository", () => {
  expect(projectRepos({ repo_url: "github.com/acme/web" })).toEqual(["github.com/acme/web"]);
  expect(projectRepos({ repo_url: null, repos: [] })).toEqual([]);
});
