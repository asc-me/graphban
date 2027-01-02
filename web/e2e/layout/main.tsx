import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import "@fontsource/ibm-plex-sans/400.css";
import { AppFrame } from "@/components/shell/AppFrame";
import { AuthProvider } from "@/features/auth/AuthContext";
import { DiagramCanvas } from "@/features/canvas/DiagramCanvas";
import { PerformanceGrid } from "@/features/harness/PerformanceGrid";
import { ProjectProvider } from "@/features/ProjectContext";
import { MachinesPanel } from "@/features/settings/MachinesPanel";
import { StackView } from "@/features/stack/StackView";
import { SpecsLibraryView } from "@/features/prds/SpecsLibraryView";
import { ProjectLinksPanel } from "@/features/settings/ProjectLinksPanel";
import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import { Markdown } from "@/lib/markdown";
import type { HarnessCell, HarnessReport, Item } from "@/lib/types";
import "@/index.css";

/**
 * Renders the real ItemDetailPanel with the app's CSS and a stubbed `/api`, so a
 * Playwright test can measure it. No backend: every request answers from here.
 *
 * The provider list is the GRPH-1172 case — long model names, and an unconfigured
 * provider whose label gains " (configure in Settings)". The widest <option> used to
 * set the select's width and push it past the panel's right edge.
 */
const PROJECT = { id: "p1", name: "Core Platform", tag: "CP" };
const PROVIDERS = [
  {
    id: "ollama",
    label: "Ollama",
    kind: "ollama",
    chat_model: "qwen2.5-coder",
    models: ["qwen2.5-coder", "qwen2.5-coder:32b-instruct-q8_0-with-a-very-long-tag-name"],
    configured: true,
    active: true,
  },
  {
    id: "anthropic",
    label: "Anthropic",
    kind: "anthropic",
    chat_model: "claude-opus-5-5",
    models: ["claude-opus-5-5", "claude-sonnet-5-5-extended-context-preview-2026-10-29"],
    configured: true,
    active: false,
  },
  {
    id: "openai-compatible",
    label: "OpenAI-compatible endpoint",
    kind: "openai",
    chat_model: "meta-llama/Llama-3.3-70B-Instruct-Turbo",
    models: [],
    configured: false,
    active: false,
  },
];

const SHELL_USER = {
  id: "u1", name: "Pat Example", handle: "pat", email: "pat@example.test",
  avatar: "#6aa", initials: "PE", license_current: true,
};

/**
 * `?view=project-links` (GRPH-3649): the real Linked projects panel. One outgoing link with a
 * contract and a link rule, one incoming link made by a person, one request this owner can
 * answer, and one removed link. The raw user and key ids are in the payload on purpose: the
 * panel must not print them.
 */
const LINK_PROJECTS = [
  { id: "grph", name: "Graphban", tag: "GRPH", accent: "#c6f24e" },
  { id: "gbc", name: "Graphban Control", tag: "GBC", accent: "#7aa2ff" },
  { id: "gbr", name: "Graphban Rules", tag: "GBR", accent: "#e0a0c8" },
  { id: "flt", name: "Fleet Box", tag: "FLT", accent: "#f0c674" },
  { id: "old", name: "Old Ledger", tag: "OLD", accent: "#8b939c" },
];

function linkRow(over: Record<string, unknown>) {
  return {
    from_project_id: "grph",
    to_project_id: "gbc",
    created_by_agent_id: null,
    created_by_key_id: null,
    created_by_user_id: null,
    created_at: "2026-12-18T12:00:00Z",
    removed_at: null,
    removed_by_agent_id: null,
    removed_by_key_id: null,
    removed_by_user_id: null,
    rule_spec_ids: [] as string[],
    contract_spec_ids: [] as string[],
    filing: "open",
    consent: "live",
    can_answer: false,
    ...over,
  };
}

