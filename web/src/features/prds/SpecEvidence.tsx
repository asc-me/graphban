import * as React from "react";

import { Button } from "@/components/ui/button";
import type { SpecDesignEvidence, SpecEvidenceSecurity, SpecRuleCheck, SpecTodo } from "@/lib/api";
import { boxIds } from "@/lib/diagram-edit";
import { useSpecCauseActions, type useSpecCauses, useSpecDesignEvidence, type useSpecDesignSummary, useSpecReview, useSpecStackIds } from "@/lib/queries";
import { type CauseActions, SpecCauseTags } from "./SpecCause";
import { api } from "@/lib/api";
import { ReviewLevelControls } from "./SpecSecurityReview";
import { useQueryClient } from "@tanstack/react-query";

/** GRPH-3464 (GRPH-P160 S7): the Evidence tab of a live spec. Reports only (D2): nothing here
 *  blocks an approval or a sign-off. An unknown result is a thing to do, never a pass. */

const LEVEL_TAG = { enforce: "Enforced", observe: "Observing", report: "Reports only" } as const;

const STACK_PREFIX = /^(app|infra|ext):/;

/** The spec a match-view name belongs to. Stack ids (`app:web`) are not spec boxes. */
export function specOfBox(name: string): string | null {
  if (!name.includes(":") || STACK_PREFIX.test(name)) return null;
  return name.slice(0, name.indexOf(":"));
}

function bareBox(box: string): string {
  return box.includes(":") ? box.slice(box.indexOf(":") + 1) : box;
}

/** Add `lines` inside the architecture fence of `body` that holds `box`, replacing any
 *  line that already links or excuses the same box. A box from another spec is left
 *  alone. Exported for tests. */
export function addDiagramLines(body: string, lines: string[], box?: string, slug?: string): string {
  if (box && slug) {
    const owner = specOfBox(box);
    if (owner && owner !== slug) return body;
  }
  const fence = /```mermaid\n([\s\S]*?)```/g;
  const fences: RegExpExecArray[] = [];
  for (let m = fence.exec(body); m; m = fence.exec(body)) fences.push(m);
  if (!fences.length) return body;
  const isArch = (m: RegExpExecArray) => /%%\s*type:\s*architecture/.test(m[1]);
  let hit: RegExpExecArray | null = null;
  if (box) {
    const bare = bareBox(box);
    hit = fences.find((m) => isArch(m) && boxIds(m[1]).includes(bare))
      ?? fences.find((m) => boxIds(m[1]).includes(bare))
      ?? null;
    if (!hit) return body;
  } else {
    hit = fences.find(isArch) ?? fences[0];
  }
  let inner = hit[1];
  if (box) {
    const bare = bareBox(box);
    const esc = bare.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    inner = inner.split("\n").filter((l) => !new RegExp(`^\\s*%%\\s*(stack|off-map)\\s+${esc}\\s*:`).test(l)).join("\n");
  }
  inner = inner.replace(/\n*$/, "\n") + lines.join("\n") + "\n";
  return body.slice(0, hit.index) + "```mermaid\n" + inner + "```" + body.slice(hit.index + hit[0].length);
}

const STATE_ICON = { ok: "✓", warn: "!", bad: "×", unknown: "?" } as const;
type Tone = keyof typeof STATE_ICON;
const TONE_CLASS: Record<Tone, string> = {
  ok: "text-fg-2", warn: "text-amber-500", bad: "text-st-blocked", unknown: "text-muted",
};

function State({ tone, say, testid }: { tone: Tone; say: string; testid: string }) {
  return (
    <p className={`flex gap-2 text-[13px] font-medium ${TONE_CLASS[tone]}`} data-testid={testid} data-tone={tone}>
      <span aria-hidden="true">{STATE_ICON[tone]}</span><span>{say}</span>
    </p>
  );
}

const TAG_CLASS: Record<keyof typeof LEVEL_TAG, string> = {
  enforce: "rounded border border-fg bg-fg px-1.5 py-0.5 text-[10.5px] font-semibold text-bg",
  observe: "rounded border border-solid border-fg-2 px-1.5 py-0.5 text-[10.5px] text-fg-2",
  report: "rounded border border-dashed border-line-2 px-1.5 py-0.5 text-[10.5px] text-muted",
};

function Tag({ level }: { level: keyof typeof LEVEL_TAG }) {
  return (
    <span className={TAG_CLASS[level]} data-testid="level-tag" data-level={level}>
      {LEVEL_TAG[level]}
    </span>
  );
}

