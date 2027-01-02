import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { LinkView } from "@/features/links/LinkView";
import { ProjectProvider } from "@/features/ProjectContext";
import "@/index.css";

/**
 * GRPH-3678: the real link page with the app's CSS and a stubbed `/api`, so `e2e/link-page.play.ts`
 * can measure it at 390 px, check reduced motion, and watch a new turn arrive (jsdom has no layout
 * and no animations). `window.__addTurn()` makes the next poll carry one more turn.
 */
const mk = (id: string, name: string, tag: string) => ({
  id, name, tag, accent: "#c6f24e", visibility: "private", description: "",
  share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "", credential_id: null,
  model_override: "", memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
});
const PROJECTS = [mk("p1", "Core Platform", "CP"), mk("p2", "A ledger project with a rather long name indeed", "LEDG")];
const turns = [
  { id: 1, round: 1, side: "from", verb: "propose", text: "Pay within thirty days of every invoice, without exception or any long-winded extension", reason: "", at: null },
];
function linkPage() {
  return {
    link: { id: "l1", from_project_id: "p1", to_project_id: "p2" },
    state: "negotiating", now: "The two agents are agreeing the contract",
    from_project: { id: "p1", name: "Core Platform", tag: "CP", accent: "#c6f24e" },
    to_project: { id: "p2", name: "A ledger project with a rather long name indeed", tag: "LEDG", accent: "#4fd6c4" },
    steps: [
      { key: "linked", label: "Linked", done: true, current: false },
      { key: "agree", label: "Agents agree", done: false, current: true },
      { key: "sign", label: "You sign", done: false, current: false },
      { key: "in_force", label: "In force", done: false, current: false },
    ],
    asked: { forward_actions: [], back_actions: [], agree_contract: true },
    negotiation: { id: "n1", state: "running", turn_side: "to", rounds: turns.length, send_back_note: "" },
    agents: [
      { side: "from", project_id: "p1", model: "claude-opus", machine: "", doing: "Waiting for its turn", its_turn: false },
      { side: "to", project_id: "p2", model: "claude-opus", machine: "a-machine-with-a-long-name", doing: "Writing", its_turn: true },
    ],
    clauses: [{ id: 1, position: 1, text: "Pay within thirty days of every invoice", state: "open", accepted_by: ["from"], turns }],
    clauses_agreed: 0, signatures: [], not_running: null, contract: null, setup_machine: false,
  };
}
(window as unknown as { __addTurn: () => void }).__addTurn = () =>
  turns.push({ id: turns.length + 1, round: turns.length + 1, side: "to", verb: "counter", text: "Thirty days, with a week of grace", reason: "Cash flow", at: null });
function answer(path: string): unknown {
  if (path === "/api/auth/me/memberships") return [];
  if (path === "/api/config") return { hosted_mode: false };
  if (path === "/api/project-links/l1") return linkPage();
  if (/^\/api\/projects\/[^/]+\/links$/.test(path)) return { results: [] };
  if (path.startsWith("/api/projects")) return PROJECTS;
  return null;
}
window.fetch = async (input: RequestInfo | URL) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href);
  const body = answer(url.pathname);
  return new Response(JSON.stringify(body ?? { detail: "not served by the harness" }), { status: body === null ? 404 : 200, headers: { "Content-Type": "application/json" } });
};
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={["/p/CP/links/l1"]}>
      <ProjectProvider>
        <Routes><Route path="/p/:tag/links/:linkId" element={<LinkView />} /></Routes>
      </ProjectProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
