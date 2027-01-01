/**
 * Settings → Machines harness section (GRPH-2765, GRPH-2773).
 *
 * The tier map is every packaged (harness, tier) cell, not one harness per tier.
 * A harness is labelled with the tiers that list it ("cheap · frontier · s").
 * The card warns once per tier when none of the harnesses listed for that tier
 * is installed and signed in here ("nothing here can serve frontier") — but an
 * installed, never-tested harness is unknown, not signed out: its tier reads a
 * muted "not tested yet" note naming the command, not the red warning (GRPH-2784).
 *
 * A tier map that failed, or that has not been served, must not read as "no warnings".
 * Switching project refetches that project's map. A successful rescan re-reads the
 * stored report and does not say the machine can't be reached.
 */
import { QueryClient, QueryClientProvider, focusManager } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider, useProjectCtx } from "@/features/ProjectContext";
import { RESCAN_COMMAND, MachinesPanel } from "@/features/settings/MachinesPanel";
import type { ApiKey, FleetTierCell, FleetTierMap, HarnessTestResult, Machine, MachineHarness, Project, Session } from "@/lib/types";

const api = vi.hoisted(() => ({
  machines: vi.fn(),
  removeMachine: vi.fn(),
  testMachineHarness: vi.fn(),
  projects: vi.fn(),
  fleetTierMap: vi.fn(),
  sessions: vi.fn(),
  revokeSession: vi.fn(),
  apiKeys: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api, hasSession: () => true, setActiveProjectId: vi.fn() }));

function cell(over: Partial<FleetTierCell> = {}): FleetTierCell {
  return {
    harness: "claude", tier: "frontier", packaged_model: "opus",
    override: null, effective_model: "opus", overridden: false,
    models: ["opus"], graded_model: null, measured: null, ...over,
  };
}

function mapOf(cells: FleetTierCell[]): FleetTierMap {
  return { rows: [], cells, overridden: false };
}

/**
 * The packaged catalog `fleet_matrix.payload` serves: one cell per (harness, tier),
 * catalog order. Twelve cells, several harnesses on every tier. A one-cell fixture
 * cannot catch a warning that walks every cell.
 */
const CATALOG: FleetTierCell[] = [
  cell({ harness: "gbagent", tier: "cheap", packaged_model: "qwen3.6:35b-a3b-coding-mtp-det", effective_model: "qwen3.6:35b-a3b-coding-mtp-det", models: ["qwen3.6:35b-a3b-coding-mtp-det"] }),
  cell({ harness: "claude", tier: "cheap", packaged_model: "sonnet", effective_model: "sonnet", models: ["sonnet"] }),
  cell({ harness: "qwen-code", tier: "cheap", packaged_model: "", effective_model: "", models: [] }),
  cell({ harness: "cursor-agent", tier: "cheap", packaged_model: "composer-2.5", effective_model: "composer-2.5", models: ["composer-2.5"] }),
  cell({ harness: "agy", tier: "cheap", packaged_model: "gemini-4-hydrogen-high", effective_model: "gemini-4-hydrogen-high", models: ["gemini-4-hydrogen-high"] }),
  cell({ harness: "dsh", tier: "cheap", packaged_model: "deepseek-flash", effective_model: "deepseek-flash", models: ["deepseek-flash"] }),
  cell({ harness: "claude", tier: "frontier", packaged_model: "opus", effective_model: "opus", models: ["opus"] }),
  cell({ harness: "grok", tier: "frontier", packaged_model: "grok-4.7", effective_model: "grok-4.7", models: ["grok-4.7"] }),
  cell({ harness: "agy", tier: "frontier", packaged_model: "gemini-4-hydrogen-xhigh", effective_model: "gemini-4-hydrogen-xhigh", models: ["gemini-4-hydrogen-xhigh"] }),
  cell({ harness: "claude", tier: "s", packaged_model: "fable", effective_model: "fable", models: ["fable"] }),
  cell({ harness: "grok", tier: "s", packaged_model: "grok-4.7", effective_model: "grok-4.7", models: ["grok-4.7"] }),
  cell({ harness: "codex", tier: "s", packaged_model: "gpt-6.2-sol", effective_model: "gpt-6.2-sol", models: ["gpt-6.2-sol"] }),
];

const proj = (id: string, tag: string): Project => ({
  id, tag, name: tag, accent: "#c6f24e", visibility: "private", description: "",
  share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false, credential_id: null, model_override: "",
});

function harness(over: Partial<MachineHarness> = {}): MachineHarness {
  return {
    name: "claude", display_name: "Claude Code", vendor: "Anthropic", version: "2.1.0",
    installed: true, test_state: "available", freshness: "current", ...over,
  };
}

