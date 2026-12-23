/**
 * GRPH-2744: over plain http on a LAN host there is no secure context, so
 * `navigator.clipboard` is undefined. Copy must run the execCommand fallback, say
 * "Copied" only when the text really landed, and otherwise select the text and ask
 * for a manual ⌘C / Ctrl+C — never a false "Copied".
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LinkToOrgWizard } from "@/features/organization/LinkToOrgWizard";
import { OrganizationView } from "@/features/organization/OrganizationView";
import type { Invite, Org, SyncStatus } from "@/lib/types";

const api = vi.hoisted(() => ({
  syncLinkStart: vi.fn(),
  syncLinkPoll: vi.fn(),
  syncCloudProjects: vi.fn(),
  projects: vi.fn(),
  orgs: vi.fn(),
  orgMembers: vi.fn(),
  invites: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api }));

const base: SyncStatus = {
  linked: false, source: "", cloud_url: "", org: "", credential_set: false, linked_at: null,
  projects: [],
};

const org: Org = { id: "org-1", name: "Acme", plan: "team", role: "owner" };
const invite: Invite = {
  id: "inv-1", kind: "org", org_id: "org-1", email: "bea@acme.dev", role: "member",
  plan: null, status: "pending", created_at: "2026-12-17T10:00:00Z", expires_at: null,
  accept_url: "https://console.graphban.dev/accept/tok-123",
};

function withProviders(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

// jsdom has no execCommand and no navigator.clipboard; isSecureContext is a prototype
// getter. Stub own properties and restore the exact prior state after each test.
const originals: [object, string, PropertyDescriptor | undefined][] = [];
function stub(obj: object, key: string, value: unknown) {
  originals.push([obj, key, Object.getOwnPropertyDescriptor(obj, key)]);
  Object.defineProperty(obj, key, { value, configurable: true, writable: true });
}
afterEach(() => {
  while (originals.length) {
    const [obj, key, desc] = originals.pop()!;
    if (desc) Object.defineProperty(obj, key, desc);
    else delete (obj as Record<string, unknown>)[key];
  }
});

beforeEach(() => {
  vi.clearAllMocks();
  api.syncLinkStart.mockResolvedValue({
    status: "started", user_code: "WXYZ-1234", verification_url: "https://c.dev/link", interval: 0.01,
  });
  api.syncLinkPoll.mockResolvedValue({ status: "pending" });
  api.syncCloudProjects.mockResolvedValue({ status: "ok", projects: [], mapping: [] });
  api.projects.mockResolvedValue([]);
  api.orgs.mockResolvedValue([org]);
  api.orgMembers.mockResolvedValue([]);
  api.invites.mockResolvedValue([invite]);
  // The reported bug's context: plain http on a LAN host — no clipboard API at all.
  stub(window, "isSecureContext", false);
  stub(navigator, "clipboard", undefined);
});

/** Open the wizard at ② with a sign-in code on screen. */
async function codeBlock() {
  withProviders(<LinkToOrgWizard status={base} />);
  fireEvent.click(screen.getByRole("button", { name: "Next →" }));
  return screen.findByTestId("code-block");
}

describe("LinkToOrgWizard Copy in a non-secure context", () => {
  it("runs the execCommand fallback with the code and says Copied when it succeeds", async () => {
    let legacyCopied: string | undefined;
    const exec = vi.fn(() => {
      legacyCopied = document.querySelector("textarea")?.value;
      return true;
    });
    stub(document, "execCommand", exec);
    const block = await codeBlock();
    fireEvent.click(within(block).getByRole("button", { name: "Copy" }));
    expect(await within(block).findByRole("button", { name: "Copied" })).toBeInTheDocument();
    expect(exec).toHaveBeenCalledWith("copy");
    expect(legacyCopied).toBe("WXYZ-1234");
    expect(screen.queryByTestId("manual-copy")).not.toBeInTheDocument();
  });

  it("a failed fallback selects the code and asks for a manual copy — never Copied", async () => {
    stub(document, "execCommand", vi.fn(() => false));
    const block = await codeBlock();
    fireEvent.click(within(block).getByRole("button", { name: "Copy" }));
    expect(await screen.findByTestId("manual-copy")).toHaveTextContent("Press ⌘C / Ctrl+C to copy.");
    expect(within(block).getByRole("button", { name: "Copy" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();
    expect(window.getSelection()?.toString()).toBe("WXYZ-1234");
  });

  it("no execCommand at all is a failed copy too, not Copied", async () => {
    const block = await codeBlock();
    fireEvent.click(within(block).getByRole("button", { name: "Copy" }));
    expect(await screen.findByTestId("manual-copy")).toHaveTextContent("Press ⌘C / Ctrl+C to copy.");
    expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();
    // The fallback's hidden textarea is removed even when execCommand throws.
    expect(document.querySelector("textarea")).not.toBeInTheDocument();
  });

  it("a secure context still uses the clipboard API and says Copied", async () => {
    stub(window, "isSecureContext", true);
    const writeText = vi.fn().mockResolvedValue(undefined);
    stub(navigator, "clipboard", { writeText });
    const exec = vi.fn(() => true);
    stub(document, "execCommand", exec);
    const block = await codeBlock();
    fireEvent.click(within(block).getByRole("button", { name: "Copy" }));
    expect(await within(block).findByRole("button", { name: "Copied" })).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith("WXYZ-1234");
    expect(exec).not.toHaveBeenCalled();
  });
});

describe("OrganizationView invite-URL Copy in a non-secure context", () => {
  it("runs the execCommand fallback with the invite URL and says Copied when it succeeds", async () => {
    let legacyCopied: string | undefined;
    const exec = vi.fn(() => {
      legacyCopied = document.querySelector("textarea")?.value;
      return true;
    });
    stub(document, "execCommand", exec);
    withProviders(<OrganizationView />);
    const button = await screen.findByTitle("Copy invite link");
    fireEvent.click(button);
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
    expect(exec).toHaveBeenCalledWith("copy");
    expect(legacyCopied).toBe(invite.accept_url);
    expect(screen.queryByTestId("manual-copy")).not.toBeInTheDocument();
  });

  it("a failed fallback shows the URL selected for a manual copy — never Copied", async () => {
    stub(document, "execCommand", vi.fn(() => false));
    withProviders(<OrganizationView />);
    const button = await screen.findByTitle("Copy invite link");
    fireEvent.click(button);
    expect(await screen.findByText("Press ⌘C / Ctrl+C to copy.")).toBeInTheDocument();
    expect(screen.getByTestId("invite-url")).toHaveTextContent(invite.accept_url);
    expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();
    expect(screen.getByTitle("Copy invite link")).toHaveTextContent("Link");
    await waitFor(() => {
      expect(window.getSelection()?.toString()).toBe(invite.accept_url);
    });
  });
});
