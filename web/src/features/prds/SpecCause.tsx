import * as React from "react";

import { Button } from "@/components/ui/button";
import type { SpecCause, SpecCauseReportOffer } from "@/lib/api";
import { sectionAnchor } from "@/lib/markdown";
import { PALETTE_ITEM_PARAM } from "@/lib/palette-nav";
import { projectPath, tagFromPath } from "@/lib/routes";
import { ticketHref } from "@/features/settings/ReleaseStoryPage";

type Gap = { kind: string; key: string };

const STACK_PART = /^(app|infra|ext|unresolved):/;

/** Hosted pages live under `/p/:tag/…`; self-host pages are flat. */
export function pageHosted(pathname = typeof window === "undefined" ? "/" : window.location.pathname): boolean {
  return tagFromPath(pathname) !== null;
}

function under(hosted: boolean, tag: string, sub: string): string {
  return hosted && tag ? projectPath(tag, sub) : `/${sub}`;
}

/** The PRD page, with the section when one is named. */
export function prdHref(prdId: string, hosted: boolean, section?: string): string {
  const tag = prdId.split("-")[0] ?? "";
  const path = under(hosted, tag, `prds/${encodeURIComponent(prdId)}`);
  return section ? `${path}#${sectionAnchor(section)}` : path;
}

/** The ticket view that shows the instructions its agent received. */
export function instructionsHref(id: string, hosted: boolean): string {
  const tag = id.split("-")[0] ?? "";
  return `${under(hosted, tag, "tracker")}?${PALETTE_ITEM_PARAM}=${encodeURIComponent(id)}`;
}

/** A stack part has an address on the Stack map; a connection or other key does not. */
export function gapHref(gap: Gap, hosted: boolean, ticketId?: string): string | null {
  if (gap.kind !== "part" || !STACK_PART.test(gap.key)) return null;
  const tag = (ticketId ?? "").split("-")[0] ?? "";
  return `${under(hosted, tag, "stack")}?component=${encodeURIComponent(gap.key)}`;
}

/** What a person can do with a cause. Absent for a member who cannot edit (GRPH-3736). */
export interface CauseActions {
  decide: (gap: Gap, decision: "confirmed" | "rejected") => Promise<unknown>;
  /** Files a confirmed prompt issue. With a report offered it returns that offer, unfiled. */
  file: (gap: Gap, local?: boolean) => Promise<{ filed: boolean; item_id?: string; report_offer?: SpecCauseReportOffer; sent?: boolean }>;
  report: (gap: Gap, title: string, detail: string) => Promise<unknown>;
  /** Files a confirmed PRD gap: a ticket on the section, or a fix on the line when the PRD is closed. */
  filePrd: (gap: Gap) => Promise<unknown>;
}

function Step({ n, title, children, missing }: { n: number; title: string; children?: React.ReactNode; missing?: string }) {
  return (
    <li className="py-1.5" data-testid="trail-step" data-missing={missing ? "true" : "false"}>
      <span className="text-muted tabular-nums">{n}. </span>
      <span className="font-medium">{title}</span>
      {missing ? <span className="ml-2 text-small text-muted" data-testid="trail-missing">Missing: {missing}</span> : children}
    </li>
  );
}

function TrailLink({ href, testid, children }: { href: string; testid: string; children: React.ReactNode }) {
  return <a className="underline" href={href} data-testid={testid}>{children}</a>;
}

/** The trail, in order: the gap, the ticket, its PRD section, the instructions. Each step that
 *  is recorded is linked; a step that is not says what is missing (GRPH-P176 D1). */
