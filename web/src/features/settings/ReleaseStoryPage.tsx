/** Settings → Updates opens a release as a page (GRPH-3767): totals, large cards, smaller
 * cards, then the work under the hood. A release with no story shows today's grouped notes. */
import * as React from "react";
import { Link } from "react-router-dom";

import { useOptionalProjectId } from "@/features/ProjectContext";
import { useConfig, useMe, useMembers, useProjects, useReleaseStory, useUpdateCheck } from "@/lib/queries";
import { projectPath, settingsPath } from "@/lib/routes";
import type { ReleaseNotes, StoryCard, StoryGroup } from "@/lib/types";
import { NotesBody } from "./UpdatesPanel";
import { ReleaseStoryPicture, pictureUsable } from "./ReleaseStoryPicture";
import { tryItState, type TryIt } from "./tryItOut";

/** What "Try it out" needs to know about the reader and this server. */
interface TryCtx { release: string; running: string | null; role: string | null; hosted: boolean; projectTag: string | null }

function useTryCtx(release: string): TryCtx {
  const running = useUpdateCheck().data?.running?.version ?? null;
  const hosted = useConfig().data?.hosted_mode ?? false;
  const projectId = useOptionalProjectId();
  const { data: me } = useMe();
  const { data: members } = useMembers(projectId);
  const projects = useProjects().data;
  const role = me && members ? members.find((m) => m.user.id === me.id)?.role ?? null : null;
  const projectTag = projects?.find((p) => p.id === projectId)?.tag ?? null;
  return { release, running, role, hosted, projectTag };
}

/** The button, or what stands in its place. Nothing when the card has nothing to open. */
export function TryItButton({ card, ctx }: { card: StoryCard; ctx: TryCtx }) {
  const st: TryIt = tryItState({ tryIt: card.try_it, ...ctx });
  if (st.kind === "none") return null;
  if (st.kind === "later") return <span data-testid="try-it-later" className="text-small text-faint">Available after installing</span>;
  if (st.kind === "blocked") return <span data-testid="try-it-blocked" className="text-small text-muted-2">{st.reason}</span>;
  if (st.kind === "command") {
    return (
      <span data-testid="try-it-command" className="flex flex-wrap items-center gap-2 text-small">
        <code className="rounded bg-bg px-1.5 py-0.5 font-mono">{st.text}</code>
        <button type="button" className="min-h-[44px] rounded-md border border-control px-3"
          onClick={() => { void navigator.clipboard?.writeText(st.text); }}>Copy</button>
      </span>
    );
  }
  return (
    <Link data-testid="try-it" to={st.to}
      className="inline-flex min-h-[44px] items-center rounded-md border border-control px-3 text-small text-fg hover:border-fg">
      Try it out
    </Link>
  );
}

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
  if (group === "Better") return "text-op-accent";
  return "text-danger";
}

