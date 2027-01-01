import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import "@fontsource/ibm-plex-sans/400.css";
import { AppFrame } from "@/components/shell/AppFrame";
import { AuthProvider } from "@/features/auth/AuthContext";
import { PrdView } from "@/features/prds/PrdView";
import "@/index.css";

/**
 * GRPH-3682: the real PRD page, in Read, inside the real app frame, with a stubbed `/api`,
 * so a Playwright test can measure the outline and the text column at three widths. The PRD
 * is a draft with no baseline (its facts column says so, and little else), has a long title,
 * many sections and a comment in the body.
 */
function Where() {
  const l = useLocation();
  return <div data-testid="where" className="sr-only">{l.hash}</div>;
}
const PROJECT = { id: "p1", name: "Core Platform", tag: "CP" };
const HASH = `sha256:${"ab".repeat(32)}`;
const PRD = {
  id: "CP-P1",
  title: "Public feedback form with a title long enough to need its own line",
  // `?approved=1` on the harness address: the chips and the items panel (GRPH-3684).
  status: new URLSearchParams(location.search).has("approved") ? "approved" : "draft",
  version: "v1.0",
  linked: [],
  project_id: PROJECT.id,
  created_at: "2026-11-01",
  updated_at: "2026-12-01",
  body: [
    "## Problem", "People cannot send feedback. <!-- hidden note --> Inline: `<!-- shown in code -->`.",
    ...Array.from({ length: 12 }, (_, i) => `## Section ${i + 1}\n\n${"A paragraph of the section. ".repeat(40)}`),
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
    return { prd_id: PRD.id, status: PRD.status, version: PRD.version, content_hash: HASH, baseline_hash: null, baseline_version: null, design_set: null, specs: [] };
  }
  if (path === `/api/prds/${PRD.id}/coverage`) {
    return {
      prd_id: PRD.id, title: PRD.title, status: PRD.status, shaped: true,
      sections: [
        { section: "Problem", implementable: false, item_count: 0, done: 0, resolved: 0, item_ids: [] },
        { section: "Section 1", implementable: true, item_count: 2, done: 1, resolved: 0, item_ids: ["CP-1", "CP-2"] },
        { section: "Section 2", implementable: true, item_count: 0, done: 0, resolved: 0, item_ids: [] },
      ],
    };
  }
  if (path === "/api/items") {
    return [
      { id: "CP-1", title: "Build the form", status: "done", project_id: PROJECT.id, tags: [], touchpoints: [] },
      { id: "CP-2", title: "Send the mail", status: "next", project_id: PROJECT.id, tags: [], touchpoints: [] },
    ];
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
    <MemoryRouter initialEntries={[`/prds/${PRD.id}?view=read`]}>
      <AuthProvider>
        <Routes>
          <Route element={<AppFrame />}>
            <Route path="/prds/:id" element={<><PrdView /><Where /></>} />
          </Route>
        </Routes>
      </AuthProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
