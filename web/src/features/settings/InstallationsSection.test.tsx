import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { InstallationsSection } from "@/features/settings/SettingsView";
import type { InstallationView, InstallationsPage } from "@/lib/api";

const { installationsSpy, installOriginAppSpy } = vi.hoisted(() => ({
  installationsSpy: vi.fn(), installOriginAppSpy: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    installations: installationsSpy, installationsPull: vi.fn(), installOriginApp: installOriginAppSpy,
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
});
