/** Settings → Project → Where work goes (GRPH-3559, P170): one block per repository, saves
 * every contribution field, and reports the watcher's separate target-read and PR-open facts
 * with the time it looked — or says no watcher has reported and names the command. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import {
  CONTRIBUTION_METHODS,
  ContributionPanel,
  contributionPaths,
  watcherCommand,
} from "@/features/settings/ContributionPanel";
import type { ContributionSetting, ContributionWrite, Project } from "@/lib/types";

const base: Project = {
  id: "core", tag: "CORE", name: "core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
  repo_url: "github.com/acme/web", repos: ["github.com/acme/web"],
};

function setting(repo: string, over: Partial<ContributionSetting> = {}): ContributionSetting {
  return {
    repo,
    method: "own",
    target_repo: null,
    target_branch: null,
    auto_merge: false,
    never_sent_paths: [],
    target_state: "unknown",
    target_checked_at: null,
    ...over,
  };
}

let proj: Project = base;
let byRepo: Record<string, ContributionSetting> = {};
const getContributions = vi.fn(async (_id: string, repo?: string) => {
  if (repo) return { contributions: [byRepo[repo] ?? setting(repo)] };
  return { contributions: Object.values(byRepo) };
});
const setContribution = vi.fn(async (_id: string, body: ContributionWrite) => {
  const saved = setting(body.repo, {
    method: body.method,
    target_repo: body.target_repo ?? null,
    target_branch: body.target_branch ?? null,
    auto_merge: body.auto_merge ?? false,
    never_sent_paths: body.never_sent_paths ?? [],
  });
  return saved;
});

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [proj]),
    contributions: (id: string, repo?: string) => getContributions(id, repo),
    setContribution: (id: string, body: ContributionWrite) => setContribution(id, body),
  },
}));

beforeEach(() => {
  proj = base;
  byRepo = {};
  getContributions.mockClear();
  setContribution.mockReset();
  setContribution.mockImplementation(async (_id: string, body: ContributionWrite) => {
    const prev = byRepo[body.repo];
    const saved = setting(body.repo, {
      method: body.method,
      target_repo: body.target_repo ?? null,
      target_branch: body.target_branch ?? null,
      auto_merge: body.auto_merge ?? false,
      never_sent_paths: body.never_sent_paths ?? [],
      target_state: prev?.target_state ?? "unknown",
      target_checked_at: prev?.target_checked_at ?? null,
      target_can_open_pr: prev?.target_can_open_pr,
      branches: prev?.branches,
      last_look: prev?.last_look,
    });
    byRepo[body.repo] = saved;
    return saved;
  });
});

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <ContributionPanel />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { qc, ...view };
}

it("renders one block per repository and saves each field", async () => {
  proj = { ...base, repos: ["github.com/acme/web", "github.com/acme/api"] };
  mount();
  // Both repositories get a block, each reading its own setting.
  const web = await screen.findByTestId("contribution-block-github.com/acme/web");
  const api = await screen.findByTestId("contribution-block-github.com/acme/api");
  expect(web).toBeInTheDocument();
  expect(api).toBeInTheDocument();
  expect(getContributions).toHaveBeenCalledWith("core", "github.com/acme/web");
  expect(getContributions).toHaveBeenCalledWith("core", "github.com/acme/api");

  const block = within(web);
  const user = userEvent.setup();
  await user.selectOptions(await block.findByLabelText("Method"), "fork");
  await user.type(block.getByLabelText("Target repository"), "github.com/upstream/project");
  await user.type(block.getByLabelText("Target branch"), "mainline");
  const autoMerge = block.getByRole("checkbox", { name: "Clean updates merge by themselves" });
  expect(autoMerge).toBeChecked();
  await user.click(autoMerge);
  await user.type(block.getByLabelText("Paths never sent"), "vendor/, *.lock");
  await user.click(block.getByRole("button", { name: "Save contribution" }));

  expect(setContribution).toHaveBeenCalledWith("core", {
    repo: "github.com/acme/web",
    method: "fork",
    target_repo: "github.com/upstream/project",
    target_branch: "mainline",
    auto_merge: false,
    never_sent_paths: ["vendor/", "*.lock"],
  });
});

it("reads a repository's stored setting into its fields", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_branch: "release",
      auto_merge: true,
      never_sent_paths: ["vendor/", "docs/internal.md"],
    }),
  };
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  expect(await block.findByLabelText("Method")).toHaveValue("fork");
  expect(block.getByLabelText("Target repository")).toHaveValue("github.com/upstream/project");
  expect(block.getByLabelText("Target branch")).toHaveValue("release");
  expect(block.getByRole("checkbox", { name: "Clean updates merge by themselves" })).toBeChecked();
  expect(block.getByLabelText("Paths never sent")).toHaveValue("vendor/\ndocs/internal.md");
});

it("shows not checked when the target is readable and nobody has checked opening a PR", async () => {
  const checkedAt = "2027-01-01T10:00:00+00:00";
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_state: "readable",
      target_checked_at: checkedAt,
    }),
  };
  mount();
  expect(await screen.findByTestId("contribution-can-read")).toHaveTextContent(
    "Watcher can read target: yes",
  );
  expect(screen.getByTestId("contribution-can-open-pr")).toHaveTextContent(
    "Watcher can open a PR there: not checked",
  );
  const time = screen.getByTitle(checkedAt);
  expect(time.tagName).toBe("TIME");
  expect(time).toHaveAttribute("dateTime", checkedAt);
  expect(time.textContent).toMatch(/ago$/);
  expect(time.textContent).not.toContain(checkedAt);
  expect(screen.queryByText(checkedAt)).not.toBeInTheDocument();
  expect(screen.queryByTestId("contribution-no-watcher")).not.toBeInTheDocument();
});

it("shows whether a PR can be opened independently of whether the target is readable", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_state: "unreadable",
      target_checked_at: "2027-01-01T10:00:00+00:00",
      target_can_open_pr: true,
    }),
  };
  const first = mount();
  expect(await screen.findByTestId("contribution-can-read")).toHaveTextContent(
    "Watcher can read target: no",
  );
  expect(screen.getByTestId("contribution-can-open-pr")).toHaveTextContent(
    "Watcher can open a PR there: yes",
  );
  first.unmount();

  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_state: "readable",
      target_checked_at: "2027-01-01T10:00:00+00:00",
      target_can_open_pr: false,
    }),
  };
  mount();
  expect(await screen.findByTestId("contribution-can-read")).toHaveTextContent(
    "Watcher can read target: yes",
  );
  expect(screen.getByTestId("contribution-can-open-pr")).toHaveTextContent(
    "Watcher can open a PR there: no",
  );
});

it("shows not checked for an unreadable target when no PR value was stored", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_state: "unreadable",
      target_checked_at: "2027-01-01T10:00:00+00:00",
    }),
  };
  mount();
  expect(await screen.findByTestId("contribution-can-read")).toHaveTextContent(
    "Watcher can read target: no",
  );
  expect(screen.getByTestId("contribution-can-open-pr")).toHaveTextContent(
    "Watcher can open a PR there: not checked",
  );
});

it("with no watcher reporting, says so, names the command, and never shows the target as readable", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_state: "unknown",
      target_checked_at: null,
    }),
  };
  mount();
  const watcher = within(await screen.findByTestId("contribution-watcher"));
  expect(watcher.getByTestId("contribution-no-watcher")).toHaveTextContent(
    "No watcher has reported for this repository's target yet.",
  );
  const command = watcherCommand("core", window.location.origin);
  expect(watcher.getByTestId("contribution-no-watcher")).toHaveTextContent(command);
  expect(watcher.getByTestId("contribution-no-watcher")).toHaveTextContent(
    "from the repository's checkout",
  );
  expect(command).toContain(
    "gban fleet service install --name target-moved-core -- --repo .",
  );
  expect(command).toContain("--on target-moved");
  expect(command).toContain("--server");
  expect(command).toContain(window.location.origin);
  expect(command).toContain("--project core");
  expect(command).not.toContain("gbfleet until");
  expect(watcher.getByTestId("contribution-can-read")).toHaveTextContent("not reported");
  expect(watcher.getByTestId("contribution-can-open-pr")).toHaveTextContent("not reported");
  expect(watcher.getByTestId("contribution-can-read")).not.toHaveTextContent(/readable/i);
  expect(watcher.getByTestId("contribution-can-open-pr")).not.toHaveTextContent(/\byes\b/i);
  // Nobody has looked at the target yet: say so and show no number.
  expect(watcher.getByTestId("contribution-look-none")).toHaveTextContent("No look at the target yet");
  expect(watcher.queryByTestId("contribution-look-behind")).not.toBeInTheDocument();
});

it("shows commits behind, whether an update would conflict, and when the watcher looked", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_branch: "trunk",
      target_state: "readable",
      target_checked_at: "2027-01-01T12:00:00+00:00",
      last_look: {
        target_repo: "github.com/upstream/project",
        target_branch: "trunk",
        looked_at: "2027-01-01T12:00:00+00:00",
        failed: false,
        behind: 3007,
        conflict: true,
        conflict_count: 3,
        target_commit: "abc123",
        reason: "",
      },
    }),
  };
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  expect(await block.findByTestId("contribution-look-behind")).toHaveTextContent("3007");
  expect(block.getByTestId("contribution-look-conflict")).toHaveTextContent(
    "would conflict in 3 files",
  );
  expect(block.getByTestId("contribution-look")).toHaveTextContent("Looked");
  expect(block.getByTestId("contribution-look").querySelector("time")).toHaveAttribute(
    "dateTime",
    "2027-01-01T12:00:00+00:00",
  );
});

it("shows a failed look as failed with its time and never as zero commits behind", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_branch: "trunk",
      target_state: "readable",
      target_checked_at: "2027-01-01T12:00:00+00:00",
      last_look: {
        target_repo: "github.com/upstream/project",
        target_branch: "trunk",
        looked_at: "2027-01-01T12:30:00+00:00",
        failed: true,
        behind: null,
        conflict: null,
        conflict_count: null,
        target_commit: "",
        reason: "target fetch failed",
      },
    }),
  };
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  const failed = await block.findByTestId("contribution-look-failed");
  expect(failed).toHaveTextContent("Last look failed");
  expect(failed).toHaveTextContent("target fetch failed");
  expect(failed.querySelector("time")).toHaveAttribute("dateTime", "2027-01-01T12:30:00+00:00");
  expect(block.queryByTestId("contribution-look-behind")).not.toBeInTheDocument();
  expect(failed).not.toHaveTextContent(/0 commits behind/);
});

it("lists target branches with merge counts and picks one", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      branches: [
        { name: "release", merged_count: 12 },
        { name: "main", merged_count: 4 },
      ],
    }),
  };
  mount();
  const list = within(await screen.findByTestId("contribution-branches"));
  expect(list.getByText("12 merged PRs in the last 30 days")).toBeInTheDocument();
  expect(list.getByText("4 merged PRs in the last 30 days")).toBeInTheDocument();
  expect(list.getByText("busiest")).toBeInTheDocument();
  await userEvent.setup().click(list.getByRole("button", { name: "release" }));
  expect(screen.getByLabelText("Target branch")).toHaveValue("release");
});

it("says when no branch list has been reported", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", { method: "fork" }),
  };
  mount();
  expect(
    await screen.findByTestId("contribution-branches-empty"),
  ).toHaveTextContent("No branch list with merge counts has been reported yet");
});

it("shows only the method, its hint and save for an ordinary repository", async () => {
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  expect(await block.findByLabelText("Method")).toHaveValue("own");
  expect(
    block.getByText("Branches are pushed here and finished work goes nowhere else."),
  ).toBeInTheDocument();
  expect(block.getByRole("button", { name: "Save contribution" })).toBeInTheDocument();
  expect(block.queryByLabelText("Target repository")).not.toBeInTheDocument();
  expect(block.queryByLabelText("Target branch")).not.toBeInTheDocument();
  expect(block.queryByText("Target branches")).not.toBeInTheDocument();
  expect(
    block.queryByRole("checkbox", { name: "Clean updates merge by themselves" }),
  ).not.toBeInTheDocument();
  expect(block.queryByLabelText("Paths never sent")).not.toBeInTheDocument();
  expect(block.queryByTestId("contribution-watcher")).not.toBeInTheDocument();
});

it("does not claim a watcher state for a method that is not saved", async () => {
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  await userEvent.setup().selectOptions(await block.findByLabelText("Method"), "fork");
  expect(block.getByLabelText("Target repository")).toBeInTheDocument();
  expect(block.queryByTestId("contribution-watcher")).not.toBeInTheDocument();
});

it("saving own sends the stored target, branch, merge flag and paths", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_branch: "release",
      auto_merge: true,
      never_sent_paths: ["vendor/"],
    }),
  };
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  const user = userEvent.setup();
  await user.selectOptions(await block.findByLabelText("Method"), "own");
  expect(block.queryByLabelText("Target repository")).not.toBeInTheDocument();
  expect(block.queryByTestId("contribution-watcher")).toBeInTheDocument();
  await user.click(block.getByRole("button", { name: "Save contribution" }));
  expect(setContribution).toHaveBeenCalledWith("core", {
    repo: "github.com/acme/web",
    method: "own",
    target_repo: "github.com/upstream/project",
    target_branch: "release",
    auto_merge: true,
    never_sent_paths: ["vendor/"],
  });
});

it("hides paths and the PR row for follow, and keeps the stored paths on save", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "follow",
      target_repo: "github.com/upstream/project",
      target_branch: "main",
      never_sent_paths: ["vendor/"],
      target_state: "readable",
      target_checked_at: "2027-01-01T10:00:00+00:00",
      target_can_open_pr: true,
    }),
  };
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  expect(await block.findByLabelText("Target repository")).toBeInTheDocument();
  expect(block.queryByLabelText("Paths never sent")).not.toBeInTheDocument();
  expect(block.queryByTestId("contribution-can-open-pr")).not.toBeInTheDocument();
  expect(block.getByTestId("contribution-can-read")).toHaveTextContent("Watcher can read target: yes");
  await userEvent.setup().click(block.getByRole("button", { name: "Save contribution" }));
  expect(setContribution).toHaveBeenCalledWith(
    "core",
    expect.objectContaining({
      method: "follow",
      target_repo: "github.com/upstream/project",
      never_sent_paths: ["vendor/"],
    }),
  );
});

it("saves shared with this repository as the target and restores the previous target", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_branch: "main",
    }),
  };
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  const user = userEvent.setup();
  await user.selectOptions(await block.findByLabelText("Method"), "shared");
  const target = block.getByLabelText("Target repository");
  expect(target).toHaveValue("github.com/acme/web");
  expect(target).toHaveProperty("readOnly", true);
  await user.click(block.getByRole("button", { name: "Save contribution" }));
  expect(setContribution).toHaveBeenCalledWith(
    "core",
    expect.objectContaining({
      repo: "github.com/acme/web",
      method: "shared",
      target_repo: "github.com/acme/web",
      target_branch: "main",
    }),
  );
  await user.selectOptions(block.getByLabelText("Method"), "fork");
  expect(block.getByLabelText("Target repository")).toHaveValue("github.com/upstream/project");
  await user.selectOptions(block.getByLabelText("Method"), "shared");
  await user.selectOptions(block.getByLabelText("Method"), "follow");
  expect(block.getByLabelText("Target repository")).toHaveValue("github.com/upstream/project");
  expect(block.getByLabelText("Target repository")).toHaveProperty("readOnly", false);
});

it("keeps Saved after the mutation's data arrives, until the next edit", async () => {
  byRepo = {
    "github.com/acme/web": setting("github.com/acme/web", {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_branch: "main",
      target_state: "readable",
      target_checked_at: "2027-01-01T10:00:00+00:00",
    }),
  };
  const { qc } = mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  const user = userEvent.setup();
  const branch = await block.findByLabelText("Target branch");
  await user.clear(branch);
  await user.type(branch, "release");
  await user.click(block.getByRole("button", { name: "Save contribution" }));
  expect(await block.findByRole("button", { name: "Saved" })).toBeInTheDocument();
  await qc.invalidateQueries({ queryKey: ["contributions", "core"] });
  await waitFor(() => {
    expect(block.getByRole("button", { name: "Saved" })).toBeInTheDocument();
  });
  expect(block.getByLabelText("Target branch")).toHaveValue("release");
  await user.type(block.getByLabelText("Target branch"), "2");
  expect(block.getByRole("button", { name: "Save contribution" })).toBeInTheDocument();
});

it("keeps unsaved text when a refetch brings a new watcher time", async () => {
  const repo = "github.com/acme/web";
  byRepo = {
    [repo]: setting(repo, {
      method: "fork",
      target_repo: "github.com/upstream/project",
      target_branch: "main",
      target_state: "readable",
      target_checked_at: "2027-01-01T10:00:00+00:00",
    }),
  };
  const { qc } = mount();
  const block = within(await screen.findByTestId(`contribution-block-${repo}`));
  const branch = await block.findByLabelText("Target branch");
  await userEvent.setup().type(branch, "-wip");
  expect(branch).toHaveValue("main-wip");
  byRepo[repo] = setting(repo, {
    method: "fork",
    target_repo: "github.com/upstream/project",
    target_branch: "main",
    target_state: "readable",
    target_checked_at: "2027-01-01T12:30:00+00:00",
  });
  await qc.invalidateQueries({ queryKey: ["contributions", "core", repo] });
  await waitFor(() => {
    expect(block.getByTitle("2027-01-01T12:30:00+00:00")).toBeInTheDocument();
  });
  expect(block.getByLabelText("Target branch")).toHaveValue("main-wip");
});

it("shows the server's refusal when a save is rejected", async () => {
  setContribution.mockRejectedValueOnce(
    new Error(JSON.stringify({ detail: "method 'fork' needs a target repository" })),
  );
  mount();
  const block = within(await screen.findByTestId("contribution-block-github.com/acme/web"));
  const user = userEvent.setup();
  await user.selectOptions(await block.findByLabelText("Method"), "fork");
  await user.click(block.getByRole("button", { name: "Save contribution" }));
  expect(await block.findByText("method 'fork' needs a target repository")).toBeInTheDocument();
});

it("splits never-sent paths on newlines and commas", () => {
  expect(contributionPaths("vendor/\n*.lock, dist/ , \n")).toEqual([
    "vendor/",
    "*.lock",
    "dist/",
  ]);
});

it("names all four contribution methods", () => {
  expect(CONTRIBUTION_METHODS.map((m) => m.value)).toEqual(["own", "fork", "follow", "shared"]);
});
