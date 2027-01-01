/**
 * Settings → Arbiter (GRPH-3435): the state box, the server setting, the machines and their
 * two-press revoke, the setup steps (key shown once, never in the command), what a
 * person who is not a server admin sees, reduced motion, the keyboard, and phone width.
 */
import { readFileSync } from "node:fs";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "@/App";
import { AuthProvider } from "@/features/auth/AuthContext";
import { ProjectProvider } from "@/features/ProjectContext";
import { ArbiterPanel } from "@/features/settings/ArbiterPanel";

const api = vi.hoisted(() => ({
  arbiterSetting: vi.fn(),
  setArbiterSetting: vi.fn(),
  arbiterStatus: vi.fn(),
  arbiterKeys: vi.fn(),
  makeArbiterKey: vi.fn(),
  revokeArbiterKey: vi.fn(),
  setArbiterMode: vi.fn(),
  arbiter: vi.fn(),
  projects: vi.fn(),
  me: vi.fn(),
  config: vi.fn(),
  myMemberships: vi.fn(),
  specPreamble: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api, hasSession: () => true, setActiveProjectId: vi.fn() }));

const agreement = { recommendations: 51, accepted: 42, answered_differently: 9, passed_on: 6, agreement: 0.82 };
const setting = (over = {}) => ({
  on: true, model: "claude:opus", max_running: 2, can_change: true, last_failure: "",
  choices: [{ model: "claude:opus", harness: "claude", name: "Claude Opus", tier: "frontier" }],
  ...over,
});
const project = (over = {}) => ({
  id: "p1", name: "Core", setting: "follow", on: true, has_preamble: true, waiting: 2, own_watcher: false,
  agreement: { ...agreement, accepted: 31, answered_differently: 7 }, ...over,
});
const machine = (over = {}) => ({
  machine: "ms-s1-ubt", model: "claude:opus", state: "running", last_checked_at: "2026-12-31T15:12:00Z",
  check_every_seconds: 30, paused_reason: null, resume_at: null, ...over,
});
const status = (over = {}) => ({
  state: "running", projects: [project()], machines: [machine()],
  server: { on: true, model: "claude:opus", max_running: 2, agreement, resume_at: null,
    looking_into: 1, waiting: 2 }, last_failure: null, ...over,
});

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}><MemoryRouter><ArbiterPanel /></MemoryRouter></QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  api.arbiterSetting.mockResolvedValue(setting());
  api.arbiterStatus.mockResolvedValue(status());
  api.arbiterKeys.mockResolvedValue([
    { id: "k1", name: "w", prefix: "gb_wk_", revoked: false, created_at: "", last_used: null,
      watchers: [{ machine: "ms-s1-ubt", model: "claude:opus", check_every_seconds: 30, last_checked_at: "" }] },
  ]);
  api.arbiter.mockResolvedValue({ project_id: "p1", on: true, can_change: false, max_tries: 2, wanted: [] });
  api.projects.mockResolvedValue([{ id: "p1", tag: "CORE", name: "Core" }, { id: "p2", tag: "SIDE", name: "Side" }]);
});

describe("the state box", () => {
  const title = async () => (await screen.findByTestId("arbiter-state-title")).textContent;
  it("each state reads differently", async () => {
    const seen = new Set<string>();
    const cases: [string, object, object][] = [
      ["Off", setting({ on: false }), status({ state: "not_set_up", machines: [] })],
      ["Not set up on a machine yet", setting(), status({ state: "not_set_up", machines: [] })],
      ["Running", setting(), status()],
      ["Hasn't checked in since", setting(), status({ state: "not_checking_in", machines: [machine({ state: "not_checking_in" })] })],
      ["Paused: Claude is out of quota", setting(), status({ state: "paused",
        machines: [machine({ state: "paused", paused_reason: "out_of_quota", resume_at: "2026-12-31T18:00:00Z" })] })],
    ];
    for (const [want, s, st] of cases) {
      api.arbiterSetting.mockResolvedValue(s);
      api.arbiterStatus.mockResolvedValue(st);
      const { unmount } = renderPanel();
      const got = (await title()) ?? "";
      expect(got).toContain(want);
      seen.add(got);
      unmount();
    }
    expect(seen.size).toBe(5);
  });
});

