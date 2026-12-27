/**
 * One proposals strip above the stage map (GRPH-1807, P91 D4 "A person adopts"). Every proposal
 * decision lives here, not in a stage. Nothing is pre-ticked and there is no select-all. A
 * loosening cannot join a batch and has its own Adopt with its own reason. A batch is
 * all-or-nothing: on a refusal the ticks and reason stay and the server's text is shown verbatim.
 * Members see the strip read-only.
 */
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import { cn } from "@/lib/cn";
import { errorDetail } from "@/lib/errors";
import {
  useAdoptRuleProposals,
  useDecideRuleGuidance,
  useDismissedProposals,
  useDismissRuleProposal,
  useProposalDecisions,
  useRuleGuidance,
  useRuleProposals,
} from "@/lib/queries";
import { relTime } from "@/lib/relTime";
import type { ProposalDecision, RuleGuidance, RuleProposal } from "@/lib/types";

import { ImportReport } from "./ImportReport";
import { useCanWriteRules } from "./LibraryRuleControls";
import { Sheet } from "./RefusalPanels";
import { Citation } from "./StageProposals";

const MONO = "font-mono";
export const LOOSENS_WHY = "Loosens a rule, so it is adopted on its own with its own reason.";
export const UNRANKED_WHY = "Graphban cannot tell whether this is stricter or looser, so it is adopted on its own with its own reason.";
export const CHECKBOX_NOTE = "Tick tightenings to adopt them together under one reason. Loosenings are adopted one at a time.";
export const DISMISS_NOTE = "Dismissing needs a reason. It is kept with the proposal; the proposer is not notified.";

export const STAGE_ORDER = ["spec", "plan", "build", "review", "merge", "release", "learn"];

/** The stage a proposal belongs to, lowercase, or "" when it names none. */
export function proposalStage(p: RuleProposal): string {
  const s = p.stage ?? p.draft?.stage;
  return typeof s === "string" ? s.toLowerCase() : "";
}

export function proposalTitle(p: RuleProposal): string {
  if (p.label) return p.label;
  const title = typeof p.draft?.title === "string" ? p.draft.title : "";
  if (title) return title;
  const params = Object.keys(p.params ?? {}).length ? JSON.stringify(p.params) : "";
  return params ? `${p.rule_id} → ${params}` : p.rule_id;
}

export type Change = "turn_on" | "tighten" | "loosen" | "new_rule" | "unranked";
const CHANGE_CHIP: Record<Change, string> = { turn_on: "Turn on", tighten: "Tighten", loosen: "Loosen", new_rule: "New rule", unranked: "Change" };
const CHANGE_VERB: Record<Change, string> = { turn_on: "turn on", tighten: "tighten", loosen: "loosen", new_rule: "add", unranked: "change" };

/** The change a proposal makes. The server's verdict always wins: `unranked` (it could not tell
 * which way the change goes), then `loosens`. */
export function proposalChange(p: RuleProposal): Change {
  if (p.direction === "unranked") return "unranked";
  if (p.loosens) return "loosen";
  if (p.change) return p.change;
  return p.kind === "new_rule" ? "new_rule" : p.kind === "turn_on" ? "turn_on" : "tighten";
}

/** A rule value in words: a list as a bulleted list, a scalar as `name: value`. Never JSON. */
function ParamsView({ params, testId }: { params: Record<string, unknown> | undefined; testId?: string }) {
  const entries = Object.entries(params ?? {});
  if (!entries.length) return <span className="text-muted-2">no settings</span>;
  return (
    <ul className="list-none" data-testid={testId}>
      {entries.map(([k, v]) => (
        <li key={k}>
          {Array.isArray(v) ? (
            <>
              <span className="text-muted-2">{k}</span>
              <ul className={cn(MONO, "ml-3 list-disc")}>
                {v.map((x, i) => (
                  <li key={i}>{String(x)}</li>
                ))}
              </ul>
            </>
          ) : (
            <>
              <span className="text-muted-2">{k}:</span> <span className={MONO}>{String(v)}</span>
            </>
          )}
        </li>
      ))}
    </ul>
  );
}

