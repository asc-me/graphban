import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { InstallationsSection } from "@/features/settings/SettingsView";
import type { InstallationView, InstallationsPage } from "@/lib/api";

const { installationsSpy, installOriginAppSpy, rotateGitLabSpy, gitlabConsentSpy } = vi.hoisted(() => ({
  installationsSpy: vi.fn(), installOriginAppSpy: vi.fn(), rotateGitLabSpy: vi.fn(),
  gitlabConsentSpy: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    installations: installationsSpy, installationsPull: vi.fn(), installOriginApp: installOriginAppSpy,
    rotateGitLabToken: rotateGitLabSpy, gitlabConsent: gitlabConsentSpy,
  },
}));

const row = (over: Partial<InstallationView>): InstallationView => ({
  id: "ins_a", shelf: "forge", connector: "github", supported: true, read_only: false,
  unsupported_label: null, account_label: "acme", permissions: [], key_fingerprint: null,
  holder: "org", holder_deployment_id: null, local_copy: false, holders: ["org"], grants: [],
  base_hash: "h1", token_stop: null, ...over,
});

function renderWith(page: InstallationsPage) {
  installationsSpy.mockResolvedValue(page);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <InstallationsSection />
    </QueryClientProvider>,
  );
}

describe("InstallationsSection (GRPH-2848)", () => {
  it("lists a connector this version does not know read-only, with the server's label", async () => {
    renderWith({
      catalog: { state: "known", reason: null, revision: 3, pulled_at: null, failed_at: null },
      shelves: {
        forge: [row({})],
        tracker: [row({
          id: "ins_j", shelf: "tracker", connector: "jira", supported: false, read_only: true,
          unsupported_label: "a connector this version does not support",
        })],
        destination: [],
      },
      other: [],
    });
    const jira = await screen.findByTestId("installation-ins_j");
    expect(jira.dataset.readOnly).toBe("true");
    expect(jira.textContent).toContain("Read-only: a connector this version does not support.");
    const gh = screen.getByTestId("installation-ins_a");
    expect(gh.dataset.readOnly).toBe("false");
    expect(gh.textContent).not.toContain("Read-only");
  });

  it("says the catalog is unknown and still lists the cached rows", async () => {
    renderWith({
      catalog: { state: "unknown", reason: "the console could not be reached", revision: null,
                 pulled_at: null, failed_at: null },
      shelves: { forge: [row({})], tracker: [], destination: [] },
      other: [],
    });
    expect((await screen.findByTestId("installations-unknown")).textContent)
      .toContain("the console could not be reached");
    expect(screen.getByTestId("installation-ins_a")).toBeTruthy();
  });
});

describe("InstallationsSection — Linear on the tracker shelf (GRPH-2879)", () => {
  it("shows the existing Linear link held by this box, its fingerprint and its team grants", async () => {
    renderWith({
      catalog: { state: "known", reason: null, revision: 1, pulled_at: null, failed_at: null },
      shelves: {
        forge: [],
        tracker: [row({
          id: "linear:linteg_1", shelf: "tracker", connector: "linear", account_label: "Acme",
          holder: "box", holders: ["box"], base_hash: null, key_fingerprint: "sha256:0123456789abcdef",
          derived: "linear_link",
          grants: [{ project_id: "core", repo_url: "", reach: "unknown", team_id: "t1", team_name: "Platform Eng" }],
        })],
        destination: [],
      },
      other: [],
    });
    const lin = await screen.findByTestId("installation-linear:linteg_1");
    expect(lin.textContent).toContain("linear");
    expect(lin.textContent).toContain("tracker");
    expect(lin.textContent).toContain("held by box");
    const note = screen.getByTestId("installation-linear:linteg_1-linear");
    expect(note.textContent).toContain("sha256:0123456789abcdef");
    expect(note.textContent).toContain("Platform Eng → core");
  });
});

