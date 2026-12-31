import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { TopBar } from "@/components/shell/TopBar";
import { AuthProvider } from "@/features/auth/AuthContext";
import { ProjectProvider } from "@/features/ProjectContext";
import { ReferenceReaderView } from "@/features/prds/SpecReaderView";
import "@/index.css";

/**
 * GRPH-3579: the real spec reader under the app top bar, with a five-diagram idea and a
 * long lead-in, so a Playwright test can measure the scrolling body at 1616×757 and see
 * that choosing a diagram tab brings that drawing up past the prose in front of it.
 */
const PROJECT = {
  id: "p1", name: "Core Platform", tag: "CP", accent: "#c6f24e", visibility: "private", description: "",
  share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "", credential_id: null,
  model_override: "", memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const HASH = `sha256:${"ab".repeat(32)}`;

function fence(type: string, label: string): string {
  return ["```mermaid", "flowchart TD", `  %% type: ${type}`, `  Box[${label}] --> Next`, "```"].join("\n");
}

const LEAD = Array.from({ length: 40 }, (_, i) => `Lead paragraph ${i} sits before any drawing in this spec.`).join("\n\n");

const BODY = [
  LEAD,
  fence("user-flow", "SignIn"),
  fence("logic-flow", "PayInvoice"),
  fence("architecture", "ServiceMap"),
  fence("auth-flow", "TokenExchange"),
  fence("freeform", "Scratch"),
].join("\n\n");

const DOC = {
  id: "DOC-5",
  kind: "system_spec",
  status: "idea",
  slug: "graphban-run",
  spec_version: "0.1",
  title: "Graphban run",
  version: 1,
  content_hash: HASH,
  created_by: "key:Dana",
  body_state: "stored",
  body: BODY,
  sections: [],
  history: [{
    id: "DOC-5", version: 1, content_hash: HASH, created_by: "key:Dana", current: true,
    status: "idea", spec_version: "0.1",
  }],
};

const LIBRARY = { prds: [], preamble: null, documents: [], specs: [], ideas: [] };

function answer(path: string): unknown {
  if (path === "/api/projects") return [PROJECT];
  if (path === "/api/auth/me/memberships") {
    return [{ project_id: PROJECT.id, project_name: PROJECT.name, accent: PROJECT.accent, role: "owner", access: "write" }];
  }
  if (path === "/api/specs/library") return LIBRARY;
  if (path === "/api/specs/documents/DOC-5") return DOC;
  if (path.startsWith("/api/specs/graphban-run/security-review")) return { status: "Not reviewed" };
  if (path === "/api/api-keys") return [];
  if (path === "/api/mcp/tools") return { live: 0, tools: [] };
  if (path === "/api/config") return { hosted_mode: false };
  return null;
}

window.fetch = async (input: RequestInfo | URL) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href);
  const body = answer(url.pathname);
  return new Response(JSON.stringify(body ?? { detail: "not served by the harness" }), {
    status: body === null ? 404 : 200,
    headers: { "Content-Type": "application/json" },
  });
};

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AuthProvider>
      <MemoryRouter initialEntries={["/prds/documents/DOC-5"]}>
        <ProjectProvider>
          <div className="flex h-full min-h-0 flex-col">
            <TopBar agentOpen={false} onToggleAgent={() => {}} onOpenPalette={() => {}} />
            <div className="min-h-0 flex-1">
              <Routes>
                <Route path="/prds/documents/:docId" element={<ReferenceReaderView />} />
              </Routes>
            </div>
          </div>
        </ProjectProvider>
      </MemoryRouter>
    </AuthProvider>
  </QueryClientProvider>,
);
