/**
 * Settings → API keys (GRPH-580 gate keys, GRPH-1310 the 2026-11-04 redraw).
 *
 * **Several claims here fail silently, which is why they are tested rather than eyeballed:**
 *
 * - the scopes that reach the API. `["gate"]` alone mints a key the server accepts and which
 *   then 403s on the first real attestation, because `attest_ci.py` attests via `update_item`
 *   and `mcp_server` refuses a mutating tool without `write`.
 * - what the operator is told to DO with a gate key. Routing it to the MCP install hands a
 *   completion-attesting credential to the agent doing the work.
 * - which row action a row gets. Rotating a `gban setup` key mints a spare live key; rotating a
 *   link key forges a new deployment identity. Only the rotate route may replace a key, and
 *   never as a create plus a DELETE from the browser.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { docFor } from "@/features/docs/content";
import { ApiKeysPanel } from "@/features/settings/ApiKeysPanel";
import { ProjectProvider } from "@/features/ProjectContext";
import { settingsPath } from "@/lib/routes";
import type { OAuthConnection } from "@/lib/api";
import type { ApiKey, Project, Session } from "@/lib/types";
import { isExpiredKey } from "@/lib/workingKeys";

const key = (over: Partial<ApiKey> = {}): ApiKey => ({
  id: "key_a", name: "a key", prefix: "gb_abc", scopes: ["read", "write"],
  project_id: "core", last_used: null, created_at: "2026-01-01T00:00:00Z",
  expires_at: null, revoked: false, ...over,
});

const proj = (id: string): Project => ({
  id, tag: id.toUpperCase().slice(0, 4), name: id, accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
});

const sess = (over: Partial<Session> = {}): Session => ({
  id: "ses_1", kind: "cli", machine_id: "gbm_1", machine: "laptop", label: "laptop",
  created_at: "2026-01-01T00:00:00Z", last_active_at: "2026-01-01T00:00:00Z",
  last_activity_at: new Date().toISOString(), revoked: false, revoked_at: null,
  live_keys: 0, state: "active", current: false, ...over,
});

const conn = (over: Partial<OAuthConnection> = {}): OAuthConnection => ({
  id: "conn_1", client_id: "dyn-1", client_name: "OpenCode", user_id: "u_pat", user_name: "Pat",
  project_id: "core", project_name: "Core", access: "write",
  scope: "mcp:read mcp:write", created_at: new Date().toISOString(),
  last_used_at: new Date(Date.now() - 5 * 60_000).toISOString(), approved_by_you: false, ...over,
});
let connList: OAuthConnection[] = [];
const listConnections = vi.fn(async () => ({ connections: [...connList] }));
const endConnection = vi.fn(async (id: string) => {
  connList = connList.filter((c) => c.id !== id);
  return { ended: id };
});
let keyList: ApiKey[] = [];
let listFails: string | null = null;
let sessionList: Session[] = [];
let sessionsFail: string | null = null;

const listSessions = vi.fn(async () => {
  if (sessionsFail) throw new Error(JSON.stringify({ detail: sessionsFail }));
  return [...sessionList];
});
const revokeSession = vi.fn(async (_id: string) => undefined);

const revokeApiKey = vi.fn(async (_id: string) => undefined);
const rotateApiKey = vi.fn(async (_id: string, _days: number | null) => ({
  ...key({ id: "key_rot", name: "rotated", prefix: "gb_new" }), plaintext: "gb_sk_rotated_plain",
}));
// Declared WITH parameters so `mock.calls[0][3]` is typed.
const createApiKey = vi.fn(
  async (name: string, _projectId: string | null, _days?: number | null, _scopes?: string[],
         _tiers?: string[], _origin?: string) => ({
    ...key({ id: "key_new", name }), plaintext: "gb_live_plaintext",
  }),
);
const listKeys = vi.fn(async () => {
  if (listFails) throw new Error(JSON.stringify({ detail: listFails }));
  return [...keyList];
});

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [proj("core"), proj("other")]),
    // A SNAPSHOT, not the shared array — the live one in react-query's cache could never be stale.
    apiKeys: () => listKeys(),
    createApiKey: (...a: Parameters<typeof createApiKey>) => createApiKey(...a),
    rotateApiKey: (...a: Parameters<typeof rotateApiKey>) => rotateApiKey(...a),
    revokeApiKey: (...a: Parameters<typeof revokeApiKey>) => revokeApiKey(...a),
    sessions: () => listSessions(),
    revokeSession: (...a: Parameters<typeof revokeSession>) => revokeSession(...a),
    syncLinks: vi.fn(async () => []),
    oauthConnections: () => listConnections(),
    endOAuthConnection: (id: string) => endConnection(id),
  },
}));

function view() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <ApiKeysPanel />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** Open the Keys tab. */
async function keysTab() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("tab", { name: /Keys/ }));
  return user;
}

/** Reveal every group's expired / revoked rows. */
async function revealDead(user: ReturnType<typeof userEvent.setup>) {
  for (const b of await screen.findAllByRole("button", { name: /^Show \d+ expired \/ revoked$/ })) await user.click(b);
}

/** Open a kind's form on Set up, pick its project where one is needed, name it, mint. */
async function mint(kind: "Agent key" | "Link key" | "Gate key", name = "github-actions", project = "core") {
  const user = userEvent.setup();
  const mintBtn = { "Agent key": "Mint agent key", "Link key": "Mint link key", "Gate key": "Mint gate key" }[kind];
  // The card's toggle and the form's submit share a label; the toggle is the aria-expanded one.
  await user.click(await screen.findByRole("button", { name: mintBtn, expanded: false }));
  await user.type(screen.getByLabelText(new RegExp(`${kind} name`, "i")), name);
  const pin = screen.queryByRole("combobox", { name: /target project|Pinned project/i });
  if (pin && project) await user.selectOptions(pin, project);
  const submit = screen.getAllByRole("button", { name: mintBtn }).find((b) => !b.hasAttribute("aria-expanded"))!;
  await user.click(submit);
  return user;
}

beforeEach(() => {
  sessionStorage.clear();
  keyList = [];
  connList = [];
  listConnections.mockClear();
  endConnection.mockClear();
  listFails = null;
  sessionList = [];
  sessionsFail = null;
  listKeys.mockImplementation(async () => {
    if (listFails) throw new Error(JSON.stringify({ detail: listFails }));
    return [...keyList];
  });
  listSessions.mockClear();
  revokeSession.mockReset();
  revokeSession.mockResolvedValue(undefined);
  createApiKey.mockClear();
  rotateApiKey.mockClear();
  revokeApiKey.mockReset();
  revokeApiKey.mockResolvedValue(undefined);
});

function badgeDigits(): string {
  const el = screen.getByTestId("keys-count");
  return el.childNodes[0]?.textContent ?? "";
}

