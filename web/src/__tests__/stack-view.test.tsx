import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { StackView, webIdentity } from "@/features/stack/StackView";
import { api } from "@/lib/api";
import type { StackHealth, StackTopology } from "@/lib/types";

const topology: StackTopology = {
  project_id: "core",
  generated_at: "2026-10-18T00:00:00Z",
  hosts: [
    { id: "compose", label: "Compose / Railway stack", nodes: ["web", "api", "db"] },
    { id: "agent_hosts", label: "Agent hosts / outposts", nodes: ["fleet"] },
    { id: "user_machines", label: "User machines", nodes: ["cli"] },
    { id: "external", label: "External services", nodes: ["email"] },
  ],
  nodes: [
    {
      id: "api", label: "api", title: "graphban-api", kind: "deployable", ring: 1,
      scope: "instance", host: "compose", liveness: "reachable",
      surfaces: ["REST", "MCP"], extensions: [],
      facts: [
        { key: "version", value: "2026.10.2", provenance: "instance_update.running" },
        { key: "mcp_tools", value: "57", provenance: "mcp_server.LIVE_TOOL_COUNT" },
      ],
    },
    {
      id: "web", label: "web", title: "web (React SPA)", kind: "deployable", ring: 1,
      scope: "instance", host: "compose", liveness: "unknown",
      surfaces: [], extensions: [],
      facts: [{ key: "bundle_sha", value: "unknown", provenance: "/version.txt" }],
    },
    {
      id: "db", label: "db", title: "SQLite", kind: "infra", ring: 2,
      scope: "instance", host: "compose", liveness: "reachable",
      surfaces: [], extensions: [],
      facts: [{ key: "db", value: "ok", provenance: "SELECT 1 (aggregator)" }],
    },
    {
      id: "fleet", label: "fleet", title: "gbfleet", kind: "deployable", ring: 1,
      scope: "instance", host: "agent_hosts", liveness: "not_configured",
      surfaces: [], extensions: [],
      facts: [{ key: "online", value: "0", provenance: "GET /api/fleet" }],
    },
    {
      id: "cli", label: "cli", title: "gb", kind: "deployable", ring: 1,
      scope: "instance", host: "user_machines", liveness: "unknown",
      surfaces: [], extensions: [], facts: [],
    },
    {
      id: "email", label: "email", title: "Email (SMTP)", kind: "external", ring: 3,
      scope: "instance", host: "external", liveness: "not_configured",
      surfaces: [], extensions: [],
      facts: [{ key: "smtp_host", value: "(unset)", provenance: "settings.smtp_host" }],
    },
  ],
  edges: [
    { from: "web", to: "api", protocol: "HTTP/JWT", label: "HTTP/JWT" },
    { from: "api", to: "db", protocol: "sqlite", label: "sqlite" },
    { from: "fleet", to: "api", protocol: "HTTP + MCP JSON-RPC", label: "HTTP + MCP" },
    { from: "cli", to: "api", protocol: "HTTP/JWT", label: "HTTP/JWT" },
  ],
  empties: [{ id: "fleet", message: "no fleet registered" }],
  catalog: { providers_total: 21, providers_wired: 0, unwired_count: 21 },
  identity: {
    api_version: "2026.10.2",
    api_git_sha: "abc1234",
    web_bundle_sha: null,
    schema_revision: null,
    db_engine: "sqlite",
    mcp_tools: 57,
  },
};

