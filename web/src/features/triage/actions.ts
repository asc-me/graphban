import { api, refusalRule, type AnswerWaitResult } from "@/lib/api";
import type { DrainNote as DrainNoteData, MaintenanceLine, TriageFeedRow, TriageView } from "@/lib/types";

/** Reverses one action. Resolves once the server has restored the row. */
export type Undo = () => Promise<unknown>;

export interface TriageAction {
  /** Single lowercase letter; the chip shows it upper-cased. Empty for options past the sixth. */
  key: string;
  label: string;
  /** Runs on ↵ as well as on its own key. */
  primary?: boolean;
  /** One of an agent's answer options: rendered full-width in the options list, never primary. */
  option?: boolean;
  /** Answers a decision wait (an option or own words): the row comes back as its answered receipt, so it stays selected. */
  answers?: boolean;
  /** The arbiter recommendation's own Accept: drawn in its section, never the general toolbar (GRPH-3343). */
  acceptsRuling?: boolean;
  /** The asking agent's own Accept, drawn on its card unless the arbiter's shown answer is the same (GRPH-3345). */
  acceptsAsker?: boolean;
  /** A second key for the same action: T accepts the one answer both recommend (GRPH-3638). */
  alias?: string;
  /** Override, Merge and a PRD-link decision: the actions Undo does not reverse cleanly ask first. */
  confirm?: string;
  /** The confirm dialog also asks for a reason, required, and passes it to `run`. */
  asksReason?: boolean;
  /** Create-the-line: the request stays `new`, so the row is not processed and not hidden. */
  stays?: boolean;
  run: (reason?: string) => Promise<{ result: string; undo: Undo; command?: string; drain?: DrainNoteData; itemId?: string }>;
}

/** After a bug is accepted onto the line (GRPH-1700): it is a fix with no clause or touchpoint yet. */
export const UNREADY_COPY =
  "It needs an acceptance clause and a touchpoint before a drain can claim it.";

/** The approved design's views (GRPH-3344), in order; the page opens on Needs you. */
export const VIEWS: { id: TriageView; label: string; key: string }[] = [
  { id: "needs_you", label: "Needs you", key: "1" },
  { id: "waiting", label: "Waiting on other work", key: "2" },
  { id: "no_reason", label: "No reason recorded", key: "3" },
  { id: "all", label: "All", key: "4" },
];

/** Same membership the server counts with (`services/triage.py`): a row carries its own view. */
/** What the answering owner left on, by request id. The detail card writes it; Accept reads it (GRPH-3677). */
export const projectLinkTrim = new Map<string, { forward: string[]; back: string[] }>();

export function inView(row: TriageFeedRow, view: TriageView): boolean {
  return view === "all" || row.view === view;
}

export const NEEDS_YOU_GROUP_LABEL: Record<string, string> = {
  drain: "Holding up a drain",
  blocks: "Holding up other work",
  questions: "Other questions",
  other: "Everything else for you",
};

export const WORK_WORD: Record<string, string> = {
  feature: "Feature", maintenance: "Maintenance", not_filed: "Not filed",
};

/** The detail's Type of work, spelled out (the approved design); the list row uses the short WORK_WORD. */
export const WORK_WORD_DETAIL: Record<string, string> = {
  feature: "Feature", maintenance: "Maintenance", not_filed: "Not filed under a PRD or maintenance",
};

/** The detail's state word (the approved design): what this row is to the person, not its feed kind. */
export function stateWord(row: TriageFeedRow, view?: TriageView): string {
  switch (row.kind) {
    // A step only the person can take is theirs in Needs you, and merely blocked anywhere else.
    case "blocker": return row.decision ? "Question for you" : view === "needs_you" ? "Your step" : "Blocked";
    case "collision": return "Collision";
    case "answered": return "Answered";
    case "prd_link": return "PRD link";
    case "project_link": return "Project link";
    case "bug": return "Bug";
    case "feature": return "Feature request";
    case "enhancement": return "Enhancement";
    case "feedback": return "Feedback";
    default: return "Request";
  }
}

/** Part of: the PRD, the maintenance line, or a recorded absence — the page never guesses one. */
export function partOfCopy(row: TriageFeedRow): string {
  if (row.prd) return row.prd.title ? `${row.prd.id} — ${row.prd.title}` : row.prd.id;
  if (row.work === "maintenance") return "Maintenance line, no PRD";
  if (row.work === "not_filed") return "Not filed";
  return "Not recorded";
}