describe("tabs", () => {
  it("opens on Set up with the gban block and three collapsed mint cards", async () => {
    view();
    expect(await screen.findByRole("tab", { name: "Set up", selected: true })).toBeInTheDocument();
    expect(screen.getByText("gban login")).toBeInTheDocument();
    expect(screen.getByText("gban setup --auto")).toBeInTheDocument();
    expect(screen.getByText(/Not this page either/i)).toBeInTheDocument();
    for (const n of ["Mint agent key", "Mint link key", "Mint gate key"]) {
      expect(screen.getByRole("button", { name: n })).toHaveAttribute("aria-expanded", "false");
    }
    expect(screen.getByText("INTEGRATION")).toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: /Integration docs/ })[0])
      .toHaveAttribute("href", "https://github.com/asc-me/graphban/tree/main/docs");
  });

  it("counts only keys not marked revoked on the Keys tab", async () => {
    keyList = [key({ id: "a", name: "live" }), key({ id: "b", name: "dead", revoked: true })];
    view();
    await waitFor(() => expect(badgeDigits()).toBe("1"));
  });

  it("renders no digit on the Keys badge while the list is loading", async () => {
    let release: (rows: ApiKey[]) => void = () => {};
    listKeys.mockImplementation(() => new Promise((resolve) => { release = resolve; }));
    view();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("tab", { name: "Keys" }));
    // The project list resolves on its own. Wait for its heading so this
    // assertion is about the key list still pending. The tab exists while
    // project context is loading, and projectsLoading hides the badge then,
    // so an earlier assertion passed with the keys-pending guard removed.
    expect(await screen.findByRole("heading", { name: "core and All projects" })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Loading keys" })).toBeInTheDocument();
    const tab = screen.getByRole("tab", { name: /Keys/ });
    expect(tab.textContent ?? "").not.toMatch(/\d/);
    expect(screen.queryByTestId("keys-count")).toBeNull();
    release([key({ id: "a", name: "live" })]);
    await waitFor(() => expect(badgeDigits()).toBe("1"));
  });

  it("shows this project's keys and global keys, not another project's", async () => {
    keyList = [
      key({ id: "mine", name: "mine-key", project_id: "core" }),
      key({ id: "glob", name: "global-key", project_id: null }),
      key({ id: "theirs", name: "other-key", project_id: "other" }),
      key({ id: "dead", name: "dead-key", project_id: "core", revoked: true }),
    ];
    view();
    const user = await keysTab();
    expect(await screen.findByRole("heading", { name: "core and All projects" })).toBeInTheDocument();
    expect(screen.getByText("mine-key")).toBeInTheDocument();
    expect(screen.getByText("global-key")).toBeInTheDocument();
    // A revoked key for this project is one click away. It is not a working key.
    expect(screen.queryByText("dead-key")).toBeNull();
    await revealDead(user);
    expect(screen.getByText("dead-key")).toBeInTheDocument();
    expect(screen.queryByText("other-key")).toBeNull();
    expect(badgeDigits()).toBe("2");
    await user.click(screen.getByRole("button", { name: "Show every project's keys" }));
    expect(screen.getByRole("heading", { name: "Every project" })).toBeInTheDocument();
    expect(screen.getByText("other-key")).toBeInTheDocument();
    // The badge stays on this project and All projects, the same count as the top bar.
    expect(badgeDigits()).toBe("2");
    await user.click(screen.getByRole("button", { name: "Show this project only" }));
    expect(screen.queryByText("other-key")).toBeNull();
    expect(screen.getByRole("heading", { name: "core and All projects" })).toBeInTheDocument();
  });

  it("names gban agents as the command that says which key an agent is on", async () => {
    view();
    const line = await screen.findByText(/Which key is that agent on/);
    expect(line.querySelector("code")?.textContent).toBe("gban agents");
  });

  it("keeps the two header links where they went", async () => {
    view();
    expect(await screen.findByRole("link", { name: "Looking for seats?" })).toHaveAttribute("href", "/fleet");
    expect(screen.getByRole("link", { name: "Looking for LLM credentials?" }))
      .toHaveAttribute("href", settingsPath("deployment/providers"));
  });
});

describe("visual pass (design audit 2026-11-04)", () => {
  it("underlines the selected tab with the accent and no other", async () => {
    view();
    const setup = await screen.findByRole("tab", { name: "Set up" });
    const keysT = screen.getByRole("tab", { name: /Keys/ });
    expect(setup.className).toMatch(/border-accent/);
    expect(keysT.className).not.toMatch(/border-accent/);
  });

  it("drops the subtitle line", async () => {
    view();
    await screen.findByRole("tab", { name: "Set up" });
    expect(screen.queryByText(/An API key is who the process is/)).toBeNull();
  });

  it("holds the gban title and the notes in one card", async () => {
    view();
    const title = await screen.findByText(/Set up a project with/);
    const notes = screen.getByText(/Not this page either/i);
    expect(title.closest("[data-testid='gban-card']")).not.toBeNull();
    expect(title.closest("[data-testid='gban-card']")).toBe(notes.closest("[data-testid='gban-card']"));
  });

  it("draws each closed Mint key button in the default lime variant", async () => {
    view();
    await screen.findByRole("tab", { name: "Set up" });
    for (const n of ["Mint agent key", "Mint link key", "Mint gate key"]) {
      expect(screen.getByRole("button", { name: n }).className).toContain("bg-accent");
    }
  });

  it("labels the agent form in sentence case, not uppercase mono", async () => {
    view();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Mint agent key" }));
    for (const t of ["Name", "Scope", "Key expiry"]) {
      expect(screen.getByText(t).className).not.toMatch(/uppercase/);
    }
  });

  it("writes an owner heading in sentence case and a row expiry as a short date", async () => {
    keyList = [key({ id: "x", name: "soon", owner_kind: "person", owner_id: "usr_1", expires_at: "2099-11-10T12:00:00Z" })];
    view();
    await keysTab();
    const h = await screen.findByRole("heading", { name: "You" });
    expect(h.className).not.toMatch(/uppercase/);
    expect(await screen.findByText(/expires Nov 10, 2099/i)).toBeInTheDocument();
  });
});

