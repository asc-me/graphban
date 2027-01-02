import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { actionsFor, stateWord } from "@/features/triage/actions";
import { TriageDetail } from "@/features/triage/TriageDetail";
import { TriageView } from "@/features/triage/TriageView";
import type { Project, TriageAnsweredRow, TriageFeed, TriageFeedRow, TriagePrdLinkRow, TriageProjectLinkRow } from "@/lib/types";

/**
 * GRPH-1148. The assertions that matter are the ways this screen can lie: "Triage clear"
 * while loading or while a source failed, and an action key firing while the user types.
 */
const core: Project = {
  id: "prj_core", name: "Core", tag: "CORE", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "", memory_auto_reject: true,
  memory_write_mode: "review", memory_llm_judge: false, agent_adjudication: false,
  allow_self_review: false,
};

const blocker: TriageFeedRow = {
  id: "GRPH-905", kind: "blocker", title: "Decider falls back silently", age_seconds: 7200,
  paths: ["server/decider.py"], owner: "worker-3", blocked_seconds: 7200, reason: "Needs the key API",
  waiting_on: { id: "GRPH-898", title: "Credentials panel", status: "in_progress" },
  view: "waiting", rank_reason: "waiting on other work",
  next_step: "Waiting on GRPH-898", issue: "Needs the key API", work: "not_filed",
  prd: null, holds_up: [], outpost: "No agent has worked on this", agent: null,
};
const bug: TriageFeedRow = {
  id: "CORE-R1", kind: "bug", title: "Crash on empty project", age_seconds: 3600, paths: [],
  by: "dana", votes: 3, source: "Public form", body: "It crashed.", duplicate: null,
  suggested_prd: { id: "PRD-46", score: 0.62 },
  view: "needs_you", group: "other", rank_reason: "needs triage",
  next_step: "You accept or decline this request", issue: "It crashed.", work: "not_filed",
  prd: null, holds_up: [], outpost: "No agent has worked on this", agent: null,
};
const feature: TriageFeedRow = {
  id: "CORE-R9", kind: "feature", title: "Dark mode", age_seconds: 3600, paths: [],
  by: "dana", votes: 1, source: "Public form", body: "", duplicate: null,
  suggested_prd: { id: "PRD-46", score: 0.62 },
  view: "needs_you", group: "other", rank_reason: "needs triage",
  next_step: "You accept or decline this request", issue: "Not recorded", work: "not_filed",
  prd: null, holds_up: [], outpost: "No agent has worked on this", agent: null,
};
const dupBug: TriageFeedRow = {
  id: "CORE-R2", kind: "bug", title: "Sidebar collapses on resize", age_seconds: 1800, paths: [],
  by: "sam", votes: 5, source: "In-app widget", body: "",
  duplicate: { id: "CORE-R7", title: "Sidebar collapse bug", score: 0.86, status: "new" },
  view: "needs_you", group: "other", rank_reason: "needs triage",
  next_step: "You accept or decline this request", issue: "Not recorded", work: "not_filed",
  prd: null, holds_up: [], outpost: "No agent has worked on this", agent: null,
};
const collisionBlocked: TriageFeedRow = {
  id: "col:abc", kind: "collision", title: "2 items touch the same code", age_seconds: 600,
  paths: ["a.py"], risk: "blocked", predicted: false,
  recommendation: "the overlap is already held, so a second claim would be refused rather than queued",
  members: [
    { id: "GRPH-1", title: "One", owner: "w1", status: "in_progress" },
    { id: "GRPH-2", title: "Two", owner: null, status: "next" },
  ],
  view: "needs_you", group: "other", rank_reason: "needs a decision on the overlap",
  next_step: "You decide how these run", issue: "2 items touch the same code", work: "not_filed",
  prd: null, holds_up: [], outpost: "No agent has worked on this", agent: null,
};
const collisionSerialize: TriageFeedRow = {
  ...collisionBlocked,
  id: "col:def",
  risk: "serialize",
  recommendation: "Running them together is what produces the conflict this check exists to predict.",
  members: [
    { id: "GRPH-3", title: "Three", owner: null, status: "next" },
    { id: "GRPH-4", title: "Four", owner: null, status: "next" },
  ],
};

const feed = (rows: TriageFeedRow[], failed: string[] = []): TriageFeed => ({
  rows,
  counts: {
    needs_you: rows.filter((r) => r.view === "needs_you").length,
    waiting: rows.filter((r) => r.view === "waiting").length,
    no_reason: rows.filter((r) => r.view === "no_reason").length,
    all: rows.filter((r) => r.view !== "receipt").length,
  },
  failed_sources: failed,
});

const m = vi.hoisted(() => ({
  projectTriage: vi.fn(),
  line: vi.fn(async (): Promise<{ id: string; title: string } | null> => ({ id: "line1", title: "Maintenance" })),
  createLine: vi.fn(async () => ({ id: "line1", title: "Maintenance" })),
  acceptRequestTo: vi.fn(async () => ({ item: { id: "CORE-9" }, action_id: "act1" })),
  undoRequestAction: vi.fn(async () => ({})),
  mergeRequest: vi.fn(async () => ({ action_id: "act2" })),
  blockerAction: vi.fn(async () => ({})),
  undoBlocker: vi.fn(async () => ({})),
  answerBlocker: vi.fn(async () => ({})),
  answerBlockerText: vi.fn(async () => ({})),
  acceptRuling: vi.fn(async () => ({})),
  decideCollision: vi.fn(async () => ({ id: 7 })),
  undoCollisionDecision: vi.fn(async () => ({})),
  acceptPrdLink: vi.fn(async () => ({ status: "accepted" })),
  declinePrdLink: vi.fn(async () => ({ status: "declined" })),
  answerProjectLink: vi.fn(async () => ({ consent: "live" })),
  answerLinkClause: vi.fn(async () => ({ settled: false, picks: [] as { user_id: string; user: string; chosen_side: "from" | "to" }[] })),
  myMemberships: vi.fn(async () => [] as { project_id: string; role: string }[]),
  projectLinks: vi.fn(async () => ({ results: [] as unknown[] })),
  putLinkActions: vi.fn(async () => ({})),
  requestComments: vi.fn(),
  createRequestComment: vi.fn(async () => ({ id: "rcom_new", body: "", visibility: "public", created_at: "" })),
  me: vi.fn(async () => ({ id: "u1", name: "Alex Smith", handle: "alex", email: "", avatar: "", initials: "AS" })),
  arbiter: vi.fn(),
  setArbiter: vi.fn(),
  setArbiterMode: vi.fn(),
  setArbiterStandards: vi.fn(),
  rulingsSummary: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: { projects: vi.fn(async () => [core]), ...m },
  // The real helper: it reads `rule_id` from a refused request's JSON body.
  refusalRule: (e: unknown) => {
    try { return (JSON.parse(e instanceof Error ? e.message : "") as { rule_id?: string }).rule_id ?? null; }
    catch { return null; }
  },
}));

function renderTriage(path = "/p/CORE/triage") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ProjectProvider>
          <TriageView />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const selected = () => document.querySelector('[role="option"][aria-selected="true"]');

/** The page opens on Needs you (GRPH-3344); receipts and waiting rows are under All. */
async function openAll() {
  await userEvent.setup().keyboard("4");
}

/** The queue's rows only: the filter selects' <option>s share the role, so scope to the listbox. */
const queueOptions = () => {
  const list = screen.queryByRole("listbox");
  return list ? within(list).queryAllByRole("option") : [];
};

beforeEach(() => {
  vi.clearAllMocks();
  m.projectTriage.mockResolvedValue(feed([blocker, bug, dupBug, collisionBlocked]));
  m.requestComments.mockResolvedValue([]);
  m.line.mockResolvedValue({ id: "line1", title: "Maintenance" });
  m.arbiter.mockResolvedValue(arbiterState({ can_change: false }));
});

const openSettings = async () => { await userEvent.click(await screen.findByRole("button", { name: /Arbiter settings/ })); };
const arbiterState = (over: Record<string, unknown> = {}) => ({
  project_id: "prj_core", on: false, can_change: true, max_tries: 2, wanted: [], ...over,
});

describe("Arbiter switch (GRPH-3110)", () => {
  it("is off by default and an owner or admin sets it: Follow server, On or Off", async () => {
    m.arbiter.mockResolvedValue(arbiterState({ mode: "follow" }));
    m.setArbiterMode.mockResolvedValue(arbiterState({ on: true, mode: "on" }));
    renderTriage();
    await openSettings();
    const group = await screen.findByRole("group", { name: /Arbiter recommends answers/ });
    expect(within(group).getByTestId("arbiter-now")).toHaveTextContent("off");
    expect(within(group).getByRole("button", { name: "Follow server" })).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(within(group).getByRole("button", { name: "On" }));
    await waitFor(() => expect(m.setArbiterMode).toHaveBeenCalledWith("prj_core", "on"));
    await waitFor(() => expect(within(group).getByRole("button", { name: "On" })).toHaveAttribute("aria-pressed", "true"));
    expect(within(group).getByTestId("arbiter-now")).toHaveTextContent("on");
  });

  it("is not shown to a member who cannot change it", async () => {
    m.arbiter.mockResolvedValue(arbiterState({ can_change: false, on: true }));
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "span" });
    await waitFor(() => expect(m.arbiter).toHaveBeenCalled());
    await openSettings();
    expect(screen.queryByTestId("arbiter-switch")).toBeNull();
  });

  it("says why when the server refuses the change", async () => {
    m.arbiter.mockResolvedValue(arbiterState());
    m.setArbiterMode.mockRejectedValue(new Error("turning the arbiter on or off requires the project owner or an admin"));
    renderTriage();
    await openSettings();
    const group = await screen.findByRole("group", { name: /Arbiter recommends answers/ });
    await userEvent.click(within(group).getByRole("button", { name: "On" }));
    expect(await screen.findByText(/requires the project owner or an admin/)).toBeInTheDocument();
  });
});

const outcomes = (over: Record<string, unknown> = {}) => ({
  accepted: 0, answered_differently: 0, passed_on: 0, agreement: null, ...over,
});
const kindRow = (kind: string, over: Record<string, unknown> = {}) => ({
  kind, recommendations: 0, declined: 0, open: 0, out_of_date: 0, not_recorded: 0, middle_seconds: null,
  ...outcomes(), answer_first: outcomes(), ...over,
});

describe("Look up industry standards switch (GRPH-3200)", () => {
  it("is off by default, separate from the arbiter switch, and an owner or admin turns it on", async () => {
    m.arbiter.mockResolvedValue(arbiterState());
    m.setArbiterStandards.mockResolvedValue(arbiterState({ standards: true }));
    renderTriage();
    await openSettings();
    const sw = await screen.findByRole("switch", { name: "Look up industry standards" });
    expect(sw).toHaveAttribute("aria-checked", "false");
    expect(sw).toHaveTextContent("Look up industry standards: off");
    await userEvent.click(sw);
    await waitFor(() => expect(m.setArbiterStandards).toHaveBeenCalledWith("prj_core", true));
    await waitFor(() => expect(sw).toHaveAttribute("aria-checked", "true"));
    expect(m.setArbiterMode).not.toHaveBeenCalled();
  });

  it("is not shown to a member who cannot change it, and says why a change is refused", async () => {
    m.arbiter.mockResolvedValue(arbiterState({ can_change: false, standards: true }));
    const view = renderTriage();
    await waitFor(() => expect(m.arbiter).toHaveBeenCalled());
    await openSettings();
    expect(screen.queryByTestId("arbiter-standards-switch")).toBeNull();
    view.unmount();
    m.arbiter.mockResolvedValue(arbiterState());
    m.setArbiterStandards.mockRejectedValue(new Error("turning the arbiter on or off requires the project owner or an admin"));
    renderTriage();
    await openSettings();
    await userEvent.click(await screen.findByRole("switch", { name: "Look up industry standards" }));
    expect(await screen.findByText(/requires the project owner or an admin/)).toBeInTheDocument();
  });
});

describe("Agreement numbers (GRPH-3112)", () => {
  it("shows each kind's counts and shares, says a kind has none, and that the numbers decide nothing", async () => {
    m.rulingsSummary.mockResolvedValue({
      project_id: "prj_core",
      decides_nothing: "These numbers do not let the arbiter decide anything: it only recommends.",
      kinds: [
        kindRow("release", {
          recommendations: 6, accepted: 3, answered_differently: 1, passed_on: 1, declined: 2, open: 1,
          out_of_date: 1, agreement: 0.75, middle_seconds: 720,
          answer_first: outcomes({ accepted: 1, answered_differently: 1, agreement: 0.5 }),
          searched: outcomes({ accepted: 2, agreement: 1 }),
          not_searched: outcomes({ accepted: 1, answered_differently: 1, passed_on: 1, agreement: 0.5 }),
        }),
        kindRow("scope", { recommendations: 1, passed_on: 1, middle_seconds: 30 }),
        kindRow("priority"),
      ],
    });
    renderTriage();
    await openSettings();
    const toggle = await screen.findByRole("button", { name: /Agreement numbers/ });
    expect(m.rulingsSummary).not.toHaveBeenCalled();
    await userEvent.click(toggle);
    expect(await screen.findByTestId("rulings-decides-nothing")).toHaveTextContent(/do not let the arbiter decide anything/);
    expect(m.rulingsSummary).toHaveBeenCalledWith("prj_core");
    const release = screen.getByTestId("rulings-kind-release");
    expect(release).toHaveTextContent("75% of 4");
    expect(release).toHaveTextContent("+1 out of date");
    expect(release).toHaveTextContent("12 min");
    expect(screen.getByTestId("rulings-answer-first-release")).toHaveTextContent("50% of 2");
    // passed on alone: nothing to compare, no percentage
    const scope = screen.getByTestId("rulings-kind-scope");
    expect(scope).toHaveTextContent("No answers to compare");
    expect(scope).not.toHaveTextContent("%");
    // GRPH-3200: searched and not searched read separately; an older server shows a dash.
    const split = screen.getByTestId("rulings-searched-release");
    expect(split).toHaveTextContent(/searched\s*100% of 2/);
    expect(split).toHaveTextContent(/not searched\s*50% of 2/);
    expect(screen.getByTestId("rulings-searched-scope")).toHaveTextContent("—");
    const none = screen.getByTestId("rulings-kind-priority");
    expect(none).toHaveTextContent("No recommendations yet");
    expect(none).not.toHaveTextContent("%");
  });
});