const health: StackHealth = {
  project_id: "core",
  head_sha: "abc1234",
  generated_at: "2026-10-18T00:00:00Z",
  scored: false,
  components: [
    {
      id: "api",
      path: "backend/",
      head_sha: "abc1234",
      rollup: {
        label: "FINDINGS",
        state: "has_findings",
        worst_severity: "high",
        severity_badges: [{ severity: "high", count: 1 }],
        meta: "@abc1234",
        finding_count: 1,
      },
      categories: {
        security: {
          label: "Security",
          state: "has_findings",
          scanner: "pip-audit 2.7.3",
          scanned_sha: "abc1234",
          scanned_at: "2026-10-18T00:00:00Z",
          reported_by: "GRPH-A3282",
          findings: [
            {
              severity: "high",
              summary: "python-multipart pinned below 0.0.18",
              path: "backend/pyproject.toml",
              link_kind: "item",
              link_ref: "GRPH-1041",
              filed_key: "stack-filed:aaaaaaaaaaaa",
              filed_item: null,
            },
          ],
        },
        refactor: {
          label: "Refactoring · complexity",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
          note: "Nothing has scanned this path.",
          cta: {
            kind: "add_scanner",
            path: "backend/",
            filed_key: "stack-filed:bbbbbbbbbbbb",
            filed_item: null,
          },
        },
        stub: {
          label: "Partial implementation",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        deadcode: {
          label: "Dead code · unused",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        coverage: {
          label: "Coverage · graph staleness",
          state: "never_scanned",
          scanner: "code-graph health",
          scanned_sha: null,
          scanned_at: null,
          findings: [],
          note: "No describe_code pass has run.",
        },
        tests: {
          label: "Tests",
          state: "clean_at_sha",
          scanner: "pytest 8.3.3",
          scanned_sha: "abc1234",
          scanned_at: "2026-10-18T00:00:00Z",
          findings: [],
          note: "412 passed · 0 failed · 3 skipped",
        },
        work: {
          label: "Open work",
          state: "clean_at_sha",
          scanner: "tracker",
          scanned_sha: null,
          scanned_at: null,
          findings: [],
          note: "No open defects.",
          live: true,
        },
      },
    },
    {
      id: "web",
      path: "web/",
      head_sha: "abc1234",
      rollup: {
        label: "NOT SCANNED",
        state: "never_scanned",
        worst_severity: null,
        severity_badges: [],
        meta: "4 of 6 never run",
        finding_count: 0,
      },
      categories: {
        security: {
          label: "Security",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        refactor: {
          label: "Refactoring · complexity",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        stub: {
          label: "Partial implementation",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        deadcode: {
          label: "Dead code · unused",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        coverage: {
          label: "Coverage · graph staleness",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        tests: {
          label: "Tests",
          state: "never_scanned",
          scanner: null,
          scanned_sha: null,
          scanned_at: null,
          findings: [],
        },
        work: {
          label: "Open work",
          state: "clean_at_sha",
          scanner: "tracker",
          scanned_sha: null,
          scanned_at: null,
          findings: [],
          live: true,
        },
      },
    },
  ],
};

vi.mock("@/lib/api", () => ({
  api: {
    stack: vi.fn(async () => topology),
    stackHealth: vi.fn(async () => health),
    stackInventory: vi.fn(async () => ({ project_id: "core", kept: false, head_sha: null })),
    downloadStackExport: vi.fn(async (_pid: string, format: string) =>
      format === "json" ? '{"boxes":[]}' : "# Stack map\n"),
    createItem: vi.fn(async (_pid: string, body: { title?: string }) => ({
      id: "GRPH-77",
      title: body.title,
    })),
  },
}));

vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({
    activeId: "core",
    active: { id: "core", tag: "CORE", name: "Core" },
    projects: [],
    setActiveId: () => {},
  }),
}));

function wrap(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/stack"]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("StackView", () => {
  beforeEach(() => {
    vi.mocked(api.stack).mockClear();
    vi.mocked(api.stack).mockResolvedValue(topology);
    vi.mocked(api.stackHealth).mockClear();
    vi.mocked(api.stackHealth).mockResolvedValue(health);
    vi.mocked(api.createItem).mockClear();
  });

  // GRPH-2146: the title does not repeat the tag; the chip carries it.
  it("the heading is Stack, with the tag only in the chip", async () => {
    wrap(<StackView />);
    expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(/^Stack$/);
    expect(screen.getByTestId("place-header-tag")).toHaveTextContent("CORE");
  });

  it("one Export menu downloads the current map as Markdown and as JSON", async () => {
    wrap(<StackView />);
    const menu = await screen.findByTestId("stack-export-menu");
    expect(screen.queryByTestId("stack-export-markdown")).not.toBeInTheDocument();
    await userEvent.click(menu);
    expect(screen.getByTestId("stack-export-print")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("stack-export-markdown"));
    await waitFor(() => expect(api.downloadStackExport).toHaveBeenCalledWith("core", "markdown"));
    await userEvent.click(screen.getByTestId("stack-export-menu"));
    await userEvent.click(screen.getByTestId("stack-export-json"));
    await waitFor(() => expect(api.downloadStackExport).toHaveBeenCalledWith("core", "json"));
  });

  it("a failed download still shows its error", async () => {
    vi.mocked(api.downloadStackExport).mockRejectedValueOnce(new Error("boom"));
    wrap(<StackView />);
    await userEvent.click(await screen.findByTestId("stack-export-menu"));
    await userEvent.click(screen.getByTestId("stack-export-markdown"));
    expect(await screen.findByTestId("stack-export-error")).toHaveTextContent("export failed: boom");
  });

  it("the identity strip shows the project's tag, not its id", async () => {
    wrap(<StackView />);
    const strip = await screen.findByTestId("stack-identity");
    expect(strip).toHaveTextContent("project CORE");
    expect(strip).not.toHaveTextContent("project core");
  });

  // GRPH-2154: the bundle knows its own release; "web unknown" beside a known api was false.
  it("the header names the web build's version, not unknown", async () => {
    const pkg = JSON.parse(
      readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../../package.json"), "utf-8"),
    ) as { version: string };
    wrap(<StackView />);
    const strip = await screen.findByTestId("stack-identity");
    expect(strip).toHaveTextContent(`web ${pkg.version}`);
    expect(strip).not.toHaveTextContent("web unknown");
  });

  it("webIdentity: version and served sha together, unknown only when neither is known", () => {
    expect(webIdentity(null, "2026.12.9")).toBe("2026.12.9");
    expect(webIdentity("unknown", "2026.12.9")).toBe("2026.12.9");
    expect(webIdentity("b35e3152", "2026.12.9")).toBe("2026.12.9 · b35e3152");
    expect(webIdentity("b35e3152", null)).toBe("b35e3152");
    expect(webIdentity(null, null)).toBe("unknown");
  });

  // GRPH-2154: on a measured wide canvas the map opens fitted to its width — a larger zoom
  // than the old fit into the letterboxed viewBox.
  it("opens on a measured wide canvas at a larger zoom than the viewBox fit", async () => {
    const wide = { x: 0, y: 0, top: 0, left: 0, right: 1512, bottom: 520, width: 1512, height: 520 };
    const orig = HTMLElement.prototype.getBoundingClientRect;
    const spy = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(function (this: HTMLElement) {
        return this.dataset.testid === "stack-canvas"
          ? ({ ...wide, toJSON: () => wide } as DOMRect)
          : orig.call(this);
      });
    try {
      wrap(<StackView />);
      await screen.findByTestId("stack-node-api");
      const pct = () => Number(screen.getByText(/^\d+%$/).textContent!.replace("%", ""));
      const opened = pct();
      // Fit holds the whole map; the opening camera fills the width, so it is the larger.
      await userEvent.setup().click(screen.getByRole("button", { name: /^Fit/ }));
      expect(opened).toBeGreaterThan(pct());
    } finally {
      spy.mockRestore();
    }
  });

  it("renders host groups, empty states, and opens the inspector with provenance", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);

    expect(await screen.findByTestId("stack-view")).toBeInTheDocument();
    expect(await screen.findByTestId("stack-identity")).toHaveTextContent("api 2026.10.2");
    expect(screen.getByTestId("stack-empties")).toHaveTextContent("no fleet registered");
    expect(screen.getByTestId("stack-empties")).toHaveTextContent("21 catalog provider");

    expect(screen.getByTestId("stack-host-compose")).toBeInTheDocument();
    expect(screen.getByTestId("stack-node-api")).toBeInTheDocument();
    expect(screen.getByTestId("stack-node-db")).toBeInTheDocument();

    // MCP is a surface on api, not a peer box.
    expect(screen.queryByTestId("stack-node-mcp")).not.toBeInTheDocument();

    await user.click(screen.getByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    expect(inspector).toHaveTextContent("graphban-api");
    expect(inspector).toHaveTextContent("instance_update.running");
    expect(within(inspector).getByText("MCP")).toBeInTheDocument();
    expect(inspector).toHaveTextContent("HTTP/JWT");
  });

  it("keeps unknown web liveness — never paints a missing sha as reachable", async () => {
    wrap(<StackView />);
    const web = await screen.findByTestId("stack-node-web");
    expect(web).toHaveTextContent("unknown");
    expect(web).not.toHaveTextContent("reachable");
  });

  it("draws every edge as a directional, liveness-coloured path (not a text list)", async () => {
    const { container } = wrap(<StackView />);
    await screen.findByTestId("stack-canvas");
    const paths = container.querySelectorAll("path[data-edge]");
    // One drawn path per edge in the topology.
    expect(paths.length).toBe(topology.edges.length);
    // Each is directional — carries the arrowhead marker.
    paths.forEach((p) => expect(p).toHaveAttribute("marker-end", "url(#stack-arrow)"));
    // Colour follows the unhealthiest endpoint: web(unknown)->api(reachable) = unknown.
    expect(container.querySelector('path[data-edge="web->api"]')).toHaveAttribute(
      "data-liveness",
      "unknown",
    );
    // api(reachable)->db(reachable) = reachable.
    expect(container.querySelector('path[data-edge="api->db"]')).toHaveAttribute(
      "data-liveness",
      "reachable",
    );
  });

  it("inspector connections are clickable and select the peer", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    // api's edge to db renders as a selectable connection row.
    await user.click(within(inspector).getByTestId("stack-conn-db"));
    // The inspector now shows the db node.
    expect(await screen.findByTestId("stack-inspector")).toHaveTextContent("SQLite");
  });

  // The ring frames are filled and cover the canvas, so a press always lands on one of them,
  // never on the bare <svg>. A background-only pan therefore never started: zoom worked,
  // drag did nothing.
  describe("drag to pan", () => {
    function press(el: Element, type: string, x: number, y: number) {
      el.dispatchEvent(
        new MouseEvent(type, { bubbles: true, cancelable: true, clientX: x, clientY: y, button: 0 }),
      );
    }

    async function canvas() {
      const root = await screen.findByTestId("stack-canvas");
      const svg = root.querySelector("svg") as SVGSVGElement;
      svg.getBoundingClientRect = () =>
        ({
          x: 0, y: 0, left: 0, top: 0, right: 1000, bottom: 700, width: 1000, height: 700,
          toJSON() { return {}; },
        }) as DOMRect;
      const scene = svg.querySelector(":scope > g[transform]") as SVGGElement;
      return { svg, scene };
    }

    function drag(el: Element, svg: Element, from: [number, number], to: [number, number]) {
      act(() => {
        press(el, "pointerdown", ...from);
        press(svg, "pointermove", (from[0] + to[0]) / 2, (from[1] + to[1]) / 2);
        press(svg, "pointermove", ...to);
        press(svg, "pointerup", ...to);
        press(el, "click", ...to);
      });
    }

    it("a drag that starts on a ring or host frame moves the map", async () => {
      wrap(<StackView />);
      const { svg, scene } = await canvas();
      const ring = svg.querySelector(":scope > g[transform] rect") as SVGRectElement;
      expect(ring).not.toBeNull();
      const before = scene.getAttribute("transform");
      drag(ring, svg, [500, 350], [620, 410]);
      expect(scene.getAttribute("transform")).not.toBe(before);
    });

    it("a drag that starts on a box moves the map and does not select the box", async () => {
      wrap(<StackView />);
      const { svg, scene } = await canvas();
      const before = scene.getAttribute("transform");
      drag(screen.getByTestId("stack-node-api"), svg, [300, 200], [380, 260]);
      expect(scene.getAttribute("transform")).not.toBe(before);
      expect(screen.queryByTestId("stack-inspector")).not.toBeInTheDocument();
    });

    it("a click with a small wobble still selects the box and leaves the map where it was", async () => {
      wrap(<StackView />);
      const { svg, scene } = await canvas();
      const before = scene.getAttribute("transform");
      drag(screen.getByTestId("stack-node-api"), svg, [300, 200], [302, 201]);
      expect(scene.getAttribute("transform")).toBe(before);
      expect(await screen.findByTestId("stack-inspector")).toHaveTextContent("graphban-api");
    });
  });

  it("selecting a host highlights its nodes and dims the rest", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    const host = await screen.findByTestId("stack-host-compose");
    await user.click(within(host).getByRole("button"));
    // compose owns web/api/db — they light up; cli (user machines) dims.
    expect(screen.getByTestId("stack-node-api")).toHaveAttribute("data-host-lit");
    expect(screen.getByTestId("stack-node-cli")).toHaveClass("opacity-40");
  });

  it("code-health overlay defaults on and paints FINDINGS / NOT SCANNED footers", async () => {
    wrap(<StackView />);
    const toggle = await screen.findByTestId("stack-health-overlay");
    expect(toggle).toHaveAttribute("aria-pressed", "true");

    const apiFooter = await screen.findByTestId("stack-health-footer-api");
    expect(apiFooter).toHaveTextContent("FINDINGS");
    expect(screen.getByTestId("stack-node-api")).toHaveAttribute("data-health", "has_findings");

    const webFooter = await screen.findByTestId("stack-health-footer-web");
    expect(webFooter).toHaveTextContent("NOT SCANNED");
    expect(screen.getByTestId("stack-node-web")).toHaveAttribute("data-health", "never_scanned");

    // Overlay never invents a green default for unscanned deployables.
    expect(webFooter).not.toHaveTextContent("CLEAN");
  });

  it("a box this project runs but does not write carries no code-health footer", async () => {
    // Health is keyed by repo path, so on a project that only RUNS Graphban the `web`
    // component is that project's own web/ — it must not paint on Graphban's web box.
    const user = userEvent.setup();
    vi.mocked(api.stack).mockResolvedValue({
      ...topology,
      nodes: topology.nodes.map((n) => (n.id === "web" ? { ...n, ring: 2 } : n)),
    });
    wrap(<StackView />);
    await screen.findByTestId("stack-health-footer-api");
    expect(screen.queryByTestId("stack-health-footer-web")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("stack-node-web"));
    expect(await screen.findByTestId("stack-health-na")).toHaveTextContent(/didn't write/i);
  });

  it("toggling the overlay hides health footers", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await screen.findByTestId("stack-health-footer-api");
    await user.click(screen.getByTestId("stack-health-overlay"));
    expect(screen.getByTestId("stack-health-overlay")).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByTestId("stack-health-footer-api")).not.toBeInTheDocument();
    expect(screen.queryByTestId("stack-health-footer-web")).not.toBeInTheDocument();
  });

  it("inspector lists findings with severity and path when overlay is on", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    expect(await within(inspector).findByTestId("stack-health-summary")).toHaveTextContent(
      "FINDINGS",
    );
    expect(within(inspector).getByTestId("stack-health-categories")).toHaveTextContent(
      "Security",
    );
    const finding = within(inspector).getByTestId("stack-health-finding");
    expect(finding).toHaveTextContent("python-multipart");
    expect(finding).toHaveTextContent("backend/pyproject.toml");
  });

  it("inspector shows each scanner's provenance (reported_by)", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    // Design: the finding carries "who reported", distinct from a weak scanner's clean.
    const prov = await within(inspector).findByTestId("stack-health-reported-by");
    expect(prov).toHaveTextContent("reported by");
    expect(prov).toHaveTextContent("GRPH-A3282");
  });

  it("shows what the repository skipped and turned off beside the config result", async () => {
    const user = userEvent.setup();
    const withConfig = structuredClone(health);
    withConfig.components[0].categories.config = {
      label: "Configuration · encryption · logging",
      state: "clean_at_sha",
      scanner: "checkov",
      scanned_sha: "abc",
      scanned_at: null,
      findings: [],
      skipped_paths: ["samples/fixtures"],
      skipped_checks: ["CKV_T_2", "framework helm"],
    };
    vi.mocked(api.stackHealth).mockResolvedValue(withConfig);
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    expect(await within(inspector).findByTestId("stack-health-skipped_paths")).toHaveTextContent(
      "Paths the repository skips: samples/fixtures",
    );
    expect(within(inspector).getByTestId("stack-health-skipped_checks")).toHaveTextContent(
      "Checks the repository turned off: CKV_T_2, framework helm",
    );
  });

  it("shows nothing extra when nothing was skipped or turned off", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    await within(inspector).findByTestId("stack-health-categories");
    expect(within(inspector).queryByTestId("stack-health-skipped_paths")).toBeNull();
    expect(within(inspector).queryByTestId("stack-health-skipped_checks")).toBeNull();
  });

  it("inspector renders a finding's cross-reference as a routed link", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    // Design (Stack.dc.html): the finding's link_ref is an anchor, not plain text.
    const link = await within(inspector).findByTestId("stack-health-finding-link");
    expect(link.tagName).toBe("A");
    expect(link).toHaveTextContent("GRPH-1041");
    // link_kind "item" routes to the tracker, deep-linking the item.
    expect(link).toHaveAttribute("href", "/tracker?select=GRPH-1041");
  });

  it("FINDINGS takes the colour of the worst severity present, not a fixed orange", async () => {
    const withWorst = (worst: string) => ({
      ...health,
      components: health.components.map((c) =>
        c.id === "api"
          ? {
              ...c,
              rollup: {
                ...c.rollup,
                worst_severity: worst,
                severity_badges: [{ severity: worst, count: 1 }],
              },
            }
          : c,
      ),
    });
    vi.mocked(api.stackHealth).mockResolvedValue(withWorst("crit"));
    const { unmount } = wrap(<StackView />);
    let footer = await screen.findByTestId("stack-health-footer-api");
    expect(footer).toHaveAttribute("data-worst", "crit");
    expect(within(footer).getByText("FINDINGS").className).toContain("text-rose-300");
    unmount();

    vi.mocked(api.stackHealth).mockResolvedValue(withWorst("low"));
    wrap(<StackView />);
    footer = await screen.findByTestId("stack-health-footer-api");
    const label = within(footer).getByText("FINDINGS");
    expect(label.className).toContain("text-muted");
    expect(label.className).not.toContain("orange");
  });

  it("Defrag files a cleanup item tagged with the finding's key", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    await user.click(await within(inspector).findByTestId("stack-health-defrag"));
    expect(api.createItem).toHaveBeenCalledTimes(1);
    const [pid, body] = vi.mocked(api.createItem).mock.calls[0];
    expect(pid).toBe("core");
    expect(body.title).toContain("python-multipart");
    expect(body.tags).toContain("stack-filed:aaaaaaaaaaaa");
    expect(body.touchpoints).toEqual(["backend/pyproject.toml"]);
    // Filing refetches health so the server can say it is filed.
    await waitFor(() => expect(api.stackHealth).toHaveBeenCalledTimes(2));
  });

  it("an already-filed finding shows its item instead of offering Defrag again", async () => {
    const filed = structuredClone(health);
    filed.components[0].categories.security.findings[0].filed_item = "GRPH-55";
    vi.mocked(api.stackHealth).mockResolvedValue(filed);
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    const finding = await within(inspector).findByTestId("stack-health-finding");
    expect(within(finding).queryByTestId("stack-health-defrag")).not.toBeInTheDocument();
    expect(within(finding).getByTestId("stack-health-filed")).toHaveTextContent("filed GRPH-55");
  });

  it("a never-scanned cell offers 'Add a scanner →' and files it", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    const cta = await within(inspector).findByTestId("stack-health-cta-refactor");
    expect(cta).toHaveTextContent("Add a scanner →");
    // A cell the server offered nothing for draws no button.
    expect(within(inspector).queryByTestId("stack-health-cta-work")).not.toBeInTheDocument();
    await user.click(cta);
    const [, body] = vi.mocked(api.createItem).mock.calls[0];
    expect(body.title).toBe("Add a Refactoring · complexity scanner for backend/");
    expect(body.tags).toContain("stack-filed:bbbbbbbbbbbb");
  });

  it("a stale cell offers 'Re-run at head →'", async () => {
    const stale = structuredClone(health);
    stale.components[0].categories.refactor = {
      ...stale.components[0].categories.refactor,
      state: "stale",
      scanner: "radon 6.0.1",
      scanned_sha: "0ld5ha0",
      cta: { kind: "rerun", path: "backend/", filed_key: "stack-filed:cccccccccccc", filed_item: null },
    };
    vi.mocked(api.stackHealth).mockResolvedValue(stale);
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    const cta = await within(inspector).findByTestId("stack-health-cta-refactor");
    expect(cta).toHaveTextContent("Re-run at head →");
    await user.click(cta);
    const [, body] = vi.mocked(api.createItem).mock.calls[0];
    expect(body.title).toBe("Re-run radon 6.0.1 on backend/ at head");
  });

  it("inspector shows the Tests category with its passed/failed/skipped counts (GRPH-1061)", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    expect(await within(inspector).findByTestId("stack-health-cat-tests")).toHaveTextContent("CLEAN");
    expect(within(inspector).getByTestId("stack-health-categories")).toHaveTextContent(
      "412 passed · 0 failed · 3 skipped",
    );
  });

  it("a failing test is a finding with its test id and file, filterable by the Tests category", async () => {
    const failing = structuredClone(health);
    failing.components[0].categories.tests = {
      ...failing.components[0].categories.tests,
      state: "has_findings",
      note: "410 passed · 2 failed · 3 skipped",
      findings: [
        {
          severity: "high",
          summary: "tests/test_scans.py::test_zero_run",
          path: "backend/tests/test_scans.py",
          filed_key: "stack-filed:dddddddddddd",
          filed_item: null,
        },
      ],
    };
    vi.mocked(api.stackHealth).mockResolvedValue(failing);
    const user = userEvent.setup();
    wrap(<StackView />);
    await screen.findByTestId("stack-canvas");
    await user.click(screen.getByTestId("stack-report-toggle"));
    const report = await screen.findByTestId("stack-report");
    expect(within(report).getByTestId("stack-report-matrix")).toHaveTextContent("Tests");
    await user.click(within(report).getByTestId("stack-report-filter-cat-tests"));
    const row = within(report).getByTestId("stack-report-finding");
    expect(row).toHaveTextContent("tests/test_scans.py::test_zero_run");
    expect(row).toHaveTextContent("backend/tests/test_scans.py");
    // web has no tests result at all — its Tests cell reads "not run", never clean.
    const matrix = within(report).getByTestId("stack-report-matrix");
    const heads = Array.from(matrix.querySelectorAll("thead th")).map((th) => th.textContent);
    const col = heads.indexOf("Tests");
    expect(col).toBeGreaterThan(0);
    const webRow = Array.from(matrix.querySelectorAll("tbody tr")).find((tr) =>
      tr.textContent?.startsWith("web"),
    )!;
    expect(webRow.querySelectorAll("td")[col]).toHaveTextContent("not run");
  });

  it("inspector marks infra boxes as code-health N/A", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-db"));
    const inspector = await screen.findByTestId("stack-inspector");
    expect(await within(inspector).findByTestId("stack-health-na")).toHaveTextContent(
      "Infrastructure",
    );
  });

  it("scan report lists every component's findings and the never-scanned matrix (GRPH-1049)", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await screen.findByTestId("stack-canvas");
    await user.click(screen.getByTestId("stack-report-toggle"));

    const report = await screen.findByTestId("stack-report");
    // The one reported finding shows, across all components (not per-node click).
    expect(within(report).getByTestId("stack-report-finding")).toHaveTextContent(
      "python-multipart",
    );
    // Coverage matrix is honest: web's never-scanned cells read "not run", not clean.
    expect(within(report).getByTestId("stack-report-matrix")).toHaveTextContent("not run");
    expect(within(report).getByTestId("stack-report-count")).toHaveTextContent("1 finding");
  });

  it("scan report filters by severity, and absence never reads as clean", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await screen.findByTestId("stack-canvas");
    await user.click(screen.getByTestId("stack-report-toggle"));
    const report = await screen.findByTestId("stack-report");
    // The only finding is HIGH; filtering to CRIT hides it but keeps the matrix honest.
    await user.click(within(report).getByTestId("stack-report-filter-sev-crit"));
    expect(within(report).getByTestId("stack-report-none")).toBeInTheDocument();
    expect(within(report).getByTestId("stack-report-matrix")).toHaveTextContent("1 finding");
    // Back to HIGH surfaces it again.
    await user.click(within(report).getByTestId("stack-report-filter-sev-crit"));
    await user.click(within(report).getByTestId("stack-report-filter-sev-high"));
    expect(within(report).getByTestId("stack-report-finding")).toHaveTextContent("python-multipart");
  });
});