function Check({ id, title, level, note, children }: { id: string; title: string; level?: keyof typeof LEVEL_TAG; note?: string; children: React.ReactNode }) {
  return (
    <section id={`se-${id}`} data-testid={`check-${id}`} className="grid gap-2 border-t border-line py-4 sm:grid-cols-[180px_minmax(0,1fr)]">
      <div>
        <h3 className="text-[13px] font-medium">{title}</h3>
        {level && <div className="mt-1.5"><Tag level={level} /></div>}
        {note && <p className="mt-1.5 text-small text-muted" data-testid={`${id}-note`}>{note}</p>}
      </div>
      <div className="min-w-0 space-y-2">{children}</div>
    </section>
  );
}

function Clears({ text }: { text: string }) {
  return <p className="text-small text-muted" data-testid="done-when"><b>Done when:</b> {text}</p>;
}

function Gaps({ title, note, items }: { title: string; note: string; items: string[] }) {
  if (!items.length) return null;
  return (
    <div data-testid="gap-group">
      <p className="text-small font-medium">{title} ({items.length})</p>
      <p className="text-small text-muted">{note}</p>
      <ul className="ml-4 list-disc text-small">{items.map((i) => <li key={i}>{i}</li>)}</ul>
    </div>
  );
}

function approvalSay(a: SpecDesignEvidence["approval"]): { tone: Tone; say: string; clears: string } {
  switch (a.status) {
    case "verified": return { tone: "ok", say: "Approved by someone who did not write it", clears: "" };
    case "by_author": return { tone: "warn", say: "Approved by the person who wrote it", clears: "someone who did not write it accepts a version." };
    case "unknown": return { tone: "unknown", say: "Nobody is recorded as the approver", clears: "a new version is accepted." };
    case "commit_unverified": return { tone: "warn", say: "The commit couldn't be confirmed", clears: "the commit is on the default branch." };
    default: return { tone: "unknown", say: "A diagram line can't be read, so approval isn't judged", clears: "the unreadable line is fixed." };
  }
}

function currencySay(c: SpecDesignEvidence["currency"]): { tone: Tone; say: string; clears: string } {
  switch (c.status) {
    case "current": return { tone: "ok", say: "Nothing has changed since the last review", clears: "" };
    case "changed": return { tone: "warn", say: "The system changed since the last review", clears: "you record that the design is still correct, or a corrected version is accepted." };
    case "overdue": return { tone: "warn", say: "The review is overdue", clears: "you record that the design is still correct." };
    default: return { tone: "unknown", say: "Can't tell whether the system changed", clears: "the Stack map is up to date." };
  }
}

function missingLabel(x: { labelled: boolean; auth?: string | null; transit: string | null }): string {
  if (x.labelled) return "";
  const noAuth = !x.auth, noTransit = !x.transit;
  if (noAuth && noTransit) return "no sign-in or encryption label";
  if (noAuth) return "no sign-in label";
  return "no encryption label";
}

function keyNames(rules: SpecRuleCheck[], level: "enforce" | "observe"): string {
  const named = rules.filter((r) => r.level === level).map((r) => r.rule);
  if (!named.length) return "No rules";
  const head = named.length === 1 ? `1 rule: ${named[0]}` : `${named.length} rules: ${named.join("; ")}`;
  return level === "enforce"
    ? `${head}. A sign-off that breaks it is refused.`
    : `${head}. Breaking it is recorded, but nothing is refused.`;
}

const SECURITY_ENFORCED = "Security review: an open critical or high finding, or a required review that is missing or not independent, holds approval. A rule that differs holds a sign-off.";

function enforceKey(rules: SpecRuleCheck[], secEnforced: boolean): string {
  const named = keyNames(rules, "enforce");
  if (!secEnforced) return named;
  return named === "No rules" ? SECURITY_ENFORCED : `${named} ${SECURITY_ENFORCED}`;
}

const TODO_SECTION: Record<string, string> = {
  accept_version: "se-approval", independent_approval: "se-approval", settle_commit: "se-approval",
  still_correct: "se-current", update_map: "se-match", settle_match: "se-match", fix_line: "se-match",
  fix_labels: "se-labels", change_rule_level: "se-rules", add_check: "se-rules", run_scan: "se-rules",
  fix_rule: "se-rules", security_review: "se-review",
};

const TODO_BUTTON: Record<string, string> = {
  accept_version: "See the approval", independent_approval: "See the approval", settle_commit: "See the commit",
  still_correct: "Review the change", update_map: "See the match", settle_match: "See the differences",
  fix_line: "See the match", fix_labels: "See the labels", change_rule_level: "See the rule",
  add_check: "See the rule", run_scan: "See the rule", fix_rule: "See the rule",
  security_review: "See the review",
};