describe("Triage inbox", () => {
  it("an alert link (?item=KEY) opens on that row, not the first (GRPH-1527)", async () => {
    renderTriage("/p/CORE/triage?item=CORE-R1");
    await screen.findByText("Decider falls back silently", { selector: "span" });
    expect(selected()).toHaveTextContent("Crash on empty project");
  });

  it("a hand-off nobody could be alerted about says so on the row (GRPH-1527)", async () => {
    m.projectTriage.mockResolvedValue(feed([{ ...blocker, question_state: "response_needed", nobody_alerted: true, view: "needs_you", group: "questions" }]));
    renderTriage();
    expect(await screen.findByTestId("nobody-alerted")).toHaveTextContent(/Nobody could be alerted/);
  });

  it("opens on Needs you, oldest first, with the first row selected and counts on the views", async () => {
    renderTriage();
    // Needs you: the bug (3600s), the dup bug (1800s), the collision (600s) — oldest first.
    // The written-reason blocker is Waiting on other work, not here.
    expect(await screen.findByText("Crash on empty project", { selector: "span" })).toBeInTheDocument();
    expect(selected()).toHaveTextContent("Crash on empty project");
    expect(screen.queryByText("Decider falls back silently", { selector: "[role=option] span" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Needs you\s*3/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: /Waiting on other work\s*1/ })).toBeInTheDocument();
    expect(queueOptions()).toHaveLength(3);
  });

  it("moves with J/K and switches views with 1–4", async () => {
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const user = userEvent.setup();
    await user.keyboard("j");
    expect(selected()).toHaveTextContent("Sidebar collapses on resize");
    await user.keyboard("k");
    expect(selected()).toHaveTextContent("Crash on empty project");
    await user.keyboard("2"); // Waiting on other work: the written-reason blocker
    expect(queueOptions()).toHaveLength(1);
    expect(selected()).toHaveTextContent("Decider falls back silently");
    await user.keyboard("3"); // No reason recorded: none here
    expect(screen.getByText("No blocked ticket is without a recorded reason.")).toBeInTheDocument();
    await user.keyboard("4"); // All
    expect(queueOptions()).toHaveLength(4);
  });

  it("runs an action on its letter and on ↵ for the primary, then selects the next row", async () => {
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const user = userEvent.setup();
    await user.keyboard("2"); // the blocker is Waiting on other work
    await user.keyboard("{Enter}"); // blocker primary: Mark unblocked
    await waitFor(() => expect(m.blockerAction).toHaveBeenCalledWith("GRPH-905", "unblock"));
    await waitFor(() => expect(queueOptions()).toHaveLength(0));
    await user.keyboard("1"); // back to Needs you
    await waitFor(() => expect(selected()).toHaveTextContent("Crash on empty project"));
    await waitFor(() => expect(m.line).toHaveBeenCalled());
    await user.keyboard("n"); // Accept to Next
    await waitFor(() => expect(m.acceptRequestTo).toHaveBeenCalledWith("CORE-R1", "next"));
    expect(await screen.findByText(/Accepted → Next as CORE-9 on Maintenance line/)).toBeInTheDocument();
    expect(screen.getByText(/needs an acceptance clause and a touchpoint before a drain can claim it/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open CORE-9" })).toBeInTheDocument();
  });

  it("a bug's pane offers no PRD; a feature's still names its fit (GRPH-1700)", async () => {
    m.projectTriage.mockResolvedValue(feed([bug, feature]));
    renderTriage();
    await screen.findByRole("heading", { name: "Crash on empty project" });
    expect(screen.queryByText(/will link on accept/)).not.toBeInTheDocument();
    await userEvent.setup().keyboard("j");
    await screen.findByRole("heading", { name: "Dark mode" });
    expect(screen.getByText(/will link on accept/)).toBeInTheDocument();
  });

  it("a feature request's accept still links its suggested PRD (GRPH-1700)", async () => {
    m.projectTriage.mockResolvedValue(feed([feature]));
    renderTriage();
    await screen.findByRole("heading", { name: "Dark mode" });
    const user = userEvent.setup();
    await user.keyboard("n");
    await waitFor(() => expect(m.acceptRequestTo).toHaveBeenCalledWith("CORE-R9", "next", "PRD-46"));
    expect(await screen.findByText(/Accepted → Next as CORE-9 · linked PRD-46/)).toBeInTheDocument();
  });

  it("with no line a bug offers Create the maintenance line instead of accept, and stays new (GRPH-1700)", async () => {
    m.line.mockResolvedValue(null);
    m.projectTriage.mockResolvedValue(feed([bug]));
    renderTriage();
    const create = await screen.findByRole("button", { name: /Create the maintenance line/ });
    expect(screen.queryByRole("button", { name: /Accept to/ })).not.toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(create);
    await waitFor(() => expect(m.createLine).toHaveBeenCalledWith("prj_core"));
    expect(m.acceptRequestTo).not.toHaveBeenCalled();
    expect(await screen.findByTestId("triage-notice")).toHaveTextContent(/still new/);
    expect(selected()).toHaveTextContent("Crash on empty project");
  });

  it("the create-the-line notice clears when the selection moves (GRPH-1700)", async () => {
    m.line.mockResolvedValue(null);
    m.projectTriage.mockResolvedValue(feed([bug, dupBug]));
    renderTriage();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /Create the maintenance line/ }));
    await screen.findByTestId("triage-notice");
    await user.keyboard("j");
    await waitFor(() => expect(selected()).toHaveTextContent("Sidebar collapses on resize"));
    expect(screen.queryByTestId("triage-notice")).not.toBeInTheDocument();
  });

  it("a failed line read still offers accept on a bug; the server decides (GRPH-1700)", async () => {
    m.line.mockRejectedValue(new Error("boom"));
    m.projectTriage.mockResolvedValue(feed([bug]));
    renderTriage();
    await screen.findByRole("heading", { name: "Crash on empty project" });
    const accept = await screen.findByRole("button", { name: /Accept to Next/ });
    expect(screen.queryByRole("button", { name: /Create the maintenance line/ })).not.toBeInTheDocument();
    await userEvent.setup().click(accept);
    await waitFor(() => expect(m.acceptRequestTo).toHaveBeenCalledWith("CORE-R1", "next"));
    expect(await screen.findByText(/as CORE-9 on the maintenance line/)).toBeInTheDocument();
  });

  it("answers a decision's third option on its own letter", async () => {
    const decide: TriageFeedRow = {
      ...blocker, id: "GRPH-906", view: "needs_you", group: "questions", question_state: "response_needed",
      decision: { question: "Which store?", options: ["Postgres", "SQLite", "Both", "Neither"] },
    };
    m.projectTriage.mockResolvedValue(feed([decide, bug]));
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    // Option keys are A B D F G H — C is the comment box, so the third option is D.
    const user = userEvent.setup();
    await user.keyboard("c");
    expect(m.answerBlocker).not.toHaveBeenCalled();
    await user.keyboard("{Escape}"); // leave the answer box that C opened
    await user.keyboard("d");
    await waitFor(() => expect(m.answerBlocker).toHaveBeenCalledWith("GRPH-906", "Both", undefined));
  });

  it("after a person answers, the Processed line names the person and the restart command", async () => {
    const decide: TriageFeedRow = {
      ...blocker, id: "GRPH-906", view: "needs_you", group: "questions", question_state: "response_needed",
      decision: { question: "Which store?", options: ["Postgres", "SQLite", "Both", "Neither"] },
    };
    m.projectTriage.mockResolvedValue(feed([decide, bug]));
    // A click in Triage is always a person's answer: no source, no quote.
    m.answerBlocker.mockResolvedValueOnce({
      answered_by: "answered by alex",
      quote: null,
      drain: {
        status: "not_live", prd: "GRPH-P75", message: "No drain is running for GRPH-P75.",
        command: "gban fleet until --prd GRPH-P75",
      },
    });
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const user = userEvent.setup();
    await user.keyboard("d");
    await screen.findByText(/No drain is running for GRPH-P75/);
    expect(screen.getByText(/answered by alex/)).toBeInTheDocument();
    expect(screen.getByText("$ gban fleet until --prd GRPH-P75")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
  });

  const answered = (over: Partial<TriageAnsweredRow> = {}): TriageAnsweredRow => ({
    id: "GRPH-907", kind: "answered", title: "which store?", age_seconds: 120, paths: [],
    question: "Which store?", answer: "redis",
    by: { agent: "GRPH-A7", user: null }, source: { kind: "session", ref: null },
    quote: "the user said redis", answered_by: "answered from session by GRPH-A7",
    drain: {
      status: "not_live", prd: "GRPH-P75", message: "No drain is running for GRPH-P75.",
      command: "gban fleet until --prd GRPH-P75",
    },
    view: "receipt", rank_reason: "answered", next_step: "Answered",
    ...over,
  });

  it("answering a question opened from an alert keeps the answered card selected (GRPH-1655)", async () => {
    const ask: TriageFeedRow = {
      ...blocker, id: "GRPH-906", blocks: { id: "CORE-3", title: "Ticket three" },
      view: "needs_you", group: "blocks", question_state: "response_needed",
      decision: { question: "Which store?", options: ["Postgres", "SQLite"] },
    };
    m.projectTriage.mockResolvedValueOnce(feed([ask, bug]));
    m.projectTriage.mockResolvedValue(feed([answered({
      id: "GRPH-906", blocks: { id: "CORE-3", title: "Ticket three" },
    }), bug]));
    m.answerBlocker.mockResolvedValueOnce({});
    renderTriage("/p/CORE/triage?item=CORE-3");
    await waitFor(() => expect(selected()).toHaveTextContent("blocks CORE-3"));
    const user = userEvent.setup();
    await user.keyboard("a");
    await screen.findByTestId("answered-by");
    expect(screen.getByText(/No drain is running for GRPH-P75/)).toBeInTheDocument();
    expect(selected()).toHaveTextContent("which store?");
  });

  it("an own-words answer to a question opened from an alert keeps the answered card selected (GRPH-1655)", async () => {
    const ask: TriageFeedRow = {
      ...blocker, id: "GRPH-906", blocks: { id: "CORE-3", title: "Ticket three" },
      view: "needs_you", group: "blocks", question_state: "response_needed",
      decision: { question: "Which store?", options: [] },
    };
    m.projectTriage.mockResolvedValueOnce(feed([ask, bug]));
    m.projectTriage.mockResolvedValue(feed([answered({
      id: "GRPH-906", blocks: { id: "CORE-3", title: "Ticket three" },
    }), bug]));
    m.answerBlockerText.mockResolvedValueOnce({});
    renderTriage("/p/CORE/triage?item=CORE-3");
    const box = await screen.findByPlaceholderText(/The agent asked an open question/);
    await userEvent.setup().type(box, "use redis{Enter}");
    await waitFor(() => expect(m.answerBlockerText).toHaveBeenCalledWith("GRPH-906", "use redis", undefined));
    await screen.findByTestId("answered-by");
    expect(selected()).toHaveTextContent("which store?");
  });

  it("a ticket key from an alert resolves to its answered row too (GRPH-1655)", async () => {
    m.projectTriage.mockResolvedValue(feed([bug, answered({
      id: "GRPH-906", blocks: { id: "CORE-3", title: "Ticket three" },
    })]));
    renderTriage("/p/CORE/triage?item=CORE-3");
    await screen.findByTestId("answered-by");
    expect(selected()).toHaveTextContent("which store?");
  });

  it("an agent's answered row shows BY AN AGENT, its source line, quote and the restart command", async () => {
    m.projectTriage.mockResolvedValue(feed([answered()]));
    renderTriage();
    await openAll();
    const by = await screen.findByTestId("answered-by");
    expect(by).toHaveTextContent("BY AN AGENT");
    expect(screen.getByTestId("answered-source")).toHaveTextContent("answered from this session by GRPH-A7");
    expect(screen.getByTestId("agent-quote")).toHaveTextContent("THE QUOTE IT USED");
    expect(screen.getByTestId("agent-quote")).toHaveTextContent("the user said redis");
    expect(screen.getByTestId("agent-quote")).toHaveTextContent("Does the quote support this answer?");
    expect(screen.getByTestId("drain-note")).toHaveTextContent("No drain is running for GRPH-P75.");
    expect(screen.getByText("$ gban fleet until --prd GRPH-P75")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
    expect(screen.getByText("Leaves Triage 24h after the answer.")).toBeInTheDocument();
    // Nothing to act on: the row carries no action buttons.
    expect(screen.queryByRole("toolbar", { name: "Actions" })).not.toBeInTheDocument();
  });

  it("an agent answer with an empty quote is still an agent's, with the no-quote note", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({
      quote: "", source: { kind: "prd", ref: "GRPH-P75" }, answered_by: "answered by GRPH-A7",
    })]));
    renderTriage();
    await openAll();
    expect(await screen.findByTestId("answered-by")).toHaveTextContent("BY AN AGENT");
    expect(screen.getByTestId("agent-quote")).toHaveTextContent(
      "No quote given. Check the source (GRPH-P75) before relying on this. If it's wrong, tell the PRD owner.");
    expect(screen.queryByText("THE QUOTE IT USED")).not.toBeInTheDocument();
  });

  // Each ref opens the view App.tsx mounts for it: the PRD editor (`prds/:id`), the
  // published lesson for a memory shard (`lessons/:id`), and Tracker with the item
  // selected through the palette's `select` param.
  it.each([
    ["prd", "GRPH-P75", "answered from PRD GRPH-P75 by GRPH-A7", "/p/CORE/prds/GRPH-P75"],
    ["memory", "M-12", "answered from memory M-12 by GRPH-A7", "/p/CORE/lessons/M-12"],
    ["decision", "GRPH-44", "answered from GRPH-44's decision by GRPH-A7", "/p/CORE/tracker?select=GRPH-44"],
  ])("a %s source renders its line and links the ref", async (kind, ref, line, href) => {
    m.projectTriage.mockResolvedValue(feed([answered({ source: { kind, ref } })]));
    renderTriage();
    await openAll();
    expect(await screen.findByTestId("answered-source")).toHaveTextContent(line);
    expect(screen.getByRole("link", { name: ref })).toHaveAttribute("href", href);
  });

  it("on a flat (self-host) path the source link has no project prefix", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({ source: { kind: "decision", ref: "GRPH-44" } })]));
    renderTriage("/triage");
    await openAll();
    await screen.findByTestId("answered-source");
    expect(screen.getByRole("link", { name: "GRPH-44" })).toHaveAttribute("href", "/tracker?select=GRPH-44");
  });

  it("an agent answer's list meta line reads 'answered by <agent> (agent)' in purple", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({ quote: "" })]));
    renderTriage();
    await openAll();
    const meta = await screen.findByTestId("answered-meta");
    expect(meta).toHaveTextContent("answered by GRPH-A7 (agent)");
    expect(meta).toHaveClass("text-purple");
  });

  it("a session source has no link", async () => {
    m.projectTriage.mockResolvedValue(feed([answered()]));
    renderTriage();
    await openAll();
    await screen.findByTestId("answered-source");
    expect(screen.queryByRole("link", { name: /GRPH/ })).not.toBeInTheDocument();
  });

  it("a person's answered row shows the person; a live drain shows no command", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({
      by: { agent: null, user: "alex" }, source: null, quote: null, answered_by: "answered by alex",
      drain: { status: "live", prd: "GRPH-P75", message: "A drain is running for GRPH-P75. It will pick this ticket up." },
    })]));
    renderTriage();
    await openAll();
    expect(await screen.findByTestId("answered-by")).toHaveTextContent(/answered by alex$/);
    expect(screen.queryByText("BY AN AGENT")).not.toBeInTheDocument();
    expect(screen.getByTestId("drain-note")).toHaveTextContent("A drain is running for GRPH-P75.");
    expect(screen.queryByText(/gban fleet until/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy" })).not.toBeInTheDocument();
  });

  it("a scheduled drain says it is between runs, with no command and no Copy (GRPH-1649)", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({
      drain: {
        status: "scheduled", prd: "GRPH-P75",
        message: "The drain for GRPH-P75 is between runs. It will pick this ticket up on its next cycle.",
        // A stray command on the payload must still not be drawn for a drain that will run.
        command: "gban fleet until --prd GRPH-P75",
      },
    })]));
    renderTriage();
    await openAll();
    const note = await screen.findByTestId("drain-note");
    expect(note).toHaveTextContent("The drain for GRPH-P75 is between runs. It will pick this ticket up on its next cycle.");
    expect(screen.getByTestId("drain-block")).toHaveAttribute("data-status", "scheduled");
    expect(screen.getByTestId("drain-tag")).toHaveTextContent("GRPH-P75");
    expect(screen.queryByText(/No drain is running/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Could not check/)).not.toBeInTheDocument();
    expect(screen.queryByText(/gban fleet until/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy" })).not.toBeInTheDocument();
  });

  it("a failed drain read says it could not check, even if the payload carries a command", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({
      drain: { status: "unknown", prd: null, message: "whatever", command: "gban fleet until --prd X" },
    })]));
    renderTriage();
    await openAll();
    expect(await screen.findByTestId("drain-note")).toHaveTextContent("Could not check for a running drain.");
    expect(screen.queryByText(/No drain is running/)).not.toBeInTheDocument();
    expect(screen.queryByText(/gban fleet until/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("drain-tag")).not.toBeInTheDocument();
  });

  it("a missing drain reads as unknown", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({ drain: undefined as never })]));
    renderTriage();
    await openAll();
    expect(await screen.findByTestId("drain-note")).toHaveTextContent("Could not check for a running drain.");
  });

  it("not_live with no PRD shows the PROJECT-WIDE tag and the command", async () => {
    m.projectTriage.mockResolvedValue(feed([answered({
      drain: { status: "not_live", prd: null, message: "No drain is running.", command: "gban fleet until" },
    })]));
    renderTriage();
    await openAll();
    expect(await screen.findByTestId("drain-tag")).toHaveTextContent("PROJECT-WIDE · NO PRD");
    expect(screen.getByText("$ gban fleet until")).toBeInTheDocument();
  });

  it("asks before Merge and Override, ↵ confirms, and nothing else asks", async () => {
    renderTriage();
    await screen.findByText("Sidebar collapses on resize");
    const user = userEvent.setup();
    await user.keyboard("j"); // dup bug (Needs you opens on the bug)
    await user.keyboard("m");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(m.mergeRequest).not.toHaveBeenCalled();
    await user.keyboard("{Enter}");
    await waitFor(() => expect(m.mergeRequest).toHaveBeenCalledWith("CORE-R2", "CORE-R7"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    // The merge selects the next Needs-you row: the collision.
    await waitFor(() => expect(selected()).toHaveTextContent("2 items touch the same code"));
    await user.keyboard("o");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(m.decideCollision).not.toHaveBeenCalled();
    await user.keyboard("h"); // hold: no confirmation
    await waitFor(() =>
      expect(m.decideCollision).toHaveBeenCalledWith("prj_core", ["GRPH-1", "GRPH-2"], "hold", undefined));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("undoes the last action with ⌫ and the row returns to the queue, selected", async () => {
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const user = userEvent.setup();
    await user.keyboard("2"); // the blocker is Waiting on other work
    await user.keyboard("u");
    await waitFor(() => expect(m.blockerAction).toHaveBeenCalledWith("GRPH-905", "unblock"));
    await user.keyboard("{Backspace}");
    await waitFor(() => expect(m.undoBlocker).toHaveBeenCalledWith("GRPH-905"));
    await waitFor(() => expect(queueOptions()).toHaveLength(4));
    expect(selected()).toHaveTextContent("Decider falls back silently");
  });

  it("does not fire action keys while typing in a text field", async () => {
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const box = document.createElement("textarea");
    document.body.appendChild(box);
    const user = userEvent.setup();
    box.focus();
    await user.keyboard("ujk{Enter}{Backspace}2");
    expect(m.blockerAction).not.toHaveBeenCalled();
    expect(selected()).toHaveTextContent("Crash on empty project");
    expect(queueOptions()).toHaveLength(3);
    box.remove();
  });

  it("shows the queue skeleton, never 'Triage clear', while the feed is in flight", async () => {
    m.projectTriage.mockReturnValue(new Promise(() => {}));
    renderTriage();
    expect(await screen.findByLabelText("Loading the triage queue")).toBeInTheDocument();
    expect(screen.queryByText("Triage clear")).not.toBeInTheDocument();
  });

  it("names failed sources in a banner and does not call a partial queue clear", async () => {
    m.projectTriage.mockResolvedValue(feed([], ["blockers", "collisions"]));
    renderTriage();
    expect(await screen.findByRole("alert")).toHaveTextContent(/blockers, collisions/);
    expect(screen.queryByText("Triage clear")).not.toBeInTheDocument();
  });

  it("says 'Triage clear' only for a real empty feed", async () => {
    m.projectTriage.mockResolvedValue(feed([]));
    renderTriage();
    expect(await screen.findByText("Triage clear")).toBeInTheDocument();
    expect(
      screen.getByText(/Not the same as nothing having been reported/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/nothing to collide/i)).not.toBeInTheDocument();
  });

  it("a view emptied by a filter says so, and Clear filters brings the rows back", async () => {
    m.projectTriage.mockResolvedValue(feed([bug]));
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const user = userEvent.setup();
    await user.selectOptions(screen.getByLabelText("Kind"), "collision");
    const emptyNote = await screen.findByTestId("filtered-empty");
    expect(emptyNote).toHaveTextContent("No rows match the filters.");
    expect(screen.queryByText("Triage clear")).not.toBeInTheDocument();
    expect(queueOptions()).toHaveLength(0);
    await user.click(within(emptyNote).getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByText("Crash on empty project", { selector: "[role=option] span" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
  });

  it("renders the empty queue as a card outside the list, with no 'Nothing selected.' pane", async () => {
    m.projectTriage.mockResolvedValue(feed([]));
    renderTriage();
    const card = (await screen.findByText("Triage clear")).closest("div.max-w-\\[720px\\]");
    expect(card).not.toBeNull();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(screen.queryByText("Nothing selected.")).not.toBeInTheDocument();
  });

  it("puts the action rule after the action buttons, not before them", async () => {
    renderTriage();
    const toolbar = await screen.findByRole("toolbar", { name: "Actions" });
    const rule = screen.getByTestId("triage-rule");
    expect(toolbar).not.toHaveClass("border-t");
    expect(toolbar.compareDocumentPosition(rule) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("colours the blocked state pill with the danger token", async () => {
    m.projectTriage.mockResolvedValue(feed([blocker]));
    renderTriage();
    await openAll();
    const pill = (await screen.findAllByText("Blocked")).find((e) => e.className.includes("rounded-full"));
    expect(pill).toHaveClass("text-st-blocked");
  });

  it("puts the view row above both columns, not inside the list", async () => {
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const tabs = screen.getByRole("tablist", { name: "Triage views" });
    expect(tabs.contains(screen.getByRole("tab", { name: /All/ }))).toBe(true);
    expect(tabs.contains(screen.getByRole("listbox"))).toBe(false);
    expect(screen.getByRole("listbox").closest("[role=tablist]")).toBeNull();
  });

  it("hides the Processed card until something is processed", async () => {
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    expect(screen.queryByRole("button", { name: /Undo last/ })).not.toBeInTheDocument();
  });

  it("renders a question as the title with its options as buttons under What moves it forward", async () => {
    m.projectTriage.mockResolvedValue(feed([
      { ...blocker, decision: { question: "Which key?", options: ["Use env", "Use vault"] },
        view: "needs_you", group: "questions", question_state: "response_needed" } as TriageFeedRow,
    ]));
    renderTriage();
    expect(await screen.findByRole("heading", { name: "Which key?" })).toBeInTheDocument();
    expect(screen.getByText("WHAT MOVES IT FORWARD")).toBeInTheDocument();
    const options = screen.getByTestId("answer-options");
    expect(within(options).getByRole("button", { name: /Use env/ })).toBeInTheDocument();
    expect(within(options).getByRole("button", { name: /Use vault/ })).toBeInTheDocument();
  });

  it("shows Checking context and Response Needed on decision-wait rows (P75 D1)", async () => {
    const d = { question: "Which key?", options: ["Use env"] };
    m.projectTriage.mockResolvedValue(feed([
      { ...blocker, decision: d, question_state: "checking", view: "waiting" } as TriageFeedRow,
    ]));
    const first = renderTriage();
    await userEvent.setup().keyboard("2"); // Checking context is Waiting on other work
    expect(await screen.findAllByText(/Checking context/)).not.toHaveLength(0);
    first.unmount();
    m.projectTriage.mockResolvedValue(feed([
      { ...blocker, decision: d, question_state: "response_needed",
        view: "needs_you", group: "questions" } as TriageFeedRow,
    ]));
    renderTriage();
    expect(await screen.findAllByText(/Response Needed/)).not.toHaveLength(0);
  });

  it("renders the collision cluster table and the amber recommendation callout", async () => {
    m.projectTriage.mockResolvedValue(feed([collisionBlocked]));
    renderTriage();
    expect(await screen.findByText("ITEMS IN THIS CLUSTER")).toBeInTheDocument();
    expect(screen.queryByText("MEMBERS, IN ORDER")).not.toBeInTheDocument();
    const rec = screen.getByText("RECOMMENDATION · BLOCKED");
    expect(rec.parentElement).toHaveClass("border-st-review/30");
    expect(
      screen.getByText("the overlap is already held, so a second claim would be refused rather than queued"),
    ).toBeInTheDocument();
    expect(screen.getByText("GRPH-2")).toBeInTheDocument();
  });

  it("subtitle says what a person does; the mechanics sit behind the (i) help (P119)", async () => {
    m.projectTriage.mockResolvedValue(feed([blocker]));
    renderTriage();
    const user = userEvent.setup();
    expect(
      await screen.findByText(/Decide what's waiting on you: blockers, bugs, requests, collisions\./),
    ).toBeInTheDocument();
    const help = screen.getByRole("button", { name: "How Triage works" });
    expect(help).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText(/keyboard-driven queue/)).not.toBeInTheDocument();
    expect(screen.queryByText(/galaxy edge, not a collision/)).not.toBeInTheDocument();
    await user.click(help);
    expect(help).toHaveAttribute("aria-expanded", "true");
    const note = screen.getByRole("note");
    expect(note).toHaveTextContent(/keyboard-driven queue/);
    expect(note).toHaveTextContent(/galaxy edge, not a collision/);
    await user.click(help);
    expect(screen.queryByText(/keyboard-driven queue/)).not.toBeInTheDocument();
  });

  it("pins PRD-47 S3 copy for duplicate, collisions, and scope", async () => {
    m.projectTriage.mockResolvedValue(feed([dupBug, collisionBlocked, collisionSerialize]));
    renderTriage();
    const user = userEvent.setup();
    expect(await screen.findByText("looks like CORE-R7 — 86% similar")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "How Triage works" }));
    expect(screen.getByText(/galaxy edge, not a collision/)).toBeInTheDocument();
    await user.keyboard("j"); // the blocked collision (Needs you, oldest first)
    expect(
      await screen.findByText(
        "the overlap is already held, so a second claim would be refused rather than queued",
      ),
    ).toBeInTheDocument();
    await user.keyboard("j");
    expect(
      screen.getByText(
        "Running them together is what produces the conflict this check exists to predict.",
      ),
    ).toBeInTheDocument();
  });
});

/** GRPH-1149, PRD-60 D9: the comment thread on a request in the detail pane. */
describe("Triage request comments", () => {
  const thread = [
    { id: "c1", body: "Owner = whoever's key it runs under.", visibility: "public", role: "submitter", author: "dana", created_at: "2026-10-28T10:00:00Z" },
    { id: "c2", body: "Any preference on the key?", visibility: "public", role: "team", author: "Alex Smith", created_at: "2026-10-28T11:00:00Z" },
    { id: "c3", body: "Overlaps PRD-47 — fold in there?", visibility: "private", role: "internal", author: "Kim Lee", created_at: "2026-10-28T12:00:00Z" },
  ];

  async function openBug() {
    m.projectTriage.mockResolvedValue(feed([bug]));
    renderTriage();
    return screen.findByRole("textbox", { name: "Comment" });
  }

  it("lists comments with role tags, 'You' for self, and internal notes in amber", async () => {
    m.requestComments.mockResolvedValue(thread);
    await openBug();
    expect(await screen.findByText(/Comments · 3/)).toBeInTheDocument();
    expect(m.requestComments).toHaveBeenCalledWith("CORE-R1");
    expect(screen.getByText("SUBMITTER")).toBeInTheDocument();
    expect(screen.getByText("TEAM")).toBeInTheDocument();
    expect(screen.getByText("You")).toBeInTheDocument();
    const note = document.querySelector('[data-role="internal"]')!;
    expect(note).toHaveTextContent("INTERNAL");
    expect(note.querySelector(".border-st-review\\/25")).not.toBeNull();
    expect(document.querySelector('[data-role="team"] .border-st-review\\/25')).toBeNull();
  });

  it("shows the empty copy when there are no comments", async () => {
    await openBug();
    expect(await screen.findByText(/No comments yet. Ask the submitter for detail, or leave a note for the team./)).toBeInTheDocument();
  });

  it("C focuses the composer, and letter keys are inert while it has focus", async () => {
    const box = await openBug();
    const user = userEvent.setup();
    await user.keyboard("c");
    expect(box).toHaveFocus();
    await user.keyboard("ad");
    expect(box).toHaveValue("ad");
    expect(m.acceptRequestTo).not.toHaveBeenCalled();
    expect(m.mergeRequest).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    expect(box).not.toHaveFocus();
  });

  it("⌘↵ posts a public reply that notifies the submitter, and never mentions voters", async () => {
    const box = await openBug();
    expect(screen.getByText("notifies the submitter")).toBeInTheDocument();
    expect(screen.queryByText(/voter/i)).not.toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(box);
    await user.keyboard("{Meta>}{Enter}{/Meta}");
    expect(m.createRequestComment).not.toHaveBeenCalled(); // empty draft cannot post
    expect(screen.getByRole("button", { name: /Comment/ })).toBeDisabled();
    await user.keyboard("Thanks, on it");
    await user.keyboard("{Meta>}{Enter}{/Meta}");
    await waitFor(() => expect(m.createRequestComment).toHaveBeenCalledWith("CORE-R1", "Thanks, on it", "public"));
    await waitFor(() => expect(box).toHaveValue(""));
  });

  it("an internal note posts private, with its own hint and an amber box", async () => {
    const box = await openBug();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Internal note" }));
    expect(screen.getByText("only your team sees this")).toBeInTheDocument();
    expect(box).toHaveAttribute("placeholder", "Note for the team — not visible to the submitter");
    expect(box.parentElement).toHaveClass("border-st-review/30");
    await user.click(box);
    await user.keyboard("   ");
    await user.keyboard("{Meta>}{Enter}{/Meta}");
    expect(m.createRequestComment).not.toHaveBeenCalled(); // whitespace is not a draft
    await user.keyboard("dup of PRD-47");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(m.createRequestComment).toHaveBeenCalledWith("CORE-R1", "dup of PRD-47", "private"));
  });

  it("does not mount a thread on blockers", async () => {
    m.projectTriage.mockResolvedValue(feed([blocker]));
    renderTriage();
    await openAll();
    // The issue and the openable full blocker text can carry the same words.
    expect((await screen.findAllByText("Needs the key API")).length).toBeGreaterThan(0);
    expect(screen.queryByRole("textbox", { name: "Comment" })).not.toBeInTheDocument();
    expect(m.requestComments).not.toHaveBeenCalled();
  });
});

describe("Triage: every question can be answered (GRPH-1572)", () => {
  const ask = (options: string[]): TriageFeedRow =>
    ({ ...blocker, id: "GRPH-910", view: "needs_you", group: "questions",
      question_state: "response_needed",
      decision: { question: "Which store?", options } }) as TriageFeedRow;

  it("8 options render all 8; 7 and 8 sit under More options with no key and send on click", async () => {
    const opts = ["o1", "o2", "o3", "o4", "o5", "o6", "o7", "o8"];
    m.projectTriage.mockResolvedValue(feed([ask(opts), bug]));
    renderTriage();
    await screen.findByText("More options");
    const list = screen.getByTestId("answer-options");
    for (const o of opts) expect(list).toHaveTextContent(o);
    const seventh = screen.getByRole("button", { name: "o7" });
    expect(seventh.querySelector("kbd")).toBeNull();
    await userEvent.setup().click(seventh);
    await waitFor(() => expect(m.answerBlocker).toHaveBeenCalledWith("GRPH-910", "o7", undefined));
  });

  it("a question with no options shows the box; Enter sends {text}", async () => {
    m.projectTriage.mockResolvedValue(feed([ask([]), bug]));
    renderTriage();
    const box = await screen.findByPlaceholderText(/The agent asked an open question/);
    const user = userEvent.setup();
    await user.type(box, "use redis{Enter}");
    await waitFor(() => expect(m.answerBlockerText).toHaveBeenCalledWith("GRPH-910", "use redis", undefined));
    expect(await screen.findByText(/Answered "use redis"/)).toBeInTheDocument();
  });

  it("letter keys type in the box instead of answering; an empty send is refused", async () => {
    m.projectTriage.mockResolvedValue(feed([ask(["Postgres", "SQLite"]), bug]));
    renderTriage();
    const user = userEvent.setup();
    await screen.findByRole("heading", { name: "Which store?" });
    await user.keyboard("c");
    const box = await screen.findByLabelText("Your own answer");
    await waitFor(() => expect(box).toHaveFocus());
    await user.keyboard("a");
    expect(box).toHaveValue("a");
    expect(m.answerBlocker).not.toHaveBeenCalled();
    await user.clear(box);
    await user.type(box, "  {Enter}");
    expect(screen.getByText("Type an answer first. An empty answer isn't sent.")).toBeInTheDocument();
    expect(m.answerBlockerText).not.toHaveBeenCalled();
    expect(screen.getByText("Or choose for yourself")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Send my answer" })).toBeInTheDocument();
  });

  describe("question rows, state tags, tabs (GRPH-1573)", () => {
    const q = (extra: Record<string, unknown>): TriageFeedRow =>
      ({ ...blocker, id: "GRPH-W1", title: "wait: pick a store", decision: { question: "Which store?", options: ["A", "B"] },
        blocks: { id: "GRPH-412", title: "Build the store" }, waiting_on: undefined,
        view: extra.question_state === "response_needed" ? "needs_you" : "waiting",
        group: extra.question_state === "response_needed" ? "blocks" : undefined,
        ...extra }) as TriageFeedRow;

    it("a question row is titled by the question, meta says blocks <ticket>, detail has a BLOCKS line", async () => {
      m.projectTriage.mockResolvedValue(feed([q({ question_state: "response_needed" })]));
      renderTriage();
      await waitFor(() => expect(queueOptions()).toHaveLength(1));
      const row = queueOptions()[0];
      expect(row).toHaveTextContent("Which store?");
      expect(row).not.toHaveTextContent("wait: pick a store");
      expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Which store?");
      expect(row).toHaveTextContent("blocks GRPH-412 · worker-3");
      expect(screen.getByTestId("blocks-line")).toHaveTextContent("GRPH-412Build the store");
      expect(screen.queryByText("blocker", { selector: "span.rounded-full" })).not.toBeInTheDocument();
    });

    it("Response Needed is amber with an edge; Checking context is grey with none; nobody alerted is red", async () => {
      m.projectTriage.mockResolvedValue(feed([
        q({ id: "W-A", question_state: "response_needed" }),
        q({ id: "W-B", question_state: "checking" }),
        q({ id: "W-C", question_state: "response_needed", nobody_alerted: true }),
      ]));
      renderTriage();
      await openAll(); // the Checking row is Waiting on other work, not Needs you
      await waitFor(() => expect(queueOptions()).toHaveLength(3));
      const [a, b, c] = queueOptions();
      expect(a.querySelector("[data-testid=row-meta] .text-st-review")).toHaveTextContent("Response Needed");
      expect(a.querySelector('[data-testid="row-edge"]')).toBeNull();
      expect(b.querySelector("[data-testid=row-meta] .text-muted")).toHaveTextContent("Checking context");
      expect(b.querySelector('[data-testid="row-edge"]')).toBeNull();
      expect(c.querySelector('[data-testid="row-edge"]')).toBeNull();
      expect(c).toHaveTextContent("nobody alerted");
    });

    it("?item=<ticket key> selects the question row; an unknown key shows the banner", async () => {
      m.projectTriage.mockResolvedValue(feed([bug, q({ question_state: "checking" })]));
      const { unmount } = renderTriage("/p/CORE/triage?item=GRPH-412");
      await waitFor(() => expect(queueOptions().length).toBeGreaterThan(0));
      await waitFor(() => expect(selected()).toHaveTextContent("Which store?"));
      expect(screen.getByTestId("checking-note")).toBeInTheDocument();
      unmount();
      renderTriage("/p/CORE/triage?item=GRPH-999");
      expect(await screen.findByText(/GRPH-999 is not waiting on a person any more/)).toBeInTheDocument();
      expect(selected()).toBeNull();
      expect(screen.getByRole("link", { name: "Open GRPH-999" })).toBeInTheDocument();
    });

    it("a ticket with also_questions offers to open the question", async () => {
      m.projectTriage.mockResolvedValue(feed([
        { ...blocker, also_questions: [{ id: "GRPH-W1", question: "Which store?" }] } as TriageFeedRow,
        q({ question_state: "response_needed" }),
      ]));
      renderTriage();
      const user = userEvent.setup();
      await openAll(); // the ticket is Waiting on other work
      expect(await screen.findByText(/\+ a question/)).toBeInTheDocument();
      await user.click(await screen.findByRole("button", { name: "Open the question" }));
      await waitFor(() => expect(selected()).toHaveTextContent("Which store?"));
    });

    it("ArrowRight on the focused Needs-you tab selects and focuses Waiting; the panel is labelled by the tab", async () => {
      renderTriage();
      await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
      const user = userEvent.setup();
      screen.getByRole("tab", { name: /Needs you/ }).focus();
      await user.keyboard("{ArrowRight}");
      const waiting = screen.getByRole("tab", { name: /Waiting on other work/ });
      expect(waiting).toHaveAttribute("aria-selected", "true");
      expect(waiting).toHaveFocus();
      expect(waiting).toHaveAttribute("tabindex", "0");
      expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", waiting.id);
    });

    it("z does nothing; Backspace undoes", async () => {
      renderTriage();
      await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
      const user = userEvent.setup();
      await user.keyboard("2"); // the blocker is Waiting on other work
      await user.keyboard("u");
      await waitFor(() => expect(m.blockerAction).toHaveBeenCalledWith("GRPH-905", "unblock"));
      await user.keyboard("z");
      expect(m.undoBlocker).not.toHaveBeenCalled();
      await user.keyboard("{Backspace}");
      await waitFor(() => expect(m.undoBlocker).toHaveBeenCalled());
    });

    it("keeps the tabpanel in the DOM when Triage is clear", async () => {
      m.projectTriage.mockResolvedValue(feed([]));
      renderTriage();
      expect(await screen.findByText("Triage clear")).toBeInTheDocument();
      expect(screen.getByRole("tabpanel")).toHaveTextContent("Triage clear");
    });
  });
});

describe("Triage PRD-link request row (GRPH-2668)", () => {
  const prdLink: TriagePrdLinkRow = {
    id: "plk_abc123", kind: "prd_link", title: "PRD link request: need the contract",
    age_seconds: 600, paths: [], by: "agent-a (Ann)", reason: "need the contract",
    from: { id: "PAA-P1" }, to: { id: "PBB-P2", title: "B two" },
    can_decide: true,
    view: "needs_you", group: "other", rank_reason: "a link to decide",
    next_step: "You accept or decline the link", issue: "need the contract", work: "not_filed",
    prd: { id: "PBB-P2", title: "B two" }, holds_up: [],
    outpost: "No agent has worked on this", agent: null,
  };
  const linkFeed: TriageFeed = {
    rows: [prdLink],
    counts: { needs_you: 1, waiting: 0, no_reason: 0, all: 1 },
    failed_sources: [],
  };

  it("names both PRDs, the reason and who asked, and links to where it is decided", async () => {
    m.projectTriage.mockResolvedValue(linkFeed);
    renderTriage();
    expect(await screen.findByRole("heading", { name: "PRD link request: need the contract" }))
      .toBeInTheDocument();
    const statePill = screen.getAllByText("PRD link", { selector: "span" })
      .find((e) => e.className.includes("rounded-full"));
    expect(statePill).toBeTruthy();
    expect(screen.getByText("PRD LINK REQUEST")).toBeInTheDocument();
    // The reason is both the issue and the card's own line; the pair is named in the card.
    expect(screen.getAllByText("need the contract").length).toBeGreaterThan(0);
    expect(screen.getByText("PAA-P1")).toBeInTheDocument();
    expect(screen.getByText("PBB-P2")).toBeInTheDocument();
    expect(screen.getByText(/Asked by agent-a \(Ann\)/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Decide in Link oversight" }))
      .toHaveAttribute("href", "/p/CORE/oversight");
  });

  const heading = () => screen.findByRole("heading", { name: "PRD link request: need the contract" });
  const empty: TriageFeed = {
    rows: [], counts: { needs_you: 0, waiting: 0, no_reason: 0, all: 0 }, failed_sources: [],
  };

  it("a person who can decide accepts here, and the row leaves Triage (GRPH-2810)", async () => {
    m.projectTriage.mockResolvedValueOnce(linkFeed).mockResolvedValue(empty);
    const user = userEvent.setup();
    renderTriage();
    await user.click(await screen.findByRole("button", { name: /Accept/ }));
    // Accepting can't be undone, so nothing is sent before the confirm.
    expect(m.acceptPrdLink).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog", { name: "Confirm Accept" });
    await user.click(within(dialog).getByRole("button", { name: /Accept/ }));
    expect(m.acceptPrdLink).toHaveBeenCalledWith("plk_abc123");
    expect(await screen.findByText("Triage clear")).toBeInTheDocument();
    expect(queueOptions()).toHaveLength(0);
    expect(screen.queryByTestId("link-cannot-decide")).not.toBeInTheDocument();
  });

  it("decline asks for a reason, sends none without one, and passes it on (GRPH-2810)", async () => {
    m.projectTriage.mockResolvedValueOnce(linkFeed).mockResolvedValue(empty);
    const user = userEvent.setup();
    renderTriage();
    await user.click(await screen.findByRole("button", { name: /Decline/ }));
    const dialog = screen.getByRole("dialog", { name: "Confirm Decline" });
    await user.click(within(dialog).getByRole("button", { name: /Decline/ }));
    expect(within(dialog).getByRole("alert")).toHaveTextContent(/Type a reason first/);
    expect(m.declinePrdLink).not.toHaveBeenCalled();
    await user.type(within(dialog).getByLabelText("Reason"), " wrong project ");
    await user.click(within(dialog).getByRole("button", { name: /Decline/ }));
    expect(m.declinePrdLink).toHaveBeenCalledWith("plk_abc123", "wrong project");
    expect(await screen.findByText("Triage clear")).toBeInTheDocument();
  });

  it("Escape in the reason box closes it and sends nothing (GRPH-2810)", async () => {
    m.projectTriage.mockResolvedValue(linkFeed);
    const user = userEvent.setup();
    renderTriage();
    await heading();
    await user.keyboard("d");
    await user.type(screen.getByLabelText("Reason"), "a{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(m.declinePrdLink).not.toHaveBeenCalled();
    await heading();
  });

  it("a refused accept keeps the row and says why (GRPH-2810)", async () => {
    m.projectTriage.mockResolvedValue(linkFeed);
    m.acceptPrdLink.mockRejectedValueOnce(new Error("already_decided"));
    const user = userEvent.setup();
    renderTriage();
    await heading();
    await user.keyboard("a{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent("Accept failed — already_decided");
    await heading();
    await waitFor(() => expect(m.projectTriage).toHaveBeenCalledTimes(2));
  });

  it("a person who cannot decide gets no buttons and is told who can (GRPH-2810)", async () => {
    m.projectTriage.mockResolvedValue({ ...linkFeed, rows: [{ ...prdLink, can_decide: false }] });
    renderTriage();
    await heading();
    expect(screen.queryByRole("toolbar", { name: "Actions" })).not.toBeInTheDocument();
    expect(screen.getByTestId("link-cannot-decide"))
      .toHaveTextContent("Only a person with write access to this project can accept or decline this request.");
    expect(screen.getByRole("link", { name: "Decide in Link oversight" })).toBeInTheDocument();
  });

  it("sits in Needs you — a link request is a person's to decide", async () => {
    m.projectTriage.mockResolvedValue(linkFeed);
    renderTriage();
    await screen.findByRole("heading", { name: "PRD link request: need the contract" });
    expect(screen.getByRole("tab", { name: /Needs you/ })).toHaveAttribute("aria-selected", "true");
    expect(queueOptions()).toHaveLength(1);
    expect(screen.getByRole("heading", { name: "PRD link request: need the contract" }))
      .toBeInTheDocument();
  });

  it("a bell link (?item=<link id>) opens on the request row", async () => {
    m.projectTriage.mockResolvedValue(linkFeed);
    renderTriage("/p/CORE/triage?item=plk_abc123");
    await waitFor(() => expect(queueOptions().length).toBeGreaterThan(0));
    expect(selected()).toHaveTextContent("PRD link request: need the contract");
  });

  it("on a flat (self-host) path the oversight link has no project prefix", async () => {
    m.projectTriage.mockResolvedValue(linkFeed);
    renderTriage("/triage");
    expect(await screen.findByRole("link", { name: "Decide in Link oversight" }))
      .toHaveAttribute("href", "/oversight");
  });
});

describe("Triage project-link request row (GRPH-3496)", () => {
  const GRANT =
    "An outgoing link lets this project's agents read the other project, file items there, and add a dependency from their own item.";
  const projectLink: TriageProjectLinkRow = {
    id: "pjl_abc123", kind: "project_link", title: "Project link request from Ledger",
    age_seconds: 600, paths: [], by: "GRPH-A1", reason: GRANT,
    from: { id: "ledger", name: "Ledger" }, to: { id: "prj_core", name: "Core" },
    can_decide: true,
    view: "needs_you", group: "other", rank_reason: "a link to decide",
    next_step: "You accept or decline the link", issue: GRANT, work: "not_filed",
    prd: null, holds_up: [],
    outpost: "No agent has worked on this", agent: null,
  };
  const linkFeed: TriageFeed = {
    rows: [projectLink],
    counts: { needs_you: 1, waiting: 0, no_reason: 0, all: 1 },
    failed_sources: [],
  };
  const empty: TriageFeed = {
    rows: [], counts: { needs_you: 0, waiting: 0, no_reason: 0, all: 0 }, failed_sources: [],
  };

  it("shows what the link allows, with Accept and Decline for the owner", async () => {
    m.projectTriage.mockResolvedValue(linkFeed);
    renderTriage();
    expect(await screen.findByRole("heading", { name: "Project link request from Ledger" }))
      .toBeInTheDocument();
    expect(screen.getByText("PROJECT LINK REQUEST")).toBeInTheDocument();
    expect(screen.getAllByText(GRANT).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: /Accept/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Decline/ })).toBeInTheDocument();
  });

  it("the owner accepts here, and the row leaves Triage", async () => {
    m.projectTriage.mockResolvedValueOnce(linkFeed).mockResolvedValue(empty);
    const user = userEvent.setup();
    renderTriage();
    await user.click(await screen.findByRole("button", { name: /Accept/ }));
    expect(m.answerProjectLink).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog", { name: "Confirm Accept" });
    await user.click(within(dialog).getByRole("button", { name: /Accept/ }));
    expect(m.answerProjectLink).toHaveBeenCalledWith("pjl_abc123", true);
    expect(await screen.findByText("Triage clear")).toBeInTheDocument();
  });

  it("the owner trims the list before accepting, and cannot turn on what was not asked for (GRPH-3677)", async () => {
    const asked = ["read_prds", "read_tickets", "open_tickets"];
    const row = { ...projectLink, forward_actions: asked, back_actions: ["read_prds"], agree_contract: true };
    m.projectTriage.mockResolvedValueOnce({ ...linkFeed, rows: [row] }).mockResolvedValue(empty);
    const user = userEvent.setup();
    renderTriage();
    const list = await screen.findByTestId("project-link-actions");
    // Not asked for: off and disabled, so it cannot be turned on.
    const notAsked = within(list).getByRole("switch", { name: "Read specs, Ledger in Core" });
    expect(notAsked).toHaveAttribute("aria-checked", "false");
    expect(notAsked).toBeDisabled();
    // Asked for: the owner turns one off, and what needs it goes too.
    await user.click(within(list).getByRole("switch", { name: "Read tickets, Ledger in Core" }));
    await user.click(screen.getByRole("button", { name: /Accept/ }));
    await user.click(within(screen.getByRole("dialog", { name: "Confirm Accept" })).getByRole("button", { name: /Accept/ }));
    expect(m.answerProjectLink).toHaveBeenCalledWith("pjl_abc123", true, {
      forward_actions: ["read_prds", "open_tickets"],
      back_actions: ["read_prds"],
    });
  });

  it("a person who is not the owner gets no buttons and is told who can", async () => {
    m.projectTriage.mockResolvedValue({ ...linkFeed, rows: [{ ...projectLink, can_decide: false }] });
    renderTriage();
    await screen.findByRole("heading", { name: "Project link request from Ledger" });
    expect(screen.queryByRole("toolbar", { name: "Actions" })).not.toBeInTheDocument();
    expect(screen.getByTestId("project-link-cannot-decide"))
      .toHaveTextContent("Only the owner of this project can accept or decline this request.");
  });
});

  // ---- the person's answer (GRPH-3111) ----------------------------------------------------------

  const ruling = {
    id: 7, kind: "recommend" as const, question_version: "v1", answer_first: false, hidden: false,
    outcome: "" as const, option: "Postgres", reason: "one store to run",
    would_change: "a cache-only workload", model: "opus",
    sources: [{ kind: "memory", ref: "m_store", quote: "postgres everywhere" }],
  };
  const withRuling = (extra: Partial<NonNullable<Extract<TriageFeedRow, { kind: "blocker" }>["decision"]>> = {}) =>
    ({ ...blocker, id: "GRPH-920", view: "needs_you", group: "questions",
      question_state: "response_needed", decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null, ...extra } }) as TriageFeedRow;

  describe("the arbiter's box on a question with no recommendation yet (GRPH-3435)", () => {
    const waiting = () => withRuling({ rulings: [] });
    it("says no recommendation is coming, and why, when no machine is set up", async () => {
      m.arbiter.mockResolvedValue(arbiterState({ on: true }));
      m.projectTriage.mockResolvedValue({
        ...feed([waiting()]),
        arbiter_not_coming: { state: "not_set_up", text: "x", resume_at: null },
      });
      renderTriage();
      const box = await screen.findByTestId("arbiter-wait");
      expect(box).toHaveTextContent("No recommendation is coming yet");
      expect(box).toHaveTextContent("The arbiter isn't set up on a machine.");
      expect(box).toHaveTextContent("You can answer now.");
    });
    it("gives the time the arbiter last checked in, without naming a machine", async () => {
      m.arbiter.mockResolvedValue(arbiterState({ on: true }));
      m.projectTriage.mockResolvedValue({
        ...feed([waiting()]),
        arbiter_not_coming: { state: "not_checking_in", text: "x", resume_at: null,
          last_checked_at: "2026-12-31T15:12:00Z" },
      });
      renderTriage();
      const at = new Date("2026-12-31T15:12:00Z").toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      expect(await screen.findByTestId("arbiter-wait")).toHaveTextContent(`The arbiter hasn't checked in since ${at}.`);
    });
    it("says it is looking into it when a recommendation is coming", async () => {
      m.arbiter.mockResolvedValue(arbiterState({ on: true }));
      m.projectTriage.mockResolvedValue(feed([waiting()]));
      renderTriage();
      const box = await screen.findByTestId("arbiter-wait");
      expect(box).toHaveTextContent("The arbiter is looking into this");
      // The line above the box carries the "you can answer now" sentence, once.
      expect(screen.getByTestId("comparison-line"))
        .toHaveTextContent("The arbiter hasn't answered yet. You can answer now without waiting.");
      expect(screen.getAllByText(/You can answer now without waiting/)).toHaveLength(1);
    });
    it("says the arbiter is off for this project", async () => {
      m.arbiter.mockResolvedValue(arbiterState({ on: false }));
      m.projectTriage.mockResolvedValue(feed([waiting()]));
      renderTriage();
      expect(await screen.findByTestId("arbiter-wait")).toHaveTextContent("The arbiter is off for this project");
    });
  });

  it("shows the recommendation, why, what would change it, each source, and that an agent made it", async () => {
    m.projectTriage.mockResolvedValue(feed([withRuling()]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(within(card).getByText("Postgres")).toBeInTheDocument();
    expect(within(card).getByText("one store to run")).toBeInTheDocument();
    const basis = within(card).getByRole("button", { name: "What it's based on" });
    expect(basis).toHaveAttribute("aria-expanded", "false");
    expect(within(card).queryByTestId("ruling-source")).toBeNull();
    fireEvent.click(basis);
    expect(basis).toHaveAttribute("aria-expanded", "true");
    expect(within(card).getByText(/What would change it: a cache-only workload/)).toBeInTheDocument();
    expect(within(card).getByRole("link", { name: "m_store" })).toBeInTheDocument();
    // The feed's completed ruling carries the model only. The harness and vendor are named as missing.
    expect(within(card).getByTestId("ruling-maker")).toHaveTextContent(
      "Made by an agent (opus · harness not recorded · vendor not recorded). You decide.");
  });

  it("shows each industry standard with its title, link and line, labelled as not checked (GRPH-3200)", async () => {
    const std = { title: "OWASP Password Storage Cheat Sheet", url: "https://cheatsheetseries.owasp.org/x.html",
      applies: "It recommends a slow salted hash." };
    m.projectTriage.mockResolvedValue(feed([withRuling({ rulings: [{ ...ruling, standards: [std],
      standards_searched: true, standards_note: "Found by the arbiter's web search; not checked by Graphban." }] })]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    const link = within(card).getByRole("link", { name: std.title });
    expect(link).toHaveAttribute("href", std.url);
    expect(link).toHaveAttribute("rel", expect.stringContaining("noopener"));
    expect(within(card).getByTestId("ruling-standard")).toHaveTextContent(std.applies);
    // The site the link opens is shown in plain text beside the title.
    expect(within(card).getByTestId("ruling-standard-host")).toHaveTextContent("(cheatsheetseries.owasp.org)");
    expect(within(card).getByTestId("ruling-standards")).toHaveTextContent(/Found by the arbiter's web search; not checked by Graphban/);
    expect(within(card).queryByTestId("ruling-no-standard")).toBeNull();
  });

  it("says no clear standard was found when the arbiter searched and listed none, and nothing when it did not search", async () => {
    m.projectTriage.mockResolvedValue(feed([withRuling({ rulings: [{ ...ruling, standards: [],
      standards_searched: true, no_standard_found: "No clear standard found." }] })]));
    const view = renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(within(card).getByTestId("ruling-no-standard")).toHaveTextContent("No clear standard found.");
    expect(within(card).queryByTestId("ruling-standards")).toBeNull();
    view.unmount();
    m.projectTriage.mockResolvedValue(feed([withRuling()]));
    renderTriage();
    const plain = await screen.findByTestId("recommendation");
    expect(within(plain).queryByTestId("ruling-no-standard")).toBeNull();
    expect(within(plain).queryByTestId("ruling-standards")).toBeNull();
  });

  it("Accept sends the recommendation and the version the page showed", async () => {
    m.projectTriage.mockResolvedValue(feed([withRuling()]));
    renderTriage();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /Accept recommendation/ }));
    await waitFor(() => expect(m.acceptRuling).toHaveBeenCalledWith("GRPH-920", 7, "v1"));
  });

  const summary = { project_id: "prj_core", decides_nothing: "These numbers decide nothing.", kinds: [] };

  it("with the agreement numbers open, Accept re-reads them (GRPH-3112)", async () => {
    m.projectTriage.mockResolvedValue(feed([withRuling()]));
    m.rulingsSummary.mockResolvedValue(summary);
    renderTriage();
    const user = userEvent.setup();
    await openSettings();
    await user.click(await screen.findByRole("button", { name: /Agreement numbers/ }));
    await waitFor(() => expect(m.rulingsSummary).toHaveBeenCalledTimes(1));
    await user.click(await screen.findByRole("button", { name: /Accept recommendation/ }));
    await waitFor(() => expect(m.acceptRuling).toHaveBeenCalled());
    await waitFor(() => expect(m.rulingsSummary).toHaveBeenCalledTimes(2));
  });

  it("with the agreement numbers closed, Accept fetches no numbers (GRPH-3112)", async () => {
    m.projectTriage.mockResolvedValue(feed([withRuling()]));
    m.rulingsSummary.mockResolvedValue(summary);
    renderTriage();
    await userEvent.setup().click(await screen.findByRole("button", { name: /Accept recommendation/ }));
    await waitFor(() => expect(m.acceptRuling).toHaveBeenCalled());
    await waitFor(() => expect(m.projectTriage.mock.calls.length).toBeGreaterThan(1));
    expect(m.rulingsSummary).not.toHaveBeenCalled();
  });

  it("with the agreement numbers open, undoing an answer re-reads them (GRPH-3112)", async () => {
    m.rulingsSummary.mockResolvedValue(summary);
    renderTriage();
    await screen.findByText("Crash on empty project", { selector: "[role=option] span" });
    const user = userEvent.setup();
    await openSettings();
    await user.click(await screen.findByRole("button", { name: /Agreement numbers/ }));
    await waitFor(() => expect(m.rulingsSummary).toHaveBeenCalledTimes(1));
    await user.keyboard("2"); // the blocker is Waiting on other work
    await user.keyboard("u");
    await waitFor(() => expect(m.blockerAction).toHaveBeenCalledWith("GRPH-905", "unblock"));
    await waitFor(() => expect(m.rulingsSummary).toHaveBeenCalledTimes(2));
    await user.keyboard("{Backspace}");
    await waitFor(() => expect(m.undoBlocker).toHaveBeenCalledWith("GRPH-905"));
    await waitFor(() => expect(m.rulingsSummary).toHaveBeenCalledTimes(3));
  });

  it("Accept is not the primary action: Enter does not answer for the person", async () => {
    m.projectTriage.mockResolvedValue(feed([withRuling()]));
    renderTriage();
    await screen.findByRole("button", { name: /Accept recommendation/ });
    await userEvent.setup().keyboard("{Enter}");
    expect(m.acceptRuling).not.toHaveBeenCalled();
  });

  it("a refused Accept because the question changed says so and re-reads the feed", async () => {
    m.projectTriage.mockResolvedValue(feed([withRuling()]));
    m.acceptRuling.mockRejectedValueOnce(new Error(JSON.stringify({
      detail: "changed", rule_id: "ruling.accept_current_version" })));
    renderTriage();
    const calls = m.projectTriage.mock.calls.length;
    await userEvent.setup().click(await screen.findByRole("button", { name: /Accept recommendation/ }));
    expect(await screen.findByText(/The question changed while you were reading/)).toBeInTheDocument();
    await waitFor(() => expect(m.projectTriage.mock.calls.length).toBeGreaterThan(calls));
  });

  describe("an answer to a question edited while it was read (GRPH-3660)", () => {
    const asked = { option: "SQLite", text: "", reason: "small" };
    const before = () => withRuling({ rulings: [], asker_recommendation: asked });
    const after = () => withRuling({ rulings: [], question: "Which store, really?", question_version: "v2" });
    const refusal = () => new Error(JSON.stringify({ detail: "changed", rule_id: "ruling.accept_current_version" }));

    it.each([
      ["the asking agent's answer", m.answerBlocker, ["GRPH-920", "SQLite", "v1"],
        async (user: ReturnType<typeof userEvent.setup>) => { await user.keyboard("t"); }],
      ["an option", m.answerBlocker, ["GRPH-920", "Postgres", "v1"],
        async (user: ReturnType<typeof userEvent.setup>) => { await user.keyboard("a"); }],
      ["a written answer", m.answerBlockerText, ["GRPH-920", "use a file", "v1"],
        async (user: ReturnType<typeof userEvent.setup>) => { await user.type(screen.getByRole("textbox"), "use a file{Enter}"); }],
    ] as const)("%s sends the version shown, says it changed and shows the new wording", async (_, call, args, give) => {
      m.projectTriage.mockResolvedValueOnce(feed([before()])).mockResolvedValue(feed([after()]));
      call.mockRejectedValueOnce(refusal());
      renderTriage();
      await screen.findByRole("textbox");
      await give(userEvent.setup());
      expect(call).toHaveBeenCalledWith(...args);
      expect(await screen.findByText(/The question changed while you were reading/)).toBeInTheDocument();
      expect((await screen.findAllByText("Which store, really?")).length).toBeGreaterThan(0);
    });
  });

  it("a question to be answered first says a recommendation exists and shows no text or Accept", async () => {
    const hidden = { ...ruling, answer_first: true, hidden: true, option: undefined, reason: undefined,
      would_change: undefined, sources: undefined, model: undefined };
    m.projectTriage.mockResolvedValue(feed([withRuling({ rulings: [hidden] })]));
    renderTriage();
    expect(await screen.findByTestId("ruling-hidden")).toBeInTheDocument();
    expect(screen.queryByText("one store to run")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Accept recommendation/ })).not.toBeInTheDocument();
  });

  // ---- the app's purpose (GRPH-3156) ----------------------------------------------------------

  it("shows how the recommendation goes against the app's purpose in one sentence", async () => {
    const r = { ...ruling, preamble_version: 3, purpose_conflict: "It widens scope past a tracker.", no_preamble: "" };
    m.projectTriage.mockResolvedValue(feed([withRuling({ rulings: [r] })]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(within(card).getByTestId("ruling-purpose-conflict"))
      .toHaveTextContent("Goes against what the app is for: It widens scope past a tracker.");
    expect(within(card).queryByTestId("ruling-no-preamble")).not.toBeInTheDocument();
  });

  it("says the arbiter had no statement of what the app is for when the project had no preamble", async () => {
    const r = { ...ruling, preamble_version: 0, purpose_conflict: "",
      no_preamble: "This project has no stated purpose, so the recommendation wasn't checked against one." };
    m.projectTriage.mockResolvedValue(feed([withRuling({ rulings: [r] })]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(within(card).getByTestId("ruling-no-preamble")).toHaveTextContent(/no stated purpose/);
    expect(within(card).queryByTestId("ruling-purpose-conflict")).not.toBeInTheDocument();
  });

  it("a preamble and no conflict adds nothing, and a ruling made before the preamble was read shows neither", async () => {
    for (const r of [{ ...ruling, preamble_version: 2, purpose_conflict: "", no_preamble: "" },
      { ...ruling, preamble_version: null, purpose_conflict: "", no_preamble: "" }, ruling]) {
      m.projectTriage.mockResolvedValue(feed([withRuling({ rulings: [r] })]));
      const view = renderTriage();
      const card = await screen.findByTestId("recommendation");
      expect(within(card).queryByTestId("ruling-no-preamble")).not.toBeInTheDocument();
      expect(within(card).queryByTestId("ruling-purpose-conflict")).not.toBeInTheDocument();
      view.unmount?.();
    }
  });

  it("a question to be answered first shows nothing of the conflict", async () => {
    const hidden = { ...ruling, answer_first: true, hidden: true, option: undefined, reason: undefined,
      would_change: undefined, sources: undefined, model: undefined };
    m.projectTriage.mockResolvedValue(feed([withRuling({ rulings: [hidden] })]));
    renderTriage();
    expect(await screen.findByTestId("ruling-hidden")).toBeInTheDocument();
    expect(screen.queryByTestId("ruling-purpose-conflict")).not.toBeInTheDocument();
    expect(screen.queryByTestId("ruling-no-preamble")).not.toBeInTheDocument();
  });

  it("asks whether the answer says the same when the server needs to know, then sends it", async () => {
    m.projectTriage.mockResolvedValue(feed([{ ...withRuling(), decision: {
      question: "Which store?", options: [], question_version: "v1", rulings: [] } } as TriageFeedRow]));
    m.answerBlockerText.mockRejectedValueOnce(new Error(JSON.stringify({
      detail: "say whether", rule_id: "ruling.says_same_needed" })));
    renderTriage();
    const user = userEvent.setup();
    await user.type(await screen.findByRole("textbox"), "use the boring one{Enter}");
    const ask = await screen.findByTestId("says-same");
    expect(m.answerBlockerText).toHaveBeenCalledTimes(1);
    await user.click(within(ask).getByRole("button", { name: /Yes, the same/ }));
    await waitFor(() => expect(m.answerBlockerText).toHaveBeenLastCalledWith("GRPH-920", "use the boring one", "v1", true));
  });

  it("says when the arbiter and the asker used the same model, and nothing when they did not", async () => {
    const t = { n: 1, model: "opus", asker_model: "opus", same_model: true, ended: "recommended" };
    m.projectTriage.mockResolvedValue(feed([withRuling({ arbiter_tries: [t] })]));
    const first = renderTriage();
    expect(await screen.findByTestId("same-model")).toHaveTextContent(/same model \(opus\)/);
    first.unmount?.();
  });

  it("says nothing about models when they differ or one is blank", async () => {
    const t = { n: 1, model: "opus", asker_model: "", same_model: false, ended: "recommended" };
    m.projectTriage.mockResolvedValue(feed([withRuling({ arbiter_tries: [t] })]));
    renderTriage();
    await screen.findByTestId("recommendation");
    expect(screen.queryByTestId("same-model")).not.toBeInTheDocument();
  });

  it.each([
    ["accepted", "This recommendation was accepted."],
    ["answered_differently", "The answer given was different."],
    ["passed_on", "The answer was passed on from a session."],
  ] as const)("an answered row says the %s outcome as one sentence with no 'you'", async (outcome, sentence) => {
    const row: TriageAnsweredRow = {
      id: "GRPH-907", kind: "answered", title: "which store?", age_seconds: 120, paths: [],
      question: "Which store?", answer: "redis", by: { agent: null, user: "dana" }, source: null,
      quote: null, answered_by: "answered by dana",
      drain: { status: "not_live", prd: null, message: "" }, rulings: [{ ...ruling, outcome }],
      view: "receipt",
    };
    m.projectTriage.mockResolvedValue(feed([row]));
    renderTriage();
    await userEvent.setup().keyboard("4"); // a receipt is listed under All
    const card = await screen.findByTestId("recommendation");
    expect(card).toHaveTextContent(sentence);
    expect(card.textContent).not.toMatch(/\bYou (answered|passed|accepted)/);
  });

describe("Triage: the approved design's list (GRPH-3344)", () => {
  const question: TriageFeedRow = {
    ...blocker, id: "GRPH-W1", title: "wait: pick a store",
    decision: { question: "Which store?", options: ["A", "B"] },
    question_state: "response_needed", view: "needs_you", group: "blocks",
    blocks: { id: "GRPH-412", title: "Build the store" },
    holds_up: [{ id: "GRPH-412", title: "Build the store", status: "blocked" }],
    rank_reason: "blocks 1 ticket", next_step: "You choose an answer",
    issue: "The store is undecided.", work: "feature",
    prd: { id: "GRPH-P75", title: "Store" },
    outpost: "mac-1", agent: { id: "core-A1", vendor: "anthropic", model: "opus" },
    waiting_on: undefined,
  };

  it("groups Needs you and says each row's next step, rank reason, work, PRD, outpost and bot", async () => {
    m.projectTriage.mockResolvedValue(feed([question, bug]));
    renderTriage();
    const headers = await screen.findAllByTestId("needs-you-group");
    expect(headers.map((h) => h.textContent)).toEqual([
      "Holding up other work · 1", "Everything else for you · 1",
    ]);
    const row = queueOptions()[0];
    expect(row).toHaveTextContent("You choose an answer");
    expect(row).toHaveTextContent("blocks 1 ticket");
    expect(row).toHaveTextContent("Feature · GRPH-P75");
    expect(row).toHaveTextContent("mac-1");
    expect(within(row).getByTestId("agent-face")).toBeInTheDocument();
  });

  it("no recorded model means no bot, not a default one", async () => {
    m.projectTriage.mockResolvedValue(feed([
      { ...question, agent: { id: "core-A1", vendor: "", model: "" } },
    ]));
    renderTriage();
    await waitFor(() => expect(queueOptions()).toHaveLength(1));
    expect(within(queueOptions()[0]).queryByTestId("agent-face")).not.toBeInTheDocument();
  });

  it("the page's waiting number is the Needs-you count, the same number the view tab shows", async () => {
    m.projectTriage.mockResolvedValue(feed([question, bug, blocker]));
    renderTriage();
    await waitFor(() => expect(queueOptions()).toHaveLength(2));
    expect(screen.queryByText(/processed this session/)).toBeNull(); // the waiting number is the tab's
    expect(screen.getByRole("tab", { name: /Needs you\s*2/ })).toBeInTheDocument();
  });

  it("filters by text, work, age and recommendation; Clear filters shows only while one is on", async () => {
    const ruling = {
      id: 7, kind: "recommend" as const, question_version: "v1", answer_first: false,
      hidden: false, outcome: "" as const, option: "A",
    };
    const withRec: TriageFeedRow = {
      ...question, decision: { question: "Which store?", options: ["A", "B"], rulings: [ruling] },
    };
    m.projectTriage.mockResolvedValue(feed([withRec, bug]));
    renderTriage();
    await waitFor(() => expect(queueOptions()).toHaveLength(2));
    const user = userEvent.setup();
    expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();

    await user.type(screen.getByLabelText("Search the queue"), "store");
    expect(queueOptions()).toHaveLength(1);
    expect(queueOptions()[0]).toHaveTextContent("Which store?");
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(queueOptions()).toHaveLength(2);

    await user.selectOptions(screen.getByLabelText("Work"), "not_filed");
    expect(queueOptions()).toHaveLength(1);
    expect(queueOptions()[0]).toHaveTextContent("Crash on empty project");
    await user.click(screen.getByRole("button", { name: "Clear filters" }));

    await user.selectOptions(screen.getByLabelText("Waiting"), "7d");
    expect(queueOptions()).toHaveLength(0); // both rows are hours old, not days
    await user.click(within(screen.getByTestId("filtered-empty")).getByRole("button", { name: "Clear filters" }));

    const rec = screen.getByRole("button", { name: "Has a recommendation" });
    expect(rec).toHaveAttribute("aria-pressed", "false");
    await user.click(rec);
    expect(rec).toHaveAttribute("aria-pressed", "true");
    expect(queueOptions()).toHaveLength(1);
    expect(queueOptions()[0]).toHaveTextContent("Which store?");
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(queueOptions()).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
  });

  it("a second bell click clears the filters and opens its row whatever view is on", async () => {
    function Bell() {
      const nav = useNavigate();
      return <button onClick={() => nav("/p/CORE/triage?item=GRPH-W1")}>bell</button>;
    }
    m.projectTriage.mockResolvedValue(feed([question, bug]));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/p/CORE/triage"]}>
          <ProjectProvider>
            <TriageView />
            <Bell />
          </ProjectProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(queueOptions()).toHaveLength(2));
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Search the queue"), "zzz-no-match");
    expect(queueOptions()).toHaveLength(0);
    await user.click(screen.getByRole("button", { name: "bell" }));
    await waitFor(() => expect(selected()).toHaveTextContent("Which store?"));
    expect(screen.getByLabelText("Search the queue")).toHaveValue("");
    expect(screen.getByRole("tab", { name: /All/ })).toHaveAttribute("aria-selected", "true");
  });
});

describe("Triage: the approved design's detail (GRPH-3343)", () => {
  const ruling = {
    id: 7, kind: "recommend" as const, question_version: "v1", answer_first: false, hidden: false,
    outcome: "" as const, option: "Postgres", reason: "one store to run",
    would_change: "a cache-only workload", model: "opus",
    sources: [{ kind: "memory", ref: "m_store", quote: "postgres everywhere" }],
  };
  const question = (extra: Record<string, unknown> = {}): TriageFeedRow =>
    ({ ...blocker, id: "GRPH-920", view: "needs_you", group: "questions",
      question_state: "response_needed", issue: "The store is undecided.",
      next_step: "You choose an answer", work: "feature", prd: { id: "PRD-7", title: "Store" },
      outpost: "mac-1", agent: { id: "core-A1", vendor: "anthropic", model: "opus" },
      holds_up: [{ id: "GRPH-412", title: "Build the store", status: "blocked" }],
      decision: { question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
        rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null }, ...extra }) as TriageFeedRow;
  const follows = (a: Element, b: Element) =>
    !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

  it("draws state, id, age, title, then the context, issue, holds-up and moves-forward sections in order", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    await screen.findByRole("heading", { name: "Which store?" });
    expect(screen.getByText("Question for you", { selector: "span.rounded-full" })).toBeInTheDocument();
    expect(screen.getByText("GRPH-920")).toBeInTheDocument();
    expect(screen.getByTestId("context-fields")).toBeInTheDocument();
    const issue = screen.getByText("THE ISSUE");
    const holds = screen.getByText("WHAT IT HOLDS UP");
    const moves = screen.getByText("WHAT MOVES IT FORWARD");
    expect(follows(issue, holds)).toBe(true);
    expect(follows(holds, moves)).toBe(true);
    // The arbiter's Accept and the options sit under the next step; snooze and escalate come last.
    const rule = screen.getByTestId("triage-rule");
    expect(follows(moves, screen.getByTestId("recommendation"))).toBe(true);
    expect(follows(screen.getByTestId("recommendation"), screen.getByTestId("answer-options"))).toBe(true);
    expect(follows(rule, screen.getByRole("button", { name: /Send to the project owners/ }))).toBe(true);
    expect(follows(rule, screen.getByRole("button", { name: /Snooze/ }))).toBe(true);
  });

  it("shows the design's context fields, including the outpost, and the asking agent's bot", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    const ctx = await screen.findByTestId("context-fields");
    expect(ctx).toHaveTextContent("Feature");
    expect(ctx).toHaveTextContent("PRD-7 — Store");
    // Vendor colours the bot. It is not the harness, and a missing harness is said.
    expect(ctx).toHaveTextContent("core-A1 · opus · harness not recorded");
    expect(ctx).not.toHaveTextContent("in anthropic");
    expect(ctx.querySelector("[data-face-vendor]")).toHaveAttribute("data-face-vendor", "anthropic");
    expect(ctx).toHaveTextContent("mac-1");
    expect(ctx).not.toHaveTextContent("Affects"); // no links: the field is left out
    expect(within(ctx).getByTestId("agent-face")).toBeInTheDocument();
  });

  it("an asking agent with no recorded model has no bot, and says the model is not recorded", async () => {
    m.projectTriage.mockResolvedValue(feed([question({ agent: { id: "core-A1", vendor: "", model: "" } })]));
    renderTriage();
    const ctx = await screen.findByTestId("context-fields");
    expect(within(ctx).queryByTestId("agent-face")).not.toBeInTheDocument();
    expect(ctx).toHaveTextContent("core-A1 · model not recorded · harness not recorded · vendor not recorded");
  });

  it("a blank vendor is said, not dropped, and is not printed as the harness", async () => {
    m.projectTriage.mockResolvedValue(feed([question({ agent: { id: "core-A1", vendor: "", model: "opus" } })]));
    renderTriage();
    const ctx = await screen.findByTestId("context-fields");
    expect(ctx).toHaveTextContent("core-A1 · opus · harness not recorded · vendor not recorded");
    expect(ctx).not.toHaveTextContent("in anthropic");
    expect(within(ctx).getByTestId("agent-face")).toBeInTheDocument();
    expect(ctx.querySelector("[data-face-vendor]")).toHaveAttribute("data-face-vendor", "");
  });

  it("a recorded harness is shown as the harness, and the vendor is not put in its place", async () => {
    m.projectTriage.mockResolvedValue(feed([question({
      agent: { id: "core-A1", vendor: "anthropic", model: "opus", harness: "claude" } })]));
    renderTriage();
    const ctx = await screen.findByTestId("context-fields");
    expect(ctx).toHaveTextContent("core-A1 · opus in claude");
    expect(ctx).not.toHaveTextContent("harness not recorded");
    expect(ctx).not.toHaveTextContent("in anthropic");
    expect(ctx.querySelector("[data-face-vendor]")).toHaveAttribute("data-face-vendor", "claude");
  });

  it("the arbiter's section is headed 'The arbiter recommends', carries its bot and its own Accept above the options", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(card).toHaveTextContent("The arbiter recommends");
    expect(within(card).getByTestId("agent-face")).toBeInTheDocument();
    // The completed ruling on the feed has a model and no harness or vendor. Both gaps are said.
    expect(within(card).getByTestId("ruling-maker")).toHaveTextContent(
      "Made by an agent (opus · harness not recorded · vendor not recorded). You decide.");
    expect(card.querySelector("[data-face-vendor]")).toHaveAttribute("data-face-vendor", "");
    expect(within(card).getByText("Postgres")).toBeInTheDocument();
    expect(within(card).getByText("one store to run")).toBeInTheDocument();
    const basis = within(card).getByRole("button", { name: "What it's based on" });
    expect(basis).toHaveAttribute("aria-expanded", "false");
    expect(within(card).queryByTestId("ruling-source")).toBeNull();
    fireEvent.click(basis);
    expect(basis).toHaveAttribute("aria-expanded", "true");
    expect(within(card).getByText(/What would change it: a cache-only workload/)).toBeInTheDocument();
    expect(within(card).getByRole("link", { name: "m_store" })).toBeInTheDocument();
    const accept = within(card).getByRole("button", { name: /Accept recommendation/ });
    expect(accept).toBeInTheDocument();
    // It is no longer in the general toolbar: a question has no move toolbar at all.
    expect(screen.queryByRole("toolbar", { name: "Actions" })).not.toBeInTheDocument();
  });

  it("Accept records through acceptRuling with the question version the page showed", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    await userEvent.setup().click(await screen.findByRole("button", { name: /Accept recommendation/ }));
    await waitFor(() => expect(m.acceptRuling).toHaveBeenCalledWith("GRPH-920", 7, "v1"));
  });

  it("the r key still accepts the recommendation", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    await screen.findByRole("button", { name: /Accept recommendation/ });
    await userEvent.setup().keyboard("r");
    await waitFor(() => expect(m.acceptRuling).toHaveBeenCalledWith("GRPH-920", 7, "v1"));
  });

  it("Enter never accepts a recommendation", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    await screen.findByRole("button", { name: /Accept recommendation/ });
    await userEvent.setup().keyboard("{Enter}");
    expect(m.acceptRuling).not.toHaveBeenCalled();
  });

  it("marks the option the arbiter recommends with text, not colour alone", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    const options = await screen.findByTestId("answer-options");
    const marked = within(options).getByTestId("recommended-option");
    expect(marked).toHaveTextContent("Arbiter's answer");
    expect(marked.closest("button")).toHaveTextContent("Postgres");
    expect(within(options).getAllByTestId("recommended-option")).toHaveLength(1);
  });

  it("choosing another option still answers with it", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    const options = await screen.findByTestId("answer-options");
    await userEvent.setup().click(within(options).getByRole("button", { name: /SQLite/ }));
    await waitFor(() => expect(m.answerBlocker).toHaveBeenCalledWith("GRPH-920", "SQLite", "v1"));
  });

  it("a recommendation held back shows neither its text, its Accept nor the marked option", async () => {
    const hidden = { ...ruling, answer_first: true, hidden: true, option: undefined, reason: undefined,
      would_change: undefined, sources: undefined, model: undefined };
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1", rulings: [hidden] } })]));
    renderTriage();
    expect(await screen.findByTestId("ruling-hidden")).toBeInTheDocument();
    expect(screen.queryByText("one store to run")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Accept recommendation/ })).not.toBeInTheDocument();
    expect(screen.queryByTestId("recommended-option")).not.toBeInTheDocument();
  });

  it("a recorded arbiter harness is shown, and a recorded vendor is not left blank on the face", async () => {
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      rulings: [{ ...ruling, harness: "claude", vendor: "anthropic" }] } })]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(within(card).getByTestId("ruling-maker")).toHaveTextContent(
      "Made by an agent (opus in claude). You decide.");
    expect(card).not.toHaveTextContent("harness not recorded");
    expect(card.querySelector("[data-face-vendor]")).toHaveAttribute("data-face-vendor", "claude");
  });

  it("a decline says the arbiter left it to the person in the same section, with no Accept", async () => {
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      rulings: [{ ...ruling, kind: "decline", reason: "a person should weigh this" }] } })]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(within(card).getByTestId("ruling-decline")).toHaveTextContent("a person should weigh this");
    expect(within(card).queryByRole("button", { name: /Accept recommendation/ })).not.toBeInTheDocument();
    expect(screen.queryByTestId("recommended-option")).not.toBeInTheDocument();
  });

  it("a question the arbiter left to the person says so, with no Accept", async () => {
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      rulings: [], arbiter_left_to_person: { reason: "the record does not settle it" } } })]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(within(card).getByTestId("left-to-person")).toHaveTextContent("the record does not settle it");
    expect(within(card).queryByRole("button", { name: /Accept recommendation/ })).not.toBeInTheDocument();
  });

  it("a blocked ticket shows its next step in words and its full original blocker text can be opened", async () => {
    const blocked = { ...blocker, issue: "The decider falls back without telling anyone.",
      reason: "Needs the key API before it can decide.", next_step: "Waiting on GRPH-898" } as TriageFeedRow;
    m.projectTriage.mockResolvedValue(feed([blocked]));
    renderTriage();
    await openAll();
    await screen.findByRole("heading", { name: "Decider falls back silently" });
    // The next step in words is on the row and in the detail's moves-forward line.
    expect(screen.getAllByText("Waiting on GRPH-898").length).toBeGreaterThan(0);
    const details = screen.getByText("Full blocker text").closest("details")!;
    expect(details).not.toHaveAttribute("open");
    await userEvent.setup().click(screen.getByText("Full blocker text"));
    expect(details).toHaveAttribute("open");
    expect(details).toHaveTextContent("Needs the key API before it can decide.");
  });

  it("says what it holds up with each ticket's status, and 'Nothing is waiting on this.' when none", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    const first = renderTriage();
    await screen.findByText("1 ticket is waiting on this.");
    expect(screen.getByText("GRPH-412")).toBeInTheDocument();
    expect(screen.getByText("blocked", { selector: "span.uppercase" })).toBeInTheDocument();
    first.unmount();
    m.projectTriage.mockResolvedValue(feed([bug]));
    renderTriage();
    expect(await screen.findByText("Nothing is waiting on this.")).toBeInTheDocument();
  });
});

