import { useState } from "react";

import { errorDetail } from "@/lib/errors";
import type { RulingKindSummary, RulingOutcomes } from "@/lib/api";
import { useRulingsSummary } from "@/lib/queries";

/** The agreement numbers (GRPH-3112, P153 "Agreement numbers"): per kind of question, what the person did
 * with the arbiter's recommendations. Counts only — never the text of a recommendation still hidden.
 * Collapsed until opened; the numbers are fetched only then. */

/** "75%", or null when nothing was accepted or answered differently: no 0% or 100% made of nothing. */
export function agreementText(o: RulingOutcomes): string | null {
  return o.agreement == null ? null : `${Math.round(o.agreement * 100)}%`;
}

/** Seconds as the largest unit that reads well: "45 s", "12 min", "3.5 h", "2 d". */
export function durationText(seconds: number | null): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  if (seconds < 86400) return `${Math.round(seconds / 360) / 10} h`;
  return `${Math.round(seconds / 8640) / 10} d`;
}

const KIND_WORD: Record<string, string> = {
  "merge-order": "Merge order",
  "send-back": "Send back",
  scope: "Scope",
  priority: "Priority",
  release: "Release",
  other: "Other",
};
const kindWord = (k: string) => KIND_WORD[k] ?? k;

function Share({ o }: { o: RulingOutcomes }) {
  const pct = agreementText(o);
  const answered = o.accepted + o.answered_differently;
  if (pct == null) return <span className="text-faint-2">No answers to compare</span>;
  return (
    <span>
      <strong className="text-fg">{pct}</strong>{" "}
      <span className="text-faint-2">of {answered}</span>
    </span>
  );
}

function KindRow({ k }: { k: RulingKindSummary }) {
  if (k.recommendations === 0 && k.declined === 0) {
    return (
      <tr data-testid={`rulings-kind-${k.kind}`} className="border-t border-line">
        <th scope="row" className="py-1.5 pr-3 text-left font-normal text-fg-2">{kindWord(k.kind)}</th>
        <td colSpan={10} className="py-1.5 text-faint-2">No recommendations yet</td>
      </tr>
    );
  }
  const af = k.answer_first;
  const afAnswered = af.accepted + af.answered_differently + af.passed_on;
  return (
    <tr data-testid={`rulings-kind-${k.kind}`} className="border-t border-line font-mono tabular-nums">
      <th scope="row" className="py-1.5 pr-3 text-left font-sans font-normal text-fg-2">{kindWord(k.kind)}</th>
      <td className="py-1.5 pr-3">{k.recommendations}</td>
      <td className="py-1.5 pr-3">{k.accepted}</td>
      <td className="py-1.5 pr-3">{k.answered_differently}</td>
      <td className="py-1.5 pr-3">{k.passed_on}</td>
      <td className="py-1.5 pr-3">{k.declined}</td>
      <td className="py-1.5 pr-3" title={k.out_of_date ? `${k.out_of_date} on an older version of the question, not counted as open` : undefined}>
        {k.open}
        {k.out_of_date > 0 && <span className="text-faint-2"> (+{k.out_of_date} out of date)</span>}
      </td>
      <td className="py-1.5 pr-3 font-sans"><Share o={k} /></td>
      <td className="py-1.5 pr-3 font-sans" data-testid={`rulings-answer-first-${k.kind}`}>
        {afAnswered === 0 ? <span className="text-faint-2">None answered first</span> : <Share o={af} />}
      </td>
      <td className="py-1.5 pr-3 font-sans" data-testid={`rulings-searched-${k.kind}`}>
        {k.searched && k.not_searched ? (
          <>
            <span className="text-faint-2">searched </span><Share o={k.searched} />
            <br />
            <span className="text-faint-2">not searched </span><Share o={k.not_searched} />
          </>
        ) : <span className="text-faint-2">—</span>}
      </td>
      <td className="py-1.5">{durationText(k.middle_seconds)}</td>
    </tr>
  );
}

export function RulingsSummary({ projectId }: { projectId: string }) {
  const [open, setOpen] = useState(false);
  const q = useRulingsSummary(projectId, open);
  return (
    <div className="border-b border-line px-6 py-2" data-testid="rulings-summary">
      <button
        type="button"
        aria-expanded={open}
        aria-controls="rulings-summary-panel"
        onClick={() => setOpen((v) => !v)}
        className="h-7 rounded-[6px] border border-control bg-surface-2 px-2 text-[12px] text-fg-2 hover:text-fg"
      >
        Agreement numbers {open ? "▾" : "▸"}
      </button>
      {open && (
        <div id="rulings-summary-panel" className="mt-2 text-small">
          {q.isPending && <p className="text-muted">Loading…</p>}
          {q.isError && <p role="alert" className="text-st-blocked">{errorDetail(q.error, "Could not load the agreement numbers")}</p>}
          {q.data && (
            <>
              <p className="mb-2 text-muted" data-testid="rulings-decides-nothing">{q.data.decides_nothing}</p>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-small text-fg-2">
                  <caption className="sr-only">What the person did with the arbiter's recommendations, by kind of question</caption>
                  <thead className="text-meta text-faint-2">
                    <tr>
                      <th scope="col" className="pb-1 pr-3 font-normal">Kind</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Recommended</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Accepted</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Answered differently</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Passed on</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Declined</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Still open</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Agreement</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Agreement, answered first</th>
                      <th scope="col" className="pb-1 pr-3 font-normal">Agreement, standards searched or not</th>
                      <th scope="col" className="pb-1 font-normal">Middle time to answer</th>
                    </tr>
                  </thead>
                  <tbody>
                    {q.data.kinds.map((k) => <KindRow key={k.kind} k={k} />)}
                  </tbody>
                </table>
              </div>
              <p className="mt-2 text-meta text-faint-2">
                Agreement is accepted out of accepted and answered differently; answers an agent passed on from a
                session are in neither. Answered first: the person answered before the recommendation was shown.
                Standards searched: the arbiter looked up industry standards for that recommendation.
              </p>
            </>
          )}
        </div>
      )}
    </div>
  );
}
