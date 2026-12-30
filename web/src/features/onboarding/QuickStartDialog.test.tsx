/**
 * The quick-start dialog (GRPH-1361, GRPH-P67 §4).
 *
 * Mounted through the real AppFrame, TopBar and dialog, against a mocked API that behaves
 * like the server: the setup checklist is the only source of a step's mark, and a confirm
 * returns the checklist the server would. Shell parts the dialog does not touch are stubbed.
 *
 * The claims with teeth:
 * - a new user (onboarding null) lands in the dialog; a backfilled user does not;
 * - clicking Next never turns a step ✓ — the rail redraws from what setup returns;
 * - a step the server reports `unknown` is never drawn ✓ (the sabotage);
 * - the chip reopens on the first unfinished step and is gone after Finish;
 * - hosted never shows step ⓪.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AppFrame } from "@/components/shell/AppFrame";
import { PROJECT_ACCENT_SWATCHES } from "@/features/onboarding/projectAccents";
import type { Onboarding, ProjectSetup, SetupStatus } from "@/lib/types";

import { AGENT_ACTIVE_WINDOW_MS, agentIsWorking, Hero, heroState } from "./QuickStartDialog";
import {
  chipCount,
  deriveMarks,
  firstUnfinished,
  inferWhere,
  stepsFor,
  storedWhere,
} from "./quickStartProgress";

// ── A server, in miniature ───────────────────────────────────────────────────────────

const srv = vi.hoisted(() => ({
  hosted: false,
  onboarding: null as Onboarding | null,
  projects: [] as { id: string; tag: string; name: string; accent: string; repo_url?: string }[],
  statuses: {} as Record<number, string>,
  details: {} as Record<number, string>,
  reasons: {} as Record<number, string>,
  offline: false,
  chat: null as ProjectSetup["chat"],
  // When true, confirm stores nothing: proves the rail reads the server, not the click.
  confirmIsNoop: false,
  confirms: [] as unknown[],
  marks: [] as string[],
  // GET /setup/instance: null = 403 (not an admin).
  posture: null as Record<string, boolean> | null,
  repoPatches: [] as unknown[],
  minted: [] as string[],
  setupFails: false,
  // Extra fields merged into a step (e.g. step 5's last_call).
  extras: {} as Record<number, Record<string, unknown>>,
  // GET /machines/harnesses: null = the read fails (GRPH-2096).
  harnesses: [] as unknown[] | null,
  credentials: [] as unknown[],
  // GET /platform/credentials/scope-default (GRPH-2119).
  scopeDefault: null as Record<string, unknown> | null,
}));

function harnessCredential(projectId: string, name: string) {
  return {
    id: "c-h", kind: "local_harness", label: `${name} (local harness)`, base_url: "", model: name, key_set: true,
    state: "valid", last_error: "", serves: "chat", used_by: [projectId], falling_back: [],
    is_default: false, is_fallback: false, is_embed: false,
  };
}

function setupBody(projectId: string): ProjectSetup {
  return {
    project_id: projectId,
    offline: srv.offline,
    chat: srv.offline ? null : srv.chat,
    onboarding: srv.onboarding,
    steps: [0, 1, 2, 3, 4, 5].map((n) => ({
      step: n,
      name: `step ${n}`,
      status: (srv.statuses[n] ?? "pending") as SetupStatus,
      detail: srv.details[n] ?? (n >= 2 && n <= 4 ? "0 thing(s)." : "Not answered yet."),
      how: "",
      ...(srv.reasons[n] ? { reason: srv.reasons[n] } : {}),
      ...(srv.extras[n] ?? {}),
    })),
  };
}

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    config: vi.fn(async () => ({ hosted_mode: srv.hosted, signup_mode: "open" })),
    orgs: vi.fn(async () => [{ id: "o1", name: "Org" }]),
    projects: vi.fn(async () => srv.projects),
    onboarding: vi.fn(async () => ({ onboarding: srv.onboarding })),
    markOnboarding: vi.fn(async (mark: string) => {
      srv.marks.push(mark);
      srv.onboarding = { ...(srv.onboarding ?? {}), [`${mark}_at`]: "2026-11-06T00:00:00Z" };
      return { onboarding: srv.onboarding };
    }),
    projectSetup: vi.fn(async (id: string) => {
      if (srv.setupFails) throw new Error("503 setup down");
      return setupBody(id);
    }),
    createApiKey: vi.fn(async (_n: string, _p: string, _e: unknown, _s: unknown, _t: unknown, origin: string) => {
      srv.minted.push(origin);
      return { id: "k1", name: "k", prefix: "gb_sk_ab12", plaintext: "gb_sk_secret", scopes: [], revoked: false };
    }),
    confirmSetup: vi.fn(async (id: string, body: { decision: string; where?: string; address?: string; use_default?: boolean }) => {
      srv.confirms.push(body);
      if (!srv.confirmIsNoop) {
        if (body.decision === "workspace") srv.statuses[1] = "done";
        if (body.decision === "offline") srv.offline = true;
        if (body.decision === "model") srv.offline = false;
        if (body.use_default) {
          srv.credentials = [];
          srv.chat = { ...srv.scopeDefault, source: "deployment" } as ProjectSetup["chat"];
        }
        if (body.decision === "server") {
          srv.statuses[0] = "done";
          srv.details[0] = body.where === "dedicated_server" ? `dedicated_server at ${body.address}` : "this_computer";
        }
      }
      return setupBody(id);
    }),
    instancePosture: vi.fn(async () => {
      if (!srv.posture) throw new Error("403");
      return srv.posture;
    }),
    updateProject: vi.fn(async (id: string, body: unknown) => {
      srv.repoPatches.push(body);
      return { id };
    }),
    credentials: vi.fn(async () => ({ credentials: srv.credentials })),
    scopeDefaultCredential: vi.fn(async () => ({ default: srv.scopeDefault })),
    machineHarnesses: vi.fn(async () => {
      if (!srv.harnesses) throw new Error("503 machines down");
      return srv.harnesses;
    }),
    // The server stores a local_harness credential with the token it holds and points the project at it.
    useHarness: vi.fn(async (projectId: string, name: string) => {
      srv.credentials = [harnessCredential(projectId, name)];
      return { project_id: projectId, credential_id: "c-h", state: "valid" };
    }),
    createCredential: vi.fn(async () => ({ id: "c-new", state: "valid" })),
    setProjectCredential: vi.fn(async () => ({})),
    createProject: vi.fn(async (body: { name: string }) => {
      const p = { id: "p-new", tag: "NEW", name: body.name, accent: "#c6f24e" };
      srv.projects = [p];
      return p;
    }),
    tagSuggestion: vi.fn(async () => ({ tag: "NEW" })),
    tagCheck: vi.fn(async (tag: string) => ({ tag, available: true, reason: "" })),
    apiKeys: vi.fn(async () => []),
    mcpTools: vi.fn(async () => ({ live: 0 })),
  },
}));

vi.mock("@/features/auth/AuthContext", () => ({
  useAuth: () => ({ user: null, logout: vi.fn() }),
}));
vi.mock("@/components/shell/LeftNav", () => ({
  LeftNav: () => <nav aria-label="stub nav" />,
  readSidebarCollapsed: () => false,
}));
vi.mock("@/components/shell/AgentSidebar", () => ({ AgentSidebar: () => null }));
vi.mock("@/components/shell/CommandPalette", () => ({ CommandPalette: () => null }));
vi.mock("@/components/shell/ProjectBar", () => ({ ProjectBar: () => null }));
vi.mock("@/features/docs/DocsReader", () => ({ DocsReader: () => null }));
// The tour needs the real nav's anchors; here it is a marker for "the tour was started".
vi.mock("@/features/tour/AppTour", () => ({
  AppTour: ({ open }: { open: boolean }) => (open ? <div data-testid="app-tour">Stop 1 / 8</div> : null),
}));
vi.mock("@/features/reports/ReportIssueDialog", () => ({ ReportIssueDialog: () => null }));

function renderFrame() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/tracker"]}>
        <AppFrame />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const CORE = { id: "core", tag: "CORE", name: "Core Platform", accent: "#c6f24e" };

function rail() {
  return screen.getByRole("list", { name: "Setup steps" });
}
function railItem(step: string) {
  return rail().querySelector(`[data-step="${step}"]`) as HTMLElement;
}

/** Past Welcome (when it is showing) and into one section of the Sections panel. */
async function enter(user: ReturnType<typeof userEvent.setup>, section: string) {
  await screen.findByRole("dialog");
  const start = await waitFor(() => {
    const welcome = screen.queryByRole("button", { name: "Get started →" });
    if (!welcome) expect(screen.getByRole("list", { name: "Sections" })).toBeInTheDocument();
    return welcome;
  });
  if (start) await user.click(start);
  const row = await waitFor(() => {
    const el = document.querySelector(`[data-section="${section}"]`);
    expect(el).not.toBeNull();
    return el as HTMLElement;
  });
  await user.click(row);
}

beforeEach(() => {
  srv.hosted = false;
  srv.onboarding = null;
  srv.projects = [];
  srv.statuses = {};
  srv.details = {};
  srv.reasons = {};
  srv.offline = false;
  srv.chat = null;
  srv.confirmIsNoop = false;
  srv.confirms = [];
  srv.marks = [];
  srv.posture = null;
  srv.repoPatches = [];
  srv.minted = [];
  srv.setupFails = false;
  srv.extras = {};
  srv.harnesses = [];
  srv.credentials = [];
  srv.scopeDefault = null;
});

// ── Trigger (D6) ─────────────────────────────────────────────────────────────────────

