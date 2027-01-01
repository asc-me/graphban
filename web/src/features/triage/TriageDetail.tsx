import { QUESTION_LABEL } from "@/features/tracker/QuestionStateBadge";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";


import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { CommentThread } from "@/features/requests/CommentThread";
import { PALETTE_ITEM_PARAM } from "@/lib/palette-nav";
import { projectPath, settingsPath, tagFromPath } from "@/lib/routes";
import type { TriageWork, ArbiterNotComing, TriageAnsweredRow, TriageBlockerRow, TriageFeedRow, TriagePrdLinkRow, TriageProjectLinkRow, TriageRuling } from "@/lib/types";

import { DrainNote } from "./DrainNote";
import { TriageBot, workFace, arbiterMove, askerMove, usePlayout, type LeaveMode } from "./motion";

import type { TriageView } from "@/lib/types";
import { acceptableRuling, askerAnswer, askerDiffers, duplicateHintCopy, formatAge, partOfCopy, rowTitle, stateWord, WORK_WORD_DETAIL, type TriageAction } from "./actions";

/** `c` in the queue asks the open question's answer box to show itself. */
export const OPEN_ANSWER_EVENT = "triage-open-answer";
const EMPTY_ANSWER = "Type an answer first. An empty answer isn't sent.";
const OPEN_QUESTION =
  "The agent asked an open question, so there are no options. Type the answer it should work from.";

