import { useMemo, useState } from "react";

import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { Preferences } from "@/features/harness/Preferences";
import { PlannerError, TableSkeleton } from "@/components/planner/PlannerStates";
import { CapacityPanel } from "@/features/harness/CapacityPanel";
import { Recommendations, defaultVisibleCount } from "@/features/harness/Recommendations";
import { GuidanceTab } from "@/features/harness/GuidanceTab";
import { PerformanceGrid, rowName } from "@/features/harness/PerformanceGrid";
import { EffortCurve } from "@/features/harness/EffortCurve";
import { UnavailableNote } from "@/features/fleet/matrixTable";
import { SurfaceReport } from "@/features/harness/Surface";
import { SavingsPanel } from "@/features/harness/SavingsPanel";
import { AgentFace } from "@/components/kit/AgentFace";
import { faceColor } from "@/lib/modelFamily";
import { useProjectCtx } from "@/features/ProjectContext";
import { cn } from "@/lib/cn";
import { useBenchRequest, useCreateBenchRequest, useFleet, useHarness, useHarnessCards, useHarnessGuidance } from "@/lib/queries";
import { relTime } from "@/lib/relTime";
import type { BenchPair, BenchRequest, HarnessReport, HarnessReviewCell, FleetTierCell } from "@/lib/types";

type TabId = "performance" | "guidance" | "changes" | "capacity";

const TABS: { id: TabId; label: string }[] = [
  { id: "performance", label: "Performance" },
  { id: "guidance", label: "Guidance for gbfleet" },
  { id: "changes", label: "Changes" },
  { id: "capacity", label: "Capacity" },
];

const PURPOSE = (windowDays: number | string, floor: number | string) =>
  `How each model has turned out, per function and effort band, over the last ${windowDays} days. A rate under ${floor} finished attempts is shown grey because it is not yet a measurement — and gbfleet is told the same.`;

/**
 * A guidance pick's colour: its family's face colour from the shared kit module, so a pick
 * reads in the same colour as that family's Agent Face on the grid, Usage and Activity.
 * Picks speak `vendor:model` (routing rows already do).
 */
function pickColor(pick: string): string {
  const at = pick.indexOf(":");
  return at < 0 ? faceColor(pick, "") : faceColor(pick.slice(0, at), pick.slice(at + 1));
}

/**
 * PRD-47 S12 — four tabs (Capacity is PRD-62 D8). Performance is the harness : model ×
 * function grid and the effort curve; Guidance shows the routing table gbfleet is served,
 * graded on the server; Changes holds the recommendation cards (the probe panel is retired, GRPH-P98).
 * Nothing on any tab applies anything — that is what the cards themselves say.
 */
