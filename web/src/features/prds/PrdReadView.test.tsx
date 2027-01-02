import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

/** GRPH-3682: the reading page's outline and text column. */

vi.mock("@/lib/api", () => ({
  api: {
    specPrd: vi.fn(async () => { throw new Error("down"); }),
    prdRequests: vi.fn(async () => { throw new Error("down"); }),
    prdVersions: vi.fn(async () => { throw new Error("down"); }),
    items: vi.fn(async () => { throw new Error("down"); }),
    prdRenumbers: vi.fn(async () => { throw new Error("down"); }),
    specLibrary: vi.fn(async () => { throw new Error("down"); }),
    myMemberships: vi.fn(async () => { throw new Error("down"); }),
    prdFinalCheck: vi.fn(async () => ({ checks: [] })),
    prdCoverage: vi.fn(async () => ({
      sections: [{ section: "Build", item_count: 3, done: 1, resolved: 0 }],
    })),
  },
}));

const { PrdReadView } = await import("@/features/prds/PrdReadView");

function Where() {
  const l = useLocation();
  return <div data-testid="where">{l.hash}</div>;
}

// No project: the facts under the text ask the server nothing here. `PrdView.test.tsx` reads them.
const prd = { id: "P1" } as never;

function show(body: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <PrdReadView prd={prd} body={body} />
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(cleanup);

describe("the outline", () => {
  const body = "# Title\n\n## Problem\n\ntext\n\n## Build\n\ntext\n\n```\n## not a heading\n```\n\n## Build\n\nagain";

  it("lists every ## heading in order, and not one inside a code block", () => {
    show(body);
    const names = screen.getAllByTestId("prd-outline-link").map((a) => a.textContent);
    expect(names).toEqual(["Problem", "Build", "Build"]);
  });

  it("gives two headings with the same words an anchor each, the first unchanged", () => {
    show(body);
    const ids = screen.getAllByRole("heading", { level: 2 }).map((h) => h.id);
    expect(ids).toEqual(["problem", "build", "build-2"]);
  });

  it("selecting a heading puts it in the address and focuses it", async () => {
    show(body);
    await userEvent.click(screen.getAllByTestId("prd-outline-link")[2]);
    expect(screen.getByTestId("where")).toHaveTextContent("#build-2");
    expect(document.activeElement?.id).toBe("build-2");
  });

  it("marks the heading being read", () => {
    show(body);
    expect(screen.getAllByTestId("prd-outline-link")[0]).toHaveAttribute("aria-current", "location");
  });

  it("shows how many open items a section has", async () => {
    show(body);
    expect((await screen.findAllByTestId("prd-outline-open"))[0]).toHaveTextContent("2");
  });
});

describe("comments", () => {
  it("hides an HTML comment and shows one inside inline code", () => {
    show("## A\n\nseen <!-- hidden note --> here and `<!-- kept -->` too");
    const text = screen.getByTestId("prd-read-text");
    expect(text).not.toHaveTextContent("hidden note");
    expect(text).toHaveTextContent("<!-- kept -->");
  });
});

describe("the side column", () => {
  it("keeps the text and the outline when every side call fails", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <PrdReadView prd={{ id: "P1", project_id: "core", status: "approved", body: "", linked: [] } as never} body={"## Problem\n\nthe words"} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(screen.getByTestId("prd-side-history")).toHaveAttribute("data-state", "error"));
    expect(screen.getByTestId("prd-read-text")).toHaveTextContent("the words");
    expect(screen.getAllByTestId("prd-outline-link").map((a) => a.textContent)).toEqual(["Problem"]);
    expect(screen.getByTestId("prd-side-requests")).toHaveTextContent("could not be read");
  });
});
