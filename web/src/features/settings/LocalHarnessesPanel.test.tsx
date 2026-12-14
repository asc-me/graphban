/**
 * Local harnesses on AI settings (GRPH-P106 Settings UI, GRPH-2057).
 *
 * The claims with teeth:
 * - an available harness offers "Use", and using it creates a `local_harness` credential named
 *   for the harness with the bridge token as its key, then points the active project at it —
 *   the pointer grill grading resolves through;
 * - a harness whose bridge is not running is listed, NOT usable, and names the command that
 *   starts the bridge;
 * - not signed in is listed and not usable, with the server's reason;
 * - an empty list says "nothing reported" and a failed read is an error, not an empty list.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { LocalHarnessesPanel } from "@/features/settings/LocalHarnessesPanel";
import type { Credential, HarnessOffer, Project } from "@/lib/types";

const offer = (over: Partial<HarnessOffer> = {}): HarnessOffer => ({
  name: "claude", label: "Claude Code", installed: true, version: "2.1.0", same_host: true,
  state: "available", available: true, command: "", detail: "", machine: "laptop", ...over,
});

const proj = (id: string, over: Partial<Project> = {}): Project => ({
  id, tag: id.toUpperCase().slice(0, 4), name: id, accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "", chat_roles: {}, ...over,
});

const state: { harnesses: HarnessOffer[] | Error; credentials: Credential[]; projects: Project[] } = {
  harnesses: [], credentials: [], projects: [],
};

const createCredential = vi.fn(
  async (_projectId: string, _body: Record<string, unknown>) => ({ id: "cred_h", state: "pending_validation" }),
);
const setProjectCredential = vi.fn(async (projectId: string, body: Record<string, unknown>) => {
  state.projects = state.projects.map((p) =>
    p.id === projectId ? { ...p, credential_id: body.credential_id as string } : p);
  state.credentials = [...state.credentials, {
    id: "cred_h", kind: "local_harness", label: "Claude Code", base_url: "", model: "claude",
    key_set: true, state: "pending_validation", last_error: "", serves: "chat", used_by: [projectId],
    falling_back: [], is_default: false, is_fallback: false, is_embed: false, is_decider: false,
  }];
  return { project_id: projectId, credential_id: body.credential_id, model_override: "" };
});

const useHarness = vi.fn(async (projectId: string, _name: string) => {
  await setProjectCredential(projectId, { credential_id: "cred_h" });
  return { project_id: projectId, credential_id: "cred_h", state: "pending_validation" };
});

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => state.projects),
    credentials: vi.fn(async () => ({ credentials: [...state.credentials] })),
    machineHarnesses: vi.fn(async () => {
      if (state.harnesses instanceof Error) throw state.harnesses;
      return state.harnesses;
    }),
    createCredential: (p: string, b: Record<string, unknown>) => createCredential(p, b),
    setProjectCredential: (p: string, b: Record<string, unknown>) => setProjectCredential(p, b),
    useHarness: (p: string, n: string) => useHarness(p, n),
  },
}));

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <LocalHarnessesPanel />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  state.harnesses = [];
  state.credentials = [];
  state.projects = [proj("core")];
  createCredential.mockClear();
  setProjectCredential.mockClear();
  useHarness.mockClear();
  localStorage.clear();
});

describe("LocalHarnessesPanel", () => {
  it("uses an available harness: local_harness credential with the bridge token, project pointed at it", async () => {
    state.harnesses = [offer()];
    renderPanel();
    const row = await screen.findByTestId("harness-claude");
    expect(within(row).getByText("available")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "Use Claude Code" }));
    const use = within(row).getByRole("button", { name: "Use for core" });
    expect(use).toBeDisabled(); // no token, no credential
    await userEvent.type(within(row).getByLabelText("Bridge token"), "gbh_secret");
    await userEvent.click(use);

    expect(createCredential).toHaveBeenCalledWith("core", expect.objectContaining({
      kind: "local_harness", model: "claude", api_key: "gbh_secret",
    }));
    expect(setProjectCredential).toHaveBeenCalledWith("core", { credential_id: "cred_h" });
    expect(await within(row).findByText("in use by core")).toBeInTheDocument();
  });

  it("with the token held by the server, Use is one click: no Bridge token field (GRPH-2084)", async () => {
    state.harnesses = [offer({ token_held: true })];
    renderPanel();
    const row = await screen.findByTestId("harness-claude");
    await userEvent.click(within(row).getByRole("button", { name: "Use Claude Code" }));
    expect(useHarness).toHaveBeenCalledTimes(1);
    expect(useHarness).toHaveBeenCalledWith("core", "claude");
    expect(createCredential).not.toHaveBeenCalled();
    expect(within(row).queryByLabelText("Bridge token")).toBeNull();
    expect(await within(row).findByText("in use by core")).toBeInTheDocument();
  });

  it("without a held token (an older gban), the Bridge token field is the fallback", async () => {
    state.harnesses = [offer({ token_held: false })];
    renderPanel();
    const row = await screen.findByTestId("harness-claude");
    await userEvent.click(within(row).getByRole("button", { name: "Use Claude Code" }));
    expect(within(row).getByLabelText("Bridge token")).toBeInTheDocument();
    expect(useHarness).not.toHaveBeenCalled();
  });

  it("bridge not running: listed, not usable, names the command that starts it", async () => {
    state.harnesses = [offer({
      name: "grok", label: "Grok CLI", state: "bridge_not_running", available: false,
      command: "gban harness serve", detail: "the harness bridge is not running",
    })];
    renderPanel();
    const row = await screen.findByTestId("harness-grok");
    expect(within(row).getByText("bridge not running")).toBeInTheDocument();
    expect(within(row).getByText("gban harness serve")).toBeInTheDocument();
    expect(within(row).queryByRole("button")).toBeNull();
  });

  it("not signed in: listed with the server's reason, not usable", async () => {
    state.harnesses = [offer({
      state: "not_signed_in", available: false,
      detail: "sign in to Claude Code, then run `gban doctor`",
    })];
    renderPanel();
    const row = await screen.findByTestId("harness-claude");
    expect(within(row).getByText("not signed in")).toBeInTheDocument();
    expect(within(row).getByText(/sign in to Claude Code/)).toBeInTheDocument();
    expect(within(row).queryByRole("button")).toBeNull();
  });

  it("lists Claude Code and the Grok CLI side by side, each with its own action", async () => {
    state.harnesses = [offer(), offer({ name: "grok", label: "Grok CLI" })];
    renderPanel();
    expect(await screen.findByRole("button", { name: "Use Claude Code" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Use Grok CLI" })).toBeInTheDocument();
  });

  it("nothing reported says so and how to change it", async () => {
    renderPanel();
    const empty = await screen.findByTestId("harnesses-empty");
    expect(empty).toHaveTextContent("gban doctor");
  });

  it("a failed read is an error, not an empty list", async () => {
    state.harnesses = new Error("boom");
    renderPanel();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not read local harnesses");
    expect(screen.queryByTestId("harnesses-empty")).toBeNull();
  });
});
