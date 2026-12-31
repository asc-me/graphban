/**
 * Settings → Arbiter (GRPH-3435): the state box, the server setting, the machines and their
 * two-press revoke, the setup steps (key shown once, never in the command), and what a
 * person who is not a server admin sees.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ArbiterPanel } from "@/features/settings/ArbiterPanel";

const api = vi.hoisted(() => ({
  arbiterSetting: vi.fn(),
  setArbiterSetting: vi.fn(),
  arbiterStatus: vi.fn(),
  arbiterKeys: vi.fn(),
  makeArbiterKey: vi.fn(),
  revokeArbiterKey: vi.fn(),
  setArbiterMode: vi.fn(),
  arbiter: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api, hasSession: () => true, setActiveProjectId: vi.fn() }));

const agreement = { recommendations: 51, accepted: 42, answered_differently: 9, passed_on: 6, agreement: 0.82 };
const setting = (over = {}) => ({
  on: true, model: "claude:opus", max_running: 2, can_change: true, last_failure: "",
  choices: [{ model: "claude:opus", harness: "claude", name: "Claude Opus", tier: "frontier" }],
  ...over,
});
const project = (over = {}) => ({
  id: "p1", name: "Core", setting: "follow", on: true, has_preamble: true, waiting: 2, own_watcher: false,
  agreement: { ...agreement, accepted: 31, answered_differently: 7 }, ...over,
});
const machine = (over = {}) => ({
  machine: "ms-s1-ubt", model: "claude:opus", state: "running", last_checked_at: "2026-12-31T15:12:00Z",
  check_every_seconds: 30, paused_reason: null, resume_at: null, ...over,
});
const status = (over = {}) => ({
  state: "running", projects: [project()], machines: [machine()],
  server: { on: true, model: "claude:opus", max_running: 2, agreement, resume_at: null }, last_failure: null, ...over,
});

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}><MemoryRouter><ArbiterPanel /></MemoryRouter></QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  api.arbiterSetting.mockResolvedValue(setting());
  api.arbiterStatus.mockResolvedValue(status());
  api.arbiterKeys.mockResolvedValue([
    { id: "k1", name: "w", prefix: "gb_wk_", revoked: false, created_at: "", last_used: null,
      watchers: [{ machine: "ms-s1-ubt", model: "claude:opus", check_every_seconds: 30, last_checked_at: "" }] },
  ]);
  api.arbiter.mockResolvedValue({ project_id: "p1", on: true, can_change: false, max_tries: 2, wanted: [] });
});

describe("the state box", () => {
  const title = async () => (await screen.findByTestId("arbiter-state-title")).textContent;
  it("each state reads differently", async () => {
    const seen = new Set<string>();
    const cases: [string, object, object][] = [
      ["Off", setting({ on: false }), status({ state: "not_set_up", machines: [] })],
      ["Not set up on a machine yet", setting(), status({ state: "not_set_up", machines: [] })],
      ["Running", setting(), status()],
      ["Hasn't checked in since", setting(), status({ state: "not_checking_in", machines: [machine({ state: "not_checking_in" })] })],
      ["Paused: Claude is out of quota", setting(), status({ state: "paused",
        machines: [machine({ state: "paused", paused_reason: "out_of_quota", resume_at: "2026-12-31T18:00:00Z" })] })],
    ];
    for (const [want, s, st] of cases) {
      api.arbiterSetting.mockResolvedValue(s);
      api.arbiterStatus.mockResolvedValue(st);
      const { unmount } = renderPanel();
      const got = (await title()) ?? "";
      expect(got).toContain(want);
      seen.add(got);
      unmount();
    }
    expect(seen.size).toBe(5);
  });
});

describe("the server setting", () => {
  it("asks first when turning on, naming the projects and the model; Cancel changes nothing", async () => {
    api.arbiterSetting.mockResolvedValue(setting({ on: false }));
    renderPanel();
    await userEvent.click(await screen.findByRole("switch", { name: /Use the arbiter on this server/ }));
    const ask = await screen.findByTestId("arbiter-confirm-on");
    expect(ask).toHaveTextContent("Turn it on for 1 project that follows the server?");
    expect(ask).toHaveTextContent("sent to Claude Opus");
    await userEvent.click(within(ask).getByRole("button", { name: "Cancel" }));
    expect(api.setArbiterSetting).not.toHaveBeenCalled();
    expect(screen.queryByTestId("arbiter-confirm-on")).toBeNull();
  });

  it("turns on after Turn on, and turning off does not ask", async () => {
    api.arbiterSetting.mockResolvedValue(setting({ on: false }));
    api.setArbiterSetting.mockResolvedValue(setting({ on: true }));
    renderPanel();
    await userEvent.click(await screen.findByRole("switch", { name: /Use the arbiter on this server/ }));
    await userEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(api.setArbiterSetting).toHaveBeenCalledWith({ on: true }));
    await waitFor(() => expect(screen.getByRole("switch", { name: /Use the arbiter/ })).toHaveAttribute("aria-checked", "true"));
    api.setArbiterSetting.mockResolvedValue(setting({ on: false }));
    await userEvent.click(screen.getByRole("switch", { name: /Use the arbiter/ }));
    await waitFor(() => expect(api.setArbiterSetting).toHaveBeenLastCalledWith({ on: false }));
    expect(screen.queryByTestId("arbiter-confirm-on")).toBeNull();
  });

  it("lists only the models the server offers, with their tier", async () => {
    api.arbiterSetting.mockResolvedValue(setting({
      choices: [
        { model: "claude:opus", harness: "claude", name: "Claude Opus", tier: "frontier" },
        { model: "claude:fable", harness: "claude", name: "Claude Fable", tier: "s" },
      ] }));
    renderPanel();
    const select = await screen.findByRole("combobox", { name: "Model" });
    expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Claude Opus · frontier", "Claude Fable · S tier",
    ]);
  });
});

describe("machines", () => {
  it("revoking takes two presses; the first revokes nothing", async () => {
    api.revokeArbiterKey.mockResolvedValue(undefined);
    renderPanel();
    const row = await screen.findByTestId("arbiter-machine");
    await waitFor(() => expect(within(row).getByRole("button", { name: "Revoke key" })).toBeEnabled());
    await userEvent.click(within(row).getByRole("button", { name: "Revoke key" }));
    expect(api.revokeArbiterKey).not.toHaveBeenCalled();
    await userEvent.click(within(row).getByRole("button", { name: "Confirm: stop this machine" }));
    await waitFor(() => expect(api.revokeArbiterKey).toHaveBeenCalledWith("k1"));
  });

  it("shows the key once and the command without it", async () => {
    api.arbiterStatus.mockResolvedValue(status({ state: "not_set_up", machines: [] }));
    api.makeArbiterKey.mockResolvedValue({ id: "k2", plaintext: "gb_wk_SECRET" });
    renderPanel();
    const cmd = await screen.findByTestId("arbiter-command");
    expect(cmd).toHaveTextContent(`gbfleet arbiter setup --server ${window.location.origin}`);
    expect(screen.getByTestId("arbiter-step-2")).toHaveClass("opacity-50");
    expect(within(screen.getByTestId("arbiter-step-2")).getByRole("button", { name: "Copy" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Set up another machine" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Make a key" }));
    expect(await screen.findByTestId("arbiter-new-key")).toHaveTextContent("gb_wk_SECRET");
    expect(screen.getByText(/Copy it now. It won't be shown again./)).toBeInTheDocument();
    expect(cmd.textContent).not.toContain("gb_wk_SECRET");
    expect(screen.getByTestId("arbiter-waiting")).toHaveTextContent("Waiting for the machine to check in");
  });
});

describe("a person who is not a server admin", () => {
  beforeEach(() => {
    api.arbiterSetting.mockResolvedValue(setting({ can_change: false }));
    api.arbiterStatus.mockResolvedValue(status({ machines: null, server: null }));
  });
  it("sees their own projects and none of the admin controls", async () => {
    renderPanel();
    expect(await screen.findByText("Your projects")).toBeInTheDocument();
    expect(screen.getByText("Core")).toBeInTheDocument();
    expect(screen.queryByTestId("arbiter-server-setting")).toBeNull();
    expect(screen.queryByTestId("arbiter-machines")).toBeNull();
    expect(screen.queryByTestId("arbiter-agreement")).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke key" })).toBeNull();
    expect(await screen.findByText("Follow server, set by its owner")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Follow server" })).toBeNull();
  });
  it("gets the buttons for a project they own", async () => {
    api.arbiter.mockResolvedValue({ project_id: "p1", on: true, can_change: true, max_tries: 2, wanted: [] });
    api.setArbiterMode.mockResolvedValue({ project_id: "p1", on: false, mode: "off", can_change: true, max_tries: 2, wanted: [] });
    renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: "Off" }));
    await waitFor(() => expect(api.setArbiterMode).toHaveBeenCalledWith("p1", "off"));
  });
});

describe("projects and agreement", () => {
  it("shows what applies now, the counts, and the missing preamble", async () => {
    api.arbiterStatus.mockResolvedValue(status({ projects: [project({ has_preamble: false, own_watcher: true })] }));
    renderPanel();
    const row = await screen.findByTestId("arbiter-project");
    expect(row).toHaveTextContent("On, from the server");
    expect(row).toHaveTextContent("2 waiting");
    expect(row).toHaveTextContent("31 of 38 agreed");
    expect(row).toHaveTextContent("No purpose written down");
    expect(row).toHaveTextContent("Its own arbiter watcher is no longer needed");
    expect(await screen.findByTestId("arbiter-agreement")).toHaveTextContent("42 of 51");
  });
  it("hides the agreement section until a machine has been set up", async () => {
    api.arbiterStatus.mockResolvedValue(status({ state: "not_set_up", machines: [] }));
    renderPanel();
    await screen.findByTestId("arbiter-projects");
    expect(screen.queryByTestId("arbiter-agreement")).toBeNull();
  });
});
