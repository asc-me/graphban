import { useState, type ReactNode } from "react";

import { useProjectCtx } from "@/features/ProjectContext";
import { useFlowItem, useFlowPage } from "@/lib/queries";
import type {
  FlowCompareMode, FlowCompared, FlowComparison, FlowPage, FlowPageQuery, FlowStageName,
} from "@/lib/types";

/** The periods a person can pick, in days. */
export const FLOW_PERIODS = [7, 14, 30, 90] as const;

export const STAGE_LABELS: Record<FlowStageName, string> = {
  ready: "Ready",
  starting: "Starting an agent",
  building: "Building",
  waiting_for_review: "Waiting for a reviewer",
  reviewing: "Being reviewed",
  waiting_for_rework: "Waiting for rework",
  blocked: "Blocked",
  waiting_to_merge: "Waiting to merge",
};

/** Theme tokens, so the bar reads in both themes. */
const STAGE_COLOR: Record<FlowStageName, string> = {
  ready: "var(--color-swatch-8)",
  starting: "var(--color-swatch-1)",
  building: "var(--color-swatch-2)",
  waiting_for_review: "var(--color-swatch-3)",
  reviewing: "var(--color-swatch-4)",
  waiting_for_rework: "var(--color-swatch-5)",
  blocked: "var(--color-swatch-6)",
  waiting_to_merge: "var(--color-swatch-7)",
};

const COVERAGE_REASONS: Record<string, string> = {
  retention: "its stage rows were deleted after the retention period",
  log: "the event log does not reach back that far",
  backfill: "history is still being rebuilt from the event log",
};

export const hours = (h: number | null | undefined) => (h == null ? null : `${h.toFixed(1)} h`);
export const pct = (s: number | null | undefined) => (s == null ? null : `${Math.round(s * 100)}%`);
const secs = (s: number | null) =>
  s == null ? null : s >= 3600 ? `${(s / 3600).toFixed(1)} h` : s >= 60 ? `${Math.round(s / 60)} min` : `${Math.round(s)} s`;

/** A value nothing measured says so; it is never drawn as a zero. */
function Value({ v, none = "not measured" }: { v: string | null; none?: string }) {
  return v === null ? <span className="text-muted" data-unmeasured="true">{none}</span> : <>{v}</>;
}

function signed(d: number | null, fmt: (v: number) => string | null) {
  if (d === null) return null;
  const s = fmt(Math.abs(d));
  return d > 0 ? `+${s}` : d < 0 ? `−${s}` : `±${s}`;
}

type Fmt = (v: number | null) => string | null;
const count: Fmt = (v) => (v == null ? null : v.toLocaleString("en-US"));

function Headline({ label, testid, v, fmt, cmp, none }: {
  label: string; testid: string; v: number | null; fmt: Fmt; cmp?: FlowCompared; none?: string;
}) {
  return (
    <div className="rounded-md border border-line bg-surface p-3" data-testid={testid}>
      <div className="text-xs text-muted">{label}</div>
      <div className="text-xl font-semibold"><Value v={fmt(v)} none={none} /></div>
      {cmp ? (
        <div className="text-xs text-faint" data-testid={`${testid}-compare`}>
          before <Value v={fmt(cmp.baseline)} none={none} />
          {" · "}
          {cmp.difference === null ? <span>no difference: a side has no value</span>
            : <span data-testid={`${testid}-difference`}>{signed(cmp.difference, (x) => fmt(x))}</span>}
        </div>
      ) : null}
    </div>
  );
}