/** The list filters (the approved design): search, Kind, Work, Waiting, Has a recommendation. */
export interface TriageFilters {
  text: string;
  kind: string;
  work: string;
  age: string;
  rec: boolean;
}

export const NO_FILTERS: TriageFilters = { text: "", kind: "any", work: "any", age: "any", rec: false };

export function filtersActive(f: TriageFilters): boolean {
  return f.text.trim() !== "" || f.kind !== "any" || f.work !== "any" || f.age !== "any" || f.rec;
}

export function matchesFilters(row: TriageFeedRow, f: TriageFilters): boolean {
  if (f.kind !== "any" && row.kind !== f.kind) return false;
  if (f.work !== "any" && (row.work ?? "not_filed") !== f.work) return false;
  if (f.age === "7d" && row.age_seconds <= 7 * 86400) return false;
  if (f.age === "30d" && row.age_seconds <= 30 * 86400) return false;
  if (f.rec && !acceptableRuling(row)) return false;
  const q = f.text.trim().toLowerCase();
  if (q) {
    const hay = [
      row.id, row.title, row.issue ?? "", row.next_step ?? "",
      row.kind === "blocker" ? row.reason : "",
      row.kind === "blocker" ? row.decision?.question ?? "" : "",
      row.kind === "prd_link" || row.kind === "project_link" ? row.reason : "",
    ].join(" ").toLowerCase();
    if (!hay.includes(q)) return false;
  }
  return true;
}

export function formatAge(seconds: number): string {
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))}m`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h`;
  return `${Math.round(seconds / 86400)}d`;
}

/** PRD-47 S3: duplicate hint on the queue and in the detail callout. */
export function duplicateHintCopy(id: string, score: number): string {
  return `looks like ${id} — ${Math.round(score * 100)}% similar`;
}

/** The row line for an answered decision: who answered, with the agent's quote when it gave one. */
export function answeredByCopy(answeredBy: string, quote: string | null | undefined): string {
  return answeredBy + (quote ? ` — "${quote}"` : "");
}

/** The list meta line: purple-worthy agent answers say so, a person's does not. */
export function answeredMetaCopy(by: { agent: string | null } | undefined, answeredBy: string): string {
  return by?.agent ? `answered by ${by.agent} (agent)` : answeredBy;
}

/** The Processed line for an answer: who answered, then whether a drain will pick the ticket up. */
export function answeredCopy(base: string, a: AnswerWaitResult | undefined): string {
  const parts = [base];
  if (a?.answered_by) parts.push(answeredByCopy(a.answered_by, a.quote));
  if (a?.drain?.status === "live" && a.drain.message) parts.push(a.drain.message);
  return parts.join(". ");
}

/** An answer reply with no `drain` is a failed read, not "no drain is running". */
const MISSING_DRAIN: DrainNoteData = { status: "unknown", prd: null, message: "Could not check for a running drain." };

const iso = (ms: number) => new Date(Date.now() + ms).toISOString();
const HOUR = 3_600_000;

/**
 * Letters for a decision wait's options. `e` and `s` are Escalate and Snooze; `c` focuses the
 * comment box and `j`/`k`/`z` move and undo, so none of those can name an option.
 */
const OPTION_KEYS = "abdfgh";

/**
 * Thrown when the person answered a question chosen to be answered first and the two answers are
 * not both one of its options: the page asks whether they say the same, then `retry`s (GRPH-3111).
 */
export class SaysSameNeeded extends Error {
  constructor(public retry: (saysSame: boolean) => ReturnType<TriageAction["run"]>) {
    super("Say whether your answer is the same as the recommendation.");
  }
}

/** Said when Accept was refused because the question changed while the person was reading. */
export const QUESTION_CHANGED_COPY =
  "The question changed while you were reading. The new version is shown; read it and answer again.";

/** The question version on screen when the answer was given; every answer sends it (GRPH-3660). */
const shownVersion = (row: TriageFeedRow) => (row.kind === "blocker" ? row.decision?.question_version : undefined);

const sendOption = (row: TriageFeedRow, option: string, same?: boolean) => (same === undefined
  ? api.answerBlocker(row.id, option, shownVersion(row))
  : api.answerBlocker(row.id, option, shownVersion(row), same));

const sendText = (row: TriageFeedRow, text: string, same?: boolean) => (same === undefined
  ? api.answerBlockerText(row.id, text, shownVersion(row))
  : api.answerBlockerText(row.id, text, shownVersion(row), same));

