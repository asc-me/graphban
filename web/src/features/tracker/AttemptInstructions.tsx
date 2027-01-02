import { useItemInstructions } from "@/lib/queries";

/** What each attempt's child was told (GRPH-3731). An attempt with nothing kept says
 *  "not recorded" — never an empty instruction list, which would read as "told nothing". */
export function AttemptInstructions({ itemId }: { itemId: string }) {
  const { data, isError } = useItemInstructions(itemId, true);
  if (isError) return <p className="text-body text-st-blocked">The instructions could not be read.</p>;
  if (!data) return <p className="text-body text-faint">Loading…</p>;
  // A payload with no attempts list is unread, not "no attempts" — the layout harness
  // answers unmatched paths with `[]`, and `.length` on that used to crash the panel.
  if (!Array.isArray(data.attempts))
    return <p className="text-body text-st-blocked">The instructions could not be read.</p>;
  if (!data.attempts.length)
    return <p className="text-body text-faint">No attempts.</p>;
  return (
    <div className="space-y-2">
      {data.attempts.map((a, i) => (
        <div key={a.delegation_id} data-testid={`attempt-instructions-${a.delegation_id}`}
             className="rounded-[10px] border border-line-2 bg-surface-2 p-2.5">
          <div className="mb-1 font-mono text-[10px] uppercase tracking-wide text-faint">
            Attempt {i + 1}
          </div>
          {a.recorded && a.text ? (
            <pre className="whitespace-pre-wrap break-words text-[12px] leading-relaxed text-fg-2">{a.text}</pre>
          ) : (
            <p className="text-body text-faint" data-testid={`attempt-not-recorded-${a.delegation_id}`}>
              not recorded
            </p>
          )}
        </div>
      ))}
    </div>
  );
}