describe("who lands in the dialog", () => {
  it("a new user with no project lands in the quick start, not on the create form alone", async () => {
    renderFrame();
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Quick start")).toBeInTheDocument();
    expect(within(dialog).getByRole("heading", { name: "Welcome to Graphban." })).toBeInTheDocument();
  });

  it("a backfilled user does not: no dialog and no chip", async () => {
    srv.onboarding = { quickstart_finished_at: "2026-11-01T00:00:00Z" };
    srv.projects = [CORE];
    renderFrame();
    expect(await screen.findByLabelText("Jump to")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Finish setup/ })).not.toBeInTheDocument();
  });

  it("a user who chose Finish later is not ambushed again, but keeps the chip", async () => {
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    srv.projects = [CORE];
    renderFrame();
    expect(await screen.findByRole("button", { name: /Finish setup/ })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});

// ── Marks are server state ───────────────────────────────────────────────────────────

describe("every mark comes from GET …/setup", () => {
  it("a new user walks ⓪ → ① creating the project, and the answers are stored by confirm", async () => {
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "where");
    // jsdom serves from localhost, so ⓪ pre-selects "this computer" and names its evidence.
    expect(screen.getByRole("radio", { name: /On this computer/ })).toBeChecked();
    expect(screen.getByText(/Pre-selected: you opened Graphban on localhost/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next →" }));

    // No project yet: ⓪ is held, not stored, so the rail must not claim it.
    expect(await screen.findByRole("heading", { name: "Create your project" })).toBeInTheDocument();
    expect(railItem("where").dataset.status).toBe("pending");

    await user.type(within(screen.getByRole("dialog")).getByLabelText("Project name"), "Core Platform");
    const next = screen.getByRole("button", { name: "Next →" });
    expect(next).toBeDisabled();
    expect(screen.getByText("Tick the confirmation first.")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: /This is the workspace I want agents writing to/ }));
    await user.click(next);

    expect(await screen.findByRole("heading", { name: "Pick a model" })).toBeInTheDocument();
    expect(srv.confirms).toEqual([
      { decision: "workspace" },
      { decision: "server", where: "this_computer", address: "" },
    ]);
    await waitFor(() => expect(railItem("where").dataset.status).toBe("done"));
    expect(railItem("project").dataset.status).toBe("done");
  });

  it("Finish later at ⓪ with no project shows the chip over an empty shell, never the old create form; the chip reopens ⓪", async () => {
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "where");
    await screen.findByRole("heading", { name: "Where is Graphban running?" });
    await user.click(screen.getByRole("button", { name: "Finish later" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    // Not the old CreateFirstProject page: no project-name input anywhere.
    expect(screen.queryByPlaceholderText("e.g. Core Platform")).not.toBeInTheDocument();
    expect(screen.queryByText("Create your first project")).not.toBeInTheDocument();
    const chip = await screen.findByRole("button", { name: /Finish setup/ });
    expect(chip).toHaveTextContent("Finish setup 0/4");
    await user.click(chip);
    expect(await screen.findByRole("heading", { name: "Where do you want to start?" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Welcome to Graphban." })).not.toBeInTheDocument();
  });

  it("the DOM never holds two project-name inputs, and a project made in the dialog records the workspace confirmation", async () => {
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "where");
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Create your project" });
    expect(screen.getAllByPlaceholderText("e.g. Core Platform")).toHaveLength(1);
    await user.type(within(screen.getByRole("dialog")).getByLabelText("Project name"), "Core Platform");
    await user.click(screen.getByRole("checkbox", { name: /This is the workspace I want agents writing to/ }));
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Pick a model" });
    expect(srv.confirms).toContainEqual({ decision: "workspace" });
  });

  it("clicking Next does not turn a step ✓ when the server did not store it", async () => {
    srv.projects = [CORE];
    srv.confirmIsNoop = true;
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "where");
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Confirm your project" });
    expect(srv.confirms).toHaveLength(1);
    expect(railItem("where").dataset.status).toBe("pending");
    expect(within(railItem("where")).queryByText("✓")).not.toBeInTheDocument();
  });

  it("re-opening shows real progress", async () => {
    srv.projects = [CORE];
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    srv.statuses = { 0: "done", 1: "done" };
    srv.details = { 0: "this_computer" };
    srv.offline = true;
    const user = userEvent.setup();
    renderFrame();
    const chip = await screen.findByRole("button", { name: /Finish setup/ });
    await waitFor(() => expect(chip).toHaveTextContent("Finish setup 2/4"));
    await user.click(chip);
    await enter(user, "connect");
    expect(await screen.findByRole("heading", { name: "Connect your agent" })).toBeInTheDocument();
    expect(railItem("where").dataset.status).toBe("done");
    expect(railItem("project").dataset.status).toBe("done");
    expect(railItem("model").dataset.status).toBe("done");
    expect(railItem("connect").dataset.status).toBe("pending");
    expect(railItem("connect")).toHaveAttribute("aria-current", "step");
  });

  it("a reload with a project and ② pending auto-opens at the first unfinished step, not ⓪", async () => {
    srv.projects = [CORE];
    srv.onboarding = null;
    srv.statuses = { 0: "done", 1: "done" };
    srv.details = { 0: "this_computer" };
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "model");
    expect(await screen.findByRole("heading", { name: "Pick a model" })).toBeInTheDocument();
    expect(railItem("model")).toHaveAttribute("aria-current", "step");
  });

  it("SABOTAGE: a step the server reports unknown is never drawn ✓", async () => {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "unknown", 2: "unknown" };
    srv.reasons = { 1: "could not check: OperationalError", 2: "could not check: Timeout" };
    const user = userEvent.setup();
    renderFrame();
    // Welcome and Sections carry no step strip; a step screen does.
    await enter(user, "where");
    await waitFor(() => expect(railItem("project").dataset.status).toBe("unknown"));
    expect(within(railItem("project")).queryByText("✓")).not.toBeInTheDocument();
    expect(within(railItem("project")).getByText("?")).toBeInTheDocument();
    expect(railItem("first_job").dataset.status).toBe("unknown");
    // The reason is shown, not swallowed.
    expect(screen.getByText(/OperationalError/)).toBeInTheDocument();
    expect(railItem("where").dataset.status).toBe("done");
  });
});

// ── Chip and Finish (D8) ─────────────────────────────────────────────────────────────

describe("the chip and Finish", () => {
  it("Esc is Finish later: closes, records dismissed, and leaves the chip", async () => {
    srv.projects = [CORE];
    const user = userEvent.setup();
    renderFrame();
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(srv.marks).toEqual(["quickstart_dismissed"]);
    expect(screen.getByRole("button", { name: /Finish setup/ })).toBeInTheDocument();
  });

  it("the chip reopens on the first unfinished step, and disappears after Finish", async () => {
    srv.projects = [CORE];
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    srv.statuses = { 0: "done" };
    srv.details = { 0: "this_computer" };
    const user = userEvent.setup();
    renderFrame();
    const chip = await screen.findByRole("button", { name: /Finish setup/ });
    await user.click(chip);
    await enter(user, "project");
    expect(await screen.findByRole("heading", { name: "Confirm your project" })).toBeInTheDocument();

    // Walk to Finish without doing anything else: Finish is always reachable.
    await user.click(screen.getByRole("checkbox", { name: /workspace I want agents/ }));
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Pick a model" });
    await user.click(screen.getByRole("radio", { name: /Local/ }));
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Connect your agent" });
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Give it a first job" });
    await user.click(screen.getByRole("button", { name: "Finish" }));

    const finish = await screen.findByRole("heading", { name: "You're set up" });
    const open = within(finish.parentElement as HTMLElement).getByRole("list", { name: "Steps still open" });
    expect(within(open).getByText(/Model — pending/)).toBeInTheDocument();
    expect(within(open).getByText(/First job — pending/)).toBeInTheDocument();
    // Walking past ③ proved nothing: Finish says so, naming the route.
    expect(within(open).getByText("Agent connection unverified — gban CLI")).toBeInTheDocument();

    // With a project the frame offers the app tour (GRPH-1363); skipping it still finishes.
    expect(screen.getByRole("button", { name: "Take the 2-minute tour" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Skip for now" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(srv.marks).toContain("quickstart_finished");
    await waitFor(() => expect(screen.queryByRole("button", { name: /Finish setup/ })).not.toBeInTheDocument());
  });
});

describe("hosted", () => {
  it("never shows step ⓪", async () => {
    srv.hosted = true;
    srv.projects = [CORE];
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "project");
    expect(await screen.findByRole("heading", { name: "Confirm your project" })).toBeInTheDocument();
    expect(rail().querySelector('[data-step="where"]')).toBeNull();
    expect(document.querySelector('[data-section="where"]')).toBeNull();
    expect(screen.queryByText("Where is Graphban running?")).not.toBeInTheDocument();
  });
});

describe("step ⓪ on a dedicated server", () => {
  it("stores the address and says only the browser was proven", async () => {
    srv.projects = [CORE];
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "where");
    await screen.findByRole("heading", { name: "Where is Graphban running?" });
    await user.click(screen.getByRole("radio", { name: /On a dedicated server/ }));
    const addr = screen.getByLabelText("Server address");
    await user.type(addr, "http://ubuntu-srv:8080/");
    expect(screen.getByText(/Unknown — not checked/)).toBeInTheDocument();
    expect(screen.getByText(/proves the browser can reach it, not your dev machine/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Confirm your project" });
    expect(srv.confirms).toEqual([{ decision: "server", where: "dedicated_server", address: "http://ubuntu-srv:8080" }]);
  });
});

// ── The derivation on its own ────────────────────────────────────────────────────────

describe("③ Connect your agent", () => {
  function atConnect() {
    srv.projects = [CORE];
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    srv.statuses = { 0: "done", 1: "done" };
    srv.details = { 0: "this_computer" };
    srv.offline = true;
  }
  async function open(user: ReturnType<typeof userEvent.setup>) {
    renderFrame();
    await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
    await enter(user, "connect");
    await screen.findByRole("heading", { name: "Connect your agent" });
  }

  it("the gban route shows three commands, Next is enabled, and ③ stays PENDING through First job", async () => {
    atConnect();
    const user = userEvent.setup();
    await open(user);
    expect(screen.getByText("uv tool install graphban-cli && uv tool install graphban-fleet")).toBeInTheDocument();
    // Global options precede the subcommand: `gban login --server …` exits 2 under argparse.
    expect(screen.getByText(/^gban --server \S+ login --pair$/)).toBeInTheDocument();
    expect(screen.getByText("gban --project core setup")).toBeInTheDocument();
    expect(screen.queryByText(/gban setup --/)).not.toBeInTheDocument();
    expect(screen.getByText(/then restart your agent/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Give it a first job" });
    expect(railItem("connect").dataset.status).toBe("pending");
    expect(within(railItem("connect")).queryByText("✓")).not.toBeInTheDocument();
  });

  it("a project with a repo shows the trial order: install, login, adopt, --apply, --undo (GRPH-2422)", async () => {
    atConnect();
    srv.projects = [{ ...CORE, repo_url: "https://github.com/acme/app.git" }];
    const user = userEvent.setup();
    await open(user);
    // Exact text per element, so `gban adopt --apply` cannot stand in for `gban adopt`.
    const els = [
      "uv tool install graphban-cli && uv tool install graphban-fleet",
      /^gban --server \S+ login$/,
      "cd ~/code/app && gban adopt",
      "gban adopt --apply",
      "gban adopt --undo",
    ].map((m) => screen.getByText(m));
    for (let i = 1; i < els.length; i++) {
      expect(els[i - 1].compareDocumentPosition(els[i]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    }
    expect(screen.queryByText(/gban --project core setup/)).not.toBeInTheDocument();
  });

  it("step ④ names the agent chosen at ③, not a generic 'your agent'", async () => {
    atConnect();
    const user = userEvent.setup();
    await open(user);
    await user.selectOptions(screen.getByLabelText("Which agent?"), "grok");
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Give it a first job" });
    expect(screen.getByText("Paste into Grok")).toBeInTheDocument();
    expect(screen.queryByText("Paste into Claude Code")).not.toBeInTheDocument();
    expect(screen.queryByText(/Paste into your agent/i)).not.toBeInTheDocument();
  });

  it("an agent the CLI does not configure is switched to paste-a-key", async () => {
    atConnect();
    const user = userEvent.setup();
    await open(user);
    await user.selectOptions(screen.getByLabelText("Which agent?"), "cursor");
    expect(screen.getByRole("radio", { name: /the gban CLI/ })).toBeDisabled();
    expect(screen.getByRole("radio", { name: /Just paste a key/ })).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByText("uv tool install graphban-cli")).not.toBeInTheDocument();
  });

  it("paste route mints a quickstart key, polls, and ticks only when the server says so", async () => {
    atConnect();
    const user = userEvent.setup();
    await open(user);
    await user.click(screen.getByRole("radio", { name: /Just paste a key/ }));
    await user.click(screen.getByRole("button", { name: /Create a key for Claude Code/ }));
    expect(await screen.findByText("Waiting for your agent's first call…")).toBeInTheDocument();
    expect(srv.minted).toEqual(["quickstart"]);
    expect(railItem("connect").dataset.status).toBe("pending");
    srv.statuses[5] = "done";
    srv.details[5] = "First call from key 'alex-mbp' at 13:42.";
    await waitFor(() => expect(railItem("connect").dataset.status).toBe("done"), { timeout: 5000 });
    expect(screen.getByText(/First call from key 'alex-mbp'/)).toBeInTheDocument();
  }, 10000);

  it("SABOTAGE: an API that errors mid-poll shows ③ unknown, not a stale ✓", async () => {
    atConnect();
    srv.statuses[5] = "done";
    srv.details[5] = "First call from key 'alex-mbp'.";
    const user = userEvent.setup();
    renderFrame();
    await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
    await enter(user, "connect");
    await waitFor(() => expect(railItem("connect").dataset.status).toBe("done"));
    srv.setupFails = true;
    await waitFor(() => expect(railItem("connect").dataset.status).toBe("unknown"), { timeout: 5000 });
    expect(within(railItem("connect")).queryByText("✓")).not.toBeInTheDocument();
  }, 10000);

  it("API down behind nginx: the reason is one plain line, never the 502 page (GRPH-1547)", async () => {
    // The real request path, against a fetch that answers like nginx with the API stopped.
    const real = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
    const { api } = await import("@/lib/api");
    const html502 =
      "<html>\r\n<head><title>502 Bad Gateway</title></head>\r\n<body>\r\n<center><h1>502 Bad Gateway</h1></center>\r\n" +
      "<hr><center>nginx/1.27.0</center>\r\n</body>\r\n</html>\r\n<!-- a padding to disable MSIE and Chrome friendly error page -->\r\n";
    vi.stubGlobal("fetch", vi.fn(async () => new Response(html502, { status: 502, headers: { "Content-Type": "text/html" } })));
    const original = vi.mocked(api.projectSetup).getMockImplementation()!;
    vi.mocked(api.projectSetup).mockImplementation(async (id: string) =>
      srv.setupFails ? real.api.projectSetup(id) : original(id),
    );
    try {
      atConnect();
      srv.statuses[5] = "done";
      const user = userEvent.setup();
      renderFrame();
      await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
      await enter(user, "connect");
      await waitFor(() => expect(railItem("connect").dataset.status).toBe("done"));
      srv.setupFails = true;
      await waitFor(() => expect(railItem("connect").dataset.status).toBe("unknown"), { timeout: 5000 });
      const unknown = await screen.findByRole("list", { name: "Steps that could not be checked" });
      const lines = within(unknown).getAllByRole("listitem");
      expect(lines).toHaveLength(1);
      expect(lines[0]).toHaveTextContent("? UNKNOWN Could not read setup: the API is unreachable (502 from the proxy)");
      const dialog = screen.getByRole("dialog");
      expect(dialog.textContent).not.toMatch(/Bad Gateway|nginx|padding|<|>/);
    } finally {
      vi.mocked(api.projectSetup).mockImplementation(original);
      vi.unstubAllGlobals();
    }
  }, 10000);
});

describe("deriveMarks", () => {
  const base = (over: Partial<ProjectSetup> = {}): ProjectSetup => ({
    project_id: "p",
    offline: false,
    onboarding: null,
    steps: [0, 1, 2, 3, 4, 5].map((n) => ({ step: n, name: "", status: "pending", detail: "0 x.", how: "" })),
    ...over,
  });

  it("a failed setup read is unknown everywhere, never pending or done", () => {
    const m = deriveMarks({ projectId: "p", setupError: new Error("503") });
    for (const s of Object.values(m)) {
      expect(s.status).toBe("unknown");
      expect(s.reason).toMatch(/503/);
    }
  });

  it("an unexpected status is not a ✓", () => {
    const setup = base();
    (setup.steps[1] as { status: string }).status = "action_required";
    expect(deriveMarks({ projectId: "p", setup }).project.status).toBe("pending");
  });

  it("a missing server step is unknown, not pending", () => {
    const setup = base({ steps: [] });
    expect(deriveMarks({ projectId: "p", setup }).where.status).toBe("unknown");
  });

  it("model: offline decision or a valid chat credential for this project; an unverified one is unknown", () => {
    expect(deriveMarks({ projectId: "p", setup: base({ offline: true }) }).model.status).toBe("done");
    const cred = {
      id: "c", kind: "anthropic", label: "Claude", base_url: "", model: "", key_set: true,
      state: "pending_validation" as const, last_error: "", serves: "chat", used_by: ["p"],
      falling_back: [], is_default: false, is_fallback: false, is_embed: false, is_decider: false,
    };
    expect(deriveMarks({ projectId: "p", setup: base(), credentials: [cred] }).model.status).toBe("unknown");
    expect(
      deriveMarks({ projectId: "p", setup: base(), credentials: [{ ...cred, state: "valid" }] }).model.status,
    ).toBe("done");
    expect(deriveMarks({ projectId: "p", setup: base(), credentials: [] }).model.status).toBe("pending");
  });

  it("first job is done only when all three counts are", () => {
    const setup = base();
    setup.steps[2].status = "done";
    setup.steps[3].status = "done";
    expect(deriveMarks({ projectId: "p", setup }).first_job.status).toBe("pending");
    setup.steps[4].status = "done";
    expect(deriveMarks({ projectId: "p", setup }).first_job.status).toBe("done");
  });

  it("chip counts numbered steps only, and reopens on the first not done", () => {
    const steps = stepsFor(false);
    const m = deriveMarks({ projectId: "p", setup: base({ offline: true }) });
    expect(chipCount(steps, m)).toEqual({ done: 1, total: 4 });
    expect(firstUnfinished(steps, m)).toBe("where");
    expect(stepsFor(true)).not.toContain("where");
  });

  it("⓪ inference names its evidence; stored answers read back", () => {
    expect(inferWhere("http://localhost:8080").where).toBe("this_computer");
    expect(inferWhere("http://127.0.0.1:5173").where).toBe("this_computer");
    const srvGuess = inferWhere("http://ubuntu-srv:8080");
    expect(srvGuess).toEqual({
      where: "dedicated_server",
      evidence: "you opened Graphban at ubuntu-srv:8080",
      address: "http://ubuntu-srv:8080",
    });
    expect(storedWhere({ step: 0, name: "", status: "done", detail: "dedicated_server at http://x", how: "" })).toBe(
      "dedicated_server",
    );
    expect(storedWhere({ step: 0, name: "", status: "pending", detail: "this_computer", how: "" })).toBeNull();
  });
});


describe("accent swatches leave the focus ring alone (GRPH-1767)", () => {
  const QUICK_RING = "0 0 0 2px var(--color-surface-2), 0 0 0 4px var(--color-fg)";
  const FIRST_RING = "0 0 0 2px var(--color-surface-3), 0 0 0 4px var(--color-fg)";

  function expectSelectedRing(el: HTMLElement, shadow: string) {
    // An inline outline beats the global :focus-visible rule. The selected swatch must not set one.
    expect(el.style.outline).toBe("");
    expect(el).toHaveStyle({ boxShadow: shadow, outlineOffset: "5px" });
    // The focus ring starts outside the 4px selection ring, so the two do not overlap.
    expect(Number.parseFloat(el.style.outlineOffset)).toBeGreaterThan(4);
  }

  it("quick start: a focused swatch, selected or not, has no inline outline", async () => {
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "project");
    expect(await screen.findByRole("heading", { name: "Create your project" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    const selected = screen.getByRole("button", { name: "accent #c6f24e" });
    const other = screen.getByRole("button", { name: "accent #a78bfa" });
    expectSelectedRing(selected, QUICK_RING);
    expect(other.style.outline).toBe("");
    expect(other.style.boxShadow).toBe("");
    expect(other).toHaveStyle({ outlineOffset: "5px" });

    selected.focus();
    expect(selected).toHaveFocus();
    expect(selected.style.outline).toBe("");
    await user.click(other);
    expect(other).toHaveAttribute("aria-pressed", "true");
    expectSelectedRing(other, QUICK_RING);
    expect(selected).toHaveAttribute("aria-pressed", "false");
    expect(selected.style.outline).toBe("");
    expect(selected.style.boxShadow).toBe("");
  });

  it("first project: a focused swatch, selected or not, has no inline outline", async () => {
    const user = userEvent.setup();
    // Finished onboarding and no project is the only path that still mounts CreateFirstProject.
    srv.onboarding = { quickstart_finished_at: "2026-11-01T00:00:00Z" };
    srv.projects = [];
    renderFrame();
    expect(await screen.findByRole("heading", { name: "Create your first project" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const selected = screen.getByRole("button", { name: "accent #c6f24e" });
    const other = screen.getByRole("button", { name: "accent #a78bfa" });
    expectSelectedRing(selected, FIRST_RING);
    expect(other.style.outline).toBe("");
    expect(other.style.boxShadow).toBe("");
    expect(other).toHaveStyle({ outlineOffset: "5px" });

    selected.focus();
    expect(selected).toHaveFocus();
    expect(selected.style.outline).toBe("");
    await user.click(other);
    expect(other).toHaveAttribute("aria-pressed", "true");
    expectSelectedRing(other, FIRST_RING);
    expect(selected).toHaveAttribute("aria-pressed", "false");
    expect(selected.style.outline).toBe("");
    expect(selected.style.boxShadow).toBe("");
  });
});

describe("accent pickers offer the twelve hues (GRPH-1769)", () => {
  const HERE = dirname(fileURLToPath(import.meta.url));
  const PALETTE = PROJECT_ACCENT_SWATCHES.map((swatch) => swatch.hex);
  // The old six included these. Blocked's token is #ff6b6b; #ff8f8f is the near-blocked
  // swatch the wizard already dropped, so it is banned by name as well as by the token scan.
  const NAMED_STATUS = ["#7ca2ff", "#e0b34a", "#5fd07a", "#ff8f8f"];

  function themeHexTokens(css: string): Record<string, string> {
    const tokens: Record<string, string> = {};
    for (const match of css.matchAll(/--(color-[a-z0-9_-]+):\s*(#[0-9a-fA-F]{6})\s*;/g)) {
      tokens[match[1]!] = match[2]!.toLowerCase();
    }
    return tokens;
  }

  function offeredAccents(): string[] {
    return screen.getAllByRole("button", { name: /^accent / }).map((el) => {
      const hex = (el.getAttribute("aria-label") ?? "").replace(/^accent /, "").toLowerCase();
      expect(el).toHaveStyle({ backgroundColor: hex });
      return hex;
    });
  }

  function expectPalette(hexes: string[]) {
    expect(hexes).toEqual(PALETTE);
    const tokens = themeHexTokens(readFileSync(join(HERE, "../../index.css"), "utf8"));
    const palette = new Set(hexes);
    // Lime is the brand accent, so it is also --color-st-in_progress. Every other
    // status token must be absent, or a new project tile reads as a status.
    const overlaps = Object.entries(tokens).filter(
      ([key, value]) => key.startsWith("color-st-") && palette.has(value),
    );
    expect(overlaps).toEqual([["color-st-in_progress", "#c6f24e"]]);
    for (const banned of NAMED_STATUS) expect(palette.has(banned)).toBe(false);
  }

  it("quick start offers the twelve hues, in that order, and no status colour but lime", async () => {
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "project");
    expect(await screen.findByRole("heading", { name: "Create your project" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    expectPalette(offeredAccents());
  });

  it("first project offers the twelve hues, in that order, and no status colour but lime", async () => {
    srv.onboarding = { quickstart_finished_at: "2026-11-01T00:00:00Z" };
    srv.projects = [];
    renderFrame();
    expect(await screen.findByRole("heading", { name: "Create your first project" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expectPalette(offeredAccents());
  });
});

describe("step ① posture check (GRPH-1365)", () => {
  const GOOD = {
    jwt_secret_set: true, jwt_secret_strong: true, signup_open: false,
    secret_encryption_key_set: true, app_base_url_set: true, request_on_loopback: true,
  };

  async function toProjectStep() {
    const user = userEvent.setup();
    srv.projects = [CORE];
    renderFrame();
    await enter(user, "where");
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await screen.findByRole("heading", { name: "Confirm your project" });
    return user;
  }

  it("shows one collapsed line on this computer when something is wrong, with the env line under Advanced", async () => {
    srv.posture = { ...GOOD, jwt_secret_set: false, jwt_secret_strong: false };
    const user = await toProjectStep();
    expect(await screen.findByText(/1 setting to fix before you expose this box/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    expect(screen.getByText("JWT_SECRET=$(openssl rand -hex 32)")).toBeInTheDocument();
  });

  it.each([
    [false, "SIGNUP_MODE=closed"],
    [true, "SIGNUP_MODE=invite_only"],
  ])("gives the sign-up advice that works when hosted is %s (GRPH-3365)", async (hosted, env) => {
    srv.hosted = hosted;
    srv.posture = { ...GOOD, signup_open: true };
    srv.projects = [CORE];
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "project");
    await screen.findByRole("heading", { name: "Confirm your project" });
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    expect(await screen.findByText(env)).toBeInTheDocument();
  });

  it("shows nothing when the box is fine", async () => {
    srv.posture = GOOD;
    await toProjectStep();
    await waitFor(() => expect(screen.queryByText(/safe to expose/)).not.toBeInTheDocument());
  });

  it("shows nothing — not an all-clear — when the caller is not an admin", async () => {
    srv.posture = null;
    await toProjectStep();
    expect(screen.queryByText(/safe to expose/)).not.toBeInTheDocument();
  });

  it("saves the Repository field from Advanced onto the project", async () => {
    const user = await toProjectStep();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    await user.type(screen.getByLabelText("Repository"), "https://github.com/acme/app");
    await user.click(screen.getByRole("checkbox", { name: /This is the workspace I want agents writing to/ }));
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(srv.repoPatches).toEqual([{ repo_url: "https://github.com/acme/app" }]));
  });

  describe("BYOK plaintext warning (GRPH-1445)", () => {
    async function toClaudeCard() {
      const user = await toProjectStep();
      await user.click(screen.getByRole("checkbox", { name: /workspace I want agents/ }));
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await screen.findByRole("heading", { name: "Pick a model" });
      await user.click(screen.getByRole("radio", { name: /Cloud/ }));
      await screen.findByLabelText("Anthropic API key");
      return user;
    }

    it("GRPH-3366: a key typed and left to Next is saved, not dropped", async () => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear();
      await toClaudeCard();
      const user = userEvent.setup();
      await user.type(screen.getByLabelText("Anthropic API key"), "sk-ant-typed");
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() =>
        expect(api.createCredential).toHaveBeenCalledWith("core", expect.objectContaining({ api_key: "sk-ant-typed" })),
      );
    });

    it("GRPH-3366: Test call then Next stores the key once", async () => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear();
      await toClaudeCard();
      const user = userEvent.setup();
      await user.type(screen.getByLabelText("Anthropic API key"), "sk-ant-typed");
      await user.click(screen.getByRole("button", { name: "Test call" }));
      expect(await screen.findByText(/Answered\. Saved and set/)).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByLabelText("Anthropic API key")).not.toBeInTheDocument());
      expect(api.createCredential).toHaveBeenCalledTimes(1);
      expect(api.createCredential).toHaveBeenCalledWith("core", expect.objectContaining({ api_key: "sk-ant-typed" }));
    });

    it("GRPH-3366: an edit after Test call is what Next stores", async () => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear();
      await toClaudeCard();
      const user = userEvent.setup();
      await user.type(screen.getByLabelText("Anthropic API key"), "sk-ant-typed");
      await user.click(screen.getByRole("button", { name: "Test call" }));
      expect(await screen.findByText(/Answered\. Saved and set/)).toBeInTheDocument();
      await user.type(screen.getByLabelText("Anthropic API key"), "-v2");
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByLabelText("Anthropic API key")).not.toBeInTheDocument());
      expect(api.createCredential).toHaveBeenCalledTimes(2);
      expect(api.createCredential).toHaveBeenLastCalledWith(
        "core",
        expect.objectContaining({ api_key: "sk-ant-typed-v2" }),
      );
    });

    async function toOllamaCard() {
      const user = await toProjectStep();
      await user.click(screen.getByRole("checkbox", { name: /workspace I want agents/ }));
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await screen.findByRole("heading", { name: "Pick a model" });
      await user.click(screen.getByRole("radio", { name: /Ollama/ }));
      await screen.findByLabelText("Ollama URL");
      return user;
    }

    it.each([
      { label: "Anthropic API key", open: toClaudeCard, value: "sk-ant-first" },
      { label: "Ollama URL", open: toOllamaCard, value: "http://gpu-box:11434" },
    ])("GRPH-3366: $label cannot change while Next saves it", async ({ label, open, value }) => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      let finishSave!: () => void;
      const pending = new Promise<void>((resolve) => { finishSave = resolve; });
      vi.mocked(api.createCredential).mockImplementationOnce(async () => {
        await pending;
        return { id: "c-new", state: "valid" };
      });
      await open();
      const user = userEvent.setup();
      const input = screen.getByLabelText(label);
      await user.clear(input);
      await user.type(input, value);
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await user.type(input, "-edited");
      expect(input).toHaveValue(value);
      expect(input).toBeDisabled();
      finishSave();
      await waitFor(() => expect(input).not.toBeInTheDocument());
    });

    const OLLAMA_DEFAULT = "http://host.docker.internal:11434";

    it.each([
      { first: "claude", second: "ollama", open: toClaudeCard, other: /Ollama/, back: /Cloud/, url: "http://gpu-box:11434" },
      { first: "ollama", second: "claude", open: toOllamaCard, other: /Cloud/, back: /Ollama/, url: "http://gpu-box:11434" },
      // The prefilled address, never edited: Probe stored it, so Next must still reselect it.
      { first: "claude", second: "ollama", open: toClaudeCard, other: /Ollama/, back: /Cloud/, url: OLLAMA_DEFAULT },
      { first: "ollama", second: "claude", open: toOllamaCard, other: /Cloud/, back: /Ollama/, url: OLLAMA_DEFAULT },
    ])("GRPH-3366: Next reselects $first after saving both providers (Ollama at $url)", async ({ first, second, open, other, back, url: address }) => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear()
        .mockResolvedValueOnce({ id: first, state: "valid" })
        .mockResolvedValueOnce({ id: second, state: "valid" });
      vi.mocked(api.setProjectCredential).mockClear();
      const user = await open();
      const saveClaude = async () => {
        await user.type(screen.getByLabelText("Anthropic API key"), "sk-ant-first");
        await user.click(screen.getByRole("button", { name: "Test call" }));
        await screen.findByText(/Answered\. Saved and set/);
      };
      const saveOllama = async () => {
        const url = screen.getByLabelText("Ollama URL");
        if (address === OLLAMA_DEFAULT) {
          expect(url).toHaveValue(OLLAMA_DEFAULT);
        } else {
          await user.clear(url);
          await user.type(url, address);
        }
        await user.click(screen.getByRole("button", { name: "Probe" }));
        await screen.findByText(/Answered\. Saved and set/);
      };
      await (first === "claude" ? saveClaude() : saveOllama());
      await user.click(screen.getByRole("radio", { name: other }));
      await (first === "claude" ? saveOllama() : saveClaude());
      await user.click(screen.getByRole("radio", { name: back }));
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByText("Pick a model")).not.toBeInTheDocument());
      expect(api.createCredential).toHaveBeenCalledTimes(2);
      expect(api.setProjectCredential).toHaveBeenLastCalledWith("core", { credential_id: first });
      expect(vi.mocked(api.setProjectCredential).mock.calls.map((c) => c[1].credential_id)).toEqual([first, second, first]);
    });

    it("GRPH-3366: Next stores the prefilled Ollama address when Ollama was picked and never probed", async () => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear().mockResolvedValueOnce({ id: "ollama", state: "valid" });
      vi.mocked(api.setProjectCredential).mockClear();
      const user = await toOllamaCard();
      expect(screen.getByLabelText("Ollama URL")).toHaveValue(OLLAMA_DEFAULT);
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByText("Pick a model")).not.toBeInTheDocument());
      expect(api.createCredential).toHaveBeenCalledTimes(1);
      expect(api.createCredential).toHaveBeenCalledWith(
        "core",
        expect.objectContaining({ kind: "ollama", base_url: OLLAMA_DEFAULT }),
      );
      expect(api.setProjectCredential).toHaveBeenLastCalledWith("core", { credential_id: "ollama" });
    });

    it("GRPH-3366: Next leaves the prefilled Ollama address alone when Ollama already answers the project", async () => {
      srv.posture = GOOD;
      srv.chat = { id: "own", kind: "ollama", label: "Local", model: "custom", source: "project" };
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear();
      vi.mocked(api.setProjectCredential).mockClear();
      const user = await toProjectStep();
      await user.click(screen.getByRole("checkbox", { name: /workspace I want agents/ }));
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await screen.findByRole("heading", { name: "Pick a model" });
      expect(screen.getByRole("radio", { name: /Ollama/ })).toBeChecked();
      expect(screen.getByLabelText("Ollama URL")).toHaveValue(OLLAMA_DEFAULT);
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByText("Pick a model")).not.toBeInTheDocument());
      expect(api.createCredential).not.toHaveBeenCalled();
      expect(api.setProjectCredential).not.toHaveBeenCalled();
    });

    it("GRPH-3366: Next reuses a key saved earlier in the visit instead of storing it again", async () => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear()
        .mockResolvedValueOnce({ id: "k1", state: "valid" })
        .mockResolvedValueOnce({ id: "k2", state: "valid" });
      vi.mocked(api.setProjectCredential).mockClear();
      const user = await toClaudeCard();
      const key = screen.getByLabelText("Anthropic API key");
      await user.type(key, "sk-ant-one");
      await user.click(screen.getByRole("button", { name: "Test call" }));
      await screen.findByText(/Answered\. Saved and set/);
      await user.clear(key);
      await user.type(key, "sk-ant-two");
      await user.click(screen.getByRole("button", { name: "Test call" }));
      await screen.findByText(/Answered\. Saved and set/);
      await user.clear(key);
      await user.type(key, "sk-ant-one");
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByText("Pick a model")).not.toBeInTheDocument());
      expect(api.createCredential).toHaveBeenCalledTimes(2);
      expect(api.setProjectCredential).toHaveBeenLastCalledWith("core", { credential_id: "k1" });
    });

    it("GRPH-3366: Probe then Next stores a custom Ollama URL once", async () => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear();
      const user = await toOllamaCard();
      const url = screen.getByLabelText("Ollama URL");
      await user.clear(url);
      await user.type(url, "http://gpu-box:11434");
      await user.click(screen.getByRole("button", { name: "Probe" }));
      expect(await screen.findByText(/Answered\. Saved and set/)).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByLabelText("Ollama URL")).not.toBeInTheDocument());
      expect(api.createCredential).toHaveBeenCalledTimes(1);
      expect(api.createCredential).toHaveBeenCalledWith(
        "core",
        expect.objectContaining({ kind: "ollama", base_url: "http://gpu-box:11434" }),
      );
    });

    it("GRPH-3366: an edit after Probe is what Next stores", async () => {
      srv.posture = GOOD;
      const { api } = await import("@/lib/api");
      vi.mocked(api.createCredential).mockClear();
      const user = await toOllamaCard();
      const url = screen.getByLabelText("Ollama URL");
      await user.clear(url);
      await user.type(url, "http://gpu-box:11434");
      await user.click(screen.getByRole("button", { name: "Probe" }));
      expect(await screen.findByText(/Answered\. Saved and set/)).toBeInTheDocument();
      await user.clear(screen.getByLabelText("Ollama URL"));
      await user.type(screen.getByLabelText("Ollama URL"), "http://other-box:11434");
      await user.click(screen.getByRole("button", { name: "Next →" }));
      await waitFor(() => expect(screen.queryByLabelText("Ollama URL")).not.toBeInTheDocument());
      expect(api.createCredential).toHaveBeenCalledTimes(2);
      expect(api.createCredential).toHaveBeenLastCalledWith(
        "core",
        expect.objectContaining({ kind: "ollama", base_url: "http://other-box:11434" }),
      );
    });

    it("warns when the key is unset", async () => {
      srv.posture = { ...GOOD, secret_encryption_key_set: false };
      await toClaudeCard();
      expect(await screen.findByText(/SECRET_ENCRYPTION_KEY is unset on this box/)).toBeInTheDocument();
    });

    it("is silent when the key is set", async () => {
      srv.posture = GOOD;
      await toClaudeCard();
      await waitFor(() => expect(srv.posture).toBe(GOOD));
      expect(screen.queryByText(/stored unencrypted/)).not.toBeInTheDocument();
      expect(screen.queryByText(/Could not check/)).not.toBeInTheDocument();
    });

    it("says plainly it could not check when the posture is unreadable", async () => {
      srv.posture = null;
      await toClaudeCard();
      expect(await screen.findByText(/Could not check whether SECRET_ENCRYPTION_KEY is set/)).toBeInTheDocument();
      expect(screen.queryByText(/stored unencrypted/)).not.toBeInTheDocument();
    });
  });
});

