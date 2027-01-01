import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import "@fontsource/ibm-plex-sans/400.css";
import { AppFrame } from "@/components/shell/AppFrame";
import { AuthProvider } from "@/features/auth/AuthContext";
import { PrdView } from "@/features/prds/PrdView";
import "@/index.css";

/**
 * GRPH-3651: the real PRD page inside the real app frame, with a stubbed `/api`, so a
 * Playwright test can measure it at phone and desktop widths. The PRD is approved, has a
 * long title and no diagram, which is the case the phone walk reported.
 */
const PROJECT = { id: "p1", name: "Core Platform", tag: "CP" };
const HASH = `sha256:${"ab".repeat(32)}`;
const PRD = {
  id: "CP-P1",
  title: "Public feedback form with a title long enough to need its own line",
  status: "approved",
  version: "v1.0",
  linked: [],
  project_id: PROJECT.id,
  created_at: "2026-11-01",
  updated_at: "2026-12-01",
  // Twelve sections of short lines, so the source and the preview are long enough to scroll
  // (GRPH-3685). Each line of the source is its own row: none wraps at the widths tested.
  body: [
    "## Problem\n\nPeople cannot send feedback.\n\n## S1\n\nBuild the form.",
    ...Array.from({ length: 12 }, (_, i) => `## Section ${i + 1}\n\n${Array.from({ length: 25 }, (_, j) => `Line ${j + 1} of section ${i + 1}.`).join("\n")}`),
  ].join("\n\n"),
};
const USER = {
  id: "u1", name: "Pat Example", handle: "pat", email: "pat@example.test",
  avatar: "#6aa", initials: "PE", license_current: true,
};

function answer(path: string): unknown {
  if (path === "/api/auth/me") return USER;
  if (path === "/api/me/alerts") return { alerts: [], unread: 0 };
  if (path === "/api/sync/status") return { cloud_url: "" };
  if (path === "/api/config") return { hosted_mode: false };
  if (path === "/api/auth/me/onboarding") return { onboarding: { quickstart_finished_at: "2026-01-01T00:00:00Z", tour_completed_at: "2026-01-01T00:00:00Z", tour_offered_at: "2026-01-01T00:00:00Z" } };
  if (path === "/api/projects") return [PROJECT];
  if (path === "/api/auth/me/memberships") return [{ project_id: PROJECT.id, project_name: PROJECT.name, accent: "", role: "member", access: "write" }];
  if (path === `/api/prds/${PRD.id}`) return PRD;
  if (path === `/api/specs/prds/${PRD.id}`) {
    return { prd_id: PRD.id, status: PRD.status, version: PRD.version, content_hash: HASH, baseline_hash: HASH, baseline_version: "v1.0", design_set: null, specs: [] };
  }
  if (path === "/api/platform") return { effective_chat_provider: "anthropic" };
  if (path.startsWith("/api/events")) return { results: [], total: 0, limit: 50, offset: 0, has_more: false };
  if (path === `/api/prds/${PRD.id}/grill` || path === `/api/prds/${PRD.id}/intent-diff`) return null;
  if (path === `/api/prds/${PRD.id}/watcher-opt-in`) return null;
  return [];
}

window.fetch = async (input: RequestInfo | URL) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href);
  const body = /^\/api\/projects\/[^/]+\/setup/.test(url.pathname) ? null : answer(url.pathname);
  return new Response(JSON.stringify(body ?? { detail: "not served by the harness" }), {
    status: body === null ? 404 : 200,
    headers: { "Content-Type": "application/json" },
  });
};

localStorage.setItem("al_refresh", "stub");

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[`/prds/${PRD.id}?view=edit`]}>
      <AuthProvider>
        <Routes>
          <Route element={<AppFrame />}>
            <Route path="/prds/:id" element={<PrdView />} />
          </Route>
        </Routes>
      </AuthProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