const LINK_ROWS = [
  linkRow({
    id: "pjl_out",
    direction: "out",
    to_project_id: "gbc",
    created_by_agent_id: "GRPH-A55379",
    contract_spec_ids: ["spec-contract"],
    rule_spec_ids: ["spec-rule"],
  }),
  linkRow({
    id: "pjl_in",
    direction: "in",
    from_project_id: "gbr",
    to_project_id: "grph",
    created_by_user_id: "user_ada",
    created_at: "2026-12-01T12:00:00Z",
  }),
  linkRow({
    id: "pjl_wait",
    direction: "in",
    from_project_id: "flt",
    to_project_id: "grph",
    created_by_agent_id: "GRPH-A1",
    created_at: "2026-12-20T09:00:00Z",
    consent: "requested",
    can_answer: true,
    filing: "the link from flt to grph is waiting for the owner of grph",
  }),
  linkRow({
    id: "pjl_gone",
    direction: "out",
    to_project_id: "old",
    created_by_key_id: "key_1",
    created_at: "2026-10-03T09:00:00Z",
    removed_at: "2026-12-10T08:00:00Z",
    filing: "the link from grph to old is gone",
  }),
];

/** Answers only the project-links view. `undefined` leaves the shared stub in charge. */
function projectLinksAnswer(path: string): unknown {
  if (new URLSearchParams(location.search).get("view") !== "project-links") return undefined;
  if (path === "/api/projects") return LINK_PROJECTS;
  if (path === "/api/auth/me/memberships") {
    return [
      { project_id: "grph", project_name: "Graphban", accent: "#c6f24e", role: "owner", access: "write" },
      { project_id: "gbc", project_name: "Graphban Control", accent: "#7aa2ff", role: "admin", access: "write" },
    ];
  }
  if (/^\/api\/projects\/[^/]+\/links$/.test(path)) return { results: LINK_ROWS };
  return undefined;
}

/** `?view=stack-phone` (GRPH-3647): a small topology with an external box that has no connections. */
const STACK_NODE = { scope: "instance", surfaces: [], extensions: [], facts: [] };
const STACK = {
  project_id: "p1",
  generated_at: "2026-10-18T00:00:00Z",
  hosts: [
    { id: "compose", label: "Compose", nodes: ["web", "api", "db"] },
    { id: "external", label: "External services", nodes: ["email"] },
  ],
  nodes: [
    { ...STACK_NODE, id: "api", label: "api", title: "api", kind: "deployable", ring: 1, host: "compose", liveness: "reachable" },
    { ...STACK_NODE, id: "web", label: "web", title: "web", kind: "deployable", ring: 1, host: "compose", liveness: "unknown" },
    { ...STACK_NODE, id: "db", label: "db", title: "SQLite", kind: "infra", ring: 2, host: "compose", liveness: "reachable" },
    { ...STACK_NODE, id: "email", label: "email", title: "Email", kind: "external", ring: 3, host: "external", liveness: "not_configured" },
  ],
  edges: [
    { from: "web", to: "api", protocol: "HTTP", label: "HTTP" },
    { from: "api", to: "db", protocol: "sqlite", label: "sqlite" },
  ],
  empties: [],
  catalog: { providers_total: 1, providers_wired: 0, unwired_count: 1 },
  identity: { api_version: "1", api_git_sha: "abc1234", web_bundle_sha: null, schema_revision: null, db_engine: "sqlite", mcp_tools: 1 },
};