export function StoryCardView({ card, linked, hosted, wide, onOpen, tryCtx }: {
  card: StoryCard; linked: boolean; hosted: boolean; wide?: boolean; tryCtx?: TryCtx;
  onOpen?: (card: StoryCard, trigger: HTMLElement) => void;
}) {
  return (
    <article data-testid="story-card" data-large={card.large ? "1" : "0"}
      className={`flex min-w-0 overflow-hidden rounded-[12px] border border-line bg-surface ${
        wide ? "flex-col sm:flex-row sm:items-stretch" : "flex-col"}`}>
      {pictureUsable(card.picture) && card.picture ? (
        <div className={`flex min-h-0 min-w-0 flex-1 items-stretch bg-bg p-3 ${wide ? "sm:w-1/2" : "w-full"}`}>
          <ReleaseStoryPicture picture={card.picture} better={card.group === "Better"} />
        </div>
      ) : null}
      <div className={`flex min-w-0 flex-1 flex-col gap-1.5 px-4 py-3 ${wide ? "sm:justify-center sm:py-6" : ""}`}>
        <span className={`font-mono text-small ${groupTone(card.group)}`}>{card.group}</span>
        <h3 className={`font-semibold tracking-tight text-fg ${card.large ? "text-title" : "text-lead"}`}>
          {onOpen ? (
            <button type="button" aria-haspopup="dialog" className="text-left"
              onClick={(e) => onOpen(card, e.currentTarget)}>{card.title}</button>
          ) : card.title}
        </h3>
        {card.what_changed ? <p className="text-body leading-relaxed text-muted-2">{card.what_changed}</p> : null}
        <div className="mt-auto flex flex-wrap items-center gap-x-3 gap-y-1 pt-2">
          <span className="font-mono text-small text-faint"><Ticket id={card.ticket} linked={linked} hosted={hosted} /></span>
          {onOpen ? (
            <button type="button" aria-haspopup="dialog" data-testid="how-it-helps"
              className="text-small text-accent underline"
              onClick={(e) => onOpen(card, e.currentTarget)}>How it helps</button>
          ) : null}
          {tryCtx ? <TryItButton card={card} ctx={tryCtx} /> : null}
        </div>
      </div>
    </article>
  );
}

/** Who measured it and on what, only when the story file holds it (`measured_by`, `measured_on`). */
function measuredLine(card: StoryCard): string | null {
  const v = card.picture?.values ?? {};
  const by = typeof v.measured_by === "string" ? v.measured_by.trim() : "";
  const on = typeof v.measured_on === "string" ? v.measured_on.trim() : "";
  if (!by && !on) return null;
  return `Measured${by ? ` by ${by}` : ""}${on ? ` on ${on}` : ""}.`;
}

const REVIEW_TEXT = (n: number) =>
  n === 0 ? "Passed review the first time" : `Sent back by review ${n} ${n === 1 ? "time" : "times"}, then fixed`;

/** An opened card (GRPH-3768): a sheet with the picture, what changed, how it helps, its PRD,
 * the model that built it and how review went. Closing returns focus to the opener. */
export function StorySheet({ card, linked, hosted, onClose, tryCtx }: {
  card: StoryCard; linked: boolean; hosted: boolean; onClose: () => void; tryCtx?: TryCtx;
}) {
  const closeRef = React.useRef<HTMLButtonElement>(null);
  const sheetRef = React.useRef<HTMLDivElement>(null);
  React.useEffect(() => { closeRef.current?.focus(); }, []);
  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") { e.stopPropagation(); onClose(); return; }
    if (e.key !== "Tab") return;
    const els = sheetRef.current?.querySelectorAll<HTMLElement>("button, a[href]");
    if (!els?.length) return;
    const first = els[0]!;
    const last = els[els.length - 1]!;
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  };
  return (
    <div data-testid="story-sheet-shade" className="fixed inset-0 z-50 flex justify-end bg-black/70"
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div ref={sheetRef} role="dialog" aria-modal="true" aria-label={card.title} data-testid="story-sheet"
        onKeyDown={onKey}
        className="flex h-full w-full max-w-[560px] flex-col gap-5 overflow-y-auto border-l border-line bg-surface px-4 py-5 sm:px-6">
        <div className="flex items-center justify-between gap-3">
          <span className={`font-mono text-small ${groupTone(card.group)}`}>{card.group}</span>
          <button ref={closeRef} type="button" onClick={onClose}
            className="min-h-[44px] rounded-md border border-control px-3 text-small">Close</button>
        </div>
        {pictureUsable(card.picture) && card.picture ? (
          <ReleaseStoryPicture picture={card.picture} better={card.group === "Better"} />
        ) : null}
        <h2 className="text-title font-semibold tracking-tight text-fg">{card.title}</h2>
        {card.what_changed ? (
          <div><h3 className="text-small font-semibold">What changed</h3>
            <p className="mt-0.5 text-body text-muted-2">{card.what_changed}</p></div>
        ) : null}
        {card.how_it_helps ? (
          <div><h3 className="text-small font-semibold">How it helps</h3>
            <p className="mt-0.5 text-body text-muted-2">{card.how_it_helps}</p></div>
        ) : null}
        {measuredLine(card) ? (
          <p data-testid="story-measured" className="text-small text-muted-2">{measuredLine(card)}</p>
        ) : null}
        {tryCtx ? <div><TryItButton card={card} ctx={tryCtx} /></div> : null}
        <dl data-testid="story-sheet-facts" className="grid grid-cols-[112px_minmax(0,1fr)] gap-x-4 gap-y-2 border-t border-line pt-4 text-small">
          <dt className="text-faint">Ticket</dt>
          <dd><Ticket id={card.ticket} linked={linked} hosted={hosted} /></dd>
          <dt className="text-faint">Part of</dt><dd>{card.prd ?? "Not part of a PRD"}</dd>
          <dt className="text-faint">Built by</dt><dd>{card.model ?? "Not recorded"}</dd>
          <dt className="text-faint">Reviewed</dt><dd>{REVIEW_TEXT(card.send_backs)}</dd>
        </dl>
      </div>
    </div>
  );
}