describe("the Running text", () => {
  const text = async (looking_into: number, waiting: number) => {
    api.arbiterStatus.mockResolvedValue(status({
      server: { on: true, model: "claude:opus", max_running: 2, agreement, resume_at: null, looking_into, waiting } }));
    const { unmount } = renderPanel();
    const got = (await screen.findByTestId("arbiter-state-text")).textContent;
    unmount();
    return got;
  };
  it("reads both numbers correctly for 0 and 1 of each", async () => {
    expect(await text(0, 0)).toBe("No question is waiting for a recommendation.");
    expect(await text(0, 1)).toBe("1 question waiting for a recommendation.");
    expect(await text(1, 0)).toBe("Looking into 1 question now, with none waiting.");
    expect(await text(1, 1)).toBe("Looking into 1 question now, with 1 more waiting.");
    expect(await text(1, 2)).toBe("Looking into 1 question now, with 2 more waiting.");
    expect(await text(2, 0)).toBe("Looking into 2 questions now, with none waiting.");
  });
});

describe("the server setting", () => {
  it("is drawn as a switch that says its state, not as a button with words", async () => {
    renderPanel();
    const sw = await screen.findByRole("switch", { name: "Use the arbiter on this server" });
    expect(sw).toHaveAttribute("aria-checked", "true");
    expect(sw.textContent).toBe("");
  });

  it("asks first when turning on, naming the projects and the model; Cancel changes nothing", async () => {
    api.arbiterSetting.mockResolvedValue(setting({ on: false }));
    renderPanel();
    await userEvent.click(await screen.findByRole("switch", { name: /Use the arbiter on this server/ }));
    const ask = await screen.findByTestId("arbiter-confirm-on");
    expect(ask).toHaveTextContent("Turn it on for 1 project that follows the server?");
    expect(ask).toHaveTextContent("sent to Claude Opus");
    await userEvent.click(within(ask).getByRole("button", { name: "Cancel" }));
    expect(api.setArbiterSetting).not.toHaveBeenCalled();
    expect(screen.queryByTestId("arbiter-confirm-on")).toBeNull();
  });

  it("turns on after Turn on, and turning off does not ask", async () => {
    api.arbiterSetting.mockResolvedValue(setting({ on: false }));
    api.setArbiterSetting.mockResolvedValue(setting({ on: true }));
    renderPanel();
    await userEvent.click(await screen.findByRole("switch", { name: /Use the arbiter on this server/ }));
    await userEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(api.setArbiterSetting).toHaveBeenCalledWith({ on: true }));
    await waitFor(() => expect(screen.getByRole("switch", { name: /Use the arbiter/ })).toHaveAttribute("aria-checked", "true"));
    api.setArbiterSetting.mockResolvedValue(setting({ on: false }));
    await userEvent.click(screen.getByRole("switch", { name: /Use the arbiter/ }));
    await waitFor(() => expect(api.setArbiterSetting).toHaveBeenLastCalledWith({ on: false }));
    expect(screen.queryByTestId("arbiter-confirm-on")).toBeNull();
  });

  it("lists only the models the server offers, with their tier", async () => {
    api.arbiterSetting.mockResolvedValue(setting({
      choices: [
        { model: "claude:opus", harness: "claude", name: "Claude Opus", tier: "frontier" },
        { model: "claude:fable", harness: "claude", name: "Claude Fable", tier: "s" },
      ] }));
    renderPanel();
    const select = await screen.findByRole("combobox", { name: "Model" });
    expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Claude Opus · frontier", "Claude Fable · S tier",
    ]);
  });
});