describe("Triage: asking agent and arbiter recommendations (GRPH-3345)", () => {
  const ruling = {
    id: 7, kind: "recommend" as const, question_version: "v1", answer_first: false, hidden: false,
    outcome: "" as const, option: "Postgres", reason: "one store to run",
    would_change: "a cache-only workload", model: "opus",
    sources: [{ kind: "memory", ref: "m_store", quote: "postgres everywhere" }],
  };
  const question = (extra: Record<string, unknown> = {}): TriageFeedRow =>
    ({ ...blocker, id: "GRPH-920", view: "needs_you", group: "questions",
      question_state: "response_needed", issue: "The store is undecided.",
      next_step: "You choose an answer", work: "feature", prd: { id: "PRD-7", title: "Store" },
      outpost: "mac-1", agent: { id: "core-A1", vendor: "anthropic", model: "opus" },
      holds_up: [{ id: "GRPH-412", title: "Build the store", status: "blocked" }],
      decision: { question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
        issue: "Two stores exist.", asker_recommendation: { option: "SQLite", reason: "cheaper to run" },
        rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null }, ...extra }) as TriageFeedRow;

  const follows = (a: Element, b: Element) =>
    !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const asking = (rec: object, extra: Record<string, unknown> = {}, row: Record<string, unknown> = {}) =>
    question({ decision: { question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      asker_recommendation: rec, rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null, ...extra }, ...row });
  const draw = (row: TriageFeedRow, props: Record<string, unknown> = {}) => render(
    <MemoryRouter>
      <TriageDetail row={row} actions={actionsFor(row, "prj_core")} onAction={vi.fn()} onAnswerText={vi.fn()} {...props} />
    </MemoryRouter>,
  );
  const askerButton = () => screen.queryByRole("button", { name: /Accept the asking agent's answer/ });
  const line = () => screen.queryByTestId("comparison-line");

  it.each([
    ["the arbiter off", { rulings: [] }, { arbiterOff: true }, ""],
    ["no recommendation coming", { rulings: [] },
      { arbiterOff: false, arbiterNotComing: { state: "not_set_up", text: "x", resume_at: null } }, ""],
    ["looking", { rulings: [] }, { arbiterOff: false }, "The arbiter hasn't answered yet. You can answer now without waiting."],
    ["writing", { rulings: [], arbiter_working: { phase: "writing", model: "opus", harness: "claude" } }, {},
      "The arbiter hasn't answered yet. You can answer now without waiting."],
    ["declined", { rulings: [{ ...ruling, kind: "decline", reason: "yours to weigh" }] }, {}, ""],
    ["left to the person", { rulings: [], arbiter_left_to_person: { reason: "yours to weigh" } }, {}, ""],
  ])("with %s the asking agent's answer has its own Accept", (_, decision, props, sentence) => {
    draw(asking({ option: "SQLite", reason: "cheap" }, decision), props);
    expect(askerButton()).toBeInTheDocument();
    if (sentence) expect(line()).toHaveTextContent(sentence);
    else expect(line()?.textContent ?? "").toBe("");
    expect(screen.getByTestId("asker-recommendation").innerHTML).not.toContain("5.5rem");
  });

  it("a decline says the arbiter left it, with why", () => {
    draw(asking({ option: "SQLite", reason: "cheap" }, { rulings: [{ ...ruling, kind: "decline", reason: "yours to weigh" }] }));
    expect(screen.getByTestId("arbiter-heading")).toHaveTextContent("The arbiter left this to you");
    expect(screen.getByTestId("ruling-decline")).toHaveTextContent("yours to weigh");
  });

  it.each([
    ["different models agree", "haiku", "Postgres", "Two different models reached the same answer."],
    ["the same model agrees", "opus", "Postgres", "Both used the same model, so they may share the same blind spots."],
    ["different models differ", "haiku", "SQLite", "They recommend different answers."],
  ])("compares when %s", (_, model, option, sentence) => {
    draw(asking({ option, reason: "r" }, {}, { agent: { id: "core-A1", vendor: "anthropic", model } }));
    expect(line()?.textContent).toBe(sentence);
  });

  it.each([["Postgres", ""], ["SQLite", "They recommend different answers."]])(
    "says nothing about models when one is not recorded (asker picks %s)", (option, sentence) => {
      draw(asking({ option, reason: "r" }, {}, { agent: { id: "core-A1", vendor: "anthropic", model: "" } }));
      expect(line()?.textContent ?? "").toBe(sentence);
    });

  it("a conflict with the app's purpose shows without opening What it's based on", () => {
    draw(asking({ option: "SQLite", reason: "r" }, { rulings: [{ ...ruling, purpose_conflict: "widens scope" }] }));
    expect(screen.getByTestId("ruling-purpose-conflict")).toHaveTextContent("widens scope");
    expect(screen.queryByText(/What would change it/)).toBeNull();
  });

  it("when they differ, each card has its Accept (r and t) and the page says they differ", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    const asker = await screen.findByTestId("asker-recommendation");
    expect(asker).toHaveTextContent("SQLite");
    expect(asker).toHaveTextContent("cheaper to run");
    expect(asker).toHaveTextContent("The agent that asked recommends");
    // Both are opus here.
    expect(screen.getByTestId("comparison-line"))
      .toHaveTextContent("They recommend different answers even though they used the same model.");
    expect(follows(screen.getByTestId("comparison-line"), screen.getByTestId("recommendation"))).toBe(true);
    expect(follows(screen.getByTestId("recommendation"), asker)).toBe(true);
    expect(follows(asker, screen.getByTestId("answer-options"))).toBe(true);
    expect(screen.getAllByText("The store is undecided.")).toHaveLength(1);
    expect(screen.queryByText("Two stores exist.")).toBeNull();
    expect(within(asker).getByRole("button", { name: /Accept the asking agent's answer/ })).toBeInTheDocument();
    const arbiter = screen.getByTestId("recommendation");
    expect(within(arbiter).getByRole("button", { name: /Accept recommendation/ })).toBeInTheDocument();
    expect(screen.queryByTestId("asker-agrees")).toBeNull();
  });

  it("when they agree, the page shows one card with one Accept", async () => {
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { option: "Postgres", reason: "one store to run here too" },
      rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null } })]));
    renderTriage();
    const card = await screen.findByTestId("recommendation");
    expect(screen.queryByTestId("asker-recommendation")).toBeNull();
    expect(within(card).getByTestId("arbiter-heading")).toHaveTextContent("The arbiter and the agent that asked agree");
    expect(within(card).getByTestId("asker-agrees")).toHaveTextContent("The agent that asked · opus");
    expect(within(card).getByTestId("asker-agrees")).toHaveTextContent("one store to run here too");
    expect(card).toHaveTextContent("The arbiter · opus");
    expect(within(card).getAllByText("Postgres")).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: /Accept/ })).toHaveLength(1);
    expect(within(card).getByRole("button", { name: /Accept this answer/ })).toBeInTheDocument();
    expect(screen.getByTestId("both-option").closest("button")).toHaveTextContent("Postgres");
    expect(screen.queryByTestId("recommended-option")).toBeNull();
    expect(screen.queryByTestId("asker-option")).toBeNull();
  });

  it.each(["r", "t"])("%s on the combined card records the arbiter's recommendation", async (key) => {
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { option: "Postgres", reason: "same pick" },
      rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null } })]));
    renderTriage();
    await screen.findByRole("button", { name: /Accept this answer/ });
    await userEvent.setup().keyboard(key);
    await waitFor(() => expect(m.acceptRuling).toHaveBeenCalledWith("GRPH-920", 7, "v1"));
    expect(m.answerBlocker).not.toHaveBeenCalled();
  });

  it("t records the asking agent's different option through answerBlocker", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    await screen.findByTestId("asker-recommendation");
    await userEvent.setup().keyboard("t");
    await waitFor(() => expect(m.answerBlocker).toHaveBeenCalledWith("GRPH-920", "SQLite", "v1"));
    expect(m.acceptRuling).not.toHaveBeenCalled();
  });

  it("t records the asking agent's own text through answerBlockerText", async () => {
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { text: "neither, use a file", reason: "tiny" },
      rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null } })]));
    renderTriage();
    await screen.findByRole("button", { name: /Accept the asking agent's answer/ });
    await userEvent.setup().keyboard("t");
    await waitFor(() => expect(m.answerBlockerText).toHaveBeenCalledWith("GRPH-920", "neither, use a file", "v1"));
  });

  it("t during playback of the same free text records an agreement", async () => {
    // GRPH-3661: press T on the rendered page while the recommendation is still typing.
    // The answer path is an ordinary text answer; the recorded outcome on the receipt is accepted.
    const same = "neither, use a file stored next to the process so every reader sees the same bytes without a second service to run";
    const reason = "one file is enough for this workload and nothing else is already running here";
    const looking = question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { text: same, reason: "tiny" },
      rulings: [], arbiter_tries: [], arbiter_left_to_person: null,
      arbiter_working: { phase: "looking", model: "opus", harness: "claude" } } });
    const appearingRuling = { ...ruling, option: undefined, text: same, reason };
    const appearing = question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { text: same, reason: "tiny" },
      rulings: [appearingRuling], arbiter_tries: [], arbiter_left_to_person: null } });
    let outcome: "accepted" | "answered_differently" | "" = "";
    const receipt = (): TriageAnsweredRow => ({
      id: "GRPH-920", kind: "answered", title: "which store?", age_seconds: 120, paths: [],
      question: "Which store?", answer: same,
      by: { agent: null, user: "alex" }, source: null, quote: null,
      answered_by: "answered by alex",
      drain: { status: "not_live", prd: null, message: "" },
      rulings: [{ ...appearingRuling, outcome }],
      view: "receipt",
    });
    m.arbiter.mockResolvedValue(arbiterState({ on: true }));
    let calls = 0;
    m.projectTriage.mockImplementation(async () => {
      if (outcome) return feed([receipt()]);
      calls += 1;
      return feed([calls === 1 ? looking : appearing]);
    });
    m.answerBlockerText.mockImplementation(async (...[, answer, questionVersion, saysSame]: unknown[]) => {
      const text = String(answer ?? "");
      expect(questionVersion).toBe("v1");
      expect(saysSame).toBeUndefined();
      const given = text.split(/\s+/).join(" ");
      outcome = given === same.split(/\s+/).join(" ") ? "accepted" : "answered_differently";
      return {};
    });
    vi.stubGlobal("matchMedia", (q: string) => ({
      matches: false, media: q, addEventListener() {}, removeEventListener() {},
    }));
    try {
      renderTriage();
      await screen.findByText("The arbiter is looking", { selector: '[data-testid="arbiter-heading"]' });
      await screen.findByTestId("arbiter-typing", {}, { timeout: 8000 });
      expect(screen.queryByRole("button", { name: /Accept recommendation/ })).toBeNull();
      expect(screen.getByRole("button", { name: /Accept the asking agent's answer/ })).toBeInTheDocument();
      await userEvent.setup().keyboard("t");
      await waitFor(() => expect(m.answerBlockerText).toHaveBeenCalledWith("GRPH-920", same, "v1"));
      expect(m.acceptRuling).not.toHaveBeenCalled();
      await userEvent.setup().keyboard("4");
      expect(await screen.findByTestId("answered-by", {}, { timeout: 5000 })).toBeInTheDocument();
      const card = await screen.findByTestId("recommendation");
      expect(card).toHaveTextContent("This recommendation was accepted.");
      expect(card).not.toHaveTextContent("The answer given was different.");
    } finally {
      vi.unstubAllGlobals();
    }
  }, 15_000);

  it("a held-back ruling does not reveal whether the two agree", async () => {
    const hidden = { ...ruling, answer_first: true, hidden: true, option: undefined, reason: undefined,
      would_change: undefined, sources: undefined, model: undefined };
    m.projectTriage.mockResolvedValue(feed([question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { option: "Postgres", reason: "same pick" },
      rulings: [hidden], arbiter_tries: [], arbiter_left_to_person: null } })]));
    renderTriage();
    expect(await screen.findByTestId("asker-recommendation")).toHaveTextContent("Postgres");
    expect(screen.getByTestId("ruling-hidden")).toBeInTheDocument();
    expect(screen.getByTestId("ruling-hidden")).toHaveTextContent("The arbiter has an answer. Give yours first.");
    expect(screen.queryByTestId("asker-agrees")).toBeNull();
    expect(screen.queryByTestId("comparison-line")).toBeNull();
    expect(screen.queryByTestId("same-answer")).toBeNull();
    expect(screen.queryByTestId("both-option")).toBeNull();
    expect(screen.queryByRole("button", { name: /Accept recommendation/ })).not.toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: /Accept the asking agent's answer/ }));
    await waitFor(() => expect(m.answerBlocker).toHaveBeenCalledWith("GRPH-920", "Postgres", "v1"));
  });

  it("marks each chosen option with whose it is", async () => {
    m.projectTriage.mockResolvedValue(feed([question()]));
    renderTriage();
    const options = await screen.findByTestId("answer-options");
    const arbiter = within(options).getByTestId("recommended-option");
    const asker = within(options).getByTestId("asker-option");
    expect(arbiter).toHaveTextContent("Arbiter's answer");
    expect(arbiter.closest("button")).toHaveTextContent("Postgres");
    expect(asker).toHaveTextContent("Asking agent's answer");
    expect(asker.closest("button")).toHaveTextContent("SQLite");
  });

  it("if agreement arrives while the ticket is open, both cards stay and only one Accept is offered", async () => {
    const open = question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { option: "Postgres", reason: "same pick" },
      rulings: [], arbiter_tries: [], arbiter_left_to_person: null } });
    const agreed = question({ decision: {
      question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
      issue: "Two stores exist.", asker_recommendation: { option: "Postgres", reason: "same pick" },
      rulings: [ruling], arbiter_tries: [], arbiter_left_to_person: null } });
    const onAction = vi.fn();
    const view = render(
      <MemoryRouter>
        <TriageDetail row={open} actions={actionsFor(open, "prj_core")} onAction={onAction} onAnswerText={vi.fn()} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("asker-recommendation")).toBeInTheDocument();
    expect(screen.queryByTestId("recommendation")).toBeNull();
    view.rerender(
      <MemoryRouter>
        <TriageDetail row={agreed} actions={actionsFor(agreed, "prj_core")} onAction={onAction} onAnswerText={vi.fn()} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("asker-recommendation")).toBeInTheDocument();
    expect(screen.getByTestId("recommendation")).toBeInTheDocument();
    expect(screen.queryByTestId("asker-agrees")).toBeNull();
    // The arbiter's Accept arrives when its answer has played out (GRPH-3353).
    await screen.findByRole("button", { name: /Accept recommendation/ }, { timeout: 3000 });
    expect(screen.getAllByRole("button", { name: /Accept/ })).toHaveLength(1);
    expect(screen.getByRole("button", { name: /Accept recommendation/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Accept the asking agent's answer/ })).toBeNull();
    expect(screen.getByTestId("same-answer"))
      .toHaveTextContent("Same answer as the arbiter. Accepting it above accepts both.");
    expect(screen.getByTestId("both-option")).toBeInTheDocument();
  });
});

