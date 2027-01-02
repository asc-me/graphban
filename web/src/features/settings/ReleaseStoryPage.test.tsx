import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import type { PictureTemplate, StoryCard, StoryGroup } from "@/lib/types";
import { ReleaseStoryPage, ReleaseStoryRoute, ticketHref } from "./ReleaseStoryPage";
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

function show(resp: unknown, hosted = false) {
  vi.spyOn(api, "releaseStory").mockResolvedValue(resp as never);
  vi.spyOn(api, "config").mockResolvedValue({ hosted_mode: hosted, signup_mode: "closed" } as never);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter>
      <ReleaseStoryPage tag="v" notesView={<p>grouped notes</p>} />
    </MemoryRouter>
  </QueryClientProvider>);
}

it.each(TEMPLATES)("renders the %s picture with a text description holding its values", (template) => {
  const picture = { template, values: { before: 12, after: 3, steps: ["open", "click"],
    allowed: ["open"], items: ["click"], outline: ["click"] } };
  render(<ReleaseStoryPicture picture={picture} />);
  const text = screen.getByTestId("story-picture-text").textContent ?? "";
  expect(text).toBe(describePicture(picture));
  for (const v of ["12", "3", "open", "click"]) expect(text).toContain(v);
});

it("renders one card", async () => {
  show({ state: "present", tag: "v", linked: false, story: story([card(1, { large: true })]) });
  expect(await screen.findByTestId("story-headline")).toHaveTextContent("1 ticket.");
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

it("links a held ticket to triage on self-host, and under /p/:tag when hosted", async () => {
  expect(ticketHref("GRPH-1", false)).toBe("/triage?item=GRPH-1");
  expect(ticketHref("GRPH-1", true)).toBe("/p/GRPH/triage?item=GRPH-1");
  show({ state: "present", tag: "v", linked: true, story: story([card(1, { large: true })]) }, false);
  const link = await screen.findByRole("link", { name: "GRPH-1" });
  expect(link).toHaveAttribute("href", "/triage?item=GRPH-1");
});

it("hosted ticket links use /p/:tag/triage", async () => {
  show({ state: "present", tag: "v", linked: true, story: story([card(1, { large: true })]) }, true);
  const link = await screen.findByRole("link", { name: "GRPH-1" });
  expect(link).toHaveAttribute("href", "/p/GRPH/triage?item=GRPH-1");
});

it("opens with the ticket count, a sentence and one dot per ticket, marking sent-back ones", async () => {
  const cards = [card(1, { send_backs: 2 }), card(2, { send_backs: 0 }), card(3, { send_backs: 0 })];
  const payload = story(cards);
  payload.totals.tickets = 99;
  show({ state: "present", tag: "v", linked: false, story: payload });
  expect(await screen.findByTestId("story-headline")).toHaveTextContent("3 tickets.");
  expect(screen.getByTestId("story-headline")).not.toHaveTextContent("99");
  expect(screen.getByTestId("story-totals")).toHaveTextContent("1 of 3 sent back by review");
  const dots = screen.getByTestId("story-dots");
  expect(dots.querySelectorAll("[data-dot]")).toHaveLength(3);
  const sent = dots.querySelector('[data-dot="sent-back"]');
  const clean = dots.querySelector('[data-dot="clean"]');
  expect(dots.querySelectorAll('[data-dot="sent-back"]')).toHaveLength(1);
  expect(sent?.className).toContain("bg-accent");
  expect(sent?.className).not.toContain("bg-danger");
  expect(clean?.className).toContain("border-control");
  expect(clean?.className).not.toContain("bg-accent");
  expect(dots).toHaveAttribute("aria-label", expect.stringContaining("3 tickets, 1 sent back"));
  const caption = screen.getByTestId("story-dots-caption");
  expect(caption).toHaveTextContent("1 sent back, then fixed");
  expect(caption).toHaveTextContent("2 not sent back");
});

it("says none were sent back when no ticket was", async () => {
  show({ state: "present", tag: "v", linked: false, story: story([card(1, { send_backs: 0 }), card(2, { send_backs: 0 })]) });
  expect(await screen.findByTestId("story-totals")).toHaveTextContent("None sent back by review.");
  expect(screen.getByTestId("story-dots").querySelectorAll('[data-dot="sent-back"]')).toHaveLength(0);
  expect(screen.getByTestId("story-dots-caption")).toHaveTextContent("0 sent back, then fixed");
  expect(screen.getByTestId("story-dots-caption")).toHaveTextContent("2 not sent back");
});

it("a card whose picture cannot be drawn shows without a picture", async () => {
  show({ state: "present", tag: "v", linked: false, story: story([
    card(1, { picture: { template: "steps", values: {} } })]) });
  await screen.findByTestId("story-card");
  expect(screen.queryByTestId("story-picture")).toBeNull();
});

it("never shows another release's notes for an older release", () => {
  vi.spyOn(api, "releaseStory").mockResolvedValue({ state: "none", tag: "v0" } as never);
  vi.spyOn(api, "config").mockResolvedValue({ hosted_mode: false, signup_mode: "closed" } as never);
  vi.spyOn(api, "updateCheck").mockResolvedValue({ notes: {
    running: { tag: "v2", state: "present", body: "RUNNING NOTES" },
    latest: { tag: "v3", state: "present", body: "LATEST NOTES" } } } as never);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter><ReleaseStoryRoute tag="v0" /></MemoryRouter>
  </QueryClientProvider>);
  return waitFor(() => {
    const page = screen.getByTestId("release-page");
    expect(page).toHaveTextContent("not loaded");
    expect(page.textContent).not.toContain("RUNNING NOTES");
    expect(page.textContent).not.toContain("LATEST NOTES");
  });
});

it("titles the page, colours Better blue and offers plain notes as a button", async () => {
  show({ state: "present", tag: "v", linked: false, story: story([card(1, { group: "Better" })]) });
  expect(await screen.findByTestId("story-title")).toHaveTextContent("What’s new in v");
  expect(screen.getByText("Better", { selector: "span" }).className).toContain("text-op-accent");
  expect(screen.getByRole("button", { name: "Plain text notes" })).toBeTruthy();
});

it("opens a card into a sheet with its facts and returns focus on close", async () => {
  show({ state: "present", tag: "v", linked: true,
    story: story([card(7, { prd: "GRPH-P1", model: "sonnet", send_backs: 0, how_it_helps: "saves time" })]) });
  const opener = await screen.findByRole("button", { name: "Card 7" });
  opener.focus();
  await userEvent.click(opener);
  const sheet = await screen.findByRole("dialog");
  expect(sheet).toHaveTextContent("saves time");
  expect(sheet).toHaveTextContent("GRPH-P1");
  expect(sheet).toHaveTextContent("sonnet");
  expect(sheet).toHaveTextContent("Passed review the first time");
  expect(sheet.querySelector("a")?.getAttribute("href")).toBe("/triage?item=GRPH-7");
  await userEvent.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  await waitFor(() => expect(document.activeElement).toBe(opener));
  await userEvent.click(opener);
  await userEvent.click(await screen.findByRole("button", { name: "Close" }));
  await waitFor(() => expect(document.activeElement).toBe(opener));
});

it("shows the ticket id as text on a server that does not hold it", async () => {
  show({ state: "present", tag: "v", linked: false, story: story([card(8)]) });
  await userEvent.click(await screen.findByRole("button", { name: "Card 8" }));
  expect((await screen.findByRole("dialog")).querySelector("a")).toBeNull();
});

function showTry(cards: StoryCard[], running: string, role = "admin") {
  vi.spyOn(api, "updateCheck").mockResolvedValue({ state: "current", running: { version: running, git_sha: "x" },
    latest: null } as never);
  vi.spyOn(api, "me").mockResolvedValue({ id: "u1" } as never);
  show({ state: "present", tag: "v", linked: false, story: { ...story(cards), release: "2027.01.2" } });
  void role;
}

it("shows How it helps on every card and opens it", async () => {
  showTry([card(1, { large: true })], "2027.01.2");
  await userEvent.click(await screen.findByTestId("how-it-helps"));
  expect(await screen.findByTestId("story-sheet")).toBeInTheDocument();
});

it("Try it out: absent before the release, present on it, nothing without a place", async () => {
  showTry([card(1, { try_it: "page:tracker" }), card(2)], "2027.01.1");
  expect(await screen.findByTestId("try-it-later")).toHaveTextContent("Available after installing");
  expect(screen.queryByTestId("try-it")).toBeNull();
  cleanup();
  showTry([card(1, { try_it: "page:tracker" }), card(2)], "2027.01.2");
  expect(await screen.findByTestId("try-it")).toHaveAttribute("href", "/tracker");
  expect(screen.queryAllByTestId("try-it")).toHaveLength(1);
});

it("an opened card says who measured it, only when the file holds it", async () => {
  const picture = { template: "before_after_bars" as const, values: { before: 3, after: 1, measured_by: "Sam", measured_on: "50 tickets" } };
  showTry([card(1, { picture })], "2027.01.2");
  await userEvent.click(await screen.findByTestId("how-it-helps"));
  expect(await screen.findByTestId("story-measured")).toHaveTextContent("Measured by Sam on 50 tickets.");
});