function machine(over: Partial<Machine> = {}): Machine {
  const now = new Date().toISOString();
  return {
    id: "mch_1", machine_id: "gbm_1", label: "laptop", os: "Darwin", gban_version: "0.8.0",
    gbfleet_version: "0.18.0", harnesses: ["claude"], state: "clean", fail_count: 0, projects: {},
    first_reported_at: now, last_reported_at: now, harness_states: [],
    bridge_reachable: true, ...over,
  };
}

const QWEN_INSTALL = "curl -fsSL https://example.test/install-qwen.sh | bash";

function show(path = "/p/CORE/fleet", client?: QueryClient) {
  const qc = client ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <MachinesPanel />
          <SwitchTo id="othr" />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function SwitchTo({ id }: { id: string }) {
  const { setActiveId } = useProjectCtx();
  return <button type="button" onClick={() => setActiveId(id)}>switch-project</button>;
}

beforeEach(() => {
  api.machines.mockReset();
  api.testMachineHarness.mockReset();
  api.fleetTierMap.mockReset();
  api.projects.mockReset();
  api.sessions.mockReset();
  api.revokeSession.mockReset();
  api.apiKeys.mockReset();
  api.sessions.mockResolvedValue([]);
  api.revokeSession.mockResolvedValue(undefined);
  api.apiKeys.mockResolvedValue([]);
  api.projects.mockResolvedValue([proj("core", "CORE"), proj("othr", "OTHR")]);
  api.fleetTierMap.mockImplementation(async (projectId?: string) => {
    if (projectId === "othr") {
      return mapOf([cell({ harness: "grok", tier: "cheap", packaged_model: "fast", effective_model: "fast", models: ["fast"] })]);
    }
    return mapOf(CATALOG);
  });
});

describe("Settings → Machines harnesses (GRPH-2765)", () => {
  it("shows installed and not-installed harnesses with version, state and the tiers that list them", async () => {
    api.machines.mockResolvedValue([machine({
      harnesses: ["claude"],
      harness_states: [
        harness({ sign_in: "run `claude` and type `/login`" }),
        harness({
          name: "qwen-code", display_name: "Qwen Code", vendor: "Alibaba", version: "",
          installed: false, test_state: "not_installed", freshness: "not_installed",
          install: QWEN_INSTALL,
        }),
      ],
    })]);
    show();
    const card = await screen.findByTestId("machine-row");
    await within(card).findByTestId("served-tier-claude");
    expect(card).toHaveTextContent("Installed harnesses (1)");
    const installed = within(card).getByTestId("harness-claude");
    expect(within(installed).getByTestId("harness-icon-claude")).toBeTruthy();
    expect(installed).toHaveTextContent("Claude Code");
    expect(installed).toHaveTextContent("Anthropic");
    expect(installed).toHaveTextContent("2.1.0");
    expect(installed).toHaveTextContent("available");
    expect(within(installed).getByTestId("served-tier-claude")).toHaveTextContent("cheap · claude:sonnet, frontier · claude:opus, s · claude:fable");
    expect(within(installed).getByRole("button", { name: "Test claude" })).toBeTruthy();
    // Claude is listed for every tier and is signed in, so a missing qwen is not a warning.
    expect(within(card).queryByTestId("tier-warning")).toBeNull();

    const missing = within(card).getByTestId("harnesses-not-installed");
    expect(missing).not.toHaveAttribute("open");
    expect(missing).toHaveTextContent("Not installed (1)");
    const qwen = within(missing).getByTestId("harness-qwen-code");
    expect(qwen).toHaveTextContent("Qwen Code");
    expect(qwen).toHaveTextContent("Alibaba");
    expect(qwen).not.toHaveTextContent(/not installed/i);
    expect(qwen).toHaveTextContent(QWEN_INSTALL);
    // No tier text on a not-installed row, even though the tier map lists qwen for cheap.
    expect(within(qwen).queryByTestId("served-tier-qwen-code")).toBeNull();
    expect(qwen).not.toHaveTextContent(/cheap|serves no tier/);
  });

  it("on the catalog, a machine whose only signed-in harness is claude shows no warning", async () => {
    api.machines.mockResolvedValue([machine({
      harnesses: ["claude"],
      harness_states: [harness()],
    })]);
    show();
    const card = await screen.findByTestId("machine-row");
    await within(card).findByTestId("served-tier-claude");
    expect(within(card).getByTestId("served-tier-claude")).toHaveTextContent("cheap · claude:sonnet, frontier · claude:opus, s · claude:fable");
    expect(within(card).queryByTestId("tier-warning")).toBeNull();
    expect(card.textContent).not.toMatch(/names (agy|dsh|codex|qwen-code|gbagent|cursor-agent)/);
  });

  it("warns once per tier that no listed harness on this machine is installed and signed in", async () => {
    api.machines.mockResolvedValue([
      machine({
        id: "mch_laptop", label: "laptop",
        harness_states: [
          harness({ test_state: "not_signed_in", sign_in: "run `claude` and type `/login`" }),
          harness({
            name: "qwen-code", display_name: "Qwen Code", vendor: "Alibaba", version: "",
            installed: false, test_state: "not_installed", freshness: "not_installed",
            install: QWEN_INSTALL,
          }),
        ],
      }),
      machine({
        id: "mch_desk", label: "desk", machine_id: "gbm_2",
        harness_states: [harness({ name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4" })],
      }),
    ]);
    show();
    await screen.findAllByTestId("tier-warning");
    // One machine at a time: laptop is open; desk is chosen from its tab.
    const laptop = screen.getByTestId("machine-row");
    // Signed-out claude is listed for every tier, and nothing else here is signed in.
    expect(within(laptop).getAllByTestId("tier-warning").map((n) => n.textContent)).toEqual([
      "nothing here can serve cheap",
      "nothing here can serve frontier",
      "nothing here can serve s",
    ]);
    expect(laptop).toHaveTextContent("run `claude` and type `/login`");
    expect(within(laptop).getByTestId("served-tier-claude")).toHaveTextContent("cheap · claude:sonnet, frontier · claude:opus, s · claude:fable");
    // Desk has an unserved tier too, and its tab says so while laptop is open.
    expect(screen.getByTestId("machine-tab-dot-mch_desk")).toHaveAttribute("class", expect.stringContaining("bg-st-review"));
    await userEvent.click(screen.getByRole("tab", { name: /desk/ }));
    const desk = screen.getByTestId("machine-row");
    // Grok is listed for frontier and s. Cheap has no signed-in harness on this card.
    expect(within(desk).getAllByTestId("tier-warning").map((n) => n.textContent)).toEqual([
      "nothing here can serve cheap",
    ]);
    expect(within(desk).getByTestId("served-tier-grok")).toHaveTextContent("frontier · grok:grok-4.7, s · grok:grok-4.7");
    expect(desk.textContent).not.toMatch(/nothing here can serve frontier/);
  });

  it("does not trust a day-old test: the row is grey and the tier is not served", async () => {
    api.fleetTierMap.mockResolvedValue(mapOf(CATALOG));
    api.machines.mockResolvedValue([machine({
      harness_states: [harness({ freshness: "not_tested_recently" })],
    })]);
    show();
    const row = await screen.findByTestId("harness-claude");
    await screen.findAllByTestId("tier-warning");
    expect(row).toHaveAttribute("data-freshness", "not_tested_recently");
    expect(row.className).toContain("text-muted");
    const state = within(row).getByTestId("harness-state-claude");
    expect(state).toHaveAttribute("data-state", "available");
    expect(state).toHaveTextContent("available · not tested recently");
    expect(state).toHaveClass("text-muted");
    expect(state.querySelector("[aria-hidden]")).toHaveClass("bg-muted");
    expect(screen.getAllByTestId("tier-warning").map((n) => n.textContent)).toEqual([
      "nothing here can serve cheap",
      "nothing here can serve frontier",
      "nothing here can serve s",
    ]);
  });

  it("follows the open project: switching refetches that project's tier map", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [
        harness(),
        harness({
          name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4",
          test_state: "available", freshness: "current",
        }),
      ],
    })]);
    show();
    expect(await screen.findByTestId("served-tier-claude")).toHaveTextContent("cheap · claude:sonnet, frontier · claude:opus, s · claude:fable");
    expect(api.fleetTierMap).toHaveBeenCalledWith("core");
    await userEvent.click(screen.getByRole("button", { name: "switch-project" }));
    await waitFor(() => expect(screen.getByTestId("served-tier-grok")).toHaveTextContent(/^cheap · grok:fast$/));
    expect(api.fleetTierMap).toHaveBeenCalledWith("othr");
    expect(screen.getByTestId("served-tier-claude")).toHaveTextContent("serves no tier on this project");
    expect(screen.queryByText("cheap · claude:sonnet, frontier · claude:opus, s · claude:fable")).toBeNull();
  });

  it("an unserved tier map is not a clean 'no warnings'", async () => {
    api.fleetTierMap.mockResolvedValue(mapOf([]));
    api.machines.mockResolvedValue([machine({
      harness_states: [harness({ test_state: "not_signed_in" })],
    })]);
    show();
    expect(await screen.findByText(/has not been served/)).toBeTruthy();
    expect(screen.queryByTestId("tier-warning")).toBeNull();
    expect(screen.queryByTestId("served-tier-claude")).toBeNull();
  });

  it("a failed tier-map read is an error, not an empty warning list", async () => {
    api.fleetTierMap.mockRejectedValue(new Error("boom"));
    api.machines.mockResolvedValue([machine({
      harness_states: [harness({ test_state: "not_signed_in" })],
    })]);
    show();
    expect(await screen.findByText(/Could not read this project’s tier map/)).toBeTruthy();
    expect(screen.getByRole("alert")).toHaveTextContent("Could not read");
    expect(screen.queryByTestId("tier-warning")).toBeNull();
  });

  it("rescan refetches the stored report and does not say the machine can't be reached", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: [harness()] })]);
    show();
    await screen.findByTestId("harness-claude");
    expect(api.machines).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/can.t be reached/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Rescan laptop" }));
    await waitFor(() => expect(api.machines.mock.calls.length).toBeGreaterThan(1));
    const note = screen.getByTestId("rescan-note");
    expect(note).toHaveTextContent("Refreshed the stored report");
    expect(note).toHaveTextContent(RESCAN_COMMAND);
    expect(note.textContent).not.toMatch(/can.t be reached/);
    expect(screen.queryByTestId("rescan-unreachable")).toBeNull();
  });

  it("a report with no harness list is not an empty installed count", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: undefined })]);
    show();
    expect(await screen.findByTestId("harnesses-unknown")).toHaveTextContent("did not include a harness list");
    expect(screen.queryByText(/Installed harnesses/)).toBeNull();
    expect(screen.queryByTestId("tier-warning")).toBeNull();
  });
});