export function HarnessView() {
  const { activeId, active } = useProjectCtx();
  const scope = active?.tag || active?.name || activeId;
  const [versions, setVersions] = useState<"current" | "all">("current");
  const [tab, setTab] = useState<TabId>("performance");
  const harnessQ = useHarness(activeId, { versions });
  const { data, isLoading } = harnessQ;
  const { data: guidance } = useHarnessGuidance(activeId);
  // SERVED is a status claim: only show it when routing or fleet_status text was served.
  const guidanceServed = !!guidance && (guidance.routing.length > 0 || !!guidance.served_text || !!guidance.fleet_status_text);
  const { data: cards } = useHarnessCards(activeId);
  const { data: fleetData, refetch: refetchFleet } = useFleet(activeId);

  if (harnessQ.isError && !data) {
    return (
      <div className="flex h-full min-h-0 flex-col" data-testid="harness-error">
        <PlaceHeader viewName="Harness" purpose="How each model has turned out, per function and effort band." />
        <PlannerError
          message="The catalog has not been served. That is not an empty matrix."
          onRetry={() => void harnessQ.refetch()}
        />
      </div>
    );
  }

  if (isLoading || !data) {
    return (
      <div className="flex h-full min-h-0 flex-col" data-testid="harness-loading">
        <PlaceHeader viewName="Harness" purpose="How each model has turned out, per function and effort band." />
        <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5">
          <TableSkeleton rows={8} columns={5} />
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="harness-view">
      <PlaceHeader
        viewName="Harness"
        purpose={PURPOSE(data.window_days, data.floor)}
        action={
          <div className="flex items-center gap-2">
            <label className="font-mono text-[10.5px] text-faint" htmlFor="harness-versions">
              VERSIONS
            </label>
            <select
              id="harness-versions"
              aria-label="Binary versions"
              data-testid="harness-versions"
              className="h-[30px] rounded-[8px] border border-control bg-surface-2 px-2 text-[12px]"
              value={versions}
              onChange={(e) => setVersions(e.target.value as "current" | "all")}
            >
              <option value="current">Current only</option>
              <option value="all">Every version</option>
            </select>
          </div>
        }
      />

      <div role="tablist" aria-label="Harness" className="flex gap-0.5 border-b border-line-2 px-6 pt-3.5" data-testid="harness-tabs">
        {TABS.map((t) => {
          const on = tab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              data-testid="harness-tab"
              data-tab={t.id}
              aria-selected={on}
              onClick={() => setTab(t.id)}
              className={cn(
                "-mb-px inline-flex items-center gap-[7px] border-b-2 px-3.5 py-[9px] text-[13px] transition-colors hover:text-fg",
                on ? "border-accent text-fg" : "border-transparent text-muted",
              )}
            >
              {t.label}
              {t.id === "guidance" && guidanceServed && (
                <span className="rounded-[4px] border border-purple/35 px-[5px] font-mono text-meta text-purple" data-testid="harness-tab-badge">
                  SERVED
                </span>
              )}
              {t.id === "changes" && cards && (
                <span
                  className="rounded-[4px] border border-line-2 px-[5px] font-mono text-meta text-muted"
                  title={`${cards.cards.length} cards in total`}
                  data-testid="harness-tab-badge"
                >
                  {defaultVisibleCount(cards.cards)}
                </span>
              )}
            </button>
          );
        })}
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-6 pb-12 pt-[18px]">
        {tab === "performance" && <BenchPanel projectId={activeId} />}
        {tab === "performance" && (
          <PerformanceTab
            data={data}
            fleetData={fleetData}
            routing={guidance?.routing ?? []}
            scope={scope}
            activeId={activeId}
            onRefetchFleet={() => { void refetchFleet(); }}
          />
        )}
        {/* GRPH-P117: what tier routing saved, beside the scorer's calibration. */}
        {tab === "performance" && <SavingsPanel projectId={activeId} />}
        {tab === "guidance" && (
          <GuidanceTab
            guidance={guidance}
            order={data.capability_set?.leaves ?? []}
            accent={pickColor}
          />
        )}
        {tab === "changes" && <ChangesTab activeId={activeId} />}
        {tab === "capacity" && (
          <div className="max-w-6xl">
            <CapacityPanel projectId={activeId} />
          </div>
        )}
      </div>
    </div>
  );
}

