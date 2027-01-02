/** Settings → Updates opens a release as a page (GRPH-3767): totals, large cards, smaller
 * cards, then the work under the hood. A release with no story shows today's grouped notes. */
import * as React from "react";
import { Link } from "react-router-dom";

import { useConfig, useReleaseStory, useUpdateCheck } from "@/lib/queries";
import { projectPath, settingsPath } from "@/lib/routes";
import type { ReleaseNotes, StoryCard, StoryGroup } from "@/lib/types";
import { NotesBody } from "./UpdatesPanel";
import { ReleaseStoryPicture, pictureUsable } from "./ReleaseStoryPicture";

const GROUPS: StoryGroup[] = ["New", "Better", "Fixed", "Under the hood"];

/** The app's real ticket URL: `/triage?item=` on self-host, `/p/:tag/triage?item=` when hosted. */
export function ticketHref(id: string, hosted: boolean): string {
  const tag = id.split("-")[0] ?? "";
  const q = `item=${encodeURIComponent(id)}`;
  if (hosted && tag) return `${projectPath(tag, "triage")}?${q}`;
  return `/triage?${q}`;
}

function Ticket({ id, linked, hosted }: { id: string; linked: boolean; hosted: boolean }) {
  // Other servers do not hold these tickets: the id stays text.
  return linked
    ? <Link className="font-mono text-accent underline" to={ticketHref(id, hosted)}>{id}</Link>
    : <span className="font-mono">{id}</span>;
}

function groupTone(group: StoryGroup): string {
  if (group === "New") return "text-accent";
  if (group === "Better") return "text-fg";
  return "text-danger";
}

export function StoryCardView({ card, linked, hosted, wide }: {
  card: StoryCard; linked: boolean; hosted: boolean; wide?: boolean;
}) {
  return (
    <article data-testid="story-card" data-large={card.large ? "1" : "0"}
      className={`flex min-w-0 overflow-hidden rounded-[12px] border border-line bg-surface ${
        wide ? "flex-col sm:flex-row sm:items-stretch" : "flex-col"}`}>
      {pictureUsable(card.picture) && card.picture ? (
        <div className={`flex min-h-0 min-w-0 flex-1 items-stretch bg-bg p-3 ${wide ? "sm:w-1/2" : "w-full"}`}>
          <ReleaseStoryPicture picture={card.picture} />
        </div>
      ) : null}
      <div className={`flex min-w-0 flex-1 flex-col gap-1.5 px-4 py-3 ${wide ? "sm:justify-center sm:py-6" : ""}`}>
        <span className={`font-mono text-small ${groupTone(card.group)}`}>{card.group}</span>
        <h3 className={`font-semibold tracking-tight text-fg ${card.large ? "text-title" : "text-lead"}`}>
          {card.title}
        </h3>
        {card.what_changed ? <p className="text-body leading-relaxed text-muted-2">{card.what_changed}</p> : null}
        <p className="mt-auto pt-2 font-mono text-small text-faint">
          <Ticket id={card.ticket} linked={linked} hosted={hosted} />
        </p>
      </div>
    </article>
  );
}

