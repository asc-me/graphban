import type { SpecSecurityFinding } from "@/lib/api";
import { useSpecSecurityReview } from "@/lib/queries";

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
        {review.independent ? " (independent)" : " (not independent)"}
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
