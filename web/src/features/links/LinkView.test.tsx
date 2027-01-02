import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LinkView } from "@/features/links/LinkView";
import { ProjectProvider } from "@/features/ProjectContext";
import type { LinkPage, LinkPageState } from "@/lib/api";
import type { Project } from "@/lib/types";

const base: Project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
};
const projectLinkPage = vi.fn();

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [base]),
    projectsIncludingArchived: vi.fn(async () => [base]),
    myMemberships: vi.fn(async () => []),
    config: vi.fn(async () => ({ hosted_mode: false })),
    projectLinkPage: (...a: unknown[]) => projectLinkPage(...a),
  },
}));

const turn = (id: number, side: "from" | "to", verb: string, text: string, reason = "") =>
  ({ id, round: id, side, verb, text, reason, at: null });
const clauses = [
  { id: 1, position: 1, text: "Pay in 30 days", state: "agreed" as const, accepted_by: ["from", "to"],
    turns: [turn(1, "from", "propose", "Pay in 30 days"), turn(2, "to", "accept", "", "Fair")] },
  { id: 2, position: 2, text: "Report weekly", state: "open" as const, accepted_by: ["from"],
    turns: [turn(3, "from", "propose", "Report weekly")] },
];

function page(state: LinkPageState, over: Partial<LinkPage> = {}): LinkPage {
  const withContract = !["waiting_for_owner", "linked_no_contract"].includes(state);
  const steps = [
    { key: "linked", label: "Linked", done: true, current: state === "waiting_for_owner" || state === "linked_no_contract" },
    ...(withContract ? [
      { key: "agree", label: "Agents agree", done: state === "ready_to_sign" || state === "in_force", current: !["ready_to_sign", "in_force"].includes(state) },
      { key: "sign", label: "You sign", done: state === "in_force", current: state === "ready_to_sign" },
      { key: "in_force", label: "In force", done: false, current: state === "in_force" },
    ] : []),
  ];
  return {
    link: { id: "l1", from_project_id: "core", to_project_id: "other" } as LinkPage["link"],
    state, now: `now: ${state}`,
    from_project: { id: "core", name: "Core", tag: "CORE", accent: "#c6f24e" },
    to_project: { id: "other", name: "Ledger", tag: "LEDG", accent: "#4fd6c4" },
    steps,
    asked: { forward_actions: ["read_prds"], back_actions: [], agree_contract: true },
    negotiation: withContract ? { id: "n1", state: "running", turn_side: "to", rounds: 3, send_back_note: "" } : null,
    agents: [
      { side: "from", project_id: "core", model: "claude-opus", machine: "", doing: "Waiting for its turn", its_turn: false },
      { side: "to", project_id: "other", model: "claude-opus", machine: "box1", doing: "Writing", its_turn: true },
    ],
    clauses: withContract ? clauses : [], clauses_agreed: withContract ? 1 : 0,
    signatures: [], not_running: null, contract: null, setup_machine: false,
    ...over,
  };
}

function renderPage(p: LinkPage) {
  projectLinkPage.mockResolvedValue(p);
  localStorage.setItem("gb_last_project_tag", "CORE");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/CORE/links/l1"]}>
        <ProjectProvider>
          <Routes>
            <Route path="/p/:tag/links/:linkId" element={<LinkView />} />
            <Route path="*" element={<p>elsewhere</p>} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => projectLinkPage.mockReset());
afterEach(() => cleanup());

describe("Link page (GRPH-3678)", () => {
  it("waiting: says what was asked for and offers Withdraw, with only Linked shown", async () => {
    renderPage(page("waiting_for_owner"));
    expect(await screen.findByTestId("link-waiting")).toHaveTextContent("Asked for");
    expect(screen.getByTestId("link-waiting")).toHaveTextContent("read prds");
    expect(screen.getByRole("button", { name: "Withdraw" })).toBeInTheDocument();
    expect(within(screen.getByTestId("link-steps")).getAllByRole("listitem")).toHaveLength(1);
  });

  it("nothing to agree yet", async () => {
    renderPage(page("nothing_to_agree", { clauses: [], negotiation: null }));
    expect(await screen.findByTestId("link-detail")).toHaveTextContent("Nothing to agree yet");
  });

  it("negotiating: four steps, the turn-holder blinks with dots, and a clause count", async () => {
    renderPage(page("negotiating"));
    expect(await screen.findByTestId("link-clauses-count")).toHaveTextContent("1 of 2 agreed");
    expect(within(screen.getByTestId("link-steps")).getAllByRole("listitem")).toHaveLength(4);
    expect(screen.getByTestId("link-step-agree")).toHaveAttribute("data-current", "true");
    expect(screen.getByTestId("link-agent-to")).toHaveAttribute("data-its-turn", "true");
    expect(screen.getAllByTestId("link-agent-dots")).toHaveLength(1);
    expect(screen.getByTestId("link-agent-doing-to")).toHaveTextContent("Writing");
    expect(screen.getByTestId("link-clause-state-1")).toHaveTextContent("Agreed");
    expect(screen.getByTestId("link-turn-2")).toHaveTextContent("Fair");
    expect(screen.getByTestId("link-close-note")).toHaveTextContent("You can close this page");
  });

  it("no machine: leads to Arbiter settings", async () => {
    renderPage(page("no_machine", { setup_machine: true }));
    const link = await screen.findByRole("link", { name: "Set up a machine" });
    expect(link).toHaveAttribute("href", "/settings/deployment/arbiter");
  });

  it("out of quota names the time", async () => {
    renderPage(page("out_of_quota", {
      not_running: { reason: "out_of_quota", text: "x", resume_at: "2027-01-03 10:00 UTC" } }));
    expect(await screen.findByTestId("link-detail")).toHaveTextContent("2027-01-03 10:00 UTC");
  });

  it("signed out says so", async () => {
    renderPage(page("signed_out", { now: "No agent is coming: signed out on box1" }));
    expect(await screen.findByTestId("link-now")).toHaveTextContent("signed out on box1");
  });

  it("ready to sign: the sign step is current", async () => {
    renderPage(page("ready_to_sign"));
    expect(await screen.findByTestId("link-step-sign")).toHaveAttribute("data-current", "true");
    expect(screen.getByTestId("link-step-agree")).toHaveTextContent("✓");
  });

  it("in force: the version and who signed", async () => {
    renderPage(page("in_force", {
      contract: { id: "c", version: 2, signed: true },
      signatures: [{ project_id: "core", signed_at: "x", by: "Ada" }, { project_id: "other", signed_at: "x", by: "Bo" }] }));
    expect(await screen.findByTestId("link-detail")).toHaveTextContent("Version 2 is in force. Signed by Ada (Core) and Bo (Ledger)");
  });

  it("linked without a contract shows only Linked and no clauses", async () => {
    renderPage(page("linked_no_contract"));
    expect(await screen.findByTestId("link-now")).toHaveTextContent("linked_no_contract");
    expect(within(screen.getByTestId("link-steps")).getAllByRole("listitem")).toHaveLength(1);
    expect(screen.queryByTestId("link-clauses")).toBeNull();
  });
});
