import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { GitHubAppPanel, permissionLine } from "@/features/settings/GitHubAppPanel";
import { SettingsView } from "@/features/settings/SettingsView";
import { api } from "@/lib/api";
import type { GitHubAppView } from "@/lib/api";
import { settingsPath } from "@/lib/routes";

const { configSpy } = vi.hoisted(() => ({
  configSpy: vi.fn(async () => ({ hosted_mode: false, signup_mode: "closed" })),
}));

vi.mock("@/lib/api", () => ({
  api: {
    projects: vi.fn(async () => []),
    config: configSpy,
    githubApp: vi.fn(),
    githubAppManifest: vi.fn(),
    githubAppRotateKey: vi.fn(),
    githubAppCheckReach: vi.fn(),
    githubAppDisconnect: vi.fn(),
    credentials: vi.fn(async () => []),
    platform: vi.fn(async () => null),
    syncStatus: vi.fn(async () => ({ linked: false, url: "", projects: [] })),
    members: vi.fn(async () => []),
    apiKeys: vi.fn(async () => []),
  },
}));

const PERMISSIONS = {
  contents: "write", pull_requests: "write", checks: "read", actions: "read", metadata: "read",
};

const PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----";

const view = (over: Partial<GitHubAppView> = {}): GitHubAppView => ({
  state: "connected",
  permissions: { ...PERMISSIONS },
  app: {
    app_id: "998877", slug: "graphban-drains", name: "Graphban drains", owner: "acme",
    html_url: "https://github.com/organizations/acme/settings/apps/graphban-drains",
    key_set: true, key_fingerprint: "SHA256:AA:BB:CC", key_updated_at: null,
    install_url: "https://github.com/organizations/acme/settings/apps/graphban-drains/installations/new",
  },
  manifest: null,
  projects: [
    { project_id: "p1", name: "App", tag: "APP", repository: "acme/app", state: "reachable",
      installation_id: "42", detail: "" },
    { project_id: "p2", name: "Web", tag: "WEB", repository: "acme/web", state: "not_installed",
      installation_id: "", detail: "the App is not installed on this repository" },
    { project_id: "p3", name: "Ops", tag: "OPS", repository: "acme/ops", state: "unknown",
      installation_id: "", detail: "the box could not reach GitHub: ConnectError" },
    { project_id: "p4", name: "None", tag: "NON", repository: "", state: "no_repository",
      installation_id: "", detail: "this project has no repository recorded" },
    { project_id: "p5", name: "Gl", tag: "GLB", repository: "acme/gl", state: "not_github",
      installation_id: "", detail: "gitlab.com is not GitHub, so a GitHub App cannot reach it" },
  ],
  reach_checked_at: "2026-12-20T00:00:00+00:00",
  reach_problem: "",
  ...over,
});

const MANIFEST_OUT = {
  url: "https://github.com/organizations/acme/settings/apps/new?state=STATE",
  manifest: { name: "Graphban drains", redirect_url: "http://box/api/settings/github-app/callback",
              default_permissions: { ...PERMISSIONS } },
  state: "STATE",
  redirect_url: "http://box/api/settings/github-app/callback",
  expires_at: "2026-12-20T00:15:00+00:00",
};

function mount(path = "/settings/deployment/github") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <GitHubAppPanel />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function renderSettingsAt(path: string, hosted: boolean) {
  configSpy.mockResolvedValue({ hosted_mode: hosted, signup_mode: "closed" });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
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
  vi.mocked(api.githubApp).mockResolvedValue(view());
  vi.mocked(api.githubAppManifest).mockResolvedValue(MANIFEST_OUT);
  vi.mocked(api.githubAppCheckReach).mockResolvedValue(view());
  vi.mocked(api.githubAppRotateKey).mockResolvedValue(view());
  vi.mocked(api.githubAppDisconnect).mockResolvedValue(view({ state: "not_connected", app: null }));
});
afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); });

