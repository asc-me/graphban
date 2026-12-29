/** GRPH-3255 — start a user flow, logic flow or architecture diagram from a mind map
 *  branch or a board section. The new diagram is an idea that cites the document it came
 *  from; the source is not written. On success the reader opens the new idea. */

import * as React from "react";

import { citationHref } from "@/lib/markdown";
import { useStartFlow } from "@/lib/queries";

import { leave, specHrefWithBack } from "./DiagramCanvas";
import { errText } from "@/features/prds/SpecReaderView";

/** Where a start-flow control reads its source: the project and the document shown. */
export interface FlowSource {
  projectId: string;
  docId: string;
}

const KINDS = [
  { value: "user-flow", label: "User flow" },
  { value: "logic-flow", label: "Logic flow" },
  { value: "architecture", label: "Architecture" },
] as const;

export function StartFlowControl({ projectId, docId, branch }: FlowSource & { branch: string }) {
  const [kind, setKind] = React.useState<string>("user-flow");
  const [err, setErr] = React.useState("");
  const start = useStartFlow(projectId);

  async function go() {
    setErr("");
    try {
      const created = await start.mutateAsync({ doc_id: docId, branch, kind });
      const here = `${window.location.pathname}${window.location.search}${window.location.hash}`;
      leave.to(specHrefWithBack(
        citationHref({ kind: "doc", target: created.id, raw: `@doc:${created.id}` }), here));
    } catch (e) {
      setErr(errText(e));
    }
  }

  return (
    <span className="inline-flex items-center gap-1" data-testid="start-flow">
      <select
        aria-label={`Diagram kind from ${branch}`}
        data-testid="start-flow-kind"
        value={kind}
        onChange={(event) => setKind(event.target.value)}
        className="rounded border border-control bg-surface px-1 py-0.5 text-[12px]"
      >
        {KINDS.map((k) => (
          <option key={k.value} value={k.value}>{k.label}</option>
        ))}
      </select>
      <button
        type="button"
        data-testid="start-flow-go"
        onClick={go}
        disabled={start.isPending}
        className="rounded border border-control px-2 py-0.5 text-[12px]"
      >
        {start.isPending ? "Starting…" : "Start"}
      </button>
      {err ? <span data-testid="start-flow-error" className="text-[12px] text-st-blocked">{err}</span> : null}
    </span>
  );
}
