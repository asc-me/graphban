import * as React from "react";

import { Markdown } from "@/lib/markdown";
import type { Prd } from "@/lib/types";

import { PrdOutline } from "./PrdOutline";
import { useOpenAtHeading } from "./SpecReaderView";

/** The reading half of the PRD page: an outline on the left and the text in one readable
 *  column (GRPH-3682). It shows the text `PrdView` holds, so unsaved edits are read as they
 *  stand. The facts column is a later ticket and is left out until it has something. */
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
        </div>
      </div>
    </div>
  );
}
