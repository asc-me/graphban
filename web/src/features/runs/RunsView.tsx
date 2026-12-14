import * as React from "react";
import { Link, useSearchParams } from "react-router-dom";

import { PlannerEmpty, PlannerError } from "@/components/planner/PlannerStates";
import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { useProjectCtx } from "@/features/ProjectContext";
import { useRuns } from "@/lib/queries";
import type { RunRow } from "@/lib/types";

import { outcomeOptions } from "./outcomes";

function when(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function Select({ label, value, onChange, options }: {
  label: string; value: string; onChange: (v: string) => void; options: string[];
}) {
  return (
    <label className="flex items-center gap-1.5 text-[12px] text-muted">
      {label}
      <select
        aria-label={label}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="rounded border border-control bg-surface px-1.5 py-1 text-fg"
      >
        <option value="">All</option>
        {options.map((o) => <option key={o} value={o}>{o}</option>)}
      </select>
    </label>
  );
}

function Row({ r, focused }: { r: RunRow; focused: boolean }) {
  // GRPH-2218: Fleet's "Run report" link lands on `?run=<id>`; that row is the report.
  const ref = React.useRef<HTMLTableRowElement>(null);
  React.useEffect(() => {
    if (focused) ref.current?.scrollIntoView?.({ block: "center" });
  }, [focused]);
  return (
    <tr
      ref={ref}
      data-run-id={r.id}
      aria-current={focused ? "true" : undefined}
      className={focused ? "border-t border-line bg-surface-2 align-top" : "border-t border-line align-top"}
    >
      <td className="px-2 py-1.5 font-medium text-fg"><Link to={`/runs/${encodeURIComponent(r.id)}`} className="underline">{r.name}</Link></td>
      <td className="px-2 py-1.5">{r.scope}</td>
      <td className="px-2 py-1.5">{r.machine}</td>
      <td className="px-2 py-1.5">{when(r.started_at)}</td>
      <td className="px-2 py-1.5">{r.closed_at ? when(r.closed_at) : "—"}</td>
      <td className="px-2 py-1.5">{r.outcome}</td>
      <td className="px-2 py-1.5 text-right">{r.items_built}</td>
      <td className="px-2 py-1.5 text-right">{r.items_reviewed}</td>
      <td className="px-2 py-1.5 text-right">{r.items_bounced}</td>
      <td className="px-2 py-1.5 text-right">{r.items_merged}</td>
      <td className="px-2 py-1.5 text-right">{r.pr_count}</td>
      <td className="px-2 py-1.5 text-right">{typeof r.tokens === "number" ? r.tokens.toLocaleString() : r.tokens}</td>
      <td className="px-2 py-1.5">{r.exit_reason}</td>
    </tr>
  );
}

/** Observe Runs (GRPH-2215): one row per supervisor drain on this box, newest first. */
export function RunsView() {
  const { activeId } = useProjectCtx();
  const [params] = useSearchParams();
  const focusRun = params.get("run");
  const [outcome, setOutcome] = React.useState("");
  const [scope, setScope] = React.useState(params.get("scope") ?? "");
  const [machine, setMachine] = React.useState("");
  const { data, isLoading, isError, refetch } = useRuns(activeId, {
    outcome: outcome || undefined, scope: scope || undefined, machine: machine || undefined,
  });
  // The filter options come from the unfiltered ledger the server reports, so picking one
  // does not strip the others from the list.
  const retention = data?.retention_days ?? 90;
  const outcomes = React.useMemo(() => outcomeOptions((data?.runs ?? []).map((r) => r.outcome)), [data]);

  return (
    <div className="flex flex-col gap-3 p-4">
      <PlaceHeader
        viewName="Runs"
        purpose={`Every supervisor drain on this box, kept ${retention} days after it ends`}
      />
      <div className="flex flex-wrap gap-3">
        <Select label="Outcome" value={outcome} onChange={setOutcome} options={outcomes} />
        <Select label="Scope" value={scope} onChange={setScope} options={data?.scopes ?? []} />
        <Select label="Machine" value={machine} onChange={setMachine} options={data?.machines ?? []} />
      </div>
      {isError ? (
        <PlannerError title="Runs unavailable" onRetry={() => void refetch()} />
      ) : isLoading || !data ? (
        <div className="text-[12px] text-muted">Loading runs…</div>
      ) : data.runs.length === 0 ? (
        <PlannerEmpty title="No runs" description="No supervisor has run here yet, or none match these filters." />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-[12px] text-fg-2">
            <thead className="text-muted">
              <tr>
                {["Name", "Scope", "Machine", "Started", "Ended", "Outcome", "Built", "Reviewed",
                  "Bounced", "Merged", "PRs", "Tokens", "Exit reason"].map((h) => (
                  <th key={h} className="px-2 py-1.5 font-normal">{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>{data.runs.map((r) => <Row key={r.id} r={r} focused={r.id === focusRun} />)}</tbody>
          </table>
          <p className="mt-2 text-small text-faint">
            Agent call detail expires after {data.call_detail_retention_days} days: an older
            run&apos;s timeline reads &ldquo;call detail expired&rdquo;.
          </p>
        </div>
      )}
    </div>
  );
}