describe("GitHubAppPanel", () => {
  it("shows an API error as an error, not an empty repository list", async () => {
    vi.mocked(api.githubApp).mockRejectedValue(new Error("boom"));
    mount();
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
    expect(screen.queryByTestId("reach-list")).toBeNull();
    expect(screen.queryByText("No projects on this box yet.")).toBeNull();
  });

  it("lists each project's repository", async () => {
    mount();
    expect(await screen.findByTestId("reach-list")).toBeInTheDocument();
    expect(screen.getByText("acme/app")).toBeInTheDocument();
    expect(screen.getByText("acme/web")).toBeInTheDocument();
    expect(screen.getByText("no repository recorded")).toBeInTheDocument();
  });

  it("gives each reach answer its own label", async () => {
    mount();
    const chips = await screen.findAllByTestId("reach-chip");
    const byState = Object.fromEntries(chips.map((c) => [c.getAttribute("data-state"), c.textContent]));
    expect(byState.reachable).toBe("Reaches it");
    expect(byState.not_installed).toBe("Not installed");
    expect(byState.unknown).toBe("Can't tell");
    expect(byState.no_repository).toBe("No repository");
    expect(byState.not_github).toBe("Not GitHub");
  });

  it("never shows an unchecked repository as one the App cannot reach", async () => {
    // What the server actually answers before any check: every GitHub repository is
    // `unknown` / "not checked yet". `reachable` and `not_installed` are measured answers
    // and cannot exist beside a null reach_checked_at; only no_repository / not_github
    // are answered without asking GitHub.
    vi.mocked(api.githubApp).mockResolvedValue(view({
      reach_checked_at: null,
      projects: view().projects.map((p) =>
        p.state === "no_repository" || p.state === "not_github"
          ? p
          : { ...p, state: "unknown" as const, installation_id: "", detail: "not checked yet" }),
    }));
    mount();
    expect(await screen.findByTestId("reach-checked")).toHaveTextContent("Not checked yet");
    const chips = await screen.findAllByTestId("reach-chip");
    const labels = chips.map((c) => c.textContent);
    expect(labels).not.toContain("Reaches it");
    expect(labels).not.toContain("Not installed");
    expect(screen.getAllByText("not checked yet")).toHaveLength(3);
  });

  it("shows the reason a repository could not be checked", async () => {
    mount();
    expect(await screen.findByText("the box could not reach GitHub: ConnectError")).toBeInTheDocument();
  });

  it("shows a reach problem as an alert", async () => {
    vi.mocked(api.githubApp).mockResolvedValue(view({
      reach_problem: "the stored private key could not be read",
    }));
    mount();
    expect(await screen.findByRole("alert")).toHaveTextContent("could not be read");
  });

  it("shows the fingerprint and never the key", async () => {
    mount();
    expect(await screen.findByTestId("key-fingerprint")).toHaveTextContent("SHA256:AA:BB:CC");
    expect(screen.queryByText(/BEGIN RSA PRIVATE KEY/)).toBeNull();
  });

  it("lists exactly the five permissions the manifest asked for", async () => {
    mount();
    const list = await screen.findByTestId("permissions");
    expect(list.textContent).toContain("Contents — read and write");
    expect(list.textContent).toContain("Pull requests — read and write");
    expect(list.textContent).toContain("Checks — read");
    expect(list.textContent).toContain("Actions — read");
    expect(list.textContent).toContain("Metadata — read");
    expect(list.querySelectorAll("li")).toHaveLength(5);
  });

  it("reads the permissions from the server rather than naming its own", async () => {
    vi.mocked(api.githubApp).mockResolvedValue(view({
      permissions: { contents: "read", metadata: "read" },
    }));
    mount();
    const list = await screen.findByTestId("permissions");
    expect(list.querySelectorAll("li")).toHaveLength(2);
    expect(list.textContent).toContain("Contents — read");
    expect(list.textContent).not.toContain("Pull requests");
  });

  it("checks reach on demand", async () => {
    mount();
    await screen.findByTestId("reach-list");
    await userEvent.click(screen.getByRole("button", { name: "Check reach" }));
    await waitFor(() => expect(api.githubAppCheckReach).toHaveBeenCalled());
  });

  it("cannot check reach with no App connected", async () => {
    vi.mocked(api.githubApp).mockResolvedValue(view({ state: "not_connected", app: null }));
    mount();
    const button = await screen.findByRole("button", { name: "Check reach" });
    expect(button).toBeDisabled();
    expect(screen.getByText("Connect an App first — there is nothing to ask as.")).toBeInTheDocument();
  });

  it("rotates the key by sending what the person pasted", async () => {
    mount();
    await screen.findByTestId("key-fingerprint");
    await userEvent.click(screen.getByText("Rotate the private key"));
    await userEvent.type(screen.getByLabelText("New private key"), PEM);
    await userEvent.click(screen.getByRole("button", { name: "Store the new key" }));
    await waitFor(() => expect(api.githubAppRotateKey).toHaveBeenCalledWith(PEM));
  });

  it("disconnects on request", async () => {
    mount();
    await screen.findByTestId("key-fingerprint");
    await userEvent.click(screen.getByRole("button", { name: "Disconnect the App from this box" }));
    await waitFor(() => expect(api.githubAppDisconnect).toHaveBeenCalled());
  });

  it("says the App is connected when GitHub sends the browser back", async () => {
    mount("/settings/deployment/github?app=connected");
    expect(await screen.findByTestId("app-connected")).toBeInTheDocument();
  });

  it("shows GitHub's refusal with its reason", async () => {
    mount("/settings/deployment/github?app=refused&reason=the%20flow%20expired");
    expect(await screen.findByTestId("app-refused")).toHaveTextContent("the flow expired");
  });
});

