import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useSetWatcherOptInOnApproval } from "@/lib/queries";

/** "New approvals start opted in to the standing watcher" (GRPH-2406). Off by default. It acts only
 * when a PRD is approved, so it changes no PRD that already exists, never turns on merge, and never
 * overrides a PRD whose opt-in a person set by hand. */
export function WatcherOptInOnApprovalPanel() {
  const { active } = useProjectCtx();
  const set = useSetWatcherOptInOnApproval(active?.id ?? "");
  if (!active) return null;
  return (
    <div className="mb-4" data-testid="watcher-opt-in-on-approval">
      <div className="text-body font-medium text-fg-2">Standing watcher</div>
      <p className="mb-2 text-[12px] text-faint">
        A PRD-approved watcher starts only opted-in PRDs. With this on, a PRD approved from now on starts
        opted in; PRDs already approved are left as they are, a PRD someone opted out by hand stays out, and
        merge is still each PRD&apos;s own choice. Only a project owner or admin can change this.
      </p>
      <label className="flex cursor-pointer items-start gap-2.5 text-body text-fg-2">
        <input
          type="checkbox"
          className="mt-0.5 accent-accent"
          aria-label="New approvals start opted in to the standing watcher"
          checked={!!active.watcher_opt_in_on_approval}
          disabled={set.isPending}
          onChange={(e) => set.mutate(e.target.checked)}
        />
        <span>New approvals start opted in to the standing watcher</span>
      </label>
      {set.isError && <p className="mt-1 text-body text-red-500">{errorDetail(set.error, "Could not save")}</p>}
    </div>
  );
}
