// The page is on the plain-http port an operator set (WEB_PORT=28080), as in GRPH-2098's walk.
// @vitest-environment-options {"url": "http://localhost:28080/"}
import { BoxHealth } from "@/features/home/BoxHealth";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SecureAddressNote } from "@/features/home/SetupStatusCard";
import { api } from "@/lib/api";

vi.mock("@/lib/api", () => ({ api: { httpsStatus: vi.fn() } }));
const ready = { tier: "box-ca", ready: true, names: [{ name: "box", source: "auto", origin: "" }] };

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}><MemoryRouter><BoxHealth defaultOpen><SecureAddressNote /></BoxHealth></MemoryRouter></QueryClientProvider>);
}

async function settle() {
  for (let i = 0; i < 5; i++) await act(() => new Promise((r) => setTimeout(r, 0)));
}

beforeEach(() => {
  localStorage.clear();
  vi.mocked(api.httpsStatus).mockResolvedValue(ready as never);
  vi.stubGlobal("fetch", vi.fn(async () => ({})));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

describe("SecureAddressNote", () => {
  it("shows the secure-address line on http with an HTTPS address", async () => {
    mount();
    const note = await screen.findByTestId("secure-address-note");
    expect(note).toHaveTextContent("Use the secure address for browser notifications: https://");
    expect(screen.getByRole("link", { name: "HTTPS settings" })).toHaveAttribute("href", "/settings/deployment/https");
  });

  it("shows the untrusted variant with the address as plain text when the probe fails", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("cert"); }));
    mount();
    const note = await screen.findByTestId("secure-address-note");
    expect(note).toHaveTextContent("Trust this box on this device to use https://");
    expect(note.querySelectorAll("a")).toHaveLength(1);
  });

  it("names and probes the HTTPS port the box reports, not 8443 (GRPH-2098)", async () => {
    vi.mocked(api.httpsStatus).mockResolvedValue(
      { ...ready, https_port: 28443, https_url: "https://localhost:28443" } as never,
    );
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("cert"); }));
    mount();
    const note = await screen.findByTestId("secure-address-note");
    expect(window.location.origin).toBe("http://localhost:28080");
    expect(note).toHaveTextContent("Trust this box on this device to use https://localhost:28443");
    expect(globalThis.fetch).toHaveBeenCalledWith("https://localhost:28443/health", expect.anything());
    expect(globalThis.fetch).not.toHaveBeenCalledWith("https://localhost:8443/health", expect.anything());
  });

  it("takes the port off https_url when https_port is absent", async () => {
    vi.mocked(api.httpsStatus).mockResolvedValue({ ...ready, https_url: "https://box:28443" } as never);
    mount();
    const note = await screen.findByTestId("secure-address-note");
    // The host stays the page's: the certificate's primary name need not be how this device reaches the box.
    expect(note).toHaveTextContent("https://localhost:28443");
    expect(globalThis.fetch).toHaveBeenCalledWith("https://localhost:28443/health", expect.anything());
  });

  it("keeps the page host and 8443 when the box reports no HTTPS port", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("cert"); }));
    mount();
    const note = await screen.findByTestId("secure-address-note");
    expect(note).toHaveTextContent("Trust this box on this device to use https://localhost:8443");
    expect(globalThis.fetch).toHaveBeenCalledWith("https://localhost:8443/health", expect.anything());
  });

  it("is absent without an HTTPS address", async () => {
    vi.mocked(api.httpsStatus).mockResolvedValue({ ...ready, ready: false } as never);
    mount();
    await waitFor(() => expect(api.httpsStatus).toHaveBeenCalled());
    expect(screen.queryByTestId("secure-address-note")).toBeNull();
  });

  it("stays dismissed after reload", async () => {
    const first = mount();
    await userEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    expect(screen.queryByTestId("secure-address-note")).toBeNull();
    first.unmount();
    mount();
    // The note renders only once the trust probe settles: wait for the remount's probe (the
    // second fetch), then let its promise and the query update flush before asserting absence.
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalledTimes(2));
    await settle();
    expect(screen.queryByTestId("secure-address-note")).toBeNull();
  });

  it("a remount without the stored dismissal shows the note again (control for the test above)", async () => {
    const first = mount();
    await userEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    first.unmount();
    localStorage.clear();
    mount();
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalledTimes(2));
    await settle();
    expect(screen.getByTestId("secure-address-note")).toBeInTheDocument();
  });
});