export function CauseTrail({ cause, hosted = pageHosted() }: { cause: SpecCause; hosted?: boolean }) {
  const t = cause.trail;
  const prdShown = t.prd_section?.prd_key ?? t.prd_section?.prd_id ?? "";
  const why = (name: string) => t.missing.find((m) => m.startsWith(`${name}:`))?.slice(name.length + 1).trim() ?? "";
  const ticket = t.tickets[0];
  const gapTo = gapHref(cause.gap, hosted, ticket?.id);
  return (
    <ol className="mt-2 list-none rounded-[10px] border border-line-2 bg-surface-2 px-3 py-1 text-small" data-testid="cause-trail">
      <Step n={1} title="The gap">
        {" "}{cause.gap.kind}{" "}
        {gapTo
          ? <TrailLink href={gapTo} testid="trail-gap"><code>{cause.gap.key}</code></TrailLink>
          : <code data-testid="trail-gap-text">{cause.gap.key}</code>}
        {t.range && <span className="text-muted"> · first seen between <code>{t.range.from.slice(0, 8)}</code> and <code>{t.range.to.slice(0, 8)}</code></span>}
      </Step>
      <Step n={2} title="The ticket that added it" missing={ticket ? undefined : (t.missing[0] ?? `trail ends at ${t.status}`)}>
        {ticket && <> <TrailLink href={ticketHref(ticket.id, hosted)} testid="trail-ticket">{ticket.id}</TrailLink> {ticket.title}</>}
      </Step>
      <Step n={3} title="Its PRD section" missing={t.prd_section?.recorded ? undefined : (why("prd_section") || "not recorded")}>
        {t.prd_section?.recorded && t.prd_section.prd_id && (
          <> <TrailLink href={prdHref(prdShown, hosted, t.prd_section.section)} testid="trail-prd">{prdShown}</TrailLink>
            {" · "}{t.prd_section.section} · v{t.prd_section.version}</>
        )}
      </Step>
      <Step n={4} title="The instructions its agent received" missing={t.instructions?.recorded ? undefined : (why("instructions") || "not recorded")}>
        {t.instructions?.recorded && ticket && (
          <> <TrailLink href={instructionsHref(ticket.id, hosted)} testid="trail-instructions">delegation {t.instructions.delegation_id}</TrailLink>
            {Object.keys(t.instructions.skills ?? {}).length > 0 && ` · ${Object.keys(t.instructions.skills ?? {}).join(", ")}`}</>
        )}
        {t.instructions?.recorded && !ticket && (
          <> delegation {t.instructions.delegation_id}{Object.keys(t.instructions.skills ?? {}).length > 0 && ` · ${Object.keys(t.instructions.skills ?? {}).join(", ")}`}</>
        )}
      </Step>
    </ol>
  );
}

/** One possible cause: its tag, a button that opens the trail under the row, and, for a member
 *  who can edit, the two answers. Nothing here blocks anything (GRPH-P176 D4). */
