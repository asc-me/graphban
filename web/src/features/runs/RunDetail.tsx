import { Link, useParams } from "react-router-dom";

import { PlannerError } from "@/components/planner/PlannerStates";
import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { useProjectCtx } from "@/features/ProjectContext";
import { useRunDetail } from "@/lib/queries";

const CHECK_LABELS: Record<string, string> = {
  orphaned_branches: "Orphaned branches",
  unsigned_reviews: "Unsigned reviews",
  red_ci: "Red CI on this run's PRs",
  offline_agents: "Offline agents still holding work",
};

function when(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

/** Run detail (GRPH-2216): timeline, children and the left-behind checks, run at read time. */
export function RunDetailView() {
  const { runId } = useParams();
  const { activeId } = useProjectCtx();
  const { data, isLoading, isError, refetch } = useRunDetail(activeId, runId);

  if (isError) return <div className="p-4"><PlannerError title="Run unavailable" onRetry={() => void refetch()} /></div>;
  if (isLoading || !data) return <div className="p-4 text-[12px] text-muted">Loading run…</div>;
  const { run, timeline, children, left_behind: lb } = data;

  return (
    <div className="flex flex-col gap-4 p-4 text-[12px] text-fg-2">
      <PlaceHeader viewName={`Run ${run.name}`} purpose={`${run.scope} · ${run.outcome}`} />
      <Link to="/runs" className="text-muted underline">← All runs</Link>

      <section aria-label="Timeline">
        <h3 className="mb-1 font-medium text-fg">Timeline</h3>
        {timeline.note ? (
          <p>{timeline.note}</p>
        ) : timeline.events.length === 0 ? (
          <p className="text-muted">No claims, reviews, bounces or merges recorded.</p>
        ) : (
          <ul>
            {timeline.events.map((e, i) => (
              <li key={i}>{when(e.ts)} — {e.action || e.kind} {e.item} ({e.agent_id})</li>
            ))}
          </ul>
        )}
      </section>

      <section aria-label="Children">
        <h3 className="mb-1 font-medium text-fg">Children</h3>
        {children.length === 0 ? <p className="text-muted">No children recorded.</p> : (
          <table className="w-full text-left">
            <thead className="text-muted"><tr>
              {["Item", "Vendor", "Model", "Wall clock", "Outcome"].map((h) => <th key={h} className="px-2 py-1 font-normal">{h}</th>)}
            </tr></thead>
            <tbody>{children.map((c) => (
              <tr key={c.id} className="border-t border-line">
                <td className="px-2 py-1">{c.item_id}</td><td className="px-2 py-1">{c.vendor}</td>
                <td className="px-2 py-1">{c.model}</td>
                <td className="px-2 py-1">{typeof c.wall_seconds === "number" ? `${c.wall_seconds}s` : c.wall_seconds}</td>
                <td className="px-2 py-1">{c.outcome}</td>
              </tr>
            ))}</tbody>
          </table>
        )}
      </section>

      <section aria-label="Left behind">
        <h3 className="mb-1 font-medium text-fg">Left behind</h3>
        {lb.nothing_left_behind && <p>Nothing left behind</p>}
        <ul>
          {lb.checks.map((c) => (
            <li key={c.name}>
              <span className="text-fg">{CHECK_LABELS[c.name] ?? c.name}</span>: {c.result}
              {c.found.length > 0 && <ul className="ml-4 list-disc">{c.found.map((f) => <li key={f}>{f}</li>)}</ul>}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