describe("machines", () => {
  it("names a machine's model as the server offers it, and by id only when it no longer does", async () => {
    api.arbiterStatus.mockResolvedValue(status({
      machines: [machine(), machine({ machine: "old-box", model: "claude:gone" })] }));
    renderPanel();
    const [first, second] = await screen.findAllByTestId("arbiter-machine");
    expect(first).toHaveTextContent("Claude Opus");
    expect(first).not.toHaveTextContent("claude:opus");
    expect(second).toHaveTextContent("claude:gone");
  });

  it("revoking takes two presses; the first revokes nothing", async () => {
    api.revokeArbiterKey.mockResolvedValue(undefined);
    renderPanel();
    const row = await screen.findByTestId("arbiter-machine");
    await waitFor(() => expect(within(row).getByRole("button", { name: "Revoke key" })).toBeEnabled());
    await userEvent.click(within(row).getByRole("button", { name: "Revoke key" }));
    expect(api.revokeArbiterKey).not.toHaveBeenCalled();
    await userEvent.click(within(row).getByRole("button", { name: "Confirm: stop this machine" }));
    await waitFor(() => expect(api.revokeArbiterKey).toHaveBeenCalledWith("k1"));
  });

  it("shows the key once and the command without it", async () => {
    api.arbiterStatus.mockResolvedValue(status({ state: "not_set_up", machines: [] }));
    api.makeArbiterKey.mockResolvedValue({ id: "k2", plaintext: "gb_wk_SECRET" });
    renderPanel();
    const cmd = await screen.findByTestId("arbiter-command");
    expect(cmd).toHaveTextContent(`gbfleet arbiter setup --server ${window.location.origin}`);
    expect(screen.getByTestId("arbiter-step-2")).toHaveClass("opacity-50");
    expect(within(screen.getByTestId("arbiter-step-2")).getByRole("button", { name: "Copy" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Set up another machine" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Make a key" }));
    expect(await screen.findByTestId("arbiter-new-key")).toHaveTextContent("gb_wk_SECRET");
    expect(screen.getByText(/Copy it now. It won't be shown again./)).toBeInTheDocument();
    expect(cmd.textContent).not.toContain("gb_wk_SECRET");
    expect(screen.getByTestId("arbiter-waiting")).toHaveTextContent("Waiting for the machine to check in");
  });
});

describe("a person who is not a server admin", () => {
  beforeEach(() => {
    api.arbiterSetting.mockResolvedValue(setting({ can_change: false }));
    api.arbiterStatus.mockResolvedValue(status({ machines: null, server: null }));
  });
  it("sees their own projects and none of the admin controls", async () => {
    renderPanel();
    expect(await screen.findByText("Your projects")).toBeInTheDocument();
    expect(screen.getByText("Core")).toBeInTheDocument();
    expect(screen.queryByTestId("arbiter-server-setting")).toBeNull();
    expect(screen.queryByTestId("arbiter-machines")).toBeNull();
    expect(screen.queryByTestId("arbiter-agreement")).toBeNull();
    expect(screen.queryByRole("button", { name: "Revoke key" })).toBeNull();
    expect(await screen.findByText("Follow server, set by its owner")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Follow server" })).toBeNull();
  });
  it("gets the buttons for a project they own", async () => {
    api.arbiter.mockResolvedValue({ project_id: "p1", on: true, can_change: true, max_tries: 2, wanted: [] });
    api.setArbiterMode.mockResolvedValue({ project_id: "p1", on: false, mode: "off", can_change: true, max_tries: 2, wanted: [] });
    renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: "Off" }));
    await waitFor(() => expect(api.setArbiterMode).toHaveBeenCalledWith("p1", "off"));
  });
});

describe("projects and agreement", () => {
  it("shows what applies now, the counts, and the missing preamble", async () => {
    api.arbiterStatus.mockResolvedValue(status({ projects: [project({ has_preamble: false, own_watcher: true })] }));
    renderPanel();
    const row = await screen.findByTestId("arbiter-project");
    expect(row).toHaveTextContent("On, from the server");
    expect(row).toHaveTextContent("2 waiting");
    expect(row).toHaveTextContent("31 of 38 agreed");
    expect(row).toHaveTextContent("No purpose written down");
    expect(row).toHaveTextContent("Its own arbiter watcher is no longer needed");
    expect(await screen.findByTestId("arbiter-agreement")).toHaveTextContent("42 of 51");
  });
  it("hides the agreement section until a machine has been set up", async () => {
    api.arbiterStatus.mockResolvedValue(status({ state: "not_set_up", machines: [] }));
    renderPanel();
    await screen.findByTestId("arbiter-projects");
    expect(screen.queryByTestId("arbiter-agreement")).toBeNull();
  });
});

