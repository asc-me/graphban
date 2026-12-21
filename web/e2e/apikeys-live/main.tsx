import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";

import { ProjectProvider } from "@/features/ProjectContext";
import { ApiKeysPanel } from "@/features/settings/ApiKeysPanel";
import type { ApiKey, Project } from "@/lib/types";
import "@/index.css";

// Throwaway GRPH-2696 live check: the real panel, real CSS, stubbed /api. Deleted after use.

const PROJECT: Project = {
  id: "core", tag: "CORE", name: "Core Platform", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
};

const ago = (ms: number) => new Date(Date.now() - ms).toISOString();
const KEYS: ApiKey[] = [
  {
    id: "gs", name: "p delegation", prefix: "gb_sk_9f3ab2c1", scopes: ["read", "write"],
    project_id: "core", last_used: ago(3 * 86400000), created_at: "2026-12-01T00:00:00Z",
    expires_at: null, revoked: false, origin: "gban_setup",
  },
  {
    id: "sw", name: "swamp gate", prefix: "gb_sk_77e01d4f", scopes: ["read", "write", "gate"],
    project_id: "core", last_used: null, created_at: "2026-12-02T00:00:00Z",
    expires_at: null, revoked: false, origin: "gban_swamp_setup",
  },
  {
    id: "web", name: "claude-code on the ledger box (long name)", prefix: "gb_sk_ba9012ef",
    scopes: ["read", "write"], project_id: "core", last_used: ago(5 * 3600000),
    created_at: "2026-12-03T00:00:00Z", expires_at: null, revoked: false, origin: "web",
  },
  {
    id: "lnk", name: "laptop — core", prefix: "gb_sk_51c7d9aa", scopes: ["sync"],
    project_id: "core", last_used: ago(20 * 86400000), created_at: "2026-12-04T00:00:00Z",
    expires_at: null, revoked: false, origin: "web",
  },
  {
    id: "wv", name: "wave worker", prefix: "gb_sk_e4f00b12", scopes: ["read", "write"],
    project_id: "core", last_used: ago(40 * 60000), created_at: "2026-12-05T00:00:00Z",
    expires_at: null, revoked: false, fleet_wave: "wave-7", origin: "fleet",
  },
  {
    id: "rv", name: "old hand-minted", prefix: "gb_sk_0c33d7e8", scopes: ["read", "write"],
    project_id: null, last_used: null, created_at: "2026-11-01T00:00:00Z",
    expires_at: null, revoked: true, origin: "web",
  },
];

window.fetch = async (input: RequestInfo | URL) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href);
  const body = url.pathname.startsWith("/api/projects") ? [PROJECT]
    : url.pathname.startsWith("/api/api-keys") ? KEYS : [];
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
};

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter>
      <ProjectProvider>
        <main className="p-6">
          <ApiKeysPanel />
        </main>
      </ProjectProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
