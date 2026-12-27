/** The Rules page opens the setup wizard and, after Apply, lands on the map with the changed rules highlighted (GRPH-1601). */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import type { ImportRunReport, RuleFlowRule, RuleGuidance, RuleProposal, RulesFlow } from "@/lib/types";

import { RulesView } from "./RulesView";

vi.mock("@/lib/api", () => ({
  api: {
    rulesFlow: vi.fn(), gitops: vi.fn(), config: vi.fn(), syncStatus: vi.fn(),
    setRuleToggles: vi.fn(), me: vi.fn(), members: vi.fn(), pathCounts: vi.fn(), exclusiveAreasPreview: vi.fn(),
    ruleProfiles: vi.fn(), ruleProfileDrift: vi.fn(), ruleProfileUpdates: vi.fn(), applyRuleProfile: vi.fn(),
    acceptRuleProfileUpdate: vi.fn(), ruleProposals: vi.fn(), importRuns: vi.fn(), importRun: vi.fn(), events: vi.fn(),
    ruleGuidance: vi.fn(), decideRuleGuidance: vi.fn(), counts: vi.fn(),
  },
}));
vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({ activeId: "core", active: { id: "core", tag: "CORE", name: "Core" }, projects: [], setActiveId: () => {} }),
}));

function rule(id: string, stage: string, params: Record<string, number> | null): RuleFlowRule {
  return {
    id, stage, title: id, summary: "", enforcement: "enforced", channel: null,
    enforcer: { kind: "graphban_source", ref: "", url: "" }, truth: "db", scope: "project", models: ["prs_to_base"],
    value: true, source: "platform default", used: true, label: null, skills: null,
    control: params ? "toggle" : null, params: params ? { value: params, source: "platform default" } : null, locked: false,
  } as unknown as RuleFlowRule;
}

const flow = {
  version: "1.0.0",
  model: "prs_to_base",
  control: { state: "local", writable: true, message: "", org_name: "" },
  edges: [["spec", "plan"], ["plan", "build"], ["build", "review"], ["review", "merge"], ["merge", "release"], ["release", "learn"]],
  stages: ["spec", "plan", "build", "review", "merge", "release", "learn"].map((id) => ({
    id, title: id[0].toUpperCase() + id.slice(1), summary: "", state: "enforced",
    rules: id === "merge" ? [rule("merge.gate", "merge", { min_effort: 3 }), rule("merge.other", "merge", null)] : [],
  })),
} as unknown as RulesFlow;

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.rulesFlow).mockResolvedValue(flow);
  vi.mocked(api.gitops).mockResolvedValue({ control: { state: "local", writable: true, message: "" } } as never);
  vi.mocked(api.config).mockResolvedValue({ hosted_mode: false } as never);
  vi.mocked(api.syncStatus).mockResolvedValue({ linked: false } as never);
  vi.mocked(api.me).mockResolvedValue({ id: "u1" } as never);
  vi.mocked(api.members).mockResolvedValue([{ user: { id: "u1" }, role: "owner" }] as never);
  vi.mocked(api.setRuleToggles).mockResolvedValue({} as never);
  vi.mocked(api.ruleProfiles).mockResolvedValue({
    project_id: "core", pack_loaded: true, pack_version: "0.4.0", order: ["standard"], applied: null,
    profiles: [{ id: "standard", title: "Standard", summary: "", version: "0.1.0",
      pins: [{ rule_id: "merge.gate", state: "on", params: { min_effort: 5 }, enforceable: true }] }],
  });
  vi.mocked(api.ruleProfileUpdates).mockResolvedValue({ project_id: "core", updates: [] });
  vi.mocked(api.ruleProposals).mockResolvedValue([]);
  vi.mocked(api.importRuns).mockResolvedValue([]);
  vi.mocked(api.ruleGuidance).mockResolvedValue([]);
  vi.mocked(api.events).mockResolvedValue({ results: [], total: 0 } as never);
  vi.mocked(api.counts).mockResolvedValue({ items: 2017 } as never);
});

function proposal(id: number, loosens = false): RuleProposal {
  return {
    id, project_id: "core", kind: "new_rule", rule_id: `custom.r${id}`, primitive: "p", draft: { stage: "Plan", title: `Rule ${id}` },
    params: {}, citations: [{ kind: "item", ref: "GRPH-5" }], proposer: "agent-7", proposer_kind: "agent",
    direction: loosens ? "loosen" : "tighten", loosens, status: "open", folded: false, created_at: "2026-01-01T00:00:00Z",
  };
}

