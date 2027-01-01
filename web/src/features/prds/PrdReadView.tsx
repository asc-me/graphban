import { Markdown } from "@/lib/markdown";
import type { Prd } from "@/lib/types";

import { useOpenAtHeading } from "./SpecReaderView";

/** The reading half of the PRD page: the rendered text, in one column. It shows the text
 *  `PrdView` holds, so unsaved edits are read as they stand. */
export function PrdReadView({ prd, body }: { prd: Prd; body: string }) {
  // A search hit or a `@prd:` citation names a heading in the address (GRPH-3000).
  useOpenAtHeading(body !== "");
  return (
    <div className="min-h-0 flex-1 overflow-y-auto p-5" data-testid="prd-read" data-prd={prd.id}>
      <div className="mx-auto max-w-3xl">
        <Markdown source={body} />
      </div>
    </div>
  );
}