/** What `prefers-reduced-motion: reduce` answers, as the browser would. */
function mockReducedMotion(matches: boolean) {
  vi.stubGlobal("matchMedia", vi.fn((query: string) => ({
    matches: matches && query.includes("prefers-reduced-motion: reduce"),
    media: query, onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
}

const kitCss = readFileSync("src/components/kit/kit.css", "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
const MEDIA = /@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}/g;
const classesOf = (rules: string, decl: RegExp) =>
  [...rules.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter((r) => decl.test(r[2]!) && !/@keyframes/.test(r[1]!))
    .flatMap((r) => [...r[1]!.matchAll(/\.([a-z0-9_-]+)/gi)].map((c) => c[1]!));
/** Classes `kit.css` animates outside any media block. */
const ANIMATED = new Set(classesOf(kitCss.replace(MEDIA, ""), /animation\s*:/));
/** Classes `kit.css` stops under `prefers-reduced-motion: reduce`. */
const STOPPED = new Set(
  [...kitCss.matchAll(MEDIA)].filter((b) => /prefers-reduced-motion:\s*reduce/.test(b[0]))
    .flatMap((b) => classesOf(b[0].slice(b[0].indexOf("{") + 1), /animation\s*:\s*none/)),
);
/** The animated classes on an element and everything inside it. */
const animatedIn = (el: HTMLElement) =>
  [el, ...el.querySelectorAll<HTMLElement>("*")]
    .flatMap((x) => [...x.classList]).filter((c) => ANIMATED.has(c));

describe("reduced motion", () => {
  afterEach(() => vi.unstubAllGlobals());

  const waitingLine = async () => {
    api.arbiterStatus.mockResolvedValue(status({ state: "not_set_up", machines: [] }));
    api.makeArbiterKey.mockResolvedValue({ id: "k2", plaintext: "gb_wk_SECRET" });
    renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: "Make a key" }));
    return within(await screen.findByTestId("arbiter-waiting")).getByTestId("moving-line");
  };

  it("the bot moves while running when motion is allowed", async () => {
    mockReducedMotion(false);
    renderPanel();
    const bot = await screen.findByTestId("arbiter-bot");
    expect(bot).toHaveAttribute("data-still", "false");
    expect(within(bot).getByTestId("triage-bot")).toHaveAttribute("data-bob", "true");
    expect(animatedIn(bot)).toContain("triage-bob");
  });

  it("the Arbiter page bot is drawn with eyes (GRPH-3641)", async () => {
    mockReducedMotion(false);
    renderPanel();
    const bot = await screen.findByTestId("arbiter-bot");
    expect(within(bot).getByTestId("agent-face-eyes")).toBeInTheDocument();
  });

  it("the bot is still while running with reduced motion", async () => {
    mockReducedMotion(true);
    renderPanel();
    const bot = await screen.findByTestId("arbiter-bot");
    expect(screen.getByTestId("arbiter-state")).toHaveAttribute("data-running", "true");
    expect(bot).toHaveAttribute("data-still", "true");
    expect(within(bot).queryByTestId("triage-bot")).toBeNull();
    // Nothing in the state box carries a class kit.css animates: no hop, no bob, no blink.
    expect(animatedIn(screen.getByTestId("arbiter-state"))).toEqual([]);
  });

  it("the moving line is still with reduced motion: kit.css stops every class that moves it", async () => {
    mockReducedMotion(true);
    const moving = animatedIn(await waitingLine());
    // The line does move when motion is allowed, so the check below is about something.
    expect(moving).toEqual(["triage-shimmer"]);
    for (const c of moving) expect(STOPPED).toContain(c);
    // What it says stays readable with the line stopped.
    expect(screen.getByTestId("arbiter-waiting")).toHaveTextContent("Waiting for the machine to check in");
  });
});

describe("with a keyboard", () => {
  /** Tab until `el` has the focus, as a person would; fails when Tab never reaches it. */
  const tabTo = async (find: () => HTMLElement) => {
    for (let i = 0; i < 40; i += 1) {
      await userEvent.tab();
      if (document.activeElement === find()) return;
    }
    throw new Error(`Tab never reached ${find().textContent}`);
  };

  it("Tab reaches the server switch, Turn on, Revoke key and a project's buttons, and the keys press them", async () => {
    api.arbiterSetting.mockResolvedValue(setting({ on: false }));
    api.setArbiterSetting.mockResolvedValue(setting({ on: true }));
    api.revokeArbiterKey.mockResolvedValue(undefined);
    api.setArbiterMode.mockResolvedValue({ project_id: "p1", on: false, mode: "off", can_change: true, max_tries: 2, wanted: [] });
    renderPanel();
    const row = await screen.findByTestId("arbiter-machine");
    await waitFor(() => expect(within(row).getByRole("button", { name: "Revoke key" })).toBeEnabled());

    // The server switch: Enter opens the question, and the next Tab stop is Turn on.
    await tabTo(() => screen.getByRole("switch", { name: /Use the arbiter on this server/ }));
    await userEvent.keyboard("{Enter}");
    expect(api.setArbiterSetting).not.toHaveBeenCalled();
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "Turn on" })).toHaveFocus();
    await userEvent.keyboard(" ");
    await waitFor(() => expect(api.setArbiterSetting).toHaveBeenCalledWith({ on: true }));
    await waitFor(() => expect(screen.getByRole("switch", { name: /Use the arbiter/ })).toHaveAttribute("aria-checked", "true"));

    // Revoke key: two presses from the keyboard, and the first alone revokes nothing.
    await tabTo(() => within(row).getByRole("button", { name: "Revoke key" }));
    await userEvent.keyboard("{Enter}");
    expect(api.revokeArbiterKey).not.toHaveBeenCalled();
    expect(within(row).getByRole("button", { name: "Confirm: stop this machine" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(api.revokeArbiterKey).toHaveBeenCalledWith("k1"));

    // A project's three buttons are Tab stops in reading order; Space presses Off.
    const projectRow = screen.getByTestId("arbiter-project");
    await tabTo(() => within(projectRow).getByRole("button", { name: "Follow server" }));
    await userEvent.tab();
    expect(within(projectRow).getByRole("button", { name: "On" })).toHaveFocus();
    await userEvent.tab();
    expect(within(projectRow).getByRole("button", { name: "Off" })).toHaveFocus();
    await userEvent.keyboard(" ");
    await waitFor(() => expect(api.setArbiterMode).toHaveBeenCalledWith("p1", "off"));
  });

  it("Cancel from the keyboard changes nothing", async () => {
    api.arbiterSetting.mockResolvedValue(setting({ on: false }));
    renderPanel();
    await tabTo(() => screen.getByRole("switch", { name: /Use the arbiter on this server/ }));
    await userEvent.keyboard(" ");
    await tabTo(() => screen.getByRole("button", { name: "Cancel" }));
    await userEvent.keyboard("{Enter}");
    expect(screen.queryByTestId("arbiter-confirm-on")).toBeNull();
    expect(api.setArbiterSetting).not.toHaveBeenCalled();
  });

  it("every control is a native button, select or link, with no tab order of its own", async () => {
    api.arbiterStatus.mockResolvedValue(status({ projects: [project({ has_preamble: false })] }));
    renderPanel();
    const panel = await screen.findByTestId("arbiter-panel");
    await screen.findByTestId("arbiter-machine");
    expect(panel.querySelectorAll("[tabindex]")).toHaveLength(0);
    expect(panel.querySelectorAll("[onclick], [role=button]:not(button)")).toHaveLength(0);
    expect(panel.querySelectorAll("button, select, a[href]").length).toBeGreaterThanOrEqual(10);
  });
});

describe("at phone width", () => {
  // jsdom lays nothing out, so this holds the classes that let each row fold at 375px.
  it("the rows wrap, the state text can shrink, and the key and command break", async () => {
    api.arbiterStatus.mockResolvedValue(status({ state: "not_set_up", machines: [] }));
    api.makeArbiterKey.mockResolvedValue({ id: "k2", plaintext: "gb_wk_SECRET" });
    const first = renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: "Make a key" }));
    expect(await screen.findByTestId("arbiter-new-key")).toHaveClass("break-all");
    expect(screen.getByTestId("arbiter-command")).toHaveClass("break-all");
    first.unmount();

    api.arbiterStatus.mockResolvedValue(status());
    renderPanel();
    // The page: a width cap, never a fixed width.
    const panel = await screen.findByTestId("arbiter-panel");
    expect(panel).toHaveClass("max-w-[900px]");
    expect(panel.querySelectorAll("[class*='min-w-['], [class*=' w-['], [class*='whitespace-nowrap']")).toHaveLength(0);
    // The state box: the bot beside a text column that may shrink, so its sentences wrap.
    const text = screen.getByTestId("arbiter-state-text").parentElement!;
    expect(text).toHaveClass("min-w-0");
    expect(text.parentElement).toBe(screen.getByTestId("arbiter-state"));
    // The server switch and its sentence fold; the number buttons are one group.
    expect(screen.getByRole("switch", { name: /Use the arbiter/ }).parentElement).toHaveClass("flex", "flex-wrap");
    // A machine's row and a project's row: one column on a phone, three from `md` up.
    for (const row of [await screen.findByTestId("arbiter-machine"), screen.getByTestId("arbiter-project")]) {
      expect(row).toHaveClass("grid", "grid-cols-1", "md:grid-cols-[11rem_minmax(0,1fr)_auto]");
    }
  });
});

