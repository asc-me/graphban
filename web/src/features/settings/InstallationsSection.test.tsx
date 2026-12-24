import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { InstallationsSection } from "@/features/settings/SettingsView";
import type { InstallationView, InstallationsPage } from "@/lib/api";

const { installationsSpy } = vi.hoisted(() => ({ installationsSpy: vi.fn() }));

vi.mock("@/lib/api", () => ({
  api: { installations: installationsSpy, installationsPull: vi.fn() },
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