export function ReleaseStoryPage({ tag, notesView }: { tag: string; notesView: React.ReactNode }) {
  const q = useReleaseStory(tag);
  const hosted = useConfig().data?.hosted_mode ?? false;
  const [show, setShow] = React.useState<StoryGroup | "All">("All");
  const [plain, setPlain] = React.useState(false);
  const [open, setOpen] = React.useState<StoryCard | null>(null);
  const opener = React.useRef<HTMLElement | null>(null);
  const openCard = (c: StoryCard, trigger: HTMLElement) => { opener.current = trigger; setOpen(c); };
  const closeCard = () => {
    setOpen(null);
    const el = opener.current;
    opener.current = null;
    if (el) requestAnimationFrame(() => el.focus());
  };
  const data = q.data;
  const tryCtx = useTryCtx(data?.state === "present" ? data.story.release : tag);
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
          <h1 data-testid="story-title" className="mb-2 text-lead font-semibold tracking-tight">
            What’s new in {story.release}
          </h1>
          <h2 data-testid="story-headline" className="text-[56px] font-semibold leading-none tracking-tight">
            {tickets} {tickets === 1 ? "ticket" : "tickets"}.
          </h2>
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
        <button type="button" className="min-h-[44px] rounded-md border border-control px-3 text-small text-fg hover:border-fg" aria-expanded={plain}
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
              <StoryCardView card={c} linked={linked} hosted={hosted} wide={i === 0} onOpen={openCard} tryCtx={tryCtx} />
            </div>
          ))}
        </div>
      ) : null}
      {small.length ? (
        <div data-testid="story-small" className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 lg:grid-cols-3">
          {small.map((c) => <StoryCardView key={c.ticket} card={c} linked={linked} hosted={hosted} onOpen={openCard} tryCtx={tryCtx} />)}
        </div>
      ) : null}
      {hood.length ? (
        <section className="pt-2">
          <h2 className="text-lead font-semibold">Under the hood</h2>
          <ul data-testid="story-hood" aria-label="Under the hood" className="mt-2 divide-y divide-line text-small text-fg-2">
            {hood.map((c) => (
              <li key={c.ticket} className="flex min-w-0 flex-wrap items-baseline gap-x-3 py-2">
                <Ticket id={c.ticket} linked={linked} hosted={hosted} />
                <button type="button" aria-haspopup="dialog" className="min-w-0 flex-1 text-left"
                  onClick={(e) => openCard(c, e.currentTarget)}>{c.title}</button>
                {c.prd ? <span className="text-faint">{c.prd}</span> : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      {plain ? <div data-testid="story-plain">{notesBlock}</div> : null}
      {open ? <StorySheet card={open} linked={linked} hosted={hosted} onClose={closeCard} tryCtx={tryCtx} /> : null}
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
