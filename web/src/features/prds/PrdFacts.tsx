import * as React from "react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { api } from "@/lib/api";
import type { SpecPrdFacts } from "@/lib/api";
import { cn } from "@/lib/cn";
import { lineDiff } from "@/lib/diff";
import {
  useCloseReport, useDismissPrdRenumber, useItems, usePrdFinalCheck, usePrdRenumbers, usePrdRequests, usePrdVersions, useSpecLibrary, useSpecPrd,
} from "@/lib/queries";
import type { Prd, PrdVersion } from "@/lib/types";

import { TargetActivity } from "@/features/activity/TargetActivity";
import { PrdClosePanel, finalCheckGap } from "./PrdClose";
import { PrdRequestsPanel } from "./PrdRequests";
import { RenumberNotice } from "./RenumberNotice";
import {
  CitedByList, DesignSetSummary, HashChip, PrdReferenceDocuments, PrdSpecsPanel, errText, mentionsIdea, useCanWriteProject,
} from "./SpecReaderView";

/** The right column of the reading page (GRPH-3683), and the pieces Edit shares with it. Each
 *  block reads its own data and shows only when it has something. One that is loading says so;
 *  one that failed says it could not be read and has Retry, which asks for that block alone. A
 *  failed block is never shown as empty and never left out, and it never hides the text. */

/** What a block's own query is doing. */
export interface BlockState {
  isLoading: boolean;
  isError: boolean;
  refetch: () => unknown;
}

/** Two queries one block needs: loading while either is, failed if either failed. Retry asks both. */
function both(a: BlockState, b: BlockState): BlockState {
  return {
    isLoading: a.isLoading || b.isLoading,
    isError: a.isError || b.isError,
    refetch: () => { void a.refetch(); void b.refetch(); },
  };
}

/** The frame every facts block shares. `empty` removes the block; loading and failure do not. */
export function FactBlock({ testid, title, state, empty, children }: {
  testid: string; title: string; state: BlockState; empty?: boolean; children: React.ReactNode;
}) {
  if (state.isLoading) {
    return (
      <section data-testid={testid} data-state="loading" className="text-small text-muted">
        <div className="mb-1 font-mono text-[10px] uppercase tracking-wide text-faint">{title}</div>
        <p>Loading…</p>
      </section>
    );
  }
  if (state.isError) {
    return (
      <section data-testid={testid} data-state="error" className="text-small">
        <div className="mb-1 font-mono text-[10px] uppercase tracking-wide text-faint">{title}</div>
        <p className="text-st-blocked">{title} could not be read.</p>
        <Button size="sm" variant="outline" onClick={() => state.refetch()} data-testid={`${testid}-retry`}>Retry</Button>
      </section>
    );
  }
  if (empty) return null;
  return (
    <section data-testid={testid} className="text-small">
      <div className="mb-1 font-mono text-[10px] uppercase tracking-wide text-faint">{title}</div>
      {children}
    </section>
  );
}

/** The approved version, its short hash and when it was approved; or, once the facts are read,
 *  "no baseline" for a PRD that never froze one. A reader with no Edit learns it here and
 *  nowhere else, so the block is present whenever the facts are. Asking for a rebaseline sits
 *  under it. */
export function ReferenceBlock({ prd, refresh, hasDiagram = false }: { prd: Prd; refresh: () => void; hasDiagram?: boolean }) {
  const facts = useSpecPrd(prd.project_id, prd.id);
  const versions = usePrdVersions(prd.id);
  const f = facts.data;
  const approvedOn = versions.data?.find((v) => v.version === f?.baseline_version)?.date;
  return (
    <div>
      <FactBlock testid="prd-reference" title="Reference" state={facts} empty={!f}>
        <div className="flex flex-wrap items-center gap-2">
          {f?.baseline_version && <span data-testid="prd-reference-version">Version {f.baseline_version}</span>}
          {f?.baseline_hash ? (
            <HashChip label="baseline" hash={f.baseline_hash} />
          ) : (
            <span className="font-mono text-[10.5px] text-faint" data-testid="no-baseline">no baseline</span>
          )}
          {approvedOn && <span className="text-muted" data-testid="prd-reference-date">approved {approvedOn}</span>}
        </div>
      </FactBlock>
      {/* Outside the block: asking for a rebaseline needs no facts, so a failed read does not take it away. */}
      <RebaselineRequest prd={prd} refresh={refresh} hasDiagram={hasDiagram} className="mt-2" />
    </div>
  );
}