describe("RulesView setup wizard", () => {
  it("Set up rules opens the wizard; Apply lands on the map with the changed rule highlighted", async () => {
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await user.click(await screen.findByTestId("rules-open-wizard"));
    expect(screen.getByTestId("rules-setup-wizard")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "4. Merge" }));
    await user.click(screen.getByRole("button", { name: "Set my own" }));
    await user.click(screen.getByRole("button", { name: "Increase min_effort" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    await user.type(screen.getByLabelText("Reason"), "first setup");
    await user.click(screen.getByTestId("rules-review-save"));
    await waitFor(() => expect(screen.queryByTestId("rules-setup-wizard")).toBeNull());
    expect(screen.getByTestId("rules-chip-merge.gate")).toHaveAttribute("data-changed", "true");
    expect(screen.getByTestId("rules-chip-merge.other")).not.toHaveAttribute("data-changed");
  });

  it("Quick configure applies a level and lands on the map with the changed rule highlighted", async () => {
    const user = userEvent.setup();
    vi.mocked(api.applyRuleProfile).mockResolvedValue({ project_id: "core", profile: "standard", applied: ["merge.gate"], excepted: [], skipped_locked: [] });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await user.click(await screen.findByTestId("rules-open-quick"));
    await user.click(await screen.findByTestId("rules-quick-choose-standard"));
    expect(screen.getByTestId("rules-quick-cell-change-merge.gate")).toBeInTheDocument();
    await user.click(screen.getByTestId("rules-quick-review"));
    await user.type(screen.getByLabelText("Reason"), "baseline");
    await user.click(screen.getByTestId("rules-review-save"));
    await waitFor(() => expect(screen.queryByTestId("rules-quick-configure")).toBeNull());
    expect(api.applyRuleProfile).toHaveBeenCalledWith("core", "standard", { reason: "applying Standard 0.1.0: baseline", except: [], skip_locked: false });
    expect(screen.getByTestId("rules-chip-merge.gate")).toHaveAttribute("data-changed", "true");
  });

  async function openDirtyWizard(user: ReturnType<typeof userEvent.setup>) {
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await user.click(await screen.findByTestId("rules-open-wizard"));
    await user.click(screen.getByRole("button", { name: "4. Merge" }));
    await user.click(screen.getByRole("button", { name: "Set my own" }));
    await user.click(screen.getByRole("button", { name: "Increase min_effort" }));
  }

  it("asks before Quick configure discards a changed answer: declining keeps the wizard, accepting opens Quick configure", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await openDirtyWizard(user);
    await user.click(screen.getByTestId("rules-open-quick"));
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("rules-setup-wizard")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set my own" })).toHaveAttribute("aria-pressed", "true");
    confirm.mockReturnValue(true);
    await user.click(screen.getByTestId("rules-open-quick"));
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(screen.queryByTestId("rules-setup-wizard")).toBeNull();
    expect(screen.getByTestId("rules-quick-configure")).toBeInTheDocument();
    confirm.mockRestore();
  });

  it("opens Quick configure without asking when no answer was changed", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await user.click(await screen.findByTestId("rules-open-wizard"));
    await user.click(screen.getByTestId("rules-open-quick"));
    expect(confirm).not.toHaveBeenCalled();
    expect(screen.getByTestId("rules-quick-configure")).toBeInTheDocument();
    confirm.mockRestore();
  });

  it("asks on browser Back with a changed answer: declining keeps the wizard, accepting leaves", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await openDirtyWizard(user);
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("rules-setup-wizard")).toBeInTheDocument();
    confirm.mockReturnValue(true);
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(confirm).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.queryByTestId("rules-setup-wizard")).toBeNull());
    confirm.mockRestore();
  });

  it("keeps the map at full height with 10 open proposals and a 10-finding run; they live in the Proposals window", async () => {
    const user = userEvent.setup();
    vi.mocked(api.ruleProposals).mockImplementation(async (_p, status) =>
      status === "dismissed" ? [] : Array.from({ length: 10 }, (_, i) => proposal(i + 1, i === 0)),
    );
    vi.mocked(api.importRuns).mockResolvedValue([{ id: 4, commit: "abc", created_by: "alex", created_at: null, unread: 0 }]);
    const run: ImportRunReport = {
      id: 4, project_id: "core", commit: "abc12345def", created_by: "alex", created_at: null, sources_read: [], sources_unread: [],
      findings: Array.from({ length: 10 }, (_, i) => ({
        id: i + 1, bucket: "proposed" as const, stage: "Plan", quote: `q${i}`, source: { path: "CODEOWNERS" }, label: null, text: null,
        proposal_id: null, guidance_id: null, proposal: null, ...(i === 9 ? { refused: "no citation" } : {}),
      })),
    };
    vi.mocked(api.importRun).mockResolvedValue(run);
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const btn = await screen.findByTestId("rules-open-proposals");
    await waitFor(() => expect(btn).toHaveTextContent("Proposals · 10"));
    const map = await screen.findByTestId("rules-map-area");
    expect(map).toHaveAttribute("data-map-pct", "100");
    expect(map).toHaveStyle({ height: "100%" });
    // Nothing of the report or the strip is mounted above the map, nor anywhere before opening.
    expect(screen.queryByTestId("import-report")).toBeNull();
    expect(screen.queryByTestId("proposals-strip")).toBeNull();
    await user.click(btn);
    const sheet = await screen.findByTestId("proposals-sheet");
    expect(await screen.findByTestId("import-report")).toBeInTheDocument();
    expect(sheet).toContainElement(screen.getByTestId("proposals-strip"));
    expect(sheet).toContainElement(screen.getByTestId("import-report"));
    expect(sheet.contains(map)).toBe(false);
    for (let el = map.previousElementSibling; el; el = el.previousElementSibling) {
      expect(el.querySelector('[data-testid="import-report"],[data-testid="proposals-strip"]')).toBeNull();
    }
    expect(screen.getByTestId("rules-map-area")).toHaveAttribute("data-map-pct", "100");
    // A loosening shows a disabled checkbox in the window (GRPH-2100).
    expect(await screen.findByLabelText("Select proposal 2")).toBeEnabled();
    expect(screen.getByLabelText("Select proposal 1")).toBeDisabled();
    expect(screen.getByLabelText("Select proposal 2")).toBeEnabled();
    expect(screen.queryByLabelText(/Adopt finding/)).toBeNull();
  });

  it("?proposals=open lands on the decision: the link an agent gives after it recommends a rule", async () => {
    vi.mocked(api.ruleProposals).mockImplementation(async (_p, status) => (status === "dismissed" ? [] : [proposal(1, true)]));
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/p/CORE/rules?proposals=open"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const sheet = await screen.findByTestId("proposals-sheet");
    expect(await within(sheet).findByTestId("proposal-1")).toBeInTheDocument();
  });

  it("opens to an empty state with Proposals · 0 when there are no proposals and no run", async () => {
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const btn = await screen.findByTestId("rules-open-proposals");
    expect(btn).toHaveTextContent("Proposals · 0");
    await user.click(btn);
    expect(await screen.findByTestId("proposals-empty")).toBeInTheDocument();
  });

  it("counts and lists open guidance with rule proposals; Adopt calls the guidance endpoint (GRPH-2137)", async () => {
    const user = userEvent.setup();
    let guidance: RuleGuidance[] = [{
      id: 3, project_id: "core", kind: "guidance", stage: "Build", label: "Read status from the ledger",
      text: "Read status from the ledger when you report it", citations: [{ kind: "item", ref: "GRPH-9" }],
      proposer: "agent-7", proposer_kind: "agent", status: "open", created_at: "2026-01-01T00:00:00Z",
    }];
    vi.mocked(api.ruleProposals).mockImplementation(async (_p, status) => (status === "dismissed" ? [] : [proposal(1)]));
    vi.mocked(api.ruleGuidance).mockImplementation(async (_p, status) => (status === "open" ? guidance.filter((g) => g.status === "open") : []));
    vi.mocked(api.decideRuleGuidance).mockImplementation(async (_p, id) => {
      guidance = guidance.map((g) => (g.id === id ? { ...g, status: "adopted" } : g));
      return guidance.find((g) => g.id === id)!;
    });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const btn = await screen.findByTestId("rules-open-proposals");
    await waitFor(() => expect(btn).toHaveTextContent("Proposals · 2"));
    await user.click(btn);
    const sheet = await screen.findByTestId("proposals-sheet");
    expect(await screen.findByTestId("proposal-1")).toBeInTheDocument();
    const row = await screen.findByTestId("guidance-proposal-3");
    expect(sheet).toContainElement(row);
    expect(within(row).getByTestId("guidance-chip")).toHaveTextContent("Guidance");
    expect(row).toHaveTextContent("Read status from the ledger when you report it");
    expect(row).toHaveTextContent("build");
    expect(row).toHaveTextContent("item GRPH-9");
    expect(screen.getByText("Proposals (2 open)")).toBeInTheDocument();
    await user.click(within(row).getByRole("button", { name: "Adopt" }));
    expect(api.decideRuleGuidance).toHaveBeenCalledWith("core", 3, "adopt");
    await waitFor(() => expect(screen.queryByTestId("guidance-proposal-3")).toBeNull());
    await waitFor(() => expect(btn).toHaveTextContent("Proposals · 1"));
  });
});

