import * as React from "react";

import { Markdown } from "@/lib/markdown";
import type { Prd } from "@/lib/types";

import { PrdFacts } from "./PrdEditorView";
import { PrdOutline } from "./PrdOutline";
import { useOpenAtHeading } from "./SpecReaderView";

/** The reading half of the PRD page: an outline on the left and the text in one readable
 *  column (GRPH-3682). It shows the text `PrdView` holds, so unsaved edits are read as they
 *  stand. The facts (status line, hashes, design set, specs) sit under the text at every
 *  width: a closed PRD and a person who cannot write have no Edit, so Read is the only place
 *  they see them. The facts column beside the text is a later ticket. */
export function PrdReadView({ prd, body }: { prd: Prd; body: string }) {
  // A search hit or a `@prd:` citation names a heading in the address (GRPH-3000).
  useOpenAtHeading(body !== "");
  const scroller = React.useRef<HTMLDivElement>(null);
  return (
    <div ref={scroller} className="min-h-0 flex-1 overflow-y-auto p-5" data-testid="prd-read" data-prd={prd.id}>
      <div className="mx-auto flex max-w-[1100px] flex-col gap-0 md:flex-row md:gap-8">
        <PrdOutline prdId={prd.id} body={body} scroller={scroller} />
        <div className="min-w-0 max-w-[75ch] flex-1" data-testid="prd-read-text">
          <Markdown source={body} />
          {/* The bands are padded for the full page width; here they line up with the text. */}
          <section aria-label="PRD facts" data-testid="prd-read-facts" className="mt-8 border-t border-line [&>div]:px-0">
            <PrdFacts prd={prd} />
          </section>
        </div>
      </div>
    </div>
  );
}
