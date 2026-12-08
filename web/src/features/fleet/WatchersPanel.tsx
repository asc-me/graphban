import * as React from "react";

import { Button } from "@/components/ui/button";
import { errorDetail } from "@/lib/errors";
import { useSetWatcherPause, useWatchers } from "@/lib/queries";
import type { WatcherRow } from "@/lib/types";

const LAST_KIND_LABEL: Record<NonNullable<WatcherRow["last_kind"]>, string> = {
  watcher_cap: "spend cap",
  watcher_refused: "refused",
  watcher_notice: "notice",
};

/**
 * The project's standing watchers, by wave tag, with Pause/Resume (GRPH-2307, P115 D3: "a
 * person can pause a watcher from the box UI"). A paused watcher's next cycle starts nothing;
 * children already running finish. A tag is listed once it has posted a notice or been paused.
 */
export function WatchersPanel({ projectId }: { projectId: string }) {
  const q = useWatchers(projectId);
  const pause = useSetWatcherPause(projectId);
  const [err, setErr] = React.useState<string | null>(null);
  const rows = q.data?.watchers ?? [];

  async function toggle(row: WatcherRow) {
    setErr(null);
    try {
      await pause.mutateAsync({ watcher: row.watcher, paused: !row.paused });
    } catch (e) {
      setErr(errorDetail(e, "Could not change the watcher."));
    }
  }

  return (
    <section className="mb-6" data-testid="fleet-watchers">
      <h2 className="mb-2 text-[13px] font-semibold text-fg-2">Watchers</h2>
      {q.isError && !q.data ? (
        <p className="text-[12px] text-st-blocked" data-testid="watchers-error">Could not load watchers.</p>
      ) : !q.data ? (
        <p className="text-[12px] text-muted">Loading watchers…</p>
      ) : rows.length === 0 ? (
        <p className="text-[12px] text-muted" data-testid="watchers-empty">
          No watcher has posted a notice in this project, and none is paused.
        </p>
      ) : (
        <ul className="divide-y divide-line rounded-[11px] border border-line">
          {rows.map((row) => (
            <li key={row.watcher} className="flex items-center gap-3 px-3 py-2" data-testid="watcher-row" data-watcher={row.watcher}>
              <span className="font-mono text-[12px] text-fg-2">{row.watcher.replace(/-+$/, "")}</span>
              <span
                data-testid="watcher-state"
                className={row.paused
                  ? "rounded-md border border-st-blocked/40 px-1.5 py-0.5 font-mono text-[10px] text-st-blocked"
                  : "rounded-md border border-line-2 px-1.5 py-0.5 font-mono text-[10px] text-muted"}
              >
                {row.paused ? "paused" : "running"}
              </span>
              <span className="min-w-0 flex-1 truncate text-[12px] text-muted" title={row.last_title ?? undefined}>
                {row.last_kind ? `${LAST_KIND_LABEL[row.last_kind]}: ${row.last_title ?? ""}` : "no notice yet"}
              </span>
              <Button
                size="sm"
                variant="outline"
                onClick={() => toggle(row)}
                disabled={pause.isPending}
                data-testid="watcher-pause-toggle"
              >
                {row.paused ? "Resume" : "Pause"}
              </Button>
            </li>
          ))}
        </ul>
      )}
      {err && <p role="alert" className="mt-1.5 text-[12px] text-st-blocked">{err}</p>}
    </section>
  );
}
