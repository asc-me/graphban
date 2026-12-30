import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AutoUpdateSettings, browserZone } from "@/features/settings/AutoUpdateSettings";
import type { AutoUpdateStatus } from "@/lib/types";

function status(over: Partial<AutoUpdateStatus> = {}): AutoUpdateStatus {
  return {
    available: true, unavailable_reason: "", can_install: true, enabled: false, timezone: "UTC",
    timezone_set: false, host_now: "2026-11-02T10:30:00+00:00",
    check: { days: [0, 1, 2, 3, 4, 5, 6], start: "02:00", end: "05:00" },
    install: { days: [0, 1, 2, 3, 4, 5, 6], start: "02:00", end: "05:00" },
    next_check_at: null, last_check_at: null, last_check_state: "",
    last_auto_install_tag: "", last_auto_install_at: null, last_auto_install_outcome: "",
    last_auto_install_error: "",
    ...over,
  };
}

const { getSpy, patchSpy } = vi.hoisted(() => ({
  getSpy: vi.fn(),
  patchSpy: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api: { autoUpdate: getSpy, updateAutoUpdate: patchSpy } }));

function renderIt(progressError = "") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AutoUpdateSettings progressError={progressError} />
    </QueryClientProvider>,
  );
}

describe("AutoUpdateSettings", () => {
  afterEach(() => vi.restoreAllMocks());
  beforeEach(() => {
    vi.spyOn(browserZone, "get").mockReturnValue("America/Los_Angeles");
    getSpy.mockReset().mockResolvedValue(status());
    patchSpy.mockReset().mockImplementation(async (b) => status({ enabled: !!b.enabled }));
  });

  it("saves one upgrade window as both check and install, in the browser zone until one is saved", async () => {
    const user = userEvent.setup();
    renderIt();
    const toggle = await screen.findByRole("switch", { name: /update this box automatically/i });
    expect(screen.queryByRole("group", { name: /upgrade window/i })).toBeNull();
    expect(screen.queryByText("Upgrade window")).toBeNull();
    expect(screen.queryByRole("button", { name: /save auto-update/i })).toBeNull();
    expect(screen.queryByLabelText("Timezone")).toBeNull();
    await user.click(toggle);
    expect(screen.getByLabelText("Timezone")).toHaveValue("America/Los_Angeles");
    expect(screen.getByText(/^Picked from this browser\.$/)).toBeInTheDocument();
    expect(screen.getAllByText("Upgrade window")).toHaveLength(1);
    // host_now 10:30Z is 02:30 in Los Angeles (PST on 2026-11-02).
    expect(screen.getByText(/Box time is 02:30 America\/Los_Angeles\./)).toBeInTheDocument();
    expect(screen.queryByText(/runs in this zone/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Sunday" }));
    await user.click(screen.getByRole("button", { name: /save auto-update/i }));
    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1));
    const body = patchSpy.mock.calls[0][0];
    expect(body.enabled).toBe(true);
    expect(body.timezone).toBe("America/Los_Angeles");
    expect(body.check_days).toEqual([0, 1, 2, 3, 4, 5]);
    expect(body.install_days).toEqual(body.check_days);
    expect(body.check_start).toBe(body.install_start);
    expect(body.check_end).toBe(body.install_end);
    expect(body.install_end).toBe("05:00");
  });

  it("keeps a saved zone that differs from the browser's and offers the browser's", async () => {
    getSpy.mockResolvedValue(status({ enabled: true, timezone: "Europe/London", timezone_set: true }));
    const user = userEvent.setup();
    renderIt();
    expect(await screen.findByLabelText("Timezone")).toHaveValue("Europe/London");
    expect(screen.getByText(/^Your browser is in America\/Los_Angeles\./)).toBeInTheDocument();
    expect(screen.queryByText(/Picked from this browser/)).toBeNull();
    // The box-time line follows the draft zone: 10:30Z is 10:30 in London.
    expect(screen.getByText(/Box time is 10:30 Europe\/London\./)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Use it" }));
    expect(screen.getByLabelText("Timezone")).toHaveValue("America/Los_Angeles");
    expect(screen.getByText(/Box time is 02:30/)).toBeInTheDocument();
  });

  it("a saved UTC is a choice, not the unset default", async () => {
    getSpy.mockResolvedValue(status({ enabled: true, timezone: "UTC", timezone_set: true }));
    renderIt();
    expect(await screen.findByLabelText("Timezone")).toHaveValue("UTC");
    expect(screen.queryByText(/Picked from this browser/)).toBeNull();
    expect(screen.getByText(/^Your browser is in America\/Los_Angeles\./)).toBeInTheDocument();
  });

  it("Timezone is a select of IANA zones and Box time follows the selected zone", async () => {
    getSpy.mockResolvedValue(status({ enabled: true, timezone: "UTC", timezone_set: true }));
    const user = userEvent.setup();
    renderIt();
    const tz = await screen.findByLabelText("Timezone");
    expect(tz.tagName).toBe("SELECT");
    expect(screen.getByRole("option", { name: "Asia/Tokyo" })).toBeInTheDocument();
    expect(screen.getByText(/^Box time is 10:30 UTC\. The window below runs on this clock\.$/)).toBeInTheDocument();
    await user.selectOptions(tz, "Asia/Tokyo");
    expect(tz).toHaveValue("Asia/Tokyo");
    expect(screen.getByText(/^Box time is 19:30 Asia\/Tokyo\. The window below runs on this clock\.$/)).toBeInTheDocument();
  });

  it("falls back to a text input when Intl.supportedValuesOf is missing", async () => {
    const intl = Intl as unknown as { supportedValuesOf?: unknown };
    const saved = intl.supportedValuesOf;
    intl.supportedValuesOf = undefined;
    try {
      getSpy.mockResolvedValue(status({ enabled: true, timezone: "UTC", timezone_set: true }));
      const user = userEvent.setup();
      renderIt();
      const tz = await screen.findByLabelText("Timezone");
      expect(tz.tagName).toBe("INPUT");
      await user.clear(tz);
      await user.type(tz, "Asia/Tokyo");
      expect(screen.getByText(/^Box time is 19:30 Asia\/Tokyo\./)).toBeInTheDocument();
    } finally {
      intl.supportedValuesOf = saved;
    }
  });

  it("shows the install window when the stored windows differ", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true,
      check: { days: [0], start: "01:00", end: "02:00" },
      install: { days: [1], start: "03:00", end: "04:00" },
    }));
    renderIt();
    expect(await screen.findByLabelText("Upgrade window start")).toHaveValue("03:00");
  });

  it("shows the installing box when the last outcome is started and progress is running", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true, last_auto_install_tag: "2026.11.1", last_auto_install_outcome: "started",
      last_auto_install_at: "2026-11-02T03:00:00+00:00", timezone: "Asia/Tokyo", timezone_set: true,
    }));
    const steps = [
      { key: "a", label: "Fetch", status: "done", started_at: null },
      { key: "b", label: "Build images", status: "active", started_at: null },
      { key: "c", label: "Restart", status: "pending", started_at: null },
    ] as const;
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <AutoUpdateSettings progress={{ state: "running", reason: "", tag: "2026.11.1",
          steps: [...steps], current_line: "", error: "" }} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/Auto-update is installing 2026\.11\.1 — build images/)).toBeInTheDocument();
    expect(screen.getByText("1 / 3")).toBeInTheDocument();
    expect(screen.getAllByTestId("step-segment")).toHaveLength(3);
    expect(screen.getByText(/^Started at 12:00 Asia\/Tokyo\./)).toBeInTheDocument();
    expect(screen.queryByText(/inside the upgrade window/)).toBeNull();
  });

  it("a running automatic install sweeps its active segment and pulses its headline dot", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true, last_auto_install_tag: "2026.11.5", last_auto_install_outcome: "started",
      last_auto_install_at: "2026-11-02T03:00:00+00:00",
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <AutoUpdateSettings via="compose" progress={{ state: "running", reason: "", tag: "2026.11.5",
          steps: [
            { key: "a", label: "Fetch", status: "done", started_at: null },
            { key: "b", label: "Build images", status: "active", started_at: null },
            { key: "c", label: "Restart", status: "pending", started_at: null },
          ], current_line: "", error: "" }} />
      </QueryClientProvider>,
    );
    const box = (await screen.findByText(/Auto-update is installing 2026\.11\.5/)).closest("[role='status']") as HTMLElement;
    const segs = within(box).getAllByTestId("step-segment");
    const active = segs.find((s) => s.dataset.status === "active")!;
    expect(active).toHaveClass("u-seg-active");
    expect(active.querySelector(".u-sweep")).not.toBeNull();
    expect(segs.filter((s) => s.querySelector(".u-sweep"))).toHaveLength(1);
    expect(segs.find((s) => s.dataset.status === "done")).toHaveClass("bg-accent");
    expect(segs.find((s) => s.dataset.status === "pending")).toHaveClass("bg-surface-4");
    const dot = within(box).getByTestId("auto-install-dot");
    expect(dot).toHaveClass("u-dot-live");
    expect(dot).toHaveClass("bg-accent");
  });

  it("a native auto-install has no step total", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true, timezone_set: true, last_auto_install_tag: "2026.11.1",
      last_auto_install_outcome: "started", last_auto_install_at: "2026-11-02T03:00:00+00:00",
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <AutoUpdateSettings via="native" progress={{ state: "running", reason: "", tag: "2026.11.1",
          steps: [
            { key: "a", label: "Download", status: "done", started_at: null },
            { key: "b", label: "Unpack", status: "active", started_at: null },
          ], current_line: "", error: "" }} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/Auto-update is installing 2026\.11\.1 — unpack/)).toBeInTheDocument();
    expect(screen.queryByText(/\d+ \/ \d+/)).toBeNull();
    expect(screen.getByText("1 done · total not known")).toBeInTheDocument();
    expect(screen.getAllByTestId("step-segment")).toHaveLength(2);
    expect(screen.getByTestId("step-tail")).toBeInTheDocument();
  });

  it("shows a save error", async () => {
    patchSpy.mockRejectedValue(new Error("'Mars/Base' is not a known timezone"));
    const user = userEvent.setup();
    renderIt();
    await user.click(await screen.findByRole("switch", { name: /update this box automatically/i }));
    await user.click(await screen.findByRole("button", { name: /save auto-update/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/not a known timezone/);
  });

  it.each([
    ["hosted", "hosted instances are updated by the operator"],
    ["no helper", "no apply path — the compose helper is not running"],
  ])("a %s box shows the control disabled with the reason", async (_n, reason) => {
    getSpy.mockResolvedValue(status({ available: false, unavailable_reason: reason }));
    renderIt();
    expect(await screen.findByText(new RegExp(reason))).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: /update this box automatically/i })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /save auto-update/i })).toBeNull();
  });

  it("shows next check, last checked and the last auto-update", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true,
      next_check_at: "2026-11-03T02:00:00+00:00",
      last_check_at: "2026-11-02T02:00:00+00:00",
      last_check_state: "available",
      last_auto_install_tag: "2026.11.1",
      last_auto_install_at: "2026-11-02T03:00:00+00:00",
      last_auto_install_outcome: "succeeded",
    }));
    renderIt();
    expect(await screen.findByText(/next check at/i)).toHaveTextContent(/Nov 3, 2026/);
    expect(screen.getByText(/last checked/i)).toHaveTextContent(/available/);
    expect(screen.getByText(/last auto-update/i)).toHaveTextContent(/2026\.11\.1 succeeded/);
  });

  it("a failed auto-install is shown prominently with the progress error", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true, last_auto_install_tag: "2026.11.1", last_auto_install_outcome: "failed",
      last_auto_install_error: "stale",
    }));
    renderIt("!! build broke");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/2026\.11\.1 failed: !! build broke/);
  });

  it("a skipped auto-update shows neutrally, without the failure banner", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true, last_auto_install_tag: "2026.11.1", last_auto_install_outcome: "skipped",
      last_auto_install_error: "already on 2026.11.1",
    }));
    renderIt("");
    expect(await screen.findByText(/already on 2026\.11\.1/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("the run line sits at the top of the body, before the Timezone label", async () => {
    getSpy.mockResolvedValue(status({
      enabled: true, last_auto_install_tag: "2026.11.1", last_auto_install_outcome: "skipped",
      last_auto_install_error: "already on 2026.11.1",
    }));
    renderIt("");
    const run = await screen.findByText(/Last auto-update:/);
    const tz = screen.getByText("Timezone");
    expect(run.compareDocumentPosition(tz) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(run.parentElement!.className).toContain("border-t");
  });

  it("the upgrade window is a fieldset holding the day pills and Start and End inputs", async () => {
    getSpy.mockResolvedValue(status({ enabled: true }));
    renderIt();
    const legend = await screen.findByText(/^upgrade window$/i, { selector: "legend" });
    const fs = legend.closest("fieldset")!;
    expect(fs.className).toContain("border-line");
    expect(within(fs).getAllByRole("button")).toHaveLength(7);
    expect(within(fs).getByLabelText("Upgrade window start")).toBeInTheDocument();
    expect(within(fs).getByLabelText("Upgrade window end")).toBeInTheDocument();
    expect(within(fs).getByText("Start")).toBeInTheDocument();
    expect(within(fs).getByText("End")).toBeInTheDocument();
    // Both labels sit over their inputs (stacked), the two side by side.
    for (const name of ["Upgrade window start", "Upgrade window end"]) {
      expect(within(fs).getByLabelText(name).closest("label")!.className).toContain("flex-col");
    }
  });

  it("a selected day pill reads text-bg, not text-white, on the accent fill", async () => {
    const user = userEvent.setup();
    getSpy.mockResolvedValue(status({ enabled: true }));
    renderIt();
    await user.click(await screen.findByRole("button", { name: "Sunday" }));
    const pill = screen.getByRole("button", { name: "Sunday" });
    const on = pill.getAttribute("aria-pressed") === "true" ? pill : screen.getByRole("button", { name: "Monday" });
    expect(on.className).toContain("text-bg");
    expect(on.className).not.toContain("text-white");
  });

  it("puts a full stop after a failure error that lacks one", async () => {
    getSpy.mockResolvedValue(status({
      last_auto_install_outcome: "failed", last_auto_install_tag: "2026.10.1",
      last_auto_install_error: "x failed",
    }));
    renderIt();
    expect(await screen.findByRole("alert")).toHaveTextContent("x failed. It will not be retried");
  });

  it("does not double the full stop when the error already ends with one", async () => {
    getSpy.mockResolvedValue(status({
      last_auto_install_outcome: "failed", last_auto_install_tag: "2026.10.1",
      last_auto_install_error: "x failed.",
    }));
    renderIt();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("x failed. It will not be retried");
    expect(alert).not.toHaveTextContent("..");
  });

  it("the failure box carries the danger colour", async () => {
    getSpy.mockResolvedValue(status({ last_auto_install_outcome: "failed", last_auto_install_tag: "t" }));
    renderIt();
    expect((await screen.findByRole("alert")).className).toContain("text-danger");
  });
});