describe("minting", () => {
  it("posts origin web and no scopes override for an agent key", async () => {
    view();
    await mint("Agent key", "claude-code");
    await waitFor(() => expect(createApiKey).toHaveBeenCalled());
    const call = createApiKey.mock.calls[0];
    expect(call[3]).toBeUndefined(); // the backend default; never hand the gate to every agent
    expect(call[5]).toBe("web");
    expect(call[1]).toBe("core");
    expect(await screen.findByText(/Copy now — shown once/i)).toBeInTheDocument();
    expect(screen.getByText("gb_live_plaintext")).toBeInTheDocument();
    expect(screen.getByText(/Connect an agent/i)).toBeInTheDocument();
  });

  it("refuses a pinned agent mint without a project, in the form", async () => {
    view();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Mint agent key", expanded: false }));
    await user.type(screen.getByLabelText(/Agent key name/i), "x");
    await user.click(screen.getAllByRole("button", { name: "Mint agent key" }).find((b) => !b.hasAttribute("aria-expanded"))!);
    expect(await screen.findByText(/Pick a project/i)).toBeInTheDocument();
    expect(createApiKey).not.toHaveBeenCalled();
  });

  it("a global agent key shows the AGENTS.md snippet and the fleet-drain warning", async () => {
    view();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Mint agent key", expanded: false }));
    await user.click(screen.getByRole("button", { name: "Global" }));
    expect(screen.getByText(/can't supervise a fleet drain — the server refuses its records/)).toBeInTheDocument();
    await user.type(screen.getByLabelText(/Agent key name/i), "g");
    await user.click(screen.getAllByRole("button", { name: "Mint agent key" }).find((b) => !b.hasAttribute("aria-expanded"))!);
    await waitFor(() => expect(createApiKey).toHaveBeenCalled());
    expect(createApiKey.mock.calls[0][1]).toBeNull();
    expect(await screen.findByLabelText("Copy AGENTS.md project")).toBeInTheDocument();
  });

  it("sends tiers only for an agent key, and toggles them off again", async () => {
    view();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Mint agent key", expanded: false }));
    const fleet = screen.getByRole("button", { name: /Fleet admin/ });
    await user.click(fleet);
    await user.click(fleet);
    await user.click(screen.getByRole("button", { name: /PRDs/ }));
    await user.type(screen.getByLabelText(/Agent key name/i), "t");
    await user.selectOptions(screen.getByRole("combobox", { name: "Pinned project" }), "core");
    await user.click(screen.getAllByRole("button", { name: "Mint agent key" }).find((b) => !b.hasAttribute("aria-expanded"))!);
    await waitFor(() => expect(createApiKey).toHaveBeenCalled());
    expect(createApiKey.mock.calls[0][4]).toEqual(["prd"]);
  });

  it("does not offer tiers on the link form", async () => {
    view();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Mint link key", expanded: false }));
    expect(screen.queryByRole("button", { name: /Fleet admin/ })).toBeNull();
  });

  it("a gate mint sends read+write+gate, pinned, and shows the CI table not the MCP picker", async () => {
    view();
    await mint("Gate key");
    await waitFor(() => expect(createApiKey).toHaveBeenCalled());
    const call = createApiKey.mock.calls[0];
    expect(call[3]).toEqual(expect.arrayContaining(["read", "write", "gate"]));
    expect(call[1]).toBe("core");
    expect(call[5]).toBe("web");
    const table = await screen.findByTestId("gate-ci-table");
    expect(within(table).getByLabelText("URL your CI runner reaches")).toHaveValue(window.location.origin);
    expect(within(table).getByText("GRAPHBAN_URL")).toBeInTheDocument();
    expect(within(table).getByText("GRAPHBAN_GATE_KEY")).toBeInTheDocument();
    expect(within(table).getByText(/gh variable set GRAPHBAN_URL/)).toBeInTheDocument();
    expect(within(table).getByText(/gh secret set GRAPHBAN_GATE_KEY/)).toBeInTheDocument();
    expect(within(table).getByText(/127\.0\.0\.1:8080/)).toBeInTheDocument();
    expect(within(table).getByText(/graphban\.local:8080/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Claude Code|Cursor/ })).toBeNull();
  });

  it("shows a server refusal verbatim", async () => {
    createApiKey.mockRejectedValueOnce(new Error(JSON.stringify({ detail: "a 'gate' credential must target one project" })));
    view();
    await mint("Gate key");
    expect(await screen.findByText(/The server refused the mint: a 'gate' credential must target one project/)).toBeInTheDocument();
  });
});

describe("Keys tab", () => {
  it("an empty registry says no keys yet, not a set of empty owners", async () => {
    view();
    await keysTab();
    expect(await screen.findByTestId("keys-empty")).toHaveTextContent("No keys yet");
    // No owner group; the one region is the connected-clients list beside the keys (GRPH-3076).
    expect(screen.getAllByRole("region").map((r) => r.getAttribute("aria-label"))).toEqual(["Connected clients"]);
  });

  it("shows loading, then NOT LOADED with the reason, and Retry refetches", async () => {
    listFails = "database is down";
    view();
    await keysTab();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/Not loaded/i);
    expect(alert).toHaveTextContent("database is down");
    listFails = null;
    keyList = [key({ id: "z", name: "back-again" })];
    const before = listKeys.mock.calls.length;
    await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("back-again")).toBeInTheDocument();
    expect(listKeys.mock.calls.length).toBeGreaterThan(before);
  });

  it("renders a loading status while the list is in flight", async () => {
    let release: (v: ApiKey[]) => void = () => undefined;
    listKeys.mockImplementationOnce(() => new Promise<ApiKey[]>((r) => { release = r; }));
    view();
    await keysTab();
    expect(await screen.findByRole("status")).toBeInTheDocument();
    release([]);
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });

  it("labels a wave key, an origin, a never-used key, and an expired one", async () => {
    keyList = [
      key({ id: "w", name: "fleet worker", fleet_wave: "wave-1" }),
      key({ id: "s", name: "p delegation", origin: "gban_setup", last_used: "2026-01-01T00:00:00Z" }),
      key({ id: "m", name: "swamp gate", scopes: ["read", "write", "gate"], origin: "gban_swamp_setup" }),
      key({ id: "e", name: "old", expires_at: "2020-01-01T00:00:00Z" }),
    ];
    view();
    await revealDead(await keysTab());
    expect(await screen.findByText(/wave-1 · swept by End wave/)).toBeInTheDocument();
    expect(screen.getByText("via gban setup")).toBeInTheDocument();
    expect(screen.getByText("via gban swamp setup")).toBeInTheDocument();
    expect(screen.getByText("expired")).toBeInTheDocument();
    expect(screen.getAllByText("never used").length).toBeGreaterThan(0);
  });

  it("offers each row only the actions its origin allows", async () => {
    keyList = [
      key({ id: "web", name: "web-agent", origin: "web" }),
      key({ id: "wave", name: "wave-agent", fleet_wave: "w" }),
      key({ id: "lnk", name: "link-one", scopes: ["sync"] }),
      key({ id: "gs", name: "setup-agent", origin: "gban_setup" }),
      key({ id: "sw", name: "swamp-gate", scopes: ["read", "write", "gate"], origin: "gban_swamp_setup" }),
    ];
    view();
    await keysTab();
    await screen.findByText("web-agent");
    const rowOf = (n: string) => screen.getByText(n).closest("div")!.parentElement!;
    const labels = (n: string) => within(rowOf(n)).getAllByRole("button")
      .map((b) => b.textContent).filter((t) => ["Rotate", "Revoke", "Unlink and relink…", "Revoke and rerun…"].includes(t ?? ""));
    expect(labels("web-agent")).toEqual(["Rotate", "Revoke"]);
    expect(labels("wave-agent")).toEqual(["Revoke"]);
    expect(labels("link-one")).toEqual(["Unlink and relink…", "Revoke"]);
    // One revoke entry on a gban-minted row; the rerun step lives in its dialog (GRPH-2696).
    expect(labels("setup-agent")).toEqual(["Revoke"]);
    expect(labels("swamp-gate")).toEqual(["Revoke"]);
  });

  it("greys a revoked row, tags it, and gives it no actions", async () => {
    keyList = [key({ id: "r", name: "dead-key", revoked: true }), key({ id: "l", name: "live-key" })];
    view();
    await revealDead(await keysTab());
    const dead = (await screen.findByText("dead-key")).closest("div")!.parentElement!;
    expect(dead.className).toMatch(/opacity-50/);
    expect(within(dead).getByText("revoked")).toBeInTheDocument();
    expect(within(dead).queryByRole("button", { name: "Revoke" })).toBeNull();
    expect(within(dead).queryByRole("button", { name: "Rotate" })).toBeNull();
    const live = screen.getByText("live-key").closest("div")!.parentElement!;
    expect(live.className).not.toMatch(/opacity-50/);
  });

  it("keeps permissions in the Minted with disclosure, with the server's tool count", async () => {
    keyList = [key({ id: "a", name: "claude-code", tool_tiers: ["prd"], tool_count: 34 })];
    view();
    const user = await keysTab();
    await screen.findByText("claude-code");
    expect(screen.queryByTestId("minted-with")).toBeNull();
    await user.click(screen.getByTitle("Minted with"));
    const panel = screen.getByTestId("minted-with");
    expect(panel).toHaveTextContent("core");
    expect(panel).toHaveTextContent("PRDs");
    expect(panel).toHaveTextContent("34 tools");
    expect(panel).toHaveTextContent("Pinned to core");
  });

  it("shows CI SECRETS on a gate row with no copyable key value", async () => {
    keyList = [key({ id: "g", name: "gh-actions", prefix: "gb_sk_zz", scopes: ["read", "write", "gate"] })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "CI secrets" }));
    const table = screen.getByTestId("gate-ci-table");
    expect(within(table).getByText(/the key starting gb_sk_zz/)).toBeInTheDocument();
    expect(within(table).queryByLabelText("Copy GRAPHBAN_GATE_KEY value")).toBeNull();
    expect(within(table).getByLabelText("Copy GRAPHBAN_URL value")).toBeInTheDocument();
  });
});