function answer(path: string): unknown {
  const linked = projectLinksAnswer(path);
  if (linked !== undefined) return linked;
  // `?view=shell` (GRPH-3609): the signed-in app frame, self-host.
  if (path === "/api/auth/me") return SHELL_USER;
  if (path === "/api/me/alerts") return { alerts: [], unread: 0 };
  if (path === "/api/sync/status") return { cloud_url: "" };
  if (path === "/api/config") return { hosted_mode: false };
  if (path === "/api/auth/me/onboarding") return { onboarding: { quickstart_finished_at: "2026-01-01T00:00:00Z", tour_completed_at: "2026-01-01T00:00:00Z", tour_offered_at: "2026-01-01T00:00:00Z" } };
  if (path === "/api/platform/stack") return STACK;
  if (path.startsWith("/api/platform/stack/")) return { project_id: "p1", head_sha: null, generated_at: "2026-10-18T00:00:00Z", scored: false, components: [] };
  // `?view=specs-list` (GRPH-3646): an unchanged, a changed and a no-baseline PRD.
  if (path === "/api/specs/library") {
    const base = { version: "v1.0", sync_state: "in_sync", conflict: null };
    return {
      prds: [
        { ...base, id: "GRPH-P9", title: "An unchanged PRD", status: "approved", content_hash: "sha256:dddddddddddd", baseline_hash: "sha256:dddddddddddd", baseline_version: "v1.0" },
        { ...base, id: "GRPH-P110", title: "A changed PRD whose title must stay readable", status: "approved", content_hash: "sha256:cccccccccccc", baseline_hash: "sha256:bbbbbbbbbbbb", baseline_version: "v1.0" },
        { ...base, id: "GRPH-P101", title: "A PRD with no baseline", status: "draft", content_hash: "sha256:aaaaaaaaaaaa", baseline_hash: null, baseline_version: null },
      ],
      preamble: null,
      documents: [],
      conflict_ids: [],
    };
  }
  // `?view=machines` (GRPH-3650): two machines, installed rows in every state, one not installed.
  if (path === "/api/machines") return MACHINES;
  if (path === "/api/fleet/tier-map") {
    const c = (harness: string, tier: string, model: string) => ({
      harness, tier, packaged_model: model, override: null, effective_model: model,
      overridden: false, models: [model], graded_model: null, measured: null,
    });
    return {
      rows: [], overridden: false,
      cells: [c("claude", "cheap", "sonnet"), c("claude", "frontier", "opus"), c("grok", "frontier", "grok-4.7"), c("codex", "s", "gpt-6.2-sol")],
    };
  }
  if (path === "/api/platform/sync-storage") {
    const fact = { path: "", exists: false, writable: false, project_path: "" };
    return {
      folder: fact,
      blob_dir: fact,
      index: { available: false, reason: "", chunks: null, mode: null },
      rows: [],
      report: null,
      last_run: { at: null, export_status: null, error: "" },
    };
  }
  if (path.startsWith("/api/projects")) return [PROJECT];
  if (path.startsWith("/api/assistant/providers")) return { providers: PROVIDERS };
  // The panel's own Activity list (GRPH-1199) reads an EventPage, not a bare array.
  if (path.startsWith("/api/events")) return { results: [], total: 0, limit: 50, offset: 0, has_more: false };
  // GRPH-3731: AttemptInstructions reads `attempts`. The default `[]` is not that shape.
  if (/^\/api\/items\/[^/]+\/instructions$/.test(path)) return { item: "CP-19", attempts: [] };
  return [];
}

window.fetch = async (input: RequestInfo | URL) => {
  const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href);
  // The shell's quick start reads the project's setup; no answer here leaves it at "unreadable".
  if (/^\/api\/projects\/[^/]+\/setup/.test(url.pathname)) {
    return new Response(JSON.stringify({ detail: "no setup in the harness" }), {
      status: 404,
      headers: { "Content-Type": "application/json" },
    });
  }
  return new Response(JSON.stringify(answer(url.pathname)), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
};

const item = {
  id: "CP-19",
  project_id: PROJECT.id,
  title: "Public feedback form (embeddable)",
  description: "Standalone embeddable form that drops submissions into the triage queue.",
  status: "backlog",
  tags: ["frontend", "feedback"],
  touchpoints: [],
  effort: 2,
  evidence: [],
  fidelity: "low",
  reach: "repo",
  prd_id: null,
  // Claimed, so the panel renders its infinite `.blink` dot: item-detail-layout.play.ts must
  // wait out the sheet's enter animation without waiting on that one (GRPH-2331).
  claimed_by: "agent-7",
} as unknown as Item;

/**
 * `?view=harness-grid` (GRPH-1232): the harness × function grid with a wide catalog — every
 * leaf measured above the floor, so each gets a column — for the 1280px no-page-scroll check.
 */
const FAMILIES: Record<string, string[]> = {};
for (const f of ["A", "B", "C", "D", "E"]) FAMILIES[f] = [1, 2, 3, 4, 5].map((n) => `${f}${n}`);
FAMILIES.other = [];

function leaf(model: string, capability: string, finished: number, signed_off: number): HarnessCell {
  return {
    key: { vendor: "anthropic", model, binary_version: "2.1.0", capability, size_band: "M" },
    kind: "leaf", family: capability[0], label: capability,
    finished, signed_off, bounced: finished - signed_off, rate: signed_off / finished, below_floor: false,
    sampling: { first_choice: finished, fallback: 0, explicit: 0, unknown: 0, probe: 0 },
    skew: null, median_seconds: 600,
    cost: { comparable: true, reported: finished, finished, tokens_per_signed_off: 8100, tokens_in: 70000, tokens_out: 2900 },
    versions_seen: ["2.1.0"], is_current_version: true,
    series: [{ week: "2026-W43", finished, signed_off, rate: signed_off / finished, below_floor: false, median_seconds: 600 }],
  };
}