function AnswerOptions({
  options, onAction, onText, recommendedOption, askerOption,
}: {
  options: TriageAction[];
  onAction: (a: TriageAction) => void;
  onText: (text: string) => void;
  /** The option the arbiter recommends, marked with text (GRPH-3343). Undefined when held back. */
  recommendedOption?: string;
  /** The asking agent's option, marked with text (GRPH-3345). */
  askerOption?: string;
}) {
  const noOptions = options.length === 0;
  const [open, setOpen] = useState(noOptions);
  const [text, setText] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const ref = useRef<HTMLTextAreaElement>(null);
  const focusNext = useRef(false);
  const show = open || noOptions;
  useEffect(() => {
    const on = () => { focusNext.current = true; setOpen(true); ref.current?.focus(); };
    window.addEventListener(OPEN_ANSWER_EVENT, on);
    return () => window.removeEventListener(OPEN_ANSWER_EVENT, on);
  }, []);
  useEffect(() => {
    if (show && focusNext.current) { focusNext.current = false; ref.current?.focus(); }
  }, [show]);
  const send = () => {
    if (!text.trim()) { setErr(EMPTY_ANSWER); return; }
    setErr(null);
    onText(text.trim());
  };
  const keyed = options.filter((o) => o.key);
  const more = options.filter((o) => !o.key);
  const btn = (a: TriageAction) => (
    <button
      key={a.label}
      onClick={() => onAction(a)}
      className="flex min-h-8 w-full flex-wrap items-center gap-2 rounded-md border border-control px-3 py-1 text-small text-fg-2 hover:bg-surface-3"
    >
      {a.key && <kbd className="rounded bg-surface-3 px-1 font-mono text-micro text-muted">{a.key.toUpperCase()}</kbd>}
      <span className="min-w-0 flex-1 break-words text-left">{a.label}</span>
      {recommendedOption && a.label === recommendedOption && (
        <span data-testid="recommended-option" className="shrink-0 rounded border border-purple/40 px-1.5 py-px font-mono text-micro text-purple">
          Arbiter's answer
        </span>
      )}
      {askerOption && a.label === askerOption && (
        <span data-testid="asker-option" className="shrink-0 rounded border border-accent/40 px-1.5 py-px font-mono text-micro text-accent">
          Asking agent's answer
        </span>
      )}
    </button>
  );
  return (
    <div className="mt-4" data-testid="answer-options">
      {keyed.length > 0 && <div className="flex flex-col gap-1.5">{keyed.map(btn)}</div>}
      {more.length > 0 && (
        <>
          <div className="my-3 flex items-center gap-2 font-mono text-micro uppercase tracking-[0.07em] text-faint-2">
            <span className="h-px flex-1 bg-line" />More options<span className="h-px flex-1 bg-line" />
          </div>
          <div className="flex flex-col gap-1.5">{more.map(btn)}</div>
        </>
      )}
      {!noOptions && !show && (
        <button onClick={() => { focusNext.current = true; setOpen(true); }}
          className="mt-3 text-small text-muted underline hover:text-fg">
          Answer in your own words
        </button>
      )}
      {show && (
        <div className="mt-3">
          <label className="font-mono text-micro uppercase tracking-[0.07em] text-faint-2" htmlFor="triage-answer">
            Your answer
          </label>
          <textarea
            id="triage-answer"
            ref={ref}
            data-triage-answer
            value={text}
            rows={3}
            placeholder={noOptions ? OPEN_QUESTION : undefined}
            onChange={(e) => { setText(e.target.value); setErr(null); }}
            onKeyDown={(e) => {
              if (e.key === "Escape") { e.preventDefault(); e.currentTarget.blur(); }
              else if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
            }}
            className="mt-1 w-full rounded-md border border-control bg-surface px-2 py-1.5 text-small text-fg"
          />
          {err && <div role="alert" className="mt-1 text-small text-st-blocked">{err}</div>}
          <div className="mt-1.5 flex items-center gap-3">
            <button onClick={send} className="h-7 rounded-md bg-accent px-3 text-small font-semibold text-bg">Send</button>
            {!noOptions && (
              <button onClick={() => { setOpen(false); setErr(null); }}
                className="text-small text-muted underline hover:text-fg">
                Back to options
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

const STATUS_TEXT: Record<string, string> = {
  in_progress: "text-st-next", review: "text-st-review", blocked: "text-st-blocked", next: "text-purple",
  backlog: "text-muted", done: "text-st-done",
};
const statusText = (s: string) => STATUS_TEXT[s] ?? "text-muted";

const STATE_PILL: Record<string, string> = {
  "Question for you": "border-st-review/40 text-st-review",
  Blocked: "border-st-blocked/40 text-st-blocked",
  Collision: "border-st-review/40 text-st-review",
  Bug: "border-st-blocked/40 text-st-blocked",
  "Your step": "border-accent/40 text-accent",
  Answered: "border-st-done/40 text-st-done",
  "PRD link": "border-accent/40 text-accent",
};
const statePill = (word: string) => STATE_PILL[word] ?? "border-control text-fg-2";

function Label({ children }: { children: ReactNode }) {
  return (
    <div className="mt-5 font-mono text-micro uppercase tracking-[0.07em] text-faint-2">{children}</div>
  );
}

function Paths({ label, paths }: { label: string; paths: string[] }) {
  if (!paths.length) return null;
  return (
    <>
      <Label>{label}</Label>
      <div className="mt-1.5 flex flex-wrap gap-1.5">
        {paths.map((p) => (
          <span key={p} className="rounded-[5px] border border-line bg-surface px-1.5 py-px font-mono text-meta text-muted">
            {p}
          </span>
        ))}
      </div>
    </>
  );
}

/** One context field: its label and the recorded fact, or a stated absence. */
function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="font-mono text-micro uppercase tracking-[0.07em] text-faint-2">{label}</dt>
      <dd className="mt-0.5 break-words text-small text-fg-2">{children}</dd>
    </div>
  );
}

/** Affects: recorded links to another PRD's tickets, or a stated absence. */
function Affects({ row }: { row: TriageFeedRow }) {
  const affects = row.affects ?? [];
  return (
    <ul className="space-y-0.5">
      {affects.map((a) => (
        <li key={a.id} className="break-words">
          <span className="font-mono text-meta">{a.id}</span> — {a.title}{a.prd ? ` (${a.prd})` : ""}
        </li>
      ))}
    </ul>
  );
}

function recorded(value: string | undefined): string {
  return (value ?? "").trim();
}

/** Model in its recorded harness. A missing model, harness or vendor is named.
 *  Vendor is never printed in the harness's place, and a blank one is not dropped. */
function modelInHarness(model?: string, harness?: string, vendor?: string): string {
  const m = recorded(model);
  const h = recorded(harness);
  const parts: string[] = [];
  if (m && h) parts.push(`${m} in ${h}`);
  else if (m) parts.push(m, "harness not recorded");
  else parts.push("model not recorded", h ? `harness ${h}` : "harness not recorded");
  if (!recorded(vendor)) parts.push("vendor not recorded");
  return parts.join(" · ");
}

/** What the bot is drawn from: a recorded harness, else the recorded vendor.
 *  Empty means neither was recorded. The sentence names that; it never calls the vendor a harness. */
function faceVendor(harness?: string, vendor?: string): string {
  return recorded(harness) || recorded(vendor);
}

/** Asked by: the agent's bot, name, and model in its harness. No recorded model means no bot.
 *  A harness or vendor the feed did not record is said, not omitted or filled from the other. */
function AskedBy({ row, leaving }: { row: TriageFeedRow; leaving?: LeaveMode }) {
  const agent = row.agent;
  if (agent && recorded(agent.model)) {
    return (
      <span className="flex flex-wrap items-center gap-1.5" data-face-vendor={faceVendor(agent.harness, agent.vendor)}>
        <TriageBot hop move={askerMove(leaving)}>
          <ThemedAgentFace size={14} vendor={faceVendor(agent.harness, agent.vendor)} model={agent.model} name={agent.id} eyes {...workFace(row.work)} />
        </TriageBot>
        <span className="break-words">{agent.id} · {modelInHarness(agent.model, agent.harness, agent.vendor)}</span>
      </span>
    );
  }
  if (agent) return <>{agent.id} · {modelInHarness(agent.model, agent.harness, agent.vendor)}</>;
  if (row.kind === "blocker") return <>{row.owner || "Not recorded"}</>;
  if (row.kind === "prd_link" || row.kind === "project_link") return <>{row.by || "Not recorded"}</>;
  if (row.kind === "bug" || row.kind === "feature" || row.kind === "enhancement" || row.kind === "feedback") {
    return <>{row.by || "Not recorded"}</>;
  }
  return <>Not recorded</>;
}

/** Somebody asked or reported: an agent, a submitter, or a question. A ticket nobody asked about has no Asked by. */
function askedAbout(row: TriageFeedRow): boolean {
  if (row.agent) return true;
  if (row.kind === "blocker") return !!row.decision || !!row.owner;
  return row.kind === "prd_link" || row.kind === "project_link" || row.kind === "bug"
    || row.kind === "feature" || row.kind === "enhancement" || row.kind === "feedback";
}

/** The context fields the approved design names, in order; a missing fact says so. */
function ContextFields({ row, leaving }: { row: TriageFeedRow; leaving?: LeaveMode }) {
  return (
    <dl className="mt-4 grid grid-cols-1 gap-x-6 gap-y-2.5 sm:grid-cols-2" data-testid="context-fields">
      <Field label="Type of work">{WORK_WORD_DETAIL[row.work ?? ""] ?? "Not recorded"}</Field>
      <Field label="Part of">{partOfCopy(row)}</Field>
      {(row.affects ?? []).length > 0 && <Field label="Affects"><Affects row={row} /></Field>}
      {askedAbout(row) && <Field label="Asked by"><AskedBy row={row} leaving={leaving} /></Field>}
      <Field label="Outpost">{row.outpost ?? "Not recorded"}</Field>
    </dl>
  );
}

/** What it holds up: the waiting tickets with their status, or "Nothing is waiting on this." */
function HoldsUp({ row }: { row: TriageFeedRow }) {
  const holds = row.holds_up ?? [];
  if (holds.length) {
    return (
      <div className="mt-1">
        <p className="text-small text-fg-2">
          {holds.length === 1 ? "1 ticket is waiting on this." : `${holds.length} tickets are waiting on this.`}
        </p>
        <ul className="mt-1.5 divide-y divide-line overflow-hidden rounded-md border border-line bg-surface">
          {holds.map((h) => (
            <li key={h.id} className="flex flex-wrap items-center gap-2 px-3 py-1.5">
              <span className="font-mono text-meta text-fg-2">{h.id}</span>
              <span className="min-w-0 flex-1 truncate text-small text-muted">{h.title}</span>
              <span className={`font-mono text-micro uppercase ${statusText(h.status)}`}>{h.status.replace("_", " ")}</span>
            </li>
          ))}
        </ul>
      </div>
    );
  }
  if (row.kind === "blocker" && row.blocks) {
    return (
      <div data-testid="blocks-line" className="mt-1 flex flex-wrap items-center gap-2 text-small text-fg-2">
        <span className="font-mono text-micro uppercase tracking-[0.07em] text-st-blocked">Blocks</span>
        <span className="font-mono text-meta">{row.blocks.id}</span>
        <span className="min-w-0 flex-1 truncate text-muted">{row.blocks.title}</span>
        {!!row.blocks_more && <span className="font-mono text-micro text-faint-2">+{row.blocks_more} more</span>}
      </div>
    );
  }
  return <p className="mt-1 text-small text-muted">Nothing is waiting on this.</p>;
}

/** The buttons that move the row forward, directly under the next step (never snooze/escalate). */
function MoveButtons({ actions, onAction }: { actions: TriageAction[]; onAction: (a: TriageAction) => void }) {
  if (!actions.length) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-2" role="toolbar" aria-label="Actions">
      {actions.map((a) => (
        <button
          key={a.key}
          onClick={() => onAction(a)}
          className={`flex min-h-8 items-center gap-2 rounded-md border px-3 py-1 text-small ${
            a.primary ? "border-accent bg-accent text-bg" : "border-control text-fg-2 hover:bg-surface-3"
          }`}
        >
          <kbd className={`rounded px-1 font-mono text-micro ${a.primary ? "bg-black/15" : "bg-surface-3 text-muted"}`}>
            {a.key.toUpperCase()}
          </kbd>
          {a.label}
        </button>
      ))}
    </div>
  );
}

export function TriageDetail({
  row,
  actions,
  onAction,
  onAnswerText,
  onOpenRow,
  leaving,
  onPlaying,
  arbiterNotComing,
  arbiterOff,
  view,
}: {
  row: TriageFeedRow;
  /** The view the person is in: a blocked ticket is "Your step" only in Needs you. */
  view?: TriageView;
  /** GRPH-3433: why no recommendation is coming, from the feed; null when one is or the arbiter is off. */
  arbiterNotComing?: ArbiterNotComing | null;
  /** The arbiter is off for this project; undefined until that is known. */
  arbiterOff?: boolean;
  actions: TriageAction[];
  onAction: (a: TriageAction) => void;
  onAnswerText?: (text: string) => void;
  onOpenRow?: (id: string) => void;
  /** Set while the open ticket's answer is being acted out (GRPH-3353). */
  leaving?: LeaveMode;
  /** The row whose recommendation is still being typed out, so its Accept key waits too. */
  onPlaying?: (id: string | null) => void;
}) {
  const optionActions = actions.filter((a) => a.option);
  const acceptAction = actions.find((a) => a.acceptsRuling);
  const askerAction = actions.find((a) => a.acceptsAsker);
  // Snooze and escalate sit last (the approved design); the rest move the row forward.
  const tailActions = actions.filter((a) => !a.option && (a.key === "s" || a.key === "e"));
  const moveActions = actions.filter((a) => !a.option && !a.acceptsRuling && !a.acceptsAsker && a.key !== "s" && a.key !== "e");
  const rec = acceptableRuling(row);
  // Combined card only when this ticket opened with the two already agreeing. If agreement
  // arrives while it is open, both cards stay and only the arbiter's Accept remains (GRPH-3345).
  const agreeNow = row.kind === "blocker" && !!askerAnswer(row) && !!rec && !askerDiffers(row);
  const openedAgreeing = useRef<{ id: string; value: boolean } | null>(null);
  if (openedAgreeing.current?.id !== row.id) {
    openedAgreeing.current = { id: row.id, value: agreeNow };
  }
  const combinedAgree = agreeNow && openedAgreeing.current.value;
  // A recommendation plays out only if this ticket was opened before it was there (GRPH-3353).
  const decision = row.kind === "blocker" ? row.decision : undefined;
  const openedWaiting = useRef<{ id: string; value: boolean } | null>(null);
  if (openedWaiting.current?.id !== row.id) {
    openedWaiting.current = {
      id: row.id, value: !!decision && !decision.rulings?.length && !decision.arbiter_left_to_person,
    };
  }
  const watched = openedWaiting.current.value;
  const answerText = rec ? (rec.option || rec.text || "") : "";
  const played = usePlayout(rec ? `${answerText}\n${rec.reason ?? ""}` : "", watched);
  const playing = !!rec && !played.done;
  useEffect(() => {
    onPlaying?.(playing ? row.id : null);
  }, [playing, row.id, onPlaying]);
  const working = decision?.arbiter_working;
  // One announcement per change: the status, then the finished answer, never the typing.
  let announce = "";
  if (watched) {
    if (working) announce = working.phase === "writing" ? "The arbiter is writing" : "The arbiter is looking";
    else if (rec && played.done) announce = `The arbiter recommends: ${answerText}. ${rec.reason ?? ""}`;
    else if (decision?.arbiter_left_to_person) announce = "The arbiter left this to you";
  }
  const word = stateWord(row, view);
  const provenance =
    row.kind === "blocker" ? `claimed by ${row.owner ?? "nobody"}`
      : row.kind === "prd_link" || row.kind === "project_link" ? `asked by ${row.by || "anonymous"}`
        : row.kind === "bug" || row.kind === "feature" || row.kind === "enhancement" || row.kind === "feedback"
          ? `${row.by || "anonymous"} · ${row.source} · ↑ ${row.votes}`
          : null;
  const isRequest = row.kind === "bug" || row.kind === "feature" || row.kind === "enhancement" || row.kind === "feedback";

  return (
    <div className="px-4 py-5 sm:px-6">
      {/* 1. State, id, age — then the title. */}
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-meta text-faint-2">
        <span className={`rounded-full border px-2 py-px uppercase ${statePill(word)}`}>{word}</span>
        <span className="break-all">{row.id}</span>
        {row.kind === "collision" && row.predicted && (
          <span className="rounded border border-purple/30 px-1.5 py-px text-micro uppercase text-purple">predicted</span>
        )}
        <span className="text-muted">{formatAge(row.age_seconds)} old</span>
        {row.kind === "blocker" && row.decision && row.question_state && (
          <span data-testid="question-state" className="rounded border border-st-blocked/40 px-1.5 py-px text-micro text-st-blocked">
            {QUESTION_LABEL[row.question_state]}
          </span>
        )}
      </div>
      <h2 className="mt-2 break-words text-[18px] font-semibold leading-snug">{rowTitle(row)}</h2>
      {provenance && <div className="mt-1 font-mono text-meta text-faint-2">{provenance}</div>}

      {/* 2. The context fields the design names. */}
      <ContextFields row={row} leaving={leaving} />

      {/* 3. The issue. */}
      <Label>THE ISSUE</Label>
      <p className="mt-1 break-words text-body leading-relaxed text-fg-2">{row.issue ?? "Not recorded"}</p>
      {row.kind === "blocker" && row.nobody_alerted && (
        <div data-testid="nobody-alerted" className="mt-1.5 font-mono text-micro text-st-blocked">
          Nobody could be alerted: no one with access to this project was found.{" "}
          <Link to={settingsPath("project/members")} className="underline">
            Add a project owner in Settings › This project › Members
          </Link>
        </div>
      )}
      {row.kind === "blocker" && !row.decision && (
        <details className="mt-2 rounded-md border border-line bg-surface px-3 py-2">
          <summary className="cursor-pointer text-small text-muted">Full blocker text</summary>
          <p className="mt-1.5 break-words text-small leading-relaxed text-fg-2">{row.reason || "No reason was recorded."}</p>
        </details>
      )}
      {isRequest && row.body && row.body !== row.issue && (
        <p className="mt-2 break-words text-body leading-relaxed text-fg-2">{row.body}</p>
      )}

      {/* 4. What it holds up. */}
      <Label>WHAT IT HOLDS UP</Label>
      <HoldsUp row={row} />

      {/* 5. What moves it forward: the next step, its buttons directly under it. */}
      <Label>WHAT MOVES IT FORWARD</Label>
      <p className="mt-1 break-words text-body text-fg-2">{row.next_step ?? "Not recorded"}</p>
      {row.kind === "blocker" && row.decision && (
        <>
          {row.question_state === "checking" && (
            <p data-testid="checking-note" className="mt-1.5 text-small text-muted">
              An agent is still checking the PRD, published memory and earlier decisions. You can answer now. If you do, the agent stops checking.
            </p>
          )}
          {row.decision.issue && (
            <p data-testid="issue" className="mt-1.5 break-words text-body text-fg-2">{row.decision.issue}</p>
          )}
          <AskerCard row={row} askerAction={askerAction} onAction={onAction} collapseAgree={combinedAgree}
            holdHeight={watched} leaving={leaving} />
          {!row.decision.rulings?.length && !row.decision.arbiter_left_to_person && !row.decision.arbiter_working && arbiterOff !== undefined && (
            <ArbiterWaitBox notComing={arbiterNotComing ?? null} off={arbiterOff} />
          )}
          <Recommendation decision={row.decision} acceptAction={playing ? undefined : acceptAction} onAction={onAction}
            agreedWith={combinedAgree ? row.decision.asker_recommendation : undefined}
            holdHeight={watched} typed={playing ? played.shown : undefined} leaving={leaving}
            asker={combinedAgree ? row.agent : undefined} work={row.work} />
          <div key={`live-${row.id}`} aria-live="polite" className="sr-only" data-testid="arbiter-live">{announce}</div>
          {onAnswerText && (
            <AnswerOptions key={row.id} options={optionActions} onAction={onAction} onText={onAnswerText} recommendedOption={playing ? undefined : rec?.option}
              askerOption={row.decision.asker_recommendation?.option} />
          )}
        </>
      )}
      <MoveButtons actions={moveActions} onAction={onAction} />

      {/* Supporting detail for the row's kind. */}
      {row.kind === "blocker" && (
        <>
          {row.also_questions?.map((q) => (
            <div key={q.id} data-testid="also-question" className="mt-3 flex flex-wrap items-center gap-2 rounded-md border border-line bg-surface px-3 py-2 text-small">
              <span className="min-w-0 flex-1 break-words text-fg-2">Also waiting on a question: {q.question}</span>
              <button onClick={() => onOpenRow?.(q.id)}
                className="shrink-0 rounded border border-control px-1.5 py-px text-muted hover:text-fg">
                Open the question
              </button>
            </div>
          ))}
          {row.waiting_on && (
            <>
              <Label>WAITING ON</Label>
              <div className="mt-1.5 flex flex-wrap items-center gap-2 rounded-md border border-line bg-surface px-3 py-2">
                <span className="font-mono text-meta text-fg-2">{row.waiting_on.id}</span>
                <span className="min-w-0 flex-1 truncate text-small text-muted">{row.waiting_on.title}</span>
                <span className={`font-mono text-micro uppercase ${statusText(row.waiting_on.status)}`}>
                  {row.waiting_on.status.replace("_", " ")}
                </span>
              </div>
            </>
          )}
          <Paths label="CODE TOUCH-AREA" paths={row.paths} />
        </>
      )}

      {row.kind === "collision" && (
        <>
          <Label>ITEMS IN THIS CLUSTER</Label>
          <ol className="mt-1.5 divide-y divide-line overflow-hidden rounded-md border border-line bg-surface">
            {row.members.map((m, i) => (
              <li key={m.id} className="flex flex-wrap items-center gap-2 px-3 py-2">
                <span className="font-mono text-meta text-faint-2">{i + 1}</span>
                <span className="font-mono text-meta text-fg-2">{m.id}</span>
                <span className="min-w-0 flex-1 truncate text-small text-muted">{m.title}</span>
                <span className="font-mono text-micro text-faint-2">{m.owner ?? "unclaimed"}</span>
                <span className={`font-mono text-micro uppercase ${statusText(m.status)}`}>
                  {m.status.replace("_", " ")}
                </span>
              </li>
            ))}
          </ol>
          <div className="mt-4 rounded-lg border border-st-review/30 bg-st-review/[0.07] px-3 py-2.5">
            <div className="font-mono text-micro uppercase tracking-[0.07em] text-st-review">
              RECOMMENDATION · {row.risk.toUpperCase()}
            </div>
            <p className="mt-1.5 break-words text-body leading-relaxed text-fg-2">{row.recommendation}</p>
          </div>
          <Paths label="SHARED PATHS" paths={row.paths} />
        </>
      )}

      {row.kind === "answered" && <AnsweredCard row={row} />}

      {row.kind === "prd_link" && <PrdLinkCard row={row} />}

      {row.kind === "project_link" && <ProjectLinkCard row={row} />}

      {isRequest && (
        <>
          {row.duplicate && (
            <div className="mt-4 rounded-lg border border-st-next/30 bg-st-next/[0.07] px-3 py-2.5">
              <div className="flex items-center gap-1.5 font-mono text-micro uppercase tracking-[0.07em] text-st-next">
                <span aria-hidden>⧉</span>
                {duplicateHintCopy(row.duplicate.id, row.duplicate.score)}
              </div>
              <div className="mt-1.5 flex flex-wrap items-center gap-2">
                <span className="font-mono text-meta text-st-next">{row.duplicate.id}</span>
                <span className="min-w-0 flex-1 truncate text-small text-fg-2">{row.duplicate.title}</span>
                <span className="font-mono text-micro text-faint-2">{row.duplicate.status}</span>
              </div>
            </div>
          )}
          {/* A bug lands on the maintenance line, never on a PRD (GRPH-1700): no PRD is offered. */}
          {row.suggested_prd && row.kind !== "bug" && (
            <p className="mt-4 font-mono text-meta text-muted">
              Fits <span className="text-fg-2">{row.suggested_prd.id}</span>{" "}
              {Math.round(row.suggested_prd.score * 100)}% — will link on accept
            </p>
          )}
          <Paths label="CODE TOUCH-AREA" paths={row.paths} />
          {row.kind !== "feedback" && (
            <div className="mt-5">
              <CommentThread requestId={row.id} triageKey />
            </div>
          )}
        </>
      )}

      <div data-testid="triage-rule" className="mt-4 border-t border-line" />

      {/* 6. Snooze and escalate, last. */}
      {tailActions.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-2">
          {tailActions.map((a) => (
            <button key={a.key} onClick={() => onAction(a)}
              className="flex min-h-8 items-center gap-2 rounded-md border border-control px-3 py-1 text-small text-fg-2 hover:bg-surface-3">
              <kbd className="rounded bg-surface-3 px-1 font-mono text-micro text-muted">{a.key.toUpperCase()}</kbd>
              {a.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * Where a source ref opens in the app, honouring the hosted `/p/:tag/...` scope.
 * PRD → its editor; decision → the Tracker with that item selected; memory → the
 * published lesson for that shard (an agent answers from published memory, and the
 * Memory review queue holds only unpublished candidates, so it cannot open one).
 */
export function sourceHref(kind: string | undefined, ref: string, tag: string | null): string | null {
  const id = encodeURIComponent(ref);
  const sub =
    kind === "prd" ? `prds/${id}`
      : kind === "memory" ? `lessons/${id}`
        : kind === "decision" ? `tracker?${PALETTE_ITEM_PARAM}=${id}`
          : null;
  if (!sub) return null;
  return tag ? projectPath(tag, sub) : `/${sub}`;
}

/** The hostname a standard's link opens ("owasp.org"), or the address itself when it cannot be read. */
export function hostOf(url: string): string {
  try {
    return new URL(url).hostname || url;
  } catch {
    return url;
  }
}

/** One full sentence per outcome; none says "you", since another person may have answered. */
export const OUTCOME_COPY: Record<string, string> = {
  accepted: "This recommendation was accepted.",
  answered_differently: "The answer given was different.",
  passed_on: "The answer was passed on from a session.",
};

/** One recommendation as the person reads it: the answer, why, what would change it, each source. */
function RulingCard({ r }: { r: TriageRuling }) {
  const { pathname } = useLocation();
  const tag = tagFromPath(pathname);
  if (r.kind === "decline") {
    return <p data-testid="ruling-decline" className="mt-1 text-small text-muted">An agent left this to you: {r.reason}</p>;
  }
  return (
    <div data-testid="ruling" className="mt-1">
      <div className="text-body text-fg">{r.option || r.text}</div>
      <p className="mt-1 text-small text-fg-2">{r.reason}</p>
      {r.would_change && <p className="mt-1 text-small text-muted">What would change it: {r.would_change}</p>}
      {r.nothing_recorded && <p className="mt-1 text-small text-muted">{r.nothing_recorded}</p>}
      {r.purpose_conflict && (
        <p data-testid="ruling-purpose-conflict" className="mt-1 text-small text-fg-2">
          Goes against what the app is for: {r.purpose_conflict}
        </p>
      )}
      {r.preamble_version === 0 && (
        <p data-testid="ruling-no-preamble" className="mt-1 text-small text-muted">
          {r.no_preamble || "This project has no stated purpose, so the recommendation wasn't checked against one."}
        </p>
      )}
      {!!r.standards?.length && (
        <div data-testid="ruling-standards" className="mt-1 text-small">
          <p className="text-muted">
            Industry standards — {r.standards_note || "Found by the arbiter's web search; not checked by Graphban."}
          </p>
          <ul className="mt-0.5 space-y-0.5">
            {r.standards.map((s) => (
              <li key={s.url} data-testid="ruling-standard" className="text-muted">
                <a href={s.url} target="_blank" rel="noopener noreferrer nofollow" className="text-purple underline">
                  {s.title}
                </a>{" "}
                {/* GRPH-3200 bounce: the site a link opens, in plain text, so a title cannot pass for another site. */}
                <span data-testid="ruling-standard-host" className="font-mono text-micro text-faint-2">({hostOf(s.url)})</span>
                {` — ${s.applies}`}
              </li>
            ))}
          </ul>
        </div>
      )}
      {r.standards_searched && !r.standards?.length && (
        <p data-testid="ruling-no-standard" className="mt-1 text-small text-muted">
          {r.no_standard_found || "No clear standard found."}
        </p>
      )}
      {!!r.sources?.length && (
        <ul className="mt-1 space-y-0.5 text-small">
          {r.sources.map((s, i) => {
            const href = s.ref ? sourceHref(s.kind, s.ref, tag) : null;
            return (
              <li key={`${s.kind}-${s.ref ?? i}`} data-testid="ruling-source" className="text-muted">
                {s.kind}{" "}
                {href ? <Link to={href} className="text-purple underline">{s.ref}</Link> : s.ref}
                {s.quote ? ` — "${s.quote}"` : ""}
              </li>
            );
          })}
        </ul>
      )}
      <div className="mt-1 font-mono text-micro text-faint-2" data-testid="ruling-maker">
        Made by an agent ({modelInHarness(r.model, r.harness, r.vendor)}). You decide.
        {r.outcome && <> {OUTCOME_COPY[r.outcome] ?? r.outcome}</>}
      </div>
    </div>
  );
}

/** The arbiter's own section above the options (GRPH-3343, was GRPH-3111): the answer, why, what
 *  would change it, its sources and its own Accept — or that one exists and is held back, or the
 *  arbiter declined / left it to the person. The full RulingCard content stays reachable. */
function AskerCard({ row, askerAction, onAction, collapseAgree, holdHeight, leaving }: {
  row: TriageFeedRow;
  askerAction?: TriageAction;
  onAction: (a: TriageAction) => void;
  /** Ticket opened with the two already agreeing: the arbiter's card carries the asker's reason. */
  collapseAgree: boolean;
  /** The arbiter may still arrive: room is kept for what that adds, so nothing below moves. */
  holdHeight?: boolean;
  leaving?: LeaveMode;
}) {
  if (row.kind !== "blocker") return null;
  const rec = row.decision?.asker_recommendation;
  const answer = askerAnswer(row);
  if (!rec || !answer) return null;
  const differs = askerDiffers(row);
  // Combined card only when the ticket opened already agreeing. Agreement that arrives
  // while it is open keeps this card and drops only the asker's Accept (GRPH-3345).
  if (collapseAgree) return null;
  return (
    <div data-testid="asker-recommendation" className="mt-3 break-words rounded-lg border border-accent/30 bg-accent/[0.06] px-3 py-2.5">
      <div className="flex items-center gap-1.5 font-mono text-micro uppercase tracking-[0.07em] text-accent">
        {row.agent && recorded(row.agent.model) && (
          <TriageBot hop move={askerMove(leaving)}>
            <ThemedAgentFace size={12} vendor={faceVendor(row.agent.harness, row.agent.vendor)} model={row.agent.model} eyes {...workFace(row.work)} />
          </TriageBot>
        )}
        The asking agent recommends
      </div>
      <div className="mt-1 text-body text-fg">{answer}</div>
      <p className="mt-1 text-small text-fg-2">{rec.reason}</p>
      <div className={holdHeight ? "min-h-[5.5rem]" : undefined}>
      {differs && (
        <p data-testid="recommendations-differ" className="mt-1 text-small text-st-blocked">
          The arbiter and the asking agent recommend different answers.
        </p>
      )}
      {differs && askerAction && (
        <button
          onKeyDown={(e) => { if (e.key === "Enter") e.preventDefault(); }}
          onClick={() => onAction(askerAction)}
          className="mt-2 flex min-h-8 items-center gap-2 rounded-md border border-accent bg-accent px-3 py-1 text-small font-semibold text-bg"
        >
          <kbd className="rounded bg-black/15 px-1 font-mono text-micro">{askerAction.key.toUpperCase()}</kbd>
          {askerAction.label}
        </button>
      )}
      </div>
    </div>
  );
}

const timeAt = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "";

/** What the arbiter's box says on a question still waiting for a recommendation (GRPH-3435). */
export function ArbiterWaitBox({ notComing, off }: { notComing: ArbiterNotComing | null; off: boolean }) {
  let title: string, text: string;
  if (off) {
    title = "The arbiter is off for this project"; text = "You can answer now.";
  } else if (notComing) {
    title = "No recommendation is coming yet";
    const reason = notComing.state === "not_set_up" ? "The arbiter isn't set up on a machine."
      : notComing.state === "paused"
        ? `The arbiter is out of quota${notComing.resume_at ? ` until ${timeAt(notComing.resume_at)}` : ""}.`
        : "The arbiter hasn't checked in lately.";
    text = `${reason} You can answer now.`;
  } else {
    title = "The arbiter is looking into this"; text = "You can answer now without waiting.";
  }
  const looking = !off && !notComing;
  return (
    <div data-testid="arbiter-wait" data-kind={off ? "off" : notComing ? "none-coming" : "looking"} aria-live="polite"
      className="mt-3 rounded-lg border border-purple/30 bg-purple/[0.06] px-3 py-2.5">
      <div className="font-mono text-micro uppercase tracking-[0.07em] text-purple">{title}</div>
      <p className="mt-1 text-small text-fg-2">{text}</p>
      {looking && <div aria-hidden data-testid="arbiter-wait-line" className="triage-shimmer mt-2 h-1 w-40 rounded bg-purple/40" />}
    </div>
  );
}

function Recommendation({ decision, acceptAction, onAction, agreedWith, holdHeight, typed, leaving, asker, work }: {
  work?: TriageWork;
  decision: NonNullable<TriageBlockerRow["decision"]>;
  /** The asking agent's recommendation when it names the same answer as the arbiter's (GRPH-3345). */
  agreedWith?: { reason: string };
  acceptAction?: TriageAction;
  onAction?: (a: TriageAction) => void;
  /** The card was, or may be, seen looking: one height until the answer is in (GRPH-3353). */
  holdHeight?: boolean;
  /** The part of the answer typed out so far; undefined shows the saved card whole. */
  typed?: string;
  leaving?: LeaveMode;
  asker?: TriageFeedRow["agent"];
}) {
  const rulings = decision.rulings ?? [];
  const tries = decision.arbiter_tries ?? [];
  const working = decision.arbiter_working;
  // Said only when both models are known and equal: the server sends `same_model` false for a blank one.
  const same = [...tries].reverse().find((t) => t.same_model);
  if (!rulings.length && !decision.arbiter_left_to_person && !same && !working) return null;
  const shown = rulings.filter((r) => !r.hidden);
  const recommends = shown.some((r) => r.kind === "recommend");
  // The arbiter's bot from its recorded model; no recorded model means no bot, not a default one.
  // The face takes a recorded harness, else a recorded vendor. An empty pair is named in the card.
  const arbiter = shown.find((r) => recorded(r.model)) ?? (working && recorded(working.model) ? working : undefined);
  const arbiterModel = arbiter ? recorded(arbiter.model) : "";
  const arbiterVendor = arbiter ? faceVendor(arbiter.harness, "vendor" in arbiter ? arbiter.vendor : "") : "";
  const busyWord = !working || rulings.length ? "" : working.phase === "writing" ? "The arbiter is writing" : "The arbiter is looking";
  const [typedAnswer = "", ...typedReason] = (typed ?? "").split("\n");
  return (
    <div data-testid="recommendation"
      className={`mt-3 flex flex-col break-words rounded-lg border border-purple/30 bg-purple/[0.06] px-3 py-2.5 ${holdHeight ? "h-64" : ""}`}>
      <div
        className="flex shrink-0 flex-wrap items-center gap-1.5 font-mono text-micro uppercase tracking-[0.07em] text-purple"
        data-face-vendor={arbiterModel ? arbiterVendor : ""}
      >
        {arbiterModel && (
          <TriageBot hop bob={!!busyWord && working?.phase === "looking"} move={arbiterMove(leaving)}>
            <ThemedAgentFace size={12} vendor={arbiterVendor} model={arbiterModel} eyes {...workFace(work)} />
          </TriageBot>
        )}
        {asker && recorded(asker.model) && (
          <TriageBot hop move={askerMove(leaving)}>
            <ThemedAgentFace size={12} vendor={faceVendor(asker.harness, asker.vendor)} model={asker.model} eyes {...workFace(work)} />
          </TriageBot>
        )}
        <span data-testid="arbiter-heading">{busyWord || (recommends ? "The arbiter recommends" : "The arbiter")}</span>
        {busyWord && working?.phase === "writing" && (
          <span aria-hidden data-testid="writing-dots">
            {[0, 1, 2].map((i) => <span key={i} className="triage-dot" style={{ animationDelay: `${i * 0.2}s` }}>.</span>)}
          </span>
        )}
      </div>
      <div className={holdHeight ? "min-h-0 flex-1 overflow-y-auto" : undefined}>
        {busyWord && (
          <div aria-hidden data-testid="arbiter-placeholder" className="mt-2 space-y-2">
            <div className="triage-shimmer h-3 w-3/4 rounded bg-purple/20" />
            <div className="triage-shimmer h-3 w-1/2 rounded bg-purple/20" />
          </div>
        )}
        {typed !== undefined ? (
          <div aria-hidden data-testid="arbiter-typing" className="mt-1">
            <div className="text-body text-fg">{typedAnswer}{!typedReason.length && <span className="triage-caret">▍</span>}</div>
            <p className="mt-1 text-small text-fg-2">{typedReason.join("\n")}{!!typedReason.length && <span className="triage-caret">▍</span>}</p>
          </div>
        ) : rulings.map((r) => r.hidden ? (
          <p key={r.id} data-testid="ruling-hidden" className="mt-1 text-small text-fg-2">
            An agent has recommended an answer. Give yours first; the recommendation is shown after you answer.
          </p>
        ) : <RulingCard key={r.id} r={r} />)}
        {!rulings.length && decision.arbiter_left_to_person && (
          <p data-testid="left-to-person" className="mt-1 text-small text-muted">{decision.arbiter_left_to_person.reason}</p>
        )}
        {agreedWith && typed === undefined && (
          <p data-testid="asker-agrees" className="mt-1 text-small text-fg-2">
            The asking agent agrees: {agreedWith.reason}
          </p>
        )}
        {same && (
          <p data-testid="same-model" className="mt-1 text-small text-st-blocked">
            The arbiter and the agent that asked used the same model ({same.model}), so they may share blind spots.
          </p>
        )}
      </div>
      {acceptAction && onAction && (
        <button
          // Even without a primary action, Enter on a focused button triggers a native click.
          onKeyDown={(e) => {
            if (e.key === "Enter") e.preventDefault();
          }}
          onClick={() => onAction(acceptAction)}
          className="mt-2 flex min-h-8 shrink-0 items-center gap-2 self-start rounded-md border border-accent bg-accent px-3 py-1 text-small font-semibold text-bg"
        >
          <kbd className="rounded bg-black/15 px-1 font-mono text-micro">{acceptAction.key.toUpperCase()}</kbd>
          {acceptAction.label}
        </button>
      )}
    </div>
  );
}

function SourceLine({ row }: { row: TriageAnsweredRow }) {
  const { pathname } = useLocation();
  const agent = row.by.agent;
  const src = row.source;
  const ref = src?.ref ?? null;
  const href = ref ? sourceHref(src?.kind, ref, tagFromPath(pathname)) : null;
  const link = href ? <Link to={href} className="text-purple underline">{ref}</Link> : ref;
  switch (src?.kind) {
    case "prd":
      return <>answered from PRD {link} by {agent}</>;
    case "memory":
      return <>answered from memory {link} by {agent}</>;
    case "decision":
      return <>answered from {link}'s decision by {agent}</>;
    case "session":
      return <>answered from this session by {agent}</>;
    default:
      return <>answered by {agent}</>;
  }
}

/** A pending PRD-link request (GRPH-2668): the facts, and the path to where it is decided.
 *  Accept/decline live in Link oversight; this row is the receiving project's inbox notice. */
function PrdLinkCard({ row }: { row: TriagePrdLinkRow }) {
  const { pathname } = useLocation();
  const tag = tagFromPath(pathname);
  const oversightHref = tag ? projectPath(tag, "oversight") : "/oversight";
  return (
    <div className="mt-5 rounded-lg border border-st-next/30 bg-st-next/[0.07] px-3 py-2.5">
      <div className="font-mono text-micro uppercase tracking-[0.07em] text-st-next">
        PRD LINK REQUEST
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2 text-small text-fg-2">
        <span className="font-mono text-meta">{row.from.id}</span>
        <span className="text-muted">→</span>
        <span className="font-mono text-meta">{row.to.id}</span>
        {row.to.title && <span className="min-w-0 flex-1 truncate text-muted">{row.to.title}</span>}
      </div>
      <p className="mt-2 text-body leading-relaxed text-fg-2">{row.reason}</p>
      <p className="mt-1 text-small text-muted">Asked by {row.by || "anonymous"}.</p>
      {!row.can_decide && (
        <p data-testid="link-cannot-decide" className="mt-2 text-small text-muted">
          Only a person with write access to this project can accept or decline this request.
        </p>
      )}
      <Link
        to={oversightHref}
        className="mt-3 inline-block text-small text-accent underline-offset-2 hover:underline"
      >
        Decide in Link oversight
      </Link>
    </div>
  );
}

/** A pending project-link request (GRPH-3496): what the link allows, and who may answer. */
function ProjectLinkCard({ row }: { row: TriageProjectLinkRow }) {
  return (
    <div className="mt-5 rounded-lg border border-st-next/30 bg-st-next/[0.07] px-3 py-2.5">
      <div className="font-mono text-micro uppercase tracking-[0.07em] text-st-next">
        PROJECT LINK REQUEST
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2 text-small text-fg-2">
        <span className="font-mono text-meta">{row.from.name || row.from.id}</span>
        <span className="text-muted">→</span>
        <span className="font-mono text-meta">{row.to.name || row.to.id}</span>
      </div>
      <p className="mt-2 text-body leading-relaxed text-fg-2">{row.reason}</p>
      <p className="mt-1 text-small text-muted">Asked by {row.by || "anonymous"}.</p>
      {!row.can_decide && (
        <p data-testid="project-link-cannot-decide" className="mt-2 text-small text-muted">
          Only the owner of this project can accept or decline this request.
        </p>
      )}
    </div>
  );
}

function AnsweredCard({ row }: { row: TriageAnsweredRow }) {
  const isAgent = !!row.by?.agent;
  const ref = row.source?.ref;
  const isSession = row.source?.kind === "session";
  return (
    <>
      <div className="mt-5 rounded-lg border border-st-done/30 bg-st-done/[0.07] px-3 py-2.5">
        <div className="font-mono text-micro uppercase tracking-[0.07em] text-st-done">ANSWERED</div>
        <p className="mt-1.5 text-small text-muted">{row.question}</p>
        <p className="mt-1.5 text-[18px] font-semibold leading-snug text-fg">{row.answer}</p>
        <div data-testid="answered-by" className="mt-2 flex flex-wrap items-center gap-2 text-small text-muted">
          {isAgent ? (
            <>
              <span aria-hidden>🤖</span>
              <span className="rounded border border-purple/40 bg-purple/10 px-1.5 py-px font-mono text-micro uppercase text-purple">
                BY AN AGENT
              </span>
              <span data-testid="answered-source"><SourceLine row={row} /></span>
            </>
          ) : (
            <>
              <span aria-hidden>👤</span>
              <span>{row.answered_by}</span>
            </>
          )}
        </div>
        {!!row.rulings?.length && <Recommendation decision={{ question: row.question, options: [], rulings: row.rulings }} work={row.work} />}
      </div>
      {isAgent && (
        <div data-testid="agent-quote" className="mt-3 rounded-lg border border-purple/30 bg-purple/[0.07] px-3 py-2.5">
          {row.quote ? (
            <>
              <div className="font-mono text-micro uppercase tracking-[0.07em] text-purple">THE QUOTE IT USED</div>
              <p className="mt-1.5 text-body italic text-fg-2">{row.quote}</p>
              <p className="mt-1.5 text-small text-muted">
                Does the quote support this answer? If not, tell the PRD owner.
              </p>
            </>
          ) : (
            <p className="text-small text-fg-2">
              {isSession
                ? "No quote given. Check the source before relying on this. With a session source, that means confirming with whoever ran the session."
                : `No quote given. Check the source${ref ? ` (${ref})` : ""} before relying on this. If it's wrong, tell the PRD owner.`}
            </p>
          )}
        </div>
      )}
      <DrainNote
        status={row.drain?.status} prd={row.drain?.prd}
        message={row.drain?.message} command={row.drain?.command}
      />
      <p className="mt-4 text-small text-faint-2">Leaves Triage 24h after the answer.</p>
    </>
  );
}