describe("StackView dead-code category (GRPH-1060)", () => {
  beforeEach(() => {
    vi.mocked(api.stack).mockClear();
    vi.mocked(api.stack).mockResolvedValue(topology);
    vi.mocked(api.stackHealth).mockClear();
    vi.mocked(api.stackHealth).mockResolvedValue(health);
    vi.mocked(api.createItem).mockClear();
  });

  const withDeadCode = () => {
    const h = structuredClone(health);
    h.components[0].categories.security = {
      ...h.components[0].categories.security,
      state: "clean_at_sha",
      findings: [],
    };
    h.components[0].categories.deadcode = {
      label: "Dead code · unused",
      state: "has_findings",
      scanner: "vulture 2.14",
      scanned_sha: "abc1234",
      scanned_at: "2026-10-18T00:00:00Z",
      findings: [
        {
          severity: "low",
          summary: "unused function poll_once",
          path: "backend/app/sync/legacy.py",
          link_kind: "",
          link_ref: "",
          filed_key: "stack-filed:dddddddddddd",
          filed_item: null,
        },
      ],
    };
    return h;
  };

  it("a never-scanned dead-code cell reads as not run in the inspector, not clean", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-web"));
    const inspector = await screen.findByTestId("stack-inspector");
    const cats = await within(inspector).findByTestId("stack-health-categories");
    const row = within(cats).getByText("Dead code · unused").closest("li");
    expect(row).not.toBeNull();
    expect(row).not.toHaveTextContent(/clean/i);
  });

  it("the scan report has a Dead code column and a category filter for it", async () => {
    const user = userEvent.setup();
    wrap(<StackView />);
    await screen.findByTestId("stack-canvas");
    await user.click(screen.getByTestId("stack-report-toggle"));
    const report = await screen.findByTestId("stack-report");
    const matrix = within(report).getByTestId("stack-report-matrix");
    const headers = within(matrix).getAllByRole("columnheader").map((th) => th.textContent);
    expect(headers).toContain("Dead code");
    // Ordered after Partial implementation, before Coverage.
    expect(headers.indexOf("Dead code")).toBe(headers.indexOf("Partial implementation") + 1);
    expect(within(report).getByTestId("stack-report-filter-cat-deadcode")).toBeInTheDocument();
  });

  it("filtering to dead code shows only dead-code findings", async () => {
    vi.mocked(api.stackHealth).mockResolvedValue(withDeadCode());
    const user = userEvent.setup();
    wrap(<StackView />);
    await screen.findByTestId("stack-canvas");
    await user.click(screen.getByTestId("stack-report-toggle"));
    const report = await screen.findByTestId("stack-report");
    await user.click(within(report).getByTestId("stack-report-filter-cat-deadcode"));
    const rows = within(report).getAllByTestId("stack-report-finding");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("poll_once");
  });

  it("Defrag on a dead-code finding files one card, then shows it filed", async () => {
    const dead = withDeadCode();
    vi.mocked(api.stackHealth).mockResolvedValue(dead);
    const user = userEvent.setup();
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-api"));
    const inspector = await screen.findByTestId("stack-inspector");
    const filed = structuredClone(dead);
    filed.components[0].categories.deadcode.findings[0].filed_item = "GRPH-77";
    vi.mocked(api.stackHealth).mockResolvedValue(filed);
    await user.click(await within(inspector).findByTestId("stack-health-defrag"));
    expect(api.createItem).toHaveBeenCalledTimes(1);
    const [, body] = vi.mocked(api.createItem).mock.calls[0];
    expect(body.title).toContain("poll_once");
    expect(body.tags).toContain("stack-filed:dddddddddddd");
    // The refetch says it is filed: no second Defrag to click.
    expect(await within(inspector).findByTestId("stack-health-filed")).toHaveTextContent(
      "filed GRPH-77",
    );
    expect(within(inspector).queryByTestId("stack-health-defrag")).not.toBeInTheDocument();
  });
});

