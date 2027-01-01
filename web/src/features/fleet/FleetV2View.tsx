import { Link } from "react-router-dom";

import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { useProjectCtx } from "@/features/ProjectContext";
import { useConfig, useFleet } from "@/lib/queries";
import { projectPath } from "@/lib/routes";
import { FleetPageTabs } from "./FleetPageTabs";
import { MatrixTable, TierMapPanel } from "./matrixTable";
import { MixAllocation } from "./MixAllocation";

/**
 * Fleet.v2 — tier map, catalog and spawn mix only (GRPH-866, GRPH-1003).
 *
 * Roster, seats, and wave controls stay on Fleet.v1. Mixing those into this page
 * made the redesign look like a banner on the old UI.
 *
 * The tier map reads `/fleet/tier-map` itself instead of taking `matrix.cells` off the
 * polled `useFleet` this view already makes: the panel holds an unsaved draft, and a 15s poll
 * landing underneath it is how an operator loses an edit. Both are keyed on the same project
 * id, so they cannot disagree about which deployment they are describing.
 */
function StaleReviewKeyDrains({ rows }: {
  rows?: { agent_id: string; name: string; version: string }[] | null;
}) {
  if (!rows || rows.length === 0) return null;
  return (
    <section className="mb-6 rounded-[11px] border border-st-review/40 p-3" data-testid="stale-review-key-drains">
      <h2 className="mb-1 text-lead font-semibold text-fg">Drains too old to mint a review key</h2>
      <p className="mb-2 text-[12px] text-muted">
        These drains did not declare the review_keys capability. Each is named with the fleet version it reported.
      </p>
      <ul className="space-y-1">
        {rows.map((row) => (
          <li key={row.agent_id} className="text-small">
            <span className="font-medium text-fg">{row.name}</span>
            <span className="ml-2 font-mono text-faint">{row.version}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}

export function FleetV2View() {
  const { activeId, active } = useProjectCtx();
  const { data: config } = useConfig();
  const { data, refetch, isError } = useFleet(activeId);
  const loading = !data && !isError;
  const failed = !data && !!isError;
  const viewHref = (view: string) =>
    config?.hosted_mode && active?.tag ? projectPath(active.tag, view) : `/${view}`;

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="fleet-v2">
      <PlaceHeader
        viewName="Fleet"
        purpose="What can run, which model each harness runs, and how you allocate it. Roster and waves are on the Fleet management tab."
        action={
          <div className="flex items-center gap-3 text-[12px]">
            <Link to={viewHref("harness")} className="text-muted transition-colors hover:text-fg-2">
              Harness performance
            </Link>
            <Link to={viewHref("outposts")} className="text-muted transition-colors hover:text-fg-2">
              Outposts
            </Link>
          </div>
        }
      />
      <FleetPageTabs active="harness" />
      <div className="min-h-0 flex-1 overflow-y-auto p-6">
        <div data-testid="fleet-v2-content">
          <StaleReviewKeyDrains rows={data?.stale_review_key_drains} />
          {/* Design order: Harness catalog → Tier map → Allocation. */}
          <MatrixTable
            rows={data?.matrix?.rows ?? []}
            harnessHref={viewHref("harness")}
            loading={loading}
            error={failed}
            onRetry={() => { void refetch(); }}
          />
          <TierMapPanel
            projectId={activeId}
            harnessHref={viewHref("harness")}
          />
        <MixAllocation
          projectId={activeId}
          profile={data?.profile ?? null}
          rows={data?.matrix?.rows ?? []}
          recent={data?.mix}
          onSaved={() => { void refetch(); }}
          loading={loading || failed}
        />
        </div>
      </div>
    </div>
  );
}