/** One answer call, with the says-the-same question and the receipt both handled in one place. */
function answerRun(
  row: TriageFeedRow, label: (owner: string) => string,
  call: (saysSame?: boolean) => Promise<AnswerWaitResult>,
): TriageAction["run"] {
  const owner = row.kind === "blocker" ? (row.owner ?? "the agent") : "the agent";
  const go = async (saysSame?: boolean): ReturnType<TriageAction["run"]> => {
    let a: AnswerWaitResult;
    try {
      a = await call(saysSame);
    } catch (e) {
      const rule = refusalRule(e);
      if (rule === "ruling.says_same_needed") throw new SaysSameNeeded(go);
      if (rule === "ruling.accept_current_version") throw new Error(QUESTION_CHANGED_COPY);
      throw e;
    }
    return {
      result: answeredCopy(label(owner), a),
      command: a?.drain?.command,
      drain: a?.drain ?? MISSING_DRAIN,
      undo: () => api.undoBlocker(row.id),
    };
  };
  return () => go();
}

/** A person's own-words answer to a decision wait (`POST /answer` with `text`). */
export function answerTextAction(row: TriageFeedRow, text: string): TriageAction {
  return {
    key: "", label: "Send answer", answers: true,
    run: answerRun(row, (owner) => `Answered "${text}" — ${owner} resumed`,
      (same) => sendText(row, text, same)),
  };
}

/** The recommendation Accept would record: this version's, shown, and a recommendation not a decline. */
export function acceptableRuling(row: TriageFeedRow) {
  if (row.kind !== "blocker") return undefined;
  return row.decision?.rulings?.find((r) => r.kind === "recommend" && !r.hidden && !r.out_of_date);
}

/** The asking agent's answer on a question (GRPH-3345): its option, else its own text, else none. */
export function askerAnswer(row: TriageFeedRow): string | undefined {
  if (row.kind !== "blocker") return undefined;
  const r = row.decision?.asker_recommendation;
  return r ? (r.option || r.text || undefined) : undefined;
}

/** True when the arbiter's shown recommendation and the asking agent's differ. A held-back
 *  recommendation is not shown, so it says nothing about whether they agree. */
export function askerDiffers(row: TriageFeedRow): boolean {
  const mine = askerAnswer(row);
  const arb = acceptableRuling(row);
  if (!mine || !arb) return false;
  return (arb.option || arb.text || "").trim() !== mine.trim();
}

/** True when the arbiter's shown recommendation is the asking agent's answer. */
export function askerAgrees(row: TriageFeedRow): boolean {
  return !!askerAnswer(row) && !!acceptableRuling(row) && !askerDiffers(row);
}

/** Whether the two used the same model; null when either model is not recorded. */
export function sameModel(row: TriageFeedRow): boolean | null {
  if (row.kind !== "blocker") return null;
  const tries = row.decision?.arbiter_tries ?? [];
  const asker = [...tries].reverse().find((t) => t.asker_model)?.asker_model?.trim() || row.agent?.model?.trim();
  const arbiter = acceptableRuling(row)?.model?.trim();
  if (asker && arbiter) return asker === arbiter;
  return tries.some((t) => t.same_model) ? true : null;
}

/**
 * `line` is the project's maintenance line: `undefined` while it loads, `null` when there is none,
 * `"unread"` when the read failed. A bug request lands on it and is never offered a PRD (GRPH-1700).
 * An unread line still offers accept: the server lands the bug on the line or refuses with its reason.
 */
