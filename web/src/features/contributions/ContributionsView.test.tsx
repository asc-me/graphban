import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ContributionsView } from "@/features/contributions/ContributionsView";
import { ProjectProvider } from "@/features/ProjectContext";
import type {
  ContributionReadyGroup,
  ContributionRequest,
  ContributionSetting,
} from "@/lib/types";

const ready = vi.fn(async (..._a: unknown[]): Promise<{ groups: ContributionReadyGroup[] }> => ({
  groups: [],
}));
const contributions = vi.fn(
  async (..._a: unknown[]): Promise<{ contributions: ContributionSetting[] }> => ({
    contributions: [],
  }),
);
const requests = vi.fn(
  async (..._a: unknown[]): Promise<{ requests: ContributionRequest[] }> => ({ requests: [] }),
);
const sendRequest = vi.fn(
  async (..._a: unknown[]): Promise<ContributionRequest> => ({
    id: "req1",
    repo: "github.com/acme/app",
    status: "prepared",
    target_repo: "github.com/upstream/project",
    target_branch: "trunk",
    items: [],
    dependencies: [],
    preview: {
      title: "Add a feature",
      description: "Adds the feature in plain words.",
      files: [],
      size: 0,
      branch: "gbfleet/contribute/req1",
      commit: "e".repeat(40),
      target_commit: "c".repeat(40),
      target_branch: "trunk",
      preview_id: "p".repeat(64),
    },
    file_versions: {},
    approval: {
      by: "u1",
      at: "2027-01-02T12:00:00+00:00",
      branch: "gbfleet/contribute/req1",
      commit: "e".repeat(40),
      target_commit: "c".repeat(40),
      title: "Add a feature",
      description: "Adds the feature in plain words.",
      target_repo: "github.com/upstream/project",
      target_branch: "trunk",
    },
    approved: true,
    created_at: null,
    prepared_at: null,
  }),
);
const createRequest = vi.fn(
  async (..._a: unknown[]): Promise<ContributionRequest> => ({
    id: "req1",
    repo: "github.com/acme/app",
    status: "requested",
    target_repo: "github.com/upstream/project",
    target_branch: "trunk",
    items: [],
    dependencies: [],
    preview: null,
    file_versions: {},
    created_at: null,
    prepared_at: null,
  }),
);

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    contributionReady: (...a: unknown[]) => ready(...a),
    contributions: (...a: unknown[]) => contributions(...a),
    contributionRequests: (...a: unknown[]) => requests(...a),
    createContributionRequest: (...a: unknown[]) => createRequest(...a),
    sendContributionRequest: (...a: unknown[]) => sendRequest(...a),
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

const READY_GROUP: ContributionReadyGroup = {
  kind: "prd",
  id: "GRPH-P170",
  title: "Contributing",
  items: [
    {
      id: "GRPH-1",
      title: "A finished ticket with a very long unbroken titleThatKeepsGoingAndGoing",
      status: "done",
      contribution_state: "not_sent",
      prd_id: "GRPH-P170",
      line_id: null,
      repo: "github.com/acme/app",
    },
  ],
};

