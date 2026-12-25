import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ItemRow, TAGS_CELL_PX, fitTags } from "@/features/tracker/ItemRow";
import type { Item } from "@/lib/types";

const NOW = new Date("2026-12-04T12:00:00Z");

const item = (over: Partial<Item> = {}): Item => ({
  id: "GRPH-51",
  project_id: "core",
  title: "A row",
  status: "next",
  tags: ["fleet"],
  touchpoints: [],
  effort: 2,
  sort_order: 0,
  blocker: "",
  date: "Jan 1",
  reporter: { name: "Alex Cain", handle: "alex", avatar: "#a78bfa" },
  pr: null,
  github_url: "",
  assignee: "",
  claimed_by: null,
  prd_id: null,
  prd_section: "",
  fidelity: "low",
  reach: "repo",
  created_at: "2026-11-01T00:00:00Z",
  updated_at: "2026-12-04T09:00:00Z",
  done_at: null,
  ...over,
});

const noop = () => {};
const drag = { onDragStart: noop, onDragEnter: noop, onDragEnd: noop, onDragOver: noop };

function renderRow(it: Item) {
  return render(
    <ItemRow
      item={it}
      selected={false}
      onSelect={noop}
      onStatus={noop}
      onMoveUp={noop}
      onMoveDown={noop}
      canMoveUp={false}
      canMoveDown={false}
      dragHandlers={drag}
      dragging={false}
      dragOver={false}
    />,
  );
}

describe("ItemRow Updated cell (GRPH-2208)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
  });
  afterEach(() => vi.useRealTimers());

  it("shows the time since updated_at, not the stored date string", () => {
    renderRow(item());
    const cell = screen.getByTestId("row-updated");
    expect(cell).toHaveTextContent("3h ago");
    expect(cell).not.toHaveTextContent("Jan 1");
  });

  it("reads a zone-less SQLite timestamp as UTC", () => {
    renderRow(item({ updated_at: "2026-12-04T09:00:00" }));
    expect(screen.getByTestId("row-updated")).toHaveTextContent("3h ago");
  });

  it("is empty, not a stale date, when there is no timestamp", () => {
    renderRow(item({ updated_at: "" }));
    expect(screen.getByTestId("row-updated")).toHaveTextContent("");
  });
});

describe("ItemRow tags (GRPH-2208)", () => {
  const LONG = ["product-strategy", "hosted-saas-tenant", "observability-pipeline", "maintenance-window"];

  it("drops tags that do not fit whole and counts them in a +N chip", () => {
    renderRow(item({ tags: LONG }));
    const cell = screen.getByTestId("row-tags");
    const shown = within(cell).queryAllByTestId("row-tag").map((t) => t.textContent);
    const more = within(cell).getByTestId("row-tag-more");
    // Every shown chip is a whole tag, in order, and the count covers the rest.
    expect(shown).toEqual(LONG.slice(0, shown.length));
    expect(more).toHaveTextContent(`+${LONG.length - shown.length}`);
    expect(shown.length).toBeLessThan(LONG.length);
    // Chips never wrap inside themselves.
    for (const chip of within(cell).getAllByText(/./)) expect(chip.className).toContain("whitespace-nowrap");
  });

  it("the shown chips and the +N chip fit the cell", () => {
    const { shown, hidden } = fitTags(LONG);
    const chip = (s: string) => Math.ceil(s.length * 6.2) + 14;
    const widths = [...shown.map(chip), ...(hidden ? [chip(`+${hidden}`)] : [])];
    const total = widths.reduce((a, w) => a + w, 0) + (widths.length - 1) * 6;
    expect(total).toBeLessThanOrEqual(TAGS_CELL_PX);
    expect(shown.length + hidden).toBe(LONG.length);
  });

  it("shows short tags whole with no +N chip", () => {
    renderRow(item({ tags: ["ui", "bug", "fleet"] }));
    expect(screen.getAllByTestId("row-tag").map((t) => t.textContent)).toEqual(["ui", "bug", "fleet"]);
    expect(screen.queryByTestId("row-tag-more")).toBeNull();
  });

  it("drops a single tag too wide for the cell instead of clipping it", () => {
    const huge = "x".repeat(40);
    expect(fitTags([huge])).toEqual({ shown: [], hidden: 1 });
  });
});

describe("ItemRow Agent Face and Ticket Status (GRPH-2942)", () => {
  it("draws the holder's Agent Face on a claimed row", () => {
    renderRow(
      item({
        status: "in_progress",
        claimed_by: "GRPH-A1",
        holder: { agent: "GRPH-A1", vendor: "anthropic", model: "opus" },
      }),
    );
    const faces = screen.getAllByTestId("agent-face");
    expect(faces).toHaveLength(1);
    expect(faces[0].getAttribute("data-family")).toBe("Anthropic");
    expect(faces[0].getAttribute("aria-label")).toContain("GRPH-A1");
  });

  it("draws no Agent Face on an unclaimed row", () => {
    renderRow(item({ claimed_by: null }));
    expect(screen.queryByTestId("agent-face")).toBeNull();
  });

  it("still draws a face for a holder that declared nothing", () => {
    renderRow(item({ status: "in_progress", claimed_by: "GRPH-A2" }));
    expect(screen.getAllByTestId("agent-face")).toHaveLength(1);
  });

  it("shows the row's Ticket Status with its word", () => {
    renderRow(item({ status: "review", claimed_by: "GRPH-A1" }));
    const status = screen.getByTestId("ticket-status");
    expect(status.getAttribute("data-state")).toBe("in_review");
    expect(status.textContent).toContain("in review");
  });

  it("a blocked row handed to a person reads blocked (needs you)", () => {
    // Held or not makes no difference: the server's question_state decides.
    renderRow(item({ status: "blocked", claimed_by: "GRPH-A1", question_state: "response_needed" }));
    const status = screen.getByTestId("ticket-status");
    expect(status.getAttribute("data-state")).toBe("blocked_needs_you");
    expect(status.textContent).toContain("blocked (needs you)");
  });

  it("a blocked row still being checked reads blocked (unstick on it), not needs you", () => {
    renderRow(item({ status: "blocked", claimed_by: null, question_state: "checking" }));
    const status = screen.getByTestId("ticket-status");
    expect(status.getAttribute("data-state")).toBe("blocked_unstick");
    expect(screen.queryByTestId("ticket-status-ring")).toBeNull();
  });

  it.each([
    ["unclaimed", null],
    ["claimed", "GRPH-A1"],
  ])("a plain blocked row (%s, no question) claims neither and says blocked", (_name, holder) => {
    renderRow(item({ status: "blocked", claimed_by: holder, question_state: null }));
    // Neither kit blocked state: a dependency or merge wait must not tell a person to act.
    expect(screen.queryByTestId("ticket-status")).toBeNull();
    expect(screen.queryByTestId("ticket-status-ring")).toBeNull();
    const plain = screen.getByTestId("row-blocked-plain");
    expect(plain.textContent).toBe("blocked");
    expect(plain.querySelector(".kit-pulse")).toBeNull();
  });

  it("every status but a plain block renders exactly one kit Ticket Status", () => {
    for (const status of ["backlog", "next", "in_progress", "review", "done"] as const) {
      const { unmount } = renderRow(item({ status }));
      expect(screen.getAllByTestId("ticket-status"), status).toHaveLength(1);
      expect(screen.queryByTestId("row-blocked-plain"), status).toBeNull();
      unmount();
    }
  });
});
