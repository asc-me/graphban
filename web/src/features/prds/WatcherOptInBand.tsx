import * as React from "react";

import { errorDetail } from "@/lib/errors";
import { usePrdWatcherOptIn, useSetPrdWatcherOptIn } from "@/lib/queries";

/**
 * A PRD's standing-watcher opt-in and its merge choice (GRPH-2307, P115 D2). A watcher starts
 * only opted-in PRDs. The PRD's owner or a project admin switches them; anyone else sees the
 * state read-only with the server's reason. Opting out clears merge on the server, so the merge
 * box is off and disabled whenever opt-in is off. When the opt-in came from the project's
 * "new approvals start opted in" setting (GRPH-2406) the band says so; switching it here makes
 * it the person's choice, which that setting never overrides.
 */
export function WatcherOptInBand({ prdId }: { prdId: string }) {
  const q = usePrdWatcherOptIn(prdId);
  const set = useSetPrdWatcherOptIn(prdId);
  const [err, setErr] = React.useState<string | null>(null);
  const state = q.data;
  if (!state) return null;
  const locked = !state.can_set || set.isPending;

  async function send(body: { opt_in: boolean; merge?: boolean }) {
    setErr(null);
    try {
      await set.mutateAsync(body);
    } catch (e) {
      setErr(errorDetail(e, "Could not change the watcher opt-in."));
    }
  }

  return (
    <div className="flex flex-none flex-wrap items-center gap-x-4 gap-y-1 border-b border-line px-5 py-2 text-small text-muted" data-testid="watcher-opt-in">
      <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Watcher</span>
      <label className="inline-flex items-center gap-1.5">
        <input
          type="checkbox"
          data-testid="watcher-opt-in-toggle"
          checked={state.opt_in}
          disabled={locked}
          onChange={(e) => send(e.target.checked ? { opt_in: true, merge: state.merge } : { opt_in: false })}
        />
        Opted in to standing watchers
      </label>
      <label className="inline-flex items-center gap-1.5">
        <input
          type="checkbox"
          data-testid="watcher-merge-toggle"
          checked={state.opt_in && state.merge}
          disabled={locked || !state.opt_in}
          onChange={(e) => send({ opt_in: true, merge: e.target.checked })}
        />
        Watcher may merge
      </label>
      {state.opt_in && (state.source === "project_setting" || state.source === "org_setting") && (
        <span data-testid="watcher-opt-in-source" className="text-faint">
          Opted in at approval by the {state.source === "org_setting" ? "org default" : "project setting"}.
        </span>
      )}
      {!state.can_set && state.reason && (
        <span data-testid="watcher-opt-in-reason" className="text-faint">
          Read-only: {state.reason}.
        </span>
      )}
      {err && <span role="alert" className="text-st-blocked">{err}</span>}
    </div>
  );
}
