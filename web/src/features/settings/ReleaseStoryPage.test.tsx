import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import type { PictureTemplate, StoryCard, StoryGroup } from "@/lib/types";
import { ReleaseStoryPage } from "./ReleaseStoryPage";
import { ReleaseStoryPicture, describePicture } from "./ReleaseStoryPicture";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const TEMPLATES: PictureTemplate[] = ["before_after_bars", "before_after_screens", "steps",
  "allowed_refused", "list_with_states", "page_outline"];

function card(i: number, over: Partial<StoryCard> = {}): StoryCard {
  return { ticket: `GRPH-${i}`, group: "New", title: `Card ${i}`, what_changed: "x", how_it_helps: "y",
    prd: null, model: "sonnet", send_backs: 1, large: false, order: i, picture: null, try_it: null,
    sources: [], ...over };
}

function story(cards: StoryCard[]) {
  const by_group = { New: 0, Better: 0, Fixed: 0, "Under the hood": 0 } as Record<StoryGroup, number>;
  cards.forEach((c) => { by_group[c.group] += 1; });
  return { format_version: 1, release: "v", totals: { tickets: cards.length, by_group }, cards };
}

function show(resp: unknown) {
  vi.spyOn(api, "releaseStory").mockResolvedValue(resp as never);
  render(<QueryClientProvider client={new QueryClient()}>
    <ReleaseStoryPage tag="v" notesView={<p>grouped notes</p>} />
  </QueryClientProvider>);
}

it.each(TEMPLATES)("renders the %s picture with a text description holding its values", (template) => {
  const picture = { template, values: { before: 12, after: 3, steps: ["open", "click"] } };
  render(<ReleaseStoryPicture picture={picture} />);
  const text = screen.getByTestId("story-picture-text").textContent ?? "";
  expect(text).toBe(describePicture(picture));
  for (const v of ["12", "3", "open", "click"]) expect(text).toContain(v);
});

it("renders one card", async () => {
  show({ state: "present", tag: "v", linked: false, story: story([card(1, { large: true })]) });
  expect(await screen.findByTestId("story-totals")).toHaveTextContent("1 ticket");
  expect(screen.getAllByTestId("story-card")).toHaveLength(1);
});

it("renders 150 cards, with a ticket as text when the server does not hold it", async () => {
  const cards = Array.from({ length: 150 }, (_, i) => card(i, { group: i % 2 ? "Fixed" : "Better" }));
  show({ state: "present", tag: "v", linked: false, story: story(cards) });
  expect(await screen.findAllByTestId("story-card")).toHaveLength(150);
  expect(screen.queryAllByRole("link")).toHaveLength(0);
});

it("renders a story with no large cards, and one with only plain cards", async () => {
  show({ state: "present", tag: "v", linked: true, story: story([card(1), card(2, { group: "Under the hood" })]) });
  expect(await screen.findByTestId("story-small")).toBeTruthy();
  expect(screen.queryByTestId("story-large")).toBeNull();
  expect(screen.getByTestId("story-hood")).toHaveTextContent("GRPH-2");
});

it("filters by group", async () => {
  show({ state: "present", tag: "v", linked: true,
    story: story([card(1), card(2, { group: "Fixed" })]) });
  await screen.findByTestId("story-page");
  await userEvent.click(screen.getByRole("button", { name: "Fixed" }));
  expect(screen.getAllByTestId("story-card")).toHaveLength(1);
});

it("a release with no story shows today's notes", async () => {
  show({ state: "none", tag: "v" });
  await waitFor(() => expect(screen.getByTestId("story-none")).toHaveTextContent("grouped notes"));
});
