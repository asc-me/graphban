import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { ProjectProvider } from "@/features/ProjectContext";
import { TriageView } from "@/features/triage/TriageView";
import type { TriageAnsweredRow } from "@/lib/types";
import "@/index.css";

/**
 * GRPH-3343: the real Triage detail pane with the app's CSS and a stubbed `/api`, so
 * `e2e/triage-detail-layout.play.ts` can measure the approved design's section order and
 * phone-width layout in a real browser (jsdom has no layout). Serves a question with an
 * arbiter recommendation, a blocked ticket, a bug and an answered question.
 */
const PROJECT = {
  id: "p1", name: "Core Platform", tag: "CP", accent: "#c6f24e", visibility: "private", description: "",
  share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "", credential_id: null,
  model_override: "", memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};
const LINE = { id: "line1", title: "Maintenance" };
// Neither the recommended answer nor its source has a space to wrap at.
const STORE = "storage.export.primary.tenant.application.regional.cluster.production.postgres";
const SOURCE_REF = "m_store_export_primary_tenant_application_regional_cluster_production_postgres";
const QUESTION = {
  id: "CP-W1", kind: "blocker", title: "wait: pick a store", age_seconds: 7200, paths: ["server/store.py"],
  owner: "core-A1", blocked_seconds: 7200, reason: "The store is undecided.",
  question_state: "response_needed", view: "needs_you", group: "questions",
  rank_reason: "blocks 1 ticket", next_step: "You choose an answer", issue: "The store is undecided.",
  work: "feature", prd: { id: "CP-P12", title: "Storage" },
  affects: [{ id: "CP-412", title: "Build the store", prd: "CP-P12" }],
  holds_up: [{ id: "CP-412", title: "Build the store", status: "blocked" }],
  outpost: "mac-1", agent: { id: "core-A1", vendor: "anthropic", model: "opus" },
  blocks: { id: "CP-412", title: "Build the store" },
  decision: {
    question: "Which store should the export use?", options: [STORE, "SQLite"], question_version: "v1",
    asker_recommendation: { option: "SQLite", reason: "Small local files." },
    rulings: [{
      id: 7, kind: "recommend", question_version: "v1", answer_first: false, hidden: false, outcome: "",
      option: STORE, reason: "One store to run, and the board already reads from it.",
      would_change: "a cache-only workload", model: "opus",
      sources: [{ kind: "memory", ref: SOURCE_REF, quote: "postgres everywhere" }],
    }],
    arbiter_tries: [], arbiter_left_to_person: null,
  },
};
const BLOCKED = {
  id: "CP-905", kind: "blocker", title: "Decider falls back silently", age_seconds: 90000,
  paths: ["server/decider.py"], owner: "worker-3", blocked_seconds: 90000,
  reason: "Needs the key API before it can decide, and the credentials panel has not landed.",
  view: "waiting", rank_reason: "waiting on other work", next_step: "Waiting on CP-898, which is also blocked",
  issue: "The decider falls back without telling anyone.", work: "maintenance", prd: null,
  affects: [], holds_up: [], outpost: "Host not recorded", agent: null,
  waiting_on: { id: "CP-898", title: "Credentials panel", status: "blocked" },
};
const BUG = {
  id: "CP-R31", kind: "bug", title: "Export to CSV drops the last row", age_seconds: 5400, paths: [],
  by: "dana", votes: 4, source: "Public form",
  body: "Exporting a 120-row board gives a CSV with 119 rows. The last item is always missing.",
  duplicate: null, suggested_prd: null, view: "needs_you", group: "other", rank_reason: "needs triage",
  next_step: "You accept or decline this request",
  issue: "Exporting a 120-row board gives a CSV with 119 rows.", work: "not_filed", prd: null,
  affects: [], holds_up: [], outpost: "No agent has worked on this", agent: null,
};
const ANSWERED: TriageAnsweredRow = {
  id: "CP-W2", kind: "answered", title: "Which cache should we use?", age_seconds: 120, paths: [],
  question: "Which cache should we use?", answer: "Redis",
  by: { agent: "core-A1", user: null }, source: { kind: "session", ref: null },
  quote: "Use Redis", answered_by: "answered from session by core-A1",
  drain: { status: "not_live", prd: null, message: "No drain is running.", command: "gban fleet until" },
  view: "receipt", rank_reason: "answered", next_step: "Answered",
};
const ROWS = [QUESTION, BUG, BLOCKED, ANSWERED];
function answer(method: string, path: string): unknown {
  if (path === "/api/projects/p1/line") return LINE;
  if (path === "/api/projects/p1/arbiter") {
    return { project_id: "p1", on: false, mode: "follow", can_change: true, standards: false, max_tries: 2, wanted: [] };
  }
  if (path === "/api/projects/p1/rulings/summary") {
    return { project_id: "p1", decides_nothing: "These numbers do not let the arbiter decide anything.", kinds: [] };
  }
  if (path === "/api/projects/p1/triage") {
    return {
      rows: ROWS,
      counts: { needs_you: 2, waiting: 1, no_reason: 0, all: ROWS.length },
      failed_sources: [],
    };
  }
  if (path.endsWith("/comments")) return [];
  if (path === "/api/config") return { hosted_mode: false };
  if (path.startsWith("/api/projects")) return [PROJECT];
  return null;
}
window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href);
  const body = answer((init?.method ?? "GET").toUpperCase(), url.pathname);
  return new Response(JSON.stringify(body ?? { detail: "not served by the harness" }), { status: body === null ? 404 : 200, headers: { "Content-Type": "application/json" } });
};
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={["/p/CP/triage"]}>
      <ProjectProvider><TriageView /></ProjectProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