describe("owner grouping (GRPH-2724)", () => {
  const owned = (id: string, over: Partial<ApiKey> = {}): ApiKey =>
    key({ id, name: id, owner_kind: "session", owner_id: "ses_1", session_id: "ses_1", ...over });

  it("groups live keys by owner: session, person, org — and never guesses an unrecorded owner", async () => {
    sessionList = [sess()];
    keyList = [
      owned("session-key"),
      key({ id: "p1", name: "person-key", owner_kind: "person", owner_id: "usr_1" }),
      key({ id: "o1", name: "org-key", owner_kind: "org", owner_id: "org_1" }),
      key({ id: "u1", name: "legacy-key" }),
    ];
    view();
    await keysTab();
    await screen.findByText("session-key");
    expect(within(screen.getByRole("region", { name: "laptop" })).getByText("session-key")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "You" })).getByText("person-key")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Org" })).getByText("org-key")).toBeInTheDocument();
    const unknown = screen.getByRole("region", { name: "No owner recorded" });
    expect(within(unknown).getByText("legacy-key")).toBeInTheDocument();
    expect(unknown).toHaveTextContent(/Nothing here says whose they are/);
    // each key listed exactly once, under its own owner
    expect(screen.getAllByText("session-key")).toHaveLength(1);
  });

  it("revoked and expired keys collapse under their owner and are not counted as live", async () => {
    sessionList = [sess()];
    keyList = [
      owned("live-one"),
      owned("expired-one", { expires_at: "2020-01-01T00:00:00Z" }),
      owned("revoked-one", { revoked: true }),
    ];
    view();
    const user = await keysTab();
    const g = await screen.findByRole("region", { name: "laptop" });
    expect(within(g).getByLabelText("laptop live keys")).toHaveTextContent("1");
    const dead = within(g).getByTestId("owner-dead-keys");
    expect(within(dead).queryByText("expired-one")).toBeNull();
    await user.click(within(dead).getByRole("button", { name: "Show 2 expired / revoked", expanded: false }));
    expect(within(dead).getByText("expired-one")).toBeInTheDocument();
    expect(within(dead).getByText("revoked-one")).toBeInTheDocument();
    // the live row is NOT inside the collapsed history
    expect(within(dead).queryByText("live-one")).toBeNull();
  });

  it("an owner whose every key is dead says None live, with the history collapsed", async () => {
    keyList = [key({ id: "r", name: "dead-only", owner_kind: "person", owner_id: "usr_1", revoked: true })];
    view();
    await keysTab();
    const g = await screen.findByRole("region", { name: "You" });
    expect(within(g).getByLabelText("You live keys")).toHaveTextContent("0");
    expect(within(g).getByText("None live")).toBeInTheDocument();
    expect(within(within(g).getByTestId("owner-dead-keys")).getByRole("button", { name: "Show 1 expired / revoked" })).toBeInTheDocument();
  });

  it("a session group shows its kind, person and last activity", async () => {
    sessionList = [sess()];
    keyList = [owned("k")];
    view();
    await keysTab();
    const g = await screen.findByRole("region", { name: "laptop" });
    expect(g).toHaveTextContent(/cli · you · active/);
  });

  it("a legacy key with a session_id groups under that session", async () => {
    sessionList = [sess()];
    keyList = [key({ id: "old", name: "old-setup-key", session_id: "ses_1" })];
    view();
    await keysTab();
    expect(within(await screen.findByRole("region", { name: "laptop" })).getByText("old-setup-key")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "No owner recorded" })).toBeNull();
  });

  it("Sign out on a session states the revoke count before it runs, across every project", async () => {
    sessionList = [sess()];
    keyList = [
      owned("a"),
      // expired but unrevoked: sign-out marks it revoked too, so it counts
      owned("b", { expires_at: "2020-01-01T00:00:00Z" }),
      owned("c", { revoked: true }),
      // another project's key: not shown in this project's rows, but sign-out takes it
      owned("d", { project_id: "other" }),
    ];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Sign out laptop" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByTestId("sign-out-count")).toHaveTextContent("This revokes 3 keys it owns");
    expect(revokeSession).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(revokeSession).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Sign out laptop" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(revokeSession).toHaveBeenCalledWith("ses_1"));
    expect(revokeSession).toHaveBeenCalledTimes(1);
  });

  it("a session with no unrevoked keys says 0 keys will be revoked", async () => {
    sessionList = [sess()];
    keyList = [owned("gone", { revoked: true })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Sign out laptop" }));
    expect(screen.getByTestId("sign-out-count")).toHaveTextContent("0 keys will be revoked");
  });

  it("a signed-out or idle session's group says its state and offers no Sign out", async () => {
    sessionList = [sess({ state: "revoked", revoked: true, revoked_at: new Date().toISOString() })];
    keyList = [owned("k", { revoked: true })];
    view();
    await keysTab();
    const g = await screen.findByRole("region", { name: "laptop" });
    expect(g).toHaveTextContent("SIGNED OUT");
    expect(screen.queryByRole("button", { name: /Sign out/ })).toBeNull();
  });

  it("a failed sessions read still groups keys, and says labels and Sign out are unavailable", async () => {
    sessionsFail = "sessions table is down";
    keyList = [owned("orphan-key")];
    view();
    await keysTab();
    expect(await screen.findByTestId("sessions-unavailable")).toHaveTextContent("Sessions could not be loaded");
    expect(within(screen.getByRole("region", { name: "Session ses_1" })).getByText("orphan-key")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Sign out/ })).toBeNull();
  });

  it("the Revoke dialog says it revokes 1 key — on a plain row and on a gban-setup row", async () => {
    keyList = [
      key({ id: "w", name: "web-agent", origin: "web" }),
      key({ id: "s", name: "setup-agent", origin: "gban_setup" }),
    ];
    view();
    const user = await keysTab();
    const revokes = await screen.findAllByRole("button", { name: "Revoke" });
    await user.click(revokes[0]);
    expect(within(screen.getByRole("dialog")).getByTestId("revoke-count")).toHaveTextContent("This revokes 1 key.");
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    await user.click((await screen.findAllByRole("button", { name: "Revoke" }))[1]);
    expect(within(screen.getByRole("dialog")).getByTestId("revoke-count")).toHaveTextContent("This revokes 1 key.");
  });
});