describe("Triage state words (GRPH-3640)", () => {
  const plain = { ...blocker, decision: undefined } as TriageFeedRow;
  it("a step only the person can take is Your step in Needs you, Blocked elsewhere", () => {
    expect(stateWord(plain, "needs_you")).toBe("Your step");
    expect(stateWord(plain, "waiting")).toBe("Blocked");
    expect(stateWord(plain, "all")).toBe("Blocked");
    expect(stateWord(plain)).toBe("Blocked");
  });
  it("feature requests, enhancements and feedback never say Your step", () => {
    for (const kind of ["feature", "enhancement", "feedback"] as const) {
      const w = stateWord({ kind } as unknown as TriageFeedRow, "needs_you");
      expect(w).not.toBe("Your step");
      expect(["Feature request", "Enhancement", "Feedback"]).toContain(w);
    }
  });
  it("the open ticket's pill is Your step in Needs you and Blocked in All", async () => {
    const step: TriageFeedRow = {
      ...blocker, id: "GRPH-1354", title: "Ship the export", decision: undefined,
      view: "needs_you", group: "blocks", rank_reason: "blocks 1 ticket",
      next_step: "You unblock the export",
    };
    m.projectTriage.mockResolvedValue(feed([step]));
    renderTriage();
    expect(await screen.findByText("Your step", { selector: "span.rounded-full" })).toBeInTheDocument();
    await openAll();
    expect(await screen.findByText("Blocked", { selector: "span.rounded-full" })).toBeInTheDocument();
    expect(screen.queryByText("Your step", { selector: "span.rounded-full" })).not.toBeInTheDocument();
  });
  it("a feature request's open ticket says Feature request, never Your step", async () => {
    m.projectTriage.mockResolvedValue(feed([feature]));
    renderTriage();
    expect(await screen.findByText("Feature request", { selector: "span.rounded-full" })).toBeInTheDocument();
    expect(screen.queryByText("Your step", { selector: "span.rounded-full" })).not.toBeInTheDocument();
  });
  it("a list row bot has eyes and Live's fill for the type of work", async () => {
    const row: TriageFeedRow = {
      ...blocker, id: "GRPH-W9", title: "wait: pick a backend",
      decision: { question: "Which backend?", options: ["A"] },
      view: "needs_you", group: "questions", work: "feature",
      agent: { id: "core-A1", vendor: "anthropic", model: "opus" },
    };
    m.projectTriage.mockResolvedValue(feed([row]));
    renderTriage();
    const listRow = await screen.findByRole("option", { name: /Which backend/ });
    expect(within(listRow).getByTestId("agent-face-eyes")).toBeInTheDocument();
    expect(within(listRow).getByTestId("agent-face")).toHaveAttribute("data-fill", "issue:feature");
  });
});