function harnessReport(): HarnessReport {
  const cells: HarnessCell[] = [];
  for (const model of ["claude-opus-5-5", "claude-sonnet-5-5-extended-context-preview-2026-10-29", "haiku"]) {
    for (const [family, leaves] of Object.entries(FAMILIES)) {
      if (family === "other") continue;
      const ls = leaves.map((cap, i) => leaf(model, cap, 10 + i, 6 + i));
      const finished = ls.reduce((s, l) => s + l.finished, 0);
      const signed_off = ls.reduce((s, l) => s + l.signed_off, 0);
      cells.push({ ...ls[0], kind: "family", family, label: "family rollup", key: { ...ls[0].key, capability: family }, finished, signed_off, rate: signed_off / finished, leaves: ls });
    }
  }
  return {
    project_id: PROJECT.id, window_days: 90, versions: "current", floor: 5, skew_share: 0.8,
    generated_at: new Date().toISOString(), cells, below_floor_count: 0,
    capability_set: {
      leaves: Object.values(FAMILIES).flat(),
      families: FAMILIES,
      labels: Object.fromEntries(Object.keys(FAMILIES).map((f) => [f, `Family ${f}`])),
    },
  };
}

const hs = (name: string, over: Record<string, unknown> = {}) => ({
  name, display_name: name[0].toUpperCase() + name.slice(1), vendor: "Anthropic", version: "2.4.11",
  installed: true, test_state: "available", freshness: "current",
  tested_at: new Date(Date.now() - 240_000).toISOString(), ...over,
});
const MACHINES = [
  {
    id: "mch_a", machine_id: "gbm_a", label: "laptop", os: "Darwin 25", gban_version: "0.8.45",
    gbfleet_version: "0.18.78", harnesses: ["claude"], state: "clean", fail_count: 0, projects: {},
    first_reported_at: new Date().toISOString(), last_reported_at: new Date(Date.now() - 120_000).toISOString(),
    bridge_reachable: true,
    harness_states: [
      hs("claude"),
      hs("grok", { vendor: "xAI", version: "0.4", test_state: "not_signed_in", sign_in: "grok login" }),
      hs("codex", { vendor: "OpenAI", test_state: "error", detail: "401 from the provider that is long enough to wrap onto a second line on a phone" }),
      hs("agy", { vendor: "Google", test_state: undefined, tested_at: null }),
      hs("qwen-code", { vendor: "Alibaba", version: "", installed: false, test_state: "not_installed", freshness: "not_installed", install: "curl -fsSL https://example.test/install-qwen.sh | bash" }),
    ],
  },
  {
    id: "mch_b", machine_id: "gbm_b", label: "desk", os: "Linux 6", gban_version: "0.8.45",
    gbfleet_version: "0.18.78", harnesses: [], state: "clean", fail_count: 0, projects: {},
    first_reported_at: new Date().toISOString(), last_reported_at: new Date().toISOString(),
    bridge_reachable: false,
    harness_states: [
      hs("claude", {
        freshness: "not_tested_recently",
        tested_at: new Date(Date.now() - 25 * 60 * 60 * 1000).toISOString(),
      }),
    ],
  },
];

const view = new URLSearchParams(location.search).get("view");

/**
 * `?view=markdown-table` (GRPH-3303): a table wider than a 375px phone, with a citation
 * in a cell. markdown-table.play.ts measures that the table's own box scrolls and the
 * page does not. Verdicts are supplied, so no request is made.
 *
 * `?view=mermaid-contrast` (GRPH-3306): a state and an ER diagram — the two kinds the
 * canvas does not draw — on the app's dark page, so a Playwright test can measure the
 * ink Mermaid actually paints. The ER fence carries all three cardinality marks
 * (||, o{, |{), attribute rows and three entities, so every mark kind is measured.
 *
 * `?view=canvas-labels` (GRPH-3580): labels of narrow, wide and long text, outside a group
 * and inside nested ones, in the font the app ships. label-width.play.ts measures that each
 * background fits its words and cannot be told from what is behind it.
 */