function StageBar({ bar, leftOut }: { bar: FlowPage["stage_bar"]; leftOut?: FlowPage["merge_wait_left_out"] }) {
  const parts = bar.stages.filter((s) => s.hours > 0);
  return (
    <section className="mb-6" data-testid="flow-stage-bar">
      <h2 className="text-base font-medium">Where the time went</h2>
      <p className="text-xs text-faint">
        Total {hours(bar.total_hours)} from handout to merged. The parts add up to it; CI is not one of them.
      </p>
      {leftOut ? (
        <p className="mt-1 text-xs text-muted" data-testid="flow-merge-left-out">
          {leftOut.sentence}{" "}
          {leftOut.reasons.map((r) => `${r.reason} (${r.count})`).join("; ")}
        </p>
      ) : null}
      {parts.length === 0 ? (
        <p className="mt-2 text-sm text-muted" data-testid="flow-stage-bar-empty">No stage time was recorded in this period.</p>
      ) : (
        <>
          <div className="mt-2 flex h-4 w-full overflow-hidden rounded" role="img"
            aria-label={parts.map((s) => `${STAGE_LABELS[s.stage]} ${hours(s.hours)}`).join(", ")}>
            {parts.map((s) => (
              <div key={s.stage} data-testid={`flow-bar-${s.stage}`} title={`${STAGE_LABELS[s.stage]}: ${hours(s.hours)}`}
                style={{ width: `${(s.share ?? 0) * 100}%`, background: STAGE_COLOR[s.stage] }} />
            ))}
          </div>
          <ul className="mt-2 grid grid-cols-1 gap-1 text-sm sm:grid-cols-2">
            {bar.stages.map((s) => (
              <li key={s.stage} className="flex items-center gap-2" data-testid={`flow-stage-${s.stage}`}>
                <span className="inline-block size-3 shrink-0 rounded-sm" style={{ background: STAGE_COLOR[s.stage] }} />
                <span className="flex-1">{STAGE_LABELS[s.stage]}</span>
                <span>{hours(s.hours)}</span>
                <span className="w-10 text-right text-faint"><Value v={pct(s.share)} none="—" /></span>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

function CiPanel({ ci }: { ci: FlowPage["ci"] }) {
  return (
    <section className="mb-6 rounded-md border border-line bg-surface p-3" data-testid="flow-ci">
      <h2 className="text-base font-medium">CI</h2>
      <p className="text-xs text-faint" data-testid="flow-ci-label">
        CI time overlaps review: it is shown beside the stages and is not added to the total.
      </p>
      {!ci.measured ? (
        <p className="mt-2 text-sm text-muted" data-testid="flow-ci-unmeasured" data-unmeasured="true">
          Not measured: {ci.reason ?? "no reason was given"}
        </p>
      ) : (
        <dl className="mt-2 grid grid-cols-1 gap-1 text-sm sm:grid-cols-2">
          <div><dt className="inline text-muted">Runs measured: </dt><dd className="inline">{ci.runs}{ci.not_measured ? ` (${ci.not_measured} not measured)` : ""}</dd></div>
          <div><dt className="inline text-muted">Mean run: </dt><dd className="inline"><Value v={secs(ci.mean_elapsed_seconds)} /></dd></div>
          <div><dt className="inline text-muted">Mean wait for a runner, per job: </dt><dd className="inline"><Value v={secs(ci.mean_job_runner_wait_seconds)} /></dd></div>
          <div><dt className="inline text-muted">Mean running, per job: </dt><dd className="inline"><Value v={secs(ci.mean_job_running_seconds)} /></dd></div>
        </dl>
      )}
    </section>
  );
}

function Findings({ page }: { page: FlowPage }) {
  return (
    <section className="mb-6" data-testid="flow-findings">
      <h2 className="text-base font-medium">Findings</h2>
      {page.findings === null ? (
        <p className="text-sm text-muted" data-testid="flow-findings-held">{page.findings_held?.reason ?? "Findings were not computed."}</p>
      ) : page.findings.length === 0 ? (
        <p className="text-sm text-muted" data-testid="flow-findings-none">No rule found a loss above its threshold in this period.</p>
      ) : (
        <ol className="mt-1 space-y-2">
          {page.findings.map((f) => (
            <li key={f.rule} className="rounded-md border border-line bg-surface p-3 text-sm" data-testid={`flow-finding-${f.rule}`}>
              <div className="font-medium">{f.title}</div>
              <div className="text-xs text-faint">{hours(f.hours)} · {pct(f.share)} · {f.items.length} {f.items.length === 1 ? "item" : "items"}</div>
              <div className="mt-1">Try: {f.try}</div>
              {f.skill ? <div className="mt-1 text-xs text-muted" data-testid={`flow-finding-skill-${f.rule}`}>Run the <code className="font-mono">{f.skill}</code> skill</div> : null}
              {f.items.length ? <div className="mt-1 break-words font-mono text-xs text-muted">{f.items.join(", ")}</div> : null}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

export function ItemTimeline({ projectId, itemKey }: { projectId: string; itemKey: string }) {
  const { data, isLoading, error } = useFlowItem(projectId, itemKey);
  if (isLoading) return <p className="text-sm">Loading…</p>;
  if (error) return <p role="alert" className="text-sm">Could not load the timeline: {(error as Error).message}</p>;
  if (!data) return null;
  const bar = data.stage_bar;
  return (
    <div className="space-y-2 text-sm" data-testid={`flow-timeline-${itemKey}`}>
      {!bar.measured ? <p className="text-muted">No stage was recorded for this item.</p> : (
        <ol className="space-y-0.5">
          {bar.stages.map((s, i) => (
            <li key={`${s.stage}-${i}`} className="flex flex-wrap gap-2">
              <span className="inline-block size-3 self-center rounded-sm" style={{ background: STAGE_COLOR[s.stage] }} />
              <span className="w-44">{STAGE_LABELS[s.stage] ?? s.stage}</span>
              <span>{hours(s.hours)}{s.open ? " (still open)" : ""}</span>
              <span className="text-faint">{s.started_at?.slice(0, 16).replace("T", " ")}</span>
            </li>
          ))}
        </ol>
      )}
      <p className="text-faint">Ready to merged: <Value v={hours(bar.ready_to_merged_hours)} none="not finished" /></p>
      <p className="text-xs text-faint">{data.ci.measured
        ? `CI: ${data.ci.runs.length} ${data.ci.runs.length === 1 ? "run" : "runs"}, overlapping review, not in the total`
        : `CI not measured: ${data.ci.reason ?? "no reason was given"}`}</p>
    </div>
  );
}

function Slowest({ page, projectId }: { page: FlowPage; projectId: string }) {
  const [open, setOpen] = useState<string | null>(null);
  return (
    <section className="mb-6" data-testid="flow-slowest">
      <h2 className="text-base font-medium">Slowest items</h2>
      {page.slowest.length === 0 ? <p className="text-sm text-muted">No item had stage time in this period.</p> : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead><tr className="text-left text-muted"><th className="py-1 pr-3">Item</th><th className="py-1 pr-3">Hours</th><th className="py-1">Largest stage</th></tr></thead>
            <tbody>
              {page.slowest.map((row) => {
                const top = (Object.entries(row.stages) as [FlowStageName, number][]).sort((a, b) => b[1] - a[1])[0];
                const isOpen = open === row.item;
                return [
                  <tr key={row.item} className="border-t border-line" data-testid={`flow-row-${row.item}`}>
                    <td className="py-1 pr-3">
                      <button type="button" className="font-mono underline-offset-2 hover:underline" aria-expanded={isOpen}
                        onClick={() => setOpen(isOpen ? null : row.item)}>{row.item}</button>
                    </td>
                    <td className="py-1 pr-3">{hours(row.hours)}</td>
                    <td className="py-1">{top ? `${STAGE_LABELS[top[0]]} (${hours(top[1])})` : "—"}</td>
                  </tr>,
                  isOpen ? (
                    <tr key={`${row.item}-timeline`}><td colSpan={3} className="bg-surface-2 p-3"><ItemTimeline projectId={projectId} itemKey={row.item} /></td></tr>
                  ) : null,
                ];
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function ComparisonNote({ c, page }: { c: FlowComparison; page: FlowPage }) {
  const what = c.mode === "previous" ? "the previous period"
    : c.mode === "release" ? `before release ${c.label ?? "(unnamed)"}` : `before ${c.at?.slice(0, 10)}`;
  return (
    <p className="mb-4 text-sm" data-testid="flow-comparison">
      Compared with {what} ({c.baseline.start.slice(0, 10)} to {c.baseline.end.slice(0, 10)}):{" "}
      <span data-testid="flow-comparison-counts">{page.item_count} {page.item_count === 1 ? "item" : "items"} now, {c.baseline.item_count} before</span>.
      {!c.baseline.coverage.measured ? <span className="text-muted"> The earlier period is not fully measured: {COVERAGE_REASONS[c.baseline.coverage.reason ?? ""] ?? c.baseline.coverage.reason}.</span> : null}
    </p>
  );
}

export function FlowBody({ page, projectId }: { page: FlowPage; projectId: string }) {
  const h = page.headline, v = page.comparison?.values;
  return (
    <>
      {!page.coverage.measured ? (
        <p className="mb-4 rounded-md border border-line bg-surface-2 p-2 text-sm" data-testid="flow-coverage">
          This period is not fully measured: {COVERAGE_REASONS[page.coverage.reason ?? ""] ?? page.coverage.reason}
          {page.coverage.measured_from ? ` (measured from ${page.coverage.measured_from.slice(0, 10)})` : ""}.
        </p>
      ) : null}
      {page.comparison ? <ComparisonNote c={page.comparison} page={page} /> : null}
      <div className="mb-6 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Headline testid="flow-merged" label="Items merged" v={h.items_merged} fmt={count} cmp={v?.items_merged} />
        <Headline testid="flow-median" label="Median, ready to merged" v={h.median_hours} fmt={hours} cmp={v?.median_hours} none="nothing merged" />
        <Headline testid="flow-p90" label="90th percentile" v={h.p90_hours} fmt={hours} cmp={v?.p90_hours} none="nothing merged" />
        <Headline testid="flow-no-bounce" label="Merged without a bounce" v={h.no_bounce_share} fmt={pct} cmp={v?.no_bounce_share} none="nothing merged" />
      </div>
      <StageBar bar={page.stage_bar} leftOut={page.merge_wait_left_out} />
      <CiPanel ci={page.ci} />
      <Findings page={page} />
      <Slowest page={page} projectId={projectId} />
    </>
  );
}

function Select({ label, value, onChange, children }: { label: string; value: string; onChange: (v: string) => void; children: ReactNode }) {
  return (
    <label className="flex flex-col text-xs text-muted">
      {label}
      <select aria-label={label} className="mt-0.5 rounded border border-control bg-surface px-1 py-0.5 text-sm text-fg"
        value={value} onChange={(e) => onChange(e.target.value)}>{children}</select>
    </label>
  );
}

export function FlowView() {
  const { activeId } = useProjectCtx();
  const [days, setDays] = useState<number>(7);
  const [prd, setPrd] = useState("");
  const [line, setLine] = useState("");
  const [kind, setKind] = useState("");
  const [compare, setCompare] = useState<"" | FlowCompareMode>("");
  const [at, setAt] = useState("");
  const [label, setLabel] = useState("");
  const needsAt = compare === "date" || compare === "release";
  // A date or release comparison waits for its date: asking without one is refused.
  const query: FlowPageQuery = {
    days, prd: prd || undefined, line: line || undefined, kind: kind || undefined,
    compare: compare && (!needsAt || at) ? compare : undefined,
    at: needsAt && at ? at : undefined,
    label: compare === "release" && label ? label : undefined,
  };
  const { data, isLoading, error } = useFlowPage(activeId, query);
  const avail = data?.available_filters;
  return (
    <div className="max-w-5xl p-4 sm:p-6">
      <h1 className="mb-3 text-lg font-semibold">Flow</h1>
      <div className="mb-4 flex flex-wrap items-end gap-3" data-testid="flow-controls">
        <Select label="Period" value={String(days)} onChange={(x) => setDays(Number(x))}>
          {FLOW_PERIODS.map((d) => <option key={d} value={d}>Last {d} days</option>)}
        </Select>
        <Select label="PRD" value={prd} onChange={setPrd}>
          <option value="">All PRDs</option>
          {(avail?.prds ?? []).map((p) => <option key={p} value={p}>{p}</option>)}
          {prd && !avail?.prds.includes(prd) ? <option value={prd}>{prd}</option> : null}
        </Select>
        <Select label="Line" value={line} onChange={setLine}>
          <option value="">All lines</option>
          {(avail?.lines ?? []).map((p) => <option key={p} value={p}>{p}</option>)}
          {line && !avail?.lines.includes(line) ? <option value={line}>{line}</option> : null}
        </Select>
        <Select label="Kind" value={kind} onChange={setKind}>
          <option value="">All kinds</option>
          {(avail?.kinds ?? ["feature", "fix", "performance", "chore"]).map((k) => <option key={k} value={k}>{k}</option>)}
        </Select>
        <Select label="Compare with" value={compare} onChange={(x) => setCompare(x as "" | FlowCompareMode)}>
          <option value="">Nothing</option>
          <option value="previous">The previous period</option>
          <option value="release">A release</option>
          <option value="date">A date</option>
        </Select>
        {needsAt ? (
          <label className="flex flex-col text-xs text-muted">
            {compare === "release" ? "Release date" : "Date"}
            <input type="date" aria-label={compare === "release" ? "Release date" : "Date"} value={at}
              onChange={(e) => setAt(e.target.value)} className="mt-0.5 rounded border border-control bg-surface px-1 py-0.5 text-sm text-fg" />
          </label>
        ) : null}
        {compare === "release" ? (
          <label className="flex flex-col text-xs text-muted">
            Release
            <input type="text" aria-label="Release" placeholder="v1.4.0" value={label}
              onChange={(e) => setLabel(e.target.value)} className="mt-0.5 w-28 rounded border border-control bg-surface px-1 py-0.5 text-sm text-fg" />
          </label>
        ) : null}
      </div>
      {needsAt && !at ? <p className="mb-3 text-xs text-muted">Pick a date to compare with the same length of time before it.</p> : null}
      {isLoading ? <p>Loading…</p>
        : error ? <p role="alert">Could not load the flow: {(error as Error).message}</p>
          : data && activeId ? <FlowBody page={data} projectId={activeId} /> : null}
    </div>
  );
}
