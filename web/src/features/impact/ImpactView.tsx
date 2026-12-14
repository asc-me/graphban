import { useState, type ReactNode } from "react";

import { useProjectCtx } from "@/features/ProjectContext";
import { useHarnessImpact } from "@/lib/queries";
import type { ImpactCoverage, ImpactFigure, ImpactReport, ImpactUnavailable } from "@/lib/types";

/** The ranges a person can pick, in days. */
export const IMPACT_RANGES = [7, 30, 90, 180, 365] as const;

/** Every reason the server gives, in words. An unknown reason is shown as its own text. */
const REASONS: Record<string, string> = {
  needs_work_summary_v2: "not available: this box sends only the first summary",
  no_rows_reported: "not available: nothing was reported in this range",
  no_line_rows: "not available: no fix-line rows were reported in this range",
  not_reported: "not available: the figure was not reported",
  signed_off_not_reported: "not available: signed-off items were not reported",
  no_signed_off_items: "not available: no items were signed off in this range",
  no_fixes_done: "not available: no fixes were merged in this range",
  no_blocking_fixes: "not available: no blocking fixes were closed in this range",
  no_items_done: "not available: no items were done in this range",
  no_waits: "not available: nothing waited on a person in this range",
  no_person_time: "not available: no person time was reported",
  person_time_not_available: "not available: estimated person time belongs to the console",
  inconsistent_counts: "not available: the counts disagree (a part is larger than its whole)",
  fixes_not_reported: "not available: fixes after sign-off were not reported",
  fixes_partially_reported: "not available: fixes after sign-off were reported for only some weeks",
  fixes_exceed_signed_off: "not available: more fixes than signed-off items",
  buckets_partially_reported: "not available: delivery times were reported for only some weeks",
};

export function reasonText(reason: string | undefined): string {
  if (!reason) return "not available: no reason was given";
  return REASONS[reason] ?? `not available: ${reason.replace(/_/g, " ")}`;
}

function Unavailable({ u, testid }: { u: ImpactUnavailable; testid?: string }) {
  return <span data-testid={testid} data-unavailable="true" className="text-muted">{reasonText(u.reason)}</span>;
}

const n = (v: number | null | undefined) => (v == null ? null : v.toLocaleString("en-US"));

function Stat({ label, value, testid }: { label: string; value: ReactNode; testid: string }) {
  return (
    <div className="flex gap-2 py-0.5" data-testid={testid}>
      <dt className="w-64 text-muted">{label}</dt>
      <dd>{value}</dd>
    </div>
  );
}

/** A count that may not have been reported: unreported says so, and a reported 0 is a 0. */
function Count({ v }: { v: number | null | undefined }) {
  const s = n(v);
  return s === null ? <span className="text-muted">not available: not reported</span> : <>{s}</>;
}

function Figure({ f, unit, fmt }: { f: ImpactFigure | undefined; unit: string; fmt?: (v: number) => string }) {
  if (!f) return <span className="text-muted">not available: not reported</span>;
  if (f.status !== "available") return <Unavailable u={f} />;
  // A duration figure's numerator is a total in the value's own unit, so it prints as a duration.
  const pair = fmt ? `${fmt(f.numerator)} total over ${n(f.denominator)}` : `${n(f.numerator)} of ${n(f.denominator)}`;
  return <>{fmt ? fmt(f.value) : f.value.toLocaleString("en-US")}{unit} <span className="text-faint">({pair})</span></>;
}

const secs = (s: number) => (s >= 3600 ? `${(s / 3600).toFixed(1)}h` : s >= 60 ? `${Math.round(s / 60)}m` : `${s}s`);

function Group({ title, testid, coverage, note, children }: {
  title: string; testid: string; coverage?: ImpactCoverage;
  /** Replaces the weeks-reported line for a group whose window is not the picked range. */
  note?: string; children: ReactNode;
  // An unavailable group carries no coverage. Its rows may still exist (`not_reported`,
  // `buckets_partially_reported`), so the line never claims that no weeks were reported.
}) {
  return (
    <section data-testid={testid} className="mb-6">
      <h2 className="text-base font-medium">{title}</h2>
      <p className="text-xs text-faint" data-testid={`${testid}-coverage`}>
        {note ?? (coverage ? `Coverage: ${coverage.weeks_reported} ${coverage.weeks_reported === 1 ? "week" : "weeks"} reported` : "Coverage: not available")}
      </p>
      <div className="mt-2">{children}</div>
    </section>
  );
}

