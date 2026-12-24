import { useItemPieces } from "@/lib/queries";
import type { ItemPiece } from "@/lib/types";

/** The fence a block record opens with in an item's description (`services/blocks.py`). */
export const isBlock = (description: string | undefined) => /^```block[ \t]*\r?$/m.test(description ?? "");

const STATE_TONE: Record<ItemPiece["state"], string> = {
  done: "text-st-done",
  running: "text-accent",
  waiting: "text-muted",
};

function spent(p: ItemPiece): string | null {
  if (p.attempts === 0) return null;
  if (p.tokens_reported === 0) return "tokens not reported";
  const total = ((p.tokens_in ?? 0) + (p.tokens_out ?? 0)).toLocaleString("en-US");
  return p.tokens_reported < p.attempts
    ? `${total} tokens (${p.tokens_reported} of ${p.attempts} attempts reported)`
    : `${total} tokens`;
}

/** A block's pieces: which are done, running or waiting, and what each took (GRPH-2840). */
export function BlockPieces({ itemId }: { itemId: string }) {
  const { data, isError } = useItemPieces(itemId, true);
  if (isError) return <p className="text-body text-st-blocked">The pieces could not be read.</p>;
  if (!data) return <p className="text-body text-faint">Loading…</p>;
  if (!data.pieces?.length || !data.counts)
    return <p className="text-body text-faint">This item&apos;s block record cannot be read, so its pieces are not known.</p>;
  const { done, running, waiting } = data.counts;
  return (
    <div className="space-y-2">
      <p className="text-body text-fg-2" data-testid="piece-counts">
        {done} done · {running} running · {waiting} waiting
      </p>
      {data.pieces.map((p) => {
        const facts = [
          p.tier && `tier ${p.tier}`,
          p.model || p.vendor,
          p.by === "parent" && "block parent",
          p.attempts > 0 && `${p.attempts} attempt${p.attempts > 1 ? "s" : ""}`,
          spent(p),
          p.outcome === "signed_off" && "signed off",
        ].filter(Boolean);
        return (
          <div key={p.id} data-testid={`piece-${p.id}`} className="rounded-[10px] border border-line-2 bg-surface-2 p-2.5">
            <div className="flex items-center gap-2 font-mono text-[10.5px]">
              <span className="text-fg-2">{p.id}</span>
              <span className={STATE_TONE[p.state]}>{p.state}</span>
            </div>
            <p className="mt-1 break-words text-[12px] leading-relaxed text-fg-2">{p.job}</p>
            {facts.length > 0 && <p className="mt-1 text-[11px] text-muted">{facts.join(" · ")}</p>}
            {p.returned && <p className="mt-1 break-words text-[11px] text-[#e0b34a]">Came back: {p.returned}</p>}
          </div>
        );
      })}
    </div>
  );
}