describe("review keys (GRPH-3503)", () => {
  it("shows review keys as one group, apart from a person's own keys", async () => {
    sessionList = [sess()];
    keyList = [
      key({ id: "own", name: "my-agent", owner_kind: "session", owner_id: "ses_1", session_id: "ses_1" }),
      key({ id: "rk1", name: "review of GRPH-1", review_seat_id: "seat_1",
            owner_kind: "session", owner_id: "ses_1", session_id: "ses_1" }),
      key({ id: "rk2", name: "review of GRPH-2", review_seat_id: "seat_2",
            owner_kind: "session", owner_id: "ses_1", session_id: "ses_1" }),
    ];
    view();
    await keysTab();
    const review = await screen.findByRole("region", { name: "Review keys" });
    expect(within(review).getByText("review of GRPH-1")).toBeInTheDocument();
    expect(within(review).getByText("review of GRPH-2")).toBeInTheDocument();
    expect(within(review).queryByText("my-agent")).toBeNull();
    const session = screen.getByRole("region", { name: "laptop" });
    expect(within(session).getByText("my-agent")).toBeInTheDocument();
    expect(within(session).queryByText("review of GRPH-1")).toBeNull();
    expect(screen.getAllByText("review of GRPH-1")).toHaveLength(1);
  });
});