function valueSide(label: string, v: { on: boolean; params: Record<string, unknown>; source?: string } | null | undefined, testId: string) {
  return (
    <div data-testid={testId}>
      <div className={cn(MONO, "text-meta uppercase text-muted-2")}>
        {label}
        {v?.source ? ` · ${v.source}` : ""}
      </div>
      {v && !v.on && label === "Today" ? <span className="text-muted-2">off</span> : <ParamsView params={v?.params} />}
    </div>
  );
}

/** What a batch will do, in words: "turn on Engine evidence (Build), add Areas (Plan)". */
export function batchSummary(ps: RuleProposal[]): string {
  return ps.map((p) => `${CHANGE_VERB[proposalChange(p)]} ${proposalTitle(p)}${proposalStage(p) ? ` (${proposalStage(p)[0].toUpperCase()}${proposalStage(p).slice(1)})` : ""}`).join(", ");
}

/** "dismissed by Alex · 2d ago — “dup of R-4”"; while the ledger is unread, no name is guessed. */
export function dismissedLine(d: ProposalDecision | undefined): string {
  if (!d) return "dismissed";
  const when = d.at ? relTime(d.at) : null;
  return `dismissed by ${d.by}${when ? ` · ${when}` : ""}${d.reason ? ` — “${d.reason}”` : ""}`;
}

function Card({
  p,
  canAct,
  picked,
  onPick,
  onDismiss,
  projectId,
}: {
  p: RuleProposal;
  canAct: boolean;
  picked: boolean;
  onPick: (on: boolean) => void;
  onDismiss: () => void;
  projectId: string;
}) {
  const adopt = useAdoptRuleProposals(projectId);
  const [reason, setReason] = React.useState("");
  const [error, setError] = React.useState<string | null>(null);
  const why = reason.trim();
  const stage = proposalStage(p);
  const change = proposalChange(p);
  const explainId = `loosens-why-${p.id}`;
  const alone = change === "unranked" ? UNRANKED_WHY : LOOSENS_WHY;
  return (
    <li className="border-b border-line py-2" data-testid={`proposal-${p.id}`}>
      <div className="flex flex-wrap items-center gap-2">
        {canAct &&
          (p.loosens ? (
            <input
              type="checkbox"
              aria-label={`Select proposal ${p.id}`}
              aria-disabled="true"
              aria-describedby={explainId}
              title={alone}
              checked={false}
              disabled
              readOnly
            />
          ) : (
            <input type="checkbox" aria-label={`Select proposal ${p.id}`} checked={picked} onChange={(e) => onPick(e.target.checked)} />
          ))}
        {stage && (
          <span className={cn(MONO, "rounded-[6px] border border-control px-1 text-meta text-fg-2")} data-testid="stage-chip">
            {stage}
          </span>
        )}
        <span className="text-body font-semibold text-fg">{proposalTitle(p)}</span>
        <span
          className={cn(
            MONO,
            "rounded-[6px] border px-1 text-meta",
            p.loosens ? "border-amber-500 text-amber-300" : "border-control text-fg-2",
          )}
          data-testid="direction-chip"
          data-change={change}
        >
          {CHANGE_CHIP[change]}
        </span>
      </div>
      {p.effect && (
        <p className="mt-1 text-small text-fg" data-testid="effect">
          {p.effect}
        </p>
      )}
      {(p.current || p.proposed) && (
        <div className="mt-1 flex flex-wrap items-start gap-3 text-small text-fg-2" data-testid="values">
          {valueSide("Today", p.current, "value-current")}
          <span aria-hidden>→</span>
          {valueSide("Proposed", p.proposed, "value-proposed")}
        </div>
      )}
      {p.loosens && (
        <p id={explainId} className="mt-1 text-small text-muted">
          {alone}
        </p>
      )}
      {p.why && (
        <p className="mt-1 whitespace-pre-wrap text-small text-fg-2" data-testid="why">
          <span className="text-muted-2">{p.proposer_kind === "agent" ? "The agent's reason:" : "Reason given:"}</span> {p.why}
        </p>
      )}
      <ul className="mt-1 list-none text-small text-fg-2" aria-label="Citations">
        {p.citations.map((c, i) => (
          <li key={i}>
            <Citation c={c} />
          </li>
        ))}
      </ul>
      <div className={cn(MONO, "mt-1 text-meta text-muted-2")} data-testid="proposer">
        {p.rule_id} · proposed by {p.proposer_kind === "agent" ? `Agent ${p.proposer}` : p.proposer}
      </div>
      {canAct && (
        <div className="mt-1 flex flex-wrap items-center gap-2">
          {p.loosens && (
            <>
              <Input
                aria-label={`Reason for proposal ${p.id}`}
                placeholder="Reason"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                className="h-7 max-w-xs"
              />
              <Button
                size="sm"
                disabled={!why || adopt.isPending}
                onClick={() => {
                  setError(null);
                  adopt.mutate({ ids: [p.id], reason: why }, { onError: (e) => setError(errorDetail(e, "Adopt refused")) });
                }}
              >
                Adopt
              </Button>
            </>
          )}
          <Button size="sm" variant="ghost" onClick={onDismiss}>
            Dismiss
          </Button>
        </div>
      )}
      {error && (
        <p role="alert" className="mt-1 text-small text-danger" data-testid={`proposal-error-${p.id}`}>
          {error}
        </p>
      )}
    </li>
  );
}

