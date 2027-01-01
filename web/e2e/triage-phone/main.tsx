import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import "@fontsource/ibm-plex-sans/400.css";
import { AppFrame } from "@/components/shell/AppFrame";
import { AuthProvider } from "@/features/auth/AuthContext";
import { TriageView } from "@/features/triage/TriageView";
import "@/index.css";

/**
 * GRPH-3662: the real Triage page inside the real app frame at phone width, with a stubbed
 * `/api`. The question carries a long recommendation, so reading and accepting it on a
 * phone needs the question pane to have a real height of its own.
 */
const PROJECT = {
  id: "p1", name: "Core Platform", tag: "CP", accent: "#c6f24e", visibility: "private", description: "",
  share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "", credential_id: null,
  model_override: "", memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};
const USER = {
  id: "u1", name: "Pat Example", handle: "pat", email: "pat@example.test",
  avatar: "#6aa", initials: "PE", license_current: true,
};
const LINE = { id: "line1", title: "Maintenance" };
const STORE = "storage.export.primary.tenant.application.regional.cluster.production.postgres";
const SOURCE_REF = "m_store_export_primary_tenant_application_regional_cluster_production_postgres";
const LONG_REASON = [
  "One store to run, and the board already reads from it.",
  "The export job writes rows the board reads back on every refresh, so a second store would need a copy step and a way to reconcile rows that change while an export is running.",
  "The regional replication setup already covers this table, and its restore path has been exercised in the last two release rehearsals.",
  "A local SQLite file would be simpler to start with, but it would split the read path and make the export lose rows whenever the board and the exporter disagree.",
  "Keeping one store also lets the retention job and the backup policy stay in one place, which is less to operate on a small team.",
].join(" ");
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
      option: STORE, reason: LONG_REASON,
      would_change: "a cache-only workload", model: "opus",
      sources: [{ kind: "memory", ref: SOURCE_REF, quote: "postgres everywhere" }],
    }],
    arbiter_tries: [], arbiter_left_to_person: null,
  },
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
const ROWS = [QUESTION, BUG];

function answer(path: string): unknown {
  if (path === "/api/auth/me") return USER;
  if (path === "/api/me/alerts") return { alerts: [], unread: 0 };
  if (path === "/api/sync/status") return { cloud_url: "" };
  if (path === "/api/config") return { hosted_mode: false };
  if (path === "/api/auth/me/onboarding") return { onboarding: { quickstart_finished_at: "2026-01-01T00:00:00Z", tour_completed_at: "2026-01-01T00:00:00Z", tour_offered_at: "2026-01-01T00:00:00Z" } };
  if (path === "/api/projects") return [PROJECT];
  if (path === "/api/auth/me/memberships") return [{ project_id: PROJECT.id, project_name: PROJECT.name, accent: "", role: "member", access: "write" }];
  if (path === "/api/projects/p1/line") return LINE;
  if (path === "/api/projects/p1/arbiter") {
    return { project_id: "p1", on: false, mode: "follow", can_change: true, standards: false, max_tries: 2, wanted: [] };
  }
  if (path === "/api/projects/p1/rulings/summary") {
    return { project_id: "p1", decides_nothing: "These numbers do not let the arbiter decide anything.", kinds: [] };
  }
  if (path === "/api/projects/p1/triage") {
    return { rows: ROWS, counts: { needs_you: 2, waiting: 0, no_reason: 0, all: ROWS.length }, failed_sources: [] };
  }
  if (path.endsWith("/answer")) {
    return { answered_by: "answered here by pat", quote: null, drain: { status: "not_live", prd: null, message: "No drain is running.", command: "gban fleet until" } };
  }
  if (path.endsWith("/comments")) return [];
  if (path === "/api/platform") return { effective_chat_provider: "anthropic" };
  if (path.startsWith("/api/events")) return { results: [], total: 0, limit: 50, offset: 0, has_more: false };
  if (path.startsWith("/api/projects/p1/setup")) return null;
  return [];
}

const calls: { method: string; path: string; body?: unknown }[] = [];
(window as unknown as { __calls: typeof calls }).__calls = calls;

window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href);
  const method = (init?.method ?? "GET").toUpperCase();
  if (url.pathname.endsWith("/answer")) {
    calls.push({ method, path: url.pathname, body: init?.body ? JSON.parse(String(init.body)) : undefined });
  }
  const body = answer(url.pathname);
  return new Response(JSON.stringify(body ?? { detail: "not served by the harness" }), {
    status: body === null ? 404 : 200,
    headers: { "Content-Type": "application/json" },
  });
};

localStorage.setItem("al_refresh", "stub");

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={["/p/CP/triage"]}>
      <AuthProvider>
        <Routes>
          <Route element={<AppFrame />}>
            <Route path="/p/:tag/triage" element={<TriageView />} />
          </Route>
        </Routes>
      </AuthProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