export function ImpactGroups({ r }: { r: ImpactReport }) {
  const c = r.caught_before_merge, re = r.rule_effect, f = r.fixed_without_you, d = r.delivery, a = r.human_attention;
  return (
    <>
      <Group title="Caught before merge" testid="impact-caught" coverage={c.status === "available" ? c.coverage : undefined}>
        {c.status !== "available" ? <Unavailable u={c} testid="impact-caught-unavailable" /> : (
          <dl>
            <Stat testid="impact-caught-catches" label="Catches (refusals that changed the work)" value={<Count v={c.catches} />} />
            <Stat testid="impact-caught-high" label="High-risk catches" value={<><Count v={c.high_risk_catches} />{c.high_risk_partial ? <span className="text-faint"> (partial: {c.unclassified_catches} unclassified)</span> : null}</>} />
            <Stat testid="impact-caught-friction" label="Friction (refused, then passed unchanged)" value={<Count v={c.friction} />} />
            <Stat testid="impact-caught-rate" label="Catches per 100 signed off" value={<Figure f={c.catches_per_100_signed_off} unit="" />} />
          </dl>
        )}
      </Group>

      <Group title="Rule effect" testid="impact-rule-effect"
        note={re.status === "available" ? `Window: the last ${re.weeks} weeks, ${re.window.from} to ${re.window.to}; the range does not apply` : undefined}>
        {re.status !== "available" ? <Unavailable u={re} testid="impact-rule-effect-unavailable" /> : (
          <ul>
            {re.rules.map((x) => (
              <li key={x.rule_id} data-testid={`impact-rule-${x.rule_id}`} className="py-0.5">
                <span className="font-mono">{x.rule_id}</span>{": "}
                {x.status === "available" ? (
                  <>fixes per 100 items: observing {x.observing?.fixes_per_100_items}, enforcing {x.enforcing?.fixes_per_100_items}</>
                ) : x.status === "not_enough_data" ? (
                  <span className="text-muted">not available: fewer than {x.floor} signed-off items on one side</span>
                ) : x.status === "no_comparison_period" ? (
                  <span className="text-muted">not available: no observe period to compare against</span>
                ) : (
                  <span className="text-muted">{reasonText(x.reason)}</span>
                )}
              </li>
            ))}
          </ul>
        )}
      </Group>

      <Group title="Fixed without you" testid="impact-fixed" coverage={f.status === "available" ? f.coverage : undefined}>
        {f.status !== "available" ? <Unavailable u={f} testid="impact-fixed-unavailable" /> : (
          <dl>
            <Stat testid="impact-fixed-merged" label="Fixes merged" value={<Count v={f.fixes_merged} />} />
            <Stat testid="impact-fixed-found" label="Found by the fleet" value={<Figure f={f.found_by_fleet_pct} unit="%" />} />
            <Stat testid="impact-fixed-stuck" label="Stayed fixed" value={<Figure f={f.stuck_pct} unit="%" />} />
            <Stat testid="impact-fixed-blocked" label="Mean time blocking" value={<Figure f={f.mean_seconds_blocked} unit="" fmt={secs} />} />
            <Stat testid="impact-fixed-tokens" label="Tokens per fix" value={<Figure f={f.tokens_per_fix} unit="" />} />
          </dl>
        )}
      </Group>

      <Group title="Delivery speed" testid="impact-delivery" coverage={d.status === "available" ? d.coverage : undefined}>
        {d.status !== "available" ? <Unavailable u={d} testid="impact-delivery-unavailable" /> : (
          <dl>
            <Stat testid="impact-delivery-done" label="Items done" value={<Count v={d.items_done} />} />
            {d.kind === "buckets" ? (
              <>
                <Stat testid="impact-delivery-median" label="Median time to done" value={d.median_bucket?.status === "available" ? d.median_bucket.value.replace(/_/g, " ") : <Unavailable u={(d.median_bucket as ImpactUnavailable) ?? { status: "unavailable", reason: "not_reported" }} />} />
                <Stat testid="impact-delivery-24h" label="Done within 24 hours" value={<Figure f={d.share_within_24h_pct} unit="%" />} />
              </>
            ) : (
              <Stat testid="impact-delivery-mean" label="Mean time created to done (a mean, not a median)" value={<Figure f={d.mean_seconds_created_to_done} unit="" fmt={secs} />} />
            )}
          </dl>
        )}
      </Group>

      <Group title="Human attention" testid="impact-attention" coverage={a.status === "available" ? a.coverage : undefined}>
        {a.status !== "available" ? <Unavailable u={a} testid="impact-attention-unavailable" /> : (
          <dl>
            <Stat testid="impact-attention-decisions" label="Decisions per 100 signed off" value={<Figure f={a.decisions_per_100_signed_off} unit="" />} />
            <Stat testid="impact-attention-waited" label="Mean wait for a person" value={<Figure f={a.mean_seconds_waited} unit="" fmt={secs} />} />
          </dl>
        )}
      </Group>
    </>
  );
}

export function ImpactView() {
  const { activeId } = useProjectCtx();
  const [days, setDays] = useState<number>(90);
  const { data, isLoading, error } = useHarnessImpact(activeId, days);
  return (
    <div className="p-6 max-w-4xl">
      <div className="flex items-center justify-between mb-4">
        <h1 className="text-lg font-semibold">Impact</h1>
        <label className="text-sm text-muted">
          Range{" "}
          <select aria-label="Range" value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {IMPACT_RANGES.map((r) => <option key={r} value={r}>{r} days</option>)}
          </select>
        </label>
      </div>
      {isLoading ? <p>Loading…</p> : error ? <p role="alert">Could not load impact: {(error as Error).message}</p> : data ? <ImpactGroups r={data} /> : null}
    </div>
  );
}