describe("Settings → Machines untested harnesses (GRPH-2784)", () => {
  it("a tier whose installed harnesses are all untested reads a muted note, not the red warning", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [
        harness({ test_state: undefined, freshness: undefined }),
        harness({
          name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4",
          test_state: "not_tested", freshness: undefined,
        }),
      ],
    })]);
    show();
    const card = await screen.findByTestId("machine-row");
    await within(card).findByTestId("served-tier-claude");
    expect(within(card).queryByTestId("tier-warning")).toBeNull();
    expect(card.textContent).not.toMatch(/nothing here can serve/);
    const notes = within(card).getAllByTestId("tier-untested");
    expect(notes.map((n) => n.textContent)).toEqual([
      "cheap: not tested yet — gban harness test claude",
      "frontier: not tested yet — gban harness test claude",
      "s: not tested yet — gban harness test claude",
    ]);
    for (const n of notes) {
      expect(n.className).toContain("text-muted");
      expect(n.className).not.toContain("text-danger");
    }
  });

  it("warns when every installed harness for a tier has a known signed-out or failed test", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [
        harness({ test_state: "not_signed_in", sign_in: "run `claude` and type `/login`" }),
        harness({
          name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4",
          test_state: "error",
        }),
      ],
    })]);
    show();
    const card = await screen.findByTestId("machine-row");
    await within(card).findByTestId("served-tier-claude");
    expect(within(card).getAllByTestId("tier-warning").map((n) => n.textContent)).toEqual([
      "nothing here can serve cheap",
      "nothing here can serve frontier",
      "nothing here can serve s",
    ]);
    expect(within(card).queryByTestId("tier-untested")).toBeNull();
  });

  it("one signed-in harness serves its tiers even beside untested and signed-out ones", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [
        harness({ name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4" }),
        harness({ test_state: "not_signed_in", sign_in: "run `claude` and type `/login`" }),
        harness({
          name: "qwen-code", display_name: "Qwen Code", vendor: "Alibaba", version: "",
          test_state: undefined, freshness: undefined,
        }),
      ],
    })]);
    show();
    const card = await screen.findByTestId("machine-row");
    await within(card).findByTestId("served-tier-grok");
    // Grok is signed in for frontier and s; cheap has a signed-out claude and an
    // untested qwen-code — unknown is not "cannot serve", so cheap is a note, not red.
    expect(within(card).queryByTestId("tier-warning")).toBeNull();
    const notes = within(card).getAllByTestId("tier-untested");
    expect(notes.map((n) => n.textContent)).toEqual([
      "cheap: not tested yet — gban harness test qwen-code",
    ]);
  });

  it("a tier with no listed harness installed still warns, beside untested notes for other tiers", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [
        harness({
          name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4",
          test_state: undefined, freshness: undefined,
        }),
      ],
    })]);
    show();
    const card = await screen.findByTestId("machine-row");
    await within(card).findByTestId("served-tier-grok");
    expect(within(card).getAllByTestId("tier-warning").map((n) => n.textContent)).toEqual([
      "nothing here can serve cheap",
    ]);
    expect(within(card).getAllByTestId("tier-untested").map((n) => n.textContent)).toEqual([
      "frontier: not tested yet — gban harness test grok",
      "s: not tested yet — gban harness test grok",
    ]);
  });
});

