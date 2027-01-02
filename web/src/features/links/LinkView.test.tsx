import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
const myMemberships = vi.fn(async () => [] as { project_id: string; role: string }[]);
const projectLinks = vi.fn(async () => ({ results: [] as unknown[] }));
const putLinkActions = vi.fn(async () => ({}));
const answerLinkClause = vi.fn(async () => ({ settled: false, picks: [] as { user_id: string; user: string; chosen_side: "from" | "to" }[] }));
const linkNegotiation = vi.fn(async (): Promise<unknown> => { throw new Error("none"); });
const signLinkContract = vi.fn(async () => ({}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [base]),
    projectsIncludingArchived: vi.fn(async () => [base]),
    myMemberships: () => myMemberships(),
    projectLinks: () => projectLinks(),
    putLinkActions: (...a: unknown[]) => (putLinkActions as (...x: unknown[]) => unknown)(...a),
    answerLinkClause: (...a: unknown[]) => (answerLinkClause as (...x: unknown[]) => unknown)(...a),
    linkNegotiation: () => linkNegotiation(),
    signLinkContract: (...a: unknown[]) => (signLinkContract as (...x: unknown[]) => unknown)(...a),
    sendBackLinkContract: vi.fn(async () => ({})),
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

beforeEach(() => {
  projectLinkPage.mockReset();
  putLinkActions.mockClear();
  answerLinkClause.mockClear();
  answerLinkClause.mockImplementation(async () => ({ settled: false, picks: [] }));
  linkNegotiation.mockReset();
  linkNegotiation.mockImplementation(async () => { throw new Error("none"); });
  signLinkContract.mockReset();
  signLinkContract.mockImplementation(async () => ({}));
  myMemberships.mockImplementation(async () => []);
  projectLinks.mockImplementation(async () => ({ results: [] }));
});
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

const row = (action: string, on: boolean, can: boolean) => ({
  action, words: action, on, can_turn_on: can && !on, can_turn_off: can && on, held_off_by_rule: null });
const ACTIONS = ["read_prds", "read_tickets", "read_specs", "open_prds", "open_tickets", "wait_on_tickets", "edit_prds", "edit_tickets"];
const actionState = (on: string[], can: (a: string) => boolean) => ({
  forward: ACTIONS.map((a) => row(a, on.includes(a), can(a))),
  back: ACTIONS.map((a) => row(a, false, can(a))),
});

describe("Link page actions (GRPH-3679)", () => {
  it("turning an action off saves it; a switch the person may not change is disabled", async () => {
    myMemberships.mockImplementation(async () => [{ project_id: "core", role: "owner" }]);
    projectLinks.mockImplementation(async () => ({ results: [{ id: "l1", actions: actionState(
      ["read_prds", "read_tickets"], (a) => a !== "read_tickets") }] }));
    renderPage(page("in_force", { contract: { id: "c", version: 1, signed: true } }));
    const sec = await screen.findByTestId("link-actions-section");
    fireEvent.click(within(sec).getByText(/What agents can do/));
    await waitFor(() => expect(screen.getByTestId("link-actions-summary")).toHaveTextContent("2 of 16 on"));
    expect(screen.getByTestId("switch-read_tickets-forward")).toBeDisabled();
    fireEvent.click(screen.getByTestId("switch-read_prds-forward"));
    await waitFor(() => expect(putLinkActions).toHaveBeenCalledWith("l1", "forward", ["read_tickets"]));
  });

  it("a person who owns neither project sees no buttons", async () => {
    renderPage(page("ready_to_sign"));
    expect(await screen.findByTestId("link-read-only")).toHaveTextContent("An owner");
    expect(screen.queryByRole("button", { name: /Sign version|Send back|Choose/ })).toBeNull();
  });

  it("the agents' question is answered from the page", async () => {
    myMemberships.mockImplementation(async () => [{ project_id: "core", role: "owner" }, { project_id: "other", role: "owner" }]);
    const c = { id: 2, position: 2, text: "Report weekly", state: "needs_person" as const, accepted_by: [],
      turns: [turn(3, "from", "propose", "Report weekly", "visibility"), turn(4, "to", "counter", "Report monthly")] };
    renderPage(page("needs_person", { clauses: [c] }));
    fireEvent.click(await screen.findByRole("button", { name: "Choose LEDG's" }));
    await waitFor(() => expect(answerLinkClause).toHaveBeenCalledWith("l1", { clause_id: 2, option: "to" }));
    expect(screen.getByTestId("question-card-to")).toHaveTextContent("Report monthly");
    fireEvent.change(screen.getByLabelText("Or tell both agents what to do"), { target: { value: "Fortnightly" } });
    fireEvent.click(screen.getByRole("button", { name: "Send to both" }));
    await waitFor(() => expect(answerLinkClause).toHaveBeenCalledWith("l1", { clause_id: 2, text: "Fortnightly" }));
  });

  it("names who chose a position from the answer's picks", async () => {
    myMemberships.mockImplementation(async () => [{ project_id: "core", role: "owner" }]);
    answerLinkClause.mockImplementation(async () => ({
      settled: false, picks: [{ user_id: "u1", user: "Ana", chosen_side: "from" as const }],
    }));
    const c = { id: 2, position: 2, text: "Report weekly", state: "needs_person" as const, accepted_by: [],
      turns: [turn(3, "from", "propose", "Report weekly", "visibility"), turn(4, "to", "counter", "Report monthly")] };
    renderPage(page("needs_person", { clauses: [c] }));
    fireEvent.click(await screen.findByRole("button", { name: "Choose CORE's" }));
    expect(await screen.findByTestId("question-chosen-from")).toHaveTextContent("Chosen by Ana");
  });

  it("shows the missing action switch, or who can turn it on", async () => {
    myMemberships.mockImplementation(async () => [{ project_id: "core", role: "owner" }]);
    projectLinks.mockImplementation(async () => ({ results: [{ id: "l1", actions: actionState(
      ["read_prds"], () => true), forward_actions: ["read_prds"], back_actions: [] }] }));
    const c = { id: 2, position: 2, text: "Open a ticket", state: "needs_person" as const, accepted_by: [],
      needed_action: "open_tickets",
      turns: [turn(3, "from", "propose", "Open a ticket"), turn(4, "to", "refuse", "", "needs open tickets")] };
    renderPage(page("needs_person", { clauses: [c], link: { id: "l1", from_project_id: "core", to_project_id: "other",
      forward_actions: ["read_prds"], back_actions: [] } as unknown as LinkPage["link"] }));
    expect(await screen.findByTestId("question-missing-action")).toHaveTextContent("Open tickets");
    const turnOn = await screen.findByRole("button", { name: "Turn on Open tickets" });
    await waitFor(() => expect(turnOn).not.toBeDisabled());
    fireEvent.click(turnOn);
    await waitFor(() => expect(putLinkActions).toHaveBeenCalled());
  });

  it("still shows the clauses when the links list has no results", async () => {
    projectLinks.mockImplementation(async () => [{ id: "core" }] as unknown as { results: unknown[] });
    renderPage(page("negotiating"));
    await waitFor(() => expect(projectLinks).toHaveBeenCalled());
    expect(await screen.findByTestId("link-actions-section")).toBeInTheDocument();
    expect(screen.getByTestId("link-clauses")).toBeVisible();
    expect(screen.getByTestId("link-agent-dots")).toBeVisible();
  });

  it("signs the next version, and a refused sign shows the new text and the change", async () => {
    myMemberships.mockImplementation(async () => [{ project_id: "core", role: "owner" }]);
    const first = { id: "n1", link_id: "l1", state: "ready_to_sign", send_back_note: "",
      clauses: [{ id: 1, position: 1, text: "Pay in 30 days", state: "agreed" }],
      contract_hash: "h1", signatures: [], needs_signature_from: ["core", "other"], changed_since_signed: [] };
    const next = { ...first, contract_hash: "h2",
      clauses: [{ id: 1, position: 1, text: "Pay in 45 days", state: "agreed" }] };
    linkNegotiation.mockImplementation(async () => first);
    signLinkContract.mockImplementation(async () => {
      linkNegotiation.mockImplementation(async () => next);
      throw new Error("the contract changed since you were shown it; read it again");
    });
    renderPage(page("ready_to_sign", { contract: { id: "c", version: 3, signed: true } }));
    fireEvent.click(await screen.findByRole("button", { name: "Sign version 4" }));
    expect(await screen.findByTestId("signing-refused")).toHaveTextContent("changed");
    expect(screen.getByTestId("signing-text")).toHaveTextContent("Pay in 45 days");
    expect(screen.getByTestId("signing-refused-changes")).toHaveTextContent("Pay in 30 days");
  });
});