/** One open guidance row (GRPH-2137): advisory text an agent filed with `propose_rule
 * kind=guidance`. Adopt and Dismiss go to the guidance endpoints, which take no reason. */
function GuidanceCard({ g, canAct, projectId }: { g: RuleGuidance; canAct: boolean; projectId: string }) {
  const decide = useDecideRuleGuidance(projectId);
  const [error, setError] = React.useState<string | null>(null);
  const act = (decision: "adopt" | "dismiss") => {
    setError(null);
    decide.mutate({ id: g.id, decision }, { onError: (e) => setError(errorDetail(e, decision === "adopt" ? "Adopt refused" : "Dismiss refused")) });
  };
  const stage = g.stage.toLowerCase();
  return (
    <li className="border-b border-line py-2" data-testid={`guidance-proposal-${g.id}`}>
      <div className="flex flex-wrap items-center gap-2">
        {stage && (
          <span className={cn(MONO, "rounded-[6px] border border-control px-1 text-meta text-fg-2")} data-testid="stage-chip">
            {stage}
          </span>
        )}
        <span className="text-body font-semibold text-fg">{g.label}</span>
        <span className={cn(MONO, "rounded-[6px] border border-control px-1 text-meta text-fg-2")} data-testid="guidance-chip">
          Guidance
        </span>
      </div>
      <p className="mt-1 text-small text-fg" data-testid="guidance-text">
        {g.text}
      </p>
      <ul className="mt-1 list-none text-small text-fg-2" aria-label="Citations">
        {g.citations.map((c, i) => (
          <li key={i}>
            <Citation c={c} />
          </li>
        ))}
      </ul>
      <div className={cn(MONO, "mt-1 text-meta text-muted-2")} data-testid="proposer">
        guidance #{g.id} · proposed by {g.proposer_kind === "agent" ? `Agent ${g.proposer}` : g.proposer}
      </div>
      {canAct && (
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <Button size="sm" disabled={decide.isPending} onClick={() => act("adopt")}>
            Adopt
          </Button>
          <Button size="sm" variant="ghost" disabled={decide.isPending} onClick={() => act("dismiss")}>
            Dismiss
          </Button>
        </div>
      )}
      {error && (
        <p role="alert" className="mt-1 text-small text-danger" data-testid={`guidance-error-${g.id}`}>
          {error}
        </p>
      )}
    </li>
  );
}