beforeEach(() => {
  ready.mockReset();
  ready.mockResolvedValue({ groups: [] });
  contributions.mockReset();
  contributions.mockResolvedValue({ contributions: [] });
  requests.mockReset();
  requests.mockResolvedValue({ requests: [] });
  createRequest.mockReset();
  sendRequest.mockReset();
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

  it("links each ticket id to the ticket and wraps a long title", async () => {
    ready.mockResolvedValue({ groups: [READY_GROUP] });
    contributions.mockResolvedValue({ contributions: [setting("fork")] });
    show();
    const item = await screen.findByTestId("contribution-item-GRPH-1");
    expect(item).toHaveClass("break-words");
    const link = screen.getByRole("link", { name: "GRPH-1" });
    expect(link).toHaveAttribute("href", "/tracker?select=GRPH-1");
  });

  it("sends the picked tickets to prepare a contribution", async () => {
    ready.mockResolvedValue({ groups: [READY_GROUP] });
    contributions.mockResolvedValue({ contributions: [setting("fork")] });
    createRequest.mockResolvedValue({
      id: "req1",
      repo: "github.com/acme/app",
      status: "requested",
      target_repo: "github.com/upstream/project",
      target_branch: "trunk",
      items: [{ id: "GRPH-1", title: READY_GROUP.items[0].title }],
      dependencies: [],
      preview: null,
      file_versions: {},
      created_at: null,
      prepared_at: null,
    });
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("contribution-select-GRPH-1"));
    await user.click(screen.getByRole("button", { name: "Prepare contribution" }));
    await waitFor(() =>
      expect(createRequest).toHaveBeenCalledWith("core", {
        repo: "github.com/acme/app",
        items: ["GRPH-1"],
      }),
    );
  });

  it("shows the prepared preview, its file list, size and unpicked dependencies", async () => {
    ready.mockResolvedValue({ groups: [] });
    contributions.mockResolvedValue({ contributions: [setting("fork")] });
    requests.mockResolvedValue({
      requests: [
        {
          id: "req1",
          repo: "github.com/acme/app",
          status: "prepared",
          target_repo: "github.com/upstream/project",
          target_branch: "trunk",
          items: [{ id: "GRPH-1", title: "Add a feature" }],
          dependencies: [{ id: "GRPH-9", title: "Unpicked prerequisite" }],
          preview: {
            title: "Add a feature",
            description: "Adds the feature in plain words.",
            files: [{ path: "src/a.py", additions: 3, deletions: 1 }],
            size: 4,
            branch: "gbfleet/contribute/req1",
            commit: "e".repeat(40),
            target_commit: "c".repeat(40),
            target_branch: "trunk",
            preview_id: "p".repeat(64),
          },
          file_versions: { "src/a.py": "a".repeat(40) },
          created_at: "2027-01-01T00:00:00+00:00",
          prepared_at: "2027-01-01T00:01:00+00:00",
        },
      ],
    });
    show();
    const card = await screen.findByTestId("contribution-request-req1");
    expect(card).toHaveTextContent("Add a feature");
    expect(card).toHaveTextContent("Adds the feature in plain words.");
    expect(screen.getByTestId("contribution-preview-files-req1")).toHaveTextContent("src/a.py");
    expect(screen.getByTestId("contribution-preview-files-req1")).toHaveTextContent("+3 -1");
    expect(screen.getByTestId("contribution-preview-size-req1")).toHaveTextContent(
      "4 changed lines",
    );
    expect(screen.getByTestId("contribution-preview-dependencies-req1")).toHaveTextContent(
      "GRPH-9",
    );
    expect(screen.getByTestId("contribution-preview-dependencies-req1")).toHaveTextContent(
      "Unpicked prerequisite",
    );
  });

  it("shows the plain reason when a contribution could not be prepared", async () => {
    ready.mockResolvedValue({ groups: [] });
    contributions.mockResolvedValue({ contributions: [setting("fork")] });
    requests.mockResolvedValue({
      requests: [
        {
          id: "req3",
          repo: "github.com/acme/app",
          status: "failed",
          target_repo: "github.com/upstream/project",
          target_branch: "trunk",
          items: [{ id: "GRPH-1", title: "Add a feature" }],
          dependencies: [],
          preview: null,
          failure_reason: "src/a.py conflicts with GRPH-9: needs one that was not picked",
          file_versions: {},
          created_at: null,
          prepared_at: null,
        },
      ],
    });
    show();
    expect(await screen.findByTestId("contribution-request-req3-failed")).toHaveTextContent(
      "src/a.py conflicts with GRPH-9: needs one that was not picked",
    );
    expect(screen.queryByTestId("contribution-request-req3-waiting")).not.toBeInTheDocument();
  });

  it("says a requested contribution is waiting for the watcher", async () => {
    ready.mockResolvedValue({ groups: [] });
    contributions.mockResolvedValue({ contributions: [setting("fork")] });
    requests.mockResolvedValue({
      requests: [
        {
          id: "req2",
          repo: "github.com/acme/app",
          status: "requested",
          target_repo: "github.com/upstream/project",
          target_branch: "trunk",
          items: [{ id: "GRPH-1", title: "Add a feature" }],
          dependencies: [],
          preview: null,
          file_versions: {},
          created_at: null,
          prepared_at: null,
        },
      ],
    });
    show();
    expect(await screen.findByTestId("contribution-request-req2-waiting")).toHaveTextContent(
      "Waiting for the watcher to prepare this branch.",
    );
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

  const previewRequest = (overrides: Partial<ContributionRequest> = {}): ContributionRequest => ({
    id: "req1",
    repo: "github.com/acme/app",
    status: "prepared",
    target_repo: "github.com/upstream/project",
    target_branch: "trunk",
    items: [{ id: "GRPH-1", title: "Add a feature" }],
    dependencies: [],
    preview: {
      title: "Add a feature",
      description: "Adds the feature in plain words.",
      files: [{ path: "src/a.py", additions: 3, deletions: 1 }],
      size: 4,
      branch: "gbfleet/contribute/req1",
      commit: "e".repeat(40),
      target_commit: "c".repeat(40),
      target_branch: "trunk",
      preview_id: "p".repeat(64),
    },
    file_versions: { "src/a.py": "a".repeat(40) },
    approval: null,
    approved: false,
    created_at: null,
    prepared_at: null,
    ...overrides,
  });

  it("sends the exact prepared preview when a person presses Send", async () => {
    requests.mockResolvedValue({ requests: [previewRequest()] });
    sendRequest.mockResolvedValue(previewRequest({ approved: true }));
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("send-contribution-req1"));
    await waitFor(() =>
      expect(sendRequest).toHaveBeenCalledWith(
        "core",
        "req1",
        "github.com/acme/app",
        "e".repeat(40),
        "p".repeat(64),
      ),
    );
  });

  it("shows the target branch the preview really used and shows a Send refusal", async () => {
    requests.mockResolvedValue({ requests: [previewRequest()] });
    sendRequest.mockRejectedValueOnce(
      Object.assign(
        new Error(
          JSON.stringify({
            detail: "github.com/acme/app does not send work to a target; set its method to fork or shared",
          }),
        ),
        { status: 422 },
      ),
    );
    show();
    const user = userEvent.setup();
    expect(await screen.findByTestId("contribution-preview-target-req1")).toHaveTextContent(
      "Target branch: trunk",
    );
    await user.click(await screen.findByTestId("send-contribution-req1"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "does not send work to a target",
    );
  });

  it("says a sent preview is waiting for the watcher and needs Send again when changed", async () => {
    requests.mockResolvedValue({
      requests: [
        previewRequest({ approved: true }),
        previewRequest({ id: "req2", approved: false }),
      ],
    });
    show();
    expect(await screen.findByTestId("contribution-sent-req1")).toHaveTextContent(
      "waiting for the target pull request",
    );
    expect(screen.queryByTestId("send-contribution-req1")).not.toBeInTheDocument();
    expect(screen.getByTestId("send-contribution-req2")).toBeInTheDocument();
  });

  it("shows the opened target pull request link", async () => {
    requests.mockResolvedValue({
      requests: [
        previewRequest({
          status: "opened",
          approved: true,
          pr_number: 42,
          pr_url: "https://github.com/upstream/project/pull/42",
        }),
      ],
    });
    show();
    const opened = await screen.findByTestId("contribution-opened-req1");
    expect(opened).toHaveTextContent("#42");
    expect(opened.querySelector("a")).toHaveAttribute(
      "href",
      "https://github.com/upstream/project/pull/42",
    );
    expect(screen.queryByTestId("send-contribution-req1")).not.toBeInTheDocument();
  });

  it("reloads the preview and says so when Send is refused as stale", async () => {
    requests
      .mockResolvedValueOnce({ requests: [previewRequest()] })
      .mockResolvedValue({
        requests: [
          previewRequest({
            preview: {
              ...previewRequest().preview!,
              commit: "f".repeat(40),
              files: [
                { path: "src/a.py", additions: 3, deletions: 1 },
                { path: "secret.env", additions: 1, deletions: 0 },
              ],
            },
          }),
        ],
      });
    sendRequest.mockRejectedValueOnce(
      Object.assign(new Error(JSON.stringify({ detail: "the preview changed; check it again" })), {
        status: 409,
      }),
    );
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("send-contribution-req1"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "the preview changed; check it again",
    );
    await waitFor(() => expect(requests).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("secret.env")).toBeInTheDocument();
  });

  it("shows a plain opening problem instead of waiting for ever", async () => {
    requests.mockResolvedValue({
      requests: [
        previewRequest({
          approved: true,
          opening_problem: "the prepared branch could not be pushed: refused",
        }),
      ],
    });
    show();
    const problem = await screen.findByTestId("contribution-opening-problem-req1");
    expect(problem).toHaveTextContent("could not be pushed: refused");
    expect(screen.queryByTestId("contribution-sent-req1")).not.toBeInTheDocument();
  });

  it("shows the target-changed text instead of Send after a sent preview's target moved", async () => {
    requests.mockResolvedValue({
      requests: [
        previewRequest({
          approved: false,
          approval: {
            by: "u1",
            at: "2027-01-02T12:00:00+00:00",
            branch: "gbfleet/contribute/req1",
            commit: "e".repeat(40),
            target_commit: "c".repeat(40),
            title: "Add a feature",
            description: "Adds the feature in plain words.",
            target_repo: "github.com/upstream/project",
            target_branch: "trunk",
          },
          target_problem: "the target changed after this preview was made; prepare it again",
        }),
      ],
    });
    show();
    const changed = await screen.findByTestId("contribution-target-changed-req1");
    expect(changed).toHaveTextContent(
      "the target changed after this preview was made; prepare it again",
    );
    expect(screen.queryByTestId("send-contribution-req1")).not.toBeInTheDocument();
  });

  it("still offers Send before approval and shows the target-changed 409 refusal", async () => {
    requests.mockResolvedValue({
      requests: [
        previewRequest({
          target_problem: "the target changed after this preview was made; prepare it again",
        }),
      ],
    });
    sendRequest.mockRejectedValueOnce(
      Object.assign(
        new Error(
          JSON.stringify({
            detail: "the target changed after this preview was made; prepare it again",
          }),
        ),
        { status: 409 },
      ),
    );
    show();
    const user = userEvent.setup();
    await user.click(await screen.findByTestId("send-contribution-req1"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "the target changed after this preview was made; prepare it again",
    );
  });
});
