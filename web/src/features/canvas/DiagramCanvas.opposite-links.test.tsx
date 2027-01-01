import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { DiagramCanvas } from "@/features/canvas/DiagramCanvas";
import { api } from "@/lib/api";
import { Markdown } from "@/lib/markdown";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const head = ["%% type: architecture", "flowchart LR", "  a[A]", "  b[B]"];

function open(source: string, id: string, infraIds?: ReadonlySet<string>) {
  const writes: string[] = [];
  render(<DiagramCanvas source={source} onSource={(n) => writes.push(n)} infraIds={infraIds} />);
  fireEvent.click(screen.getByTestId("diagram-canvas").querySelector(`[data-canvas-box="${id}"]`)!);
  return writes;
}

const PROJECT = { id: "core", tag: "GRPH", name: "GraphBan" };

function liveDoc(stack: string) {
  return ["```mermaid", ...head, "  a --> b", `  %% stack b: ${stack}`, "```"].join("\n");
}

function renderLive(stack: string) {
  vi.spyOn(api, "projects").mockResolvedValue([PROJECT] as never);
  vi.spyOn(api, "specStackIds").mockResolvedValue({
    ids: [{ id: "infra:redis", label: "Redis", kind: "infra", link: "infra:redis" }],
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const body = liveDoc(stack);
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/p/GRPH/prds"]}>
        <Markdown source={body} onChange={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByTestId("diagram-mode-canvas"));
  fireEvent.click(screen.getByTestId("diagram-canvas").querySelector('[data-canvas-box="b"]')!);
}

describe("GRPH-3653 opposite connections and bare-id stores", () => {
  const both = [...head, "  a --> b", "  b --> a",
    "  %% link a > b: auth=session, transit=tls", "  %% link b > a: auth=token, transit=ssh"].join("\n");

  it("changing one direction leaves the other line as it was", () => {
    const writes = open(both, "a");
    fireEvent.change(screen.getByTestId("canvas-link-auth-a-b"), { target: { value: "key" } });
    const links = writes.at(-1)!.split("\n").filter((l) => l.includes("%% link")).map((l) => l.trim());
    expect(links).toContain("%% link b > a: auth=token, transit=ssh");
    expect(links).toContain("%% link a > b: auth=key, transit=tls");
    expect(links).toHaveLength(2);
  });

  it("clearing one direction leaves the other line as it was", () => {
    const writes = open(both, "a");
    fireEvent.change(screen.getByTestId("canvas-link-auth-a-b"), { target: { value: "" } });
    cleanup();
    const only = open(writes.at(-1)!, "a");
    fireEvent.change(screen.getByTestId("canvas-link-transit-a-b"), { target: { value: "" } });
    const links = only.at(-1)!.split("\n").filter((l) => l.includes("%% link")).map((l) => l.trim());
    expect(links).toEqual(["%% link b > a: auth=token, transit=ssh"]);
  });

  it("a single connection still drops a reverse-written label", () => {
    const src = [...head, "  a --> b", "  %% link b > a: transit=tls"].join("\n");
    const writes = open(src, "a");
    fireEvent.change(screen.getByTestId("canvas-link-transit-a-b"), { target: { value: "" } });
    expect(writes.at(-1)).not.toContain("%% link");
  });

  it("a bare infrastructure id makes a store; an app directory does not", () => {
    const src = (id: string) => [...head, "  a --> b", `  %% stack b: ${id}`].join("\n");
    open(src("redis"), "b", new Set(["redis"]));
    expect(screen.queryAllByText(/personal/i).length).toBeGreaterThan(0);
    cleanup();
    open(src("apps/api"), "b", new Set(["redis"]));
    expect(screen.queryAllByText(/personal/i)).toHaveLength(0);
  });

  it("the live markdown canvas offers data classes for a bare infra id from the project map", async () => {
    renderLive("redis");
    await waitFor(() => expect(screen.getByTestId("canvas-data-classes")).toBeTruthy());
  });

  it("the live markdown canvas offers no data classes for an app directory", async () => {
    renderLive("apps/api");
    await waitFor(() => expect(api.specStackIds).toHaveBeenCalled());
    expect(screen.queryByTestId("canvas-data-classes")).toBeNull();
  });
});
