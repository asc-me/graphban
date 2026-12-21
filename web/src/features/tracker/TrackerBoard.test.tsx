import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ItemListHeader, ItemRow } from "@/features/tracker/ItemRow";
import { TrackerBoard } from "@/features/tracker/TrackerBoard";
import type { ColumnPrefsApi } from "@/features/tracker/columnPrefs";
import type { Item } from "@/lib/types";
import trackerSrc from "./TrackerView.tsx?raw";

/** A 70-character unbroken token, the shape that ran across the next column (GRPH-2141). */
const LONG_TOKEN = "test_the_loop_spawns_beside_a_live_child_for_a_free_cluster_and_waits1";

const item = (over: Partial<Item> = {}): Item => ({
  id: "GRPH-1926",
  project_id: "core",
  title: `Fix ${LONG_TOKEN}`,
  status: "in_progress",
  tags: ["fleet"],
  touchpoints: [],
  effort: 8,
  sort_order: 0,
  blocker: "",
  date: "Dec 4",
  reporter: { name: "Alex Cain", handle: "alex", avatar: "#a78bfa" },
  pr: null,
  github_url: "",
  assignee: "",
  claimed_by: null,
  prd_id: null,
  prd_section: "",
  fidelity: "low",
  reach: "repo",
  created_at: "",
  updated_at: "",
  done_at: null,
  ...over,
});

const columns: ColumnPrefsApi = {
  modeOf: () => "show",
  setMode: () => {},
  reset: () => {},
  hidden: 0,
  collapsed: 0,
};

function renderBoard(items: Item[]) {
  return render(
    <TrackerBoard items={items} selectedId={null} onSelect={() => {}} onStatus={() => {}} columns={columns} />,
  );
}

const noop = () => {};
const drag = { onDragStart: noop, onDragEnter: noop, onDragEnd: noop, onDragOver: noop };

describe("tracker card (GRPH-2141)", () => {
  it("wraps a 70-character unbroken token inside the card", () => {
    expect(LONG_TOKEN).toHaveLength(70);
    renderBoard([item()]);
    const card = screen.getByTestId("card-GRPH-1926");
    const title = within(card).getByTestId("card-title");
    expect(title).toHaveTextContent(LONG_TOKEN);
    expect(title.className).toContain("[overflow-wrap:anywhere]");
  });

  it("labels the reporter avatar so it never reads as the owner", () => {
    renderBoard([item()]);
    const card = screen.getByTestId("card-GRPH-1926");
    expect(within(card).getByText("unassigned")).toBeInTheDocument();
    const avatar = within(card).getByRole("img", { name: "Reported by Alex Cain" });
    expect(avatar).toHaveAttribute("aria-label", "Reported by Alex Cain");
    expect(avatar).toHaveAttribute("title", "Reported by Alex Cain");
  });

  it("reads the effort chip as points, as the drawer does", () => {
    renderBoard([item()]);
    const card = screen.getByTestId("card-GRPH-1926");
    expect(within(card).getByText("8 pts")).toBeInTheDocument();
  });
});

const backport = (over: Partial<NonNullable<Item["backport"]>> = {}): NonNullable<Item["backport"]> => ({
  target: "stable",
  state: "marked",
  on_stable: false,
  pr: "",
  main_commit: "",
  stable_commit: "",
  branch: "",
  needs_signoff: false,
  ...over,
});

describe("backport chip (GRPH-2622)", () => {
  it("says the fix is not on stable when it is only marked", () => {
    renderBoard([item({ backport: backport() })]);
    expect(screen.getByTestId("backport-state")).toHaveTextContent("not on stable");
  });

  it("says the fix is on stable only when that state is set", () => {
    renderBoard([item({ backport: backport({ state: "on_stable", on_stable: true }) })]);
    expect(screen.getByTestId("backport-state")).toHaveTextContent("on stable");
  });

  it("names a cherry-pick conflict", () => {
    renderBoard([item({ backport: backport({ state: "conflict", needs_signoff: true }) })]);
    expect(screen.getByTestId("backport-state")).toHaveTextContent("backport conflict");
  });

  it("draws no chip when the item is not a backport", () => {
    renderBoard([item()]);
    expect(screen.queryByTestId("backport-state")).not.toBeInTheDocument();
  });
});

describe("tracker list (GRPH-2141)", () => {
  function renderList() {
    return render(
      <div>
        <ItemListHeader />
        <ItemRow
          item={item()}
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
        />
      </div>,
    );
  }

  it("renders a header row naming every column", () => {
    renderList();
    const header = screen.getByTestId("item-list-header");
    expect(header).toHaveAttribute("role", "row");
    const names = within(header)
      .getAllByRole("columnheader")
      .map((c) => c.textContent);
    expect(names).toEqual(["Status", "Key", "Title", "Tags", "Effort", "Owner", "Updated", "Reporter"]);
  });

  it("labels the row's reporter avatar and effort the same way as the card", () => {
    renderList();
    expect(screen.getByRole("img", { name: "Reported by Alex Cain" })).toBeInTheDocument();
    expect(screen.getByText("8 pts")).toBeInTheDocument();
  });

  it("the List view mounts the header above its rows", () => {
    expect(trackerSrc).toMatch(/<ItemListHeader \/>\s*\{visible\.map/);
  });
});