describe("two-pane hero (GRPH-1509, GRPH-2099)", () => {
  const all = stepsFor(false);
  const marksOf = (status: SetupStatus) =>
    Object.fromEntries(all.map((s) => [s, { status }])) as Parameters<typeof Hero>[0]["marks"];
  const animated = (el: HTMLElement) => [...el.querySelectorAll<SVGElement>("*")].filter((n) => !!n.style.animation);

  for (const step of all) {
    for (const status of ["done", "pending", "unknown"] as const) {
      it(`${step} · ${status} draws the ${status} hero`, () => {
        const { getByTestId } = render(<Hero steps={all} marks={marksOf(status)} screen={step} />);
        const hero = getByTestId("qs-hero");
        expect(hero.getAttribute("data-hero-state")).toBe(status);
        expect(heroState(all, marksOf(status), step)).toBe(status);
        // Flow only for a pending step that is waiting on something live; never done/unknown.
        const live = status === "pending" && (step === "connect" || step === "first_job");
        expect(hero.getAttribute("data-flowing")).toBe(live ? "true" : "false");
        expect(animated(hero).length > 0).toBe(live);
      });
    }
  }

  for (const screenName of ["welcome", "sections", "where", "project", "model", "connect", "first_job"] as const) {
    it(`${screenName} draws the wizard graphic and the logo, not the old arc`, () => {
      const { getByTestId } = render(<Hero steps={all} marks={marksOf("pending")} screen={screenName} />);
      const hero = getByTestId("qs-hero");
      expect(within(hero).getByTestId("pw-hero")).toBeInTheDocument();
      expect(within(hero).getByTestId("logo-mark")).toBeInTheDocument();
      expect(hero).toHaveTextContent("Graphban");
      expect(hero.innerHTML).not.toContain("M10 100 C 90 100");
    });
  }

  it("the hero's caption names the step and the choice", () => {
    const { getByTestId, rerender } = render(<Hero steps={all} marks={marksOf("pending")} screen="welcome" />);
    expect(getByTestId("qs-caption")).toHaveTextContent("WELCOME");
    rerender(<Hero steps={all} marks={marksOf("pending")} screen="sections" />);
    for (const l of ["SETUP", "CONCEPTS", "LAYOUT"]) expect(within(getByTestId("pw-hero")).getByText(l)).toBeInTheDocument();
    rerender(<Hero steps={all} marks={marksOf("pending")} screen="where" where="this_computer" />);
    expect(getByTestId("qs-caption")).toHaveTextContent("WHERE · THIS COMPUTER");
  });

  it("under prefers-reduced-motion no hero element carries an animation", () => {
    // jsdom has no matchMedia; this one answers "reduce" for the reduced-motion query.
    const had = window.matchMedia;
    window.matchMedia = ((q: string) =>
      ({ matches: q.includes("reduce"), media: q, addEventListener: vi.fn(), removeEventListener: vi.fn() }) as unknown as MediaQueryList);
    try {
      for (const screenName of ["connect", "first_job", "where", "model", "welcome"] as const) {
        const { getByTestId, unmount } = render(<Hero steps={all} marks={marksOf("pending")} screen={screenName} />);
        expect(animated(getByTestId("qs-hero"))).toEqual([]);
        expect(getByTestId("qs-hero").getAttribute("data-flowing")).toBe("false");
        unmount();
      }
    } finally {
      window.matchMedia = had;
    }
  });

  it("the dialog is a fixed-height 960px frame with the hero beside the steps", async () => {
    renderFrame();
    const dialog = await screen.findByRole("dialog");
    expect(dialog.className).toContain("max-w-[960px]");
    expect(dialog.className).toContain("h-[min(640px,92vh)]");
    expect(dialog.className).not.toContain("max-h-[92vh]");
    expect(within(dialog).getByTestId("qs-hero")).toBeInTheDocument();
    expect(within(dialog).getByRole("heading", { name: "Welcome to Graphban." })).toBeInTheDocument();
  });

  it("on Where, Project and Model the footer is the pinned bar outside the scrolling body", async () => {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "done" };
    srv.details = { 0: "this_computer" };
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "where");
    for (const heading of ["Where is Graphban running?", "Confirm your project", "Pick a model"]) {
      await screen.findByRole("heading", { name: heading });
      const body = screen.getByTestId("qs-body");
      const footer = screen.getByTestId("qs-footer");
      expect(body.className).toContain("overflow-y-auto");
      expect(body.contains(footer)).toBe(false);
      expect(footer.parentElement).toBe(body.parentElement);
      const next = within(footer).getByRole("button", { name: "Next →" });
      expect(within(footer).getByRole("button", { name: "← Back" })).toBeInTheDocument();
      expect(within(body).queryByRole("button", { name: "Next →" })).toBeNull();
      if (heading !== "Pick a model") await user.click(next);
    }
  });

  it("Model with Ollama chosen fans OFFLINE / OLLAMA / CLAUDE with OLLAMA lit; Where on a server lights SERVER", async () => {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "done" };
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "model");
    await screen.findByRole("heading", { name: "Pick a model" });
    await user.click(screen.getByRole("radio", { name: /Ollama/ }));
    const hero = () => screen.getByTestId("pw-hero");
    await waitFor(() => expect(screen.getByTestId("qs-caption")).toHaveTextContent("MODEL · OLLAMA"));
    for (const l of ["OFFLINE", "OLLAMA", "CLAUDE"]) expect(within(hero()).getByText(l)).toBeInTheDocument();
    const on = hero().querySelectorAll("[data-on]");
    expect(on).toHaveLength(1);
    expect(within(hero()).getByText("OLLAMA").getAttribute("fill")).toBe("var(--color-accent)");
    expect(within(hero()).getByText("OFFLINE").getAttribute("fill")).not.toBe("var(--color-accent)");

    await user.click(screen.getByRole("button", { name: "← Back" }));
    await user.click(screen.getByRole("button", { name: "← Back" }));
    await screen.findByRole("heading", { name: "Where is Graphban running?" });
    await user.click(screen.getByRole("radio", { name: /On a dedicated server/ }));
    await waitFor(() => expect(screen.getByTestId("qs-caption")).toHaveTextContent("WHERE · SERVER"));
    expect(within(hero()).getByText("THIS COMPUTER")).toBeInTheDocument();
    expect(within(hero()).getByText("SERVER").getAttribute("fill")).toBe("var(--color-accent)");
  });

  it("Model fans one more branch per offered harness (GRPH-2096)", async () => {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "done" };
    srv.harnesses = [
      { name: "claude", label: "Claude Code", installed: true, version: "1", same_host: true, state: "available", available: true, command: "", detail: "", machine: "m", token_held: true },
    ];
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "model");
    await user.click(await waitFor(() => screen.getByTestId("qs-model-harness:claude").querySelector("input")!));
    await waitFor(() => expect(screen.getByTestId("qs-caption")).toHaveTextContent("MODEL · CLAUDE CODE"));
    expect(within(screen.getByTestId("pw-hero")).getByText("CLAUDE")).toBeInTheDocument();
  });
});