/** Each named fact once, in the design's order: title, age, next step, work and PRD, then state, id, why ranked. */
function factsOnceInOrder(row: HTMLElement, facts: string[]) {
  const text = row.textContent ?? "";
  let at = -1;
  for (const fact of facts) {
    const i = text.indexOf(fact);
    expect(i, fact).toBeGreaterThan(at);
    expect(text.indexOf(fact, i + fact.length), `${fact} twice`).toBe(-1);
    at = i;
  }
}

describe("Triage list rows say each fact once (GRPH-3640)", () => {
  const blocking: TriageFeedRow = {
    ...blocker, id: "GRPH-1354", title: "Ship the export", age_seconds: 3600, owner: null,
    decision: undefined, waiting_on: undefined, view: "needs_you", group: "blocks",
    rank_reason: "blocks 1 ticket", next_step: "You unblock the export", work: "feature",
    prd: { id: "PRD-9", title: "Exports" }, outpost: "mac-1", agent: null,
    blocks: { id: "GRPH-1353", title: "The waiting export" },
    holds_up: [{ id: "GRPH-1353", title: "The waiting export", status: "blocked" }],
  };
  const question: TriageFeedRow = {
    ...blocker, id: "GRPH-W9", title: "wait: pick a backend", age_seconds: 7200, owner: null,
    waiting_on: undefined, view: "needs_you", group: "questions",
    rank_reason: "a question for you", next_step: "You choose an answer", work: "feature",
    prd: { id: "PRD-7", title: "Catalog" }, outpost: "mac-1",
    agent: { id: "core-A1", vendor: "anthropic", model: "opus" },
    blocks: { id: "GRPH-1353", title: "The waiting export" },
    decision: { question: "Which backend?", options: ["A", "B"] },
  };

  it("a blocking row and a question row each say a fact once, in the design's order", async () => {
    m.projectTriage.mockResolvedValue(feed([blocking, question]));
    renderTriage();
    await waitFor(() => expect(queueOptions()).toHaveLength(2));
    const [blockRow, questionRow] = queueOptions();
    factsOnceInOrder(blockRow, [
      "Ship the export", "1h", "You unblock the export", "Feature", "PRD-9 — Exports",
      "Blocker", "GRPH-1354", "blocks 1 ticket", "unclaimed",
    ]);
    // rank_reason already says it blocks one ticket, so the blocked id is not said again.
    expect(blockRow).not.toHaveTextContent("blocks GRPH-1353");
    expect(blockRow).not.toHaveTextContent("GRPH-1353");
    factsOnceInOrder(questionRow, [
      "Which backend?", "2h", "You choose an answer", "Feature", "PRD-7 — Catalog",
      "Blocker", "GRPH-W9", "a question for you", "blocks GRPH-1353",
    ]);
    // rank_reason already says it is a question, so "needs a decision" is not said again.
    expect(questionRow).not.toHaveTextContent("needs a decision");
  });

  it("names the blocked dependency once, keeping the explanation and the rank", async () => {
    const waiting: TriageFeedRow = {
      ...blocker, id: "CP-905", work: "maintenance", outpost: "Host not recorded",
      waiting_on: { id: "CP-898", title: "Credentials panel", status: "blocked" },
      next_step: "Waiting on CP-898, which is also blocked",
    };
    m.projectTriage.mockResolvedValue(feed([waiting]));
    renderTriage();
    await openAll();
    const row = await within(await screen.findByRole("listbox")).findByRole("option");
    factsOnceInOrder(row, ["Waiting on CP-898, which is also blocked", "CP-905", "waiting on other work", "worker-3"]);
    expect(row.textContent?.match(/CP-898/g)).toHaveLength(1);
  });

  it("keeps the immediate dependency when the next step names a different ticket down the chain", async () => {
    const waiting: TriageFeedRow = {
      ...blocker, next_step: "Waiting on GRPH-8981, which is also blocked",
    };
    m.projectTriage.mockResolvedValue(feed([waiting]));
    renderTriage();
    await openAll();
    const row = await within(await screen.findByRole("listbox")).findByRole("option");
    expect(within(row).getByTestId("row-next-step")).toHaveTextContent("Waiting on GRPH-8981, which is also blocked");
    expect(within(row).getByTestId("row-meta")).toHaveTextContent("waiting on GRPH-898");
  });

  it("shows Your step once when the rank repeats the next step with different casing", async () => {
    const step: TriageFeedRow = {
      ...blocker, view: "needs_you", group: "other", waiting_on: undefined,
      next_step: "Your step", rank_reason: "your step",
    };
    m.projectTriage.mockResolvedValue(feed([step]));
    renderTriage();
    const row = await within(await screen.findByRole("listbox")).findByRole("option");
    factsOnceInOrder(row, ["Your step", "GRPH-905", "worker-3"]);
    expect(row.textContent?.match(/your step/gi)).toHaveLength(1);
  });

  it("nobody alerted, a question, and the PRD link, project link and answered facts stay on the row", async () => {
    const alerted: TriageFeedRow = {
      ...blocker, id: "GRPH-A", title: "Nobody was told", owner: "worker-3",
      view: "needs_you", group: "other", question_state: "response_needed", nobody_alerted: true,
      decision: { question: "Who is on call?", options: ["Ann"] },
      rank_reason: "a question for you", next_step: "You choose an answer",
    };
    const plus: TriageFeedRow = {
      ...blocker, id: "GRPH-B", title: "Also a question", owner: "worker-3",
      view: "needs_you", group: "other",
      also_questions: [{ id: "GRPH-W1", question: "Which store?" }],
      rank_reason: "your step", next_step: "Your step",
    };
    const prdLink: TriageFeedRow = {
      id: "plk_abc123", kind: "prd_link", title: "PRD link request: need the contract",
      age_seconds: 600, paths: [], by: "agent-a (Ann)", reason: "need the contract",
      from: { id: "PAA-P1" }, to: { id: "PBB-P2", title: "B two" }, can_decide: true,
      view: "needs_you", group: "other", rank_reason: "a link to decide",
      next_step: "You accept or decline the link", issue: "need the contract", work: "not_filed",
      prd: { id: "PBB-P2", title: "B two" }, holds_up: [],
      outpost: "No agent has worked on this", agent: null,
    } as TriageFeedRow;
    const projectLink: TriageFeedRow = {
      id: "pjl_abc123", kind: "project_link", title: "Project link request from Ledger",
      age_seconds: 600, paths: [], by: "GRPH-A1", reason: "read across",
      from: { id: "ledger", name: "Ledger" }, to: { id: "prj_core", name: "Core" }, can_decide: true,
      view: "needs_you", group: "other", rank_reason: "a link to decide",
      next_step: "You accept or decline the link", issue: "read across", work: "not_filed",
      prd: null, holds_up: [], outpost: "No agent has worked on this", agent: null,
    } as TriageFeedRow;
    const answered: TriageFeedRow = {
      id: "GRPH-907", kind: "answered", title: "which store?", age_seconds: 120, paths: [],
      question: "Which store?", answer: "redis",
      by: { agent: "GRPH-A7", user: null }, source: { kind: "session", ref: null },
      quote: "the user said redis", answered_by: "answered from session by GRPH-A7",
      drain: { status: "not_live", prd: "GRPH-P75", message: "", command: "" },
      view: "receipt", rank_reason: "answered", next_step: "Answered",
    } as TriageFeedRow;
    m.projectTriage.mockResolvedValue(feed([alerted, plus, prdLink, projectLink, answered]));
    renderTriage();
    await openAll();
    await waitFor(() => expect(queueOptions()).toHaveLength(5));
    const text = (id: string) => queueOptions().find((r) => r.textContent?.includes(id))!;
    expect(text("GRPH-A")).toHaveTextContent("nobody alerted");
    expect(text("GRPH-B")).toHaveTextContent("+ a question");
    expect(text("plk_abc123")).toHaveTextContent("PAA-P1 → PBB-P2 · asked by agent-a (Ann)");
    expect(text("pjl_abc123")).toHaveTextContent("ledger → prj_core · asked by GRPH-A1");
    expect(text("GRPH-907")).toHaveTextContent("answered by GRPH-A7 (agent)");
    expect(within(text("GRPH-907")).getByTestId("row-meta")).toHaveTextContent(/^GRPH-907 · answered by GRPH-A7 \(agent\)$/);
  });

  it("the group count follows the filters", async () => {
    const hold = (id: string, title: string): TriageFeedRow => ({
      ...blocker, id, title, owner: null, decision: undefined, waiting_on: undefined,
      view: "needs_you", group: "blocks", rank_reason: "blocks 1 ticket", next_step: "Your step",
      blocks: { id: "GRPH-1353", title: "Waiting ticket" },
    });
    const other = (id: string, title: string): TriageFeedRow => ({
      ...bug, id, title, group: "other",
    });
    m.projectTriage.mockResolvedValue(feed([
      hold("GRPH-1", "Ship the export"), hold("GRPH-2", "Ship the import"),
      other("CORE-R1", "Crash on empty project"), other("CORE-R2", "Sidebar flicker"),
    ]));
    renderTriage();
    const headers = () => screen.getAllByTestId("needs-you-group").map((h) => h.textContent);
    await waitFor(() => expect(headers()).toEqual([
      "Holding up other work · 2", "Everything else for you · 2",
    ]));
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Search the queue"), "import");
    expect(headers()).toEqual(["Holding up other work · 1"]);
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(headers()).toEqual(["Holding up other work · 2", "Everything else for you · 2"]);
    await user.type(screen.getByLabelText("Search the queue"), "Sidebar");
    expect(headers()).toEqual(["Everything else for you · 1"]);
  });

  it("Asked by is left out on a ticket nobody asked about, and shown where somebody did", async () => {
    const nobody: TriageFeedRow = {
      ...blocker, id: "GRPH-905", title: "Silent fallback", owner: null, decision: undefined,
      agent: null, view: "needs_you", group: "other",
    };
    m.projectTriage.mockResolvedValue(feed([nobody, bug]));
    renderTriage();
    const ctx = await screen.findByTestId("context-fields");
    expect(within(ctx).queryByText("Asked by")).not.toBeInTheDocument();
    expect(ctx).toHaveTextContent("Outpost");
    expect(ctx).toHaveTextContent("No agent has worked on this");
    await userEvent.setup().click(screen.getByRole("option", { name: /Crash on empty project/ }));
    const asked = screen.getByTestId("context-fields");
    expect(within(asked).getByText("Asked by")).toBeInTheDocument();
    expect(asked).toHaveTextContent("dana");
  });
});