const now = new Date().toISOString();

const cli: Session = {
  id: "ses_cli", kind: "cli", machine_id: "gbm_1", machine: "laptop", label: "laptop",
  created_at: now, last_active_at: now, last_activity_at: now,
  revoked: false, revoked_at: null, live_keys: 2, state: "active", current: false,
};

const browser: Session = {
  ...cli, id: "ses_web", kind: "browser", machine_id: null, machine: null, label: "",
  live_keys: 0, current: true,
};

const ownedKey = (over: Partial<ApiKey> = {}): ApiKey => ({
  id: "key_1", name: "drain key", prefix: "gb_sk_x", scopes: ["read", "write"],
  project_id: "core", last_used: null, created_at: now, expires_at: null, revoked: false,
  owner_kind: "session", owner_id: "ses_cli", session_id: "ses_cli", ...over,
});

function renderSessions(rows: Session[]) {
  api.machines.mockResolvedValue([]);
  api.sessions.mockResolvedValue(rows);
  api.revokeSession.mockResolvedValue(undefined);
  return show();
}

describe("Settings → Sessions (GRPH-P137, GRPH-2719)", () => {
  it("shows the date each browser sign-in ends, and none for a CLI one (GRPH-P167)", async () => {
    const ends = "2027-03-31T12:00:00+00:00";
    renderSessions([{ ...cli, ends_at: null }, { ...browser, ends_at: ends }]);
    const rows = await screen.findAllByTestId("session-row");
    expect(within(rows[0]).getByTestId("session-ends")).toHaveTextContent("—");
    expect(within(rows[1]).getByTestId("session-ends")).toHaveTextContent(
      new Date(ends).toLocaleDateString());
  });

  const endsIn = (days: number) => new Date(Date.now() + days * 86400_000).toISOString();
  const endsCell = async (over: Partial<Session>) => {
    renderSessions([{ ...browser, ...over }]);
    return within((await screen.findAllByTestId("session-row"))[0]).getByTestId("session-ends");
  };

  it("a browser sign-in with no keys shows only its end date, even close to it (GRPH-3584)", async () => {
    const ends = endsIn(3);
    const cell = await endsCell({ live_keys: 0, ends_at: ends });
    expect(cell.textContent).toBe(new Date(ends).toLocaleDateString());
  });

  it("a browser sign-in with keys says how many end with it and when, unmarked before 14 days (GRPH-3584)", async () => {
    const ends = endsIn(15);
    const cell = await endsCell({ live_keys: 3, ends_at: ends });
    expect(cell).toHaveTextContent(`3 keys end with it on ${new Date(ends).toLocaleDateString()}`);
    expect(cell).not.toHaveTextContent("Needs attention");
    expect(cell).not.toHaveTextContent("gban setup");
  });

  it("inside 14 days the row says in words it needs attention, and what to do (GRPH-3584)", async () => {
    const ends = endsIn(13);
    const cell = await endsCell({ live_keys: 1, ends_at: ends });
    expect(cell).toHaveTextContent(`1 key ends with it on ${new Date(ends).toLocaleDateString()}`);
    expect(cell).toHaveTextContent("Needs attention: ends within 14 days.");
    expect(cell).toHaveTextContent("Sign in again and run gban setup on that machine for a new key.");
    expect(cell).not.toHaveTextContent("sign out this session first");
  });

  it("a sign-in that already ended does not say its keys are still to end (GRPH-3584)", async () => {
    const ends = endsIn(-1);
    const cell = await endsCell({ live_keys: 2, ends_at: ends, state: "max_age" });
    expect(cell.textContent).toBe(new Date(ends).toLocaleDateString());
  });

  it("lists each sign-in with machine, kind and the live keys under it", async () => {
    renderSessions([cli, browser]);
    const rows = await screen.findAllByTestId("session-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("laptop");
    expect(rows[0]).toHaveTextContent("cli");
    expect(rows[0]).toHaveTextContent("2");
    expect(rows[1]).toHaveTextContent("Browser");
    expect(rows[1]).toHaveTextContent("browser");
    expect(rows[1]).toHaveTextContent("(this device)");
    expect(rows[0].textContent).not.toContain("(this device)");
  });

  it("Sign out states the revoke count before it runs, then revokes exactly that session", async () => {
    api.apiKeys.mockResolvedValue([
      ownedKey({ id: "k1" }),
      // expired but unrevoked: the sign-out sweep marks it revoked too, so it counts
      ownedKey({ id: "k2", expires_at: "2020-01-01T00:00:00Z" }),
      ownedKey({ id: "k3", revoked: true }),
      ownedKey({ id: "k4", owner_kind: "person", owner_id: "usr_1", session_id: null }),
    ]);
    renderSessions([cli, browser]);
    await screen.findAllByTestId("session-row");
    await userEvent.click(screen.getByRole("button", { name: "Sign out laptop" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByTestId("sign-out-count")).toHaveTextContent("This revokes 2 keys it owns");
    expect(api.revokeSession).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(api.revokeSession).toHaveBeenCalledWith("ses_cli"));
    expect(api.revokeSession).toHaveBeenCalledTimes(1);
  });

  it("Cancel on the sign-out dialog revokes nothing", async () => {
    renderSessions([cli]);
    await screen.findAllByTestId("session-row");
    await userEvent.click(screen.getByRole("button", { name: "Sign out laptop" }));
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.revokeSession).not.toHaveBeenCalled();
  });

  it("a session with no unrevoked keys says 0 keys will be revoked, not a missing count", async () => {
    api.apiKeys.mockResolvedValue([ownedKey({ id: "k1", revoked: true })]);
    renderSessions([cli]);
    await screen.findAllByTestId("session-row");
    await userEvent.click(screen.getByRole("button", { name: "Sign out laptop" }));
    expect(screen.getByTestId("sign-out-count")).toHaveTextContent("0 keys will be revoked");
  });

  it("an unloadable key list says the revoke count is unknown — never zero — and sign-out still works", async () => {
    api.apiKeys.mockRejectedValue(new Error("keys table is down"));
    renderSessions([cli]);
    await screen.findAllByTestId("session-row");
    await userEvent.click(screen.getByRole("button", { name: "Sign out laptop" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByTestId("sign-out-count")).toHaveTextContent("how many keys this revokes is unknown");
    await userEvent.click(within(dialog).getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(api.revokeSession).toHaveBeenCalledWith("ses_cli"));
  });

  it("a revoked or idle-expired session reads its own state and cannot be signed out again", async () => {
    renderSessions([
      { ...cli, id: "ses_out", state: "revoked", revoked: true, revoked_at: now },
      { ...cli, id: "ses_idle", state: "expired" },
    ]);
    const rows = await screen.findAllByTestId("session-row");
    expect(rows[0]).toHaveTextContent("SIGNED OUT");
    expect(rows[1]).toHaveTextContent("EXPIRED · IDLE");
    const buttons = screen.getAllByRole("button", { name: "Sign out laptop" });
    expect(buttons[0]).toBeDisabled();
    expect(buttons[1]).toBeDisabled();
  });

  it("an empty list says no sign-ins recorded yet — not that everything is signed out", async () => {
    renderSessions([]);
    expect(await screen.findByTestId("sessions-empty")).toHaveTextContent("No sign-ins recorded yet");
  });
});

describe("Settings → Machines web Test (GRPH-2763)", () => {
  afterEach(() => focusManager.setFocused(undefined));

  function answered(over: Partial<HarnessTestResult> = {}): HarnessTestResult {
    const at = new Date().toISOString();
    return {
      reachable: true, name: "claude", state: "available", reply: "pong from the bridge",
      detail: "pong from the bridge", tested_at: at, received_at: at, seconds: 0.4,
      command: "gban harness test claude", ...over,
    };
  }

  it("calls the bridge when it is reachable and shows the reply and the time", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [
        harness({ reply: "old" }),
        harness({ name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4" }),
      ],
    })]);
    let release: (value: HarnessTestResult) => void = () => {};
    api.testMachineHarness.mockImplementation(
      () => new Promise<HarnessTestResult>((resolve) => { release = resolve; }),
    );
    show();
    const claude = await screen.findByRole("button", { name: "Test claude" });
    const grok = screen.getByRole("button", { name: "Test grok" });
    await userEvent.click(claude);
    expect(await screen.findByTestId("testing-claude")).toHaveTextContent(/Testing… \d+s/);
    expect(claude).toBeDisabled();
    expect(grok).toBeEnabled();
    await userEvent.click(claude);
    expect(api.testMachineHarness).toHaveBeenCalledTimes(1);
    expect(api.testMachineHarness).toHaveBeenCalledWith("mch_1", "claude");
    const calls = api.machines.mock.calls.length;
    release(answered());
    const result = await screen.findByTestId("test-result-claude");
    expect(result).toHaveTextContent("pong from the bridge");
    expect(result).toHaveTextContent(/tested \d+s ago/);
    await waitFor(() => expect(api.machines.mock.calls.length).toBeGreaterThan(calls));
    expect(screen.queryByTestId("testing-claude")).toBeNull();
    expect(screen.getByRole("button", { name: "Test claude" })).toBeEnabled();
  });

  it("shows the command and the last result when the bridge is not reachable", async () => {
    const tested = new Date(Date.now() - 5 * 60 * 1000).toISOString();
    api.machines.mockResolvedValue([machine({
      bridge_reachable: false,
      harness_states: [harness({ reply: "pong from last time", tested_at: tested })],
    })]);
    show();
    const row = await screen.findByTestId("harness-claude");
    expect(within(row).queryByRole("button", { name: "Test claude" })).toBeNull();
    expect(within(row).getByTestId("test-command-claude")).toHaveTextContent("gban harness test claude");
    expect(within(row).getByTestId("test-result-claude")).toHaveTextContent("pong from last time");
    expect(within(row).getByTestId("test-result-claude")).toHaveTextContent("tested 5m ago");
    expect(api.testMachineHarness).not.toHaveBeenCalled();
  });

  it("shows a refused connection at once and keeps the last result", async () => {
    const tested = new Date(Date.now() - 5 * 60 * 1000).toISOString();
    api.machines.mockResolvedValue([machine({
      harness_states: [harness({ reply: "pong from last time", tested_at: tested })],
    })]);
    api.testMachineHarness.mockResolvedValue(answered({
      reachable: false, reply: "", detail: "bridge connection refused: connection refused",
      tested_at: null, received_at: null, state: "error", seconds: 0,
    }));
    show();
    const row = await screen.findByTestId("harness-claude");
    await userEvent.click(within(row).getByRole("button", { name: "Test claude" }));
    expect(await within(row).findByTestId("test-error-claude")).toHaveTextContent(
      "bridge connection refused: connection refused");
    expect(within(row).getByTestId("test-result-claude")).toHaveTextContent("pong from last time");
    expect(within(row).queryByTestId("testing-claude")).toBeNull();
  });

  it("a failed load shows the banner and does not keep the machines it already showed", async () => {
    api.machines.mockResolvedValue([machine({ label: "laptop" })]);
    show();
    await screen.findByText("laptop");
    api.machines.mockRejectedValue(new Error("offline"));
    await userEvent.click(screen.getByRole("button", { name: "Rescan laptop" }));
    expect(await screen.findByTestId("machines-load-error")).toHaveTextContent("Could not load machines");
    expect(screen.queryByTestId("machine-row")).toBeNull();
    expect(screen.queryByText("laptop")).toBeNull();
  });

  it("refetches when the window regains focus", async () => {
    api.machines.mockResolvedValue([machine({ label: "laptop" })]);
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false, staleTime: 15_000 } },
    });
    show("/p/CORE/fleet", qc);
    await screen.findByText("laptop");
    api.machines.mockResolvedValue([machine({ label: "desk-after-focus" })]);
    const calls = api.machines.mock.calls.length;
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(api.machines.mock.calls.length).toBeGreaterThan(calls));
    expect(await screen.findByText("desk-after-focus")).toBeTruthy();
    expect(screen.queryByText("laptop")).toBeNull();
  });
});