describe("Welcome and Sections (GRPH-1510)", () => {
  it("first open shows Welcome; its primary action leads to Sections listing steps, Tour and Concepts", async () => {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "unknown" };
    srv.reasons = { 1: "could not check: Timeout" };
    srv.details = { 0: "this_computer" };
    const user = userEvent.setup();
    renderFrame();
    expect(await screen.findByRole("heading", { name: "Welcome to Graphban." })).toBeInTheDocument();
    expect(screen.getByText(/or from Help once you're done/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Get started →" }));
    const list = await screen.findByRole("list", { name: "Sections" });
    await waitFor(() => expect(list.querySelector('[data-section="where"]')).toHaveAttribute("data-status", "done"));
    expect(list.querySelector('[data-section="project"]')).toHaveAttribute("data-status", "unknown");
    expect(list.querySelector('[data-section="model"]')).toHaveAttribute("data-status", "pending");
    expect(within(list).getByText("Layout walkthrough")).toBeInTheDocument();
    expect(within(list).getByText("Graphban concepts")).toBeInTheDocument();
    expect(within(list).queryByText("NEW")).not.toBeInTheDocument();
  });

  it("Welcome is the design's: the WELCOME eyebrow and no step strip (GRPH-2099)", async () => {
    srv.projects = [CORE];
    renderFrame();
    await screen.findByRole("heading", { name: "Welcome to Graphban." });
    expect(screen.getByText("WELCOME")).toBeInTheDocument();
    expect(screen.getByText(/Three short sections get you running/)).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Setup steps" })).not.toBeInTheDocument();
    const footer = screen.getByTestId("qs-footer");
    expect(within(footer).getByRole("button", { name: "Finish later" })).toBeInTheDocument();
    expect(within(footer).getByRole("button", { name: "Get started →" })).toBeInTheDocument();
  });

  it("Sections is three numbered cards, and Start initial setup opens the first unfinished step (GRPH-2099)", async () => {
    srv.projects = [CORE];
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    srv.statuses = { 0: "done", 1: "done" };
    srv.details = { 0: "this_computer" };
    const user = userEvent.setup();
    renderFrame();
    await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
    const list = await screen.findByRole("list", { name: "Sections" });
    expect(screen.queryByRole("list", { name: "Setup steps" })).not.toBeInTheDocument();
    const cards = [...list.children] as HTMLElement[];
    expect(cards).toHaveLength(3);
    expect(cards[0]).toHaveTextContent(/^1Initial setup/);
    await waitFor(() => expect(cards[0]).toHaveTextContent("1 OF 4 DONE")); // ⓪ is not counted, as on the chip
    expect(cards[1]).toHaveTextContent(/^2Graphban concepts.*6 CONCEPTS$/);
    expect(cards[2]).toHaveTextContent(/^3Layout walkthrough.*~2 MIN$/);
    await user.click(screen.getByRole("button", { name: "Start initial setup →" }));
    expect(await screen.findByRole("heading", { name: "Pick a model" })).toBeInTheDocument();
    expect(railItem("model")).toHaveAttribute("aria-current", "step");
  });

  it("with zero projects, Get started opens Sections in the same dialog (GRPH-1542)", async () => {
    srv.projects = [];
    const user = userEvent.setup();
    renderFrame();
    await screen.findByRole("heading", { name: "Welcome to Graphban." });
    await user.click(screen.getByRole("button", { name: "Get started →" }));
    expect(await screen.findByRole("list", { name: "Sections" })).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("with zero projects, closing leaves a Create your project entry that reopens the dialog (GRPH-1542)", async () => {
    srv.projects = [];
    const user = userEvent.setup();
    renderFrame();
    await screen.findByRole("heading", { name: "Welcome to Graphban." });
    await user.click(screen.getByRole("button", { name: "Finish later" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Create your project" }));
    expect(await screen.findByRole("heading", { name: "Where do you want to start?" })).toBeInTheDocument();
  });

  it("the setup chip reopens on Sections, not Welcome", async () => {
    srv.projects = [CORE];
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    const user = userEvent.setup();
    renderFrame();
    await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
    expect(await screen.findByRole("heading", { name: "Where do you want to start?" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Welcome to Graphban." })).not.toBeInTheDocument();
  });

  it("closing from Welcome and reopening from the chip lands on Sections", async () => {
    srv.projects = [CORE];
    const user = userEvent.setup();
    renderFrame();
    await screen.findByRole("heading", { name: "Welcome to Graphban." });
    await user.click(screen.getByRole("button", { name: "Finish later" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
    expect(await screen.findByRole("heading", { name: "Where do you want to start?" })).toBeInTheDocument();
  });

  it("Tour closes the dialog and starts the app tour at stop 1", async () => {
    srv.projects = [CORE];
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    const user = userEvent.setup();
    renderFrame();
    await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
    await screen.findByRole("heading", { name: "Where do you want to start?" });
    await user.click(document.querySelector('[data-section="tour"]') as HTMLElement);
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Where do you want to start?" })).not.toBeInTheDocument());
    expect(await screen.findByTestId("app-tour")).toHaveTextContent("Stop 1 / 8");
  });
});

describe("Graphban concepts (GRPH-1511)", () => {
  const KICKERS = ["The loop.", "The tracker.", "Specs.", "Memory.", "Code graph.", "Rules."];

  it("walks all six concepts and Go deeper, with no write, and Back/Esc work", async () => {
    const { api } = await import("@/lib/api");
    for (const fn of [api.confirmSetup, api.createProject, api.updateProject, api.createApiKey]) vi.mocked(fn).mockClear();
    srv.projects = [CORE];
    srv.onboarding = { quickstart_dismissed_at: "2026-11-01T00:00:00Z" };
    const user = userEvent.setup();
    renderFrame();
    await user.click(await screen.findByRole("button", { name: /Finish setup/ }));
    await screen.findByRole("heading", { name: "Where do you want to start?" });
    await user.click(document.querySelector('[data-section="concepts"]') as HTMLElement);

    for (let i = 0; i < 6; i++) {
      expect(await screen.findByRole("heading", { name: KICKERS[i] })).toBeInTheDocument();
      expect(screen.getByText(`CONCEPT ${i + 1} OF 6`)).toBeInTheDocument();
      expect(screen.getByTestId("qs-hero")).toHaveTextContent(`CONCEPTS · ${i + 1}/6`);
      const art = screen.getByTestId("concept-art");
      expect(within(art).getByText("EXAMPLE")).toBeInTheDocument();
      expect(art).not.toHaveTextContent("GRPH-");
      if (i === 1) {
        expect(screen.getByText(/Board is the default layout and List is the other/)).toBeInTheDocument();
      }
      if (i === 5) {
        for (const lvl of ["ENFORCED", "CHECKED", "EXTERNAL", "ADVISORY", "UNMEASURED"]) {
          expect(within(art).getByText(lvl)).toBeInTheDocument();
        }
      }
      if (i === 0) expect(screen.getByRole("button", { name: "← Sections" })).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Next →" }));
    }
    expect(await screen.findByRole("heading", { name: "Go deeper." })).toBeInTheDocument();
    expect(screen.getByText("GO DEEPER", { selector: "p" })).toBeInTheDocument();
    expect(screen.getByText("graphban.dev/concepts")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "← Back" }));
    expect(await screen.findByRole("heading", { name: "Rules." })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await user.click(screen.getByRole("button", { name: "Finish concepts" }));
    expect(await screen.findByRole("heading", { name: "Where do you want to start?" })).toBeInTheDocument();

    // Nothing above wrote anything.
    expect(api.confirmSetup).not.toHaveBeenCalled();
    expect(api.createProject).not.toHaveBeenCalled();
    expect(api.updateProject).not.toHaveBeenCalled();
    expect(api.createApiKey).not.toHaveBeenCalled();
    expect(srv.marks).toEqual([]);

    // Esc is Finish later.
    await user.click(document.querySelector('[data-section="concepts"]') as HTMLElement);
    await screen.findByRole("heading", { name: "The loop." });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });
});

describe("agent liveness bound (GRPH-1545)", () => {
  const now = Date.parse("2026-01-01T12:00:00Z");
  it("is working only within the window of its last call", () => {
    expect(agentIsWorking({ last_call: new Date(now - 1000).toISOString() }, now)).toBe(true);
    expect(agentIsWorking({ last_call: new Date(now - AGENT_ACTIVE_WINDOW_MS - 1).toISOString() }, now)).toBe(false);
    expect(agentIsWorking({}, now)).toBe(false);
    expect(agentIsWorking(undefined, now)).toBe(false);
  });
});

describe("step ④ on the paste-a-key route (GRPH-1545)", () => {
  function counted(lastCall: string) {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "done", 5: "done" };
    srv.details = { 0: "this_computer", 2: "0 thing(s).", 3: "2 thing(s).", 4: "3 thing(s)." };
    srv.extras = { 5: { proof: "first_call", key_name: "k", last_call: lastCall } };
  }

  it("says the code graph needs gban setup, with the command", async () => {
    counted(new Date().toISOString());
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "first_job");
    await screen.findByRole("heading", { name: "Give it a first job" });
    const note = screen.getByTestId("qs-codegraph-note");
    expect(note).toHaveTextContent("describe_code");
    expect(within(note).getByText("gban setup")).toBeInTheDocument();
  });

  it("shows 'Your agent is working' only while the last call is fresh", async () => {
    counted(new Date().toISOString());
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "first_job");
    expect(await screen.findByText("Your agent is working. Counts are live.")).toBeInTheDocument();
  });

  it("drops 'Your agent is working' when the last call is older than the window", async () => {
    counted(new Date(Date.now() - AGENT_ACTIVE_WINDOW_MS - 60_000).toISOString());
    const user = userEvent.setup();
    renderFrame();
    await enter(user, "first_job");
    expect(await screen.findByText(/no agent call in the last 5 minutes/)).toBeInTheDocument();
    expect(screen.queryByText("Your agent is working. Counts are live.")).not.toBeInTheDocument();
  });
});

describe("GRPH-1552 humanizeTimestamps", () => {
  it("replaces raw ISO timestamps with a plain date and time", async () => {
    const { humanizeTimestamps } = await import("./quickStartProgress");
    const out = humanizeTimestamps("first call at 2026-11-12T13:06:41.891806+00:00 via key");
    expect(out).not.toMatch(/T13:06|891806/);
    expect(out).toMatch(/Nov 1[23], 2026/);
    expect(humanizeTimestamps("no stamp here")).toBe("no stamp here");
  });
});

// ── ② Model offers a local harness (GRPH-2096) ─────────────────────────────────────

describe("② Model offers this computer's harnesses (GRPH-2096)", () => {
  const offer = (name: string, label: string, state: string, extra: Record<string, unknown> = {}) => ({
    name, label, installed: true, version: "1.0", same_host: true, state, available: state === "available",
    command: "", detail: "", machine: "laptop", ...extra,
  });

  async function openModel(user: ReturnType<typeof userEvent.setup>) {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "done" };
    renderFrame();
    await enter(user, "model");
    await screen.findByRole("heading", { name: "Pick a model" });
  }

  function modelRadios() {
    const set = screen.getByRole("group", { name: "Model" });
    return within(set).getAllByRole("radio") as HTMLInputElement[];
  }
  function labelsOf(radios: HTMLInputElement[]) {
    return radios.map((r) => {
      const spans = r.parentElement!.querySelectorAll("span.block");
      return `${spans[0].textContent} · ${spans[1].textContent}`;
    });
  }

  it("lists an available harness as selectable and one whose bridge is down as not, naming the fix; the default is unchanged", async () => {
    srv.harnesses = [
      offer("claude", "Claude Code", "available", { token_held: true }),
      offer("grok", "Grok CLI", "bridge_not_running", { command: "gban harness serve", detail: "the harness bridge is not running" }),
    ];
    const user = userEvent.setup();
    await openModel(user);
    await waitFor(() => expect(modelRadios()).toHaveLength(5));
    expect(labelsOf(modelRadios())).toEqual(["Offline · Stub", "Local · Ollama", "Cloud · Claude", "Local · Claude Code", "Local · Grok CLI"]);
    expect(screen.getByRole("radio", { name: /Offline/ })).toBeChecked();
    const claude = screen.getByTestId("qs-model-harness:claude").querySelector("input")!;
    const grok = screen.getByTestId("qs-model-harness:grok").querySelector("input")!;
    expect(claude).toBeEnabled();
    expect(claude).not.toBeChecked();
    expect(grok).toBeDisabled();
    expect(screen.getByTestId("qs-model-harness:grok")).toHaveTextContent("the harness bridge is not running");
    expect(screen.getByTestId("qs-model-harness:grok")).toHaveTextContent("gban harness serve");
    expect(screen.queryByTestId("qs-harness-note")).not.toBeInTheDocument();
    expect(screen.queryByTestId("qs-model-harness-status")).not.toBeInTheDocument();
  });

  it("choosing Local · Claude Code and pressing Next stores it through the wizard's one-click writer, and ② reads done", async () => {
    srv.harnesses = [offer("claude", "Claude Code", "available", { token_held: true })];
    const { api } = await import("@/lib/api");
    const user = userEvent.setup();
    await openModel(user);
    const claude = await waitFor(() => screen.getByTestId("qs-model-harness:claude").querySelector("input")!);
    await user.click(claude);
    expect(claude).toBeChecked();
    // The server holds the bridge token: no paste box.
    expect(screen.queryByLabelText("Bridge token")).not.toBeInTheDocument();
    expect(railItem("model").dataset.status).toBe("pending");
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(api.useHarness).toHaveBeenCalledWith("core", "claude"));
    expect(api.useHarness).toHaveBeenCalledTimes(1);
    expect(srv.confirms).not.toContainEqual({ decision: "offline" });
    await waitFor(() => expect(railItem("model").dataset.status).toBe("done"));
  });

  it("without a held token, the pasted bridge token is the local_harness credential's key, the wizard's payload", async () => {
    srv.harnesses = [offer("claude", "Claude Code", "available", { token_held: false })];
    const { api } = await import("@/lib/api");
    const user = userEvent.setup();
    await openModel(user);
    await user.click(await waitFor(() => screen.getByTestId("qs-model-harness:claude").querySelector("input")!));
    await user.type(screen.getByLabelText("Bridge token"), "gbh_secret");
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() =>
      expect(api.createCredential).toHaveBeenCalledWith("core", {
        kind: "local_harness",
        label: "Claude Code (local harness)",
        model: "claude",
        api_key: "gbh_secret",
      }),
    );
    expect(api.setProjectCredential).toHaveBeenCalledWith("core", { credential_id: "c-new" });
  });

  it("with Offline in effect, re-picking the harness already serving this project clears Offline and stores nothing", async () => {
    srv.offline = true;
    srv.credentials = [harnessCredential("core", "claude")];
    srv.harnesses = [offer("claude", "Claude Code", "available", { token_held: true })];
    const { api } = await import("@/lib/api");
    vi.mocked(api.useHarness).mockClear();
    vi.mocked(api.createCredential).mockClear();
    vi.mocked(api.setProjectCredential).mockClear();
    const user = userEvent.setup();
    await openModel(user);
    expect(await screen.findByRole("radio", { name: /Offline/ })).toBeChecked();
    await user.click(screen.getByTestId("qs-model-harness:claude").querySelector("input")!);
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(srv.confirms).toContainEqual({ decision: "model" }));
    expect(api.useHarness).not.toHaveBeenCalled();
    expect(api.setProjectCredential).not.toHaveBeenCalled();
  });

  for (const [name, harnesses] of [["an empty offer", []], ["a failed read", null]] as const) {
    it(`with ${name}, shows exactly the three choices with Offline selected`, async () => {
      srv.harnesses = harnesses === null ? null : [...harnesses];
      const user = userEvent.setup();
      await openModel(user);
      expect(labelsOf(modelRadios())).toMatchInlineSnapshot(`
        [
          "Offline · Stub",
          "Local · Ollama",
          "Cloud · Claude",
        ]
      `);
      expect(screen.getByRole("radio", { name: /Offline/ })).toBeChecked();
    });
  }

  it("with an empty offer, shows a non-selectable 'No locally installed harness detected' row naming the install command (GRPH-2120)", async () => {
    srv.harnesses = [];
    const user = userEvent.setup();
    await openModel(user);
    const row = await waitFor(() => {
      const r = screen.getByTestId("qs-model-harness-status");
      expect(r.dataset.state).toBe("empty");
      return r;
    });
    expect(row).toHaveTextContent("No locally installed harness detected");
    expect(row).toHaveAttribute("aria-disabled", "true");
    expect(row.querySelector("input")).toBeNull();
    expect(row).toHaveTextContent("gban harness install");
    expect(row).toHaveTextContent("gban harness serve");
  });

  it("with a failed read, shows 'Couldn't check for a locally installed harness', distinct from none detected (GRPH-2120)", async () => {
    srv.harnesses = null;
    const user = userEvent.setup();
    await openModel(user);
    const row = await waitFor(() => {
      const r = screen.getByTestId("qs-model-harness-status");
      expect(r.dataset.state).toBe("error");
      return r;
    });
    expect(row).toHaveTextContent("Couldn't check for a locally installed harness");
    expect(row).not.toHaveTextContent("No locally installed harness detected");
    expect(row).toHaveAttribute("aria-disabled", "true");
    expect(row.querySelector("input")).toBeNull();
  });

  it("on this computer with no harness reported, names gban setup and leads to ③; ③ leads back once one is reported", async () => {
    srv.details = { 0: "this_computer" };
    const user = userEvent.setup();
    await openModel(user);
    const note = await screen.findByTestId("qs-harness-note");
    expect(note).toHaveTextContent("appear here after gban setup (step ③)");
    srv.harnesses = [offer("claude", "Claude Code", "available", { token_held: true })];
    await user.click(within(note).getByRole("button", { name: "Go to ③" }));
    await screen.findByRole("heading", { name: "Connect your agent" });
    const back = await screen.findByTestId("qs-harness-return");
    await user.click(within(back).getByRole("button", { name: /Back to ② Model/ }));
    await screen.findByRole("heading", { name: "Pick a model" });
    expect(await screen.findByTestId("qs-model-harness:claude")).toBeInTheDocument();
  });

  it("on a dedicated server, the note is not shown", async () => {
    srv.details = { 0: "dedicated_server at https://gb.example" };
    const user = userEvent.setup();
    await openModel(user);
    expect(screen.getAllByRole("radio")).toBeTruthy();
    expect(screen.queryByTestId("qs-harness-note")).not.toBeInTheDocument();
  });
});

// ── ② Model offers the deployment default first (GRPH-2119) ────────────────────────

describe("② Model offers the scope's default credential first (GRPH-2119)", () => {
  async function openModel(user: ReturnType<typeof userEvent.setup>) {
    srv.projects = [CORE];
    srv.statuses = { 0: "done", 1: "done" };
    renderFrame();
    await enter(user, "model");
    await screen.findByRole("heading", { name: "Pick a model" });
  }
  const modelRadios = () => within(screen.getByRole("group", { name: "Model" })).getAllByRole("radio") as HTMLInputElement[];

  it("shows Deployment default first and checked, and Next records no offline decision and stores nothing", async () => {
    srv.scopeDefault = { id: "cred_team", kind: "anthropic", label: "Team Claude", model: "claude-x", state: "valid" };
    const { api } = await import("@/lib/api");
    vi.mocked(api.createCredential).mockClear();
    vi.mocked(api.setProjectCredential).mockClear();
    const user = userEvent.setup();
    await openModel(user);
    await waitFor(() => expect(modelRadios()).toHaveLength(4));
    const first = modelRadios()[0];
    expect(first.value).toBe("default");
    expect(first).toBeChecked();
    expect(screen.getByTestId("qs-model-default")).toHaveTextContent("Deployment default");
    expect(screen.getByTestId("qs-model-default")).toHaveTextContent("Team Claude");
    expect(screen.getByRole("radio", { name: /Offline/ })).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Pick a model" })).not.toBeInTheDocument());
    expect(srv.confirms).not.toContainEqual({ decision: "offline" });
    expect(api.createCredential).not.toHaveBeenCalled();
    expect(api.setProjectCredential).not.toHaveBeenCalled();
  });

  it("an unreachable default is still first and checked, with its state as the reason", async () => {
    srv.scopeDefault = { id: "cred_down", kind: "anthropic", label: "", model: "claude-x", state: "unreachable" };
    const user = userEvent.setup();
    await openModel(user);
    await waitFor(() => expect(modelRadios()).toHaveLength(4));
    expect(modelRadios()[0]).toBeChecked();
    expect(modelRadios()[0]).toBeEnabled();
    expect(screen.getByTestId("qs-model-default")).toHaveTextContent("anthropic/claude-x");
    expect(screen.getByTestId("qs-model-default")).toHaveTextContent("unreachable");
  });

  it("picking the deployment default replaces the saved pointer and clears Offline", async () => {
    srv.offline = true;
    srv.credentials = [harnessCredential("core", "claude")];
    srv.chat = { ...harnessCredential("core", "claude"), source: "project" };
    srv.scopeDefault = { id: "cred_team", kind: "anthropic", label: "Team Claude", model: "claude-x", state: "valid" };
    const { api } = await import("@/lib/api");
    vi.mocked(api.createCredential).mockClear();
    vi.mocked(api.setProjectCredential).mockClear();
    const user = userEvent.setup();
    await openModel(user);
    await waitFor(() => expect(modelRadios()).toHaveLength(4));
    expect(screen.getByRole("radio", { name: /Offline/ })).toBeChecked();
    await user.click(screen.getByTestId("qs-model-default").querySelector("input")!);
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(srv.confirms).toContainEqual({ decision: "model", use_default: true }));
    expect(srv.chat).toMatchObject({ source: "deployment", model: "claude-x" });
    expect(srv.offline).toBe(false);
    expect(srv.confirms).not.toContainEqual({ decision: "offline" });
    expect(api.createCredential).not.toHaveBeenCalled();
    expect(api.setProjectCredential).not.toHaveBeenCalled();
  });

  it("names the answering project model even when its credential has a different base model", async () => {
    srv.chat = { id: "own", kind: "ollama", label: "Local", model: "custom", source: "project" };
    srv.scopeDefault = { id: "cred_team", kind: "anthropic", label: "Team Claude", model: "claude-x", state: "valid" };
    const user = userEvent.setup();
    await openModel(user);
    expect(await screen.findByTestId("qs-current-model")).toHaveTextContent("custom");
    expect(screen.getByRole("radio", { name: /Ollama/ })).toBeChecked();
    expect(screen.getByRole("radio", { name: /Offline/ })).not.toBeChecked();
  });

  it("keeps the saved OpenAI model on Next even with a team default", async () => {
    srv.chat = { id: "own", kind: "openai", label: "OpenAI", model: "gpt-4o-mini", source: "project" };
    srv.scopeDefault = { id: "cred_team", kind: "anthropic", label: "Team Claude", model: "claude-x", state: "valid" };
    const user = userEvent.setup();
    await openModel(user);
    expect(await screen.findByTestId("qs-current-model")).toHaveTextContent("gpt-4o-mini");
    expect(screen.getByRole("radio", { name: /gpt-4o-mini/ })).toBeChecked();
    expect(screen.getByRole("radio", { name: /Offline/ })).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Pick a model" })).not.toBeInTheDocument());
    expect(srv.confirms).toEqual([]);
    expect(srv.offline).toBe(false);
  });

  it("records an explicit Offline choice over a saved OpenAI model", async () => {
    srv.chat = { id: "own", kind: "openai", label: "OpenAI", model: "gpt-4o-mini", source: "project" };
    const user = userEvent.setup();
    await openModel(user);
    await user.click(screen.getByRole("radio", { name: /Offline/ }));
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(srv.confirms).toEqual([{ decision: "offline" }]));
    expect(srv.offline).toBe(true);
  });

  it("selects the answering fallback when the deployment default is unreachable", async () => {
    srv.chat = { id: "fb", kind: "anthropic", label: "Backup", model: "claude-fallback", source: "fallback" };
    srv.scopeDefault = { id: "down", kind: "anthropic", label: "Team Claude", model: "claude-x", state: "unreachable" };
    const user = userEvent.setup();
    await openModel(user);
    expect(await screen.findByTestId("qs-current-model")).toHaveTextContent("claude-fallback (fallback)");
    expect(screen.getByRole("radio", { name: /claude-fallback/ })).toBeChecked();
    expect(screen.getByRole("radio", { name: /Deployment default/ })).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: "Next →" }));
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Pick a model" })).not.toBeInTheDocument());
    expect(srv.confirms).toEqual([]);
  });

  it("with no default, Offline is checked and the base three are all there is", async () => {
    const user = userEvent.setup();
    await openModel(user);
    await waitFor(() => expect(modelRadios()).toHaveLength(3));
    expect(screen.getByRole("radio", { name: /Offline/ })).toBeChecked();
    expect(screen.queryByTestId("qs-model-default")).not.toBeInTheDocument();
  });
});
