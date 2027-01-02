/** Settings → Updates → a release as a page (GRPH-3767): totals, large cards, smaller cards,
 * then the work under the hood. A release with no story shows today's grouped notes. */
import * as React from "react";

import { useReleaseStory } from "@/lib/queries";
import type { StoryCard, StoryGroup } from "@/lib/types";
import { ReleaseStoryPicture } from "./ReleaseStoryPicture";

const GROUPS: StoryGroup[] = ["New", "Better", "Fixed", "Under the hood"];

function Ticket({ id, linked }: { id: string; linked: boolean }) {
  // Other servers do not hold these tickets: the id stays text.
  return linked
    ? <a className="font-mono text-accent underline" href={`/items/${encodeURIComponent(id)}`}>{id}</a>
    : <span className="font-mono">{id}</span>;
}

export function StoryCardView({ card, linked, open }: { card: StoryCard; linked: boolean; open?: boolean }) {
  const hood = card.group === "Under the hood";
  return (
    <details open={open} data-testid="story-card" data-large={card.large ? "1" : "0"}
      className="rounded-[10px] border border-line-2 bg-surface p-3.5">
      <summary className="cursor-pointer select-none text-[13px] text-fg">
        <span className="mr-2 font-mono text-[10px] uppercase text-faint">{card.group}</span>
        {card.title}
      </summary>
      <div className="mt-2 space-y-2 text-[13px] leading-relaxed text-fg-2">
        {!hood && card.picture ? <ReleaseStoryPicture picture={card.picture} /> : null}
        {card.what_changed ? <p><b>What changed.</b> {card.what_changed}</p> : null}
        {card.how_it_helps ? <p><b>How it helps.</b> {card.how_it_helps}</p> : null}
        <p className="font-mono text-[11px] text-faint">
          <Ticket id={card.ticket} linked={linked} />
          {card.prd ? <> · {card.prd}</> : null}
          {card.model ? <> · built by {card.model}</> : null}
          {` · sent back ${card.send_backs} ${card.send_backs === 1 ? "time" : "times"}`}
        </p>
      </div>
    </details>
  );
}

export function ReleaseStoryPage({ tag, notesView }: { tag: string; notesView: React.ReactNode }) {
  const q = useReleaseStory(tag);
  const [show, setShow] = React.useState<StoryGroup | "All">("All");
  const [plain, setPlain] = React.useState(false);
  const data = q.data;
  const story = data?.state === "present" ? data.story : null;
  const notesBlock = notesView;
  if (!story || data?.state !== "present") return <div data-testid="story-none">{notesBlock}</div>;
  const linked = data.linked;
  const cards = story.cards.filter((c) => show === "All" || c.group === show);
  const large = cards.filter((c) => c.large && c.group !== "Under the hood");
  const small = cards.filter((c) => !c.large && c.group !== "Under the hood");
  const hood = cards.filter((c) => c.group === "Under the hood");
  return (
    <section aria-label={`Release ${story.release}`} data-testid="story-page" className="space-y-3">
      <p data-testid="story-totals" className="font-mono text-[12px] text-fg">
        {story.totals.tickets} {story.totals.tickets === 1 ? "ticket" : "tickets"}
        {GROUPS.map((g) => ` · ${story.totals.by_group[g] ?? 0} ${g}`).join("")}
      </p>
      <div role="group" aria-label="Show" className="flex flex-wrap gap-1.5">
        {(["All", ...GROUPS] as const).map((g) => (
          <button key={g} type="button" aria-pressed={show === g} onClick={() => setShow(g)}
            className={`rounded-full border px-2.5 py-1 text-[11px] ${show === g ? "border-fg text-fg" : "border-line-2 text-faint"}`}>
            {g}
          </button>
        ))}
      </div>
      {large.length ? (
        <div data-testid="story-large" className="grid gap-2 sm:grid-cols-2">
          {large.map((c) => <StoryCardView key={c.ticket} card={c} linked={linked} open />)}
        </div>
      ) : null}
      {small.length ? (
        <div data-testid="story-small" className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {small.map((c) => <StoryCardView key={c.ticket} card={c} linked={linked} />)}
        </div>
      ) : null}
      {hood.length ? (
        <ul data-testid="story-hood" aria-label="Under the hood" className="space-y-1 text-[12px] text-fg-2">
          {hood.map((c) => (
            <li key={c.ticket}><Ticket id={c.ticket} linked={linked} /> {c.title}</li>
          ))}
        </ul>
      ) : null}
      <button type="button" className="text-[12px] text-accent underline" aria-expanded={plain}
        onClick={() => setPlain((v) => !v)}>
        {plain ? "Hide plain text notes" : "Plain text notes"}
      </button>
      {plain ? <div data-testid="story-plain">{notesBlock}</div> : null}
    </section>
  );
}