function DismissSheet({ p, projectId, onClose }: { p: RuleProposal; projectId: string; onClose: () => void }) {
  const dismiss = useDismissRuleProposal(projectId);
  const [reason, setReason] = React.useState("");
  const [error, setError] = React.useState<string | null>(null);
  const submit = () => {
    const why = reason.trim();
    if (!why) {
      setError("A reason is required to dismiss.");
      return;
    }
    setError(null);
    dismiss.mutate({ id: p.id, reason: why }, { onSuccess: onClose, onError: (e) => setError(errorDetail(e, "Dismiss refused")) });
  };
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent data-testid="dismiss-sheet">
        <DialogHeader>
          <DialogTitle>Dismiss {proposalTitle(p)}</DialogTitle>
          <DialogDescription>{DISMISS_NOTE}</DialogDescription>
        </DialogHeader>
        <Input aria-label="Dismiss reason" placeholder="Reason" value={reason} onChange={(e) => setReason(e.target.value)} />
        {error && (
          <p role="alert" className="mt-1 text-small text-danger" data-testid="dismiss-error">
            {error}
          </p>
        )}
        <div className="mt-3 flex gap-2">
          <Button size="sm" disabled={dismiss.isPending} onClick={submit}>
            Dismiss proposal
          </Button>
          <Button size="sm" variant="ghost" onClick={onClose}>
            Cancel
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

export function ProposalsStrip({ stageFilter, onClearFilter }: { stageFilter: string | null; onClearFilter: () => void }) {
  const { activeId } = useProjectCtx();
  const canWrite = useCanWriteRules(activeId);
  const canAct = canWrite === true;
  const { data: proposals } = useRuleProposals(activeId);
  const { data: dismissed } = useDismissedProposals(activeId);
  const { data: dismissals } = useProposalDecisions(activeId, "dismiss");
  const { data: guidance } = useRuleGuidance(activeId, "open");
  const adopt = useAdoptRuleProposals(activeId);
  const [open, setOpen] = React.useState(true);
  const [picked, setPicked] = React.useState<Set<number>>(new Set());
  const [reason, setReason] = React.useState("");
  const [error, setError] = React.useState<string | null>(null);
  const [dismissing, setDismissing] = React.useState<RuleProposal | null>(null);
  const [showDismissed, setShowDismissed] = React.useState(false);

  // Opening the strip for a stage ("Review in proposals") expands it.
  React.useEffect(() => {
    if (stageFilter) setOpen(true);
  }, [stageFilter]);

  const allOpen = (proposals ?? []).filter((p) => p.status === "open");
  const shown = stageFilter ? allOpen.filter((p) => proposalStage(p) === stageFilter.toLowerCase()) : allOpen;
  const openGuidance = (guidance ?? []).filter((g) => g.status === "open");
  const shownGuidance = stageFilter ? openGuidance.filter((g) => g.stage.toLowerCase() === stageFilter.toLowerCase()) : openGuidance;
  const gone = dismissed ?? [];
  const rank = (st: string) => (STAGE_ORDER.indexOf(st) === -1 ? STAGE_ORDER.length : STAGE_ORDER.indexOf(st));
  const byStage = new Map<string, { rules: RuleProposal[]; guides: RuleGuidance[] }>();
  const slot = (st: string) => {
    if (!byStage.has(st)) byStage.set(st, { rules: [], guides: [] });
    return byStage.get(st)!;
  };
  for (const p of shown) slot(proposalStage(p)).rules.push(p);
  for (const g of shownGuidance) slot(g.stage.toLowerCase()).guides.push(g);
  const groups = [...byStage.entries()].sort((a, b) => rank(a[0]) - rank(b[0]));
  const openCount = allOpen.length + openGuidance.length;
  if (!openCount && !gone.length) return null;

  // Ticks survive a stage filter: a batch adopts every ticked card, shown or not.
  const pickedProposals = allOpen.filter((p) => !p.loosens && picked.has(p.id));
  const ids = pickedProposals.map((p) => p.id);
  const why = reason.trim();
  return (
    <section aria-label="Proposals" className="flex-none border-b border-line px-4 py-2" data-testid="proposals-strip">
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className={cn(MONO, "text-meta tracking-[0.07em] text-muted-2")}
          data-testid="proposals-toggle"
        >
          Proposals ({openCount} open)
        </button>
        {stageFilter && (
          <button type="button" onClick={onClearFilter} className="text-small text-accent underline" data-testid="proposals-filter">
            Showing {stageFilter} only · Show all
          </button>
        )}
      </div>
      {open && (
        <div className="max-h-[40vh] overflow-y-auto">
          {canAct && allOpen.length > 0 && (
            <p className="mt-1 text-small text-muted" data-testid="checkbox-note">
              {CHECKBOX_NOTE}
            </p>
          )}
          <ul className="list-none">
            {groups.map(([stage, { rules: ps, guides }]) => (
              <li key={stage || "none"} data-testid={`stage-group-${stage || "none"}`}>
                <div className={cn(MONO, "mt-2 text-meta uppercase tracking-[0.07em] text-muted-2")}>{stage || "Other"}</div>
                <ul className="list-none">
                  {ps.map((p) => (
                    <Card
                      key={p.id}
                      p={p}
                      projectId={activeId}
                      canAct={canAct}
                      picked={picked.has(p.id)}
                      onPick={(on) =>
                        setPicked((s) => {
                          const n = new Set(s);
                          if (on) n.add(p.id);
                          else n.delete(p.id);
                          return n;
                        })
                      }
                      onDismiss={() => setDismissing(p)}
                    />
                  ))}
                  {guides.map((g) => (
                    <GuidanceCard key={`g-${g.id}`} g={g} projectId={activeId} canAct={canAct} />
                  ))}
                </ul>
              </li>
            ))}
          </ul>
          {gone.length > 0 && (
            <div className="mt-1">
              <button
                type="button"
                aria-expanded={showDismissed}
                onClick={() => setShowDismissed(!showDismissed)}
                className="text-small text-accent underline"
                data-testid="dismissed-toggle"
              >
                Dismissed ({gone.length})
              </button>
              {showDismissed && (
                <ul className="list-none" data-testid="dismissed-list">
                  {gone.map((p) => (
                    <li key={p.id} className="py-1 text-small text-fg-2" data-testid={`dismissed-${p.id}`}>
                      {proposalTitle(p)} — {dismissedLine(dismissals?.get(p.id))}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
      {canAct && ids.length > 0 && (
        <div className="sticky bottom-0 mt-2 flex flex-wrap items-center gap-2 bg-surface-2 py-2" data-testid="batch-bar">
          <p className="w-full text-small text-fg" data-testid="batch-summary">
            Adopt {ids.length}: {batchSummary(pickedProposals)}
          </p>
          <Input
            aria-label="Batch reason"
            placeholder="One reason for the batch"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            className="h-7 max-w-xs"
          />
          <Button
            size="sm"
            disabled={!why || adopt.isPending}
            onClick={() => {
              setError(null);
              adopt.mutate(
                { ids, reason: why },
                {
                  onSuccess: () => {
                    setPicked(new Set());
                    setReason("");
                  },
                  onError: (e) => setError(errorDetail(e, "Adopt refused")),
                },
              );
            }}
          >
            Adopt {ids.length} proposals
          </Button>
        </div>
      )}
      {error && (
        <p role="alert" className="mt-1 text-small text-danger" data-testid="batch-error">
          {error}
        </p>
      )}
      {dismissing && <DismissSheet p={dismissing} projectId={activeId} onClose={() => setDismissing(null)} />}
    </section>
  );
}

/**
 * The Proposals window (GRPH-2072): open proposals, then the latest import run's report. It sits
 * in a side sheet beside the stage map, never above it, and scrolls inside itself.
 */
export function ProposalsSheet({
  stageFilter,
  onClearFilter,
  onClose,
  returnTo,
}: {
  stageFilter: string | null;
  onClearFilter: () => void;
  onClose: () => void;
  returnTo?: React.RefObject<HTMLElement | null>;
}) {
  const { activeId } = useProjectCtx();
  const { data: proposals } = useRuleProposals(activeId);
  const { data: dismissed } = useDismissedProposals(activeId);
  const { data: guidance } = useRuleGuidance(activeId, "open");
  const empty =
    !(proposals ?? []).some((p) => p.status === "open") &&
    !(guidance ?? []).some((g) => g.status === "open") &&
    !(dismissed ?? []).length;
  return (
    <Sheet label="Proposals" kicker="PROPOSED RULES" title="Proposals" onClose={onClose} returnTo={returnTo} testId="proposals-sheet">
      <ProposalsStrip stageFilter={stageFilter} onClearFilter={onClearFilter} />
      {empty && (
        <p className="text-small text-muted" data-testid="proposals-empty">
          No open proposals.
        </p>
      )}
      <ImportReport />
    </Sheet>
  );
}

/** The open-proposal count for the header button: open rule proposals plus open guidance (GRPH-2137). */
export function useOpenProposalCount(projectId: string): number | undefined {
  const { data } = useRuleProposals(projectId);
  const { data: guidance } = useRuleGuidance(projectId, "open");
  if (data === undefined && guidance === undefined) return undefined;
  return (data ?? []).filter((p) => p.status === "open").length + (guidance ?? []).filter((g) => g.status === "open").length;
}
