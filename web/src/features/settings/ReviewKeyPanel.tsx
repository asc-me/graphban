import { Button } from "@/components/ui/button";
import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useReviewKey, useSetReviewKey } from "@/lib/queries";

/** Settings → Project → Review key (GRPH-3504): advise marks a review on the build's key,
 * enforce refuses it. Shows the last days' counts and the drains that still produce same-key
 * reviews. Only an owner or an admin can change it; others see the server's refusal. */
export function ReviewKeyPanel() {
  const { active } = useProjectCtx();
  const projectId = active?.id ?? "";
  const q = useReviewKey(projectId);
  const set = useSetReviewKey(projectId);
  if (!active || !q.data) return null;
  const { level, days, same, different, not_recorded, same_key_drains } = q.data;
  return (
    <section aria-label="Review key" className="space-y-3">
      <h3 className="text-[15px] font-semibold">Review key</h3>
      <p className="text-[13px] text-fg-2">
        A review should run on a different API key than the build. At advise a review on the
        build&apos;s key is accepted and marked &quot;same key as the build&quot;. At enforce it is refused.
      </p>
      <div role="group" aria-label="Review key level" className="inline-flex gap-2">
        {(["advise", "enforce"] as const).map((l) => (
          <Button key={l} size="sm" variant={level === l ? "default" : "outline"}
            aria-pressed={level === l} disabled={set.isPending || level === l}
            onClick={() => set.mutate(l)}>
            {l === "advise" ? "Advise" : "Enforce"}
          </Button>
        ))}
      </div>
      {set.isError ? <p role="alert" className="text-[13px] text-danger">{errorDetail(set.error, "Could not change the review key level")}</p> : null}
      <p className="text-[13px]">
        Last {days} days: {same} on the same key, {different} on a different key, {not_recorded} not recorded.
      </p>
      {same_key_drains.length ? (
        <ul className="text-[13px] text-fg-2">
          {same_key_drains.map((d) => (
            <li key={d.drain}>{d.drain}: {d.reviews} same-key review{d.reviews === 1 ? "" : "s"}</li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