const WIDE_TABLE = [
  "| Stage | Owner | Input | Output | Tooling | Notes |",
  "| --- | --- | --- | --- | --- | --- |",
  "| Specification drafts | @item:GRPH-1 | a long input description | a long output description | graphban canvas editor | keeps every citation resolvable |",
  "| Acceptance walk | reviewer | the built slices | a signed verdict | the tracker and the PRD reader | runs last, on real data |",
].join("\n");

const MERMAID_CONTRAST_SOURCE = [
  "```mermaid",
  "stateDiagram-v2",
  "  [*] --> Idle",
  "  Idle --> Running: start",
  "  Running --> Idle: stop",
  "  Running --> [*]",
  "```",
  "",
  "```mermaid",
  "erDiagram",
  "  CUSTOMER ||--o{ ORDER : places",
  "  ORDER ||--|{ LINE_ITEM : contains",
  "  CUSTOMER {",
  "    string name",
  "    string email",
  "  }",
  "  ORDER {",
  "    int number",
  "  }",
  "```",
].join("\n");

const CANVAS_LABELS_SOURCE = [
  "flowchart LR",
  '  subgraph outer["Outer"]',
  '    subgraph inner["Inner"]',
  "      a[A] -->|ill| b[B]",
  "      b -->|WWW| c[C]",
  "    end",
  "  end",
  "  d[D] -->|mint, adopt, renew, revoke| e[E]",
  "  e -->|sign in, refresh, sign out| f[F]",
].join("\n");

if (view === "shell") localStorage.setItem("al_refresh", "stub");

function ShellPage({ title }: { title: string }) {
  return (
    <div className="p-5">
      <h1 className="text-[17px] font-semibold">{title}</h1>
      <p className="text-muted">Each spec sits in Now, Next or Later, and the page header must stay readable.</p>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  view === "shell" ? (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[new URLSearchParams(location.search).get("page") === "tracker" ? "/tracker" : "/roadmap"]}>
        <AuthProvider>
          <Routes>
            <Route element={<AppFrame />}>
              <Route path="/roadmap" element={<ShellPage title="Roadmap" />} />
              <Route path="/tracker" element={<ShellPage title="Tracker" />} />
            </Route>
          </Routes>
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>
  ) : view === "project-links" ? (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/GRPH/settings/project"]}>
        <ProjectProvider>
          <main className="p-4">
            <ProjectLinksPanel />
          </main>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>
  ) : view === "specs-list" ? (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/CP/prds"]}>
        <ProjectProvider>
          <main className="p-4">
            <SpecsLibraryView />
          </main>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>
  ) : view === "machines" ? (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/CP/settings"]}>
        <ProjectProvider>
          <main className="p-4">
            <MachinesPanel />
          </main>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>
  ) : view === "markdown-table" ? (
    <main className="p-4">
      <Markdown source={WIDE_TABLE} citationVerdicts={{ "@item:GRPH-1": { resolved: true } }} />
    </main>
  ) : view === "mermaid-contrast" ? (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/CP/prds/documents/DOC-1"]}>
        <main className="p-6">
          <Markdown source={MERMAID_CONTRAST_SOURCE} />
        </main>
      </MemoryRouter>
    </QueryClientProvider>
  ) : view === "canvas-labels" ? (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/CP/prds/documents/DOC-1"]}>
        <main className="p-6">
          <DiagramCanvas source={CANVAS_LABELS_SOURCE} />
        </main>
      </MemoryRouter>
    </QueryClientProvider>
  ) : view === "stack-phone" ? (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/CP/stack"]}>
        <ProjectProvider>
          <div style={{ height: "100vh" }}>
            <StackView />
          </div>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>
  ) : view === "harness-grid" ? (
    // The grid reads the recommendation cards for its Recommendations button and cell panel
    // (GRPH-1422), so it needs a query client like every other mount of it.
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <main className="p-6">
        <PerformanceGrid data={harnessReport()} routing={[]} />
      </main>
    </QueryClientProvider>
  ) : (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/p/CP/tracker"]}>
        <ProjectProvider>
          <ItemDetailPanel item={item} open onClose={() => {}} onStatus={() => {}} />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>
  ),
);
