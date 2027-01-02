import type { SpecSecurityFinding } from "@/lib/api";
import { useState } from "react";
import {
  useAcceptSpecVerdictRisk, useMe, useMembers, useRateSpecFinding, useSetSpecReviewLevel,
  useSpecEnforceHolds, useSpecReviewLevel, useSpecSecurityReview,
} from "@/lib/queries";

/** The last section of a system spec (GRPH-3472): what was reviewed, statements that are not
 *  true, findings and decisions for the owner. Not spec text; recording a review makes no
 *  version. A spec nobody reviewed says "Not reviewed". */
export function SpecSecurityReviewView({ review }: { review: ReturnType<typeof useSpecSecurityReview>["data"] }) {
  if (!review) return null;
  if (review.status === "Not reviewed") {
    return (
      <section data-testid="security-review" className="rounded-[10px] border border-line-2 bg-surface-2 p-3">
        <h2 className="text-[13px] font-medium">Security review</h2>
        <p className="text-small text-muted" data-testid="security-review-status">Not reviewed</p>
      </section>
    );
  }
  const stale = review.spec_version !== review.current_version;
  return (
    <section data-testid="security-review" className="space-y-3 rounded-[10px] border border-line-2 bg-surface-2 p-3">
      <h2 className="text-[13px] font-medium">Security review</h2>
      <div data-testid="security-review-reviewed" className="text-small text-muted">
        Reviewed version {review.spec_version} at commit <code>{review.commit}</code>
        {review.reviewed_at ? ` on ${review.reviewed_at.slice(0, 10)}` : ""}
        {review.model ? ` by ${review.model}` : ""}
        {review.independent ? " (independent)" : " (not independent: at enforce a review that shares only the vendor and model still counts; one that shares an agent or access key does not)"}
      </div>
      {stale && (
        <div data-testid="security-review-stale" className="text-small text-amber-500">
          This review is of version {review.spec_version}; the spec is now {review.current_version}.{" "}
          {review.changed_sections.length
            ? `Sections changed since: ${review.changed_sections.join(", ")}.`
            : "No section text changed."}
        </div>
      )}
      <List title="Statements that are not true" testId="security-not-true"
        rows={review.not_true.map((s) => `“${s.statement}”${s.item_id ? ` — ${s.item_id}` : ""}`)} />
      <div data-testid="security-findings">
        <h3 className="text-[12px] font-medium">Findings</h3>
        {review.findings.length === 0 && <p className="text-small text-muted">No findings.</p>}
        <ul className="space-y-1.5">{review.findings.map((f) => <FindingRow key={f.id} f={f} />)}</ul>
      </div>
      <List title="Decisions for the owner" testId="security-decisions" rows={review.decisions} />
      <List title="Checked and found sound" testId="security-sound" rows={review.sound} />
      <List title="Not checked" testId="security-not-checked" rows={review.not_checked} />
      {review.final_check && (
        <div data-testid="security-final-check" className="text-small">
          <h3 className="text-[12px] font-medium">Final check</h3>
          <p>
            {review.final_check.counts.matches} match, {review.final_check.counts.differs} differ,{" "}
            {review.final_check.counts.not_verified} not verified
          </p>
          {review.final_check.named.matches.length > 0 && (
            <p>Match: {review.final_check.named.matches.join("; ")}</p>
          )}
          {review.final_check.named.differs.length > 0 && (
            <p>Differ: {review.final_check.named.differs.join("; ")}</p>
          )}
          {review.final_check.named.not_verified.length > 0 && (
            <p>Not verified: {review.final_check.named.not_verified.join("; ")}</p>
          )}
        </div>
      )}
    </section>
  );
}

function List({ title, rows, testId }: { title: string; rows: string[]; testId: string }) {
  if (!rows.length) return null;
  return (
    <div data-testid={testId}>
      <h3 className="text-[12px] font-medium">{title}</h3>
      <ul className="list-disc pl-5 text-small">{rows.map((r, i) => <li key={i}>{r}</li>)}</ul>
    </div>
  );
}

function FindingRow({ f }: { f: SpecSecurityFinding }) {
  const ended =
    f.state === "fixed" ? `fixed by ${f.fixed_by_item}`
    : f.state === "accepted" ? `risk accepted until ${(f.accepted_until ?? "").slice(0, 10)}: ${f.accepted_reason ?? ""}`
    : f.state === "corrected" ? "spec corrected"
    : "open";
  return (
    <li className="text-small" data-testid="security-finding">
      <span className="font-mono text-[10px] uppercase">{f.severity}</span> {f.summary}
      <div className="text-muted">
        {f.spec_part ? `${f.spec_part} · ` : ""}confirmed by {f.confirmation} · {ended}
        {f.recommendation ? ` · ${f.recommendation}` : ""}
      </div>
    </li>
  );
}

export function SpecSecurityReview({ projectId, slug }: { projectId: string; slug: string }) {
  const q = useSpecSecurityReview(projectId, slug);
  return <SpecSecurityReviewView review={q.data} />;
}

const RATINGS = ["right", "wrong", "not useful"] as const;
const LEVELS = ["off", "advise", "enforce"] as const;
const LEVEL_SAYS: Record<(typeof LEVELS)[number], string> = {
  off: "Nothing is asked for and nothing is held.",
  advise: "Findings are shown. Nothing is held.",
  enforce: "An open critical or high finding, or a required review that is missing or not independent, holds approval. A rule that differs holds a sign-off.",
};

const ENFORCE_HOLD_SHOWN = 8;