/** "Request a rebaseline", for a person who can write to an approved PRD. The form opens in a
 *  dialog, so it is never a bar over the text. Read has it under the Reference block and Edit
 *  in a band of its own, where the facts band already shows the baseline. The element keeps
 *  `id="request-rebaseline"`: an approved diagram links to it. */
export function RebaselineRequest({ prd, refresh, hasDiagram = false, className }: {
  prd: Prd; refresh: () => void; hasDiagram?: boolean; className?: string;
}) {
  const canWrite = useCanWriteProject(prd.project_id);
  const [open, setOpen] = React.useState(false);
  if (prd.status !== "approved") return null;
  return (
    <div id="request-rebaseline" data-testid="request-rebaseline" className={className}>
      {canWrite && (
        <Button size="sm" variant="outline" onClick={() => setOpen(true)} data-testid="request-rebaseline-open">
          Request a rebaseline
        </Button>
      )}
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent data-testid="request-rebaseline-dialog">
          <DialogHeader>
            <DialogTitle>Request a rebaseline</DialogTitle>
            <DialogDescription>The baseline stays until the grill earns a new one.</DialogDescription>
          </DialogHeader>
          <RebaselineForm prdId={prd.id} hasDiagram={hasDiagram} onDone={() => { setOpen(false); refresh(); }} />
        </DialogContent>
      </Dialog>
    </div>
  );
}

/** The form the dialog holds. The baseline stays until the grill earns a new one. Its test id
 *  is its own: `request-rebaseline` is the element that opens it. */