export function SpecCauseTag({ cause, actions, hosted = pageHosted(), named = false }: { cause: SpecCause; actions?: CauseActions; hosted?: boolean; named?: boolean }) {
  const [open, setOpen] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");
  const [offer, setOffer] = React.useState<SpecCauseReportOffer | null>(null);
  const [title, setTitle] = React.useState("");
  const [detail, setDetail] = React.useState("");
  const [justSent, setJustSent] = React.useState(false);
  const d = cause.decision && cause.decision.current ? cause.decision : null;
  const confirmed = d?.decision === "confirmed";
  const isPrompt = cause.cause === "prompt_issue";
  const isPrdGap = cause.tag === "Possible PRD gap";
  const reported = !!d?.reported_request_id || justSent;
  const filedId = d?.filed_item_id ?? null;

  const run = async (fn: () => Promise<void>) => {
    setBusy(true); setErr("");
    try { await fn(); } catch (e) { setErr(e instanceof Error ? e.message : "That didn't work"); } finally { setBusy(false); }
  };
  const file = (local: boolean) => run(async () => {
    const r = await actions!.file(cause.gap, local);
    if (r.filed) { setOffer(null); return; }
    if (!r.filed && r.report_offer) { setOffer(r.report_offer); setTitle(r.report_offer.title); setDetail(r.report_offer.detail); }
  });

  return (
    <>
      <button type="button" className="rounded border border-control px-1.5 py-0.5 text-[10.5px] text-fg-2" aria-expanded={open}
        onClick={() => setOpen((o) => !o)} data-testid="cause-tag">{named ? `${cause.tag}: ${cause.gap.key}` : cause.tag}</button>
      {confirmed && (
        <span className="text-small text-muted" data-testid="cause-confirmed">
          Confirmed by a person
          {filedId && <> · filed as <TrailLink href={ticketHref(filedId, hosted)} testid="cause-filed">{filedId}</TrailLink></>}
        </span>
      )}
      {open && (
        <div className="w-full basis-full" data-testid="cause-panel">
          <CauseTrail cause={cause} hosted={hosted} />
          <p className="mt-1 text-small text-muted">A possible cause, not a finding. Nothing here blocks an approval or a sign-off.</p>
          {actions && (
            <div className="mt-2 flex w-full flex-wrap items-center gap-2 max-sm:[&>button]:w-full" data-testid="cause-actions">
              {!confirmed && <Button size="sm" disabled={busy} data-testid="cause-confirm" onClick={() => run(async () => { await actions.decide(cause.gap, "confirmed"); })}>This is the cause</Button>}
              {confirmed && isPrompt && !filedId && !reported && !offer && <Button size="sm" disabled={busy} data-testid="cause-file" onClick={() => file(false)}>File as a prompt issue</Button>}
              {confirmed && isPrdGap && !filedId && <Button size="sm" disabled={busy} data-testid="cause-file-prd" onClick={() => run(async () => { await actions.filePrd(cause.gap); })}>File as a PRD gap</Button>}
              <Button size="sm" variant="ghost" disabled={busy} data-testid="cause-reject" onClick={() => run(async () => { await actions.decide(cause.gap, "rejected"); })}>That&apos;s not the cause</Button>
            </div>
          )}
          {offer && actions && !reported && (
            <div className="mt-2 rounded-[10px] border border-line-2 p-3" data-testid="cause-report">
              <p className="text-small">This reads like an instruction from a Graphban skill. Read what will be sent to Graphban, change it if you like, then send it.</p>
              <input className="mt-2 w-full rounded border border-control px-2 py-1" aria-label="Report title" value={title} onChange={(e) => setTitle(e.target.value)} />
              <textarea className="mt-2 w-full rounded border border-control px-2 py-1" rows={6} aria-label="Report text" value={detail} onChange={(e) => setDetail(e.target.value)} />
              <div className="mt-2 flex gap-2">
                <Button size="sm" disabled={busy} data-testid="cause-send-report" onClick={() => run(async () => { await actions.report(cause.gap, title, detail); setOffer(null); setJustSent(true); })}>Send to Graphban</Button>
                <Button size="sm" variant="ghost" disabled={busy} data-testid="cause-file-here" onClick={() => file(true)}>File it here instead</Button>
              </div>
            </div>
          )}
          {reported && <p className="mt-2 text-small" data-testid="cause-reported">Sent to Graphban.</p>}
          {err && <p role="alert" className="mt-1 text-small text-danger" data-testid="cause-error">{err}</p>}
        </div>
      )}
    </>
  );
}

/** The causes for one kind of thing-to-do row; an empty list renders nothing. */
export function SpecCauseTags({ causes, need, actions, hosted }: { causes: SpecCause[]; need: "spec" | "label"; actions?: CauseActions; hosted?: boolean }) {
  const mine = causes.filter((c) => c.need === need);
  if (mine.length === 0) return null;
  return <span className="contents" data-testid="cause-tags">{mine.map((c) => <SpecCauseTag key={`${c.gap.kind}:${c.gap.key}:${c.trail_hash}`} cause={c} actions={actions} hosted={hosted} named={mine.length > 1} />)}</span>;
}
