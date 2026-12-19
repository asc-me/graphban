import type { PrdRenumberNotice } from "@/lib/types";

/** Same shape as ``_citation_label`` in spec_ids.py: ``where (id)``. */
function citationLabel(citation: PrdRenumberNotice["citations"][number]): string {
  const where = citation.where || "unknown";
  if (citation.id === undefined || citation.id === "") return where;
  return `${where} (${citation.id})`;
}

/** The rename stays on the page until a person dismisses it (GRPH-2537). */
export function RenumberNotice({
  notices,
  onDismiss,
  busy,
  className = "mx-5 mt-3 space-y-2",
}: {
  notices: PrdRenumberNotice[];
  onDismiss?: (id: number) => void;
  busy?: boolean;
  className?: string;
}) {
  if (notices.length === 0) return null;
  return (
    <div className={className} data-testid="prd-renumber-notices">
      {notices.map((notice) => (
        <div
          key={notice.id}
          className="flex items-start gap-3 rounded-lg border border-line bg-surface-2 px-3 py-2"
          data-testid="prd-renumber-notice"
        >
          <div className="min-w-0 flex-1">
            <p className="text-small leading-relaxed text-fg-2">{notice.message}</p>
            <ul
              className="mt-1 space-y-0.5 font-mono text-[11px] leading-relaxed text-fg-2"
              data-testid="prd-renumber-citations"
            >
              {(notice.citations ?? []).length === 0 ? (
                <li>No citation was changed.</li>
              ) : (
                notice.citations.map((citation, index) => (
                  <li key={`${citation.where}:${citation.id}:${index}`}>{citationLabel(citation)}</li>
                ))
              )}
            </ul>
          </div>
          {onDismiss && (
            <button
              type="button"
              className="flex-none font-mono text-[10px] uppercase tracking-wide text-faint hover:text-fg"
              disabled={busy}
              onClick={() => onDismiss(notice.id)}
            >
              Dismiss
            </button>
          )}
        </div>
      ))}
    </div>
  );
}
