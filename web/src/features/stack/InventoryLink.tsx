import * as React from "react";

import { api } from "@/lib/api";
import { useStackInventory } from "@/lib/queries";

function save(text: string, name: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "application/json" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

/**
 * The dependency inventory the box keeps (GRPH-3186, P152 S2): a download link with its
 * commit, time and stale mark beside it. The file is fetched with the reader's credential,
 * so there is no public URL. A failed download is shown here and changes nothing else.
 */
export function InventoryLink({ projectId }: { projectId: string }) {
  const q = useStackInventory(projectId);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const inv = q.data;
  if (!inv) return null;

  if (!inv.kept || !inv.scan_id) {
    return (
      <p className="mb-3 text-[12px] text-muted" data-testid="stack-inventory-none">
        Dependency inventory: none kept — no complete inventory run has been recorded.
      </p>
    );
  }

  const sha = (inv.scanned_sha || "").slice(0, 12);
  const when = (inv.scanned_at || "").slice(0, 16).replace("T", " ");
  const onDownload = async () => {
    setBusy(true);
    setError(null);
    try {
      const text = await api.downloadStackInventory(projectId, inv.scan_id as string);
      save(text, `inventory-${projectId}-${sha}.json`);
    } catch (e) {
      // The api module's error carries the HTTP status; 410 is "no longer kept".
      const gone = (e as { status?: number } | null)?.status === 410;
      setError(
        gone
          ? "inventory no longer kept — a newer run replaced it; reload to get the latest"
          : `download failed: ${e instanceof Error ? e.message : String(e)}`,
      );
      if (gone) void q.refetch();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px]"
      data-testid="stack-inventory"
    >
      <span className="text-fg-2">Dependency inventory</span>
      <button
        type="button"
        onClick={onDownload}
        disabled={busy}
        className="rounded-[8px] border border-control bg-surface-2 px-2 py-0.5 text-fg-2 hover:border-control-hover disabled:opacity-60"
        data-testid="stack-inventory-download"
      >
        {busy ? "Downloading…" : "Download"}
      </button>
      <span className="font-mono text-muted-2" data-testid="stack-inventory-meta">
        {sha} · {when} · {inv.components ?? 0} components · {inv.no_licence ?? 0} with no licence
      </span>
      {inv.stale && (
        <span
          className="rounded border border-amber-500/50 px-1.5 py-px text-amber-500"
          title={(inv.stale_reasons || []).join("; ")}
          data-testid="stack-inventory-stale"
        >
          stale: {(inv.stale_reasons || []).join("; ")}
        </span>
      )}
      {error && (
        <span className="text-danger" role="alert" data-testid="stack-inventory-error">
          {error}
        </span>
      )}
    </div>
  );
}