// GRPH-2146: the banner names the condition (unmeasured), not "new"; the title carries no tag.
describe("RulesView unmeasured banner and heading", () => {
  function show() {
    vi.mocked(api.rulesFlow).mockResolvedValue({ ...flow, model: null } as unknown as RulesFlow);
    return render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={["/rules"]}>
          <RulesView />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("a project with items and no contract reads UNMEASURED, not NEW PROJECT", async () => {
    show();
    const banner = await screen.findByTestId("rules-fresh-banner");
    await waitFor(() => expect(api.counts).toHaveBeenCalledWith("core"));
    await waitFor(() => expect(banner).toHaveTextContent("UNMEASURED"));
    expect(banner).not.toHaveTextContent("NEW PROJECT");
    expect(banner).toHaveTextContent("Your delivery contract is unmeasured");
  });

  it("says NEW PROJECT only when the project has no items", async () => {
    vi.mocked(api.counts).mockResolvedValue({ items: 0 } as never);
    show();
    const banner = await screen.findByTestId("rules-fresh-banner");
    await waitFor(() => expect(banner).toHaveTextContent("NEW PROJECT"));
  });

  it("the heading is Rules, with the tag only in the chip", async () => {
    show();
    expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(/^Rules$/);
    expect(screen.getByTestId("place-header-tag")).toHaveTextContent("CORE");
  });
});
