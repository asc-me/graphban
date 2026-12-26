import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { IntegrationsPanel, SettingsView } from "@/features/settings/SettingsView";
import type { InstallationView } from "@/lib/api";

/** GRPH-2851 (GRPH-P136 "The installation"): GitHub on a project is an installation granted
 *  onto it. The account-and-repo form is gone, and a project whose only GitHub data is the old
 *  `github_connected` / `github_account` / `github_repo` strings is not shown as connected. */

const { platformSpy, projectInstallationsSpy, configSpy, installationsSpy, githubAppSpy } = vi.hoisted(() => ({
  platformSpy: vi.fn(),
  projectInstallationsSpy: vi.fn(),
  configSpy: vi.fn(),
  installationsSpy: vi.fn(),
  githubAppSpy: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    platform: platformSpy, projectInstallations: projectInstallationsSpy, config: configSpy,
    installations: installationsSpy, installationsPull: vi.fn(), githubApp: githubAppSpy,
  },
}));

vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({ activeId: "prj_a", active: { id: "prj_a" } }),
}));

const legacyOnly = {
  project_id: "prj_a", llm_mode: "local", github_connected: true, github_account: "acme",
  github_repo: "acme/app", github_scope: "repo · read/write", gdrive_connected: false,
  gdrive_account: "", gdrive_folder: "", rate_limit_per_min: 60, turnstile_sitekey: "",
  intake_enabled: false, public_form_enabled: false, public_roadmap_enabled: false,
  public_issues_enabled: false, public_requests_enabled: false,
};

const gh = (over: Partial<InstallationView> = {}): InstallationView => ({
  id: "ins_g", shelf: "forge", connector: "github", supported: true, read_only: false,
  unsupported_label: null, account_label: "acme-org", permissions: [], key_fingerprint: null,
  holder: "box", holder_deployment_id: null, local_copy: false, holders: ["box"],
  grants: [{ project_id: "prj_a", repo_url: "github.com/acme/rocket", reach: "unknown" }],
  base_hash: null, token_stop: null, ...over,
});

function renderPanel(installations: InstallationView[], hosted = false) {
  platformSpy.mockResolvedValue(legacyOnly);
  projectInstallationsSpy.mockResolvedValue({ project_id: "prj_a", installations });
  configSpy.mockResolvedValue({ hosted_mode: hosted });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <IntegrationsPanel />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function renderSettingsAt(path: string) {
  platformSpy.mockResolvedValue(legacyOnly);
  projectInstallationsSpy.mockResolvedValue({ project_id: "prj_a", installations: [] });
  configSpy.mockResolvedValue({ hosted_mode: false });
  installationsSpy.mockResolvedValue({ shelves: {}, other: [], catalog: { state: "known", reason: null } });
  githubAppSpy.mockReturnValue(new Promise(() => {}));
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <SettingsView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Settings > GitHub is an installation (GRPH-2851)", () => {
  it("does not show a project with only the old account string as connected", async () => {
    renderPanel([]);
    expect(await screen.findByTestId("project-github-none")).toBeTruthy();
    expect(screen.queryByText("acme/app")).toBeNull();
    // The account-and-repo form is removed.
    expect(screen.queryByPlaceholderText("acme/app")).toBeNull();
    expect(screen.queryByText("Account / org")).toBeNull();
  });

  it("lists the GitHub installation granted onto the project", async () => {
    renderPanel([gh(), gh({ id: "ins_l", connector: "linear", shelf: "tracker" })]);
    const row = await screen.findByTestId("project-installation-ins_g");
    expect(row.textContent).toContain("acme-org");
    expect(row.textContent).toContain("github.com/acme/rocket");
    expect(screen.queryByTestId("project-installation-ins_l")).toBeNull();
    expect(screen.queryByTestId("project-github-none")).toBeNull();
  });
});

describe("Integrations points at a page that exists (GRPH-3120)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("follows the Integrations link to the Installations section under This box", async () => {
    renderSettingsAt("/settings/project/integrations");
    const link = await screen.findByTestId("project-github-installations-link");
    expect(link.getAttribute("href")).toBe("/settings/deployment/installations");
    await userEvent.click(link);
    expect(await screen.findByText("Installations", { selector: "div.text-lead" })).toBeTruthy();
    expect(screen.queryByTestId("project-github-none")).toBeNull();
    // The menu entry the sentence names exists, and is the active one.
    const entry = screen.getByRole("link", { name: "Installations" });
    expect(entry.className).toContain("bg-surface-3");
  });

  it("keeps the GitHub page to the App panel, without the installations section", async () => {
    renderSettingsAt("/settings/deployment/github");
    await screen.findByRole("link", { name: "GitHub" });
    expect(githubAppSpy).toHaveBeenCalled();
    expect(installationsSpy).not.toHaveBeenCalled();
    expect(screen.queryByText("Installations", { selector: "div.text-lead" })).toBeNull();
  });

  it("on hosted names no Installations page, since there is none", async () => {
    renderPanel([], true);
    expect(await screen.findByTestId("project-github-none")).toBeTruthy();
    await vi.waitFor(() => expect(configSpy).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId("project-github-installations-link")).toBeNull();
  });
});
