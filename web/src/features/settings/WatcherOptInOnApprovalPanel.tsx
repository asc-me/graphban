import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useSetOrgWatcherOptIn, useSetWatcherOptInOnApproval } from "@/lib/queries";
import type { Org } from "@/lib/types";

type Choice = "inherit" | "on" | "off";

const toChoice = (v: boolean | null | undefined): Choice => (v == null ? "inherit" : v ? "on" : "off");
const fromChoice = (c: Choice): boolean | null => (c === "inherit" ? null : c === "on");

/** "New approvals start opted in to the standing watcher" (GRPH-2406, GRPH-2726). Each project inherits
 * the org default — on unless the org turned it off — or sets its own on/off. It acts only when a PRD is
 * approved, so it changes no PRD that already exists, never turns on merge, and never overrides a PRD
 * whose opt-in a person set by hand. */
export function WatcherOptInOnApprovalPanel() {
  const { active } = useProjectCtx();
  const set = useSetWatcherOptInOnApproval(active?.id ?? "");
  if (!active) return null;
  const resolved = active.watcher_opt_in_resolved ?? true;
  const fromOrg = (active.watcher_opt_in_on_approval_source ?? "org") === "org";
  return (
    <div className="mb-4" data-testid="watcher-opt-in-on-approval">
      <div className="text-body font-medium text-fg-2">Standing watcher</div>
      <p className="mb-2 text-[12px] text-faint">
        A PRD-approved watcher starts only opted-in PRDs. While this is on, a PRD approved from now on starts
        opted in; PRDs already approved are left as they are, a PRD someone opted out by hand stays out, and
        merge is still each PRD&apos;s own choice. Only a project owner or admin can change this.
      </p>
      <p className="mb-2 text-body text-fg-2" data-testid="watcher-opt-in-resolved">
        New approvals start opted in: <strong>{resolved ? "on" : "off"}</strong>,{" "}
        {fromOrg ? "from the org" : "set on this project"}
      </p>
      <label className="flex items-center gap-2.5 text-body text-fg-2">
        <span>New approvals start opted in to the standing watcher</span>
        <select
          aria-label="New approvals start opted in to the standing watcher"
          className="h-7 rounded-[6px] border border-control bg-surface-2 px-2 text-[12px]"
          value={toChoice(active.watcher_opt_in_on_approval)}
          disabled={set.isPending}
          onChange={(e) => set.mutate(fromChoice(e.target.value as Choice))}
        >
          <option value="inherit">Use the org default</option>
          <option value="on">On for this project</option>
          <option value="off">Off for this project</option>
        </select>
      </label>
      {set.isError && <p className="mt-1 text-body text-red-500">{errorDetail(set.error, "Could not save")}</p>}
    </div>
  );
}

/** Organization → Standing watcher (GRPH-2726): the default every project without its own override
 * follows. On unless an org owner or admin turns it off; members see it read-only. */
export function OrgWatcherOptInDefault({ org }: { org: Org }) {
  const set = useSetOrgWatcherOptIn(org.id);
  const on = org.watcher_opt_in_on_approval ?? true;
  const canManage = org.role === "owner" || org.role === "admin";
  return (
    <section className="mb-8" data-testid="org-watcher-opt-in">
      <div className="mb-2 text-body font-medium text-fg-2">Standing watcher</div>
      <p className="mb-2 text-[12px] text-faint">
        Projects that don&apos;t set their own choice follow this. While it is on, a PRD approved from now on
        starts opted in to the standing watcher; PRDs already approved are left as they are.
      </p>
      <label className="flex cursor-pointer items-start gap-2.5 text-body text-fg-2">
        <input
          type="checkbox"
          className="mt-0.5 accent-accent"
          aria-label="Approved PRDs start opted in to the standing watcher (org default)"
          checked={on}
          disabled={!canManage || set.isPending}
          onChange={(e) => set.mutate(e.target.checked)}
        />
        <span>Approved PRDs start opted in to the standing watcher</span>
      </label>
      {set.isError && <p className="mt-1 text-body text-red-500">{errorDetail(set.error, "Could not save")}</p>}
    </section>
  );
}