export function actionsFor(
  row: TriageFeedRow, projectId: string, line?: MaintenanceLine | null | "unread",
  /** The arbiter's answer is still being typed out, so nothing yet says the two agree. */
  playing?: boolean,
): TriageAction[] {
  // Already answered: nothing to act on, the row only says who answered and what happens next.
  if (row.kind === "answered") return [];
  // A PRD-link request is decided here by a person with write access to this project
  // (GRPH-2810); the server says who that is. The first decision is final, so there is no undo.
  if (row.kind === "project_link") {
    if (!row.can_decide) return [];
    // What is still on after the owner trimmed the list (GRPH-3677); untouched sends what was asked.
    // Read when Accept runs, not when the action is built: the card changes it without a render here.
    const leftOn = () => row.forward_actions && row.back_actions
      ? (projectLinkTrim.get(row.id) ?? { forward: row.forward_actions, back: row.back_actions })
      : null;
    const pair = `${row.from.id} → ${row.to.id}`;
    const noUndo: Undo = () => Promise.reject(new Error("a decision on a project link request is final"));
    return [
      {
        key: "a", label: "Accept", primary: true,
        confirm: `Link ${pair}? ${row.reason} This can't be undone from Triage.`,
        run: async () => {
          const left = leftOn();
          await (left
            ? api.answerProjectLink(row.id, true, { forward_actions: left.forward, back_actions: left.back })
            : api.answerProjectLink(row.id, true));
          return { result: `Accepted — ${pair} linked`, undo: noUndo };
        },
      },
      {
        key: "d", label: "Decline",
        confirm: `Decline the link ${pair}? The asker may ask again after 7 days. This can't be undone from Triage.`,
        run: async () => {
          await api.answerProjectLink(row.id, false);
          return { result: `Declined the link ${pair}`, undo: noUndo };
        },
      },
    ];
  }
  if (row.kind === "prd_link") {
    if (!row.can_decide) return [];
    const pair = `${row.from.id} → ${row.to.id}`;
    const noUndo: Undo = () => Promise.reject(new Error("a decision on a PRD link request is final"));
    return [
      {
        key: "a", label: "Accept", primary: true,
        confirm: `Link ${pair}? Each side then sees the other PRD's title and status, and the two share a thread. This can't be undone from Triage.`,
        run: async () => {
          await api.acceptPrdLink(row.id);
          return { result: `Accepted — ${pair} linked`, undo: noUndo };
        },
      },
      {
        key: "d", label: "Decline", asksReason: true,
        confirm: `Say why ${pair} should not be linked. This can't be undone from Triage.`,
        run: async (reason = "") => {
          await api.declinePrdLink(row.id, reason);
          return { result: `Declined the link ${pair}`, undo: noUndo };
        },
      },
    ];
  }
  if (row.kind === "blocker") {
    const owner = row.owner ?? "the agent";
    const escalate: TriageAction = {
      key: "e", label: "Send to the project owners",
      run: async () => {
        await api.blockerAction(row.id, "escalate");
        return { result: "Escalated to project owner", undo: () => api.undoBlocker(row.id) };
      },
    };
    const snooze: TriageAction = {
      key: "s", label: "Snooze 1 day",
      run: async () => {
        await api.snoozeBlocker(row.id, iso(24 * HOUR));
        return { result: "Snoozed until tomorrow", undo: () => api.undoBlocker(row.id) };
      },
    };
    if (row.decision) {
      // No option is primary: ↵ must not answer a human decision on the agent's behalf.
      // Options past the sixth have no key, but are never dropped.
      const options = row.decision.options.map<TriageAction>((o, i) => ({
        key: OPTION_KEYS[i] ?? "", label: o, option: true, answers: true,
        run: answerRun(row, (who) => `Answered "${o}" — ${who} resumed`,
          (same) => sendOption(row, o, same)),
      }));
      const rec = acceptableRuling(row);
      // Never primary: ↵ must not answer a human decision, and Accept is the person's own press.
      const agrees = !playing && askerAgrees(row);
      const accept: TriageAction[] = rec ? [{
        key: "r", label: "Accept recommendation", answers: true, acceptsRuling: true,
        alias: agrees ? "t" : undefined,
        run: answerRun(row, (who) => `Accepted the recommendation — ${who} resumed`,
          () => api.acceptRuling(row.id, rec.id, row.decision?.question_version)),
      }] : [];
      // GRPH-3345/3638. The asking agent's answer is its own Accept (T) unless the arbiter's shown
      // one is the same: it records the person's answer.
      const mine = askerAnswer(row);
      const askerRec = row.decision.asker_recommendation;
      const acceptAsker: TriageAction[] = mine && !agrees ? [{
        key: "t", label: "Accept the asking agent's answer", answers: true, acceptsAsker: true,
        run: answerRun(row, (who) => `Accepted the asking agent's answer — ${who} resumed`,
          (same) => (askerRec?.option ? sendOption(row, mine, same) : sendText(row, mine, same))),
      }] : [];
      return [...accept, ...acceptAsker, ...options, escalate, snooze];
    }
    return [
      {
        key: "u", label: "Mark unblocked", primary: true,
        run: async () => {
          await api.blockerAction(row.id, "unblock");
          return { result: `Unblocked — ${owner} resumes`, undo: () => api.undoBlocker(row.id) };
        },
      },
      escalate,
      {
        key: "l", label: "Release claim",
        run: async () => {
          await api.blockerAction(row.id, "release-claim");
          return { result: "Claim released — back to Next", undo: () => api.undoBlocker(row.id) };
        },
      },
      snooze,
    ];
  }

  if (row.kind === "collision") {
    const ids = row.members.map((m) => m.id);
    const decide = (
      decision: "serialize" | "parallel" | "hold" | "override" | "snooze",
      result: string,
      until?: string,
    ) => async () => {
      const d = await api.decideCollision(projectId, ids, decision, until);
      return { result, undo: () => api.undoCollisionDecision(d.id) };
    };
    const snooze: TriageAction = {
      key: "s", label: "Snooze 1h", run: async () => decide("snooze", "Snoozed 1h", iso(HOUR))(),
    };
    if (row.risk === "blocked") {
      return [
        { key: "h", label: `Hold ${ids[1]}`, primary: true,
          run: decide("hold", `Holding ${ids.slice(1).join(", ")} until ${ids[0]} merges`) },
        { key: "o", label: "Override", confirm: "Override allows overlapping claims on this code. Project owner only.",
          run: decide("override", "Override — both claims allowed") },
        snooze,
      ];
    }
    return [
      { key: "q", label: "Serialize", primary: true,
        run: decide("serialize", `Serialized — ${ids.slice(1).join(", ")} queued behind ${ids[0]}`) },
      { key: "p", label: "Allow parallel", run: decide("parallel", "Marked safe to parallelize") },
      snooze,
    ];
  }

  // A request. Undo is by the action id the server returned.
  const undoBy = (actionId: string | null): Undo => {
    // Lazy: the action already landed, so a missing id must surface at Undo, not as a failed action.
    return () =>
      actionId
        ? api.undoRequestAction(row.id, actionId)
        : Promise.reject(new Error("the server returned no action id to undo with"));
  };
  const isBug = row.kind === "bug";
  const accept = (status: "backlog" | "next", label: string, key: string, primary: boolean): TriageAction => ({
    key, label, primary,
    run: async () => {
      if (isBug) {
        const r = await api.acceptRequestTo(row.id, status);
        return {
          result: `Accepted → ${status === "next" ? "Next" : "Backlog"} as ${r.item.id} on ${line && line !== "unread" ? line.title : "the maintenance"} line. ${UNREADY_COPY}`,
          undo: undoBy(r.action_id),
          itemId: r.item.id,
        };
      }
      const r = await api.acceptRequestTo(row.id, status, row.suggested_prd?.id);
      const linked = row.suggested_prd ? ` · linked ${row.suggested_prd.id}` : "";
      return {
        result: `Accepted → ${status === "next" ? "Next" : "Backlog"} as ${r.item.id}${linked}`,
        undo: undoBy(r.action_id),
      };
    },
  });
  const createLine: TriageAction = {
    key: "l", label: "Create the maintenance line", primary: true, stays: true,
    run: async () => {
      const l = await api.createLine(projectId);
      return {
        result: `Created the ${l.title} line — the bug is still new; accept it now`,
        undo: () => Promise.resolve(),
      };
    },
  };
  // A bug needs the line: with none, accept is replaced; while it loads, accept waits.
  const acceptActions: TriageAction[] = isBug && line === null
    ? [createLine]
    : isBug && line === undefined
      ? []
      : [
        accept("backlog", row.duplicate ? "Accept as new" : "Accept to Backlog", "a", !row.duplicate),
        accept("next", "Accept to Next", "n", false),
      ];
  const rest: TriageAction[] = [
    ...acceptActions,
    {
      key: "d", label: "Decline",
      run: async () => {
        const r = await api.declineRequest(row.id);
        return { result: r.notified ? "Declined — submitter notified" : "Declined", undo: undoBy(r.action_id) };
      },
    },
    {
      key: "s", label: "Snooze 1w",
      run: async () => {
        const r = await api.snoozeRequest(row.id, iso(7 * 24 * HOUR));
        return { result: "Snoozed 1 week", undo: undoBy(r.action_id) };
      },
    },
  ];
  if (!row.duplicate) return rest;
  const dup = row.duplicate;
  return [
    {
      key: "m", label: `Merge into ${dup.id}`, primary: true,
      confirm: `Merge into ${dup.id}? Its votes carry over and this report closes.`,
      run: async () => {
        const r = await api.mergeRequest(row.id, dup.id);
        return { result: `Merged into ${dup.id} (+${row.votes} votes)`, undo: undoBy(r.action_id) };
      },
    },
    ...rest,
  ];
}

/** What a row is titled by: a question row is titled by its question, never
 *  the wait item's own title, which create_item takes separately (GRPH-1573). */
export function rowTitle(row: TriageFeedRow): string {
  return (row.kind === "blocker" && row.decision?.question) || row.title;
}
