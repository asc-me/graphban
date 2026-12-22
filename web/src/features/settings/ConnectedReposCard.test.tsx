/** Connected repositories on the project page (GRPH-2692): each repository with the machines that
 * reported it and when, and a listed one nobody reported as "not connected" with the command. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { ConnectedReposCard } from "@/features/settings/ConnectedReposCard";
import type { ConnectedRepos } from "@/lib/types";

const recent = new Date(Date.now() - 5 * 60_000).toISOString();
const older = new Date(Date.now() - 3 * 3600_000).toISOString();

const payload: ConnectedRepos = {
  project_id: "core",
  command: "gban adopt --project core",
  repos: [
    {
      repo: "github.com/acme/api", listed: true, connected: true, command: "",
      machines: [
        { id: "mch_1", machine: "laptop", path: "/work/api", at: recent },
        { id: "mch_2", machine: "desk", path: "/src/api", at: older },
      ],
    },
    { repo: "github.com/acme/web", listed: true, connected: false, machines: [], command: "gban adopt --project core" },
  ],
};

const connectedRepos = vi.fn(async (_id: string): Promise<ConnectedRepos> => payload);

vi.mock("@/lib/api", () => ({
  api: { connectedRepos: (id: string) => connectedRepos(id) },
}));

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <ConnectedReposCard projectId="core" />
    </QueryClientProvider>,
  );
}

it("lists each repository with the machines that reported it and when", async () => {
  mount();
  const api = await screen.findByTestId("connected-repo-github.com/acme/api");
  expect(connectedRepos).toHaveBeenCalledWith("core");
  expect(within(api).getByText("laptop")).toBeInTheDocument();
  expect(within(api).getByText("/work/api")).toBeInTheDocument();
  expect(within(api).getByText("reported 5m ago")).toBeInTheDocument();
  expect(within(api).getByText("desk")).toBeInTheDocument();
  expect(within(api).getByText("reported 3h ago")).toBeInTheDocument();
  expect(within(api).queryByText("not connected")).toBeNull();
});

it("shows a listed repository no machine reported as not connected with the gban adopt command", async () => {
  mount();
  const web = await screen.findByTestId("connected-repo-github.com/acme/web");
  expect(within(web).getByText("not connected")).toBeInTheDocument();
  expect(within(web).getByText("gban adopt --project core")).toBeInTheDocument();
});

it("says the read failed rather than reading as not connected", async () => {
  connectedRepos.mockRejectedValueOnce(new Error("boom"));
  mount();
  expect(await screen.findByText("boom")).toBeInTheDocument();
  expect(screen.queryByText("not connected")).toBeNull();
});
