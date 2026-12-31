import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AlertsBell } from "@/components/shell/AlertsBell";

const state: { feed: unknown } = { feed: null };
vi.mock("@/lib/api", () => ({
  api: {
    myAlerts: async () => state.feed,
    readAlert: async () => state.feed,
    projects: async () => [{ id: "prj_other", tag: "OTH" }],
    config: async () => ({ hosted_mode: true }),
    pushStatus: async () => null,
    httpsStatus: async () => {
      throw new Error("no https");
    },
    pushSubscribe: async () => null,
  },
}));

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <AlertsBell />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const drain = (id: string, kind: string, title: string) => ({
  id, kind, project: "prj_other", project_tag: "OTH", title, question: title, body: "", wait: null,
  ticket: null, prd_id: "prd_7", prd: "OTH-P7", asked_by: null, created_at: null, read: false, impact: "drain", drain: "unknown",
});

afterEach(() => cleanup());

describe("AlertsBell (GRPH-2151)", () => {
  it("a drained alert's pill does not wear the stalled tone", async () => {
    state.feed = {
      unread: 2,
      alerts: [drain("al_a", "drain_drained", "OTH-P7 drained"), drain("al_b", "drain_stalled", "OTH-P7 stalled")],
    };
    mount();
    await userEvent.click(await screen.findByRole("button", { name: /alerts/i }));
    const pills = await screen.findAllByTestId("alert-impact");
    const drained = pills.find((p) => p.textContent === "Drained")!;
    const stalled = pills.find((p) => p.textContent === "Stalled")!;
    expect(stalled.className).toContain("text-st-blocked");
    expect(drained.className).not.toContain("st-blocked");
    expect(drained.className).toContain("text-st-done");
    expect(drained.className).not.toBe(stalled.className);
  });

  it("shows the model hold and links to the open run (GRPH-3536)", async () => {
    state.feed = {
      unread: 1,
      alerts: [{
        ...drain("al_a", "drain_waiting", "OTH-P7 waiting on a model limit"),
        run_id: "run_1",
        body: "adapter: some-model on claude is at its usage limit until noon",
      }],
    };
    mount();
    await userEvent.click(await screen.findByRole("button", { name: /alerts/i }));
    expect((await screen.findByTestId("alert-impact")).textContent).toBe("Model limit");
    expect(screen.getByTestId("alert-body").textContent).toContain("some-model");
    expect(screen.getByRole("link").getAttribute("href")).toBe("/p/OTH/runs/run_1");
  });

  it("a drain notice links to its run, else the Runs list for its PRD (GRPH-2217)", async () => {
    state.feed = {
      unread: 2,
      alerts: [
        { ...drain("al_a", "drain_drained", "with run"), run_id: "run_1" },
        { ...drain("al_b", "drain_stalled", "no run"), run_id: null },
      ],
    };
    mount();
    await userEvent.click(await screen.findByRole("button", { name: /alerts/i }));
    const hrefs = (await screen.findAllByRole("link")).map((l) => l.getAttribute("href"));
    expect(hrefs).toContain("/p/OTH/runs/run_1");
    expect(hrefs).toContain("/p/OTH/runs?scope=prd%3Aprd_7");
  });

  it("Escape closes the panel and returns focus to the bell", async () => {
    state.feed = { unread: 0, alerts: [] };
    mount();
    await waitFor(() => expect(screen.getByTestId("alerts-count")).toHaveTextContent("0"));
    const bell = screen.getByRole("button", { name: /alerts/i });
    await userEvent.click(bell);
    expect(screen.getByRole("dialog", { name: "Alerts" })).toBeInTheDocument();
    (document.activeElement as HTMLElement | null)?.blur();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Alerts" })).not.toBeInTheDocument();
    expect(bell).toHaveFocus();
    expect(bell).toHaveAttribute("aria-expanded", "false");
  });

  it("a watcher_cap alert renders with a watcher label and opens the Fleet page (GRPH-2307)", async () => {
    state.feed = {
      unread: 1,
      alerts: [{ ...drain("al_w", "watcher_cap", "watcher watch-prd-approved hit its spend cap"),
                 impact: "watcher", prd: null, prd_id: null, run_id: null }],
    };
    mount();
    await userEvent.click(await screen.findByRole("button", { name: /alerts/i }));
    const [pill] = await screen.findAllByTestId("alert-impact");
    expect(pill.textContent).toBe("Watcher cap");
    const hrefs = (await screen.findAllByRole("link")).map((l) => l.getAttribute("href"));
    expect(hrefs).toContain("/p/OTH/fleet");
  });

  it("an unread response_needed alert gives the badge the needs-you style; drain notices do not", async () => {
    state.feed = { unread: 1, alerts: [{ ...drain("al_q", "response_needed", "Which db?"), impact: "question" }] };
    mount();
    const badge = await screen.findByTestId("alerts-count");
    await waitFor(() => expect(badge.className).toContain("st-needs_you"));
    expect(badge.getAttribute("data-ring")).toBe("pulse");
    cleanup();
    state.feed = { unread: 1, alerts: [drain("al_a", "drain_drained", "drained")] };
    mount();
    await screen.findByText("1");
    expect(screen.getByTestId("alerts-count").className).not.toContain("st-needs_you");
  });

  it("under reduced motion a needs-you alert shows a still ring", async () => {
    const orig = window.matchMedia;
    window.matchMedia = ((q: string) => ({ matches: q.includes("reduce"), media: q, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia;
    try {
      state.feed = { unread: 1, alerts: [{ ...drain("al_q", "response_needed", "Which db?"), impact: "question" }] };
      mount();
      const badge = await screen.findByTestId("alerts-count");
      await waitFor(() => expect(badge.getAttribute("data-ring")).toBe("still"));
      expect(badge.className).not.toContain("hold-pulse");
    } finally {
      window.matchMedia = orig;
    }
  });
});
