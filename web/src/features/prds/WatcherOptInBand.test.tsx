import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WatcherOptInBand } from "./WatcherOptInBand";

const REASON = "only the PRD's owner or a project admin can opt a PRD in to a watcher";
const state = {
  opt_in: false, merge: false, can_set: true, source: null as string | null,
  puts: [] as { opt_in: boolean; merge?: boolean }[],
};
vi.mock("@/lib/api", () => ({
  api: {
    prdWatcherOptIn: async (id: string) => ({
      prd: id, opt_in: state.opt_in, merge: state.merge, source: state.source, can_set: state.can_set,
      reason: state.can_set ? null : REASON,
    }),
    // The server's rule: opting out clears merge; merge left out is unchanged.
    setPrdWatcherOptIn: async (id: string, body: { opt_in: boolean; merge?: boolean }) => {
      state.puts.push(body);
      state.opt_in = body.opt_in;
      state.source = "person";
      if (!body.opt_in) state.merge = false;
      else if (body.merge !== undefined) state.merge = body.merge;
      return { id };
    },
    prd: async (id: string) => ({ id }),
  },
}));

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <WatcherOptInBand prdId="GRPH-P115" />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  Object.assign(state, { opt_in: false, merge: false, can_set: true, source: null, puts: [] });
});

describe("WatcherOptInBand (GRPH-2307)", () => {
  it("an owner switches opt-in on with merge off, and a remount (reload) shows both", async () => {
    mount();
    const optIn = (await screen.findByTestId("watcher-opt-in-toggle")) as HTMLInputElement;
    expect(optIn.checked).toBe(false);
    expect((screen.getByTestId("watcher-merge-toggle") as HTMLInputElement).disabled).toBe(true);
    await userEvent.click(optIn);
    expect(state.puts).toEqual([{ opt_in: true, merge: false }]);
    await waitFor(() => expect((screen.getByTestId("watcher-opt-in-toggle") as HTMLInputElement).checked).toBe(true));
    cleanup();
    mount();
    expect(((await screen.findByTestId("watcher-opt-in-toggle")) as HTMLInputElement).checked).toBe(true);
    const merge = screen.getByTestId("watcher-merge-toggle") as HTMLInputElement;
    expect(merge.checked).toBe(false);
    expect(merge.disabled).toBe(false);
  });

  it("opting out clears the merge choice in the UI as on the server", async () => {
    Object.assign(state, { opt_in: true, merge: true });
    mount();
    const merge = (await screen.findByTestId("watcher-merge-toggle")) as HTMLInputElement;
    expect(merge.checked).toBe(true);
    await userEvent.click(screen.getByTestId("watcher-opt-in-toggle"));
    expect(state.puts).toEqual([{ opt_in: false }]);
    await waitFor(() => {
      const m = screen.getByTestId("watcher-merge-toggle") as HTMLInputElement;
      expect(m.checked).toBe(false);
      expect(m.disabled).toBe(true);
    });
  });

  it("a non-owner, non-admin sees the state read-only with the reason", async () => {
    Object.assign(state, { opt_in: true, merge: false, can_set: false });
    mount();
    const optIn = (await screen.findByTestId("watcher-opt-in-toggle")) as HTMLInputElement;
    expect(optIn.checked).toBe(true);
    expect(optIn.disabled).toBe(true);
    expect((screen.getByTestId("watcher-merge-toggle") as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByTestId("watcher-opt-in-reason").textContent).toContain(REASON);
  });

  it("says when the opt-in came from the project setting, and stops saying it once a person switches it (GRPH-2406)", async () => {
    Object.assign(state, { opt_in: true, source: "project_setting" });
    mount();
    expect(await screen.findByTestId("watcher-opt-in-source")).toHaveTextContent(/project setting/);
    expect((screen.getByTestId("watcher-merge-toggle") as HTMLInputElement).checked).toBe(false);
    await userEvent.click(screen.getByTestId("watcher-opt-in-toggle"));
    expect(state.puts).toEqual([{ opt_in: false }]);
    await waitFor(() => expect(screen.queryByTestId("watcher-opt-in-source")).toBeNull());
  });

  it("does not credit the project setting for an opt-in a person set", async () => {
    Object.assign(state, { opt_in: true, source: "person" });
    mount();
    await screen.findByTestId("watcher-opt-in-toggle");
    expect(screen.queryByTestId("watcher-opt-in-source")).toBeNull();
  });
});
