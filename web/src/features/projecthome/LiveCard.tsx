import { StageStrip, type Stage } from "@/components/kit/StageStrip";
import { errorDetail } from "@/lib/errors";
import { useLiveStages } from "@/lib/queries";

/**
 * The Dashboard's Live card (PRD-144): the Stage Strip read from GET /live/stages, the count of
 * agents on now, and one line naming the stage where something needs a person. A failed read
 * gets a named empty state — never a strip of zeros that reads as "nothing is happening".
 * `needsYouAt` comes from the caller (a review waiting for a sign-off is the Review stage).
 */
export function LiveCard({ projectId, needsYouAt }: { projectId: string; needsYouAt?: Stage | null }) {
  const q = useLiveStages(projectId);
  const counts: Partial<Record<Stage, number>> = {};
  for (const s of q.data?.stages ?? []) counts[s.stage] = s.agents;
  // Who is on is the server's count, never the sum of the strip: one agent can hold tickets
  // at two stages, and an idle agent holds none (GRPH-2936).
  const on = q.data?.online_agents;
  const total = typeof on === "number" && Number.isFinite(on) ? on : null;
  return (
    <section data-testid="live-card" aria-labelledby="live-card-h">
      <div className="mb-2.5 flex flex-wrap items-baseline gap-x-1.5">
        <h2 id="live-card-h" className="text-[13.5px] font-semibold tracking-[-0.2px]">Live</h2>
        <span aria-hidden className="text-faint">·</span>
        <p className="text-[12px] text-muted">Where agents are working now.</p>
      </div>
      <div className="rounded-[14px] border border-line-2 bg-surface/40 p-4">
        {q.data === undefined && q.isError && (
          <p data-testid="live-card-empty" role="alert" className="text-body text-muted">
            Live stages could not be read. {errorDetail(q.error, "The stage count read failed.")}
          </p>
        )}
        {q.data === undefined && !q.isError && <p className="text-[12px] text-faint">Loading stages.</p>}
        {q.data !== undefined && (
          <>
            <StageStrip counts={counts} active={needsYouAt ?? null} />
            <p data-testid="live-agents-now" className="mt-3 text-body text-fg-2">
              {total === null ? (
                "Agents on now: not reported by this server."
              ) : (
                <>
                  <span className="font-mono">{total}</span> {total === 1 ? "agent" : "agents"} on now
                </>
              )}
            </p>
            {needsYouAt && (
              <p data-testid="live-needs-you" className="mt-1 text-body text-st-needs_you">
                Needs you at {needsYouAt[0]!.toUpperCase() + needsYouAt.slice(1)}.
              </p>
            )}
          </>
        )}
      </div>
    </section>
  );
}