describe("GitHubAppPanel create flow", () => {
  it("posts the manifest the SERVER prepared to the operator's own org", async () => {
    // THE CALL. A panel that built its own manifest, or posted to a Graphban-owned org, would
    // pass every test written against the API alone.
    const submit = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    vi.mocked(api.githubApp).mockResolvedValue(view({ state: "not_connected", app: null }));
    mount();
    await userEvent.type(await screen.findByLabelText("GitHub organization"), "acme");
    await userEvent.click(screen.getByRole("button", { name: "Create the App on GitHub" }));
    await waitFor(() => expect(api.githubAppManifest).toHaveBeenCalledWith(
      { org: "acme", name: "Graphban drains" }));
    await waitFor(() => expect(submit).toHaveBeenCalled());
    const form = screen.getByTestId("manifest-form");
    expect(form).toHaveAttribute("action", MANIFEST_OUT.url);
    expect(form).toHaveAttribute("method", "POST");
    const field = form.querySelector<HTMLInputElement>("input[name=manifest]");
    expect(JSON.parse(field!.value).default_permissions).toEqual(PERMISSIONS);
  });

  it("will not start a flow with no org named", async () => {
    vi.mocked(api.githubApp).mockResolvedValue(view({ state: "not_connected", app: null }));
    mount();
    const button = await screen.findByRole("button", { name: "Create the App on GitHub" });
    expect(button).toBeDisabled();
  });

  it("shows a refusal from the API as an error", async () => {
    vi.mocked(api.githubApp).mockResolvedValue(view({ state: "not_connected", app: null }));
    vi.mocked(api.githubAppManifest).mockRejectedValue(new Error("APP_BASE_URL is not set"));
    mount();
    await userEvent.type(await screen.findByLabelText("GitHub organization"), "acme");
    await userEvent.click(screen.getByRole("button", { name: "Create the App on GitHub" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("APP_BASE_URL is not set");
  });

  it("names the permissions before the person leaves for GitHub", async () => {
    vi.mocked(api.githubApp).mockResolvedValue(view({ state: "not_connected", app: null }));
    mount();
    const list = await screen.findByTestId("permissions");
    expect(list.querySelectorAll("li")).toHaveLength(5);
  });
});

describe("permissionLine", () => {
  it("spells out what each level grants", () => {
    expect(permissionLine("contents", "write")).toBe("Contents — read and write");
    expect(permissionLine("checks", "read")).toBe("Checks — read");
    expect(permissionLine("something_else", "read")).toBe("something_else — read");
  });
});

describe("GitHub settings nav entry", () => {
  it("self-host lists GitHub under This box, after Gitops", async () => {
    renderSettingsAt(settingsPath("deployment/github"), false);
    const link = await screen.findByRole("link", { name: "GitHub" });
    expect(link).toHaveAttribute("href", settingsPath("deployment/github"));
    const labels = screen.getAllByRole("link").map((a) => a.textContent);
    expect(labels[labels.indexOf("GitHub") - 1]).toBe("Gitops");
    expect(await screen.findByTestId("reach-list")).toBeInTheDocument();
  });

  it("hosted mode neither lists GitHub nor renders its panel", async () => {
    renderSettingsAt(settingsPath("deployment/github"), true);
    await screen.findByRole("link", { name: "Sync / Link" });
    expect(screen.queryByRole("link", { name: "GitHub" })).toBeNull();
    expect(screen.queryByTestId("reach-list")).toBeNull();
    expect(screen.queryByText("Connect your org's GitHub App")).toBeNull();
  });
});