describe("Triage negotiation question (GRPH-3679)", () => {
  const q = {
    id: "GRPH-9", kind: "negotiation_question", title: "Contract clause 2 needs a person",
    age_seconds: 60, paths: [], by: "", reason: "", question: "Which text stands?",
    options: ["Linking side's text: Report weekly", "Linked side's text: Report monthly"],
    link_id: "l1", negotiation_id: "n1", clause_id: 2, cause: "rounds",
    from: { id: "ledger", name: "Ledger" }, to: { id: "prj_core" },
    can_decide: false, view: "needs_you", group: "other", rank_reason: "a contract clause to decide",
    next_step: "", issue: "", work: "not_filed", prd: null, holds_up: [], outpost: null, agent: null,
  } as unknown as TriageFeedRow;
  const feed: TriageFeed = { rows: [q], counts: { needs_you: 1, waiting: 0, no_reason: 0, all: 1 }, failed_sources: [] };

  it("an owner chooses a position or writes an answer from Triage", async () => {
    m.myMemberships.mockResolvedValue([{ project_id: "ledger", role: "owner" }, { project_id: "prj_core", role: "owner" }]);
    m.projectTriage.mockResolvedValue(feed);
    const user = userEvent.setup();
    renderTriage();
    expect(await screen.findByTestId("question-card-to")).toHaveTextContent("CORE");
    await user.click(await screen.findByRole("button", { name: "Choose CORE's" }));
    expect(m.answerLinkClause).toHaveBeenCalledWith("l1", { clause_id: 2, option: "to" });
    await user.type(screen.getByLabelText("Or tell both agents what to do"), "Fortnightly");
    await user.click(screen.getByRole("button", { name: "Send to both" }));
    expect(m.answerLinkClause).toHaveBeenCalledWith("l1", { clause_id: 2, text: "Fortnightly" });
  });

  it("a person who owns neither project sees no buttons", async () => {
    m.myMemberships.mockResolvedValue([]);
    m.projectTriage.mockResolvedValue(feed);
    renderTriage();
    expect(await screen.findByTestId("question-owner-decides")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Choose|Send to both/ })).toBeNull();
  });

  it("shows the missing action and names who chose from the answer picks", async () => {
    m.myMemberships.mockResolvedValue([{ project_id: "ledger", role: "owner" }, { project_id: "prj_core", role: "owner" }]);
    m.projectLinks.mockResolvedValue({ results: [{
      id: "l1", forward_actions: ["read_prds"], back_actions: [],
      actions: {
        forward: [{ action: "open_tickets", words: "open tickets", on: false, can_turn_on: true, can_turn_off: false, held_off_by_rule: null }],
        back: [{ action: "open_tickets", words: "open tickets", on: false, can_turn_on: true, can_turn_off: false, held_off_by_rule: null }],
      },
    }] });
    m.answerLinkClause.mockResolvedValue({ settled: false, picks: [{ user_id: "u1", user: "Ana", chosen_side: "from" }] });
    m.projectTriage.mockResolvedValue({ ...feed, rows: [{ ...q, cause: "action_off", action: "open_tickets" }] });
    const user = userEvent.setup();
    renderTriage();
    expect(await screen.findByTestId("question-missing-action")).toHaveTextContent("Open tickets");
    await user.click(await screen.findByRole("button", { name: "Choose Ledger's" }));
    expect(await screen.findByTestId("question-chosen-from")).toHaveTextContent("Chosen by Ana");
  });
});