export function ReleaseStoryPage({ tag, notesView }: { tag: string; notesView: React.ReactNode }) {
  const q = useReleaseStory(tag);
  const hosted = useConfig().data?.hosted_mode ?? false;
  const [show, setShow] = React.useState<StoryGroup | "All">("All");
  const [plain, setPlain] = React.useState(false);
  const data = q.data;
  const story = data?.state === "present" ? data.story : null;
  const notesBlock = notesView;
  if (!story || data?.state !== "present") return <div data-testid="story-none">{notesBlock}</div>;
  const linked = data.linked;
  const tickets = story.cards.length;
  const sentBack = story.cards.filter((c) => c.send_backs > 0).length;
  const notSentBack = tickets - sentBack;
  const sentence = sentBack
    ? `${sentBack} of ${tickets} sent back by review at least once.`
    : "None sent back by review.";
  const dotsText = `${tickets} tickets, ${sentBack} sent back by review. ${sentence}`;
  const cards = story.cards.filter((c) => show === "All" || c.group === show);
  const large = cards.filter((c) => c.large && c.group !== "Under the hood");
  const small = cards.filter((c) => !c.large && c.group !== "Under the hood");
  const hood = cards.filter((c) => c.group === "Under the hood");
  return (
    <section aria-label={`Release ${story.release}`} data-testid="story-page"
      className="mx-auto w-full max-w-[1120px] space-y-5 overflow-x-hidden">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 data-testid="story-headline" className="text-[56px] font-semibold leading-none tracking-tight">
            {tickets} {tickets === 1 ? "ticket" : "tickets"}.
          </h1>
          <p data-testid="story-totals" className="mt-2 text-body text-muted-2">
            {story.release}: {sentence}
          </p>
          <div data-testid="story-dots" role="img" aria-label={dotsText}
            className="mt-3 flex max-w-[640px] flex-wrap gap-1">
            {story.cards.map((c) => (
              <span key={c.ticket} data-dot={c.send_backs > 0 ? "sent-back" : "clean"}
                className={`h-2.5 w-2.5 rounded-full ${c.send_backs > 0
                  ? "bg-accent"
                  : "border-2 border-control bg-transparent"}`} />
            ))}
          </div>
          <p data-testid="story-dots-caption" className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-small">
            <span><b className="font-semibold text-accent">{sentBack}</b> sent back, then fixed</span>
            <span className="text-muted-2"><b className="font-semibold text-fg">{notSentBack}</b> not sent back</span>
          </p>
        </div>
        <button type="button" className="text-small text-accent underline" aria-expanded={plain}
          onClick={() => setPlain((v) => !v)}>
          {plain ? "Hide plain text notes" : "Plain text notes"}
        </button>
      </header>
      <div role="group" aria-label="Show" className="flex flex-wrap gap-1.5">
        {(["All", ...GROUPS] as const).map((g) => (
          <button key={g} type="button" aria-pressed={show === g} onClick={() => setShow(g)}
            className={`rounded-full border px-2.5 py-1 text-small ${show === g ? "border-fg text-fg" : "border-control text-faint"}`}>
            {g === "All" ? "Everything" : g}
          </button>
        ))}
      </div>
      {large.length ? (
        <div data-testid="story-large" className="grid grid-cols-1 gap-3.5 sm:grid-cols-2">
          {large.map((c, i) => (
            <div key={c.ticket} className={i === 0 ? "sm:col-span-2" : ""}>
              <StoryCardView card={c} linked={linked} hosted={hosted} wide={i === 0} />
            </div>
          ))}
        </div>
      ) : null}
      {small.length ? (
        <div data-testid="story-small" className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 lg:grid-cols-3">
          {small.map((c) => <StoryCardView key={c.ticket} card={c} linked={linked} hosted={hosted} />)}
        </div>
      ) : null}
      {hood.length ? (
        <section className="pt-2">
          <h2 className="text-lead font-semibold">Under the hood</h2>
          <ul data-testid="story-hood" aria-label="Under the hood" className="mt-2 divide-y divide-line text-small text-fg-2">
            {hood.map((c) => (
              <li key={c.ticket} className="flex min-w-0 flex-wrap items-baseline gap-x-3 py-2">
                <Ticket id={c.ticket} linked={linked} hosted={hosted} />
                <span className="min-w-0 flex-1">{c.title}</span>
                {c.prd ? <span className="text-faint">{c.prd}</span> : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      {plain ? <div data-testid="story-plain">{notesBlock}</div> : null}
    </section>
  );
}

function notesFor(tag: string, running?: ReleaseNotes | null, latest?: ReleaseNotes | null): React.ReactNode {
  // Only this release's own notes; another release's are never shown in its place.
  const notes = [latest, running].find((n) => n && n.tag === tag);
  if (!notes) return <p>Notes for this release are not loaded.</p>;
  if (notes.state === "unknown") return <p>Could not load notes for this release.</p>;
  if (notes.state === "empty") return <p>No notes on this release.</p>;
  return <NotesBody body={notes.body} />;
}

/** `/settings/deployment/updates/:tag` — the release as its own page, not a fold-out. */
export function ReleaseStoryRoute({ tag }: { tag: string }) {
  const check = useUpdateCheck();
  const notes = check.data?.notes;
  return (
    <div data-testid="release-page" className="space-y-4 p-1">
      <Link to={settingsPath("deployment/updates")} className="text-small text-accent underline">
        Updates
      </Link>
      <ReleaseStoryPage tag={tag} notesView={notesFor(tag, notes?.running, notes?.latest)} />
    </div>
  );
}
