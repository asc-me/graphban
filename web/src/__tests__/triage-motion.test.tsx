import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { ProjectProvider } from "@/features/ProjectContext";
import { TriageDetail } from "@/features/triage/TriageDetail";
import { TriageView } from "@/features/triage/TriageView";
import { actionsFor } from "@/features/triage/actions";
import type { Project, TriageFeed, TriageFeedRow, TriageRuling } from "@/lib/types";

/** GRPH-3353: the Motion section of "Triage design: clear tickets". */
const core = {
  id: "prj_core", name: "Core", tag: "CORE", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "", memory_auto_reject: true,
  memory_write_mode: "review", memory_llm_judge: false, agent_adjudication: false,
  allow_self_review: false,
} as Project;

const ruling: TriageRuling = {
  id: 1, kind: "recommend", question_version: "v1", answer_first: false, hidden: false, outcome: "",
  option: "Postgres", reason: "It is what the project already runs.", model: "opus", harness: "claude",
};

type Extra = Record<string, unknown>;
const question = (decision: Extra = {}, id = "GRPH-920"): TriageFeedRow => ({
  id, kind: "blocker", title: `Which store ${id}`, age_seconds: 60, paths: [], owner: "worker-3",
  blocked_seconds: 60, reason: "needs a decision", view: "needs_you", group: "other",
  rank_reason: "needs a decision", next_step: "You answer the question", issue: "Two stores exist.",
  work: "not_filed", prd: null, holds_up: [], outpost: "none",
  agent: { id: "worker-3", model: "sonnet", harness: "claude", vendor: "anthropic" },
  decision: {
    question: "Which store?", options: ["Postgres", "SQLite"], question_version: "v1",
    asker_recommendation: { option: "SQLite", reason: "simpler" },
    rulings: [], arbiter_tries: [], arbiter_left_to_person: null, ...decision,
  },
} as TriageFeedRow);

const looking = question({ arbiter_working: { phase: "looking", model: "opus", harness: "claude" } });
const writing = question({ arbiter_working: { phase: "writing", model: "opus", harness: "claude" } });
const answered = question({ rulings: [ruling] });

const m = vi.hoisted(() => ({
  projectTriage: vi.fn(), answerBlocker: vi.fn(), acceptRuling: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  api: {
    projects: vi.fn(async () => [core]),
    line: vi.fn(async () => null),
    arbiter: vi.fn(async () => ({ can_change: false, on: true, wanted: [] })),
    ...m,
  },
  refusalRule: () => null,
}));

const feed = (rows: TriageFeedRow[]): TriageFeed => ({
  rows, counts: { needs_you: rows.length, waiting: 0, no_reason: 0, all: rows.length }, failed_sources: [],
});

const detail = (row: TriageFeedRow) => (
  <MemoryRouter>
    <TriageDetail row={row} actions={actionsFor(row, "prj_core")} onAction={vi.fn()} onAnswerText={vi.fn()} />
  </MemoryRouter>
);

const triageClient = () => new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 15_000 } } });

