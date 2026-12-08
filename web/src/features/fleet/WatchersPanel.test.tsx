import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WatchersPanel } from "./WatchersPanel";

const state = {
  paused: new Set<string>(),
  calls: [] as { projectId: string; watcher: string; paused: boolean }[],
};
vi.mock("@/lib/api", () => ({
  api: {
    watchers: async (projectId: string) => ({
      project_id: projectId,
      watchers: [{
        watcher: "watch-prd-approved-", paused: state.paused.has("watch-prd-approved-"),
        last_kind: "watcher_notice", last_title: "watcher watch-prd-approved started work on GRPH-P115",
        last_at: "2026-12-08T10:00:00+00:00",
      }],
    }),
    setWatcherPause: async (projectId: string, watcher: string, paused: boolean) => {
      state.calls.push({ projectId, watcher, paused });
      if (paused) state.paused.add(watcher); else state.paused.delete(watcher);
      return { project_id: projectId, watcher, paused };
    },
  },
}));

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <WatchersPanel projectId="prj_1" />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  state.paused.clear();
  state.calls.length = 0;
});

describe("WatchersPanel (GRPH-2307)", () => {
  it("Pause sends paused: true and the row then reads paused; Resume reverses it", async () => {
    mount();
    const row = await screen.findByTestId("watcher-row");
    expect(row.getAttribute("data-watcher")).toBe("watch-prd-approved-");
    expect(screen.getByTestId("watcher-state").textContent).toBe("running");

    await userEvent.click(screen.getByRole("button", { name: "Pause" }));
    expect(state.calls).toEqual([{ projectId: "prj_1", watcher: "watch-prd-approved-", paused: true }]);
    await waitFor(() => expect(screen.getByTestId("watcher-state").textContent).toBe("paused"));

    await userEvent.click(screen.getByRole("button", { name: "Resume" }));
    expect(state.calls[1]).toEqual({ projectId: "prj_1", watcher: "watch-prd-approved-", paused: false });
    await waitFor(() => expect(screen.getByTestId("watcher-state").textContent).toBe("running"));
  });
});
