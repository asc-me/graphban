import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { LinkSetupView } from "@/features/links/LinkSetupView";
import { ProjectProvider } from "@/features/ProjectContext";
import "@/index.css";

/**
 * GRPH-3677: the real link setup page with the app's CSS and a stubbed `/api`, so
 * `e2e/link-setup.play.ts` can measure it at 1280 and 390 px in a real browser (jsdom has no layout).
 */
const mk = (id: string, name: string, tag: string) => ({
  id, name, tag, accent: "#c6f24e", visibility: "private", description: "",
  share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "", credential_id: null,
  model_override: "", memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
});
const PROJECTS = [
  mk("p1", "Core Platform", "CP"), mk("p2", "Ledger", "LEDG"),
  mk("p3", "A project with a rather long name indeed", "LONG"), mk("p4", "Read only", "RO"),
];
const MEMBERSHIPS = [
  { project_id: "p1", project_name: "Core Platform", accent: "#c6f24e", role: "owner", access: "write" },
  { project_id: "p2", project_name: "Ledger", accent: "#c6f24e", role: "owner", access: "write" },
  { project_id: "p3", project_name: "Long", accent: "#c6f24e", role: "member", access: "write" },
  { project_id: "p4", project_name: "Read only", accent: "#c6f24e", role: "member", access: "read" },
];
function answer(path: string): unknown {
  if (path === "/api/auth/me/memberships") return MEMBERSHIPS;
  if (path === "/api/config") return { hosted_mode: false };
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
    <MemoryRouter initialEntries={["/p/CP/links/new"]}>
      <ProjectProvider><LinkSetupView /></ProjectProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