function enforceQuestion(preview: { isSuccess: boolean; data?: { holds: string[] } }): string {
  if (!preview.isSuccess || !preview.data) {
    return "What enforce would hold could not be worked out.";
  }
  const holds = preview.data.holds;
  if (!holds.length) return "Enforce would hold nothing now.";
  const shown = holds.slice(0, ENFORCE_HOLD_SHOWN);
  const more = holds.length - shown.length;
  return `Enforce would hold now:\n- ${shown.join("\n- ")}` + (more ? `\nand ${more} more` : "");
}

/** The review level with how often findings were marked right, wrong and not useful
 *  (GRPH-3477). An owner or admin changes the level or accepts the risk of a rule that
 *  differs; anyone who can edit marks a finding. A person who cannot sees no button. */
export function ReviewLevelControls({ projectId, slug, canEdit, differingRules }: { projectId: string; slug: string; canEdit: boolean; differingRules?: string[] }) {
  const level = useSpecReviewLevel(projectId);
  const preview = useSpecEnforceHolds(projectId);
  const review = useSpecSecurityReview(projectId, slug);
  const me = useMe();
  const members = useMembers(projectId);
  const setLevel = useSetSpecReviewLevel(projectId);
  const rate = useRateSpecFinding(projectId, slug);
  const accept = useAcceptSpecVerdictRisk(projectId, slug);
  const [rule, setRule] = useState("");
  const [reason, setReason] = useState("");
  const [until, setUntil] = useState("");
  const [err, setErr] = useState<string | null>(null);
  if (!level.data) return null;
  const role = members.data?.find((m) => m.user.id === me.data?.id)?.role;
  const isAdmin = role === "owner" || role === "admin";
  const r = level.data.ratings;
  const findings = review.data && review.data.status !== "Not reviewed" ? review.data.findings : [];
  const differs = differingRules ?? (review.data && review.data.status !== "Not reviewed" ? review.data.final_check?.named.differs ?? [] : []);
  const chooseLevel = async (l: (typeof LEVELS)[number]) => {
    setErr(null);
    if (l === "enforce") {
      // Read again on click: a review asked for or turned off since the tab opened
      // must not leave the question naming yesterday's holds.
      const fresh = preview.isPending ? preview : await preview.refetch();
      if (!window.confirm(`${enforceQuestion(fresh)}\nSet the level to enforce?`)) return;
    }
    setLevel.mutate(l, { onError: fail });
  };
  const fail = (e: unknown) => setErr(e instanceof Error ? e.message : "That was refused");
  return (
    <div data-testid="review-level" className="space-y-2 text-small">
      <p data-testid="review-level-now">
        Level: <strong>{level.data.level}</strong>. Marked right {r.right}, wrong {r.wrong}, not useful {r["not useful"]}
        {r.unrated ? `, ${r.unrated} not yet marked` : ""}.
      </p>
      {isAdmin && (
        <div role="group" aria-label="Security review level" className="flex gap-1.5">
          {LEVELS.map((l) => (
            <button key={l} type="button" data-testid={`level-${l}`} disabled={l === level.data.level || setLevel.isPending}
              className="rounded border border-control px-2 py-0.5 disabled:opacity-50"
              onClick={() => chooseLevel(l)}>{l}</button>
          ))}
        </div>
      )}
      {isAdmin && (
        <ul className="text-muted" data-testid="level-says">
          {LEVELS.map((l) => <li key={l}><strong>{l}</strong>: {LEVEL_SAYS[l]}</li>)}
        </ul>
      )}
      {canEdit && findings.length > 0 && (
        <ul className="space-y-1" data-testid="rate-findings">
          {findings.map((f) => (
            <li key={f.id} className="flex flex-wrap items-center gap-1.5">
              <span className="text-muted">{f.summary}</span>
              {RATINGS.map((x) => (
                <button key={x} type="button" data-testid={`rate-${f.id}-${x}`} aria-pressed={f.rating === x}
                  className="rounded border border-control px-1.5 py-0.5 aria-pressed:bg-surface-3"
                  onClick={() => { setErr(null); rate.mutate({ findingId: f.id, rating: x }, { onError: fail }); }}>{x}</button>
              ))}
            </li>
          ))}
        </ul>
      )}
      {isAdmin && differs.length > 0 && (
        <form data-testid="accept-risk" className="space-y-1"
          onSubmit={(e) => {
            e.preventDefault(); setErr(null);
            accept.mutate({ rule, reason, until: new Date(until).toISOString() }, { onError: fail, onSuccess: () => { setRule(""); setReason(""); setUntil(""); } });
          }}>
          <p className="font-medium">Accept the risk of a rule that differs</p>
          <select aria-label="Rule" value={rule} onChange={(e) => setRule(e.target.value)} className="w-full rounded border border-control px-1.5 py-0.5">
            <option value="">Choose a rule</option>
            {differs.map((d) => <option key={d} value={d}>{d}</option>)}
          </select>
          <input aria-label="Reason" value={reason} onChange={(e) => setReason(e.target.value)} className="w-full rounded border border-control px-1.5 py-0.5" />
          <input aria-label="End date" type="date" value={until} onChange={(e) => setUntil(e.target.value)} className="rounded border border-control px-1.5 py-0.5" />
          <button type="submit" disabled={!rule.trim() || !reason.trim() || !until || accept.isPending}
            className="ml-1.5 rounded border border-control px-2 py-0.5 disabled:opacity-50">Accept the risk</button>
        </form>
      )}
      {err && <p role="alert" className="text-st-blocked" data-testid="review-level-error">{err}</p>}
    </div>
  );
}
