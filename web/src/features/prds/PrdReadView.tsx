import { Button } from "@/components/ui/button";
import { Markdown } from "@/lib/markdown";
import type { Prd, PrdVersion } from "@/lib/types";

import { useOpenAtHeading } from "./SpecReaderView";

/** The reading half of the PRD page: the rendered text, in one column. It shows the text
 *  `PrdView` holds, so unsaved edits are read as they stand. */
export function PrdReadView({ prd, body, unsaved, onSave, saving, approved, onOpenApproved }: {
  prd: Prd;
  body: string;
  /** The text shown is not what is stored (GRPH-3681). */
  unsaved?: boolean;
  onSave?: () => void;
  saving?: boolean;
  /** An edited approved PRD: the approved version, whose text the link opens. */
  approved?: { version: string; text: PrdVersion | null } | null;
  onOpenApproved?: () => void;
}) {
  // A search hit or a `@prd:` citation names a heading in the address (GRPH-3000).
  useOpenAtHeading(body !== "");
  return (
    <div className="min-h-0 flex-1 overflow-y-auto p-5" data-testid="prd-read" data-prd={prd.id}>
      <div className="mx-auto max-w-3xl">
        {unsaved && (
          <div className="mb-3 flex items-center gap-3 rounded-md border border-line-2 bg-surface-2 px-3 py-2 text-small" data-testid="prd-read-unsaved">
            <span>Not saved yet</span>
            <Button size="sm" onClick={onSave} disabled={saving} data-testid="prd-read-save">
              {saving ? "Saving…" : "Save"}
            </Button>
          </div>
        )}
        {approved && (
          <p className="mb-3 text-small text-muted" data-testid="prd-newer-draft">
            You are reading a draft of the next version. Version {approved.version} is the approved one.{" "}
            {approved.text && (
              <button type="button" className="text-accent underline" onClick={onOpenApproved} data-testid="prd-open-approved">
                Read version {approved.version}
              </button>
            )}
          </p>
        )}
        <Markdown source={body} />
      </div>
    </div>
  );
}
