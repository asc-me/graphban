import * as React from "react";

import { Button } from "@/components/ui/button";
import type { SpecCause, SpecCauseReportOffer } from "@/lib/api";

type Gap = { kind: string; key: string };

/** What a person can do with a cause. Absent for a member who cannot edit (GRPH-3736). */
export interface CauseActions {
  decide: (gap: Gap, decision: "confirmed" | "rejected") => Promise<unknown>;
  /** Files a confirmed prompt issue. With a report offered it returns that offer, unfiled. */
  file: (gap: Gap, local?: boolean) => Promise<{ filed: boolean; item_id?: string; report_offer?: SpecCauseReportOffer }>;
  report: (gap: Gap, title: string, detail: string) => Promise<unknown>;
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

/** The trail, in order: the gap, the ticket, its PRD section, the instructions. Each step that
 *  is recorded is linked; a step that is not says what is missing (GRPH-P176 D1). */
export function CauseTrail({ cause }: { cause: SpecCause }) {
  const t = cause.trail;
  const why = (name: string) => t.missing.find((m) => m.startsWith(`${name}:`))?.slice(name.length + 1).trim() ?? "";
  const ticket = t.tickets[0];
  return (
    <ol className="mt-2 list-none rounded-[10px] border border-line-2 bg-surface-2 px-3 py-1 text-small" data-testid="cause-trail">
      <Step n={1} title="The gap">
        {" "}{cause.gap.kind} <code>{cause.gap.key}</code>
        {t.range && <span className="text-muted"> · first seen between <code>{t.range.from.slice(0, 8)}</code> and <code>{t.range.to.slice(0, 8)}</code></span>}
      </Step>
      <Step n={2} title="The ticket that added it" missing={ticket ? undefined : (t.missing[0] ?? `trail ends at ${t.status}`)}>
        {ticket && <> <a className="underline" href={`#item-${ticket.id}`} data-testid="trail-ticket">{ticket.id}</a> {ticket.title}</>}
      </Step>
      <Step n={3} title="Its PRD section" missing={t.prd_section?.recorded ? undefined : (why("prd_section") || "not recorded")}>
        {t.prd_section?.recorded && <> {t.prd_section.prd_id} · {t.prd_section.section} · v{t.prd_section.version}</>}
      </Step>
      <Step n={4} title="The instructions its agent received" missing={t.instructions?.recorded ? undefined : (why("instructions") || "not recorded")}>
        {t.instructions?.recorded && <> delegation {t.instructions.delegation_id}{Object.keys(t.instructions.skills ?? {}).length > 0 && ` · ${Object.keys(t.instructions.skills ?? {}).join(", ")}`}</>}
      </Step>
    </ol>
  );
}

/** One possible cause: its tag, a button that opens the trail under the row, and, for a member
 *  who can edit, the two answers. Nothing here blocks anything (GRPH-P176 D4). */
export function SpecCauseTag({ cause, actions }: { cause: SpecCause; actions?: CauseActions }) {
  const [open, setOpen] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");
  const [offer, setOffer] = React.useState<SpecCauseReportOffer | null>(null);
  const [title, setTitle] = React.useState("");
  const [detail, setDetail] = React.useState("");
  const [sent, setSent] = React.useState(false);
  const d = cause.decision && cause.decision.current ? cause.decision : null;
  const confirmed = d?.decision === "confirmed";
  const isPrompt = cause.cause === "prompt_issue";

  const run = async (fn: () => Promise<void>) => {
    setBusy(true); setErr("");
    try { await fn(); } catch (e) { setErr(e instanceof Error ? e.message : "That didn't work"); } finally { setBusy(false); }
  };
  const file = (local: boolean) => run(async () => {
    const r = await actions!.file(cause.gap, local);
    if (!r.filed && r.report_offer) { setOffer(r.report_offer); setTitle(r.report_offer.title); setDetail(r.report_offer.detail); }
  });

  return (
    <div className="mt-2" data-testid="cause" data-cause={cause.cause}>
      <button type="button" className="rounded border border-control px-1.5 py-0.5 text-[10.5px] text-fg-2" aria-expanded={open}
        onClick={() => setOpen((o) => !o)} data-testid="cause-tag">{cause.tag}</button>
      {confirmed && <span className="ml-2 text-small text-muted" data-testid="cause-confirmed">Confirmed by a person{d?.filed_item_id ? ` · filed as ${d.filed_item_id}` : ""}</span>}
      {open && (
        <div data-testid="cause-panel">
          <CauseTrail cause={cause} />
          <p className="mt-1 text-small text-muted">A possible cause, not a finding. Nothing here blocks an approval or a sign-off.</p>
          {actions && (
            <div className="mt-2 flex flex-wrap items-center gap-2">
              {!confirmed && <Button size="sm" disabled={busy} data-testid="cause-confirm" onClick={() => run(async () => { await actions.decide(cause.gap, "confirmed"); })}>This is the cause</Button>}
              {confirmed && isPrompt && !d?.filed_item_id && !offer && <Button size="sm" disabled={busy} data-testid="cause-file" onClick={() => file(false)}>File as a prompt issue</Button>}
              <Button size="sm" variant="ghost" disabled={busy} data-testid="cause-reject" onClick={() => run(async () => { await actions.decide(cause.gap, "rejected"); })}>That&apos;s not the cause</Button>
            </div>
          )}
          {offer && actions && !sent && (
            <div className="mt-2 rounded-[10px] border border-line-2 p-3" data-testid="cause-report">
              <p className="text-small">This reads like an instruction from a Graphban skill. Read what will be sent to Graphban, change it if you like, then send it.</p>
              <input className="mt-2 w-full rounded border border-control px-2 py-1" aria-label="Report title" value={title} onChange={(e) => setTitle(e.target.value)} />
              <textarea className="mt-2 w-full rounded border border-control px-2 py-1" rows={6} aria-label="Report text" value={detail} onChange={(e) => setDetail(e.target.value)} />
              <div className="mt-2 flex gap-2">
                <Button size="sm" disabled={busy} data-testid="cause-send-report" onClick={() => run(async () => { await actions.report(cause.gap, title, detail); setSent(true); })}>Send to Graphban</Button>
                <Button size="sm" variant="ghost" disabled={busy} data-testid="cause-file-here" onClick={() => file(true)}>File it here instead</Button>
              </div>
            </div>
          )}
          {sent && <p className="mt-2 text-small" data-testid="cause-reported">Sent to Graphban.</p>}
          {err && <p role="alert" className="mt-1 text-small text-danger" data-testid="cause-error">{err}</p>}
        </div>
      )}
    </div>
  );
}

/** The causes for one kind of thing-to-do row; an empty list renders nothing. */
export function SpecCauseTags({ causes, need, actions }: { causes: SpecCause[]; need: "spec" | "label"; actions?: CauseActions }) {
  const mine = causes.filter((c) => c.need === need);
  if (mine.length === 0) return null;
  return <div data-testid="cause-tags">{mine.map((c) => <SpecCauseTag key={`${c.gap.kind}:${c.gap.key}:${c.trail_hash}`} cause={c} actions={actions} />)}</div>;
}