function PerformanceTab({
  data,
  fleetData,
  routing,
  scope,
  activeId,
  onRefetchFleet,
}: {
  data: HarnessReport;
  fleetData?: import("@/lib/types").FleetOverview;
  routing: import("@/lib/types").HarnessGuidance["routing"];
  scope: string;
  activeId: string;
  onRefetchFleet: () => void;
}) {
  if (data.cells.length === 0 && !(data.unavailable ?? []).length) {
    return (
      <div className="flex flex-col gap-6">
        <div className="mx-auto mt-14 flex max-w-[460px] flex-col items-center gap-3 text-center" data-testid="harness-empty">
          <div className="flex size-10 items-center justify-center rounded-[12px] border border-dashed border-line">
            <span className="size-2 rounded-[3px] bg-purple" />
          </div>
          <p className="text-[13px] leading-[1.65] text-muted">
            Nothing measured yet. A cell appears here once a delegation finishes — one row per
            vendor, model, capability and size band.
          </p>
          <p className="text-[12px] leading-[1.6] text-faint">
            Until then, gbfleet gets no guidance and resolves every tier by matrix order and policy alone.
          </p>
        </div>
        <div className="mx-auto w-full max-w-4xl">
          <SurfaceReport surface={data.surface} />
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <PerformanceGrid data={data} routing={routing} />
      <EffortCurve cells={data.cells} floor={data.floor} />
      {(data.review_cells ?? []).length > 0 && <ReviewQuality cells={data.review_cells ?? []} floor={data.floor} />}
      <SurfaceReport surface={data.surface} />
      <UnavailableRows cells={fleetData?.matrix?.cells ?? []} />
      <div className="mt-3">
        <Preferences
          projectId={activeId}
          scope={scope}
          profile={fleetData?.profile ?? null}
          policy={fleetData?.policy ?? null}
          onSaved={onRefetchFleet}
        />
      </div>
    </div>
  );
}

function ChangesTab({ activeId }: { activeId: string }) {
  return (
    <div className="flex max-w-[900px] flex-col gap-3">
      <p className="text-body leading-[1.6] text-muted">
        Recommended changes are drafts. Accepting one records that you have seen it — R1 and R2
        hand you evidence text for a commit, R3 and R4 send you to the profile or policy screen.
        This page changes nothing.
      </p>
      <Recommendations projectId={activeId} />
    </div>
  );
}

const reviewGroupOf = (c: HarnessReviewCell) => c.group ?? { vendor: c.key.vendor, model: c.key.model };
const share = (num: number, den: number) => (den ? Math.round((num / den) * 1000) / 1000 : null);

/**
 * One cell per folded reviewer pair, function and size band (GRPH-2095). The server already
 * buckets on the folded pair; a payload holding two spellings of one pair (`grok` and `xai`)
 * is summed here so it still shows as one row, its rates recomputed from the summed counts.
 */
function foldReviewCells(cells: HarnessReviewCell[], floor: number): HarnessReviewCell[] {
  const out = new Map<string, HarnessReviewCell>();
  for (const cell of cells) {
    const g = reviewGroupOf(cell);
    const k = [g.vendor, g.model, cell.key.capability, cell.key.size_band].join("\u0000");
    const prev = out.get(k);
    if (!prev) {
      out.set(k, { ...cell, group: g });
      continue;
    }
    const f1 = { false_bounce: prev.f1.false_bounce + cell.f1.false_bounce, confirmed: prev.f1.confirmed + cell.f1.confirmed };
    const f1n = f1.false_bounce + f1.confirmed;
    const f2 = {
      miss: prev.f2.miss + cell.f2.miss,
      miss_unconfirmed: prev.f2.miss_unconfirmed + cell.f2.miss_unconfirmed,
      confirmed: prev.f2.confirmed + cell.f2.confirmed,
      not_known: (prev.f2.not_known ?? 0) + (cell.f2.not_known ?? 0),
    };
    const f2n = f2.miss + f2.miss_unconfirmed + f2.confirmed;
    const f3 = { n: prev.f3.n + cell.f3.n, other: prev.f3.other + cell.f3.other };
    const checked = prev.checked + cell.checked;
    out.set(k, {
      ...prev,
      checked,
      below_floor: checked < floor,
      members: [...(prev.members ?? [prev.key]), ...(cell.members ?? [cell.key])].map((m) => ({ vendor: m.vendor, model: m.model })),
      f1: { ...f1, n: f1n, rate: share(f1.confirmed, f1n) },
      f2: { ...prev.f2, ...f2, n: f2n, rate: share(f2.miss + f2.miss_unconfirmed, f2n) },
      f3: { ...f3, unclassified: share(f3.other, f3.n) },
    });
  }
  return [...out.values()];
}

/**
 * Review competence (F1–F3) is measured on CHECKED VERDICTS, not finished builds, so it is a
 * different count and stays out of the build grid. One line per folded reviewer : model, named
 * as the grid names it — `xai · model not reported` rather than a bare vendor.
 */
function ReviewQuality({ cells, floor }: { cells: HarnessReviewCell[]; floor: number }) {
  const rows = useMemo(() => foldReviewCells(cells, floor), [cells, floor]);
  return (
    <section className="rounded-[12px] border border-line-2 bg-surface px-4 py-3.5" data-testid="harness-review-quality">
      <div className="mb-2.5 flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
        <h2 className="text-lead font-semibold">Verdict quality</h2>
        <span className="text-[12px] text-faint">Review competence, counted on checked verdicts — not on builds.</span>
      </div>
      <div className="flex flex-col divide-y divide-line-2/60">
        {rows.map((cell) => (
          <div
            key={`f:${reviewGroupOf(cell).vendor}:${reviewGroupOf(cell).model}:${cell.key.capability}:${cell.key.size_band}`}
            data-testid="harness-review-cell"
            className="flex flex-wrap items-baseline gap-x-4 gap-y-1 py-2 font-mono text-small"
          >
            <span className="inline-flex items-center gap-1.5 self-center">
              <AgentFace vendor={reviewGroupOf(cell).vendor} model={reviewGroupOf(cell).model ?? ""} size={12} />
              <span className="text-fg" data-testid="harness-review-pair">{rowName(reviewGroupOf(cell))}</span>
            </span>
            <span className="text-faint">{cell.key.capability} · {cell.key.size_band}</span>
            <span data-testid="harness-f1" className="text-muted">
              F1 {cell.f1.rate === null ? "—" : `${Math.round(cell.f1.rate * 100)}%`} n={cell.f1.n}
            </span>
            <span data-testid="harness-f2" className="text-muted">
              F2 miss {cell.f2.miss}/{cell.f2.n} unconfirmed {cell.f2.miss_unconfirmed} · not known {cell.f2.not_known ?? 0}
            </span>
            <span data-testid="harness-f3" className="text-muted">
              F3 unclassified {cell.f3.unclassified === null ? "—" : `${Math.round(cell.f3.unclassified * 100)}%`}
            </span>
            <span data-testid="harness-f2-label" className="rounded-full border border-line-2 px-2 text-[10px] text-faint">
              {cell.f2.label}
            </span>
            <span className="ml-auto text-faint">{cell.checked} checked verdicts</span>
            {cell.below_floor && (
              <span data-testid="harness-review-below-floor" className="w-full rounded-full text-[10px] text-faint">
                below the floor — {cell.checked} of {floor} checked verdicts
              </span>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}

const BENCH_OPEN = new Set(["queued", "running"]);

/** GRPH-2267 (P113 G2): tasks done of tasks planned; null for a pair with no task list. */
function pairCount(p: BenchPair): string | null {
  const tasks = p.tasks ?? [];
  if (tasks.length === 0) return null;
  const done = tasks.filter((t) => t.state === "done").length;
  return `${done} of ${tasks.length} tasks`;
}

/** The outcomes that ended a pair's done tasks, most frequent first: "3 harness_error". */
function pairOutcomes(p: BenchPair): string[] {
  const counts = new Map<string, number>();
  for (const t of p.tasks ?? []) {
    if (t.state !== "done") continue;
    const o = t.outcome || "no outcome recorded";
    counts.set(o, (counts.get(o) ?? 0) + 1);
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1]).map(([o, n]) => `${n} ${o}`);
}

/** Outcomes that say the harness never ran the task; scoring excludes them (GRPH-1888). */
const PLUMBING = new Set(["never_registered", "harness_error"]);

/**
 * GRPH-2277: a pair whose every done task is plumbing measured nothing, whatever baseline its
 * posts landed in. Returns the first reason a task gave ("" when none did), else null.
 */
function unmeasuredReason(p: BenchPair): string | null {
  const done = (p.tasks ?? []).filter((t) => t.state === "done");
  if (done.length === 0 || !done.every((t) => PLUMBING.has(t.outcome))) return null;
  return done.find((t) => t.detail)?.detail ?? "";
}

function pairLine(p: BenchPair): string {
  const name = `${p.vendor}:${p.model}`;
  const count = pairCount(p);
  const parts: string[] = [];
  const unmeasured = p.state === "done" ? unmeasuredReason(p) : null;
  if (unmeasured !== null) {
    // A baseline of plumbing outcomes scores nothing; its id would read as a measurement.
    if (count) parts.push(count, ...pairOutcomes(p));
    if (!p.baseline_id) parts.push("no baseline posted");
    parts.push(`not measured: ${unmeasured || "no reason given"}`);
  } else if (p.state === "done") {
    // GRPH-2267: a null baseline_id is no baseline — never "recorded".
    if (p.baseline_id) {
      parts.push(`baseline ${p.baseline_id}`);
      if (count) parts.push(count);
    } else {
      if (count) parts.push(count, ...pairOutcomes(p));
      parts.push("no baseline posted");
    }
  } else if (p.state === "failed") {
    parts.push(`failed: ${p.failure || "no reason given"}`);
    if (count) parts.push(count);
  } else if (p.state === "skipped") {
    parts.push(`skipped: ${p.skip_reason || "no reason given"}`);
    if (count) parts.push(count);
  } else {
    parts.push(p.state === "running" ? "running" : "pending");
    if (count) parts.push(count);
  }
  return `${name} — ${parts.join(" · ")}`;
}

function benchHeadline(r: BenchRequest): string {
  if (r.status === "queued") return "Waiting for the line to be idle.";
  if (r.status === "running" && !r.current) {
    // GRPH-2249: bench runs one task per idle tick; between tasks the line has the drain.
    // GRPH-2257 (P113 client-side drift): a future timestamp or an age under one
    // minute reads "just now". relTime clamps the future to 0s and renders the
    // whole sub-minute bucket as "Ns ago", so that bucket is the one to replace.
    const rel = relTime(r.last_task_at);
    const since = rel && /^\d+s ago$/.test(rel) ? "just now" : rel;
    return `Waiting for an idle drain${since ? ` — last task posted ${since}` : ""}.`;
  }
  if (r.status === "running") {
    return r.current ? `Running ${r.current.vendor}:${r.current.model}.` : "Running.";
  }
  if (r.status === "failed") return `Failed: ${r.failure || "no reason given"}`;
  if (r.status === "cancelled") return "Cancelled.";
  return "Done.";
}

/** GRPH-P108 S3: the Benchmark harnesses button and the open or latest request beside it. */
function BenchPanel({ projectId }: { projectId: string }) {
  const { data } = useBenchRequest(projectId);
  const create = useCreateBenchRequest(projectId);
  const req = data?.request ?? null;
  const open = !!req && BENCH_OPEN.has(req.status);
  return (
    <section className="mb-3 flex flex-wrap items-start gap-4 rounded-[12px] border border-line-2 bg-surface px-4 py-3" data-testid="bench-panel">
      <button
        type="button"
        data-testid="bench-button"
        disabled={open || create.isPending}
        onClick={() => create.mutate("quick")}
        className="h-[30px] rounded-[8px] border border-control bg-surface-2 px-3 text-[12px] disabled:opacity-50"
      >
        Benchmark harnesses
      </button>
      <button
        type="button"
        data-testid="bench-full-button"
        disabled={open || create.isPending}
        onClick={() => create.mutate("full")}
        title="Run the whole suite instead of the quick sample"
        className="h-[30px] rounded-[8px] border border-control bg-surface-2 px-3 text-[12px] disabled:opacity-50"
      >
        Full
      </button>
      {create.isError && (
        <span className="text-[12px] text-faint" data-testid="bench-error">The request was not created.</span>
      )}
      {req && (
        <div className="flex min-w-0 flex-1 flex-col gap-1 text-[12px]" data-testid="bench-request" data-status={req.status}>
          <div className="text-fg" data-testid="bench-status">
            <span className="font-mono">{req.status}</span>
            <span className="ml-1 rounded border border-line-2 px-1 text-faint" data-testid="bench-mode">{req.suite === "quick" ? "quick" : "full"}</span> — {benchHeadline(req)}
            {req.finished_at && (
              // GRPH-2270: relative like the waiting headline; the exact stamp stays on hover.
              <span className="ml-2 text-faint" data-testid="bench-finished" title={req.finished_at}>
                finished {relTime(req.finished_at)}
              </span>
            )}
          </div>
          {req.pairs.length > 0 && (
            <ul className="flex flex-col font-mono text-small text-muted">
              {req.pairs.map((p) => (
                <li key={`${p.vendor}:${p.model}`} data-testid="bench-pair" data-state={p.state}>{pairLine(p)}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

/** GRPH-2280: tier map rows whose model the harness no longer offers, with what it offers. */
function UnavailableRows({ cells }: { cells: FleetTierCell[] }) {
  const rows = cells.filter((c) => c.availability?.status === "unavailable");
  if (rows.length === 0) return null;
  return (
    <section className="rounded-[12px] border border-line-2 bg-surface px-4 py-3" data-testid="harness-unavailable-rows">
      <h3 className="mb-1 text-[13px] font-medium">Tier map rows the harness no longer offers</h3>
      {rows.map((c) => (
        <div key={`${c.harness}:${c.tier}`} className="text-[12px] text-muted">
          <code className="font-mono">{c.harness}/{c.tier}</code> names <code className="font-mono">{c.effective_model}</code>
          <UnavailableNote cell={c} />
        </div>
      ))}
    </section>
  );
}