function RebaselineForm({ prdId, hasDiagram, onDone }: { prdId: string; hasDiagram: boolean; onDone: () => void }) {
  const [reasonType, setReasonType] = React.useState("correction");
  const [reason, setReason] = React.useState("");
  const [err, setErr] = React.useState("");
  const [busy, setBusy] = React.useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErr("");
    try {
      await api.requestRebaseline(prdId, { reason_type: reasonType, reason });
      setReason("");
      onDone();
    } catch (e) {
      setErr(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      data-testid="request-rebaseline-form"
      onSubmit={submit}
      className="flex flex-col gap-2 text-small text-muted"
    >
      <span className="text-fg-2">
        Request a rebaseline to change {hasDiagram ? "a diagram in " : ""}this approved PRD.
      </span>
      <select
        aria-label="Rebaseline reason type"
        value={reasonType}
        onChange={(e) => setReasonType(e.target.value)}
        className="rounded border border-control bg-surface px-1 py-0.5"
      >
        <option value="learning">learning</option>
        <option value="scope-change">scope-change</option>
        <option value="correction">correction</option>
      </select>
      <input
        aria-label="Rebaseline reason"
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        className="min-w-48 flex-1 rounded border border-control bg-surface px-1.5 py-0.5 text-fg-2"
      />
      <button
        type="submit"
        data-testid="request-rebaseline-submit"
        disabled={busy || !reason.trim()}
        className="rounded border border-control px-2 py-0.5 text-fg-2 disabled:opacity-50"
      >
        {busy ? "Requesting…" : "Request rebaseline"}
      </button>
      {err && <p className="basis-full text-st-blocked" data-testid="rebaseline-error">{err}</p>}
    </form>
  );
}


/** GRPH-3388: a PRD closed with deferred work leaves each version it produced approved until a
 *  person says it is live. Only "Mark live" is offered: the server stores a true answer and
 *  nothing for false, so a "not live" reply could not be told from no reply. Leaving a version
 *  alone is the not-live answer. A version already live, or one a newer lock superseded, is not
 *  asked about. Without write access the state shows and the controls do not. */
export function SpecLivePanel({ prdId, projectId, facts, onAnswered }: {
  prdId: string; projectId: string; facts?: import("@/lib/api").SpecPrdFacts; onAnswered: () => void;
}) {
  const { data: report } = useCloseReport(prdId);
  const canWrite = useCanWriteProject(projectId);
  const [err, setErr] = React.useState<Record<string, string>>({});
  const [busy, setBusy] = React.useState("");
  const deferred = !!report?.closed?.dispositions?.some((d) => d.disposition === "deferred");
  if (!deferred) return null;
  const waiting = (facts?.specs ?? []).filter(
    (s) => s.relation === "changes" && s.version && s.version_state === "approved");
  if (!waiting.length) return null;

  async function markLive(key: string) {
    setBusy(key);
    setErr((e) => ({ ...e, [key]: "" }));
    try {
      await api.answerSpecLive(prdId, { [key]: true });
      onAnswered();
    } catch (e) {
      setErr((m) => ({ ...m, [key]: errText(e) }));
    } finally {
      setBusy("");
    }
  }

  return (
    <div className="text-small" data-testid="spec-live">
      <div className="text-muted">
        This PRD closed with work deferred. These versions stay approved until a person marks them live.
      </div>
      <ul className="mt-1 space-y-1">
        {waiting.map((s) => {
          const key = `${s.slug}@${s.version}`;
          return (
            <li key={key} className="flex flex-wrap items-center gap-2" data-testid="spec-live-row">
              <span className="font-mono text-meta">{key}</span>
              <span className="text-muted">approved, not live</span>
              {canWrite && (
                <Button size="sm" variant="outline" disabled={busy === key} onClick={() => markLive(key)}>
                  Mark live
                </Button>
              )}
              {err[key] && <span role="alert" className="text-red-500" data-testid="spec-live-error">{err[key]}</span>}
            </li>
          );
        })}
      </ul>
    </div>
  );
}


export function VersionHistory({
  versions,
  currentVersion,
  diffVersion,
  onSelect,
  draftBody,
}: {
  versions: PrdVersion[];
  currentVersion: string;
  diffVersion: PrdVersion | null;
  onSelect: (v: PrdVersion | null) => void;
  draftBody: string;
}) {
  return (
    <div>
      <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">Version history</div>
      <div className="space-y-1.5">
        {versions.map((v) => (
          <button
            key={v.id}
            onClick={() => onSelect(diffVersion?.id === v.id ? null : v)}
            className={cn(
              "flex w-full items-start gap-2.5 rounded-[10px] border p-2.5 text-left transition-colors",
              diffVersion?.id === v.id ? "border-control-hover bg-surface-3" : "border-control bg-surface-2 hover:border-control-hover",
            )}
          >
            <span className="rounded bg-surface-4 px-1.5 py-0.5 font-mono text-[10px] text-muted-2">{v.version}</span>
            <div className="min-w-0 flex-1">
              <div className="text-[12px] text-fg-2">{v.note}</div>
              <div className="font-mono text-[10px] text-faint">{v.date}</div>
            </div>
            {v.version === currentVersion && (
              <span className="font-mono text-[9px] uppercase text-accent">current</span>
            )}
          </button>
        ))}
      </div>

      {diffVersion && diffVersion.body && (
        <div className="mt-4">
          <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">
            Diff · {diffVersion.version} → draft
          </div>
          <div className="overflow-x-auto rounded-lg border border-line-2 bg-surface-2 p-2 font-mono text-small leading-relaxed">
            {lineDiff(diffVersion.body, draftBody).map((op, i) => (
              <div
                key={i}
                className={cn(
                  "whitespace-pre-wrap px-1",
                  op.type === "add" && "bg-[rgba(95,208,122,0.12)] text-st-done",
                  op.type === "del" && "bg-[rgba(255,107,107,0.1)] text-st-blocked line-through",
                  op.type === "same" && "text-muted",
                )}
              >
                {op.type === "add" ? "+ " : op.type === "del" ? "- " : "  "}
                {op.text || " "}
              </div>
            ))}
          </div>
        </div>
      )}
      {diffVersion && !diffVersion.body && (
        <p className="mt-3 text-[12px] text-faint">This historical version has no stored body snapshot.</p>
      )}
    </div>
  );
}


/** Linked items: open ones listed, finished ones behind a count that opens them. */
function LinkedItemsBlock({ prd }: { prd: Prd }) {
  const items = useItems(prd.project_id);
  const [showDone, setShowDone] = React.useState(false);
  const rows = (items.data ?? []).filter((it) => it.prd_id === prd.id || (prd.linked ?? []).includes(it.id));
  const open = rows.filter((it) => it.status !== "done");
  const done = rows.filter((it) => it.status === "done");
  const row = (it: (typeof rows)[number]) => (
    <div key={it.id} className="flex items-center gap-2" data-testid="prd-side-item">
      <span className="w-[72px] flex-none font-mono text-[10px] text-faint">{it.id}</span>
      <span className="min-w-0 flex-1 truncate text-fg-2">{it.title}</span>
      <span className="font-mono text-[10px] text-muted">{it.status}</span>
    </div>
  );
  return (
    <FactBlock testid="prd-side-items" title="Linked items" state={items} empty={rows.length === 0}>
      <div className="space-y-1">{open.map(row)}</div>
      {done.length > 0 && (
        <>
          <button
            type="button" className="mt-1 text-accent underline" aria-expanded={showDone}
            onClick={() => setShowDone((v) => !v)} data-testid="prd-side-done-toggle"
          >
            {done.length} finished
          </button>
          {showDone && <div className="mt-1 space-y-1" data-testid="prd-side-done">{done.map(row)}</div>}
        </>
      )}
    </FactBlock>
  );
}

function LinkedRequestsBlock({ prd }: { prd: Prd }) {
  const reqs = usePrdRequests(prd.id);
  return (
    <FactBlock testid="prd-side-requests" title="Linked requests" state={reqs} empty={(reqs.data ?? []).length === 0}>
      <PrdRequestsPanel prdId={prd.id} projectId={prd.project_id} />
    </FactBlock>
  );
}

/** Reference documents filed against this PRD, and what else cites it. */
function DocumentsBlock({ prd }: { prd: Prd }) {
  const lib = useSpecLibrary(prd.project_id);
  const docs = (lib.data?.documents_other ?? []).filter((d) => d.kind === "reference" && d.prd_id === prd.id);
  const cited = prd.cited_by ?? [];
  return (
    <FactBlock testid="prd-side-documents" title="Documents" state={lib} empty={docs.length === 0 && cited.length === 0}>
      <div className="space-y-3">
        {docs.length > 0 && <PrdReferenceDocuments projectId={prd.project_id} prdId={prd.id} />}
        {cited.length > 0 && <CitedByList citedBy={prd.cited_by} state={prd.cited_by_state} />}
      </div>
    </FactBlock>
  );
}

/** Versions, newest first. Selecting one opens the comparison with the text being read. */
function HistoryBlock({ prd, body }: { prd: Prd; body: string }) {
  const versions = usePrdVersions(prd.id);
  const [diff, setDiff] = React.useState<PrdVersion | null>(null);
  const newest = [...(versions.data ?? [])].sort((a, b) => b.id - a.id);
  return (
    <FactBlock testid="prd-side-history" title="History" state={versions} empty={newest.length === 0}>
      <VersionHistory versions={newest} currentVersion={prd.version} diffVersion={diff} onSelect={setDiff} draftBody={body} />
      <TargetActivity projectId={prd.project_id} targetType="prd" targetId={prd.id} />
    </FactBlock>
  );
}

/** The status lines the facts band used to show on Read: the live hash, the draft line, the
 *  approved line. They need the facts read, so a failed read says so rather than dropping them. */
function StatusBlock({ prd }: { prd: Prd }) {
  const facts = useSpecPrd(prd.project_id, prd.id);
  const f = facts.data;
  const live = !!(f && prd.status !== "approved" && f.baseline_hash);
  const draft = prd.status === "draft";
  const approved = prd.status === "approved" && !!f?.baseline_hash;
  return (
    <FactBlock testid="prd-side-status" title="Status" state={facts} empty={!live && !draft && !approved}>
      <div className="flex flex-col gap-1 text-muted">
        {live && f && <HashChip label="live" hash={f.content_hash} />}
        {draft && (
          <span data-testid="draft-line">A draft is not the spec. Default search does not return it.</span>
        )}
        {approved && (
          <span data-testid="approved-line">Saving writes the next draft. This baseline stays what search returns.</span>
        )}
      </div>
    </FactBlock>
  );
}

/** A closed PRD says so, and asks its live question when work was deferred. The line needs no
 *  data; the question reads the facts and the close report, and a failed read of either says
 *  so rather than looking as if nothing were waiting. */
function ClosedBlock({ prd, refresh }: { prd: Prd; refresh: () => void }) {
  const facts = useSpecPrd(prd.project_id, prd.id);
  const report = useCloseReport(prd.id);
  if (prd.status !== "closed") return null;
  const deferred = !!report.data?.closed?.dispositions?.some((d) => d.disposition === "deferred");
  const waiting = (facts.data?.specs ?? []).filter(
    (s) => s.relation === "changes" && s.version && s.version_state === "approved");
  return (
    <section data-testid="prd-side-closed" className="text-small">
      <p className="mb-2 text-muted" data-testid="closed-line">A closed PRD takes no edits. Changes after the close become a new PRD.</p>
      <FactBlock testid="prd-side-live" title="Live" state={both(facts, report)} empty={!deferred || waiting.length === 0}>
        <SpecLivePanel prdId={prd.id} projectId={prd.project_id} facts={facts.data} onAnswered={refresh} />
      </FactBlock>
    </section>
  );
}

function RenumbersBlock({ prd }: { prd: Prd }) {
  const notices = usePrdRenumbers(prd.id);
  const dismiss = useDismissPrdRenumber(prd.id);
  return (
    <FactBlock testid="prd-side-renumbers" title="Number changes" state={notices} empty={(notices.data ?? []).length === 0}>
      <RenumberNotice notices={notices.data ?? []} busy={dismiss.isPending} onDismiss={(id) => dismiss.mutate(id)} />
    </FactBlock>
  );
}

function DesignSetBlock({ prd }: { prd: Prd }) {
  const facts = useSpecPrd(prd.project_id, prd.id);
  return (
    <FactBlock testid="prd-side-design" title="Design set" state={facts} empty={!facts.data?.design_set}>
      {facts.data?.design_set && <DesignSetSummary ds={facts.data.design_set} />}
    </FactBlock>
  );
}

function SpecsBlock({ prd, body }: { prd: Prd; body: string }) {
  const facts = useSpecPrd(prd.project_id, prd.id);
  const f: SpecPrdFacts | undefined = facts.data;
  const lib = useSpecLibrary(prd.project_id);
  const mentions = (lib.data?.ideas ?? []).some((i) => !!body && mentionsIdea(body, i));
  const empty = !(f?.specs?.length) && !(f?.drafts?.length) && !mentions;
  return (
    <FactBlock testid="prd-side-specs" title="Specs" state={both(facts, lib)} empty={empty}>
      <div className="[&>div]:border-b-0 [&>div]:px-0">
        <PrdSpecsPanel projectId={prd.project_id} facts={f} body={body} />
      </div>
    </FactBlock>
  );
}

/** The final check of this PRD against each reviewed spec it changes (GRPH-3475). */
export function PrdFinalCheckPanel({ prdId }: { prdId: string }) {
  const { data } = usePrdFinalCheck(prdId);
  const checks = data?.checks ?? [];
  const missing = data?.missing ?? [];
  const stale = new Map((data?.stale ?? []).map((s) => [s.slug, s]));
  if (!checks.length && !missing.length) return null;
  return (
    <section data-testid="prd-final-check" className="rounded-[10px] border border-line-2 bg-surface-2 p-3">
      <h2 className="text-[13px] font-medium">Final check</h2>
      {missing.map((slug) => (
        <p key={slug} className="mt-2 text-small" data-testid="prd-final-check-missing">
          {finalCheckGap(slug, stale.get(slug))}
        </p>
      ))}
      {checks.map((c) => (
        <div key={c.id} className="mt-2 text-small" data-testid="prd-final-check-spec">
          <p>
            {c.slug} {c.spec_version}: {c.counts.matches} match, {c.counts.differs} differ,{" "}
            {c.counts.not_verified} not verified
          </p>
          {c.named.matches.length > 0 && <p data-testid="prd-final-matches">Match: {c.named.matches.join("; ")}</p>}
          {c.named.differs.length > 0 && <p data-testid="prd-final-differs">Differ: {c.named.differs.join("; ")}</p>}
          {c.named.not_verified.length > 0 && (
            <p data-testid="prd-final-not-verified">Not verified: {c.named.not_verified.join("; ")}</p>
          )}
        </div>
      ))}
    </section>
  );
}

/** The column beside the text on the reading page. */
export function PrdSide({ prd, body, hasDiagram, refresh, coverageLine }: {
  prd: Prd; body: string; hasDiagram: boolean; refresh: () => void;
  /** The one line about the coverage call while it loads or when it failed (GRPH-3684). */
  coverageLine?: React.ReactNode;
}) {
  return (
    <aside aria-label="PRD facts" data-testid="prd-read-facts" className="flex flex-col gap-5">
      {coverageLine}
      {(prd.status === "approved" || prd.status === "closed") && (
        <Link to={`/prds/${encodeURIComponent(prd.id)}/acceptance`} className="text-accent underline" data-testid="prd-acceptance-link">
          Acceptance
        </Link>
      )}
      {/* What Edit's facts band says, under the name it has there. Reference is present while
          the facts load, when they fail and once they are read, so this is never an empty gap. */}
      <div data-testid="spec-facts" className="flex flex-col gap-5">
        <ReferenceBlock prd={prd} refresh={refresh} hasDiagram={hasDiagram} />
        <StatusBlock prd={prd} />
        <ClosedBlock prd={prd} refresh={refresh} />
        <DesignSetBlock prd={prd} />
      </div>
      <SpecsBlock prd={prd} body={body} />
      <PrdFinalCheckPanel prdId={prd.id} />
      <PrdClosePanel prd={prd} refresh={refresh} />
      <LinkedItemsBlock prd={prd} />
      <LinkedRequestsBlock prd={prd} />
      <DocumentsBlock prd={prd} />
      <RenumbersBlock prd={prd} />
      <HistoryBlock prd={prd} body={body} />
    </aside>
  );
}
