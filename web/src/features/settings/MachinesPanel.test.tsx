/**
 * Settings → Machines harness section (GRPH-2765).
 *
 * The page joins each machine's report to the open project's tier map. Two claims:
 * - installed and not-installed rows show version, state and the tier that harness serves;
 * - a tier that names a harness the machine lacks, or has signed out, warns on that card
 *   and names the tier.
 *
 * A tier map that failed, or that has not been served, must not read as "no warnings".
 * Switching project refetches that project's map.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider, useProjectCtx } from "@/features/ProjectContext";
import { RESCAN_COMMAND, MachinesPanel } from "@/features/settings/MachinesPanel";
import type { FleetTierCell, FleetTierMap, Machine, MachineHarness, Project } from "@/lib/types";

const api = vi.hoisted(() => ({
  machines: vi.fn(),
  removeMachine: vi.fn(),
  projects: vi.fn(),
  fleetTierMap: vi.fn(),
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
    first_reported_at: now, last_reported_at: now, harness_states: [], ...over,
  };
}

const QWEN_INSTALL = "curl -fsSL https://example.test/install-qwen.sh | bash";

function show(path = "/p/CORE/fleet") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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
  api.fleetTierMap.mockReset();
  api.projects.mockReset();
  api.projects.mockResolvedValue([proj("core", "CORE"), proj("othr", "OTHR")]);
  api.fleetTierMap.mockImplementation(async (projectId?: string) => {
    if (projectId === "othr") return mapOf([cell({ harness: "grok", tier: "cheap", packaged_model: "fast", effective_model: "fast" })]);
    return mapOf([
      cell(),
      cell({ harness: "qwen-code", tier: "cheap", packaged_model: "qwen3", effective_model: "qwen3" }),
      cell({ harness: "grok", tier: "s", packaged_model: "grok-4", effective_model: "grok-4" }),
    ]);
  });
});

describe("Settings → Machines harnesses (GRPH-2765)", () => {
  it("shows installed and not-installed harnesses with version, state and served tier", async () => {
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
    expect(within(installed).getByTestId("served-tier-claude")).toHaveTextContent("frontier · claude:opus");
    expect(within(installed).getByRole("button", { name: "Test claude" })).toBeTruthy();

    const missing = within(card).getByTestId("harnesses-not-installed");
    expect(missing).not.toHaveAttribute("open");
    expect(missing).toHaveTextContent("Not installed (1)");
    const qwen = within(missing).getByTestId("harness-qwen-code");
    expect(qwen).toHaveTextContent("Qwen Code");
    expect(qwen).toHaveTextContent("Alibaba");
    expect(qwen).toHaveTextContent("not installed");
    expect(qwen).toHaveTextContent(QWEN_INSTALL);
    expect(within(qwen).getByTestId("served-tier-qwen-code")).toHaveTextContent("cheap · qwen-code:qwen3");
  });

  it("warns on the machine whose tier names a harness it lacks or has signed out", async () => {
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
        harness_states: [
          harness(),
          harness({
            name: "qwen-code", display_name: "Qwen Code", vendor: "Alibaba", version: "1.0",
            installed: true, test_state: "available", freshness: "current",
          }),
          harness({
            name: "grok", display_name: "Grok", vendor: "xAI", version: "0.4",
            installed: true, test_state: "available", freshness: "current",
          }),
        ],
      }),
    ]);
    show();
    await screen.findAllByTestId("tier-warning");
    const cards = screen.getAllByTestId("machine-row");
    const laptop = cards.find((c) => c.textContent?.includes("laptop"))!;
    const desk = cards.find((c) => c.textContent?.includes("desk"))!;
    const warnings = within(laptop).getAllByTestId("tier-warning").map((n) => n.textContent);
    expect(warnings).toEqual([
      "frontier names claude, which is signed out",
      "cheap names qwen-code, which this machine does not have installed",
      "s names grok, which this machine does not have installed",
    ]);
    expect(within(desk).queryByTestId("tier-warning")).toBeNull();
    expect(laptop).toHaveTextContent("run `claude` and type `/login`");
  });

  it("does not trust a day-old test: the row is grey and the tier is named", async () => {
    api.fleetTierMap.mockResolvedValue(mapOf([cell({ harness: "qwen-code", tier: "cheap", packaged_model: "qwen3", effective_model: "qwen3" })]));
    api.machines.mockResolvedValue([machine({
      harness_states: [harness({
        name: "qwen-code", display_name: "Qwen Code", vendor: "Alibaba", version: "1.2",
        test_state: "available", freshness: "not_tested_recently",
      })],
    })]);
    show();
    const row = await screen.findByTestId("harness-qwen-code");
    await screen.findByTestId("tier-warning");
    expect(row).toHaveAttribute("data-freshness", "not_tested_recently");
    expect(row.className).toContain("text-muted");
    expect(row).toHaveTextContent("available · not tested recently");
    expect(screen.getByTestId("tier-warning")).toHaveTextContent(
      "cheap names qwen-code, whose last test is too old to trust",
    );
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
    expect(await screen.findByTestId("served-tier-claude")).toHaveTextContent("frontier · claude:opus");
    expect(api.fleetTierMap).toHaveBeenCalledWith("core");
    await userEvent.click(screen.getByRole("button", { name: "switch-project" }));
    expect(await screen.findByTestId("served-tier-grok")).toHaveTextContent("cheap · grok:fast");
    await waitFor(() => expect(api.fleetTierMap).toHaveBeenCalledWith("othr"));
    expect(screen.getByTestId("served-tier-claude")).toHaveTextContent("serves no tier on this project");
    expect(screen.queryByText("frontier · claude:opus")).toBeNull();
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

  it("rescan refetches the report and says the machine can't be reached", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: [harness()] })]);
    show();
    await screen.findByTestId("harness-claude");
    expect(api.machines).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Rescan laptop" }));
    await waitFor(() => expect(api.machines.mock.calls.length).toBeGreaterThan(1));
    const note = screen.getByTestId("rescan-unreachable");
    expect(note).toHaveTextContent("can’t be reached");
    expect(note).toHaveTextContent(RESCAN_COMMAND);
  });

  it("a report with no harness list is not an empty installed count", async () => {
    api.machines.mockResolvedValue([machine({ harness_states: undefined })]);
    show();
    expect(await screen.findByTestId("harnesses-unknown")).toHaveTextContent("did not include a harness list");
    expect(screen.queryByText(/Installed harnesses/)).toBeNull();
  });
});