describe("Settings → Machines failure facts (GRPH-3648)", () => {
  it("shows the stored detail and the last available time for a failed test", async () => {
    const good = new Date(Date.now() - 2 * 3600_000).toISOString();
    api.machines.mockResolvedValue([machine({
      harness_states: [harness({ test_state: "error", detail: "401 from the provider", last_available_at: good })],
    })]);
    show();
    expect(await screen.findByTestId("test-detail-claude")).toHaveTextContent("401 from the provider");
    expect(screen.getByTestId("last-available-claude")).toHaveTextContent(/last available 2h ago/);
  });

  it("shows neither for a passing test", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [harness({ detail: "fine", last_available_at: new Date().toISOString() })],
    })]);
    show();
    await screen.findByTestId("harness-claude");
    expect(screen.queryByTestId("test-detail-claude")).toBeNull();
    expect(screen.queryByTestId("last-available-claude")).toBeNull();
  });

  it("names the model on each tier and omits a trailing colon for an empty one", async () => {
    api.machines.mockResolvedValue([machine({
      harness_states: [harness(), harness({ name: "qwen-code", display_name: "Qwen" })],
    })]);
    show();
    expect(await screen.findByTestId("served-tier-claude")).toHaveTextContent("frontier · claude:opus");
    const qwen = screen.getByTestId("served-tier-qwen-code");
    expect(qwen).toHaveTextContent("cheap");
    expect(qwen.textContent).not.toMatch(/:/);
  });

  it("draws a reachable web Test that ended in error as an alert", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: [harness()] })]);
    api.testMachineHarness.mockResolvedValue({
      reachable: true, name: "claude", state: "error", reply: "", detail: "quota exhausted",
      tested_at: new Date().toISOString(), received_at: null, seconds: 1, command: "",
    });
    show();
    await userEvent.click(await screen.findByRole("button", { name: "Test claude" }));
    expect(await screen.findByRole("alert", { name: "" })).toBeTruthy();
    expect(await screen.findByTestId("test-error-claude")).toHaveTextContent("quota exhausted");
  });

  it("explains the missing bridge once, and only when it is missing", async () => {
    api.machines.mockResolvedValue([machine({ bridge_reachable: false, harness_states: [harness(), harness({ name: "grok" })] })]);
    const view = show();
    const note = await screen.findByTestId("bridge-down");
    expect(note).toHaveTextContent("The harness bridge isn't running on this machine");
    expect(screen.getAllByTestId("bridge-down")).toHaveLength(1);
    view.unmount();
    api.machines.mockResolvedValue([machine({ harness_states: [harness()] })]);
    show();
    await screen.findByTestId("harness-claude");
    expect(screen.queryByTestId("bridge-down")).toBeNull();
  });
});