function renderView(qc = triageClient()) {
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/CORE/triage"]}>
        <ProjectProvider><TriageView /></ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const card = () => screen.getByTestId("recommendation");
const accept = () => screen.queryByRole("button", { name: /Accept recommendation/ });
const rowBots = () => within(screen.getByRole("listbox")).getAllByTestId("triage-bot");
const selectedRow = () => document.querySelector('[role="option"][aria-selected="true"]');
const bot = (inside: HTMLElement) => within(inside).getByTestId("triage-bot");

function reduceMotion() {
  vi.stubGlobal("matchMedia", (q: string) => ({
    matches: q.includes("reduce"), addEventListener() {}, removeEventListener() {},
  }));
}

beforeEach(() => {
  vi.clearAllMocks();
  m.projectTriage.mockResolvedValue(feed([answered, question({ rulings: [ruling] }, "GRPH-921")]));
  m.answerBlocker.mockResolvedValue({});
  m.acceptRuling.mockResolvedValue({});
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("bot motion", () => {
  it("blinks every Triage bot and hops the open row and its Asked by bot", async () => {
    renderView();
    const context = await screen.findByTestId("context-fields");
    const queue = within(screen.getByRole("listbox"));
    const open = bot(queue.getByRole("option", { selected: true }));
    const closed = bot(queue.getByRole("option", { selected: false }));
    const askedBy = bot(context);

    for (const hopping of [open, askedBy]) {
      expect(hopping).toHaveAttribute("data-hop", "true");
      expect(hopping.querySelector(".triage-hop")).toBeInTheDocument();
    }
    expect(closed).not.toHaveAttribute("data-hop");
    expect(closed.querySelector(".triage-hop")).toBeNull();

    for (const face of screen.getAllByTestId("agent-face")) {
      expect(face.closest(".triage-blink")).toBeInTheDocument();
    }
  });

  it("leaves a themed agent face outside Triage free of motion wrappers", () => {
    render(<ThemedAgentFace vendor="claude" model="sonnet" />);
    expect(screen.getByTestId("agent-face").closest(".triage-bot")).toBeNull();
  });
});

describe("the arbiter's card", () => {
  it("looking bobs its bot and shimmers, writing says so, and neither offers Accept", () => {
    const view = render(detail(looking));
    expect(screen.getByTestId("arbiter-heading")).toHaveTextContent("The arbiter is looking");
    expect(bot(card())).toHaveAttribute("data-bob", "true");
    expect(bot(card()).querySelector(".triage-bob")).toBeInTheDocument();
    expect(screen.getByTestId("arbiter-placeholder").children).toHaveLength(2);
    expect(screen.getByTestId("arbiter-placeholder").querySelectorAll(".triage-shimmer")).toHaveLength(2);
    expect(screen.getByTestId("arbiter-live")).toHaveAttribute("aria-live", "polite");
    expect(screen.getByTestId("arbiter-live")).toHaveTextContent("The arbiter is looking");
    expect(accept()).toBeNull();
    expect(screen.getByRole("button", { name: /Postgres/ })).toBeEnabled();
    view.rerender(detail(writing));
    expect(screen.getByTestId("arbiter-heading")).toHaveTextContent("The arbiter is writing");
    expect(screen.getByTestId("writing-dots")).toHaveTextContent("...");
    expect(screen.getByTestId("arbiter-live")).toHaveTextContent("The arbiter is writing");
  });

  it("plays an arriving answer out, then offers Accept and says it once", () => {
    vi.useFakeTimers();
    const view = render(detail(looking));
    const height = card().className;
    expect(height).toContain("h-64");
    view.rerender(detail(answered));
    act(() => { vi.advanceTimersByTime(100); });
    const typing = screen.getByTestId("arbiter-typing");
    expect(typing).toHaveAttribute("aria-hidden", "true");
    expect(typing.textContent).toContain("Postgr");
    expect(typing.textContent).not.toContain("already runs");
    expect(accept()).toBeNull();
    expect(screen.queryByTestId("recommended-option")).toBeNull();
    // Nothing is announced part-way, and the person can still answer.
    expect(screen.getByTestId("arbiter-live")).toHaveTextContent(/^$/);
    expect(screen.getByRole("button", { name: /SQLite/ })).toBeEnabled();
    act(() => { vi.advanceTimersByTime(2000); });
    expect(screen.queryByTestId("arbiter-typing")).toBeNull();
    expect(accept()).not.toBeNull();
    expect(screen.getByTestId("arbiter-live")).toHaveTextContent(
      "The arbiter recommends: Postgres. It is what the project already runs.");
    expect(card().className).toBe(height);
  });

  it("shows the whole answer at once on a ticket opened after it", () => {
    render(detail(answered));
    expect(screen.queryByTestId("arbiter-typing")).toBeNull();
    expect(accept()).not.toBeNull();
    expect(card().className).not.toContain("h-64");
  });

  it("appears whole under reduced motion", () => {
    reduceMotion();
    const view = render(detail(looking));
    view.rerender(detail(answered));
    expect(screen.queryByTestId("arbiter-typing")).toBeNull();
    expect(accept()).not.toBeNull();
  });
});

describe("answering", () => {
  it("sends at once, runs the asking agent off, then says Answered", async () => {
    let done: (v: object) => void = () => {};
    m.answerBlocker.mockReturnValue(new Promise((r) => { done = r; }));
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: /SQLite/ }));
    expect(m.answerBlocker).toHaveBeenCalledWith("GRPH-920", "SQLite", "v1");
    expect(rowBots()[0]).toHaveAttribute("data-move", "run");
    expect(bot(screen.getByTestId("context-fields"))).toHaveClass("triage-run");
    expect(rowBots()[1]).not.toHaveAttribute("data-move");
    expect(bot(card())).not.toHaveAttribute("data-move");
    // Not "Answered" until the server has taken it.
    expect(screen.queryByText("Answered", { selector: "span.text-st-done" })).toBeNull();
    await act(async () => done({}));
    expect(screen.getByText("Answered", { selector: "span.text-st-done" })).toBeInTheDocument();
    await waitFor(() => expect(m.projectTriage).toHaveBeenCalledTimes(2), { timeout: 2000 });
  });

  it("accepting the arbiter's answer also jumps its bot", async () => {
    m.acceptRuling.mockReturnValue(new Promise(() => {}));
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: /Accept recommendation/ }));
    expect(bot(card())).toHaveAttribute("data-move", "jump");
    expect(bot(card())).toHaveClass("triage-jump");
    expect(rowBots()[0]).toHaveAttribute("data-move", "run");
  });

  it("accepting an answer they agree on jumps both before the asking agent runs", async () => {
    m.projectTriage.mockResolvedValue(feed([question({
      rulings: [ruling], asker_recommendation: { option: "Postgres", reason: "same" },
    })]));
    m.acceptRuling.mockReturnValue(new Promise(() => {}));
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: /Accept this answer/ }));
    const both = within(card()).getAllByTestId("triage-bot");
    expect(both.map((b) => b.getAttribute("data-move"))).toEqual(["jump", "jump-run"]);
    expect(both[0]).toHaveClass("triage-jump");
    expect(both[1]).toHaveClass("triage-jump-run");
    expect(rowBots()[0]).toHaveAttribute("data-move", "jump-run");
  });

  it("can move to another ticket during the motion", async () => {
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: /SQLite/ }));
    fireEvent.click(within(screen.getByRole("listbox")).getAllByRole("option")[1]);
    await waitFor(() => expect(m.projectTriage).toHaveBeenCalledTimes(2), { timeout: 2000 });
    expect(selectedRow()).toHaveTextContent("GRPH-921");
  });

  it("keeps the ticket open and says why when the server refuses", async () => {
    m.answerBlocker.mockRejectedValue(new Error("the question was withdrawn"));
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: /SQLite/ }));
    expect(await screen.findByText(/the question was withdrawn/)).toBeInTheDocument();
    expect(selectedRow()).toHaveTextContent("GRPH-920");
    expect(rowBots()[0]).not.toHaveAttribute("data-move");
  });

  it("moves nothing under reduced motion", async () => {
    reduceMotion();
    m.answerBlocker.mockReturnValue(new Promise(() => {}));
    renderView();
    fireEvent.click(await screen.findByRole("button", { name: /SQLite/ }));
    expect(rowBots()[0]).not.toHaveAttribute("data-move");
  });
});