describe("row dialogs", () => {
  it("Rotate calls the rotate route once — no create, no DELETE — and shows the plaintext once", async () => {
    keyList = [key({ id: "k1", name: "web-agent", origin: "web", expires_at: "2099-01-01T00:00:00Z" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Rotate" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByLabelText("New key expiry")).toHaveValue("90");
    expect(within(dialog).getByText(/update the MCP config of every client/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Rotate key" }));
    await waitFor(() => expect(rotateApiKey).toHaveBeenCalledTimes(1));
    expect(rotateApiKey).toHaveBeenCalledWith("k1", 90);
    expect(createApiKey).not.toHaveBeenCalled();
    expect(revokeApiKey).not.toHaveBeenCalled();
    expect(await screen.findByText(/New key — shown once/i)).toBeInTheDocument();
    expect(screen.getByText("gb_sk_rotated_plain")).toBeInTheDocument();
    expect(screen.getByText(/claude mcp add/)).toBeInTheDocument();
  });

  it("Rotate on a gate row ends in the CI table", async () => {
    keyList = [key({ id: "g", name: "ci", scopes: ["read", "write", "gate"], origin: "web" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Rotate" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Rotate key" }));
    expect(await screen.findByTestId("gate-ci-table")).toBeInTheDocument();
    expect(rotateApiKey).toHaveBeenCalledWith("g", null);
  });

  it("a rotate failure stays inside the dialog", async () => {
    rotateApiKey.mockRejectedValueOnce(new Error(JSON.stringify({ detail: "key is already revoked" })));
    keyList = [key({ id: "k1", name: "web-agent", origin: "web" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Rotate" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Rotate key" }));
    expect(await within(screen.getByRole("dialog")).findByText("key is already revoked")).toBeInTheDocument();
  });

  it("the single Revoke on a gban-setup row opens the rerun dialog, sends only DELETE, then names gban setup", async () => {
    keyList = [key({ id: "k1", name: "p delegation", origin: "gban_setup" })];
    view();
    const user = await keysTab();
    expect(await screen.findByText("p delegation")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Rotate" })).toBeNull();
    expect(screen.getAllByRole("button", { name: /^Revoke/ })).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(screen.getByRole("dialog", { name: /then run gban setup/ })).toBeInTheDocument();
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Revoke key" }));
    await waitFor(() => expect(revokeApiKey).toHaveBeenCalledWith("k1"));
    expect(rotateApiKey).not.toHaveBeenCalled();
    expect(createApiKey).not.toHaveBeenCalled();
    const done = await screen.findByRole("dialog", { name: /revoked/ });
    expect(within(done).getByText("gban setup")).toBeInTheDocument();
  });

  it("a gban swamp setup row names --replace", async () => {
    keyList = [key({ id: "k1", name: "swamp gate", scopes: ["read", "write", "gate"], origin: "gban_swamp_setup" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Revoke" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Revoke key" }));
    const done = await screen.findByRole("dialog", { name: /revoked/ });
    expect(within(done).getByText("gban swamp setup --replace")).toBeInTheDocument();
  });

  it("a link row offers Unlink and relink, not Rotate; confirming revokes then opens the link form", async () => {
    keyList = [key({ id: "l", name: "laptop", scopes: ["sync"] })];
    view();
    const user = await keysTab();
    expect(await screen.findByText("laptop")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Rotate" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Unlink and relink…" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Unlink and relink" }));
    await waitFor(() => expect(revokeApiKey).toHaveBeenCalledWith("l"));
    expect(await screen.findByTestId("mint-form-sync")).toBeInTheDocument();
  });

  it("Revoke names the consequence for the kind and keeps an error inside the dialog", async () => {
    revokeApiKey.mockRejectedValueOnce(new Error(JSON.stringify({ detail: "boom" })));
    keyList = [key({ id: "k1", name: "web-agent" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Revoke" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText(/Every MCP client using this key stops on its next call/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Revoke key" }));
    expect(await within(dialog).findByText("boom")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("a successful Revoke closes the dialog", async () => {
    keyList = [key({ id: "k1", name: "web-agent" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Revoke" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Revoke key" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(revokeApiKey).toHaveBeenCalledWith("k1");
  });
});

describe("docs overlay", () => {
  it("matches api-keys before the /settings catch-all", () => {
    // THE CALL. /settings/project/api-keys starts with /settings, so without this
    // branch the overlay is AI Providers. The page is keys, MCP rights, and
    // advertisement — not LLM credentials.
    const keys = docFor(settingsPath("project/api-keys"));
    expect(keys.title).toBe("API keys");
    expect(keys.badge).toBe("API KEYS");
    expect(keys.sections[0].h).not.toMatch(/AI Providers/);
    const body = keys.sections.map((s) => `${s.h} ${s.b}`).join(" ");
    expect(body).toMatch(/advertis/i);
    expect(body).toMatch(/callable/i);
    expect(body).toMatch(/gate/i);
    expect(body).toMatch(/scope/i);
    expect(body).toMatch(/seat/i);
    expect(keys.related?.some((r) => r.label === "Fleet")).toBe(true);
    expect(keys.related?.some((r) => r.label === "AI providers")).toBe(true);
    expect(docFor(settingsPath("project/providers")).title).toBe("AI providers");
    expect(docFor(settingsPath("deployment/providers")).title).toBe("AI providers");
    expect(docFor("/settings").title).toBe("Settings");
  });
});


describe("design-audit gaps (GRPH-1313)", () => {
  const dialog = () => screen.getByRole("dialog");

  it("rotate dialog lists where the old value lives", async () => {
    keyList = [
      key({ id: "ag", name: "agent-k", origin: "web" }),
      key({ id: "gt", name: "gate-k", origin: "web", scopes: ["read", "write", "gate"] }),
    ];
    view();
    const user = await keysTab();
    const rotates = await screen.findAllByRole("button", { name: "Rotate" });
    await user.click(rotates[0]);
    const note = within(dialog()).getByText(/Update/).parentElement!;
    expect(note).toHaveTextContent("~/.claude.json");
    expect(note).toHaveTextContent("~/.codex/config.toml");
    await user.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    await user.click((await screen.findAllByRole("button", { name: "Rotate" }))[1]);
    expect(within(dialog()).getByText(/Update/).parentElement!).toHaveTextContent("GRAPHBAN_GATE_KEY");
  });

  it("rotate dialog shows Now and the New expiry preview", async () => {
    keyList = [key({ id: "ne", name: "no-exp", origin: "web" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Rotate" }));
    expect(dialog()).toHaveTextContent(/Now\s*No expiry/);
    expect(dialog()).toHaveTextContent("New expiry: none");
    await user.selectOptions(within(dialog()).getByRole("combobox"), "30");
    const d = new Date(Date.now() + 30 * 86400000).toLocaleDateString();
    expect(dialog()).toHaveTextContent(`New expiry: ${d}`);
  });

  it("shows the current expiry date in Now", async () => {
    keyList = [key({ id: "ex", origin: "web", expires_at: "2099-01-01T00:00:00Z" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Rotate" }));
    expect(dialog()).toHaveTextContent(`Now ${new Date("2099-01-01T00:00:00Z").toLocaleDateString()}`);
  });

  it("destructive confirms are danger; rotate is not", async () => {
    keyList = [
      key({ id: "r1", name: "plain", origin: "web" }),
      key({ id: "r2", name: "setup", origin: "gban_setup" }),
      key({ id: "r3", name: "link", scopes: ["sync"], origin: "web" }),
    ];
    view();
    const user = await keysTab();
    const rowOf = (n: string) => screen.getByText(n).closest("div")!.parentElement!;
    await user.click(await screen.findByRole("button", { name: "Rotate" }));
    expect(within(dialog()).getByRole("button", { name: "Rotate key" }).className).not.toContain("text-st-blocked");
    await user.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    // The gban-setup row's single Revoke is itself destructive and opens the rerun dialog.
    const setupRevoke = within(rowOf("setup")).getByRole("button", { name: "Revoke" });
    expect(setupRevoke.className).toContain("text-st-blocked");
    await user.click(setupRevoke);
    expect(within(dialog()).getByRole("button", { name: "Revoke key" }).className).toContain("text-st-blocked");
    await user.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    await user.click(screen.getByRole("button", { name: "Unlink and relink…" }));
    expect(within(dialog()).getByRole("button", { name: "Unlink and relink" }).className).toContain("text-st-blocked");
    await user.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    const plainRevoke = within(rowOf("plain")).getByRole("button", { name: "Revoke" });
    expect(plainRevoke.className).toContain("text-st-blocked");
    await user.click(plainRevoke);
    expect(within(dialog()).getByRole("button", { name: "Revoke key" }).className).toContain("text-st-blocked");
  });

  it("row actions: Rotate is a neutral outline, Revoke is destructive; no-expiry rows say so", async () => {
    keyList = [key({ id: "b1", origin: "web" })];
    view();
    await keysTab();
    expect((await screen.findByRole("button", { name: "Rotate" })).className).toContain("border-control");
    expect(screen.getByRole("button", { name: "Revoke" }).className).toContain("text-st-blocked");
    expect(screen.getByText(/no expiry/i)).toBeInTheDocument();
  });

  it("identity stays whole on line one; toggles and actions sit on the actions line (GRPH-2696)", async () => {
    keyList = [
      key({ id: "m1", name: "setup-row", origin: "gban_setup" }),
      key({ id: "m2", name: "swamp-row", origin: "gban_swamp_setup", fleet_wave: "wave-7" }),
    ];
    view();
    await keysTab();
    await screen.findByText("setup-row");
    for (const [label, extra] of [["via gban setup", []], ["via gban swamp setup", [/wave-7/]]] as const) {
      const meta = screen.getByText(label).closest("[data-line]")!;
      expect(meta.getAttribute("data-line")).toBe("meta");
      expect(within(meta as HTMLElement).getByText(/no expiry/i)).toBeInTheDocument();
      for (const re of extra) expect(within(meta as HTMLElement).getByText(re)).toBeInTheDocument();
      expect(within(meta as HTMLElement).queryAllByRole("button")).toHaveLength(0);
      const card = meta.parentElement!;
      const first = card.querySelector('[data-line="first"]') as HTMLElement;
      expect(within(first).queryAllByRole("button")).toHaveLength(0);
      const actionsLine = card.querySelector('[data-line="actions"]') as HTMLElement;
      expect(within(actionsLine).getAllByRole("button", { name: /^Revoke/ })).toHaveLength(1);
      expect(within(actionsLine).getByTitle("Minted with")).toBeInTheDocument();
    }
  });

  it("orders newer live, older live, then revoked", async () => {
    keyList = [
      key({ id: "old", name: "old-live", created_at: "2026-01-01T00:00:00Z" }),
      key({ id: "rev", name: "revoked-one", revoked: true, created_at: "2026-09-01T00:00:00Z" }),
      key({ id: "new", name: "new-live", created_at: "2026-06-01T00:00:00Z" }),
    ];
    view();
    await revealDead(await keysTab());
    await screen.findByText("new-live");
    const names = ["new-live", "old-live", "revoked-one"].map((n) => screen.getByText(n));
    const order = [...document.querySelectorAll("span")].filter((e) => names.includes(e));
    expect(order.map((e) => e.textContent)).toEqual(["new-live", "old-live", "revoked-one"]);
  });

  it("each mint form has a labelled Key expiry select", async () => {
    view();
    const user = userEvent.setup();
    for (const n of ["Mint agent key", "Mint link key", "Mint gate key"]) {
      await user.click(await screen.findByRole("button", { name: n, expanded: false }));
      expect(screen.getByLabelText("Key expiry")).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: n, expanded: true }));
    }
  });

  it("rotated command wraps and the close button after a mint is the default variant", async () => {
    keyList = [key({ id: "rc", origin: "web" })];
    view();
    const user = await keysTab();
    await user.click(await screen.findByRole("button", { name: "Rotate" }));
    await user.click(within(dialog()).getByRole("button", { name: "Rotate key" }));
    const pre = await within(dialog()).findByText(/claude mcp add/);
    expect(pre.className).not.toMatch(/truncate|text-ellipsis/);
    expect(pre.className).toContain("break-all");
    await user.click(within(dialog()).getByRole("button", { name: /close/ }));
    await user.click(screen.getByRole("tab", { name: "Set up" }));
    await mint("Agent key", "x");
    expect((await screen.findByRole("button", { name: "I’ve copied it — close" })).className).toContain("bg-accent");
  });
});

describe("row layout (GRPH-2696)", () => {
  const rowOf = (n: string) => screen.getByText(n).closest("div")!.parentElement!;

  it("a gban-setup row renders its full prefix and last-used text and exactly one revoke control", async () => {
    // jsdom does no layout, so "at the panel's width" (max-w-2xl, ~672px) is asserted
    // structurally: prefix and last-used are flex-none with no truncate, and line one
    // holds no actions that could squeeze them. Restoring the second "Revoke and rerun…"
    // button is the sabotage: the one-control count below goes red.
    keyList = [key({
      id: "gs", name: "p delegation", origin: "gban_setup", prefix: "gb_sk_ab12cd34",
      last_used: new Date(Date.now() - 3 * 86400000).toISOString(),
    })];
    view();
    await keysTab();
    const row = rowOf("p delegation");
    const prefix = within(row).getByText("gb_sk_ab12cd34…");
    expect(prefix.className).not.toMatch(/truncate/);
    expect(prefix.className).toContain("flex-none");
    expect(prefix.className).toContain("whitespace-nowrap");
    const used = within(row).getByText("used 3d ago");
    expect(used.className).not.toMatch(/truncate/);
    expect(used.className).toContain("flex-none");
    expect(used.className).toContain("whitespace-nowrap");
    // Spare space sits before the last-used time. A flex-1 name pushes the prefix
    // to the far edge, which is the same row reading as a truncated prefix.
    expect(used.className).toContain("ml-auto");
    const first = row.querySelector('[data-line="first"]') as HTMLElement;
    expect(within(first).getByText("p delegation").className).not.toMatch(/\bflex-1\b/);
    expect(within(first).queryAllByRole("button")).toHaveLength(0);
    expect(within(first).getByText("p delegation")).toBeInTheDocument();
    expect(within(first).getByText("core")).toBeInTheDocument();
    expect(within(first).getByText("gb_sk_ab12cd34…")).toBeInTheDocument();
    expect(within(first).getByText("used 3d ago")).toBeInTheDocument();
    const revokes = within(row).getAllByRole("button", { name: /^Revoke/ });
    expect(revokes).toHaveLength(1);
    expect(revokes[0].className).toContain("text-st-blocked");
    expect(within(row).queryByRole("button", { name: "Revoke and rerun…" })).toBeNull();
  });

  it("no row kind truncates its prefix or last-used label", async () => {
    keyList = [
      key({ id: "a", name: "web-agent", origin: "web", prefix: "gb_sk_web12345", last_used: new Date(Date.now() - 5 * 3600000).toISOString() }),
      key({ id: "s", name: "setup-agent", origin: "gban_setup", prefix: "gb_sk_set12345" }),
      key({ id: "w", name: "wave-agent", fleet_wave: "w-1", prefix: "gb_sk_wav12345" }),
      key({ id: "l", name: "link-one", scopes: ["sync"], prefix: "gb_sk_lnk12345" }),
      key({ id: "g", name: "gate-one", scopes: ["read", "write", "gate"], prefix: "gb_sk_gat12345" }),
      key({ id: "r", name: "revoked-one", revoked: true, prefix: "gb_sk_rev12345" }),
    ];
    view();
    await revealDead(await keysTab());
    await screen.findByText("web-agent");
    for (const n of ["web-agent", "setup-agent", "wave-agent", "link-one", "gate-one", "revoked-one"]) {
      const first = rowOf(n).querySelector('[data-line="first"]') as HTMLElement;
      expect(within(first).getByText(/gb_sk_/).className).not.toMatch(/truncate/);
      expect(within(first).getByText(/^(used \d+[mhd] ago|never used)$/).className).not.toMatch(/truncate/);
    }
  });

  it("Minted with, Connect and CI secrets are icon toggles beside the row's actions", async () => {
    keyList = [
      key({ id: "ag", name: "agent-row", origin: "web" }),
      key({ id: "gt", name: "gate-row", scopes: ["read", "write", "gate"], origin: "web" }),
    ];
    view();
    const user = await keysTab();
    await screen.findByText("agent-row");
    for (const [name, label, panel] of [["agent-row", "Connect", "minted-with"], ["gate-row", "CI secrets", "gate-ci-table"]] as const) {
      const actionsLine = rowOf(name).querySelector('[data-line="actions"]') as HTMLElement;
      const minted = within(actionsLine).getByTitle("Minted with");
      const toggle = within(actionsLine).getByRole("button", { name: label });
      expect(minted.querySelector("svg")).not.toBeNull();
      expect(toggle.querySelector("svg")).not.toBeNull();
      expect(toggle.className).toBe(minted.className);
      expect(minted).toHaveAttribute("aria-expanded", "false");
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(within(actionsLine).getByRole("button", { name: "Revoke" })).toBeInTheDocument();
      await user.click(minted);
      await user.click(toggle);
      expect(minted).toHaveAttribute("aria-expanded", "true");
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      expect(toggle.className).toBe(minted.className);
      expect(screen.getByTestId(panel)).toBeInTheDocument();
      await user.click(minted);
      await user.click(toggle);
    }
  });
});

describe("ApiKeysPanel — keys minted before owners (GRPH-2722)", () => {
  beforeEach(() => {
    keyList = [];
    listFails = null;
    revokeApiKey.mockClear();
  });

  it("lists a live unowned key under No owner, once, with last used, origin and only Revoke", async () => {
    keyList = [
      key({ id: "u", name: "agentledger delegation", unowned: true, origin: "gban_setup",
            last_used: new Date().toISOString() }),
      key({ id: "o", name: "owned-agent", owner_kind: "person", owner_id: "usr_1" }),
    ];
    view();
    await keysTab();
    const section = await screen.findByRole("region", { name: "No owner (minted before sessions)" });
    const row = within(section).getByTestId("unowned-key");
    expect(within(row).getByText("agentledger delegation")).toBeInTheDocument();
    expect(within(row).getByText("via gban setup")).toBeInTheDocument();
    expect(within(row).queryByText("never used")).toBeNull();
    expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual(["Revoke"]);
    expect(within(section).queryByText("owned-agent")).toBeNull();
    // Listed once: not again under an owner group.
    expect(screen.getAllByText("agentledger delegation")).toHaveLength(1);
    expect(screen.queryByRole("region", { name: "No owner recorded" })).toBeNull();
    expect(within(screen.getByRole("region", { name: "You" })).getByText("owned-agent")).toBeInTheDocument();
  });

  it("marks an unowned key 'adoption failing' with the last error", async () => {
    keyList = [key({ id: "u", name: "laptop key", unowned: true,
                     adoption_error: "the new key's first call failed: timed out",
                     adoption_failed_at: "2026-12-22T10:00:00Z" })];
    view();
    await keysTab();
    const row = await screen.findByTestId("unowned-key");
    expect(within(row).getByText("adoption failing")).toBeInTheDocument();
    expect(within(row).getByText(/Last error: the new key's first call failed: timed out/)).toBeInTheDocument();
  });

  it("revokes an unowned key through the revoke dialog", async () => {
    keyList = [key({ id: "u", name: "old key", unowned: true })];
    view();
    const user = await keysTab();
    const row = await screen.findByTestId("unowned-key");
    await user.click(within(row).getByRole("button", { name: "Revoke" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Revoke key" }));
    await waitFor(() => expect(revokeApiKey).toHaveBeenCalledWith("u"));
  });

  it("never lists a key whose owner ended under No owner, and says why it was revoked", async () => {
    keyList = [key({ id: "e", name: "ended-key", unowned: false, owner_kind: "person",
                     revoked: true, revoked_act: "owner_ending" })];
    view();
    await revealDead(await keysTab());
    await screen.findByText("ended-key");
    expect(screen.queryByRole("region", { name: "No owner (minted before sessions)" })).toBeNull();
    expect(screen.getByText("revoked · owner ended")).toBeInTheDocument();
  });
});

describe("working keys by default (GRPH-2695)", () => {
  const rowOf = (n: string) => screen.getByText(n).closest("div")!.parentElement!;
  const PAST = "2020-08-29T12:00:00Z";
  const mixed = () => [
    key({ id: "l", name: "live-key" }),
    key({ id: "e", name: "expired-key", expires_at: PAST }),
    key({ id: "r", name: "revoked-key", revoked: true }),
  ];

  it("lists and counts only the working key; revealing shows the others greyed below it", async () => {
    keyList = mixed();
    view();
    const user = await keysTab();
    await screen.findByText("live-key");
    expect(screen.queryByText("expired-key")).toBeNull();
    expect(screen.queryByText("revoked-key")).toBeNull();
    expect(screen.getByLabelText("No owner recorded live keys")).toHaveTextContent(/^1$/);
    expect(badgeDigits()).toBe("1");

    await user.click(screen.getByRole("button", { name: "Show 2 expired / revoked", expanded: false }));
    expect(rowOf("live-key").className).not.toMatch(/opacity-50/);
    for (const n of ["expired-key", "revoked-key"]) {
      expect(rowOf(n).className).toMatch(/opacity-50/);
      expect(screen.getByText("live-key").compareDocumentPosition(screen.getByText(n)))
        .toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    }
    // Revealing does not change what counts.
    expect(screen.getByLabelText("No owner recorded live keys")).toHaveTextContent(/^1$/);
    await user.click(screen.getByRole("button", { name: "Hide 2 expired / revoked", expanded: true }));
    expect(screen.queryByText("expired-key")).toBeNull();
  });

  it("reveals one group at a time and remembers the choice for the session", async () => {
    keyList = [...mixed(), key({ id: "g", name: "old-gate", scopes: ["read", "write", "gate"], expires_at: PAST,
                                 owner_kind: "org", owner_id: "org_1" })];
    const first = view();
    const user = await keysTab();
    const agent = await screen.findByRole("region", { name: "No owner recorded" });
    await user.click(within(agent).getByRole("button", { name: /^Show 2/ }));
    expect(screen.getByText("expired-key")).toBeInTheDocument();
    expect(screen.queryByText("old-gate")).toBeNull();
    first.unmount();
    view();
    await keysTab();
    expect(await screen.findByText("expired-key")).toBeInTheDocument();
    expect(screen.queryByText("old-gate")).toBeNull();
  });

  it("an expired key is dated, has no amber never-used label, and offers only Revoke", async () => {
    keyList = [
      key({ id: "a", name: "exp-agent", origin: "web", expires_at: PAST }),
      key({ id: "s", name: "exp-setup", origin: "gban_setup", expires_at: PAST }),
      key({ id: "k", name: "exp-link", scopes: ["sync"], expires_at: PAST }),
      key({ id: "g", name: "exp-gate", scopes: ["read", "write", "gate"], expires_at: PAST }),
      key({ id: "l", name: "live-unused" }),
    ];
    view();
    const user = await keysTab();
    await revealDead(user);
    for (const n of ["exp-agent", "exp-setup", "exp-link", "exp-gate"]) {
      const row = rowOf(n);
      expect(within(row).getByText("Aug 29, 2020")).toBeInTheDocument();
      expect(within(row).getByText("never used").className).not.toMatch(/amber/);
      expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual(["Minted with", "Revoke"]);
    }
    // The warning still marks a forgotten key that works.
    expect(within(rowOf("live-unused")).getByText("never used").className).toMatch(/amber/);
    await user.click(within(rowOf("exp-setup")).getByRole("button", { name: "Revoke" }));
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(/already expired/);
    await user.click(within(dialog).getByRole("button", { name: "Revoke key" }));
    await waitFor(() => expect(revokeApiKey).toHaveBeenCalledWith("s"));
  });

  it("an expired unowned key is not listed under No owner, whose keys still work", async () => {
    keyList = [key({ id: "u", name: "old-unowned", unowned: true, expires_at: PAST })];
    view();
    await revealDead(await keysTab());
    expect(screen.queryByRole("region", { name: "No owner (minted before sessions)" })).toBeNull();
    expect(within(screen.getByRole("region", { name: "No owner recorded" })).getByText("old-unowned")).toBeInTheDocument();
  });

  it("reads an expiry without an offset as UTC", () => {
    const naive = (ms: number) => new Date(Date.now() + ms).toISOString().replace("Z", "");
    expect(isExpiredKey({ expires_at: naive(60_000) })).toBe(false);
    expect(isExpiredKey({ expires_at: naive(-60_000) })).toBe(true);
  });
});

describe("connected clients (GRPH-3076)", () => {
  it("lists each connection's client, person, project, access and last use", async () => {
    connList = [conn(), conn({ id: "conn_2", client_name: "Unbound", access: "read", approved_by_you: true,
                               project_name: "Docs", last_used_at: null })];
    view();
    await keysTab();
    const rows = await screen.findAllByTestId("oauth-connection");
    expect(rows).toHaveLength(2);
    const first = within(rows[0]);
    expect(first.getByText("OpenCode")).toBeInTheDocument();
    expect(first.getByText("Core")).toBeInTheDocument();
    expect(first.getByText("read and write")).toBeInTheDocument();
    expect(first.getByText("used 5m ago")).toBeInTheDocument();
    expect(first.getByText(/Approved by Pat/)).toBeInTheDocument();
    const second = within(rows[1]);
    expect(second.getByText("Unbound")).toBeInTheDocument();
    expect(second.getByText("Docs")).toBeInTheDocument();
    expect(second.getByText("read-only")).toBeInTheDocument();
    expect(second.getByText("never used")).toBeInTheDocument();
    expect(second.getByText(/Approved by you/)).toBeInTheDocument();
  });

  it("says so when there are none", async () => {
    view();
    await keysTab();
    expect(await screen.findByTestId("oauth-connections-empty")).toHaveTextContent("No connected clients.");
  });

  it("ends a connection only after a confirm, then drops it from the list", async () => {
    connList = [conn()];
    view();
    const user = await keysTab();
    const row = await screen.findByTestId("oauth-connection");
    await user.click(within(row).getByRole("button", { name: "End" }));
    expect(endConnection).not.toHaveBeenCalled();
    await user.click(within(row).getByRole("button", { name: "End now" }));
    await waitFor(() => expect(endConnection).toHaveBeenCalledWith("conn_1"));
    expect(await screen.findByTestId("oauth-connections-empty")).toBeInTheDocument();
  });

  it("shows the server's refusal when the end is refused", async () => {
    connList = [conn()];
    endConnection.mockImplementationOnce(async () => {
      throw new Error(JSON.stringify({ detail: "only the person who approved this connection, or an admin of its project, can end it" }));
    });
    view();
    const user = await keysTab();
    const row = await screen.findByTestId("oauth-connection");
    await user.click(within(row).getByRole("button", { name: "End" }));
    await user.click(within(row).getByRole("button", { name: "End now" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent(/only the person who approved/);
    expect(screen.getAllByTestId("oauth-connection")).toHaveLength(1);
  });
});