describe("Settings → Machines design (GRPH-3650)", () => {
  const states: Array<[string, Partial<MachineHarness>, string]> = [
    ["available", { test_state: "available" }, "available"],
    ["not_signed_in", { test_state: "not_signed_in" }, "signed out"],
    ["error", { test_state: "error" }, "error"],
    ["not_tested", { test_state: undefined }, "not tested"],
  ];

  it.each(states)("%s reads its own word and state attribute", async (key, over, word) => {
    api.machines.mockResolvedValue([machine({ harness_states: [harness(over)] })]);
    show();
    const state = await screen.findByTestId("harness-state-claude");
    expect(state).toHaveAttribute("data-state", key);
    expect(state).toHaveTextContent(word);
  });

  it("colours the four states differently", async () => {
    const seen = new Set<string>();
    for (const [, over] of states) {
      api.machines.mockResolvedValue([machine({ harness_states: [harness(over)] })]);
      const { unmount } = show();
      seen.add((await screen.findByTestId("harness-state-claude")).className.split(" ").find((c) => c.startsWith("text-st-") || c === "text-faint")!);
      unmount();
    }
    expect(seen.size).toBe(4);
  });

  it("with one machine there are no tabs", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: [harness()] })]);
    show();
    await screen.findByTestId("machine-row");
    expect(screen.queryByRole("tablist")).toBeNull();
  });

  it("with two machines only the chosen card shows and the other is chosen by keyboard", async () => {
    api.machines.mockResolvedValue([
      machine({ id: "mch_a", label: "laptop", harness_states: [harness()] }),
      machine({ id: "mch_b", label: "desk", machine_id: "gbm_2", harness_states: [harness({ name: "grok", display_name: "Grok" })] }),
    ]);
    show();
    expect(await screen.findByTestId("harness-claude")).toBeTruthy();
    expect(screen.getAllByTestId("machine-row")).toHaveLength(1);
    expect(screen.queryByTestId("harness-grok")).toBeNull();
    screen.getByRole("tab", { name: /laptop/ }).focus();
    await userEvent.keyboard("{ArrowRight}");
    expect(await screen.findByTestId("harness-grok")).toBeTruthy();
    expect(screen.queryByTestId("harness-claude")).toBeNull();
    expect(screen.getByRole("tab", { name: /desk/ })).toHaveAttribute("aria-selected", "true");
  });

  it("an old report makes the tab amber while another machine is open", async () => {
    const old = new Date(Date.now() - 20 * 86400_000).toISOString();
    api.machines.mockResolvedValue([
      machine({ id: "mch_a", label: "laptop", harness_states: [harness()] }),
      machine({ id: "mch_b", label: "desk", machine_id: "gbm_2", last_reported_at: old, harness_states: [harness()] }),
    ]);
    show();
    await screen.findByTestId("harness-claude");
    expect(screen.getByTestId("machine-tab-mch_b")).toHaveAttribute("data-attention", "true");
    expect(screen.getByTestId("machine-tab-mch_a")).toHaveAttribute("data-attention", "false");
  });

  it("the unserved-tier warning is an amber box, not red text", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: [harness({ test_state: "not_signed_in" })] })]);
    show();
    const box = await screen.findByTestId("tier-warnings");
    expect(box.className).toContain("border-st-review");
    expect(within(box).getAllByTestId("tier-warning")[0].className).not.toContain("text-danger");
  });

  it("a signed-out harness listed for a tier has an amber border", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: [harness({ test_state: "not_signed_in" })] })]);
    show();
    const row = await screen.findByTestId("harness-claude");
    await screen.findByTestId("served-tier-claude");
    expect(row).toHaveAttribute("data-attention", "true");
  });

  it("the card header names the versions, report time and bridge", async () => {
    api.machines.mockResolvedValue([machine({ bridge_reachable: false, harness_states: [harness()] })]);
    show();
    const card = await screen.findByTestId("machine-row");
    expect(card).toHaveTextContent(/gban 0\.8\.0.gbfleet 0\.18\.0.reported .+ago.bridge not running/);
  });
});
