import { errorDetail } from "@/lib/errors";
import { useConnectedRepos } from "@/lib/queries";
import { relTime } from "@/lib/relTime";
import type { ConnectedRepo } from "@/lib/types";

/** Connected repositories on the project page (GRPH-2692): per repository on the project's list,
 * the machines whose `gban setup` / `gban adopt` reported it and when each last did. A listed
 * repository no machine reported reads "not connected" with the `gban adopt` command that
 * connects it. A reported checkout not on the list follows, marked so, so nothing reported is
 * hidden. A failed read says so; it never reads as "not connected". */
export function ConnectedReposCard({ projectId }: { projectId: string }) {
  const q = useConnectedRepos(projectId);
  if (!projectId) return null;
  const repos = q.data?.repos;
  return (
    <section
      data-testid="connected-repos"
      aria-labelledby="connected-repos-h"
      className="mt-4 rounded-[14px] border border-line-2 bg-surface/40 p-4"
    >
      <h2 id="connected-repos-h" className="mb-2 text-[13.5px] font-semibold tracking-[-0.2px]">
        Connected repositories
      </h2>
      {q.isPending ? (
        <p className="text-body text-faint">Loading…</p>
      ) : !repos ? (
        <p className="text-body text-red-500">{errorDetail(q.error, "Could not read connected repositories")}</p>
      ) : repos.length === 0 ? (
        <p className="text-body text-faint">
          No repository is listed and none has reported. Run <code>{q.data!.command}</code> in a checkout.
        </p>
      ) : (
        <ul className="divide-y divide-line-2">
          {repos.map((r) => (
            <RepoRow key={r.repo || `path:${r.machines[0]?.path ?? ""}`} r={r} />
          ))}
        </ul>
      )}
    </section>
  );
}

function RepoRow({ r }: { r: ConnectedRepo }) {
  const name = r.repo || r.machines[0]?.path || "(no remote)";
  return (
    <li data-testid={`connected-repo-${name}`} className="py-2 text-body">
      <div className="flex flex-wrap items-baseline gap-2">
        <code className="text-fg-2">{name}</code>
        {!r.listed && <span className="text-[12px] text-faint">not on the project&apos;s list</span>}
        {!r.connected && <span className="text-[12px] text-st-review">not connected</span>}
      </div>
      {r.connected ? (
        <ul className="mt-1 space-y-0.5 text-[12px] text-muted">
          {r.machines.map((m) => (
            <li key={`${m.id}:${m.path}`}>
              <span className="text-fg-2">{m.machine}</span> · <code>{m.path}</code> ·{" "}
              <span title={m.at}>reported {relTime(m.at)}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="mt-1 text-[12px] text-muted">
          In a checkout of it, run <code>{r.command}</code>
        </p>
      )}
    </li>
  );
}
