import * as React from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import type { CloseReadiness, ClosePrdBody, StaleFinalCheck } from "@/lib/api";
import { useClosePrd, useCloseReadiness } from "@/lib/queries";
import type { Prd } from "@/lib/types";

import { errText, useCanWriteProject } from "./SpecReaderView";

/** Why a reviewed spec has no final check that counts: none at all, or one of another version. */
export function finalCheckGap(slug: string, stale?: StaleFinalCheck): string {
  if (!stale) return `No final check for ${slug}`;
  return `The final check of ${slug} read version ${stale.checked_version || "unknown"}, ` +
    `and this PRD approved ${stale.version || "unknown"}`;
}

type Where = "deferred" | "item" | "prd";
const WHERE: { id: Where; label: string }[] = [
  { id: "deferred", label: "Defer, with a reason" },
  { id: "item", label: "Promote to an item" },
  { id: "prd", label: "Promote to a new PRD" },
];
const FIELD = "rounded-[8px] border border-control bg-surface-2 px-2 py-[4px] text-[12px] text-fg-2";

/** "Close PRD", for a person who can write to an approved PRD (GRPH-3475). Closing is a
 *  person's act when a final-check rule differs or was not verified: the dialog names each
 *  such rule and takes the person's decision on it, which the server records with their name.
 *  What can be closed is read when the dialog opens, so the page itself asks nothing more. */
export function PrdClosePanel({ prd, refresh }: { prd: Prd; refresh: () => void }) {
  const canWrite = useCanWriteProject(prd.project_id);
  const [open, setOpen] = React.useState(false);
  if (prd.status !== "approved" || !canWrite) return null;
  return (
    <div data-testid="prd-close">
      <Button size="sm" variant="outline" onClick={() => setOpen(true)} data-testid="prd-close-open">
        Close PRD
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent data-testid="prd-close-dialog" className="max-h-[85vh] max-w-lg overflow-y-auto">
          <DialogHeader>
            <DialogTitle>Close PRD</DialogTitle>
            <DialogDescription>Closing is final. A closed PRD takes no edits.</DialogDescription>
          </DialogHeader>
          {open && <CloseForm prdId={prd.id} onDone={() => { setOpen(false); refresh(); }} />}
        </DialogContent>
      </Dialog>
    </div>
  );
}

function CloseForm({ prdId, onDone }: { prdId: string; onDone: () => void }) {
  const ready = useCloseReadiness(prdId, true);
  const close = useClosePrd(prdId);
  const [where, setWhere] = React.useState<Record<string, Where>>({});
  const [reason, setReason] = React.useState<Record<string, string>>({});
  const [decision, setDecision] = React.useState<Record<string, string>>({});
  const [err, setErr] = React.useState("");

  if (ready.isLoading) return <p className="text-small text-muted" data-testid="prd-close-loading">Reading what is outstanding…</p>;
  if (ready.isError || !ready.data) {
    return (
      <div className="text-small" data-testid="prd-close-unread">
        <p>Whether this PRD can close could not be read, so it is not closed.</p>
        <Button size="sm" variant="outline" className="mt-2" onClick={() => void ready.refetch()}>Retry</Button>
      </div>
    );
  }
  const r: CloseReadiness = ready.data;
  const stale = new Map((r.final_check_stale ?? []).map((s) => [s.slug, s]));
  const missing = r.final_check_missing ?? [];
  const sections = r.undispositioned ?? [];
  // One decision per rule: the server keys a decision by the rule's text.
  const rules = (r.unresolved_rules ?? []).filter(
    (u, i, all) => all.findIndex((o) => o.rule === u.rule) === i);
  const undecided =
    sections.some((s) => (where[s] ?? "deferred") === "deferred" && !(reason[s] ?? "").trim()) ||
    rules.some((u) => !(decision[u.rule] ?? "").trim());
  const held = !r.can_close || missing.length > 0;

  async function submit() {
    setErr("");
    const body: ClosePrdBody = {
      dispositions: sections.map((s) => {
        const w = where[s] ?? "deferred";
        return w === "deferred"
          ? { section: s, disposition: "deferred" as const, reason: (reason[s] ?? "").trim() }
          : { section: s, disposition: "promoted" as const, promote_to: w };
      }),
      rule_decisions: rules.map((u) => ({ rule: u.rule, decision: (decision[u.rule] ?? "").trim() })),
    };
    try {
      await close.mutateAsync(body);
      onDone();
    } catch (e) {
      setErr(errText(e));
    }
  }

  return (
    <div className="flex flex-col gap-4 text-small">
      {!r.can_close && <p data-testid="prd-close-blocked">This PRD cannot close yet: {r.blocked_on}</p>}
      {missing.map((slug) => (
        <p key={slug} data-testid="prd-close-no-check">
          {finalCheckGap(slug, stale.get(slug))}. A reviewer records it before this PRD can close.
        </p>
      ))}
      {sections.length > 0 && (
        <section data-testid="prd-close-sections">
          <h3 className="text-[13px] font-medium">Sections with nothing delivered</h3>
          <p className="text-muted">Say where each one goes.</p>
          <ul className="mt-2 flex flex-col gap-3">
            {sections.map((s) => (
              <li key={s} className="flex flex-col gap-1" data-testid="prd-close-section">
                <span>{s}</span>
                <select
                  aria-label={`What happens to ${s}`}
                  className={FIELD}
                  value={where[s] ?? "deferred"}
                  onChange={(ev) => setWhere({ ...where, [s]: ev.target.value as Where })}
                >
                  {WHERE.map((w) => <option key={w.id} value={w.id}>{w.label}</option>)}
                </select>
                {(where[s] ?? "deferred") === "deferred" && (
                  <Input
                    aria-label={`Reason for deferring ${s}`}
                    placeholder="Reason"
                    value={reason[s] ?? ""}
                    onChange={(ev) => setReason({ ...reason, [s]: ev.target.value })}
                  />
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
      {rules.length > 0 && (
        <section data-testid="prd-close-rules">
          <h3 className="text-[13px] font-medium">Rules that differ or were not verified</h3>
          <p className="text-muted">
            The final check could not show these rules are met. Your decision on each is recorded with your name.
          </p>
          <ul className="mt-2 flex flex-col gap-3">
            {rules.map((u) => (
              <li key={u.rule} className="flex flex-col gap-1" data-testid="prd-close-rule">
                <span>{u.rule}</span>
                <span className="text-muted">
                  {u.verdict === "differs" ? "Differs from the code" : "Not verified"} in {u.slug}
                </span>
                <Input
                  aria-label={`Decision on ${u.rule}`}
                  placeholder="What you decided"
                  value={decision[u.rule] ?? ""}
                  onChange={(ev) => setDecision({ ...decision, [u.rule]: ev.target.value })}
                />
              </li>
            ))}
          </ul>
        </section>
      )}
      {r.can_close && r.disclosure && <p className="text-muted" data-testid="prd-close-disclosure">{r.disclosure}</p>}
      {err && <p role="alert" className="text-red-500" data-testid="prd-close-error">{err}</p>}
      <div className="flex justify-end">
        <Button
          size="sm" onClick={() => void submit()} data-testid="prd-close-submit"
          disabled={held || undecided || close.isPending}
          title={held ? "This PRD cannot close yet" : undecided ? "Decide every section and rule first" : undefined}
        >
          Close PRD
        </Button>
      </div>
    </div>
  );
}