function securitySay(s: SpecEvidenceSecurity | undefined): { tone: Tone; say: string; clears: string; why: string } {
  if (!s) return { tone: "unknown", say: "The security review could not be read", clears: "the review and its setting can be read.", why: "" };
  const matched = s.matched.length ? `Matched: ${s.matched.join(", ")}.` : "Nothing matched.";
  if (s.status === "turned_off") {
    const who = s.set_by || "someone";
    const when = s.set_at ? ` on ${s.set_at.slice(0, 10)}` : "";
    return { tone: "unknown", say: "Turned off", clears: "", why: `Turned off by ${who}${when}: “${s.reason}”. ${matched}` };
  }
  if (s.status === "reviewed") {
    const r = s.review.status === "Reviewed" ? s.review : null;
    return { tone: "ok", say: r ? `Reviewed at ${r.spec_version}` : "Reviewed", clears: "", why: matched };
  }
  if (s.status === "not_required") {
    return { tone: "ok", say: "Not required", clears: "", why: matched };
  }
  const say = s.not_independent ? "Needed: the review of this version is not independent" : "Needed, and not done yet";
  return { tone: "warn", say, clears: "an independent reviewer has reviewed this version.", why: matched };
}

/** What clears the open checks of the Rules section, naming only the kinds that are open.
 *  Only a failing `rule` check clears by being set to enforce; every other failing check
 *  clears when the check itself passes. */
function rulesClears(rules: SpecRuleCheck[]): string {
  const parts: string[] = [];
  const failingRule = rules.some((r) => r.status === "failing" && r.check?.startsWith("rule "));
  const failingOther = rules.some((r) => r.status === "failing" && !r.check?.startsWith("rule "));
  const stale = rules.some((r) => r.status === "stale");
  const unchecked = rules.some((r) => r.status === "unchecked");
  if (failingRule) parts.push("every failing rule check is set to enforce");
  if (failingOther) parts.push("every other failing check passes");
  if (stale) parts.push("every scan is up to date");
  if (unchecked) parts.push("every rule that needs a check has a check, or is left as a statement");
  return parts.join(", ");
}

function RuleRow({ r }: { r: SpecRuleCheck }) {
  const tone: Tone = r.status === "passing" ? "ok" : r.status === "failing" ? "bad" : "unknown";
  const word = { passing: "Passing", failing: "Failing", stale: "Out of date", unchecked: "No check" }[r.status];
  return (
    <li className="flex flex-wrap items-baseline gap-2" data-testid="rule-row" data-status={r.status}>
      <span className={TONE_CLASS[tone]}><span aria-hidden="true">{STATE_ICON[tone]}</span> {word}</span>
      <span className="min-w-0 flex-1">{r.rule}{r.reason ? <span className="text-muted"> — {r.reason}</span> : null}</span>
      <Tag level={r.level} />
    </li>
  );
}

type Pending = { text: string; lines: string[]; box?: string }[];

/** The whole tab. `onSave` saves the edited diagram text as a correction; `onReview` records
 *  "still correct" for a commit. Both are absent for a member who cannot edit. */