describe("waiting on the arbiter", () => {
  it("re-reads the open ticket until the answer is in, leaving the queue as it was", async () => {
    const other = question({ rulings: [ruling] }, "GRPH-921");
    m.projectTriage.mockResolvedValueOnce(feed([looking, other])).mockResolvedValue(feed([other, answered]));
    renderView();
    await screen.findByText("The arbiter is looking", { selector: '[data-testid="arbiter-heading"]' });
    await screen.findByRole("button", { name: /Accept recommendation/ }, { timeout: 5000 });
    const rows = within(screen.getByRole("listbox")).getAllByRole("option");
    expect(rows[0]).toHaveTextContent("GRPH-920");
  }, 10_000);

  it("drops looking, and its answer controls, when a fresh read no longer has the question", async () => {
    m.projectTriage.mockResolvedValueOnce(feed([looking])).mockResolvedValue(feed([]));
    renderView();
    await screen.findByTestId("arbiter-placeholder");
    await waitFor(() => expect(m.projectTriage).toHaveBeenCalledTimes(2), { timeout: 5000 });
    await waitFor(() => expect(screen.queryByTestId("arbiter-placeholder")).toBeNull());
    expect(screen.queryByRole("button", { name: /Postgres/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /SQLite/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Accept recommendation/ })).toBeNull();
  }, 10_000);

  it("shows a saved answer whole on returning to a cached first ticket", async () => {
    const qc = triageClient();
    qc.setQueryData(["triage-feed", core.id], feed([looking]));
    m.projectTriage.mockResolvedValue(feed([answered]));
    renderView(qc);
    await within(await screen.findByRole("listbox")).findByRole("option", { selected: true });
    expect(screen.queryByTestId("arbiter-placeholder")).toBeNull();
    await screen.findByRole("button", { name: /Accept recommendation/ });
    expect(screen.queryByTestId("arbiter-typing")).toBeNull();
    expect(screen.getByText("It is what the project already runs.")).toBeInTheDocument();
    expect(card().className).not.toContain("h-64");
  });

  it("reads again when a previous visit's watch still says looking", async () => {
    const qc = triageClient();
    qc.setQueryData(["triage-feed", core.id], feed([looking]));
    m.projectTriage.mockResolvedValueOnce(feed([looking])).mockResolvedValue(feed([answered]));
    const first = renderView(qc);
    await screen.findByTestId("arbiter-placeholder");
    first.unmount();

    renderView(qc);
    await screen.findByRole("button", { name: /Accept recommendation/ });
    expect(screen.getByText("It is what the project already runs.")).toBeInTheDocument();
    expect(m.projectTriage).toHaveBeenCalledTimes(2);
  });

  it("opens a ticket whose answer was already saved without replaying looking", async () => {
    const stale = question({ arbiter_working: { phase: "looking", model: "opus", harness: "claude" } }, "GRPH-921");
    const saved = question({ rulings: [ruling] }, "GRPH-921");
    m.projectTriage.mockResolvedValueOnce(feed([answered, stale])).mockResolvedValue(feed([answered, saved]));
    renderView();
    await screen.findByRole("button", { name: /Accept recommendation/ });
    fireEvent.click(within(screen.getByRole("listbox")).getAllByRole("option")[1]);
    expect(selectedRow()).toHaveTextContent("GRPH-921");
    // The listed row still says looking. That read is from before the open, so it is not shown.
    expect(screen.queryByTestId("arbiter-placeholder")).toBeNull();
    expect(screen.queryByTestId("arbiter-typing")).toBeNull();
    await screen.findByRole("button", { name: /Accept recommendation/ });
    expect(screen.queryByTestId("arbiter-typing")).toBeNull();
    // Opened with the answer already saved: the card is the whole answer, not the held playout height.
    expect(screen.getByTestId("recommendation").className).not.toContain("h-64");
    expect(screen.getByTestId("arbiter-heading")).toHaveTextContent("The arbiter recommends");
    expect(screen.getByText("It is what the project already runs.")).toBeInTheDocument();
  });

  it("drops looking when the fresh row no longer carries a blocker decision", async () => {
    const plain = { ...looking, decision: undefined } as TriageFeedRow;
    m.projectTriage.mockResolvedValueOnce(feed([looking])).mockResolvedValue(feed([plain]));
    renderView();
    await screen.findByTestId("arbiter-placeholder");
    await waitFor(() => expect(screen.queryByTestId("arbiter-placeholder")).toBeNull(), { timeout: 5000 });
    expect(screen.queryByRole("button", { name: /Postgres/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /SQLite/ })).toBeNull();
  }, 10_000);

  it("plays out an answer that arrives after the ticket was opened on looking", async () => {
    const stale = question({ arbiter_working: { phase: "looking", model: "opus", harness: "claude" } }, "GRPH-921");
    const saved = question({ rulings: [ruling] }, "GRPH-921");
    m.projectTriage
      .mockResolvedValueOnce(feed([answered, stale]))
      .mockResolvedValueOnce(feed([answered, stale]))
      .mockResolvedValue(feed([answered, saved]));
    renderView();
    await screen.findByRole("button", { name: /Accept recommendation/ });
    fireEvent.click(within(screen.getByRole("listbox")).getAllByRole("option")[1]);
    await screen.findByTestId("arbiter-placeholder");
    await screen.findByTestId("arbiter-typing", {}, { timeout: 8000 });
    expect(accept()).toBeNull();
    await screen.findByRole("button", { name: /Accept recommendation/ }, { timeout: 5000 });
  }, 15_000);
});

describe("styles", () => {
  it("stops every Triage animation under reduced motion", () => {
    const css = readFileSync("src/components/kit/kit.css", "utf8");
    const animated = [...css.matchAll(/^\.(triage-[a-z-]+) \{[^}]*animation:/gm)].map((x) => x[1]);
    expect(animated.length).toBeGreaterThan(5);
    // Every reduced-motion block counts: other kit animations add their own after Triage's.
    const blocks = css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(
      /@media \(prefers-reduced-motion: reduce\) \{((?:[^{}]*\{[^{}]*\})*)\s*\}/g);
    const stopped = [...blocks].flatMap((block) => [...block[1].matchAll(/([^{}]+)\{([^}]*)\}/g)])
      .filter((rule) => /animation:\s*none/.test(rule[2]))
      .flatMap((rule) => rule[1].split(",").map((s) => s.trim()));
    for (const name of animated) expect(stopped).toContain(`.${name}`);
  });
});
