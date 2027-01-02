import { useProjectCtx } from "@/features/ProjectContext";
import { hasSendingRepository, useContributionReady, useContributions } from "@/lib/queries";
import type { ContributionReadyGroup } from "@/lib/types";

/** What is ready to send to a target: finished tickets still `not_sent`, grouped by PRD or
 * line (GRPH-3565, P170). A ticket that is not done, already sent, or building in an `own`
 * or `follow` repository is not here — the server decides, so the page never shows an empty
 * list where the truth is "nothing finished yet" versus "not a contributing repository". */
function GroupHeading({ group }: { group: ContributionReadyGroup }) {
  if (!group.id) return <>{group.title}</>;
  return (
    <>
      <span className="font-mono">{group.id}</span>
      {": "}
      {group.title}
    </>
  );
}

export function ContributionsView() {
  const { activeId } = useProjectCtx();
  const { data, isLoading, error } = useContributionReady(activeId);
  const contributionsQ = useContributions(activeId);
  const sendsAnywhere = contributionsQ.isSuccess
    && hasSendingRepository(contributionsQ.data?.contributions);
  const groups = data?.groups ?? [];
  return (
    <div className="p-6 max-w-4xl">
      <div className="mb-4">
        <h1 className="text-lg font-semibold">Contributions</h1>
        <p className="text-sm text-muted">
          Finished tickets that have not been sent to a target yet.
        </p>
      </div>
      {isLoading ? (
        <p>Loading…</p>
      ) : error ? (
        <p role="alert">Could not load contributions: {(error as Error).message}</p>
      ) : groups.length === 0 ? (
        <p data-testid="contributions-empty" className="text-muted">
          {contributionsQ.isSuccess && !sendsAnywhere
            ? "No repository in this project sends work to another one."
            : "Nothing is ready to send."}
        </p>
      ) : (
        <div className="space-y-6">
          {groups.map((group) => (
            <section
              key={`${group.kind}-${group.id ?? "none"}`}
              data-testid={`contribution-group-${group.id ?? "none"}`}
              className="mb-6"
            >
              <h2 className="text-base font-medium">
                <GroupHeading group={group} />
              </h2>
              <ul className="mt-2 space-y-1">
                {group.items.map((item) => (
                  <li key={item.id} data-testid={`contribution-item-${item.id}`}>
                    <span className="font-mono text-sm">{item.id}</span>{" "}
                    <span>{item.title}</span>
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </div>
      )}
    </div>
  );
}
