import { api, refusalRule, type AnswerWaitResult } from "@/lib/api";
import type { DrainNote as DrainNoteData, MaintenanceLine, TriageFeedRow, TriageTab } from "@/lib/types";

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

export const TABS: { id: TriageTab; label: string; key: string; dot: string | null }[] = [
  { id: "all", label: "All", key: "1", dot: null },
  { id: "bugs", label: "Bugs", key: "2", dot: "#ff8f8f" },
  { id: "requests", label: "Requests", key: "3", dot: "#c6f24e" },
  { id: "blockers", label: "Blockers", key: "4", dot: "#ff6b6b" },
  { id: "collisions", label: "Collisions", key: "5", dot: "#e0b34a" },
];

/** Same split the server counts with (`services/triage.py:_tab_of`); feedback is in All only. */
export function inTab(row: TriageFeedRow, tab: TriageTab): boolean {
  if (tab === "all") return true;
  if (tab === "bugs") return row.kind === "bug";
  if (tab === "requests")
    return row.kind === "feature" || row.kind === "enhancement" || row.kind === "prd_link";
  if (tab === "blockers") return row.kind === "blocker" || row.kind === "answered";
  return row.kind === "collision";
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
      (same) => (same === undefined ? api.answerBlockerText(row.id, text) : api.answerBlockerText(row.id, text, same))),
  };
}

/** The recommendation Accept would record: this version's, shown, and a recommendation not a decline. */
export function acceptableRuling(row: TriageFeedRow) {
  if (row.kind !== "blocker") return undefined;
  return row.decision?.rulings?.find((r) => r.kind === "recommend" && !r.hidden && !r.out_of_date);
}

/**
 * `line` is the project's maintenance line: `undefined` while it loads, `null` when there is none,
 * `"unread"` when the read failed. A bug request lands on it and is never offered a PRD (GRPH-1700).
 * An unread line still offers accept: the server lands the bug on the line or refuses with its reason.
 */
export function actionsFor(
  row: TriageFeedRow, projectId: string, line?: MaintenanceLine | null | "unread",
): TriageAction[] {
  // Already answered: nothing to act on, the row only says who answered and what happens next.
  if (row.kind === "answered") return [];
  // A PRD-link request is decided here by a person with write access to this project
  // (GRPH-2810); the server says who that is. The first decision is final, so there is no undo.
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
      key: "e", label: "Escalate",
      run: async () => {
        await api.blockerAction(row.id, "escalate");
        return { result: "Escalated to project owner", undo: () => api.undoBlocker(row.id) };
      },
    };
    const snooze: TriageAction = {
      key: "s", label: "Snooze 1d",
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
          (same) => (same === undefined ? api.answerBlocker(row.id, o) : api.answerBlocker(row.id, o, same))),
      }));
      const rec = acceptableRuling(row);
      // Never primary: ↵ must not answer a human decision, and Accept is the person's own press.
      const accept: TriageAction[] = rec ? [{
        key: "r", label: "Accept recommendation", answers: true,
        run: answerRun(row, (who) => `Accepted the recommendation — ${who} resumed`,
          () => api.acceptRuling(row.id, rec.id, row.decision?.question_version)),
      }] : [];
      return [...accept, ...options, escalate, snooze];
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
        return { result: "Declined — submitter notified", undo: undoBy(r.action_id) };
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