export function SpecEvidenceView({ ev, canEdit, stackIds = [], onSave, onReview, reviewing, defaultCommit = "", reviewControls, causeActions }: {
  ev: SpecDesignEvidence; canEdit: boolean; stackIds?: { id: string; label: string }[];
  onSave?: (lines: Pending) => Promise<string | void>; onReview?: (commit: string) => Promise<void>;
  reviewing?: boolean; defaultCommit?: string; reviewControls?: React.ReactNode; causeActions?: CauseActions;
}) {
  const [pending, setPending] = React.useState<Pending>([]);
  const [saved, setSaved] = React.useState("");
  const [showLines, setShowLines] = React.useState(false);
  const [open, setOpen] = React.useState<{ box: string; kind: "link" | "ex" } | null>(null);
  const [pick, setPick] = React.useState("");
  const [reason, setReason] = React.useState("");
  const [revOpen, setRevOpen] = React.useState(false);
  const [commit, setCommit] = React.useState(defaultCommit);
  const [otherCommit, setOtherCommit] = React.useState(!defaultCommit);
  const [err, setErr] = React.useState("");

  const ap = approvalSay(ev.approval), cu = currencySay(ev.currency);
  const n = ev.todo_count;
  const m = ev.match;
  const lab = ev.labels;
  const canReview = canEdit && !!onReview && (ev.currency.status === "changed" || ev.currency.status === "overdue");
  const none = <span className="text-small text-muted" data-testid="needs-editor">Needs someone who can edit</span>;

  const button = (t: SpecTodo) => {
    if (!canEdit) return none;
    const section = TODO_SECTION[t.key];
    if (!section) return null;
    return (
      <Button size="sm" data-testid="todo-button" onClick={() => {
        if (t.key === "still_correct" && canReview) setRevOpen(true);
        document.getElementById(section)?.scrollIntoView?.({ block: "start" });
      }}>{TODO_BUTTON[t.key] ?? "See it"}</Button>
    );
  };

  const add = (box: string, kind: "link" | "ex", why = "") => {
    const owner = specOfBox(box);
    if (owner && owner !== ev.slug) return;
    const bare = bareBox(box);
    const isBox = owner === ev.slug;
    const line = kind === "link" ? `%% stack ${bare}: ${pick}`
      : isBox ? `%% off-map ${bare}: "${why.trim()}"` : `%% undrawn ${box}: "${why.trim()}"`;
    setPending((p) => [...p.filter((x) => x.box !== box), { text: kind === "link" ? `${bare} will link to ${pick}` : `${bare} will be an exception`, lines: [line], box: isBox ? box : undefined }]);
    setOpen(null); setPick(""); setReason("");
  };

  const partActions = (name: string, canLink: boolean) => {
    const owner = specOfBox(name);
    if (owner && owner !== ev.slug) {
      return <span className="ml-2 text-small text-muted" data-testid="other-spec">in spec {owner}</span>;
    }
    if (!canEdit || !onSave || saved) return null;
    if (pending.some((p) => p.box === name || p.lines[0].includes(name))) return null;
    return (
      <span className="ml-2 inline-flex gap-1.5">
        {canLink && <button type="button" className="text-small underline" data-testid="link-part" onClick={() => setOpen({ box: name, kind: "link" })}>Link…</button>}
        <button type="button" className="text-small underline" data-testid="excuse-part" onClick={() => setOpen({ box: name, kind: "ex" })}>Declare an exception…</button>
      </span>
    );
  };

  const partList = (title: string, note: string, items: string[], canLink: boolean) => items.length ? (
    <div data-testid="gap-group">
      <p className="text-small font-medium">{title} ({items.length})</p>
      <p className="text-small text-muted">{note}</p>
      <ul className="ml-4 list-disc text-small">
        {items.map((i) => (
          <li key={i}>{i}{partActions(i, canLink)}
            {open?.box === i && (
              <div className="mt-1 space-y-1" data-testid="part-form">
                {open.kind === "link" ? (
                  <select aria-label="Stack part" value={pick} onChange={(e) => setPick(e.target.value)} className="rounded border border-control bg-surface-2 p-1 text-small">
                    <option value="">Choose a recorded part</option>
                    {stackIds.map((s) => <option key={s.id} value={s.id}>{s.label} ({s.id})</option>)}
                  </select>
                ) : (
                  <input aria-label="Reason" value={reason} onChange={(e) => setReason(e.target.value)} placeholder={`Why is “${i}” an exception?`} className="w-full rounded border border-control bg-surface-2 p-1 text-small" />
                )}
                <div className="flex gap-2">
                  <Button size="sm" disabled={open.kind === "link" ? !pick : !reason.trim()} onClick={() => add(i, open.kind, reason)} data-testid="part-confirm">Add to the correction</Button>
                  <Button size="sm" variant="ghost" onClick={() => setOpen(null)}>Cancel</Button>
                </div>
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  ) : null;

  const save = async () => {
    setErr("");
    try {
      const r = await onSave!(pending);
      setSaved(typeof r === "string" && r ? r : "a correction");
      setPending([]); setShowLines(false);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Could not save the correction");
    }
  };

  const secEnforced = ev.levels?.security_review === "enforce";
  const held = ev.todo.filter((t) => t.blocking);
  const heldWhat = [ev.holds?.approval.length ? "approving this spec" : "", ev.holds?.signoff.length ? "signing off work" : ""].filter(Boolean).join(" and ");
  const heldVerb = ev.holds?.approval.length && ev.holds?.signoff.length ? "are held" : "is held";
  const blockLine = held.length > 0
    ? `Security review is set to enforce: ` + (heldWhat ? `${heldWhat} ${heldVerb} until the rows marked Blocking are cleared.` : "the rows marked Blocking are held.")
    : n === 0 ? "Every check is clear." : "None of this blocks anything. Specs can still be approved and work signed off while it is open.";
  return (
    <div className="space-y-1" data-testid="spec-evidence">
      <h2 className="text-[18px] font-semibold" data-testid="evidence-headline">
        {n === 0 ? "Nothing to do" : n === 1 ? "1 thing to do" : `${n} things to do`}
      </h2>
      <p className="text-muted" data-testid="evidence-blocking">
        {blockLine}
      </p>
      {n > 0 && (
        <ol className="mt-3 divide-y divide-line rounded-[12px] border border-line-2 px-4" data-testid="todo-list">
          {ev.todo.map((t, i) => (
            <li key={`${t.key}-${i}`} className="flex flex-wrap items-start gap-3 py-3" data-testid="todo-row" data-key={t.key}>
              <span className="text-muted tabular-nums max-sm:hidden">{i + 1}.</span>
              <div className="min-w-0 flex-1 max-sm:basis-full">
                <p className="font-medium">{t.action}{t.blocking && <span className="ml-2 rounded border px-1 text-[10.5px]">Blocking</span>}</p>
                <p className="text-small text-muted">{t.why}</p>
                <div className="mt-1 flex flex-wrap items-center gap-1.5" data-testid="todo-tags">
                  <span className={`inline-block rounded px-1.5 py-0.5 text-[10.5px] ${t.who === "agent" ? "border border-accent text-accent" : "border border-solid border-line-3 text-fg-2"}`} data-testid="who-tag" data-who={t.who}>
                    {t.who === "agent" ? "Agent can do this" : "Needs a person"}
                  </span>
                  {(ev.causes?.length ?? 0) > 0 && (t.key === "settle_match" || t.key === "fix_labels") && (
                    <SpecCauseTags causes={ev.causes ?? []} need={t.key === "fix_labels" ? "label" : "spec"} actions={canEdit ? causeActions : undefined} />
                  )}
                </div>
              </div>
              {button(t)}
            </li>
          ))}
        </ol>
      )}

      <section className="py-4" data-testid="enforced-key">
        <h2 className="mb-2 text-lead font-medium">What is enforced</h2>
        <dl className="grid grid-cols-[110px_minmax(0,1fr)] gap-y-1 text-small">
          <dt><Tag level="enforce" /></dt><dd data-testid="key-enforce">{enforceKey(ev.rules.rules, secEnforced)}</dd>
          <dt><Tag level="observe" /></dt><dd data-testid="key-observe">{keyNames(ev.rules.rules, "observe")}</dd>
          <dt><Tag level="report" /></dt><dd>Approval, up to date, matches the system, security labels{secEnforced ? "" : ", security review"} and the other rule checks. They show problems and never refuse anything.</dd>
        </dl>
      </section>

      <Check id="approval" title="Approval" level="report">
        <State tone={ap.tone} say={ap.say} testid="approval-state" />
        {ap.clears && <Clears text={ap.clears} />}
        <dl className="grid grid-cols-[96px_minmax(0,1fr)] gap-x-3 gap-y-1 text-small">
          <dt className="text-muted">Approved by</dt><dd>{ev.approval.approver ?? "Not recorded"}</dd>
          <dt className="text-muted">Written by</dt><dd>{ev.approval.authors.map((a) => a ?? "unknown").join(", ") || "unknown"}</dd>
          <dt className="text-muted">Commit</dt>
          <dd data-testid="approval-commit">{ev.approval.commit || "none recorded"}{ev.approval.commit_state === "unverified" && ev.approval.commit_reason ? ` — ${ev.approval.commit_reason}` : ""}</dd>
        </dl>
        {ev.approval.unreadable_lines > 0 && <p className="text-small text-muted">{ev.approval.unreadable_lines} diagram line(s) can't be read.</p>}
      </Check>

      <Check id="current" title="Up to date" level="report">
        <State tone={cu.tone} say={cu.say} testid="currency-state" />
        {cu.clears && <Clears text={cu.clears} />}
        <p className="text-small text-muted">{ev.currency.reviewed_at ? `Last reviewed ${ev.currency.reviewed_at.slice(0, 10)}.` : ev.currency.reason}</p>
        {ev.currency.added.length > 0 && <p className="text-small" data-testid="currency-added">Added since: {ev.currency.added.join(", ")}</p>}
        {ev.currency.removed.length > 0 && <p className="text-small" data-testid="currency-removed">Removed since: {ev.currency.removed.join(", ")}</p>}
        {canReview && !revOpen && <Button size="sm" onClick={() => setRevOpen(true)} data-testid="still-correct-open">It is still correct</Button>}
        {revOpen && (
          <div className="space-y-2 rounded-[10px] border border-line-2 p-3" data-testid="review-panel">
            <p className="text-small">This records that the design is right as it stands, at this commit. It makes no new version and leaves the text as it is.</p>
            {commit && !otherCommit ? (
              <p className="text-small"><span className="font-mono" data-testid="review-commit-text">{commit}</span> <span className="text-muted">the newest known commit</span></p>
            ) : (
              <>
                {!defaultCommit && <p className="text-small text-muted" data-testid="review-commit-unknown">The newest commit is unknown. Name the commit this design is still correct at.</p>}
                <label className="block text-small">Commit
                  <input value={commit} onChange={(e) => setCommit(e.target.value)} data-testid="review-commit" className="ml-2 rounded border border-control bg-surface-2 p-1 font-mono text-small" />
                </label>
              </>
            )}
            <div className="flex flex-wrap gap-2">
              <Button size="sm" disabled={!commit.trim() || reviewing} data-testid="review-record"
                onClick={async () => { try { await onReview!(commit.trim()); setRevOpen(false); } catch (e) { setErr(e instanceof Error ? e.message : "Could not record the review"); } }}>
                Record: still correct
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setRevOpen(false)}>Cancel</Button>
              {commit && !otherCommit && <Button size="sm" variant="ghost" data-testid="review-other-commit" onClick={() => setOtherCommit(true)}>Use another commit</Button>}
            </div>
          </div>
        )}
      </Check>

      <Check id="match" title="Matches the system" level="report">
        <p className="text-small text-muted">Measured over all live specs together.</p>
        {m.status !== "measured" ? (
          <>
            <State tone="unknown" say={m.status === "no_map" ? "No Stack map to compare with" : m.status === "map_stale" ? "The Stack map is behind the code" : "Not compared: a diagram line can't be read"} testid="match-state" />
            <Clears text={m.status === "incomplete" ? "the unreadable line is fixed." : "the Stack map exists and is up to date."} />
            {m.reason && <p className="text-small text-muted">{m.reason}</p>}
          </>
        ) : (() => {
          const c = m.counts!;
          const diffs = c.components_recorded_not_drawn + c.components_drawn_not_recorded + c.components_unlinked + c.components_unresolved
            + c.connections_recorded_not_drawn + c.connections_drawn_not_recorded + m.connections!.unlinked;
          return (
            <>
              <State tone={diffs ? "warn" : "ok"} say={diffs ? `${diffs} differences between the design and the system` : "The design and the system match"} testid="match-state" />
              {diffs > 0 && <Clears text="every part is linked or excused, and every connection is in both." />}
              <p className="text-small text-muted" data-testid="match-counts">{c.components_matched} parts match · {c.connections_matched} connections match · {c.exceptions} exceptions</p>
              {partList("In the system, not in the design", "Draw it, or say why it is left out.", m.components!.recorded_not_drawn, false)}
              {partList("In the design, not in the system", "Link it to the right part, or say why it is not in the map.", m.components!.drawn_not_recorded, true)}
              {partList("Drawn, but not linked", "Choose which recorded part it is, or say why it is not in the map. Graphban never guesses from the name.", m.components!.unlinked, true)}
              <Gaps title="Connections only in the system" note="Draw them in the design." items={m.connections!.recorded_not_drawn} />
              <Gaps title="Connections only in the design" note="Remove it, or update the Stack map if it is real." items={m.connections!.drawn_not_recorded} />
              {m.connections!.unlinked > 0 && <p className="text-small text-muted" data-testid="conn-unlinked">{m.connections!.unlinked} connections can't be compared yet: nothing to do until both ends are linked.</p>}
              <Gaps title="Connections drawn differently" note="Nothing to do for the match. See Security labels for an encryption problem." items={m.connections!.protocol_differences.map((d) => `${d.connection}: drawn ${d.drawn}, recorded ${d.recorded}`)} />
              <Gaps title="Exceptions" note="Declared on purpose." items={[...m.exceptions!.off_map.map((e) => `${e.box}: ${e.reason}`), ...m.exceptions!.undrawn.map((e) => `${e.id}: ${e.reason}`)]} />
            </>
          );
        })()}
      </Check>

      <Check id="labels" title="Security labels" level="report">
        <p className="text-small text-muted">Measured over all live specs together.</p>
        {lab.status !== "measured" ? (
          <>
            <State tone="unknown" say="Not counted: a diagram line can't be read" testid="labels-state" />
            <Clears text="the unreadable line is fixed." />
          </>
        ) : (() => {
          const c = lab.counts;
          const bad = c.crossings_contradicted, missing = c.crossings_unlabelled + (c.stores - c.stores_labelled);
          return (
            <>
              <State tone={bad ? "bad" : missing ? "warn" : "ok"} testid="labels-state"
                say={bad || missing ? `${bad} label${bad === 1 ? " disagrees" : "s disagree"} with the system, ${missing} missing` : "Every crossing and data store is labelled"} />
              {(bad || missing) ? <Clears text="every crossing has a sign-in and an encryption label that agrees with the system, and every data store says what it holds." /> : null}
              <p className="text-small text-muted" data-testid="labels-counts">{c.crossings_labelled} of {c.crossings} crossings labelled · {c.stores_labelled} of {c.stores} data stores labelled</p>
              <Gaps title="Disagree with the system" note="Labelled as encrypted, but the Stack map records plain HTTP." items={lab.crossings.filter((x) => x.contradicted).map((x) => x.connection)} />
              <Gaps title="Crossings without a label" note="Add the missing sign-in or encryption label." items={lab.crossings.filter((x) => !x.labelled).map((x) => `${x.connection}: ${missingLabel(x)}`)} />
              <Gaps title="Data stores that don't say what they hold" note="Add a data label." items={lab.stores.filter((x) => !x.labelled).map((x) => x.box)} />
            </>
          );
        })()}
      </Check>

      <Check id="rules" title="Rules" note="Each rule shows its own level">
        {ev.rules.rules.length === 0 ? <p className="text-small text-muted" data-testid="rules-none">This spec has no rules with a check.</p> : (
          <>
            <State tone={ev.rules.counts.failing ? "bad" : ev.rules.counts.stale || ev.rules.counts.unchecked ? "unknown" : "ok"} testid="rules-state"
              say={ev.rules.counts.passing === ev.rules.counts.rules ? `All ${ev.rules.counts.rules} rules pass` : `${ev.rules.counts.passing} of ${ev.rules.counts.rules} rules pass`} />
            {(() => {
              const clears = rulesClears(ev.rules.rules);
              return clears ? <Clears text={clears} /> : null;
            })()}
            <ul className="space-y-1.5 text-small" data-testid="rules-list">{ev.rules.rules.map((r, i) => <RuleRow key={i} r={r} />)}</ul>
          </>
        )}
      </Check>

      {(() => {
        const sr = securitySay(ev.security_review);
        return (
          <Check id="review" title="Security review" level={ev.levels?.security_review === "enforce" ? "enforce" : "report"}>
            <State tone={sr.tone} say={sr.say} testid="security-review-state" />
            {sr.clears && <Clears text={sr.clears} />}
            {sr.why && <p className="text-small text-muted" data-testid="security-review-why">{sr.why}</p>}
            {reviewControls}
          </Check>
        );
      })()}

      {pending.length > 0 && (
        <div role="status" className="sticky bottom-0 mt-3 space-y-2 rounded-[10px] border border-line-2 bg-surface-2 p-3" data-testid="pending-bar">
          <p className="font-medium">{pending.length === 1 ? "1 change to the diagram" : `${pending.length} changes to the diagram`}</p>
          <p className="text-small text-muted">Saved as a correction. The live version {ev.spec_version} stays as it is until someone accepts it.</p>
          {showLines && <pre className="whitespace-pre-wrap rounded bg-surface p-2 font-mono text-small" data-testid="pending-lines">{pending.flatMap((p) => p.lines).join("\n")}</pre>}
          <div className="flex gap-2">
            <button type="button" className="text-small underline" aria-expanded={showLines} onClick={() => setShowLines((v) => !v)} data-testid="see-lines">{showLines ? "Hide the lines" : "See the lines"}</button>
            <Button size="sm" variant="ghost" onClick={() => setPending([])}>Discard</Button>
            <Button size="sm" onClick={save} data-testid="save-correction">Save correction</Button>
          </div>
        </div>
      )}
      {saved && (
        <div role="status" className="mt-3 rounded-[10px] border border-line-2 bg-surface-2 p-3" data-testid="saved-bar">
          <p className="font-medium">Saved as {saved}</p>
          <p className="text-small text-muted">These checks still describe the live version {ev.spec_version}. They change when someone accepts the correction.</p>
        </div>
      )}
      {err && <p role="alert" className="text-small text-st-blocked" data-testid="evidence-error">{err}</p>}
    </div>
  );
}

/** The Evidence tab's container: reads the evidence, saves corrections through the idea save. */
export function SpecEvidence({ projectId, slug, title, body, specVersion, canWrite }: {
  projectId: string; slug: string; title: string; body: string; specVersion: string; canWrite: boolean;
}) {
  const q = useSpecDesignEvidence(projectId, slug);
  const ids = useSpecStackIds(canWrite ? projectId : undefined);
  const review = useSpecReview(projectId, slug);
  const act = useSpecCauseActions(projectId);
  const qc = useQueryClient();
  if (q.isError) {
    return (
      <div data-testid="evidence-failed">
        <p role="alert" className="text-[15px] font-semibold">The evidence couldn't be loaded</p>
        <p className="mt-1 text-muted">This doesn't say whether the checks pass. The spec itself is fine.</p>
        <Button size="sm" className="mt-3" onClick={() => q.refetch()}>Try again</Button>
      </div>
    );
  }
  if (!q.data) return <p className="text-muted" data-testid="evidence-loading">Loading the evidence…</p>;
  return (
    <SpecEvidenceView
      reviewControls={<ReviewLevelControls projectId={projectId} slug={slug} canEdit={canWrite} differingRules={q.data.differing_rules} />}
      ev={q.data} canEdit={canWrite} stackIds={ids.data?.ids ?? []} defaultCommit={q.data.project_head_sha ?? ""}
      reviewing={review.isPending}
      causeActions={{
        decide: (gap, decision) => act.decide.mutateAsync({ gap, decision }),
        file: (gap, local) => act.file.mutateAsync({ gap, local }),
        filePrd: (gap) => act.filePrd.mutateAsync({ gap }),
        report: (gap, title, detail) => act.report.mutateAsync({ gap, title, detail }),
      }}
      onReview={async (c) => { await review.mutateAsync(c); }}
      onSave={async (pending) => {
        let next = body;
        for (const p of pending) next = addDiagramLines(next, p.lines, p.box, slug);
        const r = await api.putIdea(projectId, { slug, title, body: next, base: specVersion });
        qc.invalidateQueries({ queryKey: ["spec-design-summary", projectId] });
        return r.spec_version ? `correction v${r.spec_version}` : "a correction";
      }}
    />
  );
}

const SUMMARY_ROWS: { key: string; title: string; parts: [string, string][] }[] = [
  { key: "approval", title: "Approval", parts: [["verified", "verified"], ["by_author", "by its own author"], ["unknown", "approver unknown"], ["commit_unverified", "commit not confirmed"], ["unreadable", "unreadable"]] },
  { key: "currency", title: "Up to date", parts: [["current", "current"], ["changed", "changed"], ["overdue", "overdue"], ["not_comparable", "can't tell"]] },
  { key: "match", title: "Matches the system", parts: [["components_matched", "parts match"], ["components_recorded_not_drawn", "parts only in the system"], ["components_drawn_not_recorded", "parts only in the design"], ["components_unlinked", "parts not linked"], ["connections_matched", "connections match"], ["connections_recorded_not_drawn", "connections only in the system"], ["connections_drawn_not_recorded", "connections only in the design"], ["exceptions", "exceptions"]] },
  { key: "labels", title: "Security labels", parts: [["labelled", "crossings labelled"], ["contradicted", "disagree with the system"], ["unlabelled", "crossings unlabelled"], ["stores_labelled", "data stores labelled"]] },
  { key: "rules", title: "Rules", parts: [["passing", "passing"], ["failing", "failing"], ["stale", "out of date"], ["unchecked", "no check"]] },
];

/** The Specs page's Design evidence summary: the counts the console is sent, in the same
 *  buckets (GRPH-3464). A failed read says so and never shows zeros. */
export function DesignSummary({ query }: { query: ReturnType<typeof useSpecDesignSummary> }) {
  if (query.isError) {
    return <p role="alert" className="text-small text-muted" data-testid="design-summary-failed">The design evidence couldn't be loaded. This doesn't say whether the checks pass.</p>;
  }
  if (!query.data) return null;
  const sent = query.data.sent;
  return (
    <section className="rounded-[10px] border border-line-2 bg-surface-2 p-3" data-testid="design-summary">
      <h2 className="text-[13px] font-medium">Design evidence</h2>
      <p className="text-small text-muted">The same counts the console is sent. The match and the labels are measured over all live specs together.</p>
      <dl className="mt-2 space-y-1 text-small">
        {SUMMARY_ROWS.map((r) => {
          const got = sent[r.key];
          // `measured` with a counts object; `labels` carries its counts at the top level.
          const src = (r.key === "labels" ? got : got?.counts) as Record<string, unknown> | undefined;
          return (
            <div key={r.key} className="flex flex-wrap gap-x-3" data-testid={`summary-${r.key}`}>
              <dt className="w-40 font-medium">{r.title}</dt>
              <dd className="min-w-0 flex-1">
                {got?.status === "measured" && src
                  ? r.parts.filter(([k]) => typeof src[k] === "number").map(([k, w]) => `${src[k]} ${w}`).join(" · ")
                  : `Unknown: ${(got?.status ?? "not sent").replace(/_/g, " ")}`}
              </dd>
            </div>
          );
        })}
      </dl>
    </section>
  );
}

/** The Specs page's possible causes that are still undecided, and the trails with a missing
 *  step (GRPH-3736). A failed read says so and never shows zeros. */
export function UndecidedCauses({ query }: { query: ReturnType<typeof useSpecCauses> }) {
  if (query.isError) {
    return <p role="alert" className="text-small text-muted" data-testid="causes-failed">The possible causes couldn't be loaded.</p>;
  }
  if (!query.data) return null;
  const { undecided, counts } = query.data;
  return (
    <section className="rounded-[10px] border border-line-2 bg-surface-2 p-3" data-testid="undecided-causes">
      <h2 className="text-[13px] font-medium">Possible causes</h2>
      <p className="text-small text-muted" data-testid="causes-missing">
        {counts.with_missing_step} of {counts.trails} trails have a step that was not recorded.
      </p>
      {undecided.length === 0 ? <p className="text-small" data-testid="causes-none">No possible cause is waiting for a person.</p> : (
        <ul className="mt-2 space-y-1 text-small">
          {undecided.map((u) => (
            <li key={`${u.gap.kind}:${u.gap.key}`} data-testid="undecided-cause"><span className="font-medium">{u.tag}</span> · {u.gap.key}{u.tickets[0] ? ` · ${u.tickets[0].id}` : ""}</li>
          ))}
        </ul>
      )}
    </section>
  );
}
