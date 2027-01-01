import { useEffect, useState, type ReactNode } from "react";

import { useReducedMotion } from "@/components/kit/shapes";
import { ticketFaceFill } from "@/features/live/liveUtils";
import type { TriageWork } from "@/lib/types";

/**
 * Triage motion (GRPH-3353, "Triage design: clear tickets", Motion). Only Triage wraps its bots in
 * these classes, so bots elsewhere do not change. `kit.css` stops all of it under reduced motion.
 */

/** How the asking agent's bot, and the arbiter's, react to an answer. `agree` jumps both first. */
export type LeaveMode = "answer" | "accept" | "agree";

export const RUN_MS = 600;
export const JUMP_MS = 320;
export const leaveMs = (mode: LeaveMode) => (mode === "agree" ? JUMP_MS + RUN_MS : RUN_MS);

/** Characters a second a saved answer plays out at. */
export const PLAY_RATE = 60;
const TICK_MS = 50;

/** A bot on Triage: it blinks; on the open ticket it hops; an arbiter that is looking bobs. */
export function TriageBot({ children, hop, bob, move }: {
  children: ReactNode;
  hop?: boolean;
  bob?: boolean;
  move?: "run" | "jump" | "jump-run";
}) {
  return (
    <span data-testid="triage-bot" data-move={move} data-hop={hop || undefined} data-bob={bob || undefined}
      className={`triage-bot ${move ? `triage-${move}` : ""}`}>
      <span className={`triage-bot ${bob ? "triage-bob" : hop ? "triage-hop" : ""}`}>
        <span className="triage-bot triage-blink">{children}</span>
      </span>
    </span>
  );
}

/** Live's face fill for a row's type of work: a feature is a feature, maintenance is fixes, and a
 *  row not filed under either falls back as Live does for a ticket with no kind. */
export function workFace(work: TriageWork | undefined) {
  return ticketFaceFill(work === "feature" ? "feature" : work === "maintenance" ? "fix" : null);
}

/** The asking agent's move for a row being answered: it runs, after a jump when they agreed. */
export const askerMove = (mode: LeaveMode | undefined) =>
  mode === undefined ? undefined : mode === "agree" ? "jump-run" as const : "run" as const;

/** The arbiter's: it jumps when its answer is the one accepted. */
export const arbiterMove = (mode: LeaveMode | undefined) =>
  mode === "accept" || mode === "agree" ? "jump" as const : undefined;

/** `text` typed out while `play` is true. Whole at once when not playing or under reduced motion. */
export function usePlayout(text: string, play: boolean): { shown: string; done: boolean } {
  const reduced = useReducedMotion();
  const animate = play && !reduced && !!text;
  const [state, setState] = useState({ text: "", n: 0 });
  const n = state.text === text ? state.n : 0;
  const done = !animate || n >= text.length;
  useEffect(() => {
    if (done) return;
    const step = Math.ceil((PLAY_RATE * TICK_MS) / 1000);
    const t = setInterval(
      () => setState((s) => ({ text, n: (s.text === text ? s.n : 0) + step })),
      TICK_MS,
    );
    return () => clearInterval(t);
  }, [done, text]);
  return { shown: done ? text : text.slice(0, n), done };
}
