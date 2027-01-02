import * as React from "react";

import { Button } from "@/components/ui/button";
import type { LinkPage, LinkPageClause } from "@/lib/api";

export interface QuestionCard {
  side: "from" | "to";
  tag: string;
  text: string;
  why: string;
  /** Who has chosen this position so far, if anyone. */
  chosenBy?: string;
}

export interface MissingAction {
  name: string;
  /** Null when this person can turn it on; otherwise who can. */
  whoCan: string | null;
  onTurnOn?: () => void;
  pending?: boolean;
}

/** Each side's current text and last stated reason on a clause, as the server reads them. */
export function positionsFromClause(page: LinkPage, clause: LinkPageClause): QuestionCard[] {
  const out = { from: { text: clause.text, why: "" }, to: { text: clause.text, why: "" } };
  for (const t of clause.turns) {
    if (t.side === "person") continue;
    if ((t.verb === "propose" || t.verb === "counter") && t.text) out[t.side].text = t.text;
    if (t.reason.trim()) out[t.side].why = t.reason.trim();
  }
  return (["from", "to"] as const).map((side) => ({
    side,
    tag: (side === "from" ? page.from_project : page.to_project).tag,
    ...out[side],
  }));
}

/**
 * The agents' question (GRPH-3679): two cards, one for each project's position, and a box to tell
 * both agents what to do instead. The link page and Triage render this same component.
 * With `canAnswer` false there are no buttons, only a line that an owner decides.
 */
export function LinkQuestion({
  heading, rounds, cards, owned, canAnswer, onChoose, onText, pending = false, error, missing,
}: {
  heading: string;
  rounds?: number;
  cards: QuestionCard[];
  owned: { from: boolean; to: boolean };
  canAnswer: boolean;
  onChoose: (side: "from" | "to") => void;
  onText: (text: string) => void;
  pending?: boolean;
  error?: string | null;
  missing?: MissingAction | null;
}) {
  const [text, setText] = React.useState("");
  const other = (s: "from" | "to") => cards.find((c) => c.side !== s);
  return (
    <section data-testid="link-question" aria-label="Question for you"
      className="space-y-3 rounded-[11px] border border-st-review/40 bg-surface-2 p-3">
      <h2 className="text-[15px] font-semibold text-fg">{heading}</h2>
      <p className="text-[13px] text-muted" data-testid="link-question-rounds">
        {rounds !== undefined ? `The agents went ${rounds} round${rounds === 1 ? "" : "s"} on it. ` : ""}
        The other clauses carry on meanwhile.
      </p>
      <div className="grid gap-3 sm:grid-cols-2">
        {cards.map((c) => {
          const o = other(c.side);
          const needsOther = canAnswer && owned[c.side] && !owned[o?.side ?? "to"];
          return (
            <div key={c.side} data-testid={`question-card-${c.side}`} className="space-y-1.5 rounded-md border border-line-2 p-3">
              <div className="font-mono text-[11.5px] uppercase tracking-[0.07em] text-muted">{c.tag}</div>
              <p className="text-[14px] text-fg">{c.text}</p>
              {c.why && <p className="text-[12.5px] text-muted">Why: {c.why}</p>}
              {c.chosenBy && (
                <p className="text-[12.5px] text-fg-2" data-testid={`question-chosen-${c.side}`}>
                  Chosen by {c.chosenBy}. The owner of {o?.tag} is still to answer.
                </p>
              )}
              {canAnswer && (
                <>
                  <Button type="button" size="sm" disabled={pending || !!c.chosenBy} onClick={() => onChoose(c.side)}>
                    Choose {c.tag}&apos;s
                  </Button>
                  {needsOther && !c.chosenBy && (
                    <p className="text-[12px] text-faint">You own {c.tag} only, so the owner of {o?.tag} needs to answer too.</p>
                  )}
                </>
              )}
            </div>
          );
        })}
      </div>
      {missing && (
        <p data-testid="question-missing-action" className="text-[13px] text-muted">
          It needs “{missing.name}”, which is off.{" "}
          {missing.whoCan === null ? (
            <Button type="button" size="sm" variant="outline" disabled={missing.pending} onClick={missing.onTurnOn}>
              Turn on {missing.name}
            </Button>
          ) : (
            <>Only {missing.whoCan} can turn it on.</>
          )}
        </p>
      )}
      {canAnswer ? (
        <div className="space-y-1.5">
          <label htmlFor="question-text" className="text-[13px] font-medium text-fg">Or tell both agents what to do</label>
          <textarea id="question-text" value={text} onChange={(e) => setText(e.target.value)} rows={3}
            className="w-full rounded-md border border-line-2 bg-surface p-2 text-[13px] text-fg" />
          <Button type="button" size="sm" disabled={pending || !text.trim()} onClick={() => onText(text.trim())}>
            Send to both
          </Button>
        </div>
      ) : (
        <p data-testid="question-owner-decides" className="text-[13px] text-muted">An owner of one of the two projects decides this.</p>
      )}
      {error && <p role="alert" className="text-[13px] text-red-500">{error}</p>}
    </section>
  );
}