// ── GRPH-1099 / PRD-P55 §4: app-first map ────────────────────────────────────

const SHA_A = "a".repeat(40);
const SHA_B = "b".repeat(40);

/** A Republiq-shaped payload: its own record, Graphban run but not written. */
function republiq(mapping: Partial<NonNullable<StackTopology["mapping"]>> = {}): StackTopology {
  const prov = { file: "backend/Dockerfile", rule: "dockerfile", line: 1 };
  const appFacts = [
    { key: "producer", value: "gban", provenance: "app topology record" },
    { key: "mapped_sha", value: SHA_A, provenance: "app topology record" },
  ];
  return {
    ...topology,
    project_id: "republiq",
    graphban_source: "not_owned",
    hosts: [
      { id: "project_app", label: "republiq — its own app", nodes: ["app:backend"] },
      { id: "app_infra", label: "republiq — infrastructure", nodes: ["infra:pg"] },
      ...topology.hosts.filter((h) => h.id !== "external"),
      { id: "external", label: "External services", nodes: ["email", "ext:stripe", "unresolved:FOO_URL"] },
    ],
    nodes: [
      {
        id: "app:backend", label: "backend", title: "backend/", kind: "deployable", ring: 1,
        scope: "project", host: "project_app", liveness: "unknown", surfaces: [], extensions: [],
        facts: appFacts, plane: "app", provenance: prov,
      },
      {
        id: "infra:pg", label: "Postgres", title: "Postgres", kind: "infra", ring: 2,
        scope: "project", host: "app_infra", liveness: "unknown", surfaces: [], extensions: [],
        facts: appFacts, plane: "app", provenance: { file: "compose.yml", rule: "services.db" },
      },
      {
        id: "ext:stripe", label: "Stripe", title: "Stripe", kind: "external", ring: 3,
        scope: "project", host: "external", liveness: "unknown", surfaces: [], extensions: [],
        facts: appFacts, plane: "app", provenance: { file: "backend/billing.py", rule: "client" },
      },
      {
        id: "unresolved:FOO_URL", label: "FOO_URL", title: "FOO_URL", kind: "unresolved", ring: 3,
        scope: "project", host: "external", liveness: "unknown", surfaces: [], extensions: [],
        facts: appFacts, plane: "app", provenance: { file: "backend/settings.py", rule: "env" },
      },
      ...topology.nodes.map((n) => ({ ...n, plane: "graphban", ring: n.ring === 1 ? 2 : n.ring })),
    ],
    edges: [
      ...topology.edges,
      { from: "app:backend", to: "infra:pg", protocol: "psycopg", label: "SQL" },
      { from: "app:backend", to: "ext:stripe", protocol: "HTTPS", label: "charges" },
    ],
    mapping: {
      state: "mapped", mapped_sha: SHA_A, head_sha: SHA_A, previous_mapped_sha: "",
      producer_id: "gban", producer_version: "0.4.0", mapped_at: null, posted_by: "key:x",
      ...mapping,
    },
  };
}