describe("the design's layout (GRPH-3643)", () => {
  it("each section is one card whose rows are divided by lines", async () => {
    renderPanel();
    await screen.findByTestId("arbiter-machine");
    for (const id of ["server-setting", "machines", "projects", "agreement"]) {
      expect(screen.getByTestId(`arbiter-${id}`)).toHaveClass("border", "divide-y", "bg-surface", "rounded-(--radius-card)");
    }
  });

  it("the choices are joined groups and the chosen button reports aria-pressed", async () => {
    renderPanel();
    const numbers = await screen.findByRole("group", { name: "Questions at the same time" });
    const modes = await screen.findByRole("group", { name: "Arbiter for Core" });
    for (const group of [numbers, modes]) expect(group).toHaveClass("inline-flex", "divide-x", "border");
    expect(within(numbers).getByRole("button", { name: "2" })).toHaveAttribute("aria-pressed", "true");
    expect(within(numbers).getByRole("button", { name: "1" })).toHaveAttribute("aria-pressed", "false");
    expect(within(modes).getByRole("button", { name: "Follow server" })).toHaveAttribute("aria-pressed", "true");
    expect(within(modes).getByRole("button", { name: "Off" })).toHaveAttribute("aria-pressed", "false");
  });

  it("Turn on and Make a key are the primary button; Cancel is not", async () => {
    api.arbiterSetting.mockResolvedValue(setting({ on: false }));
    api.arbiterStatus.mockResolvedValue(status({ state: "not_set_up", machines: [] }));
    renderPanel();
    expect(await screen.findByRole("button", { name: "Make a key" })).toHaveClass("bg-accent");
    await userEvent.click(screen.getByRole("switch", { name: /Use the arbiter/ }));
    expect(screen.getByRole("button", { name: "Turn on" })).toHaveClass("bg-accent");
    expect(screen.getByRole("button", { name: "Cancel" })).not.toHaveClass("bg-accent");
  });

  it("the state title takes its state's color", async () => {
    const cases: [object, object, string][] = [
      [setting(), status(), "text-st-done"],
      [setting(), status({ state: "not_set_up", machines: [] }), "text-st-review"],
      [setting({ on: false }), status({ state: "not_set_up", machines: [] }), "text-fg"],
    ];
    for (const [s, st, color] of cases) {
      api.arbiterSetting.mockResolvedValue(s);
      api.arbiterStatus.mockResolvedValue(st);
      const { unmount } = renderPanel();
      expect(await screen.findByTestId("arbiter-state-title")).toHaveClass(color);
      unmount();
    }
  });

  it("Set up another machine opens the steps, and they close once a new machine checks in", async () => {
    api.makeArbiterKey.mockResolvedValue({ id: "k2", plaintext: "gb_wk_SECRET" });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><MemoryRouter><ArbiterPanel /></MemoryRouter></QueryClientProvider>);
    await userEvent.click(await screen.findByRole("button", { name: "Set up another machine" }));
    await userEvent.click(screen.getByRole("button", { name: "Make a key" }));
    await screen.findByTestId("arbiter-waiting");
    api.arbiterStatus.mockResolvedValue(status({ machines: [machine(), machine({ machine: "second" })] }));
    await qc.invalidateQueries();
    await waitFor(() => expect(screen.queryByTestId("arbiter-setup")).toBeNull());
    expect(screen.getByRole("button", { name: "Set up another machine" })).toBeInTheDocument();
  });
});

describe("\"Add one\" for a project with no preamble (GRPH-3658)", () => {
  afterEach(() => localStorage.clear());

  it("opens the second project's preamble editor through the app's own routes", async () => {
    api.me.mockResolvedValue({ id: "u1", name: "Ada", handle: "ada", email: "ada@example.com", avatar: "#c6f24e", initials: "A" });
    api.config.mockResolvedValue({ hosted_mode: false, signup_mode: "closed" });
    api.myMemberships.mockResolvedValue([{ project_id: "p2", access: "write" }]);
    api.specPreamble.mockRejectedValue(Object.assign(new Error("none"), { status: 404 }));
    api.arbiterStatus.mockResolvedValue(status({ projects: [
      project({ has_preamble: false }), project({ id: "p2", name: "Side", has_preamble: false }),
    ] }));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/settings/deployment/arbiter"]}>
          <AuthProvider><ProjectProvider><App /></ProjectProvider></AuthProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const row = (await screen.findAllByTestId("arbiter-project"))[1]!;
    await userEvent.click(await within(row).findByRole("link", { name: "Add one" }));

    expect(await screen.findByTestId("preamble-first")).toBeInTheDocument();
    expect(api.specPreamble).toHaveBeenLastCalledWith("p2");
  });
});