describe("InstallationsSection — Linear held by another deployment (GRPH-2882)", () => {
  it("renders the row read-only, names the holding deployment, and offers no action", async () => {
    renderWith({
      catalog: { state: "known", reason: null, revision: 3, pulled_at: null, failed_at: null },
      shelves: {
        forge: [],
        tracker: [row({
          id: "ins_lin", shelf: "tracker", connector: "linear", account_label: "Acme",
          holder: "box", holders: ["box"], holder_deployment_id: "dep_other", read_only: true,
          base_hash: "h_lin", actions: [],
          held_elsewhere: { reason: "linear_held_elsewhere", deployment_id: "dep_other", detail: "x" },
        })],
        destination: [],
      },
      other: [],
    });
    const lin = await screen.findByTestId("installation-ins_lin");
    expect(lin.getAttribute("data-read-only")).toBe("true");
    const note = screen.getByTestId("installation-ins_lin-held-elsewhere");
    expect(note.textContent).toContain("dep_other");
    expect(note.textContent).toContain("no Linear call");
    expect(lin.querySelectorAll("button")).toHaveLength(0);
  });
});

describe("InstallationsSection — box admin (GRPH-3414)", () => {
  const forbidden = () => Object.assign(new Error("Only the admin of this box can change its box-wide settings."), { status: 403 });

  it("shows a non-admin the plain box-admin message, not a broken form or Pull catalog", async () => {
    installationsSpy.mockRejectedValueOnce(forbidden());
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <InstallationsSection />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("status")).toHaveTextContent("Only the box admin can change these settings");
    expect(screen.queryByText(/Could not read the installations/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Pull catalog" })).toBeNull();
  });
});

describe("OriginAppInstallForm (GRPH-2867)", () => {
  const empty: InstallationsPage = {
    catalog: { state: "known", reason: null, revision: 1, pulled_at: null, failed_at: null },
    shelves: { forge: [] }, other: [],
  } as InstallationsPage;
  const KEY_A = "-----BEGIN PRIVATE KEY-----\nAAAA-first-key\n-----END PRIVATE KEY-----\n";
  const KEY_B = "-----BEGIN PRIVATE KEY-----\nBBBB-second-key\n-----END PRIVATE KEY-----\n";
  const pem = (text: string, name: string) => new File([text], name, { type: "text/plain" });

  it("after a failed test mint keeps the app id, drops the key, and needs the key uploaded again", async () => {
    const user = userEvent.setup();
    installOriginAppSpy.mockReset();
    installOriginAppSpy.mockRejectedValueOnce(new Error(JSON.stringify({
      detail: "The test token mint failed, so nothing was saved. Origin refused the app JWT (401).",
      rule_id: "installation.origin_test_mint",
    })));
    installOriginAppSpy.mockResolvedValueOnce(empty);
    renderWith(empty);

    const appId = await screen.findByLabelText("App id");
    await user.type(appId, "app_1");
    await user.type(screen.getByLabelText("Origin installation id"), "oin_1");
    const file = screen.getByLabelText("Private key") as HTMLInputElement;
    await user.upload(file, pem(KEY_A, "a.pem"));
    await screen.findByTestId("origin-app-key-name");
    await user.click(screen.getByRole("button", { name: "Install" }));

    expect(await screen.findByTestId("origin-app-failure")).toHaveTextContent("Origin refused the app JWT");
    expect(installOriginAppSpy.mock.calls[0][0]).toMatchObject({ app_id: "app_1", private_key: KEY_A });
    // The form keeps the app id and never the key.
    expect(appId).toHaveValue("app_1");
    expect(file.value).toBe("");
    expect(screen.queryByTestId("origin-app-key-name")).toBeNull();
    expect(screen.getByRole("button", { name: "Install" })).toBeDisabled();
    expect(document.body.innerHTML).not.toContain("first-key");

    // The retry is its own attempt: it sends the key uploaded for it, not the first one.
    await user.upload(file, pem(KEY_B, "b.pem"));
    await screen.findByTestId("origin-app-key-name");
    fireEvent.submit(screen.getByTestId("origin-app-install"));
    await waitFor(() => expect(installOriginAppSpy).toHaveBeenCalledTimes(2));
    expect(installOriginAppSpy.mock.calls[1][0]).toMatchObject({ app_id: "app_1", private_key: KEY_B });
    expect(await screen.findByTestId("origin-app-saved")).toBeInTheDocument();
  });

  // GRPH-2869. The box's own sentences, as `_install_origin_app` sends them.
  const UNREACHED = "Origin could not be reached (ReadTimeout). Try again. Nothing was saved, "
    + "and Origin did not reject the app id or the key.";
  const UNREACHED_5XX = "Origin could not be reached (it answered 503). Try again. Nothing was "
    + "saved, and Origin did not reject the app id or the key.";
  const REJECTED = "The test token mint failed, so nothing was saved. Origin refused the app JWT "
    + '(401). Origin said: "app app_1 is not installed in this namespace". Check the app id and '
    + "that the App is still installed in the namespace.";
  const refusal = (detail: string) =>
    new Error(JSON.stringify({ detail, rule_id: "installation.origin_test_mint" }));

  async function attempt(user: ReturnType<typeof userEvent.setup>, failure: Error) {
    installOriginAppSpy.mockReset();
    installOriginAppSpy.mockRejectedValueOnce(failure);
    renderWith(empty);
    const appId = await screen.findByLabelText("App id");
    await user.type(appId, "app_1");
    await user.type(screen.getByLabelText("Origin installation id"), "oin_1");
    const file = screen.getByLabelText("Private key") as HTMLInputElement;
    await user.upload(file, pem(KEY_A, "a.pem"));
    await screen.findByTestId("origin-app-key-name");
    await user.click(screen.getByRole("button", { name: "Install" }));
    const shown = await screen.findByTestId("origin-app-failure");
    return { appId, file, shown };
  }

  it.each([
    ["a timeout", UNREACHED],
    ["a 5xx", UNREACHED_5XX],
  ])("after %s says Origin could not be reached and to try again, and keeps the app id", async (_, detail) => {
    const { appId, file, shown } = await attempt(userEvent.setup(), refusal(detail));
    expect(shown).toHaveTextContent("Origin could not be reached");
    expect(shown).toHaveTextContent("Try again.");
    // Not the rejection's message: nothing says the mint failed or quotes Origin.
    expect(shown).not.toHaveTextContent("The test token mint failed");
    expect(shown).not.toHaveTextContent("Origin said");
    expect(appId).toHaveValue("app_1");
    expect(screen.getByLabelText("Origin installation id")).toHaveValue("oin_1");
    expect(file.value).toBe("");
    expect(screen.queryByTestId("origin-app-saved")).toBeNull();
  });

  it("after a rejection shows Origin's error text, not the unreachable message, and keeps the app id", async () => {
    const { appId, shown } = await attempt(userEvent.setup(), refusal(REJECTED));
    expect(shown).toHaveTextContent("app app_1 is not installed in this namespace");
    expect(shown).not.toHaveTextContent("could not be reached");
    expect(shown).not.toHaveTextContent("Try again");
    expect(appId).toHaveValue("app_1");
  });

  it("keeps the app id after a failure that is not the box's refusal at all", async () => {
    // The box itself did not answer: `request()` throws the proxy's one-line reason.
    const { appId, file, shown } = await attempt(
      userEvent.setup(), new Error("the API is unreachable (502 from the proxy)"));
    expect(shown).toHaveTextContent("the API is unreachable (502 from the proxy)");
    expect(appId).toHaveValue("app_1");
    expect(file.value).toBe("");
    expect(document.body.innerHTML).not.toContain("first-key");
  });
});

describe("GitLab token on the installations page (GRPH-2859)", () => {
  const gitlabRow = (expired: boolean, revocationsFailed = 0) => row({
    id: "ins_g", connector: "gitlab", holder: "box", holders: ["box"],
    gitlab: {
      base_url: "https://gitlab.com", group: "acme", account_username: "svc_graphban",
      token_fingerprint: "SHA256:AB:CD", token_expires_at: "2027-03-01T00:00:00Z",
      token_expired: expired, minted_tokens_outstanding: revocationsFailed,
      minted_revocations_failed: revocationsFailed,
    },
  });
  const page = (r: InstallationView): InstallationsPage => ({
    catalog: { state: "known", reason: null, revision: 1, pulled_at: null, failed_at: null },
    shelves: { forge: [r], tracker: [], destination: [] }, other: [],
  });

  it("shows the token's expiry and fingerprint, never the token", async () => {
    renderWith(page(gitlabRow(false)));
    const box = await screen.findByTestId("gitlab-token-ins_g");
    expect(screen.getByTestId("gitlab-token-expiry").textContent).toBe("expires 2027-03-01T00:00:00Z");
    expect(box.textContent).toContain("SHA256:AB:CD");
  });

  it("says when a handed-out token is past its hour and still live at GitLab", async () => {
    renderWith(page(gitlabRow(false, 2)));
    expect((await screen.findByTestId("gitlab-revocations-failed")).textContent).toContain(
      "2 handed-out tokens are past their hour and GitLab has not revoked them.");
  });

  it("names a granted project the service account cannot see as unreachable, with why", async () => {
    const r = gitlabRow(false);
    r.gitlab!.projects = [
      { project_id: "p1", repo_url: "gitlab.com/acme/app", reach: "reachable", reason: null },
      { project_id: "p1", repo_url: "gitlab.com/acme/secret", reach: "unreachable",
        reason: "GitLab says the service account 'svc_graphban' is not a member of gitlab.com/acme/secret." },
    ];
    renderWith(page(r));
    expect((await screen.findByTestId("gitlab-reach-gitlab.com/acme/secret")).textContent)
      .toContain("unreachable — GitLab says the service account");
    expect(screen.queryByTestId("gitlab-reach-gitlab.com/acme/app")).toBeNull();
  });

  it("says nothing about revocations when none failed", async () => {
    renderWith(page(gitlabRow(false)));
    await screen.findByTestId("gitlab-token-ins_g");
    expect(screen.queryByTestId("gitlab-revocations-failed")).toBeNull();
  });

  it("rotation sends the current fingerprint", async () => {
    rotateGitLabSpy.mockResolvedValue(page(gitlabRow(false)));
    renderWith(page(gitlabRow(true)));
    expect((await screen.findByTestId("gitlab-token-expiry")).textContent).toContain("expired");
    fireEvent.click(screen.getByRole("button", { name: "Rotate token" }));
    await waitFor(() => expect(rotateGitLabSpy).toHaveBeenCalledWith(
      "ins_g", { current_fingerprint: "SHA256:AB:CD" }));
  });
});

describe("GitLabConsentForm (GRPH-2861)", () => {
  const empty: InstallationsPage = {
    catalog: { state: "known", reason: null, revision: 1, pulled_at: null, failed_at: null },
    shelves: { forge: [] }, other: [],
  } as InstallationsPage;
  const TOKEN = "any-token-shape-gitlab-decides";

  it.each([
    ["group", { projects: "p1 acme/app", token: TOKEN }],
    ["projects", { group: "acme", token: TOKEN }],
    ["token", { group: "acme", projects: "p1 acme/app" }],
  ])("refuses a submit with the %s missing, names it, and sends nothing", async (field, filled) => {
    const user = userEvent.setup();
    gitlabConsentSpy.mockReset();
    renderWith(empty);
    const f = filled as { group?: string; projects?: string; token?: string };
    if (f.group) await user.type(await screen.findByLabelText("Top-level group"), f.group);
    if (f.projects) await user.type(await screen.findByLabelText("Projects"), f.projects);
    if (f.token) await user.type(await screen.findByLabelText("Service account token"), f.token);
    fireEvent.submit(await screen.findByTestId("gitlab-consent"));
    const shown = await screen.findByTestId("gitlab-consent-failure");
    expect(shown).toHaveTextContent(`Missing: ${field}.`);
    expect(gitlabConsentSpy).not.toHaveBeenCalled();
  });

  it("shows GitLab's refusal naming the project, saves nothing, and drops the token", async () => {
    const user = userEvent.setup();
    gitlabConsentSpy.mockReset();
    const detail = "GitLab says the service account 'svc' is not a member of the project "
      + "'gitlab.com/acme/secret'. Add it to that project in GitLab, or leave the project out. "
      + "Nothing was saved.";
    gitlabConsentSpy.mockRejectedValueOnce(new Error(JSON.stringify({
      detail, rule_id: "installation.gitlab_consent_membership",
    })));
    renderWith(empty);
    await user.type(await screen.findByLabelText("Top-level group"), "acme");
    await user.type(screen.getByLabelText("Projects"), "p1 acme/app{enter}p1 acme/secret");
    await user.type(screen.getByLabelText("Service account token"), TOKEN);
    await user.click(screen.getByRole("button", { name: "Connect" }));
    expect(await screen.findByTestId("gitlab-consent-failure")).toHaveTextContent("gitlab.com/acme/secret");
    expect(gitlabConsentSpy.mock.calls[0][0]).toEqual({
      group: "acme", token: TOKEN,
      projects: [{ project_id: "p1", repo_url: "acme/app" }, { project_id: "p1", repo_url: "acme/secret" }],
    });
    expect(screen.getByLabelText("Service account token")).toHaveValue("");
    expect(screen.getByLabelText("Top-level group")).toHaveValue("acme");
    expect(screen.queryByTestId("gitlab-consent-saved")).toBeNull();
  });
});