const appHealth: StackHealth = {
  ...health,
  components: [{ ...health.components[0], id: "app:backend", path: "backend/" }, ...health.components],
};

describe("StackView app-first map (GRPH-1099)", () => {
  beforeEach(() => {
    vi.mocked(api.stack).mockClear();
    vi.mocked(api.stackHealth).mockResolvedValue(appHealth);
  });

  it("collapses Graphban into one box with builds edges; expanding shows the instance", async () => {
    const user = userEvent.setup();
    vi.mocked(api.stack).mockResolvedValue(republiq());
    const { container } = wrap(<StackView />);
    const box = await screen.findByTestId("stack-node-graphban:instance");
    expect(box).toHaveTextContent("Built with Graphban");
    expect(screen.queryByTestId("stack-node-api")).not.toBeInTheDocument();
    expect(screen.getByTestId("stack-node-app:backend")).toBeInTheDocument();
    expect(
      container.querySelector('[data-edge="graphban:instance->app:backend"]'),
    ).not.toBeNull();

    await user.click(box);
    const inspector = await screen.findByTestId("stack-inspector");
    // Its detail and liveness are already in the payload: the members list names them.
    expect(inspector).toHaveTextContent("api");
    const calls = vi.mocked(api.stack).mock.calls.length;
    await user.click(within(inspector).getByTestId("stack-graphban-expand"));
    expect(await screen.findByTestId("stack-node-api")).toBeInTheDocument();
    expect(screen.queryByTestId("stack-node-graphban:instance")).not.toBeInTheDocument();
    expect(screen.getByTestId("stack-graphban-lane")).toBeInTheDocument();
    // No extra call to expand.
    expect(vi.mocked(api.stack).mock.calls.length).toBe(calls);

    await user.click(screen.getByTestId("stack-graphban-toggle"));
    expect(await screen.findByTestId("stack-node-graphban:instance")).toBeInTheDocument();
  });

  it("Graphban's own project draws today's map with no self-box", async () => {
    vi.mocked(api.stack).mockResolvedValue({ ...topology, graphban_source: "owned" });
    wrap(<StackView />);
    expect(await screen.findByTestId("stack-node-api")).toBeInTheDocument();
    expect(screen.queryByTestId("stack-node-graphban:instance")).not.toBeInTheDocument();
    expect(screen.queryByTestId("stack-graphban-toggle")).not.toBeInTheDocument();
  });

  it("with no record the banner names `gban stack map` and ring 3 reads not mapped", async () => {
    const t = republiq({ state: "unmapped", mapped_sha: null, producer_id: null });
    t.nodes = t.nodes.filter((n) => !/^(ext|unresolved|infra):/.test(n.id));
    vi.mocked(api.stack).mockResolvedValue(t);
    wrap(<StackView />);
    const banner = await screen.findByTestId("stack-mapping");
    expect(banner).toHaveAttribute("data-state", "unmapped");
    expect(banner).toHaveTextContent("gban stack map");
    expect(screen.getByTestId("stack-node-ext:__not_mapped")).toHaveTextContent(
      "services not mapped yet",
    );
    expect(screen.getAllByText("services not mapped yet").length).toBeGreaterThan(1);
  });

  it("a stale record names the mapped sha and the head it is behind", async () => {
    vi.mocked(api.stack).mockResolvedValue(republiq({ state: "stale", head_sha: SHA_B }));
    wrap(<StackView />);
    const banner = await screen.findByTestId("stack-mapping");
    expect(banner).toHaveAttribute("data-state", "stale");
    expect(within(banner).getByTestId("stack-mapping-mapped")).toHaveTextContent(SHA_A.slice(0, 12));
    expect(within(banner).getByTestId("stack-mapping-head")).toHaveTextContent(SHA_B.slice(0, 12));
  });

  it("freshness_unknown never reads as current", async () => {
    vi.mocked(api.stack).mockResolvedValue(republiq({ state: "freshness_unknown", head_sha: null }));
    wrap(<StackView />);
    const banner = await screen.findByTestId("stack-mapping");
    expect(banner).toHaveTextContent(/freshness unknown/i);
    expect(banner).not.toHaveTextContent(/current/i);
  });

  it("an app box's provenance links to its file in the Code graph with producer and sha", async () => {
    const user = userEvent.setup();
    vi.mocked(api.stack).mockResolvedValue(republiq());
    wrap(<StackView />);
    await user.click(await screen.findByTestId("stack-node-app:backend"));
    const link = await screen.findByTestId("stack-provenance-file");
    expect(link).toHaveAttribute("href", "/code?sel=backend%2FDockerfile");
    const prov = screen.getByTestId("stack-provenance");
    expect(prov).toHaveTextContent("gban 0.4.0");
    expect(prov).toHaveTextContent(SHA_A.slice(0, 12));
  });

  it("an unresolved reference renders distinctly, named, with its file", async () => {
    vi.mocked(api.stack).mockResolvedValue(republiq());
    wrap(<StackView />);
    const box = await screen.findByTestId("stack-node-unresolved:FOO_URL");
    expect(box).toHaveAttribute("data-kind", "unresolved");
    expect(box).toHaveTextContent("FOO_URL");
    expect(box).toHaveTextContent("backend/settings.py");
  });

  it("code health draws only on ring-1 app boxes", async () => {
    vi.mocked(api.stack).mockResolvedValue(republiq());
    wrap(<StackView />);
    expect(await screen.findByTestId("stack-health-footer-app:backend")).toBeInTheDocument();
    expect(screen.queryByTestId("stack-health-footer-graphban:instance")).not.toBeInTheDocument();
    expect(screen.queryByTestId("stack-health-footer-infra:pg")).not.toBeInTheDocument();
  });
});

describe("LeftNav Build lists Stack", () => {
  it("includes Stack after Code graph in Build", () => {
    const src = readFileSync(
      join(dirname(fileURLToPath(import.meta.url)), "../components/shell/LeftNav.tsx"),
      "utf8",
    );
    expect(src).toMatch(/label: "Stack"/);
    expect(src).toMatch(/view: "stack"/); // one list for hosted and self-host
    // PRD: Stack sits between Code graph and MCP Tools / Links.
    const code = src.indexOf('label: "Code graph"');
    const stack = src.indexOf('label: "Stack"');
    expect(code).toBeGreaterThan(-1);
    expect(stack).toBeGreaterThan(code);
  });
});
